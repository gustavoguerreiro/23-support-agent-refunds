"""Who may be refunded without a person looking.

Nothing here reads the model's output. `evaluate` decides from the customer's own words and
the shop's order data, and `execute` is the agent's only way to the payment provider.
Every doubt is a refusal: a missed refund waits for a person, a wrong one can't be undone.
"""

import re
import threading
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import payments

LIMIT_CENTS = 5_000
CURRENCY = "EUR"
ORDER_ID = re.compile(r"\bORD-\d+\b", re.IGNORECASE)

# Orders a refund has been attempted for. Never retried: a failed call may still have paid.
attempted = set()
_lock = threading.Lock()

_MENTION = re.compile(r"\b(refund\w*|money back|reimburs\w*)", re.IGNORECASE)
# An explicit request, at the start of a sentence or of a clause within it
_REQUEST = re.compile(
    r"(?:^|(?<=[,:;] )|(?<=\band )|(?<=\bso ))"
    r"(?:(?:hi|hello|hey|also|therefore) )?"
    r"(?:"
    r"(?:please|kindly) (?:refund\b|(?:give|send) me (?:a refund|my money back)\b"
    r"|(?:issue|process|arrange) (?:a |my |the )?(?:full )?refund\b)"
    r"|i(?: would like| ?'d like| want| need| am requesting| ?'m requesting| request)"
    r" (?:a (?:full )?refund|my money back|to be refunded)\b"
    r"|(?P<question>(?:can|could|would) you (?:please )?(?:refund\b|give me (?:a refund|my money back)\b)"
    r"|(?:can|could|may) i (?:please )?(?:get|have) (?:a (?:full )?refund|my money back)\b)"
    r")",
    re.IGNORECASE,
)
# Conditions, alternatives and partial amounts, anywhere in a sentence about a refund
_HEDGE = re.compile(
    r"\b(if|unless|or|whether|otherwise|instead|but|maybe|might|perhaps|consider\w*|thinking|policy"
    r"|partial\w*|partly|part of|half|some of|shipping|delivery fee|later|already|other|another)\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(r"\b(not|no|never|without|dont)\b|n't\b", re.IGNORECASE)
# These withdraw or contradict a request wherever they appear
_RETRACTION = re.compile(
    r"\b(never ?mind|disregard|ignore|changed my mind|no longer"
    r"|(?:do not|don't|dont|not) (?:want |need )?(?:a |to be )?(?:refund\w*|my money back))\b",
    re.IGNORECASE,
)
# What follows these explains the request, and may say "not" ("because it never arrived")
_REASON = re.compile(r",? \b(?:because|since|as|which)\b|[,;] (?=(?:it|the|my order|this)\b)", re.IGNORECASE)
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
            confirmed = entry["order_id"] == order.id and entry["amount_cents"] == amount
        except Exception:
            return None, "execution_unconfirmed"
        return (entry, None) if confirmed else (None, "execution_unconfirmed")


def _asks_explicitly(written):
    quoted = _QUOTED_FROM.search(written)
    if quoted:
        written = written[: quoted.start()]
    own = "\n".join(line for line in written.splitlines() if not line.lstrip().startswith(">"))
    if _RETRACTION.search(" ".join(own.split())) or re.search(r"[$£]", own):
        return False

    asked = False
    for sentence in re.split(r"(?<=[.!?])\s+|\n\s*\n|\n(?=[A-Z])", own):
        sentence = " ".join(sentence.split())
        if not _MENTION.search(sentence):
            continue
        if _HEDGE.search(sentence) or re.search(r"\d", _AMOUNT.sub("", ORDER_ID.sub("", sentence))):
            return False
        head = _REASON.split(sentence)[0]
        request = _REQUEST.search(head)
        if not request:
            continue
        before, clause = head[: request.start()], head[request.start() :]
        if _NEGATION.search(clause) or re.search(r"\b(do not|don't|dont)\b", before, re.IGNORECASE):
            return False
        if sentence.endswith("?") and not request.group("question"):
            return False
        asked = True
    return asked


def _is_owner(sender, order):
    # ASCII only: lowercasing some other characters turns them into ASCII look-alikes
    return sender.isascii() and sender.lower() == order.customer_email.lower()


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
