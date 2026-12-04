"""Order states and the transitions allowed between them.

Keeping the allowed transitions in one table means every state change in the
system goes through the same check, so an order can never jump from
"refunded" back to "paid" because of a late or replayed event.
"""

from enum import Enum


class OrderStatus(str, Enum):
    PENDING = "pending"      # created, not yet paid
    PAID = "paid"            # payment confirmed by the provider
    SYNCED = "synced"        # invoice confirmed by the ERP
    REFUNDED = "refunded"    # payment refunded by the provider
    CANCELLED = "cancelled"  # abandoned before payment


ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PENDING: {OrderStatus.PAID, OrderStatus.CANCELLED},
    OrderStatus.PAID: {OrderStatus.SYNCED, OrderStatus.REFUNDED},
    OrderStatus.SYNCED: {OrderStatus.REFUNDED},
    OrderStatus.REFUNDED: set(),
    OrderStatus.CANCELLED: set(),
}


class InvalidTransition(Exception):
    """Raised when a state change is not allowed or the order changed underneath us."""


def check_transition(current: OrderStatus, target: OrderStatus) -> None:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransition(f"{current.value} -> {target.value} is not allowed")
