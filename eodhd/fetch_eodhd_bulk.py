"""Bulk end-of-day refresh -- the fast path.

Instead of one HTTP request per ticker (tens of thousands, hours of wall-clock),
this pulls a whole exchange's latest trading day(s) in a single call via EODHD
``/eod-bulk-last-day/{EXCHANGE}`` and merges the new bars/events into the existing
parquets, advancing the same state sidecars the per-ticker fetchers use.

It is registry-driven: it iterates the lanes in ``eodhd_datasets.py``, derives the
set of exchanges from each lane's state sidecar, and shares one bulk cache across
lanes (so ``us_common`` and ``us_etf`` share the single ``US`` pull).

Scope / caveat:
- Handles prices, dividends, splits (the state-backed, per-ticker-today datasets).
  Fundamentals is refreshed separately by its own ``--update`` mode.
- Bulk appends new bars with the provider's adjustment of that day; it does NOT
  re-scale historical ``adjusted_close`` when a split or dividend goes ex.
  ``eodhd readjust`` (readjust.py) finds the events this leaves out and applies
  them to the stored history (no fetch); the daily job runs it nightly.
- A pair whose gap to today exceeds ``--days`` is skipped (never hole-punched) and
  reported; run the normal per-ticker refresh for those. "Gap" counts business
  days, so a Friday or Saturday coverage meeting a Monday window is no hole.
- Events (dividends, splits) re-read the whole ``--days`` window every run, so an
  event the vendor posts a few days late still lands (the merge drops repeats),
  and a complete scan advances every gap-free pair's coverage even when it had
  no event. Before 2026-11-22 coverage moved only for pairs that had an event,
  so a pair quiet for ``--days`` fell out of the window and every later event of
  it was dropped as a hole: from 2026-10-03 (when the daily job became bulk-only)
  almost no split or dividend was recorded (SNDK's 8:1 split of 2026-11-20,
  AAPL's and MSFT's November dividends).
- Only lanes with a bulk-refreshable dataset are valid targets (see
  ``BULK_LANES``); the day-keyed news corpus is refreshed by its own crawler.
- Without ``--run`` it is a dry-run: with an API key it queries the bulk
  endpoints to report what *would* be merged; without one it still plans the
  gap window offline from the state sidecars (nothing is written either way).

Usage:
    uv run python eodhd/fetch_eodhd_bulk.py            # dry-run plan
    uv run python eodhd/fetch_eodhd_bulk.py --run
    uv run python eodhd/fetch_eodhd_bulk.py us_common us_etf --kinds prices --run
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import _atomic
import pandas as pd
import requests  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).resolve().parent))
from eodhd_datasets import LANES, DatasetSpec, LaneConfig  # noqa: E402
from fetch_eodhd_eu_fundamentals import _get_api_key  # noqa: E402

BULK_URL = "https://eodhd.com/api/eod-bulk-last-day"
HTTP_TIMEOUT = 120
BULK_KINDS = ("prices", "dividends", "splits")
#: Event kinds: most pairs have no event on a given day, so a complete bulk scan
#: of a day is itself the evidence that a pair had none (see ``advance_state``).
EVENT_KINDS = ("dividends", "splits")
#: EODHD bills one /eod-bulk-last-day call as this many API units.
BULK_UNITS = 100
#: Lanes with at least one bulk-refreshable dataset (registry order). A lane
#: with none (the day-keyed news corpus) is not a valid target here.
BULK_LANES: tuple[str, ...] = tuple(
    name
    for name, lane in LANES.items()
    if any(ds.kind in BULK_KINDS for ds in lane.datasets)
)
KEY_COLS = ("ticker", "exchange")
# Identity keys: a row is "already present" iff it matches on ALL of these.
# Events include the value because a firm can have multiple distinct dividends
# (special + regular) or splits on the same ex-date -- keying on ex_date alone
# would collapse them and lose data.
OUTPUT_KEYS = {
    "prices": ["ticker", "exchange", "date"],
    "dividends": ["ticker", "exchange", "ex_date", "dividend", "unadjusted_dividend"],
    "splits": ["ticker", "exchange", "ex_date", "split_factor"],
}
Pair = tuple[str, str]

PRICE_COLUMNS = [
    "date",
    "open",
    "high",
    "low",
    "close",
    "adjusted_close",
    "volume",
    "ticker",
    "exchange",
]
DIVIDEND_COLUMNS = [
    "ticker",
    "exchange",
    "ex_date",
    "declaration_date",
    "record_date",
    "payment_date",
    "period",
    "dividend",
    "unadjusted_dividend",
    "currency",
]
SPLIT_COLUMNS = [
    "ticker",
    "exchange",
    "ex_date",
    "split_factor",
    "numerator",
    "denominator",
    "split_ratio",
]


# --------------------------------------------------------------------------- #
# pure parsing / normalization
# --------------------------------------------------------------------------- #
def parse_split(value: Any) -> tuple[float | None, float | None, float | None]:
    """Parse an EODHD split string ``"10.000000/1.000000"`` -> (num, den, ratio)."""
    if not value or "/" not in str(value):
        return None, None, None
    try:
        num_s, den_s = str(value).split("/", 1)
        num, den = float(num_s), float(den_s)
    except ValueError:
        return None, None, None
    ratio = num / den if den else None
    return num, den, ratio


def _num(value: Any) -> float | None:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


def _freshness_series(state: pd.DataFrame, col: str) -> pd.Series:
    """The lane's 'how far do we have data' column as datetimes (NaT if absent).

    Keyed off the dataset's ``freshness_col`` -- ``latest_data_date`` for prices
    (the actual last bar) and ``coverage_through`` for events. Using the real
    last-bar date matters: the per-ticker fetchers set ``coverage_through`` to
    the query ceiling, which can run *ahead* of the last bar when a fetch happens
    before that day's close -- keying the gap off it would then skip the day.
    """
    if col in state.columns:
        return pd.to_datetime(state[col], errors="coerce")
    return pd.Series(pd.NaT, index=state.index)


def normalize_prices(rows: list[dict]) -> pd.DataFrame:
    """Bulk price rows -> the prices_daily schema."""
    out = []
    for r in rows:
        out.append(
            {
                "date": r.get("date"),
                "open": _num(r.get("open")),
                "high": _num(r.get("high")),
                "low": _num(r.get("low")),
                "close": _num(r.get("close")),
                "adjusted_close": _num(r.get("adjusted_close")),
                "volume": _num(r.get("volume")),
                "ticker": str(r.get("code", "")).strip().upper(),
                "exchange": str(r.get("exchange_short_name", "")).strip().upper(),
            }
        )
    return pd.DataFrame(out, columns=PRICE_COLUMNS)


def normalize_dividends(rows: list[dict]) -> pd.DataFrame:
    """Bulk dividend rows -> the dividends_history schema."""
    out = []
    for r in rows:
        out.append(
            {
                "ticker": str(r.get("code", "")).strip().upper(),
                "exchange": str(r.get("exchange", "")).strip().upper(),
                "ex_date": r.get("date"),
                "declaration_date": r.get("declarationDate"),
                "record_date": r.get("recordDate"),
                "payment_date": r.get("paymentDate"),
                "period": r.get("period"),
                "dividend": _num(r.get("dividend")),
                "unadjusted_dividend": _num(r.get("unadjustedValue")),
                "currency": r.get("currency"),
            }
        )
    return pd.DataFrame(out, columns=DIVIDEND_COLUMNS)


def normalize_splits(rows: list[dict]) -> pd.DataFrame:
    """Bulk split rows -> the splits_history schema."""
    out = []
    for r in rows:
        num, den, ratio = parse_split(r.get("split"))
        out.append(
            {
                "ticker": str(r.get("code", "")).strip().upper(),
                "exchange": str(r.get("exchange", "")).strip().upper(),
                "ex_date": r.get("date"),
                "split_factor": r.get("split"),
                "numerator": num,
                "denominator": den,
                "split_ratio": ratio,
            }
        )
    return pd.DataFrame(out, columns=SPLIT_COLUMNS)


NORMALIZERS = {
    "prices": normalize_prices,
    "dividends": normalize_dividends,
    "splits": normalize_splits,
}
DATE_COL = {"prices": "date", "dividends": "ex_date", "splits": "ex_date"}


# --------------------------------------------------------------------------- #
# pure gap / merge / state logic
# --------------------------------------------------------------------------- #
def gap_dates(
    state: pd.DataFrame,
    as_of: pd.Timestamp,
    max_days: int,
    *,
    freshness_col: str = "coverage_through",
    rescan: bool = False,
) -> list[str]:
    """Business days to bulk-fetch: from the oldest last-data date (+1), capped
    at ``max_days`` most-recent, through ``as_of`` inclusive.

    ``rescan`` (event kinds) always takes the whole ``max_days`` window, so an
    event the vendor lists for an already-scanned day still arrives."""
    cov = _freshness_series(state, freshness_col)
    min_cov = cov.min()
    floor = as_of.normalize() - pd.Timedelta(days=max_days - 1)
    if rescan or pd.isna(min_cov):
        start = floor
    else:
        start = max(min_cov.normalize() + pd.Timedelta(days=1), floor)
    if start > as_of.normalize():
        return []
    return [d.date().isoformat() for d in pd.bdate_range(start, as_of.normalize())]


def coverage_map(
    state: pd.DataFrame, *, freshness_col: str = "coverage_through"
) -> dict[Pair, pd.Timestamp]:
    """(ticker, exchange) -> last-data timestamp (NaT-safe), per ``freshness_col``."""
    cov = _freshness_series(state, freshness_col)
    result: dict[Pair, pd.Timestamp] = {}
    for ticker, exchange, c in zip(state["ticker"], state["exchange"], cov):
        result[(str(ticker).upper(), str(exchange).upper())] = c
    return result


def has_gap(coverage: pd.Timestamp, earliest_fetched: pd.Timestamp) -> bool:
    """True when a business day lies after ``coverage`` and before the first
    fetched day, i.e. merging the window would leave a hole."""
    previous_bday = earliest_fetched.normalize() - pd.offsets.BDay(1)
    return coverage.normalize() < previous_bday


def select_new_rows(
    normalized: pd.DataFrame,
    coverage: dict[Pair, pd.Timestamp],
    *,
    date_col: str,
    earliest_fetched: pd.Timestamp,
    keep_rescanned: bool = False,
) -> tuple[pd.DataFrame, set[Pair]]:
    """Keep only in-universe rows dated after each pair's coverage.

    Returns (new_rows, skipped_pairs). A pair whose coverage leaves a business
    day unfetched before ``earliest_fetched`` would get a hole, so its rows are
    dropped and the pair is reported as skipped (needs a per-ticker refresh).
    ``keep_rescanned`` (event kinds) also keeps rows on or before the coverage:
    a late-listed event for a scanned day; the merge drops exact repeats.
    """
    if normalized.empty:
        return normalized, set()
    frame = normalized.copy()
    frame[date_col] = pd.to_datetime(frame[date_col], errors="coerce")
    keep_idx = []
    skipped: set[Pair] = set()
    for idx, ticker, exchange, dt in zip(
        frame.index, frame["ticker"], frame["exchange"], frame[date_col]
    ):
        pair = (str(ticker).upper(), str(exchange).upper())
        if pair not in coverage:
            continue  # not in our universe
        cov = coverage[pair]
        if pd.notna(cov) and has_gap(cov, earliest_fetched):
            skipped.add(pair)
            continue  # gap too large -> would hole-punch; leave for per-ticker
        if pd.isna(dt):
            continue
        if keep_rescanned or pd.isna(cov) or dt > cov:
            keep_idx.append(idx)
    new_rows = frame.loc[keep_idx].copy()
    new_rows[date_col] = new_rows[date_col].dt.date.astype(str)
    return new_rows, skipped


def merge_output(
    existing: pd.DataFrame, new: pd.DataFrame, keys: list[str]
) -> pd.DataFrame:
    """Append genuinely-new rows; never remove or rewrite existing rows.

    A new row is added only if its identity key (``keys``) is not already present
    in ``existing``. Existing rows are left completely untouched, so this is safe
    for datasets with legitimate multiple rows per (ticker, ex_date) and is fully
    idempotent.
    """
    if new is None or new.empty:
        return existing
    new_dedup = new.drop_duplicates(subset=keys, keep="last")
    if existing is None or existing.empty:
        return new_dedup.reset_index(drop=True)
    aligned = new_dedup[existing.columns.intersection(new_dedup.columns)]
    existing_keys = set(map(tuple, existing[keys].astype(str).to_numpy()))
    is_new = [
        tuple(k) not in existing_keys for k in aligned[keys].astype(str).to_numpy()
    ]
    to_add = aligned[is_new]
    if to_add.empty:
        return existing
    return pd.concat([existing, to_add], ignore_index=True)


def advance_state(
    state: pd.DataFrame,
    *,
    new_max_by_pair: dict[Pair, str],
    now: str,
    scanned: frozenset[Pair] | set[Pair] = frozenset(),
    scanned_through: str | None = None,
) -> pd.DataFrame:
    """Advance state for pairs that received new data, and for scanned pairs.

    For prices, ``coverage_through`` and ``latest_data_date`` are set to the
    pair's *actual* newest bar date -- never to ``as_of``. Advancing past real
    data would make the next run skip a not-yet-posted day (e.g. today's close
    before the market closes). Price pairs with no new bar are left untouched.

    Event kinds also pass ``scanned``: the pairs a complete bulk scan reached
    without a gap. A successful bulk event call lists every event its exchange
    had that day, so a scanned pair without one had none, and its
    ``coverage_through`` moves to ``scanned_through`` (the last scanned day);
    ``rescan`` keeps the last ``--days`` under watch for late listings. Its
    ``latest_data_date`` only ever moves forward (an announced future ex-date
    stays).
    """
    s = state.reset_index(drop=True).copy()
    for col in (
        "coverage_through",
        "latest_data_date",
        "previous_data_date",
        "fetched_at",
        "status",
        "mode",
    ):
        if col not in s.columns:
            s[col] = pd.NA
        # read_csv infers all-empty columns as float64; force object so string
        # assignment below can't raise on dtype mismatch
        s[col] = s[col].astype(object)
    for i in range(len(s)):
        pair = (str(s.at[i, "ticker"]).upper(), str(s.at[i, "exchange"]).upper())
        new = new_max_by_pair.get(pair)
        through = scanned_through if pair in scanned else None
        if new is None and through is None:
            continue
        if new is not None:
            prev = s.at[i, "latest_data_date"]
            if not _is_date(prev) or new > str(prev):
                s.at[i, "previous_data_date"] = prev
                s.at[i, "latest_data_date"] = new
            s.at[i, "status"] = "ok"
        if through is None:
            s.at[i, "coverage_through"] = new
        else:
            s.at[i, "coverage_through"] = max(
                str(d)
                for d in (s.at[i, "coverage_through"], new, through)
                if _is_date(d)
            )
        s.at[i, "fetched_at"] = now
        s.at[i, "mode"] = "bulk"
    return s


def _is_date(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


# --------------------------------------------------------------------------- #
# live IO
# --------------------------------------------------------------------------- #
def bulk_fetch(
    session: requests.Session | None,
    exchange: str,
    date: str,
    kind: str,
    cache: dict[tuple[str, str, str], list[dict] | None],
) -> list[dict] | None:
    """One /eod-bulk-last-day call (cached per exchange/date/kind).

    Returns the rows, or ``None`` when the call failed (network error, non-200,
    or a body that is not a list): an event scan must not read a failed call as
    "no events that day". ``session=None`` means offline (a dry-run without an
    API key): no request is made and nothing is cached, so the call count stays
    honest.
    """
    if session is None:
        return []
    key = (exchange, date, kind)
    if key in cache:
        return cache[key]
    params: dict[str, str] = {"fmt": "json", "date": date}
    if kind in EVENT_KINDS:
        params["type"] = kind
    rows: Any
    try:
        resp = session.get(
            f"{BULK_URL}/{exchange}", params=params, timeout=HTTP_TIMEOUT
        )
        rows = resp.json() if resp.status_code == 200 else None
    except (requests.RequestException, ValueError):
        rows = None
    if not isinstance(rows, list):
        rows = None
    cache[key] = rows
    return rows


def _exchanges(state: pd.DataFrame) -> list[str]:
    return sorted({str(e).strip().upper() for e in state["exchange"].dropna().unique()})


def process_dataset(
    lane: LaneConfig,
    ds: DatasetSpec,
    *,
    session: requests.Session | None,
    cache: dict[tuple[str, str, str], list[dict] | None],
    as_of: pd.Timestamp,
    max_days: int,
    now: str,
    dry_run: bool,
    planned: set[tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    """Bulk-refresh a single (lane, dataset). Returns a summary dict.

    ``session=None`` (dry-run) plans the gap window from the state sidecar
    without querying the API. ``planned`` collects the distinct
    ``(exchange, date, kind)`` calls a real run would make -- shared across
    lanes exactly like the fetch cache -- so the dry-run can price the run
    (each call is BULK_UNITS API units).
    """
    root = lane.resolved_root()
    state_path = root / ds.state  # type: ignore[operator]
    out_path = root / ds.output
    summary = {
        "lane": lane.name,
        "kind": ds.kind,
        "new_rows": 0,
        "pairs_advanced": 0,
        "skipped": 0,
        "splits_seen": 0,
    }
    if not state_path.exists():
        summary["note"] = "no state sidecar"
        return summary

    state = pd.read_csv(state_path)
    events = ds.kind in EVENT_KINDS
    dates = gap_dates(
        state, as_of, max_days, freshness_col=ds.freshness_col, rescan=events
    )
    if not dates:
        summary["note"] = "up to date"
        return summary
    earliest = pd.Timestamp(dates[0])
    date_col = DATE_COL[ds.kind]

    exchanges = _exchanges(state)
    if planned is not None:
        planned.update((ex, d, ds.kind) for ex in exchanges for d in dates)
    frames = []
    failed: set[str] = set()
    for exchange in exchanges:
        for date in dates:
            rows = bulk_fetch(session, exchange, date, ds.kind, cache)
            if rows is None:
                failed.add(exchange)
            elif rows:
                frames.append(NORMALIZERS[ds.kind](rows))
    normalized = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    cov = coverage_map(state, freshness_col=ds.freshness_col)
    new_rows, skipped = select_new_rows(
        normalized,
        cov,
        date_col=date_col,
        earliest_fetched=earliest,
        keep_rescanned=events,
    )
    summary["skipped"] = len(skipped)
    # Event pairs the scan reached without a gap, on exchanges whose every call
    # succeeded: their coverage moves to the last scanned day, event or not.
    scanned: set[Pair] = set()
    if events:
        scanned = {
            pair
            for pair, c in cov.items()
            if pair[1] not in failed and pd.notna(c) and not has_gap(c, earliest)
        }
    if failed:
        summary["note"] = (
            f"bulk call failed on {', '.join(sorted(failed))}; those pairs stay put"
        )

    new_max_by_pair: dict[Pair, str] = {}
    if not new_rows.empty:
        for (ticker, exchange), grp in new_rows.groupby(
            ["ticker", "exchange"], sort=False
        ):
            new_max_by_pair[(str(ticker).upper(), str(exchange).upper())] = str(
                grp[date_col].max()
            )
    summary["new_rows"] = int(len(new_rows))
    summary["pairs_advanced"] = len(scanned | set(new_max_by_pair))
    summary["dates_fetched"] = f"{dates[0]}..{dates[-1]} ({len(dates)}d)"
    if dry_run or (new_rows.empty and not scanned):
        return summary

    existing = pd.read_parquet(out_path) if out_path.exists() else pd.DataFrame()
    merged = merge_output(existing, new_rows, OUTPUT_KEYS[ds.kind])
    # merge_output appends after the existing rows, so the tail is what a rescan
    # really added (repeats of already-held events are not counted).
    added = merged.iloc[len(existing) :]
    summary["new_rows"] = int(len(added))
    if ds.kind == "splits" and not added.empty:
        summary["splits_seen"] = int(
            added[["ticker", "exchange"]].drop_duplicates().shape[0]
        )
    if not added.empty:
        _atomic.to_parquet(merged, out_path, index=False)
    updated_state = advance_state(
        state,
        new_max_by_pair=new_max_by_pair,
        now=now,
        scanned=scanned,
        scanned_through=dates[-1],
    )
    _atomic.to_csv(updated_state, state_path, index=False)
    return summary


def lane_choices() -> tuple[str, ...]:
    """Valid ``lanes`` positionals: the bulk-capable lanes plus ``all``."""
    return (*BULK_LANES, "all")


def resolve_lanes(requested: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Expand/validate the ``lanes`` positionals.

    Returns ``(selected, unknown, not_bulk)``: the bulk-capable lanes to process
    (registry order, de-duplicated), names that are not registered lanes at all,
    and registered lanes that have no bulk-refreshable dataset (e.g. ``news``).
    An empty request or ``all`` selects every bulk-capable lane.
    """
    if not requested or "all" in requested:
        return list(BULK_LANES), [], []
    unknown = [n for n in requested if n not in LANES]
    not_bulk = [n for n in requested if n in LANES and n not in BULK_LANES]
    selected = [n for n in BULK_LANES if n in requested]
    return selected, unknown, not_bulk


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog=os.environ.get("DATACLI_PROG") or None,
        description="Bulk end-of-day fast refresh (prices/dividends/splits): one "
        "/eod-bulk-last-day call per exchange and day, merged into the lane "
        "parquets. Dry-run (plan only) unless --run is given; --run hits the "
        "paid EODHD API and needs EODHD_API_KEY.",
    )
    p.add_argument(
        "lanes",
        nargs="*",
        metavar="LANE",
        help="Lanes to refresh (default: all bulk-capable lanes). "
        f"Choices: {', '.join(lane_choices())}",
    )
    p.add_argument(
        "--kinds",
        default=",".join(BULK_KINDS),
        help=f"Comma list of dataset kinds. Choices: {','.join(BULK_KINDS)} "
        f"(default: {','.join(BULK_KINDS)})",
    )
    p.add_argument(
        "--days", type=int, default=7, help="Max days back to fill via bulk (default 7)"
    )
    p.add_argument(
        "--as-of",
        default=datetime.now(timezone.utc).date().isoformat(),
        help="Upper date bound (YYYY-MM-DD; default today UTC)",
    )
    p.add_argument("--run", action="store_true", help="Execute (default: dry-run)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    lane_names, bad, not_bulk = resolve_lanes(args.lanes)
    if bad:
        print(
            f"unknown lane(s): {', '.join(bad)}. Choices: {', '.join(lane_choices())}",
            file=sys.stderr,
        )
        return 2
    kinds = {k.strip() for k in args.kinds.split(",") if k.strip()}
    as_of = pd.Timestamp(args.as_of)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # A dry-run is free by contract: it plans from the state sidecars alone and
    # never opens a session (each bulk call costs BULK_UNITS units, so a plan
    # that queried would spend thousands of units per day behind). Only --run
    # needs the key.
    session: requests.Session | None = None
    if args.run:
        session = requests.Session()
        session.params = {"api_token": _get_api_key()}  # raises without a key
    cache: dict[tuple[str, str, str], list[dict] | None] = {}
    planned: set[tuple[str, str, str]] = set()

    mode = "RUN" if args.run else "DRY-RUN"
    print(
        f"Bulk fast refresh ({mode}) - as-of {as_of.date()}, up to {args.days}d back\n"
    )
    if not args.run:
        print(
            "  note: dry-run plans from the state sidecars only (planning offline); "
            "the bulk endpoints are not queried, so new_rows reads 0 here\n"
        )
    for name in not_bulk:
        print(f"  {name:<16} [no bulk-refreshable dataset in this lane; skipped]")
    total_new = total_skipped = 0
    split_tickers: list[str] = []
    for lane_name in lane_names:
        lane = LANES[lane_name]
        for ds in lane.datasets:
            if ds.kind not in kinds or ds.kind not in BULK_KINDS or ds.state is None:
                continue
            s = process_dataset(
                lane,
                ds,
                session=session,
                cache=cache,
                as_of=as_of,
                max_days=args.days,
                now=now,
                dry_run=not args.run,
                planned=planned,
            )
            total_new += s["new_rows"]
            total_skipped += s["skipped"]
            note = f"  [{s['note']}]" if s.get("note") else ""
            extra = f", splits_seen={s['splits_seen']}" if s.get("splits_seen") else ""
            print(
                f"  {s['lane']:<16} {s['kind']:<10} new_rows={s['new_rows']:<6} "
                f"advanced={s['pairs_advanced']:<5} skipped={s['skipped']:<4}"
                f"{extra}{note}"
            )

    if args.run:
        print(
            f"\nbulk calls: {len(cache)}  |  new rows: {total_new}  |  "
            f"skipped pairs (need per-ticker): {total_skipped}"
        )
    else:
        print(
            f"\nplanned bulk calls: {len(planned)}  (~{len(planned) * BULK_UNITS:,} "
            f"API units)  |  skipped pairs (need per-ticker): {total_skipped}"
        )
        print("Dry-run only. Re-run with --run to fetch and write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
