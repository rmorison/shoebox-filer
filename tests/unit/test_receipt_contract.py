"""The receipt read contract: its document, its constants and the tools agree.

- The document's tables name the same stable fields, item fields, envelope
  fields and error codes as ``receipt_contract``, and its JSON types are the ones the
  tools advertise.
- Each stable field's advertised schema is pinned, so renaming or retyping
  one, or adding a ``kind`` or a ``line_items_state``, fails here.
- The document's formats match what the tools send, and its example is the
  golden's items.
- Each refusal starts with its code; not-found keeps the text from before
  the contract after it.
- The golden: both tools' full output for one receipt, which is the output
  from before the contract plus ``contract_version``, ``line_items_state``
  and, for ``get_receipt``, ``line_items``.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args
from unittest.mock import MagicMock, patch

import anyio
import pydantic_core
import pytest
from mcp import Client

from receipt_index.mcp_server import LineItemOut, ReceiptOut, SearchResult
from receipt_index.models import LineItemsState, ReceiptWithItems, StoredLineItem
from receipt_index.receipt_contract import (
    ERROR_CODES,
    GET_RECEIPT_FIELDS,
    RECEIPT_CONTRACT_VERSION,
    STABLE_ENVELOPE_FIELDS,
    STABLE_LINE_ITEM_FIELDS,
    STABLE_RECEIPT_FIELDS,
    ReceiptContractError,
)

from .test_mcp_server import _PDF_BYTES, _PDF_PATH, _call, _receipt, _server

if TYPE_CHECKING:
    from collections.abc import Iterator

    from mcp_types import CallToolResult

_ROOT = Path(__file__).resolve().parents[2]
_DOC = _ROOT / "docs" / "engineering" / "designs" / "receipt-read-contract.md"
_GOLDEN = Path(__file__).resolve().parent / "receipt_contract_golden.json"
_MISSING_ID = "019572a0-0000-7000-8000-0000000000ff"

# Each stable field's advertised schema, less its description and title.
_STRING: dict[str, Any] = {"type": "string"}
_NULLABLE_STRING: dict[str, Any] = {"anyOf": [{"type": "string"}, {"type": "null"}]}
_FIELD_SCHEMAS: dict[str, dict[str, Any]] = {
    "id": {"format": "uuid", "type": "string"},
    "vendor": _STRING,
    "amount": _STRING,
    "paid_amount": _NULLABLE_STRING,
    "effective_amount": _STRING,
    "currency": _STRING,
    "receipt_date": {"format": "date", "type": "string"},
    "payment_last4": {**_NULLABLE_STRING, "default": None},
    "kind": {
        "default": "purchase",
        "enum": ["purchase", "refund", "credit", "statement"],
        "type": "string",
    },
    "merged_into_id": {
        "anyOf": [{"format": "uuid", "type": "string"}, {"type": "null"}],
        "default": None,
    },
    "line_items_state": {
        "anyOf": [
            {"enum": ["none", "complete", "incomplete"], "type": "string"},
            {"type": "null"},
        ],
        "default": None,
    },
}
_GET_RECEIPT_SCHEMAS: dict[str, dict[str, Any]] = {
    "line_items": {"items": {"$ref": "#/$defs/LineItemOut"}, "type": "array"},
}
_LINE_ITEM_SCHEMAS: dict[str, dict[str, Any]] = {
    "position": {"type": "integer"},
    "description": _STRING,
    "quantity": _NULLABLE_STRING,
    "unit_price": _NULLABLE_STRING,
    "line_total": _NULLABLE_STRING,
    "sku": _NULLABLE_STRING,
}
_ENVELOPE_SCHEMAS: dict[str, dict[str, Any]] = {
    "contract_version": {"type": "integer"},
    "receipts": {"items": {"$ref": "#/$defs/ReceiptOut"}, "type": "array"},
    "total": {"type": "integer"},
    "limit": {"type": "integer"},
    "offset": {"type": "integer"},
    "next_offset": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
}


def _bare(schema: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in schema.items() if k not in ("description", "title")}


def _json_type(schema: dict[str, Any]) -> str:
    """A field's JSON type as the document writes it: ``string or null``."""
    arms = schema.get("anyOf", [schema])
    return " or ".join(arm["type"] for arm in arms)


