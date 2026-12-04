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

Pinned pairs (``readjust_pins.toml``) are never re-fetched: EODHD's current
history of them was found wrong where the stored one was right. Their stale
events from the pin's ``adjust_from`` on are applied here instead, each earlier
``adjusted_close`` scaled by ``1 - dividend / close`` (the last close before the
ex-date, the unadjusted amount) or ``1 / split_ratio``. ``restore_rows`` puts a
pinned pair's history back from a copy of the lane file.
"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

import _atomic  # type: ignore[import-not-found]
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
#: The reviewed list of pairs adjusted here instead of re-fetched.
PINS_PATH = Path(__file__).with_name("readjust_pins.toml")
#: Two amounts of one pair and ex-date within this share of each other are one
#: dividend listed twice (JUST 0.247 and 0.24718 on 2026-09-24).
SAME_AMOUNT = 0.01

Pair = tuple[str, str]


@dataclass(frozen=True)
class Pin:
    """A pair whose stored history is kept and adjusted here (readjust_pins.toml)."""

    ticker: str
    exchange: str
    lane: str
    adjust_from: date
    reason: str

    @property
    def pair(self) -> Pair:
        return (self.ticker, self.exchange)

    @property
    def spec(self) -> str:
        return f"{self.ticker}.{self.exchange}"


def eligible_lanes() -> list[str]:
    """Lanes with daily prices and at least one event history, registry order."""
    out = []
    for name, lane in LANES.items():
        kinds = {ds.kind for ds in lane.datasets}
        if "prices" in kinds and kinds & set(EVENT_KINDS):
            out.append(name)
    return out


def load_pins(path: Path = PINS_PATH) -> list[Pin]:
    """The pins of ``path`` (none if it does not exist); a malformed entry raises."""
    if not path.exists():
        return []
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    lanes = set(eligible_lanes())
    pins: list[Pin] = []
    for i, entry in enumerate(data.get("pin", []), 1):
        where = f"{path.name} pin {i}"
        spec = str(entry.get("pair", ""))
        ticker, dot, exchange = spec.rpartition(".")
        if not (dot and ticker and exchange):
            raise ValueError(f"{where}: pair must look like TICKER.EXCHANGE, not {spec!r}")
        lane = entry.get("lane")
        if lane not in lanes:
            raise ValueError(f"{where}: lane {lane!r} is not one readjust checks")
        adjust_from = entry.get("adjust_from")
        if not isinstance(adjust_from, date):
            raise ValueError(f"{where}: adjust_from must be a date (2026-09-01)")
        reason = str(entry.get("reason", "")).strip()
        if not reason:
            raise ValueError(f"{where}: give the reason the pair is pinned")
        pins.append(Pin(ticker, exchange, lane, adjust_from, reason))
    seen = [(p.lane, p.pair) for p in pins]
    if len(set(seen)) != len(seen):
        raise ValueError(f"{path.name}: a pair is pinned twice")
    return pins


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


def drop_pinned(judged: pd.DataFrame, pins: Sequence[Pin]) -> pd.DataFrame:
    """``judged`` without the pinned pairs (those are never re-fetched)."""
    pinned = {p.pair for p in pins}
    if not pinned or judged.empty:
        return judged
    keep = [(t, x) not in pinned for t, x in zip(judged["ticker"], judged["exchange"])]
    return judged[keep]


def load_dividend_amounts(con: Any, lane: str, since: date, until: date) -> pd.DataFrame:
    """Unadjusted dividend per (ticker, exchange, ex_date) in [since, until].

    Amounts within ``SAME_AMOUNT`` of one another on one day count once.
    """
    columns = ["ticker", "exchange", "ex_date", "dividend"]
    path = _output(lane, "dividends")
    if path is None or not path.exists():
        return pd.DataFrame(columns=columns)
    rows = con.execute(
        "SELECT DISTINCT ticker, exchange, TRY_CAST(ex_date AS DATE) AS ex_date, "
        "coalesce(TRY_CAST(unadjusted_dividend AS DOUBLE), TRY_CAST(dividend AS DOUBLE)) "
        "AS amount "
        f"FROM read_parquet('{path.as_posix()}') "
        "WHERE TRY_CAST(ex_date AS DATE) BETWEEN $since AND $until",
        {"since": since, "until": until},
    ).df()
    rows = rows[rows["amount"] > 0]
    out = []
    for (ticker, exchange, ex_date), group in rows.groupby(
        ["ticker", "exchange", "ex_date"], sort=True
    ):
        kept: list[float] = []
        for amount in sorted(group["amount"]):
            if all(abs(amount - k) > SAME_AMOUNT * k for k in kept):
                kept.append(float(amount))
        out.append((ticker, exchange, pd.Timestamp(ex_date), sum(kept)))
    return pd.DataFrame(out, columns=columns)


