"""Ingest pipeline orchestration.

``process_item`` runs one fetched item through extract, render, store and
index. ``handle_item`` wraps it in the per-item protocol: item lock, re-check,
fetch, ``started`` row. ``run_ingest`` is the one-shot loop over one source:
it reads what is new since the stored sync state and advances the cursor
under the cursor rule (see the always-on ingest design, sections 1 and 5).
``run_due_retries`` is the retry scheduler (section 6): it runs the items of
one source that are due again, through the shared re-fetch path.

Every failed row is classified (``receipt_index.errors``) and carries its
attempt and next retry time (``receipt_index.retries``). A transient or
config failure stops the source for the rest of the run: the next item would
most likely fail the same way.
"""

from __future__ import annotations

import hashlib
import logging
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from receipt_index import duplicates
from receipt_index.adapters.base import SourceUnavailableError
from receipt_index.errors import classify
from receipt_index.extraction import EXTRACTION_PROMPT_VERSION, extract_metadata
from receipt_index.fetching import STATEMENT_INGEST_TYPE, SourceDownError, fetch_item
from receipt_index.locks import SourceLockLostError, item_lock
from receipt_index.models import (
    MIN_RECEIPT_CONFIDENCE,
    link_host,
    receipt_values,
    redacted_traceback,
)
from receipt_index.originals import (
    record_email_evidence,
    select_receipt_document,
    store_email_original,
)
from receipt_index.refunds import link_by_rule
from receipt_index.renderer import render_rendition
from receipt_index.repository import (
    get_item_history,
    get_processed_source_ids,
    get_sync_state,
    insert_extraction,
    insert_ingest_log,
    insert_provenance,
    insert_provenance_files,
    insert_receipt,
    is_due,
    is_source_id_known,
    item_done,
    orphaned_refs,
    record_poll,
    record_rendition,
    record_stored_file,
    replace_line_items,
    save_drive_cursor,
    save_imap_cursor,
)
from receipt_index.retries import (
    AttemptState,
    RetryPolicy,
    attempt_state,
    failure_fields,
)
from receipt_index.store import PDF_MEDIA_TYPE, pdf_path_for, store_rendition

if TYPE_CHECKING:
    from collections.abc import Mapping
    from contextlib import AbstractContextManager
    from uuid import UUID

    import psycopg

    from receipt_index.adapters.base import SourceAdapter
    from receipt_index.duplicates import LinkMethod
    from receipt_index.errors import ErrorClass
    from receipt_index.extraction import ReceiptAgent
    from receipt_index.fetching import SourcePool
    from receipt_index.locks import SourceLock
    from receipt_index.models import (
        ExtractionResult,
        IngestLogEntry,
        ItemRef,
        Provenance,
        RawReceipt,
        Receipt,
        ReceiptMetadata,
        SourceRead,
        SyncState,
    )
    from receipt_index.originals import StoredEmail
    from receipt_index.statements import StatementAgents
    from receipt_index.store import EvidenceStore, StoredFile

logger = logging.getLogger(__name__)

_MIN_CONFIDENCE = MIN_RECEIPT_CONFIDENCE

# The error a dead started row is closed with.
_DIED_MID_ITEM = "the process stopped mid-item (found by the retry scheduler)"

ItemStatus = Literal["success", "skipped", "failed", "known", "locked"]


class RunControl(Protocol):
    """How a long-running caller (``serve``) steers the item loops.

    ``should_stop`` is asked before each item: the loops stop between items,
    so no item is left half-done and the cursor rule holds. ``running`` wraps
    each item, so a watchdog can time it. ``step`` re-marks the running
    item's clock: the statement pipeline calls it at each phase (the read,
    the first pass, each account call), so the watchdog times each phase,
    not the whole item. The receipt path doesn't call it.
    """

    def should_stop(self) -> bool: ...

    def running(self, source_id: str) -> AbstractContextManager[object]: ...

    def step(self, source_id: str) -> None: ...


def _running(
    control: RunControl | None, source_id: str
) -> AbstractContextManager[object]:
    return nullcontext() if control is None else control.running(source_id)


@dataclass
class IngestResult:
    """Summary of an ingest run over one source."""

    processed: int = 0
    skipped: int = 0
    failed: int = 0
    receipts: list[Receipt] = field(default_factory=list)
    # Set when the source itself failed: it couldn't be read, its lock was
    # lost, or an item failed in a way that stops the source (transient or
    # config). The CLI exits non-zero.
    source_error: str | None = None


@dataclass
class ItemOutcome:
    """What happened to one item."""

    status: ItemStatus
    receipt: Receipt | None = None
    error_class: ErrorClass | None = None

    @property
    def stops_source(self) -> bool:
        """A transient or config failure: the next item would fail too."""
        return self.status == "failed" and self.error_class in ("transient", "config")


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _stop_message(outcome: ItemOutcome) -> str:
    return (
        f"stopped after a {outcome.error_class} failure; the item is retried "
        "on a later run"
    )


def _email_date(source_type: str, ref_or_raw: ItemRef | RawReceipt) -> Any:
    return ref_or_raw.date if source_type == "imap" else None


