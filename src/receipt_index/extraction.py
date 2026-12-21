"""LLM-based metadata extraction using pydantic-ai."""

from __future__ import annotations

import functools
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any, Final, ParamSpec, TypeVar

from pydantic_ai import Agent, BinaryContent, capture_run_messages
from pydantic_ai.capabilities import RaiseContentFilterError
from pydantic_ai.exceptions import ContentFilterError
from pydantic_ai.usage import RunUsage

from receipt_index.llm import (
    OutputCeilingReachedError,
    StopAtCeiling,
    anthropic_model,
    quiet_payload_loggers,
    was_retried,
    with_ceiling,
)
from receipt_index.models import (
    Attachment,
    ExtractionResult,
    RawReceipt,
    ReceiptMetadata,
    ReceiptMetadataNoItems,
)
from receipt_index.read_checks import check_reading

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from pydantic_ai.messages import ModelMessage

logger = logging.getLogger(__name__)

_P = ParamSpec("_P")
_R = TypeVar("_R")

# Raised whenever the prompts or the output model change; every extraction
# run records it. 0 means a receipt has no extraction history; 1 was the
# paid-amount prompt, which was never recorded. 3 added receipt_link, and
# likely receipt link URLs in the text of an HTML-only email. 4 sends a
# scanned PDF attachment (no text layer) to the model as a document. 5 added
# order_number and payment, with their field confidences. 6 added kind, and
# asks a refund or credit for the original order number it refers to. 7 added
# line_items, line_items_complete and the mark on an attachment left out. 8
# asks for more items than are kept. 9 ties last4 to the payer's card or bank
# account, keeps labels out of vendor (with the issuing organisation when no
# merchant is named), and reads an exchange and an unreadable total.
EXTRACTION_PROMPT_VERSION = 9

# The most output tokens for one reading, thinking included. 100 line items
# took about 10,000 when measured with names of 32 characters, and 15,484 with
# names of 174, so they fit up to an average of about 290, by estimate. Past
# the limit the receipt is read again without its items. At 112 tokens a
# second or more the limit is reached inside the request timeout
# (llm.LLM_REQUEST_TIMEOUT_SECONDS).
EXTRACTION_OUTPUT_TOKENS: Final = 20_000

# The amount, paid-amount and field-confidence rules, shared by both prompts
# so that they can't drift apart. See the receipt data-model design, §1 and §2.
_AMOUNT_RULES = """\
- amount: The order, invoice or statement total as the document states it \
(numeric, e.g. 42.99). May be 0 for prepaid items (e.g. prepaid postage). An \
exchange (items returned and others bought on one receipt) is a purchase: \
amount and paid_amount are the net charged, 0 when it was even. When no total \
can be read, use 0 with an amount confidence below 0.5.
- paid_amount: What this transaction charged to the payer's payment methods \
(card, bank account, wallet or cash), or for a refund, what was returned to \
them. Rules:
  - Include tax, shipping and tip; it is after discounts and coupons.
  - Exclude anything paid with gift cards, store credit, points or vouchers; \
they never reach a bank or card statement. When they were used, say in the \
description how much and with what.
  - For an invoice or statement that shows a payment, use the payment, not \
the balance or the invoice total.
  - For an order charged in parts (for example on each shipment), use what \
this document says was charged.
  - A pre-authorization or hold is not a payment.
  - When the document shows that nothing has been paid (an unpaid invoice), \
use 0.
  - For a refund, what was returned to the payer's payment methods, excluding \
any part returned as store credit, a gift card or points. It is never \
negative: use 0 when all of it was returned as store credit, a gift card or \
points.
  - For a purchase, when the document shows a payment (a card or account \
line with an amount, "paid", "amount charged"), give it, even when it equals \
the total. For \
cash, it is the amount charged, net of change, not the cash tendered. A \
payment method named with no amount (a card on file, a guarantee, "payment \
method: card ending 1234") does not show what was paid. Don't assume the \
total was paid when no payment is shown. When the document does not say what \
was paid or returned, use null: null means not known, and 0 means nothing was \
charged.
"""

