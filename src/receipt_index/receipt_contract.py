"""The receipt read contract: its version, stable fields and error codes.

The MCP receipt tools (``search_receipts`` and ``get_receipt`` in
``mcp_server``) serve this contract. Its document is
``docs/engineering/designs/receipt-read-contract.md``; a test holds the
document's tables and the constants below to each other, and another holds
the tools' advertised output schemas to the field names.

This module imports nothing from MCP, as ``statement_contract`` doesn't.
"""

from __future__ import annotations

from typing import Final

RECEIPT_CONTRACT_VERSION: Final = 1
"""The receipt read contract's version, in every receipt tool's result.

Versioned apart from the statement contract, under the same field name."""

NOT_FOUND: Final = "not_found"
INVALID_ID: Final = "invalid_id"
INVALID_ARGUMENT: Final = "invalid_argument"

ERROR_CODES: Final = (NOT_FOUND, INVALID_ID, INVALID_ARGUMENT)
"""Every code a receipt tool's refusal can start with, in version 1."""

STABLE_RECEIPT_FIELDS: Final = (
    "id",
    "vendor",
    "amount",
    "paid_amount",
    "effective_amount",
    "currency",
    "receipt_date",
    "payment_last4",
    "kind",
    "merged_into_id",
    "line_items_state",
)
"""The receipt fields under the contract in both tools; every other field but
``GET_RECEIPT_FIELDS`` is served but can change without a version change."""

GET_RECEIPT_FIELDS: Final = ("line_items",)
"""The receipt fields under the contract that only ``get_receipt`` returns."""

STABLE_LINE_ITEM_FIELDS: Final = (
    "position",
    "description",
    "quantity",
    "unit_price",
    "line_total",
    "sku",
)
"""The fields of each entry of ``line_items`` under the contract."""

STABLE_ENVELOPE_FIELDS: Final = (
    "contract_version",
    "receipts",
    "total",
    "limit",
    "offset",
    "next_offset",
)
"""``search_receipts``'s page fields under the contract."""


class ReceiptContractError(Exception):
    """A receipt tool's refusal, with the contract's stable code.

    Its text is ``<code>: <message>``, and the tool returns it as the error
    result's whole text, so the code comes first.
    """

    def __init__(self, code: str, message: str) -> None:
        if code not in ERROR_CODES:
            msg = f"not a receipt contract error code: {code}"
            raise ValueError(msg)
        super().__init__(f"{code}: {message}")
        self.code = code
