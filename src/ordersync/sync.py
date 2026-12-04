"""The outbox worker that pushes invoices and credit notes to the ERP.

- Retries failed calls with exponential backoff (2, 4, 8, ... time units).
- After max_attempts, moves the item to "dead" (a dead-letter state) so it is
  visible and fixable instead of being retried forever or silently dropped.
- Marks an order "synced" only after the ERP confirms. Marking it synced
  before the ERP answers is a classic cause of "paid but never in the ERP".

Time is passed in as an integer so behaviour is deterministic in tests.
"""

import json
import sqlite3

from .erp import ERPError, MockERP
from .models import OrderStatus
from .store import get_order, log_event, transition


class SyncWorker:
    def __init__(self, conn: sqlite3.Connection, erp: MockERP,
                 max_attempts: int = 5, base_delay: int = 2) -> None:
        self.conn = conn
        self.erp = erp
        self.max_attempts = max_attempts
        self.base_delay = base_delay

    def run_due(self, now: int) -> list[tuple[int, str]]:
        rows = self.conn.execute(
            "SELECT * FROM outbox WHERE status = 'pending' AND next_attempt_at <= ? ORDER BY id",
            (now,),
        ).fetchall()
        return [(row["id"], self._process(row, now)) for row in rows]

    def run_until_idle(self, start: int = 0, max_ticks: int = 1000) -> int:
        """Keep running, jumping the clock to the next due retry, until nothing is pending."""
        now = start
        for _ in range(max_ticks):
            self.run_due(now)
            nxt = self.conn.execute(
                "SELECT MIN(next_attempt_at) AS t FROM outbox WHERE status = 'pending'"
            ).fetchone()["t"]
            if nxt is None:
                return now
            now = max(now + 1, nxt)
        raise RuntimeError("outbox did not drain")

    def _process(self, row: sqlite3.Row, now: int) -> str:
        payload = json.loads(row["payload"])
        try:
            if row["action"] == "create_invoice":
                self.erp.create_invoice(row["order_id"], payload["amount_pence"], payload["charge_id"])
            elif row["action"] == "create_credit_note":
                self.erp.create_credit_note(row["order_id"], payload["amount_pence"], payload["charge_id"])
            else:
                raise ValueError(f"unknown outbox action {row['action']}")
        except ERPError as exc:
            return self._record_failure(row, now, str(exc))

        with self.conn:
            self.conn.execute(
                "UPDATE outbox SET status = 'done', attempts = attempts + 1, last_error = NULL "
                "WHERE id = ?",
                (row["id"],),
            )
            if row["action"] == "create_invoice":
                order = get_order(self.conn, row["order_id"])
                if OrderStatus(order["status"]) is OrderStatus.PAID:
                    transition(self.conn, row["order_id"], OrderStatus.SYNCED, "ERP confirmed invoice")
                else:
                    # e.g. refunded before the invoice reached the ERP: keep the refund state.
                    log_event(self.conn, row["order_id"],
                              f"invoice confirmed while order {order['status']}")
        return "done"

    def _record_failure(self, row: sqlite3.Row, now: int, error: str) -> str:
        attempts = row["attempts"] + 1
        with self.conn:
            if attempts >= self.max_attempts:
                self.conn.execute(
                    "UPDATE outbox SET status = 'dead', attempts = ?, last_error = ? WHERE id = ?",
                    (attempts, error, row["id"]),
                )
                return "dead_lettered"
            delay = self.base_delay * 2 ** (attempts - 1)
            self.conn.execute(
                "UPDATE outbox SET attempts = ?, next_attempt_at = ?, last_error = ? WHERE id = ?",
                (attempts, now + delay, error, row["id"]),
            )
            return f"retry_in_{delay}"
