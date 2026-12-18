"""The ``statements`` commands' argument checks, refusals and text, no database.

The commands against a real database are in
``tests/integration/test_cli_statements.py``.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, call, patch
from uuid import UUID

import pytest
from click.testing import CliRunner

from receipt_index.cli import cli
from receipt_index.statement_repository import (
    RepublishStoppedError,
    republish_each,
)
from receipt_index.statements import RerunOutcome
from tests.unit.test_cli import _MINIMAL_CONFIG_YAML, _make_config

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_ID = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
# Input that isn't a UUID and must never be echoed back.
_NOT_A_UUID = "not-a-uuid-planted-text"


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "receipt-index.yaml"
    path.write_text(_MINIMAL_CONFIG_YAML)
    return path


@pytest.fixture
def unwritable_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the access log under a regular file, so it can't be written."""
    blocker = tmp_path / "blocker"
    blocker.write_text("")
    path = blocker / "access.jsonl"
    monkeypatch.setenv("RECEIPT_INDEX_MCP_ACCESS_LOG", str(path))
    return path


@pytest.fixture
def snapshot() -> Iterator[MagicMock]:
    """Patch the config and the read snapshot; yield the snapshot's connection."""
    conn = MagicMock(name="conn")

    @contextmanager
    def fake_snapshot(_url: str) -> Iterator[MagicMock]:
        yield conn

    with (
        patch("receipt_index.cli.load_config", return_value=_make_config()),
        patch("receipt_index.cli._statement_snapshot", fake_snapshot),
    ):
        yield conn


def _invoke(config_file: Path, *args: str) -> Any:
    return CliRunner().invoke(cli, ["--config", str(config_file), "statements", *args])


_REVISION: dict[str, Any] = {
    "revision_id": UUID(int=1),
    "statement_id": UUID(_ID),
    "revision": 3,
    "is_current": True,
    "current_revision": 3,
    "created_at": datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
    "status": "held",
    "hold_reason": "account_held",
    "document_type": "bank_statement",
    "rejected_bound": None,
    "masked_runs": 2,
    "input_tokens": 12000,
    "output_tokens": 3400,
    "source_sha256": bytes(32),
}
_ACCOUNT_ROW: dict[str, Any] = {
    "ordinal": 1,
    "account_type": "checking",
    "last4": "0000",
    "status": "held",
    "failure_class": "balance_mismatch",
    "held_by_statement": False,
    "line_count": 5,
}


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------


def test_republish_refuses_ids_with_all(config_file: Path, snapshot: MagicMock) -> None:
    result = _invoke(config_file, "republish", _ID, "--all")
    assert result.exit_code == 2
    assert "Give statement IDs or --all, not both." in result.output


def test_republish_refuses_neither_ids_nor_all(
    config_file: Path, snapshot: MagicMock
) -> None:
    result = _invoke(config_file, "republish")
    assert result.exit_code == 2
    assert "Give statement IDs or --all, not both." in result.output


def test_republish_names_a_bad_id_by_position_only(
    config_file: Path, snapshot: MagicMock
) -> None:
    with patch("receipt_index.statement_repository.feed_positions") as positions:
        result = _invoke(config_file, "republish", _ID, _NOT_A_UUID, "--yes")
    assert result.exit_code == 1
    assert "statement ID 2 is not a UUID; nothing was republished." in result.stderr
    assert _NOT_A_UUID not in result.output
    positions.assert_not_called()


def test_republish_writes_nothing_when_an_id_is_unknown(
    config_file: Path, snapshot: MagicMock
) -> None:
    known = {"statement_id": UUID(_ID), "revision": 1, "change_seq": 7}
    other = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c"
    with (
        patch(
            "receipt_index.statement_repository.feed_positions", return_value=[known]
        ),
        patch("receipt_index.statement_repository.republish_each") as each,
        patch("receipt_index.db.get_connection") as write_conn,
    ):
        result = _invoke(config_file, "republish", _ID, other, "--yes")
    assert result.exit_code == 1
    assert f"no statement {other}; nothing was republished." in result.stderr
    each.assert_not_called()
    write_conn.assert_not_called()


