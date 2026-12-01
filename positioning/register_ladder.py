"""The per-fund short ladder on the public registers (DD-003 WP18).

A register row is a holder's net short position in an issuer, in percent of
the share capital, on ``position_date``, visible to the public from
``published_from``. Per ``(market, holder, isin)`` the rows form a step
series; the DD-001 kernel runs on it with **percent of share capital as the
quantity unit** (the regulator's percentage is split-neutral by construction)
and the local close on the position date as the lot price, giving each
fund's position its FIFO age, cost and profit (SPEC's G6 and G7 with real
identity) and its flow (G4 with identity).

Rules fixed here:

- exact duplicate rows are dropped; of several rows for one holder, ISIN and
  position date the last in the file stands;
- a row below the publication threshold (``net_short_pct < 0.5``) is the
  last visible level of the position (the regulator discloses the crossing
  down once): the ladder takes it as a partial close and the issuer panel
  stops counting the holder from that row on;
- visibility is monotone: a row is visible from the latest ``published_from``
  of every row of the pair up to it in position-date order, so a late
  correction cannot leak backwards (``visible_from``);
- the first visible row is a seed lot: how long the fund was short below the
  threshold is unknown, and ``seed_share`` carries that forward;
- rows without a close on or before the position date are skipped (the
  issuer has no price history there); a pair with no priced row is left out;
- a row the regulator dropped (``withdrawn_on``, :mod:`registers.common`) is
  visible until it was withdrawn and not after. A pair's withdrawal dates cut
  its history into **vintages**: vintage ``j`` holds the rows still published
  from its start, its ladder runs on those rows alone, and it emits the rows
  becoming visible inside it. On a withdrawal day the pair's position is
  restated (``restated``): the latest row of the new vintage already visible
  is emitted again on that day (with no flow), or an empty position when none
  is. A pair without a withdrawal is one vintage, exactly as before.

The issuer panel (``issuer_panel``) is daily and point in time: on day ``d``
the holders are those whose latest visible row (``visible_from <= d``) is at
or above the threshold; ``level`` is their summed percent, ``age_days`` the
percent-weighted FIFO age aged to ``d``, ``profit_pct`` the percent-weighted
short profit marked at ``d``'s close, ``flow`` the summed percent change of
the rows that became visible on ``d``, ``entries`` and ``exits`` the holders
crossing the threshold on ``d`` (a restatement changes the level and can enter
or exit a holder, but adds no flow).
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Mapping

import numpy as np
import pandas as pd

from positioning.ladder import SHORT, Observation, run_ladder

THRESHOLD_PCT = 0.5
#: A publication more than this many days after the position date is late (flagged, not dropped).
LATE_DAYS = 5
_NO_GAP = 10**9

FUND_COLUMNS: tuple[str, ...] = (
    "market", "holder", "isin", "position_date", "published_from", "visible_from", "lag_days", "late",
    "pct", "below_threshold", "flow", "inventory", "n_lots", "wavg_age_days", "cost_basis", "profit_pct",
    "seed_share", "lot_price", "realised", "reset", "withdrawn_on", "restated",
)
PAIR: list[str] = ["market", "holder", "isin"]
PANEL_COLUMNS: tuple[str, ...] = (
    "market", "isin", "date", "n_holders", "level", "flow", "entries", "exits", "age_days", "profit_pct", "close",
)


def prepare_rows(register: pd.DataFrame) -> pd.DataFrame:
    """Deduplicate, order and date the visibility of the register's rows, per pair and vintage.

    Adds ``vintage`` (0 for a pair without a withdrawal), ``vintage_from`` and
    ``vintage_to`` (the withdrawal days bounding it, ``NaT`` when open) and
    ``withdrawn_on`` (``NaT`` for a row still published); a row present in
    several vintages appears once per vintage.
    """
    frame = register.copy()
    if "withdrawn_on" not in frame.columns:
        frame["withdrawn_on"] = None
    frame = frame.drop_duplicates()
    frame["position_date"] = pd.to_datetime(frame["position_date"])
    frame["published_from"] = pd.to_datetime(frame["published_from"])
    frame["withdrawn_on"] = pd.to_datetime(frame["withdrawn_on"]).astype(frame["published_from"].dtype)
    frame = _vintages(frame.reset_index(drop=True))
    frame = frame.drop_duplicates([*PAIR, "vintage", "position_date"], keep="last")
    frame = frame.sort_values([*PAIR, "vintage", "position_date"], kind="stable").reset_index(drop=True)
    frame["visible_from"] = frame.groupby([*PAIR, "vintage"], sort=False)["published_from"].cummax()
    frame["lag_days"] = (frame["published_from"] - frame["position_date"]).dt.days
    frame["late"] = frame["lag_days"] > LATE_DAYS
    frame["below_threshold"] = frame["net_short_pct"] < THRESHOLD_PCT
    return frame


def _withdrawal_bounds(withdrawn_on: pd.Series) -> list[tuple[pd.Timestamp | None, pd.Timestamp | None]]:
    """The ``(start, end)`` of each vintage of a pair (``None``: open) from its rows' withdrawal days."""
    cuts: list[pd.Timestamp | None] = [pd.Timestamp(c) for c in sorted(withdrawn_on.dropna().unique())]
    bounds = [None, *cuts, None]
    return list(zip(bounds[:-1], bounds[1:]))


