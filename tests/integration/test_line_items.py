"""Line items in Postgres (receipt data-model design, §5).

The acceptance cases run ingest with the real agent against the keyless stub
of the Messages API, so a case covers the request, the cleaning and the rows
together. The rules for replacing a stored list are unit-tested
(tests/unit/test_line_items.py); here one run of each kind shows that they
reach the table and the history. Synthetic receipts only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import psycopg
import pytest

from receipt_index import duplicates, pipeline
from receipt_index.duplicates import Actor
from receipt_index.edits import edit_receipt
from receipt_index.extraction import (
    EXTRACTION_PROMPT_VERSION,
    create_extraction_agent,
)
from receipt_index.models import Attachment, Provenance, RawReceipt
from receipt_index.reextract import run_reextract
from receipt_index.renderer import Rendition
from receipt_index.repository import (
    count_receipts,
    get_receipt_by_id,
    replace_line_items,
    search_receipts,
    select_for_reextract,
    with_line_items,
)
from receipt_index.store import LocalEvidenceStore
from tests.pdfs import make_pdf
from tests.unit.conftest import stub_api  # noqa: F401 (a fixture)

from .test_extractions_migrations import (  # noqa: F401 (scratch is a fixture)
    _migration,
    _receipt,
    _run,
    scratch,
)

if TYPE_CHECKING:
    from pathlib import Path

    from receipt_index.extraction import ReceiptAgent
    from receipt_index.models import Receipt
    from tests.unit.conftest import StubAnthropic

pytestmark = pytest.mark.integration

Conn = psycopg.Connection[dict[str, Any]]

_MODEL = "claude-test"
_PERSON = Actor("operator", "person", "test")

_BOLTS = {
    "description": "Hex bolts M8 x 40mm",
    "quantity": "2",
    "unit_price": "12.49",
    "line_total": "24.98",
    "sku": "HB-M8",
}
_GLUE = {
    "description": "Wood glue 500 ml",
    "quantity": "",
    "unit_price": "",
    "line_total": "9",
    "sku": "",
}
_DISCOUNT = {**_GLUE, "description": "Loyalty discount", "line_total": "-2.50"}

# (position, description, quantity, unit_price, line_total, sku)
_BOLTS_ROW = (1, "Hex bolts M8 x 40mm", "2.000", "12.4900", "24.98", "HB-M8")
_GLUE_ROW = (2, "Wood glue 500 ml", None, None, "9.00", None)


def _answer(items: list[Any], *, complete: bool = True, **kw: Any) -> dict[str, Any]:
    return {
        "vendor": "Example Hardware",
        "amount": "33.98",
        "paid_amount": "33.98",
        "date": "2026-01-15",
        "confidence": 0.95,
        "field_confidence": {
            "vendor": 0.9,
            "amount": 0.9,
            "paid_amount": 0.9,
            "date": 0.9,
            "line_items": 0.8 if items else None,
        },
        "receipt_document": "body",
        "line_items": items,
        "line_items_complete": complete,
        **kw,
    }


def _email(pdf: bytes | None = None) -> RawReceipt:
    mid = f"<{uuid.uuid4().hex}@example.com>"
    attachments = []
    if pdf is not None:
        name = "receipt.pdf"
        attachments = [Attachment(name, "application/pdf", pdf, mime_filename=name)]
    return RawReceipt(
        source_id=mid,
        source_name="mail",
        source_type="imap",
        date=datetime(2026, 1, 15, 9, 0, tzinfo=UTC),
        subject="Your receipt",
        sender="billing@example.com",
        text_body="Example Hardware. Total 33.98",
        attachments=attachments,
        raw_bytes=f"Message-ID: {mid}\r\n\r\nbody".encode(),
    )


def _drive(pdf: bytes) -> RawReceipt:
    return RawReceipt(
        source_id=f"drive-{uuid.uuid4().hex[:12]}",
        source_name="drive",
        source_type="gdrive",
        date=datetime(2026, 1, 15, 9, 0, tzinfo=UTC),
        file_name="scan.pdf",
        file_content=pdf,
        file_content_type="application/pdf",
        raw_bytes=pdf,
    )


class _App:
    """Ingest and reextract, with the real agent and the stub's answers."""

    def __init__(self, conn: Conn, stub: StubAnthropic, path: Path) -> None:
        self.conn, self.stub = conn, stub
        self.store = LocalEvidenceStore(path)
        self.agent: ReceiptAgent = create_extraction_agent(
            api_key="stub-key-passed-in",  # pragma: allowlist secret
            model=_MODEL,
        )

    def process(self, raw: RawReceipt, answer: dict[str, Any]) -> pipeline.ItemOutcome:
        self.stub.tool_input = answer
        return pipeline.process_item(
            self.conn,
            raw,
            store=self.store,
            source_name=raw.source_name,
            source_type=raw.source_type,
            llm_model=_MODEL,
            agent=self.agent,
        )

    def ingest(self, answer: dict[str, Any], raw: RawReceipt | None = None) -> Receipt:
        outcome = self.process(raw or _email(), answer)
        assert outcome.status == "success", outcome
        assert outcome.receipt is not None
        return outcome.receipt

    def select(self, receipt: Receipt, *, force: bool = False) -> list[Receipt]:
        rows = select_for_reextract(
            self.conn,
            prompt_version=EXTRACTION_PROMPT_VERSION,
            llm_model=_MODEL,
            ids=[receipt.id],
            force=force,
        )
        self.conn.commit()
        return rows

    def reextract(
        self, receipt: Receipt, answer: dict[str, Any], *, overwrite: bool = False
    ) -> str:
        self.stub.tool_input = answer
        result = run_reextract(
            self.conn,
            self.select(receipt, force=True),
            pool=None,
            store=self.store,
            agents={"email": self.agent, "document": self.agent},
            llm_model=_MODEL,
            overwrite=overwrite,
            force=True,
        )
        (outcome,) = result.outcomes
        return outcome.status


