"""Handling payment provider webhooks safely.

Verify incoming deliveries before applying these three rules:
1. De-duplicate by event id. Providers deliver at-least-once, so the same
   event can arrive twice.
2. Do the state change and queue the ERP work in one transaction
   (transactional outbox). If anything fails, nothing is written, the event
   is not marked processed, and the provider's retry can be handled cleanly.
3. Never trust an event blindly: check the amount against the order, and
   flag a payment for an order that is already paid instead of ignoring it.
"""

import json
import sqlite3

from .models import OrderStatus
from .signing import InvalidSignature, verify
from .store import enqueue, get_order, log_event, transition


def receive_webhook(
    conn: sqlite3.Connection, body: bytes, signature_header: str | None, secret: str, now: int
) -> str:
    try:
        verify(secret, body, signature_header, now)
    except InvalidSignature:
        return "rejected_bad_signature"
    return handle_event(conn, json.loads(body))


def handle_event(conn: sqlite3.Connection, event: dict) -> str:
    with conn:
        try:
            conn.execute(
                "INSERT INTO processed_webhooks (event_id, order_id, charge_id, type) "
                "VALUES (?, ?, ?, ?)",
                (event["id"], event["order_id"], event["charge_id"], event["type"]),
            )
        except sqlite3.IntegrityError:
            return "duplicate_ignored"

        order = get_order(conn, event["order_id"])
        if order is None:
            return "unknown_order"
        order_id = order["id"]
        status = OrderStatus(order["status"])

        if event["type"] == "charge.succeeded":
            if event["amount_pence"] != order["amount_pence"]:
                log_event(conn, order_id,
                          f"amount_mismatch: charge {event['charge_id']} for "
                          f"{event['amount_pence']}p, order is {order['amount_pence']}p")
                return "amount_mismatch_flagged"
            if status is not OrderStatus.PENDING:
                log_event(conn, order_id,
                          f"extra_charge: {event['charge_id']} arrived while order {status.value}")
                return "extra_charge_flagged"
            transition(conn, order_id, OrderStatus.PAID, f"charge {event['charge_id']} succeeded")
            conn.execute("UPDATE orders SET charge_id = ? WHERE id = ?", (event["charge_id"], order_id))
            enqueue(conn, order_id, "create_invoice",
                    {"amount_pence": event["amount_pence"], "charge_id": event["charge_id"]})
            return "marked_paid"

        if event["type"] == "charge.refunded":
            if event["charge_id"] != order["charge_id"]:
                # Refunding a duplicate charge must not refund the whole order.
                log_event(conn, order_id, f"extra_charge_refunded: {event['charge_id']}")
                return "extra_charge_refund_logged"
            if status in (OrderStatus.PAID, OrderStatus.SYNCED):
                transition(conn, order_id, OrderStatus.REFUNDED,
                           f"charge {event['charge_id']} refunded")
                enqueue(conn, order_id, "create_credit_note",
                        {"amount_pence": event["amount_pence"], "charge_id": event["charge_id"]})
                return "marked_refunded"
            log_event(conn, order_id, f"refund_ignored: order {status.value}")
            return "refund_ignored"

        return "ignored_type"