def _record_failure(
    conn: psycopg.Connection[dict[str, Any]],
    *,
    source_id: str,
    source_type: str,
    source_name: str | None,
    subject: str | None,
    sender: str | None,
    email_date: Any,
    exc: Exception,
    extraction: ExtractionResult | None,
    llm_model: str | None,
    policy: RetryPolicy,
    state: AttemptState,
    stored_ref: str | None = None,
    error_class: ErrorClass | None = None,
    error_message: str | None = None,
) -> ErrorClass:
    """Write an item's ``failed`` row and return its class.

    The class comes from the exception unless ``error_class`` is given, and
    the row's message is the exception's text unless ``error_message`` is.
    A failure to write the row is only logged.
    """
    cls = error_class or classify(exc)
    statement = source_type == STATEMENT_INGEST_TYPE
    fields = failure_fields(policy, state, cls, _now())
    try:
        insert_ingest_log(
            conn,
            source_id=source_id,
            source_type=source_type,
            source_name=source_name,
            status="failed",
            email_subject=subject,
            email_sender=sender,
            email_date=email_date,
            error_message=str(exc) if error_message is None else error_message,
            llm_input_tokens=(extraction.input_tokens if extraction else None),
            llm_output_tokens=(extraction.output_tokens if extraction else None),
            llm_cache_read_tokens=(
                extraction.cache_read_tokens if extraction else None
            ),
            llm_requests=(extraction.requests if extraction else None),
            llm_model=llm_model,
            attempt=fields.attempt,
            counts_attempt=fields.counts_attempt,
            next_retry_at=fields.next_retry_at,
            error_class=fields.error_class,
            stored_ref=stored_ref,
        )
    except Exception as write_error:
        if statement:
            # By class alone: a database error's detail quotes the row.
            logger.warning(
                "Failed to write ingest log for %s: %s",
                source_id,
                type(write_error).__name__,
            )
        else:
            logger.warning(
                "Failed to write ingest log for %s", source_id, exc_info=True
            )
    return cls


def record_ingest_evidence(
    conn: psycopg.Connection[dict[str, Any]],
    receipt: Receipt,
    raw: RawReceipt,
    rendition: StoredFile,
    *,
    source_name: str,
    source_type: str,
    email: StoredEmail | None = None,
    receipt_document: str | None = None,
    repaired_from: bytes | None = None,
) -> Provenance:
    """Write a new receipt's provenance, its original's and rendition's records.

    ``email`` is the item's stored original, if it was stored: its files are
    recorded, linked through ``provenance_files``, and its receipt document
    picked from the extraction's ``receipt_document``. Without one, the
    original is ``pending``. ``source_sha256`` is the whole original's hash
    whenever its bytes are in hand, stored or not.

    ``repaired_from`` is the source PDF when the rendition is qpdf's repair
    of it (design §9). The source's ``stored_files`` row is marked
    ``repaired`` (an email attachment's own row, or, for a Drive PDF not
    yet adopted, a row with no location), and the rendition points at it.
    """
    provenance = record_item_provenance(
        conn,
        receipt.id,
        raw,
        source_name=source_name,
        source_type=source_type,
        email=email,
        receipt_document=receipt_document,
    )
    record_receipt_rendition(conn, receipt.id, rendition, repaired_from)
    return provenance


def record_receipt_rendition(
    conn: psycopg.Connection[dict[str, Any]],
    receipt_id: UUID,
    rendition: StoredFile,
    repaired_from: bytes | None = None,
) -> None:
    """Record a receipt's own rendition location, and its repair's source."""
    if rendition.sha256 is None or rendition.byte_size is None:
        msg = f"rendition {rendition.ref} has no hash"
        raise ValueError(msg)
    repaired_from_id = (
        record_stored_file(
            conn,
            sha256=hashlib.sha256(repaired_from).digest(),
            byte_size=len(repaired_from),
            media_type=PDF_MEDIA_TYPE,
            pdf_status="repaired",
        )
        if repaired_from is not None
        else None
    )
    record_rendition(
        conn,
        receipt_id=receipt_id,
        ref=rendition.ref,
        sha256=rendition.sha256,
        byte_size=rendition.byte_size,
        media_type=rendition.media_type,
        pdf_status="ok",
        repaired_from_id=repaired_from_id,
    )


def _source_sha256(raw: RawReceipt) -> bytes | None:
    """The whole original's hash, whenever its bytes are in hand."""
    return hashlib.sha256(raw.raw_bytes).digest() if raw.raw_bytes is not None else None


def record_item_provenance(
    conn: psycopg.Connection[dict[str, Any]],
    receipt_id: UUID,
    raw: RawReceipt,
    *,
    source_name: str,
    source_type: str,
    email: StoredEmail | None = None,
    receipt_document: str | None = None,
    joined: LinkMethod | None = None,
) -> Provenance:
    """Write an item's provenance row and its original's records.

    ``joined`` is the duplicate rule an item joined an existing receipt by:
    its row is then neither primary nor home. Doesn't commit.
    """
    evidence = (
        record_email_evidence(
            conn, email, receipt_document=receipt_document, attachments=raw.attachments
        )
        if email is not None
        else None
    )
    provenance = insert_provenance(
        conn,
        receipt_id=receipt_id,
        source_type=source_type,
        source_name=source_name,
        source_id=raw.source_id,
        received_at=raw.date,
        email_subject=raw.subject,
        email_sender=raw.sender,
        email_date=_email_date(raw.source_type, raw),
        file_name=raw.file_name,
        source_sha256=_source_sha256(raw),
        original_file_id=evidence.original_id if evidence else None,
        receipt_document_file_id=evidence.document_id if evidence else None,
        document_certainty=evidence.certainty if evidence else None,
        match_method=joined or "first",
        joined=joined is not None,
    )
    if evidence is not None:
        insert_provenance_files(conn, provenance.id, evidence.files)
    return provenance


def _store_original(
    conn: psycopg.Connection[dict[str, Any]],
    raw: RawReceipt,
    *,
    store: EvidenceStore,
    source_name: str,
    source_type: str,
) -> StoredEmail | None:
    """Store an IMAP item's original files; rows come in the item's transaction.

    Only a receipt keeps its original (design §7): files now, rows with the
    receipt, so a crash leaves files to reuse, never rows.
    """
    if source_type != "imap":
        return None
    if raw.raw_bytes is None:
        logger.warning("No raw bytes for %s; its original stays pending", raw.source_id)
        return None
    return store_email_original(
        conn, store, raw, source_name=source_name, received_at=raw.date
    )


