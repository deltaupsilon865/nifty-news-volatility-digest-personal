"""Publish per-symbol candle files for the Charts tab: data/candles/<FILE>.json + index.json.

Each file holds ~1 year of daily candles, the last few sessions of 15-minute candles, EMA and
RSI series, support/resistance, detected patterns, the plain-English analysis cards, the trend
forecast and the digest's expected range. Prices are rounded and stored as column arrays to
keep files small. Files for symbols no longer in the digest are deleted."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import pandas as pd

from common import config
from common.log import get_logger
from common.models import ExpectedRange, TrendForecast
from volatility import technicals as ta

log = get_logger("candles")


def candles_dir(data_dir: Path | None = None) -> Path:
    return (data_dir or config.DATA_DIR) / "candles"


def file_stem(symbol: str) -> str:
    """Safe, stable file name: 'NIFTY 50' -> 'NIFTY_50', 'M&M' -> 'M_M'."""
    return re.sub(r"[^A-Za-z0-9-]+", "_", symbol).strip("_") or "X"


def _num(series: pd.Series, nd: int = 2) -> list:
    return [None if pd.isna(v) else round(float(v), nd) for v in series]


def _ohlcv(df: pd.DataFrame, times: list) -> dict:
    out = {"t": times, "o": _num(df["Open"]), "h": _num(df["High"]), "l": _num(df["Low"]),
           "c": _num(df["Close"])}
    if "Volume" in df:
        out["v"] = [0 if pd.isna(v) else int(v) for v in df["Volume"]]
    return out


def build_payload(symbol: str, name: str, is_index: bool, daily: pd.DataFrame,
                  intraday: pd.DataFrame | None, trend: TrendForecast | None,
                  expected: ExpectedRange | None, generated_at: datetime,
                  cfg: dict | None = None) -> dict:
    cfg = cfg or config.settings().get("candles", {})
    d = daily.dropna(subset=["Open", "High", "Low", "Close"])
    close = d["Close"]
    ema_periods = [int(p) for p in cfg.get("ema_periods", [20, 50, 200])]
    rsi_period = int(cfg.get("rsi_period", 14))
    levels = ta.swing_levels(d, max_levels=int(cfg.get("max_levels", 3)))
    patterns = ta.detect_patterns(d, lookback=int(cfg.get("pattern_lookback", 10)))
    payload = {
        "symbol": symbol, "name": name, "is_index": is_index,
        "generated_at": generated_at.isoformat(),
        "as_of": pd.Timestamp(d.index[-1]).strftime("%Y-%m-%d") if len(d) else None,
        "daily": _ohlcv(d, [pd.Timestamp(x).strftime("%Y-%m-%d") for x in d.index]),
        "ema": {str(p): _num(ta.ema(close, p)) for p in ema_periods},
        "rsi": _num(ta.rsi(close, rsi_period), 1),
        "levels": levels,
        "patterns": patterns,
        "analysis": ta.analyse(d, tuple(ema_periods), rsi_period, levels, patterns),
        "forecast": trend.model_dump(mode="json") if trend else None,
        "expected_range": (expected.model_dump(mode="json", exclude={"history"})
                           if expected else None),
        "intraday": None,
    }
    if intraday is not None and not intraday.empty:
        i = intraday.dropna(subset=["Open", "High", "Low", "Close"])
        payload["intraday"] = _ohlcv(i, [int(ts.timestamp()) for ts in i.index])
    return payload


def publish(entries: list[dict], generated_at: datetime, data_dir: Path | None = None) -> dict:
    """entries: [{symbol, name, is_index, daily, intraday, trend, expected}]. `daily` may be
    None (no Yahoo data): the symbol is still listed so its chart can say "no data".
    Returns counts."""
    out_dir = candles_dir(data_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    index, written, keep = [], 0, {"index.json"}
    for e in entries:
        stem = file_stem(e["symbol"])
        row = {"symbol": e["symbol"], "name": e["name"], "is_index": e["is_index"],
               "file": f"{stem}.json", "has_data": False}
        trend: TrendForecast | None = e.get("trend")
        if trend:
            row["calls"] = {str(h.horizon): h.call for h in trend.horizons}
        daily = e.get("daily")
        if daily is not None and len(daily) >= 2:
            try:
                payload = build_payload(e["symbol"], e["name"], e["is_index"], daily,
                                        e.get("intraday"), trend, e.get("expected"), generated_at)
                text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                (out_dir / row["file"]).write_text(text, encoding="utf-8")
                keep.add(row["file"])
                row["has_data"] = True
                written += 1
            except Exception as exc:  # noqa: BLE001 - one bad symbol must not stop the rest
                log.warning("Candle file for %s failed: %s", e["symbol"], exc)
        index.append(row)
    index.sort(key=lambda r: (not r["is_index"], r["symbol"]))
    (out_dir / "index.json").write_text(
        json.dumps({"generated_at": generated_at.isoformat(), "symbols": index},
                   ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    removed = 0
    for p in out_dir.glob("*.json"):
        if p.name not in keep:
            p.unlink()
            removed += 1
    log.info("Candle files: %d written, %d symbols listed, %d stale removed",
             written, len(index), removed)
    return {"candle_files": written, "candle_symbols": len(index), "candle_removed": removed}