@pytest.mark.parametrize("command", ["show", "file", "rerun"])
def test_a_statement_id_that_is_not_a_uuid_is_not_echoed(
    config_file: Path, snapshot: MagicMock, command: str
) -> None:
    result = _invoke(config_file, command, _NOT_A_UUID)
    assert result.exit_code == 1
    assert "the statement ID is not a UUID" in result.stderr
    assert _NOT_A_UUID not in result.output


@pytest.mark.parametrize("revision", [str(2**63), str(-(2**63) - 1)])
def test_show_refuses_a_revision_past_bigint(
    config_file: Path, snapshot: MagicMock, revision: str
) -> None:
    with patch("receipt_index.statement_repository.get_revision") as get:
        result = _invoke(config_file, "show", _ID, "--revision", revision)
    assert result.exit_code == 1
    assert "--revision is out of range" in result.stderr
    get.assert_not_called()


def test_list_refuses_an_unknown_status(config_file: Path, snapshot: MagicMock) -> None:
    result = _invoke(config_file, "list", "--status", "pending")
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# Refusals when the access log can't be written
# ---------------------------------------------------------------------------


def test_show_withholds_even_when_the_access_log_cannot_be_written(
    config_file: Path, snapshot: MagicMock, unwritable_log: Path
) -> None:
    with (
        patch(
            "receipt_index.statement_repository.get_revision", return_value=_REVISION
        ),
        patch("receipt_index.statement_repository.get_accounts", return_value=[{}]),
        patch("receipt_index.statement_contract.account_out", return_value={}),
        patch(
            "receipt_index.statement_contract.statement_read_failures",
            return_value=["institution"],
        ),
        patch("receipt_index.statement_contract.statement_out") as shaped,
    ):
        result = _invoke(config_file, "show", _ID)
    assert result.exit_code == 1
    assert result.stdout == ""
    shaped.assert_not_called()
    assert (
        f"withheld: statement {_ID} revision 3: a stored field failed the read "
        "check (institution)."
    ) in result.stderr
    assert "Warning: access log" in result.stderr
    assert not unwritable_log.exists()


def test_file_prints_no_path_when_the_access_log_cannot_be_written(
    config_file: Path, snapshot: MagicMock, unwritable_log: Path, tmp_path: Path
) -> None:
    location = {"source_sha256": bytes(32), "ref": "originals/ab/cd.pdf"}
    store = MagicMock()
    store.local_path.return_value = tmp_path / "store" / "originals" / "ab" / "cd.pdf"
    with (
        patch(
            "receipt_index.statement_repository.original_location",
            return_value=location,
        ),
        patch("receipt_index.store.open_store", return_value=store),
    ):
        result = _invoke(config_file, "file", _ID)
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "; no path printed." in result.stderr
    assert "cd.pdf" not in result.output


def test_file_refuses_a_statement_with_no_stored_original(
    config_file: Path, snapshot: MagicMock
) -> None:
    location = {"source_sha256": bytes(32), "ref": None}
    with patch(
        "receipt_index.statement_repository.original_location", return_value=location
    ):
        result = _invoke(config_file, "file", _ID)
    assert result.exit_code == 1
    assert f"statement {_ID} has no stored original." in result.stderr


# ---------------------------------------------------------------------------
# The rerun preview
# ---------------------------------------------------------------------------


def test_the_rerun_preview_calls_no_model_and_says_what_becomes_current(
    config_file: Path, snapshot: MagicMock
) -> None:
    with (
        patch(
            "receipt_index.statement_repository.get_revision", return_value=_REVISION
        ),
        patch(
            "receipt_index.statement_repository.get_accounts",
            return_value=[_ACCOUNT_ROW],
        ),
        patch("receipt_index.cli._rerun_agents") as agents,
        patch("receipt_index.statements.rerun_statement") as rerun,
        patch("receipt_index.db.get_connection") as write_conn,
    ):
        result = _invoke(config_file, "rerun", _ID)
    assert result.exit_code == 0, result.output
    agents.assert_not_called()
    rerun.assert_not_called()
    write_conn.assert_not_called()
    lines = result.stdout.splitlines()
    assert lines[:9] == [
        f"Statement:         {_ID}",
        f"SHA-256:           {'00' * 32}",
        "Current revision:  3 (extracted 2026-11-01T12:00:00.000000Z)",
        "Status:            held (account_held)",
        "Type:              bank_statement",
        "Masked digit runs: 2",
        "Last run's tokens: 12,000 input, 3,400 output",
        "Accounts:          1",
        "  [1] checking 0000: held (balance_mismatch), 5 lines",
    ]
    text = " ".join(lines)
    assert "Dry run: nothing was changed." in text
    assert "becomes current whatever its result" in text
    assert "if it is held or rejected, it is still current" in text
    assert f"`statements show {_ID} --revision 3`" in text


