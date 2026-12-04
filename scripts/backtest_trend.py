"""Walk-forward backtest of the TECHNICAL half of the trend forecast (no news, no LLM).

For every past session t it forecasts using only candles up to t, then checks the close h
sessions later, exactly as the live accuracy tracker does. Compares against two naive
baselines so you can see whether the rules add anything:
  always-up   call "up" every day (Indian equities drift upward)
  persistence repeat the direction of the last session

Usage:  python scripts/backtest_trend.py [SYMBOL ...]   (default: NIFTY 50 + 20 large caps)
Needs network (Yahoo Finance). Costs nothing. Not investment advice.
"""
from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402

from common import config  # noqa: E402
from pipeline.trend_eval import call_hit  # noqa: E402
from volatility.ranges import PriceStore, yahoo_ticker  # noqa: E402
from volatility.trend import forecast  # noqa: E402

DEFAULT = ["NIFTY 50", "NIFTY BANK", "HDFCBANK", "RELIANCE", "ICICIBANK", "INFY", "TCS",
           "BHARTIARTL", "LT", "ITC", "SBIN", "KOTAKBANK", "AXISBANK", "HINDUNILVR", "BAJFINANCE",
           "MARUTI", "SUNPHARMA", "TATAMOTORS", "NTPC", "TITAN", "ULTRACEMCO", "ASIANPAINT"]
WARMUP = 210  # bars needed before the first forecast (EMA 200)


def main(symbols: list[str]) -> None:
    cfg = config.settings()["trend"]
    side = float(cfg["evaluation"]["sideways_atr_fraction"])
    idx_names = set(config.settings()["indices"])
    ps = PriceStore(cache_dir=Path(config.DATA_DIR) / "cache" / "backtest")
    # Two years so there is a year of forecasts after the EMA-200 warm-up.
    config.settings()["candles"]["history_days"] = 500
    tickers = {s: yahoo_ticker(s, s in idx_names) for s in symbols}
    ps.fetch(list(tickers.values()))
    stats: dict = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for sym, t in tickers.items():
        df = ps.get(t)
        if df is None or len(df) < WARMUP + 10:
            print(f"skip {sym}: not enough history")
            continue
        close = df["Close"].to_numpy()
        for i in range(WARMUP, len(df) - 1):
            fc = forecast(sym, df.iloc[: i + 1], [], 1, cfg)
            if fc is None:
                continue
            for hf in fc.horizons:
                h = hf.horizon
                if i + h >= len(df):
                    continue
                chg = (close[i + h] / close[i] - 1) * 100
                hit = call_hit(hf.call, chg, fc.atr_pct, h, side)
                for key in ("all", f"call:{hf.call}", f"conv:{hf.conviction}"
                            if hf.call != "sideways" else "conv:sideways"):
                    stats[h][key][0] += hit
                    stats[h][key][1] += 1
                stats[h]["base:always-up"][0] += chg > 0
                stats[h]["base:always-up"][1] += 1
                last = close[i] / close[i - 1] - 1
                stats[h]["base:persistence"][0] += (chg > 0) == (last > 0)
                stats[h]["base:persistence"][1] += 1
                if hf.call != "sideways":
                    stats[h]["directional-only"][0] += hit
                    stats[h]["directional-only"][1] += 1
    for h in sorted(stats):
        print(f"\n=== horizon {h} session(s) ===")
        for key in sorted(stats[h]):
            hits, n = stats[h][key]
            print(f"  {key:22s} {hits / n * 100:5.1f}%   n={n}")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    main(sys.argv[1:] or DEFAULT)
