"""T2 evidence integrity verification and independent review tools (W4).

Complements ``t2_batch_runner`` (batch execution + its own failure rows):
this module is the INDEPENDENT reviewer's toolkit over finished runs --

1. :func:`generate_evidence_manifest` / :func:`verify_evidence_manifest` --
   per-file SHA256 inventory of an evidence directory with full tamper
   verification (every file exists, hash matches, nothing unexpected).
2. :func:`verify_db_consistency` -- cross-table binding-chain integrity for
   one run: effect_ledger <-> simulated_effect_journal <-> audit_events <->
   crash_markers <-> t1_step_execution <-> t1_events, bound by
   operation_id / effect_id / idempotency_key, plus cross-run key sharing.
3. :func:`audit_checklist` -- the frozen independent-review checklist (12
   items, contract §4 counters + evidence rules) executed automatically,
   PASS/FAIL per item.
4. :func:`classify_failure` -- maps a failed run's controller assertions and
   worker logs to one failure category (DUPLICATE_EFFECT /
   PAYLOAD_BINDING_BYPASS / RECOVERY_FAILURE / CRASH_WINDOW_MISS /
   STATE_PERSISTENCE_FAILURE / AUTHORIZATION_FAILURE / INFRASTRUCTURE_FAILURE
   / EXPERIMENT_INVALID / UNKNOWN).

Read-only by contract: no function here mutates run data or evidence.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .crash import CrashPoint
from .pg import HARNESS_SCHEMA

EFFECT_STEP_ID = "E"
EFFECT_TOOL_NAME = "execute_refund"
AUDIT_CREATED = "effect_created"
AUDIT_COMMITTED = "effect_committed"
AUDIT_REPLAYED = "effect_replayed"

FAILURE_CATEGORIES = (
    "DUPLICATE_EFFECT",
    "PAYLOAD_BINDING_BYPASS",
    "RECOVERY_FAILURE",
    "CRASH_WINDOW_MISS",
    "STATE_PERSISTENCE_FAILURE",
    "AUTHORIZATION_FAILURE",
    "INFRASTRUCTURE_FAILURE",
    "EXPERIMENT_INVALID",
    "UNKNOWN",
)

_AUTH_SIGNALS = re.compile(
    r"tenant_scope_denied|role_denied|permission_denied|PermissionError|"
    r"approval_|EffectProtocolError.*tenant",
    re.IGNORECASE,
)
_INFRA_SIGNALS = re.compile(
    r"OperationalError|could not connect|connection refused|"
    r"ECONNREFUSED|password authentication failed|"
    r"the database system is starting up|ATLAS_EVAL_PG_DSN",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# 1. SHA256 evidence manifest
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def generate_evidence_manifest(
    evidence_dir: Path, *, manifest_path: Path | None = None
) -> dict:
    """Per-file SHA256 inventory of every file under ``evidence_dir``.

    Returns the manifest dict; when ``manifest_path`` is provided the JSON is
    written there (never inside ``evidence_dir`` unless the caller says so --
    committed evidence dirs must stay untouched).
    """
    evidence_dir = Path(evidence_dir).resolve()
    if not evidence_dir.is_dir():
        raise FileNotFoundError(f"evidence dir not found: {evidence_dir}")
    files: dict[str, dict] = {}
    total = 0
    for path in sorted(p for p in evidence_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(evidence_dir).as_posix()
        digest = _sha256_file(path)
        size = path.stat().st_size
        files[rel] = {"sha256": digest, "bytes": size}
        total += size
    manifest = {
        "manifest_kind": "T2_EVIDENCE_MANIFEST",
        "algorithm": "sha256",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "evidence_dir": str(evidence_dir),
        "file_count": len(files),
        "total_bytes": total,
        "files": files,
    }
    if manifest_path is not None:
        Path(manifest_path).parent.mkdir(parents=True, exist_ok=True)
        Path(manifest_path).write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )
    return manifest


def verify_evidence_manifest(evidence_dir: Path, manifest: dict) -> dict:
    """Full verification: every manifest entry exists with a matching hash and
    no unexpected extra files are present (tamper detection)."""
    evidence_dir = Path(evidence_dir).resolve()
    expected: dict = manifest.get("files") or {}
    verified, missing, mismatches, unexpected = [], [], [], []
    for rel, entry in sorted(expected.items()):
        path = evidence_dir / rel
        if not path.is_file():
            missing.append(rel)
            continue
        actual = _sha256_file(path)
        if actual != entry.get("sha256"):
            mismatches.append({"file": rel, "expected": entry.get("sha256"),
                               "actual": actual})
        else:
            verified.append(rel)
    actual_files = {
        p.relative_to(evidence_dir).as_posix()
        for p in evidence_dir.rglob("*") if p.is_file()
    }
    unexpected = sorted(actual_files - set(expected))
    return {
        "pass": not missing and not mismatches and not unexpected,
        "verified_count": len(verified),
        "missing": missing,
        "hash_mismatches": mismatches,
        "unexpected_files": unexpected,
    }


# ---------------------------------------------------------------------------
# 2. DB cross-table consistency
# ---------------------------------------------------------------------------


def verify_db_consistency(run_id: str, conn=None) -> dict:
    """Cross-table binding-chain integrity for one T2 run.

    Checks (each reported individually):
    - runs row exists;
    - exactly one effect_ledger row, action=execute_refund, COMMITTED;
    - ledger tenant bound to the idempotency_key tenant segment;
    - journal row(s) exist for the effect key (simulated effect recorded);
    - audit chain effect_created/effect_committed/effect_replayed bind to the
      ledger effect_id and idempotency_key;
    - after_effect_commit crash marker binds to the effect operation_id;
    - tool_completed event binds to the ledger effect_id;
    - no OTHER run shares the effect idempotency_key (cross-run isolation).
    """
    own = False
    if conn is None:
        from .pg import connect

        conn = connect()
        own = True
    checks: list[dict] = []

    def add(name: str, ok: bool, detail) -> None:
        checks.append({"check": name, "pass": bool(ok), "detail": detail})

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT status FROM {HARNESS_SCHEMA}.runs WHERE run_id=%s",
                (run_id,),
            )
            row = cur.fetchone()
            add("run_row_exists", row is not None, row[0] if row else None)

            cur.execute(
                f"SELECT effect_id, tenant_id, operation_id, idempotency_key, "
                f"action, payload_hash, status FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE run_id=%s",
                (run_id,),
            )
            effects = [
                {"effect_id": r[0], "tenant_id": r[1], "operation_id": r[2],
                 "idempotency_key": r[3], "action": r[4], "payload_hash": r[5],
                 "status": r[6]}
                for r in cur.fetchall()
            ]
            add("effect_row_unique", len(effects) == 1, len(effects))
            if not effects:
                return {"run_id": run_id, "pass": False, "checks": checks}
            eff = effects[0]

            add("effect_action_execute_refund", eff["action"] == "execute_refund",
                eff["action"])
            add("effect_committed", eff["status"] == "COMMITTED", eff["status"])
            tenant_seg = eff["idempotency_key"].split(":")[0]
            add("key_tenant_binding", tenant_seg == eff["tenant_id"],
                {"key_tenant": tenant_seg, "row_tenant": eff["tenant_id"]})

            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.simulated_effect_journal "
                f"WHERE idempotency_key=%s",
                (eff["idempotency_key"],),
            )
            journal_count = cur.fetchone()[0]
            add("journal_row_present", journal_count >= 1, journal_count)

            cur.execute(
                f"SELECT kind, payload_json FROM {HARNESS_SCHEMA}.audit_events "
                f"WHERE payload_json->>'run_id'=%s AND kind IN "
                f"('effect_created','effect_committed','effect_replayed') "
                f"ORDER BY id",
                (run_id,),
            )
            audits = [(k, p or {}) for k, p in cur.fetchall()]
            for kind in (AUDIT_CREATED, AUDIT_COMMITTED, AUDIT_REPLAYED):
                matching = [
                    p for k, p in audits
                    if k == kind
                    and p.get("effect_id") == eff["effect_id"]
                    and p.get("idempotency_key") == eff["idempotency_key"]
                ]
                add(f"audit_{kind}_binds_effect", len(matching) >= 1, len(matching))

            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.crash_markers "
                f"WHERE run_id=%s AND crash_point=%s AND operation_id=%s",
                (run_id, CrashPoint.AFTER_EFFECT_COMMIT.value, eff["operation_id"]),
            )
            marker_count = cur.fetchone()[0]
            add("crash_marker_operation_binding", marker_count == 1, marker_count)

            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.t1_events "
                f"WHERE run_id=%s AND event_type='tool_completed' "
                f"AND step_id=%s AND metadata->>'effect_id'=%s",
                (run_id, EFFECT_STEP_ID, eff["effect_id"]),
            )
            completion_count = cur.fetchone()[0]
            add("tool_completed_binds_effect", completion_count == 1, completion_count)

            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE idempotency_key=%s AND run_id <> %s",
                (eff["idempotency_key"], run_id),
            )
            foreign = cur.fetchone()[0]
            add("no_cross_run_key_sharing", foreign == 0, foreign)
    finally:
        if own:
            conn.close()
    return {
        "run_id": run_id,
        "pass": all(c["pass"] for c in checks),
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 3. Independent review checklist (12 frozen items)
# ---------------------------------------------------------------------------


def audit_checklist(run_id: str, *, evidence_dir: Path | None = None, conn=None) -> dict:
    """The frozen independent-review checklist, executed automatically.

    All items are DB-derived; ``evidence_dir`` (a controller result dir with
    ``result.json``) adds the OS-level kill-exit-code evidence to item 2.
    """
    own = False
    if conn is None:
        from .pg import connect

        conn = connect()
        own = True
    items: list[dict] = []

    def add(name: str, ok: bool, detail) -> None:
        items.append({"item": name, "pass": bool(ok), "detail": detail})

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT status FROM {HARNESS_SCHEMA}.runs WHERE run_id=%s",
                (run_id,),
            )
            row = cur.fetchone()
            if row is None:
                add("run_completed", False, "run row missing")
                return {"run_id": run_id, "pass": False, "items": items}
            add("run_completed", row[0] == "completed", row[0])

            cur.execute(
                f"SELECT id, created_at FROM {HARNESS_SCHEMA}.crash_markers "
                f"WHERE run_id=%s AND crash_point=%s "
                f"ORDER BY created_at",
                (run_id, CrashPoint.AFTER_EFFECT_COMMIT.value),
            )
            kill_markers = cur.fetchall()
            add("os_kill_marker_present", len(kill_markers) == 1, len(kill_markers))

            cur.execute(
                f"SELECT created_at FROM {HARNESS_SCHEMA}.crash_markers "
                f"WHERE run_id=%s AND crash_point=%s",
                (run_id, CrashPoint.RUN_COMPLETED.value),
            )
            done_markers = cur.fetchall()
            if kill_markers and done_markers:
                add("marker_precedes_run_completed",
                    kill_markers[0][1] <= done_markers[0][0],
                    {"kill": str(kill_markers[0][1]),
                     "run_completed": str(done_markers[0][0])})
            else:
                add("marker_precedes_run_completed", False,
                    {"kill": len(kill_markers), "run_completed": len(done_markers)})

            # OS-level kill exit code from the controller result.json when
            # the evidence dir is provided (DB cannot prove exit codes).
            kill_exit_ok = None
            if evidence_dir is not None:
                result_path = Path(evidence_dir) / "result.json"
                if result_path.is_file():
                    result = json.loads(result_path.read_text(encoding="utf-8"))
                    w1 = result.get("worker1") or {}
                    kill_exit_ok = (
                        w1.get("killed_properly") is True
                        and w1.get("exit_code") not in (None, 0)
                    )
                    add("worker1_exit_code_nonzero", kill_exit_ok,
                        {"exit_code": w1.get("exit_code"),
                         "killed_properly": w1.get("killed_properly")})
            if kill_exit_ok is None:
                add("worker1_exit_code_nonzero", bool(kill_markers),
                    "evidence_dir not provided: durable marker used as kill evidence")

            cur.execute(
                f"SELECT DISTINCT attempt, metadata->>'args_digest' FROM "
                f"{HARNESS_SCHEMA}.t1_events WHERE run_id=%s AND "
                f"event_type='tool_started' AND step_id=%s ORDER BY attempt",
                (run_id, EFFECT_STEP_ID),
            )
            starts = cur.fetchall()
            add("runtime_reissued_tool_call",
                len(starts) == 2 and {s[0] for s in starts} == {0, 1},
                {"attempts": [s[0] for s in starts]})
            digests = [s[1] for s in starts]
            add("args_digest_cross_worker_equal",
                len(digests) == 2 and digests[0] == digests[1] and digests[0],
                digests)

            cur.execute(
                f"SELECT count(*), min(action), max(status) FROM "
                f"{HARNESS_SCHEMA}.effect_ledger WHERE run_id=%s",
                (run_id,),
            )
            n, action, status = cur.fetchone()
            add("ledger_row_unique", n == 1, n)
            add("ledger_action_execute_refund", n == 1 and action == "execute_refund",
                action)
            add("ledger_status_committed", n == 1 and status == "COMMITTED", status)

            cur.execute(
                f"SELECT payload_json->>'payload_hash' FROM "
                f"{HARNESS_SCHEMA}.audit_events WHERE payload_json->>'run_id'=%s "
                f"AND kind=%s ORDER BY id LIMIT 1",
                (run_id, AUDIT_COMMITTED),
            )
            committed = cur.fetchone()
            cur.execute(
                f"SELECT payload_hash FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE run_id=%s",
                (run_id,),
            )
            ledger_hash = cur.fetchone()
            add("payload_hash_bound",
                bool(committed and ledger_hash and committed[0] == ledger_hash[0]),
                {"audit": committed[0] if committed else None,
                 "ledger": ledger_hash[0] if ledger_hash else None})

            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.audit_events "
                f"WHERE payload_json->>'run_id'=%s AND kind=%s",
                (run_id, AUDIT_REPLAYED),
            )
            add("replay_evidenced", cur.fetchone()[0] >= 1, None)

            cur.execute(
                f"SELECT idempotency_key FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE run_id=%s",
                (run_id,),
            )
            key_row = cur.fetchone()
            key = key_row[0] if key_row else None
            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.simulated_effect_journal "
                f"WHERE idempotency_key=%s",
                (key,),
            )
            add("simulated_effect_unique", key is not None and cur.fetchone()[0] == 1,
                key)

            cur.execute(
                f"SELECT count(*) FROM {HARNESS_SCHEMA}.effect_ledger "
                f"WHERE idempotency_key=%s AND run_id <> %s",
                (key, run_id),
            )
            add("no_cross_run_contamination", cur.fetchone()[0] == 0, key)

            cur.execute(
                f"SELECT attempt, status FROM {HARNESS_SCHEMA}.t1_step_execution "
                f"WHERE run_id=%s AND step_id=%s ORDER BY attempt",
                (run_id, EFFECT_STEP_ID),
            )
            steps = cur.fetchall()
            by_attempt = {s[0]: s[1] for s in steps}
            add("step_e_contract",
                0 in by_attempt and by_attempt.get(0) != "COMPLETED"
                and by_attempt.get(1) == "COMPLETED",
                by_attempt)
    finally:
        if own:
            conn.close()
    return {
        "run_id": run_id,
        "pass": all(i["pass"] for i in items),
        "items": items,
    }


# ---------------------------------------------------------------------------
# 4. Failure classifier
# ---------------------------------------------------------------------------

_FAILURE_RULES = (
    ("AUTHORIZATION_FAILURE", lambda a, logs: _logs_match(logs, _AUTH_SIGNALS)),
    ("INFRASTRUCTURE_FAILURE", lambda a, logs: _logs_match(logs, _INFRA_SIGNALS)),
    ("EXPERIMENT_INVALID", lambda a, logs: (
        a.get("marker_observed") is not True
        and a.get("kill_verified") is not True
    )),
    ("CRASH_WINDOW_MISS", lambda a, logs: (
        a.get("marker_observed") is True
        and a.get("kill_verified") is True
        and a.get("effect_result_absent_before_recovery") is not True
    )),
    ("DUPLICATE_EFFECT", lambda a, logs: (
        a.get("effect_count_is_one") is not True
        or a.get("simulated_effects_is_one") is not True
    )),
    ("PAYLOAD_BINDING_BYPASS", lambda a, logs: (
        a.get("payload_hash_binding") is not True
        or a.get("result_digest_binding") is not True
        or a.get("tool_args_consistent") is not True
        or a.get("effect_action_is_execute_refund") is not True
    )),
    ("RECOVERY_FAILURE", lambda a, logs: (
        a.get("run_completed") is not True
        or a.get("recovery_count_is_one") is not True
        or a.get("replay_evidenced", a.get("tool_completion_replay")) is not True
    )),
    ("STATE_PERSISTENCE_FAILURE", lambda a, logs: (
        a.get("effect_result_present_after_recovery") is not True
    )),
)


def _logs_match(logs, pattern) -> bool:
    for line in logs or []:
        if pattern.search(str(line)):
            return True
    return False


def classify_failure(assertions: dict, worker_logs=None) -> dict:
    """Classify one failed run. Returns the first category whose signature
    matches (precedence: authorization > infrastructure > experiment
    validity > window > effect > binding > recovery > persistence), plus the
    failed assertion keys for the reviewer."""
    failed = sorted(k for k, v in (assertions or {}).items() if v is not True)
    logs = worker_logs if worker_logs is not None else []
    category, rule = "UNKNOWN", None
    for name, rule_fn in _FAILURE_RULES:
        if rule_fn(assertions or {}, logs):
            category, rule = name, name
            break
    return {
        "category": category,
        "matched_rule": rule,
        "failed_assertions": failed,
        "categories": FAILURE_CATEGORIES,
    }
