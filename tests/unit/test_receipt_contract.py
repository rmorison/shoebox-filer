"""The receipt read contract: its document, its constants and the tools agree.

- The document's tables name the same stable fields, envelope fields and
  error codes as ``receipt_contract``, and its JSON types are the ones the
  tools advertise.
- Each stable field's advertised schema is pinned, so renaming or retyping
  one, or adding a ``kind``, fails here.
- Each refusal starts with its code; not-found keeps the text from before
  the contract after it.
- The golden: both tools' full output for one receipt, which is the output
  from before the contract plus ``contract_version`` and nothing else.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import anyio
import pytest
from mcp import Client

from receipt_index.receipt_contract import (
    ERROR_CODES,
    RECEIPT_CONTRACT_VERSION,
    STABLE_ENVELOPE_FIELDS,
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
        assert names == STABLE_RECEIPT_FIELDS

    def test_its_envelope_is_the_codes(self) -> None:
        names = tuple(_name(row[0]) for row in _table("envelope"))
        assert names == STABLE_ENVELOPE_FIELDS

    def test_its_error_codes_are_the_codes(self) -> None:
        codes = tuple(_name(row[0]) for row in _table("errors"))
        assert codes == ERROR_CODES

    def test_its_field_types_are_the_advertised_ones(
        self, schemas: dict[str, dict[str, Any]]
    ) -> None:
        props = schemas["get_receipt"]["properties"]
        for row in _table("fields"):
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

    @pytest.mark.parametrize("field", STABLE_ENVELOPE_FIELDS)
    def test_search_receipts_envelope(
        self, schemas: dict[str, dict[str, Any]], field: str
    ) -> None:
        props = schemas["search_receipts"]["properties"]
        assert _bare(props[field]) == _ENVELOPE_SCHEMAS[field]
        assert field in schemas["search_receipts"]["required"]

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


@pytest.fixture()
def db() -> Iterator[MagicMock]:
    """One receipt, with a non-ASCII vendor, behind every repository read."""
    receipt = _receipt(
        vendor="Café Ünïcode Parking",
        paid_amount=Decimal("40.00"),
        payment_last4="1234",
    )
    conn = MagicMock()
    conn.__enter__.return_value = conn
    with (
        patch("receipt_index.mcp_server.get_connection", return_value=conn),
        patch(
            "receipt_index.repository.get_receipt_by_id", return_value=receipt
        ) as get,
        patch("receipt_index.repository.with_provenance", side_effect=lambda c, rs: rs),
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


class TestRefusals:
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
    def test_a_schema_refusal_has_no_code(self, store: tuple[Path, Path]) -> None:
        # Refused by the MCP layer before the tool runs: documented as such.
        result = _call(_server(*store), "search_receipts", {"limit": 0})
        assert result.is_error is True
        assert _text(result).startswith("Error executing tool search_receipts")

    def test_an_unknown_code_is_a_bug(self) -> None:
        with pytest.raises(ValueError, match="not a receipt contract error code"):
            ReceiptContractError("gone", "anything")
