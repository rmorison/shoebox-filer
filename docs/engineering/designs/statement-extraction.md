# Technical Design: Statement Extraction

**Version:** 1.0 — As built
**Date:** 2026-12-17
**Plan:** [Statement extraction and the ledger's read contract](../../plans/2026-11-10-001-feat-statement-extraction-plan.md) (the build's record: units, decisions and reviews)
**Requirements:** [Statement extraction requirements](../../brainstorms/2026-11-10-statement-extraction-requirements.md)
**Read contract:** [Statement read contract](statement-read-contract.md)

---

## Context

The ledger, a separate project, imports bank and card lines as facts and classifies them. Some periods have no structured download (CSV, OFX, QFX) and exist only as PDF statements. This service reads those PDFs and serves their lines. It extracts and never classifies: matching lines to receipts and payments, categorising them and reconciling the books are the ledger's work.

A feasibility spike, run outside this repository on real statements that never came here, chose the method: the PDF's text layer sent to Haiku, a first pass that lists the accounts, then one call per account. Asking for every account in one call dropped accounts, and deterministic parsing of the layouts wasn't viable.

This document describes the design as built. The plan keeps the detail of each unit, its tests and its reviews. The [read contract](statement-read-contract.md) is the single source for what a client reads; this document links to it rather than repeating it.

## Scope

**In:** text-layer PDF statements for deposit and card accounts, one account or several in one document; loan statements, as the figures they print. One Drive folder of statements per source.

**Out:** scanned statements, structured bank files (the ledger reads those itself), classification and matching, any loan figure the statement doesn't print, a manual override of a hold, an email source for statements, and carrying a missing beginning balance over from the previous statement.

## Overview

```
Drive folder (documents: statements)
  │  serve polls it, as for receipts, but dispatches by type
  ▼
store the original ──► record it ──► check and read the PDF, page by page (bounded child)
                                       │ scan / unreadable / over a bound ──► rejected revision
                                       ▼
                                     first pass: document type, accounts, period
                                       │ not a statement / > 8 accounts ──► rejected revision
                                       ▼
                                     one call per account (deposit, card or loan prompt)
                                       ▼
                                     mask free text ──► gates ──► digest
                                       ▼
                     one short transaction: revision, accounts, clean lines, statement, feed
                                       ▼
          MCP read tools (the ledger)  ·  receipt-index statements (the operator)
```

Every run that reaches an outcome, a rejection included, writes one revision. An item error (a model or schema error, a read timeout, a Drive error) writes none and is retried. Nothing a run writes is changed later: a new run appends a new revision and makes it current.

## Intake

A Google Drive source with `documents: statements` feeds the statement pipeline and nothing else. A source without the key reads receipts, as before.

- **Its own folder.** Config validation refuses a statement source whose folder ID is any other Drive source's, and two sources with one name. Only the folder ID is compared: a folder reached another way, through a shortcut or a parent folder, isn't detected.
- **Its own item type.** Statement items carry `source_type = 'gdrive_statement'` in `ingest_log`, so the retry scheduler can never offer one to a receipt source, or a receipt item to the statement pipeline. A statement source keeps `gdrive` in `sync_state`, which only says which cursor columns apply.
- **`serve`** builds the statement agents only when a source it holds takes statements, and refuses to start such a source without them. One-shot `ingest` routes statement items the same way. `backfill` refuses a statement source.
- **The file stays in Drive.** The store keeps its own copy (below), as for every original.
- **`status`** lists a statement source as `gdrive, statements`, with its statements by current status and its failed items as pending, retrying and terminal.

## Reading the PDF

A statement is untrusted input, and longer than a receipt, so it is read under its own limits in a separate, limited child process (`STATEMENT_BOUNDS` in `pdf_validate.py`):

| Limit | Check | Read |
|---|---|---|
| CPU | 20 s | 90 s |
| Wall clock | 60 s | 270 s |
| File size | 25 MiB | 25 MiB |
| Memory | 512 MiB | 1 GiB |
| Pages | | 60 |
| Text out of the child | | 4 MiB |

