"""Rule-based technical analysis on a daily OHLC(V) frame.

Pure functions (no network, no config reads unless a parameter is omitted) so every piece can
be unit-tested on synthetic candles. Input frames have columns Open, High, Low, Close and
optionally Volume, indexed by date, oldest first."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

# ---------------------------------------------------------------- indicators


def ema(series: pd.Series, period: int) -> pd.Series:
    """Exponential moving average (span = period, seeded with the first value). Values before
    `period` bars exist are NaN so short histories never show a misleading line."""
    out = series.ewm(span=period, adjust=False).mean()
    out.iloc[: period - 1] = np.nan
    return out


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI. 100 when there were no losses in the window, NaN until `period` changes."""
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    out[(avg_loss == 0) & avg_gain.notna()] = 100.0
    return out


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
         ) -> tuple[pd.Series, pd.Series, pd.Series]:
    line = close.ewm(span=fast, adjust=False).mean() - close.ewm(span=slow, adjust=False).mean()
    sig = line.ewm(span=signal, adjust=False).mean()
    line.iloc[: slow - 1] = np.nan
    sig.iloc[: slow + signal - 2] = np.nan
    return line, sig, line - sig


def bollinger(close: pd.Series, period: int = 20, k: float = 2.0
              ) -> tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    """(mid, upper, lower, width as % of mid)."""
    mid = close.rolling(period).mean()
    sd = close.rolling(period).std(ddof=0)
    upper, lower = mid + k * sd, mid - k * sd
    return mid, upper, lower, (upper - lower) / mid * 100


def true_range(df: pd.DataFrame) -> pd.Series:
    prev = df["Close"].shift(1)
    return pd.concat([df["High"] - df["Low"], (df["High"] - prev).abs(), (df["Low"] - prev).abs()],
                     axis=1).max(axis=1)


def atr_pct_series(df: pd.DataFrame, period: int = 14) -> pd.Series:
    return true_range(df).rolling(period).mean() / df["Close"] * 100


# ---------------------------------------------------------------- levels


def swing_levels(df: pd.DataFrame, lookback: int = 120, pivot: int = 3, tolerance_pct: float = 1.5,
                 max_levels: int = 3) -> dict[str, list[float]]:
    """Support / resistance from recent pivot lows / highs.

    A pivot high is a bar whose High is the highest of the `pivot` bars either side (pivot
    lows likewise). Pivots within `tolerance_pct` of each other are merged into one level
    (their mean); levels touched more often rank first among equally near ones. Returns up to
    `max_levels` supports below the last close (nearest first) and resistances above it."""
    d = df.tail(lookback)
    if len(d) < 2 * pivot + 2:
        return {"support": [], "resistance": []}
    hi, lo = d["High"].to_numpy(), d["Low"].to_numpy()
    points: list[float] = []
    for i in range(pivot, len(d) - pivot):
        win = slice(i - pivot, i + pivot + 1)
        if hi[i] == hi[win].max():
            points.append(float(hi[i]))
        if lo[i] == lo[win].min():
            points.append(float(lo[i]))
    # The extremes of the window also count (a fresh high has no right-hand bars yet).
    points += [float(hi.max()), float(lo.min())]
    clusters: list[list[float]] = []
    for p in sorted(points):
        if clusters and abs(p / np.mean(clusters[-1]) - 1) * 100 <= tolerance_pct:
            clusters[-1].append(p)
        else:
            clusters.append([p])
    levels = [(float(np.mean(c)), len(c)) for c in clusters]
    last = float(d["Close"].iloc[-1])
    band = last * tolerance_pct / 200  # ignore a level sitting right on the price
    sup = sorted([lv for lv in levels if lv[0] < last - band], key=lambda lv: -lv[0])
    res = sorted([lv for lv in levels if lv[0] > last + band], key=lambda lv: lv[0])
    return {"support": [round(v, 2) for v, _ in sup[:max_levels]],
            "resistance": [round(v, 2) for v, _ in res[:max_levels]]}