# The parts of both prompts that ask for line items. The second reading of a
# receipt too long for the output limit leaves them out (_without_items).
_LINE_ITEM_CONFIDENCE = """\
 For line_items: your confidence in the list, or null when it is empty.\
"""

_FIELD_CONFIDENCE_RULE = f"""\
- field_confidence: Your confidence in each of vendor, amount, paid_amount and \
date, from 0.0 to 1.0. Each is always a number, even when paid_amount is null \
(then it is your confidence that the document does not say what was paid). Go \
below 0.5 when a figure is inferred rather than printed on the document. For \
order_number, payment and kind: your confidence in each, or null when the \
field is null.{_LINE_ITEM_CONFIDENCE}
"""

# What the vendor is never, and what it is when no merchant is named. Shared
# by both prompts; read_checks.check_reading holds the first part in code.
_VENDOR_RULE = """\
  Never a label or placeholder from a template ("Operator Name", "Merchant", \
"Vendor", "Unknown"). When no merchant or seller is named, the issuing \
organisation (an agency, court, utility district or school).
"""

# The order number and payment fields, shared by both prompts. See the receipt
# data-model design, §4. Only the last four digits of a card are ever kept.
_ORDER_PAYMENT_RULES = """\
- order_number: The order, confirmation or invoice number as printed, without \
its label (for "Order #A-100" give "A-100"). When several are shown, the order \
number. For a refund or credit, the original order or invoice number it \
refers to when the document shows one, rather than the refund's own reference \
number. Use null when there is none.
- payment: How this document says it was paid, or null when it shows no \
payment details. A card named with no amount still counts here. Its fields:
  - method: one of card, bank, wallet, cash, transfer or other (null when \
not shown).
  - last4: only the last four digits of the card or account number, even when \
the document shows more (null when not shown). Only the payer's card or bank \
account that the payment came from, and only when the document ties the \
digits to it ("card ending 1234", "Visa ••••1234", "paid from checking \
ending 1234", "debit card"). The vendor's account, policy, member, customer, \
meter, invoice or order number is never last4. Use null when unsure.
  - payer: the cardholder or bill-to name as printed (null when not shown), \
not the person who sent or forwarded the email.
Never write more than the last four digits of a card or account number \
anywhere in your output, the description included.
"""

# What the document is, which sets the sign of its amount in a total. Shared
# by both prompts. See the receipt data-model design, §6.
_KIND_RULES = """\
- kind: one of purchase, refund, credit or statement. Rules:
  - purchase: a charge or payment for goods or services: a receipt, an order \
confirmation, an invoice or bill (one for a single service period included), \
or a payment confirmation.
  - refund: money returned for an earlier purchase: a return, a cancellation, \
a reversal or a chargeback.
  - credit: a credit that is not money returned for one purchase: a credit \
memo, an account or statement credit, a goodwill credit or a rebate.
  - statement: a periodic statement whose transactions are charged or \
receipted elsewhere: card and bank statements, and vendor statements that \
summarise orders already receipted. A statement that bills a new charge for \
its own period (a utility, phone or subscription statement) is a purchase.
  When you are unsure, use purchase with a low kind confidence. amount and \
paid_amount are never negative, whatever the kind.
"""

