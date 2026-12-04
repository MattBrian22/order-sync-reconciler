"""Three-way reconciliation: store vs payment provider vs ERP.

Retries and idempotency prevent most problems; reconciliation finds the ones
that got through anyway. Each finding says what is wrong, the evidence, and
the suggested fix, so someone else can follow the reasoning.
"""

import sqlite3
from dataclasses import dataclass, field

from .erp import MockERP
from .models import OrderStatus
from .payments import MockPaymentProvider


@dataclass
class Finding:
    order_id: str
    kind: str
    detail: str
    suggested_fix: str
    data: dict = field(default_factory=dict)


def reconcile(conn: sqlite3.Connection, provider: MockPaymentProvider, erp: MockERP) -> list[Finding]:
    findings: list[Finding] = []
    processed_charges = {
        (r["charge_id"], r["type"])
        for r in conn.execute("SELECT charge_id, type FROM processed_webhooks")
    }

    for order in conn.execute("SELECT * FROM orders ORDER BY id").fetchall():
        oid = order["id"]
        amount = order["amount_pence"]
        status = OrderStatus(order["status"])
        charges = provider.charges_for(oid)
        live = [c for c in charges if c.status == "succeeded"]
        # Only a refund of the charge that paid for the order counts as refunding the order.
        refunded = [c for c in charges if c.status == "refunded" and c.id == order["charge_id"]]
        invoice = erp.invoices.get(oid)
        credit_note = erp.credit_notes.get(oid)
        outbox = {
            r["action"]: r
            for r in conn.execute("SELECT * FROM outbox WHERE order_id = ?", (oid,)).fetchall()
        }

        # 1. Customer charged more than once.
        if len(live) > 1:
            ids = [c.id for c in live]
            findings.append(Finding(
                oid, "DUPLICATE_CHARGE",
                f"{len(live)} live charges for one order: {', '.join(ids)}",
                "Confirm only one order was intended, then refund the extra charge(s). "
                "Root cause: payment retried without an idempotency key.",
                {"keep": ids[0], "refund": ids[1:]},
            ))

        # 2. Charged a different amount from the order.
        for c in charges:
            if c.amount_pence != amount:
                findings.append(Finding(
                    oid, "AMOUNT_MISMATCH",
                    f"charge {c.id} is {c.amount_pence}p, order is {amount}p",
                    "Manual review: decide whether to refund and re-charge or correct the order. "
                    "Do not auto-fix money differences.",
                    {"charge_id": c.id},
                ))

        # 3. Provider took payment but the store never heard about it.
        for c in live:
            if c.amount_pence == amount and (c.id, "charge.succeeded") not in processed_charges:
                findings.append(Finding(
                    oid, "MISSED_PAYMENT_WEBHOOK",
                    f"charge {c.id} succeeded at the provider, but no webhook was processed; "
                    f"store still shows {status.value}",
                    "Replay the charge.succeeded event from the provider's event log. "
                    "The handler de-duplicates, so replaying is safe.",
                    {"charge_id": c.id},
                ))

        # 4. Paid in the store, but no invoice in the ERP.
        if status in (OrderStatus.PAID, OrderStatus.SYNCED) and invoice is None:
            item = outbox.get("create_invoice")
            if item is None:
                state, fix = "no outbox item", "Enqueue create_invoice for this order."
            elif item["status"] == "dead":
                state = f"outbox dead after {item['attempts']} attempts ({item['last_error']})"
                fix = ("Fix the ERP-side cause, then requeue the dead item. "
                       "The ERP de-duplicates on the order reference, so a requeue cannot double-invoice.")
            else:
                state = f"outbox {item['status']} (attempt {item['attempts']})"
                fix = "Check the worker backlog; the item will retry automatically."
            extra = " Store says SYNCED without an ERP record: investigate the sync logic." \
                if status is OrderStatus.SYNCED else ""
            findings.append(Finding(
                oid, "PAID_NOT_IN_ERP",
                f"order {status.value} but no ERP invoice; {state}.{extra}",
                fix, {"action": "create_invoice"},
            ))

        # 5. ERP invoice amount differs from the order.
        if invoice and invoice["amount_pence"] != amount:
            findings.append(Finding(
                oid, "ERP_AMOUNT_MISMATCH",
                f"ERP invoice is {invoice['amount_pence']}p, order is {amount}p",
                "Manual review with finance before correcting the ERP.",
            ))

        # 6. Refunded, but the ERP still shows the full invoice.
        if (status is OrderStatus.REFUNDED or refunded) and invoice and credit_note is None:
            item = outbox.get("create_credit_note")
            state = f"outbox {item['status']} after {item['attempts']} attempts" if item else "no outbox item"
            findings.append(Finding(
                oid, "REFUND_NOT_IN_ERP",
                f"refunded at the provider but no ERP credit note; {state}",
                "Requeue the credit note once the ERP cause is fixed (de-duplicated on order reference).",
                {"action": "create_credit_note"},
            ))

        # 7. ERP has an invoice the provider never got paid for.
        if invoice and not charges:
            findings.append(Finding(
                oid, "ERP_INVOICE_WITHOUT_PAYMENT",
                "ERP invoice exists but the provider has no charge for this order",
                "Manual review: void the invoice or chase payment.",
            ))

    return findings


def format_report(findings: list[Finding]) -> str:
    if not findings:
        return "Reconciliation: all orders match across store, provider and ERP."
    lines = [f"Reconciliation: {len(findings)} finding(s)", ""]
    for f in findings:
        lines += [f"[{f.kind}] {f.order_id}", f"  what:  {f.detail}", f"  fix:   {f.suggested_fix}", ""]
    return "\n".join(lines).rstrip()
