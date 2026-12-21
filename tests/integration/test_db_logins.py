"""The application's write paths run as a login that holds only the _write grants.

Production runs three logins (Database Standards: _all, _write, _read). The
application logs in as a member of ``receipt_index_dev_write`` and nothing
else; backups, forensics and the MCP server as a member of
``receipt_index_dev_read``. Every other integration test runs as the
superuser, so none of them would notice a missing grant.

Here the migrations' own grants are applied (``apply_migration_grants``), then
the CLI runs as two test logins: ``ingest`` (a success and a failure, with
the retry columns), ``retry --yes``, a second ``ingest`` that runs the
requeued item, and ``reextract``; the Drive cursor is saved directly, since
CI has no Drive. Removing a grant that one of these needs from a migration
file fails this module.

The logins are created here, as ``main``, because CI's Postgres has no
application roles. Roles are cluster-level, so they outlive the run; each
run resets their memberships and checks them before trusting a pass.
"""

from __future__ import annotations

import json
import textwrap
import uuid
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import psycopg
import pytest
from click.testing import CliRunner
from psycopg import errors, sql
from pydantic_ai.exceptions import UnexpectedModelBehavior

from receipt_index.cli import cli
from receipt_index.mcp_server import startup_check
from receipt_index.models import (
    FieldConfidence,
    LineItem,
    Payment,
    ReceiptMetadata,
)
from receipt_index.repository import save_drive_cursor

from .conftest import (
    _POSTGRES_HOST_PORT,
    GRANT_ROLES,
    GREENMAIL_IMAP_PORT,
    apply_migration_grants,
    seed_email,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.integration

Conn = psycopg.Connection[dict[str, Any]]

_PASSWORD = "localpass"  # pragma: allowlist secret
_WRITE_LOGIN = "receipt_index_it_write"
_READ_LOGIN = "receipt_index_it_read"
# Each login and the one grant-target role it may belong to.
_LOGINS = {
    _WRITE_LOGIN: "receipt_index_dev_write",
    _READ_LOGIN: "receipt_index_dev_read",
}


def _dsn(login: str) -> str:
    return (
        f"postgresql://{login}:{_PASSWORD}@localhost:"
        f"{_POSTGRES_HOST_PORT}/receipt_index_dev"
    )


def _memberships(conn: Conn, login: str) -> set[str]:
    rows = conn.execute(
        """\
        SELECT g.rolname
          FROM pg_auth_members m
          JOIN pg_roles r ON r.oid = m.member
          JOIN pg_roles g ON g.oid = m.roleid
         WHERE r.rolname = %s
        """,
        (login,),
    ).fetchall()
    return {r["rolname"] for r in rows}


def _ensure_login(conn: Conn, login: str, member_of: str) -> None:
    """A plain login, a member of ``member_of`` and of nothing else."""
    exists = conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname = %s", (login,)
    ).fetchone()
    verb = "ALTER" if exists else "CREATE"
    conn.execute(
        sql.SQL(
            "{} ROLE {} WITH LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE "
            "NOBYPASSRLS PASSWORD {}"
        ).format(sql.SQL(verb), sql.Identifier(login), sql.Literal(_PASSWORD))
    )
    # No privileges of its own: only the membership may supply them.
    conn.execute(
        sql.SQL("REVOKE ALL ON SCHEMA receipt FROM {}").format(sql.Identifier(login))
    )
    conn.execute(
        sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA receipt FROM {}").format(
            sql.Identifier(login)
        )
    )
    for other in _memberships(conn, login) - {member_of}:
        conn.execute(
            sql.SQL("REVOKE {} FROM {}").format(
                sql.Identifier(other), sql.Identifier(login)
            )
        )
    conn.execute(
        sql.SQL("GRANT {} TO {}").format(
            sql.Identifier(member_of), sql.Identifier(login)
        )
    )


@pytest.fixture()
def logins(pg_conn: Conn) -> None:
    """The migrations' grants, and the two test logins."""
    pg_conn.rollback()
    apply_migration_grants(pg_conn)
    for login, member_of in _LOGINS.items():
        _ensure_login(pg_conn, login, member_of)
    pg_conn.commit()