def _stamped(rows: pd.DataFrame, vintage: int, start: pd.Timestamp | None, end: pd.Timestamp | None) -> pd.DataFrame:
    out = rows.copy()
    out["vintage"] = vintage
    out["vintage_from"] = pd.Series(start, index=out.index, dtype="datetime64[ns]")
    out["vintage_to"] = pd.Series(end, index=out.index, dtype="datetime64[ns]")
    return out


def _vintages(frame: pd.DataFrame) -> pd.DataFrame:
    """Each row once per vintage of its pair that still holds it, in the original row order."""
    frame = _stamped(frame, 0, None, None)
    touched = frame.loc[frame["withdrawn_on"].notna(), PAIR].drop_duplicates()
    if touched.empty:
        return frame
    keys = pd.MultiIndex.from_frame(frame[PAIR])
    affected = keys.isin(pd.MultiIndex.from_frame(touched))
    pieces = [frame[~affected]]
    for _, pair in frame[affected].groupby(PAIR, sort=False):
        for j, (start, end) in enumerate(_withdrawal_bounds(pair["withdrawn_on"])):
            held = pair if start is None else pair[pair["withdrawn_on"].isna() | (pair["withdrawn_on"] > start)]
            pieces.append(_stamped(held, j, start, end))
    # back in the original order within each vintage, so "the last row of a position date stands" still holds
    out = pd.concat(pieces)
    return out.iloc[np.lexsort((out.index.to_numpy(), out["vintage"].to_numpy()))].reset_index(drop=True)


def _asof_close(closes: pd.Series, day: pd.Timestamp) -> float | None:
    idx = closes.index.searchsorted(day, side="right") - 1
    if idx < 0:
        return None
    value = float(closes.iloc[idx])
    return value if value > 0 else None


def fund_ladder(pair: pd.DataFrame, closes: pd.Series) -> list[dict[str, Any]]:
    """The kernel over one holder's rows in one ISIN; ``closes`` is a date-indexed, sorted series."""
    observations: list[Observation] = []
    kept: list[pd.Series] = []
    for _, row in pair.iterrows():
        price = _asof_close(closes, row["position_date"])
        if price is None:
            continue
        observations.append(Observation(row["position_date"].date(), float(row["net_short_pct"]), price, price))
        kept.append(row)
    if not observations:
        return []
    ladder = run_ladder(observations, side=SHORT, max_gap=_NO_GAP)
    out: list[dict[str, Any]] = []
    for row, obs, lad in zip(kept, observations, ladder):
        out.append(
            {
                "market": row["market"], "holder": row["holder"], "isin": row["isin"],
                "position_date": row["position_date"], "published_from": row["published_from"],
                "visible_from": row["visible_from"], "lag_days": int(row["lag_days"]), "late": bool(row["late"]),
                "pct": float(row["net_short_pct"]), "below_threshold": bool(row["below_threshold"]),
                "flow": lad.flow, "inventory": lad.inventory, "n_lots": lad.n_lots, "wavg_age_days": lad.wavg_age_days,
                "cost_basis": lad.cost_basis, "profit_pct": lad.profit_pct, "seed_share": lad.seed_share,
                "lot_price": obs.lot_price, "realised": lad.realised, "reset": lad.reset,
                "withdrawn_on": row.get("withdrawn_on", pd.NaT), "restated": False,
            }
        )
    return out


def pair_ladder(pair: pd.DataFrame, closes: pd.Series) -> list[dict[str, Any]]:
    """One holder's rows in one ISIN over its vintages (one vintage: :func:`fund_ladder`).

    A vintage left without rows (the pair's only rows were withdrawn) still
    restates the pair, as an empty position, on its first day.
    """
    if "withdrawn_on" not in pair.columns or pair["withdrawn_on"].isna().all():
        return fund_ladder(pair, closes)
    out: list[dict[str, Any]] = []
    for j, (start, end) in enumerate(_withdrawal_bounds(pair["withdrawn_on"])):
        ladder = fund_ladder(pair[pair["vintage"] == j], closes)
        if start is not None:
            before = [r for r in ladder if r["visible_from"] < start]
            out.append(_restatement(before[-1] if before else None, pair.iloc[0], start))
        out.extend(
            r for r in ladder
            if (start is None or r["visible_from"] >= start) and (end is None or r["visible_from"] < end)
        )
    return out


def _restatement(last: dict[str, Any] | None, pair_row: pd.Series, day: pd.Timestamp) -> dict[str, Any]:
    """The pair's position restated on a withdrawal day: the new vintage's latest visible row, or none."""
    if last is not None:
        return {**last, "visible_from": day, "flow": 0.0, "restated": True}
    return {
        "market": pair_row["market"], "holder": pair_row["holder"], "isin": pair_row["isin"],
        "position_date": day, "published_from": pd.NaT, "visible_from": day, "lag_days": 0, "late": False,
        "pct": 0.0, "below_threshold": True, "flow": 0.0, "inventory": 0.0, "n_lots": 0, "wavg_age_days": np.nan,
        "cost_basis": np.nan, "profit_pct": np.nan, "seed_share": np.nan, "lot_price": np.nan, "realised": 0.0,
        "reset": False, "withdrawn_on": pd.NaT, "restated": True,
    }