# ---------------------------------------------------------------- candlestick patterns

BULLISH, BEARISH, NEUTRAL = "bullish", "bearish", "neutral"


def _prior_trend(close: np.ndarray, i: int, n: int = 5) -> int:
    """+1 if the n bars before bar i rose, -1 if they fell, 0 if unknown / flat."""
    if i - n - 1 < 0:
        return 0
    chg = close[i - 1] / close[i - 1 - n] - 1
    return 1 if chg > 0.005 else -1 if chg < -0.005 else 0


def detect_patterns(df: pd.DataFrame, lookback: int = 10) -> list[dict]:
    """Rule-based candlestick patterns in the last `lookback` bars.

    Returns [{date, name, bias}] oldest first. Shapes use fractions of the bar's range, and
    the hammer / shooting-star family needs a prior trend (the same shape means opposite
    things after a rise and after a fall)."""
    d = df.dropna(subset=["Open", "High", "Low", "Close"])
    if len(d) < 3:
        return []
    o, h, l, c = (d[k].to_numpy(dtype=float) for k in ("Open", "High", "Low", "Close"))
    rng = h - l
    body = np.abs(c - o)
    upper = h - np.maximum(o, c)
    lower = np.minimum(o, c) - l
    med_rng = pd.Series(rng).rolling(20, min_periods=5).median().to_numpy()
    avg_body = pd.Series(body).rolling(10, min_periods=3).mean().to_numpy()
    dates = [pd.Timestamp(x).strftime("%Y-%m-%d") for x in d.index]
    out: list[dict] = []

    def add(i: int, name: str, bias: str) -> None:
        out.append({"date": dates[i], "name": name, "bias": bias})

    for i in range(max(1, len(d) - lookback), len(d)):
        r = rng[i]
        if r <= 0:
            continue
        trend = _prior_trend(c, i)
        bull, bear = c[i] > o[i], c[i] < o[i]
        pb, pbull, pbear = body[i - 1], c[i - 1] > o[i - 1], c[i - 1] < o[i - 1]
        small = body[i] <= 0.35 * r
        if small and lower[i] >= 0.55 * r and upper[i] <= 0.15 * r and trend:
            add(i, "Hammer" if trend < 0 else "Hanging man", BULLISH if trend < 0 else BEARISH)
        elif small and upper[i] >= 0.55 * r and lower[i] <= 0.15 * r and trend:
            add(i, "Inverted hammer" if trend < 0 else "Shooting star",
                BULLISH if trend < 0 else BEARISH)
        elif body[i] <= 0.1 * r:
            add(i, "Doji", NEUTRAL)
        if pbear and bull and o[i] <= c[i - 1] and c[i] >= o[i - 1] and body[i] > pb:
            add(i, "Bullish engulfing", BULLISH)
        elif pbull and bear and o[i] >= c[i - 1] and c[i] <= o[i - 1] and body[i] > pb:
            add(i, "Bearish engulfing", BEARISH)
        if h[i] < h[i - 1] and l[i] > l[i - 1]:
            add(i, "Inside bar", NEUTRAL)
        if body[i] >= 0.9 * r and np.isfinite(med_rng[i]) and r >= med_rng[i]:
            add(i, "Bullish marubozu" if bull else "Bearish marubozu", BULLISH if bull else BEARISH)
        if i >= 2 and np.isfinite(avg_body[i - 2]):
            b1, b2 = body[i - 2], body[i - 1]
            long1 = b1 >= avg_body[i - 2] and b1 >= 0.5 * rng[i - 2]
            mid1 = (o[i - 2] + c[i - 2]) / 2
            if long1 and b2 <= 0.5 * b1:
                if c[i - 2] < o[i - 2] and bull and c[i] > mid1:
                    add(i, "Morning star", BULLISH)
                elif c[i - 2] > o[i - 2] and bear and c[i] < mid1:
                    add(i, "Evening star", BEARISH)
        if o[i] > h[i - 1] and bull:
            add(i, "Gap-up with follow-through", BULLISH)
        elif o[i] < l[i - 1] and bear:
            add(i, "Gap-down with follow-through", BEARISH)
    return out


