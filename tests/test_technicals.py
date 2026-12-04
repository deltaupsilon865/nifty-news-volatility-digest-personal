"""Technical indicators, candlestick patterns, levels, trend forecast, trend evaluation and
candle-file publishing. No network."""
import json
import math
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest
from helpers import BASE_TIME

from common.models import Digest, DigestItem, HorizonForecast, StockImpact, TrendForecast
from pipeline.candles import file_stem, publish
from pipeline.trend_eval import call_hit, evaluate_trends, nth_session, pending
from volatility import technicals as ta
from volatility.trend import NewsSignal, forecast, news_score, technical_score


def bars(rows, start="2026-10-01"):
    """rows = [(open, high, low, close), ...] on consecutive business days."""
    idx = pd.bdate_range(start, periods=len(rows))
    return pd.DataFrame(rows, columns=["Open", "High", "Low", "Close"], index=idx, dtype=float)


def trending(n=260, step=0.5, start=100.0, noise=0.0, seed=1):
    rng = np.random.default_rng(seed)
    c = start + step * np.arange(n) + rng.normal(0, noise, n)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"Open": o, "High": np.maximum(o, c) + 1, "Low": np.minimum(o, c) - 1,
                         "Close": c, "Volume": np.full(n, 1000.0)},
                        index=pd.bdate_range("2025-10-01", periods=n))


# ---------------------------------------------------------------- indicators

def test_ema_hand_computed():
    s = pd.Series([1.0, 2, 3, 4, 5])
    out = ta.ema(s, 3)  # alpha = 0.5, seeded with the first value
    assert math.isnan(out[0]) and math.isnan(out[1])
    assert out[2] == pytest.approx(2.25) and out[3] == pytest.approx(3.125)
    assert out[4] == pytest.approx(4.0625)


def test_rsi_extremes_and_balance():
    up = pd.Series(np.arange(1.0, 31.0))
    assert ta.rsi(up, 14).iloc[-1] == pytest.approx(100.0)
    down = pd.Series(np.arange(30.0, 0.0, -1))
    assert ta.rsi(down, 14).iloc[-1] == pytest.approx(0.0)
    zig = pd.Series([10.0, 11] * 20)
    assert 40 < ta.rsi(zig, 14).iloc[-1] < 60
    assert ta.rsi(up, 14).iloc[:14].isna().all()


def test_rsi_wilder_value():
    # gains 1,1,1 then loss 1 with period 3: avg_gain = (1*2/3 + 0)... computed explicitly
    s = pd.Series([1.0, 2, 3, 4, 3])
    g, l = 1.0, 0.0           # first average over 3 changes (Wilder seeds with ewm here)
    g = g * 2 / 3 + 0 / 3     # next change is -1
    l = l * 2 / 3 + 1 / 3
    assert ta.rsi(s, 3).iloc[-1] == pytest.approx(100 - 100 / (1 + g / l))


def test_bollinger_width_zero_on_flat():
    mid, up, lo, width = ta.bollinger(pd.Series([5.0] * 30))
    assert up.iloc[-1] == lo.iloc[-1] == 5.0 and width.iloc[-1] == 0


# ---------------------------------------------------------------- patterns

def _names(df):
    return {p["name"] for p in ta.detect_patterns(df)}


def falling(n=7, start=110.0):
    return [(start - i, start - i + 0.5, start - i - 1.5, start - i - 1) for i in range(n)]


def rising(n=7, start=90.0):
    return [(start + i, start + i + 1.5, start + i - 0.5, start + i + 1) for i in range(n)]


def test_bullish_engulfing_detected_and_near_miss_not():
    base = falling()
    last_c = base[-1][3]
    prev = (last_c + 2, last_c + 2.5, last_c - 0.5, last_c)          # bearish, body 2
    good = (last_c - 0.2, last_c + 3, last_c - 0.5, last_c + 2.5)      # opens below, closes above
    assert "Bullish engulfing" in _names(bars(base + [prev, good]))
    miss = (last_c + 0.3, last_c + 2.2, last_c, last_c + 1.8)          # opens inside prev body
    assert "Bullish engulfing" not in _names(bars(base + [prev, miss]))


