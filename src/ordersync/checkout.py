"""Taking payment for an order."""

import sqlite3

from .payments import Charge, MockPaymentProvider
from .store import get_order


def charge_key(order_id: str) -> str:
    """One stable key per order, so every retry of the same payment reuses it."""
    return f"order:{order_id}:charge:v1"


def pay_order(conn: sqlite3.Connection, provider: MockPaymentProvider, order_id: str,
              *, use_idempotency_key: bool = True) -> Charge:
    order = get_order(conn, order_id)
    key = charge_key(order_id) if use_idempotency_key else None
    return provider.create_charge(order_id, order["amount_pence"], idempotency_key=key)