# ---------------------------------------------------------------- plain-English analysis


def _fmt_inr(x: float) -> str:
    return f"₹{x:,.0f}" if x >= 1000 else f"₹{x:,.2f}"


def last_gap(df: pd.DataFrame, lookback: int = 20, min_pct: float = 0.5) -> dict | None:
    """Most recent opening gap of at least `min_pct` and whether a later bar filled it."""
    d = df.tail(lookback + 1)
    o, h, l, c = (d[k].to_numpy(dtype=float) for k in ("Open", "High", "Low", "Close"))
    for i in range(len(d) - 1, 0, -1):
        if o[i] > h[i - 1] * (1 + min_pct / 100):
            filled = bool((l[i:] <= h[i - 1]).any())
            return {"date": d.index[i].strftime("%Y-%m-%d"), "kind": "up",
                    "pct": round((o[i] / c[i - 1] - 1) * 100, 2), "filled": filled}
        if o[i] < l[i - 1] * (1 - min_pct / 100):
            filled = bool((h[i:] >= l[i - 1]).any())
            return {"date": d.index[i].strftime("%Y-%m-%d"), "kind": "down",
                    "pct": round((o[i] / c[i - 1] - 1) * 100, 2), "filled": filled}
    return None


def analyse(df: pd.DataFrame, ema_periods: tuple[int, ...] = (20, 50, 200), rsi_period: int = 14,
            levels: dict | None = None, patterns: list[dict] | None = None) -> list[dict]:
    """Descriptive cards [{key, title, text, tone}] where tone is up / down / warn / neutral."""
    d = df.dropna(subset=["Open", "High", "Low", "Close"])
    cards: list[dict] = []
    if len(d) < 2:
        return cards
    close = d["Close"]
    last = float(close.iloc[-1])

    emas = {p: ema(close, p).iloc[-1] for p in ema_periods}
    have = {p: float(v) for p, v in emas.items() if pd.notna(v)}
    if have:
        above = [p for p in have if last > have[p]]
        vals = [have[p] for p in sorted(have)]
        stacked_up = len(vals) > 1 and all(a > b for a, b in zip(vals, vals[1:]))
        stacked_dn = len(vals) > 1 and all(a < b for a, b in zip(vals, vals[1:]))
        names = "/".join(str(p) for p in sorted(have))
        order = " > ".join(str(p) for p in sorted(have))
        if len(above) == len(have):
            text, tone = f"Uptrend: above EMA {names}", "up"
        elif not above:
            text, tone = f"Downtrend: below EMA {names}", "down"
        else:
            text = "Mixed: above EMA " + "/".join(str(p) for p in sorted(above))
            text += ", below " + "/".join(str(p) for p in sorted(set(have) - set(above)))
            tone = "neutral"
        if stacked_up:
            text += f"; EMAs stacked up ({order})"
        elif stacked_dn:
            text += "; EMAs stacked down"
        cards.append({"key": "trend", "title": "Trend", "text": text, "tone": tone})

    r = rsi(close, rsi_period)
    if pd.notna(r.iloc[-1]):
        now = float(r.iloc[-1])
        prev = r.iloc[-4] if len(r) >= 4 else np.nan
        direction = "" if pd.isna(prev) else (" and rising" if now > prev + 1 else
                                              " and falling" if now < prev - 1 else " and flat")
        zone = "overbought" if now > 70 else "oversold" if now < 30 else ""
        tone = "warn" if zone else ("up" if now >= 55 else "down" if now <= 45 else "neutral")
        text = f"RSI {now:.0f}{direction}" + (f" ({zone})" if zone else "")
        cards.append({"key": "momentum", "title": "Momentum", "text": text, "tone": tone})

    a = atr_pct_series(d)
    if pd.notna(a.iloc[-1]):
        now = float(a.iloc[-1])
        med = float(a.tail(126).median())
        ratio = now / med if med else 1.0
        _, _, _, width = bollinger(close)
        squeeze = ""
        if width.notna().sum() > 60:
            pct = (width.tail(126) < width.iloc[-1]).mean()
            squeeze = "; Bollinger squeeze" if pct < 0.15 else "; bands expanding" if pct > 0.85 else ""
        label = "elevated" if ratio > 1.25 else "quiet" if ratio < 0.8 else "normal"
        cards.append({"key": "volatility", "title": "Volatility",
                      "text": f"ATR {now:.1f}%, {ratio:.1f}× normal: {label}{squeeze}",
                      "tone": "warn" if ratio > 1.25 else "neutral"})

    if "Volume" in d and d["Volume"].tail(21).gt(0).sum() >= 10:
        vol = d["Volume"]
        avg = float(vol.iloc[-21:-1].mean())
        if avg > 0 and vol.iloc[-1] > 0:  # Yahoo often reports 0 for an index's latest bar
            x = float(vol.iloc[-1]) / avg
            day = "up" if close.iloc[-1] >= close.iloc[-2] else "down"
            cards.append({"key": "volume", "title": "Volume",
                          "text": f"Volume {x:.1f}× 20-day average on "
                                  + ("an up day" if day == "up" else "a down day"),
                          "tone": ("up" if day == "up" else "down") if x >= 1.5 else "neutral"})

    yr = d.tail(252)
    hi52, lo52 = float(yr["High"].max()), float(yr["Low"].min())
    from_hi = (1 - last / hi52) * 100
    from_lo = (last / lo52 - 1) * 100
    if from_hi < 0.5:
        text = "At a 52-week high"
    elif from_lo < 0.5:
        text = "At a 52-week low"
    elif from_hi <= from_lo:
        text = f"{from_hi:.1f}% below 52-week high ({_fmt_inr(hi52)})"
    else:
        text = f"{from_lo:.1f}% above 52-week low ({_fmt_inr(lo52)})"
    cards.append({"key": "position", "title": "52-week position", "text": text,
                  "tone": "up" if from_hi < 3 else "down" if from_lo < 3 else "neutral"})

    g = last_gap(d)
    if g:
        when = pd.Timestamp(g["date"]).strftime("%d %b")
        cards.append({"key": "gap", "title": "Gaps",
                      "text": f"Gap-{g['kind']} of {abs(g['pct']):.1f}% on {when}, "
                              + ("filled" if g["filled"] else "unfilled"),
                      "tone": "neutral" if g["filled"] else ("up" if g["kind"] == "up" else "down")})

    if levels and (levels["support"] or levels["resistance"]):
        parts = []
        if levels["support"]:
            parts.append("Support " + " / ".join(_fmt_inr(v) for v in levels["support"]))
        if levels["resistance"]:
            parts.append("Resistance " + " / ".join(_fmt_inr(v) for v in levels["resistance"]))
        cards.append({"key": "levels", "title": "Key levels", "text": " · ".join(parts),
                      "tone": "neutral"})

    if patterns:
        recent = patterns[-3:][::-1]
        txt = "; ".join(f"{p['name']} ({pd.Timestamp(p['date']).strftime('%d %b')})" for p in recent)
        biases = {p["bias"] for p in recent} - {NEUTRAL}
        tone = "up" if biases == {BULLISH} else "down" if biases == {BEARISH} else "neutral"
        cards.append({"key": "patterns", "title": "Patterns", "text": txt, "tone": tone})
    return cards


def clip1(x: float) -> float:
    if x is None or not math.isfinite(x):
        return 0.0
    return max(-1.0, min(1.0, float(x)))
