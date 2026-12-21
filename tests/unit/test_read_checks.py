"""The checks on a reading: last4 tied to a card, and label vendors.

Every receipt here is made up: the shapes are those of bill-pay,
subscription, utility, insurance, coworking and store receipts.
"""

from __future__ import annotations

import re
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from receipt_index.extraction import (
    _SYSTEM_PROMPT,
    DOCUMENT_SYSTEM_PROMPT,
    extract_from_rendition,
    extract_metadata,
)
from receipt_index.models import Attachment, RawReceipt, ReceiptMetadata
from receipt_index.read_checks import (
    INFERRED_VENDOR_CONFIDENCE,
    LABEL_VENDORS,
    check_reading,
    is_label_vendor,
    last4_is_tied,
    sender_vendor,
)
from tests.pdfs import make_pdf

# ---------------------------------------------------------------------------
# last4 against the text
# ---------------------------------------------------------------------------

_BILL_PAY = (
    "Gas Co. payment received\n"
    "Gas Co. payment, account 12-345-6789-0042, paid from checking ending 1234\n"
    "Amount 84.10"
)
_SUBSCRIPTION = (
    "Thanks for renewing your membership.\nMember ID 5550 1234\nVisa ending 4242"
)
_INSURANCE = "Premium payment received\nPolicy number HX-0099-3377\nAmount 210.00"
_UTILITY = "Water District\nCustomer account 000123-0042\nAutopay scheduled"


