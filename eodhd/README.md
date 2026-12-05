# EODHD Workflow Runbook

This directory contains the operational fetchers, the lane registry, and the
factual manifests for the datacli EODHD data lanes. The root
[`README.md`](../README.md) is the product tour; this file is the operator's
runbook: how to fill, refresh, resume, and audit.

All commands run from the **repo root** (`datacli/`). Examples are PowerShell.

## 0. Prerequisites: data root + API key

```powershell
uv sync --extra dev
uv run python eodhd/cli.py config set data-root "D:\data\raw\eodhd"   # where parquet lives
$env:EODHD_API_KEY = "<your key>"      # this shell; persist with: setx EODHD_API_KEY <your key>
uv run python eodhd/cli.py config      # shows the resolved root and whether the key resolves
```

- **Data root** resolution order: `EODHD_DATA_ROOT` env var → `datacli.toml
  [eodhd].data_root` → legacy default `../btest/data/raw/eodhd`.
- **API key** resolution order (`fetch_eodhd_eu_fundamentals._get_api_key`):
  `EODHD_API_KEY` env var → Windows user environment (`setx`) →
  `<repo>/configs/local/eodhd_api_key.txt` or `<repo>/local_cache/eodhd_api_key.txt`
  → `EODHD_API_KEY=…` in `./.env` or `<repo>/.env` (the same file names one level
  above the repo are also read, for pre-datacli setups). It is never stored in
  `datacli.toml`. Only fetching needs it; `status`/`qc`/explore work without one.
- **Quota / cost.** Every call costs API units (fundamentals ≈ 10/firm, prices and
  events 1/ticker-window, news 5/page, bulk 100 per exchange × day × kind — so a
  routine `--fast` top-up is ≈ 4k units per day behind across the 13 exchanges).
  The account this was built against has a 100,000-unit daily limit. `refresh` is
  dry-run unless `--run`, prints its plan first, and every dry-run is free (the
  `--fast` dry-run prints the planned bulk calls and units), so nothing is spent
  by accident.

## 1. Quick start — unified CLI

`cli.py` is the single front door. It is driven by the lane registry in
`eodhd_datasets.py`, so it never hardcodes lane or file names. `--help` prints the
command list **and the lifecycle map** (setup → first fill → routine → verify →
index → explore).

> **Interactive shell:** `datacli.py` (repo root) is a cmd2/Rich REPL over all
> data sources. `uv run python datacli.py`, then `source eodhd` and run
> `status`, `fetch --fast --run` (shell `fetch` == CLI `refresh`), `qc`,
> `reindex`, `describe …` — it reuses this CLI.

```powershell
uv run python eodhd/cli.py --help          # all commands + lifecycle
uv run python eodhd/cli.py status          # what data we have, as of when
uv run python eodhd/cli.py status --write  # + regenerate <data-root>/STATUS.md and STATUS.json
uv run python eodhd/cli.py lanes           # registered lanes / datasets / universe sources / fetchers
uv run python eodhd/cli.py refresh         # show the refresh plan (no fetch)
uv run python eodhd/cli.py refresh --run   # execute: prices + events + news top-up, all lanes (per-ticker; slow)
uv run python eodhd/cli.py refresh --fast --run   # FAST top-up: bulk endpoints (minutes) + news top-up
uv run python eodhd/cli.py refresh us_common --run
uv run python eodhd/cli.py refresh --datasets fundamentals --run   # weekly fundamentals (--update)
uv run python eodhd/cli.py probe AAPL MSFT NVDA   # ad-hoc availability check (spends units)
```

`refresh` is **dry-run by default** and only fetches with `--run`. The individual
`fetch_eodhd_*.py` scripts below remain the ground truth and are still the way to
do windowed or otherwise unusual pulls.

## 2. First fill (empty data root)

The order matters. The **common-stock lanes** (`us_common`, `uk_eu`) have no
universe fetcher: their price/dividend/split fetchers read
`<lane>/coverage_summary.csv`, which only the **fundamentals** stage writes.
`refresh` detects a missing coverage file — it runs fundamentals first when
selected, otherwise skips the per-ticker steps and prints the exact command — but
you should still run the stages deliberately, because a full first fill is hours
of wall-clock and roughly two quota-days.

```powershell
# 1. common-stock lanes: fundamentals (writes coverage_summary.csv), then prices/events
uv run python eodhd/cli.py refresh us_common uk_eu --datasets fundamentals --run
uv run python eodhd/cli.py refresh us_common uk_eu --run

# 2. ETF / index lanes bootstrap themselves: universe step, then prices/events
uv run python eodhd/cli.py refresh us_etf index_ref uk_eu_etf uk_eu_index_ref --run

# 3. news corpus backfill (2021 -> today; ~3 h, ~7 GB, ~28k units). Deliberately NOT part of refresh.
uv run python eodhd/fetch_eodhd_news.py --dry-run     # pending days + unit estimate
uv run python eodhd/fetch_eodhd_news.py

# 4. verify, index, explore
uv run python eodhd/cli.py status
uv run python eodhd/cli.py qc
uv run python eodhd/cli.py reindex
uv run python eodhd/cli.py describe AAPL.US
```

Budget (order of magnitude, from the manifests): fundamentals ≈ 6k US + ≈ 7.6k UK/EU
firms × ~10 units ≈ 140k; prices/events one call per ticker per dataset; news
5,511 pages × 5 units ≈ 28k (measured). That is roughly two quota-days in total.
Every stage is resumable — an interrupted run is simply re-run without
`--full-refresh`.

## 3. Point the tool at your data, then explore it

