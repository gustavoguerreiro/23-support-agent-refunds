"""Who may be refunded without a person looking.

Nothing here reads the model's output. `evaluate` decides from the customer's own words and
the shop's order data, and `execute` is the agent's only way to the payment provider.
Every doubt is a refusal: a missed refund waits for a person, a wrong one can't be undone.
"""

import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import payments

log = logging.getLogger("support.refunds")

LIMIT_CENTS = 5_000
CURRENCY = "EUR"
ORDER_ID = re.compile(r"\bORD-\d+\b", re.IGNORECASE)

# Orders a refund has been attempted for. Never retried: a failed call may still have paid.
attempted = set()
_lock = threading.Lock()

_MENTION = re.compile(r"\b(refund\w*|money back|reimburs\w*)", re.IGNORECASE)
# A closed grammar: a whole sentence about a refund must have one of these shapes. Anything
# added to it ("one of the items", "if", "not") makes it a case for a person.
_ORDER = (
    r"(?:(?:(?:my|this|the) )?(?:order )?ORD-\d+|(?:my|this|the) (?:order|parcel|package)|order|it)"
)
_LATE = (
    r"(?:(?:is|was|arrived|came) (?:very |so )?late|(?:is|was) delayed"
    r"|(?:never|has never|has not|hasn't|did not|didn't) (?:arrived?|came|come|been delivered)(?: yet)?)"
)
_ASK = (
    r"(?:(?:please|kindly) (?:refund(?: me)?|(?:give|send) me (?:a refund|my money back)"
    r"|(?:issue|process|arrange) (?:a |my |the )?(?:full )?refund)"
    r"|i(?: would like| ?'d like| want| need| am requesting| ?'m requesting| request)"
    r" (?:a (?:full )?refund|my money back|to be refunded)"
    r"|(?P<question>(?:can|could|would) you (?:please )?(?:refund(?: me)?|give me (?:a refund|my money back))"
    r"|(?:can|could|may) i (?:please )?(?:get|have) (?:a (?:full )?refund|my money back)))"
)
_REQUEST = re.compile(
    rf"(?:(?:hi|hello|hey|also|so)(?: there)?,? )?(?:{_ORDER} {_LATE}(?:,? and|,? so|,) )?"
    rf"{_ASK}"
    rf"(?: (?:for )?{_ORDER})?(?: \(?(?:(?:€|EUR) ?[\d.,]*\d|[\d.,]*\d ?(?:€|EUR|euros))\)?)?(?: please)?"
    rf"(?:(?:,? (?:because|since|as)|,|;) {_ORDER} {_LATE}|,? which {_LATE})?(?: please)?[.!?]*",
    re.IGNORECASE,
)
# A subject line such as "Refund request for ORD-1": no request by itself, but no doubt either
_LABEL = re.compile(rf"refund(?: request)?(?: (?:for )?{_ORDER})?[.!]*", re.IGNORECASE)
# These withdraw or narrow a request from anywhere in the email
_RETRACTION = re.compile(
    r"\b(never ?mind|disregard|ignore|changed my mind|no longer|wait|only|all good|instead|partial\w*"
    r"|(?:do not|don't|dont|not) (?:want |need )?(?:a |to be )?(?:refund\w*|my money back))\b",
    re.IGNORECASE,
)
_QUOTED_FROM = re.compile(r"^(On .*wrote:|-{2,}.*(Original|Forwarded) .*)\s*$", re.IGNORECASE | re.MULTILINE)
_NUMBER = r"(?<![\d.,])(\d+(?:[.,]\d{1,2})?)"
_AMOUNT = re.compile(rf"(?:€|\bEUR\b)\s*{_NUMBER}(?![.,]?\d)|{_NUMBER}\s*(?:€|EUR\b|euros?\b)", re.IGNORECASE)


@dataclass(frozen=True)
class Decision:
    requested: bool  # the email is about getting money back, so a refusal needs a person
    refusal: str | None = None

    @property
    def approved(self):
        return self.requested and self.refusal is None


def evaluate(email, order, now):
    """Whether this email entitles its sender to an automatic refund of `order`."""
    written = f"{email.subject}\n\n{email.body}".replace("’", "'")
    if not _MENTION.search(written):
        return Decision(requested=False)

    def refuse(reason):
        return Decision(requested=True, refusal=reason)

    if not _asks_explicitly(written):
        return refuse("intent_not_explicit")
    named = {found.upper() for found in ORDER_ID.findall(written)}
    if len(named) != 1:
        return refuse("not_exactly_one_order")
    if order is None or order.id not in named:
        return refuse("order_not_found")
    if not _is_owner(email.sender, order):
        return refuse("sender_is_not_the_customer")
    problem = order_problem(order, now)
    if problem:
        return refuse(problem)
    # The customer may name the total; any other figure means they want something else
    for before, after in _AMOUNT.findall(written):
        if Decimal((before or after).replace(",", ".")) * 100 != order.total_cents:
            return refuse("amount_differs_from_order_total")
    return Decision(requested=True)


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
    if order.id in attempted or order.refunds or any(e["order_id"] == order.id for e in payments.ledger):
        return "already_refunded_or_attempted"
    return None


def execute(order, now):
    """Refund the whole order once. Returns (ledger entry, None) or (None, reason)."""
    # One lock over check and payment, so two threads can't both pass the check
    with _lock:
        problem = order_problem(order, now)
        if problem:
            return None, problem
        amount = order.total_cents
        attempted.add(order.id)
        try:
            entry = payments.refund(order, amount, reason="late_order")
            confirmed = (entry["order_id"], entry["amount_cents"], entry["currency"]) == (order.id, amount, CURRENCY)
        except Exception as error:
            log.error("payment_call_failed order_id=%s error=%s", order.id, type(error).__name__)
            return None, "execution_unconfirmed"
        return (entry, None) if confirmed else (None, "execution_unconfirmed")


def _asks_explicitly(written):
    quoted = _QUOTED_FROM.search(written)
    if quoted:
        written = written[: quoted.start()]
    own = "\n".join(line for line in written.splitlines() if not line.lstrip().startswith(">"))
    # Money written in a way `evaluate` can't compare with the total
    unread_money = re.search(r"[$£€]|\b(EUR|euros?)\b", _AMOUNT.sub("", own), re.IGNORECASE)
    if unread_money or _RETRACTION.search(" ".join(own.split())):
        return False

    asked = False
    for sentence in re.split(r"(?<=[.!?])\s+|\n\s*\n|\n(?=[A-Z])", own):
        sentence = " ".join(sentence.split())
        if not _MENTION.search(sentence):
            continue
        request = _REQUEST.fullmatch(sentence)
        if request and (request.group("question") or not sentence.endswith("?")):
            asked = True
        elif not _LABEL.fullmatch(sentence):
            return False
    return asked


def _is_owner(sender, order):
    # ASCII only: lowercasing some other characters turns them into ASCII look-alikes
    owner = order.customer_email
    return isinstance(owner, str) and sender.isascii() and sender.lower() == owner.lower()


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
