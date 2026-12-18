"""The statement pipeline: one statement item from its bytes to a revision (plan U5).

:func:`process_statement` runs one Drive statement item that ``serve``'s
intake or the retry pass has fetched and logged as ``started``:

1. If a statement already exists for the same bytes, record this item as one
   more source of it and stop: no model call.
2. Store the original, write-once, under ``originals/``.
3. Read the PDF under ``STATEMENT_BOUNDS``. A scan, an unreadable file or one
   over a bound is a ``rejected`` revision; a read that timed out or failed
   is an item error, retried a bounded number of times.
4. The first pass. A document type that isn't extracted, more than
   :data:`MAX_ACCOUNTS` accounts or a capped first pass is a ``rejected``
   revision.
5. One call per account, then the gates (U4).
6. One short transaction: the original's record, the revision, accounts,
   clean accounts' lines, the statement, its source row and the ``success``
   row of ``ingest_log``.

Every PDF read and model call happens before the transaction starts, since
the feed lock it takes makes every other statement writer wait.

Nothing here logs or records model output or statement text: a failed call
is a :class:`~receipt_index.statement_extraction.StatementCallError`, which
carries none, and every other error is recorded by its type (see
:func:`_safe_message`).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import sys
import unicodedata
import urllib.parse
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from types import BuiltinMethodType
from typing import TYPE_CHECKING, Any, Final

import psycopg

from receipt_index.errors import classify
from receipt_index.fetching import STATEMENT_INGEST_TYPE
from receipt_index.llm import quiet_payload_loggers
from receipt_index.originals import put_original
from receipt_index.pdf_reader import StatementRead, read_statement
from receipt_index.pdf_validate import STATEMENT_BOUNDS
from receipt_index.pipeline import ItemOutcome, RunControl
from receipt_index.repository import insert_ingest_log, record_original
from receipt_index.retries import AttemptState, RetryPolicy, failure_fields
from receipt_index.statement_extraction import (
    FIRST_PASS_VERSION,
    STATEMENT_PROMPT_VERSION,
    AccountExtraction,
    AccountRun,
    AccountType,
    CallUsage,
    FirstPass,
    LoanExtraction,
    StatementCallError,
    create_account_agent,
    create_first_pass_agent,
    mask_digits,
    period_dates,
    run_account,
    run_first_pass,
)
from receipt_index.statement_gates import (
    STATEMENT_TYPES,
    GatedAccount,
    GatedStatement,
    gate_statement,
)
from receipt_index.statement_repository import (
    AccountRow,
    LineRow,
    RevisionRow,
    add_source,
    create_statement,
    get_revision,
    insert_account,
    insert_lines,
    insert_revision,
    lock_feed,
    new_statement_id,
    original_location,
    set_current_revision,
    statement_for_sha256,
)
from receipt_index.store import StoreError, StoreFolder

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from uuid import UUID

    from pydantic_ai import Agent
    from pydantic_ai.models import Model
    from pydantic_ai.settings import ModelSettings

    from receipt_index.errors import ErrorClass
    from receipt_index.models import RawReceipt
    from receipt_index.statement_repository import Origin
    from receipt_index.store import EvidenceStore

logger = logging.getLogger(__name__)

# The source type of a statement item in ingest_log, apart from receipts.
STATEMENT_SOURCE_TYPE: Final = STATEMENT_INGEST_TYPE

# The most accounts a statement may list; more is rejected as over_bounds,
# accounts. Each account is its own watchdog step and model call.
MAX_ACCOUNTS: Final = 8

_PDF: Final = "application/pdf"
# Every original's name in the store: the folder already carries the date,
# the source and the hash, and a source's name can hold an account number
# or be no valid store name at all.
_STORE_NAME: Final = "statement.pdf"
# A file name's digit groups joined by anything but a word of five or more
# cased letters are one run (``4111_1111_1111_1234``, ``(4111)(1111)``,
# ``4111x1111``, ``4111-visa-1111``, a tatweel or a katakana long-vowel
# mark), and a run of this many digits or more becomes ``_NAME_CUT``, with
# no digits. The name is percent-decoded to a fixed point and
# NFKC-normalized first: an encoded mark is read as the mark, superscript,
# circled and fullwidth digits count as digits, and a modifier letter that
# NFKC folds to a plain one (``ʰ`` to ``h``) is a short word. A ``%XX`` left
# after decoding joins too, and its digits count. The database's CHECK on
# ``statement_sources.file_name`` (no eight digits in a row) stays the
# backstop.
_NAME_MIN_DIGITS: Final = 8
# A shorter run of cased letters between two digit groups joins them.
_NAME_MIN_WORD: Final = 5
_HEX: Final = frozenset("0123456789abcdefABCDEF")
# What a cut run becomes in a file name: no digits, since a run's last four
# are as often a date's tail as an account's, and the accounts hold theirs.
_NAME_CUT: Final = "[number]"
# Percent-decoding passes: enough for a double- or triple-encoded mark.
_NAME_DECODE_PASSES: Final = 4
_ACCOUNT_TYPES: Final[tuple[AccountType, ...]] = ("deposit", "card", "loan")

# read_statement's reasons that reject the statement, and as what.
_REJECTED_TYPES: Final = {"scan": "scan", "unreadable": "unreadable"}
_REJECTED_BOUNDS: Final = frozenset({"pages", "size", "memory", "text", "crash"})


# Tracing instrumentation patches the client, its transport, pydantic-ai or
# pydantic and exports what passes through: the statement's text and the
# model's output. `logfire` itself is no sign, since pydantic-ai's logfire
# extra imports it in every process. What is:
#
# - any OpenTelemetry instrumentor (a module under the package below);
# - any logfire integration module outside the baseline: each of logfire's
#   instrument_* calls loads its own (httpx, anthropic, openai, mcp,
#   pydantic_ai, ...), and the check fails closed on one it doesn't know.
#   The baseline is what the whole app loads at the pinned logfire, with no
#   instrument call; a test runs the real entry point and fails if a logfire
#   upgrade widens it, and another runs each instrument call for real.
_INSTRUMENTATION_PACKAGE: Final = "opentelemetry.instrumentation"
_LOGFIRE_INTEGRATIONS: Final = (
    "logfire._internal.integrations",
    "logfire.integrations",
)
_LOGFIRE_BASELINE: Final = frozenset(
    {
        "logfire._internal.integrations",
        "logfire._internal.integrations.executors",
        "logfire._internal.integrations.llm_providers",
        "logfire._internal.integrations.llm_providers.semconv",
        "logfire.integrations",
        "logfire.integrations.logging",
        "logfire.integrations.pydantic",
        "logfire.integrations.structlog",
    }
)


# logfire's pydantic plugin, whose setting says whether validations record.
_LOGFIRE_PYDANTIC_PLUGIN: Final = "logfire.integrations.pydantic"


class InstrumentationLoadedError(RuntimeError):
    """Tracing instrumentation is loaded: statement work is refused."""


def _under(name: str, package: str) -> bool:
    return name == package or name.startswith(f"{package}.")


def instrumentation_modules(modules: Iterable[str]) -> list[str]:
    """The names in ``modules`` that are a sign of tracing instrumentation."""
    return sorted(
        name
        for name in modules
        if _under(name, _INSTRUMENTATION_PACKAGE)
        or (
            any(_under(name, prefix) for prefix in _LOGFIRE_INTEGRATIONS)
            and name not in _LOGFIRE_BASELINE
        )
    )


def _pydantic_records() -> bool:
    """True when a pydantic plugin wraps validators (logfire's records).

    ``logfire.instrument_pydantic()``, or ``LOGFIRE_PYDANTIC_PLUGIN_RECORD``
    with no code at all, wraps every validator built after it, the
    TypeAdapters pydantic-ai builds included, and exports the validated
    values. No module name shows it, so two checks, either of which refuses:

    - logfire's plugin setting: anything but ``record`` off. Its include and
      exclude filters can skip this module's validators while recording
      pydantic-ai's, so the setting decides, not one validator. The plugin
      module is read from ``sys.modules`` (every process loads it through
      pydantic's plugin entry point), never imported here; if it is loaded
      but its setting can't be read, a logfire change, the check refuses.
    - a validator built here: pydantic-core's own methods are builtins, a
      plugin's wrappers are Python functions. That catches another plugin.
    """
    from pydantic import TypeAdapter

    plugin = sys.modules.get(_LOGFIRE_PYDANTIC_PLUGIN)
    if plugin is not None:
        try:
            record = plugin.get_pydantic_plugin_config().record
        except Exception:
            return True
        if record != "off":
            return True
    validator = TypeAdapter(dict[str, str]).validator
    return not all(
        isinstance(getattr(validator, method, None), BuiltinMethodType)
        for method in ("validate_python", "validate_json")
    )


def refuse_instrumentation(modules: Iterable[str] | None = None) -> None:
    """Refuse statement work if tracing instrumentation is loaded.

    Raises :class:`InstrumentationLoadedError` naming what it found (module
    names, never data). ``modules`` defaults to ``sys.modules``. Run when
    the statement agents are built, when ``serve`` starts, and at the start
    of every statement run, since an instrument call can come later in a
    long-lived process.

    Not everything is visible: pydantic-ai's ``Agent.instrument_all`` with a tracer
    provider loads no module, which every statement agent's own
    ``instrument = False`` covers. Nor does tracing that isn't OpenTelemetry
    or logfire: an APM agent (``sentry_sdk`` with its httpx integration,
    ``ddtrace``, ``newrelic``, ``elasticapm``) or a code-level
    ``@logfire.instrument`` decorator. And it runs once per item, so a change
    made by another thread during a model call is seen at the next item. The
    tests and the deployment rule stay the guard (plan U5, Tracing).
    """
    found = instrumentation_modules(list(sys.modules if modules is None else modules))
    if _pydantic_records():
        found.append("a pydantic plugin recording validations")
    if found:
        msg = (
            "statement work is refused: tracing instrumentation is loaded "
            f"({', '.join(found)}), and it would export statement text"
        )
        raise InstrumentationLoadedError(msg)


@dataclass(frozen=True)
class StatementAgents:
    """The first-pass agent and one agent per account type."""

    first_pass: Agent[None, FirstPass]
    accounts: Mapping[AccountType, Agent[None, Any]]

    @classmethod
    def create(
        cls, model: Model, settings: ModelSettings | None = None
    ) -> StatementAgents:
        """Every statement agent, built only through the guarded constructors.

        ``model`` must be a model object from ``llm.anthropic_model`` (or a
        pydantic-ai test model): the constructors refuse a name or an
        Anthropic model whose client could trace. Refuses to build anything
        while tracing instrumentation is loaded.
        """
        refuse_instrumentation()
        return cls(
            first_pass=create_first_pass_agent(model, settings),
            accounts={
                account_type: create_account_agent(account_type, model, settings)
                for account_type in _ACCOUNT_TYPES
            },
        )


class StatementItemError(Exception):
    """An item error of the statement pipeline: retried, then terminal."""


class StatementStoppedError(Exception):
    """The process is stopping: the item ends between phases, uncounted."""


_STOPPED = "the process is stopping; the statement is retried after the uncounted delay"


@dataclass
class _Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0

    def add(self, usage: CallUsage | None) -> None:
        if usage is not None:
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens
            self.requests += usage.requests


@dataclass(frozen=True)
class _Extracted:
    """A statement read and extracted, ready to write."""

    revision: RevisionRow
    gated: GatedStatement | None


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _step(control: RunControl | None, source_id: str) -> None:
    """Re-mark the item's watchdog clock: each phase is its own step.

    A stop asked for since the last step ends the item here, before the
    next phase starts, as a :class:`StatementStoppedError`: no revision, no
    counted attempt, and the item is retried after the uncounted delay. A stop
    asked for during the last account call lets the item finish, since only
    the gates and one short write are left.
    """
    if control is None:
        return
    if control.should_stop():
        raise StatementStoppedError(_STOPPED)
    control.step(source_id)


def _is_name_digit(char: str) -> bool:
    return unicodedata.digit(char, None) is not None


def _ends_name_run(char: str) -> bool:
    return unicodedata.category(char) in ("Lu", "Ll", "Lt")


def _escape_at(name: str, i: int) -> bool:
    """A ``%XX`` escape starts at ``i``."""
    return name[i] == "%" and len(name) > i + 2 and set(name[i + 1 : i + 3]) <= _HEX


def _decoded(name: str) -> str:
    """``name`` percent-decoded, NFKC-normalized and stripped of NULs.

    Repeated until it stops changing, a few passes at most: a pass can
    make a new escape (``%3①`` becomes ``%31``). A bad escape is kept as it
    is and bytes that aren't UTF-8 become U+FFFD: decoding never raises.
    """
    for _ in range(_NAME_DECODE_PASSES):
        decoded = unicodedata.normalize("NFKC", urllib.parse.unquote(name)).replace(
            "\x00", ""
        )
        if decoded == name:
            break
        name = decoded
    return name


def _cut_name_runs(name: str) -> str:
    """Replace every run of ``_NAME_MIN_DIGITS`` digits or more by ``_NAME_CUT``.

    A run starts at a digit and takes every later digit up to the next word
    of ``_NAME_MIN_WORD`` cased letters or more. A ``%XX`` escape inside it
    joins (its hex letters end nothing), and its digits count. Whatever
    lies between the run's last digit and the word is kept as it is.
    Linear in the name's length.
    """
    out: list[str] = []
    i, end = 0, len(name)
    while i < end:
        if not _is_name_digit(name[i]):
            out.append(name[i])
            i += 1
            continue
        last = j = i
        while j < end:
            if _escape_at(name, j):
                for k in (j + 1, j + 2):
                    if _is_name_digit(name[k]):
                        last = k
                j += 3
                continue
            if _ends_name_run(name[j]):
                word = j
                while word < end and _ends_name_run(name[word]):
                    word += 1
                if word - j >= _NAME_MIN_WORD:
                    break
                j = word
                continue
            if _is_name_digit(name[j]):
                last = j
            j += 1
        run = name[i : last + 1]
        digits = sum(_is_name_digit(char) for char in run)
        out.append(run if digits < _NAME_MIN_DIGITS else _NAME_CUT)
        i = last + 1
    return "".join(out)


def masked_file_name(name: str | None) -> str | None:
    """A source item's file name with every long digit run cut (Masking).

    Stricter than a description. The name is percent-decoded to a fixed
    point and NFKC-normalized, so an encoded mark is read as the mark and
    superscript, circled and fullwidth digits count as digits. Then digit
    groups joined by anything but a word of five or more cased letters are
    one run, so a card number joined by ``_ # ( ) .``, by ``x``, ``a`` or
    ``-visa-``, or by a tatweel, is one run, and a run of eight digits or
    more becomes ``[number]``. A file name has no amounts to keep readable,
    so a long date run (``2027-01-31``), or digits either side of a short
    word, is cut as well. The description mask then runs as a backstop. It
    writes any digit outside ASCII still left (a digit of another script,
    which NFKC keeps) and any vulgar fraction in ASCII, so a stored name can
    differ from its decoded form in its digits.

    Known limits: groups split by a word of five or more letters stay
    apart; numerals spelled out, written as CJK numerals or as Roman
    numerals aren't digits; a number written in hex isn't read as one. Two
    more only ever cut too much: a name encoded five or more times over is
    kept partly encoded (with its digits cut), and the digits inside a
    ``%XX`` still left count toward the eight.

    Bounded: at most ``_NAME_DECODE_PASSES`` passes, each linear in the
    name's length. The result after the last pass is cut either way, but
    it isn't promised to be a fixed point: for a name that hasn't settled
    by then, masking it again can change it further.

    Never raises: a name it can't make safe to store is dropped (None), so
    no name can fail an item.
    """
    if name is None:
        return None
    try:
        # Again until it stops changing, a few passes at most: the
        # description mask's own clean-up can join a new escape. Every pass
        # cuts, so the result is cut even when the last pass still changed
        # it; it is then not promised to come out the same if masked again.
        masked = name
        for _ in range(_NAME_DECODE_PASSES):
            again, _ = mask_digits(_cut_name_runs(_decoded(masked)))
            if again is None:
                return None
            if again == masked:
                break
            masked = again
        masked = masked.replace("\x00", "")
        masked.encode("utf-8")  # a lone surrogate can't be stored
    except Exception:
        return None
    return masked or None


def _safe_message(exc: BaseException) -> str:
    """An error's text for ingest_log and the log, never model output.

    A statement call's error carries none by construction. A database error
    can quote a failing row's values in its detail, so only its type and
    SQLSTATE are kept; any other error type is kept by name alone unless it
    is one the pipeline raises itself.
    """
    if isinstance(
        exc,
        StatementCallError
        | StatementItemError
        | StatementStoppedError
        | InstrumentationLoadedError,
    ):
        return str(exc)
    if isinstance(exc, psycopg.Error):
        return f"{type(exc).__name__} (SQLSTATE {exc.sqlstate})"
    if isinstance(exc, OSError):
        return f"{type(exc).__name__}: {exc.strerror or 'OS error'}"
    return type(exc).__name__


def _rejected(
    read: StatementRead | None,
    document_type: str,
    *,
    rejected_bound: str | None = None,
    model: str | None = None,
    usage: _Usage | None = None,
    printed_account_count: int | None = None,
) -> RevisionRow:
    return RevisionRow(
        origin="ingest",
        document_type=document_type,
        status="rejected",
        rejected_bound=rejected_bound,
        pages=None if read is None else read.pages,
        printed_account_count=printed_account_count,
        llm_model=model,
        prompt_version=None if model is None else str(STATEMENT_PROMPT_VERSION),
        first_pass_version=None if model is None else str(FIRST_PASS_VERSION),
        input_tokens=0 if usage is None else usage.input_tokens,
        output_tokens=0 if usage is None else usage.output_tokens,
    )


def _not_called(listed_type: AccountType) -> AccountRun:
    """An account whose pages lie past the document's: an empty extraction."""
    output: AccountExtraction | LoanExtraction = (
        LoanExtraction()
        if listed_type == "loan"
        else AccountExtraction(line_order="oldest_first")
    )
    return AccountRun(output=output, capped=False, usage=CallUsage())


def extract_statement(
    data: bytes,
    *,
    agents: StatementAgents,
    llm_model: str,
    source_id: str,
    control: RunControl | None,
    usage: _Usage,
    origin: Origin = "ingest",
) -> _Extracted:
    """Read and extract one statement: steps 3 to 5. No database access.

    ``origin`` is recorded on the revision: ``ingest`` for intake,
    ``rerun`` for ``statements rerun``. Both runs take the same steps, so
    the same read bounds, prompts, mask and gates.

    Raises :class:`StatementItemError` for a read that should be retried,
    and lets a :class:`StatementCallError` through.
    """
    extracted = _extract_statement(
        data,
        agents=agents,
        llm_model=llm_model,
        source_id=source_id,
        control=control,
        usage=usage,
    )
    return replace(extracted, revision=replace(extracted.revision, origin=origin))


def _extract_statement(
    data: bytes,
    *,
    agents: StatementAgents,
    llm_model: str,
    source_id: str,
    control: RunControl | None,
    usage: _Usage,
) -> _Extracted:
    _step(control, source_id)
    start_failure: str | None = None
    try:
        read = read_statement(data, bounds=STATEMENT_BOUNDS)
    except OSError as exc:
        # Starting the reader failed (no processes or descriptors left, or a
        # full temporary directory): the same bounded, retried item error.
        start_failure = _safe_message(exc)
    if start_failure is not None:
        # Raised outside the except block, so the error carries no context.
        msg = f"the statement reader couldn't start: {start_failure}"
        raise StatementItemError(msg)
    logger.info(
        "Statement %s read: %s pages, encrypted=%s, reason=%s",
        source_id,
        read.pages,
        read.encrypted,
        read.reason,
    )
    if read.reason in _REJECTED_TYPES:
        return _Extracted(_rejected(read, _REJECTED_TYPES[read.reason]), None)
    if read.reason in _REJECTED_BOUNDS:
        return _Extracted(
            _rejected(read, "over_bounds", rejected_bound=read.reason), None
        )
    if read.reason is not None or read.page_texts is None or read.pages is None:
        # timeout (a CPU or wall-clock limit, or a kill) or failed.
        msg = f"the statement read stopped: {read.reason}"
        raise StatementItemError(msg)
    if len(read.page_texts) != read.pages:
        msg = f"the reader returned {len(read.page_texts)} pages of {read.pages}"
        raise StatementItemError(msg)
    pages = read.page_texts

    _step(control, source_id)
    first_run = run_first_pass(agents.first_pass, pages)
    usage.add(first_run.usage)
    first = first_run.output
    if first is None:  # capped: the account list doesn't fit
        return _Extracted(
            _rejected(
                read,
                "over_bounds",
                rejected_bound="accounts",
                model=llm_model,
                usage=usage,
            ),
            None,
        )
    if first.document_type not in STATEMENT_TYPES:
        return _Extracted(
            _rejected(read, first.document_type, model=llm_model, usage=usage),
            None,
        )
    if len(first.accounts) > MAX_ACCOUNTS:
        return _Extracted(
            _rejected(
                read,
                "over_bounds",
                rejected_bound="accounts",
                model=llm_model,
                usage=usage,
                printed_account_count=first.printed_account_count,
            ),
            None,
        )

    runs: list[AccountRun] = []
    for listed in first.accounts:
        if listed.last_page > read.pages:
            runs.append(_not_called(listed.account_type))
            continue
        _step(control, source_id)
        run = run_account(
            agents.accounts[listed.account_type], pages, listed, first.period
        )
        usage.add(run.usage)
        runs.append(run)

    gate_failure: str | None = None
    try:
        gated = gate_statement(first, runs)
    except Exception as exc:
        # The gates raise one GateInputError with a fixed message; anything
        # else is a bug. Either way an item error, kept by its class alone,
        # so no message can quote the model's output.
        gate_failure = type(exc).__name__
    if gate_failure is not None:
        # Raised outside the except block: ``from None`` would only hide the
        # original, which would stay reachable as ``__context__``.
        msg = f"the gates refused the statement: {gate_failure}"
        raise StatementItemError(msg)
    period = period_dates(first.period)
    start, end = period if isinstance(period, tuple) else (None, None)
    revision = RevisionRow(
        origin="ingest",
        document_type=first.document_type,
        status=gated.status,
        hold_reason=gated.hold_reason,
        masked_runs=gated.masked_runs,
        period_start=start,
        period_end=end,
        printed_account_count=first.printed_account_count,
        pages=read.pages,
        llm_model=llm_model,
        prompt_version=str(STATEMENT_PROMPT_VERSION),
        first_pass_version=str(FIRST_PASS_VERSION),
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )
    return _Extracted(revision, gated)


def _money(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def _account_row(account: GatedAccount) -> AccountRow:
    loan = account.loan
    return AccountRow(
        ordinal=account.ordinal,
        occurrence=account.occurrence,
        account_type=account.account_type,
        status=account.status,
        content_digest=bytes.fromhex(account.content_digest),
        institution=account.institution,
        last4=account.last4,
        currency=account.currency,
        period_start=account.period_start,
        period_end=account.period_end,
        held_by_statement=account.held_by_statement,
        failure_class=account.failure_class,
        difference=_money(account.difference),
        first_page=account.first_page,
        last_page=account.last_page,
        line_order=account.line_order,
        date_grace_days=account.date_grace_days,
        beginning_balance=_money(account.beginning_balance),
        ending_balance=_money(account.ending_balance),
        section_totals=[asdict(t) for t in account.section_totals],
        column_totals=[asdict(t) for t in account.column_totals],
        principal_before=None if loan is None else _money(loan.principal_before),
        principal_after=None if loan is None else _money(loan.principal_after),
        principal_paid=None if loan is None else _money(loan.principal_paid),
        interest=None if loan is None else _money(loan.interest),
        escrow=None if loan is None else _money(loan.escrow),
        fees=None if loan is None else _money(loan.fees),
        advances=None if loan is None else _money(loan.advances),
    )


def _line_rows(account: GatedAccount) -> list[LineRow]:
    return [
        LineRow(
            ordinal=line.ordinal,
            posted_date=line.posted_date,
            description=line.description,
            amount=Decimal(line.amount),
            page=line.page,
            transaction_date=line.transaction_date,
            running_balance=_money(line.running_balance),
            section=line.section,
        )
        for line in account.lines
    ]


def _write_accounts(
    conn: psycopg.Connection[dict[str, Any]],
    revision_id: UUID,
    accounts: Sequence[GatedAccount],
) -> None:
    for account in accounts:
        account_id = insert_account(conn, revision_id, _account_row(account))
        if account.lines:
            insert_lines(conn, account_id, _line_rows(account))


def _write_run(
    conn: psycopg.Connection[dict[str, Any]],
    statement_id: UUID,
    extracted: _Extracted,
) -> UUID:
    """Append one run: its revision, its accounts and their lines.

    The caller holds the feed lock, then points the statement at the
    revision (a new statement, or a rerun's ``set_current_revision``) in
    the same transaction.
    """
    revision_id, _ = insert_revision(conn, statement_id, extracted.revision)
    if extracted.gated is not None:
        _write_accounts(conn, revision_id, extracted.gated.accounts)
    return revision_id


def _success_row(
    conn: psycopg.Connection[dict[str, Any]],
    raw: RawReceipt,
    *,
    source_name: str,
    llm_model: str | None,
    usage: _Usage,
    state: AttemptState,
) -> None:
    insert_ingest_log(
        conn,
        source_id=raw.source_id,
        source_type=STATEMENT_SOURCE_TYPE,
        source_name=source_name,
        status="success",
        email_subject=None,
        email_sender=None,
        email_date=None,
        llm_input_tokens=usage.input_tokens,
        llm_output_tokens=usage.output_tokens,
        llm_requests=usage.requests,
        llm_model=llm_model if usage.requests else None,
        attempt=state.number,
        commit=False,
    )


def _record_failure(
    conn: psycopg.Connection[dict[str, Any]],
    raw: RawReceipt,
    *,
    source_name: str,
    exc: BaseException,
    error_class: ErrorClass,
    usage: _Usage,
    llm_model: str,
    policy: RetryPolicy,
    state: AttemptState,
) -> None:
    fields = failure_fields(policy, state, error_class, _now())
    try:
        insert_ingest_log(
            conn,
            source_id=raw.source_id,
            source_type=STATEMENT_SOURCE_TYPE,
            source_name=source_name,
            status="failed",
            email_subject=None,
            email_sender=None,
            email_date=None,
            error_message=_safe_message(exc),
            llm_input_tokens=usage.input_tokens,
            llm_output_tokens=usage.output_tokens,
            llm_requests=usage.requests,
            llm_model=llm_model if usage.requests else None,
            attempt=fields.attempt,
            counts_attempt=fields.counts_attempt,
            next_retry_at=fields.next_retry_at,
            error_class=fields.error_class,
        )
    except Exception as write_error:
        logger.warning(
            "Failed to write ingest log for %s: %s",
            raw.source_id,
            _safe_message(write_error),
        )


def _add_copy(
    conn: psycopg.Connection[dict[str, Any]],
    raw: RawReceipt,
    existing: UUID,
    *,
    source_name: str,
    file_name: str | None,
    received_at: datetime,
    llm_model: str,
    usage: _Usage,
    state: AttemptState,
) -> ItemOutcome:
    """Record a copy of a statement's bytes: a source row and a success row."""
    add_source(
        conn,
        statement_id=existing,
        source_name=source_name,
        source_id=raw.source_id,
        file_name=file_name,
        received_at=received_at,
    )
    _success_row(
        conn,
        raw,
        source_name=source_name,
        llm_model=llm_model,
        usage=usage,
        state=state,
    )
    conn.commit()
    logger.info("Statement %s is a copy of statement %s", raw.source_id, existing)
    return ItemOutcome("success")


def _error_class(exc: BaseException) -> ErrorClass:
    """How a statement failure is retried.

    A statement call's class was taken from its original error. A request
    timeout counts as an attempt (an item error), so a slow account is
    retried a bounded number of times, never forever. The pipeline's own
    item errors are item errors.
    """
    if isinstance(exc, StatementCallError):
        if exc.kind == "timeout":
            return "content"
        return exc.error_class
    if isinstance(exc, StatementItemError):
        return "content"
    if isinstance(exc, InstrumentationLoadedError | StatementStoppedError):
        # The process, not the item: stop the source, count no attempt.
        return "config"
    return classify(exc)


def process_statement(
    conn: psycopg.Connection[dict[str, Any]],
    raw: RawReceipt,
    *,
    store: EvidenceStore,
    source_name: str,
    agents: StatementAgents,
    llm_model: str,
    policy: RetryPolicy | None = None,
    state: AttemptState | None = None,
    control: RunControl | None = None,
) -> ItemOutcome:
    """Run one statement item, already logged as ``started``.

    A held or rejected statement is a success: its revision is written. Any
    error writes no revision and records a ``failed`` row: a transient or
    config one stops the source (``ItemOutcome.stops_source``), an item
    error is retried with the usual backoff.
    """
    policy = policy or RetryPolicy()
    state = state or AttemptState(1)
    usage = _Usage()
    data = raw.raw_bytes or raw.file_content
    try:
        # At the start of every run: an instrument call, or a payload
        # logger set below INFO, can come after serve started. A refusal
        # stops the source as a config failure; a logger is clamped again.
        refuse_instrumentation()
        quiet_payload_loggers()
        if not data:
            msg = "the statement item has no file content"
            raise StatementItemError(msg)
        digest = hashlib.sha256(data).digest()
        file_name = masked_file_name(raw.file_name)
        received_at = raw.date or _now()

        existing = statement_for_sha256(conn, digest)
        if existing is not None:
            return _add_copy(
                conn,
                raw,
                existing,
                source_name=source_name,
                file_name=file_name,
                received_at=received_at,
                llm_model=llm_model,
                usage=usage,
                state=state,
            )
        conn.commit()

        stored = put_original(
            conn,
            store,
            data,
            media_type=_PDF,
            folder=StoreFolder.for_original(received_at, source_name, digest),
            name=_STORE_NAME,
        )
        # Recorded at once, in its own short transaction (no feed lock), so
        # a run that fails after the store write leaves a recorded original:
        # the retry finds it by its hash and stores no second copy, whatever
        # its received date. Unlike a receipt's, whose rows come only with
        # the receipt. No statement may point at it yet; nothing reads one
        # that way (the read contract reaches an original only through a
        # statement). This also ends the read transaction before the PDF
        # read and the model calls.
        original_id = record_original(
            conn,
            ref=stored.ref,
            sha256=digest,
            byte_size=len(data),
            media_type=_PDF,
        )
        conn.commit()
        extracted = extract_statement(
            data,
            agents=agents,
            llm_model=llm_model,
            source_id=raw.source_id,
            control=control,
            usage=usage,
        )

        # One short transaction, in the U2 insert order. The feed lock comes
        # first, and the copy check again under it: another source may have
        # written a statement from the same bytes during the model calls.
        # Then this item is a copy too. Its model run is wasted, but it is a
        # success with no new revision, not an error and not an attempt. Its
        # original was recorded when it was put, so a copy stored under this
        # source's folder isn't an orphan.
        lock_feed(conn)
        existing = statement_for_sha256(conn, digest)
        if existing is not None:
            return _add_copy(
                conn,
                raw,
                existing,
                source_name=source_name,
                file_name=file_name,
                received_at=received_at,
                llm_model=llm_model,
                usage=usage,
                state=state,
            )
        statement_id = new_statement_id(conn)
        revision_id = _write_run(conn, statement_id, extracted)
        create_statement(
            conn,
            statement_id=statement_id,
            original_file_id=original_id,
            source_sha256=digest,
            revision_id=revision_id,
            status=extracted.revision.status,
            document_type=extracted.revision.document_type,
        )
        add_source(
            conn,
            statement_id=statement_id,
            source_name=source_name,
            source_id=raw.source_id,
            file_name=file_name,
            received_at=received_at,
        )
        _success_row(
            conn,
            raw,
            source_name=source_name,
            llm_model=llm_model,
            usage=usage,
            state=state,
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        if isinstance(exc, StatementCallError):
            usage.add(exc.usage)
        cls = _error_class(exc)
        _record_failure(
            conn,
            raw,
            source_name=source_name,
            exc=exc,
            error_class=cls,
            usage=usage,
            llm_model=llm_model,
            policy=policy,
            state=state,
        )
        # By type and message only: never a traceback, which could hold
        # statement text in its frames or a database row in its detail.
        logger.warning(
            "Statement %s failed (%s): %s", raw.source_id, cls, _safe_message(exc)
        )
        return ItemOutcome("failed", error_class=cls)
    logger.info(
        "Statement %s: %s, %s",
        raw.source_id,
        extracted.revision.status,
        extracted.revision.document_type,
    )
    return ItemOutcome("success")


# ---------------------------------------------------------------------------
# statements rerun (plan U8)
# ---------------------------------------------------------------------------


class StatementRerunError(Exception):
    """A rerun refused, nothing written: before any model call, or when its
    new revision can't be read back before the commit."""


class StatementCommitUnknownError(Exception):
    """The rerun's commit failed in a way that leaves its outcome unknown
    (no reply, or the server ended the session): its new revision may or may
    not have been written. Carries the error's class only."""


def _commit_may_have_landed(
    conn: psycopg.Connection[dict[str, Any]], exc: psycopg.Error
) -> bool:
    """Whether a failed COMMIT may still have been written.

    A refusal leaves the connection open with an SQLSTATE (a deferred
    constraint, a serialization failure), and the server has rolled back.
    No SQLSTATE means no reply came; class 08 (connection) or 57P (the server
    ended the session) can follow a commit record already made durable.
    """
    state = exc.sqlstate
    return conn.closed or state is None or state.startswith(("08", "57P"))


@dataclass(frozen=True)
class RerunOutcome:
    """A rerun's new revision, as written."""

    previous_revision: int
    revision: int
    change_seq: int


def rerun_statement(
    conn: psycopg.Connection[dict[str, Any]],
    store: EvidenceStore,
    statement_id: UUID,
    *,
    agents: StatementAgents,
    llm_model: str,
) -> RerunOutcome:
    """Run a statement again from its stored original, as a new revision.

    The same steps as intake (U5 steps 3 to 5, :func:`extract_statement`),
    so the same read bounds, prompts, mask and gates, with
    ``origin = 'rerun'``. The read and the model calls run with no
    transaction open. Then one short transaction, under the feed lock,
    appends the revision, its accounts and lines, and makes it current
    (:func:`~receipt_index.statement_repository.set_current_revision`, which
    draws the statement's new place in the feed): every earlier revision is
    kept as it is, and the append-only triggers refuse any change to one.
    The new revision is current whatever its status.

    Raises :class:`StatementRerunError` (no statement, no stored original,
    an original the store can't open or read, stored bytes that don't
    match the statement's hash, or a new revision that can't be read back),
    :class:`StatementItemError` (a read or the gates failed) or
    :class:`~receipt_index.statement_extraction.StatementCallError` (a model
    call failed). Any of them writes nothing. A database refusal is raised
    as is, and writes nothing either. If the commit fails with no reply, or the
    server ends the session, it raises :class:`StatementCommitUnknownError`:
    the new revision may or may not have been written.
    """
    current = get_revision(conn, statement_id)
    location = original_location(conn, statement_id)
    conn.commit()
    if current is None or location is None:
        msg = f"no statement {statement_id}"
        raise StatementRerunError(msg)
    if location["ref"] is None:
        msg = f"statement {statement_id} has no stored original"
        raise StatementRerunError(msg)
    try:
        with store.open(location["ref"]) as fh:
            data = fh.read()
    except (OSError, StoreError) as exc:
        # A locator the store refuses (InvalidRefError) is a StoreError.
        # By class only: either message can quote the locator or a path.
        msg = f"the stored original can't be read: {type(exc).__name__}"
        raise StatementRerunError(msg) from None
    if hashlib.sha256(data).digest() != bytes(location["source_sha256"]):
        msg = (
            f"the stored original of statement {statement_id} doesn't match its "
            "SHA-256; nothing was run"
        )
        raise StatementRerunError(msg)

    # As at the start of every intake run.
    refuse_instrumentation()
    quiet_payload_loggers()
    extracted = extract_statement(
        data,
        agents=agents,
        llm_model=llm_model,
        source_id=f"rerun of {statement_id}",
        control=None,
        usage=_Usage(),
        origin="rerun",
    )

    try:
        # As intake does. The revision trigger would take the counter's row
        # lock first anyway; taking it here keeps the order explicit, the
        # feed lock before any statement row, if the trigger changes.
        lock_feed(conn)
        revision_id = _write_run(conn, statement_id, extracted)
        change_seq = set_current_revision(
            conn,
            statement_id=statement_id,
            revision_id=revision_id,
            status=extracted.revision.status,
            document_type=extracted.revision.document_type,
        )
        row = conn.execute(
            "SELECT revision FROM receipt.statement_revisions WHERE id = %s",
            (revision_id,),
        ).fetchone()
        if row is None:
            # Checked before the commit, so a failure here writes nothing:
            # nothing after the commit can fail the rerun but the report.
            msg = "the new revision can't be read back; nothing was written"
            raise StatementRerunError(msg)
        try:
            conn.commit()
        except psycopg.Error as exc:
            if not _commit_may_have_landed(conn, exc):
                raise  # The server refused the commit: nothing was written.
            raise StatementCommitUnknownError(type(exc).__name__) from exc
    except BaseException:
        # A rollback on a dead connection fails too; the first error stands.
        with contextlib.suppress(psycopg.Error):
            conn.rollback()
        raise
    logger.info(
        "Statement %s rerun: revision %s, %s, %s",
        statement_id,
        row["revision"],
        extracted.revision.status,
        extracted.revision.document_type,
    )
    return RerunOutcome(
        previous_revision=current["revision"],
        revision=row["revision"],
        change_seq=change_seq,
    )