@pytest.fixture()
def write_conn(logins: None) -> Iterator[Conn]:
    conn = psycopg.connect(_dsn(_WRITE_LOGIN), row_factory=psycopg.rows.dict_row)
    yield conn
    conn.close()


@pytest.fixture()
def read_conn(logins: None) -> Iterator[Conn]:
    conn = psycopg.connect(_dsn(_READ_LOGIN), row_factory=psycopg.rows.dict_row)
    yield conn
    conn.close()


def test_logins_hold_only_their_grant_role(logins: None, pg_conn: Conn) -> None:
    """Checked first, so a pass below can't come from extra privilege."""
    for login, member_of in _LOGINS.items():
        assert _memberships(pg_conn, login) == {member_of}
        role = pg_conn.execute(
            "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb "
            "FROM pg_roles WHERE rolname = %s",
            (login,),
        ).fetchone()
        assert role == {
            "rolsuper": False,
            "rolbypassrls": False,
            "rolcreaterole": False,
            "rolcreatedb": False,
        }
        owned = pg_conn.execute(
            "SELECT count(*) AS n FROM pg_class c JOIN pg_roles r "
            "ON r.oid = c.relowner WHERE r.rolname = %s",
            (login,),
        ).fetchone()
        assert owned == {"n": 0}
    # The grant-target roles themselves are members of nothing.
    for role_name in GRANT_ROLES:
        assert _memberships(pg_conn, role_name) == set()
    pg_conn.commit()


# ---------------------------------------------------------------------------
# The write login: every write path the application has
# ---------------------------------------------------------------------------


def _meta(subject: str) -> ReceiptMetadata:
    return ReceiptMetadata(
        vendor="Acme Parking (U.S.), LLC",
        amount=Decimal("12.50"),
        paid_amount=Decimal("12.50"),
        date=date(2026, 10, 1),
        description=subject,
        confidence=0.95,
        field_confidence=FieldConfidence(
            vendor=0.9, amount=0.9, paid_amount=0.9, date=0.9
        ),
        line_items=[LineItem(description="Day pass", line_total=Decimal("12.50"))],
        line_items_complete=True,
    )


class _Llm:
    """A mock agent: content failure while ``failing`` names the subject.

    It stands in for extraction only, so the write paths run without an API
    key; it says nothing about the real LLM stack.
    """

    def __init__(self) -> None:
        self.failing: set[str] = set()
        self.output = _meta("ok")
        self.agent = MagicMock()
        self.agent.run_sync.side_effect = self._run

    def _run(self, message: Any, *args: Any, **kwargs: Any) -> MagicMock:
        text = message if isinstance(message, str) else str(message[0])
        for subject in self.failing:
            if subject in text:
                raise UnexpectedModelBehavior("output validation failed")
        usage = MagicMock()
        usage.input_tokens = 100
        usage.output_tokens = 50
        usage.cache_read_tokens = 0
        usage.requests = 1
        result = MagicMock()
        result.output = self.output
        result.usage = usage
        return result


def _config(tmp_path: Path, *, login: str, user: str, source: str) -> Path:
    (tmp_path / "store").mkdir(exist_ok=True)
    path = tmp_path / f"{login}.yaml"
    path.write_text(
        textwrap.dedent(
            f"""\
            sources:
              - name: {source}
                type: imap
                host: localhost
                port: {GREENMAIL_IMAP_PORT}
                username: {user}
                password: any
                folder: INBOX
                use_ssl: false
            database:
              url: {_dsn(login)}
            store:
              path: {tmp_path / "store"}
            llm:
              api_key: not-used
            """
        )
    )
    return path


def _invoke(config: Path, *args: str) -> Any:
    result = CliRunner().invoke(cli, ["--config", str(config), *args])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result


def _statuses(conn: Conn, source_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT status FROM receipt.ingest_log WHERE source_id = %s "
        "ORDER BY created_at, id",
        (source_id,),
    ).fetchall()
    conn.commit()
    return [r["status"] for r in rows]


