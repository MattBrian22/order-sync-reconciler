import json

import pytest

from ordersync.checkout import pay_order
from ordersync.demo import build_world
from ordersync.erp import MockERP
from ordersync.models import InvalidTransition, OrderStatus
from ordersync.payments import MockPaymentProvider
from ordersync.reconcile import reconcile
from ordersync.repair import apply_repairs, plan_repairs
from ordersync.store import connect, create_order, get_order, transition
from ordersync.sync import SyncWorker
from ordersync.webhooks import handle_event, receive_webhook


@pytest.fixture
def env():
    conn = connect()
    provider = MockPaymentProvider()
    erp = MockERP()
    worker = SyncWorker(conn, erp, max_attempts=3, base_delay=2)
    create_order(conn, "A", 1000)
    return conn, provider, erp, worker


def status(conn, oid):
    return get_order(conn, oid)["status"]


def outbox(conn, oid, action="create_invoice"):
    return conn.execute("SELECT * FROM outbox WHERE order_id = ? AND action = ?", (oid, action)).fetchone()


# --- State machine -------------------------------------------------------

def test_invalid_transition_is_rejected(env):
    conn, *_ = env
    with pytest.raises(InvalidTransition):
        with conn:
            transition(conn, "A", OrderStatus.SYNCED, "skip paid")
    assert status(conn, "A") == "pending"


def test_refunded_order_cannot_become_paid_again(env):
    conn, *_ = env
    with conn:
        transition(conn, "A", OrderStatus.PAID, "t")
        transition(conn, "A", OrderStatus.REFUNDED, "t")
    with pytest.raises(InvalidTransition):
        with conn:
            transition(conn, "A", OrderStatus.PAID, "late event")


# --- Payments and webhooks -------------------------------------------------

def test_idempotency_key_prevents_double_charge(env):
    conn, provider, *_ = env
    first = pay_order(conn, provider, "A")
    second = pay_order(conn, provider, "A")
    assert first.id == second.id
    assert len(provider.charges_for("A")) == 1


def test_retry_without_key_double_charges(env):
    conn, provider, *_ = env
    pay_order(conn, provider, "A", use_idempotency_key=False)
    pay_order(conn, provider, "A", use_idempotency_key=False)
    assert len(provider.charges_for("A")) == 2


def test_duplicate_webhook_processed_once(env):
    conn, provider, *_ = env
    pay_order(conn, provider, "A")
    event = provider.events[0]
    assert handle_event(conn, event) == "marked_paid"
    assert handle_event(conn, event) == "duplicate_ignored"
    assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1


def test_wrong_amount_is_not_marked_paid(env):
    conn, provider, *_ = env
    provider.create_charge("A", 900)
    assert handle_event(conn, provider.events[0]) == "amount_mismatch_flagged"
    assert status(conn, "A") == "pending"


def test_refunding_extra_charge_does_not_refund_order(env):
    conn, provider, *_ = env
    pay_order(conn, provider, "A", use_idempotency_key=False)
    extra = pay_order(conn, provider, "A", use_idempotency_key=False)
    for e in list(provider.events):
        handle_event(conn, e)
    provider.refund(extra.id)
    assert handle_event(conn, provider.events[-1]) == "extra_charge_refund_logged"
    assert status(conn, "A") == "paid"


def test_valid_signed_webhook_marks_order_paid(env):
    conn, provider, *_ = env
    pay_order(conn, provider, "A")
    body, header = provider.signed_delivery(provider.events[0], now=1000)

    assert receive_webhook(conn, body, header, provider.webhook_secret, now=1000) == "marked_paid"
    assert status(conn, "A") == "paid"


@pytest.mark.parametrize("header", [None, "", "t=" + "9" * 5000 + ",v1=" + "0" * 64],
                         ids=["missing", "empty", "oversized_timestamp"])
def test_webhook_rejects_invalid_signature_header(env, header):
    conn, provider, *_ = env
    pay_order(conn, provider, "A")
    body, _ = provider.signed_delivery(provider.events[0], now=1000)

    assert receive_webhook(conn, body, header, provider.webhook_secret, now=1000) == (
        "rejected_bad_signature"
    )
    assert conn.execute("SELECT COUNT(*) FROM processed_webhooks").fetchone()[0] == 0


def test_signed_webhook_rejects_changed_body(env):
    conn, provider, *_ = env
    pay_order(conn, provider, "A")
    body, header = provider.signed_delivery(provider.events[0], now=1000)
    changed_event = json.loads(body)
    changed_event["amount_pence"] += 1
    changed_body = json.dumps(changed_event).encode()

    assert receive_webhook(conn, changed_body, header, provider.webhook_secret, now=1000) == (
        "rejected_bad_signature"
    )
    assert status(conn, "A") == "pending"


