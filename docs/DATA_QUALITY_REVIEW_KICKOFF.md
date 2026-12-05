# Data-quality logic review: kickoff prompt

Written 2026-12-05, for a fresh session on a stronger model. Paste everything
below the line as the first message, from the repository root
(`C:\Users\olegr\PycharmProjects\datacli`, branch `main`).

---

## Your task

Review **all the logic in datacli that judges, corrects, masks or drops market
data** before it reaches its consumers. Do it systematically and adversarially,
as an independent reviewer. The author of most of this code (an earlier model
session) wrote this brief. Do not trust its reasoning: check it.

The owner's complaint is that fixes have repeatedly broken data and then been
fixed after the fact. Your job is to find, before the owner does:

1. **Logic defects.** Code that does something other than what its docstring,
   the README or the substrate says, or that is wrong on inputs the tests never
   exercise.
2. **Unsound assumptions.** Thresholds, heuristics or vendor conventions taken
   as fact without evidence.
3. **Harm paths.** Any way a check, correction or re-fetch can make stored or
   derived data worse than the vendor's original. Silent harm counts most.
4. **Missing checks.** Known vendor failure modes (listed below) that no code
   detects, or that only some consumers guard against.
5. **Honesty gaps.** Places where a job or command reports success while data
   quality degraded, such as tickers left unchecked, events listed but not
   applied, or a referee that failed.

This is a review. Do not change stored data, the scheduler or the jobs. You may
write code (probes, failing tests that demonstrate a defect) on your own branch.
Do not commit to `main`, and do not push without the owner's say-so.

## Hard rules

Read `AGENTS.md` first. In particular:

- **No paid EODHD calls.** The daily allowance (100k units) is shared with
  nightly jobs, and AGENTS.md forbids paid work just to test. Do not run
  `refresh`, `probe`, per-ticker fetchers or `readjust --guard-from`. Ask the
  owner if a vendor call is truly needed.
- **Never write under the data roots.** The roots are set in `datacli.toml` (do
  not edit it). The EODHD root is `C:\Users\olegr\PycharmProjects\btest\data\raw\eodhd`,
  and the other sources (`finra`, `borrow`, `registers`, `sec`, `positioning`,
  `alpaca`, `linkage`, `macro`) sit beside it (`storage/cli.py` `SIBLING_ROOTS`).
  Everything under the EODHD root is pushed to Google Drive by the nightly jobs,
  so a stray file there gets uploaded. Work on copies in your scratch directory.
  Never run anything with `--run`.
- **Read data directly.** Use read-only DuckDB or pandas on the parquet files.
  Do not hold the EODHD root lock (any datacli command that writes) across
  01:45 London (daily job, exclusive), 23:30 London (FINRA job) or 12:00 London
  (intraday job, Tuesday to Saturday). Dry runs that only read are fine outside
  those times.
- **Alpaca.** The key is shared, so keep request volume modest. Make no Alpaca
  request in the quiet window 15:30–16:15 New York (20:30–21:15 UTC, see
  `alpaca/quiet.py`). `eodhd fix-prices` honours the window by itself, but your
  own scripts must too. Keys come from the user environment variables
  `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY`. Never print or log them.
- **Yahoo** (yfinance, in the venv). It rate-limits: use chunks of about 40
  symbols with pauses. Never record a rate-limited symbol as missing.
- **Environment and git.** Use `.venv\Scripts\python.exe`. Never stage the
  user-local or other-session files listed in AGENTS.md, and leave the dirty
  files in `git status` alone.

## The standard of evidence (the owner's rule)

> Corrections only on referee evidence. Never on a model's judgement of whether
> a price move "looks real".

- **Referees.** Alpaca's consolidated-tape (SIP) daily bars and Yahoo's daily
  bars are the referees for US prices. The vendor's own records (its split and
  dividend lists) can justify applying the vendor's own events.
- **No referee, no correction.** The UK/EU lanes have no referee. Their errors
  are flagged, not corrected.
- **A wrong fix is worse than none.** The first `fix-prices` version replaced
  real closes with Alpaca zero-volume placeholders (SMCI 2020-01-10/13). A Yahoo
  audit found 3,345 wrong changed returns against 633 right.