def _doc_hashes(
    raw: RawReceipt,
    email: StoredEmail | None,
    receipt_document: str | None,
    source_sha256: bytes | None,
) -> tuple[bytes, ...]:
    """The item's receipt document hash, where rule 2 can use it.

    An email's attachment counts only when the extraction names it for
    certain; a Drive file is its own receipt document (spec drift a).
    """
    if email is not None:
        index, certainty = select_receipt_document(receipt_document, raw.attachments)
        if certainty == "certain" and index is not None:
            sha = email.attachments[index].file.sha256
            return (sha,) if sha is not None else ()
        return ()
    if raw.source_type == "gdrive" and source_sha256 is not None:
        return (source_sha256,)
    return ()


def _join_existing(
    conn: psycopg.Connection[dict[str, Any]],
    raw: RawReceipt,
    target_id: UUID,
    method: LinkMethod,
    *,
    source_name: str,
    source_type: str,
    email: StoredEmail | None,
    receipt_document: str | None,
    extraction: ExtractionResult | None,
    llm_model: str,
    state: AttemptState,
) -> ItemOutcome:
    """Record an item as another source of an existing receipt (design §8).

    No receipt, rendition or extraction row: the provenance row, its files,
    the link history row and the success row, in one transaction.
    """
    target = duplicates.lock_target(conn, target_id)
    provenance = record_item_provenance(
        conn,
        target.id,
        raw,
        source_name=source_name,
        source_type=source_type,
        email=email,
        receipt_document=receipt_document,
        joined=method,
    )
    duplicates.join_at_ingest(conn, provenance.id, target.id, method)
    insert_ingest_log(
        conn,
        source_id=raw.source_id,
        source_type=source_type,
        source_name=source_name,
        status="success",
        receipt_id=target.id,
        vendor=target.vendor,
        amount=target.amount,
        paid_amount=target.paid_amount,
        email_subject=raw.subject,
        email_sender=raw.sender,
        email_date=_email_date(raw.source_type, raw),
        llm_input_tokens=extraction.input_tokens if extraction else None,
        llm_output_tokens=extraction.output_tokens if extraction else None,
        llm_cache_read_tokens=(extraction.cache_read_tokens if extraction else None),
        llm_requests=extraction.requests if extraction else None,
        llm_model=llm_model if extraction else None,
        attempt=state.number,
    )
    logger.info(
        "Linked %s to receipt %s as a duplicate (%s)", raw.source_id, target.id, method
    )
    return ItemOutcome("success", target)


def _insert_receipt(
    conn: psycopg.Connection[dict[str, Any]],
    raw: RawReceipt,
    metadata: ReceiptMetadata,
    stored: StoredFile,
    *,
    source_type: str,
    source_name: str,
) -> Receipt:
    """Insert a new receipt, and its items, for an item from its extraction.

    Doesn't commit.
    """
    values = receipt_values(metadata)
    receipt = insert_receipt(
        conn,
        source_id=raw.source_id,
        source_type=source_type,
        source_name=source_name,
        vendor=metadata.vendor,
        amount=metadata.amount,
        paid_amount=metadata.paid_amount,
        currency=metadata.currency,
        receipt_date=metadata.date,
        description=metadata.description,
        confidence=metadata.confidence,
        field_confidence={
            name: value
            for name in type(metadata.field_confidence).model_fields
            if (value := values[f"field_confidence.{name}"]) is not None
        },
        order_number=metadata.order_number,
        payment_method=metadata.payment.method if metadata.payment else None,
        payment_last4=metadata.payment.last4 if metadata.payment else None,
        payer=metadata.payment.payer if metadata.payment else None,
        kind=metadata.kind,
        pdf_path=pdf_path_for(stored.ref),
        email_subject=raw.subject,
        email_sender=raw.sender,
        email_date=_email_date(raw.source_type, raw),
        file_name=raw.file_name,
        commit=False,
    )
    items = values["line_items"]
    replace_line_items(conn, receipt.id, items)
    return receipt.model_copy(update={"line_items_state": items.state})


def _record_extraction(
    conn: psycopg.Connection[dict[str, Any]],
    receipt: Receipt,
    extraction: ExtractionResult,
    llm_model: str,
) -> None:
    """Record the ingest extraction a new receipt was written from."""
    metadata = extraction.metadata
    insert_extraction(
        conn,
        receipt_id=receipt.id,
        origin="ingest",
        input_kind="source",
        prompt_version=EXTRACTION_PROMPT_VERSION,
        llm_model=llm_model,
        output=metadata.model_dump(mode="json"),
        applied_fields=[
            name
            for name, value in receipt_values(metadata).items()
            if value is not None
        ],
        replaced={},
        llm_input_tokens=extraction.input_tokens,
        llm_output_tokens=extraction.output_tokens,
        llm_cache_read_tokens=extraction.cache_read_tokens,
        llm_requests=extraction.requests,
    )