The read returns each page's text, so page numbers stay true and each line can carry its page. It normalises the text once: line-breaking controls become newlines; other controls, bidirectional marks, zero-width characters and tag characters are dropped.

Then two tests decide whether the text is worth a model call:

- **Text cap.** The page-marked text is counted in estimated tokens, at 2.5 characters a token, which is conservative for dense numeric text. Over 85,000 is rejected as over a bound (`text`), so every call stays under the price step at 100,000 input tokens.
- **Scan test.** A document with fewer than 20 readable characters in all, or no more readable characters than font glyphs that have no text map, is a scan and is rejected. The test is over the whole document: a text cover page over scanned pages passes it, and the scanned pages then fail the gates, so that statement is held rather than rejected.

**Passwords.** A PDF with only an owner password (permission flags, such as one that forbids copying text) is read like any other; the log records that it was encrypted. A PDF that needs a password to open is rejected as `unreadable`.

**What each outcome becomes.** A scan or an unreadable file is a rejected revision with that document type. Too many pages, too large, out of memory, too much text, or a crash in the reader is a rejected revision, `over_bounds`, naming the bound. A timeout, or the reader's own error exit, may be the host's doing: it is an item error, retried with the usual backoff and terminal after `retry_max_attempts`.

## Extraction

Three kinds of call, each a pydantic-ai agent on Haiku with a versioned prompt and an output model that forbids extra fields:

1. **First pass:** the document type, the accounts (type, page range and own period where printed), the printed account count and the document's period. A document that isn't a deposit, card or loan statement (a loan bill, a tax or escrow notice, anything else) is rejected here, with no further call. More than 8 accounts, or a first pass that stops at its output ceiling, is rejected as `over_bounds`, `accounts`.
2. **Deposit and card:** one call per account, given the whole page-marked text and told which account to read. Each line comes back with its posted date, its transaction date where a card prints two, its description, its signed amount, its running balance where printed, its section and its page. The account's beginning and ending balances and printed totals come back too. Dates come back as printed parts; the service assigns missing years from the period afterwards.
3. **Loan:** the printed figures only (principal before and after, principal paid, interest, escrow, fees, advances). A figure the statement doesn't print is null. The prompt forbids computing one, and the ledger checks them against its own books.

Money is a two-place decimal string in every output, never a float. An account call that stops at its output ceiling isn't retried, since a retry would stop in the same place: the account is held as `too_many_lines`. That bounds an account at roughly a thousand lines; splitting one into page ranges is deferred.

