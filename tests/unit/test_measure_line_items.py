"""The line item measurement (scripts/measure_line_items.py).

The operator runs it once against the real model. Here it runs against the
stub API: that it makes the app's own requests, judges the answers by the
plan's checks, and never prints the key.
"""

from __future__ import annotations

import importlib.util
import sys
import warnings
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

if TYPE_CHECKING:
    from types import ModuleType

    from .conftest import StubAnthropic

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "measure_line_items.py"
_KEY = "stub-key-typed-in"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("measure_line_items", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Dataclasses look their module up by name.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


script = _load()


def _answer(items: list[dict[str, str]], **kw: Any) -> dict[str, Any]:
    return {
        "vendor": "Example Hardware",
        "amount": "33.98",
        "date": "2026-01-15",
        "confidence": 0.95,
        "field_confidence": {
            "vendor": 0.9,
            "amount": 0.9,
            "paid_amount": 0.9,
            "date": 0.9,
        },
        "line_items": items,
        "line_items_complete": True,
        **kw,
    }


def _line(total: Any, description: str = "Hex bolts") -> dict[str, str]:
    return {
        "description": description,
        "quantity": "",
        "unit_price": "",
        "line_total": str(total),
        "sku": "",
    }


def _purchase(count: int, **kw: Any) -> dict[str, Any]:
    return _answer([_line(script._item(n)[1]) for n in range(1, count + 1)], **kw)


def _good_answers() -> list[dict[str, Any]]:
    two = [_line(script._item(1)[1]), _line(script._item(2)[1])]
    return [
        _answer([]),
        _purchase(6),
        _answer([*two, _line("-1.50")]),
        _answer([_line("-24.98"), _line("-9.00")], kind="refund"),
        _purchase(100),
        _purchase(100),
        _purchase(100),
        _purchase(100),
        # Asked for 110 at most, so it gives more than are kept.
        _purchase(110, line_items_complete=False),
    ]


@pytest.fixture(autouse=True)
def _typed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("getpass.getpass", lambda _: _KEY)
    # main turns logging off for the process it normally owns.
    monkeypatch.setattr("logging.disable", lambda _: None)


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stub reports 45 tokens a reply: a quarter second is 180 a second."""
    clock = iter(n / 4 for n in range(100))
    monkeypatch.setattr(script, "monotonic", lambda: next(clock))


def test_every_check_passes(
    stub_api: StubAnthropic, fast: None, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_api.turns = [(a, None) for a in _good_answers()]
    assert script.main([]) == 0
    out = capsys.readouterr().out
    assert len(stub_api.requests) == 9
    assert {r["model"] for r in stub_api.requests} == {"claude-haiku-5-5"}
    assert set(stub_api.api_keys) == {_KEY}
    assert _KEY not in out
    assert out.count("pass  ") == 5 and "FAIL" not in out
    # The last receipt lists 130 items in the request.
    assert "HB-0130" in str(stub_api.requests[-1]["messages"])
    assert out.count(": ok\n") == 9
    assert "the model gave 100 entries, complete: yes; cleaning lost: nothing" in out
    assert "the model gave 110 entries, complete: no; cleaning lost: 10 past 100" in out


def test_the_names_it_calls_long_are() -> None:
    long = next(s for s in script.samples() if s.name == script.LONG_NAMES)
    names = [x.split("   SKU")[0] for x in long.text.splitlines() if "SKU" in x]
    assert len(names) == 100
    assert all(165 <= len(n) <= 180 for n in names)
    # The same items otherwise, so the two differ by their names alone.
    short = next(s for s in script.samples() if s.name == script.HUNDRED)
    assert (long.items, long.state, long.total) == (
        short.items,
        short.state,
        short.total,
    )


@pytest.mark.parametrize(
    ("receipt", "wrong"),
    [
        pytest.param(1, _answer([]), id="count"),
        pytest.param(1, _purchase(6, line_items_complete=False), id="state"),
        pytest.param(1, _answer([_line("1.00")] * 6), id="prices"),
        pytest.param(
            3, _answer([_line("-24.98"), _line("-9.00")]), id="refund-read-as-purchase"
        ),
    ],
)
def test_an_unexpected_list_fails(
    stub_api: StubAnthropic,
    fast: None,
    capsys: pytest.CaptureFixture[str],
    receipt: int,
    wrong: dict[str, Any],
) -> None:
    answers = _good_answers()
    answers[receipt] = wrong
    stub_api.turns = [(a, None) for a in answers]
    assert script.main([]) == 1
    out = capsys.readouterr().out
    assert out.count("FAIL  ") == 1
    assert "FAIL  every list came back as expected" in out


_HUNDRED = 4  # the first reading of the 100-item receipt


@pytest.mark.parametrize(
    ("wrong", "says"),
    [
        pytest.param(
            _purchase(100, line_items_complete=False),
            "the model gave 100 entries, complete: no; cleaning lost: nothing",
            id="the-model-said-no",
        ),
        pytest.param(
            {k: v for k, v in _purchase(100).items() if k != "line_items_complete"},
            "the model gave 100 entries, complete: missing; cleaning lost: nothing",
            id="the-model-did-not-say",
        ),
        pytest.param(
            _answer([*_purchase(100)["line_items"], _line("2.00", "Tax")]),
            "the model gave 101 entries, complete: yes; cleaning lost: 1 past 100\n"
            '      past 100: {"description": "Tax"',
            id="one-too-many",
        ),
        pytest.param(
            _answer([_line("2.00 each"), *_purchase(100)["line_items"][1:]]),
            "the model gave 100 entries, complete: yes;"
            " cleaning lost: 1 unreadable price\n"
            '      unreadable price: {"description": "Hex bolts"',
            id="a-price-it-cannot-read",
        ),
        pytest.param(
            _answer([_line("2.00", " "), *_purchase(100)["line_items"]]),
            "the model gave 101 entries, complete: yes;"
            " cleaning lost: 1 no description\n"
            '      no description: {"description": " "',
            id="no-description",
        ),
    ],
)
def test_it_says_why_a_list_is_incomplete(
    stub_api: StubAnthropic,
    fast: None,
    capsys: pytest.CaptureFixture[str],
    wrong: dict[str, Any],
    says: str,
) -> None:
    answers = _good_answers()
    answers[_HUNDRED] = wrong
    stub_api.turns = [(a, None) for a in answers]
    assert script.main([]) == 1
    out = capsys.readouterr().out
    assert "stored 100 items, incomplete, sum " in out
    assert "expected 100, complete, 1572.50: NOT AS EXPECTED" in out
    assert says in out


def test_only_the_first_three_lost_entries_are_shown_and_cut(
    stub_api: StubAnthropic, fast: None, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = _good_answers()
    answers[_HUNDRED] = _answer(
        [*_purchase(100)["line_items"], *[_line("9" * 5_000, "x" * 5_000)] * 8]
    )
    stub_api.turns = [(a, None) for a in answers]
    assert script.main([]) == 1
    out = capsys.readouterr().out
    assert "cleaning lost: 8 past 100" in out
    shown = [
        x for x in out.splitlines() if x.startswith("      past 100: ") and "xx" in x
    ]
    assert len(shown) == 3
    assert all(len(x) == len("      past 100: ") + 200 for x in shown)
    assert all(x.count("x") == 60 for x in shown)


def test_a_long_name_does_not_hide_the_price_it_could_not_read(
    stub_api: StubAnthropic, fast: None, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = _good_answers()
    long = answers[_HUNDRED]["line_items"][1:]
    answers[_HUNDRED] = _answer([_line("2.00 each", "x" * 175), *long])
    stub_api.turns = [(a, None) for a in answers]
    assert script.main([]) == 1
    assert '"line_total": "2.00 each"' in capsys.readouterr().out


def test_it_names_the_kind_the_model_read(
    stub_api: StubAnthropic, fast: None, capsys: pytest.CaptureFixture[str]
) -> None:
    # A statement's items are dropped, though cleaning lost nothing.
    answers = _good_answers()
    answers[_HUNDRED] = _purchase(100, kind="statement")
    stub_api.turns = [(a, None) for a in answers]
    assert script.main([]) == 1
    out = capsys.readouterr().out
    assert "stored 0 items, none, sum 0; expected 100" in out
    assert "the model read a statement, with names of 9 characters on average" in out


def test_an_invalid_first_answer_is_named(
    stub_api: StubAnthropic, fast: None, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _good_answers()
    stub_api.thinking_tokens = 30
    stub_api.turns = [
        *[(a, None) for a in good[:_HUNDRED]],
        ({k: v for k, v in good[_HUNDRED].items() if k != "vendor"}, None),
        *[(a, None) for a in good[_HUNDRED:]],
    ]
    assert script.main([]) == 1
    out = capsys.readouterr().out
    assert out.count("its first answer was invalid, so it was asked again") == 1
    assert "cut off" not in out
    assert "FAIL  100 items: 90 output tokens, at most 12000, in one call" in out
    (again,) = (x for x in out.splitlines() if x.split()[2:3] == ["2"])
    # Both calls' thinking is counted.
    assert again.split()[2:6] == ["2", "642", "90", "60"]


def test_prose_beside_a_tool_call_is_ignored() -> None:
    call = ToolCallPart("final_result", {"line_items": [], "kind": "purchase"})
    answer = script._answer([ModelResponse([TextPart("Here it is."), call])])
    assert (answer.entries, answer.kind) == (0, "purchase")


def test_an_older_models_answer_is_read(
    stub_api: StubAnthropic, fast: None, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_api.turns = [(a, None) for a in _good_answers()]
    assert script.main(["--model", "claude-haiku-4-5"]) == 0
    out = capsys.readouterr().out
    assert stub_api.requests[0]["tools"]
    assert "not a list" not in out
    assert out.count("the model gave 100 entries, complete: yes") == 4


def test_a_cut_off_answer_is_named(
    stub_api: StubAnthropic, fast: None, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _good_answers()
    no_items = {k: v for k, v in good[0].items() if not k.startswith("line_items")}
    stub_api.turns = [
        *[(a, None) for a in good[:_HUNDRED]],
        (good[_HUNDRED], "max_tokens"),
        (no_items, None),
        *[(a, None) for a in good[_HUNDRED + 1 :]],
    ]
    assert script.main([]) == 1
    out = capsys.readouterr().out
    assert len(stub_api.requests) == 10
    assert "stored 0 items, incomplete, sum 0; expected 100" in out
    assert out.count("the model's answer was cut off at the output limit") == 1
    assert "FAIL  100 items: 90 output tokens, at most 12000, in one call" in out


@pytest.mark.parametrize(("told", "shown"), [(30, "30"), (None, "0 or ?")])
def test_thinking_tokens(
    stub_api: StubAnthropic,
    fast: None,
    capsys: pytest.CaptureFixture[str],
    told: int | None,
    shown: str,
) -> None:
    stub_api.thinking_tokens = told
    stub_api.turns = [(a, None) for a in _good_answers()]
    assert script.main([]) == 0
    first = next(
        x for x in capsys.readouterr().out.splitlines() if x.startswith("no items")
    )
    # The calls, tokens in and out, thinking, seconds and tokens a second.
    assert first.split()[2:] == ["1", "321", "45", *shown.split(), "0.2", "180"]


def _measured(
    name: str, output_tokens: int, seconds: float = 10.0, calls: int = 1
) -> Any:
    sample = script.Sample(name, "", 1, "complete", Decimal(1))
    return script.Measured(
        sample,
        calls,
        1,
        output_tokens,
        None,
        seconds,
        1,
        "complete",
        Decimal(1),
        script.Answer(1, True),
    )


_OK = {"6 items": [(5_000,)], "100 items": [(12_000,)] * 3}
_OK["100 long names"] = [(16_000,)]


@pytest.mark.parametrize(
    ("name", "reading", "passed"),
    [
        ("6 items", (5_000,), [True, True, True, True, True]),
        ("6 items", (5_001,), [False, True, True, True, True]),
        ("100 items", (12_001,), [True, False, True, True, True]),
        ("100 items", (9_000, 10.0, 2), [True, False, True, True, True]),
        ("100 long names", (16_001,), [True, True, False, True, True]),
        ("100 long names", (9_000, 10.0, 2), [True, True, False, True, True]),
        ("100 items", (11_200, 100.0), [True, True, True, True, True]),
        ("100 items", (11_190, 100.0), [True, True, True, False, True]),
        ("100 long names", (11_190, 100.0), [True, True, True, False, True]),
    ],
)
def test_the_plans_limits(
    name: str, reading: tuple[Any, ...], passed: list[bool]
) -> None:
    # One reading of a receipt is enough to fail its check, whichever it is.
    for at in range(len(_OK[name])):
        readings = {k: list(v) for k, v in _OK.items()}
        readings[name][at] = reading
        results = [_measured(k, *r) for k, v in readings.items() for r in v]
        assert [ok for _, ok in script.checks(results)] == passed


def test_an_error_is_named_by_type_and_ends_the_run(
    stub_api: StubAnthropic, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_api.reply = "refusal"
    stub_api.refusal_explanation = "PRIVATE"
    assert script.main([]) == 1
    captured = capsys.readouterr()
    assert "no items: ExtractionRefusedError; stopped" in captured.out
    assert "PRIVATE" not in captured.out + captured.err
    assert len(stub_api.requests) == 1


def test_a_key_that_would_show_is_not_asked_for(
    stub_api: StubAnthropic,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def visible(_: str) -> str:
        warnings.warn("Can not control echo", script.getpass.GetPassWarning, 1)
        return _KEY

    monkeypatch.setattr("getpass.getpass", visible)
    with warnings.catch_warnings():
        assert script.main([]) == 1
    assert "run this in a terminal" in capsys.readouterr().out
    assert stub_api.requests == []


def test_no_key_reads_nothing(
    stub_api: StubAnthropic, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("getpass.getpass", lambda _: "  ")
    assert script.main([]) == 1
    assert stub_api.requests == []


def test_a_failing_speed_never_prints_as_the_limit() -> None:
    results = [
        _measured("6 items", 900),
        _measured("100 items", 11_196, 100.0),
        _measured("100 long names", 14_000),
    ]
    text, passed = script.checks(results)[3]
    assert passed is False
    assert text == (
        "100-item receipts: 111.9 tokens a second at the slowest, at least 112"
    )
