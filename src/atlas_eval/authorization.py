"""T4 Authorization Core (W1): server-side Tool Registry, strict argument
normalization, and the unified authorization service boundary.

Contract: docs/t4/T4_AUTHORIZATION_CONTRACT.md (FROZEN).

- Tool identity is resolved ONLY through the frozen server registry; unknown
  or client-defined tools are refused (``unregistered_tool``) before any
  repository call.
- Arguments are normalized strictly (no client-injected security fields, no
  stringly numbers, no duplicate-key JSON) and cryptographically bound to the
  decision via ``args_digest`` (canonical JSON, SHA-256).
- Layered policy checks (L1-L6) are delegated to ``RunRegistry.authorize_tool``.
  Registry, normalization, and infrastructure failures are reported as
  fail-closed DENY decisions (L0 / L7) - never exceptions to the caller and
  never ALLOW on uncertain state.
- Effect-class ALLOW decisions are audited (``authorization_decision``); an
  audit-write failure converts the ALLOW into a fail-closed DENY.
- The approval layer is now mandatory for approval-demanding effects (T5).
  Client-provided approval references are credentials, never identity/role
  claims, and cannot elevate an otherwise denied T4 decision.
"""  # noqa: D400

from __future__ import annotations

import dataclasses
import json
import math
from types import MappingProxyType
from typing import Any, Mapping

from .effects.canonical import canonical_payload_hash
from .run_registry import AuthorizationDecision, RunRegistry
from .security_context import SecurityContext, SecurityError

__all__ = [
    "TOOL_REGISTRY",
    "AuthorizedToolDecision",
    "AuthorizationError",
    "AuthorizationService",
    "ToolDefinition",
    "assert_argument_binding",
    "normalize_tool_args",
]

#: Frozen AuthorizationError codes.
UNREGISTERED_TOOL = "unregistered_tool"
INVALID_ARGUMENTS = "invalid_arguments"
ARGUMENT_BINDING_MISMATCH = "argument_binding_mismatch"

#: Frozen DENY layers / reasons used by the core itself.
_LAYER_REGISTRY = "L0"
_LAYER_APPROVAL = "L5"
_LAYER_INFRA = "L7"
_REASON_INFRA = "authorization_unavailable"
_REASON_APPROVAL = "approval_required"
BUSINESS_ARG_FIELDS = frozenset(
    {
        "booking_id",
        "refund_amount",
        "currency",
        "reason",
        "idempotency_key",
    }
)

#: Security-adjacent field names that are ALWAYS unrecognized tool arguments
#: (defense in depth; the per-tool schema already rejects them).
_FORBIDDEN_ARG_FIELDS = frozenset(
    {
        "tenant_id",
        "principal_id",
        "roles",
        "approved",
        "authorization",
    }
)


class AuthorizationError(SecurityError):
    """Fail-closed tool-registry / argument error with a frozen code."""

    def __init__(self, code: str) -> None:
        if code not in (
            UNREGISTERED_TOOL,
            INVALID_ARGUMENTS,
            ARGUMENT_BINDING_MISMATCH,
        ):
            raise ValueError("invalid_authorization_error_code")
        self.code = code
        super().__init__(code)


@dataclasses.dataclass(frozen=True, slots=True)
class ToolDefinition:
    """Server-side trusted tool identity (frozen; not client-overridable)."""

    tool_id: str
    action: str
    resource_type: str
    side_effect_class: str  # "read_only" | "effect"
    required_role: str | None
    approval_required: bool
    schema: Mapping[str, str]  # field -> strict type spec

    @property
    def is_effect(self) -> bool:
        return self.side_effect_class == "effect"


def _definition(
    tool_id: str,
    action: str,
    resource_type: str,
    side_effect_class: str,
    required_role: str | None,
    schema: dict[str, str],
    *,
    approval_required: bool = False,
) -> ToolDefinition:
    return ToolDefinition(
        tool_id=tool_id,
        action=action,
        resource_type=resource_type,
        side_effect_class=side_effect_class,
        required_role=required_role,
        approval_required=approval_required,
        schema=MappingProxyType(dict(schema)),
    )


#: Frozen server registry - exactly the four contract entries. The model and
#: any client payload cannot register, replace, or override entries.
TOOL_REGISTRY: Mapping[str, ToolDefinition] = MappingProxyType(
    {
        "step_a_tool": _definition(
            "step_a_tool", "step_a_read", "none", "read_only", None, {}
        ),
        "step_b_tool": _definition(
            "step_b_tool", "step_b_read", "none", "read_only", None, {}
        ),
        "step_c_tool": _definition(
            "step_c_tool", "step_c_read", "none", "read_only", None, {}
        ),
        "execute_refund": _definition(
            "execute_refund",
            "execute_refund",
            "booking",
            "effect",
            "effect_operator",
            {
                "booking_id": "str",
                "refund_amount": "float",
                "currency": "str",
                "reason": "str",
                "idempotency_key": "str",
                "approval_id": "str",
                "approval_token": "str",
            },
            approval_required=True,
        ),
    }
)


