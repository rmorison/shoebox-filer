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
# What can sit between a printed number's groups, no-break space included.
_SEPARATORS = frozenset(
    " \t\n\r\u00a0\u2007\u202f-\u2010\u2011\u2012\u2013\u2014\u2015"
)
# Mask characters printed in place of a card's leading digits.
_MASK_CHARS = frozenset("•●∙·*xX#")
# Digits a printed card number runs to, its last group included: fewer
# leading digit groups are another number (a year, a member ID).
_CARD_DIGITS = range(12, 20)
# "last 4 digits", read as one word so its 4 isn't a number in between.
_LAST_FOUR = re.compile(r"\blast\s*(?:4|four)(?:\s*digits)?\b", re.IGNORECASE)
# A card that isn't a payment card: its number is the vendor's.
_OTHER_CARD = re.compile(
    r"\b(?:gift|loyalty|member|membership|library|id|insurance|health|club"
    r"|access|key)\s+card\b",
    re.IGNORECASE,
)
# Words that name a vendor's number: an account, policy or member number.
_VENDOR_WORDS = (
    r"account|acct|policy|member|membership|customer|meter|invoice|order"
    r"|reference|ref|confirmation|transaction|id|loan|contract|service"
)
_VENDOR_NUMBER = re.compile(rf"\b(?:{_VENDOR_WORDS})\b", re.IGNORECASE)
# Words that name the payer's card or bank account, or a payment from one.
# A phrase that names an account as the payer's takes "account" with it.
_STRONG_CUES = re.compile(
    # Up to two words may come between a payment and "from" ("by ACH"),
    # never one that names the vendor's number ("on loan").
    # "Charged to your account" may name the vendor's own prepaid account,
    # so "to" ties a number only through a card or bank word ("card",
    # "bank", "checking", "savings", "chequing").
    rf"\b(?:(?:paid|payment|debit|debited|withdrawn|drafted)"
    rf"(?:\s+(?!(?:{_VENDOR_WORDS})\b)[a-z]+){{0,2}}?"
    r"\s+(?:from|with)"
    r"(?:\s+(?:your|my|the))?(?:\s+(?:checking|savings|chequing|bank|card))?"
    r"(?:\s+account)?"
    r"|(?:charged|debited)\s+to(?:\s+(?:your|my|the))?"
    r"(?:\s+(?:checking|savings|chequing|bank|card)(?:\s+account)?)?"
    r"|(?:checking|savings|chequing|bank|card)\s+account"
    r"|card|visa|mastercard|master\s*card|amex|american\s+express|debit"
    r"|checking|chequing|savings)(?![a-z])",
    re.IGNORECASE,
)
# A payment phrase that ends in "account", and one with a card or bank word
# before "account" (which isn't bare).
_BARE_ACCOUNT = re.compile(r"\baccount$", re.IGNORECASE)
_BANK_ACCOUNT = re.compile(
    r"(?:checking|savings|chequing|bank|card)\s+account$", re.IGNORECASE
)
# Words that tie a number to a card only when nothing names it the vendor's.
_WEAK_CUES = re.compile(
    r"\b(?:ending(?!\s+balance)|ends\s+in|bank|lastfour)\b", re.IGNORECASE
)
# How far before a number its cue is looked for.
_CUE_REACH = 48


def _number_start(lead: str) -> tuple[int, bool]:
    """Where the printed number that ends ``lead`` starts, and whether
    it is masked.

    ``lead`` is the text just before a number's last group. The number
    runs back over mask groups (two or more mask characters) and digit
    groups, joined by separators, or by nothing where a mask meets digits
    (``5551XXXX1234``). When it has digit groups, it counts only at a
    card's length, mask characters included. A linear scan, so a long
    run of digits can't make it slow.
    """
    i = len(lead)
    start, masked, digits, length = i, False, False, 4
    after_mask = False  # the group just read is a mask
    while i > 0:
        j = i
        while j > 0 and lead[j - 1] in _SEPARATORS:
            j -= 1
        k = j
        if k > 0 and lead[k - 1] in _MASK_CHARS:
            while k > 0 and lead[k - 1] in _MASK_CHARS:
                k -= 1
            if j - k < 2:
                break
            masked, after_mask = True, True
        elif k > 0 and lead[k - 1].isdigit() and (j < i or after_mask):
            while k > 0 and lead[k - 1].isdigit():
                k -= 1
            digits, after_mask = True, False
        else:
            break
        length += j - k
        i = start = k
    if digits and length not in _CARD_DIGITS:
        return len(lead), False
    return start, masked


def _last(pattern: re.Pattern[str], text: str) -> int:
    """Where the last match of ``pattern`` in ``text`` ends, or -1."""
    ends = [m.end() for m in pattern.finditer(text)]
    return ends[-1] if ends else -1