def test_bearish_engulfing():
    base = rising()
    c = base[-1][3]
    prev = (c, c + 2.5, c - 0.5, c + 2)
    eng = (c + 2.2, c + 2.5, c - 1, c - 0.5)
    pats = ta.detect_patterns(bars(base + [prev, eng]))
    assert {"name": "Bearish engulfing", "bias": "bearish"}.items() <= next(
        p for p in pats if p["name"] == "Bearish engulfing").items()


def test_hammer_needs_downtrend_hanging_man_in_uptrend():
    h = lambda c: (c, c + 0.1, c - 3, c + 0.4)  # noqa: E731 - long lower shadow, tiny upper
    down = falling()
    assert "Hammer" in _names(bars(down + [h(down[-1][3] - 1)]))
    up = rising()
    assert "Hanging man" in _names(bars(up + [h(up[-1][3] + 1)]))


def test_shooting_star_and_doji():
    up = rising()
    c = up[-1][3] + 1
    assert "Shooting star" in _names(bars(up + [(c, c + 3, c - 0.1, c - 0.4)]))
    flat = [(100, 101, 99, 100.5)] * 7
    assert "Doji" in _names(bars(flat + [(100, 101, 99, 100.05)]))


def test_inside_bar_marubozu_gap():
    base = [(100, 102, 98, 101)] * 20
    assert "Inside bar" in _names(bars(base[:-1] + [(100, 104, 96, 101), (100, 103, 97, 101.5)]))
    assert "Bullish marubozu" in _names(bars(base + [(100, 105, 99.9, 104.9)]))
    assert "Gap-up with follow-through" in _names(bars(base + [(103, 106, 102.5, 105)]))
    assert "Gap-down with follow-through" in _names(bars(base + [(96, 97, 93, 94)]))


def test_morning_and_evening_star():
    base = [(100, 101, 99, 100.2), (100.2, 101, 99, 100)] * 6
    ms = base + [(104, 104.2, 97.8, 98), (97.5, 98, 96.8, 97.3), (97.5, 103, 97.4, 102.5)]
    assert "Morning star" in _names(bars(ms))
    es = base + [(96, 102.2, 95.8, 102), (102.5, 103.2, 102, 102.7), (102.5, 102.6, 97, 97.5)]
    assert "Evening star" in _names(bars(es))


# ---------------------------------------------------------------- levels

def test_swing_levels_on_zigzag():
    rows = []
    for k in range(8):  # zig-zag between ~90 and ~110
        for v in list(np.linspace(90, 110, 6)) + list(np.linspace(110, 90, 6))[1:-1]:
            rows.append((v, v + 0.3, v - 0.3, v))
    rows += [(100, 100.3, 99.7, 100)]
    lv = ta.swing_levels(bars(rows), lookback=200, pivot=3)
    assert lv["support"] and lv["resistance"]
    assert lv["support"][0] == pytest.approx(89.7, abs=0.5)
    assert lv["resistance"][0] == pytest.approx(110.3, abs=0.5)
    assert len(lv["support"]) <= 3 and len(lv["resistance"]) <= 3


def test_analyse_cards_on_uptrend():
    cards = {c["key"]: c for c in ta.analyse(trending())}
    assert cards["trend"]["tone"] == "up" and "Uptrend" in cards["trend"]["text"]
    assert "momentum" in cards and "volatility" in cards and "position" in cards


# ---------------------------------------------------------------- forecast

CFG = {
    "horizons": [
        {"sessions": 1, "news_weight": 0.5, "neutral_band": 0.0,
         "technical_weights": {"reversal": 0.6, "stretch": 0.4}},
        {"sessions": 5, "news_weight": 0.3, "neutral_band": 0.1,
         "technical_weights": {"ema_position": 0.35, "momentum": 0.35, "short_term": 0.3}},
    ],
    "conviction": {"medium": 0.25, "high": 0.45},
    "news": {"gain": 1.5, "confidence": {"low": 0.6, "medium": 0.8, "high": 1.0},
             "relation": {"direct": 1.0, "indirect": 0.5}},
}


