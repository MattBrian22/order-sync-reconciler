"""Runs nine synthetic scenarios end to end, then reconciles and repairs.

    python -m ordersync.demo
"""

from dataclasses import dataclass, field

from .checkout import charge_key, pay_order
from .erp import MockERP
from .payments import MockPaymentProvider
from .reconcile import format_report, reconcile
from .repair import apply_repairs, plan_repairs
from .store import connect, create_order
from .sync import SyncWorker
from .webhooks import receive_webhook

SCENARIOS = {
    "ORD-001": ("Happy path", 4999),
    "ORD-002": ("Double charge: payment retried without an idempotency key", 2500),
    "ORD-003": ("Payment retried WITH an idempotency key", 2500),
    "ORD-004": ("Payment webhook never delivered", 1299),
    "ORD-005": ("Same webhook delivered twice", 7500),
    "ORD-006": ("Charged a stale price (2000p vs 2500p)", 2500),
    "ORD-007": ("ERP down: invoice retries until dead-lettered", 3200),
    "ORD-008": ("ERP timed out after writing (lost acknowledgement)", 1800),
    "ORD-009": ("Refunded after sync, credit note fails in the ERP", 6000),
}


@dataclass
class World:
    conn: object
    provider: MockPaymentProvider
    erp: MockERP
    worker: SyncWorker
    log: list[str] = field(default_factory=list)


def build_world() -> World:
    conn = connect()
    provider = MockPaymentProvider()
    erp = MockERP()
    world = World(conn, provider, erp, SyncWorker(conn, erp, max_attempts=5, base_delay=2))

    for order_id, (_, amount) in SCENARIOS.items():
        create_order(conn, order_id, amount)

    # Payments
    pay_order(conn, provider, "ORD-001")
    pay_order(conn, provider, "ORD-002", use_idempotency_key=False)
    pay_order(conn, provider, "ORD-002", use_idempotency_key=False)  # client retried the request
    pay_order(conn, provider, "ORD-003")
    pay_order(conn, provider, "ORD-003")                              # same retry, but with a key
    pay_order(conn, provider, "ORD-004")
    pay_order(conn, provider, "ORD-005")
    provider.create_charge("ORD-006", 2000, idempotency_key=charge_key("ORD-006"))
    for oid in ("ORD-007", "ORD-008", "ORD-009"):
        pay_order(conn, provider, oid)

    # ERP failure plans
    erp.plan_failures("ORD-007", "create_invoice", ["error"] * 10)
    erp.plan_failures("ORD-008", "create_invoice", ["timeout_after_write"])
    erp.plan_failures("ORD-009", "create_credit_note", ["error"] * 10)

    # Deliver webhooks: drop ORD-004's, deliver ORD-005's twice
    delivery_time = 0
    dropped = {e["id"] for e in provider.events if e["order_id"] == "ORD-004"}
    for event in list(provider.events):
        if event["id"] in dropped:
            world.log.append(f"{event['order_id']}: {event['id']} lost in transit")
            continue
        times = 2 if event["order_id"] == "ORD-005" else 1
        for _ in range(times):
            body, header = provider.signed_delivery(event, delivery_time)
            result = receive_webhook(conn, body, header, provider.webhook_secret, delivery_time)
            world.log.append(f"{event['order_id']}: {event['id']} {event['type']} -> {result}")

    # Simulate an incoming forgery without adding it to the provider's event log.
    forged_event = {**provider.events[0], "id": "evt_forged", "charge_id": "ch_forged"}
    other_provider = MockPaymentProvider(webhook_secret="wrong_secret")
    body, header = other_provider.signed_delivery(forged_event, delivery_time)
    result = receive_webhook(conn, body, header, provider.webhook_secret, delivery_time)
    world.log.append(f"{forged_event['id']} {forged_event['type']} -> {result}")

    now = world.worker.run_until_idle(start=0)

    # Refund ORD-009 after it has synced
    provider.refund(conn.execute("SELECT charge_id FROM orders WHERE id = 'ORD-009'").fetchone()[0])
    refund_event = provider.events[-1]
    body, header = provider.signed_delivery(refund_event, now + 1)
    result = receive_webhook(conn, body, header, provider.webhook_secret, now + 1)
    world.log.append(f"ORD-009: {refund_event['id']} {refund_event['type']} -> {result}")
    world.worker.run_until_idle(start=now + 1)
    return world


def summary(world: World) -> str:
    rows = world.conn.execute("SELECT id, status, amount_pence FROM orders ORDER BY id").fetchall()
    out = ["Order          Status     Amount   Charges  ERP invoice  Scenario"]
    for r in rows:
        charges = len(world.provider.charges_for(r["id"]))
        inv = "yes" if r["id"] in world.erp.invoices else "no"
        out.append(f"{r['id']:<14} {r['status']:<10} {r['amount_pence']:>6}p  {charges:>7}  {inv:>11}  "
                   f"{SCENARIOS[r['id']][0]}")
    return "\n".join(out)


def main() -> None:
    world = build_world()
    print("== Webhook delivery ==")
    print("\n".join(world.log))
    print(f"\nERP calls made: {world.erp.calls} (invoices: {len(world.erp.invoices)})")
    print("\n== State after sync ==")
    print(summary(world))

    findings = reconcile(world.conn, world.provider, world.erp)
    print("\n== " + format_report(findings).replace("\n", "\n", 1))

    plan = plan_repairs(findings)
    print("\n== Repair plan (dry run) ==")
    print("\n".join(apply_repairs(world.conn, world.provider, plan, dry_run=True)))

    print("\n== ERP fixed; applying safe repairs only ==")
    world.erp.clear_failures()
    print("\n".join(apply_repairs(world.conn, world.provider, plan, dry_run=False, approved=False)))
    world.worker.run_until_idle(start=1000)

    remaining = reconcile(world.conn, world.provider, world.erp)
    print("\n== After safe repairs: what still needs a human ==")
    print(format_report(remaining))


if __name__ == "__main__":
    main()