def _table(marker: str) -> list[list[str]]:
    """The rows of the table straight after ``<!-- receipt-contract:<marker> -->``."""
    text = _DOC.read_text()
    found = re.search(rf"<!-- receipt-contract:{marker} -->\n((?:\|.*\n)+)", text)
    assert found, f"no receipt-contract:{marker} table in the contract"
    rows = found.group(1).splitlines()[2:]  # past the header and the rule
    return [[cell.strip() for cell in row.strip("|").split("|")] for row in rows]


def _name(cell: str) -> str:
    match = re.fullmatch(r"`([a-z_0-9]+)`", cell)
    assert match, f"not a field or code name: {cell}"
    return match.group(1)


@pytest.fixture(scope="module")
def schemas() -> dict[str, dict[str, Any]]:
    async def go() -> Any:
        async with Client(_server(Path("/unused"), Path("/unused/log"))) as client:
            return await client.list_tools()

    return {t.name: t.output_schema for t in anyio.run(go).tools}


# ---------------------------------------------------------------------------
# The document and the code
# ---------------------------------------------------------------------------


class TestDocument:
    def test_its_version_is_the_codes(self) -> None:
        front = _DOC.read_text().split("---")[1]
        assert f"contract_version: {RECEIPT_CONTRACT_VERSION}\n" in front

    def test_its_stable_fields_are_the_codes(self) -> None:
        names = tuple(_name(row[0]) for row in _table("fields"))
        assert names == STABLE_RECEIPT_FIELDS + GET_RECEIPT_FIELDS

    def test_it_marks_the_fields_only_get_receipt_returns(self) -> None:
        marked = tuple(
            _name(row[0])
            for row in _table("fields")
            if row[2].startswith("`get_receipt` only.")
        )
        assert marked == GET_RECEIPT_FIELDS

    def test_its_item_fields_are_the_codes(self) -> None:
        names = tuple(_name(row[0]) for row in _table("line-items"))
        assert names == STABLE_LINE_ITEM_FIELDS

    def test_its_item_states_are_the_codes(self) -> None:
        states = {row[0] for row in _table("line-items-states")}
        assert states == {f"`{s}`" for s in get_args(LineItemsState)} | {"null"}

    def test_its_example_is_the_goldens_items(self) -> None:
        found = re.search(
            r"<!-- receipt-contract:example -->\n```json\n(.*?)```",
            _DOC.read_text(),
            re.DOTALL,
        )
        assert found
        example = json.loads(found.group(1))
        golden = json.loads(_GOLDEN.read_text())["get_receipt"]["structured"]
        for field in ("contract_version", "line_items_state", "line_items"):
            assert example[field] == golden[field]

    def test_its_envelope_is_the_codes(self) -> None:
        names = tuple(_name(row[0]) for row in _table("envelope"))
        assert names == STABLE_ENVELOPE_FIELDS

    def test_its_error_codes_are_the_codes(self) -> None:
        codes = tuple(_name(row[0]) for row in _table("errors"))
        assert codes == ERROR_CODES

    def test_its_error_codes_name_the_tools_that_refuse_with_them(self) -> None:
        # Each is exercised against that tool in TestRefusals.
        tools = {_name(row[0]): _name(row[1]) for row in _table("errors")}
        assert tools == {
            "not_found": "get_receipt",
            "invalid_id": "get_receipt",
            "invalid_argument": "search_receipts",
        }

    def test_its_field_types_are_the_advertised_ones(
        self, schemas: dict[str, dict[str, Any]]
    ) -> None:
        props = schemas["get_receipt"]["properties"]
        for row in _table("fields"):
            assert row[1] == _json_type(props[_name(row[0])]), row[0]

    def test_its_item_types_are_the_advertised_ones(
        self, schemas: dict[str, dict[str, Any]]
    ) -> None:
        props = schemas["get_receipt"]["$defs"]["LineItemOut"]["properties"]
        for row in _table("line-items"):
            assert row[1] == _json_type(props[_name(row[0])]), row[0]

    def test_its_envelope_types_are_the_advertised_ones(
        self, schemas: dict[str, dict[str, Any]]
    ) -> None:
        props = schemas["search_receipts"]["properties"]
        for row in _table("envelope"):
            assert row[1] == _json_type(props[_name(row[0])]), row[0]