# The receipt's own items, shared by both prompts. See the receipt data-model
# design, §5. Gift card codes and licence keys can't be recognised by code, so
# leaving them out rests on this alone. More items are asked for than are kept
# (MAX_LINE_ITEMS), so a receipt with exactly that many isn't at the edge of
# the instruction, and cutting a longer list doesn't rest on the model's word.
_LINE_ITEM_RULES = """\
- line_items: The goods or services the receipt lists one by one, in the \
document's order, the first 110 at most. Each has a description as printed \
(without its prices) and, where printed, a quantity, unit_price, line_total \
and sku (the SKU, item, product or part number). Rules:
  - Tax, shipping, delivery, tips, order-wide fees, subtotals, totals and \
payments are not items.
  - A discount or coupon printed on its own line is an item with a negative \
line_total.
  - On a refund or credit, give what was returned as positive amounts, as \
amount is, even when they are printed as negative. On a statement, leave \
line_items empty.
  - Every value is text. Write a number plainly, with a point for decimals \
("1234.56", "-2.50"), and use "" for anything not printed. Never work out a \
price or a quantity.
  - Leave out gift card codes, licence keys, activation codes, and card or \
account numbers, even when printed on an item's line.
- line_items_complete: true when line_items holds every item the receipt \
lists, or the receipt lists none. false when the receipt lists an item that \
isn't in line_items (left out, cut off, unreadable), when the receipt says \
there are items but doesn't list them, or when an attachment that may hold \
items is marked "(content not included)". Leaving out tax, shipping, a \
payment or a code doesn't make it false.
"""

# A receipt that is only a link to a hosted receipt. Shared by both prompts.
_RECEIPT_LINK_RULE = """\
- receipt_link: When the receipt's details (the amounts, the items) are not \
in the document and are only behind a link to a hosted receipt (for example \
"View your receipt"), give that link's full URL exactly as written, and use \
a confidence below 0.5. Still give vendor, amount (0 when no amount is \
shown) and date (the date of the document when no purchase date is shown). \
Use null when the receipt's details are in the \
document, its text or its attachments, even if it also has a link to view \
them online. Use null too when there is no such link.
"""

_SYSTEM_PROMPT = f"""\
You are a receipt metadata extractor. Given an email that contains or forwards \
a receipt, extract the following fields:

- vendor: The canonical business name (e.g. "Amazon", not "no-reply@amazon.com")
{_VENDOR_RULE}\
{_AMOUNT_RULES}\
- currency: ISO 4217 currency code (e.g. "USD", "CAD", "EUR")
- date: The purchase/transaction date (YYYY-MM-DD), NOT the email send date
- description: Brief summary of what was purchased (optional)
{_ORDER_PAYMENT_RULES}\
{_KIND_RULES}\
- confidence: Your confidence in the extraction from 0.0 to 1.0. \
Use below 0.5 if the email may not be a receipt or key fields are uncertain.
{_FIELD_CONFIDENCE_RULE}\
- receipt_document: Which part of the email holds the receipt: the file name \
of the attachment exactly as listed under "Attachments", or "body" when the \
receipt is in the email text itself. Use null when you can't tell, for \
example when the only attachment holds terms and conditions.
{_RECEIPT_LINK_RULE}\
{_LINE_ITEM_RULES}\

If PDF attachment content is provided below the email body, use it as additional \
context for extraction. The PDF content often contains the detailed receipt with \
amounts and line items that may not appear in the email body.

A PDF attachment with no text layer (a scan) is sent as a document after a line \
"--- PDF Attachment (scanned): <file name> ---". Read the receipt from it, and \
when it holds the receipt, give that file name as receipt_document.

If image attachments are provided, they are likely a screenshot or photo of the \
receipt itself (the email body may be empty) — extract the receipt details from \
the image.

Payment confirmations (Zelle, Venmo, PayPal, bank transfers, wire transfers) are \
valid receipts; the vendor is the payment recipient. Use high confidence when the \
amount, recipient, and date are clearly visible.

Handle forwarded receipts by looking at the original receipt content. \
If the currency is not stated, assume USD.\
"""

DOCUMENT_SYSTEM_PROMPT = f"""\
You are a receipt metadata extractor. Given a receipt document (scanned image \
or PDF), extract the following fields:

- vendor: The business name on the receipt (or payment recipient)
{_VENDOR_RULE}\
{_AMOUNT_RULES}\
- currency: ISO 4217 currency code (e.g. "USD")
- date: The transaction date (YYYY-MM-DD)
- description: Brief summary of what was purchased (optional)
{_ORDER_PAYMENT_RULES}\
{_KIND_RULES}\
- confidence: Your confidence in the extraction from 0.0 to 1.0. \
Use below 0.5 if this does not appear to be a receipt or key fields are unclear.
{_FIELD_CONFIDENCE_RULE}\
{_RECEIPT_LINK_RULE}\
{_LINE_ITEM_RULES}
Payment confirmations (Zelle, Venmo, PayPal, bank transfers, wire transfers) \
are valid receipts. The vendor is the payment recipient. Use high confidence \
if the amount, recipient, and date are clearly visible.

If the currency is not stated, assume USD.\
"""

