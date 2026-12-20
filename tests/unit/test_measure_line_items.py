"""The line item measurement (scripts/measure_line_items.py).

The operator runs it once against the real model. Here it runs against the
stub API: that it makes the app's own requests, judges the answers by the
plan's checks, and never prints the key.
"""

from __future__ import annotations

import importlib.util
import sys
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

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


def _line(total: Any) -> dict[str, str]:
    return {
        "description": "Hex bolts",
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
        _purchase(100, line_items_complete=False),
    ]


@pytest.fixture(autouse=True)
def _typed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("getpass.getpass", lambda _: _KEY)
    # main turns logging off for the process it normally owns.
    monkeypatch.setattr("logging.disable", lambda _: None)


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stub reports 45 tokens a reply: half a second is 90 a second."""
    clock = iter(n / 2 for n in range(100))
    monkeypatch.setattr(script, "monotonic", lambda: next(clock))


def test_every_check_passes(
    stub_api: StubAnthropic, fast: None, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_api.turns = [(a, None) for a in _good_answers()]
    assert script.main([]) == 0
    out = capsys.readouterr().out
    assert len(stub_api.requests) == 6
    assert {r["model"] for r in stub_api.requests} == {"claude-haiku-5-5"}
    assert set(stub_api.api_keys) == {_KEY}
    assert _KEY not in out
    assert out.count("pass  ") == 4 and "FAIL" not in out
    # The last receipt lists 130 items in the request.
    assert "HB-0130" in str(stub_api.requests[-1]["messages"])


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


def _measured(name: str, output_tokens: int, seconds: float, calls: int = 1) -> Any:
    return script.Measured(name, calls, 1, output_tokens, seconds, 1, "complete", True)


@pytest.mark.parametrize(
    ("six", "hundred", "passed"),
    [
        ((5_000, 10.0), (8_000, 100.0), [True, True, True, True]),
        ((5_001, 10.0), (8_000, 100.0), [False, True, True, True]),
        ((900, 10.0), (8_001, 100.0), [True, False, True, True]),
        ((900, 10.0), (6_000, 100.0, 2), [True, False, True, True]),
        ((900, 10.0), (5_580, 100.0), [True, True, False, True]),
        ((900, 10.0), (5_600, 100.0), [True, True, True, True]),
    ],
)
def test_the_plans_limits(
    six: tuple[Any, ...], hundred: tuple[Any, ...], passed: list[bool]
) -> None:
    results = [_measured("6 items", *six), _measured("100 items", *hundred)]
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
    results = [_measured("6 items", 900, 10.0), _measured("100 items", 5_596, 100.0)]
    text, passed = script.checks(results)[2]
    assert (text, passed) == ("100 items: 55.9 tokens a second, at least 56", False)
