"""Rebuild trend forecasts and candle files for the latest digest, with no LLM calls.

Downloads fresh Yahoo prices, recomputes each symbol's trend forecast from the digest's news
plus today's candles, and rewrites data/candles/. Use it to try the Charts tab locally or to
refresh charts without spending on a full run.

  python scripts/refresh_charts.py                 # candle files only
  python scripts/refresh_charts.py --write-digest  # also store the forecasts in latest.json

--write-digest is for local previews only. Forecasts made after a digest's session has
started would be look-ahead, so the accuracy tracker skips any forecast whose candles reach
the session it predicts. Don't commit a digest rewritten this way.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common import config  # noqa: E402
from common.log import get_logger, setup_logging  # noqa: E402
from common.market_calendar import now_ist  # noqa: E402
from pipeline.output import load_digest  # noqa: E402
from run_pipeline import build_forecasts, publish_candles  # noqa: E402
from volatility.ranges import PriceStore, expected_range, yahoo_ticker  # noqa: E402
from volatility.trend import skew_direction  # noqa: E402

log = get_logger("refresh_charts")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write-digest", action="store_true")
    args = ap.parse_args()
    setup_logging()
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    latest = config.DATA_DIR / "latest.json"
    digest = load_digest(latest)
    now = now_ist()
    prices = PriceStore(today=now.date())
    settings = config.settings()
    tickers = [yahoo_ticker(settings["mapping"]["index_symbol"], True)]
    tickers += [yahoo_ticker(s.symbol, s.is_index) for it in digest.items for s in it.stocks]
    prices.fetch(list(dict.fromkeys(tickers)))
    market, forecasts = build_forecasts(digest.items, prices, settings)
    for it in digest.items:
        for st in it.stocks:
            df = prices.get(yahoo_ticker(st.symbol, st.is_index))
            if df is None:
                continue
            st.trend = forecasts.get((st.symbol, st.is_index))
            st.expected_range = expected_range(df, it.severity, skew_direction(st.trend, it.direction))
    print(publish_candles(digest.items, market, forecasts, prices, now))
    if market:
        for h in market.horizons:
            print(f"{market.symbol} {h.horizon}-session call: {h.call} ({h.conviction}, score {h.score:+.2f})")
    if args.write_digest:
        digest.market_trend = market
        text = digest.model_dump_json(indent=1)
        latest.write_text(text + "\n", encoding="utf-8")
        (config.DATA_DIR / "digests" / f"{digest.trading_date}.json").write_text(text + "\n", encoding="utf-8")
        print("latest.json and the day's digest updated (local preview only; don't commit)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
