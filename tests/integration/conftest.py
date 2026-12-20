"""Shared fixtures for integration tests."""

from __future__ import annotations

import re
import smtplib
from email import encoders
from email.mime.application import MIMEApplication
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest

from .ports import (
    GREENMAIL_IMAP_PORT as GREENMAIL_IMAP_PORT,  # re-exported for the tests
)
from .ports import (
    GREENMAIL_SMTP_PORT,
    MISSING,
    POSTGRES_HOST_PORT,
    dsn,
    skip_reason,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


# ---------------------------------------------------------------------------
# Postgres fixtures
# ---------------------------------------------------------------------------

# Tests run as superuser (main). test_db_logins.py applies the migrations'
# grants (apply_migration_grants) and runs the write and read paths as logins
# that hold only those grants, to catch a missing GRANT.
_MIGRATIONS = Path(__file__).resolve().parents[2] / "db" / "migrations"
_POSTGRES_HOST_PORT = POSTGRES_HOST_PORT
_DB_DSN = dsn("main", "localpass")  # pragma: allowlist secret


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Fail closed: skip every integration test unless all ports are set.

    There is no default port to fall back to, so a run without the devtest
    variables skips here, before any fixture runs or connection opens.
    pytest calls a conftest's setup hook only for the items under its own
    directory, however that directory was named on the command line, and
    the skip is raised here rather than through a skip mark, so it holds
    with the skipping plugin turned off too.
    """
    if MISSING:
        pytest.skip(skip_reason(MISSING))


def _run_migrations(conn: psycopg.Connection[dict[str, Any]]) -> None:
    """Apply migrations inline so tests don't need golang-migrate.

    Mirrors: public/000001, receipt/000001-000025 (tables, indexes and
    constraints). receipt/000014, 000019, 000020, 000022 and 000024 hold
    grants only. The
    grants are not applied here, since CI's Postgres has no application roles;
    apply_migration_grants applies them for the tests that need them.
    Keep in sync with db/migrations/ when schema changes.
    """
    # public/000001 — set_updated_at trigger function
    conn.execute(
        """\
        CREATE OR REPLACE FUNCTION public.set_updated_at()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = NOW();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    # receipt/000001 — receipts table, indexes, trigger
    # Drop the whole schema, so a table another branch's migration left in the
    # shared devtest database goes too. Nothing outside it depends on it:
    # set_updated_at, pg_trgm and the version tables live in public, and the
    # roles are cluster-wide.
    conn.execute("DROP SCHEMA IF EXISTS receipt CASCADE")
    conn.execute("CREATE SCHEMA receipt")
    conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    conn.execute(
        """\
        CREATE TABLE receipt.receipts (
            id              UUID NOT NULL DEFAULT uuidv7(),
            source_id       TEXT NOT NULL,
            source_type     TEXT NOT NULL DEFAULT 'imap',
            vendor          TEXT NOT NULL,
            amount          NUMERIC(12,2) NOT NULL,
            currency        TEXT NOT NULL DEFAULT 'USD',
            receipt_date    DATE NOT NULL,
            description     TEXT,
            confidence      REAL NOT NULL,
            pdf_path        TEXT NOT NULL,
            source_name     TEXT NOT NULL DEFAULT 'legacy-imap',
            email_subject   TEXT,
            email_sender    TEXT,
            email_date      TIMESTAMPTZ,
            file_name       TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            paid_amount     NUMERIC(12,2),
            field_confidence JSONB NOT NULL DEFAULT '{}'::jsonb,
            manual_fields   TEXT[] NOT NULL DEFAULT '{}',

            CONSTRAINT pk_receipts PRIMARY KEY (id),
            CONSTRAINT uq_receipts_source_id UNIQUE (source_id),
            CONSTRAINT ck_receipts_amount_non_negative CHECK (amount >= 0),
            CONSTRAINT ck_receipts_confidence_range
                CHECK (confidence >= 0 AND confidence <= 1),
            CONSTRAINT ck_receipts_paid_amount_non_negative
                CHECK (paid_amount IS NULL OR paid_amount >= 0)
        )
        """
    )
    conn.execute(
        "CREATE INDEX idx_receipts_vendor"
        " ON receipt.receipts USING gin (vendor gin_trgm_ops)"
    )
    conn.execute("CREATE INDEX idx_receipts_amount ON receipt.receipts (amount)")
    conn.execute(
        "CREATE INDEX idx_receipts_receipt_date ON receipt.receipts (receipt_date)"
    )
    # receipt/000008 — effective amount index
    conn.execute(
        "CREATE INDEX idx_receipts_effective_amount"
        " ON receipt.receipts ((COALESCE(paid_amount, amount)))"
    )
    conn.execute(
        """\
        CREATE OR REPLACE TRIGGER trg_receipts_set_updated_at
            BEFORE UPDATE ON receipt.receipts
            FOR EACH ROW
            EXECUTE FUNCTION public.set_updated_at()
        """
    )

    # receipt/000003 — ingest_log table and indexes
    conn.execute(
        """\
        CREATE TABLE receipt.ingest_log (
            id              UUID NOT NULL DEFAULT uuidv7(),
            source_id       TEXT NOT NULL,
            source_type     TEXT NOT NULL DEFAULT 'imap',
            status          TEXT NOT NULL,
            receipt_id      UUID,
            vendor          TEXT,
            amount          NUMERIC(12,2),
            email_subject   TEXT,
            email_sender    TEXT,
            email_date      TIMESTAMPTZ,
            error_message   TEXT,
            llm_input_tokens   INTEGER,
            llm_output_tokens  INTEGER,
            llm_cache_read_tokens INTEGER,
            llm_requests       INTEGER,
            llm_model          TEXT,
            source_name     TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            paid_amount     NUMERIC(12,2),

            CONSTRAINT pk_ingest_log PRIMARY KEY (id),
            CONSTRAINT ck_ingest_log_status
                CHECK (status IN ('started', 'success', 'failed', 'skipped')),
            CONSTRAINT fk_ingest_log_receipt FOREIGN KEY (receipt_id)
                REFERENCES receipt.receipts (id) ON DELETE SET NULL
        )
        """
    )
    conn.execute("CREATE INDEX idx_ingest_log_status ON receipt.ingest_log (status)")
    conn.execute(
        "CREATE INDEX idx_ingest_log_source_id ON receipt.ingest_log (source_id)"
    )
    conn.execute(
        "CREATE INDEX idx_ingest_log_created_at ON receipt.ingest_log (created_at)"
    )

    # receipt/000009 — sync_state table and trigger
    # (receipt/000010 — ingest_log 'started' status and source_name — is above)
    conn.execute(
        """\
        CREATE TABLE receipt.sync_state (
            id                 UUID NOT NULL DEFAULT uuidv7(),
            source_name        TEXT NOT NULL,
            source_type        TEXT NOT NULL,
            folder             TEXT NOT NULL,
            imap_uidvalidity   BIGINT,
            imap_last_uid      BIGINT,
            drive_page_token   TEXT,
            drive_account_id   TEXT,
            archive_enabled_at TIMESTAMPTZ,
            last_poll_at       TIMESTAMPTZ,
            last_success_at    TIMESTAMPTZ,
            last_error         TEXT,
            last_error_at      TIMESTAMPTZ,
            resets             INTEGER NOT NULL DEFAULT 0,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),

            CONSTRAINT pk_sync_state PRIMARY KEY (id),
            CONSTRAINT uq_sync_state_source_folder UNIQUE (source_name, folder),
            CONSTRAINT ck_sync_state_source_type
                CHECK (source_type IN ('imap', 'gdrive')),
            CONSTRAINT ck_sync_state_imap_cursor CHECK (
                source_type <> 'imap'
                OR (drive_page_token IS NULL AND drive_account_id IS NULL)),
            CONSTRAINT ck_sync_state_drive_cursor CHECK (
                source_type <> 'gdrive'
                OR (imap_uidvalidity IS NULL AND imap_last_uid IS NULL))
        )
        """
    )
    conn.execute(
        """\
        CREATE OR REPLACE TRIGGER trg_sync_state_set_updated_at
            BEFORE UPDATE ON receipt.sync_state
            FOR EACH ROW
            EXECUTE FUNCTION public.set_updated_at()
        """
    )

    # receipt/000011 — extractions, the append-only guard, manual_fields.
    # Run from the migration file itself, up to its grants, so the guard
    # under test is the one that ships.
    conn.execute(_schema_part("receipt", "000011"))

    # receipt/000012 — retries: attempt columns, error class, the 'queued'
    # status and retry_requests. Run from the migration file, up to its grants.
    conn.execute(_schema_part("receipt", "000012"))

    # receipt/000013 — ingest_log.receipt_link for link-only receipts. Run
    # from the migration file, up to its grants.
    conn.execute(_schema_part("receipt", "000013"))

    # receipt/000015 — order number and payment columns, receipt_events and
    # its append-only guard. Run from the migration file, up to its grants.
    conn.execute(_schema_part("receipt", "000015"))

    # receipt/000016 — kind, refund_of, the generated signed_amount and the
    # v_receipt_net view. Run from the migration file, up to its grants.
    conn.execute(_schema_part("receipt", "000016"))

    # receipt/000017 — stored_files, file_locations, provenance and
    # provenance_files; receipts.rendition_file_id; the legacy source columns
    # made nullable. Run from the migration file, up to its grants.
    conn.execute(_schema_part("receipt", "000017"))

    # receipt/000018 — one provenance row per receipt (none at bootstrap).
    conn.execute(_schema_part("receipt", "000018"))

    # receipt/000021 — duplicate_candidates, provenance_link_history and its
    # append-only guard, the merge columns and their trigger, and the merge
    # conditions of v_receipt_net.
    conn.execute(_schema_part("receipt", "000021"))

    # receipt/000023 — statements, their sources, revisions, accounts and
    # lines, the feed counter (its seeded row included) and their triggers.
    # Run from the migration file, up to its grants marker (the grants are in
    # 000024).
    conn.execute(_schema_part("receipt", "000023"))

    # receipt/000025 — line_items and receipts.line_items_state. Run from the
    # migration file, up to its grants.
    conn.execute(_schema_part("receipt", "000025"))
    conn.commit()


def _schema_part(schema: str, version: str) -> str:
    """A migration's SQL before its grants (CI's Postgres has no app roles)."""
    (path,) = (_MIGRATIONS / schema).glob(f"{version}_*.up.sql")
    sql = path.read_text()
    head, sep, _ = sql.partition("-- _all:")
    assert sep, f"{path.name}: no '-- _all:' grants marker"
    return head


# The grant-target roles every migration grants to by name. db/init creates
# them for the dev stack and deploy/db-init for production; CI has none.
GRANT_ROLES = (
    "receipt_index_dev_all",
    "receipt_index_dev_write",
    "receipt_index_dev_read",
)

# golang-migrate's version tables, under the names the Makefile gives them.
# The inline migrations above don't create them; migration 000014 grants on
# them, and pg_dump reads them.
_VERSION_TABLES = ("schema_migrations_public", "schema_migrations_receipt")

# A GRANT or REVOKE at the start of a line, through its semicolon; or a DO
# block (000014 grants inside one, guarded on the version tables existing).
_GRANT_STATEMENT = re.compile(
    r"^(?:(?:GRANT|REVOKE)\b[^;]*;|DO \$\$.*?^END \$\$;)", re.MULTILINE | re.DOTALL
)


def apply_migration_grants(conn: psycopg.Connection[dict[str, Any]]) -> None:
    """Run every migration's grants, as the files ship them, in order.

    Creates the grant-target roles and the version tables where they're
    missing, then clears the roles' grants on the schema, its tables and the
    version tables, so a grant left by an earlier run on a local database
    can't stand in for one a migration no longer makes. A grant removed from
    a migration file is then missing here too, which is what lets
    test_db_logins.py catch it.
    """
    sql = psycopg.sql
    for role in GRANT_ROLES:
        exists = conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
        ).fetchone()
        if not exists:
            # LOGIN with the dev password, as db/init/01-create-roles.sql makes
            # them: test_mcp_stdio.py logs in as these roles, and creates them
            # with a login only when they are absent.
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role),
                    sql.Literal("localpass"),  # pragma: allowlist secret
                )
            )
    for table in _VERSION_TABLES:
        conn.execute(
            sql.SQL(
                "CREATE TABLE IF NOT EXISTS public.{} "
                "(version BIGINT NOT NULL PRIMARY KEY, dirty BOOLEAN NOT NULL)"
            ).format(sql.Identifier(table))
        )
    roles = sql.SQL(", ").join(sql.Identifier(r) for r in GRANT_ROLES)
    conn.execute(sql.SQL("REVOKE ALL ON SCHEMA receipt FROM {}").format(roles))
    conn.execute(
        sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA receipt FROM {}").format(roles)
    )
    for table in _VERSION_TABLES:
        conn.execute(
            sql.SQL("REVOKE ALL ON public.{} FROM {}").format(
                sql.Identifier(table), roles
            )
        )
    for schema in ("public", "receipt"):
        for path in sorted((_MIGRATIONS / schema).glob("*.up.sql")):
            text = path.read_text()
            for match in _GRANT_STATEMENT.finditer(text):
                statement = match.group(0)
                if statement.startswith("DO") and not re.search(
                    r"\b(GRANT|REVOKE)\b", statement
                ):
                    continue
                conn.execute(statement)  # type: ignore[arg-type]
    conn.commit()