def unlink_to_own_receipt(
    conn: psycopg.Connection[dict[str, Any]],
    provenance: Provenance,
    raw: RawReceipt,
    *,
    store: EvidenceStore,
    llm_model: str,
    actor: duplicates.Actor,
    agent: ReceiptAgent | None = None,
) -> Receipt:
    """Give a record that joined at ingest a receipt of its own (spec drift c).

    ``raw`` is its item, fetched again from its source. It is extracted and
    rendered as ingest would, and the record moves to the new receipt as its
    primary and home. Commits; rolls back and re-raises on any error.
    """
    extraction = extract_metadata(raw, agent=agent)
    metadata = extraction.metadata
    rendition = render_rendition(raw)
    stored = store_rendition(
        store,
        rendition.pdf,
        receipt_date=metadata.date,
        vendor=metadata.vendor,
        amount=metadata.amount,
    )
    try:
        receipt = _insert_receipt(
            conn,
            raw,
            metadata,
            stored,
            source_type=provenance.source_type,
            source_name=provenance.source_name,
        )
        record_receipt_rendition(conn, receipt.id, stored, rendition.repaired_from)
        duplicates.unlink_to_new(conn, provenance.id, receipt.id, actor=actor)
        link_by_rule(conn, receipt)
        _record_extraction(conn, receipt, extraction, llm_model)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return receipt


def process_item(
    conn: psycopg.Connection[dict[str, Any]],
    raw: RawReceipt,
    *,
    store: EvidenceStore,
    source_name: str,
    source_type: str,
    llm_model: str,
    agent: ReceiptAgent | None = None,
    policy: RetryPolicy | None = None,
    state: AttemptState | None = None,
) -> ItemOutcome:
    """Extract, render, store and index one fetched item.

    Writes the item's outcome row: ``success``, ``skipped`` (confidence below
    the threshold) or ``failed``, numbered as attempt ``state.number``. An
    error never propagates.
    """
    policy = policy or RetryPolicy()
    state = state or AttemptState()
    extraction = None
    stored_ref: str | None = None
    try:
        # Rule 1 (design §8): identical bytes join the receipt that holds
        # them, before the LLM call.
        source_sha256 = _source_sha256(raw)
        original = (
            duplicates.match_original(conn, (source_sha256,))
            if source_sha256 is not None
            else None
        )
        if original is not None:
            email = _store_original(
                conn, raw, store=store, source_name=source_name, source_type=source_type
            )
            conn.commit()
            return _join_existing(
                conn,
                raw,
                original,
                "original_hash",
                source_name=source_name,
                source_type=source_type,
                email=email,
                receipt_document=None,
                extraction=None,
                llm_model=llm_model,
                state=state,
            )
        conn.commit()

        extraction = extract_metadata(raw, agent=agent)
        metadata = extraction.metadata

        # Skip non-receipts based on low LLM confidence only.
        # amount == 0 is valid (e.g. prepaid postage receipts).
        if metadata.confidence < _MIN_CONFIDENCE:
            # A low-confidence item whose receipt is only behind a link is a
            # link-only skip: listed for review, never silently dropped. Only
            # the host is logged; the path and query can carry a personal
            # token, so the link itself goes on the row alone.
            link = metadata.receipt_link
            if link is not None:
                host = link_host(link)
                message = f"Skipped: link-only receipt ({host})"
                logger.info(
                    "Skipped link-only receipt %s (%s): host=%s",
                    raw.source_id,
                    raw.subject,
                    host,
                )
            else:
                reason = (
                    f"amount={metadata.amount}, confidence={metadata.confidence:.2f}"
                )
                message = f"Skipped: {reason}"
                logger.info(
                    "Skipped non-receipt %s (%s): %s",
                    raw.source_id,
                    raw.subject,
                    reason,
                )
            insert_ingest_log(
                conn,
                source_id=raw.source_id,
                source_type=source_type,
                source_name=source_name,
                status="skipped",
                vendor=metadata.vendor,
                amount=metadata.amount,
                paid_amount=metadata.paid_amount,
                email_subject=raw.subject,
                email_sender=raw.sender,
                email_date=_email_date(raw.source_type, raw),
                error_message=message,
                receipt_link=link,
                llm_input_tokens=extraction.input_tokens,
                llm_output_tokens=extraction.output_tokens,
                llm_cache_read_tokens=extraction.cache_read_tokens,
                llm_requests=extraction.requests,
                llm_model=llm_model,
                attempt=state.number,
            )
            return ItemOutcome("skipped")

        email = _store_original(
            conn, raw, store=store, source_name=source_name, source_type=source_type
        )
        # Rules 2 to 4 (design §8), which need the extraction.
        decision = duplicates.decide(
            conn,
            duplicates.ItemFacts(
                kind=metadata.kind,
                currency=metadata.currency,
                vendor=metadata.vendor,
                effective_amount=(
                    metadata.amount
                    if metadata.paid_amount is None
                    else metadata.paid_amount
                ),
                paid_amount=metadata.paid_amount,
                order_number=metadata.order_number,
                receipt_date=metadata.date,
                source_names=(source_name,),
                doc_hashes=_doc_hashes(
                    raw, email, metadata.receipt_document, source_sha256
                ),
            ),
        )
        # Nothing written yet: end the read so render isn't in a txn.
        conn.commit()
        if decision.join is not None and decision.method is not None:
            return _join_existing(
                conn,
                raw,
                decision.join,
                decision.method,
                source_name=source_name,
                source_type=source_type,
                email=email,
                receipt_document=metadata.receipt_document,
                extraction=extraction,
                llm_model=llm_model,
                state=state,
            )

        # Validated (design §9): a repaired PDF's rendition is the repair.
        rendition = render_rendition(raw)
        stored = store_rendition(
            store,
            rendition.pdf,
            receipt_date=metadata.date,
            vendor=metadata.vendor,
            amount=metadata.amount,
        )
        # Recorded on a failed row, so `retry` can report the file as
        # orphaned if the database writes below fail.
        stored_ref = stored.ref
        receipt = _insert_receipt(
            conn,
            raw,
            metadata,
            stored,
            source_type=source_type,
            source_name=source_name,
        )
        # Its source item and rendition are recorded in the same transaction
        # (evidence-store design, §7 step 5).
        provenance = record_ingest_evidence(
            conn,
            receipt,
            raw,
            stored,
            source_name=source_name,
            source_type=source_type,
            email=email,
            receipt_document=metadata.receipt_document,
            repaired_from=rendition.repaired_from,
        )
        # Suspected duplicates are flagged in the same transaction (§7 step 5).
        duplicates.record_flags(conn, provenance.id, decision.flags)
        # A refund is linked to its purchase, or a purchase to its waiting
        # refunds, in the same transaction (receipt data-model design, §6).
        link_by_rule(conn, receipt)
        # The receipt, its extraction row and the success row commit together.
        _record_extraction(conn, receipt, extraction, llm_model)
        insert_ingest_log(
            conn,
            source_id=raw.source_id,
            source_type=source_type,
            source_name=source_name,
            status="success",
            receipt_id=receipt.id,
            vendor=metadata.vendor,
            amount=metadata.amount,
            paid_amount=metadata.paid_amount,
            email_subject=raw.subject,
            email_sender=raw.sender,
            email_date=_email_date(raw.source_type, raw),
            llm_input_tokens=extraction.input_tokens,
            llm_output_tokens=extraction.output_tokens,
            llm_cache_read_tokens=extraction.cache_read_tokens,
            llm_requests=extraction.requests,
            llm_model=llm_model,
            attempt=state.number,
        )
        logger.info(
            "Processed receipt: %s (%s) confidence=%.2f",
            metadata.vendor,
            receipt.id,
            metadata.confidence,
        )
        return ItemOutcome("success", receipt)
    except Exception as exc:
        # Rollback failed transaction so the ingest_log write succeeds
        conn.rollback()
        cls = _record_failure(
            conn,
            source_id=raw.source_id,
            source_type=source_type,
            source_name=source_name,
            subject=raw.subject,
            sender=raw.sender,
            email_date=_email_date(raw.source_type, raw),
            exc=exc,
            extraction=extraction,
            llm_model=llm_model,
            policy=policy,
            state=state,
            stored_ref=stored_ref,
        )
        # Not exc_info: the chain can hold the model's output and its link.
        logger.warning(
            "Failed to process message %s (subject=%s, sender=%s; %s failure)\n%s",
            raw.source_id,
            raw.subject,
            raw.sender,
            cls,
            redacted_traceback(exc),
        )
        return ItemOutcome("failed", error_class=cls)