def test_the_rerun_preview_in_json_is_marked_a_dry_run(
    config_file: Path, snapshot: MagicMock
) -> None:
    import json

    with (
        patch(
            "receipt_index.statement_repository.get_revision", return_value=_REVISION
        ),
        patch(
            "receipt_index.statement_repository.get_accounts",
            return_value=[_ACCOUNT_ROW],
        ),
        patch("receipt_index.cli._rerun_agents") as agents,
    ):
        result = _invoke(config_file, "rerun", _ID, "--output", "json")
    assert result.exit_code == 0, result.output
    agents.assert_not_called()
    data = json.loads(result.stdout)
    assert data["dry_run"] is True
    assert data["current"]["revision"] == 3
    assert data["current"]["accounts"] == [_ACCOUNT_ROW]


# ---------------------------------------------------------------------------
# republish_each
# ---------------------------------------------------------------------------


def test_republish_each_commits_after_every_statement() -> None:
    conn = MagicMock(name="conn")
    ids = [UUID(int=1), UUID(int=2)]
    with patch(
        "receipt_index.statement_repository.republish", side_effect=[11, 12]
    ) as republish:
        assert republish_each(conn, ids) == [11, 12]
    assert republish.call_args_list == [call(conn, ids[0]), call(conn, ids[1])]
    # One commit before, to start clean, then one per statement.
    assert conn.commit.call_count == 3


def test_republish_each_keeps_the_ones_before_a_failure() -> None:
    conn = MagicMock(name="conn")
    with (
        patch(
            "receipt_index.statement_repository.republish",
            side_effect=[11, LookupError("no statement")],
        ),
        pytest.raises(RepublishStoppedError) as stopped,
    ):
        republish_each(conn, [UUID(int=1), UUID(int=2)])
    assert conn.commit.call_count == 2
    conn.rollback.assert_called_once_with()
    assert stopped.value.statement_id == UUID(int=2)
    assert stopped.value.republished == [11]


# ---------------------------------------------------------------------------
# Review round 1
# ---------------------------------------------------------------------------


