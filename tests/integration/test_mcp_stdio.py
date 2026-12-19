"""Integration tests for the read-only MCP server over stdio.

Requires the devtest Postgres (see tests/integration/conftest.py). Each test
starts ``receipt-index mcp`` as a subprocess and talks to it over stdio with
the MCP SDK's client, as an MCP client would.

The roles below are created here, as the ``main`` superuser, because the CI
database has no application roles and the conftest bootstrap recreates the
tables without their grants.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import textwrap
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

import anyio
import psycopg
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp_types import Implementation

from receipt_index.db import get_connection
from receipt_index.mcp_server import (
    AccessLog,
    RoleCheckError,
    build_server,
    check_read_only_role,
    startup_check,
)
from receipt_index.models import ItemSet, LineItem
from receipt_index.repository import (
    insert_ingest_log,
    insert_receipt,
    replace_line_items,
)

from .ports import dsn

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer
    from mcp_types import CallToolResult

pytestmark = pytest.mark.integration

_PASSWORD = "localpass"  # pragma: allowlist secret


def _dsn(role: str) -> str:
    return dsn(role, _PASSWORD)


_READ_ROLE = "receipt_index_dev_read"
_WRITE_ROLE = "receipt_index_dev_write"
_COLUMN_WRITER = "receipt_index_mcp_test_column_writer"
_TRUNCATER = "receipt_index_mcp_test_truncater"
_SCHEMA_CREATOR = "receipt_index_mcp_test_schema_creator"
_NO_USAGE = "receipt_index_mcp_test_no_usage"
_NOINHERIT_MEMBER = "receipt_index_mcp_test_noinherit_member"
_INHERIT_FALSE_MEMBER = "receipt_index_mcp_test_inherit_false_member"
# Read roles that can also write one of the newer tables.
_HISTORY_WRITER = "receipt_index_mcp_test_history_writer"
_CURSOR_WRITER = "receipt_index_mcp_test_cursor_writer"

_CLI = str(Path(sys.executable).parent / "receipt-index")
# What migrations 000002, 000024 and 000025 let the read role SELECT: the tables the
# startup check requires.
_READ_TABLES = (
    "receipt.receipts, receipt.line_items, receipt.ingest_log, receipt.statements, "
    "receipt.statement_revisions, receipt.statement_accounts, "
    "receipt.statement_lines"
)


def _ensure_login_role(conn: psycopg.Connection[dict[str, Any]], role: str) -> None:
    exists = conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
    ).fetchone()
    # A role that already exists may be a NOLOGIN one, which the migration
    # tests' scratch databases create when they run first: make it a login.
    verb = "CREATE" if exists is None else "ALTER"
    conn.execute(
        psycopg.sql.SQL(verb + " ROLE {} LOGIN PASSWORD {}").format(
            psycopg.sql.Identifier(role), psycopg.sql.Literal(_PASSWORD)
        )
    )
    conn.execute(
        psycopg.sql.SQL("GRANT CONNECT ON DATABASE receipt_index_dev TO {}").format(
            psycopg.sql.Identifier(role)
        )
    )


@pytest.fixture()
def roles(pg_conn: psycopg.Connection[dict[str, Any]]) -> None:
    """Login roles with the grants migrations 000002/000004/000024/000025 give,
    plus one that holds only a column-level INSERT."""
    for role in (
        _READ_ROLE,
        _WRITE_ROLE,
        _COLUMN_WRITER,
        _TRUNCATER,
        _SCHEMA_CREATOR,
        _NO_USAGE,
    ):
        _ensure_login_role(pg_conn, role)
    pg_conn.execute(
        f"GRANT USAGE ON SCHEMA receipt TO {_READ_ROLE}, {_WRITE_ROLE}, "
        f"{_COLUMN_WRITER}"
    )
    pg_conn.execute(f"GRANT SELECT ON {_READ_TABLES} TO {_READ_ROLE}")
    pg_conn.execute(
        f"GRANT SELECT, DELETE ON receipt.receipts TO {_WRITE_ROLE}; "
        f"GRANT SELECT ON receipt.ingest_log TO {_WRITE_ROLE}; "
        f"GRANT INSERT (source_id, vendor) ON receipt.receipts TO {_WRITE_ROLE}; "
        f"GRANT UPDATE (vendor) ON receipt.receipts TO {_WRITE_ROLE}"
    )
    pg_conn.execute(
        "GRANT SELECT ON receipt.receipts, receipt.ingest_log "
        f"TO {_COLUMN_WRITER}; "
        f"GRANT INSERT (vendor) ON receipt.receipts TO {_COLUMN_WRITER}"
    )
    pg_conn.execute(
        f"GRANT USAGE ON SCHEMA receipt TO {_TRUNCATER}, {_SCHEMA_CREATOR}; "
        "GRANT SELECT ON receipt.receipts, receipt.ingest_log "
        f"TO {_TRUNCATER}, {_SCHEMA_CREATOR}; "
        f"GRANT TRUNCATE ON receipt.ingest_log TO {_TRUNCATER}; "
        f"GRANT CREATE ON SCHEMA receipt TO {_SCHEMA_CREATOR}"
    )
    # _NO_USAGE gets CONNECT only, like a login role created without
    # membership in receipt_index_dev_read.
    pg_conn.execute(f"REVOKE ALL ON SCHEMA receipt FROM {_NO_USAGE}")
    # Read roles that are also members of the writer without inheriting its
    # privileges, so has_*_privilege on the login role alone sees no write.
    for role in (_NOINHERIT_MEMBER, _INHERIT_FALSE_MEMBER):
        _ensure_login_role(pg_conn, role)
        pg_conn.execute(
            f"GRANT USAGE ON SCHEMA receipt TO {role}; "
            f"GRANT SELECT ON receipt.receipts, receipt.ingest_log TO {role}"
        )
    for role in (_HISTORY_WRITER, _CURSOR_WRITER):
        _ensure_login_role(pg_conn, role)
        pg_conn.execute(
            f"GRANT USAGE ON SCHEMA receipt TO {role}; "
            f"GRANT SELECT ON receipt.receipts, receipt.ingest_log TO {role}"
        )
    pg_conn.execute(
        f"GRANT INSERT (output) ON receipt.extractions TO {_HISTORY_WRITER}"
    )
    pg_conn.execute(f"GRANT UPDATE ON receipt.sync_state TO {_CURSOR_WRITER}")
    pg_conn.execute(f"ALTER ROLE {_NOINHERIT_MEMBER} NOINHERIT")
    pg_conn.execute(f"GRANT {_WRITE_ROLE} TO {_NOINHERIT_MEMBER}")
    pg_conn.execute(f"ALTER ROLE {_INHERIT_FALSE_MEMBER} INHERIT")
    pg_conn.execute(
        f"GRANT {_WRITE_ROLE} TO {_INHERIT_FALSE_MEMBER} WITH INHERIT FALSE"
    )
    pg_conn.commit()


@pytest.fixture()
def store(tmp_path: Path) -> Path:
    return tmp_path / "store"


@pytest.fixture()
def seeded(pg_conn: psycopg.Connection[dict[str, Any]], store: Path) -> list[str]:
    """Insert three receipts with PDFs; return their IDs, newest first."""
    ids = []
    for day, vendor, amount in [
        (date(2025, 6, 20), "Acme Parking (U.S.), LLC", Decimal("12.50")),
        (date(2025, 6, 15), "Acme Parking (U.S.), LLC", Decimal("42.99")),
        (date(2025, 6, 10), "Acme Parking (U.S.), LLC", Decimal("7.00")),
    ]:
        rel = f"2025/06/{day.isoformat()}__acme__{amount}.pdf"
        (store / rel).parent.mkdir(parents=True, exist_ok=True)
        (store / rel).write_bytes(b"%PDF-1.4 " + str(amount).encode())
        receipt = insert_receipt(
            pg_conn,
            source_id=f"<{day.isoformat()}@example.com>",
            source_type="imap",
            source_name="test-email",
            vendor=vendor,
            amount=amount,
            currency="USD",
            receipt_date=day,
            description=None,
            confidence=0.9,
            pdf_path=rel,
            email_subject="Receipt",
            email_sender="billing@example.com",
            email_date=None,
        )
        ids.append(str(receipt.id))
    return ids


@pytest.fixture()
def config_file(tmp_path: Path, store: Path) -> Path:
    path = tmp_path / "receipt-index.yaml"
    path.write_text(
        textwrap.dedent(f"""\
            sources:
              - name: test-email
                type: imap
                host: mail.example.com
                username: user@example.com
                password: unused
            database:
              url: {_dsn("main")}
            store:
              path: {store}
            llm:
              api_key: unused
            logging:
              level: INFO
            """)
    )
    return path


def _env(database_url: str) -> dict[str, str]:
    env = dict(os.environ)
    env["RECEIPT_INDEX_MCP_DATABASE_URL"] = database_url
    env.pop("RECEIPT_INDEX_CONFIG", None)
    return env


def _params(config_file: Path, log: Path, database_url: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=_CLI,
        args=["--config", str(config_file), "mcp", "--access-log", str(log)],
        env=_env(database_url),
        cwd=str(config_file.parent),
    )


@pytest.mark.usefixtures("roles")
def test_lists_tools_and_searches_over_stdio(
    config_file: Path, tmp_path: Path, seeded: list[str]
) -> None:
    log = tmp_path / "mcp-access.jsonl"

    async def session() -> tuple[set[str], CallToolResult, CallToolResult]:
        async with Client(
            _params(config_file, log, _dsn(_READ_ROLE)),
            client_info=Implementation(name="integration-client", version="1.0"),
        ) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            page1 = await client.call_tool(
                "search_receipts", {"vendor": "acme", "limit": 2}
            )
            page2 = await client.call_tool(
                "search_receipts", {"vendor": "acme", "limit": 2, "offset": 2}
            )
            return tools, page1, page2

    tools, page1, page2 = anyio.run(session)

    assert tools == {
        "search_receipts",
        "get_receipt",
        "get_receipt_file",
        "list_failures",
        "list_statement_changes",
        "get_statement",
        "get_statement_lines",
    }
    first = page1.structured_content
    second = page2.structured_content
    assert first is not None
    assert second is not None
    assert page1.is_error is False
    assert first["total"] == 3
    assert first["next_offset"] == 2
    assert [r["id"] for r in first["receipts"]] == seeded[:2]
    assert [r["amount"] for r in first["receipts"]] == ["12.50", "42.99"]
    assert all(r["file"]["exists"] for r in first["receipts"])
    assert second["next_offset"] is None
    assert [r["id"] for r in second["receipts"]] == seeded[2:]


@pytest.mark.usefixtures("roles")
def test_file_fetch_returns_content_and_is_logged(
    config_file: Path, tmp_path: Path, seeded: list[str]
) -> None:
    log = tmp_path / "mcp-access.jsonl"

    async def session() -> CallToolResult:
        async with Client(
            _params(config_file, log, _dsn(_READ_ROLE)),
            client_info=Implementation(name="integration-client", version="1.0"),
        ) as client:
            return await client.call_tool(
                "get_receipt_file",
                {"receipt_id": seeded[1], "include_content": True},
            )

    result = anyio.run(session)

    assert result.is_error is False
    (resource,) = [c for c in result.content if c.type == "resource"]
    assert base64.b64decode(resource.resource.blob) == b"%PDF-1.4 42.99"
    (entry,) = [json.loads(line) for line in log.read_text().splitlines()]
    assert entry["receipt_id"] == seeded[1]
    assert entry["outcome"] == "ok"
    assert entry["content_included"] is True
    assert entry["client"] == {"name": "integration-client", "version": "1.0"}


@pytest.mark.usefixtures("roles")
@pytest.mark.parametrize(
    ("role", "privilege"),
    [
        (_WRITE_ROLE, "receipt.receipts: DELETE"),
        (_COLUMN_WRITER, "receipt.receipts: INSERT"),
        ("main", "receipt.receipts: INSERT"),
    ],
)
def test_refuses_to_start_on_writable_role(
    config_file: Path, tmp_path: Path, role: str, privilege: str
) -> None:
    proc = subprocess.run(
        [
            _CLI,
            "--config",
            str(config_file),
            "mcp",
            "--access-log",
            str(tmp_path / "log.jsonl"),
        ],
        env=_env(_dsn(role)),
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 1
    assert "the database role can write" in proc.stderr
    assert privilege in proc.stderr
    assert proc.stdout == ""


@pytest.mark.usefixtures("roles")
def test_read_only_connection_rejects_writes() -> None:
    # Even the superuser can't write over a read-only connection.
    with (
        get_connection(_dsn("main"), read_only=True) as conn,
        pytest.raises(psycopg.errors.ReadOnlySqlTransaction),
    ):
        conn.execute("DELETE FROM receipt.receipts")


# ---------------------------------------------------------------------------
# In-process: the same tools against the real database, as the read role
# ---------------------------------------------------------------------------


def _in_process(store: Path, log: Path) -> MCPServer:
    return build_server(
        database_url=_dsn(_READ_ROLE),
        store_root=store,
        access_log=AccessLog(log),
    )


@pytest.mark.usefixtures("roles")
def test_tools_against_database_in_process(
    pg_conn: psycopg.Connection[dict[str, Any]],
    store: Path,
    tmp_path: Path,
    seeded: list[str],
) -> None:
    for n in range(3):
        insert_ingest_log(
            pg_conn,
            source_id=f"<fail-{n}@example.com>",
            source_type="imap",
            status="failed",
            error_message="extraction failed",
        )
    insert_ingest_log(
        pg_conn, source_id="<skip@example.com>", source_type="imap", status="skipped"
    )
    log = tmp_path / "mcp-access.jsonl"
    with pg_conn_as(_READ_ROLE) as reader:
        check_read_only_role(reader)

    async def session() -> dict[str, CallToolResult]:
        async with Client(_in_process(store, log)) as client:
            return {
                "exact": await client.call_tool("search_receipts", {"amount": "42.99"}),
                "range": await client.call_tool(
                    "search_receipts",
                    {
                        "amount_min": "7.00",
                        "amount_max": "12.50",
                        "date_from": "2025-06-10",
                        "date_to": "2025-06-15",
                        "source": "test-email",
                    },
                ),
                "none": await client.call_tool(
                    "search_receipts", {"vendor": "no-such-vendor"}
                ),
                "one": await client.call_tool("get_receipt", {"receipt_id": seeded[0]}),
                "file": await client.call_tool(
                    "get_receipt_file", {"receipt_id": seeded[2]}
                ),
                "failures": await client.call_tool(
                    "list_failures", {"limit": 2, "offset": 1}
                ),
            }

    r = anyio.run(session)

    exact = r["exact"].structured_content
    assert exact is not None
    assert [x["id"] for x in exact["receipts"]] == [seeded[1]]
    assert exact["total"] == 1

    in_range = r["range"].structured_content
    assert in_range is not None
    # 2025-06-15 is 42.99 (over the max), 2025-06-10 is 7.00 (in range).
    assert [x["id"] for x in in_range["receipts"]] == [seeded[2]]

    none = r["none"].structured_content
    assert none == {
        "contract_version": 1,
        "receipts": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
        "next_offset": None,
    }

    one = r["one"].structured_content
    assert one is not None
    assert one["amount"] == "12.50"
    assert one["file"]["exists"] is True

    file_result = r["file"].structured_content
    assert file_result is not None
    assert file_result["content_omitted_reason"] == "not_requested"
    assert file_result["size_bytes"] == len(b"%PDF-1.4 7.00")

    failures = r["failures"].structured_content
    assert failures is not None
    assert failures["total"] == 3
    assert len(failures["failures"]) == 2
    assert failures["next_offset"] is None
    assert all(f["status"] == "failed" for f in failures["failures"])

    (entry,) = [json.loads(line) for line in log.read_text().splitlines()]
    assert entry["receipt_id"] == seeded[2]
    assert entry["outcome"] == "ok"


def pg_conn_as(role: str) -> psycopg.Connection[dict[str, Any]]:
    return psycopg.connect(_dsn(role), row_factory=psycopg.rows.dict_row)


@pytest.mark.usefixtures("roles")
def test_startup_check_passes_read_role() -> None:
    startup_check(_dsn(_READ_ROLE))


@pytest.mark.usefixtures("roles")
@pytest.mark.parametrize(
    ("role", "match"),
    [
        (_COLUMN_WRITER, r"receipt\.receipts: INSERT"),
        (_TRUNCATER, r"receipt\.ingest_log: TRUNCATE"),
        (_SCHEMA_CREATOR, r"schema receipt: CREATE"),
        (_WRITE_ROLE, r"receipt\.receipts: UPDATE"),
        (_NO_USAGE, r"lacks SELECT"),
        (_NOINHERIT_MEMBER, r"receipt\.receipts: DELETE"),
        (_INHERIT_FALSE_MEMBER, r"receipt\.receipts: DELETE"),
        (_HISTORY_WRITER, r"receipt\.extractions: INSERT"),
        (_CURSOR_WRITER, r"receipt\.sync_state: UPDATE"),
    ],
)
def test_startup_check_refuses_in_process(role: str, match: str) -> None:
    with pytest.raises(RoleCheckError, match=match):
        startup_check(_dsn(role))


@pytest.mark.usefixtures("roles")
def test_an_original_no_statement_points_at_shows_in_no_tool(
    pg_conn: psycopg.Connection[dict[str, Any]],
    store: Path,
    tmp_path: Path,
) -> None:
    """A statement item that failed after its original was put (plan U6).

    The original is recorded when it is put, so it can stay with no
    statement and no receipt pointing at it. No read tool lists it: the
    tools reach a file only through a receipt.
    """
    import hashlib

    from receipt_index.repository import record_original

    data = b"%PDF-1.4 synthetic statement"
    locator = "originals/2027/02/2027-02-03__statements-drive__abc/statement.pdf"
    digest = hashlib.sha256(data).digest()
    file_id = record_original(
        pg_conn,
        ref=f"local:{locator}",
        sha256=digest,
        byte_size=len(data),
        media_type="application/pdf",
    )
    insert_ingest_log(
        pg_conn,
        source_id="drive-statement-1",
        source_type="gdrive_statement",
        source_name="statements-drive",
        status="failed",
        error_message="the gates refused the statement: GateInputError",
        error_class="content",
        counts_attempt=True,
    )
    pg_conn.commit()
    log = tmp_path / "mcp-access.jsonl"

    async def session() -> dict[str, CallToolResult]:
        async with Client(_in_process(store, log)) as client:
            # The file's own ID, where a receipt ID goes: a tool that read
            # stored_files directly would answer with the file.
            by_file_id = {"receipt_id": str(file_id)}
            return {
                "all": await client.call_tool("search_receipts", {}),
                "failures": await client.call_tool("list_failures", {}),
                "one": await client.call_tool("get_receipt", by_file_id),
                "file": await client.call_tool("get_receipt_file", by_file_id),
            }

    r = anyio.run(session)
    found = r["all"].structured_content
    assert found is not None
    assert found["total"] == 0
    failures = r["failures"].structured_content
    assert failures is not None
    (failure,) = failures["failures"]
    assert failure["source_id"] == "drive-statement-1"
    assert not r["all"].is_error
    assert not r["failures"].is_error
    # Not found, as for any ID that names no receipt: the file isn't an error
    # of its own, and no tool reaches it.
    for name in ("one", "file"):
        assert r[name].is_error
        assert "not found" in json.dumps(r[name].model_dump(mode="json")).lower()
    for result in r.values():
        out = json.dumps(result.model_dump(mode="json"))
        assert "statement.pdf" not in out
        assert locator not in out
        assert digest.hex() not in out


_MONEY = re.compile(r"(0|[1-9][0-9]*)\.[0-9]{2}")


@pytest.mark.usefixtures("roles")
def test_the_receipt_read_contract_over_stdio(
    pg_conn: psycopg.Connection[dict[str, Any]],
    config_file: Path,
    tmp_path: Path,
    seeded: list[str],
) -> None:
    """The contract's version, formats and codes, on the wire from a real row."""
    pg_conn.execute(
        "UPDATE receipt.receipts SET paid_amount = 0, payment_last4 = '1234'"
        " WHERE id = %s",
        (seeded[0],),
    )
    items = (
        LineItem(
            description="Hex bolts",
            quantity=Decimal("2"),
            unit_price=Decimal("0.0125"),
            line_total=Decimal("0.03"),
            sku="HB-M8",
        ),
        LineItem(description="Loyalty discount", line_total=Decimal("-2.5")),
    )
    replace_line_items(pg_conn, UUID(seeded[0]), ItemSet("incomplete", items))
    pg_conn.commit()
    missing = "019572a0-0000-7000-8000-0000000000ff"

    async def session() -> dict[str, CallToolResult]:
        async with Client(
            _params(config_file, tmp_path / "log", _dsn(_READ_ROLE))
        ) as c:
            return {
                "one": await c.call_tool("get_receipt", {"receipt_id": seeded[0]}),
                "unread": await c.call_tool("get_receipt", {"receipt_id": seeded[1]}),
                "page": await c.call_tool("search_receipts", {"limit": 1}),
                "missing": await c.call_tool("get_receipt", {"receipt_id": missing}),
                "bad": await c.call_tool("search_receipts", {"last4": "12"}),
            }

    out = anyio.run(session)

    one = out["one"].structured_content
    assert one is not None
    assert one["contract_version"] == 1
    assert one["paid_amount"] == "0.00"
    assert one["payment_last4"] == "1234"
    assert one["kind"] == "purchase"
    assert one["merged_into_id"] is None
    for field in ("amount", "paid_amount", "effective_amount"):
        assert _MONEY.fullmatch(one[field]), field
    assert one["currency"] == "USD"
    assert one["receipt_date"] == "2025-06-20"
    assert json.loads(out["one"].content[0].text) == one  # type: ignore[union-attr]

    assert one["line_items_state"] == "incomplete"
    assert one["line_items"] == [
        {
            "position": 1,
            "description": "Hex bolts",
            "quantity": "2.000",
            "unit_price": "0.0125",
            "line_total": "0.03",
            "sku": "HB-M8",
        },
        {
            "position": 2,
            "description": "Loyalty discount",
            "quantity": None,
            "unit_price": None,
            "line_total": "-2.50",
            "sku": None,
        },
    ]
    unread = out["unread"].structured_content
    assert unread is not None
    assert (unread["line_items_state"], unread["line_items"]) == (None, [])

    page = out["page"].structured_content
    assert page is not None
    assert page["contract_version"] == 1
    states = {r["id"]: r["line_items_state"] for r in page["receipts"]}
    assert states == {seeded[0]: "incomplete"}
    assert page["next_offset"] == 1

    assert out["missing"].is_error is True
    assert out["missing"].content[0].text == (  # type: ignore[union-attr]
        f"not_found: Receipt not found: {missing}"
    )
    assert out["bad"].is_error is True
    assert out["bad"].content[0].text == (  # type: ignore[union-attr]
        "invalid_argument: last4 must be exactly four digits"
    )
