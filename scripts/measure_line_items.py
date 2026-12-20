#!/usr/bin/env python3
"""Measure what reading line items costs, on made-up receipts with the real model.

An owner step for the line items plan. It reads six synthetic receipts
through the app's own extraction agent and prints, for each, the model
calls, tokens, seconds, output speed, and whether the items came back as
expected. Then it prints the checks the plan sets.

    uv run python scripts/measure_line_items.py [--model MODEL]

It asks for an Anthropic API key with hidden input, uses it for this run
only, and never prints or saves it. It reads no configuration, no receipt
and no database, and writes no file. It makes 6 model calls, or up to 12 if
receipts have to be read twice, and should cost about a cent.

An error is printed by its type alone, and ends the run. Exit code 0 means
every check passed, 1 that one didn't or the run ended early.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import math
import sys
import warnings
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from time import monotonic
from typing import TYPE_CHECKING

from receipt_index.extraction import (
    EXTRACTION_OUTPUT_TOKENS,
    EXTRACTION_PROMPT_VERSION,
    create_extraction_agent,
    extract_metadata,
)
from receipt_index.llm import LLM_REQUEST_TIMEOUT_SECONDS
from receipt_index.models import RawReceipt

if TYPE_CHECKING:
    from receipt_index.extraction import ReceiptAgent

DEFAULT_MODEL = "claude-haiku-5-5"

# The plan's checks.
ORDINARY_MAX_OUTPUT = 5_000  # the 6-item receipt: half the limit
LONGEST_MAX_OUTPUT = 8_000  # the 100-item receipt
# Slower than this, a reading that uses the whole limit outlasts the timeout.
MIN_TOKENS_PER_SECOND = math.ceil(
    EXTRACTION_OUTPUT_TOKENS / LLM_REQUEST_TIMEOUT_SECONDS
)


@dataclass(frozen=True)
class Sample:
    """A made-up receipt, and the items it should come back with."""

    name: str
    text: str
    items: int
    state: str
    # What the stored line totals should add up to.
    total: Decimal


@dataclass(frozen=True)
class Measured:
    name: str
    calls: int
    input_tokens: int
    output_tokens: int
    seconds: float
    items: int
    state: str
    as_expected: bool

    @property
    def speed(self) -> float:
        return self.output_tokens / self.seconds if self.seconds else 0.0


def _item(n: int) -> tuple[str, Decimal]:
    """A distinct made-up line, and its total."""
    quantity, price = n % 4 + 1, Decimal(125 + n * 10) / 100
    total = quantity * price
    line = (
        f"Hex bolt M{n % 9 + 3} x {10 + n} mm, zinc plated   SKU HB-{n:04}"
        f"   Qty {quantity}   @ {price:.2f}   {total:.2f}"
    )
    return line, total


def _receipt(lines: list[str], total: Decimal, *, title: str = "Receipt") -> str:
    return "\n".join(
        [
            "Example Hardware",
            f"{title}   Order EX-1001   15 January 2026",
            "",
            *lines,
            "",
            f"Subtotal {total:.2f}",
            "Tax 2.00",
            f"Total {total + 2:.2f}",
            f"Paid by card ending 1234: {total + 2:.2f}",
        ]
    )


def _purchase(name: str, count: int, *, kept: int | None = None) -> Sample:
    """A receipt of ``count`` items, of which the first ``kept`` are stored."""
    items = [_item(n) for n in range(1, count + 1)]
    kept = count if kept is None else kept
    return Sample(
        name,
        _receipt([line for line, _ in items], sum((t for _, t in items), Decimal())),
        items=kept,
        state="complete" if kept == count else "incomplete",
        total=sum((t for _, t in items[:kept]), Decimal()),
    )


def samples() -> list[Sample]:
    """The six receipts the plan names."""
    two = [_item(1), _item(2)]
    two_total = two[0][1] + two[1][1]
    discount = Decimal("1.50")
    returned = [
        "Returned: Hex bolts M8 x 40 mm   SKU HB-0840   Qty -2   @ 12.49   -24.98",
        "Returned: Wood glue 500 ml   SKU WG-0500   Qty -1   @ 9.00   -9.00",
    ]
    return [
        Sample(
            "no items",
            "Example Hardware\nPayment received, 15 January 2026\n\n"
            "Thank you. We have received your payment of 33.98 by card ending"
            " 1234 for order EX-1001.\nAmount paid: 33.98",
            items=0,
            state="none",
            total=Decimal(0),
        ),
        _purchase("6 items", 6),
        Sample(
            "discount line",
            _receipt(
                [two[0][0], two[1][0], f"Loyalty discount   -{discount}"],
                two_total - discount,
            ),
            items=3,
            state="complete",
            total=two_total - discount,
        ),
        Sample(
            "refund, negatives",
            "\n".join(
                [
                    "Example Hardware",
                    "Refund   Order EX-1001   15 January 2026",
                    "",
                    *returned,
                    "",
                    "Total refund -33.98",
                    "Refunded to card ending 1234: 33.98",
                ]
            ),
            items=2,
            state="complete",
            # Stored as positive amounts, as the receipt's own are.
            total=Decimal("33.98"),
        ),
        _purchase("100 items", 100),
        _purchase("130 items", 130, kept=100),
    ]


def measure(agent: ReceiptAgent, sample: Sample) -> Measured:
    raw = RawReceipt(
        source_id=sample.name,
        source_name="made-up",
        source_type="imap",
        date=datetime(2026, 1, 15, tzinfo=UTC),
        subject="Your receipt from Example Hardware",
        sender="receipts@example.com",
        text_body=sample.text,
    )
    start = monotonic()
    result = extract_metadata(raw, agent=agent)
    seconds = monotonic() - start
    found = result.metadata.item_set()
    total = sum((i.line_total or Decimal(0) for i in found.items), Decimal())
    return Measured(
        name=sample.name,
        calls=result.requests,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        seconds=seconds,
        items=len(found.items),
        state=str(found.state),
        as_expected=(len(found.items), found.state, total)
        == (sample.items, sample.state, sample.total),
    )


def checks(results: list[Measured]) -> list[tuple[str, bool]]:
    """The plan's checks, as ``(what was measured, passed)``."""
    by_name = {r.name: r for r in results}
    six, hundred = by_name["6 items"], by_name["100 items"]
    return [
        (
            f"6 items: {six.output_tokens} output tokens, at most"
            f" {ORDINARY_MAX_OUTPUT}",
            six.output_tokens <= ORDINARY_MAX_OUTPUT,
        ),
        (
            f"100 items: {hundred.output_tokens} output tokens, at most"
            f" {LONGEST_MAX_OUTPUT}, in one call",
            hundred.output_tokens <= LONGEST_MAX_OUTPUT and hundred.calls == 1,
        ),
        # Judged on a long answer: in a short one, the wait for the first
        # token is most of the time.
        (
            # Rounded down, so a speed that fails never prints as the limit.
            f"100 items: {math.floor(hundred.speed * 10) / 10} tokens a second,"
            f" at least {MIN_TOKENS_PER_SECOND}",
            hundred.speed >= MIN_TOKENS_PER_SECOND,
        ),
        (
            "every list came back as expected (count, state and sum)",
            all(r.as_expected for r in results),
        ),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure what reading line items costs, on made-up receipts."
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    model = parser.parse_args(argv).model
    # No library prints a request or a key.
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    # Without a terminal, getpass would show the key as it is typed.
    warnings.simplefilter("error", getpass.GetPassWarning)
    try:
        key = getpass.getpass("Anthropic API key (hidden, used for this run only): ")
    except getpass.GetPassWarning:
        print("The key can't be hidden here: run this in a terminal.")
        return 1
    if not key.strip():
        print("No key given; nothing was read.")
        return 1
    agent = create_extraction_agent(api_key=key.strip(), model=model)

    print(f"model {model}, prompt version {EXTRACTION_PROMPT_VERSION}")
    row = "{:<18} {:>5} {:>7} {:>7} {:>8} {:>6} {:>6}  {:<11} {}"
    print(
        row.format(
            "receipt", "calls", "in", "out", "seconds", "tok/s", "items", "state", "ok"
        )
    )
    results = []
    for sample in samples():
        try:
            found = measure(agent, sample)
        except Exception as exc:
            print(f"{sample.name}: {type(exc).__name__}; stopped")
            return 1
        results.append(found)
        print(
            row.format(
                found.name,
                found.calls,
                found.input_tokens,
                found.output_tokens,
                f"{found.seconds:.1f}",
                f"{found.speed:.0f}",
                found.items,
                found.state,
                "yes" if found.as_expected else "NO",
            )
        )
    print()
    outcome = checks(results)
    for text, passed in outcome:
        print(f"{'pass' if passed else 'FAIL'}  {text}")
    return 0 if all(passed for _, passed in outcome) else 1


if __name__ == "__main__":
    sys.exit(main())