# ---------------------------------------------------------------------------
# The advertised schemas
# ---------------------------------------------------------------------------


class TestAdvertisedSchema:
    def test_the_pinned_fields_are_the_stable_ones(self) -> None:
        assert tuple(_FIELD_SCHEMAS) == STABLE_RECEIPT_FIELDS
        assert tuple(_GET_RECEIPT_SCHEMAS) == GET_RECEIPT_FIELDS
        assert tuple(_LINE_ITEM_SCHEMAS) == STABLE_LINE_ITEM_FIELDS
        assert tuple(_ENVELOPE_SCHEMAS) == STABLE_ENVELOPE_FIELDS

    @pytest.mark.parametrize("field", STABLE_RECEIPT_FIELDS)
    def test_get_receipt_field(
        self, schemas: dict[str, dict[str, Any]], field: str
    ) -> None:
        props = schemas["get_receipt"]["properties"]
        assert _bare(props[field]) == _FIELD_SCHEMAS[field]

    @pytest.mark.parametrize("field", STABLE_RECEIPT_FIELDS)
    def test_search_receipts_field(
        self, schemas: dict[str, dict[str, Any]], field: str
    ) -> None:
        props = schemas["search_receipts"]["$defs"]["ReceiptOut"]["properties"]
        assert _bare(props[field]) == _FIELD_SCHEMAS[field]

    @pytest.mark.parametrize("field", GET_RECEIPT_FIELDS)
    def test_a_field_only_get_receipt_returns(
        self, schemas: dict[str, dict[str, Any]], field: str
    ) -> None:
        one = schemas["get_receipt"]
        assert _bare(one["properties"][field]) == _GET_RECEIPT_SCHEMAS[field]
        assert field in one["required"]
        page = schemas["search_receipts"]["$defs"]["ReceiptOut"]["properties"]
        assert field not in page

    @pytest.mark.parametrize("field", STABLE_LINE_ITEM_FIELDS)
    def test_line_item_field(
        self, schemas: dict[str, dict[str, Any]], field: str
    ) -> None:
        item = schemas["get_receipt"]["$defs"]["LineItemOut"]
        assert _bare(item["properties"][field]) == _LINE_ITEM_SCHEMAS[field]
        assert field in item["required"]

    @pytest.mark.parametrize("field", STABLE_ENVELOPE_FIELDS)
    def test_search_receipts_envelope(
        self, schemas: dict[str, dict[str, Any]], field: str
    ) -> None:
        props = schemas["search_receipts"]["properties"]
        assert _bare(props[field]) == _ENVELOPE_SCHEMAS[field]
        assert field in schemas["search_receipts"]["required"]

    @pytest.mark.parametrize("tool", ["get_receipt", "search_receipts"])
    def test_the_version_is_named_in_its_description(
        self, schemas: dict[str, dict[str, Any]], tool: str
    ) -> None:
        described = schemas[tool]["properties"]["contract_version"]["description"]
        assert f"version ({RECEIPT_CONTRACT_VERSION})" in described

    def test_get_receipt_adds_only_the_version_and_items_to_its_old_schema(
        self, schemas: dict[str, dict[str, Any]]
    ) -> None:
        # Before the contract get_receipt advertised ReceiptOut's schema,
        # title and description included.
        schema = dict(schemas["get_receipt"])
        props = dict(schema["properties"])
        added = ("line_items", "contract_version")
        for field in added:
            del props[field]
        schema["properties"] = props
        schema["required"] = [f for f in schema["required"] if f not in added]
        schema["$defs"] = {
            k: v for k, v in schema["$defs"].items() if k != "LineItemOut"
        }
        assert schema == ReceiptOut.model_json_schema()

    def test_get_receipt_requires_the_version(
        self, schemas: dict[str, dict[str, Any]]
    ) -> None:
        schema = schemas["get_receipt"]
        assert _bare(schema["properties"]["contract_version"]) == {"type": "integer"}
        assert "contract_version" in schema["required"]

    def test_the_fields_never_null_are_required(
        self, schemas: dict[str, dict[str, Any]]
    ) -> None:
        # paid_amount is nullable but always present; the defaulted ones
        # (payment_last4, kind, merged_into_id) are always sent too.
        required = set(schemas["get_receipt"]["required"])
        never_null = {
            f
            for f, s in _FIELD_SCHEMAS.items()
            if "anyOf" not in s and "default" not in s
        }
        assert never_null <= required


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------


