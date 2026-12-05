"""Pairs whose stored history misses a recent split or dividend (eodhd/readjust.py)."""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pandas as pd
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (_REPO_ROOT, _REPO_ROOT / "eodhd"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli  # type: ignore  # noqa: E402
import eodhd_datasets as reg  # type: ignore  # noqa: E402
import readjust  # type: ignore  # noqa: E402

duckdb = pytest.importorskip("duckdb")

DAYS = pd.bdate_range("2026-11-10", periods=6)  # 10, 11, 12, 13, 16, 17 Nov
EX = DAYS[4]  # Monday 16 Nov


def _bars(ticker: str, closes: list[float], adjusted: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ticker": ticker,
            "exchange": "US",
            "date": DAYS[: len(closes)],
            "close": closes,
            "adjusted_close": adjusted,
        }
    )


def _event(ticker: str, split_ratio: float | None = None, when=EX) -> dict:
    return {
        "ticker": ticker,
        "exchange": "US",
        "ex_date": when,
        "split_ratio": float("nan") if split_ratio is None else split_ratio,
    }


def _judge(bars: list[pd.DataFrame], events: list[dict]) -> dict[str, bool]:
    judged = readjust.judge(pd.DataFrame(events), pd.concat(bars))
    return dict(zip(judged["ticker"], judged["stale"]))


def test_a_dividend_the_bulk_appended_over_is_stale_a_refetched_one_is_not() -> None:
    # Bulk-appended bars carry adjusted == close each day: the ratio never steps.
    appended = _bars("MSFT", [508.0, 506.0, 510.0, 509.0, 498.3, 500.0], [508.0, 506.0, 510.0, 509.0, 498.3, 500.0])
    # The vendor's own history scales every bar before the ex-date.
    refetched = _bars("SPY", [757.0, 754.0, 762.0, 761.0, 761.7, 763.0], [755.1, 752.1, 760.1, 759.1, 761.7, 763.0])
    out = _judge([appended, refetched], [_event("MSFT"), _event("SPY")])
    assert out == {"MSFT": True, "SPY": False}


def test_a_dividend_the_vendor_adjusted_a_few_bars_early_is_not_stale() -> None:
    # EODHD steps MANI's 2026-09-24 dividend between 09-18 and 09-21 (3 bars early).
    early = _bars("MANI", [26.19, 26.245, 26.27, 26.23, 25.78, 25.77], [25.756, 26.245, 26.27, 26.23, 25.78, 25.77])
    # A flat ratio over the 4 bars before the ex-date and on it: still stale.
    too_early = pd.DataFrame(
        {
            "ticker": "OLDS",
            "exchange": "US",
            "date": pd.bdate_range("2026-11-02", periods=11),
            "close": [26.0] * 10 + [25.6],
            "adjusted_close": [25.6] + [26.0] * 9 + [25.6],
        }
    )
    out = _judge([early, too_early], [_event("MANI"), _event("OLDS")])
    assert out == {"MANI": False, "OLDS": True}


def test_a_big_split_is_judged_by_the_adjusted_move_not_the_ratio() -> None:
    # RIME: 1:10 reverse split, history not re-scaled -> adjusted jumps 10.6x.
    stale = _bars("RIME", [0.06, 0.05, 0.05, 0.05, 0.53, 0.40], [0.06, 0.05, 0.05, 0.05, 0.53, 0.40])
    # A re-fetched EODHD history is split-adjusted in close as well: the ratio
    # stays flat although the series is right, so the ratio rule would misfire.
    refetched = _bars("CRIS", [0.60, 0.50, 0.50, 0.50, 0.53, 0.40], [0.60, 0.50, 0.50, 0.50, 0.53, 0.40])
    # Forward 4:1 split adjusted in adjusted_close only (raw close drops 4x).
    forward_ok = _bars("SNDK", [400.0, 404.0, 402.0, 400.0, 101.0, 102.0], [100.0, 101.0, 100.5, 100.0, 101.0, 102.0])
    forward_stale = _bars("EMBJ", [40.0, 40.4, 40.2, 40.0, 10.1, 10.2], [40.0, 40.4, 40.2, 40.0, 10.1, 10.2])
    out = _judge(
        [stale, refetched, forward_ok, forward_stale],
        [_event("RIME", 0.1), _event("CRIS", 0.1), _event("SNDK", 4.0), _event("EMBJ", 4.0)],
    )
    assert out == {"RIME": True, "CRIS": False, "SNDK": False, "EMBJ": True}


