from atlas_eval.store import EvaluationStore


def test_event_trace_survives_store_reopen(tmp_path):
    path = tmp_path / "trace.sqlite3"
    first = EvaluationStore(path)
    first.append_event({
        "run_id": "run-1",
        "tenant_id": "tenant-a",
        "event_type": "step_completed",
        "occurred_at": "2026-12-10T00:00:00+00:00",
        "step_id": "load_order",
        "metadata": {"attempt": 1},
    })

    reopened = EvaluationStore(path)
    events = reopened.events_for_run("run-1")
    assert len(events) == 1
    assert events[0]["tenant_id"] == "tenant-a"
    assert events[0]["event_type"] == "step_completed"
    assert events[0]["step_id"] == "load_order"
    assert '"attempt": 1' in events[0]["metadata_json"]