@pytest.fixture
def app(
    pg_conn: Conn,
    stub_api: StubAnthropic,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> _App:
    monkeypatch.setattr(
        pipeline,
        "render_rendition",
        lambda raw: Rendition(
            pdf=make_pdf(f"Example Hardware receipt, total 33.98 {raw.source_id}")
        ),
    )
    return _App(pg_conn, stub_api, tmp_path)


def _rows(conn: Conn, receipt_id: Any) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT position, description, quantity, unit_price, line_total, sku"
        " FROM receipt.line_items WHERE receipt_id = %s ORDER BY position",
        (receipt_id,),
    ).fetchall()
    conn.rollback()
    texts = ("quantity", "unit_price", "line_total")
    return [
        tuple(str(v) if k in texts and v is not None else v for k, v in row.items())
        for row in rows
    ]


def _state(conn: Conn, receipt_id: Any) -> Any:
    row = conn.execute(
        "SELECT line_items_state FROM receipt.receipts WHERE id = %s", (receipt_id,)
    ).fetchone()
    conn.rollback()
    assert row is not None
    return row["line_items_state"]


def _runs(conn: Conn, receipt_id: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM receipt.extractions WHERE receipt_id = %s ORDER BY created_at",
        (receipt_id,),
    ).fetchall()
    conn.rollback()
    return rows


