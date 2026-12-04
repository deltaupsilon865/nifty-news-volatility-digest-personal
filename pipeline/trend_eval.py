"""Judge earlier trend forecasts against what the market actually did.

This is THE accuracy measure of the project: was the up / down / sideways call right?
How far the price moved is recorded for context but never changes the verdict.

For a digest made for session D and a horizon of h sessions:
  reference close = the last close before D (what the forecast started from)
  outcome close   = the close of the h-th session counting D as the first
  up hit          = outcome > reference
  down hit        = outcome < reference
  sideways hit    = |change| <= sideways_atr_fraction * ATR% * sqrt(h)
A (digest, horizon) pair is evaluated once that h-th session has closed; one row per
distinct symbol (a stock named by several news items is counted once)."""
from __future__ import annotations

import csv
import math
from datetime import date
from pathlib import Path
from typing import Callable

import pandas as pd

from common import config
from common.log import get_logger
from common.market_calendar import is_trading_day, next_trading_day
from common.models import Digest, TrendForecast

log = get_logger("trend_eval")

FIELDS = ["trading_date", "horizon", "symbol", "is_index", "is_market", "call", "conviction",
          "score", "news_score", "ref_date", "ref_close", "outcome_date", "outcome_close",
          "change_pct", "atr_pct", "prev_session_change_pct", "hit"]


def trend_eval_path(data_dir: Path | None = None) -> Path:
    return (data_dir or config.DATA_DIR) / "trend_evaluation.csv"


def done_keys(path: Path) -> set[tuple[str, int]]:
    if not path.exists():
        return set()
    with path.open(encoding="utf-8") as fh:
        return {(r["trading_date"], int(r["horizon"])) for r in csv.DictReader(fh)}


def nth_session(start: date, n: int, hols: dict | None = None) -> date:
    """The n-th trading session counting `start` (or the first session after it) as 1."""
    d = start if is_trading_day(start, hols) else next_trading_day(start, hols)
    for _ in range(n - 1):
        d = next_trading_day(d, hols)
    return d


def call_hit(call: str, change_pct: float, atr_pct: float | None, horizon: int,
             sideways_fraction: float) -> bool:
    if call == "up":
        return change_pct > 0
    if call == "down":
        return change_pct < 0
    band = sideways_fraction * (atr_pct or 1.0) * math.sqrt(horizon)
    return abs(change_pct) <= band


def forecasts_in(digest: Digest) -> dict[tuple[str, bool], TrendForecast]:
    out: dict[tuple[str, bool], TrendForecast] = {}
    if digest.market_trend:
        out[(digest.market_trend.symbol, True)] = digest.market_trend
    for it in digest.items:
        for s in it.stocks:
            if s.trend and (s.symbol, s.is_index) not in out:
                out[(s.symbol, s.is_index)] = s.trend
    return out


def evaluate_trends(digest: Digest, horizon: int,
                    get_frame: Callable[[str, bool], pd.DataFrame | None],
                    sideways_fraction: float = 0.3) -> list[dict]:
    day = pd.Timestamp(digest.trading_date)
    market = digest.market_trend.symbol if digest.market_trend else None
    rows = []
    for (sym, is_idx), fc in forecasts_in(digest).items():
        hf = fc.for_horizon(horizon)
        if hf is None or fc.as_of >= digest.trading_date:
            continue  # a forecast that already saw the session it predicts is never scored
        df = get_frame(sym, is_idx)
        if df is None or df.empty:
            continue
        before, after = df[df.index < day], df[df.index >= day]
        if before.empty or len(after) < horizon:
            continue
        ref, out = before.iloc[-1], after.iloc[horizon - 1]
        ref_close, out_close = float(ref["Close"]), float(out["Close"])
        change = (out_close / ref_close - 1) * 100
        prev_chg = ((ref_close / float(before["Close"].iloc[-2]) - 1) * 100
                    if len(before) >= 2 else None)
        rows.append({
            "trading_date": digest.trading_date, "horizon": horizon, "symbol": sym,
            "is_index": is_idx, "is_market": sym == market, "call": hf.call,
            "conviction": hf.conviction, "score": hf.score,
            "news_score": "" if fc.news_score is None else fc.news_score,
            "ref_date": before.index[-1].strftime("%Y-%m-%d"), "ref_close": round(ref_close, 2),
            "outcome_date": after.index[horizon - 1].strftime("%Y-%m-%d"),
            "outcome_close": round(out_close, 2), "change_pct": round(change, 3),
            "atr_pct": "" if fc.atr_pct is None else fc.atr_pct,
            "prev_session_change_pct": "" if prev_chg is None else round(prev_chg, 3),
            "hit": call_hit(hf.call, change, fc.atr_pct, horizon, sideways_fraction),
        })
    return rows


def append_rows(rows: list[dict], path: Path) -> int:
    if not rows:
        return 0
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)
    return len(rows)


def pending(digest_dates: list[str], horizons: list[int], today: date,
            done: set[tuple[str, int]], hols: dict | None = None,
            lookback: int = 40) -> list[tuple[str, int]]:
    """(digest date, horizon) pairs whose outcome session closed before today and that are
    not in the CSV yet."""
    out = []
    for d in sorted(digest_dates)[-lookback:]:
        start = date.fromisoformat(d)
        for h in horizons:
            if (d, h) not in done and nth_session(start, h, hols) < today:
                out.append((d, h))
    return out