@pytest.mark.parametrize(
    ("text", "last4", "tied"),
    [
        (_BILL_PAY, "1234", True),
        (_BILL_PAY, "0042", False),
        (_SUBSCRIPTION, "4242", True),
        (_SUBSCRIPTION, "1234", False),
        (_INSURANCE, "3377", False),
        (_UTILITY, "0042", False),
        ("Paid with Visa •••• 4242", "4242", True),
        ("Card: XXXX-XXXX-XXXX-4242", "4242", True),
        ("************4242", "4242", True),
        ("Mastercard 5555 4444 3333 1111", "1111", True),
        ("Debit card 1111", "1111", True),
        ("Paid from savings account ending 9876", "9876", True),
        # A label on the line before: an HTML table's cells.
        ("Payment method\nVisa ending in\n1234", "1234", True),
        ("Customer account\n0042", "0042", False),
        # Masked or "ending", but named the vendor's account.
        ("Account number: ****0042", "0042", False),
        ("Account XXXX0042", "0042", False),
        ("Account ending in 0042", "0042", False),
        ("Paid from account ending 1234", "1234", True),
        ("Paid via bank transfer, reference 98761234", "1234", False),
        ("Credit Union member 4242", "4242", False),
        ("Member card 5550 1234", "1234", False),
        ("Gift card ending 7777", "7777", False),
        # Layouts a real card is printed in.
        ("Mastercard1234", "1234", True),
        ("Card ending in 1234 12.50", "1234", True),
        ("Last 4 digits: 1234", "1234", True),
        ("••••\xa01234", "1234", True),
        ("Card No.: XXXX1234", "1234", True),
        ("Paid from checking account ending 1234", "1234", True),
        ("Citi Rewards card ending in 1234", "1234", True),
        ("Amazon Store Card ending in 1234", "1234", True),
        ("Discover ending 1234", "1234", True),
        # A card word before the vendor's number doesn't tie it.
        ("Payment: Visa\nLoyalty account: ****0042", "0042", False),
        ("Card\nMember ID: 0042", "0042", False),
        ("Payment method: Card\nInvoice No. 1234", "1234", False),
        ("Paid with Visa\nTransaction ID 5512341234", "1234", False),
        ("Card: Visa ID 1234", "1234", False),
        ("Paid with gift card 1234", "1234", False),
        # Card words inside other words, and words that aren't cards.
        ("Scorecard: 1234", "1234", False),
        ("DISCOVER2024 1234", "1234", False),
        ("Discover more at 1234 Main St", "1234", False),
        ("Store credit 1234", "1234", False),
        # Leading digits joined to a mask: the vendor's account, or a card.
        ("Account Number: 5551XXXX1234", "1234", False),
        ("Account number: 12-34XX-XXXX-1234", "1234", False),
        ("Visa 411111XXXXXX1234", "1234", True),
        # A payment from the payer's account, however it is worded.
        ("Direct debit from account ending 1234", "1234", True),
        ("Payment from account ending 1234", "1234", True),
        ("Paid by ACH from account ending 1234", "1234", True),
        ("Payment to account 12345-0042", "0042", False),
        ("Debited to account ending 1234", "1234", False),
        ("$20.00 debited to your account 0042", "0042", False),
        ("Charged to your account 0042", "0042", False),
        ("Charged to your card 1234", "1234", True),
        ("$2.50 debited from your account 0042", "0042", False),
        ("Payment from your account 0042", "0042", False),
        ("Paid with your account 0042", "0042", False),
        ("Paid from account XXXX1234", "1234", True),
        ("Debited from your checking account 1234", "1234", True),
        ("Bank transfer: debited from your account 0042", "0042", False),
        ("Billing period ending: paid from your account 0042", "0042", False),
        ("paid from your card  account 1234", "1234", True),
        ("paid from your savings  account 1234", "1234", True),
        ("Auto-pay debited from your account for policy ending 1234", "1234", False),
        ("Paid from your account at Acme Bank for invoice 1234", "1234", False),
        ("Paid from your account for member ID ••••1234", "1234", False),
        ("Debited from your account, ending balance 1234", "1234", False),
        # A vendor-number word between the payment and "from" unties it.
        ("Payment on loan with account 0042", "0042", False),
        ("Payment for policy from account 0042", "0042", False),
        ("Payment of invoice from account XXXX1234", "1234", False),
        # Nor does one before another number.
        ("Card on file 0001, invoice 4242", "4242", False),
        # Not in the text at all.
        ("Thanks for your order", "4242", False),
    ],
    ids=[
        "bill-pay checking",
        "bill-pay account number",
        "subscription visa",
        "subscription member id",
        "insurance policy number",
        "utility account number",
        "masked bullets",
        "masked xs",
        "masked stars",
        "card brand before full number",
        "debit card",
        "savings ending",
        "label on the line before",
        "vendor label on the line before",
        "masked account",
        "masked account xs",
        "account ending",
        "paid from account ending",
        "bank transfer reference",
        "credit union member",
        "member card",
        "gift card ending",
        "minified html",
        "amount after the card",
        "last 4 digits",
        "no-break space after the mask",
        "card no",
        "paid from checking account",
        "rewards card",
        "store card",
        "discover ending",
        "card word then loyalty account",
        "card then member id",
        "card then invoice no",
        "visa then transaction id",
        "visa then id",
        "paid with gift card",
        "scorecard",
        "year after discover",
        "discover the verb",
        "store credit",
        "account digits then mask",
        "account grouped digits and mask",
        "visa digits then mask",
        "direct debit from account",
        "payment from account",
        "paid by ach from account",
        "payment to the vendor's account",
        "debited to an account is unsure",
        "debited to your vendor account",
        "charged to your vendor account",
        "charged to your card",
        "debited from a bare account",
        "payment from a bare account",
        "paid with a bare account",
        "paid from a masked account",
        "debited from checking",
        "weak cue before a bare account",
        "ending before a bare account",
        "card account two spaces",
        "savings account two spaces",
        "bare account then policy",
        "bare account then invoice",
        "bare account then member id",
        "ending balance",
        "payment on loan",
        "payment for policy",
        "payment of invoice",
        "cue before another number",
        "absent",
    ],
)
def test_last4_is_tied(text: str, last4: str, tied: bool) -> None:
    assert last4_is_tied(last4, text) is tied


@pytest.mark.parametrize(
    "text",
    [
        "Ref " + "9" * 60 + " Visa 1234",
        "1" * 5000 + "a1234",
        "1 " * 5000 + "1234",
        "•" * 5000 + "1234",
        ("12 " * 20 + "x") * 2000 + "1234",
    ],
    ids=["long reference", "digit run", "spaced digits", "mask run", "repeated"],
)
def test_long_runs_are_read_in_linear_time(text: str) -> None:
    # The check runs over whole emails and PDF text: no regex backtracking.
    began = time.perf_counter()
    last4_is_tied("1234", text)
    assert time.perf_counter() - began < 0.5