@pytest.fixture()
def store(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "store"
    (root / _PDF_PATH).parent.mkdir(parents=True)
    (root / _PDF_PATH).write_bytes(_PDF_BYTES)
    return root, tmp_path / "mcp-access.jsonl"


# As the columns give them: NUMERIC(12,3), (14,4) and (12,2).
_ITEMS = [
    StoredLineItem(
        position=1,
        description="Hex bolts M8 x 40mm, pack of 50",
        quantity=Decimal("2.000"),
        unit_price=Decimal("12.4900"),
        line_total=Decimal("24.98"),
        sku="HB-M8-40-50",
    ),
    StoredLineItem(
        position=2,
        description="Wood glue 500 ml",
        quantity=Decimal("1.000"),
        unit_price=None,
        line_total=Decimal("9.00"),
        sku=None,
    ),
    StoredLineItem(
        position=3,
        description="Loyalty discount",
        quantity=None,
        unit_price=None,
        line_total=Decimal("-2.50"),
        sku=None,
    ),
]

# The stable fields' values from before line items were served.
_BEFORE_ITEMS = {
    "id": "019572a0-0000-7000-8000-000000000001",
    "vendor": "Café Ünïcode Parking",
    "amount": "42.99",
    "paid_amount": "40.00",
    "effective_amount": "40.00",
    "currency": "USD",
    "receipt_date": "2025-06-15",
    "payment_last4": "1234",
    "kind": "purchase",
    "merged_into_id": None,
}


class _ReceiptAndItems(ReceiptOut):
    """get_receipt's result without its version."""

    line_items: list[LineItemOut]


@pytest.fixture()
def db() -> Iterator[MagicMock]:
    """One receipt, with a non-ASCII vendor and three items, behind every
    repository read."""
    receipt = _receipt(
        vendor="Café Ünïcode Parking",
        paid_amount=Decimal("40.00"),
        payment_last4="1234",
        line_items_state="complete",
    )
    conn = MagicMock()
    conn.__enter__.return_value = conn
    with (
        patch("receipt_index.mcp_server.get_connection", return_value=conn),
        patch(
            "receipt_index.repository.get_receipt_by_id", return_value=receipt
        ) as get,
        patch("receipt_index.repository.with_provenance", side_effect=lambda c, rs: rs),
        patch(
            "receipt_index.repository.with_line_items",
            side_effect=lambda c, rs: [
                ReceiptWithItems.model_validate({**dict(r), "line_items": _ITEMS})
                for r in rs
            ],
        ),
        patch("receipt_index.repository.count_receipts", return_value=1),
        patch("receipt_index.repository.search_receipts", return_value=[receipt]),
    ):
        yield get


def _text(result: CallToolResult) -> str:
    (block,) = result.content
    assert block.type == "text"
    return block.text


class TestResults:
    @pytest.mark.usefixtures("db")
    @pytest.mark.parametrize(
        ("tool", "args"),
        [
            ("get_receipt", {"receipt_id": "019572a0-0000-7000-8000-000000000001"}),
            ("search_receipts", {}),
        ],
    )
    def test_the_golden(
        self, store: tuple[Path, Path], tool: str, args: dict[str, Any]
    ) -> None:
        root, log = store
        result = _call(_server(root, log), tool, args)
        golden = json.loads(_GOLDEN.read_text())[tool]
        assert result.is_error is not True
        assert [_text(result).replace(str(root), "<STORE>")] == golden["text"]
        structured = json.loads(
            json.dumps(result.structured_content).replace(str(root), "<STORE>")
        )
        assert structured == golden["structured"]
        assert structured["contract_version"] == RECEIPT_CONTRACT_VERSION

    @pytest.mark.usefixtures("db")
    def test_items_changed_no_field_already_served(
        self, store: tuple[Path, Path]
    ) -> None:
        one = _call(
            _server(*store), "get_receipt", {"receipt_id": str(_BEFORE_ITEMS["id"])}
        ).structured_content
        page = _call(_server(*store), "search_receipts", {}).structured_content
        assert one is not None
        assert page is not None
        for found in (one, page["receipts"][0]):
            assert {f: found[f] for f in _BEFORE_ITEMS} == _BEFORE_ITEMS

    @pytest.mark.usefixtures("db")
    def test_only_get_receipt_returns_the_items(self, store: tuple[Path, Path]) -> None:
        # 200 receipts of 100 items are too many rows for one page.
        page = _call(_server(*store), "search_receipts", {}).structured_content
        assert page is not None
        assert page["receipts"][0]["line_items_state"] == "complete"
        assert "line_items" not in page["receipts"][0]


def _format(name: str) -> str:
    """The pattern the document's Formats section gives for ``name``."""
    found = re.search(rf"^- \*\*{name}:\*\* .*?`(\^.*?\$)`", _DOC.read_text(), re.M)
    assert found, f"no format for {name}"
    return found.group(1)


class TestItemFormats:
    @pytest.mark.parametrize(
        ("field", "name", "value"),
        [
            # As the columns give them: the smallest, the largest and zero.
            ("quantity", "Quantity", "0.001"),
            ("quantity", "Quantity", "999999999.999"),
            ("unit_price", "Unit price", "0.0000"),
            ("unit_price", "Unit price", "0.0001"),
            ("unit_price", "Unit price", "-9999999999.9999"),
            ("line_total", "Item total", "0.00"),
            ("line_total", "Item total", "-0.01"),
            ("line_total", "Item total", "-9999999999.99"),
        ],
    )
    def test_an_item_is_sent_as_the_document_says(
        self, db: MagicMock, store: tuple[Path, Path], field: str, name: str, value: str
    ) -> None:
        item = _ITEMS[0].model_copy(update={field: Decimal(value)})
        with patch(
            "receipt_index.repository.with_line_items",
            return_value=[
                ReceiptWithItems.model_validate(
                    {**dict(db.return_value), "line_items": [item]}
                )
            ],
        ):
            sent = _call(
                _server(*store), "get_receipt", {"receipt_id": str(_BEFORE_ITEMS["id"])}
            ).structured_content
        assert sent is not None
        assert sent["line_items"][0][field] == value
        assert re.fullmatch(_format(name), value)

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            *[
                # Wrong in one way each: these have the format's own places.
                (name, bad + "0" * places)
                for name, places in (
                    ("Quantity", 3),
                    ("Unit price", 4),
                    ("Item total", 2),
                )
                for bad in ("1,234.", "+1.", "01.", "$1.", ".", "1.0", "1.-", "1")
            ],
            ("Quantity", "-1.000"),
            ("Quantity", "1.0000"),
            ("Unit price", "1.00"),
            ("Item total", "1.0000"),
        ],
    )
    def test_the_documents_format_refuses(self, name: str, value: str) -> None:
        assert not re.fullmatch(_format(name), value)


