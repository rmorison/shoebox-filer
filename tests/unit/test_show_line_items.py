"""Line items on the CLI: `show`, `search --item` and `--sku`.

What the filters match is checked against Postgres
(tests/integration/test_line_items.py).
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import psycopg
import pytest
from click.testing import CliRunner

from receipt_index.cli import _plain, cli
from receipt_index.models import ReceiptWithItems

from .test_cli import _RECEIPT_ROW
from .test_cli_json_envelope import (  # noqa: F401 (fixtures)
    _config,
    config_file,
    search_page,
)

if TYPE_CHECKING:
    from pathlib import Path

_BOLTS = {
    "position": 1,
    "description": "Hex bolts M8 x 40mm",
    "quantity": Decimal("2.000"),
    "unit_price": Decimal("12.4900"),
    "line_total": Decimal("24.98"),
    "sku": "HB-M8",
}
_DISCOUNT = {
    "position": 2,
    "description": "Loyalty discount",
    "quantity": None,
    "unit_price": None,
    "line_total": Decimal("-2.50"),
    "sku": None,
}


def _show(
    config_file: Path,  # noqa: F811
    state: str | None,
    items: list[dict[str, Any]],
    *args: str,
) -> str:
    receipt = ReceiptWithItems.model_validate(
        {**_RECEIPT_ROW, "line_items_state": state, "line_items": items}
    )
    with (
        patch("receipt_index.db.get_connection") as connect,
        patch("receipt_index.repository.get_receipt_by_id", return_value=receipt),
        patch("receipt_index.repository.with_provenance", return_value=[receipt]),
        patch("receipt_index.repository.with_line_items", return_value=[receipt]),
        patch("receipt_index.duplicates.merged_into_this", return_value=[]),
    ):
        result = CliRunner().invoke(
            cli, ["--config", str(config_file), "show", str(receipt.id), *args]
        )
    assert result.exit_code == 0, result.output
    # The state and the items must come from one snapshot.
    conn = connect.return_value.__enter__.return_value
    assert conn.isolation_level == psycopg.IsolationLevel.REPEATABLE_READ
    assert conn.read_only is True
    return result.output


def test_show_lists_the_items(config_file: Path) -> None:  # noqa: F811
    assert (
        "Items:        2\n"
        "  1. Hex bolts M8 x 40mm: qty 2, each 12.49, total 24.98, SKU HB-M8\n"
        "  2. Loyalty discount: total -2.50\n"
    ) in _show(config_file, "complete", [_BOLTS, _DISCOUNT])


def test_an_item_with_only_a_description(config_file: Path) -> None:  # noqa: F811
    bare = {**_DISCOUNT, "line_total": None}
    assert "  2. Loyalty discount\n" in _show(config_file, "complete", [bare])


@pytest.mark.parametrize(
    ("state", "items", "line"),
    [
        (None, [], "Items:        not read"),
        ("none", [], "Items:        none found"),
        (
            "incomplete",
            [],
            "Items:        none stored, but the receipt may list some",
        ),
        (
            "incomplete",
            [_BOLTS],
            "Items:        1 (incomplete: some items or prices may be missing)",
        ),
    ],
)
def test_show_says_what_the_list_means(
    config_file: Path,  # noqa: F811
    state: str | None,
    items: list[dict[str, Any]],
    line: str,
) -> None:
    assert f"{line}\n" in _show(config_file, state, items)


def test_show_json_has_the_items_and_the_state(config_file: Path) -> None:  # noqa: F811
    data = json.loads(
        _show(config_file, "complete", [_BOLTS, _DISCOUNT], "--output", "json")
    )
    assert data["line_items_state"] == "complete"
    assert data["line_items"][0] == {
        "position": 1,
        "description": "Hex bolts M8 x 40mm",
        "quantity": "2.000",
        "unit_price": "12.4900",
        "line_total": "24.98",
        "sku": "HB-M8",
    }
    assert data["line_items"][1]["line_total"] == "-2.50"


@pytest.mark.parametrize(
    ("value", "places", "text"),
    [
        ("2.000", 0, "2"),
        ("10.000", 0, "10"),
        ("0.250", 0, "0.25"),
        ("12.4900", 2, "12.49"),
        ("0.0125", 2, "0.0125"),
        ("5.0000", 2, "5.00"),
        ("-2.50", 2, "-2.50"),
    ],
)
def test_numbers_lose_only_their_padding(value: str, places: int, text: str) -> None:
    assert _plain(Decimal(value), places) == text


def test_search_passes_the_item_filters(
    config_file: Path,  # noqa: F811
    search_page: Any,  # noqa: F811
) -> None:
    result = CliRunner().invoke(
        cli,
        [
            "--config",
            str(config_file),
            *("search", "--item", " Hex ", "--sku", "HB-M8", "--limit", "2"),
        ],
    )
    assert result.exit_code == 0, result.output
    # The total counts the same filters as the page.
    for call in search_page:
        assert call.call_args.kwargs["item"] == "Hex"
        assert call.call_args.kwargs["sku"] == "HB-M8"


@pytest.mark.parametrize("option", ["--item", "--sku"])
def test_a_blank_item_filter_is_refused(
    config_file: Path,  # noqa: F811
    option: str,
) -> None:
    result = CliRunner().invoke(
        cli, ["--config", str(config_file), "search", option, " "]
    )
    assert result.exit_code == 2
    assert "must not be blank" in result.output


def test_the_text_table_loads_no_items(
    config_file: Path,  # noqa: F811
    search_page: Any,  # noqa: F811
) -> None:
    with patch("receipt_index.repository.with_line_items") as load:
        result = CliRunner().invoke(cli, ["--config", str(config_file), "search"])
    assert result.exit_code == 0, result.output
    load.assert_not_called()


@pytest.mark.usefixtures("search_page")
def test_search_json_lists_each_receipts_items(
    config_file: Path,  # noqa: F811
) -> None:
    receipts = [
        ReceiptWithItems.model_validate({**_RECEIPT_ROW, "line_items": items})
        for items in ([_BOLTS, _DISCOUNT], [])
    ]
    with patch("receipt_index.repository.with_line_items", return_value=receipts):
        result = CliRunner().invoke(
            cli, ["--config", str(config_file), "search", "--output", "json"]
        )
    assert result.exit_code == 0, result.output
    first, second = json.loads(result.output)["receipts"]
    assert [i["line_total"] for i in first["line_items"]] == ["24.98", "-2.50"]
    assert second["line_items"] == []