@pytest.mark.parametrize(
    "name",
    ["Acme" + " " * 5000 + "x", "via " * 5000 + "Square", "Acme " + "via  " * 5000],
    ids=["space run", "via run", "via and spaces"],
)
def test_long_display_names_are_read_in_linear_time(name: str) -> None:
    began = time.perf_counter()
    sender_vendor(f'"{name}" <r@squareup.com>', "Receipt")
    assert time.perf_counter() - began < 0.5


def _metadata(**overrides: Any) -> ReceiptMetadata:
    values: dict[str, Any] = {
        "vendor": "Gas Co.",
        "amount": Decimal("84.10"),
        "paid_amount": Decimal("84.10"),
        "date": date(2026, 10, 27),
        "confidence": 0.9,
        "field_confidence": {
            "vendor": 0.9,
            "amount": 0.9,
            "paid_amount": 0.9,
            "date": 0.9,
            "payment": 0.8,
        },
        "payment": {"method": "bank", "last4": "0042", "payer": None},
    }
    values.update(overrides)
    return ReceiptMetadata.model_validate(values)


class TestLast4OnAReading:
    def test_an_untied_last4_is_dropped(self) -> None:
        metadata = _metadata(
            payment={"method": "bank", "last4": "0042", "payer": "J DOE"}
        )
        check_reading(metadata, text=_BILL_PAY, sender=None, subject=None)
        assert metadata.payment is not None
        assert metadata.payment.last4 is None
        assert (metadata.payment.method, metadata.payment.payer) == ("bank", "J DOE")
        assert metadata.field_confidence.payment == 0.8

    def test_a_tied_last4_is_kept(self) -> None:
        metadata = _metadata(payment={"method": "bank", "last4": "1234"})
        check_reading(metadata, text=_BILL_PAY, sender=None, subject=None)
        assert metadata.payment is not None
        assert metadata.payment.last4 == "1234"

    def test_a_payment_left_empty_goes_with_its_confidence(self) -> None:
        metadata = _metadata(payment={"last4": "3377"})
        check_reading(metadata, text=_INSURANCE, sender=None, subject=None)
        assert metadata.payment is None
        assert metadata.field_confidence.payment is None

    def test_no_text_means_no_check(self) -> None:
        # A scan or image: the digits can't be checked here.
        metadata = _metadata(payment={"method": "card", "last4": "0042"})
        check_reading(metadata, text=None, sender=None, subject=None)
        assert metadata.payment is not None
        assert metadata.payment.last4 == "0042"


# ---------------------------------------------------------------------------
# Label vendors and the sender
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "vendor",
    [
        "Operator Name",
        "operator name:",
        "Merchant",
        "VENDOR",
        "Unknown",
        "Unknown Vendor",
        "N/A",
        "  ",
        "{{operator_name}}",
        "[Vendor]",
        "<Company Name>",
    ],
)
def test_labels(vendor: str) -> None:
    assert is_label_vendor(vendor)


def test_labels_are_plain_ascii() -> None:
    # The needs-review SQL normalizes with lower() and [^[:alnum:]]+, which
    # agree with _normal() (casefold, \W) only for ASCII letters and digits.
    for label in LABEL_VENDORS:
        assert re.fullmatch(r"[a-z0-9 ]*", label), label


@pytest.mark.parametrize(
    "vendor",
    [
        "Acme Parking (U.S.), LLC",
        "Hub Desk",
        "Unknown Mortals Records",
        "Merchant Square Cafe",
        "X & Associates",
    ],
)
def test_names(vendor: str) -> None:
    assert not is_label_vendor(vendor)


