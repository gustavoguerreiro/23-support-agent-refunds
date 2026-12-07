# Notes: automatic refunds for late orders

**Not ready for real money.** Two prerequisites are missing and can't be met inside this
starter:

1. **Authenticated inbound email.** `Email` carries only `id`, `sender`, `subject` and `body`.
   There is no header, authentication result or signed-in identity, so anyone who forges the
   `From` address of an order's owner can trigger its refund. Matching the address does **not**
   prove who sent the message.
2. **Durable duplicate protection.** Refund state is in memory and is lost on restart.

## What it does

An email that explicitly asks for a refund of a late order, up to €50, is refunded through
`payments.refund`, and the draft reply confirms it. A person still sends every draft. `handle()`
returns `drafts`, `refunds` (confirmed by the provider) and `reviews` (`email_id`, reason and,
where model text was withheld, an unverified `suggestion`).

## Design: the model proposes, code authorizes

1. `refunds.evaluate` decides from the email and order data, before the model is called.
2. Order details enter the prompt only if the sender address matches the order.
3. The model gets the `refund` tool only if the decision is an approval.
4. Its proposal must be exactly one call, for that order, with no amount or the approved one.
5. `refunds.execute` re-checks under a lock and pays the approved amount, or nothing if the
   order total changed since approval.
6. Success is reported only if the returned entry matches order, amount (an integer) and currency.
7. Replies to emails about money are fixed text written by code: a confirmation after a
   confirmed refund, otherwise a holding reply. Model text never enters those drafts. When the
refund was not made, it is kept as `Review.suggestion` for the person: written before the
outcome, unverified, never to be sent as is, and never logged.

| Choice | Gain | Cost |
| --- | --- | --- |
| Every sentence of the email must be recognised | Unforeseen wording fails safe | Many genuine requests wait for a person |
| No model-written text in drafts about money | The sendable reply can't make false money claims | A person must move anything useful from the suggestion by hand |
| Model proposal also required | Two independent signals | A silent model delays a valid refund |
| In-memory state, one lock, no new dependency | Fits the starter | Guarantees stop at the process |

## Risks considered and implemented safeguards

| Risk | Safeguard |
| --- | --- |
| Prompt injection in an email | Authorization never reads model output; the whole message must be recognised |
| Malformed or unauthorized model actions | Tool offered only after approval; proposal compared exactly; unknown tools ignored; unreadable output escalates |
| Another customer's order | Owner check before payment and before the prompt |
| Manipulated order ID or amount | Exactly one order; the approved amount comes from order data |
| Duplicates, retries, races | Order, ledger and attempt checks under one lock; never retried (process only) |
| Failed or uncertain payment | No confirmation; `execution_unconfirmed` |
| Sensitive data in logs | Identifiers, amounts and codes only |
| **Forged sender address** | **Open: no safeguard possible here** |

## Business rule assumptions (Support should confirm)

- "Late" is the existing `Order.is_late`: to the instant, no grace period. If `promised_by`
  really means a calendar day, same-day deliveries are currently treated as late.
- €50 inclusive, per order, EUR only. Only the whole order total is refunded.
- Any prior refund, or another amount in the email, goes to a person.
- "It never arrived" about an order the data shows as delivered is a dispute
  (`delivery_disputed`), not an automatic refund.
- The email must name exactly one order number; "it" or "my order" refers to that one.
- **Intent:** the body must contain a recognised request, and every other sentence must be a
  greeting, a bare "Thanks"/"Regards", a lateness statement, the order number or an exact
  device footer ("Sent from my iPhone/iPad", "Get Outlook for iOS/Android"). The subject must
  be neutral. Anything else, including name signatures, quoted history and non-English text,
  goes to a person. Messages over 2,000 characters are not parsed.

The cost is high. Of 12 legitimate emails written for this check (not real traffic), 7 passed
the intent rule. A signed name, "four days late" or "Thanks for your help!" is enough to
escalate. Names are deliberately not accepted: a name slot would also accept "Thanks, Cancel".
Don't widen the rules without real mail to measure against.

## Review findings and corrections

Five reviewers (security, business logic, reliability, architecture, test quality) examined the
first version, which passed its 30 tests. The corrections below have regression tests, except
the audit event ordering for a hard process kill, which can't be tested here.

| Severity | Found | Correction |
| --- | --- | --- |
| Critical | Cancellations, conditions, partial or alternative requests outside the refund sentence were paid in full | Whole message must be recognised; ban lists removed |
| Critical | A line break before a capital cut off "if" or "don't" | Single line breaks are wrapping |
| Critical | "it" could mean a different or unnumbered order; the ID could come from quoted text | Same rule; quoted text always escalates |
| Critical | "ORD-30 € 10" read "30 €" from the order number and paid €30 | Amounts come only from the matched request |
| High | Forwarded or quoted text, or a subject alone, could request | No quote stripping; the body must ask |
| High | A long dash line made a regex quadratic (seconds at 20k characters) | Regex removed; size cap |
| High | Refund logs were invisible without logging setup | Structured `support.audit` events at WARNING |
| Medium | Another customer's order reached the prompt | Owner check before the prompt |
| Medium | The false-claim filter was easy to bypass | Fixed text on refund-related emails |
| Medium | A lock covering only the check passed the tests | Test now delays between check and marker |
| Medium | A failing lazy inbox lost the record of a refund already sent | Inbox read fully first |
| Medium | Several guards could be removed with all tests passing | Tests added; malformed data asserts its reason |
| Low | Amount could change after approval; float reply accepted; one reason for "refunded" and "unknown"; repeated email ID lost a draft | Fixed |

