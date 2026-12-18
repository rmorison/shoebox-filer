# Receipt Search Index — Product Specification

**Version:** 0.4 — Draft
**Date:** 2026-03-14

---

## Intent

During accounting reconciliation, matching bank transactions to supporting receipts is slow and error-prone. Receipts arrive from multiple sources (forwarded emails, scanned documents, vendor order pages) and land in disconnected locations with no consistent metadata. The reconciler must mentally reverse-engineer vendor, amount, and date from a bank feed entry, then hunt through email folders and file stores to locate the matching receipt.

**This tool eliminates the search problem.** It pre-indexes receipts from all sources, extracts structured metadata, generates standardized PDF renditions, and provides fast lookup by vendor, amount, and date range — so that reconciliation becomes confirmation rather than investigation.

## Scope

### Phase 1 — Email Receipts

Ingest from a configured IMAP receipts folder. For each message: extract vendor, amount(s), and date; generate a PDF rendition; store metadata in a search index; store the PDF in a local file store.

### Phase 2 — Google Drive Receipts & Config-Based Sources

Replace per-source environment variables with a unified YAML configuration file that defines named sources. Add Google Drive ingestion: ingest from configured Drive folders containing scanned receipts and print-to-PDF captures. Extract metadata via vision-capable LLM, index and store alongside email-sourced receipts. Support multiple sources of each type (e.g., two IMAP accounts, three Drive folders).

### Always-On Ingestion

Run ingestion as a long-running service rather than a scheduled one-shot command, so new receipts are searchable within minutes of arriving (the target is configurable). Read each source incrementally, retry failed items, move processed items out of the input folders (opt-in for each source), backfill a source over a date range, and report health to the operator. See the [Always-On Ingest technical design](../../engineering/designs/always-on-ingest.md).

### Future

- Direct accounting software integration (attach receipts from index to transactions). Now the ledger's, a separate project that reads receipts from this service.
- Automated matching suggestions (fuzzy join unreconciled transactions against index). Now the ledger's: it matches bank lines to receipts. Matching duplicate receipts to each other stays here.
- Document extraction, without classification: the lines of PDF bank, card and loan statements, served to the ledger. Built; see the [Statement Extraction technical design](../../engineering/designs/statement-extraction.md).
- Cloud storage backend (S3/GCS) behind the same file store interface
- Google Drive push notifications (`changes.watch`), if a latency target under about a minute is ever needed

## Functional Requirements

### Phase 1 (Email Receipts)

| ID | Requirement |
|----|-------------|
| FR-01 | Ingest emails from a configured IMAP folder via standard IMAP protocol |
| FR-02 | Extract vendor name, transaction amount(s), and date from email content |
| FR-03 | Generate a single, human-readable PDF rendition of each receipt (rendered HTML body + embedded attachments) suitable for review by bookkeeper or claims adjuster |
| FR-04 | Store extracted metadata in PostgreSQL for indexed search |
| FR-05 | Store PDF renditions in a local file store using metadata-structured naming (`{date}__{vendor}__{amount}.pdf`) for human readability; directory layout compatible with future cloud storage migration |
| FR-06 | Search receipts by any combination of: vendor (substring), amount (exact or range), date (range) |
| FR-07 | Search results return metadata and a path/reference to the PDF file |
| FR-08 | Support idempotent ingestion — track processed messages by unique identifier (e.g., IMAP message ID) to skip already-seen items on subsequent runs |
| FR-09 | Handle common email receipt formats: forwarded vendor confirmations, attached PDF/image receipts, inline HTML order summaries |

### Phase 2 (Google Drive & Config)

| ID | Requirement |
|----|-------------|
| FR-10 | Define all ingestion sources in a YAML configuration file with named entries; secrets remain in environment variables |
| FR-11 | Support multiple sources of each type (e.g., two IMAP accounts, three Drive folders) |
| FR-12 | Ingest files from configured Google Drive folders via Google Drive API |
| FR-13 | Support PDF and image files (JPG, PNG) from Drive; convert images to PDF for storage |
| FR-14 | Extract metadata from Drive-sourced documents using vision-capable LLM (send page images for scanned receipts) |
| FR-15 | Track processed Drive files by Drive file ID for idempotent re-ingestion |
| FR-16 | CLI `ingest` command accepts `--source <name>` to ingest from a specific named source, or all sources by default |
| FR-17 | Search results include source name so users can identify which source a receipt came from |