def local_factors(
    stale: pd.DataFrame, dividends: pd.DataFrame, bars: pd.DataFrame
) -> pd.DataFrame:
    """The factor each stale event puts on the adjusted closes before its ex-date.

    ``stale``: judged events (ticker, exchange, ex_date, split_ratio); ``bars``:
    the pairs' stored bars. A split gives ``1 / split_ratio``, a dividend
    ``1 - dividend / close`` with the last close before the ex-date; a day with
    both gives the product. An event that would give no factor in (0, 1] for a
    dividend, or none at all, keeps ``factor`` NaN and is not applied. Columns:
    ticker, exchange, ex_date, split_ratio, dividend, close_before, factor.
    """
    columns = ["ticker", "exchange", "ex_date", "split_ratio", "dividend", "close_before", "factor"]
    if stale.empty:
        return pd.DataFrame(columns=columns)
    b = bars.copy()
    b["date"] = pd.to_datetime(b["date"])
    b = b[b["close"] > 0].sort_values("date")
    d = dividends.copy()
    d["ex_date"] = pd.to_datetime(d["ex_date"])
    out = []
    for ev in stale.itertuples(index=False):
        ex = pd.Timestamp(ev.ex_date)
        before = b[(b["ticker"] == ev.ticker) & (b["exchange"] == ev.exchange) & (b["date"] < ex)]
        close_before = float(before["close"].iloc[-1]) if len(before) else float("nan")
        amount = d.loc[
            (d["ticker"] == ev.ticker) & (d["exchange"] == ev.exchange) & (d["ex_date"] == ex),
            "dividend",
        ].sum()
        ratio = ev.split_ratio
        factor = 1.0
        applied = False
        if pd.notna(ratio) and ratio > 0:
            factor /= ratio
            applied = True
        if amount > 0:
            keep = 1 - amount / close_before if close_before > 0 else float("nan")
            if not 0 < keep <= 1:
                factor = float("nan")
            else:
                factor *= keep
                applied = True
        out.append(
            (ev.ticker, ev.exchange, ex, ratio, amount or float("nan"), close_before,
             factor if applied else float("nan"))
        )
    return pd.DataFrame(out, columns=columns)


def apply_factors(frame: pd.DataFrame, factors: pd.DataFrame) -> pd.DataFrame:
    """``frame`` (a lane's price rows) with each factor applied to its pair's
    ``adjusted_close`` before the ex-date; other rows untouched."""
    out = frame.copy()
    for f in factors.dropna(subset=["factor"]).itertuples(index=False):
        rows = out.index[(out["ticker"] == f.ticker) & (out["exchange"] == f.exchange)]
        dates = pd.to_datetime(out.loc[rows, "date"])
        before = rows[(dates < pd.Timestamp(f.ex_date)).to_numpy()]
        out.loc[before, "adjusted_close"] = out.loc[before, "adjusted_close"] * f.factor
    return out