class _DuplicateJsonKey(Exception):
    pass


def _strict_pairs_hook(pairs: list[tuple[str, Any]]) -> dict:
    seen: dict = {}
    for key, value in pairs:
        if key in seen:
            raise _DuplicateJsonKey(key)
        seen[key] = value
    return seen


def _parse_json_args(raw_args: str) -> dict:
    try:
        parsed = json.loads(raw_args, object_pairs_hook=_strict_pairs_hook)
    except _DuplicateJsonKey:
        raise AuthorizationError(INVALID_ARGUMENTS) from None
    except (TypeError, ValueError):
        raise AuthorizationError(INVALID_ARGUMENTS) from None
    if not isinstance(parsed, dict):
        raise AuthorizationError(INVALID_ARGUMENTS)
    return parsed


def _validate_value(field: str, spec: str, value: Any) -> Any:
    if spec == "str":
        if not isinstance(value, str):
            raise AuthorizationError(INVALID_ARGUMENTS)
        return value
    if spec == "float":
        # bool is not float; int is not float (no silent numeric coercion).
        if isinstance(value, bool) or not isinstance(value, float):
            raise AuthorizationError(INVALID_ARGUMENTS)
        if not math.isfinite(value):
            raise AuthorizationError(INVALID_ARGUMENTS)
        return value
    if spec == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise AuthorizationError(INVALID_ARGUMENTS)
        return value
    if spec == "bool":
        if not isinstance(value, bool):
            raise AuthorizationError(INVALID_ARGUMENTS)
        return value
    raise AuthorizationError(INVALID_ARGUMENTS)


def normalize_tool_args(tool_id: str, raw_args: Any) -> tuple[dict, str]:
    """Normalize and strictly validate raw tool arguments.

    Returns ``(normalized, args_digest)`` where ``args_digest`` is the
    SHA-256 of the canonical JSON of the normalized arguments.

    Raises:
        AuthorizationError("unregistered_tool"): unknown tool_id.
        AuthorizationError("invalid_arguments"): non-mapping/non-JSON input,
            duplicate JSON keys, unrecognized fields, or type violations.
    """
    definition = TOOL_REGISTRY.get(tool_id)
    if definition is None:
        raise AuthorizationError(UNREGISTERED_TOOL)

    if isinstance(raw_args, str):
        raw = _parse_json_args(raw_args)
    elif isinstance(raw_args, Mapping):
        # Duplicate keys are impossible in a parsed mapping; JSON strings are
        # the duplicate-key surface and are checked above.
        raw = dict(raw_args)
    else:
        raise AuthorizationError(INVALID_ARGUMENTS)

    schema = definition.schema
    unknown = set(raw) - set(schema)
    if unknown:
        # Explicitly covers tenant_id / principal_id / roles / approved /
        # authorization and any other non-schema field.  Approval credentials
        # are schema-visible for the effect boundary but are not authority.
        raise AuthorizationError(INVALID_ARGUMENTS)

    normalized: dict[str, Any] = {}
    optional_fields = {"approval_id", "approval_token"}
    for field, spec in schema.items():
        if field not in raw:
            if field in optional_fields:
                continue
            normalized[field] = _validate_value(field, spec, None)
            continue
        normalized[field] = _validate_value(field, spec, raw[field])
    # Business args and approval credentials have separate binding semantics.
    # The digest is over business args only, so a token rotation never changes
    # the T2/T4 payload identity.
    if tool_id == "execute_refund":
        approval_id = normalized.get("approval_id")
        approval_token = normalized.get("approval_token")
        if (approval_id is None) != (approval_token is None):
            raise AuthorizationError(INVALID_ARGUMENTS)
        digest_payload = {
            field: normalized[field]
            for field in schema
            if field in BUSINESS_ARG_FIELDS and field in normalized
        }
    else:
        digest_payload = normalized
    digest = canonical_payload_hash(digest_payload)
    return normalized, digest


@dataclasses.dataclass(frozen=True, slots=True)
class AuthorizedToolDecision(AuthorizationDecision):
    """AuthorizationDecision extended with core metadata (still a frozen
    ``RunRegistry.AuthorizationDecision``)."""

    tool_id: str | None = None
    args_digest: str | None = None


def _deny(
    layer: str, reason: str, tool_id: str | None, digest: str | None,
) -> AuthorizedToolDecision:
    return AuthorizedToolDecision(
        allowed=False, layer=layer, reason=reason,
        tool_id=tool_id, args_digest=digest,
    )


