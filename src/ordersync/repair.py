"""Turning findings into repairs, safely.

A change to a live system is only made if it is:
- safe to repeat (idempotent), so running it twice cannot make things worse;
- shown first as a dry run;
- approved by a person when it moves money.
"""

import sqlite3
from dataclasses import dataclass, field

from .payments import MockPaymentProvider
from .reconcile import Finding
from .webhooks import handle_event


@dataclass
class RepairAction:
    order_id: str
    action: str             # requeue_outbox | replay_webhook | refund_charge | manual_review
    description: str
    needs_approval: bool
    params: dict = field(default_factory=dict)


def plan_repairs(findings: list[Finding]) -> list[RepairAction]:
    plan: list[RepairAction] = []
    for f in findings:
        if f.kind in ("PAID_NOT_IN_ERP", "REFUND_NOT_IN_ERP") and "dead" in f.detail:
            plan.append(RepairAction(
                f.order_id, "requeue_outbox",
                f"requeue dead {f.data['action']} (ERP de-duplicates, safe to repeat)",
                False, {"action": f.data["action"]}))
        elif f.kind == "MISSED_PAYMENT_WEBHOOK":
            plan.append(RepairAction(
                f.order_id, "replay_webhook",
                f"replay charge.succeeded for {f.data['charge_id']} (handler de-duplicates)",
                False, {"charge_id": f.data["charge_id"]}))
        elif f.kind == "DUPLICATE_CHARGE":
            for charge_id in f.data["refund"]:
                plan.append(RepairAction(
                    f.order_id, "refund_charge",
                    f"refund extra charge {charge_id} (moves money: needs approval)",
                    True, {"charge_id": charge_id}))
        else:
            plan.append(RepairAction(f.order_id, "manual_review", f"{f.kind}: {f.suggested_fix}", True))
    return plan


def apply_repairs(conn: sqlite3.Connection, provider: MockPaymentProvider,
                  plan: list[RepairAction], *, dry_run: bool = True,
                  approved: bool = False) -> list[str]:
    log: list[str] = []
    for a in plan:
        prefix = f"{a.order_id}: {a.action}"
        if dry_run:
            log.append(f"[dry run] {prefix} - {a.description}")
            continue
        if a.needs_approval and not approved:
            log.append(f"[skipped] {prefix} - needs human approval")
            continue
        if a.action == "requeue_outbox":
            with conn:
                cur = conn.execute(
                    "UPDATE outbox SET status = 'pending', attempts = 0, next_attempt_at = 0 "
                    "WHERE order_id = ? AND action = ? AND status = 'dead'",
                    (a.order_id, a.params["action"]))
            log.append(f"[applied] {prefix} - {cur.rowcount} item(s) requeued")
        elif a.action == "replay_webhook":
            results = [handle_event(conn, e) for e in
                       provider.events_for_charge(a.params["charge_id"], "charge.succeeded")]
            log.append(f"[applied] {prefix} - {', '.join(results) or 'no event found'}")
        elif a.action == "refund_charge":
            provider.refund(a.params["charge_id"])
            log.append(f"[applied] {prefix} - refunded {a.params['charge_id']}")
        else:
            log.append(f"[skipped] {prefix} - manual review")
    return log