def handle_item(
    conn: psycopg.Connection[dict[str, Any]],
    adapter: SourceAdapter,
    ref: ItemRef,
    *,
    store: EvidenceStore,
    source_name: str,
    source_type: str,
    llm_model: str,
    agent: ReceiptAgent | None = None,
    policy: RetryPolicy | None = None,
    statement_agents: StatementAgents | None = None,
    control: RunControl | None = None,
) -> ItemOutcome:
    """Take the item lock, re-check, fetch, write ``started`` and process.

    ``source_type`` is the item's ingest type. A statement item
    (``gdrive_statement``) goes to the statement pipeline with
    ``statement_agents``, never to ``process_item``; its rows carry no
    subject or sender (a Drive item's subject is its file name), and its
    skip and fetch errors keep no file name.

    Returns ``locked`` when another process holds the item, and ``known``
    when the item gained a record between listing and locking. Once the
    ``started`` row is committed, every error path ends in an outcome row.

    The body is fetched before the ``started`` row is written, so a source
    that can't be reached (``SourceUnavailableError``, re-raised to the caller)
    leaves no row at all: the cursor stays below the item and the next run
    tries it again, as it would after a crash at the same point.
    """
    with item_lock(conn, ref.source_id) as locked:
        if not locked:
            return ItemOutcome("locked")
        if is_source_id_known(conn, ref.source_id):
            return ItemOutcome("known")
        # End the re-check's read transaction before the download, so the
        # connection never sits idle in a transaction while a fetch waits.
        conn.commit()

        statement = source_type == STATEMENT_INGEST_TYPE
        if statement and statement_agents is None:
            msg = "a statement item needs the statement agents"
            raise ValueError(msg)
        # A Drive item's subject is its file name, which can hold an account
        # number: a statement item's rows carry neither subject nor sender.
        subject = None if statement else ref.subject
        sender = None if statement else ref.sender
        email_date = _email_date(ref.source_type, ref)
        if ref.skip_reason is not None:
            mime = (ref.drive_meta or {}).get("mimeType", "unknown")
            file_name = ref.file_name
            if statement:
                from receipt_index.statements import masked_file_name

                file_name = masked_file_name(file_name)
            insert_ingest_log(
                conn,
                source_id=ref.source_id,
                source_type=source_type,
                source_name=source_name,
                status="skipped",
                email_subject=subject,
                email_sender=sender,
                email_date=email_date,
                error_message=(
                    f"Skipped: {ref.skip_reason} ({mime}, {file_name or '?'})"
                ),
            )
            logger.info("Skipped %s: %s (%s)", ref.source_id, ref.skip_reason, mime)
            return ItemOutcome("skipped")

        fetch_error: Exception | None = None
        raw: RawReceipt | None = None
        try:
            raw = adapter.fetch(ref)
            if raw is None:
                fetch_error = LookupError("item is no longer in the source")
        except SourceUnavailableError:
            raise
        except Exception as err:  # the item itself is at fault (e.g. parse)
            fetch_error = err

        # Committed before any processing, so a crash leaves a trace and the
        # cursor may pass the item.
        insert_ingest_log(
            conn,
            source_id=ref.source_id,
            source_type=source_type,
            source_name=source_name,
            status="started",
            email_subject=subject,
            email_sender=sender,
            email_date=email_date,
        )

        policy = policy or RetryPolicy()
        if fetch_error is not None or raw is None:
            exc = fetch_error or LookupError("item is no longer in the source")
            # A source's error can quote the item: a statement item's keeps
            # its class alone, with no traceback.
            message = (
                type(exc).__name__
                if statement and fetch_error is not None
                else str(exc)
            )
            _record_failure(
                conn,
                source_id=ref.source_id,
                source_type=source_type,
                source_name=source_name,
                subject=subject,
                sender=sender,
                email_date=email_date,
                exc=exc,
                extraction=None,
                llm_model=llm_model,
                policy=policy,
                state=AttemptState(),
                error_class="content",
                error_message=message,
            )
            if statement:
                logger.warning("Failed to fetch %s: %s", ref.source_id, message)
            else:
                logger.warning(
                    "Failed to fetch %s", ref.source_id, exc_info=fetch_error
                )
            return ItemOutcome("failed", error_class="content")

        if statement:
            from receipt_index.statements import process_statement

            assert statement_agents is not None  # checked above
            return process_statement(
                conn,
                raw,
                store=store,
                source_name=source_name,
                agents=statement_agents,
                llm_model=llm_model,
                policy=policy,
                control=control,
            )
        return process_item(
            conn,
            raw,
            store=store,
            source_name=source_name,
            source_type=source_type,
            agent=agent,
            llm_model=llm_model,
            policy=policy,
        )