@pytest.mark.parametrize(
    ("sender", "subject", "vendor"),
    [
        ("Hub Desk <billing@hubdesk.example>", "Your invoice", "Hub Desk"),
        ('"Hub Desk" <billing@hubdesk.example>', "Your invoice", "Hub Desk"),
        ("No Reply <no-reply@mail.gasco.example>", "Payment", "gasco.example"),
        ("Billing <billing@water.example.co.uk>", "Bill", "example.co.uk"),
        ("Operator Name <hello@hubdesk.example>", "Invoice", "hubdesk.example"),
        ("billing@hubdesk.example", "Invoice", "hubdesk.example"),
        ('"user@example.com" <user@example.com>', "Invoice", "example.com"),
        ("Hub Desk <billing@hubdesk.example>", "Fwd: Your invoice", None),
        ("Hub Desk <billing@hubdesk.example>", "FW: Your invoice", None),
        ("Hub Desk <billing@hubdesk.example>", "Re: Fwd: Your invoice", None),
        ("Hub Desk <billing@hubdesk.example>", "WG: Rechnung", None),
        ("PayPal <service@paypal.com>", "Receipt", None),
        ("PayPal <service@paypal.co.uk>", "Receipt", None),
        ("Acme Coffee <receipts@messaging.squareup.com>", "Receipt", "Acme Coffee"),
        ("receipts@stripe.com", "Receipt", None),
        ("Square One Pizza <r@squareup.com>", "Receipt", "Square One Pizza"),
        ("Acme Coffee (via Square) <r@squareup.com>", "Receipt", "Acme Coffee"),
        ("PayPal Service <service@paypal.com>", "Receipt", None),
        ("Shopify <mailer@shopify.com>", "Receipt", None),
        ("Bella Via Ristorante <x@bella.example>", "Receipt", "Bella Via Ristorante"),
        ("Via Rail <x@viarail.example>", "Receipt", "Via Rail"),
        ("Clover <x@cloverfoodlab.example>", "Receipt", "cloverfoodlab.example"),
        ("Shopify <mailer@shopifyemail.com>", "Receipt", None),
        ("Stripe <x@acme.example>", "Receipt", "acme.example"),
        (
            "Bella Via Ristorante via Square <r@squareup.com>",
            "Receipt",
            "Bella Via Ristorante",
        ),
        (
            "Acme Coffee via Paddle <x@paddle.example>",
            "Receipt",
            "Acme Coffee via Paddle",
        ),
        ("Square Inc. <a@squareup.com>", "Receipt", None),
        ("Shopify Email <a@shopifyemail.com>", "Receipt", None),
        ("Toast Tab <a@toasttab.com>", "Receipt", None),
        ("Acme via Square via Stripe <a@stripe.com>", "Receipt", "Acme"),
        (
            "Acme via Paddle Square Bakery <a@acme.example>",
            "Receipt",
            "Acme via Paddle Square Bakery",
        ),
        ("Acme via  Square <a@squareup.com>", "Receipt", "Acme"),
        ("Xero Limited <a@xero.com>", "Receipt", None),
        ("QuickBooks Online <a@intuit.com>", "Receipt", None),
        ("PayPal Europe <a@paypal.com>", "Receipt", None),
        ("Bill.com <a@bill.com>", "Receipt", None),
        ("via via Square <a@squareup.com>", "Receipt", None),
        ("PayPal Pte. Ltd. <a@paypal.com>", "Receipt", None),
        ("PayPal UK <a@paypal.co.uk>", "Receipt", None),
        ("A Person <someone@gmail.com>", "Receipt", None),
        ("", "Receipt", None),
        (None, None, None),
        ("not an address", "Receipt", None),
    ],
    ids=[
        "display name",
        "quoted display name",
        "no-reply name falls to domain",
        "country second level",
        "label as display name",
        "bare address",
        "address as display name",
        "forwarded",
        "forwarded FW",
        "reply to a forward",
        "forwarded WG",
        "payment processor",
        "payment processor abroad",
        "merchant through a processor",
        "processor address only",
        "merchant name with a processor word",
        "merchant via processor",
        "processor name with a mailbox word",
        "platform",
        "via inside a name",
        "via first",
        "processor word on another domain",
        "processor mail domain",
        "processor name on a merchant domain",
        "last via",
        "unlisted processor kept whole",
        "processor with a company suffix",
        "processor with a mail word",
        "processor two words",
        "two processors",
        "processor word not straight after via",
        "via and two spaces",
        "processor limited",
        "processor online",
        "processor region",
        "processor domain as name",
        "via twice",
        "processor pte ltd",
        "processor uk",
        "webmail",
        "empty",
        "drive item",
        "no address",
    ],
)
def test_sender_vendor(sender: str | None, subject: str | None, vendor: str) -> None:
    assert sender_vendor(sender, subject) == vendor


