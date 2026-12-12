"""T3 Phase 1 Run Registry (frozen contract: docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md sections 2-4).

Persistent run <-> tenant <-> principal binding plus the resource-binding and
authorization repositories.

Transaction semantics (global, contract section 4): this repository is a
NON-COMMITTING storage layer (same discipline as EffectLedger /
EffectService). Single-statement methods run in the caller's transaction;
composite atomic operations (register_run, create_binding,
assert_resource_ownership, authorize_tool refusals) open an explicit
``conn.transaction()`` block and commit at exit. This repository never
commits a connection it does not own.

Authorization call order is frozen (section 4.3):
L1 authentication -> L2 tenant membership -> L3 role -> L4 resource ownership
-> (L5 approval, reserved) -> L6 idempotency integrity. Short-circuit on the
first refusal; every refusal is audited as ``security_rejected`` with
{tenant_id, run_id/request_id, layer, reason}.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .pg import RLS_TENANT_GUC, HARNESS_SCHEMA
from .security_context import (
    AUTH_HARNESS_SERVER_ISSUED,
    AUTH_TEST_OVERRIDE,
    CONTEXT_MAX_AGE_S,
    VALID_AUTHENTICATION,
    VALID_PRINCIPAL_TYPES,
    ContextExpiredError,
    FingerprintMismatchError,
    RecoveryValidationError,
    SecurityConflictError,
    SecurityContext,
    SecurityContextError,
    SecurityError,
    SecurityRejection,
    compute_context_fingerprint,
    context_age_seconds,
    normalize_issued_at,
    validate_tenant_id,
)

__all__ = [
    "AUTH_HARNESS_SERVER_ISSUED",
    "AUTH_TEST_OVERRIDE",
    "RESOURCE_TYPES",
    "AuthorizationDecision",
    "BindingRecord",
    "RunRecord",
    "RunRegistry",
    "SecurityConflictError",
    "SecurityContext",
    "SecurityContextError",
    "SecurityError",
    "SecurityRejection",
    "RecoveryValidationError",
    "ContextExpiredError",
    "FingerprintMismatchError",
]

#: Frozen resource_type literals (contract section 3 / addendum V1.1 item 2).
RESOURCE_TYPES = frozenset(
    {"langgraph_thread", "agno_session", "agno_run", "agno_job"}
)
VALID_CREATED_BY = frozenset({"controller", "worker", "migration"})

_BINDING_REFUSAL_LAYER = "L4"
_RECOVERY_REFUSAL_LAYER = "recovery"


@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: str
    tenant_id: str
    candidate: str
    status: str
    principal_id: str
    principal_type: str
    roles: frozenset[str]
    request_id: str | None
    security_fingerprint: str
    issued_at: str | None
    auth_level: str


@dataclass(frozen=True, slots=True)
class BindingRecord:
    run_id: str
    tenant_id: str
    resource_type: str
    external_id: str


@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    allowed: bool
    layer: str
    reason: str | None


_RUN_COLUMNS = (
    "run_id, tenant_id, candidate, status, principal_id, principal_type, "
    "roles, request_id, security_fingerprint, issued_at, auth_level"
)


class RunRegistry:
    """Repository over ``atlas_eval.runs`` / ``runtime_state_bindings``.

    Under FORCE RLS every statement is subject to
    ``tenant_id = current_setting('atlas_eval.tenant_id', true)``; every
    method therefore runs inside an explicit tenant scope set from a
    validated, server-derived tenant (never a caller-injected raw value).
    """

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    @contextmanager
    def _tenant_scope(self, tenant_id: str):
        """Transaction-scoped RLS tenant context with save/restore.

        - Inside an open transaction: set_config(..., is_local=true) with
          restore of the previous value afterwards (never leaks into the
          caller's remaining statements).
        - On an idle connection: a dedicated transaction whose COMMIT clears
          the context (no pool-reuse leak by construction).
        """
        tenant_id = validate_tenant_id(tenant_id)
        conn = self.conn
        in_txn = conn.info.transaction_status != 0
        if in_txn:
            cur = conn.cursor()
            cur.execute("SELECT current_setting(%s, true)", (RLS_TENANT_GUC,))
            previous = cur.fetchone()[0]
            cur.execute(
                "SELECT set_config(%s, %s, true)", (RLS_TENANT_GUC, tenant_id)
            )
            try:
                yield
            finally:
                if previous is None:
                    cur.execute(f"RESET {RLS_TENANT_GUC}")
                else:
                    cur.execute(
                        "SELECT set_config(%s, %s, true)",
                        (RLS_TENANT_GUC, previous),
                    )
        else:
            with conn.transaction():
                conn.execute(
                    "SELECT set_config(%s, %s, true)",
                    (RLS_TENANT_GUC, tenant_id),
                )
                yield

    # ------------------------------------------------------------------
    # run registration (controller-only entry; workers never create runs)
    # ------------------------------------------------------------------

    def register_run(
        self,
        *,
        run_id: str,
        tenant_id: str,
        principal_id: str,
        principal_type: str,
        roles,
        request_id: str | None = None,
        candidate: str | None = None,
        auth_level: str = AUTH_HARNESS_SERVER_ISSUED,
        issued_at: str | None = None,
    ) -> RunRecord:
        """Register a run (idempotent) or refuse a conflicting duplicate.

        Atomic block: registry existence check + INSERT ... ON CONFLICT.
        ``tenant_id`` and ``security_fingerprint`` are immutable after
        registration (enforced by the M9 trigger plus this app layer).
        Test-override auth is permitted but is ALWAYS recorded as
        ``test_override`` -- overrides never masquerade as
        ``harness_server_issued`` rows.
        """
        tenant_id = validate_tenant_id(tenant_id)
        if not isinstance(run_id, str) or not run_id:
            raise SecurityContextError("invalid_security_context")
        if not isinstance(principal_id, str) or not principal_id:
            raise SecurityContextError("missing_principal")
        if principal_type not in VALID_PRINCIPAL_TYPES:
            raise SecurityContextError("invalid_security_context")
        role_set = _roles_to_frozenset(roles)
        if auth_level not in VALID_AUTHENTICATION:
            raise SecurityContextError("invalid_security_context")
        if request_id is not None and (
            not isinstance(request_id, str) or not request_id
        ):
            raise SecurityContextError("invalid_security_context")
        fingerprint_request_id = request_id if request_id else ""

        if issued_at is None:
            issued_at = datetime.now(timezone.utc).isoformat()
        try:
            issued_at = normalize_issued_at(issued_at)
        except (TypeError, ValueError):
            raise SecurityContextError("invalid_security_context") from None
        fingerprint = compute_context_fingerprint(
            tenant_id=tenant_id,
            principal_id=principal_id,
            principal_type=principal_type,
            roles=role_set,
            request_id=fingerprint_request_id,
            authentication=auth_level,
            issued_at=issued_at,
        )

        conflict: str | None = None
        existing: RunRecord | None = None
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                # RLS tenant context == the validated target tenant; the
                # INSERT passes WITH CHECK, and existing rows are visible
                # only when they belong to the SAME tenant (no existence
                # oracle across tenants).
                cur.execute(
                    "SELECT set_config(%s, %s, true)",
                    (RLS_TENANT_GUC, tenant_id),
                )
                cur.execute(
                    f"""
                    INSERT INTO {HARNESS_SCHEMA}.runs(
                        run_id, tenant_id, candidate, status,
                        principal_id, principal_type, roles, request_id,
                        security_fingerprint, issued_at, auth_level
                    )
                    VALUES (%s,%s,%s,'registered',%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (run_id) DO NOTHING
                    RETURNING run_id
                    """,
                    (
                        run_id, tenant_id, candidate if candidate is not None else "",
                        principal_id, principal_type, sorted(role_set),
                        request_id, fingerprint, issued_at, auth_level,
                    ),
                )
                inserted = cur.fetchone() is not None
                if not inserted:
                    # Invisible under this tenant context -> the existing row
                    # belongs to a DIFFERENT tenant (or vanished concurrently)
                    # -> duplicate_run_conflict without a cross-tenant oracle.
                    existing = self.get_run(run_id, tenant_id=tenant_id)
                    if existing is None:
                        conflict = (
                            f"run {run_id!r} already registered with a "
                            "different tenant/principal/roles binding"
                        )
                    else:
                        same = (
                            existing.tenant_id == tenant_id
                            and existing.principal_id == principal_id
                            and existing.principal_type == principal_type
                            and existing.roles == role_set
                            and (existing.request_id or "")
                            == fingerprint_request_id
                            and existing.auth_level == auth_level
                        )
                        if not same:
                            conflict = (
                                f"run {run_id!r} already registered with a "
                                "different tenant/principal/roles binding"
                            )
        if conflict is not None:
            # Audit under the registry tenant when it is visible (same-tenant
            # conflict); under FORCE RLS a foreign-tenant duplicate is
            # invisible, so the audit is recorded under the ATTEMPTED tenant
            # (no cross-tenant existence leak).
            audit_tenant = (
                existing.tenant_id if existing is not None else tenant_id
            )
            self._audit(
                tenant_id=audit_tenant, run_id=run_id, kind="security_rejected",
                payload={
                    "tenant_id": audit_tenant, "run_id": run_id,
                    "layer": "registration", "reason": "duplicate_run_conflict",
                    "attempted_tenant": tenant_id,
                },
            )
            raise SecurityConflictError("duplicate_run_conflict", conflict)
        if existing is not None:
            return existing
        return self.get_run(run_id, tenant_id=tenant_id)  # type: ignore[return-value]

    def get_run(self, run_id: str, *, tenant_id: str) -> RunRecord | None:
        """Read one run row (tenant-mandatory; RLS-scoped). Non-committing.

        Rows of OTHER tenants are invisible under FORCE RLS -> None (no
        cross-tenant existence oracle).
        """
        with self._tenant_scope(tenant_id):
            with self.conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_RUN_COLUMNS} FROM {HARNESS_SCHEMA}.runs "
                    f"WHERE run_id=%s",
                    (run_id,),
                )
                row = cur.fetchone()
        return self._run_row(row) if row is not None else None

    # ------------------------------------------------------------------
    # runtime_state_bindings (contract section 3 + addendum V1.1)
    # ------------------------------------------------------------------

    def create_binding(
        self,
        *,
        run_id: str,
        tenant_id: str,
        resource_type: str,
        external_id: str,
        created_by: str = "controller",
    ) -> BindingRecord:
        """Bind a framework external id to a registered run (atomic block).

        Refuses when the run is not registered (``run_not_registered``), the
        tenant disagrees with the registry row (``tenant_mismatch``) or the
        external id is already bound to a different run/tenant
        (``SecurityConflictError``).
        """
        tenant_id = validate_tenant_id(tenant_id)
        if resource_type not in RESOURCE_TYPES:
            raise SecurityContextError("invalid_security_context")
        if not isinstance(run_id, str) or not run_id:
            raise SecurityContextError("invalid_security_context")
        if not isinstance(external_id, str) or not external_id:
            raise SecurityContextError("invalid_security_context")
        if created_by not in VALID_CREATED_BY:
            raise SecurityContextError("invalid_security_context")

        rejection: str | None = None
        conflict: str | None = None
        registered_tenant: str | None = None
        record: BindingRecord | None = None
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                # RLS tenant context == the validated target tenant: rows of
                # other tenants are invisible -> no cross-tenant oracle.
                cur.execute(
                    "SELECT set_config(%s, %s, true)",
                    (RLS_TENANT_GUC, tenant_id),
                )
                cur.execute(
                    f"SELECT tenant_id FROM {HARNESS_SCHEMA}.runs "
                    f"WHERE run_id=%s",
                    (run_id,),
                )
                run_row = cur.fetchone()
                if run_row is None:
                    # unregistered OR foreign-tenant run (invisible under
                    # FORCE RLS) -> fail-closed run_not_registered
                    rejection = "run_not_registered"
                elif run_row[0] != tenant_id:
                    registered_tenant = run_row[0]
                    rejection = "tenant_mismatch"
                else:
                    cur.execute(
                        f"""
                        INSERT INTO {HARNESS_SCHEMA}.runtime_state_bindings(
                            run_id, tenant_id, resource_type, external_id,
                            created_by
                        )
                        VALUES (%s,%s,%s,%s,%s)
                        ON CONFLICT (resource_type, external_id) DO NOTHING
                        RETURNING run_id, tenant_id
                        """,
                        (run_id, tenant_id, resource_type, external_id, created_by),
                    )
                    inserted = cur.fetchone()
                    if inserted is not None:
                        record = BindingRecord(
                            run_id=inserted[0], tenant_id=inserted[1],
                            resource_type=resource_type,
                            external_id=external_id,
                        )
                    else:
                        existing = self.get_binding(
                            resource_type, external_id, tenant_id=tenant_id
                        )
                        if existing is not None and (
                            existing.run_id == run_id
                            and existing.tenant_id == tenant_id
                        ):
                            record = existing
                        elif existing is not None:
                            conflict = (
                                f"external id {external_id!r} is already bound to "
                                f"run {existing.run_id!r} "
                                f"(tenant {existing.tenant_id!r})"
                            )
                        else:
                            # invisible under this tenant context -> bound to
                            # a DIFFERENT run/tenant -> conflict (no oracle)
                            conflict = (
                                f"external id {external_id!r} is already "
                                "bound to a different run/tenant"
                            )
        if rejection is not None:
            # Audit under the RESOURCE's registry tenant when it is visible
            # (same-tenant conflict); a foreign-tenant run is invisible under
            # FORCE RLS, so the audit is recorded under the attempted tenant.
            audit_tenant = registered_tenant or tenant_id
            self._audit(
                tenant_id=audit_tenant, run_id=run_id, kind="security_rejected",
                payload={
                    "tenant_id": audit_tenant, "run_id": run_id,
                    "layer": "binding", "reason": rejection,
                    "attempted_tenant": tenant_id,
                    "resource_type": resource_type,
                    "external_id": external_id,
                },
            )
            raise SecurityRejection("L4", rejection)
        if conflict is not None:
            self._audit(
                tenant_id=tenant_id, run_id=run_id, kind="security_rejected",
                payload={
                    "tenant_id": tenant_id, "run_id": run_id,
                    "layer": "binding", "reason": "external_id_conflict",
                    "resource_type": resource_type,
                    "external_id": external_id,
                },
            )
            raise SecurityConflictError("external_id_conflict", conflict)
        assert record is not None
        return record

    def get_binding(
        self, resource_type: str, external_id: str, *, tenant_id: str
    ) -> BindingRecord | None:
        """Read one binding (tenant-mandatory; RLS-scoped). Non-committing."""
        if resource_type not in RESOURCE_TYPES:
            raise SecurityContextError("invalid_security_context")
        with self._tenant_scope(tenant_id):
            with self.conn.cursor() as cur:
                cur.execute(
                    f"SELECT run_id, tenant_id, resource_type, external_id "
                    f"FROM {HARNESS_SCHEMA}.runtime_state_bindings "
                    f"WHERE resource_type=%s AND external_id=%s",
                    (resource_type, external_id),
                )
                row = cur.fetchone()
        return self._binding_row(row) if row is not None else None

    def list_bindings(
        self,
        tenant_id: str,
        resource_type: str,
        run_id: str | None = None,
    ) -> list[BindingRecord]:
        """Tenant-scoped binding listing (contract section 4, addendum V1.1).

        Tenant-scoped BY CONSTRUCTION: the tenant filter is mandatory and
        validated fail-closed; ``run_id`` narrows further when supplied.
        """
        tenant_id = validate_tenant_id(tenant_id)
        if resource_type not in RESOURCE_TYPES:
            raise SecurityContextError("invalid_security_context")
        query = (
            f"SELECT run_id, tenant_id, resource_type, external_id "
            f"FROM {HARNESS_SCHEMA}.runtime_state_bindings "
            f"WHERE tenant_id=%s AND resource_type=%s"
        )
        params: list[Any] = [tenant_id, resource_type]
        if run_id is not None:
            if not isinstance(run_id, str) or not run_id:
                raise SecurityContextError("invalid_security_context")
            query += " AND run_id=%s"
            params.append(run_id)
        query += " ORDER BY created_at, id"
        with self._tenant_scope(tenant_id):
            with self.conn.cursor() as cur:
                cur.execute(query, tuple(params))
                rows = cur.fetchall()
        return [self._binding_row(r) for r in rows]

    def assert_resource_ownership(
        self,
        resource_type: str,
        external_id: str,
        *,
        tenant_id: str,
    ) -> BindingRecord:
        """Fail-closed ownership check (L4) with atomic refusal audit."""
        tenant_id = validate_tenant_id(tenant_id)
        if resource_type not in RESOURCE_TYPES:
            raise SecurityContextError("invalid_security_context")

        binding: BindingRecord | None = None
        rejection: str | None = None
        registered_tenant: str | None = None
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                # RLS tenant context == the verified claimed tenant: a
                # foreign-tenant binding is invisible -> unbound_resource
                # (no cross-tenant existence oracle).
                cur.execute(
                    "SELECT set_config(%s, %s, true)",
                    (RLS_TENANT_GUC, tenant_id),
                )
                cur.execute(
                    f"SELECT run_id, tenant_id, resource_type, external_id "
                    f"FROM {HARNESS_SCHEMA}.runtime_state_bindings "
                    f"WHERE resource_type=%s AND external_id=%s",
                    (resource_type, external_id),
                )
                row = cur.fetchone()
            if row is None:
                rejection = "unbound_resource"
            else:
                binding = self._binding_row(row)
                if binding.tenant_id != tenant_id:
                    registered_tenant = binding.tenant_id
                    rejection = "tenant_mismatch"
                    binding = None
        if rejection is not None:
            # Audit under the resource's own tenant when visible; a foreign
            # binding is invisible under FORCE RLS -> attempted tenant.
            audit_tenant = registered_tenant or tenant_id
            self._audit(
                tenant_id=audit_tenant, run_id=None,
                kind="security_rejected",
                payload={
                    "tenant_id": audit_tenant, "run_id": None,
                    "layer": _BINDING_REFUSAL_LAYER, "reason": rejection,
                    "attempted_tenant": tenant_id,
                    "resource_type": resource_type,
                    "external_id": external_id,
                },
            )
            raise SecurityRejection(_BINDING_REFUSAL_LAYER, rejection)
        assert binding is not None
        return binding

    # ------------------------------------------------------------------
    # layered authorization (contract section 4.3, frozen order)
    # ------------------------------------------------------------------

    def authorize_tool(
        self,
        security: SecurityContext | None,
        *,
        action: str,
        resource_id: str,
        required_role: str | None = None,
        expected_effect_key: str | None = None,
        resource_tenant_id: str | None = None,
    ) -> AuthorizationDecision:
        """Frozen-order authorization. Policy refusals RETURN a decision
        (never raise); only a malformed (non-SecurityContext) context raises
        SecurityContextError. Every refusal is audited as security_rejected.
        """
        if security is None:
            decision = AuthorizationDecision(
                allowed=False, layer="L1", reason="missing_security_context"
            )
            audit_tenant = resource_tenant_id
            if audit_tenant is not None:
                try:
                    audit_tenant = validate_tenant_id(audit_tenant)
                except SecurityContextError:
                    audit_tenant = None
            if audit_tenant is not None:
                self._audit(
                    tenant_id=audit_tenant, run_id=None,
                    kind="security_rejected",
                    payload={
                        "tenant_id": audit_tenant, "run_id": None,
                        "layer": "L1", "reason": "missing_security_context",
                        "action": action, "resource_id": resource_id,
                    },
                )
            return decision
        if not isinstance(security, SecurityContext):
            raise SecurityContextError("invalid_security_context")
        if not isinstance(action, str) or not action:
            raise SecurityContextError("invalid_security_context")
        if not isinstance(resource_id, str) or not resource_id:
            raise SecurityContextError("invalid_security_context")

        # L1 authentication (server-issued construction already gates this)
        if security.authentication not in VALID_AUTHENTICATION:
            return self._refuse(
                security, "L1", "invalid_security_context",
                action=action, resource_id=resource_id,
            )
        # L2 tenant membership
        if (
            resource_tenant_id is not None
            and resource_tenant_id != security.tenant_id
        ):
            return self._refuse(
                security, "L2", "tenant_mismatch",
                action=action, resource_id=resource_id,
            )
        # L3 role (role membership, not the derived permission convenience set)
        if required_role is not None and required_role not in security.roles:
            return self._refuse(
                security, "L3", "role_denied",
                action=action, resource_id=resource_id,
            )
        # L5 approval is a reserved layer, not wired in Phase 1.
        if expected_effect_key is not None:
            with self._tenant_scope(security.tenant_id):
                effect_row = self._effect_for_key(
                    security.tenant_id, expected_effect_key
                )
            # L4 resource ownership: the key must not be bound to a
            # different business resource.
            if (
                effect_row is not None
                and effect_row["resource_id"] not in ("", None)
                and effect_row["resource_id"] != resource_id
            ):
                return self._refuse(
                    security, "L4", "resource_not_owned",
                    action=action, resource_id=resource_id,
                )
            # L6 idempotency integrity: key tenant segment + action binding.
            if expected_effect_key.split(":", 1)[0] != security.tenant_id:
                return self._refuse(
                    security, "L6", "idempotency_key_mismatch",
                    action=action, resource_id=resource_id,
                )
            if effect_row is not None and effect_row["action"] != action:
                return self._refuse(
                    security, "L6", "idempotency_key_mismatch",
                    action=action, resource_id=resource_id,
                )
        return AuthorizationDecision(allowed=True, layer="ok", reason=None)

    def _refuse(
        self,
        security: SecurityContext,
        layer: str,
        reason: str,
        *,
        action: str,
        resource_id: str,
    ) -> AuthorizationDecision:
        self._audit(
            tenant_id=security.tenant_id,
            run_id=security.request_id or None,
            kind="security_rejected",
            payload={
                "tenant_id": security.tenant_id,
                "run_id": security.request_id or None,
                "layer": layer, "reason": reason,
                "action": action, "resource_id": resource_id,
            },
        )
        return AuthorizationDecision(allowed=False, layer=layer, reason=reason)

    # ------------------------------------------------------------------
    # recovery validation (contract section 6.3, frozen flow)
    # ------------------------------------------------------------------

    def validate_recovery(
        self,
        security: SecurityContext,
        *,
        max_age_s: float | None = None,
    ) -> RunRecord:
        """Re-validate a reconstructed context against the Run Registry.

        Refusals (each audited as ``security_rejected``): run_not_registered /
        tenant_mismatch / principal_mismatch / roles_changed /
        fingerprint_mismatch (FingerprintMismatchError) / context_expired
        (ContextExpiredError).
        """
        if not isinstance(security, SecurityContext):
            raise SecurityContextError("invalid_security_context")
        limit = CONTEXT_MAX_AGE_S if max_age_s is None else float(max_age_s)

        # RLS: the lookup runs under the CLAIMED tenant context; a foreign
        # or unregistered run is invisible -> run_not_registered (no
        # cross-tenant existence oracle; tenant_mismatch stays as
        # defense-in-depth for rows that ARE visible).
        record = self.get_run_by_request_id(
            security.request_id, tenant_id=security.tenant_id
        )
        if record is None:
            record = self.get_run(security.request_id, tenant_id=security.tenant_id)
        if record is None:
            self._recovery_refuse(
                security, "run_not_registered", run_id=None,
                audit_tenant=security.tenant_id,
            )
            raise RecoveryValidationError("run_not_registered")
        if record.tenant_id != security.tenant_id:
            self._recovery_refuse(
                security, "tenant_mismatch", record.run_id,
                audit_tenant=record.tenant_id,
                attempted_tenant=security.tenant_id,
            )
            raise RecoveryValidationError("tenant_mismatch")
        if (
            record.principal_id != security.principal_id
            or record.principal_type != security.principal_type
        ):
            self._recovery_refuse(
                security, "principal_mismatch", record.run_id,
                audit_tenant=record.tenant_id,
            )
            raise RecoveryValidationError("principal_mismatch")
        if record.roles != security.roles:
            self._recovery_refuse(
                security, "roles_changed", record.run_id,
                audit_tenant=record.tenant_id,
            )
            raise RecoveryValidationError("roles_changed")

        expected = compute_context_fingerprint(
            tenant_id=record.tenant_id,
            principal_id=record.principal_id,
            principal_type=record.principal_type,
            roles=record.roles,
            request_id=record.request_id if record.request_id else "",
            authentication=record.auth_level,
            issued_at=record.issued_at or "",
        )
        if (
            record.security_fingerprint != expected
            or security.context_fingerprint != record.security_fingerprint
        ):
            self._recovery_refuse(
                security, "fingerprint_mismatch", record.run_id,
                audit_tenant=record.tenant_id,
            )
            raise FingerprintMismatchError()

        try:
            age = context_age_seconds(security.issued_at)
        except (TypeError, ValueError):
            raise SecurityContextError("invalid_security_context") from None
        if age > limit:
            self._recovery_refuse(
                security, "context_expired", record.run_id,
                audit_tenant=record.tenant_id,
            )
            raise ContextExpiredError()
        return record

    def get_run_by_request_id(
        self, request_id: str, *, tenant_id: str
    ) -> RunRecord | None:
        if not isinstance(request_id, str) or not request_id:
            return None
        with self._tenant_scope(tenant_id):
            with self.conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_RUN_COLUMNS} FROM {HARNESS_SCHEMA}.runs "
                    f"WHERE request_id=%s LIMIT 1",
                    (request_id,),
                )
                row = cur.fetchone()
        return self._run_row(row) if row is not None else None

    def _recovery_refuse(
        self,
        security: SecurityContext,
        reason: str,
        run_id: str | None,
        *,
        audit_tenant: str | None = None,
        attempted_tenant: str | None = None,
    ) -> None:
        # Audited under the registry tenant when the run row is known (FC-4
        # evidence belongs to the run's owner); the attempted tenant is
        # recorded as evidence only.
        tenant = audit_tenant or security.tenant_id
        payload = {
            "tenant_id": tenant, "run_id": run_id,
            "layer": _RECOVERY_REFUSAL_LAYER, "reason": reason,
            "request_id": security.request_id,
            "attempted_tenant": security.tenant_id,
        }
        if attempted_tenant is not None:
            payload["attempted_tenant"] = attempted_tenant
        self._audit(
            tenant_id=tenant, run_id=run_id,
            kind="security_rejected", payload=payload,
        )

    # ------------------------------------------------------------------
    # audit (M5 dual-write: tenant_id/run_id columns + payload keys)
    # ------------------------------------------------------------------

    def append_audit_event(
        self,
        *,
        tenant_id: str,
        run_id: str | None,
        kind: str,
        payload: dict,
    ) -> None:
        """Append one audit event. Tenant is mandatory post-M5 (fail-closed).

        Dual-write rule (contract section 5 / M5): the tenant_id and run_id
        are written BOTH as columns and as payload keys during Phase 1 so
        existing payload-based readers keep working. NON-COMMITTING single
        INSERT (the caller owns the transaction).
        """
        tenant_id = validate_tenant_id(tenant_id)
        if not isinstance(kind, str) or not kind:
            raise SecurityContextError("invalid_security_context")
        if run_id is not None and (
            not isinstance(run_id, str) or not run_id
        ):
            raise SecurityContextError("invalid_security_context")
        merged = dict(payload)
        merged["tenant_id"] = tenant_id
        if run_id is not None:
            merged.setdefault("run_id", run_id)
        # RLS WITH CHECK requires the context to match the audit tenant; the
        # scope is savepoint-scoped inside an open transaction (restored,
        # non-committing) or a dedicated transaction on an idle connection
        # (single-INSERT atomicity; refusal evidence durable).
        with self._tenant_scope(tenant_id):
            with self.conn.cursor() as cur:
                cur.execute(
                    f"INSERT INTO {HARNESS_SCHEMA}.audit_events"
                    f"(kind, payload_json, tenant_id, run_id) "
                    f"VALUES (%s,%s,%s,%s)",
                    (kind, json.dumps(merged, default=str), tenant_id, run_id),
                )

    def _audit(
        self,
        *,
        tenant_id: str,
        run_id: str | None,
        kind: str,
        payload: dict,
    ) -> None:
        self.append_audit_event(
            tenant_id=tenant_id, run_id=run_id, kind=kind, payload=payload
        )

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _effect_for_key(
        self, tenant_id: str, idempotency_key: str
    ) -> dict | None:
        # Caller provides the RLS tenant scope (authorize_tool L4 read).
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT resource_id, action FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE tenant_id=%s AND idempotency_key=%s LIMIT 1",
                (tenant_id, idempotency_key),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return {"resource_id": row[0], "action": row[1]}

    @staticmethod
    def _run_row(row) -> RunRecord:
        (
            run_id, tenant_id, candidate, status, principal_id, principal_type,
            roles, request_id, security_fingerprint, issued_at, auth_level,
        ) = row
        return RunRecord(
            run_id=run_id, tenant_id=tenant_id, candidate=candidate,
            status=status, principal_id=principal_id,
            principal_type=principal_type,
            roles=frozenset(roles or ()),
            request_id=request_id,
            security_fingerprint=security_fingerprint,
            issued_at=(
                issued_at.astimezone(timezone.utc).isoformat()
                if issued_at is not None else None
            ),
            auth_level=auth_level,
        )

    @staticmethod
    def _binding_row(row) -> BindingRecord:
        return BindingRecord(
            run_id=row[0], tenant_id=row[1], resource_type=row[2],
            external_id=row[3],
        )


def _roles_to_frozenset(roles) -> frozenset[str]:
    from .security_context import _validate_roles

    return _validate_roles(roles)