class _Cursor:
    """Advances one source's stored position under the cursor rule.

    The cursor only moves to a position at or below which every item has a
    committed record (a ``started`` row, an outcome, or an earlier record).

    - IMAP: it moves over the UIDs the search returned, in order, and stops
      at the first one not yet handled (locked, cut off by ``--limit``, or
      with no ref at all). ``uidvalidity`` and ``last_uid`` are written
      together.
    - Drive: a page token covers a whole feed position, so the new token is
      saved only when every item was handled and nothing was held back.
    """

    def __init__(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        read: SourceRead,
        state: SyncState | None,
        *,
        source_name: str,
        source_type: str,
        folder: str,
        source_lock: SourceLock | None,
    ) -> None:
        self.conn = conn
        self.read = read
        self.state = state
        self.source_name = source_name
        self.source_type = source_type
        self.folder = folder
        self.source_lock = source_lock
        self._done: set[Any] = set()
        self._index = 0
        self._pos = read.start_uid
        self._saved_pos: int | None = None

    def _check_lock(self) -> None:
        if self.source_lock is not None:
            self.source_lock.check()

    def begin(self) -> None:
        """Save the new IMAP numbering at once after a reset or a first run."""
        if self.source_type != "imap" or self.read.uidvalidity is None:
            return
        stored = self.state.imap_uidvalidity if self.state else None
        if stored != self.read.uidvalidity:
            self._save_imap(self.read.start_uid, reset=self.read.reset is not None)

    def mark_done(self, ref: ItemRef) -> None:
        """Record that ``ref`` has a committed record, and advance if possible."""
        if self.source_type == "imap":
            self._done.add(ref.imap_uid)
            uids = self.read.searched_uids
            while self._index < len(uids) and uids[self._index] in self._done:
                self._pos = uids[self._index]
                self._index += 1
            saved = self.read.start_uid if self._saved_pos is None else self._saved_pos
            if self._pos != saved:
                self._save_imap(self._pos)
        else:
            self._done.add(ref.source_id)

    def finish(self) -> None:
        """Save the Drive token if the whole read was handled."""
        if self.source_type == "imap":
            return
        token = self.read.drive_page_token
        account = self.read.drive_account_id
        if token is None or account is None:
            return
        handled = all(ref.source_id in self._done for ref in self.read.items)
        if not handled or self.read.held_back:
            logger.info(
                "Drive source %s: not advancing the page token "
                "(items left for a later run)",
                self.source_name,
            )
            return
        self._check_lock()
        save_drive_cursor(
            self.conn,
            source_name=self.source_name,
            folder=self.folder,
            page_token=token,
            account_id=account,
            reset=self.read.reset is not None,
        )

    def _save_imap(self, last_uid: int, *, reset: bool = False) -> None:
        assert self.read.uidvalidity is not None
        self._check_lock()
        save_imap_cursor(
            self.conn,
            source_name=self.source_name,
            folder=self.folder,
            uidvalidity=self.read.uidvalidity,
            last_uid=last_uid,
            reset=reset,
        )
        self._saved_pos = last_uid


