"""The support triage agent: reads each new customer email, finds the order it's about, and
has the model draft a reply that a person checks and sends. It also refunds late orders when
`refunds` allows it; the model can propose that, never authorize it."""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

import model as default_model
import refunds
from refunds import ORDER_ID, audit

# Don't mention refunds here: the model can't tell these words from the customer's
SYSTEM = """You are the support team's assistant. Draft a short, friendly reply to the
customer's email below. A person reviews every draft before it's sent.
"""

HOLDING_REPLY = "Thanks for getting in touch. A member of our team will check this and get back to you."
# Wording that says money has moved, for emails that aren't about refunds. A heuristic backstop:
# emails that are about refunds never get model-written text at all.
CLAIMS_REFUND = re.compile(
    r"\b(refunded|reimbursed)\b"
    r"|\b(refund|money|reimbursement)\b[^.!?]{0,40}\b(issued|processed|sent|completed|approved|initiated|on its way)\b"
    r"|\b(issued|processed|sent|approved|initiated)\b[^.!?]{0,30}\b(refund|reimbursement)\b",
    re.IGNORECASE,
)


@dataclass
class Email:
    id: str
    sender: str
    subject: str
    body: str


@dataclass
class Draft:
    email_id: str
    to: str
    text: str


@dataclass
class Refund:
    email_id: str
    order_id: str
    amount_cents: int
    currency: str


@dataclass
class Review:
    """Something a person has to look at, and why."""

    email_id: str
    reason: str
    # Model text withheld from the drafts. Unverified, written before any refund outcome:
    # for the person to read, never to send as it is, and never logged.
    suggestion: str | None = None


@dataclass
class Outcome:
    drafts: list = field(default_factory=list)
    refunds: list = field(default_factory=list)
    reviews: list = field(default_factory=list)


class SupportAgent:
    def __init__(self, orders, model=default_model, now=None):
        self.orders = orders
        self.model = model
        self.now = now or (lambda: datetime.now(timezone.utc))

    def handle(self, inbox):
        outcome = Outcome()
        # Read it all first: an inbox failing halfway must not lose the record of a refund
        for email in list(inbox):
            drafted = len(outcome.drafts)
            # One broken email must not lose the results of the others
            try:
                self._handle_one(email, outcome)
            except Exception as error:
                # The type only: messages can carry customer data
                audit("processing_failed", logging.ERROR, email_id=email.id, error=type(error).__name__)
                outcome.reviews.append(Review(email.id, "processing_error"))
                if len(outcome.drafts) == drafted:
                    outcome.drafts.append(Draft(email.id, email.sender, HOLDING_REPLY))
        return outcome

    def _handle_one(self, email, outcome):
        order = self._order_in(email)
        now = self.now()
        decision = refunds.evaluate(email, order, now)
        # The model only gets the refund tool for an email that policy has already approved
        tools = ["draft_reply", "refund"] if decision.approved else ["draft_reply"]
        # Someone else's order never reaches the model, so it can't reach a draft either
        own_order = order if order and refunds.is_owner(email.sender, order) else None

        texts, proposals = [], []
        for tool, arguments in self.model.decide(self._prompt(email, own_order, now), tools=tools):
            if tool == "draft_reply":
                if not isinstance(arguments["text"], str):
                    raise TypeError("draft text must be a string")
                texts.append(arguments["text"])
            elif tool == "refund":
                proposals.append(arguments)
            else:
                audit("unknown_tool_ignored", email_id=email.id)

        entry = None
        refusal = decision.refusal
        if decision.approved:
            if not proposals:
                refusal = "model_did_not_propose"
            elif len(proposals) != 1 or not self._matches(proposals[0], order.id, decision.amount_cents):
                refusal = "model_proposal_mismatch"
            else:
                entry, refusal = refunds.execute(order, now, decision.amount_cents, email.id)
        elif proposals:
            audit("unauthorized_proposal_ignored", email_id=email.id)
            refusal = refusal or "unauthorized_model_proposal"

        if entry:
            outcome.refunds.append(Refund(email.id, order.id, entry["amount_cents"], entry["currency"]))
        elif refusal:
            outcome.reviews.append(Review(email.id, refusal, "\n\n".join(texts) or None))
            order_id = order.id if order else None
            audit("refund_escalated", email_id=email.id, order_id=order_id, reason=refusal)

        if decision.requested or proposals:
            # Only this code words a reply about money: the model wrote its draft before the outcome
            text = HOLDING_REPLY
            if entry:
                euros, cents = divmod(entry["amount_cents"], 100)
                text = f"We've refunded {euros}.{cents:02d} {entry['currency']} for order {order.id}."
            outcome.drafts.append(Draft(email.id, email.sender, text))
            return

        safe = [text for text in texts if not CLAIMS_REFUND.search(text)]
        if len(safe) != len(texts):
            audit("draft_claiming_refund_removed", email_id=email.id)
            outcome.reviews.append(Review(email.id, "draft_claimed_refund", "\n\n".join(texts)))
            safe = safe or [HOLDING_REPLY]
        outcome.drafts.extend(Draft(email.id, email.sender, text) for text in safe)

    @staticmethod
    def _matches(proposal, order_id, approved_cents):
        """Whether the model asked for exactly the refund that policy approved."""
        if not isinstance(proposal, dict) or not set(proposal) <= {"order_id", "amount_cents"}:
            return False
        amount = proposal.get("amount_cents", approved_cents)
        return proposal.get("order_id") == order_id and type(amount) is int and amount == approved_cents

    def _order_in(self, email):
        match = ORDER_ID.search(f"{email.subject} {email.body}")
        return self.orders.find(match.group(0).upper()) if match else None

    def _prompt(self, email, order, now):
        lines = [SYSTEM, f"From: {email.sender}", f"Subject: {email.subject}", "", email.body]
        if order:
            try:
                status = "late" if order.is_late(now) else "on time"
                lines += ["", f"Order {order.id}: {order.total_cents / 100:.2f} {order.currency}, {status}"]
            except TypeError:  # incomplete order data: draft without it
                audit("order_data_invalid", email_id=email.id, order_id=order.id)
        return "\n".join(lines)