class TestBuiltAsTheSdkBuildsIt:
    """The result is what the SDK made from the bare model, plus the version.

    The bare model is rebuilt from the result's own structured content,
    serialised as the SDK serialises a returned model, and compared byte for
    byte with the text once the version's line is taken out. So this checks
    shape, field order and serialisation independently of the golden; the
    values themselves are pinned by the golden alone.
    """

    @pytest.mark.usefixtures("db")
    @pytest.mark.parametrize(
        ("tool", "args", "model", "line"),
        [
            (
                "get_receipt",
                {"receipt_id": "019572a0-0000-7000-8000-000000000001"},
                _ReceiptAndItems,
                ',\n  "contract_version": 1',
            ),
            ("search_receipts", {}, SearchResult, '\n  "contract_version": 1,'),
        ],
    )
    def test_text_and_structure(
        self,
        store: tuple[Path, Path],
        tool: str,
        args: dict[str, Any],
        model: type[ReceiptOut | SearchResult],
        line: str,
    ) -> None:
        result = _call(_server(*store), tool, args)
        assert isinstance(result.structured_content, dict)
        structured = dict(result.structured_content)
        assert structured.pop("contract_version") == RECEIPT_CONTRACT_VERSION
        if model is SearchResult:
            # Built without its version, as the page was before the contract.
            fields = dict(structured)
            bare_text = pydantic_core.to_json(
                {
                    "receipts": [
                        ReceiptOut.model_validate(r) for r in fields.pop("receipts")
                    ]
                }
                | fields,
                fallback=str,
                indent=2,
            ).decode()
        else:
            bare_text = pydantic_core.to_json(
                model.model_validate(structured), fallback=str, indent=2
            ).decode()
        assert _text(result).count(line) == 1
        assert _text(result).replace(line, "") == bare_text
        assert json.loads(bare_text) == structured