class TestIngest:
    def test_several_items(self, app: _App, pg_conn: Conn) -> None:
        receipt = app.ingest(_answer([_BOLTS, _GLUE]))

        assert _rows(pg_conn, receipt.id) == [_BOLTS_ROW, _GLUE_ROW]
        assert _state(pg_conn, receipt.id) == "complete"
        (run,) = _runs(pg_conn, receipt.id)
        assert run["prompt_version"] == EXTRACTION_PROMPT_VERSION
        assert "line_items" in run["applied_fields"]
        assert run["output"]["line_items_complete"] is True
        assert [i["line_total"] for i in run["output"]["line_items"]] == [
            "24.98",
            "9.00",
        ]
        stored = get_receipt_by_id(pg_conn, receipt.id)
        assert stored is not None
        assert stored.field_confidence["line_items"] == 0.8

    def test_a_statement_stores_no_list_and_no_confidence_in_one(
        self, app: _App, pg_conn: Conn
    ) -> None:
        receipt = app.ingest(_answer([_BOLTS], kind="statement"))

        assert _rows(pg_conn, receipt.id) == []
        assert _state(pg_conn, receipt.id) == "none"
        stored = get_receipt_by_id(pg_conn, receipt.id)
        assert stored is not None
        assert "line_items" not in stored.field_confidence
        (run,) = _runs(pg_conn, receipt.id)
        assert "field_confidence.line_items" not in run["applied_fields"]

    def test_a_discount_line(self, app: _App, pg_conn: Conn) -> None:
        receipt = app.ingest(_answer([_BOLTS, _DISCOUNT]))
        assert _rows(pg_conn, receipt.id)[1] == (
            2,
            "Loyalty discount",
            None,
            None,
            "-2.50",
            None,
        )
        assert _state(pg_conn, receipt.id) == "complete"

    def test_no_items(self, app: _App, pg_conn: Conn) -> None:
        receipt = app.ingest(_answer([]))
        assert _rows(pg_conn, receipt.id) == []
        assert _state(pg_conn, receipt.id) == "none"
        (run,) = _runs(pg_conn, receipt.id)
        assert run["output"]["line_items"] == []
        assert "line_items" in run["applied_fields"]
        # Read once at this prompt and model, so there is nothing to select.
        assert app.select(receipt) == []

    def test_the_first_hundred_of_130(self, app: _App, pg_conn: Conn) -> None:
        # The model counts wrong and calls its list complete: it isn't.
        items = [{**_GLUE, "description": f"Item {n}"} for n in range(1, 131)]
        receipt = app.ingest(_answer(items))
        rows = _rows(pg_conn, receipt.id)
        assert [(r[0], r[1]) for r in rows] == [(n, f"Item {n}") for n in range(1, 101)]
        assert _state(pg_conn, receipt.id) == "incomplete"
        (run,) = _runs(pg_conn, receipt.id)
        assert len(run["output"]["line_items"]) == 100

    def test_a_refund_printed_with_negatives(self, app: _App, pg_conn: Conn) -> None:
        returned = {**_BOLTS, "unit_price": "-12.49", "line_total": "-24.98"}
        answer = _answer([returned], kind="refund")
        receipt = app.ingest(answer)
        assert receipt.kind == "refund"
        assert _rows(pg_conn, receipt.id) == [_BOLTS_ROW]
        # The history keeps the signs as they were read.
        (run,) = _runs(pg_conn, receipt.id)
        assert run["output"]["line_items"][0]["line_total"] == "-24.98"
        # Read again, the same refund changes nothing.
        assert app.reextract(receipt, answer, overwrite=True) == "unchanged"

    def test_too_long_for_the_output_limit(self, app: _App, pg_conn: Conn) -> None:
        whole = _answer([_BOLTS])
        short = {k: v for k, v in whole.items() if not k.startswith("line_items")}
        app.stub.turns = [(whole, "max_tokens"), (short, None)]
        receipt = app.ingest(short)
        assert receipt.vendor == "Example Hardware"
        assert _rows(pg_conn, receipt.id) == []
        assert _state(pg_conn, receipt.id) == "incomplete"
        (run,) = _runs(pg_conn, receipt.id)
        assert run["llm_requests"] == 2

    def test_values_the_table_would_refuse(self, app: _App, pg_conn: Conn) -> None:
        worst = {
            "description": "Glue\x00" + "x" * 5000,
            "quantity": "0.0004",
            "unit_price": "99999999999.99",
            "line_total": "9999999999.999",
            "sku": "S" * 5000,
        }
        receipt = app.ingest(_answer([worst, {**_GLUE, "description": "\x00"}]))
        ((_, description, *rest),) = _rows(pg_conn, receipt.id)
        assert description.startswith("Glue x") and len(description) == 300
        assert rest == [None] * 4
        assert _state(pg_conn, receipt.id) == "incomplete"

    def test_the_largest_values_fit(self, app: _App, pg_conn: Conn) -> None:
        largest = {
            # Four bytes a character, the most an index entry can take.
            "description": "\U0001f529" * 300,
            "quantity": "999999999.999",
            "unit_price": "-9999999999.9999",
            "line_total": "-9999999999.99",
            "sku": "\U0001f529" * 100,
        }
        receipt = app.ingest(_answer([largest]))
        assert _rows(pg_conn, receipt.id) == [(1, *largest.values())]
        assert _state(pg_conn, receipt.id) == "complete"

    def test_a_failure_between_the_receipt_and_its_items_leaves_neither(
        self, app: _App, pg_conn: Conn, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reached: list[Any] = []

        def fail(conn: Conn, receipt_id: Any, items: Any) -> None:
            replace_line_items(conn, receipt_id, items)
            reached.append(receipt_id)
            raise RuntimeError("after the items")

        monkeypatch.setattr(pipeline, "replace_line_items", fail)
        assert app.process(_email(), _answer([_BOLTS])).status == "failed"
        assert len(reached) == 1
        for table in ("receipts", "line_items", "extractions"):
            row = pg_conn.execute(
                f"SELECT count(*) AS n FROM receipt.{table}"  # type: ignore[arg-type]
            ).fetchone()
            assert row == {"n": 0}, table
        pg_conn.rollback()

    def test_a_scan_unlinked_to_its_own_receipt_gets_its_items(
        self, app: _App, pg_conn: Conn
    ) -> None:
        pdf = make_pdf("Example Hardware invoice, total 33.98, bolts 24.98")
        email = app.ingest(_answer([], receipt_document="receipt.pdf"), _email(pdf))
        scan = _drive(pdf)
        assert app.ingest(_answer([_BOLTS]), scan).id == email.id
        # The known limit: what the second copy lists isn't stored.
        assert _state(pg_conn, email.id) == "none"

        row = pg_conn.execute(
            "SELECT * FROM receipt.provenance WHERE source_id = %s", (scan.source_id,)
        ).fetchone()
        pg_conn.rollback()
        own = pipeline.unlink_to_own_receipt(
            pg_conn,
            Provenance.model_validate(row),
            scan,
            store=app.store,
            llm_model=_MODEL,
            actor=_PERSON,
            agent=app.agent,
        )
        assert _rows(pg_conn, own.id) == [_BOLTS_ROW]
        assert _state(pg_conn, own.id) == "complete"

        # The way back the docs give: the email joins the scan's receipt.
        prov = pg_conn.execute(
            "SELECT id FROM receipt.provenance WHERE receipt_id = %s", (email.id,)
        ).fetchone()
        assert prov is not None
        duplicates.link(pg_conn, prov["id"], own.id, actor=_PERSON)
        pg_conn.commit()
        assert _rows(pg_conn, own.id) == [_BOLTS_ROW]
        merged = pg_conn.execute(
            "SELECT merged_into_id FROM receipt.receipts WHERE id = %s", (email.id,)
        ).fetchone()
        pg_conn.rollback()
        assert merged == {"merged_into_id": own.id}


class TestReextract:
    def _old(self, conn: Conn, app: _App) -> Receipt:
        """A receipt from before items existed: no state and no rows."""
        receipt = app.ingest(_answer([]))
        conn.execute("UPDATE receipt.receipts SET line_items_state = NULL")
        conn.commit()
        return receipt

    def _updated_at(self, conn: Conn, receipt: Receipt) -> datetime:
        found = get_receipt_by_id(conn, receipt.id)
        conn.rollback()
        assert found is not None
        return found.updated_at

    def test_a_receipt_never_read_for_items_gets_them(
        self, app: _App, pg_conn: Conn
    ) -> None:
        receipt = self._old(pg_conn, app)
        assert app.reextract(receipt, _answer([_BOLTS, _GLUE])) == "applied"
        assert _rows(pg_conn, receipt.id) == [_BOLTS_ROW, _GLUE_ROW]
        assert _state(pg_conn, receipt.id) == "complete"
        run = _runs(pg_conn, receipt.id)[-1]
        assert "line_items" in run["applied_fields"]
        assert app.select(receipt) == []

    def test_a_receipt_with_none_is_marked_and_not_selected_again(
        self, app: _App, pg_conn: Conn
    ) -> None:
        receipt = self._old(pg_conn, app)
        assert app.reextract(receipt, _answer([])) == "applied"
        assert _state(pg_conn, receipt.id) == "none"
        assert app.select(receipt) == []

    def test_overwrite_replaces_the_set_and_keeps_the_old_one(
        self, app: _App, pg_conn: Conn
    ) -> None:
        receipt = app.ingest(_answer([_BOLTS, _GLUE]))
        before = self._updated_at(pg_conn, receipt)
        new = _answer([{**_GLUE, "line_total": "8.00"}])

        # Fill-only keeps it, and so does an incomplete reading.
        assert app.reextract(receipt, new) == "unchanged"
        worse = {**new, "line_items_complete": False}
        assert app.reextract(receipt, worse, overwrite=True) == "unchanged"
        assert _rows(pg_conn, receipt.id) == [_BOLTS_ROW, _GLUE_ROW]
        assert self._updated_at(pg_conn, receipt) == before

        assert app.reextract(receipt, new, overwrite=True) == "applied"
        assert _rows(pg_conn, receipt.id) == [
            (1, "Wood glue 500 ml", None, None, "8.00", None)
        ]
        replaced = _runs(pg_conn, receipt.id)[-1]["replaced"]["line_items"]
        assert replaced["state"] == "complete"
        assert replaced["items"] == [
            {
                "description": "Hex bolts M8 x 40mm",
                "quantity": "2.000",
                "unit_price": "12.4900",
                "line_total": "24.98",
                "sku": "HB-M8",
            },
            {
                "description": "Wood glue 500 ml",
                "quantity": None,
                "unit_price": None,
                "line_total": "9.00",
                "sku": None,
            },
        ]
        # The state's value is the same; the receipt's row moves all the same.
        assert _state(pg_conn, receipt.id) == "complete"
        assert self._updated_at(pg_conn, receipt) > before

        # Read again, nothing differs.
        assert app.reextract(receipt, new, overwrite=True) == "unchanged"

    def test_a_run_under_the_confidence_gate_changes_nothing(
        self, app: _App, pg_conn: Conn
    ) -> None:
        receipt = self._old(pg_conn, app)
        assert app.reextract(receipt, _answer([_BOLTS], confidence=0.2)) == "gated"
        assert _rows(pg_conn, receipt.id) == []
        assert _state(pg_conn, receipt.id) is None

    def test_a_hand_edited_kind_decides_the_signs(
        self, app: _App, pg_conn: Conn
    ) -> None:
        receipt = self._old(pg_conn, app)
        pg_conn.execute("UPDATE receipt.receipts SET manual_fields = '{kind}'")
        pg_conn.commit()
        app.reextract(receipt, _answer([_DISCOUNT], kind="refund"), overwrite=True)
        assert _rows(pg_conn, receipt.id)[0][4] == "-2.50"

    def test_a_purchase_with_a_linked_refund_keeps_its_kind_and_signs(
        self, app: _App, pg_conn: Conn
    ) -> None:
        receipt = self._old(pg_conn, app)
        refund = app.ingest(_answer([_BOLTS], kind="refund"))
        pg_conn.execute(
            "UPDATE receipt.receipts SET refund_of = %s WHERE id = %s",
            (receipt.id, refund.id),
        )
        pg_conn.commit()
        app.reextract(receipt, _answer([_DISCOUNT], kind="refund"), overwrite=True)
        found = get_receipt_by_id(pg_conn, receipt.id)
        assert found is not None and found.kind == "purchase"
        assert _rows(pg_conn, receipt.id)[0][4] == "-2.50"


class TestOtherChanges:
    def test_a_merge_moves_no_items(self, app: _App, pg_conn: Conn) -> None:
        kept = app.ingest(_answer([_BOLTS]))
        emptied = app.ingest(_answer([_GLUE]))
        prov = pg_conn.execute(
            "SELECT id FROM receipt.provenance WHERE receipt_id = %s", (emptied.id,)
        ).fetchone()
        assert prov is not None
        duplicates.link(pg_conn, prov["id"], kept.id, actor=_PERSON)
        pg_conn.commit()
        assert _rows(pg_conn, kept.id) == [_BOLTS_ROW]
        assert _rows(pg_conn, emptied.id) == [(1, *_GLUE_ROW[1:])]
        assert _state(pg_conn, emptied.id) == "complete"

    def test_a_hand_edited_kind_leaves_the_items(
        self, app: _App, pg_conn: Conn
    ) -> None:
        receipt = app.ingest(_answer([_DISCOUNT]))
        before = _rows(pg_conn, receipt.id)
        edit_receipt(
            pg_conn, receipt.id, {"kind": "refund"}, actor="operator", reason=None
        )
        assert _rows(pg_conn, receipt.id) == before
        assert _state(pg_conn, receipt.id) == "complete"


class TestSearch:
    """`--item` and `--sku`: the page and its count use the same filters."""

    @staticmethod
    def _find(conn: Conn, **filters: Any) -> list[Any]:
        found = [r.id for r in search_receipts(conn, **filters)]
        assert count_receipts(conn, **filters) == len(found)
        conn.rollback()
        return found

    def test_a_receipt_with_two_matching_items_is_found_once(
        self, app: _App, pg_conn: Conn
    ) -> None:
        bolts = app.ingest(_answer([_BOLTS, {**_BOLTS, "description": "Hex key"}]))
        app.ingest(_answer([_GLUE]))
        app.ingest(_answer([]))
        assert self._find(pg_conn, item="hEX") == [bolts.id]
        assert self._find(pg_conn, sku="HB-M8") == [bolts.id]

    def test_a_sku_is_exact(self, app: _App, pg_conn: Conn) -> None:
        app.ingest(_answer([_BOLTS]))
        for sku in ("HB-M", "hb-m8", "HB-M8%"):
            assert self._find(pg_conn, sku=sku) == []

    def test_one_item_must_match_both(self, app: _App, pg_conn: Conn) -> None:
        receipt = app.ingest(_answer([_BOLTS, _GLUE]))
        assert self._find(pg_conn, item="bolts", sku="HB-M8") == [receipt.id]
        assert self._find(pg_conn, item="glue", sku="HB-M8") == []

    def test_wildcards_are_literal(self, app: _App, pg_conn: Conn) -> None:
        percent = app.ingest(_answer([{**_GLUE, "description": "Glue 50% off"}]))
        under = app.ingest(_answer([{**_GLUE, "description": "Part A_1"}]))
        back = app.ingest(_answer([{**_GLUE, "description": r"Cable \\ plug"}]))
        app.ingest(_answer([{**_GLUE, "description": "Glue 500 AB1"}]))
        assert self._find(pg_conn, item="50%") == [percent.id]
        assert self._find(pg_conn, item="A_1") == [under.id]
        assert self._find(pg_conn, item="\\") == [back.id]

    def test_merged_receipts_are_left_out(self, app: _App, pg_conn: Conn) -> None:
        kept = app.ingest(_answer([_BOLTS]))
        emptied = app.ingest(_answer([_GLUE]))
        prov = pg_conn.execute(
            "SELECT id FROM receipt.provenance WHERE receipt_id = %s", (emptied.id,)
        ).fetchone()
        assert prov is not None
        duplicates.link(pg_conn, prov["id"], kept.id, actor=_PERSON)
        pg_conn.commit()
        assert self._find(pg_conn, item="glue") == []
        assert self._find(pg_conn, item="glue", include_merged=True) == [emptied.id]

    def test_filters_combine(self, app: _App, pg_conn: Conn) -> None:
        purchase = app.ingest(_answer([_BOLTS]))
        refund = app.ingest(_answer([_BOLTS], kind="refund"))
        assert set(self._find(pg_conn, item="bolts")) == {purchase.id, refund.id}
        assert self._find(pg_conn, item="bolts", kinds=["refund"]) == [refund.id]
        unpaid = app.ingest(_answer([_BOLTS], paid_amount=None))
        app.ingest(_answer([_GLUE], paid_amount=None))
        assert self._find(pg_conn, item="bolts", needs_review=True) == [unpaid.id]


class TestWithLineItems:
    def test_each_receipt_gets_its_own_in_order(self, app: _App, pg_conn: Conn) -> None:
        many = [{**_GLUE, "description": f"Item {n}"} for n in range(1, 13)]
        receipts = [app.ingest(_answer(items)) for items in ([_BOLTS, _GLUE], [], many)]
        two, none, twelve = with_line_items(pg_conn, receipts)
        assert [tuple(i.model_dump(mode="json").values()) for i in two.line_items] == [
            _BOLTS_ROW,
            _GLUE_ROW,
        ]
        assert two.line_items_state == "complete"
        assert (none.line_items, none.line_items_state) == ([], "none")
        assert [i.position for i in twelve.line_items] == list(range(1, 13))
        assert twelve.line_items[11].description == "Item 12"
        assert with_line_items(pg_conn, []) == []


_Scratch = tuple[Conn, str]


def _shape(conn: Conn) -> list[tuple[Any, ...]]:
    """What the migration made: columns, constraints and indexes."""
    found: list[tuple[Any, ...]] = []
    for query in (
        "SELECT table_name, column_name, data_type, numeric_precision,"
        " numeric_scale, is_nullable, column_default"
        " FROM information_schema.columns WHERE table_schema = 'receipt'"
        " AND (table_name = 'line_items' OR column_name = 'line_items_state')"
        " ORDER BY 1, ordinal_position",
        "SELECT conname, pg_get_constraintdef(oid) AS definition"
        " FROM pg_constraint WHERE conrelid = 'receipt.line_items'::regclass"
        " OR conname = 'ck_receipts_line_items_state' ORDER BY 1",
        "SELECT indexname, indexdef FROM pg_indexes"
        " WHERE schemaname = 'receipt' AND tablename = 'line_items' ORDER BY 1",
    ):
        found += [tuple(r.values()) for r in conn.execute(query).fetchall()]
    conn.rollback()
    return found


class TestMigration:
    def test_up_down_up_over_existing_rows(
        self,
        scratch: _Scratch,  # noqa: F811
        pg_conn: Conn,
    ) -> None:
        conn, _ = scratch
        receipt_id = _receipt(conn, "<keep@example.com>")
        insert = (
            "INSERT INTO receipt.line_items (receipt_id, position, description)"
            " VALUES (%s, 1, 'Wood glue')"
        )
        conn.execute(insert, (receipt_id,))
        conn.commit()
        first = _shape(conn)
        # The schema every other integration test runs on is the same.
        assert first == _shape(pg_conn)

        _run(conn, _migration("000025", "down"))
        gone = conn.execute(
            "SELECT to_regclass('receipt.line_items') AS t, (SELECT count(*)"
            " FROM information_schema.columns WHERE table_schema = 'receipt'"
            " AND column_name = 'line_items_state') AS n"
        ).fetchone()
        assert gone == {"t": None, "n": 0}
        kept = conn.execute("SELECT id FROM receipt.receipts").fetchall()
        assert kept == [{"id": receipt_id}]

        _run(conn, _migration("000025", "up"))
        assert _shape(conn) == first
        row = conn.execute("SELECT line_items_state FROM receipt.receipts").fetchone()
        assert row == {"line_items_state": None}

        # Items go with their receipt.
        conn.execute(insert, (receipt_id,))
        conn.execute("DELETE FROM receipt.receipts WHERE id = %s", (receipt_id,))
        left = conn.execute("SELECT count(*) AS n FROM receipt.line_items").fetchone()
        assert left == {"n": 0}
        conn.commit()

    @pytest.mark.parametrize(
        ("constraint", "column", "value"),
        [
            ("ck_line_items_position_positive", "position", 0),
            ("ck_line_items_description_not_blank", "description", "  "),
            ("ck_line_items_quantity_positive", "quantity", 0),
            ("ck_line_items_sku_length", "sku", ""),
            ("ck_line_items_sku_length", "sku", "x" * 101),
            ("uq_line_items_receipt_position", "position", 1),
        ],
    )
    def test_the_table_refuses(
        self, app: _App, pg_conn: Conn, constraint: str, column: str, value: Any
    ) -> None:
        receipt = app.ingest(_answer([_BOLTS]))
        row = {"receipt_id": receipt.id, "position": 2, "description": "Glue"}
        row[column] = value
        names = ", ".join(row)
        marks = ", ".join(f"%({n})s" for n in row)
        with pytest.raises(psycopg.errors.IntegrityError) as caught:
            pg_conn.execute(
                f"INSERT INTO receipt.line_items ({names})"  # type: ignore[arg-type]
                f" VALUES ({marks})",
                row,
            )
        pg_conn.rollback()
        assert caught.value.diag.constraint_name == constraint

    def test_the_receipts_state_is_one_of_three(self, app: _App, pg_conn: Conn) -> None:
        app.ingest(_answer([]))
        with pytest.raises(psycopg.errors.CheckViolation):
            pg_conn.execute("UPDATE receipt.receipts SET line_items_state = 'some'")
        pg_conn.rollback()
