"""Checks on a receipt reading, applied in code after the model answers.

Two fields the prompt asks for, and the model can still get wrong:

- ``payment.last4``: kept only when the text the model read ties those
  digits to a card or bank account. An account, policy or member number
  read as the card's last four hides a correct receipt from a matcher
  that rules receipts out by the payer's own numbers, while a null only
  costs a review.
- ``vendor``: a template label or placeholder ("Operator Name",
  "Unknown") falls back to the sender's display name or domain, where
  the sender can be trusted to be the vendor.

Plain code: no model call, no network.
"""

from __future__ import annotations

import re
from email.utils import parseaddr
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from receipt_index.models import ReceiptMetadata

# ---------------------------------------------------------------------------
# The card's last four
# ---------------------------------------------------------------------------

# One group of digits: a card printed in groups ends with its last group.
_GROUP = re.compile(r"(?<![0-9])[0-9]+(?![0-9])")
# Separators between a printed number's groups, no-break space included.
_SEP = r"[\s\-\u2010-\u2015]"
# The rest of a printed number before its last group: digit groups and
# mask groups (••••, XXXX, ****), each with a separator or none.
_NUMBER_BEFORE = re.compile(rf"(?:(?:[0-9]+|[•●∙·*xX#]{{2,}}){_SEP}*)+$")
_MASK = re.compile(r"[•●∙·*xX#]{2,}")
# "last 4 digits", read as one word so its 4 isn't a number in between.
_LAST_FOUR = re.compile(r"\blast\s*(?:4|four)(?:\s*digits)?\b", re.IGNORECASE)
# Words that name the payer's card or bank account, or a payment from one.
_STRONG_CUES = re.compile(
    r"(?:card|visa|mastercard|master\s*card|amex|american\s+express|discover"
    r"|debit|checking|chequing|savings|bank\s+account|paid\s+(?:from|with)"
    r"|charged\s+to|debited\s+from|withdrawn\s+from)(?![a-z])",
    re.IGNORECASE,
)
# Words that tie a number to a card only when nothing names it the vendor's.
_WEAK_CUES = re.compile(r"\b(?:ending|ends\s+in|bank|credit|lastfour)\b", re.IGNORECASE)
# Words that name a vendor's number: an account, policy or member number.
_VENDOR_NUMBER = re.compile(
    r"\b(?:account|acct|policy|member|membership|customer|meter|invoice|order"
    r"|reference|ref|confirmation|transaction|id|loan|contract|service)\b",
    re.IGNORECASE,
)
# A card that pays nothing to a card network: its number is the vendor's.
_OTHER_CARD = re.compile(
    r"\b(?:gift|loyalty|rewards?|member|membership|library|id|insurance|health"
    r"|club|store|access|key)\s+card\b",
    re.IGNORECASE,
)
# How far before a number its cue is looked for. It may cross a line
# break: an HTML receipt puts a label and its value in separate cells.
_CUE_REACH = 48


def last4_is_tied(last4: str, text: str) -> bool:
    """Whether ``text`` ties ``last4`` to a card or bank account.

    ``last4`` must end a group of digits in ``text``. The words before
    the printed number it ends (within ``_CUE_REACH`` characters, after
    any other number) tie it when they name a card or a payment from an
    account (``card``, ``Visa``, ``checking``, ``paid from``), or when
    they hold a weaker cue (``ending``, ``bank``, ``last 4 digits``) or
    the number is masked (``••••1234``) and nothing in them names it a
    vendor's account, policy, member or reference number.
    """
    for match in _GROUP.finditer(text):
        if len(match.group(0)) < 4 or match.group(0)[-4:] != last4:
            continue
        lead = text[max(0, match.start() - _CUE_REACH) : match.start()]
        number = _NUMBER_BEFORE.search(lead)
        masked = False
        if number is not None:
            masked = bool(_MASK.search(number.group(0)))
            lead = lead[: number.start()]
        lead = _OTHER_CARD.sub(" member ", _LAST_FOUR.sub(" lastfour ", lead))
        # Only the words after any other number count.
        others = list(_GROUP.finditer(lead))
        if others:
            lead = lead[others[-1].end() :]
        if _STRONG_CUES.search(lead):
            return True
        if (masked or _WEAK_CUES.search(lead)) and not _VENDOR_NUMBER.search(lead):
            return True
    return False


# ---------------------------------------------------------------------------
# The vendor
# ---------------------------------------------------------------------------

# Values that name a field, not a business, after _normal(). Kept in step
# with the needs-review list (repository._LABEL_VENDOR), which reads this.
LABEL_VENDORS: frozenset[str] = frozenset(
    {
        "",
        "business",
        "business name",
        "company",
        "company name",
        "merchant",
        "merchant name",
        "n a",
        "na",
        "name",
        "none",
        "not available",
        "not provided",
        "not specified",
        "null",
        "operator",
        "operator name",
        "payee",
        "payee name",
        "seller",
        "seller name",
        "store",
        "store name",
        "tbd",
        "unknown",
        "unknown merchant",
        "unknown vendor",
        "vendor",
        "vendor name",
    }
)

# A template placeholder left unfilled: {{name}}, [Vendor], <Company>.
PLACEHOLDER = r"^\s*(\{\{.*\}\}|\[[^]]*\]|<[^>]*>)\s*$"
_PLACEHOLDER = re.compile(PLACEHOLDER, re.DOTALL)