@pytest.fixture(scope="session")
def pg_conn() -> Iterator[psycopg.Connection[dict[str, Any]]]:
    """Session-scoped Postgres connection with schema bootstrapped."""
    try:
        conn = psycopg.connect(_DB_DSN, row_factory=psycopg.rows.dict_row)
    except psycopg.OperationalError:
        pytest.skip(f"Postgres not available at localhost:{_POSTGRES_HOST_PORT}")

    _run_migrations(conn)
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def _truncate_receipts(pg_conn: psycopg.Connection[dict[str, Any]]) -> None:
    """Clear the receipts, ingest_log, sync_state, retry_requests and stored files."""
    pg_conn.rollback()  # clear any dangling transaction from a prior test failure
    # The cascade reaches receipt.extractions, whose guard refuses TRUNCATE.
    # Replica mode skips ordinary triggers for this test-only statement.
    pg_conn.execute("SET LOCAL session_replication_role = replica")
    pg_conn.execute(
        "TRUNCATE receipt.ingest_log, receipt.receipts, receipt.sync_state, "
        "receipt.retry_requests, receipt.stored_files CASCADE"
    )
    pg_conn.commit()


# ---------------------------------------------------------------------------
# GreenMail / IMAP fixtures
# ---------------------------------------------------------------------------