def test_news_score():
    assert news_score([], CFG["news"]) is None
    assert news_score([NewsSignal("mixed", 9, "high")], CFG["news"]) is None
    strong = news_score([NewsSignal("bullish", 8, "high")], CFG["news"])
    assert strong == pytest.approx(math.tanh(1.2), abs=1e-3)
    assert news_score([NewsSignal("bearish", 8, "high")], CFG["news"]) == -strong
    assert news_score([NewsSignal("bullish", 8, "high", "indirect")], CFG["news"]) < strong
    both = news_score([NewsSignal("bullish", 6, "high"), NewsSignal("bearish", 6, "high")], CFG["news"])
    assert both == 0


def test_technical_score_ignores_missing_history_but_counts_quiet_stretch():
    assert technical_score({"ema_position": 1.0}, {"ema_position": 0.5, "momentum": 0.5}) == 1.0
    assert technical_score({"reversal": 1.0}, {"reversal": 0.6, "stretch": 0.4}) == pytest.approx(0.6)


def test_forecast_uptrend_week_is_up_and_has_next_level():
    df = trending(noise=0.3)
    fc = forecast("TEST", df, [], 1, CFG)
    h5 = fc.for_horizon(5)
    assert h5.call == "up" and h5.score > 0.45 and h5.conviction == "high"
    assert h5.range_low < fc.prev_close < h5.range_high
    assert fc.prev_close == round(float(df["Close"].iloc[-1]), 2)


def test_forecast_news_moves_next_session_call():
    df = trending(n=80, step=0.0, noise=0.2)
    bull = forecast("T", df, [NewsSignal("bullish", 9, "high")], 9, CFG).for_horizon(1)
    bear = forecast("T", df, [NewsSignal("bearish", 9, "high")], 9, CFG).for_horizon(1)
    assert bull.call == "up" and bear.call == "down"
    assert bull.score > bear.score


def test_forecast_after_big_up_day_leans_down_next_session():
    df = trending(n=80, step=0.0, noise=0.1)
    c = df["Close"].iloc[-1]
    df.iloc[-1] = [c, c * 1.06, c * 0.999, c * 1.055, 1000]  # +5.5% day
    fc = forecast("T", df, [], 1, CFG)
    assert fc.technical["reversal"] < 0 and fc.for_horizon(1).call == "down"
    assert any("pullback" in d for d in fc.drivers)


def test_forecast_needs_history():
    assert forecast("T", trending(n=10), [], 1, CFG) is None


# ---------------------------------------------------------------- trend evaluation

def test_call_hit_rules():
    assert call_hit("up", 0.1, 1.0, 1, 0.3) and not call_hit("up", -0.1, 1.0, 1, 0.3)
    assert call_hit("down", -0.01, 1.0, 1, 0.3) and not call_hit("down", 0.0, 1.0, 1, 0.3)
    assert call_hit("sideways", 0.29, 1.0, 1, 0.3) and not call_hit("sideways", 0.31, 1.0, 1, 0.3)
    assert call_hit("sideways", 0.6, 1.0, 5, 0.3)  # band widens with sqrt(horizon)


def _trend(symbol, h1="up", h5="down"):
    return TrendForecast(symbol=symbol, as_of="2026-11-13", prev_close=100, atr_pct=1.5,
                         news_score=0.4, horizons=[
                             HorizonForecast(horizon=1, call=h1, score=0.3, conviction="medium"),
                             HorizonForecast(horizon=5, call=h5, score=-0.2, conviction="low")])


def _digest_with_trends():
    tr = _trend("TATASTEEL")
    st = StockImpact(symbol="TATASTEEL", name="Tata Steel", trend=tr)
    mk = lambda r: DigestItem(rank=r, rank_score=7.0, id=f"i{r}", title="t", snippet="s",  # noqa: E731
                              url="https://x.y", source="ET", published_at=BASE_TIME,
                              coverage_count=1, covered_by=[], severity=7, direction="bullish",
                              scope="single_stock", event_type="earnings",
                              surprise_factor="high", confidence="high", why_it_matters="w",
                              affected_sectors=[], stocks=[st])
    return Digest(trading_date="2026-11-16", generated_at=BASE_TIME, window_start=BASE_TIME,
                  window_end=BASE_TIME, market_trend=_trend("NIFTY 50", "down", "up"),
                  items=[mk(1), mk(2)])