**Hold yourself to the same standard.** Back every claim that a stored value is
wrong with a referee comparison or the vendor's own records, with numbers. Label
anything else "unverified". Never present inference as fact: the owner reacts
strongly to that, and rightly.

## Why it matters (consumers)

Here is where the data goes:

| Consumer | Where | What it reads |
|---|---|---|
| btest research backtests | `scripts/export_btest_inputs.py` | `prices` view, with the overlay; min dollar ADV $5M. A symbol with one failing bar is dropped. |
| ISA book | `scripts/export_isa_inputs.py` | Overlay, pence to pounds, GBPUSD splice. |
| Positioning datasets and evaluations | `positioning/` | Includes `price_quality_flag`, which masks wild one-day moves. |
| Linkage | `linkage/returns.py` | Has its own drop rules for returns across events, gaps, big dividends and jumps. |
| Intraday | `bars_1m_adj` view, `eodhd/intraday_volume.py` | Includes a volume fix. Live trading (blive, on IB) uses this lane. |
| Google Drive | `storage/` | Push-only backup. |

The `prices` view applies the corrections overlay and `prices_vendor` is plain
EODHD (`eodhd/explore_eodhd.py`). `eodhd/daily_store.py` applies the overlay
unless asked not to (`fixes=False`). Check whether **every** consumer applies
the overlay the same way.

## System map: what to review

Read `eodhd/README.md` sections 6, 7, 7a, 7b and 9a, then `docs/REFERENCE.md`,
then `docs/scheduler-initiative/INV-002-command-capability.md` (command
capabilities). Then review the code below.

