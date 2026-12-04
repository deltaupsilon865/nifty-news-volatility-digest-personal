"""Trend forecast: will the price close higher, lower, or about flat after N sessions?

The call (up / down / sideways) is the product and the only thing the accuracy tracker
judges. It blends two transparent, rule-based signals:

  technical  candle-based components, each in [-1, 1] (EMA position and stack, RSI/MACD
             momentum, 5-session drift, last-session reversal, candlestick patterns,
             overstretch)
  news       the digest's LLM direction for every item mapped to the symbol, weighted by
             severity, confidence and direct/indirect relation

Weights differ by horizon and come from a walk-forward backtest (scripts/backtest_trend.py)
checked on two separate halves of the data: over one session Indian large caps and indices
tend to partly reverse the previous day's move, while over a week trend and momentum persist. All weights and thresholds live in config/settings.yaml -> trend.
The range and next support/resistance level are context for "how far", never scored."""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from common import config
from common.models import HorizonForecast, TrendForecast
from volatility import technicals as ta

DIR_SIGN = {"bullish": 1.0, "bearish": -1.0}

COMPONENT_LABELS = {
    "ema_position": ("trading above its EMAs", "trading below its EMAs"),
    "ema_stack": ("EMAs stacked upward", "EMAs stacked downward"),
    "momentum": ("momentum rising (RSI/MACD)", "momentum falling (RSI/MACD)"),
    "short_term": ("up over the last 5 sessions", "down over the last 5 sessions"),
    "patterns": ("bullish candle pattern", "bearish candle pattern"),
    "stretch": ("oversold, bounce likely", "overbought, pullback likely"),
    "reversal": ("fell last session, rebound likely", "rose last session, pullback likely"),
}


def tcfg() -> dict:
    return config.settings()["trend"]


@dataclass
class NewsSignal:
    direction: str  # bullish / bearish / mixed / uncertain
    severity: int
    confidence: str  # low / medium / high
    relation: str = "direct"


def news_score(signals: list[NewsSignal], cfg: dict | None = None) -> float | None:
    """tanh-squashed weighted sum of directional news; None if nothing directional.
    One severity-8, high-confidence, direct bullish item gives about +0.83."""
    cfg = cfg or tcfg()["news"]
    total, any_dir = 0.0, False
    for s in signals:
        sign = DIR_SIGN.get(s.direction)
        if sign is None:
            continue
        any_dir = True
        w = s.severity / 10 * float(cfg["confidence"].get(s.confidence, 0.8))
        w *= float(cfg["relation"].get(s.relation, 1.0))
        total += sign * w
    if not any_dir:
        return None
    return round(math.tanh(float(cfg.get("gain", 1.5)) * total), 3)


def technical_components(df: pd.DataFrame, pattern_lookback: int = 3) -> dict[str, float]:
    """Each component in [-1, 1]; positive = bullish. Components that need more history than
    the frame has are left out (not zero) so they do not dilute the others."""
    d = df.dropna(subset=["Open", "High", "Low", "Close"])
    out: dict[str, float] = {}
    if len(d) < 15:
        return out
    close = d["Close"]
    last = float(close.iloc[-1])

    emas = {p: ta.ema(close, p).iloc[-1] for p in (20, 50, 200)}
    have = {p: float(v) for p, v in emas.items() if pd.notna(v)}
    if have:
        out["ema_position"] = float(np.mean([1.0 if last > v else -1.0 for v in have.values()]))
    if len(have) >= 2:
        vals = [have[p] for p in sorted(have)]
        pairs = [1.0 if a > b else -1.0 for a, b in zip(vals, vals[1:])]
        out["ema_stack"] = float(np.mean(pairs))

    r = ta.rsi(close, 14)
    _, _, hist = ta.macd(close)
    parts = []
    if pd.notna(r.iloc[-1]):
        parts.append(ta.clip1((float(r.iloc[-1]) - 50) / 20))
        if len(r) > 3 and pd.notna(r.iloc[-4]):
            parts.append(ta.clip1((float(r.iloc[-1]) - float(r.iloc[-4])) / 10))
    if pd.notna(hist.iloc[-1]) and len(hist) > 3 and pd.notna(hist.iloc[-4]):
        scale = float(close.tail(20).std()) or 1.0
        parts.append(ta.clip1(float(hist.iloc[-1]) / (0.25 * scale)))
        parts.append(1.0 if hist.iloc[-1] > hist.iloc[-4] else -1.0)
    if parts:
        out["momentum"] = round(float(np.mean(parts)), 3)

    atr = ta.atr_pct_series(d, 20).iloc[-1]
    if pd.notna(atr) and atr > 0 and len(close) > 5:
        ret5 = (last / float(close.iloc[-6]) - 1) * 100
        out["short_term"] = round(math.tanh(ret5 / (float(atr) * math.sqrt(5))), 3)
        ret1 = (last / float(close.iloc[-2]) - 1) * 100
        out["reversal"] = round(-math.tanh(ret1 / float(atr)), 3)

    pats = ta.detect_patterns(d, lookback=pattern_lookback)
    if pats:
        last_dates = [x.strftime("%Y-%m-%d") for x in d.index[-pattern_lookback:]][::-1]
        weight = {dt: w for dt, w in zip(last_dates, (1.0, 0.6, 0.3))}
        s = sum(weight.get(p["date"], 0) * (1 if p["bias"] == ta.BULLISH else
                                            -1 if p["bias"] == ta.BEARISH else 0) for p in pats)
        if s:
            out["patterns"] = round(ta.clip1(s), 3)

    if pd.notna(r.iloc[-1]):
        rv = float(r.iloc[-1])
        stretch = -(rv - 70) / 15 if rv > 70 else (30 - rv) / 15 if rv < 30 else 0.0
        _, upper, lower, _ = ta.bollinger(close)
        if pd.notna(upper.iloc[-1]):
            if last > upper.iloc[-1]:
                stretch -= 0.5
            elif last < lower.iloc[-1]:
                stretch += 0.5
        if stretch:
            out["stretch"] = round(ta.clip1(stretch), 3)
    return {k: round(v, 3) for k, v in out.items()}