def test_evaluate_trends_counts_each_symbol_once_and_uses_closes():
    idx = pd.bdate_range("2026-11-12", periods=8)  # 12,13,16,17,18,19,20,23 Nov
    closes = [99, 100, 101, 102, 99, 98, 97, 96]
    df = pd.DataFrame({"Open": closes, "High": closes, "Low": closes, "Close": closes},
                      index=idx, dtype=float)
    d = _digest_with_trends()
    rows = evaluate_trends(d, 1, lambda s, i: df)
    assert {r["symbol"] for r in rows} == {"TATASTEEL", "NIFTY 50"} and len(rows) == 2
    ts = next(r for r in rows if r["symbol"] == "TATASTEEL")
    assert ts["ref_date"] == "2026-11-13" and ts["outcome_date"] == "2026-11-16"
    assert ts["change_pct"] == 1.0 and ts["hit"] is True and ts["prev_session_change_pct"] == pytest.approx(1.0101, abs=1e-3)
    nf = next(r for r in rows if r["symbol"] == "NIFTY 50")
    assert nf["is_market"] is True and nf["hit"] is False
    rows5 = evaluate_trends(d, 5, lambda s, i: df)
    ts5 = next(r for r in rows5 if r["symbol"] == "TATASTEEL")
    assert ts5["outcome_date"] == "2026-11-20" and ts5["change_pct"] == -3.0 and ts5["hit"] is True
    assert evaluate_trends(d, 5, lambda s, i: df.iloc[:5]) == []  # outcome not in data yet
    late = _digest_with_trends()
    late.market_trend.as_of = "2026-11-16"  # built after the session it predicts
    assert {r["symbol"] for r in evaluate_trends(late, 1, lambda s, i: df)} == {"TATASTEEL"}


def test_pending_waits_for_the_horizon_session_to_close():
    hols = {}
    assert nth_session(date(2026, 11, 16), 5, hols) == date(2026, 11, 20)
    assert nth_session(date(2026, 11, 15), 1, hols) == date(2026, 11, 16)  # Sunday -> Monday
    out = pending(["2026-11-16"], [1, 5], date(2026, 11, 20), set(), hols)
    assert out == [("2026-11-16", 1)]
    out = pending(["2026-11-16"], [1, 5], date(2026, 11, 23), {("2026-11-16", 1)}, hols)
    assert out == [("2026-11-16", 5)]


# ---------------------------------------------------------------- candle files

def test_publish_writes_compact_files_and_removes_stale(tmp_path):
    df = trending(n=120, noise=0.3)
    cdir = tmp_path / "candles"
    cdir.mkdir()
    (cdir / "OLDSYM.json").write_text("{}", encoding="utf-8")
    fc = forecast("M&M", df, [], 1, CFG)
    stats = publish([
        {"symbol": "M&M", "name": "Mahindra", "is_index": False, "daily": df, "intraday": None,
         "trend": fc, "expected": None},
        {"symbol": "NIFTY 50", "name": "NIFTY 50", "is_index": True, "daily": None},
    ], datetime(2026, 11, 16, 8, 0), data_dir=tmp_path)
    assert stats == {"candle_files": 1, "candle_symbols": 2, "candle_removed": 1}
    assert not (cdir / "OLDSYM.json").exists()
    assert file_stem("M&M") == "M_M" and file_stem("NIFTY 50") == "NIFTY_50"
    idx = json.loads((cdir / "index.json").read_text(encoding="utf-8"))
    rows = {r["symbol"]: r for r in idx["symbols"]}
    assert rows["NIFTY 50"]["has_data"] is False and rows["M&M"]["file"] == "M_M.json"
    assert rows["M&M"]["calls"] == {"1": fc.horizons[0].call, "5": fc.horizons[1].call}
    data = json.loads((cdir / "M_M.json").read_text(encoding="utf-8"))
    assert len(data["daily"]["t"]) == 120 == len(data["daily"]["c"]) == len(data["rsi"])
    assert set(data["ema"]) == {"20", "50", "200"} and data["ema"]["200"][-1] is None
    assert data["forecast"]["horizons"][1]["horizon"] == 5
    assert data["analysis"] and data["daily"]["v"][0] == 1000
