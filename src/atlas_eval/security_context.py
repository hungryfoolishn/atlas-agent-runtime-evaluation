"""T3 Phase 1 SecurityContext (frozen contract: docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md section 1).

Trusted fields come ONLY from the server-side run config + Run Registry row
(never model args, tool args, framework state or client payloads). The only
construction paths are (a) worker startup from validated run config + Run
Registry row and (b) the env-gated test override. Construction is fail-closed:
any invalid field raises SecurityContextError with a frozen error code and
never defaults a tenant.

The context fingerprint is derived via the frozen canonical hash
(atlas_eval.effects.canonical.canonical_payload_hash) over
{tenant_id, principal_id, principal_type, sorted(roles), request_id,
authentication, issued_at}. It is an integrity/correlation handle (tamper
evidence, audit correlation, recovery drift detection) — NOT a capability
token. Permissions are a convenience expansion of roles; the role set remains
the source of truth.
"""

from __future__ import annotations

import os
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .effects.canonical import canonical_payload_hash

__all__ = [
    "AUTH_HARNESS_SERVER_ISSUED",
    "AUTH_TEST_OVERRIDE",
    "CONTEXT_MAX_AGE_S",
    "ROLE_PERMISSIONS",
    "TEST_OVERRIDE_ENV",
    "ContextExpiredError",
    "FingerprintMismatchError",
    "RecoveryValidationError",
    "SecurityConflictError",
    "SecurityContext",
    "SecurityContextError",
    "SecurityError",
    "SecurityRejection",
    "compute_context_fingerprint",
    "context_age_seconds",
    "normalize_issued_at",
    "validate_tenant_id",
]

TEST_OVERRIDE_ENV = "ATLAS_EVAL_ALLOW_TEST_OVERRIDE"
AUTH_HARNESS_SERVER_ISSUED = "harness_server_issued"
AUTH_TEST_OVERRIDE = "test_override"
VALID_AUTHENTICATION = frozenset({AUTH_HARNESS_SERVER_ISSUED, AUTH_TEST_OVERRIDE})
VALID_PRINCIPAL_TYPES = frozenset({"controller", "worker", "test"})

#: Frozen role -> permission expansion map (contract section 1). Unknown
#: roles simply expand to no permissions; the role set stays authoritative.
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "effect_operator": frozenset({"effect:execute", "effect:reconcile"}),
    "approval_admin": frozenset({"approval:approve", "approval:revoke"}),
    "read_only": frozenset(),
}

#: Maximum accepted age (seconds) of a context at recovery validation.
CONTEXT_MAX_AGE_S = 86400.0


class SecurityError(RuntimeError):
    """Base class for all T3 security errors."""


class SecurityContextError(SecurityError):
    """Fail-closed construction / validation refusal carrying a frozen code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class SecurityConflictError(SecurityError):
    """Persistent-state conflict (e.g. duplicate run with different binding)."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message or reason)


class SecurityRejection(SecurityError):
    """Layered authorization refusal (layer + frozen reason, audited)."""

    def __init__(self, layer: str, reason: str) -> None:
        self.layer = layer
        self.reason = reason
        super().__init__(f"{layer}:{reason}")


class RecoveryValidationError(SecurityError):
    """Recovery-flow refusal carrying a frozen reason code."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ContextExpiredError(RecoveryValidationError):
    def __init__(self) -> None:
        super().__init__("context_expired")


class FingerprintMismatchError(RecoveryValidationError):
    def __init__(self) -> None:
        super().__init__("fingerprint_mismatch")


def validate_tenant_id(value: Any) -> str:
    """Fail-closed tenant validation. Never defaults; never accepts 'unknown'."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or value.strip().lower() == "unknown"
    ):
        raise SecurityContextError("missing_or_invalid_tenant")
    return value


def _validate_roles(roles: Any) -> frozenset[str]:
    if isinstance(roles, (str, bytes)) or not isinstance(roles, Collection):
        raise SecurityContextError("invalid_roles")
    try:
        items = list(roles)
    except TypeError:
        raise SecurityContextError("invalid_roles") from None
    for role in items:
        if not isinstance(role, str) or not role:
            raise SecurityContextError("invalid_roles")
    return frozenset(items)