# Minimum non-whitespace characters for PDF text to be considered sufficient.
# Matches the threshold used in pdf_reader.py.
_MIN_TEXT_LENGTH = 20

# Scanned PDF attachments sent to the model as documents, per email. Every
# page costs input tokens for its text and its image, so these bound one
# email's cost: a scanned receipt or invoice runs to a page or three, and a
# longer scan is unlikely to be a receipt. The byte cap, which image
# attachments count toward too, keeps the request, after base64, under the
# Messages API's 32 MB limit.
_MAX_EMAIL_PDF_DOCUMENTS = 3
_MAX_EMAIL_PDF_PAGES = 10
_MAX_EMAIL_PDF_BYTES = 20_000_000


def _to_extraction_result(
    result: Any,
    *,
    text: str | None = None,
    sender: str | None = None,
    subject: str | None = None,
    body: str | None = None,
) -> ExtractionResult:
    """Convert a ReceiptRun to an ExtractionResult, its reading checked.

    ``text``, ``sender``, ``subject`` and ``body`` are for
    ``check_reading``: the text the model read when it read nothing else,
    the email's sender and subject, and its text when it read more.
    """
    check_reading(result.output, text=text, sender=sender, subject=subject, body=body)
    usage = result.usage
    return ExtractionResult(
        metadata=result.output,
        input_tokens=usage.input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        cache_read_tokens=usage.cache_read_tokens or 0,
        requests=usage.requests or 0,
    )


_IMAGE_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})


def _without_items(system_prompt: str) -> str:
    """``system_prompt`` with nothing that asks for line items."""
    return system_prompt.replace(_LINE_ITEM_RULES, "").replace(
        _LINE_ITEM_CONFIDENCE, ""
    )


@dataclass(frozen=True)
class ReceiptRun:
    """One receipt's reading: the metadata, and the tokens of every call."""

    output: ReceiptMetadata
    usage: RunUsage
    # The run that asked for items, when it wasn't cut off: receipt text and
    # the model's raw answer. For the measurement script; never log it.
    messages: Sequence[ModelMessage] = field(default=(), repr=False)


class ReceiptAgent:
    """Reads a receipt, once more without its items when they don't fit.

    ``full`` asks for everything. When its first answer stops at the output
    limit, a retry would stop in the same place, so ``no_items`` (the same
    model and settings, a prompt and an output type without items) reads the
    receipt instead, and the items are marked incomplete. Two model requests
    at most, whichever way it goes: ``full`` may retry an invalid answer
    once, and a cut-off after that isn't read again; ``no_items`` never
    retries. The item timeout (config.py) budgets for two.
    """

    def __init__(
        self,
        full: Agent[None, ReceiptMetadata],
        no_items: Agent[None, ReceiptMetadataNoItems],
    ) -> None:
        self._full = full
        self._no_items = no_items

    def run_sync(self, message: Any) -> ReceiptRun:
        """Read one receipt. A second cut-off raises, as any item error."""
        with capture_run_messages() as messages:
            try:
                result = self._full.run_sync(message)
                return ReceiptRun(result.output, result.usage, result.all_messages())
            except OutputCeilingReachedError as exc:
                if was_retried(messages):
                    raise
                # The cut-off response isn't in the run's usage or messages.
                cut_off = RunUsage(requests=1) + exc.response.usage
        # Outside the handler, so a failure here has no cut-off output in its
        # chain.
        logger.info("Output limit reached; reading again without line items")
        second = self._no_items.run_sync(message)
        fields = second.output
        return ReceiptRun(
            # No line_items_complete, so the items read as incomplete.
            ReceiptMetadata(**fields.model_dump(), receipt_link=fields.receipt_link),
            cut_off + second.usage,
        )