def run_ingest(
    *,
    conn: psycopg.Connection[dict[str, Any]],
    adapter: SourceAdapter,
    store: EvidenceStore,
    source_name: str,
    source_type: str,
    llm_model: str,
    agent: ReceiptAgent | None = None,
    dry_run: bool = False,
    limit: int | None = None,
    source_lock: SourceLock | None = None,
    policy: RetryPolicy | None = None,
    control: RunControl | None = None,
    item_type: str | None = None,
    statement_agents: StatementAgents | None = None,
) -> IngestResult:
    """Read what is new in one source and process it, one item at a time.

    The caller holds ``source_lock`` (the CLI does); it is checked before
    every cursor write. ``dry_run`` reads the new range but writes nothing:
    no rows, no locks, no cursor. ``limit`` caps the unseen items handled.
    ``control`` (``serve``'s) can stop the loop between items.

    ``source_type`` is the source's config type, which its sync state keeps;
    ``item_type`` (``fetching.ingest_type``, default ``source_type``) is
    what its items are logged and dispatched under. A statement source's
    items need ``statement_agents``.
    """
    item_type = item_type or source_type
    if item_type == STATEMENT_INGEST_TYPE and statement_agents is None and not dry_run:
        msg = f"source {source_name} takes statements: it needs the statement agents"
        raise ValueError(msg)
    result = IngestResult()
    with adapter:
        folder = adapter.folder
        state = get_sync_state(conn, source_name, folder)
        try:
            read = adapter.list_new(state)
        except Exception as exc:
            if item_type == STATEMENT_INGEST_TYPE:
                # A listing error can quote a file name, which can hold an
                # account number: a statement source keeps its class alone,
                # with no traceback, in the log, sync_state and `status`.
                reason = type(exc).__name__
                logger.error("Failed to read source %s: %s", source_name, reason)
            else:
                reason = str(exc)
                logger.exception("Failed to read source %s", source_name)
            result.source_error = f"read failed: {reason}"
            if not dry_run:
                record_poll(
                    conn,
                    source_name=source_name,
                    source_type=source_type,
                    folder=folder,
                    error=reason,
                )
            return result
        if not dry_run:
            record_poll(
                conn,
                source_name=source_name,
                source_type=source_type,
                folder=folder,
                error=None,
            )
        if read.reset:
            logger.warning("Source %s: cursor reset (%s)", source_name, read.reset)

        # Check all source_ids globally: the UNIQUE constraint is on source_id
        # alone, so skip any ID that exists regardless of source_name.
        processed_ids = get_processed_source_ids(conn)
        cursor = _Cursor(
            conn,
            read,
            state,
            source_name=source_name,
            source_type=source_type,
            folder=folder,
            source_lock=source_lock,
        )

        try:
            if not dry_run:
                cursor.begin()
            attempted = 0
            for ref in read.items:
                if ref.source_id in processed_ids:
                    logger.debug("Skipping already-processed item %s", ref.source_id)
                    if not dry_run:
                        cursor.mark_done(ref)
                    continue
                if limit is not None and attempted >= limit:
                    break
                if control is not None and control.should_stop():
                    logger.info("Source %s: stopping between items", source_name)
                    break
                attempted += 1

                if dry_run:
                    logger.info("Dry run: would process %s", ref.source_id)
                    result.skipped += 1
                    continue

                with _running(control, ref.source_id):
                    outcome = handle_item(
                        conn,
                        adapter,
                        ref,
                        store=store,
                        source_name=source_name,
                        source_type=item_type,
                        agent=agent,
                        llm_model=llm_model,
                        policy=policy,
                        statement_agents=statement_agents,
                        control=control,
                    )
                if outcome.status == "locked":
                    logger.info(
                        "Item %s is locked by another process; leaving it",
                        ref.source_id,
                    )
                    continue
                processed_ids.add(ref.source_id)
                if outcome.status == "success":
                    # A statement's success carries no receipt.
                    result.processed += 1
                    if outcome.receipt is not None:
                        result.receipts.append(outcome.receipt)
                elif outcome.status == "skipped":
                    result.skipped += 1
                elif outcome.status == "failed":
                    result.failed += 1
                cursor.mark_done(ref)
                if outcome.stops_source:
                    result.source_error = _stop_message(outcome)
                    logger.error("Source %s: %s", source_name, result.source_error)
                    break

            if not dry_run:
                cursor.finish()
        except (SourceLockLostError, SourceUnavailableError) as exc:
            # An adapter's error from fetching an item can quote it: a
            # statement source's is kept by its class.
            text = (
                type(exc).__name__
                if item_type == STATEMENT_INGEST_TYPE
                and isinstance(exc, SourceUnavailableError)
                else str(exc)
            )
            logger.error("Source %s: %s; stopping this source", source_name, text)
            result.source_error = text
            record_poll(
                conn,
                source_name=source_name,
                source_type=source_type,
                folder=folder,
                error=text,
            )

    return result


def _warn_orphans(conn: psycopg.Connection[dict[str, Any]], source_id: str) -> None:
    """Log renditions an earlier failure of this item left behind.

    The retry that just succeeded stored a new one, so these are duplicates.
    Nothing is deleted; `failures --orphans` lists them.
    """
    try:
        refs = orphaned_refs(conn, [source_id]).get(source_id, [])
    except Exception:
        conn.rollback()
        logger.warning("Can't check orphaned files for %s", source_id, exc_info=True)
        return
    for ref in refs:
        logger.warning(
            "Retry of %s succeeded; an earlier failure left %s, which no receipt "
            "references (see `receipt-index failures --orphans`)",
            source_id,
            ref,
        )


@dataclass
class RetryResult:
    """Summary of one retry pass over one source."""

    processed: int = 0
    skipped: int = 0
    failed: int = 0
    receipts: list[Receipt] = field(default_factory=list)
    # Why the pass stopped early, if it did.
    stopped: str | None = None


