"""Who may be refunded without a person looking.

Nothing here reads the model's output. `evaluate` decides from the customer's own words and
the shop's order data, and `execute` is the agent's only way to the payment provider.
Every doubt is a refusal: a missed refund waits for a person, a wrong one can't be undone.
"""

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import payments

LIMIT_CENTS = 5_000
CURRENCY = "EUR"
MAX_MESSAGE_CHARS = 2_000
ORDER_ID = re.compile(r"\bORD-\d+\b", re.IGNORECASE)

# Orders a refund has been attempted for. Never retried: a failed call may still have paid.
attempted = set()
_lock = threading.Lock()
_audit_log = logging.getLogger("support.audit")

_MENTION = re.compile(r"\b(refund\w*|money\s+back|reimburs\w*)", re.IGNORECASE)

# The whole message must be made of the sentences below. There is no list of words that
# cancel or narrow a request: whatever isn't recognised goes to a person.
_ORDER = r"(?:(?:(?:my|this|the) )?(?:order )?ORD-\d+|(?:my|this|the) (?:order|parcel|package)|order|it)"
_NOT_ARRIVED = r"(?:never|has never|has not|hasn't|did not|didn't) (?:arrived?|came|come|been delivered)"
_LATE = rf"(?:(?:is|was|arrived|came) (?:very |so )?late|(?:is|was) delayed|{_NOT_ARRIVED}(?: yet)?)"
_ASK = (
    r"(?:(?:please|kindly) (?:refund(?: me)?|(?:give|send) me (?:a refund|my money back)"
    r"|(?:issue|process|arrange) (?:a |my |the )?(?:full )?refund)"
    r"|i(?: would like| ?'d like| want| need| am requesting| ?'m requesting| request)"
    r" (?:a (?:full )?refund|my money back|to be refunded)"
    r"|(?P<question>(?:can|could|would) you (?:please )?(?:refund(?: me)?|give me (?:a refund|my money back))"
    r"|(?:can|could|may) i (?:please )?(?:get|have) (?:a (?:full )?refund|my money back)))"
)
_NUMBER = r"\d+(?:[.,]\d{2})?"
_MONEY = rf"(?:(?:€|EUR) ?(?P<after>{_NUMBER})|(?P<before>{_NUMBER}) ?(?:€|EUR|euros))"
_GREETING = r"(?:(?:hi|hello|hey|dear)(?: there| team)?)"
_REQUEST = re.compile(
    rf"(?:(?:{_GREETING}|also|so),? )?(?:{_ORDER} {_LATE}(?:,? and|,? so|,) )?"
    rf"{_ASK}(?: (?:for )?{_ORDER})?(?: \(?{_MONEY}\)?)?(?: please)?"
    rf"(?:(?:,? (?:because|since|as)|,|;) {_ORDER} {_LATE}|,? which {_LATE})?(?: please)?[.!?]*",
    re.IGNORECASE,
)
# Sentences that may accompany a request without changing it
_HARMLESS = re.compile(
    rf"{_GREETING}[,!.]?"
    r"|(?:thanks|thank you|many thanks|regards|best regards|kind regards)[,!.]?"
    rf"|(?:{_GREETING},? )?{_ORDER} {_LATE}[.!]?"
    r"|(?:order )?ORD-\d+[.!]?"
    # Exact device footers only. A signature line with a name would let any word through.
    r"|(?:-- )?(?:sent from my (?:iphone|ipad)|get outlook for (?:ios|android))",
    re.IGNORECASE,
)
_SUBJECT = re.compile(
    rf"(?:refund(?: request)?(?: (?:for )?{_ORDER})?|(?:my )?order(?: ORD-\d+)?|ORD-\d+"
    rf"|late (?:order|delivery)(?: ORD-\d+)?|{_ORDER} {_LATE})?[.!]*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Decision:
    requested: bool  # the email is about getting money back, so a refusal needs a person
    refusal: str | None = None
    amount_cents: int | None = None  # what was approved; `execute` pays this or nothing

    @property
    def approved(self):
        return self.amount_cents is not None


def audit(event, level=logging.WARNING, **fields):
    """One JSON line per decision. WARNING so it shows even where logging isn't configured.

    A log, not a durable financial record. Pass identifiers and codes only, never email text.
    """
    _audit_log.log(level, json.dumps({"event": event, **fields}, default=str))


def evaluate(email, order, now):
    """Whether this email entitles its sender to an automatic refund of `order`."""
    subject, body = (text.replace("’", "'") for text in (email.subject, email.body))
    if not (_MENTION.search(subject) or _MENTION.search(body)):
        return Decision(requested=False)

    def refuse(reason):
        return Decision(requested=True, refusal=reason)

    if len(subject) + len(body) > MAX_MESSAGE_CHARS:
        return refuse("message_too_long")
    amounts = _stated_amounts(subject, body)
    if amounts is None:
        return refuse("intent_not_explicit")
    named = {found.upper() for found in ORDER_ID.findall(f"{subject}\n{body}")}
    if len(named) != 1:
        return refuse("not_exactly_one_order")
    if order is None or order.id not in named:
        return refuse("order_not_found")
    if not is_owner(email.sender, order):
        return refuse("sender_is_not_the_customer")
    problem = order_problem(order, now)
    if problem:
        return refuse(problem)
    # "It never came" about an order marked delivered is a dispute, or another parcel
    if order.delivered_at and re.search(_NOT_ARRIVED, " ".join(f"{subject} {body}".split()), re.IGNORECASE):
        return refuse("delivery_disputed")
    # The customer may name the total; any other figure means they want something else
    if any(Decimal(amount.replace(",", ".")) * 100 != order.total_cents for amount in amounts):
        return refuse("amount_differs_from_order_total")
    return Decision(requested=True, amount_cents=order.total_cents)


def is_owner(sender, order):
    """Whether the From address is the order's. This does NOT prove who sent the email."""
    owner = order.customer_email
    # ASCII only: lowercasing some other characters turns them into ASCII look-alikes
    return isinstance(owner, str) and sender.isascii() and sender.lower() == owner.lower()


def order_problem(order, now):
    """Why the order itself can't be refunded automatically, or None if it can."""
    if not _is_well_formed(order, now):
        return "order_data_invalid"
    if order.currency != CURRENCY:
        return "currency_not_supported"
    if not order.is_late(now):
        return "order_not_late"
    if order.total_cents > LIMIT_CENTS:
        return "over_limit"
    if order.refunds or any(entry["order_id"] == order.id for entry in payments.ledger):
        return "already_refunded"
    if order.id in attempted:
        return "previous_attempt_unresolved"
    return None


def execute(order, now, approved_cents, email_id=None):
    """Pay the approved amount once. Returns (ledger entry, None) or (None, reason)."""
    context = {"email_id": email_id, "order_id": order.id, "amount_cents": approved_cents, "currency": CURRENCY}
    # One lock over check and payment, so two threads can't both pass the check
    with _lock:
        problem = order_problem(order, now)
        if problem:
            return None, problem
        if order.total_cents != approved_cents:
            return None, "order_changed_since_approval"
        attempted.add(order.id)
        audit("refund_attempting", **context)  # before the call, so a crash leaves a trace
        try:
            entry = payments.refund(order, approved_cents, reason="late_order")
            confirmed = type(entry["amount_cents"]) is int and (
                (entry["order_id"], entry["amount_cents"], entry["currency"])
                == (order.id, approved_cents, CURRENCY)
            )
            error = None if confirmed else "unexpected_response"
        except Exception as failure:
            error = type(failure).__name__  # the type only: messages can carry customer data
        if error:
            audit("refund_unconfirmed", logging.ERROR, **context, error=error)
            return None, "execution_unconfirmed"
        audit("refund_confirmed", **context)
        return entry, None


def _stated_amounts(subject, body):
    """The amounts in an explicit request, or None if the message isn't entirely understood."""
    amounts = []
    subject = " ".join(subject.split())
    request = _REQUEST.fullmatch(subject)
    if request:
        amounts.append(request["after"] or request["before"])
    elif not _SUBJECT.fullmatch(subject):
        return None

    asked = False  # the body itself must ask: a subject can be left over from an old thread
    # A single line break is wrapping, not the end of a sentence
    for sentence in re.split(r"(?<=[.!?])\s+|\n\s*\n", body.strip()):
        sentence = " ".join(sentence.split())
        request = _REQUEST.fullmatch(sentence)
        if request and (request["question"] or not sentence.endswith("?")):
            asked = True
            amounts.append(request["after"] or request["before"])
        elif sentence and not _HARMLESS.fullmatch(sentence):
            return None
    return [amount for amount in amounts if amount] if asked else None


def _is_well_formed(order, now):
    def is_aware(value):
        return isinstance(value, datetime) and value.utcoffset() is not None

    return (
        type(order.total_cents) is int
        and order.total_cents > 0
        and isinstance(order.customer_email, str)
        and bool(order.customer_email)
        and is_aware(order.promised_by)
        and (order.delivered_at is None or (is_aware(order.delivered_at) and order.delivered_at <= now))
        and isinstance(order.refunds, list)
    )
