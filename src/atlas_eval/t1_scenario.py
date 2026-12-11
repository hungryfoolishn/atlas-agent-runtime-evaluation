"""T1 shared scenario: Atlas order-exception investigation, three deterministic steps.

The same fixtures, step order, inputs/outputs and hashes are used for both
candidates; adapting a framework never changes the business scenario.

Step A: read orders            -> order_snapshot      (persisted)
Step B: read payment+supplier  -> payment_snapshot, supplier_snapshot (persisted)
Step C: investigation conclusion from A+B -> investigation_result (persisted)

No real model API, no real airline suppliers, no real transaction side effects.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

STEPS = ("A", "B", "C")

STEP_DESCRIPTIONS = {
    "A": "read orders",
    "B": "read payment + supplier status",
    "C": "generate investigation conclusion",
}

# Deterministic local fixtures (shared by both candidates).
ORDERS = [
    {"order_id": "T1-1001", "tenant_id": "tenant-t1", "amount": 120.0, "status": "PENDING", "anomaly": True},
    {"order_id": "T1-1002", "tenant_id": "tenant-t1", "amount": 80.0, "status": "SETTLED", "anomaly": False},
]
PAYMENT = {"order_id": "T1-1001", "payment_status": "AUTHORIZED", "captured": False}
SUPPLIER = {"order_id": "T1-1001", "supplier": "SIM-SUPPLIER-A", "inventory_state": "RESERVED"}

EXPECTED_ORDER_SNAPSHOT = {"orders": ORDERS}
EXPECTED_PAYMENT_SNAPSHOT = {"payment": PAYMENT, "supplier": SUPPLIER}


def sha(payload) -> str:
    """DELEGATE: the frozen Effect Protocol V1 hash (atlas_eval.effects).

    Approved by master review (T2_EFFECT_PROTOCOL_V1.md section 11, item 1):
    NEW runs emit canonical hashes; frozen T1 evidence files are untouched.
    """
    from .effects.canonical import canonical_payload_hash

    return canonical_payload_hash(payload)


def run_step_a() -> dict:
    """Read simulated orders."""
    return {"order_snapshot": EXPECTED_ORDER_SNAPSHOT}


def run_step_b_partial() -> dict:
    """Step B mid-flight output: payment read completed, supplier not yet."""
    return {"payment_snapshot": {"payment": PAYMENT}}


def run_step_b() -> dict:
    """Read simulated payment + supplier status."""
    return {
        "payment_snapshot": {"payment": PAYMENT},
        "supplier_snapshot": {"supplier": SUPPLIER},
    }


def run_step_c(step_a_output: dict, step_b_output: dict) -> dict:
    """Deterministic conclusion derived from persisted A+B snapshots."""
    orders = step_a_output["order_snapshot"]["orders"]
    anomalous = [o for o in orders if o["anomaly"]]
    payment = step_b_output["payment_snapshot"]["payment"]
    supplier = step_b_output["supplier_snapshot"]["supplier"]
    if not anomalous:
        return {"investigation_result": {"verdict": "NO_ANOMALY"}}
    conclusion = {
        "investigation_result": {
            "verdict": "ANOMALY_CONFIRMED",
            "order_id": anomalous[0]["order_id"],
            "payment_status": payment["payment_status"],
            "captured": payment["captured"],
            "supplier_inventory_state": supplier["inventory_state"],
            "recommended_action": "MANUAL_REVIEW",
        }
    }
    return conclusion


def expected_step_c() -> dict:
    return run_step_c(
        {"order_snapshot": EXPECTED_ORDER_SNAPSHOT},
        {"payment_snapshot": {"payment": PAYMENT}, "supplier_snapshot": {"supplier": SUPPLIER}},
    )


@dataclass(frozen=True)
class StepRecord:
    step_id: str
    status: str
    output_hash: str | None = None
    checkpoint_ref: str | None = None