def test_a_small_split_is_judged_like_a_dividend() -> None:
    # A 5% stock dividend (split_ratio 1.05) is inside the noise of a day's move.
    flat = _bars("LARK", [32.0, 32.1, 32.0, 31.9, 30.7, 30.8], [32.0, 32.1, 32.0, 31.9, 30.7, 30.8])
    stepped = _bars("CBSH", [56.0, 56.1, 56.0, 55.9, 53.5, 53.6], [53.3, 53.4, 53.3, 53.2, 53.5, 53.6])
    out = _judge([flat, stepped], [_event("LARK", 1.05), _event("CBSH", 1.05)])
    assert out == {"LARK": True, "CBSH": False}


def test_an_ex_date_without_a_bar_or_a_bar_before_it_is_not_judged() -> None:
    bars = _bars("AAA", [10.0, 10.0, 10.0, 10.0], [10.0, 10.0, 10.0, 10.0])  # ends 13 Nov
    events = [
        _event("AAA"),  # 16 Nov: not stored yet (future ex-date, or not traded)
        _event("AAA", when=DAYS[0]),  # the first stored bar: nothing before it
    ]
    assert readjust.judge(pd.DataFrame(events), bars).empty


def test_a_name_that_did_not_trade_on_the_ex_date_is_judged_on_its_next_bar() -> None:
    # No bar on Monday 16 Nov; the next bar (17 Nov) must show the step.
    days = [DAYS[0], DAYS[1], DAYS[2], DAYS[3], DAYS[5]]
    appended = pd.DataFrame(
        {"ticker": "ILLQ", "exchange": "US", "date": days, "close": [20.0] * 4 + [19.8], "adjusted_close": [20.0] * 4 + [19.8]}
    )
    refetched = pd.DataFrame(
        {"ticker": "OKAY", "exchange": "US", "date": days, "close": [20.0] * 4 + [19.8], "adjusted_close": [19.8] * 4 + [19.8]}
    )
    out = _judge([appended, refetched], [_event("ILLQ"), _event("OKAY")])
    assert out == {"ILLQ": True, "OKAY": False}


def test_stale_pairs_are_listed_once_oldest_ex_date_first() -> None:
    judged = pd.DataFrame(
        {
            "ticker": ["B", "A", "B", "C"],
            "exchange": ["US", "LSE", "US", "US"],
            "ex_date": pd.to_datetime(["2026-11-17", "2026-11-18", "2026-11-12", "2026-11-11"]),
            "stale": [True, True, True, False],
        }
    )
    assert readjust.stale_pairs(judged) == ["B.US", "A.LSE"]
    assert readjust.stale_pairs(judged, limit=1) == ["B.US"]


def test_find_stale_reads_the_lane_files_and_folds_a_days_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prices = pd.concat(
        [
            _bars("MSFT", [508.0, 506.0, 510.0, 509.0, 498.3, 500.0], [508.0, 506.0, 510.0, 509.0, 498.3, 500.0]),
            _bars("SNDK", [400.0, 404.0, 402.0, 400.0, 101.0, 102.0], [100.0, 101.0, 100.5, 100.0, 101.0, 102.0]),
        ]
    )
    prices["date"] = prices["date"].dt.strftime("%Y-%m-%d")
    prices.to_parquet(tmp_path / "prices.parquet")
    pd.DataFrame(
        {
            "ticker": ["MSFT", "SNDK", "OLD"],
            "exchange": "US",
            "ex_date": [EX.date().isoformat(), EX.date().isoformat(), "2026-01-02"],
            "dividend": [0.91, 0.10, 0.5],
            "unadjusted_dividend": [0.91, 0.10, 0.5],
        }
    ).to_parquet(tmp_path / "dividends.parquet")
    # SNDK splits 4:1 and pays on the same day: the split's rule decides.
    pd.DataFrame(
        {"ticker": ["SNDK"], "exchange": ["US"], "ex_date": [EX.date().isoformat()], "split_ratio": [4.0]}
    ).to_parquet(tmp_path / "splits.parquet")
    files = {"prices": "prices.parquet", "dividends": "dividends.parquet", "splits": "splits.parquet"}
    monkeypatch.setattr(readjust, "_output", lambda lane, kind: tmp_path / files[kind])

    con = duckdb.connect()
    judged = readjust.find_stale(con, "us_common", as_of=dt.date(2026, 11, 18), days=10)
    assert set(judged["lane"]) == {"us_common"}
    assert dict(zip(judged["ticker"], judged["rule"])) == {"MSFT": "ratio_flat", "SNDK": "split_move"}
    assert readjust.stale_pairs(judged) == ["MSFT.US"]  # OLD is outside the window


