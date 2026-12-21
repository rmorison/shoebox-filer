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

# A printed number: digit groups joined by a space, hyphen, dash or dot.
_NUMBER = re.compile(r"(?<![0-9])[0-9]+(?:[ \-\u2010-\u2015.][0-9]+)*(?![0-9])")
# Mask characters printed in place of a card's leading digits.
_MASKED = re.compile(r"(?:[•●∙·*xX#]{2,}[ \-]*)+$")
# Words that tie a number to the payer's card or bank account.
_CARD_CUES = re.compile(
    r"\b(?:card|visa|mastercard|master\s*card|amex|american\s+express|discover"
    r"|debit|credit|checking|chequing|savings|bank|ending|ends\s+in)\b",
    re.IGNORECASE,
)
# How far before a number its cue is looked for, on the same line.
_CUE_REACH = 40


def last4_is_tied(last4: str, text: str) -> bool:
    """Whether ``text`` ties ``last4`` to a card or bank account.

    True when ``last4`` ends a printed number that has mask characters
    just before it (``••••1234``, ``XXXX-XXXX-XXXX-1234``), or a card or
    bank word (``card``, ``Visa``, ``checking``, ``ending``) before it on
    the same line, with no other number in between.
    """
    for match in _NUMBER.finditer(text):
        if re.sub(r"[^0-9]", "", match.group(0))[-4:] != last4:
            continue
        before = text[: match.start()]
        line_start = before.rfind("\n") + 1
        lead = before[max(line_start, match.start() - _CUE_REACH) :]
        if _MASKED.search(lead):
            return True
        # Only the words after the last number before this one count.
        previous = list(_NUMBER.finditer(lead))
        if previous:
            lead = lead[previous[-1].end() :]
        if _CARD_CUES.search(lead):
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

_FORWARD = re.compile(r"^\s*(?:fwd?|fw)\s*:", re.IGNORECASE)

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
    return None if domain in _WEBMAIL else domain


def sender_vendor(sender: str | None, subject: str | None) -> str | None:
    """The vendor the sender names, or None when it can't be trusted.

    The display name, unless it is generic or a label; then the domain.
    None for a forwarded email (the sender is whoever forwarded it), a
    webmail sender, or no sender at all (a Drive item).
    """
    if not sender or _FORWARD.match(subject or ""):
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
) -> None:
    """Apply both checks to ``metadata``, in place.

    ``text`` is everything the model read, when it read only text; None
    when it also saw a document or an image, whose digits can't be
    checked here, so the model's ``last4`` stands. ``sender`` and
    ``subject`` are the email's, or None for a Drive item.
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
        fallback = sender_vendor(sender, subject)
        if fallback is not None:
            metadata.vendor = fallback
            metadata.field_confidence.vendor = min(
                metadata.field_confidence.vendor, INFERRED_VENDOR_CONFIDENCE
            )