def restore_rows(
    current: pd.DataFrame, kept: pd.DataFrame, pairs: Sequence[Pair]
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """``current`` with each pair's rows through ``kept``'s last date for it
    replaced by ``kept``'s; its later rows stay. Sorted like the fetchers write.

    Returns the frame and a summary (ticker, exchange, rows_kept, first, last,
    rows_replaced). A pair ``kept`` lacks is left as it is (rows_kept 0).
    """
    missing = [c for c in current.columns if c not in kept.columns]
    if missing:
        raise ValueError(f"the copy lacks columns {missing}")
    kept = kept[list(current.columns)]
    drop = pd.Series(False, index=current.index)
    add = []
    summary = []
    for ticker, exchange in pairs:
        k = kept[(kept["ticker"] == ticker) & (kept["exchange"] == exchange)]
        if k.empty:
            summary.append((ticker, exchange, 0, None, None, 0))
            continue
        last = pd.to_datetime(k["date"]).max()
        mine = (current["ticker"] == ticker) & (current["exchange"] == exchange)
        through = mine & (pd.to_datetime(current["date"].where(mine)) <= last)
        drop |= through
        add.append(k)
        summary.append(
            (ticker, exchange, len(k), str(pd.to_datetime(k["date"]).min().date()),
             str(last.date()), int(through.sum()))
        )
    out = pd.concat([current[~drop], *add], ignore_index=True)
    out = out.sort_values(["exchange", "ticker", "date"]).reset_index(drop=True)
    return out, pd.DataFrame(
        summary, columns=["ticker", "exchange", "rows_kept", "first", "last", "rows_replaced"]
    )


def pair_rows(con: Any, path: Path, pairs: Sequence[Pair]) -> pd.DataFrame:
    """All rows of ``pairs`` in the price file ``path``."""
    keys = pd.DataFrame(list(pairs), columns=["ticker", "exchange"])
    con.register("_readjust_pin_pairs", keys)
    try:
        return con.execute(
            f"SELECT p.* FROM read_parquet('{path.as_posix()}') p "
            "JOIN _readjust_pin_pairs k ON k.ticker = p.ticker AND k.exchange = p.exchange "
            "ORDER BY p.exchange, p.ticker, p.date"
        ).df()
    finally:
        con.unregister("_readjust_pin_pairs")


@dataclass
class PinnedPlan:
    """What readjust does to one lane's pinned pairs."""

    lane: str
    restored: pd.DataFrame | None  # the kept rows to put back (all columns), or None
    restore_summary: pd.DataFrame | None
    factors: pd.DataFrame

    @property
    def empty(self) -> bool:
        return self.restored is None and self.factors.dropna(subset=["factor"]).empty


def plan_pinned(
    con: Any,
    lane: str,
    pins: Sequence[Pin],
    *,
    as_of: date,
    days: int,
    restore_from: Path | None = None,
) -> PinnedPlan:
    """The restore (from the copy ``restore_from``, a lane file) and the local
    factors for ``lane``'s pinned pairs: their stale events with an ex-date in
    the last ``days`` days and on or after the pin's ``adjust_from``."""
    pins = [p for p in pins if p.lane == lane]
    pairs = [p.pair for p in pins]
    prices = _output(lane, "prices")
    if not pins or prices is None or not prices.exists():
        return PinnedPlan(lane, None, None, local_factors(pd.DataFrame(), pd.DataFrame(), pd.DataFrame()))
    bars = pair_rows(con, prices, pairs)
    restored = summary = None
    if restore_from is not None:
        restored = pair_rows(con, restore_from, pairs)
        bars, summary = restore_rows(bars, restored, pairs)
    since = as_of - timedelta(days=days)
    events = load_events(con, lane, since, as_of)
    starts = {p.pair: pd.Timestamp(p.adjust_from) for p in pins}
    keep = [
        (t, x) in starts and pd.Timestamp(e) >= starts[(t, x)]
        for t, x, e in zip(events["ticker"], events["exchange"], events["ex_date"])
    ]
    events = events[keep]
    judged = judge(events, bars)
    stale = judged[judged["stale"]] if not judged.empty else judged
    factors = local_factors(stale, load_dividend_amounts(con, lane, since, as_of), bars)
    return PinnedPlan(lane, restored, summary, factors)


def apply_pinned(plan: PinnedPlan) -> None:
    """Write ``plan`` into the lane's price file (one atomic rewrite)."""
    path = _output(plan.lane, "prices")
    if plan.empty or path is None:
        return
    frame = pd.read_parquet(path)
    if plan.restored is not None and plan.restore_summary is not None:
        pairs = list(zip(plan.restore_summary["ticker"], plan.restore_summary["exchange"]))
        frame, _ = restore_rows(frame, plan.restored, pairs)
    frame = apply_factors(frame, plan.factors)
    _atomic.to_parquet(frame, path, index=False)