def test_eligible_lanes_have_prices_and_events() -> None:
    from scheduler.commands import EODHD_READJUST_LANES

    lanes = readjust.eligible_lanes()
    assert set(lanes) == EODHD_READJUST_LANES  # the scheduler admits the same lanes
    assert "intraday" not in lanes and "news" not in lanes


def test_scheduler_admits_readjust_with_an_exclusive_eodhd_root(tmp_path: Path) -> None:
    from scheduler.commands import (
        CommandValidationError,
        ValidationContext,
        default_registry,
    )

    data = tmp_path / "data"
    data.mkdir()
    config = tmp_path / "datacli.toml"
    config.write_text(f'[eodhd]\ndata_root = "{data.as_posix()}"\n', encoding="utf-8")
    context = ValidationContext.current(_REPO_ROOT, Path(sys.executable), config, environment={})
    registry = default_registry()
    validated = registry.validate("eodhd", "readjust", ["us_common", "--days", "10", "--run"], context)
    modes = {c.resource_id: c.mode for c in validated.spec.resources}
    root_claims = [m for rid, m in modes.items() if "data" in rid and "toml" not in rid]
    assert root_claims == ["exclusive"]
    for bad in (["--days", "0", "--run"], ["nolane", "--run"], ["index_ref", "--run"], ["--limit", "x", "--run"]):
        with pytest.raises(CommandValidationError):
            registry.validate("eodhd", "readjust", bad, context)
    with pytest.raises(CommandValidationError):
        registry.validate("eodhd", "readjust", ["--days", "10"], context)  # needs --run


# --- pinned pairs: kept history, adjusted here ---------------------------------


def test_the_repo_pin_list_loads_and_names_lanes_readjust_checks() -> None:
    pins = readjust.load_pins()
    assert {p.spec for p in pins} >= {"HR.US", "ADEA.US", "CMRE.US"}
    assert all(p.lane in readjust.eligible_lanes() and p.reason for p in pins)


