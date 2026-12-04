# ordersync: order, payment and ERP sync with reconciliation

A small, runnable model of the backend between an online store, a payment
provider and an ERP (accounting system). It shows how to keep orders,
charges and invoices consistent when webhooks are lost or duplicated,
requests are retried, and the ERP goes down. Then it shows how to find
and safely repair the cases that slip through anyway.

All data is synthetic. The payment provider and the ERP are local mocks, so
the whole system runs in one process with SQLite and no external services.

```bash
python -m pip install -e ".[dev]"
python -m ordersync.demo      # runs nine scenarios, reconciles, repairs
python -m pytest              # 19 tests
```

## How it fits together

```
 Store (SQLite)                     Payment provider (mock)        ERP (mock)
 ┌──────────────────────────┐       ┌──────────────────────┐      ┌──────────────┐
 │ orders (state machine)   │──pay─▶│ charges              │      │ invoices     │
 │ processed_webhooks       │◀──────│ event log / webhooks │      │ credit notes │
 │ outbox ──▶ SyncWorker ───┼──────────────────────────────────────▶│ (dedupe on   │
 │ order_events (audit)     │       └──────────────────────┘      │  order ref)  │
 └──────────────────────────┘                                     └──────────────┘
                 ▲                        reconcile.py reads all three and
                 └─────────── repair.py   reports mismatches with a fix
```

| Module | Responsibility |
| --- | --- |
| `models.py` | Order states and the only transitions allowed between them |
| `store.py` | Schema, guarded state changes, transactional outbox, audit trail |
| `payments.py` | Mock provider with idempotency keys and an event log |
| `signing.py` | HMAC-SHA256 signatures and timestamp verification |
| `webhooks.py` | Signature verification and de-duplicated, transactional webhook handling |
| `erp.py` | Mock ERP with scriptable failures (errors, timeouts after write) |
| `sync.py` | Outbox worker: retries with backoff, dead-lettering, sync-on-ack |
| `reconcile.py` | Three-way comparison: store vs provider vs ERP |
| `repair.py` | Repair plan with dry run, idempotent actions and approval for money moves |

## Design decisions

1. **Money is integer pence.** No floats anywhere.
2. **One state machine.** Every status change goes through `ALLOWED_TRANSITIONS`, and
   the update is conditional on the status we read (`WHERE status = ?`), so a late
   or racing event cannot move an order backwards.
3. **Idempotency at every boundary.**
   - Payment: one stable idempotency key per order, so a retried request returns the
     original charge.
   - Webhooks: the event id is recorded in the same transaction as the work, so a
     redelivered event is ignored and a failed one can be retried cleanly.
   - ERP: records are keyed on the order reference, so retrying after a timeout cannot
     create a second invoice.
4. **Transactional outbox.** The state change and the ERP work item are written
   together. There is no moment where an order is paid but nothing is queued for the ERP.
5. **"Synced" means the ERP confirmed.** The order moves to `synced` only after the ERP
   call succeeds, never before.
6. **Failures are visible.** Retries back off (2, 4, 8, ...) and stop at a limit, and the
   item is marked `dead` rather than retrying forever or being dropped silently.
7. **Reconciliation is the safety net.** Prevention catches most problems; a scheduled
   comparison of all three systems catches the rest and explains each one.
8. **Repairs are cautious.** Every plan is shown as a dry run first. Safe actions are
   idempotent (requeue, replay). Anything that moves money or changes amounts needs a
   person's approval.
9. **Verify signatures before recording event IDs.** Incoming deliveries are checked
   against the raw request bytes using HMAC-SHA256 and a five-minute timestamp
   tolerance. Rejected requests never enter `processed_webhooks`, so a forged event
   cannot reserve a real event's ID and cause its genuine delivery to be skipped.
   Repair replays use events fetched directly from the provider's event log.

## How a signed webhook is processed

1. The mock provider serializes the event to JSON bytes and computes an
   HMAC-SHA256 over the timestamp, a dot, and those exact bytes. It sends
   the body with a `t=<timestamp>,v1=<signature>` header.