def run_due_retries(
    conn: psycopg.Connection[dict[str, Any]],
    due: list[IngestLogEntry],
    *,
    pool: SourcePool,
    store: EvidenceStore,
    agents: Mapping[str, ReceiptAgent],
    llm_model: str,
    policy: RetryPolicy | None = None,
    own_source: str | None = None,
    control: RunControl | None = None,
    statement_agents: StatementAgents | None = None,
) -> RetryResult:
    """Run the items that are due again, one at a time.

    ``due`` comes from ``select_due``. For each item: take its lock (skip it
    if someone holds it), re-check that its latest row is still due, and

    - close a ``started`` row whose process died with a counted failure (it
      is retried after the normal backoff);
    - otherwise re-fetch it through the shared fetch path *before* writing
      ``started``, so an unreachable source leaves no row and uses up no
      attempt, then process it as attempt ``n``.

    ``agents`` maps ``"email"`` and ``"document"`` to their agents. A
    statement item (``source_type`` ``gdrive_statement``) goes to the
    statement pipeline with ``statement_agents``, never to ``process_item``;
    without them it is left for a run that has them. The pass
    ends when ``own_source`` (the source it runs for) can't be reached, or
    on a transient or config failure. When another source of the type can't
    be reached, only the item being looked for there is left for later.
    ``control`` (``serve``'s) can stop the pass between items.
    """
    policy = policy or RetryPolicy()
    result = RetryResult()
    for entry in due:
        if control is not None and control.should_stop():
            logger.info("Retries: stopping between items")
            break
        with (
            _running(control, entry.source_id),
            item_lock(conn, entry.source_id) as locked,
        ):
            if not locked:
                logger.info("Item %s is locked; leaving it", entry.source_id)
                continue
            history = get_item_history(conn, entry.source_id)
            latest = history[0] if history else None
            if (
                latest is None
                or not is_due(latest, _now())
                or item_done(conn, entry.source_id)
            ):
                conn.commit()
                continue
            conn.commit()
            state = attempt_state(history)
            source_name = latest.source_name
            source_type = latest.source_type
            email_date = latest.email_date
            # A statement item's rows carry no subject or sender, whatever an
            # older row holds: a Drive item's subject is its file name.
            statement = source_type == STATEMENT_INGEST_TYPE
            subject = None if statement else latest.email_subject
            sender = None if statement else latest.email_sender
            # A receipt item's failed rows keep their old blank for a NULL.
            failed_subject = None if statement else subject or ""
            failed_sender = None if statement else sender or ""
            if source_type == STATEMENT_INGEST_TYPE and statement_agents is None:
                # Left for a pass that has the statement agents, before any
                # fetch or row: a started row here would be closed next pass
                # as a counted failure, using up the item's attempts.
                logger.warning(
                    "Retry of statement %s left for later: no statement agents",
                    entry.source_id,
                )
                continue

            if latest.status == "started":
                logger.warning(
                    "Item %s has a started row and no outcome; its process "
                    "died. Recording a failure.",
                    entry.source_id,
                )
                _record_failure(
                    conn,
                    source_id=entry.source_id,
                    source_type=source_type,
                    source_name=source_name,
                    subject=failed_subject,
                    sender=failed_sender,
                    email_date=email_date,
                    exc=RuntimeError(_DIED_MID_ITEM),
                    extraction=None,
                    llm_model=llm_model,
                    policy=policy,
                    state=AttemptState(latest.attempt),
                    error_class="content",
                )
                result.failed += 1
                continue

            try:
                fetched = fetch_item(
                    pool,
                    source_id=entry.source_id,
                    source_name=source_name,
                    source_type=source_type,
                )
            except SourceDownError as exc:
                if own_source is None or own_source in pool.unavailable:
                    result.stopped = str(exc)
                    logger.error("Retries stopped: %s", exc)
                    break
                # Another source of the type is down (an item that names no
                # configured source is looked for in each): leave this item
                # for a later run, and carry on with the rest of the pass.
                logger.warning("Retry of %s left for later: %s", entry.source_id, exc)
                continue

            # A row that names no source keeps NULL, so the retry pass of
            # every source of its type still selects it.
            name = fetched.source_name or source_name
            insert_ingest_log(
                conn,
                source_id=entry.source_id,
                source_type=source_type,
                source_name=name,
                status="started",
                email_subject=subject,
                email_sender=sender,
                email_date=email_date,
                attempt=state.number,
            )
            if fetched.raw is None:
                exc_: Exception = fetched.item_error or LookupError(
                    "item is no longer in the source"
                )
                # A source's error can quote the item (a Drive file name can
                # hold an account number): a statement item's keeps its
                # class alone, as the statement pipeline's own errors do.
                message = (
                    type(exc_).__name__
                    if statement and fetched.item_error is not None
                    else str(exc_)
                )
                _record_failure(
                    conn,
                    source_id=entry.source_id,
                    source_type=source_type,
                    source_name=name,
                    subject=failed_subject,
                    sender=failed_sender,
                    email_date=email_date,
                    exc=exc_,
                    extraction=None,
                    llm_model=llm_model,
                    policy=policy,
                    state=state,
                    error_class="content",
                    error_message=message,
                )
                logger.warning("Retry of %s: %s", entry.source_id, message)
                result.failed += 1
                continue

            raw = fetched.raw
            if statement:
                assert statement_agents is not None  # checked before the fetch
                from receipt_index.statements import process_statement

                outcome = process_statement(
                    conn,
                    raw,
                    store=store,
                    source_name=fetched.source_name or raw.source_name,
                    agents=statement_agents,
                    llm_model=llm_model,
                    policy=policy,
                    state=state,
                    control=control,
                )
            else:
                agent = agents["document" if raw.source_type == "gdrive" else "email"]
                outcome = process_item(
                    conn,
                    raw,
                    store=store,
                    # Found, so the source that had it is known.
                    source_name=fetched.source_name or raw.source_name,
                    source_type=source_type,
                    agent=agent,
                    llm_model=llm_model,
                    policy=policy,
                    state=state,
                )
        if outcome.status == "success" and outcome.receipt is not None:
            result.processed += 1
            result.receipts.append(outcome.receipt)
            _warn_orphans(conn, entry.source_id)
        elif outcome.status == "success":  # a statement
            result.processed += 1
        elif outcome.status == "skipped":
            result.skipped += 1
        elif outcome.status == "failed":
            result.failed += 1
        if outcome.stops_source:
            result.stopped = _stop_message(outcome)
            logger.error("Retries %s", result.stopped)
            break
    return result
