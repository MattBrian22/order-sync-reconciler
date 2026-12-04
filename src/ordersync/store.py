"""The store's own database: orders, an audit trail, processed webhooks and the outbox.

All amounts are integer pence. Floats are never used for money.
"""

import json
import sqlite3

from .models import InvalidTransition, OrderStatus, check_transition

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id            TEXT PRIMARY KEY,
    customer      TEXT NOT NULL,
    amount_pence  INTEGER NOT NULL CHECK (amount_pence > 0),
    currency      TEXT NOT NULL DEFAULT 'GBP',
    status        TEXT NOT NULL,
    charge_id     TEXT  -- the one charge that paid for this order
);

-- Audit trail: every state change and every anomaly, with a reason.
CREATE TABLE IF NOT EXISTS order_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     TEXT NOT NULL,
    from_status  TEXT,
    to_status    TEXT,
    reason       TEXT NOT NULL
);

-- Webhook de-duplication: an event id can only ever be processed once.
CREATE TABLE IF NOT EXISTS processed_webhooks (
    event_id   TEXT PRIMARY KEY,
    order_id   TEXT NOT NULL,
    charge_id  TEXT,
    type       TEXT NOT NULL
);

-- Transactional outbox: work for the ERP is written in the same transaction
-- as the state change, so the two can never disagree.
CREATE TABLE IF NOT EXISTS outbox (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         TEXT NOT NULL,
    action           TEXT NOT NULL,
    payload          TEXT NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL DEFAULT 'pending',  -- pending | done | dead
    last_error       TEXT,
    UNIQUE (order_id, action)
);
"""


def connect(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def create_order(conn: sqlite3.Connection, order_id: str, amount_pence: int,
                 customer: str = "synthetic-customer") -> None:
    with conn:
        conn.execute(
            "INSERT INTO orders (id, customer, amount_pence, status) VALUES (?, ?, ?, ?)",
            (order_id, customer, amount_pence, OrderStatus.PENDING.value),
        )


def get_order(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()


def transition(conn: sqlite3.Connection, order_id: str, target: OrderStatus, reason: str) -> None:
    """Move an order to a new state. The caller must hold a transaction.

    The UPDATE only matches if the status is still what we read, so two
    workers racing on the same order cannot both win (optimistic concurrency).
    """
    row = get_order(conn, order_id)
    if row is None:
        raise InvalidTransition(f"order {order_id} does not exist")
    current = OrderStatus(row["status"])
    check_transition(current, target)
    cur = conn.execute(
        "UPDATE orders SET status = ? WHERE id = ? AND status = ?",
        (target.value, order_id, current.value),
    )
    if cur.rowcount != 1:
        raise InvalidTransition(f"order {order_id} changed while updating")
    conn.execute(
        "INSERT INTO order_events (order_id, from_status, to_status, reason) VALUES (?, ?, ?, ?)",
        (order_id, current.value, target.value, reason),
    )


def log_event(conn: sqlite3.Connection, order_id: str, reason: str) -> None:
    """Record an anomaly without changing state."""
    row = get_order(conn, order_id)
    status = row["status"] if row else None
    conn.execute(
        "INSERT INTO order_events (order_id, from_status, to_status, reason) VALUES (?, ?, ?, ?)",
        (order_id, status, status, reason),
    )


def enqueue(conn: sqlite3.Connection, order_id: str, action: str, payload: dict) -> None:
    """Add ERP work to the outbox. INSERT OR IGNORE makes this idempotent."""
    conn.execute(
        "INSERT OR IGNORE INTO outbox (order_id, action, payload) VALUES (?, ?, ?)",
        (order_id, action, json.dumps(payload)),
    )


def events_for(conn: sqlite3.Connection, order_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT reason FROM order_events WHERE order_id = ? ORDER BY id", (order_id,)
    ).fetchall()
    return [r["reason"] for r in rows]