def create_extraction_agent(
    *,
    api_key: str,
    model: str,
    system_prompt: str = _SYSTEM_PROMPT,
) -> ReceiptAgent:
    """Create the agent that reads receipts with ``system_prompt``."""
    # Receipt text and the model's output never reach a DEBUG log.
    quiet_payload_loggers()
    llm, settings = anthropic_model(api_key=api_key, model=model)
    shared: dict[str, Any] = {
        "model": StopAtCeiling(llm),
        "model_settings": with_ceiling(settings, EXTRACTION_OUTPUT_TOKENS),
        # A refusal ends the run, even after partial text.
        "capabilities": [RaiseContentFilterError()],
    }
    return ReceiptAgent(
        Agent(output_type=ReceiptMetadata, system_prompt=system_prompt, **shared),
        Agent(
            output_type=ReceiptMetadataNoItems,
            system_prompt=_without_items(system_prompt),
            retries=0,
            **shared,
        ),
    )


class ExtractionRefusedError(Exception):
    """The model declined the request (``stop_reason: "refusal"``).

    Haiku 5.5's safety classifiers can decline a request, and it has no
    server-side fallback. Asking again repeats the same request, so this is
    an item failure, not a transient one. Raised from the pydantic-ai
    ``ContentFilterError``.
    """

    def __init__(self, category: str | None, explanation: str | None) -> None:
        self.category = category
        self.explanation = explanation
        msg = "The model declined to extract this receipt"
        if category:
            msg += f" (category: {category})"
        super().__init__(f"{msg}: {explanation}" if explanation else f"{msg}.")


def _refusal_details(exc: ContentFilterError) -> tuple[str | None, str | None]:
    """The refusal's category and explanation, from the refused response."""
    try:
        details = json.loads(exc.body or "[]")[-1].get("provider_details") or {}
    except (ValueError, IndexError, AttributeError):
        details = {}
    return details.get("refusal_category"), details.get("refusal")


def _refusals_as_item_errors(func: Callable[_P, _R]) -> Callable[_P, _R]:
    """Turn a model refusal into an ``ExtractionRefusedError``."""

    @functools.wraps(func)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return func(*args, **kwargs)
        except ContentFilterError as exc:
            raise ExtractionRefusedError(*_refusal_details(exc)) from exc

    return wrapper


@_refusals_as_item_errors
def extract_metadata(
    raw: RawReceipt,
    *,
    agent: ReceiptAgent | None = None,
) -> ExtractionResult:
    """Extract structured metadata from a raw receipt.

    Routes to the appropriate extraction path based on ``raw.source_type``:
    - ``"gdrive"``: document-based extraction (vision or PDF text)
    - Otherwise: email-based extraction (existing path)

    Returns an ExtractionResult with metadata and LLM usage info.
    """
    if raw.source_type == "gdrive":
        return _extract_from_document(raw, agent=agent)
    return _extract_from_email(raw, agent=agent)


def _extract_from_email(
    raw: RawReceipt,
    *,
    agent: ReceiptAgent | None = None,
) -> ExtractionResult:
    """Extract metadata from an email-sourced receipt."""
    if agent is None:
        msg = "No extraction agent provided."
        raise ValueError(msg)

    pdfs = _read_pdf_attachments(raw.attachments)
    prompt = _build_prompt(
        raw,
        pdf_text=pdfs.text,
        pdf_name=pdfs.text_name,
        sent=pdfs.sent(raw.attachments),
    )

    images = _image_attachments(raw.attachments)
    checks = {"sender": raw.sender, "subject": raw.subject}
    if not pdfs.documents and not images:
        return _to_extraction_result(agent.run_sync(prompt), text=prompt, **checks)

    # Scanned PDFs go as documents, each after a line naming its file, and
    # image attachments (e.g. screenshot receipts) as images, in the same
    # request as the email text. The IMAP body is often empty for these.
    message: list[Any] = [prompt]
    for att in pdfs.documents:
        message.append(f"--- PDF Attachment (scanned): {_label_name(att.filename)} ---")
        message.append(BinaryContent(data=att.data, media_type="application/pdf"))
    for att in images:
        message.append(
            BinaryContent(
                data=att.data,
                media_type=_base_content_type(att.content_type),
            )
        )
    result: Any = agent.run_sync(message)
    return _to_extraction_result(result, body=prompt, **checks)