# A sender display name that names a mailbox, not a business.
_GENERIC_NAMES = frozenset(
    {
        "account",
        "accounts",
        "admin",
        "billing",
        "customer service",
        "do not reply",
        "donotreply",
        "hello",
        "info",
        "invoice",
        "invoices",
        "mailer",
        "no reply",
        "noreply",
        "notification",
        "notifications",
        "order",
        "orders",
        "payment",
        "payments",
        "receipt",
        "receipts",
        "service",
        "support",
        "team",
    }
)

# Webmail domains: a sender there is a person, not a vendor.
_WEBMAIL = frozenset(
    {
        "aol.com",
        "fastmail.com",
        "gmail.com",
        "gmx.com",
        "googlemail.com",
        "hotmail.com",
        "icloud.com",
        "live.com",
        "me.com",
        "outlook.com",
        "proton.me",
        "protonmail.com",
        "yahoo.com",
    }
)
# Second-level labels under a country code (example.co.uk).
_SECOND_LEVEL = frozenset({"ac", "co", "com", "edu", "gov", "net", "org"})

# A forward's subject prefix, after any reply prefixes, in the common
# languages (Fwd, Fw, WG, TR, RV, Enc), and a forward's marker in its body.
_FORWARD = re.compile(
    r"^\s*(?:(?:re|aw|sv|antw?|r)\s*:\s*)*(?:fwd?|wg|tr|rv|enc)\s*:",
    re.IGNORECASE,
)
_FORWARD_MARKER = re.compile(
    r"forwarded message|original message|begin forwarded|^\s*from:.*\n\s*sent:",
    re.IGNORECASE | re.MULTILINE,
)
# Payment processors and platforms: the sender isn't the vendor.
_PROCESSORS = frozenset(
    {
        "paypal.com",
        "squareup.com",
        "stripe.com",
        "venmo.com",
        "zellepay.com",
        "intuit.com",
        "bill.com",
        "invoice2go.com",
        "freshbooks.com",
        "xero.com",
        "quickbooks.com",
    }
)

# The vendor confidence of a vendor taken from the sender: inferred, so
# below 0.5, as the prompt asks of an inferred figure.
INFERRED_VENDOR_CONFIDENCE = 0.4


def _normal(value: str) -> str:
    """Case-folded, every run of anything but letters and digits one space."""
    return re.sub(r"[\W_]+", " ", value.casefold()).strip()


def is_label_vendor(vendor: str) -> bool:
    """Whether ``vendor`` is a template label or placeholder, not a name."""
    return _normal(vendor) in LABEL_VENDORS or bool(_PLACEHOLDER.match(vendor))


def _domain_name(address: str) -> str | None:
    """The sender's organisation domain: its last two labels, or three
    under a country code's second level. None for webmail."""
    if address.count("@") != 1:
        return None
    labels = [p for p in address.rsplit("@", 1)[1].strip().lower().split(".") if p]
    if len(labels) < 2 or not all(re.fullmatch(r"[a-z0-9-]+", p) for p in labels):
        return None
    keep = (
        3
        if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL
        else 2
    )
    domain = ".".join(labels[-keep:])
    return None if domain in _WEBMAIL or domain in _PROCESSORS else domain


def sender_vendor(
    sender: str | None, subject: str | None, body: str | None = None
) -> str | None:
    """The vendor the sender names, or None when it can't be trusted.

    The display name, unless it is generic or a label; then the domain.
    None for a forwarded email (a forward's subject prefix, or a forward's
    marker in ``body``: the sender is whoever forwarded it), a webmail or
    payment-processor sender, or no sender at all (a Drive item).
    """
    if not sender or _FORWARD.match(subject or ""):
        return None
    if body is not None and _FORWARD_MARKER.search(body):
        return None
    name, address = parseaddr(sender)
    domain = _domain_name(address)
    if domain is None:
        return None
    name = name.strip().strip("\"'").strip()
    if (
        name
        and "@" not in name
        and _normal(name) not in _GENERIC_NAMES
        and not is_label_vendor(name)
    ):
        return name
    return domain


# ---------------------------------------------------------------------------
# Both, on a reading
# ---------------------------------------------------------------------------


def check_reading(
    metadata: ReceiptMetadata,
    *,
    text: str | None,
    sender: str | None,
    subject: str | None,
    body: str | None = None,
) -> None:
    """Apply both checks to ``metadata``, in place.

    ``text`` is everything the model read, when it read only text; None
    when it also saw a document or an image, whose digits can't be
    checked here, so the model's ``last4`` stands. ``sender`` and
    ``subject`` are the email's, or None for a Drive item. ``body`` is the
    email's text when the model saw more than text, read for a forward's
    marker; ``text`` serves when it is given.
    """
    payment = metadata.payment
    if (
        text is not None
        and payment is not None
        and payment.last4 is not None
        and not last4_is_tied(payment.last4, text)
    ):
        payment.last4 = None
        if payment.is_empty():
            metadata.payment = None
            metadata.field_confidence.payment = None

    if is_label_vendor(metadata.vendor):
        fallback = sender_vendor(sender, subject, text if text is not None else body)
        if fallback is not None:
            metadata.vendor = fallback
            metadata.field_confidence.vendor = min(
                metadata.field_confidence.vendor, INFERRED_VENDOR_CONFIDENCE
            )