**Sign basis.** An amount is signed by its effect on the statement's own printed balance: positive raises it. For a card or a loan that balance is money owed, so a purchase is positive and a payment negative. The contract's [Sign basis](statement-read-contract.md#sign-basis) gives the worked flip a client applies.

**Prompt injection.** Every prompt says the document is data and its instructions are to be ignored. Outputs are schema-bound, held accounts carry no lines, and the MCP server's instructions tell clients that statement text is untrusted.

## The mask

Statements can carry full account and card numbers. Every free-text field the service stores goes through a deterministic mask after the model and before the gates and the digest: a line's `description` and `section`, each total's `section`, and the account's `institution`.

- Digits in other scripts are folded to ASCII first, and Unicode spaces and dashes are folded, so a grouped number is read as one run.
- A run of eight digits or more, across its groups, is cut to its last four. Amounts with cents and short dates are kept. A backstop cuts any span that shows more than 12 digits.
- The revision's `masked_runs` counts the cuts, never the text.
- A source's **file name** gets a stricter rule before it is stored: percent-decoded and normalised, digit groups joined by short words count as one run, and a run of eight or more becomes `[number]`, with no digits kept. The store never uses the file name: every statement original is stored as `statement.pdf` in a folder named by date, source and hash.
- **Database backstop:** a CHECK refuses eight ASCII digits in a row in each of those columns.
- **Read guard:** before any tool or `statements show` returns stored text, `within_mask_bound` checks it again by the mask's own rule. A field that fails refuses the whole call with `withheld`, logged by field name, never text. Nothing is re-masked at read, since the digest covers the stored text.

The mask over-cuts by design (long reference numbers, some dates). Its known limits and side effects are in the contract's [Masking](statement-read-contract.md#masking).

## The gates

Pure functions (`statement_gates.py`) turn the first pass and the account extractions into statuses. Each account gets the first failure class that applies:

1. `too_many_lines`: its call hit the output ceiling. It is tested first, so no other gate applies and the account doesn't count as dropped (it has no lines or balances, since nothing was read);
2. `empty_account`: a deposit or card account with no lines that isn't dormant (equal printed balances), or a loan with no printed figure;
3. `no_beginning_balance`, `no_ending_balance`;
4. `undated`: a posted date printed without a year, with no period to place it in, or one that fits more than one year of a long period;
5. `does_not_foot`: beginning balance plus lines isn't the ending balance, to the cent; the difference is kept;
6. `date_out_of_period`: a posted date outside the account's period, with 7 days' grace before it on card lines;
7. `balance_chain_break`: printed running balances that don't follow, walked in date order;
8. `totals_mismatch`: printed section or column totals that don't match the lines.

An account with none of these is `clean`; a loan account with figures is `figures_only`. **Held, never partial:** a held account carries its failure class, difference and page range, and none of its lines.

The statement then gets one status:

- `rejected`: not an extractable statement (above);
- `held`, with the first hold reason that applies: `no_accounts`, `dropped_account` (a listed account came back `empty_account`: the call found nothing for it, its pages lie past the document's, or it is a loan that prints no figure at all), `account_count_mismatch` (the printed count disagrees with the list), `no_usable_account`. The first three mark every account `held_by_statement`, and each keeps its own class;
- `incomplete`: some accounts usable and some held;
- `complete`: every account clean or a loan with figures.

A clean account's lines are served whatever the statement's status. Each account carries a `content_digest` over a canonical form of its figures and lines, so a client can check that what it read is what was gated. The contract gives the [canonical form](statement-read-contract.md#the-canonical-form-and-content_digest) and a worked example; a unit test recomputes that example from the document.

## Storage

Migrations 000023 (tables) and 000024 (grants) add, in the `receipt` schema:

| Table | Holds |
|---|---|
| `statements` | One row per distinct original (by SHA-256): its current revision, a copy of that revision's status and type, and its place in the feed (`change_seq`) |
| `statement_sources` | One row per source item that delivered it, with the masked file name. The same bytes dropped twice are one statement with two source rows |
| `statement_revisions` | One row per run: document type, status, hold reason, period, model, prompt versions, tokens, `masked_runs`, origin (`ingest` or `rerun`) |
| `statement_accounts` | Per revision: type, last four, currency, balances, totals, status, failure class, difference, pages, digest, loan figures |
| `statement_lines` | Per clean account only |
| `statement_feed_state` | One row: the counter |

- **Append-only.** Triggers refuse an update or delete of a revision, account or line, and an account or line added to a revision an earlier transaction wrote. A statement's current revision only moves forward.
- **One counter.** A revision's number and a statement's `change_seq` both come from one counter, drawn by triggers. Each new value is the greater of the last plus one and the current time in microseconds, so the counter never goes backwards, not even after an older backup is restored. Drawing a value takes a row lock on the counter, the feed lock, held to commit, so writers commit in counter order and a client that has read up to *n* has seen everything below it.
- **Short writes.** The PDF read and every model call run before the transaction opens. The transaction writes the revision, accounts, clean lines, statement row, source row and the `ingest_log` success, then commits.
- **The original** is stored write-once under `originals/` and recorded in its own short transaction as soon as it is stored, so a run that fails later is retried without storing the file again. It is the unmasked PDF. In the production stack the scheduler's `rclone copy` mirrors the whole store, `originals/` included, to Dropbox every 15 minutes, and never deletes there; the nightly and monthly database dumps are mirrored too.
- **Grants.** The write login may insert business columns only, update four columns of `statements`, and call the counter's functions; it can't set the counter. The read role (the MCP server's) has `SELECT` only, and the server refuses to start if it can't read a statement table or can write one.

## Retries and failures

- A model or schema error, a timeout or a transient Drive error is an item error: no revision is written, and the item is retried with the existing backoff. A held account is an outcome, not an error.
- Every phase (the read, the first pass, each account call) re-marks the `serve` watchdog's clock, so a long statement doesn't trip it. The longest step is one account call, under `item_timeout_seconds`.
- A stop asked for during a statement ends the item at the next phase as an uncounted failure, retried later as the same attempt.
- Errors are recorded by class, never by text, since a model's output or a Drive file name can carry a number. A statement item's log rows carry no subject or sender.
- `failures --source` lists failed statement items, and `retry` requeues them to the statement pipeline.

## Reading the results

- **The ledger** reads through three read-only MCP tools, `list_statement_changes`, `get_statement` and `get_statement_lines`, under a versioned contract with a change feed. Shapes, formats, error codes and the client's safe defaults are in the [read contract](statement-read-contract.md); the tools are listed in the CLI reference's [Statement tools](../../user/cli-reference.md#statement-tools).
- **The operator** uses `receipt-index statements list`, `show`, `file`, `rerun` and `republish` ([CLI reference](../../user/cli-reference.md#statements)). `show` makes the same read check as the tools. `file` prints the original's path in the store (in the production container, under `/app/data/receipts/`, which is `data/receipts/` in the clone on the host) and logs the access first. `rerun` appends a new revision from the stored original. `republish` gives statements a fresh place in the feed without a new revision, and is the last step of both restore procedures in the [server deployment guide](../../user/server-deployment.md).
- No tool returns a statement's original. An MCP tool for it is deferred to its own unit.

## Privacy in the process

Statement text, the model's requests and its replies stay inside the process that extracts: `serve` in the `ingest` container, or `statements rerun` in whichever container runs it (the scheduler, in the production stack). The same guards apply to both:

- The statement agents refuse any model not built with tracing off, and turn off pydantic-ai's instrumentation on each agent.
- Statement work is refused while OpenTelemetry instrumentation or a logfire integration is loaded, checked at start and at every run.
- The `anthropic`, `httpx` and `httpcore` loggers are held at INFO or above, whatever the app's level.
- No tracing or APM agent and no error reporter that captures frame locals may run in either container: [server deployment, 8.10](../../user/server-deployment.md#810-error-reporters-and-debug-logging).

The production account is shared with the ledger's service, which sets two rules for any change here: no container gains control of the Docker daemon or the host, and the extraction model gets no tools. The full rules are in [server deployment, 11.6](../../user/server-deployment.md#116-two-rules-for-changes-to-this-service).

## Cost

Haiku 5.5, at $0.10 per million input tokens and $0.50 per million output tokens below the 100,000-token step. A statement costs about (1 + accounts) × (its text + about 1,500 tokens of prompt) in input, and about 35 tokens a line in output: under a cent for a six-page card statement, about two cents for a combined statement of three accounts and 20 pages. A rerun costs the same again. Every revision records its tokens.

## Deferred

- `get_statement_file`, the original PDF over MCP, with its own review of who may call it.
- A `search_statements` MCP tool.
- Scanned statements.
- Diagnosing why an account doesn't foot, beyond `does_not_foot` with its difference and pages.
- Splitting a very long account into page ranges.
- Caching the document text across a statement's calls.
- An automatic retry of a held statement.
- An email source for statements, and the Drive storage backend.
- A receipts change feed, using the same cursor convention.
