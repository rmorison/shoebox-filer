#!/usr/bin/env python3
"""Measure what reading line items costs, on made-up receipts with the real model.

An owner step for the line items plan. It makes nine readings of synthetic
receipts through the app's own extraction agent and prints, for each, the
model calls, tokens (and how many were thinking), seconds and output speed.
Under each it prints what came back: how many items were stored and their
state and sum, beside the expected ones; whether the model called its list
complete; how many entries it gave, of what kind of receipt and with how long
names; and what cleaning lost and why, with the first few lost entries. Then
it prints the checks the plan sets.

    uv run python scripts/measure_line_items.py [--model MODEL]

It asks for an Anthropic API key with hidden input, uses it for this run
only, and never prints or saves it. It reads no configuration, no receipt
and no database, and writes no file. It makes 9 model calls, or up to 18 if
receipts have to be read twice, and should cost about three cents.

An error is printed by its type alone, and ends the run. Exit code 0 means
every check passed, 1 that one didn't or the run ended early.
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import math
import sys
import warnings
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from time import monotonic
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ModelResponse, ToolCallPart

from receipt_index.extraction import (
    EXTRACTION_OUTPUT_TOKENS,
    EXTRACTION_PROMPT_VERSION,
    ReceiptAgent,
    ReceiptRun,
    create_extraction_agent,
    extract_metadata,
)
from receipt_index.llm import LLM_REQUEST_TIMEOUT_SECONDS
from receipt_index.models import MAX_LINE_ITEMS, RawReceipt, clean_line_items

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_MODEL = "claude-haiku-5-5"

# The plan's checks.
ORDINARY_MAX_OUTPUT = 5_000  # the 6-item receipt
# 100 items. Short names may use 60% of the limit, since long ones need the
# rest; long names 80%.
SHORT_NAMES_MAX_OUTPUT = EXTRACTION_OUTPUT_TOKENS * 60 // 100
LONG_NAMES_MAX_OUTPUT = EXTRACTION_OUTPUT_TOKENS * 80 // 100
# Slower than this, a reading that uses the whole limit outlasts the timeout.
MIN_TOKENS_PER_SECOND = math.ceil(
    EXTRACTION_OUTPUT_TOKENS / LLM_REQUEST_TIMEOUT_SECONDS
)

SIX = "6 items"
HUNDRED = "100 items"
LONG_NAMES = "100 long names"

# How many of the entries cleaning lost are printed, how much of each, and how
# much of its description, so that a long name doesn't hide the prices.
_SHOWN_LOST = 3
_SHOWN_CHARS = 200
_SHOWN_NAME = 60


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
class Answer:
    """What the model itself said about the items, before any cleaning."""

    # None when no whole answer asked for items (it was cut off).
    entries: int | None
    # line_items_complete as given: True, False, or None when missing.
    complete: object = None
    kind: object = None
    # The average length of the descriptions given: a model that shortens long
    # names hasn't tested the room for them.
    name_length: int = 0
    # Whether an invalid answer came first, so the model was asked again.
    asked_again: bool = False
    # What cleaning lost: (reason, the entry as given).
    lost: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Measured:
    sample: Sample
    calls: int
    input_tokens: int
    output_tokens: int
    # Over every call. None when the API didn't say, or said 0: the library
    # drops a zero.
    thinking_tokens: int | None
    seconds: float
    items: int
    state: str
    total: Decimal
    answer: Answer

    @property
    def name(self) -> str:
        return self.sample.name

    @property
    def as_expected(self) -> bool:
        return (self.items, self.state, self.total) == (
            self.sample.items,
            self.sample.state,
            self.sample.total,
        )

    @property
    def speed(self) -> float:
        return self.output_tokens / self.seconds if self.seconds else 0.0


def _item(n: int, *, name: str = "") -> tuple[str, Decimal]:
    """A distinct made-up line, and its total. ``name`` makes it longer."""
    quantity, price = n % 4 + 1, Decimal(125 + n * 10) / 100
    total = quantity * price
    line = (
        f"Hex bolt M{n % 9 + 3} x {10 + n} mm, zinc plated{name}   SKU HB-{n:04}"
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


# Makes an item's name about 170 characters long, as shops often print them.
_LONG_NAME = (
    ", full thread hexagon head machine screw, steel grade 8.8, for wood, metal"
    " and masonry fixings, with matching nuts and washers, resealable bag"
)


def _purchase(
    name: str, count: int, *, kept: int | None = None, longer: str = ""
) -> Sample:
    """A receipt of ``count`` items, of which the first ``kept`` are stored."""
    items = [_item(n, name=longer) for n in range(1, count + 1)]
    kept = count if kept is None else kept
    return Sample(
        name,
        _receipt([line for line, _ in items], sum((t for _, t in items), Decimal())),
        items=kept,
        state="complete" if kept == count else "incomplete",
        total=sum((t for _, t in items[:kept]), Decimal()),
    )


def samples() -> list[Sample]:
    """The receipts the plan names, with the 100-item one read three times:
    one reading of it differs from the next."""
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
        _purchase(SIX, 6),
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
        *[_purchase(HUNDRED, 100)] * 3,
        _purchase(LONG_NAMES, 100, longer=_LONG_NAME),
        _purchase("130 items", 130, kept=100),
    ]


class _Recorder(ReceiptAgent):
    """The app's agent, keeping what the app itself doesn't."""

    def __init__(self, agent: ReceiptAgent) -> None:
        self._agent = agent
        self.answer = Answer(None)
        self.thinking_tokens: int | None = None

    def run_sync(self, message: Any) -> ReceiptRun:
        run = self._agent.run_sync(message)
        self.answer = _answer(run.messages)
        self.thinking_tokens = run.usage.details.get("thinking_tokens")
        return run


def _answer(messages: Sequence[Any]) -> Answer:
    """The last answer to the request that asks for items. There are no
    messages when it was cut off."""
    replies = [m for m in messages if isinstance(m, ModelResponse)]
    if not replies:
        return Answer(None)
    last = replies[-1]
    # An older model answers through a tool call, maybe with prose beside it.
    tools = [part for part in last.parts if isinstance(part, ToolCallPart)]
    given = tools[0].args_as_dict() if tools else json.loads(last.text or "{}")
    entries = given.get("line_items")
    said: dict[str, Any] = {
        "complete": given.get("line_items_complete"),
        "kind": given.get("kind"),
        "asked_again": len(replies) > 1,
    }
    if not isinstance(entries, list):
        return Answer(0, lost=(("not a list", ""),), **said)
    lost, kept = [], 0
    for entry in entries:
        # One at a time, through the app's own cleaning.
        items, damaged = clean_line_items([entry])
        if kept == MAX_LINE_ITEMS:
            reason = f"past {MAX_LINE_ITEMS}"
        elif not items:
            reason = "no description"
        elif damaged:
            reason = "unreadable price"
        else:
            reason = ""
        if reason:
            lost.append((reason, _shown(entry)))
        if items and kept < MAX_LINE_ITEMS:
            kept += 1
    names = [len(str(e.get("description"))) for e in entries if isinstance(e, dict)]
    return Answer(
        len(entries),
        name_length=round(sum(names) / len(names)) if names else 0,
        lost=tuple(lost),
        **said,
    )


def _shown(entry: object) -> str:
    """A lost entry as printed: its name is cut first, then the whole."""
    if isinstance(entry, dict) and isinstance(entry.get("description"), str):
        entry = {**entry, "description": entry["description"][:_SHOWN_NAME]}
    return json.dumps(entry)[:_SHOWN_CHARS]


def measure(agent: ReceiptAgent, sample: Sample) -> Measured:
    recorder = _Recorder(agent)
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
    result = extract_metadata(raw, agent=recorder)
    seconds = monotonic() - start
    found = result.metadata.item_set()
    total = sum((i.line_total or Decimal(0) for i in found.items), Decimal())
    return Measured(
        sample=sample,
        calls=result.requests,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        thinking_tokens=recorder.thinking_tokens,
        seconds=seconds,
        items=len(found.items),
        state=str(found.state),
        total=total,
        answer=recorder.answer,
    )


def describe(found: Measured) -> list[str]:
    """What came back, beside what was expected."""
    sample, answer = found.sample, found.answer
    lines = [
        f"stored {found.items} items, {found.state}, sum {found.total};"
        f" expected {sample.items}, {sample.state}, {sample.total}:"
        f" {'ok' if found.as_expected else 'NOT AS EXPECTED'}"
    ]
    if answer.entries is None:
        return [*lines, "the model's answer was cut off at the output limit"]
    said = "missing"
    if isinstance(answer.complete, bool):
        said = "yes" if answer.complete else "no"
    reasons = Counter(reason for reason, _ in answer.lost)
    lost = ", ".join(f"{n} {reason}" for reason, n in reasons.items()) or "nothing"
    lines.append(
        f"the model read a {answer.kind or 'purchase (by default)'}, with names of"
        f" {answer.name_length} characters on average"
    )
    if answer.asked_again:
        lines.append("its first answer was invalid, so it was asked again")
    lines.append(
        f"the model gave {answer.entries} entries, complete: {said};"
        f" cleaning lost: {lost}"
    )
    lines += [f"  {reason}: {entry}" for reason, entry in answer.lost[:_SHOWN_LOST]]
    return lines


def checks(results: list[Measured]) -> list[tuple[str, bool]]:
    """The plan's checks, as ``(what was measured, passed)``. Each holds only
    if every reading it names passes."""

    def named(*names: str) -> list[Measured]:
        return [r for r in results if r.name in names]

    six, short, long = named(SIX), named(HUNDRED), named(LONG_NAMES)
    # Judged on long answers: in a short one, the wait for the first token is
    # most of the time.
    slowest = min(r.speed for r in named(HUNDRED, LONG_NAMES))
    return [
        (
            f"{SIX}: {_most(six)} output tokens, at most {ORDINARY_MAX_OUTPUT}",
            _most(six) <= ORDINARY_MAX_OUTPUT,
        ),
        *(
            (
                f"{name}: {_most(read)} output tokens, at most {limit}, in one call",
                _most(read) <= limit and all(r.calls == 1 for r in read),
            )
            for name, read, limit in (
                (HUNDRED, short, SHORT_NAMES_MAX_OUTPUT),
                (LONG_NAMES, long, LONG_NAMES_MAX_OUTPUT),
            )
        ),
        (
            # Rounded down, so a speed that fails never prints as the limit.
            f"100-item receipts: {math.floor(slowest * 10) / 10} tokens a second"
            f" at the slowest, at least {MIN_TOKENS_PER_SECOND}",
            slowest >= MIN_TOKENS_PER_SECOND,
        ),
        (
            "every list came back as expected (count, state and sum)",
            all(r.as_expected for r in results),
        ),
    ]


def _most(results: list[Measured]) -> int:
    return max(r.output_tokens for r in results)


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
    row = "{:<18} {:>5} {:>7} {:>7} {:>9} {:>8} {:>6}"
    print(row.format("receipt", "calls", "in", "out", "thinking", "seconds", "tok/s"))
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
                "0 or ?" if found.thinking_tokens is None else found.thinking_tokens,
                f"{found.seconds:.1f}",
                f"{found.speed:.0f}",
            )
        )
        for line in describe(found):
            print(f"    {line}")
    print()
    outcome = checks(results)
    for text, passed in outcome:
        print(f"{'pass' if passed else 'FAIL'}  {text}")
    return 0 if all(passed for _, passed in outcome) else 1


if __name__ == "__main__":
    sys.exit(main())