def test_signed_webhook_rejects_wrong_secret(env):
    conn, provider, *_ = env
    pay_order(conn, provider, "A")
    body, header = provider.signed_delivery(provider.events[0], now=1000)

    assert receive_webhook(conn, body, header, "wrong_secret", now=1000) == "rejected_bad_signature"


def test_signed_webhook_rejects_stale_timestamp(env):
    conn, provider, *_ = env
    pay_order(conn, provider, "A")
    body, header = provider.signed_delivery(provider.events[0], now=1000)

    assert receive_webhook(conn, body, header, provider.webhook_secret, now=1301) == (
        "rejected_bad_signature"
    )


def test_rejected_forgery_does_not_block_genuine_event(env):
    conn, provider, *_ = env
    pay_order(conn, provider, "A")
    event = provider.events[0]
    forged_event = {**event, "charge_id": "ch_forged"}
    other_provider = MockPaymentProvider(webhook_secret="wrong_secret")
    forged_body, forged_header = other_provider.signed_delivery(forged_event, now=1000)

    assert receive_webhook(conn, forged_body, forged_header, provider.webhook_secret, now=1000) == (
        "rejected_bad_signature"
    )
    assert conn.execute("SELECT COUNT(*) FROM processed_webhooks").fetchone()[0] == 0
    assert status(conn, "A") == "pending"

    body, header = provider.signed_delivery(event, now=1000)
    assert receive_webhook(conn, body, header, provider.webhook_secret, now=1000) == "marked_paid"


# --- ERP sync --------------------------------------------------------------

def test_order_synced_only_after_erp_confirms(env):
    conn, provider, erp, worker = env
    pay_order(conn, provider, "A")
    handle_event(conn, provider.events[0])
    erp.plan_failures("A", "create_invoice", ["error"])
    worker.run_due(now=0)
    assert status(conn, "A") == "paid"
    worker.run_until_idle(start=1)
    assert status(conn, "A") == "synced"


def test_backoff_then_dead_letter(env):
    conn, provider, erp, worker = env
    pay_order(conn, provider, "A")
    handle_event(conn, provider.events[0])
    erp.plan_failures("A", "create_invoice", ["error"] * 10)
    assert worker.run_due(now=0)[0][1] == "retry_in_2"
    assert worker.run_due(now=2)[0][1] == "retry_in_4"
    assert worker.run_due(now=6)[0][1] == "dead_lettered"
    assert outbox(conn, "A")["status"] == "dead"
    assert status(conn, "A") == "paid"


def test_lost_ack_does_not_create_second_invoice(env):
    conn, provider, erp, worker = env
    pay_order(conn, provider, "A")
    handle_event(conn, provider.events[0])
    erp.plan_failures("A", "create_invoice", ["timeout_after_write"])
    worker.run_until_idle()
    assert erp.calls == 2
    assert len(erp.invoices) == 1
    assert status(conn, "A") == "synced"


# --- Reconciliation and repair --------------------------------------------

def test_reconciliation_finds_each_problem():
    world = build_world()
    found = {(f.order_id, f.kind) for f in reconcile(world.conn, world.provider, world.erp)}
    assert found == {
        ("ORD-002", "DUPLICATE_CHARGE"),
        ("ORD-004", "MISSED_PAYMENT_WEBHOOK"),
        ("ORD-006", "AMOUNT_MISMATCH"),
        ("ORD-007", "PAID_NOT_IN_ERP"),
        ("ORD-009", "REFUND_NOT_IN_ERP"),
    }


def test_dry_run_changes_nothing():
    world = build_world()
    before = world.conn.execute("SELECT id, status FROM orders ORDER BY id").fetchall()
    plan = plan_repairs(reconcile(world.conn, world.provider, world.erp))
    apply_repairs(world.conn, world.provider, plan, dry_run=True)
    after = world.conn.execute("SELECT id, status FROM orders ORDER BY id").fetchall()
    assert [tuple(r) for r in before] == [tuple(r) for r in after]


def test_safe_repairs_fix_sync_problems_but_not_money_moves():
    world = build_world()
    plan = plan_repairs(reconcile(world.conn, world.provider, world.erp))
    world.erp.clear_failures()
    apply_repairs(world.conn, world.provider, plan, dry_run=False, approved=False)
    world.worker.run_until_idle(start=1000)
    remaining = {f.kind for f in reconcile(world.conn, world.provider, world.erp)}
    assert remaining == {"DUPLICATE_CHARGE", "AMOUNT_MISMATCH"}
    assert len(world.provider.charges_for("ORD-002")) == 2  # no refund without approval


def test_repairs_are_safe_to_run_twice():
    world = build_world()
    plan = plan_repairs(reconcile(world.conn, world.provider, world.erp))
    world.erp.clear_failures()
    for _ in range(2):
        apply_repairs(world.conn, world.provider, plan, dry_run=False, approved=False)
        world.worker.run_until_idle(start=1000)
    assert len(world.erp.invoices) == 8
    assert len(world.erp.credit_notes) == 1