def _extract_from_document(
    raw: RawReceipt,
    *,
    agent: ReceiptAgent | None = None,
) -> ExtractionResult:
    """Extract metadata from a Drive-sourced document (PDF or image).

    For PDFs: extract text first; if insufficient, fall back to vision.
    For images: send directly to the LLM as image input.
    """
    if agent is None:
        msg = "No extraction agent provided."
        raise ValueError(msg)

    if raw.file_content is None:
        raise ValueError("Drive-sourced receipt has no file_content")

    content_type = _base_content_type(raw.file_content_type or "")

    if content_type == "application/pdf":
        return _extract_from_pdf_document(raw.file_content, agent=agent)

    if content_type in _IMAGE_CONTENT_TYPES:
        return _extract_from_image(raw.file_content, content_type, agent=agent)

    raise ValueError(
        f"Unsupported file content type for document extraction: {content_type!r}"
    )


def _extract_from_pdf_document(
    pdf_bytes: bytes,
    *,
    agent: ReceiptAgent,
) -> ExtractionResult:
    """Extract metadata from a PDF document.

    Tries text extraction first. If the text is insufficient (< 20 non-whitespace
    chars), falls back to sending the PDF as binary content for vision analysis.
    """
    from receipt_index.pdf_reader import extract_text

    text = extract_text(pdf_bytes)

    if _has_sufficient_text(text):
        logger.debug("Using text-based extraction for PDF (%d chars)", len(text))
        result: Any = agent.run_sync(
            f"Extract receipt metadata from this document text:\n\n{text}"
        )
        return _to_extraction_result(result, text=text)

    logger.info(
        "PDF text extraction insufficient (%d non-ws chars), using vision",
        len("".join(text.split())),
    )
    result = agent.run_sync(
        [
            "Extract receipt metadata from this PDF document.",
            BinaryContent(data=pdf_bytes, media_type="application/pdf"),
        ]
    )
    return _to_extraction_result(result)


def _extract_from_image(
    image_data: bytes,
    content_type: str,
    *,
    agent: ReceiptAgent,
) -> ExtractionResult:
    """Extract metadata from an image file by sending it to the LLM via vision."""
    result: Any = agent.run_sync(
        [
            "Extract receipt metadata from this receipt image.",
            BinaryContent(data=image_data, media_type=content_type),
        ]
    )
    return _to_extraction_result(result)


@_refusals_as_item_errors
def extract_from_rendition(
    pdf_bytes: bytes,
    *,
    subject: str,
    sender: str,
    agent: ReceiptAgent,
) -> ExtractionResult:
    """Extract metadata from a stored rendition (the receipt's PDF).

    The same text-first, vision-fallback path as a Drive PDF, with the
    stored subject and sender put first, since the rendition of an email
    with a PDF attachment is that attachment alone.
    """
    from receipt_index.pdf_reader import extract_text

    header = f"Subject: {subject}\nFrom: {sender}"
    text = extract_text(pdf_bytes)
    checks = {"sender": sender, "subject": subject}
    if _has_sufficient_text(text):
        read = f"{header}\n\n--- Document text ---\n{text}"
        result: Any = agent.run_sync(
            f"Extract receipt metadata from this stored receipt document.\n\n{read}"
        )
        return _to_extraction_result(result, text=read, **checks)

    logger.info("Rendition text insufficient, using vision")
    result = agent.run_sync(
        [
            f"Extract receipt metadata from this stored receipt document.\n\n{header}",
            BinaryContent(data=pdf_bytes, media_type="application/pdf"),
        ]
    )
    return _to_extraction_result(result, **checks)


