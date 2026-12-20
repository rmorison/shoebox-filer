---
title: "Receipt read contract"
type: design
status: active
date: 2026-12-20
contract_version: 1
---

# Receipt read contract

*How a client (the ledger) reads receipts from the receipt index's read-only MCP server.*

This document is the single source for the contract's shapes. It covers two tools, `search_receipts` and `get_receipt`. The server's code (`src/receipt_index/mcp_server.py`, with the constants in `src/receipt_index/receipt_contract.py`) follows it, and `tests/unit/test_receipt_contract.py` holds the tables marked below, the code's constants and the tools' advertised output schemas to each other. The statement tools have a contract of their own (`statement-read-contract.md`).

---

## Versioning

- Each result carries `contract_version`, an integer. This document describes version **1**. It is versioned apart from the statement contract, under the same field name.
- The tools' advertised output schemas (`tools/list`) declare `contract_version` too, so a client can see the contract before it calls.
- **Additive, no version change:** a new field; a new tool; a new error code; a new optional argument whose default keeps today's behaviour. Each is listed under [Changes](#changes) when it ships. A client ignores fields it doesn't know, and treats an error code it doesn't know as a refusal, never as not-found.
- **Breaking:** removing or renaming a [stable field](#stable-fields); changing its type, format, meaning, sign or nullability (a field that is never null becoming nullable included); a new `kind` value, since a client rejects a kind it doesn't know; a new `line_items_state` value; changing the search order or what a filter matches; removing an error code; dropping the version 1 message text after `not_found:`. A breaking change ships with the next `contract_version` as new tools beside the old ones (for example `search_receipts_v2`), and the old tools stay until the client has moved.
- A change to this document's tables or to the code's constants fails the contract test until the other matches, so both change in the same pull request.

## Formats

- **Money** (the receipt's own amounts): a JSON string matching `^(0|[1-9][0-9]*)\.[0-9]{2}$`: two places always, never negative, no sign, no thousands separator, no currency sign. The columns are `NUMERIC(12,2)` and can't hold a negative amount.
- **Item total:** a JSON string matching `^-?(0|[1-9][0-9]*)\.[0-9]{2}$`: as money, but it can be negative. Zero is `"0.00"`, never `"-0.00"`.
- **Unit price:** a JSON string matching `^-?(0|[1-9][0-9]*)\.[0-9]{4}$`: four places always. It can be negative. Zero is `"0.0000"`, never `"-0.0000"`.
- **Quantity:** a JSON string matching `^(0|[1-9][0-9]*)\.[0-9]{3}$`: three places always, and always above zero.
- **Dates:** `YYYY-MM-DD`, the calendar date as printed, no time zone.
- **UUIDs:** lower-case, hyphenated (`019572a0-0000-7000-8000-000000000001`).

## Stable fields

A receipt, in `get_receipt`'s result and in each entry of `search_receipts`'s `receipts`, carries these fields under the contract, except that only `get_receipt` returns `line_items`:

<!-- receipt-contract:fields -->
| Field | JSON type | Meaning |
|---|---|---|
| `id` | string | The receipt's UUID |
| `vendor` | string | As extracted, or as a person edited it. Extraction never writes an empty vendor, but a hand edit can, so the contract doesn't promise non-empty |
| `amount` | string | Money: the order, invoice or statement total as the document states it |
| `paid_amount` | string or null | Money: what was charged to the payer's payment methods, or for a refund what was returned. Null when not known; `"0.00"` when nothing was charged |
| `effective_amount` | string | Money: `paid_amount` when known, otherwise `amount`. The amount filters match on it |
| `currency` | string | An ISO 4217 code, three upper-case letters, as extraction writes it (it can't be edited by hand). The column has no check of its own, so a client treats any other value as unknown |
| `receipt_date` | string | A date |
| `payment_last4` | string or null | Exactly four ASCII digits, the last four of the card or account; null when the receipt doesn't show them |
| `kind` | string | `purchase`, `refund`, `credit` or `statement`. Receipts indexed before kinds were extracted read `purchase` until re-extracted |
| `merged_into_id` | string or null | Set when this receipt was merged into another as a duplicate: the UUID of the receipt that remains. That receipt is never itself merged, so it is always one hop |
| `line_items_state` | string or null | What the stored list of items means: `complete`, `incomplete`, `none` or null ([Line items](#line-items)) |
| `line_items` | array | `get_receipt` only. The receipt's stored items, in `position` order ([Line items](#line-items)). Never null; `line_items_state` says what an empty one means |

Every other field a receipt carries (`signed_amount`, `refunded`, `net_paid`, `provenance`, `file` and the rest) is served and described in the tool's schema, but isn't under this contract: it can change without a version change.

`get_receipt`'s result is the receipt's fields at the top level, plus `contract_version`.

### Line items

Each entry of `line_items` carries these fields under the contract:

<!-- receipt-contract:line-items -->
| Field | JSON type | Meaning |
|---|---|---|
| `position` | integer | Its place in the stored list, from 1, in document order. An item that couldn't be stored leaves no gap |
| `description` | string | The item as the receipt names it, cleaned (a card number is masked) and cut if long. Never blank |
| `quantity` | string or null | A quantity. Null when none was printed, or the printed one couldn't be used |
| `unit_price` | string or null | A unit price. Null when none was read |
| `line_total` | string or null | An item total. It can be negative, for example for a discount on its own line. Null when none was read |
| `sku` | string or null | The SKU, part or product number. Null when none was printed, or the printed one couldn't be used |

`line_items_state` says what the stored list means:

<!-- receipt-contract:line-items-states -->
| State | Meaning | Items |
|---|---|---|
| `complete` | Every item the receipt lists, and every price printed on one, is stored, as far as the extraction can tell | 1 or more |
| `incomplete` | The receipt has items, or printed item prices, that aren't stored or may not be | 0 or more |
| `none` | The receipt was read and lists no items, or it was a `statement` when it was read | 0 |
| null | No reading for items is stored | 0 |

- **When a client can split a receipt by its items.** All of these hold; otherwise it doesn't use the items:
  - The state is `complete`. That is the extraction's own judgement plus the server's checks, not proof. It says the list is whole, not that every figure is there.
  - No item's `line_total` is null. A null total is unknown, not zero, and a null `quantity` is unknown, not one.
  - `kind` isn't `statement`.
  - The line totals don't add up to less than zero. If they do, their signs don't fit the receipt's `kind` (see below).
- **Items needn't add up to `amount` or `paid_amount`.** Tax, shipping, tips, order-wide fees and payments aren't items, and a gift card lowers the payment. A client that splits a payment places the difference itself.
- **Amounts are in the receipt's `currency`.** Each figure is the printed one, apart from its sign and rounding, and the extraction is told never to work one out from the others. So `quantity` times `unit_price` needn't equal `line_total`.
- **Signs on a refund or credit.** On a receipt that was a `refund` or `credit` when its items were stored, returned items are normally positive, as the receipt's own amounts are, and `kind` gives the direction: if the line totals add up to less than zero, every total changes sign and unit prices become positive. Without line totals, unit prices can stay negative.
- **A `statement` is read as having no items.**
- **Items follow the kind the receipt had when they were stored.** If `kind` changes later, the items, their signs and the state stay as they were, and no field under this contract shows that this happened:
  - A receipt that is now a `statement` can still have items.
  - A receipt that was a `statement` can still read `none`, though it may list items that nobody looked for.
  - A `purchase` that is now a `refund` can have negative returned items. The check on the line totals' sum, above, finds these only when they outweigh the positive ones. It can't find the opposite change, a `refund` that is now a `purchase`.
- **Length.** At most the first 100 items are stored. The extraction is asked for more than that, and when it gives more, the server keeps the first 100 and that reading is `incomplete`. A receipt whose answer is too long for the extraction's output limit is read again without its items, and that reading is `incomplete` too. If the extraction stops at 100 or fewer on a longer receipt, `incomplete` rests on its word, as the state always does. Whether a reading's list is stored over an earlier one follows the re-extraction rules in the [receipt data-model design](receipt-data-model.md#5-line-items), so an earlier list can stay. These limits aren't under the contract.
- **A later reading that replaces the list replaces all of it**, so `position` is an item's place in this list and not an identity to keep. The items carry no ID for that reason.
- **Merged receipts keep their own lists.** Merging moves no items, and the items on a copy that joins an existing receipt when it arrives aren't added to it.

For example, a receipt of 33.99, 2.51 of it tax (other fields left out):

<!-- receipt-contract:example -->
```json
{
  "contract_version": 1,
  "amount": "33.99",
  "paid_amount": "33.99",
  "kind": "purchase",
  "line_items_state": "complete",
  "line_items": [
    {
      "position": 1,
      "description": "Hex bolts M8 x 40mm, pack of 50",
      "quantity": "2.000",
      "unit_price": "12.4900",
      "line_total": "24.98",
      "sku": "HB-M8-40-50"
    },
    {
      "position": 2,
      "description": "Wood glue 500 ml",
      "quantity": "1.000",
      "unit_price": null,
      "line_total": "9.00",
      "sku": null
    },
    {
      "position": 3,
      "description": "Loyalty discount",
      "quantity": null,
      "unit_price": null,
      "line_total": "-2.50",
      "sku": null
    }
  ]
}
```

## Tools

Both are read-only. Each call reads one consistent snapshot (`REPEATABLE READ, READ ONLY`).

| Tool | Arguments | Returns |
|---|---|---|
| `search_receipts` | the filters below; `limit` (1-200, default 50); `offset` (0 or more, default 0) | `{contract_version, receipts, total, limit, offset, next_offset}` |
| `get_receipt` | `receipt_id` | One receipt, with its `line_items` and `contract_version`. A merged receipt is found, with `merged_into_id` set |

### Filters (`search_receipts`)

Filters combine with AND. Each is under the contract: what it matches doesn't change within a version.

- `vendor`: a case-insensitive substring of `vendor`. A `%` or `_` in it acts as a wildcard.
- `amount`: `effective_amount` equals it. It can't be combined with `amount_min` or `amount_max`.
- `amount_min`, `amount_max`: `effective_amount` at least, or at most, the value (inclusive). Amounts are decimal strings, for example `"42.99"`.
- `date_from`, `date_to`: `receipt_date` on or after, or on or before, the date (inclusive).
- `kind`: a list; only receipts of those kinds. Default: every kind.
- `include_merged`: merged receipts are left out unless this is true, so a sum over the results counts a duplicate once.
- `source`, `order_number` (exact), `last4` (exact, four digits), `payer` (case-insensitive substring), as their descriptions in the tool's schema say.

### Paging

<!-- receipt-contract:envelope -->
| Field | JSON type | Meaning |
|---|---|---|
| `contract_version` | integer | `1` |
| `receipts` | array | The page's receipts, in the order below, without their `line_items`, which could run to thousands |
| `total` | integer | How many receipts match the filters |
| `limit` | integer | The page size asked for |
| `offset` | integer | The offset asked for |
| `next_offset` | integer or null | The `offset` for the next page, or null on the last page |

- **Order:** `receipt_date` newest first, then `vendor`, then `id`: a total order, so a page boundary is well defined.
- A page and its `total` come from one snapshot, so they agree. Pages from separate calls don't share a snapshot: a receipt added or merged between calls can shift the pages, giving a repeat or a gap. A client de-duplicates by `id`, and for a complete sweep compares its count with `total` and starts again if they differ. A sweep that can't shift is the job of a change feed, which isn't part of version 1.

## Errors

A refusal is an error result (`isError` true) whose text starts with a stable code, then `: `, then a message, so a client can branch on the code:

<!-- receipt-contract:errors -->
| Code | Tool | When | Message in version 1 |
|---|---|---|---|
| `not_found` | `get_receipt` | No receipt has that ID | `Receipt not found: <id>`, with the ID in canonical form |
| `invalid_id` | `get_receipt` | `receipt_id` isn't a UUID | `Invalid UUID: <the input, cut to a bounded length>` |
| `invalid_argument` | `search_receipts` | An amount that isn't a finite decimal; `amount` with `amount_min` or `amount_max`; a blank `order_number` or `payer`; a `last4` that isn't four digits | What was wrong, naming the argument. An amount it couldn't read is repeated, cut to a bounded length; nothing else the client sent is |

So `get_receipt` for a missing ID returns exactly `not_found: Receipt not found: <id>`.

**The version 1 not-found message is kept for one version.** Before this contract the not-found text was `Error executing tool get_receipt: Receipt not found: <id>`, and a client matched `Receipt not found: <id>` in it. Version 1 keeps that text whole after the code, so such a client still matches. The message is deprecated: a client branches on the code. Dropping it is a breaking change (see [Versioning](#versioning)).

**Errors without a code:**

- An argument that fails the tool's input schema (a wrong type, `limit` outside 1-200, a negative `offset`, an unknown `kind`, a malformed date) is refused by the MCP layer before the tool runs, with text starting `Error executing tool`. That is a caller's bug, not a result to branch on.
  - This text can repeat what the client sent: the limits in the table above cover only errors with a code. Each wrong value is shown, shortened if it is long (to about 50 characters in the pydantic version this was checked with, 2.13.4).
  - One value is shown for each thing wrong, so a `kind` list with many wrong entries gives a long text. If a required argument is missing, the text shows all the arguments sent, shortened together in the same way.
  - The wording and the shortening belong to the MCP layer and aren't part of this contract. A client that logs the text treats it as holding its own input.
- A server fault (for example the database unreachable) returns `Error executing tool <name>` with no detail. The client retries later.

## Not in version 1

- `get_receipt_file` and `list_failures` stay on the server, unchanged, outside the contract. Adding either later is additive.
- A change feed of receipts created, updated or merged since a cursor builds on this contract as a separate piece of work.

## Changes

- Version 1: the first version. `contract_version` added to both tools' results; refusals start with a code.
- Version 1, additive: `line_items_state` on both tools' receipts, and `line_items` in `get_receipt`'s result.
