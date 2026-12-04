# 📈 Nifty News Volatility Digest

[![Daily digest](https://github.com/deltaupsilon865/nifty-news-volatility-digest-personal/actions/workflows/daily_digest.yml/badge.svg)](https://github.com/deltaupsilon865/nifty-news-volatility-digest-personal/actions/workflows/daily_digest.yml)
[![Tests](https://github.com/deltaupsilon865/nifty-news-volatility-digest-personal/actions/workflows/tests.yml/badge.svg)](https://github.com/deltaupsilon865/nifty-news-volatility-digest-personal/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Goal: predict where the market and each stock moves next (up or down), and be judged only on
whether that direction was right.**

Whenever you click **Run workflow** on GitHub, an agentic pipeline reads Indian market news published since
the last 15:30 close, scores each story, maps it to NSE stocks and indices, and combines that news with
candle analysis into a **trend call** (▲ Up / ▼ Down, with a conviction level) for **NIFTY 50** and every
mapped symbol. Calls are made for the **next session** and the **next week (5 sessions)**. A likely range and
the next support / resistance level are shown for context, but they are never scored. Everything is published
to a free static dashboard on Vercel with three tabs: **Today's digest**, **Charts** and **Accuracy**.

**Catch-up mode:** if one or more trading sessions went by without a run, the next run covers all news since
the previous digest (up to 31 days back) and publishes up to **100 items in one list ranked by severity**.
Older news the market has already traded through is scored lower. Runs are manual only, so nothing is spent
unless you start one (about $0.05 of Anthropic API usage per run).

**Live app:** _LIVE_LINK_

![Screenshot](docs/screenshot.png)

> **Not investment advice.** Trend calls come from an AI model reading headlines plus fixed technical
> rules. In backtests they are right only a little more often than a coin flip (see below).

## How it works

```
 RSS (ET, Livemint, BS, BusinessLine, RBI)  ─┐
 Google News RSS queries                    ─┤
 SEBI press releases / circulars (scraped)  ─┤ 1. collect (parallel, each source isolated)
 BSE + NSE corporate announcements          ─┤
 GNews API (optional)                       ─┘
          │
          ▼  2. time window (prev close 15:30 IST → now) · routine-filing prefilter
          │     · URL + fuzzy-title dedupe (coverage_count = number of outlets)
          ▼  3. LLM judge (Claude Haiku, batches of 15, strict JSON schema, Pydantic, retries,
          │     cached rubric, hard $ cap) → severity, direction, scope, event type, companies…
          ▼  4. map companies → NSE symbols (exchange ISIN → alias → exact → prefix → fuzzy;
          │     never trusts LLM tickers) · AMFI cap bucket · penny flag · sector indices
          ▼  5. yfinance ~1-year daily OHLCV (+ 15-min bars for charts)
          ▼  6. rank (one function, weights in config) → top 50, ties by recency
          ▼  6b. TREND CALL per symbol + NIFTY 50: candles + news → up/down, next session & week;
          │     range = 20-day ATR% × severity, skewed toward the call
          ▼  7. data/digests/*.json + latest.json + candles/*.json
          │     + trend_evaluation.csv (direction hits) + evaluation.csv (ranges, context)
          │
 GitHub Actions commits JSON ──► Vercel rebuilds the static site (the site never calls the LLM)
```

| Folder | What lives there |
|---|---|
| `collectors/` | One class per source; failures are logged and never stop the run |
| `processing/` | Time window, prefilter, dedupe |
| `scoring/` | LLM judge, JSON schema, cost tracker, market-mood summary |
| `prompts/` | Scoring rubric with calibration examples (`scoring.md`) |
| `mapping/` | NSE symbol master, AMFI market caps, aliases, stock/index impacts |
| `volatility/` | ATR expected-range maths and batched, cached price downloads |
| `ranking/` | The ranking formula |
| `pipeline/` | Digest writer and accuracy evaluation |
| `config/` | Every tunable: weights, thresholds, sources, holidays, events calendar |
| `web/` | Static dashboard (HTML/CSS/JS, no framework) and accuracy page |
| `scripts/build-web.mjs`, `vercel.json` | Vercel build: copies `data/` into the site |

### Expected range
`baseline = ATR(20) / previous close`. The multiplier depends on severity: 1–3 → 1.0×, 4–6 → 1.3×,
7–8 → 1.7×, 9–10 → 2.2×. The range is placed 65/35 above/below the previous close for bullish
news, 35/65 for bearish, and 50/50 otherwise. You can change all of this in `config/settings.yaml`.

### Trend forecast (the core output)
`volatility/trend.py`. For each symbol: `score = (1 − w) × technical + w × news`, both in [−1, 1].
A positive score is an **Up** call and a negative score a **Down** call. |score| sets the conviction (low < 0.25 ≤
medium < 0.45 ≤ high).

- **News** (`w` = 0.5 next session, 0.3 next week): every digest item naming the symbol, `bullish` +1 /
  `bearish` −1 × severity/10 × confidence × (direct 1.0, indirect 0.5), squashed with tanh. Mixed or
  uncertain items add nothing.
- **Technical**, from about a year of daily candles, with weights chosen by backtest:
  - next session: *reversal* (fade the last session's move, in ATRs) and *stretch* (RSI > 70 or < 30, outside the Bollinger bands)
  - next week: *price vs EMA 20/50/200*, *RSI/MACD momentum*, *5-session drift*
- Candle patterns, EMA stack, volume and gaps are shown on the chart, but they don't move the score. In the
  backtest they did no better than chance.

All weights and thresholds are in `config/settings.yaml → trend`.

### Accuracy = direction only
`pipeline/trend_eval.py` → `data/trend_evaluation.csv`. A call made for session D is checked once its outcome
session has closed: the close of D (next session) or of the 5th session from D (next week), against the
last close before D. **Up is right if the price rose, Down is right if it fell.** How far it moved does not count.
Each symbol counts once per digest. A forecast whose candles already include the session it predicts is
never scored (no look-ahead). The Accuracy tab shows the hit rate by horizon, conviction, news vs candles
only, and indices vs stocks, next to two naive baselines on the same rows: *always up* and
*repeat the last day*. The old range check (`evaluation.csv`) still runs, collapsed under
"Range estimates (context only, not scored)".

### Backtest (technical half only, no news)
`python scripts/backtest_trend.py`: walk-forward over ~1 year of forecasts, NIFTY 50, NIFTY BANK and 20 large caps
(Dec 2026 run, 5,900 stock-days per horizon):

| Horizon | Model | Always up | Repeat last day |
|---|---|---|---|
| Next session | **52.0%** | 49.3% | 47.5% |
| Next week | **52.3%** (54.3% high conviction) | 49.2% | 49.9% |

That is a small edge. Weights were kept only where they held on both halves of the period. The live tracker
will show whether adding news improves it. Re-run the backtest before changing `trend` weights.

### Charts tab
Interactive candles ([TradingView Lightweight Charts](https://www.tradingview.com/lightweight-charts/) 4.2.3, Apache-2.0,
vendored in `web/vendor/` so the strict CSP stays `script-src 'self'`): daily (1M/3M/6M/1Y) or 15-minute candles for the
last 5 sessions, volume, EMA 20/50/200, RSI 14, support/resistance, the next-session range and pattern
markers. Next to the chart are the trend forecast with its reasons, plus plain-English cards for trend,
momentum, volatility, volume, 52-week position, gaps, key levels and patterns. Clicking a symbol on any news card opens its chart. Links such as `#chart=HDFCBANK` can be bookmarked.
Data comes from Yahoo Finance (free, unofficial, sometimes delayed or missing for thin stocks; those show "no data").
`pipeline/candles.py` writes one compact `data/candles/<SYMBOL>.json` per digest symbol (~25 KB, ~8 KB gzipped)
and deletes files for symbols that dropped out.

### Ranking
`severity × scope multiplier × confidence multiplier + surprise bonus + coverage bonus + cap bonus`.
The function is `ranking/rank.py::rank_score` and the weights are in `config/settings.yaml → ranking.weights`.

## Cost

| Item | Cost |
|---|---|
| GitHub Actions, Vercel Hobby, yfinance, RSS, NSE/BSE | Free |
| GNews API (optional) | Free tier, at most 8 of 100 daily requests |
| Claude Haiku 5.5 for scoring ~550 items + mood | **≈ $0.05 per run**, about $1 per month |

`MAX_DAILY_LLM_USD` (default `1.00`) is a hard cap. Scoring stops when the estimate reaches it,
and the spend estimate is logged every run.

## Run locally

```bash
python -m venv .venv && .venv/Scripts/activate      # Windows (source .venv/bin/activate on macOS/Linux)
pip install -r requirements.txt
cp .env.example .env                                # then put your keys in .env (git-ignored)
python run_pipeline.py                              # daily or catch-up digest, decided automatically
python scripts/refresh_charts.py                   # no LLM: rebuild forecasts + chart files for latest digest
python scripts/backtest_trend.py                   # no LLM: walk-forward direction backtest
node scripts/build-web.mjs && python -m http.server 8000 -d web   # open http://localhost:8000
python -m pytest -q                                 # no network or API calls
```

## Deploy your own

1. Fork or clone this repo and push it to GitHub.
2. Add the secrets under **Settings → Secrets and variables → Actions**: `ANTHROPIC_API_KEY` and, optionally, `GNEWS_API_KEY` (or `gh secret set ANTHROPIC_API_KEY` and paste at the prompt).
3. Start a run from **Actions → Daily digest → Run workflow** (or `gh workflow run daily_digest.yml`).
4. At [vercel.com/new](https://vercel.com/new), import the GitHub repo and click **Deploy**. `vercel.json` already sets the build command and output folder, and the site needs no secrets or environment variables.
5. Each run's commit to `data/` triggers an automatic redeploy.

## Portfolio feature
Upload a CSV with `symbol` and `quantity` columns, such as a Zerodha or Groww holdings export. News about
your holdings is pinned to the top, and each stock shows the rupee impact of its expected range.
The file stays only in your browser session. It is never written to disk or committed.

## Limitations
- **Headlines only.** The pipeline stores the headline, a ≤300-character snippet, the source and the link, and never full article text. The model therefore sees only part of each story.
- **NSE from GitHub Actions.** NSE's API often blocks cloud IPs. When it does, the run logs a warning and BSE still covers exchange filings.
- **Market caps** come from AMFI's half-yearly list (currently Dec 2025). Set `reference.amfi_url` to a newer file when AMFI publishes one.
- **Dedupe** is fuzzy. A few same-story clusters may still appear twice.
- **Severity and direction** are the LLM's judgement on a calibrated rubric.
- **Trend calls are near coin-flip at the daily horizon.** Daily moves are mostly noise. Judge the model on the Accuracy tab after a few dozen sessions, not a few days.
- **Charts are snapshots**, refreshed on each run (the page shows "data as of"), not live.
- **Holidays and events.** Update `config/nse_holidays.yaml` and `config/events_calendar.yaml` each year.

## License
MIT. See [LICENSE](LICENSE).