### Receipt Data Model

Designed in the [receipt data-model design](../../engineering/designs/receipt-data-model.md).

| ID | Requirement |
|----|-------------|
| FR-18 | Extract the amount actually paid (or, for a refund, returned) separately from the order or statement total. Search, sorting and output use the paid amount where it is known, and the total otherwise |
| FR-19 | Report a confidence for each key field (vendor, total, paid amount, date and, where present, order number, payment, line items and kind), as well as overall |
| FR-20 | Re-extract existing receipts, selected by date range, source or ID, so that they gain new fields. A dry run estimates the cost first; repeat runs skip receipts already at the current extraction version; fields a person has edited are never overwritten; receipts still without a paid amount can be listed for review |
| FR-21 | Extract line items: description, quantity, unit price, line total and SKU or product ID where present. Search by item description and by SKU |
| FR-22 | Extract the order or invoice number, the payment method, the card or account's last four digits and the payer as printed. Never store a full card or account number |
| FR-23 | Record a refund or return as its own receipt, linked to the purchase it reverses, automatically when the vendor and order number identify one charged purchase and by hand otherwise. Report each purchase's net paid amount |
| FR-24 | Tag receipts from a controlled vocabulary whose tags can carry accounting tracking codes. A person defines tags; a person or an agent applies them. Search by tag and for untagged receipts |
| FR-25 | Record links from a receipt to records in other systems (system, external ID, optional URL). Look up receipts by link, and list receipts not yet linked in a given system |
| FR-26 | Search text across vendor, description, email subject, order number and line items |
| FR-27 | Edit a receipt's fields by hand. Every edit, tag change, link change and refund link is recorded with who made it, when and why, in a history that application code can't alter |

## Non-Functional Requirements

| ID | Requirement |
|----|-------------|
| NFR-01 | Runs locally — no cloud services required (PostgreSQL on localhost) |
| NFR-02 | Python 3.11+, project structure per engineering standards |
| NFR-03 | Docker Compose option for PostgreSQL and application |
| NFR-04 | CLI interface for ingestion and search operations |
| NFR-05 | File store abstraction layer to support local filesystem now, cloud storage later |
| NFR-06 | Source configuration via YAML config file; credentials (passwords, API keys, OAuth tokens) via environment variables |
| NFR-07 | LLM-powered extraction via Anthropic API (Haiku model for cost-effective parsing); agentic patterns via Pydantic-AI |
| NFR-08 | Structured output support (JSON/Pydantic models) via CLI flag for agent consumption; human-friendly text by default |

## Architecture Overview

```
┌─────────────┐     ┌─────────────┐
│ IMAP Folder  │     │ Google Drive │  (Phase 2)
└──────┬──────┘     └──────┬──────┘
       │                   │
       ▼                   ▼
┌──────────────────────────────────┐
│         Ingestion Pipeline       │
│  ┌───────────┐  ┌──────────────┐ │
│  │  Adapter   │  │  Metadata    │ │
│  │ (per src)  │  │  Extractor   │ │
│  └───────────┘  └──────────────┘ │
└──────────┬───────────────────────┘
           │
     ┌─────┴─────┐
     ▼           ▼
┌────────────┐ ┌────────────────┐
│ Postgres   │ │ Evidence Store │
│ (index,    │ │ (Google Drive: │
│ hashes,    │ │ originals,     │
│ provenance)│ │ renditions)    │
└────────────┘ └────────────────┘
     ┌───────────┘
     ▼
┌──────────────┐
│  CLI Search  │
│  Interface   │
└──────────────┘
```

**Key design decisions:**