def test_write_paths_run_as_the_write_login(
    greenmail_available: bool,
    logins: None,
    pg_conn: Conn,
    write_conn: Conn,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = _Llm()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-used")
    monkeypatch.setattr(
        "receipt_index.extraction.create_extraction_agent",
        lambda *a, **kw: llm.agent,
    )
    user = f"logins-{uuid.uuid4().hex[:8]}@localhost"
    source = f"logins-{uuid.uuid4().hex[:6]}"
    config = _config(tmp_path, login=_WRITE_LOGIN, user=user, source=source)
    good_id = f"<{uuid.uuid4().hex}@example.com>"
    bad_id = f"<{uuid.uuid4().hex}@example.com>"
    seed_email(
        to_addr=user,
        subject="Parking good",
        # The card line lets re-extraction keep its last four (read_checks).
        text_body="Total: $12.50\nPaid with card ending 1234",
        message_id=good_id,
    )
    seed_email(
        to_addr=user,
        subject="Parking bad",
        text_body="Total: $12.50",
        message_id=bad_id,
    )

    # 1. ingest: receipts, extractions, ingest_log (started, success, failed
    #    with the retry columns), the IMAP cursor, record_poll, the locks.
    llm.failing = {"Parking bad"}
    result = _invoke(config, "ingest", "--source", source)
    assert result.exit_code in (0, 1), result.output
    assert _statuses(pg_conn, good_id) == ["started", "success"]
    assert _statuses(pg_conn, bad_id) == ["started", "failed"]
    failed = pg_conn.execute(
        "SELECT attempt, error_class, next_retry_at FROM receipt.ingest_log "
        "WHERE source_id = %s AND status = 'failed'",
        (bad_id,),
    ).fetchone()
    assert failed is not None and failed["error_class"] == "content"
    assert failed["next_retry_at"] is not None
    receipt = pg_conn.execute(
        "SELECT id FROM receipt.receipts WHERE source_id = %s", (good_id,)
    ).fetchone()
    assert receipt is not None
    # Its original: the message, recorded and linked (000019's grants).
    original = pg_conn.execute(
        "SELECT p.original_status, p.source_sha256 IS NOT NULL AS hashed,"
        " pf.role, l.purpose FROM receipt.provenance p"
        " JOIN receipt.provenance_files pf ON pf.provenance_id = p.id"
        " JOIN receipt.file_locations l ON l.file_id = pf.file_id"
        " WHERE p.source_id = %s",
        (good_id,),
    ).fetchall()
    assert original == [
        {
            "original_status": "stored",
            "hashed": True,
            "role": "message",
            "purpose": "original",
        }
    ]
    # Its rendition, recorded with its PDF status (000020's grants).
    rendition = pg_conn.execute(
        "SELECT f.pdf_status, f.repaired_from_id FROM receipt.receipts r"
        " JOIN receipt.stored_files f ON f.id = r.rendition_file_id"
        " WHERE r.id = %s",
        (receipt["id"],),
    ).fetchone()
    assert rendition == {"pdf_status": "ok", "repaired_from_id": None}
    state = pg_conn.execute(
        "SELECT imap_last_uid, last_poll_at, last_success_at "
        "FROM receipt.sync_state WHERE source_name = %s",
        (source,),
    ).fetchone()
    assert state is not None and state["imap_last_uid"] is not None
    assert state["last_poll_at"] is not None
    pg_conn.commit()

    # 2. retry --yes: a retry_requests row, its count, and a 'queued' row.
    result = _invoke(config, "retry", bad_id, "--yes")
    assert result.exit_code == 0, result.output
    assert _statuses(pg_conn, bad_id)[-1] == "queued"
    request = pg_conn.execute(
        "SELECT db_user, matched, requeued FROM receipt.retry_requests"
    ).fetchone()
    assert request == {"db_user": _WRITE_LOGIN, "matched": 1, "requeued": 1}
    pg_conn.commit()

    # 3. ingest again: the requeued item runs, as a retry, and succeeds.
    llm.failing = set()
    result = _invoke(config, "ingest", "--source", source)
    assert result.exit_code == 0, result.output
    assert _statuses(pg_conn, bad_id)[-1] == "success"

    # 4. reextract: reads the receipt FOR UPDATE, rewrites every column it
    #    may write (each needs its UPDATE grant) and appends to the history.
    #    The new answer differs in every field, or reextract writes nothing.
    llm.output = ReceiptMetadata(
        vendor="Acme Parking (U.S.), LLC, Garage 2",
        amount=Decimal("20.00"),
        paid_amount=Decimal("18.00"),
        currency="EUR",
        date=date(2026, 10, 2),
        description="re-extracted",
        order_number="A-100",
        payment=Payment(method="card", last4="1234", payer="Jane Doe"),
        confidence=0.99,
        field_confidence=FieldConfidence(
            vendor=0.8, amount=0.8, paid_amount=0.8, date=0.8, payment=0.8
        ),
        line_items=[
            LineItem(
                description="Day pass",
                quantity=Decimal(2),
                unit_price=Decimal("10"),
                line_total=Decimal("20"),
                sku="DP-1",
            )
        ],
        line_items_complete=True,
    )
    # What ingest stored (000025): the items, and the receipt's state.
    items = (
        "SELECT r.line_items_state, i.line_total, i.sku FROM receipt.receipts r"
        " JOIN receipt.line_items i ON i.receipt_id = r.id WHERE r.id = %s"
    )
    assert pg_conn.execute(items, (receipt["id"],)).fetchall() == [
        {"line_items_state": "complete", "line_total": Decimal("12.50"), "sku": None}
    ]
    before = pg_conn.execute(
        "SELECT count(*) AS n FROM receipt.extractions WHERE receipt_id = %s",
        (receipt["id"],),
    ).fetchone()
    pg_conn.commit()
    result = _invoke(
        config,
        "reextract",
        "--id",
        str(receipt["id"]),
        "--force",
        "--overwrite",
        "--input",
        "rendition",
    )
    assert result.exit_code == 0, result.output
    after = pg_conn.execute(
        "SELECT count(*) AS n FROM receipt.extractions WHERE receipt_id = %s",
        (receipt["id"],),
    ).fetchone()
    assert before is not None and after is not None
    assert after["n"] == before["n"] + 1
    row = pg_conn.execute(
        "SELECT vendor, amount, paid_amount, currency, receipt_date, description, "
        "order_number, payment_method, payment_last4, payer, "
        "field_confidence FROM receipt.receipts WHERE id = %s",
        (receipt["id"],),
    ).fetchone()
    assert row == {
        "vendor": "Acme Parking (U.S.), LLC, Garage 2",
        "amount": Decimal("20.00"),
        "paid_amount": Decimal("18.00"),
        "currency": "EUR",
        "receipt_date": date(2026, 10, 2),
        "description": "re-extracted",
        "order_number": "A-100",
        "payment_method": "card",
        "payment_last4": "1234",
        "payer": "Jane Doe",
        "field_confidence": {
            "vendor": 0.8,
            "amount": 0.8,
            "paid_amount": 0.8,
            "date": 0.8,
            "payment": 0.8,
        },
    }, result.output
    # The old set is deleted and the new one inserted.
    assert pg_conn.execute(items, (receipt["id"],)).fetchall() == [
        {"line_items_state": "complete", "line_total": Decimal("20.00"), "sku": "DP-1"}
    ]
    pg_conn.commit()

    # 4b. edit, edit --clear-manual and history: the hand-edit columns,
    #     manual_fields, field_confidence, and receipt_events (INSERT, SELECT).
    rid = str(receipt["id"])
    result = _invoke(
        config,
        "edit",
        rid,
        "--paid-amount",
        "17.50",
        "--order-number",
        "A-101",
        "--reason",
        "statement",
    )
    assert result.exit_code == 0, result.output
    result = _invoke(config, "edit", rid, "--clear-manual", "paid_amount")
    assert result.exit_code == 0, result.output
    result = _invoke(config, "history", rid, "--output", "json")
    assert result.exit_code == 0, result.output
    events = json.loads(result.output)
    assert [(e["event_type"], e["payload"]["field"]) for e in events] == [
        ("field_edited", "paid_amount"),
        ("field_edited", "order_number"),
        ("manual_cleared", "paid_amount"),
    ]
    assert {e["actor"] for e in events} == {"operator"}
    row = pg_conn.execute(
        "SELECT paid_amount, order_number, manual_fields FROM receipt.receipts "
        "WHERE id = %s",
        (receipt["id"],),
    ).fetchone()
    assert row == {
        "paid_amount": Decimal("17.50"),
        "order_number": "A-101",
        "manual_fields": ["order_number"],
    }
    pg_conn.commit()

    # 4c. edit --kind and the refund commands: kind and refund_of (UPDATE),
    #     the v_receipt_net view and the rule's and a person's events.
    purchase = pg_conn.execute(
        "INSERT INTO receipt.receipts (source_id, source_type, source_name, "
        "vendor, amount, paid_amount, currency, receipt_date, confidence, "
        "pdf_path, order_number) VALUES (%s, 'imap', %s, "
        "'Acme Parking (U.S.), LLC, Garage 2', 20.00, 20.00, "
        "'EUR', '2026-10-01', 0.9, 'p.pdf', 'A-101') RETURNING id",
        (f"<purchase-{source}@example.com>", source),
    ).fetchone()
    assert purchase is not None
    pg_conn.commit()
    result = _invoke(config, "edit", rid, "--kind", "refund")
    assert result.exit_code == 0, result.output
    assert "linked to purchase" in result.output
    result = _invoke(config, "refund", "unlink", rid, "--reason", "check")
    assert result.exit_code == 0, result.output
    result = _invoke(config, "refund", "link", rid, str(purchase["id"]))
    assert result.exit_code == 0, result.output
    result = _invoke(config, "search", "--kind", "purchase", "--output", "json")
    assert result.exit_code == 0, result.output
    receipts = json.loads(result.output)["receipts"]
    (shown,) = [r for r in receipts if r["id"] == str(purchase["id"])]
    assert shown["net_paid"] == "2.50"
    events = pg_conn.execute(
        "SELECT event_type, actor_kind FROM receipt.receipt_events "
        "WHERE receipt_id = %s AND event_type LIKE 'refund%%' "
        "ORDER BY created_at, id",
        (receipt["id"],),
    ).fetchall()
    assert [(e["event_type"], e["actor_kind"]) for e in events] == [
        ("refund_linked", "rule"),
        ("refund_unlinked", "person"),
        ("refund_linked", "person"),
    ]
    pg_conn.commit()

    # 5. The Drive cursor (CI has no Drive to ingest from).
    for reset in (False, True):
        save_drive_cursor(
            write_conn,
            source_name=f"{source}-drive",
            folder="receipts",
            page_token="token",
            account_id="account",
            reset=reset,
        )
    resets = pg_conn.execute(
        "SELECT resets FROM receipt.sync_state WHERE source_name = %s",
        (f"{source}-drive",),
    ).fetchone()
    assert resets == {"resets": 1}
    pg_conn.commit()

    # 6. store backfill-hashes: stored_files, file_locations (INSERT) and
    #    receipts.rendition_file_id (UPDATE). Ingest recorded its own
    #    renditions; the purchase seeded in 4c has none until its file exists.
    (tmp_path / "store" / "p.pdf").write_bytes(b"%PDF-purchase")
    result = _invoke(config, "store", "backfill-hashes")
    assert result.exit_code == 0, result.output
    assert "Recorded 1 rendition(s)" in result.output
    unrecorded = pg_conn.execute(
        "SELECT count(*) AS n FROM receipt.receipts WHERE rendition_file_id IS NULL"
    ).fetchone()
    assert unrecorded == {"n": 0}
    provenance = pg_conn.execute(
        "SELECT count(*) AS n FROM receipt.provenance WHERE source_id = %s",
        (good_id,),
    ).fetchone()
    assert provenance == {"n": 1}
    pg_conn.commit()


@pytest.mark.parametrize("column", ["pdf_status", "repaired_from_id"])
def test_write_login_can_insert_pdf_validation_columns(
    write_conn: Conn, column: str
) -> None:
    # 000020: ingest records each stored PDF's status and a repair's source.
    row = write_conn.execute(
        "SELECT has_column_privilege('receipt.stored_files', %s, 'INSERT') AS ok",
        (column,),
    ).fetchone()
    write_conn.rollback()
    assert row == {"ok": True}


def _seed_receipt(conn: Conn, vendor: str) -> Any:
    """A receipt and its primary provenance, written as the superuser."""
    from receipt_index.repository import insert_provenance, insert_receipt

    source_id = f"<{uuid.uuid4().hex}@example.com>"
    receipt = insert_receipt(
        conn,
        source_id=source_id,
        source_type="imap",
        source_name="mail",
        vendor=vendor,
        amount=Decimal("12.00"),
        paid_amount=Decimal("12.00"),
        currency="USD",
        receipt_date=date(2026, 10, 14),
        description=None,
        confidence=0.9,
        pdf_path=f"renditions/{source_id}.pdf",
        email_subject="s",
        email_sender="billing@example.com",
        email_date=None,
        commit=False,
    )
    prov = insert_provenance(
        conn,
        receipt_id=receipt.id,
        source_type="imap",
        source_name="mail",
        source_id=source_id,
        received_at=receipt.created_at,
        email_subject="s",
        email_sender="billing@example.com",
        email_date=None,
        file_name=None,
    )
    return receipt.id, prov.id


def test_duplicate_paths_run_as_the_write_login(
    pg_conn: Conn, write_conn: Conn
) -> None:
    # 000021: the scan flags, a pair is dismissed, link merges and unlink
    # restores, all as the write login; search reads provenance and pairs.
    from receipt_index import duplicates
    from receipt_index.repository import search_receipts, with_provenance

    person = duplicates.Actor("operator", "person", "grants test")
    kept, _ = _seed_receipt(pg_conn, "Acme Parking (U.S.), LLC")
    _seed_receipt(pg_conn, "Acme Parking (U.S.), LLC")
    other, other_prov = _seed_receipt(pg_conn, "Another Vendor")
    pg_conn.commit()

    result = duplicates.scan(write_conn)
    write_conn.commit()
    assert result.flagged == {"metadata": 1}
    (pair,) = duplicates.list_candidates(write_conn)
    duplicates.decide_candidate(write_conn, pair.id, "dismissed", actor=person)
    duplicates.link(write_conn, other_prov, kept, actor=person)
    write_conn.commit()
    assert duplicates.unlink_home(write_conn, other_prov, actor=person) == (
        duplicates.UnlinkResult(other, restored=True)
    )
    write_conn.commit()
    (found,) = with_provenance(
        write_conn, [r for r in search_receipts(write_conn) if r.id == kept]
    )
    write_conn.rollback()
    assert [p.is_primary for p in found.provenance] == [True]


_BACKFILL_UPDATES = [
    "source_sha256",
    "original_file_id",
    "receipt_document_file_id",
    "document_certainty",
    "original_status",
    "original_unavailable_reason",
]


@pytest.mark.parametrize("column", _BACKFILL_UPDATES)
def test_write_login_can_update_backfill_original_columns(
    write_conn: Conn, column: str
) -> None:
    # 000022: backfill --originals-only fills in or marks a pending original.
    row = write_conn.execute(
        "SELECT has_column_privilege('receipt.provenance', %s, 'UPDATE') AS ok",
        (column,),
    ).fetchone()
    write_conn.rollback()
    assert row == {"ok": True}


@pytest.mark.parametrize(
    # receipt_id, is_primary, home_receipt_id and match_method are 000021's.
    "column",
    ["source_id", "source_name", "source_type", "received_at"],
)
def test_write_login_cannot_update_other_provenance_columns(
    write_conn: Conn, column: str
) -> None:
    row = write_conn.execute(
        "SELECT has_column_privilege('receipt.provenance', %s, 'UPDATE') AS ok",
        (column,),
    ).fetchone()
    write_conn.rollback()
    assert row == {"ok": False}


# Write grants on the evidence-store tables (000017, 000019, 000020) reach only the
# columns the code writes: (table, column or None for the whole table).
_UNWRITTEN = [
    ("stored_files", "content_kind"),
    ("file_locations", "owner"),
    ("file_locations", "last_verified_at"),
    ("file_locations", "read_only_set"),
    ("provenance", "original_unavailable_reason"),
    ("receipts", "rendition_file_id"),
    # 000021: a pair is inserted open and decided by UPDATE; history rows
    # take their id and time from their defaults.
    ("duplicate_candidates", "status"),
    ("duplicate_candidates", "decided_by"),
    ("provenance_link_history", "created_at"),
    # 000025: an item's id and time come from their defaults.
    ("line_items", "id"),
    ("line_items", "created_at"),
]


@pytest.mark.parametrize(("table", "column"), _UNWRITTEN)
def test_write_login_cannot_insert_columns_nothing_writes(
    write_conn: Conn, table: str, column: str | None
) -> None:
    name = f"receipt.{table}"
    if column is None:
        row = write_conn.execute(
            "SELECT has_any_column_privilege(%s, 'INSERT') AS ok", (name,)
        ).fetchone()
    else:
        row = write_conn.execute(
            "SELECT has_column_privilege(%s, %s, 'INSERT') AS ok", (name, column)
        ).fetchone()
    write_conn.rollback()
    assert row == {"ok": False}


@pytest.mark.parametrize(
    "statement",
    [
        # The append-only guard: only the owner can switch it off.
        "ALTER TABLE receipt.extractions DISABLE TRIGGER trg_extractions_append_only",
        "ALTER TABLE receipt.receipt_events "
        "DISABLE TRIGGER trg_receipt_events_append_only",
        # receipt_events: INSERT and SELECT only.
        "UPDATE receipt.receipt_events SET actor = 'someone else'",
        "DELETE FROM receipt.receipt_events",
        "TRUNCATE receipt.receipt_events",
        "DELETE FROM receipt.ingest_log",
        "TRUNCATE receipt.ingest_log",
        # ingest_log is append-only; 000014 takes back 000007's UPDATE grant.
        "UPDATE receipt.ingest_log SET llm_model = 'changed'",
        "CREATE TABLE receipt.not_allowed (id INTEGER)",
        # The evidence-store tables: no DELETE grants, and UPDATE on
        # provenance only for linking (000021) and its original (000022).
        "UPDATE receipt.provenance SET source_name = 'changed'",
        "DELETE FROM receipt.stored_files",
        "UPDATE receipt.file_locations SET locator = 'changed'",
        # 000021: link history is insert-only; a pair's reason never changes.
        "UPDATE receipt.provenance_link_history SET actor = 'someone else'",
        "DELETE FROM receipt.provenance_link_history",
        "UPDATE receipt.duplicate_candidates SET reason = 'changed'",
        "DELETE FROM receipt.duplicate_candidates",
        "UPDATE receipt.provenance SET source_id = 'changed'",
        # 000025: a set of items is deleted and inserted, never edited.
        "UPDATE receipt.line_items SET description = 'changed'",
        "TRUNCATE receipt.line_items",
    ],
)
def test_write_login_cannot_change_history_or_schema(
    write_conn: Conn, statement: str
) -> None:
    with pytest.raises(errors.InsufficientPrivilege):
        write_conn.execute(statement)  # type: ignore[arg-type]
    write_conn.rollback()


# ---------------------------------------------------------------------------
# The read login: backups, forensics, the MCP server
# ---------------------------------------------------------------------------


def test_read_login_can_read_every_table_pg_dump_reads(read_conn: Conn) -> None:
    """pg_dump takes ACCESS SHARE on every table, which needs SELECT."""
    tables = read_conn.execute(
        """\
        SELECT format('%I.%I', n.nspname, c.relname) AS name
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname IN ('public', 'receipt') AND c.relkind IN ('r', 'p')
         ORDER BY 1
        """
    ).fetchall()
    names = [t["name"] for t in tables]
    assert "public.schema_migrations_public" in names
    assert "receipt.receipts" in names
    for table in (
        "stored_files",
        "file_locations",
        "provenance",
        "provenance_files",
        "line_items",
    ):
        assert f"receipt.{table}" in names
    for name in names:
        read_conn.execute(
            sql.SQL("LOCK TABLE {} IN ACCESS SHARE MODE").format(sql.SQL(name))
        )
        read_conn.execute(sql.SQL("SELECT * FROM {} LIMIT 1").format(sql.SQL(name)))
    read_conn.rollback()


def test_read_login_passes_the_mcp_check_and_cannot_write(read_conn: Conn) -> None:
    startup_check(_dsn(_READ_LOGIN))
    with pytest.raises(errors.InsufficientPrivilege):
        read_conn.execute(
            "INSERT INTO receipt.ingest_log (source_id, source_type, status) "
            "VALUES ('x', 'imap', 'started')"
        )
    read_conn.rollback()
    with pytest.raises(errors.InsufficientPrivilege):
        read_conn.execute("DELETE FROM receipt.line_items")
    read_conn.rollback()


def test_write_login_fails_the_mcp_check(write_conn: Conn) -> None:
    from receipt_index.mcp_server import RoleCheckError

    with pytest.raises(RoleCheckError, match="can write"):
        startup_check(_dsn(_WRITE_LOGIN))


def test_forensic_commands_run_as_the_read_login(
    logins: None, pg_conn: Conn, tmp_path: Path
) -> None:
    source = f"logins-read-{uuid.uuid4().hex[:6]}"
    config = _config(
        tmp_path, login=_READ_LOGIN, user="nobody@localhost", source=source
    )
    pg_conn.execute(
        "INSERT INTO receipt.receipts (source_id, source_type, source_name, "
        "vendor, amount, receipt_date, confidence, pdf_path) VALUES "
        "('<read@example.com>', 'imap', %s, 'Acme Parking (U.S.), LLC', 1.00, "
        "'2026-10-01', 0.9, 'x.pdf') RETURNING id",
        (source,),
    )
    receipt_id = pg_conn.execute(
        "SELECT id FROM receipt.receipts WHERE source_id = '<read@example.com>'"
    ).fetchone()
    pg_conn.commit()
    assert receipt_id is not None
    for args in (
        ("search", "--vendor", "Acme", "--output", "json"),
        (
            "search",
            "--order-number",
            "A-100",
            "--last4",
            "1234",
            "--payer",
            "jane",
            "--output",
            "json",
        ),
        ("search", "--kind", "refund", "--kind", "statement", "--output", "json"),
        ("refund", "list", "--output", "json"),
        ("failures", "--output", "json"),
        ("show", str(receipt_id["id"])),
        ("history", str(receipt_id["id"])),
    ):
        result = _invoke(config, *args)
        assert result.exit_code == 0, (args, result.output)


def test_write_login_runs_backfill_originals_only(
    greenmail_available: bool, pg_conn: Conn, write_conn: Conn, tmp_path: Path
) -> None:
    """000022: the write login fills in one pending original and marks another."""
    from contextlib import ExitStack

    from receipt_index.adapters.imap import ImapAdapter
    from receipt_index.backfill import run_originals_only
    from receipt_index.fetching import SourcePool
    from receipt_index.store import LocalEvidenceStore

    from .test_backfill import _back_catalogue, _config
    from .test_e2e_pipeline import _unique_user

    user, source = _unique_user("bf-login"), "mail-bf-login"
    found, gone = f"<{uuid.uuid4().hex}@example.com>", f"<{uuid.uuid4().hex}@x>"
    seed_email(to_addr=user, subject="Parking", text_body="Total 12", message_id=found)
    _r, found_id = _back_catalogue(pg_conn, found, source)
    _r, gone_id = _back_catalogue(pg_conn, gone, source)

    config = _config(user, source)
    with ExitStack() as stack:
        pool = SourcePool([config], ImapAdapter, stack)  # type: ignore[arg-type]
        result = run_originals_only(
            write_conn, pool, store=LocalEvidenceStore(tmp_path), source_name=source
        )

    assert (result.stored, result.unavailable, result.failed) == (1, 1, 0)
    rows = pg_conn.execute(
        "SELECT id, original_status FROM receipt.provenance WHERE id IN (%s, %s)",
        (found_id, gone_id),
    ).fetchall()
    pg_conn.rollback()
    assert {r["id"]: r["original_status"] for r in rows} == {
        found_id: "stored",
        gone_id: "unavailable",
    }
