"""Receipt line items: cleaning, the rules for storing them, and the prompts.

The items' output limit and second reading run through the real agent in
test_extraction_stack.py; the database side is in
tests/integration/test_line_items.py.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from receipt_index.extraction import (
    _SYSTEM_PROMPT,
    DOCUMENT_SYSTEM_PROMPT,
    _build_prompt,
    _read_pdf_attachments,
    _without_items,
)
from receipt_index.models import (
    MAX_LINE_ITEMS,
    Attachment,
    ItemSet,
    LineItem,
    RawReceipt,
    Receipt,
    ReceiptMetadata,
    ReceiptMetadataNoItems,
    clean_line_items,
    receipt_values,
)
from receipt_index.reextract import History, ReceiptOutcome, plan_changes
from tests.pdfs import make_pdf

if TYPE_CHECKING:
    from receipt_index.models import Kind, LineItemsState

_NOW = datetime(2026, 1, 15, tzinfo=UTC)
# A test number that passes the card check, and a 13-digit one that does.
_CARD = "4111 1111 1111 1111"
_BARCODE_LIKE_A_CARD = "4222222222222"

_BOLTS = {
    "description": "Hex bolts M8 x 40mm",
    "quantity": 2,
    "unit_price": "12.49",
    "line_total": "24.98",
    "sku": "HB-M8",
}
_GLUE = {"description": "Wood glue 500 ml", "line_total": 9}


def _meta(**overrides: Any) -> ReceiptMetadata:
    values: dict[str, Any] = {
        "vendor": "Example Hardware",
        "amount": "33.98",
        "date": "2026-01-15",
        "confidence": 0.95,
        "field_confidence": {
            "vendor": 0.9,
            "amount": 0.9,
            "paid_amount": 0.4,
            "date": 0.9,
        },
    }
    values.update(overrides)
    return ReceiptMetadata.model_validate(values)


def _one(**item: Any) -> tuple[LineItem, bool]:
    """One cleaned item, and whether cleaning it lost something."""
    ((cleaned,), lost) = clean_line_items([{"description": "Widget", **item}])
    return cleaned, lost


class TestCleaning:
    def test_ordinary_items_are_kept_as_the_columns_hold_them(self) -> None:
        items, lost = clean_line_items([_BOLTS, _GLUE])
        assert not lost
        assert items == [
            LineItem(
                description="Hex bolts M8 x 40mm",
                quantity=Decimal("2.000"),
                unit_price=Decimal("12.4900"),
                line_total=Decimal("24.98"),
                sku="HB-M8",
            ),
            LineItem(description="Wood glue 500 ml", line_total=Decimal("9.00")),
        ]
        assert str(items[0].unit_price) == "12.4900"

    @pytest.mark.parametrize(
        "entry",
        [
            {},
            {"description": None},
            {"description": ""},
            {"description": " \t\n"},
            {"description": "\x00"},
            {"description": "\u200b"},
            {"description": 7},
            "Wood glue",
            None,
        ],
    )
    def test_an_item_with_no_description_is_dropped(self, entry: Any) -> None:
        items, lost = clean_line_items([entry, _GLUE])
        assert [i.description for i in items] == ["Wood glue 500 ml"]
        assert lost

    def test_a_long_description_is_cut(self) -> None:
        item, lost = _one(description="x" * 400)
        assert item.description == "x" * 300
        assert not lost

    # An unpaired surrogate in the model's JSON is refused before cleaning, as
    # in every text field; the cleaner covers one that comes another way.
    @pytest.mark.parametrize("bad", ["\x00", "\n", "\x85", "\u2028", "\ud800"])
    def test_control_characters_become_spaces(self, bad: str) -> None:
        item, lost = _one(description=f"{bad}Wood{bad}glue", sku=f"A{bad}1")
        assert (item.description, item.sku) == ("Wood glue", "A 1")
        item.description.encode()  # a lone surrogate can't be stored
        assert not lost

    def test_a_card_number_is_scrubbed(self) -> None:
        item, _ = _one(description=f"Gift for {_CARD}")
        assert item.description == "Gift for ending 1111"

    def test_a_control_character_doesnt_hide_a_card_number(self) -> None:
        split = "4111111\x00111111111"
        item, _ = _one(description=f"Gift {split}", sku=split)
        assert "4111111" not in item.description
        assert item.sku is None

    def test_the_scrub_runs_before_the_cut(self) -> None:
        # Cut first, the last digits go and the check no longer matches.
        item, _ = _one(description="x" * 285 + f" {_CARD}")
        assert "4111" not in item.description

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (-2, "2.000"),
            ("-2", "2.000"),
            (1.5, "1.500"),
            ("1,200", "1200.000"),
            (0.0005, "0.001"),
            (0, None),
            (0.0004, None),
            ("two", None),
            ("", None),
            (True, None),
            (float("nan"), None),
            (float("inf"), None),
            (10**9, None),
            (Decimal("999999999.9996"), None),
            pytest.param(10**5000, None, id="huge"),
            ([2], None),
        ],
    )
    def test_quantity(self, value: Any, expected: str | None) -> None:
        item, lost = _one(quantity=value)
        assert item.quantity == (None if expected is None else Decimal(expected))
        assert not lost

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("$1,234.56", "1234.56"),
            ("-$5.00", "-5.00"),
            ("$ -5", "-5.00"),
            ("- $5.00", "-5.00"),
            (" 5.00 $ ", "5.00"),
            ("\u22125.00", "-5.00"),
            ("\u20ac12.50", "12.50"),
            (".99", "0.99"),
            (2.345, "2.35"),
            (-2.345, "-2.35"),
            (0, "0.00"),
            ("9999999999.99", "9999999999.99"),
        ],
    )
    def test_line_total(self, value: Any, expected: str) -> None:
        item, lost = _one(line_total=value)
        assert str(item.line_total) == expected
        assert not lost

    @pytest.mark.parametrize("value", ["-0.00", -0.001, Decimal("-0")])
    def test_a_total_is_never_minus_zero(self, value: Any) -> None:
        item, _ = _one(line_total=value)
        assert str(item.line_total) == "0.00"

    @pytest.mark.parametrize(
        "value",
        [
            "free",
            # A decimal comma isn't a thousands comma: not read as 1249.
            "12,49",
            "1.234,56",
            "1,23,456",
            "0,500",
            "99\u00a2",
            # Raised cents, a space or a currency sign between two numbers.
            "$12 49",
            "12$49",
            "1 234.56",
            "5.00-",
            "1.2.3",
            "-",
            "$",
            "1e5",
            True,
            {},
            float("nan"),
            float("-inf"),
            10**10,
            "9999999999.999",
            pytest.param(10**5000, id="huge"),
        ],
    )
    @pytest.mark.parametrize("name", ["unit_price", "line_total"])
    def test_a_price_that_cant_be_used_is_null_and_lost(
        self, name: str, value: Any
    ) -> None:
        if name == "unit_price" and value == "9999999999.999":
            value = "9999999999.99999"
        item, lost = _one(**{name: value})
        assert getattr(item, name) is None
        assert lost

    @pytest.mark.parametrize("value", [None, "", "  "])
    def test_a_price_that_isnt_printed_is_null_and_not_lost(self, value: Any) -> None:
        item, lost = _one(unit_price=value, line_total=value)
        assert (item.unit_price, item.line_total) == (None, None)
        assert not lost

    def test_a_unit_price_keeps_four_decimals(self) -> None:
        assert str(_one(unit_price=3.459)[0].unit_price) == "3.4590"
        assert str(_one(unit_price="0.01255")[0].unit_price) == "0.0126"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (" HB-M8 ", "HB-M8"),
            (12345, "12345"),
            ("", None),
            (" ", None),
            ("\u200b", None),
            (1.5, None),
            (True, None),
            (["A"], None),
            ("x" * 100, "x" * 100),
            ("x" * 101, None),
            pytest.param(10**5000, None, id="huge"),
            # One in ten barcodes would match by chance, so 13 digits stay.
            (_BARCODE_LIKE_A_CARD, _BARCODE_LIKE_A_CARD),
            (int(_BARCODE_LIKE_A_CARD), _BARCODE_LIKE_A_CARD),
            (_CARD, None),
            ("4111111111111111", None),
            (4111111111111111, None),
            # Longer than 13 digits, and no card.
            ("12345678901234567", "12345678901234567"),
        ],
    )
    def test_sku(self, value: Any, expected: str | None) -> None:
        item, lost = _one(sku=value)
        assert item.sku == expected
        assert not lost

    def test_the_first_hundred_are_kept(self) -> None:
        entries = [{"description": f"Item {n}"} for n in range(1, 131)]
        items, lost = clean_line_items(entries)
        assert [i.description for i in items] == [f"Item {n}" for n in range(1, 101)]
        assert lost
        assert clean_line_items(entries[:100])[1] is False

    @pytest.mark.parametrize("value", [None, "[]", {}, 3])
    def test_not_a_list(self, value: Any) -> None:
        assert clean_line_items(value) == ([], True)


class TestMetadata:
    def test_the_flag_makes_a_list_complete(self) -> None:
        meta = _meta(line_items=[_BOLTS], line_items_complete=True)
        assert meta.item_set().state == "complete"

    @pytest.mark.parametrize("flag", [{}, {"line_items_complete": None}])
    def test_no_flag_means_not_complete(self, flag: dict[str, Any]) -> None:
        assert _meta(line_items=[_BOLTS], **flag).item_set().state == "incomplete"
        assert _meta(line_items=[], **flag).item_set() == ItemSet("incomplete")

    def test_no_items(self) -> None:
        assert _meta(line_items_complete=True).item_set() == ItemSet("none")

    def test_no_confidence_without_a_list_to_describe(self) -> None:
        fc = {"vendor": 0.9, "amount": 0.9, "paid_amount": 0.4, "date": 0.9}
        sure = {**fc, "line_items": 0.9}
        empty = _meta(line_items=[], field_confidence=sure)
        assert empty.field_confidence.line_items is None
        # What counts is the kind the receipt keeps, not the one read.
        statement = _meta(kind="statement", line_items=[_BOLTS], field_confidence=sure)
        kept = _plan(
            statement,
            ItemSet(None),
            overwrite=False,
            receipt=_receipt(kind="purchase", manual_fields=["kind"]),
        )
        assert kept["field_confidence.line_items"] == (None, 0.9)
        # A hand-edited kind can drop the list too.
        meta = _meta(line_items=[_BOLTS], field_confidence=sure)
        changes = _plan(
            meta,
            ItemSet(None),
            overwrite=False,
            receipt=_receipt(kind="statement", manual_fields=["kind"]),
        )
        assert changes == {"line_items": (ItemSet(None), ItemSet("none"))}

    def test_what_cleaning_lost_takes_the_flag_back(self) -> None:
        entries = [_BOLTS, {"description": "Glue", "line_total": "free"}]
        meta = _meta(line_items=entries, line_items_complete=True)
        assert meta.item_set().state == "incomplete"
        assert meta.line_items_complete is False

    def test_a_receipt_whose_every_item_is_bad_is_still_read(self) -> None:
        meta = _meta(
            line_items=[None, {}, {"description": 3, "quantity": "x"}],
            line_items_complete=True,
        )
        assert meta.vendor == "Example Hardware"
        assert meta.item_set() == ItemSet("incomplete")

    def test_the_history_holds_the_cleaned_items(self) -> None:
        entries = [{**_BOLTS, "description": f"Bolts {_CARD}"}] * 130
        output = _meta(line_items=entries).model_dump(mode="json")
        assert len(output["line_items"]) == 100
        assert output["line_items"][0] == {
            "description": "Bolts ending 1111",
            "quantity": "2.000",
            "unit_price": "12.4900",
            "line_total": "24.98",
            "sku": "HB-M8",
        }
        assert output["line_items_complete"] is False

    def test_a_round_trip_changes_nothing(self) -> None:
        meta = _meta(line_items=[_BOLTS, _GLUE], line_items_complete=True)
        assert ReceiptMetadata.model_validate(meta.model_dump(mode="json")) == meta
        again = _meta(line_items=meta.line_items, line_items_complete=True)
        assert again == meta

    def test_item_text_stays_out_of_a_validation_error(self) -> None:
        # Seen without the held-out fields: the error quotes the whole input.
        with pytest.raises(ValidationError) as caught:
            ReceiptMetadata.model_validate(
                {
                    "line_items": [{"description": "PRIVATE ITEM", "sku": "PRIVATE"}],
                    "line_items_complete": "PRIVATE",
                    "vendor": "v",
                }
            )
        assert "amount" in str(caught.value)
        assert "PRIVATE" not in str(caught.value)

    def test_applied_at_ingest_whatever_the_state(self) -> None:
        for flag in (True, False):
            assert receipt_values(_meta(line_items_complete=flag))["line_items"]


_RETURNED = [
    {"description": "Bolts", "unit_price": "-12.49", "line_total": "-24.98"},
    {"description": "Restocking fee", "line_total": "3.00"},
    {"description": "Free gift", "line_total": 0},
    {"description": "Note"},
]


class TestItemSet:
    @pytest.mark.parametrize("kind", ["refund", "credit"])
    def test_a_refund_printed_with_negatives_turns_positive(self, kind: Kind) -> None:
        items = _meta(line_items=_RETURNED).item_set(kind).items
        assert [str(i.line_total) for i in items] == ["24.98", "-3.00", "0.00", "None"]
        assert str(items[0].unit_price) == "12.4900"

    def test_a_refund_printed_with_positives_is_left_alone(self) -> None:
        entries = [_BOLTS, {"description": "Coupon", "line_total": "-2.50"}]
        meta = _meta(kind="refund", line_items=entries)
        assert meta.item_set().items == tuple(meta.line_items)

    def test_a_purchase_keeps_its_signs(self) -> None:
        meta = _meta(line_items=_RETURNED)
        assert meta.item_set().items == tuple(meta.line_items)

    def test_a_statement_has_no_items(self) -> None:
        meta = _meta(line_items=[_BOLTS], line_items_complete=True)
        assert meta.item_set("statement") == ItemSet("none")
        assert _meta(kind="statement").item_set() == ItemSet("none")

    def test_a_reading_that_disagrees_about_a_statement(self) -> None:
        # The receipt stays a purchase (a hand edit); the model read a
        # statement, so was told to list no items: that they're none isn't known.
        empty = _meta(kind="statement", line_items_complete=True)
        assert empty.item_set("purchase") == ItemSet("incomplete")
        some = _meta(kind="statement", line_items=[_BOLTS], line_items_complete=True)
        assert some.item_set("purchase").state == "complete"

    @pytest.mark.parametrize(
        ("items", "text"),
        [
            (ItemSet(None), "not read"),
            (ItemSet("none"), "no items"),
            (ItemSet("incomplete"), "items not listed"),
            (ItemSet("complete", (LineItem(description="a"),)), "1 item (complete)"),
        ],
    )
    def test_text_for_the_change_report(self, items: ItemSet, text: str) -> None:
        assert str(items) == text


# ---------------------------------------------------------------------------
# Re-extraction's rules
# ---------------------------------------------------------------------------

_OLD = LineItem(description="Old item", line_total=Decimal("5.00"))
_INGESTED = History(ingested=True, applied=frozenset({"line_items"}))


def _receipt(**overrides: Any) -> Receipt:
    values: dict[str, Any] = {
        "id": UUID(int=1),
        "source_id": "<a@example.com>",
        "source_type": "imap",
        "source_name": "mail",
        "vendor": "Example Hardware",
        "amount": Decimal("33.98"),
        "currency": "USD",
        "receipt_date": date(2026, 1, 15),
        "description": None,
        "confidence": 0.95,
        "field_confidence": {
            "vendor": 0.9,
            "amount": 0.9,
            "paid_amount": 0.4,
            "date": 0.9,
        },
        "pdf_path": "renditions/x.pdf",
        "email_subject": None,
        "email_sender": None,
        "email_date": None,
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    values.update(overrides)
    return Receipt.model_validate(values)


def _stored(state: LineItemsState | None, *, rows: bool) -> ItemSet:
    return ItemSet(state, (_OLD,) if rows else ())


def _plan(
    meta: ReceiptMetadata, stored: ItemSet, *, overwrite: bool, **kw: Any
) -> dict[str, tuple[Any, Any]]:
    receipt = kw.pop("receipt", None) or _receipt()
    return plan_changes(
        receipt, meta, _INGESTED, overwrite=overwrite, stored=stored, **kw
    )


class TestReextractRules:
    @pytest.mark.parametrize("overwrite", [False, True])
    @pytest.mark.parametrize("state", [None, "none", "incomplete"])
    def test_with_none_stored_any_result_is_written(
        self, state: LineItemsState | None, overwrite: bool
    ) -> None:
        stored = _stored(state, rows=False)
        meta = _meta(line_items=[_BOLTS], line_items_complete=True)
        changes = _plan(meta, stored, overwrite=overwrite)
        assert changes == {"line_items": (stored, meta.item_set())}

        for complete, found in ((True, "none"), (False, "incomplete")):
            changes = _plan(
                _meta(line_items_complete=complete), stored, overwrite=overwrite
            )
            expected = (
                {} if state == found else {"line_items": (stored, ItemSet(found))}
            )  # type: ignore[arg-type]
            assert changes == expected

    @pytest.mark.parametrize(
        ("state", "complete", "replaced"),
        [
            ("complete", True, True),
            ("complete", False, False),
            ("incomplete", True, True),
            ("incomplete", False, True),
        ],
    )
    def test_a_stored_list(
        self, state: LineItemsState, complete: bool, replaced: bool
    ) -> None:
        stored = _stored(state, rows=True)
        meta = _meta(line_items=[_BOLTS], line_items_complete=complete)
        assert _plan(meta, stored, overwrite=False) == {}
        changes = _plan(meta, stored, overwrite=True)
        assert changes == (
            {"line_items": (stored, meta.item_set())} if replaced else {}
        )

    @pytest.mark.parametrize("complete", [True, False])
    @pytest.mark.parametrize("state", ["complete", "incomplete"])
    def test_an_empty_result_never_clears_a_list(
        self, state: LineItemsState, complete: bool
    ) -> None:
        meta = _meta(line_items_complete=complete)
        assert _plan(meta, _stored(state, rows=True), overwrite=True) == {}

    def test_the_same_refund_read_again_changes_nothing(self) -> None:
        meta = _meta(kind="refund", line_items=_RETURNED, line_items_complete=True)
        receipt = _receipt(kind="refund")
        stored = meta.item_set()
        assert _plan(meta, stored, overwrite=True, receipt=receipt) == {}

    def test_the_kind_the_receipt_ends_up_with_decides(self) -> None:
        meta = _meta(kind="refund", line_items=_RETURNED)
        first = _plan(meta, ItemSet(None), overwrite=False)
        assert first["kind"] == ("purchase", "refund")
        assert first["line_items"][1] == meta.item_set("refund")
        # A hand-edited kind, and one a refund link fixes, stay: so do signs.
        by_hand = _plan(
            meta,
            ItemSet(None),
            overwrite=True,
            receipt=_receipt(manual_fields=["kind"]),
        )
        linked = _plan(meta, ItemSet(None), overwrite=False, kind_fixed=True)
        for changes in (by_hand, linked):
            assert "kind" not in changes
            assert changes["line_items"][1] == meta.item_set("purchase")

    def test_the_confidence_goes_with_the_list_it_describes(self) -> None:
        entry = "field_confidence.line_items"
        fc = {"vendor": 0.9, "amount": 0.9, "paid_amount": 0.4, "date": 0.9}
        sure = {**fc, "line_items": 0.7}
        meta = _meta(
            line_items=[_BOLTS], line_items_complete=True, field_confidence=sure
        )
        assert _plan(meta, ItemSet(None), overwrite=False)[entry] == (None, 0.7)
        # Kept items keep their own entry.
        stored = _stored("complete", rows=True)
        receipt = _receipt(field_confidence={**fc, "line_items": 0.5})
        assert _plan(meta, stored, overwrite=False, receipt=receipt) == {}
        # Replaced by a run that gives none: the stale entry goes.
        unsure = _meta(line_items=[_BOLTS], line_items_complete=True)
        changes = _plan(unsure, stored, overwrite=True, receipt=receipt)
        assert changes[entry] == (0.5, None)

    def test_a_new_list_replaces_the_overall_confidence(self) -> None:
        meta = _meta(line_items=[_BOLTS], line_items_complete=True, confidence=0.6)
        history = History(
            ingested=True, applied=frozenset({"line_items", "confidence"})
        )
        changes = plan_changes(
            _receipt(),
            meta,
            history,
            overwrite=True,
            stored=_stored("complete", rows=True),
        )
        assert changes["confidence"] == (0.95, 0.6)

    def test_the_report_holds_the_old_list(self) -> None:
        old = _stored("complete", rows=True)
        outcome = ReceiptOutcome(
            receipt_id=UUID(int=1),
            source_id="s",
            vendor="v",
            receipt_date=date(2026, 1, 1),
            status="applied",
            changes={"line_items": (old, ItemSet("none"))},
        )
        assert outcome.to_json()["changes"]["line_items"] == {
            "old": {
                "state": "complete",
                "items": [
                    {
                        "description": "Old item",
                        "quantity": None,
                        "unit_price": None,
                        "line_total": "5.00",
                        "sku": None,
                    }
                ],
            },
            "new": {"state": "none", "items": []},
        }


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


class TestPrompts:
    @pytest.mark.parametrize("prompt", [_SYSTEM_PROMPT, DOCUMENT_SYSTEM_PROMPT])
    def test_both_prompts_ask_for_items(self, prompt: str) -> None:
        flat = " ".join(prompt.split())
        for rule in (
            "- line_items: The goods or services the receipt lists one by one",
            "the first 110 at most",
            "an item with a negative line_total",
            "positive amounts, as amount is, even when they are printed as negative",
            "Never work out a price",
            "Leave out gift card codes",
            '"(content not included)"',
            "For line_items: your confidence in the list",
        ):
            assert flat.count(rule) == 1, rule
        # Each field starts its own line.
        assert "\n- line_items_complete: " in prompt

    @pytest.mark.parametrize("prompt", [_SYSTEM_PROMPT, DOCUMENT_SYSTEM_PROMPT])
    def test_the_number_kept_is_not_in_the_prompt(self, prompt: str) -> None:
        # The model is asked for more, so a receipt with exactly that many
        # isn't at the edge of the instruction, and the cut is made in code.
        rules = prompt.split("\n- line_items: ")[1]
        items, rest = rules.split("\n- line_items_complete: ")
        flag = rest.split("\n- ")[0]
        assert str(MAX_LINE_ITEMS) not in items
        asked = re.search(r"the first ([0-9]+) at most", " ".join(items.split()))
        assert asked is not None
        assert int(asked[1]) > MAX_LINE_ITEMS
        assert not re.search("[0-9]", flag)

    @pytest.mark.parametrize("prompt", [_SYSTEM_PROMPT, DOCUMENT_SYSTEM_PROMPT])
    def test_the_second_reading_asks_for_none(self, prompt: str) -> None:
        short = _without_items(prompt)
        assert "line_items" not in short
        assert "\n- receipt_link: " in short
        assert "or null when the field is null.\n" in short

    def test_the_second_readings_output_has_no_items(self) -> None:
        schema = str(ReceiptMetadataNoItems.model_json_schema())
        assert "line_items" not in schema and "LineItem" not in schema
        full = set(ReceiptMetadata.model_fields)
        assert full - set(ReceiptMetadataNoItems.model_fields) == {
            "line_items",
            "line_items_complete",
        }


class TestAttachmentsLeftOut:
    def test_only_files_the_model_doesnt_see_are_marked(self) -> None:
        text = "Example Hardware 2026-01-15 Total $33.98"
        attachments = [
            Attachment("first.pdf", "application/pdf", make_pdf(text)),
            # Same name and bytes as the one whose text is sent.
            Attachment("first.pdf", "application/pdf", make_pdf(text)),
            Attachment("scan.pdf", "application/pdf", make_pdf()),
            Attachment("broken.pdf", "application/pdf", b"not a pdf"),
            Attachment("photo.png", "image/png", b"png"),
            Attachment("items.docx", "application/msword", b"doc"),
        ]
        raw = RawReceipt(
            source_id="1",
            source_name="mail",
            source_type="imap",
            date=_NOW,
            attachments=attachments,
        )
        pdfs = _read_pdf_attachments(attachments)
        sent = pdfs.sent(attachments)
        lines = _build_prompt(raw, pdf_text=pdfs.text, sent=sent).splitlines()
        mark = " (content not included)"
        assert [line for line in lines if line.startswith("- ")] == [
            "- first.pdf (application/pdf)",
            "- first.pdf (application/pdf)" + mark,
            "- scan.pdf (application/pdf)",
            "- broken.pdf (application/pdf)" + mark,
            "- photo.png (image/png)",
            "- items.docx (application/msword)" + mark,
        ]