class TestRefusals:
    def test_a_refusal_is_logged(
        self,
        db: MagicMock,
        store: tuple[Path, Path],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        db.return_value = None
        with caplog.at_level("INFO", logger="receipt_index.mcp_server"):
            _call(_server(*store), "get_receipt", {"receipt_id": _MISSING_ID})
        assert (
            f"Tool 'get_receipt' refused: 'not_found: Receipt not found: {_MISSING_ID}'"
            in caplog.text
        )

    def test_not_found_starts_with_its_code_and_keeps_the_old_text(
        self, db: MagicMock, store: tuple[Path, Path]
    ) -> None:
        db.return_value = None
        padded = "{" + _MISSING_ID.upper() + "}"
        result = _call(_server(*store), "get_receipt", {"receipt_id": padded})
        assert result.is_error is True
        assert _text(result) == f"not_found: Receipt not found: {_MISSING_ID}"
        assert f"Receipt not found: {_MISSING_ID}" in _text(result)

    @pytest.mark.usefixtures("db")
    def test_an_id_that_is_not_a_uuid(self, store: tuple[Path, Path]) -> None:
        result = _call(_server(*store), "get_receipt", {"receipt_id": "nope"})
        assert result.is_error is True
        assert _text(result) == "invalid_id: Invalid UUID: nope"

    @pytest.mark.usefixtures("db")
    @pytest.mark.parametrize(
        ("args", "message"),
        [
            ({"amount": "abc"}, "Invalid decimal value for amount: abc"),
            ({"amount_min": "NaN"}, "Invalid decimal value for amount_min: NaN"),
            (
                {"amount": "1.00", "amount_max": "2.00"},
                "amount cannot be combined with amount_min/amount_max",
            ),
            ({"order_number": "  "}, "order_number must not be blank"),
            ({"payer": ""}, "payer must not be blank"),
            ({"last4": "12345"}, "last4 must be exactly four digits"),
        ],
    )
    def test_a_bad_search_argument(
        self, store: tuple[Path, Path], args: dict[str, Any], message: str
    ) -> None:
        result = _call(_server(*store), "search_receipts", args)
        assert result.is_error is True
        assert _text(result) == f"invalid_argument: {message}"

    @pytest.mark.usefixtures("db")
    def test_an_oversized_amount_is_cut_in_the_message(
        self, store: tuple[Path, Path]
    ) -> None:
        value = "9" * 5000 + "x"
        result = _call(_server(*store), "search_receipts", {"amount": value})
        assert result.is_error is True
        assert _text(result) == (
            "invalid_argument: Invalid decimal value for amount: "
            f"{'9' * 64}... (5001 chars)"
        )

    @pytest.mark.usefixtures("db")
    @pytest.mark.parametrize(
        ("value", "shown"),
        [
            ("NaN" + "1" * 100, "NaN" + "1" * 61 + "... (103 chars)"),
            ("Infinity" + " " * 100, "Infinity" + " " * 56 + "... (108 chars)"),
        ],
        ids=["nan-payload", "padded-infinity"],
    )
    def test_an_oversized_non_finite_amount_is_cut_in_the_message(
        self, store: tuple[Path, Path], value: str, shown: str
    ) -> None:
        # Decimal() reads both, so the refusal is the non-finite one.
        assert not Decimal(value).is_finite()
        result = _call(_server(*store), "search_receipts", {"amount": value})
        assert result.is_error is True
        assert _text(result) == (
            f"invalid_argument: Invalid decimal value for amount: {shown}"
        )

    @pytest.mark.usefixtures("db")
    def test_a_schema_refusal_has_no_code(self, store: tuple[Path, Path]) -> None:
        # Refused by the MCP layer before the tool runs: documented as such.
        result = _call(_server(*store), "search_receipts", {"limit": 0})
        assert result.is_error is True
        assert _text(result).startswith("Error executing tool search_receipts")

    def test_an_unknown_code_is_a_bug(self) -> None:
        with pytest.raises(ValueError, match="not a receipt contract error code"):
            ReceiptContractError("gone", "anything")
