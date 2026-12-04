"""A mock payment provider, shaped like Stripe-style APIs.

It supports idempotency keys: sending the same key twice returns the original
charge instead of creating a second one. Leaving the key out is how real
systems end up charging a customer twice when a request is retried.
"""

import itertools
import json
from dataclasses import dataclass

from .signing import sign


@dataclass
class Charge:
    id: str
    order_id: str
    amount_pence: int
    status: str = "succeeded"  # succeeded | refunded


class MockPaymentProvider:
    def __init__(self, webhook_secret: str = "whsec_test") -> None:
        self.webhook_secret = webhook_secret
        self.charges: dict[str, Charge] = {}
        self.events: list[dict] = []          # the provider's event log
        self._by_key: dict[str, str] = {}
        self._charge_ids = itertools.count(1)
        self._event_ids = itertools.count(1)

    def signed_delivery(self, event: dict, now: int) -> tuple[bytes, str]:
        body = json.dumps(event).encode()
        return body, sign(self.webhook_secret, body, now)

    def create_charge(self, order_id: str, amount_pence: int,
                      idempotency_key: str | None = None) -> Charge:
        if idempotency_key and idempotency_key in self._by_key:
            return self.charges[self._by_key[idempotency_key]]
        charge = Charge(f"ch_{next(self._charge_ids):04d}", order_id, amount_pence)
        self.charges[charge.id] = charge
        if idempotency_key:
            self._by_key[idempotency_key] = charge.id
        self._emit("charge.succeeded", charge)
        return charge

    def refund(self, charge_id: str) -> Charge:
        charge = self.charges[charge_id]
        if charge.status != "refunded":
            charge.status = "refunded"
            self._emit("charge.refunded", charge)
        return charge

    def charges_for(self, order_id: str) -> list[Charge]:
        return [c for c in self.charges.values() if c.order_id == order_id]

    def events_for_charge(self, charge_id: str, event_type: str) -> list[dict]:
        return [e for e in self.events if e["charge_id"] == charge_id and e["type"] == event_type]

    def _emit(self, event_type: str, charge: Charge) -> None:
        self.events.append({
            "id": f"evt_{next(self._event_ids):04d}",
            "type": event_type,
            "charge_id": charge.id,
            "order_id": charge.order_id,
            "amount_pence": charge.amount_pence,
        })