def compute_context_fingerprint(
    *,
    tenant_id: str,
    principal_id: str,
    principal_type: str,
    roles: Collection[str],
    request_id: str | None,
    authentication: str,
    issued_at: str,
) -> str:
    """Frozen fingerprint definition (contract section 1).

    ``request_id=None`` is normalized to ``""`` so registry rows stored with
    a NULL request_id re-derive identically at recovery validation.
    """
    return canonical_payload_hash(
        {
            "tenant_id": tenant_id,
            "principal_id": principal_id,
            "principal_type": principal_type,
            "roles": sorted(roles),
            "request_id": request_id if request_id is not None else "",
            "authentication": authentication,
            "issued_at": issued_at,
        }
    )


def _parse_iso_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def normalize_issued_at(value: str) -> str:
    """Canonical UTC ISO-8601 form of an issued_at timestamp.

    The fingerprint covers the issued_at STRING, so every producer (context
    construction, Run Registry registration, row re-derivation) must agree
    on one canonical form regardless of the DB session timezone.
    """
    return _parse_iso_timestamp(value).astimezone(timezone.utc).isoformat()


def context_age_seconds(issued_at: str, *, now: datetime | None = None) -> float:
    """Seconds elapsed since *issued_at* (UTC ISO-8601). Raises on garbage."""
    moment = _parse_iso_timestamp(issued_at)
    reference = now or datetime.now(timezone.utc)
    return (reference - moment).total_seconds()


@dataclass(frozen=True, slots=True)
class SecurityContext:
    """Server-issued security context (frozen schema, contract section 1)."""

    tenant_id: str
    principal_id: str
    principal_type: str  # "controller" | "worker" | "test"
    roles: frozenset[str]  # e.g. {"effect_operator"}; empty = read-only
    request_id: str = ""  # controller-issued per-run correlation id
    authentication: str = AUTH_HARNESS_SERVER_ISSUED
    issued_at: str | None = None  # UTC ISO-8601; generated when omitted
    context_fingerprint: str | None = None  # derived; supplied value verified

    @property
    def permissions(self) -> frozenset[str]:
        """DERIVED convenience expansion of roles (never an authority)."""
        expanded: set[str] = set()
        for role in self.roles:
            expanded |= ROLE_PERMISSIONS.get(role, frozenset())
        return frozenset(expanded)

    def __post_init__(self) -> None:
        validate_tenant_id(self.tenant_id)

        if not isinstance(self.principal_id, str) or not self.principal_id:
            raise SecurityContextError("missing_principal")

        if self.principal_type not in VALID_PRINCIPAL_TYPES:
            raise SecurityContextError("invalid_security_context")

        roles = _validate_roles(self.roles)
        object.__setattr__(self, "roles", roles)

        if self.authentication not in VALID_AUTHENTICATION:
            raise SecurityContextError("invalid_security_context")
        if (
            self.authentication == AUTH_TEST_OVERRIDE
            and os.environ.get(TEST_OVERRIDE_ENV) != "1"
        ):
            raise SecurityContextError("test_override_disabled")

        request_id = self.request_id
        if request_id is None:
            request_id = ""
        if not isinstance(request_id, str):
            raise SecurityContextError("invalid_security_context")
        object.__setattr__(self, "request_id", request_id)

        issued_at = self.issued_at
        if issued_at is None:
            issued_at = datetime.now(timezone.utc).isoformat()
        if not isinstance(issued_at, str):
            raise SecurityContextError("invalid_security_context")
        try:
            issued_at = normalize_issued_at(issued_at)
        except (TypeError, ValueError):
            raise SecurityContextError("invalid_security_context") from None
        object.__setattr__(self, "issued_at", issued_at)

        fingerprint = compute_context_fingerprint(
            tenant_id=self.tenant_id,
            principal_id=self.principal_id,
            principal_type=self.principal_type,
            roles=roles,
            request_id=request_id,
            authentication=self.authentication,
            issued_at=issued_at,
        )
        if (
            self.context_fingerprint is not None
            and self.context_fingerprint != fingerprint
        ):
            raise FingerprintMismatchError()
        object.__setattr__(self, "context_fingerprint", fingerprint)