```powershell
uv run python eodhd/cli.py config                       # show resolved root + source + key status
uv run python eodhd/cli.py config set data-root "D:\data\raw\eodhd"
uv run python eodhd/cli.py reindex                       # build the query catalog
```

Ad-hoc queries over the raw parquet (DuckDB under the hood, no SQL required):

```powershell
uv run python eodhd/cli.py describe VAR.OL     # which datasets cover a ticker, how far
uv run python eodhd/cli.py find VAR            # fuzzy ticker search across datasets
uv run python eodhd/cli.py rows VAR.OL dividends           # latest rows, narrow columns
uv run python eodhd/cli.py rows VAR.OL prices --cols "*"   # ... or every column
uv run python eodhd/cli.py coverage VAR.OL     # per-dataset coverage windows
uv run python eodhd/cli.py sql "SELECT count(*) FROM dividends"
uv run python eodhd/cli.py sql "SELECT date, count(*) FROM news GROUP BY 1 ORDER BY 1 DESC LIMIT 7"
```

`schema` diffs the declared column contract (`schema.py`, versioned) against your
on-disk columns; **projected views** NULL-fill or rename-alias so queries stay
stable as the provider's columns evolve. **`describe` and `find` read the catalog
that `reindex` builds — re-run `reindex` after any fetch** or they report the
pre-fetch numbers. The news lane is day-keyed, so the ticker verbs skip it; use `sql`.

## 4. What lives where

- `README.md` (this file): operator-facing runbook for how to fill, resume, and audit the EODHD fetchers.
- `cli.py`: unified CLI (`status` / `refresh` / `qc` / `probe` / `lanes` / `config` / `schema` / `reindex` and the explore verbs `describe` / `find` / `rows` / `coverage` / `sql`).
- `eodhd_datasets.py`: the lane/dataset registry — single source of truth; add a lane or dataset here.
- `status_eodhd.py`: as-of / staleness reporter; writes `<data-root>/STATUS.md` + `STATUS.json` with `--write`.
- `report_eodhd_raw_quality.py`: the QC engine behind `qc` (price-bearing lanes; keeps its own per-lane audit map).
- `explore_eodhd.py`: DuckDB views + the explore verbs; `schema.py`: the versioned canonical schema.
- `fetch_eodhd_bulk.py`: the fast path — bulk end-of-day refresh (one call per exchange) for prices/dividends/splits; used by `refresh --fast`.
- `readjust.py`: `readjust` — finds the pairs whose stored `adjusted_close` misses a recent split or dividend and applies it to the stored history, no fetch (§7b).
- `price_fixes.py`: `fix-prices` — checks the US daily bars against Alpaca's SIP daily bars and keeps the corrections in `<data-root>/_fixes/` (§7a); `daily_store.py`: the read-only US daily adapter other sources use.
- `fetch_eodhd_news.py`: the news day-crawler (backfill + top-up).
- `fundamentals_refresh_common.py`: shared incremental-refresh helpers for the fundamentals fetchers (target selection, state sidecar, earnings-calendar lookup).
- `FUNDAMENTALS_REFRESH_DESIGN.md`: design notes for the fundamentals refresh (why append-only was a problem, the fix).
- `EODHD_*_MANIFEST.md`: per-lane factual inventories of scope, local artefacts, and observed counts (dated).
- `EODHD_NEWS_SENTIMENT_FINDINGS.md`: what the subscription exposes for news / sentiment (measured live), the `news` lane design, and the backfill result.
- `NEWS_ROADMAP.md`: the ordered plan for the news lane and refresh improvements (derived panel, issuer mapping, own scoring, refresh fixes, gap-fill).
- `NEWS_SCORING_DESIGN.md`: design request for the pluggable, schema-driven scoring layer over the corpus (brainstorm → decision → build).
- `fetch_eodhd_*.py`: the actual fetchers.

## 5. Current EODHD lane map

### US

- Common-stock lane: `EODHD_US_COMMON_STOCK_DATA_MANIFEST.md`
- ETF lane: `EODHD_US_ETF_DATA_MANIFEST.md`
- Index / benchmark lane: `EODHD_INDEX_REF_DATA_MANIFEST.md`

### UK/EU

- Common-stock lane: `EODHD_UK_EU_DATA_MANIFEST.md`
- ETF lane: `EODHD_UK_EU_ETF_DATA_MANIFEST.md`
- Index / benchmark lane: `EODHD_UK_EU_INDEX_REF_DATA_MANIFEST.md`

### Global

- News / sentiment lane: `EODHD_NEWS_SENTIMENT_FINDINGS.md`
- Intraday 1m bars lane (`intraday`: liquid US stocks, context ETFs, indices,
  FX, ISA-eligible LSE ETFs): `EODHD_INTRADAY_DATA_MANIFEST.md`; design in
  `docs/INTRADAY_1M_DESIGN.md`

## 6. Resume model

The fetchers are designed to be rerun normally.

Continuation state is persisted in the per-lane sidecars:

- prices: `prices_fetch_state.csv`
- dividends: `dividends_fetch_state.csv` plus `dividends_fetch_audit.csv`
- splits: `splits_fetch_state.csv` plus `splits_fetch_audit.csv`
- fundamentals: `fundamentals_fetch_state.csv` (per firm)
- news: `news_fetch_state.csv` (one row per crawled UTC day)

Normal reruns should **not** use `--full-refresh`.

On a normal rerun, the scripts will:

- skip pairs already covered through the requested `--to` bound,
- continue incremental tails for pairs with local history,
- preserve explicit `empty` states for tickers where the provider returned no dividend/split history,
- and merge new output with existing parquet files.