def fund_ladders(rows: pd.DataFrame, closes_by_isin: Mapping[str, pd.Series]) -> pd.DataFrame:
    """Every pair's ladder; pairs whose ISIN has no close series are left out."""
    out: list[dict[str, Any]] = []
    for (_, _, isin), pair in rows.groupby(PAIR, sort=False):
        closes = closes_by_isin.get(isin)
        if closes is None or closes.empty:
            continue
        out.extend(pair_ladder(pair, closes))
    frame = pd.DataFrame(out, columns=list(FUND_COLUMNS))
    # one dtype whether or not any row was withdrawn (a column of NaT alone would infer another unit)
    frame["withdrawn_on"] = pd.to_datetime(frame["withdrawn_on"]).astype("datetime64[ns]")
    frame["restated"] = frame["restated"].astype(bool)
    return frame


def _issuer_events(fund_rows: pd.DataFrame) -> pd.DataFrame:
    """The issuer's state after each visible row, in visibility order (one row per visibility date).

    On one day a restatement comes before the rows becoming visible that day.
    """
    restated = fund_rows["restated"].eq(True) if "restated" in fund_rows.columns else pd.Series(False, index=fund_rows.index)
    rows = fund_rows.assign(_fresh=~restated).sort_values(["visible_from", "_fresh", "position_date"], kind="stable")
    state: dict[str, dict[str, float]] = {}
    events: list[dict[str, Any]] = []
    for day, group in rows.groupby("visible_from", sort=True):
        flow = entries = exits = 0.0
        for _, r in group.iterrows():
            was = state.get(r["holder"])
            visible = not r["below_threshold"] and r["inventory"] > 0
            if visible:
                age_offset = float(r["wavg_age_days"]) - r["position_date"].toordinal()
                state[r["holder"]] = {"pct": r["inventory"], "age_offset": age_offset, "inv_cost": 1.0 / float(r["cost_basis"])}
                if was is None:
                    entries += 1
            elif was is not None:
                del state[r["holder"]]
                exits += 1
            if r["_fresh"]:
                flow += float(r["flow"]) if not r["reset"] else float(r["inventory"])
        total = sum(s["pct"] for s in state.values())
        events.append(
            {
                "date": day, "n_holders": len(state), "level": total, "flow": flow, "entries": entries, "exits": exits,
                "age_offset": (sum(s["pct"] * s["age_offset"] for s in state.values()) / total) if total > 0 else np.nan,
                "inv_cost": (sum(s["pct"] * s["inv_cost"] for s in state.values()) / total) if total > 0 else np.nan,
            }
        )
    return pd.DataFrame(events)


def issuer_panel(fund_rows: pd.DataFrame, dates: pd.DatetimeIndex, closes_by_isin: Mapping[str, pd.Series]) -> pd.DataFrame:
    """The daily point-in-time issuer panel over ``dates`` (the market's trading days)."""
    dates = pd.DatetimeIndex(dates).sort_values()
    out: list[pd.DataFrame] = []
    for (market, isin), group in fund_rows.groupby(["market", "isin"], sort=False):
        events = _issuer_events(group)
        if events.empty:
            continue
        first = events["date"].min()
        index = dates[dates >= first]
        if index.empty:
            continue
        by_day = events.set_index("date")
        # events on non-trading days roll to the next trading day
        positions = index.searchsorted(by_day.index.to_numpy(), side="left")
        keep = positions < len(index)
        by_day = by_day[keep]
        by_day.index = index[positions[keep]]
        flows = by_day[["flow", "entries", "exits"]].groupby(level=0).sum().reindex(index).fillna(0.0)
        state = by_day[["n_holders", "level", "age_offset", "inv_cost"]].groupby(level=0).last().reindex(index).ffill()
        closes = closes_by_isin.get(isin)
        close = closes.reindex(index).ffill() if closes is not None else pd.Series(np.nan, index=index)
        ordinal = pd.Series([d.toordinal() for d in index], index=index, dtype=float)
        panel = pd.DataFrame(
            {
                "market": market, "isin": isin, "date": index,
                "n_holders": state["n_holders"].fillna(0).astype(int).to_numpy(),
                "level": state["level"].fillna(0.0).to_numpy(),
                "flow": flows["flow"].to_numpy(), "entries": flows["entries"].astype(int).to_numpy(), "exits": flows["exits"].astype(int).to_numpy(),
                "age_days": (state["age_offset"] + ordinal).where(state["level"] > 0).to_numpy(),
                "profit_pct": (1.0 - close * state["inv_cost"]).where(state["level"] > 0).to_numpy(),
                "close": close.to_numpy(),
            }
        )
        out.append(panel)
    if not out:
        return pd.DataFrame(columns=list(PANEL_COLUMNS))
    return pd.concat(out, ignore_index=True)[list(PANEL_COLUMNS)]
