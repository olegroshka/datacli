"""Yahoo Finance daily bars, a referee for ``eodhd fix-prices`` beside Alpaca.

Yahoo's daily ``Close`` is adjusted for splits and its ``Adj Close`` for splits
and dividends; its ``Volume`` is split-adjusted. ``frames`` turns one symbol's
history into the two frames :func:`price_fixes.check_ticker` takes, in
:func:`price_fixes.bars_frame`'s columns (``date, open, high, low, close,
volume``):

- as traded: the prices multiplied, and the volume divided, by the product of
  Yahoo's own split ratios after the day (a 4:1 split on S: closes before S
  times 4), for the splits Yahoo's closes already show rescaled. Yahoo lists
  some splits before rescaling its history (SPWR's 1:35 of 2026-11-18, listed
  while the closes before it were still as traded): a split whose day's close
  jumps nearer the split's factor than not at all is taken as not applied,
  and is applied to the adjusted prices here;
- adjusted: the prices scaled by ``Adj Close / Close``, the split-adjusted volume.

Yahoo's close is the official (closing auction) close, Alpaca's the last trade;
the rules in ``price_fixes`` allow for that. Nothing here repairs Yahoo's data
(yfinance's ``repair`` stays off): a symbol Yahoo does not have, or has for
another security, is simply no referee.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Sequence

import numpy as np
import pandas as pd

NAME = "yahoo"
COLUMNS = ["date", "open", "high", "low", "close", "volume"]


class YahooUnavailable(RuntimeError):
    """A whole request failed (network, rate limit): its tickers stay unchecked."""


def available() -> bool:
    """Whether yfinance is installed."""
    try:
        import yfinance  # noqa: F401
    except ImportError:
        return False
    return True


def yahoo_symbol(ticker: str) -> str:
    """Yahoo's symbol of an EODHD US ticker (classes with a dash: BRK-B)."""
    return ticker.replace(".", "-")


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=COLUMNS).astype({"date": "datetime64[ns]"})


def frames(history: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(as traded, adjusted) bars of one symbol's yfinance history (pure).

    ``history``: a date index and Yahoo's ``Open, High, Low, Close, Adj Close,
    Volume`` and ``Stock Splits`` columns, as ``yfinance.download(...,
    auto_adjust=False, actions=True)`` gives them.
    """
    if history is None or history.empty or "Close" not in history.columns:
        return _empty(), _empty()
    h = history.dropna(subset=["Close"]).sort_index()
    h = h[h["Close"] > 0]
    if h.empty:
        return _empty(), _empty()
    splits = h["Stock Splits"].fillna(0.0) if "Stock Splits" in h.columns else pd.Series(0.0, index=h.index)
    ratio = np.array(splits.where(splits > 0, 1.0), dtype=float)  # a writable copy
    closes = h["Close"].astype(float).to_numpy()
    pending = np.ones(len(h))  # splits Yahoo lists but has not applied to its history
    for k in np.flatnonzero(ratio != 1.0):
        if k == 0:
            continue
        jump = np.log(closes[k] / closes[k - 1])
        step = np.log(ratio[k])
        if abs(jump + step) < abs(step) / 2:  # the close still jumps by the split: not applied
            pending[k] = ratio[k]
            ratio[k] = 1.0
    # The product of the ratios of the splits after each day.
    after = np.r_[np.cumprod(ratio[::-1])[::-1][1:], 1.0]
    not_applied = np.r_[np.cumprod(pending[::-1])[::-1][1:], 1.0]
    dates = pd.to_datetime(h.index).tz_localize(None).normalize() if getattr(h.index, "tz", None) else pd.to_datetime(h.index).normalize()
    volume = h["Volume"].astype(float).to_numpy()
    raw = pd.DataFrame(
        {
            "date": dates,
            **{c.lower(): h[c].astype(float).to_numpy() * after for c in ("Open", "High", "Low", "Close")},
            "volume": volume / after,
        }
    )
    scale = (h["Adj Close"] / h["Close"]).astype(float).to_numpy() if "Adj Close" in h.columns else np.ones(len(h))
    # A listed split Yahoo has not applied yet is applied to its adjusted prices
    # here, as Yahoo will (its as-traded prices are right as they are).
    scale = scale / not_applied
    adj = pd.DataFrame(
        {
            "date": dates,
            **{c.lower(): h[c].astype(float).to_numpy() * scale for c in ("Open", "High", "Low", "Close")},
            "volume": volume,
        }
    )
    for f in (raw, adj):
        f["date"] = f["date"].astype("datetime64[ns]")
    raw = raw.drop_duplicates("date", keep="last").reset_index(drop=True)
    adj = adj.drop_duplicates("date", keep="last").reset_index(drop=True)
    return raw[COLUMNS], adj[COLUMNS]


def fetch(
    symbols: Sequence[str], start: dt.date, end: dt.date
) -> dict[str, tuple[pd.DataFrame, pd.DataFrame]]:
    """(as traded, adjusted) bars by Yahoo symbol, ``start`` to ``end`` inclusive.

    A symbol Yahoo has no data for is left out; a request in which every symbol
    failed raises :class:`YahooUnavailable`.
    """
    import yfinance as yf

    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    wanted = list(dict.fromkeys(symbols))
    if not wanted:
        return {}
    try:
        data = yf.download(
            wanted,
            start=start.isoformat(),
            end=(end + dt.timedelta(days=1)).isoformat(),
            auto_adjust=False,
            actions=True,
            repair=False,
            group_by="ticker",
            threads=True,
            progress=False,
            multi_level_index=True,
            timeout=30,
        )
    except Exception as exc:  # the request itself
        raise YahooUnavailable(f"{type(exc).__name__}: {exc}") from exc
    out: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
    if data is not None and not data.empty:
        tops = set(data.columns.get_level_values(0)) if isinstance(data.columns, pd.MultiIndex) else set()
        for s in wanted:
            if s not in tops:
                continue
            raw, adj = frames(data[s])
            if not raw.empty:
                out[s] = (raw, adj)
    if not out:
        errors = getattr(getattr(yf, "shared", None), "_ERRORS", {}) or {}
        failed = [errors[s] for s in wanted if s in errors]
        if failed and len(failed) == len(wanted) and any(
            "rate" in str(e).lower() or "timed out" in str(e).lower() or "connection" in str(e).lower()
            for e in failed
        ):
            raise YahooUnavailable(str(failed[0])[:200])
    return out