Use `--full-refresh` only when you intentionally want to rebuild an output from scratch.

## 7. Fast refresh (bulk end-of-day)

The per-ticker fetchers make one HTTP call per ticker — tens of thousands of
calls, hours of wall-clock — because they're request-bound (incremental shrinks
the *data* per call, not the *number* of calls). For a routine daily/weekly
top-up, use the bulk path instead:

```powershell
uv run python eodhd/cli.py refresh --fast --run          # all lanes: prices/divs/splits via bulk + news top-up
uv run python eodhd/cli.py refresh --fast us_common      # dry-run, one lane
uv run python eodhd/cli.py refresh --fast --days 3 --run # only fill the last 3 days
```

It pulls a whole exchange's latest day(s) in a single `/eod-bulk-last-day/{EXCHANGE}`
call (shared across lanes on the same exchange), filters to each lane's universe,
and **append-merges** only genuinely-new rows — existing rows are never rewritten,
so multiple dividends on one ex-date are preserved. Price state advances only to
each pair's actual newest bar (never past real data). Dividends and splits re-read
the whole `--days` window every run, so an event the vendor lists a few days late
still lands, and a complete scan advances every gap-free pair's coverage to the
last scanned day even without an event (a bulk event call lists all of an
exchange's events that day; a failed call advances nothing). The news top-up
(capped, newest days first) runs after the bulk step.

> **Until 2026-11-22** event coverage advanced only for pairs that had an event,
> so a pair quiet for `--days` fell behind the window and its later events were
> dropped as "skipped". With the daily job bulk-only since 2026-10-03, almost no
> split or dividend from 2026-10-05 on was recorded. All lanes were caught up on
> 2026-11-22: the US lanes by bulk (`--days 51`, 70 calls), the European lanes
> per ticker (`refresh uk_eu uk_eu_etf --datasets splits,dividends --run`,
> cheaper there than bulk across 11 exchanges); split names got a per-ticker
> prices `--full-refresh` so their `adjusted_close` history is re-adjusted.

**Cadence.** Run `refresh --fast --run` at least every `--days` (default 7): the
bulk path only fills that many days back and never hole-punches, so a pair that
has fallen further behind is *skipped* and silently stops advancing. `status`
prints a yellow **catch-up** line per dataset with the count of such pairs; fix
with `refresh <lane> --run` (per-ticker) or `refresh --fast --days N --run` with a
larger window (each extra day ≈ 4k units across the 13 exchanges).

Caveats / when to still use the per-ticker path:
- **First fill:** `--fast` only tops up lanes that already have a state sidecar. On
  an empty root it reports `[no state sidecar]` for every lane and fetches nothing
  (except the news top-up). Use §2.
- **Adjustments:** bulk appends bars with the provider's adjustment of that day; it
  never re-scales the stored `adjusted_close` history when a split *or a dividend*
  goes ex. `readjust` (§7b) applies the events this leaves out to the stored
  history; the daily job runs it every night. For the US lanes `fix-prices` (§7a) also
  corrects a missing split adjustment in the overlay.
- **Large gaps:** a pair more than `--days` behind is reported and skipped (never
  hole-punched); use the normal `refresh --run` to backfill it.
- **New listings / universe:** `--fast` updates the existing universe; run the
  universe fetchers (or a normal refresh) to discover newly listed tickers.
- **Fundamentals:** not part of `--fast`; use `refresh --datasets fundamentals --run`.
- **Targeted reruns:** `--fast` cannot be combined with `--tickers/--to/--limit/--full-refresh/--no-universe`
  (the bulk path has no per-ticker window); drop `--fast` for those.

## 7a. US daily price corrections (Alpaca and Yahoo cross-check)

EODHD stays the source of `us_common`, `us_etf` and `us_extended`, and its files
are never rewritten. `fix-prices` compares each ticker's EODHD history with its
referees' daily bars, as traded and split-and-dividend adjusted, from 2016:
Alpaca's consolidated-tape (SIP) bars and, since 2026-12-05, Yahoo's. It keeps
the bars they can show are wrong in an overlay:

```
<data-root>/_fixes/us_daily_prices.parquet   one row per corrected (lane, ticker, date): drop or replace
<data-root>/_fixes/us_daily_checks.parquet   one row per checked (lane, ticker): status, overlap, counts
```

```bash
uv run python eodhd/cli.py fix-prices                   # dry run: pairs with a suspicious bar in 10 days + stale fixes
uv run python eodhd/cli.py fix-prices --days 10 --run   # the daily step (after refresh --fast)
uv run python eodhd/cli.py fix-prices --all --run       # every US pair with bars from 2016 (a sweep, ~1 h)
uv run python eodhd/cli.py fix-prices --tickers QRVO,WTIB --out <dir>   # dry run, proposals written to <dir>
uv run python eodhd/cli.py fix-prices --status          # offline summary, stale fixes
uv run python eodhd/cli.py fix-prices --tickers CMRE --referees alpaca,yahoo   # both
```

**Referees.** By default the referee is Alpaca, or Yahoo (`yfinance`,
`eodhd/yahoo_ref.py`) when the Alpaca keys are not set, so the checks go on if
the Alpaca subscription ends. Both together (`--referees alpaca,yahoo`) are not
the default yet: on the 2026-12-05 trial the pair made a wrong fix on days only
Yahoo had (DRCT's OTC prints after its Nasdaq exit, bouncing between 0.051 and
0.12, rescaled 4.8 years of its adjusted history by 0.425) and dropped fixes
Alpaca alone makes on 38 of 172 pairs, none of it audited yet. A referee whose
series is another security than
EODHD's is left out for that ticker. With both, the rules below run against
their consensus: a day both have counts only where they agree (as-traded closes,
and the adjusted move since the previous day they share, within 5%) and takes
Alpaca's bar; a day where they disagree counts as a day no referee has, so
nothing on it is fixed and no adjusted return is compared across it; a day only
one has counts on that one's word. A Yahoo request that fails leaves its tickers
unchecked, not checked on Alpaca alone. Each fix row's `source` names the
referees behind its day (`alpaca_sip+yahoo`, `alpaca_sip`, `yahoo`), and the
checks record the referees used and the days they disagreed on. Yahoo's closes
are split-adjusted: the as-traded prices are its closes times its own later
split ratios, for the splits its prices already show; one it lists before
rescaling its history (SPWR's 1:35 of 2026-11-18) is applied to its adjusted
prices here. Yahoo does not adjust for spin-offs where Alpaca does, so a
spin-off correction (CMRE 2025-05-07) is a disagreement and is not made.

What it corrects, per (lane, ticker), over the days both sources have (the
thresholds are in `price_fixes.Rules`):

- a bar after Alpaca's last session that has no volume (a placeholder after a
  delisting, e.g. QRVO 2026-10-06 at 2,070) is dropped; when the first traded
  bar after it sits more than 2x *above* Alpaca's last close with no EODHD
  split to explain it, the whole tail is another listing filed under the
  ticker (WTIB, WILC) and is dropped. A fall is kept: it can be the real move
  to OTC trading, and dropping it would flatter a backtest;
- a bar Alpaca does not have, without volume, whose close moved >1.5x is dropped;
- a close more than 1.5x off Alpaca's takes Alpaca's bar (OHLC, split-restated
  volume). A smaller gap proves nothing: Alpaca's close is the last trade, the
  vendor's (and Yahoo's) the official close, and on thin names they differ by
  several percent, even on vendor bars that show no volume;