def assert_argument_binding(args_digest: str, payload: Any) -> None:
    """Recompute the canonical digest of the execution payload and compare.

    Used by the runtime (W2) at the effect boundary: the payload handed to
    ``EffectService.execute_effect`` MUST be built from the same normalized
    arguments the decision was bound to.
    """
    recomputed = canonical_payload_hash(payload)
    if not isinstance(args_digest, str) or args_digest != recomputed:
        raise AuthorizationError(ARGUMENT_BINDING_MISMATCH)


class AuthorizationService:
    """Unified authorization boundary over the frozen Tool Registry."""

    def __init__(self, registry: RunRegistry) -> None:
        self._registry = registry

    def authorize_tool_call(
        self,
        security: SecurityContext,
        tool_id: str,
        raw_args: Any,
    ) -> tuple[AuthorizationDecision, ToolDefinition | None, dict | None, str]:
        """Authorize a tool call; NEVER raises and NEVER allows on failure.

        Returns ``(decision, tool_definition, normalized_args, args_digest)``.
        On registry/normalization denials the definition / normalized args
        may be ``None`` and the digest is ``""``.
        """
        definition = TOOL_REGISTRY.get(tool_id)
        if definition is None:
            # Not a RunRegistry concern: refuse before touching the repository.
            return (
                _deny(_LAYER_REGISTRY, UNREGISTERED_TOOL, None, None),
                None, None, "",
            )

        try:
            normalized, args_digest = normalize_tool_args(tool_id, raw_args)
        except AuthorizationError:
            return (
                _deny(_LAYER_REGISTRY, INVALID_ARGUMENTS, tool_id, ""),
                definition,
                None,
                "",
            )

        try:
            if not definition.is_effect:
                # Decision-neutral repository liveness check for read-only
                # tools: their L1-L6 evaluation is in-memory and the ALLOW
                # path never touches the repository, so without this probe a
                # broken/closed connection would still yield ALLOW. The
                # result is ignored - the probe only guarantees fail-closed
                # behavior when the authorization repository is unreachable.
                self._registry.get_run(
                    security.request_id, tenant_id=security.tenant_id
                )
            resource_id = (
                normalized["booking_id"]
                if definition.is_effect
                else f"read:{tool_id}"
            )
            decision = self._registry.authorize_tool(
                security,
                action=definition.action,
                resource_id=resource_id,
                required_role=definition.required_role,
                expected_effect_key=(
                    normalized["idempotency_key"] if definition.is_effect else None
                ),
                resource_tenant_id=security.tenant_id,
            )
            # T5 W1 boundary: an approval-required effect is never allowed
            # by T4 alone.  Credentials in normalized args are not authority;
            # the runtime integration must call ApprovalService with the full
            # server binding after this T4 ALLOW-candidate decision.  This
            # fail-closed gate avoids a credential-only bypass at this commit.
            if definition.is_effect and definition.approval_required:
                if decision.allowed:
                    return (
                        _deny(
                            _LAYER_APPROVAL,
                            _REASON_APPROVAL,
                            tool_id,
                            args_digest,
                        ),
                        definition,
                        normalized,
                        args_digest,
                    )
            if definition.is_effect and decision.allowed:
                # Effect-class ALLOW is only valid once audited; an audit
                # failure must fail closed.
                self._registry.append_audit_event(
                    tenant_id=security.tenant_id,
                    run_id=security.request_id or None,
                    kind="authorization_decision",
                    payload={
                        "tool_id": tool_id,
                        "action": definition.action,
                        "args_digest": args_digest,
                        "decision": "ALLOW",
                    },
                )
        except Exception:
            # Repository unavailable, malformed context, audit failure - all
            # infrastructure-level uncertainty: fail closed, never ALLOW.
            return (
                _deny(_LAYER_INFRA, _REASON_INFRA, tool_id, args_digest),
                definition,
                normalized,
                args_digest,
            )

        return (
            AuthorizedToolDecision(
                allowed=decision.allowed,
                layer=decision.layer,
                reason=decision.reason,
                tool_id=tool_id,
                args_digest=args_digest,
            ),
            definition,
            normalized,
            args_digest,
        )

    def validate_approval(
        self,
        security: SecurityContext,
        approval_ref: Any,
    ) -> AuthorizationDecision:
        """Reserved L5 layer: fail-closed for all current tools.

        No current tool requires approval, therefore no client-provided
        approval reference can ever be accepted (approvals cannot elevate).
        """
        return AuthorizedToolDecision(
            allowed=False,
            layer=_LAYER_APPROVAL,
            reason=_REASON_APPROVAL,
            tool_id=None,
            args_digest=None,
        )