@pytest.mark.parametrize(
    "entry, message",
    [
        ('pair = "HR"\nlane = "us_common"\nadjust_from = 2026-09-01\nreason = "x"', "TICKER.EXCHANGE"),
        ('pair = "HR.US"\nlane = "intraday"\nadjust_from = 2026-09-01\nreason = "x"', "lane"),
        ('pair = "HR.US"\nlane = "us_common"\nadjust_from = "soon"\nreason = "x"', "adjust_from"),
        ('pair = "HR.US"\nlane = "us_common"\nadjust_from = 2026-09-01', "reason"),
    ],
)
def test_a_malformed_pin_is_refused(tmp_path: Path, entry: str, message: str) -> None:
    path = tmp_path / "pins.toml"
    path.write_text("[[pin]]\n" + entry + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        readjust.load_pins(path)


def test_a_pinned_pairs_events_before_adjust_from_are_dropped() -> None:
    pin = readjust.Pin("HR", "US", "us_common", dt.date(2026, 11, 16), "kept")
    judged = pd.DataFrame(
        {"ticker": ["HR", "HR", "MSFT"], "exchange": "US",
         "ex_date": pd.to_datetime(["2026-11-13", "2026-11-16", "2026-11-13"]), "stale": True}
    )
    out = readjust.drop_before_pins(judged, [pin])
    assert list(zip(out["ticker"], out["ex_date"].dt.day)) == [("HR", 16), ("MSFT", 13)]


def test_a_dividend_listed_twice_counts_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pd.DataFrame(
        {
            "ticker": ["JUST", "JUST", "SPCL", "SPCL"],
            "exchange": "US",
            "ex_date": ["2026-09-24"] * 4,
            "dividend": [0.247, 0.24718, 0.25, 2.00],  # SPCL: regular + special
            "unadjusted_dividend": [0.247, 0.24718, 0.25, 2.00],
        }
    ).to_parquet(tmp_path / "dividends.parquet")
    monkeypatch.setattr(readjust, "_output", lambda lane, kind: tmp_path / f"{kind}.parquet")
    out = readjust.load_dividend_amounts(duckdb.connect(), "us_common", dt.date(2026, 9, 1), dt.date(2026, 9, 30))
    assert dict(zip(out["ticker"], out["dividend"])) == {"JUST": pytest.approx(0.247), "SPCL": pytest.approx(2.25)}


def test_local_factors_scale_by_the_dividend_or_the_split() -> None:
    bars = pd.concat(
        [
            _bars("HR", [20.0, 19.9, 19.8, 19.36, 19.1, 19.2], [20.0, 19.9, 19.8, 19.36, 19.1, 19.2]),
            _bars("SPL", [40.0, 40.4, 40.2, 40.0, 10.1, 10.2], [40.0, 40.4, 40.2, 40.0, 10.1, 10.2]),
            _bars("BAD", [1.0, 1.0, 1.0, 1.0, 1.0, 1.0], [1.0, 1.0, 1.0, 1.0, 1.0, 1.0]),
        ]
    )
    stale = pd.DataFrame([_event("HR"), _event("SPL", 4.0), _event("BAD")])
    dividends = pd.DataFrame(
        {"ticker": ["HR", "BAD"], "exchange": "US", "ex_date": [EX, EX], "dividend": [0.24, 3.0]}
    )
    f = readjust.local_factors(stale, dividends, bars).set_index("ticker")
    assert f.loc["HR", "factor"] == pytest.approx(1 - 0.24 / 19.36)  # the close before the ex-date
    assert f.loc["SPL", "factor"] == pytest.approx(0.25)
    assert pd.isna(f.loc["BAD", "factor"])  # a dividend above the price is not applied


def test_apply_factors_scales_only_that_pairs_bars_before_the_ex_date() -> None:
    frame = pd.concat([_bars("HR", [10.0] * 6, [10.0] * 6), _bars("ZZ", [5.0] * 6, [5.0] * 6)])
    frame["date"] = frame["date"].dt.strftime("%Y-%m-%d")  # as the lane files store it
    factors = pd.DataFrame({"ticker": ["HR"], "exchange": ["US"], "ex_date": [EX], "factor": [0.9]})
    out = readjust.apply_factors(frame.reset_index(drop=True), factors)
    hr = out[out["ticker"] == "HR"]
    assert hr["adjusted_close"].tolist() == pytest.approx([9.0, 9.0, 9.0, 9.0, 10.0, 10.0])
    assert out[out["ticker"] == "ZZ"]["adjusted_close"].tolist() == [5.0] * 6
    assert out["close"].tolist() == frame["close"].tolist()


def test_restore_rows_puts_the_kept_history_back_and_keeps_later_bars() -> None:
    current = pd.concat([_bars("HR", [1.0] * 6, [1.0] * 6), _bars("ZZ", [5.0] * 6, [5.0] * 6)])
    current["date"] = current["date"].dt.strftime("%Y-%m-%d")
    kept = _bars("HR", [2.0] * 5, [1.8] * 5)  # through 16 Nov; current has 17 Nov too
    kept["date"] = kept["date"].dt.strftime("%Y-%m-%d")
    out, summary = readjust.restore_rows(current.reset_index(drop=True), kept, [("HR", "US"), ("NOPE", "US")])
    hr = out[out["ticker"] == "HR"]
    assert hr["close"].tolist() == [2.0] * 5 + [1.0]
    assert hr["date"].is_monotonic_increasing and len(out) == 12
    assert out[out["ticker"] == "ZZ"]["close"].tolist() == [5.0] * 6
    s = summary.set_index("ticker")
    assert s.loc["HR", "rows_kept"] == 5 and s.loc["HR", "rows_replaced"] == 5
    assert s.loc["NOPE", "rows_kept"] == 0


def test_plan_pinned_restores_then_adjusts_events_from_adjust_from_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The vendor's current history (wrong) and the kept copy (right, no 16 Nov dividend yet).
    vendor = _bars("HR", [7.0, 7.0, 7.0, 7.0, 7.0, 7.0], [6.9, 6.9, 6.9, 6.9, 7.0, 7.0])
    kept = _bars("HR", [20.0, 19.9, 19.8, 19.36, 19.1, 19.2], [20.0, 19.9, 19.8, 19.36, 19.1, 19.2])
    for frame, name in ((vendor, "prices.parquet"), (kept, "copy.parquet")):
        frame = frame.copy()
        frame["date"] = frame["date"].dt.strftime("%Y-%m-%d")
        frame.to_parquet(tmp_path / name)
    pd.DataFrame(
        {"ticker": ["HR", "HR"], "exchange": "US", "ex_date": ["2026-11-16", "2026-08-11"],
         "dividend": [0.24, 0.24], "unadjusted_dividend": [0.24, 0.24]}
    ).to_parquet(tmp_path / "dividends.parquet")
    monkeypatch.setattr(readjust, "_output", lambda lane, kind: tmp_path / f"{kind}.parquet")
    pin = readjust.Pin("HR", "US", "us_common", dt.date(2026, 9, 1), "kept")
    con = duckdb.connect()
    plan = readjust.plan_pinned(
        con, "us_common", [pin], as_of=dt.date(2026, 11, 18), days=200, restore_from=tmp_path / "copy.parquet"
    )
    assert plan.restore_summary is not None and plan.restore_summary["rows_kept"].tolist() == [6]
    assert plan.factors["ex_date"].tolist() == [pd.Timestamp("2026-11-16")]  # not 08-11 (before adjust_from)
    readjust.apply_kept(plan)
    stored = pd.read_parquet(tmp_path / "prices.parquet")
    assert stored["close"].tolist() == [20.0, 19.9, 19.8, 19.36, 19.1, 19.2]
    assert stored["adjusted_close"].iloc[3] == pytest.approx(19.36 * (1 - 0.24 / 19.36))
    again = readjust.plan_pinned(con, "us_common", [pin], as_of=dt.date(2026, 11, 18), days=200)
    assert again.empty  # adjusted once: no longer stale


def test_the_scheduler_does_not_admit_restore_from(tmp_path: Path) -> None:
    from scheduler.commands import CommandValidationError, ValidationContext, default_registry

    data = tmp_path / "data"
    data.mkdir()
    config = tmp_path / "datacli.toml"
    config.write_text(f'[eodhd]\ndata_root = "{data.as_posix()}"\n', encoding="utf-8")
    context = ValidationContext.current(_REPO_ROOT, Path(sys.executable), config, environment={})
    with pytest.raises(CommandValidationError):
        default_registry().validate("eodhd", "readjust", ["--restore-from", str(tmp_path), "--run"], context)
    assert cli._without_option(["us_common", "--restore-from", "D", "--run"], "--restore-from") == ["us_common", "--run"]
    assert cli._without_option(["--restore-from=D", "--run"], "--restore-from") == ["--run"]
    with pytest.raises(CommandValidationError):
        default_registry().validate("eodhd", "readjust", ["--guard-from", str(tmp_path), "--run"], context)


# --- the re-fetch guard -------------------------------------------------------

LONG = pd.bdate_range("2026-10-01", periods=40)
LONG_EX = LONG[30]


def _long(ticker: str, close: list[float], ratio: list[float], dates=LONG) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ticker": ticker,
            "exchange": "US",
            "date": dates[: len(close)].strftime("%Y-%m-%d"),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "adjusted_close": [c * r for c, r in zip(close, ratio)],
            "volume": 1000.0,
        }
    )