- on consecutive common days where both sources print the same close, an
  adjusted return that differs from Alpaca's by more than 0.25 (log) where
  Alpaca's move is the smaller one (a split applied on the wrong day or not at
  all) takes Alpaca's return, and the adjusted closes are re-chained from the
  last clean day, so the history before it moves by the missing factor
  (moves under 1% are left alone). Where Alpaca's move is the larger one, or
  the closes differ, EODHD is kept and the day counts as `disputed`.

An Alpaca bar without volume is a placeholder, not a print (SMCI's OTC months
in 2019-20 show the last Nasdaq price, 15.65, every day) and counts as no bar.
Do no harm: a ticker's fixes are kept only if the corrected adjusted series
has no more moves beyond 1.5x, and not clearly more total movement, than the
vendor's; otherwise the drops alone, or nothing (`rejected` in the checks).

Nothing is fixed when the two series do not agree on 80% of their common
closes (another security under the symbol), when they share fewer than 20
comparable days, or where Alpaca has no data: OTC names, bars before 2016, days
with volume that Alpaca lacks. A retired symbol is asked `asof` its last traded day.

Readers: the `prices` view (`explore_eodhd`), `daily_store.DailyStore` and
`scripts/export_isa_inputs.py` apply the overlay; `prices_vendor` is the view of
the rows as EODHD delivered them, `price_fixes` and `price_checks` the overlay.
A fix applies only while the EODHD row still holds the close and adjusted close
it was made against: a re-delivery (a `--full-refresh`) switches it off and the
next run re-checks that pair. Deleting `_fixes/` returns every reader to plain
EODHD. Alpaca needs `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY`; requests follow
the `[alpaca]` rate and quiet-window settings (no request starts in
15:30-16:15 New York, when the paper book uses the shared key).

## 7b. Re-adjusting history after splits and dividends

The fast refresh (§7) appends each day's bar with that day's adjustment
(`adjusted_close` equals `close` on the newest bar) and never re-scales the
stored history. So from the day the daily job became bulk-only (2026-10-03) every
split and dividend stayed out of `adjusted_close` until a pair was fetched again:
MSFT's 2026-11-19 dividend, HYG's monthly ones, RIME's 1:10 reverse split
(adjusted series jumping 10.6x). `readjust` finds those pairs and applies each
missing event to the history already stored, from EODHD's own split and dividend
lists: every earlier `adjusted_close` scaled by `1 - dividend / last close before
the ex-date` or `1 / split_ratio`, on the ex-date the lists give. Closes, volumes
and bars are not touched, nothing is fetched, and it costs no EODHD units:

```powershell
uv run python eodhd/cli.py readjust                    # dry run: the events it would apply, ex-dates of the last 10 days
uv run python eodhd/cli.py readjust --run              # the daily step (after the first push)
uv run python eodhd/cli.py readjust --days 70 --run    # a catch-up over a longer window
uv run python eodhd/cli.py readjust us_etf --limit 50  # one lane, at most 50 pairs
```

Until 2026-12-05 it re-fetched each stale pair's whole price history
(`--full-refresh`) to get EODHD's own adjustment. That replaced histories that
were right with EODHD's current ones, often garbled (below), so it was turned
off; a re-fetch is now only ever a manual `refresh --full-refresh --tickers`.

Two events are listed and not applied: a London dividend whose unit EODHD does
not make clear, and a large event the price does not show.

- EODHD lists some London dividends in pounds on prices quoted in pence (CLDN
  0.2384 "GBP" on a 389p close), and neither its dividend currency nor its
  ticker list's currency is reliable. A London dividend is read in the unit
  EODHD's own adjustment of the pair's last four earlier dividends implies: the
  ratio's step across each, averaged over six bars on each side, against the
  amount in pounds and in pence. On 31,314 London dividends of 2016 to 2026 the
  unit read so agreed with EODHD's adjustment of the dividend itself on all but
  72. A dividend no earlier one shows the unit of is not applied.