_GREENMAIL_SMTP_PORT = GREENMAIL_SMTP_PORT


def _smtp_available() -> bool:
    """Check if GreenMail SMTP is reachable."""
    import socket

    try:
        s = socket.create_connection(("localhost", _GREENMAIL_SMTP_PORT), timeout=2)
        s.close()
        return True
    except OSError:
        return False


def seed_email(
    *,
    to_addr: str = "test@localhost",
    from_addr: str = "sender@example.com",
    subject: str = "Test Receipt",
    text_body: str | None = None,
    html_body: str | None = None,
    pdf_attachment: tuple[str, bytes] | None = None,
    message_id: str | None = None,
    attachments: list[tuple[str, str, bytes]] | None = None,
) -> None:
    """Send a test email to GreenMail via SMTP.

    GreenMail auto-creates mailboxes on first delivery when
    auth is disabled. ``attachments`` adds (file name, media type, bytes)
    parts after ``pdf_attachment``.
    """
    if html_body or pdf_attachment or attachments:
        msg = MIMEMultipart("mixed")
        if text_body:
            msg.attach(MIMEText(text_body, "plain"))
        if html_body:
            msg.attach(MIMEText(html_body, "html"))
        if pdf_attachment:
            filename, data = pdf_attachment
            att = MIMEApplication(data, "pdf")
            att.add_header("Content-Disposition", "attachment", filename=filename)
            msg.attach(att)
        for filename, media_type, data in attachments or []:
            maintype, subtype = media_type.split("/", 1)
            part = MIMEBase(maintype, subtype)
            part.set_payload(data)
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment", filename=filename)
            msg.attach(part)
    else:
        msg = MIMEText(text_body or "", "plain")  # type: ignore[assignment]

    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    if message_id is not None:
        msg["Message-ID"] = message_id

    with smtplib.SMTP("localhost", _GREENMAIL_SMTP_PORT) as smtp:
        smtp.send_message(msg)


@pytest.fixture(scope="session")
def greenmail_available() -> bool:
    """Check GreenMail is running; skip tests if not."""
    available = _smtp_available()
    if not available:
        pytest.skip(f"GreenMail not available at localhost:{_GREENMAIL_SMTP_PORT}")
    return available