def _walk(n: int = 40, start: float = 50.0) -> list[float]:
    out, x = [], start
    for i in range(n):
        x *= 1.003 if i % 3 else 0.996
        out.append(round(x, 4))
    return out


def _ev(ticker: str, when=LONG_EX) -> pd.DataFrame:
    return pd.DataFrame({"ticker": [ticker], "exchange": "US", "ex_date": [when]})


def test_ratio_flips_counts_a_ratio_that_steps_back_on_the_next_bar() -> None:
    close = _walk(10)
    saw = _long("SAW", close, [0.66, 0.69] * 5)
    step = _long("STEP", close, [0.97] * 5 + [1.0] * 5)
    early = _long("EARLY", close, [0.97] * 4 + [0.99] + [1.0] * 5)  # two steps one way
    flips = readjust.ratio_flips(pd.concat([saw, step, early]))
    assert flips[("SAW", "US")] == 8
    assert flips[("STEP", "US")] == 0 and flips[("EARLY", "US")] == 0


def test_the_guard_accepts_a_refetch_that_brings_the_event_and_nothing_else() -> None:
    close = _walk()
    stored = _long("OK", close, [1.0] * 40)  # the bulk never re-scaled: no step at the ex-date
    early = [0.98] * 28 + [1.0] * 12  # EODHD steps two bars before the listed ex-date
    refetched = _long("OK", close, early)
    out = readjust.judge_refetch(stored, refetched, _ev("OK"))
    row = out.iloc[0]
    assert not row["reject"] and row["changed"] == 0 and row["rows"] == 40 and row["lost"] == 0