- A dividend or small split taking more than 10% off the price is applied only if
  the first traded close from the ex-date fell by at least half as much: DRAL's
  listed 6.32 on a 12.16 close (2026-09-24) did not fall and is not applied;
  ELME's 1.74 on 1.77 (10-23) was its liquidation, the close fell to 0.04, and is.
  A large split must already show in the move to count as stale (below).

On 2026-12-05 the first local run applied six events (LARK's 5% stock dividend,
HAL.XETRA's and JMUB's dividends, the 1:15, 1:10 and 1:20 reverse splits of
IREG, MPG and USGG); only those pairs' adjusted closes before their ex-dates
changed. 27 older events EODHD never adjusted in its own histories (TGL, GGRP,
SPWR splits; Helsinki and LSE `0xxx` dividends; ELME's liquidation) wait for a
`--days 72 --run` once checked against the referees; DRAL's is listed.

A pair is stale on an ex-date when its bars do not show the event: for a dividend,
or a split within a factor of 1.5 (a stock dividend), the `adjusted_close / close`
ratio steps neither on the first bar on or after the ex-date nor on the 4 bars
before it (EODHD often steps a dividend 1 to 4 bars before the ex-date its
dividend list gives: HYG's 2026-12-01 dividend steps on 11-27); for a larger split
the adjusted move is nearer the split's jump than no jump. Only the move can judge
a large split, because a re-fetched EODHD history is split-adjusted in `close` too.
An event applied here steps the ratio, so the pair is not stale the next night; one
listed and not applied stays stale while its ex-date is in the window.
`us_extended` has no dividend history, so only its splits are checked.

Catch-up of 2026-12-03 (ex-dates from 2026-09-24): 3,907 pairs re-fetched in 25
minutes; 36 stay stale on EODHD's side. The re-fetch switched off the price
fixes of 59 US pairs; `fix-prices --days 10 --run` re-checked them, and the
overlay fell from 640,122 to 548,944 rows, the missing adjustments it had
patched now coming from EODHD.

**What a re-fetch brings with it.** A `--full-refresh` replaces the pair's whole
history with EODHD's current version, not only the adjustment. Against the
btest export built before the catch-up, 2,781 daily returns of 544 symbols
moved by more than 0.1 percentage point, 616 of 145 symbols by more than 1. On
those 616, Yahoo's adjusted returns side with the new history in 324 of the 366
outside HR, and in 102 of the 108 since September (dividends, splits, spin-offs:
BBWI 2021-08-03, KR 2022-10-21, EMBJ 2026-11-16). They side with the old one for
HR (its history is now another series, 240 of 245), ADEA (15 of 15), and single
days of IBKR, BKR, VC, AEO, KT, DAC; SUPN's history before 2024 now looks like
another security (2018 close 6.45 on 220 shares, was 57.70), CMRE's closes
before its spin-off are a fifth of what they were, and SUN's 2026-11-24 bar has
its close above its high. The re-fetch cannot undo these. The histories as they
were are kept outside the data root in
`btest/data/archive/eodhd_prices_before_readjust_20261203/`, the exports built
from them and the Yahoo comparison in `exports_before_readjust_20261203/`.

SUPN is not one of them: Yahoo agrees with EODHD's new SUPN from 2023 on (and
with its 2018 volumes), so the ticker now names another security and the old
history was Supernus's with the new security's bars appended from November.

Nor are most of the single days. The `fix-prices --all` sweep of 2026-12-04 (47
minutes, 17,508 Alpaca requests) found nothing to fix on any of them: IBKR
2019-10-07/08, BKR 2019-10-18 and VC 2018-06-08 were zero-volume bars repeating
the previous close in the old history (Yahoo shows no move on them either) and
are traded bars in the new one, which Alpaca's SIP bars agree with; KT and DAC
are dividends EODHD steps early (below). Only AEO's 2020-04-29 is off: its
closes are right, its adjusted return 1.8 points high. The sweep added 4,970 fix
rows, 4,198 of them LEXX's (its 2026 reverse split left a false +1,300% day on
07-27), and dropped 292 (overlay 552,914 to 557,592 rows).

The nightly step can bring the same. Of the 67 pairs it re-fetched on
2026-12-04, 64 now carry their adjustment, J and LIVE.LSE came back closer to
Yahoo, and FCHL (`us_extended`) came back with its 1-for-200 reverse split of
12-03 garbled: closes divided by 200 and rounded to four decimals (0.0001 on
some days), where the stored ones were right. Alpaca's FCHL starts 2025-09, too
short for `fix-prices` to judge.