def last4_is_tied(last4: str, text: str) -> bool:
    """Whether ``text`` ties ``last4`` to a card or bank account.

    ``last4`` must end a group of digits in ``text``. The words before
    the printed number it ends (within ``_CUE_REACH`` characters, after
    any other number) decide. When the nearest of them names a card or a
    payment from an account (``card``, ``Visa``, ``checking``, ``paid
    from``), it is tied, unless a word naming the vendor's number
    (``account``, ``member``, ``ID``, ``invoice``) comes after it. A
    weaker cue (``ending``, ``bank``, ``last 4 digits``; not ``ending
    balance``) or a mask (``••••1234``) ties it only when no such word is
    there at all. A payment from a bare account (``paid from your
    account``) ties it only with a mask or a weaker cue after the phrase,
    and no such word after it.
    """
    for match in _GROUP.finditer(text):
        if len(match.group(0)) < 4 or match.group(0)[-4:] != last4:
            continue
        lead = text[max(0, match.start() - _CUE_REACH) : match.start()]
        start, masked = _number_start(lead)
        lead = _LAST_FOUR.sub(" lastfour ", lead[:start])
        lead = _OTHER_CARD.sub(" member ", lead)
        # Only the words after any other number count.
        others = list(_GROUP.finditer(lead))
        if others:
            lead = lead[others[-1].end() :]
        # A label in the cell before counts only when this line has none.
        line_start = lead.rfind("\n") + 1
        if re.search(r"[A-Za-z]", lead[line_start:]):
            lead = lead[line_start:]
        strong = _last(_STRONG_CUES, lead)
        vendor = _last(
            _VENDOR_NUMBER, _STRONG_CUES.sub(lambda m: " " * len(m.group(0)), lead)
        )
        # "Debited from your account 0042" may be the vendor's prepaid
        # account: a payment from a bare account ties a number only with a
        # mask or a weak cue after it ("paid from account ending 1234"), and
        # no vendor word after it ("... for policy ending 1234"). A weak cue
        # before the phrase ("Bank transfer: ...") doesn't count.
        if (
            strong >= 0
            and _BARE_ACCOUNT.search(lead[:strong])
            and not _BANK_ACCOUNT.search(lead[:strong])
        ):
            if vendor < strong and (masked or _WEAK_CUES.search(lead[strong:])):
                return True
            continue
        if strong > vendor:
            return True
        if vendor < 0 and (masked or _WEAK_CUES.search(lead)):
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

# Single words of the generic names, for a processor's "PayPal Service".
_GENERIC_WORDS = frozenset(w for name in _GENERIC_NAMES for w in name.split())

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
# Payment processors and platforms, by the domain label before the suffix
# (paypal.com, paypal.co.uk). Their domain and their own name aren't the
# vendor; a merchant's name in the display name still is.
_PROCESSORS = frozenset(
    {
        "bill",
        "clover",
        "eventbrite",
        "freshbooks",
        "intuit",
        "invoice2go",
        "paypal",
        "quickbooks",
        "shopify",
        "shopifyemail",
        "square",
        "squareup",
        "stripe",
        "toast",
        "toasttab",
        "venmo",
        "xero",
        "zelle",
        "zellepay",
    }
)
# A "via" word in a display name, and the word after it. No leading run of
# spaces, so a long run can't make the match slow.
_VIA = re.compile(r"(?<!\S)\(?\bvia\s+(?=([^\W_]+))", re.IGNORECASE)
# Words a processor's own sender name may add to its name ("Square Inc.",
# "Shopify Email").
_COMPANY_WORDS = frozenset(
    {
        "co",
        "com",
        "corp",
        "email",
        "europe",
        "events",
        "gmbh",
        "inc",
        "limited",
        "llc",
        "ltd",
        "mail",
        "online",
        "payments",
        "pte",
        "tab",
        "uk",
        "via",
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
    return None if domain in _WEBMAIL else domain


def sender_vendor(
    sender: str | None, subject: str | None, body: str | None = None
) -> str | None:
    """The vendor the sender names, or None when it can't be trusted.

    The display name, unless it is generic or a label; then the domain.
    None for a forwarded email (a forward's subject prefix, or a forward's
    marker in ``body``: the sender is whoever forwarded it), a webmail
    sender, or no sender at all (a Drive item). A payment processor's
    sender gives the merchant's name it sends under, never its own name or
    domain.
    """
    if not sender or _FORWARD.match(subject or ""):
        return None
    if body is not None and _FORWARD_MARKER.search(body):
        return None
    name, address = parseaddr(sender)
    domain = _domain_name(address)
    if domain is None:
        return None
    processor = domain.split(".")[0] in _PROCESSORS
    # "Acme Coffee via Square": the merchant's name is before the first
    # "via" that a processor's name directly follows ("Bella Via Ristorante
    # via Square" keeps "Bella Via Ristorante").
    for via in _VIA.finditer(name):
        if via.group(1).casefold() in _PROCESSORS:
            name = name[: via.start()]
            break
    name = name.strip().strip("\"'").strip()
    words = set(_normal(name).split())
    if (
        name
        and "@" not in name
        and _normal(name) not in _GENERIC_NAMES
        and not is_label_vendor(name)
        # A processor's name made only of its own and mailbox words, from
        # any domain ("Shopify" sending from its own mail domain).
        and not words <= _PROCESSORS | _GENERIC_WORDS | _COMPANY_WORDS
    ):
        return name
    return None if processor else domain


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
