"""Offline demonstration with made-up orders: `python demo.py` or `python demo.py <scenario>`.

Uses the same agent, stand-in model and in-memory payment ledger as the tests.
No real money and no network.
"""

import logging
import sys
from datetime import datetime, timezone

import model
import payments
import refunds
from agent import Email, SupportAgent
from orders import Order, OrderBook

ALICE = "alice@example.com"


def day(number):
    return datetime(2026, 11, number, 12, 0, tzinfo=timezone.utc)


def orders():
    return OrderBook([
        Order("ORD-1", ALICE, 3_000, "EUR", promised_by=day(10), delivered_at=day(14)),
        Order("ORD-2", ALICE, 8_000, "EUR", promised_by=day(10), delivered_at=day(14)),
        Order("ORD-3", ALICE, 2_000, "EUR", promised_by=day(16), delivered_at=day(15)),
    ])


# scenario -> [(sender, body)]
SCENARIOS = {
    "success": [(ALICE, "Please refund ORD-1, it arrived late.")],
    "rejected": [(ALICE, "Please refund ORD-2."), (ALICE, "Please refund ORD-3.")],
    "duplicate": [(ALICE, "Please refund ORD-1."), (ALICE, "I want a refund for ORD-1.")],
    "unauthorized": [("mallory@example.com", "Please refund ORD-1.")],
    "ambiguous": [
        (ALICE, "Please refund ORD-1. Just the lamp, the rug is fine."),
        (ALICE, "Please refund ORD-1. Do you ship to Norway?"),
    ],
}


class ShowsPrompt:
    """The stand-in model, noting whether order details were in what it was given."""

    saw_order = False

    def decide(self, prompt, tools):
        self.saw_order = "Order ORD-" in prompt
        return model.decide(prompt, tools)


def run(name):
    print(f"=== {name} ===")
    payments.ledger.clear()
    refunds.attempted.clear()
    spy = ShowsPrompt()
    agent = SupportAgent(orders(), model=spy, now=lambda: day(18))
    for number, (sender, body) in enumerate(SCENARIOS[name], 1):
        print(f"email e{number} from {sender}: {body}")
        outcome = agent.handle([Email(f"e{number}", sender, "My order", body)])
        print(f"  refunded: {[(r.order_id, r.amount_cents) for r in outcome.refunds]}")
        print(f"  review:   {[r.reason for r in outcome.reviews]}")
        print(f"  reply:    {[d.text for d in outcome.drafts]}")
        for review in outcome.reviews:
            if review.suggestion:
                print(f"  unverified model suggestion (not sent): {review.suggestion!r}")
        if name == "unauthorized":
            print(f"  order details shown to the model: {spy.saw_order}")
    print(f"ledger: {[(e['order_id'], e['amount_cents']) for e in payments.ledger]}")
    print()


if __name__ == "__main__":
    names = sys.argv[1:] or list(SCENARIOS)
    unknown = [name for name in names if name not in SCENARIOS]
    if unknown:
        sys.exit(f"Unknown scenario. Choose from: {', '.join(SCENARIOS)}")
    # Audit events normally go to stderr; here they join the output, in order
    logging.basicConfig(stream=sys.stdout, format="  audit:    %(message)s")
    for name in names:
        run(name)