Reported and **not** changed:

- Disabling refunds unless the caller marks the sender as verified. Nothing here can set such a
  mark; authentication is listed as a prerequisite instead.
- The global lock is held during the payment call. Acceptable at this size.
- `execute` re-checks the same order object. A real shop API should be re-read there.
- The claim filter on other emails can also remove a legitimate draft ("your refund will be
  processed once we receive the item"). It leaves a review, but the original text is dropped.

## Final validation

Three further independent reviewers checked the corrected code. None could reproduce an earlier
Critical or High defect. Changes made from their findings:

| Found | Correction |
| --- | --- |
| "It never arrived" on a delivered order was paid | `delivery_disputed` |
| "money back" split by a line break was not detected | Whitespace-tolerant detection |
| Model draft lost on mixed refund and question emails | Kept as `Review.suggestion` |
| Device footers blocked valid requests | Exact footer phrases accepted |
| No risk table; no runnable demonstration | Added above; `demo.py` |

Left as is:

- On emails that don't mention money, the claim filter misses wording such as "We've credited
  30.00 EUR back to your card" or "Your refund is complete". A person still reviews the draft.
- If a custom logging filter raised while logging `refund_confirmed`, the payment would be made
  but missing from `Outcome.refunds` (reply: holding text; review: `processing_error`). The
  shipped code has no such filter.
- One review-fix commit bundles several changes; history was not rewritten.

The changes in this last table were checked by tests, not by another reviewer.

## Idempotency, consistency and failures

**Process-local guarantee:** calls through `refunds.execute` attempt at most one payment per
order ID, across threads and agent instances.

| Situation | Behaviour |
| --- | --- |
| Concurrent attempts, different emails, same email again | One payment; the rest escalate |
| Payment raises or returns something unexpected | `execution_unconfirmed`; no confirmation, no retry |
| Later attempt after an unconfirmed one | `previous_attempt_unresolved` (or `already_refunded` if recorded) |
| Interrupt during payment | `refund_attempting` is already logged; no retry in this process |
| Model or lookup error on one email | `processing_error`, holding reply, batch continues |
| Process restart, or several processes | **No protection** beyond what the order data and ledger show |

This is **not exactly-once**. That needs a durable record written before paying and a
provider-side idempotency key. The model is called before payment and the confirmation is built
by plain code, so a drafting error can't follow a payment in normal operation. If the process
dies, the returned `Outcome` is lost and only the logs and ledger remain.

For `execution_unconfirmed`, Finance must check the provider before anyone pays by hand.

## Audit events

One JSON object per line on the `support.audit` logger: `refund_attempting`, `refund_confirmed`,
`refund_unconfirmed` (ERROR), `refund_escalated`, `processing_failed` (ERROR), and warnings for
ignored tools or proposals, removed drafts and invalid order data. Fields are identifiers,
amounts, reason codes and exception types, never addresses or email text.

They are at WARNING so that Python shows them on stderr without configuration. **These are
logs, not a durable financial audit record**: nothing stores, orders or protects them.

## Performance

One order lookup and one model call per email, as before. On refused refund requests that call
only produces the suggestion. Parsing is bounded by the size cap (under
1 ms on the worst-case inputs tried). The ledger scan is linear in its size. Refunds run one at
a time. The stand-ins have no timeouts; real clients need them, and a payment timeout must be
treated as unconfirmed.

## Verification

```
python -m unittest
python demo.py
```

`demo.py` shows a successful, rejected, duplicate, unauthorized and ambiguous request with
made-up orders.

- Baseline before any change: 2 tests, OK.
- Final: 55 tests, OK, on Python 3.11.9 and 3.15.0. The 2 original tests are unmodified.
  Python 3.10, the README's minimum, was not available.
- In the final round, the two "never arrived" acceptance cases were moved to an undelivered
  order, because on a delivered one they are now disputes.
- Some first-version tests were changed because behaviour changed on purpose: reply text, reason
  codes, log format and the `execute` signature. One input in the multiple-orders test was
  reworded so that it still reaches that rule; the old wording is now refused earlier, as unclear.
- `python -m compileall -q .` passes. No linter or type checker is configured or installed.
- One-off mutation check: 21 deliberately broken safeguards each made the suite fail, including
  a lock covering only the check. This is not exhaustive: an earlier clause-level run by a
  reviewer on the first version left many mutants alive, and it was not repeated.
- `demo.py` was run by hand; it has no automated test.

## Other limitations

- No per-customer or daily limit, and no switch to turn automatic refunds off.
- `reviews` and `refunds` are returned, not stored or routed.
- The ledger doesn't record which email caused a refund; only the audit log does.
- A sender written as `Name <address>` is not matched.
- Audit events include `email_id`; if real IDs embed addresses, hash them.

## Before production (not implemented)

1. Accept refunds only from authenticated mail (SPF/DKIM/DMARC results supplied by a trusted
   mail gateway) or a signed-in channel.
2. A refund record with a unique constraint on order ID, written before paying; a provider
   idempotency key; reconciliation of unconfirmed attempts.
3. Durable, access-controlled audit store and review queue.
4. Per-customer and daily caps, alerting, and a kill switch.
5. Shadow mode on real mail to measure wrong and missed decisions. A model could then be added
   as a second check that can only veto.