def test_file_logs_with_the_shared_entry_and_echoes_it_at_info(
    config_file: Path,
    snapshot: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    log = tmp_path / "logs" / "access.jsonl"
    monkeypatch.setenv("RECEIPT_INDEX_MCP_ACCESS_LOG", str(log))
    location = {"source_sha256": bytes(32), "ref": "originals/ab/cd.pdf"}
    store = MagicMock()
    path = tmp_path / "store" / "originals" / "ab" / "cd.pdf"
    store.local_path.return_value = path
    with (
        patch(
            "receipt_index.statement_repository.original_location",
            return_value=location,
        ),
        patch("receipt_index.store.open_store", return_value=store),
    ):
        result = _invoke(config_file, "file", _ID)
    assert result.exit_code == 0, result.output
    assert result.stdout == f"{path}  (missing)\n"
    (line,) = log.read_text().splitlines()
    entry = json.loads(line)
    assert set(entry) == {
        "ts",
        "tool",
        "statement_id",
        "source_sha256",
        "outcome",
        "client",
    }
    assert entry["tool"] == "cli statements file"
    assert entry["outcome"] == "path"
    assert entry["source_sha256"] == "00" * 32
    # As documented: the line is also logged at INFO on stderr.
    assert f"access: {line}" in result.stderr


@contextmanager
def _rerun_yes(
    outcome: RerunOutcome | Exception, revisions: dict[int | None, dict[str, Any]]
) -> Iterator[MagicMock]:
    """Patch a --yes rerun: the run's result and the revisions read back."""

    def get_revision(_conn: Any, _uid: UUID, revision: int | None = None) -> Any:
        return revisions[revision]

    rerun = MagicMock(name="rerun_statement")
    if isinstance(outcome, Exception):
        rerun.side_effect = outcome
    else:
        rerun.return_value = outcome
    with (
        patch(
            "receipt_index.statement_repository.get_revision",
            side_effect=get_revision,
        ) as get,
        patch(
            "receipt_index.statement_repository.get_accounts",
            return_value=[_ACCOUNT_ROW],
        ),
        patch("receipt_index.cli._rerun_agents"),
        patch("receipt_index.store.open_store"),
        patch("receipt_index.db.get_connection"),
        patch("receipt_index.statements.rerun_statement", rerun),
    ):
        yield get


def test_the_rerun_report_reads_the_revision_it_wrote(
    config_file: Path, snapshot: MagicMock
) -> None:
    written = {**_REVISION, "revision": 4, "is_current": False, "current_revision": 5}
    newer = {**_REVISION, "revision": 5, "status": "complete", "hold_reason": None}
    revisions = {None: _REVISION, 3: _REVISION, 4: written, 5: newer}
    with _rerun_yes(RerunOutcome(3, 4, 99), revisions) as get:
        result = _invoke(config_file, "rerun", _ID, "--yes")
    assert result.exit_code == 0, result.output
    assert [c.args[2] for c in get.call_args_list] == [None, 4]
    lines = result.stdout.splitlines()
    assert lines[0] == f"Rerun of statement {_ID}: revision 3 -> 4, made current."
    assert lines[1] == (
        "Revision 4 is no longer current: revision 5 was written after it."
    )


def test_the_rerun_report_rereads_the_revision_it_replaced(
    config_file: Path, snapshot: MagicMock
) -> None:
    replaced = {**_REVISION, "revision": 4, "masked_runs": 7}
    written = {**_REVISION, "revision": 5, "masked_runs": 7}
    revisions = {None: _REVISION, 4: replaced, 5: written}
    with _rerun_yes(RerunOutcome(4, 5, 99), revisions) as get:
        result = _invoke(config_file, "rerun", _ID, "--yes")
    assert result.exit_code == 0, result.output
    assert [c.args[2] for c in get.call_args_list] == [None, 5, 4]
    assert "revision 4 -> 5, made current." in result.stdout
    assert "Masked digit runs: 7 -> 7 (unchanged)" in result.stdout


# A card-length number, built here so no such literal sits in the source.
_NUMBER = "".join(str((7 * i + 3) % 10) for i in range(16))
_PLANTED = f"planted statement text {_NUMBER}"


@pytest.mark.parametrize(
    "error", [ValueError(_PLANTED), OSError(5, _PLANTED), AssertionError(_PLANTED)]
)
def test_an_unexpected_rerun_error_is_named_by_class_only(
    config_file: Path, snapshot: MagicMock, error: Exception
) -> None:
    with _rerun_yes(error, {None: _REVISION}):
        result = _invoke(config_file, "rerun", _ID, "--yes")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert (
        f"Error: the rerun failed ({type(error).__name__}); nothing was written."
        in result.stderr
    )
    assert _PLANTED not in result.output
    assert _NUMBER not in result.output


def test_a_failed_read_back_names_the_written_revision_by_class_only(
    config_file: Path, snapshot: MagicMock
) -> None:
    import psycopg

    calls = 0

    def get_revision(_conn: Any, _uid: UUID, revision: int | None = None) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _REVISION
        raise psycopg.OperationalError(_PLANTED)

    with (
        _rerun_yes(RerunOutcome(3, 4, 99), {None: _REVISION}),
        patch(
            "receipt_index.statement_repository.get_revision",
            side_effect=get_revision,
        ),
    ):
        result = _invoke(config_file, "rerun", _ID, "--yes")
    assert result.exit_code == 1
    assert (
        "revision 4 was written and made current, but reading it back failed "
        "(OperationalError)."
    ) in result.stderr
    assert _PLANTED not in result.output


def test_republish_reports_how_many_were_done_when_one_disappears(
    config_file: Path, snapshot: MagicMock
) -> None:
    other = UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c")
    positions = [
        {"statement_id": UUID(_ID), "revision": 1, "change_seq": 7},
        {"statement_id": other, "revision": 2, "change_seq": 8},
    ]
    with (
        patch(
            "receipt_index.statement_repository.feed_positions",
            return_value=positions,
        ),
        patch(
            "receipt_index.statement_repository.republish_each",
            side_effect=RepublishStoppedError(other, [21]),
        ),
        patch("receipt_index.db.get_connection"),
    ):
        result = _invoke(config_file, "republish", "--all", "--yes")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert (
        f"Error: statement {other} no longer exists; 1 of 2 statements were "
        "republished before it, and stay republished. Run the command again "
        "to finish."
    ) in result.stderr
    assert result.stdout == ""


def test_republish_names_a_database_error_by_class_only(
    config_file: Path, snapshot: MagicMock
) -> None:
    import psycopg

    positions = [{"statement_id": UUID(_ID), "revision": 1, "change_seq": 7}]
    with (
        patch(
            "receipt_index.statement_repository.feed_positions",
            return_value=positions,
        ),
        patch(
            "receipt_index.statement_repository.republish_each",
            side_effect=psycopg.errors.CheckViolation(_PLANTED),
        ),
        patch("receipt_index.db.get_connection"),
    ):
        result = _invoke(config_file, "republish", _ID, "--yes")
    assert result.exit_code == 1
    assert "the database refused the republish (CheckViolation)" in result.stderr
    assert _PLANTED not in result.output


def test_a_rerun_refuses_a_locator_outside_the_store_without_a_traceback(
    config_file: Path, snapshot: MagicMock, tmp_path: Path
) -> None:
    from receipt_index.store import LocalEvidenceStore

    root = tmp_path / "store"
    root.mkdir()
    location = {"source_sha256": bytes(32), "ref": "../../etc/passwd"}
    agents = MagicMock(name="agents")
    with (
        patch(
            "receipt_index.statement_repository.get_revision", return_value=_REVISION
        ),
        patch(
            "receipt_index.statement_repository.get_accounts",
            return_value=[_ACCOUNT_ROW],
        ),
        patch("receipt_index.statements.get_revision", return_value=_REVISION),
        patch("receipt_index.statements.original_location", return_value=location),
        patch("receipt_index.statements.extract_statement") as extract,
        patch("receipt_index.cli._rerun_agents", return_value=agents),
        patch("receipt_index.store.open_store", return_value=LocalEvidenceStore(root)),
        patch("receipt_index.db.get_connection"),
    ):
        result = _invoke(config_file, "rerun", _ID, "--yes")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output
    assert "Error: the stored original can't be read: InvalidRefError" in result.stderr
    assert "passwd" not in result.output
    extract.assert_not_called()


# ---------------------------------------------------------------------------
# Carry-over: list pages, failures after a rerun's commit, republish counts
# ---------------------------------------------------------------------------


def _listing(n: int) -> Any:
    from receipt_index.statement_repository import StatementChange, StatementListing

    return StatementListing(
        change=StatementChange(
            statement_id=UUID(int=n),
            revision=n,
            status="complete",
            document_type="deposit",
            source_sha256=bytes(32),
            change_seq=n,
        ),
        extracted_at=datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
        hold_reason=None,
    )


@contextmanager
def _list_reads(page: list[Any], total: int) -> Iterator[tuple[MagicMock, MagicMock]]:
    with (
        patch(
            "receipt_index.statement_repository.list_statements", return_value=page
        ) as listed,
        patch(
            "receipt_index.statement_repository.count_statements", return_value=total
        ) as counted,
    ):
        yield listed, counted


def test_list_pages_its_json(config_file: Path, snapshot: MagicMock) -> None:
    import json

    with _list_reads([_listing(2), _listing(3)], 5) as (listed, counted):
        result = _invoke(
            config_file, "list", "--limit", "2", "--offset", "1", "--output", "json"
        )
    assert result.exit_code == 0, result.output
    assert listed.call_args.kwargs["limit"] == 2
    assert listed.call_args.kwargs["offset"] == 1
    # The total is counted with the same filters, in the same snapshot.
    assert counted.call_args.args[0] is snapshot
    assert counted.call_args.kwargs == {"statuses": (), "since": None}
    data = json.loads(result.stdout)
    assert [s["revision"] for s in data["statements"]] == [2, 3]
    assert (data["total"], data["limit"], data["offset"]) == (5, 2, 1)
    assert data["next_offset"] == 3


def test_list_pages_its_text(config_file: Path, snapshot: MagicMock) -> None:
    with _list_reads([_listing(2), _listing(3)], 5):
        result = _invoke(config_file, "list", "--limit", "2", "--offset", "1")
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[-1] == "2 statements shown (2-3 of 5)"


def test_a_page_past_the_end_says_so(config_file: Path, snapshot: MagicMock) -> None:
    with _list_reads([], 5):
        result = _invoke(config_file, "list", "--offset", "9")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "No statements on this page (5 in all)."


def test_an_unpaged_list_is_whole(config_file: Path, snapshot: MagicMock) -> None:
    import json

    with _list_reads([_listing(1)], 1) as (listed, counted):
        result = _invoke(config_file, "list", "--output", "json")
    assert result.exit_code == 0, result.output
    assert listed.call_args.kwargs["limit"] is None
    counted.assert_not_called()
    data = json.loads(result.stdout)
    assert (data["total"], data["limit"], data["next_offset"]) == (1, None, None)


@pytest.mark.parametrize(
    "args",
    [
        ("--limit", "0"),
        ("--offset", "-1"),
        ("--limit", str(2**63)),
        ("--offset", str(2**63)),
    ],
)
def test_list_refuses_paging_out_of_range(
    config_file: Path, snapshot: MagicMock, args: tuple[str, str]
) -> None:
    with _list_reads([], 0) as (listed, _):
        result = _invoke(config_file, "list", *args)
    assert result.exit_code == 2
    listed.assert_not_called()


def test_a_read_back_error_of_any_kind_names_the_written_revision(
    config_file: Path, snapshot: MagicMock
) -> None:
    calls = 0

    def get_revision(_conn: Any, _uid: UUID, revision: int | None = None) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _REVISION
        raise ValueError(_PLANTED)

    with (
        _rerun_yes(RerunOutcome(3, 4, 99), {None: _REVISION}),
        patch(
            "receipt_index.statement_repository.get_revision",
            side_effect=get_revision,
        ),
    ):
        result = _invoke(config_file, "rerun", _ID, "--yes")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert (
        "revision 4 was written and made current, but reading it back failed "
        "(ValueError)."
    ) in result.stderr
    assert _PLANTED not in result.output


def test_a_failure_after_the_rerun_returned_says_the_revision_was_written(
    config_file: Path, snapshot: MagicMock
) -> None:
    import psycopg

    # The write is committed once rerun_statement returns; closing the
    # connection then fails.
    connection = MagicMock(name="get_connection")
    connection.return_value.__exit__.side_effect = psycopg.OperationalError(_PLANTED)
    with (
        _rerun_yes(RerunOutcome(3, 4, 99), {None: _REVISION}),
        patch("receipt_index.db.get_connection", connection),
    ):
        result = _invoke(config_file, "rerun", _ID, "--yes")
    assert result.exit_code == 1
    assert "nothing was written" not in result.output
    assert (
        "Error: revision 4 was written and made current, but the rerun failed "
        "after that (OperationalError). Read it with "
        f"`statements show {_ID} --revision 4`."
    ) in result.stderr
    assert _PLANTED not in result.output


def test_a_rerun_whose_revision_is_not_read_back_commits_nothing() -> None:
    from receipt_index import statements as module

    conn = MagicMock(name="conn")
    conn.execute.return_value.fetchone.return_value = None
    store = MagicMock(name="store")
    store.open.return_value.__enter__.return_value.read.return_value = b"%PDF"
    location = {"ref": "ref", "source_sha256": module.hashlib.sha256(b"%PDF").digest()}
    with (
        patch.object(module, "get_revision", return_value={"revision": 3}),
        patch.object(module, "original_location", return_value=location),
        patch.object(module, "refuse_instrumentation"),
        patch.object(module, "quiet_payload_loggers"),
        patch.object(module, "extract_statement"),
        patch.object(module, "lock_feed"),
        patch.object(module, "_write_run"),
        patch.object(module, "set_current_revision", return_value=99),
        pytest.raises(module.StatementRerunError, match="nothing was written"),
    ):
        module.rerun_statement(
            conn, store, UUID(_ID), agents=MagicMock(), llm_model="test-model"
        )
    # One commit after the opening reads, none for the write.
    assert conn.commit.call_count == 1
    conn.rollback.assert_called_once_with()


def _rerun_to_commit(conn: MagicMock) -> None:
    """Run rerun_statement to its commit, the model and writes stubbed."""
    from receipt_index import statements as module

    store = MagicMock(name="store")
    store.open.return_value.__enter__.return_value.read.return_value = b"%PDF"
    location = {"ref": "ref", "source_sha256": module.hashlib.sha256(b"%PDF").digest()}
    with (
        patch.object(module, "get_revision", return_value={"revision": 3}),
        patch.object(module, "original_location", return_value=location),
        patch.object(module, "refuse_instrumentation"),
        patch.object(module, "quiet_payload_loggers"),
        patch.object(module, "extract_statement"),
        patch.object(module, "lock_feed"),
        patch.object(module, "_write_run"),
        patch.object(module, "set_current_revision", return_value=99),
    ):
        module.rerun_statement(
            conn, store, UUID(_ID), agents=MagicMock(), llm_model="test-model"
        )


def test_a_rerun_whose_commit_is_cut_off_says_the_write_is_unknown() -> None:
    import psycopg

    from receipt_index.statements import StatementCommitUnknownError

    conn = MagicMock(name="conn")
    conn.closed = False  # So the missing SQLSTATE alone decides.
    conn.execute.return_value.fetchone.return_value = {"revision": 4}
    # The opening commit, then the write's, cut off with no server reply.
    conn.commit.side_effect = [None, psycopg.OperationalError(_PLANTED)]
    conn.rollback.side_effect = psycopg.OperationalError("the connection is closed")
    with pytest.raises(StatementCommitUnknownError) as unknown:
        _rerun_to_commit(conn)
    # The failed rollback doesn't hide it, and only the class is carried.
    assert str(unknown.value) == "OperationalError"


def test_a_rerun_whose_commit_the_server_refuses_wrote_nothing() -> None:
    import psycopg

    conn = MagicMock(name="conn")
    conn.closed = False
    conn.execute.return_value.fetchone.return_value = {"revision": 4}
    # A refusal with an SQLSTATE: the server rolled the write back.
    conn.commit.side_effect = [None, psycopg.errors.SerializationFailure()]
    with pytest.raises(psycopg.errors.SerializationFailure):
        _rerun_to_commit(conn)
    conn.rollback.assert_called_once_with()


def _commit_error_is_unknown(error: Exception, *, closed: bool) -> bool:
    from receipt_index.statements import StatementCommitUnknownError

    conn = MagicMock(name="conn")
    conn.closed = closed
    conn.execute.return_value.fetchone.return_value = {"revision": 4}
    conn.commit.side_effect = [None, error]
    try:
        _rerun_to_commit(conn)
    except StatementCommitUnknownError:
        return True
    except type(error):
        return False
    raise AssertionError("the commit error was swallowed")


# The server ended the session: the commit record can already be durable (a
# crash of another backend, a shutdown during a synchronous-replication wait).
@pytest.mark.parametrize(
    "error", ["AdminShutdown", "CrashShutdown", "ConnectionFailure"]
)
def test_a_commit_ended_with_the_session_is_unknown(error: str) -> None:
    import psycopg

    assert _commit_error_is_unknown(getattr(psycopg.errors, error)(), closed=False)


def test_a_commit_that_leaves_the_connection_closed_is_unknown() -> None:
    import psycopg

    refused = psycopg.errors.SerializationFailure
    assert _commit_error_is_unknown(refused(), closed=True)
    assert not _commit_error_is_unknown(refused(), closed=False)


def test_rerun_says_a_cut_off_commit_may_have_written(
    config_file: Path, snapshot: MagicMock
) -> None:
    from receipt_index.statements import StatementCommitUnknownError

    with _rerun_yes(StatementCommitUnknownError("OperationalError"), {None: _REVISION}):
        result = _invoke(config_file, "rerun", _ID, "--yes")
    assert result.exit_code == 1
    assert "nothing was written" not in result.output
    assert (
        "Error: the connection failed while the rerun was committing "
        "(OperationalError), so whether a new revision was written is unknown. "
        f"Check with `statements show {_ID}`."
    ) in result.stderr


def test_a_revision_missing_at_read_back_names_the_written_revision(
    config_file: Path, snapshot: MagicMock
) -> None:
    with (
        _rerun_yes(RerunOutcome(3, 4, 99), {None: _REVISION, 4: None}),  # type: ignore[dict-item]
        # Only the old exit path asked; it made that path print "no revision".
        patch("receipt_index.statement_repository.statement_exists", return_value=True),
    ):
        result = _invoke(config_file, "rerun", _ID, "--yes")
    assert result.exit_code == 1
    assert "no revision 4" not in result.output
    assert (
        "revision 4 was written and made current, but reading it back failed "
        "(LookupError)."
    ) in result.stderr


def test_republish_each_counts_the_ones_before_a_database_error() -> None:
    import psycopg

    conn = MagicMock(name="conn")
    ids = [UUID(int=n) for n in range(1, 6)]
    with (
        patch(
            "receipt_index.statement_repository.republish",
            side_effect=[11, 12, psycopg.errors.CheckViolation(_PLANTED)],
        ),
        pytest.raises(RepublishStoppedError) as stopped,
    ):
        republish_each(conn, ids)
    conn.rollback.assert_called_once_with()
    assert stopped.value.statement_id == ids[2]
    assert stopped.value.republished == [11, 12]
    assert stopped.value.error_class == "CheckViolation"


def test_republish_each_counts_a_refusal_at_commit() -> None:
    import psycopg

    conn = MagicMock(name="conn")
    # The opening commit, the first statement's, then the second's refused.
    conn.commit.side_effect = [None, None, psycopg.errors.SerializationFailure()]
    conn.rollback.side_effect = psycopg.OperationalError("connection lost")
    ids = [UUID(int=1), UUID(int=2), UUID(int=3)]
    with (
        patch("receipt_index.statement_repository.republish", side_effect=[11, 12]),
        pytest.raises(RepublishStoppedError) as stopped,
    ):
        republish_each(conn, ids)
    # The failed rollback doesn't hide the first error.
    assert stopped.value.statement_id == ids[1]
    assert stopped.value.republished == [11]
    assert stopped.value.error_class == "SerializationFailure"


def test_republish_reports_how_many_were_done_when_the_database_refuses(
    config_file: Path, snapshot: MagicMock
) -> None:
    other = UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c")
    positions = [
        {"statement_id": UUID(_ID), "revision": 1, "change_seq": 7},
        {"statement_id": other, "revision": 2, "change_seq": 8},
    ]
    with (
        patch(
            "receipt_index.statement_repository.feed_positions",
            return_value=positions,
        ),
        patch(
            "receipt_index.statement_repository.republish_each",
            side_effect=RepublishStoppedError(
                other, [21], error_class="CheckViolation"
            ),
        ),
        patch("receipt_index.db.get_connection"),
    ):
        result = _invoke(config_file, "republish", "--all", "--yes")
    assert result.exit_code == 1
    assert (
        f"Error: the database refused statement {other} (CheckViolation); 1 of 2 "
        "statements were republished before it, and stay republished. Run the "
        "command again to finish."
    ) in result.stderr
    assert result.stdout == ""


def _reference_section(heading: str) -> str:
    from pathlib import Path

    text = (
        Path(__file__).resolve().parents[2] / "docs" / "user" / "cli-reference.md"
    ).read_text()
    start = text.index(f"\n### {heading}\n")
    end = text.find("\n#", start + 1)
    return text[start:end]


def test_the_reference_names_every_key_of_the_rerun_json() -> None:
    from receipt_index.cli import _run_summary

    section = _reference_section("rerun")
    summary = _run_summary(_REVISION, [_ACCOUNT_ROW])
    keys = [
        "statement_id",
        "dry_run",
        "previous",
        "current",
        "masked_runs_changed",
        *summary,
        *summary["accounts"][0],
    ]
    import re

    # Each key as a word in the section's code spans, `{a, b}` shapes too.
    named = {
        word
        for span in re.findall(r"`([^`]+)`", section)
        for word in re.findall(r"\w+", span)
    }
    assert [key for key in keys if key not in named] == []


def test_the_reference_says_the_access_log_echo_follows_the_log_level() -> None:
    from pathlib import Path

    text = (
        Path(__file__).resolve().parents[2] / "docs" / "user" / "cli-reference.md"
    ).read_text()
    assert "at the default log level" in text
