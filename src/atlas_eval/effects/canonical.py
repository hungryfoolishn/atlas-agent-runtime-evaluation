"""Canonical payload serialization and hashing for the Effect Protocol V1.

This module is the ONLY implementation of the effect-protocol payload hash.
Every Effect Ledger path (EffectService, EffectLedger, reconciliation,
auditing) must call :func:`canonical_payload_hash` from
``atlas_eval.effects`` (re-exported here).

Frozen serialization contract (see docs/t2/T2_EFFECT_PROTOCOL_V1.md):

- Encoding: UTF-8, non-ASCII characters are NOT escaped
  (``ensure_ascii=False``).
- Object keys: strings only, sorted by Unicode code point.
- Separators: compact ``(",", ":")`` (no whitespace).
- NaN / +Inf / -Inf are rejected (never serialized).
- ``int`` and ``float`` are DIFFERENT semantics: 120 hashes differently
  from 120.0. Callers must normalize numeric types before hashing.
- ``bool`` is distinct from ``int`` (``true`` vs ``1``).
- ``-0.0`` is preserved and distinct from ``0.0``.
- ``Decimal``, ``datetime``, ``UUID``, ``Enum``, ``bytes``, ``set``,
  ``tuple`` and any other type are REJECTED with TypeError. There is no
  silent conversion of unknown types.
- Accepted types: None, bool, int, float (finite), str, list, dict
  (str keys only).
- Hash: SHA-256 over the UTF-8 encoded canonical JSON string, lowercase
  hexdigest.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

__all__ = ["canonical_json", "canonical_payload_hash"]

_JSON_KWARGS = {
    "sort_keys": True,
    "ensure_ascii": False,
    "separators": (",", ":"),
    "allow_nan": False,
}

_MAX_DEPTH = 128


def _validate_canonical(value: Any, _depth: int = 0) -> None:
    """Reject anything outside the frozen canonical type set."""
    if _depth > _MAX_DEPTH:
        raise ValueError("canonical payload nesting exceeds 128 levels")
    if value is None or value is True or value is False:
        return
    if isinstance(value, int):  # non-bool int
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(
                "NaN and Infinity are not canonically serializable"
            )
        return
    if isinstance(value, str):
        return
    if isinstance(value, list):
        for item in value:
            _validate_canonical(item, _depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(
                    f"canonical dict keys must be str, got {type(key).__name__}"
                )
            _validate_canonical(item, _depth + 1)
        return
    raise TypeError(
        f"unsupported canonical payload type: {type(value).__name__} "
        "(no silent conversion; normalize to str/int/float/bool/None first)"
    )


def canonical_json(payload: Any) -> str:
    """Return the frozen canonical JSON string for *payload*.

    Raises TypeError for unsupported types and ValueError for non-finite
    floats. Never mutates the input.
    """
    _validate_canonical(payload)
    return json.dumps(payload, **_JSON_KWARGS)


def canonical_payload_hash(payload: Any) -> str:
    """SHA-256 hexdigest of the UTF-8 encoded canonical JSON string."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
