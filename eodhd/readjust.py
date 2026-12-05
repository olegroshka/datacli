"""Apply the splits and dividends the stored price history misses, here.

The fast (bulk) refresh appends each new bar with that day's vendor adjustment
(``adjusted_close`` equals ``close`` on the newest bar) and never re-scales the
stored history when a split or dividend goes ex. Since 2026-10-03, when the daily
job became bulk-only, every split and dividend stayed out of ``adjusted_close``
(MSFT's 2026-11-19 dividend, HYG's monthly ones, RIME's 1:10 reverse split of
2026-11-23). ``eodhd readjust`` finds those pairs and applies each missing event
to the stored history from EODHD's own split and dividend lists: every earlier
``adjusted_close`` scaled by ``1 - dividend / close`` (the last close before the
ex-date, the unadjusted amount) or ``1 / split_ratio``. Closes, volumes and the
bars themselves are not touched, and nothing is fetched.

Until 2026-12-05 it re-fetched the pair's whole price history instead, to get
EODHD's own adjustment, and that replaced histories that were right with
EODHD's current ones, often garbled (the guard below; the 2026-12-03 catch-up).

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
bar. An event applied here steps the ratio, so the pair is not stale on the next
run; one that is not applied stays stale while its ex-date is in the window.

A London dividend is applied only in a unit the pair's own history shows:
EODHD lists some in pounds on prices in pence (CLDN.LSE 0.2384 "GBP" on a 389p
close), neither its dividend currency nor its ticker list's being reliable. The
unit is the one EODHD's adjustment of the pair's last earlier dividends
implies (``history_scales``: on 31,314 London dividends of 2016-2026 it agreed
with the event's own adjustment on all but 72); a dividend no earlier one shows
the unit of is not applied and is listed.

Pinned pairs (``readjust_pins.toml``) only start from the pin's ``adjust_from``,
and ``restore_rows`` puts their history back from a copy of the lane file
(``--restore-from``): EODHD's current history of them was found wrong where the
stored one was right.

A re-fetch replaces the pair's whole history with EODHD's current one, which is
often worse than the stored one (2026-12-03 catch-up, checked against Yahoo: of
the 163 pairs whose re-fetch changed 31 or more daily returns outside the
events' windows, Yahoo sided with the stored history for 123). Most of those
carry an ``adjusted_close / close`` ratio that flips between two values from one
bar to the next (FLRT 0.66213 on traded days, 0.68654 on days without volume), a
fake move each time. So ``judge_refetch`` compares each re-fetched history with
the one stored before it and rejects it when, on the dates both have, its ratio
flips on ``GUARD_FLIPS`` or more bars than the stored one's, or ``GUARD_CHANGED``
or more daily adjusted returns moved by over ``GUARD_MOVE`` outside the windows
of the pair's events, or ``GUARD_LOST`` stored dates are gone. A rejected pair
keeps its stored history and gets the event applied here. readjust no longer
re-fetches; ``--guard-from`` still judges the lane files against a copy so.
"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import _atomic  # type: ignore[import-not-found]
from _datadir import EODHD_RAW_ROOT  # type: ignore[import-not-found]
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

#: The re-fetch guard (``judge_refetch``), calibrated on the 2026-12-03 catch-up
#: against Yahoo: it rejects about 320 of the 3,842 re-fetches, an estimated 250
#: of them worse than the stored history and 50 better.
#: A ratio step (in logs) smaller than this is rounding, not a step.
GUARD_STEP = 0.001
#: A re-fetch whose ratio flips (steps, then steps back on the next bar) on this
#: many more bars than the stored history's is rejected.
GUARD_FLIPS = 3
#: ... as is one that moves this many daily adjusted returns ...
GUARD_CHANGED = 20
#: ... by more than this, outside the windows of the pair's events ...
GUARD_MOVE = 0.01
#: ... (calendar days before and after an ex-date; EODHD steps some early) ...
GUARD_WINDOW = (8, 4)
#: ... or lacks this many of the stored dates.
GUARD_LOST = 5
#: Pairs read per comparison, to bound memory on a long catch-up.
GUARD_CHUNK = 200
#: Where the rows of rejected re-fetches are kept for review.
REJECTED_DIR = Path(EODHD_RAW_ROOT) / "_readjust" / "rejected"
#: Exchanges that quote many prices in pence while EODHD lists some of their
#: dividends in pounds (CLDN.LSE 0.2384 "GBP" on a 389p close, 2026-11-26),
#: neither its currency fields being reliable.
PENCE_EXCHANGES = frozenset({"LSE"})
PENCE_SCALES = (1.0, 100.0, 0.01)
#: Bars averaged on each side of an event to read EODHD's step on it.
STEP_BARS = 6
#: A dividend or small split that takes more than this share off the price is
#: applied only if the first traded close from the ex-date fell by at least half as much (DRAL
#: listed 6.32 on a 12.16 close on 2026-09-24 and did not fall; ELME's 1.74 on
#: 1.77 on 10-23 was its liquidation, the close fell to 0.04).
BIG_EVENT = 0.10
#: Earlier dividends of a pair whose units decide a London dividend's.
HISTORY_VOTES = 4
#: How far back a pair's earlier dividends are read for their units.
HISTORY_FROM = date(2010, 1, 1)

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


def drop_before_pins(judged: pd.DataFrame, pins: Sequence[Pin]) -> pd.DataFrame:
    """``judged`` without the pinned pairs' events before the pin's ``adjust_from``
    (the history kept for them already holds those)."""
    starts = {p.pair: pd.Timestamp(p.adjust_from) for p in pins}
    if not starts or judged.empty:
        return judged
    keep = [
        (t, x) not in starts or pd.Timestamp(e) >= starts[(t, x)]
        for t, x, e in zip(judged["ticker"], judged["exchange"], judged["ex_date"])
    ]
    return judged[keep]


def load_dividend_amounts(
    con: Any, lane: str, since: date, until: date, pairs: Sequence[Pair] | None = None
) -> pd.DataFrame:
    """Unadjusted dividend per (ticker, exchange, ex_date) in [since, until], of
    ``pairs`` only when given.

    Amounts within ``SAME_AMOUNT`` of one another on one day count once.
    """
    columns = ["ticker", "exchange", "ex_date", "dividend"]
    path = _output(lane, "dividends")
    if path is None or not path.exists() or (pairs is not None and not pairs):
        return pd.DataFrame(columns=columns)
    join = ""
    if pairs is not None:
        con.register("_readjust_div_pairs", pd.DataFrame(list(pairs), columns=["ticker", "exchange"]))
        join = "JOIN _readjust_div_pairs k USING (ticker, exchange) "
    try:
        rows = con.execute(
            "SELECT DISTINCT ticker, exchange, TRY_CAST(ex_date AS DATE) AS ex_date, "
            "coalesce(TRY_CAST(unadjusted_dividend AS DOUBLE), TRY_CAST(dividend AS DOUBLE)) "
            "AS amount "
            f"FROM read_parquet('{path.as_posix()}') {join}"
            "WHERE TRY_CAST(ex_date AS DATE) BETWEEN $since AND $until",
            {"since": since, "until": until},
        ).df()
    finally:
        if pairs is not None:
            con.unregister("_readjust_div_pairs")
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
    stale: pd.DataFrame,
    dividends: pd.DataFrame,
    bars: pd.DataFrame,
    scales: dict[tuple[str, str, pd.Timestamp], float] | None = None,
) -> pd.DataFrame:
    """The factor each stale event puts on the adjusted closes before its ex-date.

    ``stale``: judged events (ticker, exchange, ex_date, split_ratio); ``bars``:
    the pairs' stored bars. A split gives ``1 / split_ratio``, a dividend
    ``1 - dividend / close`` with the last close before the ex-date; a day with
    both gives the product. An event that would give no factor in (0, 1] for a
    dividend, or none at all, keeps ``factor`` NaN and is not applied, as does
    one that is not a large split (those are judged by their move already) and
    takes more than ``BIG_EVENT`` off the price while the close on the first
    traded bar on or after the ex-date fell by less than half of that.
    ``scales`` multiplies an event's dividend first (``history_scales``: 100 for
    pounds on a pence close); a NaN scale (unit unknown) leaves it unapplied.
    Columns: ticker, exchange, ex_date, split_ratio, dividend (as listed),
    close_before, scale, factor, note (why an event is not applied).
    """
    columns = ["ticker", "exchange", "ex_date", "split_ratio", "dividend", "close_before", "scale", "factor", "note"]
    if stale.empty:
        return pd.DataFrame(columns=columns)
    e = _keyed(stale[["ticker", "exchange", "ex_date", "split_ratio"]], "ex_date")
    e["_order"] = range(len(e))
    b = _keyed(bars.loc[bars["close"] > 0, ["ticker", "exchange", "date", "close"]], "date")
    b = b.rename(columns={"close": "close_before"})
    e = pd.merge_asof(
        e.sort_values("ex_date"), b.sort_values("date"), left_on="ex_date", right_on="date",
        by=["ticker", "exchange"], direction="backward", allow_exact_matches=False,
    ).drop(columns="date")
    # The first traded bar on or after the ex-date (ELME's ex-date bar repeats the
    # last close without volume; the liquidation shows on the next one).
    traded = bars["close"] > 0
    if "volume" in bars.columns:
        traded &= bars["volume"].fillna(0) > 0
    on = _keyed(bars.loc[traded, ["ticker", "exchange", "date", "close"]], "date").rename(columns={"close": "close_on"})
    e = pd.merge_asof(
        e.sort_values("ex_date"), on.sort_values("date"),
        left_on="ex_date", right_on="date", by=["ticker", "exchange"], direction="forward",
    ).drop(columns="date")
    if dividends.empty:
        e["dividend"] = np.nan
    else:
        d = _keyed(dividends[["ticker", "exchange", "ex_date", "dividend"]], "ex_date")
        d = d.groupby(["ticker", "exchange", "ex_date"], as_index=False)["dividend"].sum()
        e = e.merge(d, on=["ticker", "exchange", "ex_date"], how="left")
    e = e.sort_values("_order").reset_index(drop=True)
    scales = scales or {}
    e["scale"] = [scales.get((t, x, pd.Timestamp(d)), 1.0) for t, x, d in zip(e["ticker"], e["exchange"], e["ex_date"])]
    ratio = e["split_ratio"].to_numpy(dtype=float)
    amount = e["dividend"].fillna(0).to_numpy(dtype=float)
    close = e["close_before"].to_numpy(dtype=float)
    scale = e["scale"].to_numpy(dtype=float)
    is_split = np.nan_to_num(ratio, nan=0.0) > 0
    is_div = amount > 0
    with np.errstate(divide="ignore", invalid="ignore"):
        keep = 1 - scale * amount / close
        factor = np.where(is_split, 1 / ratio, 1.0)
    sane = (keep > 0) & (keep <= 1)
    factor = np.where(is_div, np.where(sane, factor * keep, np.nan), factor)
    factor = np.where(is_split | is_div, factor, np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        big_split = is_split & (np.abs(np.log(np.where(is_split, ratio, 1.0))) >= BIG_SPLIT)
        fell = e["close_on"].to_numpy(dtype=float) / close - 1
    takes = 1 - factor
    unconfirmed = ~big_split & (takes > BIG_EVENT) & ~(fell <= -takes / 2)
    factor = np.where(unconfirmed, np.nan, factor)
    e["factor"] = factor
    e["note"] = np.select(
        [is_div & np.isnan(scale), is_div & ~(close > 0), is_div & ~sane, ~(is_split | is_div), unconfirmed],
        ["pounds or pence unknown", "no close before the ex-date", "no sane factor", "no amount or ratio",
         "the close did not fall by half of it"],
        default="",
    )
    e["dividend"] = e["dividend"].where(is_div)
    return e[columns]


def _keyed(frame: pd.DataFrame, when: str) -> pd.DataFrame:
    """``frame`` with string pair keys and ``when`` as datetime64[ns], for merges."""
    out = frame.copy()
    out["ticker"] = out["ticker"].astype(str).astype(object)
    out["exchange"] = out["exchange"].astype(str).astype(object)
    out[when] = pd.to_datetime(out[when]).astype("datetime64[ns]")
    return out


def _event_step(log_ratio: np.ndarray, on: int) -> float | None:
    """The step (as a price ratio) a history's ``adjusted_close / close`` takes
    across the event whose first bar on or after the ex-date is ``on``: the mean
    log ratio over ``STEP_BARS`` bars ending ``EARLY_BARS`` + 1 bars before it,
    less that over ``STEP_BARS`` bars from it (EODHD steps some dividends early;
    a ratio flipping between two values does not decide it). None without bars
    for it or without a step of at least ``GUARD_STEP``."""
    last_before = on - EARLY_BARS - 1
    if last_before < 0 or on >= len(log_ratio):
        return None
    before = log_ratio[max(0, last_before - STEP_BARS + 1) : last_before + 1].mean()
    after = log_ratio[on : on + STEP_BARS].mean()
    step = math.exp(before - after)
    return step if 0 < step < math.exp(-GUARD_STEP) else None


def _nearest_scale(amount: float, close: float, step: float, within: float | None = None) -> float | None:
    """The scale of ``PENCE_SCALES`` whose yield ``scale * amount / close`` is
    nearest (in logs) the one ``step`` shows; None if none is sane, or none is
    within a factor ``exp(within)`` of it."""
    if not (amount > 0 and close > 0):
        return None
    target = math.log(1 - step)
    sane = [s for s in PENCE_SCALES if 0 < s * amount / close < 1]
    if not sane:
        return None
    best = min(sane, key=lambda s: abs(math.log(s * amount / close) - target))
    if within is not None and abs(math.log(best * amount / close) - target) >= within:
        return None
    return best


def history_scales(
    stale: pd.DataFrame, history: pd.DataFrame, bars: pd.DataFrame
) -> dict[tuple[str, str, pd.Timestamp], float]:
    """Pounds or pence from the pair's own history: for each stale dividend of a
    ``PENCE_EXCHANGES`` pair, the scale EODHD's adjustment of the pair's last
    ``HISTORY_VOTES`` earlier dividends implies (each read by ``_event_step``
    on ``bars``, a scale counted only when its yield is within a factor 2 of the
    step), the most common one, the latest on a tie. ``history``: the pair's
    dividends of all dates. An event no earlier dividend shows the unit of is
    left out."""
    out: dict[tuple[str, str, pd.Timestamp], float] = {}
    lse = stale[stale["exchange"].isin(PENCE_EXCHANGES)]
    if lse.empty or history.empty:
        return out
    h = _keyed(history[["ticker", "exchange", "ex_date", "dividend"]], "ex_date")
    h = h.groupby(["ticker", "exchange", "ex_date"], as_index=False)["dividend"].sum()
    b = _keyed(bars.loc[(bars["close"] > 0) & (bars["adjusted_close"] > 0), ["ticker", "exchange", "date", "close", "adjusted_close"]], "date")
    for (ticker, exchange), events in _keyed(lse, "ex_date").groupby(["ticker", "exchange"]):
        mine = b[(b["ticker"] == ticker) & (b["exchange"] == exchange)].sort_values("date")
        if mine.empty:
            continue
        dates = mine["date"].to_numpy()
        closes = mine["close"].to_numpy(dtype=float)
        log_ratio = np.log(mine["adjusted_close"].to_numpy(dtype=float) / closes)
        votes: list[tuple[pd.Timestamp, float]] = []
        for prior in h[(h["ticker"] == ticker) & (h["exchange"] == exchange)].itertuples(index=False):
            on = int(np.searchsorted(dates, np.datetime64(prior.ex_date), side="left"))
            step = _event_step(log_ratio, on) if on > 0 else None
            if step is None:
                continue
            scale = _nearest_scale(prior.dividend, closes[on - 1], step, within=math.log(2))
            if scale is not None:
                votes.append((pd.Timestamp(prior.ex_date), scale))
        for ex in events["ex_date"]:
            earlier = [s for d, s in sorted(votes) if d < ex][-HISTORY_VOTES:]
            if earlier:
                counts = {s: earlier.count(s) for s in earlier}
                top = max(counts.values())
                out[(ticker, exchange, pd.Timestamp(ex))] = next(s for s in reversed(earlier) if counts[s] == top)
    return out


def dividend_scales(
    stale: pd.DataFrame, dividends: pd.DataFrame, bars: pd.DataFrame, vendor: pd.DataFrame
) -> dict[tuple[str, str, pd.Timestamp], float]:
    """Pounds or pence: for each dividend of a ``PENCE_EXCHANGES`` pair, the
    scale of ``PENCE_SCALES`` whose yield on ``bars``' last close before the
    ex-date is nearest (in logs) the step ``vendor`` (EODHD's re-fetched rows)
    puts on it: its mean log ratio over ``STEP_BARS`` bars ending ``EARLY_BARS``
    + 1 bars before the first bar on or after the ex-date, less that over
    ``STEP_BARS`` bars from that bar. An event without such a step (one of at least
    ``GUARD_STEP`` in logs) is left out, its dividend read as listed."""
    out: dict[tuple[str, str, pd.Timestamp], float] = {}
    if stale.empty or vendor.empty:
        return out
    b = bars.copy()
    b["date"] = pd.to_datetime(b["date"])
    v = vendor[(vendor["close"] > 0) & (vendor["adjusted_close"] > 0)].copy()
    v["date"] = pd.to_datetime(v["date"])
    v["ratio"] = v["adjusted_close"] / v["close"]
    d = dividends.copy()
    d["ex_date"] = pd.to_datetime(d["ex_date"])
    for ev in stale.itertuples(index=False):
        if ev.exchange not in PENCE_EXCHANGES:
            continue
        ex = pd.Timestamp(ev.ex_date)
        amount = d.loc[(d["ticker"] == ev.ticker) & (d["exchange"] == ev.exchange) & (d["ex_date"] == ex), "dividend"].sum()
        mine = b[(b["ticker"] == ev.ticker) & (b["exchange"] == ev.exchange) & (b["date"] < ex) & (b["close"] > 0)]
        theirs = v[(v["ticker"] == ev.ticker) & (v["exchange"] == ev.exchange)].sort_values("date").reset_index(drop=True)
        on = theirs.index[theirs["date"] >= ex]
        if amount <= 0 or mine.empty or not len(on) or on[0] < EARLY_BARS + 1:
            continue
        step = _event_step(np.log(theirs["ratio"].to_numpy(dtype=float)), int(on[0]))
        if step is None:  # rounding, or EODHD did not adjust it
            continue
        scale = _nearest_scale(amount, float(mine.sort_values("date")["close"].iloc[-1]), step)
        if scale is not None:
            out[(ev.ticker, ev.exchange, ex)] = scale
    return out


def apply_factors(frame: pd.DataFrame, factors: pd.DataFrame) -> pd.DataFrame:
    """``frame`` (a lane's price rows) with each factor applied to its pair's
    ``adjusted_close`` before the ex-date; other rows and columns untouched."""
    out = frame.copy()
    f = factors.dropna(subset=["factor"])
    if f.empty or out.empty:
        return out
    f = _keyed(f[["ticker", "exchange", "ex_date", "factor"]], "ex_date")
    f = f.groupby(["ticker", "exchange", "ex_date"], as_index=False)["factor"].prod()
    f = f.sort_values(["ticker", "exchange", "ex_date"]).reset_index(drop=True)
    # A bar is scaled by every event of its pair after it: the product of the
    # factors of the first such event and all later ones.
    f["log_factor"] = np.log(f["factor"].to_numpy(dtype=float))
    later_first = f.iloc[::-1].groupby(["ticker", "exchange"], sort=False)["log_factor"].cumsum()
    f["mult"] = np.exp(later_first)  # aligned on f's index
    tickers = out["ticker"].astype(str)
    rows = np.flatnonzero(tickers.isin(set(f["ticker"])).to_numpy())
    sub = pd.DataFrame(
        {
            "ticker": tickers.iloc[rows].to_numpy(dtype=object),
            "exchange": out["exchange"].astype(str).iloc[rows].to_numpy(dtype=object),
            "date": pd.to_datetime(out["date"].iloc[rows]).astype("datetime64[ns]").to_numpy(),
            "row": rows,
        }
    )
    j = pd.merge_asof(
        sub.sort_values("date"), f[["ticker", "exchange", "ex_date", "mult"]].sort_values("ex_date"),
        left_on="date", right_on="ex_date", by=["ticker", "exchange"],
        direction="forward", allow_exact_matches=False,
    )
    values = out["adjusted_close"].to_numpy(dtype=float, copy=True)
    values[j["row"].to_numpy()] *= j["mult"].fillna(1.0).to_numpy()
    out["adjusted_close"] = values
    return out


def restore_rows(
    current: pd.DataFrame,
    kept: pd.DataFrame,
    pairs: Sequence[Pair],
    *,
    reset_after: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """``current`` with each pair's rows through ``kept``'s last date for it
    replaced by ``kept``'s; its later rows stay. Sorted like the fetchers write.

    ``reset_after``: the later rows get ``adjusted_close = close``, as the bulk
    refresh writes them; a re-fetch may have adjusted them for an event after
    them, which is then applied again with the earlier rows.

    Returns the frame and a summary (ticker, exchange, rows_kept, first, last,
    rows_replaced). A pair ``kept`` lacks is left as it is (rows_kept 0).
    """
    missing = [c for c in current.columns if c not in kept.columns]
    if missing:
        raise ValueError(f"the copy lacks columns {missing}")
    kept = kept[list(current.columns)]
    if reset_after:
        current = current.copy()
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
        if reset_after:
            later = mine & ~through
            current.loc[later, "adjusted_close"] = current.loc[later, "close"]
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
class KeepPlan:
    """What readjust does to one lane's kept pairs (pinned, or a rejected re-fetch)."""

    lane: str
    restored: pd.DataFrame | None  # the kept rows to put back (all columns), or None
    restore_summary: pd.DataFrame | None
    factors: pd.DataFrame
    reset_after: bool = False  # see restore_rows

    @property
    def empty(self) -> bool:
        return self.restored is None and self.factors.dropna(subset=["factor"]).empty


def _plan_keep(
    con: Any,
    lane: str,
    pairs: Sequence[Pair],
    *,
    as_of: date,
    days: int,
    kept_from: Path | None,
    starts: dict[Pair, pd.Timestamp] | None,
    reset_after: bool,
    restore: Sequence[Pair] | None = None,
) -> KeepPlan:
    """Restore ``restore`` (default: all ``pairs``) from ``kept_from`` (a lane
    file), then the local factors of ``pairs``' stale events with an ex-date in
    the last ``days`` days (and on or after ``starts[pair]`` where given)."""
    prices = _output(lane, "prices")
    no_factors = local_factors(pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    if not pairs or prices is None or not prices.exists():
        return KeepPlan(lane, None, None, no_factors, reset_after)
    bars = pair_rows(con, prices, pairs)
    vendor = bars if reset_after else pd.DataFrame()  # a rejected re-fetch: EODHD's rows
    restored = summary = None
    to_restore = list(pairs if restore is None else restore)
    if kept_from is not None and to_restore:
        restored = pair_rows(con, kept_from, to_restore)
        bars, summary = restore_rows(bars, restored, to_restore, reset_after=reset_after)
    since = as_of - timedelta(days=days)
    events = load_events(con, lane, since, as_of)
    wanted = set(pairs)
    starts = starts or {}
    keep = [
        (t, x) in wanted and ((t, x) not in starts or pd.Timestamp(e) >= starts[(t, x)])
        for t, x, e in zip(events["ticker"], events["exchange"], events["ex_date"])
    ]
    events = events[keep]
    judged = judge(events, bars)
    stale = judged[judged["stale"]] if not judged.empty else judged
    dividends = load_dividend_amounts(con, lane, since, as_of, pairs)
    scales = _units(con, lane, stale, dividends, bars, vendor, as_of)
    factors = local_factors(stale, dividends, bars, scales)
    return KeepPlan(lane, restored, summary, factors, reset_after)


def _units(
    con: Any,
    lane: str,
    stale: pd.DataFrame,
    dividends: pd.DataFrame,
    bars: pd.DataFrame,
    vendor: pd.DataFrame,
    as_of: date,
) -> dict[tuple[str, str, pd.Timestamp], float]:
    """The scale of each stale London dividend: from the pair's earlier
    dividends (``history_scales``), else from EODHD's step on it in ``vendor``
    (rows of a rejected re-fetch), else NaN (unit unknown: not applied)."""
    lse = stale[stale["exchange"].isin(PENCE_EXCHANGES)] if not stale.empty else stale
    if lse.empty or dividends.empty:
        return {}
    pairs = list(dict.fromkeys(zip(lse["ticker"], lse["exchange"])))
    history = load_dividend_amounts(con, lane, HISTORY_FROM, as_of, pairs)
    scales = history_scales(lse, history, bars)
    if not vendor.empty:
        for key, scale in dividend_scales(lse, dividends, bars, vendor).items():
            scales.setdefault(key, scale)
    paid = {(t, x, pd.Timestamp(d)) for t, x, d, a in dividends.itertuples(index=False) if a > 0}
    for t, x, ex in zip(lse["ticker"], lse["exchange"], lse["ex_date"]):
        key = (t, x, pd.Timestamp(ex))
        if key in paid and key not in scales:
            scales[key] = float("nan")
    return scales


def plan_local(
    con: Any,
    lane: str,
    pairs: Sequence[Pair],
    pins: Sequence[Pin],
    *,
    as_of: date,
    days: int,
    restore_from: Path | None = None,
) -> KeepPlan:
    """What readjust writes to ``lane``: the stale events of the last ``days``
    days of ``pairs`` and of the lane's pinned pairs (from the pin's
    ``adjust_from``) applied to the stored history, the pinned pairs' history
    first put back from ``restore_from`` (a lane file) when given."""
    lane_pins = [p for p in pins if p.lane == lane]
    pinned = [p.pair for p in lane_pins]
    return _plan_keep(
        con,
        lane,
        list(dict.fromkeys([*pairs, *pinned])),
        as_of=as_of,
        days=days,
        kept_from=restore_from,
        starts={p.pair: pd.Timestamp(p.adjust_from) for p in lane_pins},
        reset_after=False,
        restore=pinned,
    )


def plan_pinned(
    con: Any,
    lane: str,
    pins: Sequence[Pin],
    *,
    as_of: date,
    days: int,
    restore_from: Path | None = None,
) -> KeepPlan:
    """``plan_local`` for ``lane``'s pinned pairs alone."""
    return plan_local(con, lane, [], pins, as_of=as_of, days=days, restore_from=restore_from)


def plan_rejected(
    con: Any, lane: str, pairs: Sequence[Pair], kept_from: Path, *, as_of: date, days: int
) -> KeepPlan:
    """Put the stored history of re-fetches the guard rejected back from
    ``kept_from`` and apply their stale events of the last ``days`` days here."""
    return _plan_keep(
        con, lane, pairs, as_of=as_of, days=days, kept_from=kept_from, starts=None, reset_after=True
    )


def apply_kept(plan: KeepPlan) -> None:
    """Write ``plan`` into the lane's price file (one atomic rewrite)."""
    path = _output(plan.lane, "prices")
    if plan.empty or path is None:
        return
    frame = pd.read_parquet(path)
    if plan.restored is not None and plan.restore_summary is not None:
        pairs = list(zip(plan.restore_summary["ticker"], plan.restore_summary["exchange"]))
        frame, _ = restore_rows(frame, plan.restored, pairs, reset_after=plan.reset_after)
    frame = apply_factors(frame, plan.factors)
    _atomic.to_parquet(frame, path, index=False)


def ratio_flips(frame: pd.DataFrame) -> pd.Series:
    """Bars per (ticker, exchange) on which ``adjusted_close / close`` steps by
    more than ``GUARD_STEP`` and steps back on the next bar (pure)."""
    keys = ["ticker", "exchange"]
    b = frame[(frame["close"] > 0) & (frame["adjusted_close"] > 0)].sort_values([*keys, "date"])
    if b.empty:
        return pd.Series(dtype="int64")
    lr = np.log(b["adjusted_close"] / b["close"])
    step = lr.groupby([b["ticker"], b["exchange"]], sort=False).diff()
    nxt = step.groupby([b["ticker"], b["exchange"]], sort=False).shift(-1)
    big = np.maximum(step.abs(), nxt.abs())
    flip = (
        (step.abs() > GUARD_STEP)
        & (nxt.abs() > GUARD_STEP)
        & (np.sign(step) != np.sign(nxt))
        & ((step + nxt).abs() < 0.25 * big)
    )
    return flip.groupby([b["ticker"], b["exchange"]]).sum().astype("int64")


def judge_refetch(before: pd.DataFrame, after: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Each pair of ``before`` (its stored rows) judged against ``after`` (the
    re-fetched rows) on the dates through ``before``'s last one (pure).

    ``events``: ticker, exchange, ex_date of the events the re-fetch may bring;
    returns that moved within ``GUARD_WINDOW`` of one are not counted. Columns:
    ticker, exchange, rows (dates both have), lost, flips_before, flips_after,
    changed, reject, why.
    """
    keys = ["ticker", "exchange"]
    columns = [*keys, "rows", "lost", "flips_before", "flips_after", "changed", "reject", "why"]
    if before.empty:
        return pd.DataFrame(columns=columns)
    b = before[[*keys, "date", "close", "adjusted_close"]].copy()
    a = after[[*keys, "date", "close", "adjusted_close"]].copy()
    b["date"] = pd.to_datetime(b["date"])
    a["date"] = pd.to_datetime(a["date"])
    last = b.groupby(keys)["date"].max().rename("last").reset_index()
    a = a.merge(last, on=keys)
    a = a[a["date"] <= a["last"]].drop(columns="last")
    j = b.merge(a, on=[*keys, "date"], how="left", suffixes=("_b", "_a"))
    j["lost"] = j["close_a"].isna() & (j["close_b"] > 0)
    both = j[j["close_a"].notna()].sort_values([*keys, "date"]).reset_index(drop=True)

    def side(suffix: str) -> pd.DataFrame:
        return both[[*keys, "date", f"close{suffix}", f"adjusted_close{suffix}"]].rename(
            columns={f"close{suffix}": "close", f"adjusted_close{suffix}": "adjusted_close"}
        )

    grouped = both.groupby(keys, sort=False)
    r_b = grouped["adjusted_close_b"].pct_change(fill_method=None)
    r_a = grouped["adjusted_close_a"].pct_change(fill_method=None)
    moved = (r_a - r_b).abs() > GUARD_MOVE
    exempt = pd.Series(False, index=both.index)
    if not events.empty and moved.any():
        e = events[[*keys, "ex_date"]].copy()
        e["ex_date"] = pd.to_datetime(e["ex_date"])
        rows = both.loc[moved, [*keys, "date"]].reset_index().merge(e, on=keys)
        lo, hi = GUARD_WINDOW
        near = rows[
            (rows["date"] >= rows["ex_date"] - pd.Timedelta(days=lo))
            & (rows["date"] <= rows["ex_date"] + pd.Timedelta(days=hi))
        ]
        exempt.loc[near["index"].unique()] = True
    both["changed"] = moved & ~exempt
    out = j.groupby(keys)["lost"].sum().astype("int64").to_frame()
    out["rows"] = both.groupby(keys).size()
    out["flips_before"] = ratio_flips(side("_b"))
    out["flips_after"] = ratio_flips(side("_a"))
    out["changed"] = both.groupby(keys)["changed"].sum()
    out = out.fillna(0).astype("int64").reset_index()
    extra = out["flips_after"] - out["flips_before"]
    reasons = []
    for flips, changed, lost in zip(extra, out["changed"], out["lost"]):
        why = []
        if flips >= GUARD_FLIPS:
            why.append(f"ratio flips on {flips} more bars")
        if changed >= GUARD_CHANGED:
            why.append(f"{changed} daily returns moved by over {GUARD_MOVE:.0%}")
        if lost >= GUARD_LOST:
            why.append(f"{lost} stored dates gone")
        reasons.append("; ".join(why))
    out["why"] = reasons
    out["reject"] = out["why"] != ""
    return out[columns]


def snapshot_rows(con: Any, prices: Path, pairs: Sequence[Pair], out: Path) -> None:
    """Copy ``pairs``' rows of the price file ``prices`` to ``out`` (parquet)."""
    keys = pd.DataFrame(list(pairs), columns=["ticker", "exchange"])
    con.register("_readjust_snap_pairs", keys)
    try:
        con.execute(
            f"COPY (SELECT p.* FROM read_parquet('{prices.as_posix()}') p "
            "JOIN _readjust_snap_pairs k ON k.ticker = p.ticker AND k.exchange = p.exchange) "
            f"TO '{out.as_posix()}' (FORMAT parquet)"
        )
    finally:
        con.unregister("_readjust_snap_pairs")


def changed_pairs(con: Any, kept: Path, prices: Path) -> list[Pair]:
    """The pairs with a row of ``kept`` that ``prices`` lacks or holds otherwise."""
    rows = con.execute(
        "SELECT DISTINCT ticker, exchange FROM ("
        f"SELECT ticker, exchange, date, close, adjusted_close FROM read_parquet('{kept.as_posix()}') "
        "EXCEPT "
        f"SELECT ticker, exchange, date, close, adjusted_close FROM read_parquet('{prices.as_posix()}')"
        ") ORDER BY exchange, ticker"
    ).fetchall()
    return [(str(t), str(x)) for t, x in rows]


def check_refetch(
    con: Any, lane: str, kept: Path, pairs: Sequence[Pair], events: pd.DataFrame
) -> pd.DataFrame:
    """``judge_refetch`` of ``pairs``: their rows in ``kept`` (a copy taken before
    the re-fetch) against the lane's price file now, ``GUARD_CHUNK`` at a time."""
    prices = _output(lane, "prices")
    parts = []
    if prices is not None and prices.exists():
        for start in range(0, len(pairs), GUARD_CHUNK):
            chunk = list(pairs[start : start + GUARD_CHUNK])
            wanted = set(chunk)
            ev = events[[(t, x) in wanted for t, x in zip(events["ticker"], events["exchange"])]]
            parts.append(judge_refetch(pair_rows(con, kept, chunk), pair_rows(con, prices, chunk), ev))
    parts = [p for p in parts if not p.empty]
    if not parts:
        return judge_refetch(pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    return pd.concat(parts, ignore_index=True)


def save_rejected(
    con: Any, lane: str, pairs: Sequence[Pair], stamp: str, folder: Path | None = None
) -> Path:
    """Keep the rejected re-fetched rows of ``pairs`` for review; returns the file."""
    out = (folder or REJECTED_DIR) / f"{stamp}_{lane}.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    prices = _output(lane, "prices")
    assert prices is not None
    _atomic.to_parquet(pair_rows(con, prices, pairs), out, index=False)
    return out