class TestVendorOnAReading:
    def test_coworking_template_label_falls_back_to_sender(self) -> None:
        metadata = _metadata(vendor="Operator Name", payment=None)
        check_reading(
            metadata,
            text=None,
            sender="Hub Desk <billing@hubdesk.example>",
            subject="Your invoice for October",
        )
        assert metadata.vendor == "Hub Desk"
        assert metadata.field_confidence.vendor == INFERRED_VENDOR_CONFIDENCE

    def test_utility_unknown_from_no_reply_takes_the_domain(self) -> None:
        metadata = _metadata(vendor="Unknown", payment=None)
        check_reading(
            metadata,
            text=None,
            sender="no-reply@notices.gasco.example",
            subject="Your payment",
        )
        assert metadata.vendor == "gasco.example"

    @pytest.mark.parametrize(
        "marker",
        [
            "---------- Forwarded message ---------",
            "-----Original Message-----",
            "Begin forwarded message:",
        ],
    )
    def test_a_forward_marked_in_the_body_keeps_the_label(self, marker: str) -> None:
        # The subject was edited: the body still shows the forward.
        metadata = _metadata(vendor="Unknown", payment=None)
        check_reading(
            metadata,
            text=None,
            body=f"Subject: Invoice\n\n{marker}\nFrom: billing@gasco.example",
            sender="A Person <someone@work.example>",
            subject="Invoice",
        )
        assert metadata.vendor == "Unknown"

    def test_a_lower_confidence_is_kept(self) -> None:
        metadata = _metadata(vendor="Unknown", payment=None)
        metadata.field_confidence.vendor = 0.2
        check_reading(
            metadata, text=None, sender="billing@hubdesk.example", subject="Bill"
        )
        assert metadata.field_confidence.vendor == 0.2

    @pytest.mark.parametrize(
        ("sender", "subject"),
        [
            ("Hub Desk <billing@hubdesk.example>", "Fwd: Your invoice"),
            (None, None),
        ],
        ids=["forwarded", "drive item"],
    )
    def test_without_a_trusted_sender_the_label_stays(
        self, sender: str | None, subject: str | None
    ) -> None:
        # needs-review lists it (tests/integration/test_needs_review_reads.py).
        metadata = _metadata(vendor="Unknown", payment=None)
        check_reading(metadata, text=None, sender=sender, subject=subject)
        assert metadata.vendor == "Unknown"
        assert metadata.field_confidence.vendor == 0.9

    def test_a_real_vendor_is_untouched(self) -> None:
        metadata = _metadata(vendor="Acme Parking (U.S.), LLC", payment=None)
        check_reading(
            metadata,
            text=None,
            sender="Hub Desk <billing@hubdesk.example>",
            subject="Receipt",
        )
        assert metadata.vendor == "Acme Parking (U.S.), LLC"
        assert metadata.field_confidence.vendor == 0.9


# ---------------------------------------------------------------------------
# The prompt rules (version 9)
# ---------------------------------------------------------------------------

_VERSION_9_RULES = (
    "Only the payer's card or bank account that the payment came from",
    "The vendor's account, policy, member, customer, meter, invoice or order "
    "number is never last4. Use null when unsure.",
    'Never a label or placeholder from a template ("Operator Name", "Merchant", '
    '"Vendor", "Unknown").',
    "When no merchant or seller is named, the issuing organisation (an agency, "
    "court, utility district or school).",
    "An exchange (items returned and others bought on one receipt) is a "
    "purchase: amount and paid_amount are the net charged, 0 when it was even.",
    "When no total can be read, use 0 with an amount confidence below 0.5.",
)