**The re-fetch guard.** The audit above covered only the btest export's US
stocks. Across the five lanes the catch-up did worse: against the copy taken
before it, 494 re-fetched pairs had six or more daily returns moved by over a
point away from any event, and of the 163 with 31 or more, Yahoo sided with the
stored history for 123, mostly ETFs and European listings (IDAR.LSE, FLRT,
PLBC). Most of those re-fetches carry an `adjusted_close / close` ratio that
flips between two values from one bar to the next (FLRT 0.66213 on traded days,
0.68654 on days without volume; FCHL's between 1 and 200), a fake move each
time; a correct adjustment steps at an event and stays. On 2026-12-05 `readjust
--run` first got a guard that copied each pair's rows before re-fetching it and
judged the re-fetched history against them on the dates both have
(`judge_refetch`), then stopped re-fetching altogether; `--guard-from DIR` still
judges the lane files against a copy that way. A re-fetch is rejected when its ratio flips on 3 or more bars than the stored one's, or 20 or
more daily adjusted returns moved by over 1% outside 8 days before to 4 days
after the pair's events, or 5 or more stored dates are gone. A rejected pair
keeps its stored history with its events in the window applied here, as a
pinned pair, and EODHD's rows go to `<eodhd root>/_readjust/rejected/`. On the
catch-up this rejects about 320 of 3,842 re-fetches, an estimated 250 of them
worse than the stored history and 50 better: a wrong rejection keeps the history
the pair had for years, a wrong acceptance corrupts it. The stored history is
EODHD's too, as it was at the pair's first download plus the bulk's daily bars,
and not always right (HUN's closes before 2014 were ten times too high until the
catch-up; TNK's 2019 reverse split was inverted, a +690% day).

With `--guard-from`, a London dividend whose unit the pair's earlier dividends
do not show is read in the unit nearer the step EODHD's rows put on it.

Repair of 2026-12-05: `readjust --days 72 --guard-from` the pre-catch-up copy
judged the 4,058 pairs that differed from it as re-fetches and put back 340
(us_common 30, uk_eu 110, us_etf 62, us_extended 8, uk_eu_etf 130), their events
since 09-24 applied here. Yahoo, asked about all 340, sided with the stored
history for 218, with EODHD's for 50, and was split on 30; the 39 where it
favoured EODHD's on five or more days (SUPN, CDM1, ITP among them) and TNK were
re-fetched again with `refresh --full-refresh`. `fix-prices --tickers` on the
101 US pairs re-made 5,791 fix rows the restored histories need. Ratio flips
fell from 9,605 bars to 3,370 in `uk_eu_etf` (3,034 before the catch-up) and from
3,464 to 1,634 in `us_etf`. The lane files before the repair are in
`btest/data/archive/eodhd_prices_before_guard_20261205/`. Both versions stay
flawed for a few (INVE-A.ST and some penny stocks: jumps over 50% in the stored
history, worse dividends in EODHD's).

```powershell
uv run python eodhd/cli.py readjust --days 72 --guard-from ..\btest\data\archive\eodhd_prices_before_readjust_20261203   # dry run
```

**Pinned pairs.** `eodhd/readjust_pins.toml` lists the pairs whose stored history
is kept (HR, ADEA, CMRE since 2026-12-03, FCHL since 2026-12-05, each with the
evidence). Only their splits and dividends going ex on or after the pin's
`adjust_from` are applied. `readjust --restore-from DIR --run` puts the
pinned pairs' history back from a copy of the lane files (`DIR/<lane>.parquet`)
first; the scheduler does not admit it. A manual `refresh --full-refresh` of a
pinned pair brings EODHD's history back. After a restore in a US lane run
`fix-prices --tickers <pairs> --run`: a fix dropped while EODHD's history was in
place does not come back with the rows (CMRE's 2025 spin-off correction, 3,647
rows, was re-made that way on 2026-12-03).

```powershell
uv run python eodhd/cli.py readjust us_common --days 60 --restore-from ..\btest\data\archive\eodhd_prices_before_readjust_20261203
```

**EODHD's dividend dates.** From 2016 to 2026-08 EODHD steps `adjusted_close` on
the ex-date its dividend list gives for more than 99.5% of the dividends of 0.5%
or more (us_common 38,459 of 38,540, us_etf 46,391 of 46,558). In 2026 1 to 5%
a month step 1 to 4 bars early, in clusters (108 US ETFs in March, 74 in
November, 446 of those going ex on 12-01), while the closes drop on the listed
ex-date: the adjusted series then gains the dividend on the early bar and loses
it again on the ex-date (IGLT +2.24% on 11-16, -2.46% on 11-19). Re-fetching
does not move them (March's are still early), so `readjust` leaves them alone;
the dividends it applies itself step on the listed ex-date.

## 8. Fundamentals refresh

Fundamentals are **not** append-only anymore. The fetchers support:

- *(default)* backfill — fetch only firms not yet present (initial load / resume),
- `--update` — refresh firms that reported since the last pull (via the EODHD
  `/calendar/earnings` endpoint) plus any new firms; falls back to `--stale-days N`
  if the calendar is unavailable or `--no-calendar` is passed,
- `--full-refresh` — re-fetch every firm (restatement sweep / hard rebuild).

Each run writes a per-firm `fundamentals_fetch_state.csv` sidecar (last `fetched_at`,
`latest_filing_date`, `latest_statement_date`, `n_quarters`), which the status tool
uses for freshness. Re-fetched firms are upserted into `fundamentals_quarterly.parquet`
(merge on `ticker, exchange, statement, date`), so new quarters and restatements land
correctly. The fundamentals stage also writes `coverage_summary.csv`, the file the
common-stock price/event fetchers select their universe from (`both_60q == 1`).

```powershell
# Routine incremental refresh (calendar-targeted) via the CLI. Note the difference:
uv run python eodhd/cli.py refresh --datasets fundamentals --run   # fundamentals ONLY (weekly routine)
uv run python eodhd/cli.py refresh --with-fundamentals --run       # default kinds (per-ticker prices/events + news) PLUS fundamentals

# Or a fetcher directly (e.g. a full rebuild — not exposed through the CLI):
uv run python eodhd/fetch_eodhd_us_fundamentals.py --update
uv run python eodhd/fetch_eodhd_us_fundamentals.py --full-refresh
```

See `FUNDAMENTALS_REFRESH_DESIGN.md` for the rationale and details.

## 9. News lane

One global crawl per UTC day of the `/news` feed (all symbols), deduplicated on a
hash of the link, stored as one zstd parquet per day under `news/articles/`, with a
day-keyed `news_fetch_state.csv`. See `EODHD_NEWS_SENTIMENT_FINDINGS.md` for the
measured feed facts, the design, and the backfill result.

```powershell
uv run python eodhd/fetch_eodhd_news.py --dry-run              # pending days + API-unit estimate, crawls nothing
uv run python eodhd/fetch_eodhd_news.py                        # backfill / resume (uncapped; newest days first)
uv run python eodhd/fetch_eodhd_news.py --from 2026-08-01      # bounded window
uv run python eodhd/cli.py refresh news --run                  # top-up only (capped at 30 days by the registry)
uv run python eodhd/cli.py status news
```

`refresh` (both paths) includes the news top-up by default; the registry pins
`--limit-days 30` so a routine refresh can never become a backfill. Ticker-style
flags (`--tickers`, `--to`, `--full-refresh`) never reach the crawler.

The derived panels are rebuilt incrementally by `refresh` after the news top-up
(all local, no API): `news_symbol_daily.parquet` (kind `news_daily`, per symbol
tag), `issuer_map.parquet` (kind `issuer_map`: symbol line → issuer, from the
fundamentals cache's LEI/ISIN/PrimaryTicker/Listings plus corpus co-tagging) and
`news_issuer_daily.parquet` (kind `news_issuer_daily`: per issuer, one row per
covered member ticker — use this for UK/EU names). `--full` rebuilds every day
(~2–3 min each).

Own scores over the corpus: `uv run python -m scoring.cli plan|run --run|status`
(shell: `score …`), local model by default; sidecars land under
`news/scores/<schema>@<v>/<backend>/` and show up in `status news` and the
`news_scores_<schema>` views. See `NEWS_SCORING_DESIGN.md`.

## 9a. Intraday lane (1m bars)

A liquid subuniverse with 1-minute bars: about 355 US common stocks by median
daily dollar volume (re-ranked each quarter, with a buffer: T1 traded names
join within rank 100 and stay within 130, T2 training breadth joins within 300
and stays within 390, so counts float), 38 context ETFs, GSPC/NDX/VIX, four FX
pairs and eight ISA-eligible LSE ETFs. The lists and rules live in
`intraday_universe.toml`; `build_intraday_universe.py` (local, seconds) writes
`intraday/tickers_INTRADAY.parquet` (current members) and
`intraday/universe_membership.parquet` (point in time, per quarter). Dollar
volume divides out later forward splits, because EODHD's daily `volume` is
split-adjusted while `close` is raw (otherwise future splitters rank first);
`[exclude]` in the toml drops symbols whose daily series is not one security.
A company filed under several symbols (a rename kept in both us_common and
us_extended) ranks once, under the symbol whose 1m bars cover the quarter, and
a name must still trade at the quarter start. `[[alias]]` fetches a renamed
member's early 1m history from its old symbol (BKR from BHGE) and stores it
under the member; `[[mask]]` deletes spans where a symbol's 1m bars are another
security (FI before 2023-06). Early-close days (US 13:00, LSE 12:30) tag the
later bars `post`.

Bars land in `intraday/bars_1m/<TICKER>.<EXCH>_<YYYY>.parquet` (unadjusted,
`ts` = bar open UTC, `date` = exchange-local trading date, `session` =
pre/rth/post/24h). Each request covers at most 118 days of one pair and costs
5 units; a run tops every pair up first, then fills history newest-first.
`bars_1m` is **opt-in** (not in the default refresh or `--fast`).

```powershell
uv run python eodhd/cli.py refresh intraday --datasets bars_1m             # plan + cost (dry-run, runs the fetcher's --dry-run)
uv run python eodhd/cli.py refresh intraday --datasets bars_1m --run       # capped: 25k units / 150 min per run
uv run python eodhd/cli.py refresh intraday --datasets bars_1m --tickers NVDA.US --run
uv run python eodhd/fetch_eodhd_intraday.py --workers 10 --max-minutes 200 # manual, uncapped units (no lock: prefer refresh)
uv run python eodhd/cli.py status intraday
uv run python eodhd/cli.py qc intraday [bars_1m] [--days 30 | --all]
uv run python eodhd/cli.py bars NVDA.US --on 2026-11-11 --freq 5m [--session all] [--adjusted]
uv run python eodhd/cli.py universe intraday --tier T1 [--as-of 2020-06-30] [--changes]
```

Views: `bars_1m`, `bars_1m_state`, `bars_1m_adj` (split-adjusted from the
`splits` view; `split_adj` carries the factor), `intraday_universe`,
`intraday_membership`. `reindex` takes the bars' catalog rows from the state
file instead of scanning them. Use `bars_1m_adj.volume` for US volume: the
vendor's 1m volume mishandles the closing cross, and every run rebuilds a fix
against the daily volume (`intraday_volume.py`, `--volume-fix`;
`EODHD_INTRADAY_DATA_MANIFEST.md` caveat 2). `sync push` includes the bars
(since 2026-11-13).
Scheduled by `eodhd-intraday-1m-daily` (12:00 Tue-Sat), separate from the 01:45 (05:00 until 2026-12-03)
end-of-day job.

## 10. Typical run order (per-ticker scripts)

Refresh universes first, then prices, then event histories. `refresh <lane> --run`
does exactly this; the scripts are listed for windowed / targeted use.

### US / UK-EU common stock

```powershell
uv run python eodhd/fetch_eodhd_us_fundamentals.py           # (initial) writes universe + coverage_summary.csv
uv run python eodhd/fetch_eodhd_us_prices.py
uv run python eodhd/fetch_eodhd_us_dividends.py
uv run python eodhd/fetch_eodhd_us_splits.py

uv run python eodhd/fetch_eodhd_eu_fundamentals.py
uv run python eodhd/fetch_eodhd_eu_prices.py
uv run python eodhd/fetch_eodhd_dividends.py
uv run python eodhd/fetch_eodhd_splits.py
```

### US ETF

```powershell
uv run python eodhd/fetch_eodhd_us_etf_universe.py
uv run python eodhd/fetch_eodhd_us_etf_prices.py --universe provider
uv run python eodhd/fetch_eodhd_us_etf_dividends.py --universe provider
uv run python eodhd/fetch_eodhd_us_etf_splits.py --universe provider
```

Starter sleeve only:

```powershell
uv run python eodhd/fetch_eodhd_us_etf_prices.py --universe starter
uv run python eodhd/fetch_eodhd_us_etf_dividends.py --universe starter
uv run python eodhd/fetch_eodhd_us_etf_splits.py --universe starter
```

### US index / benchmark reference

```powershell
uv run python eodhd/fetch_eodhd_index_ref_universe.py
uv run python eodhd/fetch_eodhd_index_ref_prices.py
```

### UK/EU ETF

```powershell
uv run python eodhd/fetch_eodhd_uk_eu_etf_universe.py
uv run python eodhd/fetch_eodhd_uk_eu_etf_prices.py
uv run python eodhd/fetch_eodhd_uk_eu_etf_dividends.py
uv run python eodhd/fetch_eodhd_uk_eu_etf_splits.py
```

### UK/EU index / benchmark reference

```powershell
uv run python eodhd/fetch_eodhd_uk_eu_index_ref_universe.py
uv run python eodhd/fetch_eodhd_uk_eu_index_ref_prices.py
```

## 11. Useful targeted reruns

Single ticker:

```powershell
uv run python eodhd/fetch_eodhd_uk_eu_etf_prices.py --tickers MAJMEL.CO
uv run python eodhd/fetch_eodhd_uk_eu_etf_dividends.py --tickers MAJMEL.CO
uv run python eodhd/fetch_eodhd_uk_eu_etf_splits.py --tickers MAJMEL.CO
```

Small smoke batch:

```powershell
uv run python eodhd/fetch_eodhd_us_etf_prices.py --universe starter --limit 5 --full-refresh
uv run python eodhd/fetch_eodhd_uk_eu_index_ref_prices.py --limit 5 --full-refresh
```

Windowed rerun:

```powershell
uv run python eodhd/fetch_eodhd_us_etf_prices.py --from 2026-01-01 --to 2026-05-07
uv run python eodhd/fetch_eodhd_uk_eu_etf_dividends.py --from 2025-01-01 --to 2026-05-07
```

## 12. Progress / audit checks

Raw-data quality report. The console output is a colour-coded triage view
(severity glyphs, dataset-kind hues, action-cost colouring); pipe it or pass
`--no-color` for plain text. Scope it by lane, and drill into a single dataset:

```powershell
uv run python eodhd/cli.py qc                    # every price-bearing lane (capped per lane)
uv run python eodhd/cli.py qc us_common          # one lane
uv run python eodhd/cli.py qc us_common splits   # drill-down: all flags for that dataset
uv run python eodhd/cli.py status us_common      # as-of dashboard, one lane

# the underlying script (flags spelled out) still works and can write reports:
uv run python eodhd/report_eodhd_raw_quality.py --lane all --write-report
```

`status`/`qc` take an optional positional `[lane]` (and `qc` a second `[dataset]`
= `prices|dividends|splits`); any `--flags` after them are forwarded untouched.
`qc news` runs the corpus hygiene report instead (`report_news_quality.py`: crawl
gaps, empty/untagged shares, junk symbol tags, re-publications, tagging bursts,
volume by year; trailing 365 days, `--all` for the whole corpus). On
an empty root both say so and name the first-fill command
(`refresh <lane> --with-fundamentals --run`, see §2) instead of failing.

The QC report checks for:

- universe/state/output coverage mismatches,
- stale or sparse price histories,
- duplicate or structurally invalid OHLC rows,
- suspicious ETF zero-volume behavior,
- and dividend/split sidecar inconsistencies.

Persistent hard-error symbols that survive targeted `--full-refresh` repairs should be recorded in the relevant lane manifest as known provider-side exceptions rather than repeatedly re-fetched blindly.

When `--write-report` is used, each audited lane root receives:

- `qc_summary.json`
- `qc_flags.csv`

For a lane-specific audit, inspect:

- the main parquet output (`prices_daily.parquet`, `dividends_history.parquet`, `splits_history.parquet`),
- the state sidecar (`*_fetch_state.csv`),
- and for event lanes the audit sidecar (`*_fetch_audit.csv`).

Interpretation rules:

- `ok`: provider returned data and the lane recorded rows.
- `empty`: provider returned no dividend/split history for that pair.
- `up_to_date`: the pair was already covered through the requested upper bound and no HTTP request was needed on this rerun.

## 13. Operator notes

- Keep factual counts and completion status in the manifests, not in this runbook.
- Update the relevant manifest whenever a lane changes scope, output paths, or observed on-disk counts materially.
- If a session is interrupted, rerun the same script(s) without `--full-refresh` unless a rebuild is explicitly intended.
- After any fetch: `reindex` (catalog) and, if you back up, `sync push --run`.