def technical_score(components: dict[str, float], weights: dict[str, float]) -> float:
    """Weighted mean over the components present. A missing component (not enough history,
    no pattern) drops out of both numerator and denominator, except patterns and stretch,
    which mean "nothing to say" when absent and count as 0."""
    num = den = 0.0
    for k, w in weights.items():
        if k in components:
            num += w * components[k]
            den += w
        elif k in ("patterns", "stretch"):
            den += w
    return num / den if den else 0.0


def conviction(score: float, cfg: dict) -> str:
    a = abs(score)
    if a >= float(cfg["conviction"]["high"]):
        return "high"
    return "medium" if a >= float(cfg["conviction"]["medium"]) else "low"


def _drivers(components: dict[str, float], news: float | None, weights: dict[str, float],
             direction: float) -> list[str]:
    """Reasons that pushed the score the way it went, strongest first (max 3)."""
    scored = [(abs(weights[k] * v), k, v) for k, v in components.items()
              if v and weights.get(k)]
    out = []
    if news is not None and abs(news) >= 0.15:
        scored.append((abs(news) * 0.6, "news", news))
    for _, k, v in sorted(scored, reverse=True):
        if direction and v * direction < 0:
            continue  # only reasons that agree with the call
        if k == "news":
            out.append("bullish news flow" if v > 0 else "bearish news flow")
        else:
            out.append(COMPONENT_LABELS[k][0 if v > 0 else 1])
        if len(out) == 3:
            break
    return out


def forecast(symbol: str, df: pd.DataFrame, news: list[NewsSignal] | None = None,
             severity: int = 1, cfg: dict | None = None) -> TrendForecast | None:
    """Trend forecast for every configured horizon, or None if there is too little history."""
    cfg = cfg or tcfg()
    d = df.dropna(subset=["Open", "High", "Low", "Close"])
    comps = technical_components(d)
    if not comps:
        return None
    nscore = news_score(news or [], cfg["news"])
    prev_close = float(d["Close"].iloc[-1])
    atr = ta.atr_pct_series(d, 20).iloc[-1]
    atr = float(atr) if pd.notna(atr) else None
    levels = ta.swing_levels(d, max_levels=3)
    from volatility.ranges import range_from_baseline

    horizons: list[HorizonForecast] = []
    first_weights: dict[str, float] = {}
    first_dir = 0.0
    for hcfg in cfg["horizons"]:
        h = int(hcfg["sessions"])
        weights = {k: float(v) for k, v in hcfg["technical_weights"].items()}
        tech = technical_score(comps, weights)
        wn = float(hcfg["news_weight"])
        score = tech if nscore is None else (1 - wn) * tech + wn * nscore
        score = round(ta.clip1(score), 3)
        band = float(hcfg["neutral_band"])
        call = "up" if score > band else "down" if score < -band else "sideways"
        lo = hi = None
        if atr:
            skew = {"up": "bullish", "down": "bearish"}.get(call, "mixed")
            lo, hi, _, _ = range_from_baseline(prev_close, atr * math.sqrt(h), severity if h == 1 else 1,
                                               skew)
            lo, hi = round(lo, 2), round(hi, 2)
        lvl = kind = None
        if call == "up" and levels["resistance"]:
            lvl, kind = levels["resistance"][0], "resistance"
        elif call == "down" and levels["support"]:
            lvl, kind = levels["support"][0], "support"
        horizons.append(HorizonForecast(horizon=h, call=call, score=score,
                                        conviction=conviction(score, cfg) if call != "sideways"
                                        else "low",
                                        range_low=lo, range_high=hi, next_level=lvl,
                                        next_level_kind=kind))
        if not first_weights:
            first_weights, first_dir = weights, (1.0 if call == "up" else -1.0 if call == "down" else 0.0)
    return TrendForecast(symbol=symbol, as_of=pd.Timestamp(d.index[-1]).strftime("%Y-%m-%d"),
                         prev_close=round(prev_close, 2),
                         atr_pct=round(atr, 2) if atr else None, technical=comps,
                         news_score=nscore,
                         drivers=_drivers(comps, nscore, first_weights, first_dir),
                         horizons=horizons)


def skew_direction(fc: TrendForecast | None, fallback: str) -> str:
    """Direction label for the expected-range skew: follows the next-session call."""
    h1 = fc.horizons[0] if fc and fc.horizons else None
    if h1 is None:
        return fallback
    return {"up": "bullish", "down": "bearish"}.get(h1.call, "mixed")