@pytest.mark.parametrize("prompt", [_SYSTEM_PROMPT, DOCUMENT_SYSTEM_PROMPT])
@pytest.mark.parametrize("rule", _VERSION_9_RULES)
def test_both_prompts_carry_the_version_9_rules(prompt: str, rule: str) -> None:
    assert rule in " ".join(prompt.split())


# ---------------------------------------------------------------------------
# What each extraction path gives the checks
# ---------------------------------------------------------------------------


def _agent() -> MagicMock:
    usage = MagicMock()
    usage.input_tokens, usage.output_tokens = 100, 50
    usage.cache_read_tokens, usage.requests = 0, 1
    result = MagicMock()
    result.output = _metadata(payment=None)
    result.usage = usage
    agent = MagicMock()
    agent.run_sync.return_value = result
    return agent


def _raw(**fields: Any) -> RawReceipt:
    values: dict[str, Any] = {
        "source_id": "<a@example.com>",
        "source_name": "mail",
        "source_type": "imap",
        "date": datetime(2026, 10, 27, tzinfo=UTC),
        "subject": "Your invoice",
        "sender": "Hub Desk <billing@hubdesk.example>",
        "text_body": "Paid with Visa ending 4242",
    }
    values.update(fields)
    return RawReceipt(**values)


class TestPathsGiveTheChecks:
    def test_a_text_email_gives_its_text_and_sender(self) -> None:
        with patch("receipt_index.extraction.check_reading") as check:
            extract_metadata(_raw(), agent=_agent())
        kwargs = check.call_args.kwargs
        assert "Paid with Visa ending 4242" in kwargs["text"]
        assert kwargs["sender"] == "Hub Desk <billing@hubdesk.example>"
        assert kwargs["subject"] == "Your invoice"

    def test_an_email_with_an_image_gives_no_text(self) -> None:
        raw = _raw(attachments=[Attachment("shot.png", "image/png", b"\x89PNG")])
        with patch("receipt_index.extraction.check_reading") as check:
            extract_metadata(raw, agent=_agent())
        kwargs = check.call_args.kwargs
        assert kwargs["text"] is None
        assert kwargs["sender"] == "Hub Desk <billing@hubdesk.example>"
        assert "Paid with Visa ending 4242" in kwargs["body"]

    def test_a_drive_pdf_gives_its_text_and_no_sender(self) -> None:
        pdf = make_pdf("Hub Desk invoice\nPaid with Visa ending 4242\nTotal 120.00")
        raw = _raw(
            source_type="gdrive",
            subject="",
            sender="",
            text_body=None,
            file_name="invoice.pdf",
            file_content=pdf,
            file_content_type="application/pdf",
        )
        with patch("receipt_index.extraction.check_reading") as check:
            extract_metadata(raw, agent=_agent())
        kwargs = check.call_args.kwargs
        assert "Visa ending 4242" in kwargs["text"]
        assert kwargs["sender"] is None

    def test_a_drive_image_gives_nothing(self) -> None:
        raw = _raw(
            source_type="gdrive",
            file_content=b"\x89PNG",
            file_content_type="image/png",
        )
        with patch("receipt_index.extraction.check_reading") as check:
            extract_metadata(raw, agent=_agent())
        assert check.call_args.kwargs == {
            "text": None,
            "sender": None,
            "subject": None,
            "body": None,
        }

    def test_a_rendition_gives_its_text_and_the_stored_sender(self) -> None:
        pdf = make_pdf("Hub Desk invoice\nPaid with Visa ending 4242\nTotal 120.00")
        with patch("receipt_index.extraction.check_reading") as check:
            extract_from_rendition(
                pdf,
                subject="Fwd: Your invoice",
                sender="Hub Desk <billing@hubdesk.example>",
                agent=_agent(),
            )
        kwargs = check.call_args.kwargs
        assert "Visa ending 4242" in kwargs["text"]
        assert kwargs["subject"] == "Fwd: Your invoice"
        assert kwargs["sender"] == "Hub Desk <billing@hubdesk.example>"