2. The receiver parses the header and checks that the timestamp is within
   300 seconds of its clock. It recomputes the HMAC over the raw bytes and
   checks it with `hmac.compare_digest`. Parsing and reserializing the JSON
   first could change the bytes, even if the event data stays the same.
3. Only a verified delivery reaches `handle_event`, which uses the event ID
   to deduplicate deliveries and records the event in the same transaction
   as the order update and outbox work.

**Why verify before recording the event ID?** If a forged delivery could
record a real event's ID first, the genuine delivery would be skipped as
a duplicate and the order could stay pending after a successful payment.
The regression test sends a forgery with the real ID, checks that no event
was recorded, then confirms that the genuine delivery marks the order paid.

## Scenarios in the demo

| Order | Scenario | What happens | Found by reconciliation |
| --- | --- | --- | --- |
| ORD-001 | Happy path | Paid, invoiced, synced | - |
| ORD-002 | Retry without idempotency key | Customer charged twice; second charge flagged | `DUPLICATE_CHARGE` |
| ORD-003 | Retry with idempotency key | One charge only | - |
| ORD-004 | Payment webhook lost | Provider paid, store still pending | `MISSED_PAYMENT_WEBHOOK` |
| ORD-005 | Webhook delivered twice | Processed once | - |
| ORD-006 | Charged a stale price | Not marked paid; flagged | `AMOUNT_MISMATCH` |
| ORD-007 | ERP down | Retries, then dead-lettered | `PAID_NOT_IN_ERP` |
| ORD-008 | ERP timed out after writing | Retry finds the existing invoice; one invoice | - |
| ORD-009 | Refund after sync, credit note fails | Refunded in store, ERP still invoiced | `REFUND_NOT_IN_ERP` |

After the ERP is fixed, the safe repairs (replay the lost webhook, requeue dead items)
clear three findings. The duplicate charge and the price mismatch stay open because they
need a human decision about money.

## Two incidents, explained

### "Why did the billing job charge the customer twice?"

**Symptom:** two successful charges for one order (ORD-002).

**Cause:** the client sent the payment request, did not get a response in time, and
sent it again. Without an idempotency key the provider had no way to know the second
request was a retry, so it created a second charge.

**Fix:**
- *Stop it happening:* send a stable idempotency key per order (`order:{id}:charge:v1`).
  A retry then returns the original charge (ORD-003).
- *Contain it:* the webhook handler does not mark an already-paid order as paid again.
  It records `extra_charge` in the audit trail.
- *Repair it:* reconciliation reports `DUPLICATE_CHARGE`; the repair plan proposes
  refunding the later charge but holds it for approval. Refunding the extra charge does
  not refund the order, because the store records which charge actually paid for it.

### "Why does the order show as paid in the store but never reach the ERP?"

**Symptom:** status `paid`, no invoice in the ERP (ORD-007).

**Common causes**, and how this design handles each:

| Cause | Handled by |
| --- | --- |
| ERP call failed and nothing retried it | Outbox worker retries with backoff |
| Order marked synced before the ERP answered | Sync only on confirmed success |
| Status updated but the ERP job never queued (crash in between) | Transactional outbox: both or neither |
| Retries gave up silently | Dead-letter status, surfaced by reconciliation |
| Retry after a timeout would duplicate the invoice | ERP keyed on order reference |

**Repair:** fix the ERP-side cause, requeue the dead item (safe because the ERP
de-duplicates), let the worker sync, and reconcile again to confirm the finding is gone.

## Deciding whether a change to a live system is safe

The questions `repair.py` encodes:
1. Can it run twice without harm? If not, make it idempotent first.
2. Has it been shown as a dry run, with the exact records it will touch?
3. Does it move money or change amounts? Then a person approves it.
4. How will we confirm it worked? Re-run reconciliation and compare.

## Limits

This is a model, not production code. A real system would add row locking or leases
for multiple workers, alerting on dead-lettered
items, real provider and ERP clients with timeouts, and scheduled reconciliation runs.
Data is synthetic; no employer or client code or data is used.

Built with AI-assisted development (Claude Code).