- **PostgreSQL over SQLite:** Richer full-text search, better concurrency if we later add a web UI, aligns with existing infrastructure.
- **Evidence store:** Google Drive, owned by a dedicated account, holds each receipt's originals (the email as received, its attachments, the Drive source file) and its rendered PDF, in a defined directory and naming structure. Every file has a sha256 in the database. The interface works in bytes and stable references, not local paths; a local filesystem backend remains for development and offline use. See [ADR-0009](../../engineering/adr/0009-google-drive-evidence-store-with-originals-and-hashes.md).
- **Adapter pattern for sources:** Each ingestion source (IMAP, Drive, future vendor APIs) implements a common interface, keeping the pipeline source-agnostic.

## Success Criteria

1. Reconciler can find the matching receipt for a bank transaction in under 30 seconds (vs. 5-10 minutes today)
2. Existing ~200 email receipts are indexed and searchable
3. PDF renditions are clean enough to attach directly to accounting transactions
4. Incremental runs complete in under 60 seconds for a typical week's receipts
5. In a hand-checked sample of at least 30 re-extracted receipts, including gift cards, invoices, statements and refunds, the paid amount matches what was charged for at least 95%
6. After the back-catalogue re-extraction, every receipt either has a paid amount or is on the list of receipts that need review
7. A refund that names its order number, where one charged purchase has that vendor and order number, appears linked to it, and the purchase's net paid amount is correct
8. For every tag and link on a receipt, the history shows who set it and when

## Resolved Decisions

| ID | Decision |
|----|----------|
| RD-01 | **LLM extraction:** Anthropic Haiku model via Pydantic-AI for metadata parsing. Cost-effective and proven in other projects. This project may also inform new engineering standards for agentic patterns. |
| RD-02 | **File naming:** Metadata-structured (`{date}__{vendor}__{amount}.pdf`) for human readability and manual review. |
| RD-03 | **CLI output:** Human-friendly text by default; structured output (JSON/Pydantic models) via `--output json` flag for agent consumption. |
| RD-04 | **PDF rendition:** Single human-readable PDF per receipt — rendered HTML with embedded images/attachments. Target audience is bookkeeper during reconciliation and claims adjuster during documentation review. |
| RD-05 | **Project scope:** Standalone project. |
| RD-06 | **Ingestion mode:** Always-on service (`receipt-index serve`) that watches every source: IMAP IDLE with a safety poll, and the Google Drive changes feed polled. Each source is read from a stored position, and failed items are retried. The default target is a new receipt searchable within 5 minutes; the intervals that set it are configurable. The one-shot `ingest` command remains for development, catch-up and rollback. Replaces the earlier one-shot-only decision. See [ADR-0007](../../engineering/adr/0007-always-on-ingest-service.md) and [ADR-0008](../../engineering/adr/0008-incremental-source-sync-state.md). |
| RD-07 | **Idempotency and duplicates:** Track processed items by unique ID (e.g., IMAP message ID, Drive file ID) to skip on re-runs. A receipt has one or more provenance records, one per source item. A new item joins an existing receipt automatically only on an exact match: the hash of its whole original, the hash of its receipt document (never any other attachment), or the same order number, vendor and paid amount, always between receipts of the same kind. Metadata-only matches are flagged for review, not linked. Every link can be undone and is recorded. Amended by [ADR-0010](../../engineering/adr/0010-provenance-records-and-duplicate-detection.md). |
| RD-08 | **Config file:** YAML configuration for source definitions. Secrets stay in environment variables. Supports `${ENV_VAR}` interpolation for non-secret config values. |
| RD-09 | **Google Drive auth:** OAuth2 with offline refresh token stored as environment variable. Service accounts require folder sharing, which is less natural for personal Drive usage. |
| RD-10 | **Drive file handling:** PDFs copied directly to file store. Images (JPG, PNG) converted to PDF via Pillow; a phone photo saved as MPO (a JPEG holding more than one frame) is converted from its first frame. Google Docs exported as PDF via Drive API. |

## Open Questions

None for Phase 1 — all questions resolved during technical design. Phase 2 questions are tracked in the [Phase 2 technical design](../../engineering/designs/phase-2-gdrive-and-config.md).

| ID | Resolution |
|----|------------|
| ~~OQ-01~~ | Resolved in [ADR-0003](../../engineering/adr/0003-local-file-store-with-abstraction.md): year/month subdirectory structure (`{YYYY}/{MM}/`). |