**Nightly daily job** (01:45 London; read its installed definition with the
scheduler's read-only commands):

1. `refresh --fast` (bulk)
2. `reindex`
3. `sync push`
4. `eodhd readjust --days 10 --run`
5. `eodhd fix-prices --days 10 --run`
6. `alpaca fetch`
7. `linkage build`
8. `sync push`

| Area | Files | Questions to start from |
|---|---|---|
| Ingest | `eodhd/fetch_eodhd_bulk.py`, `eodhd/fetch_eodhd_*`, `eodhd/_http.py`, `eodhd/_atomic.py`, `eodhd/schema.py`, `eodhd/eodhd_datasets.py` | Can a failed or partial vendor response be stored as "no data" or "no events"? Does event coverage advance only when the window was really scanned (the 2026-10/11 event-loss bug)? Are re-listed or revised rows merged correctly? |
| Raw QC | `eodhd/report_eodhd_raw_quality.py`, `eodhd/qc_eodhd_refresh.py`, `eodhd/status_eodhd.py`, `eodhd/report_intraday_quality.py` | What do they catch, and what do they miss from the incident list below? Which findings fail a job and which only print? |
| Re-adjusting history | `eodhd/readjust.py`, `eodhd/readjust_pins.toml`, `eodhd/cli.py` (`cmd_readjust`) | See "Decisions to judge" below. |
| Corrections overlay | `eodhd/price_fixes.py`, `eodhd/yahoo_ref.py`, `alpaca/client.py` (bars), `overlay_sql` / `fixes_path` consumers | The rules (identity, close, adjustment, placeholders, other-listing tail, do-no-harm). Interactions between the rules on the same day. Stale fixes, which apply only while the EODHD row still has the original values. |
| Intraday | `eodhd/fetch_eodhd_intraday.py`, `eodhd/intraday_volume.py`, `eodhd/build_intraday_universe.py`, `eodhd/intraday_universe.toml` (aliases, masks) | Volume regimes around 2023-06-22. `coverage_through` versus vendor lag. Lookahead in universe ranking (EODHD daily volume is split-adjusted while close is raw). |
| Auctions | `alpaca/auctions.py`, `alpaca/qc.py`, `alpaca/coverage.py`, `alpaca/universe.py` | Cross choice, aliases, coverage claims. |
| Derived masks | `linkage/returns.py`, `linkage/qc.py`, `positioning/factors.py` (`price_quality_flag`), `positioning/basis.py`, `positioning/dataset.py` | Do the masks hide errors that should be fixed upstream? Are any filters computed with future data (full-sample medians, flags computed after the fact)? |
| Exports | `scripts/export_btest_inputs.py`, `scripts/export_isa_inputs.py` | Survivorship and lookahead in the liquidity filter and the bar-failure drop. Pence/pounds handling. Whether the overlay is applied. |
| Other sources (lighter) | `finra/`, `borrow/`, `registers/`, `sec/`, `macro/` (their `qc` and `store` modules) | Gaps, backfills and withdrawn rows. Whether "status ok" can hide stale data. |
| Transport | `storage/engine.py`, `storage/cli.py` | Can a half-written file, or one written mid-run by another job, be pushed? Atomic writes and locks. |
| Honesty | `scheduler/` (typed results, journal) and the step commands' exit codes | Does a job succeed while tickers were left unchecked, events were listed but not applied, or a referee failed? |

## Known incidents: show each is covered, then look for siblings

Each incident below is a failure mode that actually happened. For each one:
state the invariant that would have caught it; show the code that now enforces
it, and the test; then search for the same pattern elsewhere.

1. **Bulk refresh dropped splits and dividends**, 2026-10-03 to 11-22. Event
   coverage advanced only for pairs that had an event, so quiet pairs fell out
   of the window. Fixed in `7ec7687e`. SNDK's 8:1 split showed as a -90% day.
2. **Bulk refresh never re-scales `adjusted_close` history.** Each new bar is
   appended with adjusted == close, so every split and dividend after a bar
   stays out of the history before it. Hence `eodhd readjust` (`f5313e8f`,
   2026-12-03).
3. **Readjust's full re-fetch damaged about 250 pairs** (catch-up of 3,907
   pairs, 2026-12-03). The causes:
   - In EODHD's re-fetched history, the adjusted/close ratio flips between two
     values bar to bar on zero-volume days (FLRT: 0.66213 on traded days,
     0.68654 on zero-volume days).
   - Reverse splits came back garbled (FCHL's 1:200: closes divided by 200 and
     rounded to 4 decimals).
   - Ticker reuse spliced different securities (HR, SUPN, CMRE).

   The stored history is itself EODHD's, from an earlier fetch, and also has
   errors (HUN before 2014 was ×10; TNK had a +690% split day). In response, a
   guard came first (`7919f4a4`). Then re-fetching was switched off entirely
   (`d66f99ef`): readjust now applies EODHD's listed events to the stored
   history locally. Archives of each state:
   - `btest/data/archive/eodhd_prices_before_readjust_20261203/`
   - `btest/data/archive/eodhd_prices_before_guard_20261205/`
   - `btest/data/archive/eodhd_prices_before_local_readjust_20261205/`
4. **`fix-prices` v1 was harmful** (SMCI, see above). v1 is kept at
   `btest/data/archive/eodhd_fixes_v1_20261123`. The v4 rules (`5e00c989`) came
   out of that. Two consequences:
   - Alpaca's close is the last trade, while EODHD's and Yahoo's are the
     official close.
   - Spin-off adjustment methods differ between sources: Alpaca adjusts CMRE
     2025-05-07, Yahoo does not; likewise DHR/Fortive, LGND/OmniAb, AMC/APE.
5. **EODHD dates some 2026 dividends 1–4 bars early** relative to its own
   dividend list (IGLT +2.24% on 11-16, -2.46% on 11-19). The adjusted series
   then shows the dividend early and takes it back on the ex-date.
6. **London dividends** come in pounds or pence. The unit is inferred from the
   pair's own earlier dividends (CLDN: 0.2384 on a 389p close).
7. **Intraday 1m volume** changed closing-cross treatment on 2023-06-22
   (`eodhd/intraday_volume.py` docstring). Vendor holes exist (TSLA 2023–24).
8. **Zero-volume placeholder bars and vendor spikes**: QRVO's post-delisting
   bar at 2070.39, WTIB 34→3371, WILC 30→8948. Leveraged-ETF reverse splits
   jump before the vendor's ex-date (QUBX, NBIZ 2026-09-17 against 09-22).
9. **EU bad bars, no referee.**
   - CSH2: adjusted sawtooth ×250 on zero-volume days, closes clean.
   - 0RH1: a 278.56 close on 483 shares (thin LSE 0xxx lines).
   - INVE-A.ST, MDXH; ORX.ST's vendor split factor.
   - uk_eu_etf: about 3,370 ratio flips remain.