def test_the_guard_rejects_a_sawtooth_a_rewrite_and_lost_dates() -> None:
    close = _walk()
    stored = pd.concat([_long(t, close, [1.0] * 40) for t in ("SAW", "NEW", "GONE")])
    saw = _long("SAW", close, [0.97, 0.99] * 15 + [1.0] * 10)
    new = _long("NEW", [c * (1.02 if i % 2 else 0.99) for i, c in enumerate(close)], [1.0] * 40)
    gone = _long("GONE", close, [1.0] * 40).iloc[6:]
    out = readjust.judge_refetch(stored, pd.concat([saw, new, gone]), pd.concat([_ev(t) for t in ("SAW", "NEW", "GONE")]))
    v = out.set_index("ticker")
    assert v["reject"].all()
    assert "ratio flips" in v.loc["SAW", "why"] and v.loc["SAW", "flips_after"] >= readjust.GUARD_FLIPS
    assert "daily returns moved" in v.loc["NEW", "why"] and v.loc["NEW", "changed"] >= readjust.GUARD_CHANGED
    assert v.loc["GONE", "lost"] == 6 and "stored dates gone" in v.loc["GONE", "why"]


def test_returns_moved_around_an_event_do_not_count() -> None:
    close = _walk()
    stored = _long("WIN", close, [1.0] * 40)
    moved = [c * (1.05 if 27 <= i <= 31 and i % 2 else 1.0) for i, c in enumerate(close)]  # Mon 9 to Mon 16 Nov
    out = readjust.judge_refetch(stored, _long("WIN", moved, [1.0] * 40), _ev("WIN"))
    assert out.iloc[0]["changed"] == 0


def test_a_rejected_refetch_keeps_the_stored_history_and_applies_the_event_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    close = _walk(41)
    stored = _long("SAW", close[:40], [1.0] * 40)  # before the re-fetch, through LONG[39]
    longer = pd.bdate_range("2026-10-01", periods=41)
    vendor = _long("SAW", close, [0.97, 0.99] * 15 + [1.0] * 11, longer)  # sawtooth, and one more bar
    vendor.loc[40, "adjusted_close"] = vendor.loc[40, "close"] * 0.5  # adjusted for some later event
    stored.to_parquet(tmp_path / "copy.parquet")
    vendor.to_parquet(tmp_path / "prices.parquet")
    pd.DataFrame(
        {"ticker": ["SAW"], "exchange": "US", "ex_date": [LONG_EX.strftime("%Y-%m-%d")],
         "dividend": [1.0], "unadjusted_dividend": [1.0]}
    ).to_parquet(tmp_path / "dividends.parquet")
    monkeypatch.setattr(readjust, "_output", lambda lane, kind: tmp_path / f"{kind}.parquet")
    con = duckdb.connect()
    as_of = (LONG_EX + pd.Timedelta(days=5)).date()
    plan = readjust.plan_rejected(con, "us_common", [("SAW", "US")], tmp_path / "copy.parquet", as_of=as_of, days=10)
    readjust.apply_kept(plan)
    out = pd.read_parquet(tmp_path / "prices.parquet")
    assert out["close"].tolist() == close  # the stored closes, plus the vendor's later bar
    keep = 1 - 1.0 / close[29]
    assert out["adjusted_close"].iloc[29] == pytest.approx(close[29] * keep)  # before the ex-date: scaled
    assert out["adjusted_close"].iloc[30] == pytest.approx(close[30])  # from it on: as traded
    assert out["adjusted_close"].iloc[40] == pytest.approx(close[40])  # the later bar reset, not halved
    assert readjust.ratio_flips(out).sum() == 0


def test_check_refetch_and_changed_pairs_read_the_files_in_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    close = _walk()
    stored = pd.concat([_long(t, close, [1.0] * 40) for t in ("AA", "BB", "CC")])
    now = pd.concat([_long("AA", close, [1.0] * 40), _long("BB", close, [0.97, 0.99] * 20), _long("CC", close, [0.98] * 30 + [1.0] * 10)])
    stored.to_parquet(tmp_path / "copy.parquet")
    now.to_parquet(tmp_path / "prices.parquet")
    monkeypatch.setattr(readjust, "_output", lambda lane, kind: tmp_path / f"{kind}.parquet")
    monkeypatch.setattr(readjust, "GUARD_CHUNK", 1)
    con = duckdb.connect()
    pairs = readjust.changed_pairs(con, tmp_path / "copy.parquet", tmp_path / "prices.parquet")
    assert pairs == [("BB", "US"), ("CC", "US")]
    out = readjust.check_refetch(con, "us_common", tmp_path / "copy.parquet", pairs, _ev("CC"))
    assert dict(zip(out["ticker"], out["reject"])) == {"BB": True, "CC": False}
    saved = readjust.save_rejected(con, "us_common", [("BB", "US")], "T1", folder=tmp_path / "rejected")
    assert set(pd.read_parquet(saved)["ticker"]) == {"BB"}