def _has_sufficient_text(text: str) -> bool:
    """Check if extracted text meets the minimum quality threshold."""
    stripped = "".join(text.split())
    return len(stripped) >= _MIN_TEXT_LENGTH


def _build_prompt(
    raw: RawReceipt,
    *,
    pdf_text: str | None = None,
    pdf_name: str | None = None,
    sent: Sequence[Attachment] = (),
) -> str:
    """Build the user prompt from raw receipt data.

    ``sent`` is the attachments whose content goes with it; any other is
    marked, so the model can't take a list of items for complete when some
    may be in a file it never saw.
    """
    parts = [
        f"Subject: {raw.subject}",
        f"From: {raw.sender}",
        f"Date: {raw.date.isoformat()}",
        "",
        "--- Email Body ---",
    ]

    if raw.text_body:
        parts.append(raw.text_body)
    elif raw.html_body:
        parts.append(_strip_html_tags(raw.html_body))
    else:
        parts.append("(no body content)")

    if raw.attachments:
        # Listed by name so the extractor can say which one holds the receipt.
        parts.append("")
        parts.append("--- Attachments ---")
        for att in raw.attachments:
            name = _label_name(att.filename)
            line = f"- {name} ({_base_content_type(att.content_type)})"
            if not any(att is s for s in sent):
                line += " (content not included)"
            parts.append(line)

    if pdf_text:
        parts.append("")
        heading = "--- PDF Attachment Content"
        if pdf_name:
            parts.append(f"{heading}: {_label_name(pdf_name)} ---")
        else:
            parts.append(f"{heading} ---")
        parts.append(pdf_text)

    return "\n".join(parts)


@dataclass
class _PdfAttachments:
    """An email's PDF attachments, as the extractor gets them.

    ``text`` is the text of ``text_source``, the first PDF with any;
    ``documents`` are the scanned PDFs (no text layer) sent to the model as
    they are.
    """

    text_source: Attachment | None = None
    text: str | None = None
    documents: list[Attachment] = field(default_factory=list)

    @property
    def text_name(self) -> str | None:
        return None if self.text_source is None else self.text_source.filename

    def sent(self, attachments: list[Attachment]) -> list[Attachment]:
        """Which of the email's ``attachments`` go to the model: the images
        all do, and these PDFs."""
        text = [] if self.text_source is None else [self.text_source]
        return [*text, *self.documents, *_image_attachments(attachments)]


def _read_pdf_attachments(attachments: list[Attachment]) -> _PdfAttachments:
    """Sort the PDF attachments into text, documents and left out.

    The first PDF with text gives the text section; later ones are left
    out, as before. A PDF that opens but has too little text is a scan and
    goes as a document, within the caps above; image attachments, which
    are all sent, count toward the byte cap. A PDF that can't be read, or
    an encrypted scan, is left out: sent, it would fail the whole request.
    pdfplumber runs in a bounded child, so a PDF that hits a limit there
    can't be read either.
    """
    from receipt_index import pdf_reader

    pdfs = _PdfAttachments()
    sent_bytes = sum(len(att.data) for att in _image_attachments(attachments))
    for att in attachments:
        if _base_content_type(att.content_type) != "application/pdf":
            continue
        # Once the text is found, a PDF too long to be a document isn't
        # read through: it can be neither.
        limit = _MAX_EMAIL_PDF_PAGES if pdfs.text is not None else None
        read = pdf_reader.read_pdf(att.data, text_up_to_pages=limit)
        if read is None:
            logger.info(
                "PDF attachment %s can't be read; left out", _label_name(att.filename)
            )
            continue
        if read.text is None:
            reason = f"{read.pages} pages, over {_MAX_EMAIL_PDF_PAGES}"
        elif _has_sufficient_text(read.text):
            if pdfs.text is None:
                pdfs.text_source, pdfs.text = att, read.text
            continue
        elif read.encrypted:
            reason = "encrypted"
        elif len(pdfs.documents) >= _MAX_EMAIL_PDF_DOCUMENTS:
            reason = f"already {_MAX_EMAIL_PDF_DOCUMENTS} scanned PDFs"
        elif read.pages > _MAX_EMAIL_PDF_PAGES:
            reason = f"{read.pages} pages, over {_MAX_EMAIL_PDF_PAGES}"
        elif sent_bytes + len(att.data) > _MAX_EMAIL_PDF_BYTES:
            reason = f"{len(att.data)} bytes, over the email's limit"
        else:
            pdfs.documents.append(att)
            sent_bytes += len(att.data)
            continue
        logger.info("PDF attachment %s left out: %s", _label_name(att.filename), reason)
    return pdfs