10. **Yahoo lists some splits before rescaling its history** (SPWR's 1:35 of
    2026-11-18). `eodhd/yahoo_ref.py` now detects this from Yahoo's own closes.
11. **The two-referee trial made a wrong fix**, 2026-12-05, on days only Yahoo
    had. DRCT trades OTC after its Nasdaq exit (Alpaca's bars stop 2026-10-02);
    Yahoo's prints bounce between 0.051 and 0.12. On 2026-11-19 the close rule
    *and* the adjustment rule fired, rescaling 4.8 years of adjusted history by
    0.425 with no corporate action. That is why `--referees auto` is Alpaca
    alone, with Yahoo only as fallback (`d30cc6ab`). The same shape (a close
    fix plus the history before it rescaled by the same factor) appears on 53
    days in 51 pairs of the live overlay. Checked on 2026-12-05, they are split
    days the vendor printed in old units, mostly leveraged ETFs: the corrected
    adjusted returns within 10 days match Alpaca on 50 of 52 days and Yahoo on
    38 of 41, against 4 for the vendor's. The exceptions are VRE 2026-05-21
    and BKHAR 2025-12-02, off by about 0.5 (log) in both versions, and KDNY
    2018, which had no referee data. The check is in `clash_live*.csv` (see
    "Trial data"). So the defect needs a single-referee day. Confirm this
    independently, and look for other ways the rules interact.

## Decisions to judge (made 2026-12-05, not yet independently reviewed)

**Readjust** (`eodhd/readjust.py`):

- **Staleness.** A dividend or small split (<1.5x) is stale when the
  adjusted/close ratio does not step on the first bar on or after the ex-date,
  nor on the 4 bars before (`EARLY_BARS`). A split above 1.5x is stale when the
  adjusted move is nearer the price jump than no move at all. Are these right
  for reverse splits, stock dividends, and the ratio sawtooth?
- **Local factor.** The factor is `1 - scale * dividend / close_before`, or
  `1 / split_ratio`, multiplied onto `adjusted_close` before the ex-date. Is
  `close_before` (the last close before the ex-date) the right base, including
  on zero-volume or placeholder bars?
- **`BIG_EVENT = 0.10`.** An event taking more than 10% that is not a large
  split must show the first traded close on or after the ex-date falling by at
  least half the event. DRAL (6.32 on a 12.16 close, no fall) is not applied;
  ELME (liquidation, 1.77→0.04) is. This is a consistency check of the vendor's
  event against the vendor's prices. Is it sound, or a heuristic posing as
  evidence? What would a referee check for these events look like?
- **London units** (`history_scales`). The unit comes from how EODHD adjusted
  the pair's last 4 earlier dividends: each vote counts within a factor of 2,
  measured as the mean log ratio over 6 bars either side. Back-test: 31,242 of
  31,314 right, 72 wrong. Without evidence the event is not applied.
- **Never re-fetching** means EODHD's later corrections to old history are
  never picked up, nor are revised event amounts. Is that the right trade-off?
  What should detect it?
- **The backlog.** 27 older vendor-stale events are listed but not applied:
  TGL, GGRP and SPWR splits, Helsinki and LSE 0xxx dividends, among others. The
  plan is to apply them only after a referee check. Design that check.

**Fix-prices with two referees** (`eodhd/price_fixes.py` `referee_consensus`,
`check_referees`; `eodhd/yahoo_ref.py`):

- Agreement within 5% (log) on the as-traded close *and* on the adjusted move
  since the previous shared day.
- A disagreeing day is a "no referee" day, and no adjusted return is compared
  across it.
- A day only one referee has counts on that referee's word. Yahoo's adjusted
  values are levelled to Alpaca's at the nearest agreeing day.
- A failed Yahoo request leaves its tickers unchecked.
- Each referee's identity check is run separately.
- Yahoo's as-traded prices are its split-adjusted close times its own later
  split ratios. The "pending split" test applies when a split day's close
  still jumps by more than half the split's factor.

Questions:

- Are single-referee days acceptable evidence, especially OTC tails and
  delisted names, where Yahoo has data and Alpaca does not?
- What audit would justify making both referees the default? The owner may
  drop Alpaca, leaving Yahoo as the sole referee, and that mode is unaudited
  too.
- What should happen on the 38 of 172 nightly-scope pairs where both referees
  drop fixes Alpaca alone makes? Examples: CREG, TTOO, BSPM, SEII, YRIV, KLDO,
  OMH, VAXX, SSKN. SSKN shows 2,012 disagreeing days, so is Yahoo another
  series that passed the identity check?

## Trial data you can use

The two-referee trial outputs, copied out of the session scratch (under
`btest/data/archive/fix_prices_referee_trial_20261205/`):

- `nightly_both/`: `fix-prices --days 10` with both referees.
- `nightly_alpaca/`: the same scope with Alpaca alone.
- `sweep_both/`: `fix-prices --all` with both referees, dry run.

Compare them with the live overlay
`btest/data/raw/eodhd/_fixes/us_daily_prices.parquet` (Alpaca alone, 558,878
rows) and its checks `us_daily_checks.parquet`.

The full sweep against the live overlay (2026-12-05):

| | Live (Alpaca alone) | Both referees |
|---|---|---|
| Pairs fixed | 4,261 | 4,306 |
| Fix rows | 558,878 | 506,370 |
| Tail placeholders dropped | 117,502 | 78,152 |
| Do-no-harm rejects | 17,129 | 17,128 |

- Of the 475,607 fix rows the two runs share, 475,586 are identical.
- **94 pairs lose all their fixes** with both referees (47,455 rows). The
  biggest are spin-off names where Alpaca adjusts and Yahoo does not (CMCT,
  LGND, CMRE, DHR, PSHG, KBA, BGMS, FURY).
- **139 pairs gain fixes** (26,473 rows). 24,170 of those rows rest on Yahoo
  alone, which is DRCT's risk class. In all, 32,549 rows over 122 pairs rest on
  Yahoo alone.
- The tail-placeholder drop shrinks because Yahoo shows OTC trading after
  Alpaca's last day. Whether those vendor tail bars are real prices is
  unresolved.

## Method

1. **Read first**, then for each area write down the invariants it must
   guarantee (for example: "a fix never adds a move larger than 1.5x"; "event
   coverage advances only over a window actually scanned"; "a lane file is
   never replaced by a shorter or garbled history").
2. **Trace the code** against each invariant, and look for inputs that break
   it. Prefer small synthetic cases (the tests in `tests/test_price_fixes.py`
   and `tests/test_eodhd_readjust.py` show the fixtures). Write a failing test
   when you find a defect.
3. **Quantify on real data**, read-only. How many pairs and rows does each
   defect touch, and which consumers see them (overlay applied or not; masked
   downstream or not)?
4. **Check against referees** where a claim depends on what the true price was.
   Report agreement counts, not anecdotes.
5. **Cross-cutting checks**:
   - Do all consumers see the same corrected prices?
   - Do any quality filters use future information?
   - Do the tests cover every incident above?
   - Do the docs (README, REFERENCE, INV-002, docstrings) describe what the
     code does?

## Deliverable

Write `docs/DATA_QUALITY_REVIEW-<date>.md` on your branch, with these sections:

1. **Verdict.** A one-paragraph assessment and the 5 most important findings.
2. **Findings.** One row per finding:
   - id and area;
   - severity: *corrupting stored or exported data now* / *latent* (needs an
     input that will occur) / *robustness* / *documentation*;
   - the defect, in one sentence;
   - the evidence: `file:line`, the query or test, the numbers, and the referee
     comparison where relevant;
   - who is affected (pairs, rows, consumers);
   - the proposed remedy and the test or oracle that would prove it;
   - the effort.
3. **Verified.** The invariants you checked and found to hold, with how.
4. **Owner decisions.** The choices only the owner can make, each with your
   recommendation. Examples: whether Yahoo may referee EU lines; whether
   single-referee days may justify fixes; whether to apply the readjust backlog.
5. **Not reviewed.** What you did not get to, and why.

Rank findings by harm. Be concrete and short. Where you are unsure, say so and
say what would settle it.