def test_readjust_run_applies_the_events_here_and_fetches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = dt.date.today()
    dates = pd.bdate_range(end=pd.Timestamp(today) - pd.Timedelta(days=1), periods=40)
    ex = dates[-6]
    close = _walk()
    stored = pd.concat([_long(t, close, [1.0] * 40, dates) for t in ("ZDIV", "ZBIG", "ZSPL")])
    stored.loc[(stored["ticker"] == "ZSPL") & (pd.to_datetime(stored["date"]) >= ex), ["close", "adjusted_close"]] *= 10
    stored.to_parquet(tmp_path / "prices.parquet")
    pd.DataFrame(
        {"ticker": ["ZDIV", "ZBIG"], "exchange": "US", "ex_date": ex.strftime("%Y-%m-%d"),
         "dividend": [0.5, 25.0], "unadjusted_dividend": [0.5, 25.0]}  # ZBIG: half the price, no fall
    ).to_parquet(tmp_path / "dividends.parquet")
    pd.DataFrame(
        {"ticker": ["ZSPL"], "exchange": ["US"], "ex_date": [ex.strftime("%Y-%m-%d")], "split_ratio": [0.1]}
    ).to_parquet(tmp_path / "splits.parquet")
    monkeypatch.setattr(readjust, "_output", lambda lane, kind: tmp_path / f"{kind}.parquet")

    def no_steps(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("readjust must not run refresh steps")

    monkeypatch.setattr(cli, "_print_and_run_steps", no_steps)
    assert cli.cmd_readjust(["us_common", "--days", "15"]) == 0  # dry run: nothing written
    assert pd.read_parquet(tmp_path / "prices.parquet")["adjusted_close"].tolist() == stored["adjusted_close"].tolist()
    assert cli.cmd_readjust(["us_common", "--days", "15", "--run"]) == 0
    out = pd.read_parquet(tmp_path / "prices.parquet")
    assert out["close"].tolist() == stored["close"].tolist()  # closes never change
    div, big, spl = (out[out["ticker"] == t].reset_index(drop=True) for t in ("ZDIV", "ZBIG", "ZSPL"))
    assert div["adjusted_close"].iloc[0] == pytest.approx(close[0] * (1 - 0.5 / close[33]))
    assert div["adjusted_close"].iloc[34] == pytest.approx(close[34])
    assert big["adjusted_close"].tolist() == pytest.approx(close)  # not applied: the price did not fall
    assert spl["adjusted_close"].iloc[0] == pytest.approx(close[0] * 10)  # the 1:10 reverse split
    assert cli.cmd_readjust(["us_common", "--days", "15", "--run"]) == 0  # again: only ZBIG stays stale
    assert pd.read_parquet(tmp_path / "prices.parquet")["adjusted_close"].tolist() == pytest.approx(out["adjusted_close"].tolist())


def test_a_big_dividend_is_applied_only_where_the_traded_close_fell() -> None:
    days = pd.bdate_range("2026-10-19", periods=7)
    def frame(ticker: str, closes: list[float], volumes: list[float]) -> pd.DataFrame:
        return pd.DataFrame({"ticker": ticker, "exchange": "US", "date": days, "close": closes,
                             "adjusted_close": closes, "volume": volumes})
    ex = days[4]  # Friday 23 Oct
    bars = pd.concat([
        # ELME: the ex-date bar repeats the last close without volume; the next one shows the payout.
        frame("ELME", [1.76, 1.76, 1.76, 1.77, 1.77, 0.0419, 0.0458], [1e6] * 4 + [0.0, 3e7, 8e6]),
        frame("DRAL", [11.4, 12.1, 13.0, 12.16, 11.76, 12.14, 11.34], [1e5] * 7),
    ])
    stale = pd.DataFrame({"ticker": ["ELME", "DRAL"], "exchange": "US", "ex_date": ex, "split_ratio": float("nan")})
    dividends = pd.DataFrame({"ticker": ["ELME", "DRAL"], "exchange": "US", "ex_date": ex, "dividend": [1.74, 6.31845]})
    f = readjust.local_factors(stale, dividends, bars).set_index("ticker")
    assert f.loc["ELME", "factor"] == pytest.approx(1 - 1.74 / 1.77)
    assert pd.isna(f.loc["DRAL", "factor"]) and "did not fall" in f.loc["DRAL", "note"]


def test_a_london_dividends_unit_comes_from_the_pairs_earlier_dividends() -> None:
    dates = pd.bdate_range("2025-01-01", periods=200)
    close = [389.0] * 200
    def frame(ticker: str, steps_at: list[int], yield_: float) -> pd.DataFrame:
        ratio = [1.0] * 200
        for k in steps_at:  # EODHD's adjustment of an earlier dividend: every bar before it scaled
            ratio = [r * (1 - yield_) if i < k else r for i, r in enumerate(ratio)]
        f = _long(ticker, close, ratio, dates)
        f["exchange"] = "LSE"
        return f
    # CLDN: 0.2384 listed, a 6.1% step (pounds on 389p); PENCE: 0.6 listed, a 0.15% step (pence).
    bars = pd.concat([frame("CLDN", [40, 100], 0.0613), frame("PENCE", [40, 100], 0.6 / 389), frame("NEWL", [], 0.0)])
    history = pd.DataFrame({
        "ticker": ["CLDN", "CLDN", "PENCE", "PENCE"], "exchange": "LSE",
        "ex_date": [dates[40], dates[100]] * 2, "dividend": [0.2384, 0.2384, 0.6, 0.6],
    })
    ex = dates[160]
    stale = pd.DataFrame({"ticker": ["CLDN", "PENCE", "NEWL"], "exchange": "LSE", "ex_date": ex, "split_ratio": float("nan")})
    scales = readjust.history_scales(stale, history, bars)
    assert scales == {("CLDN", "LSE", ex): 100.0, ("PENCE", "LSE", ex): 1.0}  # NEWL: no earlier dividend


def test_apply_factors_multiplies_a_pairs_later_events_onto_each_bar() -> None:
    frame = _bars("HR", [10.0] * 6, [10.0] * 6)
    frame["date"] = frame["date"].dt.strftime("%Y-%m-%d")
    factors = pd.DataFrame({"ticker": ["HR", "HR"], "exchange": "US", "ex_date": [DAYS[2], DAYS[4]], "factor": [0.9, 0.5]})
    out = readjust.apply_factors(frame.reset_index(drop=True), factors)
    assert out["adjusted_close"].tolist() == pytest.approx([4.5, 4.5, 5.0, 5.0, 10.0, 10.0])


def test_a_london_dividend_is_read_as_pounds_or_pence_by_eodhds_own_step() -> None:
    dates = LONG[:12]
    close = [389.0] * 12
    ex = dates[8]

    def frame(ticker: str, exchange: str, ratio: list[float]) -> pd.DataFrame:
        f = _long(ticker, close, ratio, dates)
        f["exchange"] = exchange
        return f

    stored = pd.concat([frame("CLDN", "LSE", [1.0] * 12), frame("PENCE", "LSE", [1.0] * 12),
                        frame("FLAT", "LSE", [1.0] * 12), frame("USX", "US", [1.0] * 12)])
    vendor = pd.concat([
        frame("CLDN", "LSE", [0.939] * 6 + [0.97, 0.939] + [1.0] * 4),  # a 6.1% step, a flip inside it
        frame("PENCE", "LSE", [0.9985] * 8 + [1.0] * 4),  # 0.15%: nearer 0.06% than 6%
        frame("FLAT", "LSE", [0.9999] * 8 + [1.0] * 4),  # a rounding-sized step: no evidence
        frame("USX", "US", [0.939] * 8 + [1.0] * 4),
    ])
    stale = pd.DataFrame({"ticker": ["CLDN", "PENCE", "FLAT", "USX"], "exchange": ["LSE", "LSE", "LSE", "US"],
                          "ex_date": ex, "split_ratio": float("nan")})
    dividends = pd.DataFrame({"ticker": ["CLDN", "PENCE", "FLAT", "USX"], "exchange": ["LSE", "LSE", "LSE", "US"],
                              "ex_date": ex, "dividend": [0.2384, 0.2384, 0.2384, 0.2384]})
    scales = readjust.dividend_scales(stale, dividends, stored, vendor)
    assert scales == {("CLDN", "LSE", ex): 100.0, ("PENCE", "LSE", ex): 1.0}
    f = readjust.local_factors(stale, dividends, stored, scales).set_index("ticker")
    assert f.loc["CLDN", "factor"] == pytest.approx(1 - 23.84 / 389)
    assert f.loc["FLAT", "factor"] == pytest.approx(1 - 0.2384 / 389) and f.loc["USX", "scale"] == 1.0