_MAX_LABEL_NAME = 255


def _label_name(filename: str) -> str:
    """An attachment's file name, safe to put in a prompt label or a log line.

    The name comes from the email, so it can't be allowed to end its label
    and fake a section: control and line-separator characters (newlines
    among them) become spaces, a run of three or more dashes becomes one,
    and the name is cut to 255 characters. An ordinary name is unchanged,
    so the model gives it back as receipt_document exactly as the MIME
    headers have it; a name that had to be cleaned won't match.
    """
    chars = (
        " " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch
        for ch in filename
    )
    name = re.sub(r"-{3,}", "-", "".join(chars)).strip()
    if len(name) > _MAX_LABEL_NAME:
        name = name[: _MAX_LABEL_NAME - 1].rstrip() + "…"
    return name or "(no name)"


def _base_content_type(content_type: str) -> str:
    """Normalize a MIME type to its lowercase base (no parameters)."""
    return content_type.split(";")[0].strip().lower()


def _image_attachments(attachments: list[Attachment]) -> list[Attachment]:
    """Return attachments whose content type is a supported image."""
    return [
        att
        for att in attachments
        if _base_content_type(att.content_type) in _IMAGE_CONTENT_TYPES
    ]


def _strip_html_tags(html: str) -> str:
    """Remove HTML tags, returning only text content."""
    stripper = _HTMLTagStripper()
    stripper.feed(html)
    return stripper.get_text()


# A link worth showing the extractor: its text (an image button's alt text
# included) or URL names a receipt or an order. A best guess: most of a
# newsletter's tracking links stay out of the prompt, though a "View this
# email in your browser" link matches, and receipt_link stays a likely
# receipt.
_RECEIPT_LINK_WORDS = re.compile(
    r"receipt|order|invoice|transaction|purchase|view", re.IGNORECASE
)
# The most link URLs kept from one email.
_MAX_LINKS_KEPT = 10


class _HTMLTagStripper(HTMLParser):
    """HTMLParser subclass that strips tags and returns text.

    The http(s) URL of a link whose text or URL suggests a receipt or an
    order is kept after its text ("View your receipt <https://...>"), up to
    ten per email, so the extractor can see where a receipt that is only a
    link lives.
    """

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        # The open anchor's URL and where its text starts in _parts.
        self._href: str | None = None
        self._href_start = 0
        self._alt: list[str] = []
        self._kept = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img" and self._href is not None:
            # An image button's alt text is its text, for matching only.
            self._alt.append(dict(attrs).get("alt") or "")
            return
        if tag != "a":
            return
        href = (dict(attrs).get("href") or "").strip()
        if href.lower().startswith(("http://", "https://")):
            self._href = href
            self._href_start = len(self._parts)
            self._alt = []

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or self._href is None:
            return
        href, self._href = self._href, None
        text = "".join(self._parts[self._href_start :]).strip()
        alt = " ".join(self._alt)
        if self._kept >= _MAX_LINKS_KEPT or not _RECEIPT_LINK_WORDS.search(
            f"{text} {alt} {href}"
        ):
            return
        self._kept += 1
        if text != href:
            self._parts.append(f" <{href}>")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self._parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._parts.append(f"&#{name};")

    def get_text(self) -> str:
        return "".join(self._parts)
