"""Find the pairs whose stored price history misses a recent split or dividend.

The fast (bulk) refresh appends each new bar with that day's vendor adjustment
(``adjusted_close`` equals ``close`` on the newest bar) and never re-scales the
stored history when a split or dividend goes ex. Since 2026-10-03, when the daily
job became bulk-only, every split and dividend stayed out of ``adjusted_close``
until the pair's history was fetched again (MSFT's 2026-11-19 dividend, HYG's
monthly ones, RIME's 1:10 reverse split of 2026-11-23). ``eodhd readjust`` finds
those pairs and re-fetches their price history per ticker, so the vendor's own
adjustment replaces the stale one.

A pair is stale on an ex-date when its stored bars do not show the adjustment:

- a dividend, or a split within a factor of 1.5 (a 5% stock dividend): the
  ``adjusted_close / close`` ratio does not step on the first bar on or after
  the ex-date nor on the ``EARLY_BARS`` bars before it. A re-fetched history
  scales every earlier bar, so the ratio steps; EODHD often steps it 1 to 4
  bars before the ex-date its dividend list gives (446 of the US ETFs that went
  ex on 2026-12-01 step on 11-27), and such a pair is not stale.
- a split by more than 1.5x: the adjusted move over the ex-date is nearer the
  split's jump than no jump, ``|ln m + ln r| < |ln r| / 2`` with ``m`` the move
  and ``r`` the vendor's ``split_ratio`` (new shares per old: 4.0 for a 4:1
  split, 0.1 for a 1:10 reverse split). The ratio test cannot judge these: a
  re-fetched EODHD history is split-adjusted in ``close`` as well, so a correct
  history keeps the ratio flat too.

An ex-date with no stored bar on or after it (not traded since) or no bar before
it is not judged; a name that did not trade on the ex-date is judged on its next
bar. A re-fetch the vendor has not caught up with leaves the pair
stale, and it is tried again on the next run while the ex-date is in the window.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from eodhd_datasets import LANES  # type: ignore[import-not-found]

#: Splits by more than this factor are judged by the adjusted move, smaller ones
#: (stock dividends) by the ratio, like a dividend.
BIG_SPLIT = math.log(1.5)
#: A ratio that moves by less than this (in logs) across an ex-date did not move.
FLAT = 1e-6
#: Bars before the ex-date on which EODHD may already step a dividend's ratio.
EARLY_BARS = 4
#: Bars read before the window, so the first ex-date in it has a bar before it.
LEAD_DAYS = 15

EVENT_KINDS = ("dividends", "splits")


def eligible_lanes() -> list[str]:
    """Lanes with daily prices and at least one event history, registry order."""
    out = []
    for name, lane in LANES.items():
        kinds = {ds.kind for ds in lane.datasets}
        if "prices" in kinds and kinds & set(EVENT_KINDS):
            out.append(name)
    return out


def _output(lane: str, kind: str) -> Path | None:
    config = LANES[lane]
    for ds in config.datasets:
        if ds.kind == kind:
            return config.resolved_root() / ds.output
    return None


def load_events(con: Any, lane: str, since: date, until: date) -> pd.DataFrame:
    """One row per (ticker, exchange, ex_date) with an event in [since, until].

    ``split_ratio`` is the product of the day's splits, or NaN on a day with
    dividends only.
    """
    parts = []
    dividends = _output(lane, "dividends")
    if dividends is not None and dividends.exists():
        parts.append(
            "SELECT ticker, exchange, TRY_CAST(ex_date AS DATE) AS ex_date, "
            "NULL::DOUBLE AS split_ratio "
            f"FROM read_parquet('{dividends.as_posix()}') "
            "WHERE coalesce(TRY_CAST(unadjusted_dividend AS DOUBLE), "
            "TRY_CAST(dividend AS DOUBLE), 0) > 0"
        )
    splits = _output(lane, "splits")
    if splits is not None and splits.exists():
        parts.append(
            "SELECT ticker, exchange, TRY_CAST(ex_date AS DATE) AS ex_date, "
            "TRY_CAST(split_ratio AS DOUBLE) AS split_ratio "
            f"FROM read_parquet('{splits.as_posix()}') "
            "WHERE TRY_CAST(split_ratio AS DOUBLE) > 0 "
            "AND TRY_CAST(split_ratio AS DOUBLE) <> 1"
        )
    columns = ["ticker", "exchange", "ex_date", "split_ratio"]
    if not parts:
        return pd.DataFrame(columns=columns)
    frame = con.execute(
        f"SELECT ticker, exchange, ex_date, "
        "exp(sum(ln(split_ratio))) AS split_ratio "
        f"FROM ({' UNION ALL '.join(parts)}) "
        "WHERE ex_date BETWEEN $since AND $until "
        "GROUP BY ticker, exchange, ex_date ORDER BY ex_date, ticker",
        {"since": since, "until": until},
    ).df()
    return frame[columns]


def load_bars(con: Any, lane: str, events: pd.DataFrame, start: date) -> pd.DataFrame:
    """The stored bars of the event pairs from ``start`` on."""
    prices = _output(lane, "prices")
    columns = ["ticker", "exchange", "date", "close", "adjusted_close"]
    if events.empty or prices is None or not prices.exists():
        return pd.DataFrame(columns=columns)
    pairs = events[["ticker", "exchange"]].drop_duplicates()
    con.register("_readjust_pairs", pairs)
    try:
        return con.execute(
            "SELECT p.ticker, p.exchange, TRY_CAST(p.date AS DATE) AS date, "
            "TRY_CAST(p.close AS DOUBLE) AS close, "
            "TRY_CAST(p.adjusted_close AS DOUBLE) AS adjusted_close "
            f"FROM read_parquet('{prices.as_posix()}') p "
            "JOIN _readjust_pairs k ON k.ticker = p.ticker AND k.exchange = p.exchange "
            "WHERE TRY_CAST(p.date AS DATE) >= $start "
            "ORDER BY p.ticker, p.exchange, date",
            {"start": start},
        ).df()[columns]
    finally:
        con.unregister("_readjust_pairs")


def judge(events: pd.DataFrame, bars: pd.DataFrame) -> pd.DataFrame:
    """Each judgeable event with ``stale`` and the evidence (pure; no I/O).

    Columns: ticker, exchange, ex_date, split_ratio, ratio_step (log change of
    adjusted/close onto the first bar on or after the ex-date), window_step (the
    largest such change on that bar and the ``EARLY_BARS`` before it), move (log
    adjusted move onto that bar), rule, stale.
    """
    columns = [
        "ticker",
        "exchange",
        "ex_date",
        "split_ratio",
        "ratio_step",
        "window_step",
        "move",
        "rule",
        "stale",
    ]
    if events.empty or bars.empty:
        return pd.DataFrame(columns=columns)
    b = bars.copy()
    b["date"] = pd.to_datetime(b["date"]).astype("datetime64[ns]")
    b = b[(b["close"] > 0) & (b["adjusted_close"] > 0)]
    b = b.sort_values(["ticker", "exchange", "date"])
    grouped = b.groupby(["ticker", "exchange"], sort=False)
    b["close_prev"] = grouped["close"].shift(1)
    b["adj_prev"] = grouped["adjusted_close"].shift(1)
    b["ratio_step"] = (
        (b["adj_prev"] / b["close_prev"]) / (b["adjusted_close"] / b["close"])
    ).map(math.log)
    steps = b["ratio_step"].abs().groupby([b["ticker"], b["exchange"]], sort=False)
    b["window_step"] = pd.concat(
        [steps.shift(k) for k in range(EARLY_BARS + 1)], axis=1
    ).max(axis=1, skipna=True)
    e = events.copy()
    e["ex_date"] = pd.to_datetime(e["ex_date"]).astype("datetime64[ns]")
    # The first bar on or after the ex-date (a name that did not trade on it
    # shows the step on its next bar), against the bar before it.
    j = pd.merge_asof(
        e.sort_values("ex_date"),
        b.sort_values("date"),
        left_on="ex_date",
        right_on="date",
        by=["ticker", "exchange"],
        direction="forward",
    )
    j = j.dropna(subset=["date", "close_prev", "adj_prev"])
    if j.empty:
        return pd.DataFrame(columns=columns)
    j["move"] = (j["adjusted_close"] / j["adj_prev"]).map(math.log)
    log_r = j["split_ratio"].map(
        lambda r: math.log(r) if pd.notna(r) and r > 0 else float("nan")
    )
    big = log_r.abs() >= BIG_SPLIT
    j["rule"] = ["split_move" if is_big else "ratio_flat" for is_big in big]
    by_move = (j["move"] + log_r).abs() < log_r.abs() / 2
    by_ratio = j["window_step"] < FLAT
    j["stale"] = by_move.where(big, by_ratio).astype(bool)
    return j[columns].reset_index(drop=True)


def find_stale(con: Any, lane: str, *, as_of: date, days: int) -> pd.DataFrame:
    """The judged events of ``lane`` with an ex-date in the last ``days`` days."""
    since = as_of - timedelta(days=days)
    events = load_events(con, lane, since, as_of)
    bars = load_bars(con, lane, events, since - timedelta(days=LEAD_DAYS))
    judged = judge(events, bars)
    judged.insert(0, "lane", lane)
    return judged


def stale_pairs(judged: pd.DataFrame, limit: int | None = None) -> list[str]:
    """``TICKER.EXCHANGE`` of the stale pairs, oldest ex-date first, each once."""
    stale = judged[judged["stale"]].sort_values(["ex_date", "ticker"])
    specs = list(
        dict.fromkeys(f"{t}.{x}" for t, x in zip(stale["ticker"], stale["exchange"]))
    )
    return specs[:limit] if limit is not None else specs
