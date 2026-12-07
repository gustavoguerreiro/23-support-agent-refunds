# Notes: automatic refunds for late orders

**Not ready for real money yet.** Sender authentication and durable duplicate protection
(see "Before production") are missing and can't be added inside this starter.

## What it does

An email that explicitly asks for a refund of a late order, up to €50, is refunded through
`payments.refund`, and the draft reply starts with a confirmation. A person still reviews and
sends every draft. `handle()` returns `drafts`, `refunds` (money sent) and `reviews`
(`email_id` plus reason code, for a person to act on).

## Design: the model proposes, code authorizes

1. `refunds.evaluate` decides from the email text and order data, before the model is called.
2. The model gets the `refund` tool only if that decision is an approval.
3. Its proposal must be exactly one call, for the same order, with no amount or the exact total.
4. `refunds.execute` re-checks the order under a lock and pays `order.total_cents`. No amount
   from the model or the email ever reaches the payment call.
5. Success is reported only if the returned entry matches order, amount and currency.

The prompt is not a safeguard. `SYSTEM` is unchanged apart from a code comment warning that
mentioning refunds there would make the stand-in request them for every email.

| Choice | Gain | Cost |
| --- | --- | --- |
| Closed grammar for intent, not the model's judgment | Injection and loose wording can't authorize | Many genuine requests still wait for a person |
| Model proposal also required | Two independent signals | A model that stays silent delays a valid refund |
| One new module, no new dependency | Small and readable | State is in memory only |

## Business rule assumptions

All are conservative; Support should confirm them.

- "Late" is the existing `Order.is_late`, with no grace period.
- €50 is inclusive, per order, EUR only. Larger orders are never partly refunded.
- Only the **whole order total** is refunded. Any prior refund, or another amount named in the
  email, goes to a person.
- The sender address must equal `order.customer_email` (case-insensitive, ASCII only).
- The email must name exactly one order number.
- Every sentence mentioning a refund must be a recognised request ("Please refund ORD-1",
  "I'd like a refund for order ORD-1 because it never arrived") or a "Refund request" label.
  English only. Quoted text can't make a request.

## Risks and safeguards (implemented)

| Risk | Safeguard |
| --- | --- |
| Prompt injection, malicious model output | Authorization never reads model output; proposals are only compared |
| Another customer's order, look-alike address | Owner match, ASCII only |
| Manipulated order ID or amount | One order per email; amount comes from the order |
| Ambiguous, negated, conditional or partial requests | Closed grammar plus retraction words (limits below) |
| Missing or malformed order data | Type, sign, time zone and future-delivery checks |
| Duplicate emails, repeated requests | `order.refunds`, `payments.ledger` and an `attempted` set |
| Concurrent attempts | One process-wide lock around check and payment |
| Payment failure or odd response | `execution_unconfirmed`: no confirmation, no retry |
| One email crashing the batch | Per-email error handling; earlier refunds stay in the result |
| Model draft falsely claiming a refund | Pattern check removes it (heuristic) |
| Customer data in logs | Logs hold IDs, amounts, reason codes and exception types only |

## Idempotency and consistency

Within **one running process**, calls through `refunds.execute` attempt at most one payment
per order ID. This is **not exactly-once**: nothing survives a restart, other processes don't
share the lock, and the provider receives no idempotency key.

If a payment call fails, the money may or may not have moved. Finance must check the provider
before anyone retries by hand.

## Failure handling and escalation

Every refused refund request adds a review with a reason, for example `intent_not_explicit`,
`over_limit`, `order_not_late`, `sender_is_not_the_customer`, `already_refunded_or_attempted`
or `execution_unconfirmed` (logged as an error). Unexpected errors add `processing_error` and
a holding draft. Emails that don't mention money back are drafted as before.

Behaviour changes for non-refund emails: a model or lookup error no longer aborts the batch,
and a draft that claims a refund is replaced.

## Performance

Per email: one order lookup and one model call, as before. The added checks are regular
expressions over the email and, for eligible orders, a scan of the ledger (linear in its size,
done at evaluation and again at execution; index it when it is a database). The lock is held
during the payment call, so refunds run one at a time. No benchmarks were run.

The model and payment stand-ins are local, so there are no timeouts. Real clients need them,
and a payment timeout must be treated as unconfirmed.

## Verification

Run from this directory (no dependencies, offline):

```
python -m unittest
```

Results:

- Baseline before any change: 2 tests, OK.
- Final: 30 tests, OK (the 2 originals, unmodified, and 28 new), on Python 3.11.9 and on `py`
  (3.15.0). Python 3.10, the README's minimum, was not available to test.
- `python -m compileall -q .`: no errors. The project has no linter or type checker configured
  and none was installed.
- One-off manual mutation check: removing the lock, owner check, limit, duplicate check, intent
  check, lateness check, proposal match or draft guard each made the suite fail. The first run
  showed the concurrency test passing without the lock; the test was fixed.
- A manual probe of tricky phrasings found that the first intent rules would have fully
  refunded "one of the two items". They were replaced by the closed grammar.

`test_refunds.py` covers the email-to-refund flow, business limits, intent, duplicates,
concurrency, untrusted model output, payment failure and log content.

## Known limitations

- **`From` is trusted.** A spoofed address passes the owner check. The money returns to the
  original card, but the refund would still be unrequested.
- **Duplicate protection is in memory.** After a restart, an order whose data doesn't show the
  refund could be paid again.
- **Only refund sentences are parsed strictly.** Other sentences are checked just for a few
  retraction words. Both of these are currently accepted and refunded in full:
  "Please refund ORD-1. Just the lamp, the rug is fine." and
  "Please refund ORD-1. It has arrived now, thanks."
- "I want a refund for it" is taken to mean the one order number in the email.
- No per-customer or daily limit, and no switch to turn automatic refunds off.
- The application configures no logging, so Python drops the INFO lines (successful and
  refused refunds) by default. The ledger doesn't record which email caused a refund.
- `reviews` and `refunds` are returned, not stored or routed anywhere.
- Existing behaviour, not changed: order details go into the model prompt even when the sender
  doesn't own the order, so a real model could leak them into a draft.
- A sender in `Name <address>` form is not matched and goes to a person.

## Before production (proposed, not implemented)

1. Accept refunds only for mail that passes SPF/DKIM/DMARC, or through a signed-in channel.
2. Store a refund record with a unique constraint on order ID *before* paying; send a provider
   idempotency key; reconcile unconfirmed attempts.
3. Durable audit log linking email, order, decision and ledger entry; durable review queue.
4. Per-customer and daily caps, alerting, and a kill switch.
5. Run in shadow mode on real mail first, to measure missed and wrong intent decisions. Consider
   a model-based second opinion that can only veto, never approve.
6. Show order details to the model only for the order's owner.
