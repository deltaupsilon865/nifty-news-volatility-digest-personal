"""Digest pipeline: collect -> filter/dedupe -> LLM judge -> map -> ranges -> rank -> write JSON.

Run on demand (`python run_pipeline.py`, or "Run workflow" on GitHub). If one or more
sessions went by since the last digest, it builds a catch-up digest covering all of them
(see pipeline/catchup.py).
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from datetime import datetime

from common import config
from common.log import get_logger, setup_logging
from common.market_calendar import events_for, holidays, now_ist, target_trading_date
from common.models import Digest, DigestItem, NewsItem

log = get_logger("pipeline")


class Deadline:
    def __init__(self, seconds: float):
        self.start = time.monotonic()
        self.seconds = seconds

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.start

    def remaining(self) -> float:
        return self.seconds - self.elapsed

    def ok(self, needed: float = 0.0) -> bool:
        return self.remaining() > needed


def run(now: datetime | None = None) -> int:
    now = now or now_ist()
    hols = holidays()

    if not config.env("ANTHROPIC_API_KEY"):
        log.error("ANTHROPIC_API_KEY is not set - add it as a GitHub Actions secret "
                  "(repo Settings > Secrets and variables > Actions). Nothing was published.")
        return 1

    settings = config.settings()
    deadline = Deadline(float(settings.get("max_run_seconds", 900)))
    from pipeline.catchup import plan_window
    from pipeline.output import latest_published_digest
    target = target_trading_date(now, hols)
    plan = plan_window(now, hols, latest_published_digest(target.isoformat()))
    ws, we = plan.start, plan.end
    rcfg = settings["ranking"]
    max_items = int(rcfg.get("catchup_max_items", 100) if plan.is_catchup else rcfg["max_items"])
    log.info("%s digest for %s; news window %s -> %s%s", plan.mode.capitalize(), target,
             ws.strftime("%a %d %b %H:%M"), we.strftime("%a %d %b %H:%M"),
             f" ({plan.missed_sessions} missed sessions)" if plan.is_catchup else "")
    stats: dict[str, float | int | str] = {"mode": plan.mode}

    # Reference data (best effort; falls back to the committed copies)
    from mapping.market_cap import MarketCapTable, is_penny
    from mapping.reference import amfi_period_label, load_amfi, load_equity_master, \
        refresh_amfi, refresh_equity_master
    from mapping.symbols import SymbolMapper
    for fn in (refresh_equity_master, refresh_amfi):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            log.warning("Reference refresh %s failed (%s); using cached copy", fn.__name__, exc)
    caps = MarketCapTable(load_amfi())
    mapper = SymbolMapper(load_equity_master(), caps)
    stats["amfi_period"] = amfi_period_label()

    # Stage 1: collect
    from collectors import collect_all
    items, results = collect_all(ws, we)
    source_stats = {r.name: r.stats() for r in results}
    stats["collected"] = len(items)

    # Stage 2: window, prefilter, dedupe
    from processing.dedupe import cap_items, dedupe
    from processing.prefilter import prefilter
    from processing.window import filter_window
    items = filter_window(items, ws, we)
    stats["in_window"] = len(items)

    def resolve(it: NewsItem):
        m = mapper.from_raw_tickers(it.raw_tickers)
        return (m.symbol, caps.lookup(symbol=m.symbol, isin=m.isin).rank) if m else (None, None)

    items, pstats = prefilter(items, resolve)
    stats.update({f"prefilter_{k}": v for k, v in pstats.as_dict().items()})
    items = dedupe(items)
    stats["deduped"] = len(items)
    items = cap_items(items, int(settings["prefilter"]["max_items_to_llm"]))
    stats["sent_to_llm"] = len(items)

    # Stage 3: LLM judge
    from scoring.judge import Judge, day_context
    from volatility.ranges import PriceStore, expected_range, yahoo_ticker
    from volatility.trend import skew_direction
    prices = PriceStore(today=now.date())
    vix_t = settings.get("vix_ticker", "^INDIAVIX")
    nifty_t = yahoo_ticker(settings["mapping"]["index_symbol"], is_index=True)
    prices.fetch([vix_t, nifty_t])
    vix, vix_chg = prices.last_close_change(vix_t)
    nifty_close, _ = prices.last_close_change(nifty_t)
    events = events_for(target, hols)
    context = day_context(target, events, vix,
                          catchup=(ws, we, plan.missed_sessions) if plan.is_catchup else None)
    hints = {}
    for it in items:
        m = mapper.from_raw_tickers(it.raw_tickers)
        if m:
            hints[it.id] = f"{m.name} (NSE: {m.symbol})"
    judge = Judge()
    scores = judge.score(items, context, hints)
    min_sev = int(settings["scoring"].get("min_severity_to_keep", 2))
    stats["scored"] = len(scores)
    if items and not scores:
        # Every LLM call failed (bad key, no credit, outage). Keep the previous digest
        # instead of publishing an empty one, and fail the workflow so it is noticed.
        log.error("All %d items failed scoring (see warnings above) - nothing was published.",
                  len(items))
        return 1
    by_id = {it.id: it for it in items}
    scored = [(by_id[sid], s) for sid, s in scores.items() if s.severity >= min_sev]
    stats["kept_after_scoring"] = len(scored)
    stats["severity_histogram"] = str(dict(sorted(Counter(s.severity for s in scores.values()).items())))

    # Stage 4: mapping
    from mapping.impacts import ImpactBuilder
    from ranking.rank import rank_score, select_top
    builder = ImpactBuilder(mapper, caps)
    mapped = {}
    for it, s in scored:
        stocks, unmapped = builder.build(it, s)
        mapped[it.id] = (it, s, stocks, unmapped)

    def order_key(rscore: float, severity: int) -> float:
        # Catch-up digests are ordered by severity first; rank_score only breaks ties.
        return severity * 100 + rscore if plan.is_catchup else rscore

    # Preliminary ranking (before prices) decides which items get price data.
    prelim = [(order_key(rank_score(s, it, st), s.severity), it.published_at, it.id)
              for it, s, st, _ in mapped.values()]
    keep_ids = select_top(prelim, max_items + 20)

    # Stage 5: expected ranges
    vcfg = settings["volatility"]
    tickers: list[str] = []
    for iid in keep_ids:
        for st in mapped[iid][2]:
            tickers.append(yahoo_ticker(st.symbol, st.is_index))
    tickers = list(dict.fromkeys(tickers))[: int(vcfg.get("max_stocks_per_run", 150))]
    if deadline.ok(60):
        prices.fetch(tickers)
    else:
        log.warning("Run-time limit near; skipping price download")
    for iid in keep_ids:
        for st in mapped[iid][2]:
            df = prices.get(yahoo_ticker(st.symbol, st.is_index))
            if df is not None and not st.is_index:
                st.is_penny = is_penny(float(df["Close"].iloc[-1]), st.market_cap_cr)

    # Stage 6: final ranking
    score_of = {i: rank_score(mapped[i][1], mapped[i][0], mapped[i][2]) for i in keep_ids}
    final = [(order_key(score_of[i], mapped[i][1].severity), mapped[i][0].published_at, i)
             for i in keep_ids]
    top_ids = select_top(final, max_items)
    digest_items: list[DigestItem] = []
    for rank, iid in enumerate(top_ids, start=1):
        it, s, stocks, unmapped = mapped[iid]
        digest_items.append(DigestItem(
            rank=rank, rank_score=score_of[iid], id=it.id, title=it.title, snippet=it.snippet,
            url=it.url, source=it.source, published_at=it.published_at,
            coverage_count=it.coverage_count, covered_by=it.covered_by, severity=s.severity,
            direction=s.direction, scope=s.scope, event_type=s.event_type,
            surprise_factor=s.surprise_factor, confidence=s.confidence,
            why_it_matters=s.why_it_matters, affected_sectors=s.affected_sectors,
            stocks=stocks, unmapped_companies=unmapped))

    # Stage 6b: trend forecasts (the core output) and expected ranges skewed by them
    market_trend, forecasts = build_forecasts(digest_items, prices, settings)
    stats["stocks_with_trend"] = sum(1 for k in forecasts if forecasts[k] is not None)
    ranged = 0
    for d_it in digest_items:
        for st in d_it.stocks:
            df = prices.get(yahoo_ticker(st.symbol, st.is_index))
            if df is None:
                continue
            st.trend = forecasts.get((st.symbol, st.is_index))
            st.expected_range = expected_range(df, d_it.severity,
                                               skew_direction(st.trend, d_it.direction))
            ranged += bool(st.expected_range)
    stats["stocks_with_range"] = ranged
    if market_trend:
        h1 = market_trend.horizons[0]
        log.info("Market (%s) next-session call: %s (score %+.2f, %s conviction)",
                 market_trend.symbol, h1.call, h1.score, h1.conviction)

    # Market mood (3 lines) from the top items
    from scoring.mood import market_mood
    mood: list[str] = []
    if deadline.ok(30):
        mood = market_mood(judge, context, [d.model_dump(mode="json") for d in digest_items])

    # Candle files for the Charts tab (best effort: never blocks the digest)
    if settings.get("candles", {}).get("enabled") and deadline.ok(45):
        try:
            stats.update(publish_candles(digest_items, market_trend, forecasts, prices, now))
        except Exception as exc:  # noqa: BLE001
            log.warning("Candle publishing failed: %s", exc)

    # Evaluate earlier digests against realised prices
    try:
        stats["trend_rows_added"] = evaluate_trend_calls(now, prices, hols)
    except Exception as exc:  # noqa: BLE001 - evaluation must not block the digest
        log.warning("Trend evaluation failed: %s", exc)
    try:
        evaluated = evaluate_previous(now, prices)
        stats["evaluation_rows_added"] = evaluated
    except Exception as exc:  # noqa: BLE001 - evaluation must not block the digest
        log.warning("Evaluation failed: %s", exc)

    stats.update(judge.tracker.summary())
    stats["run_seconds"] = round(deadline.elapsed, 1)
    digest = Digest(trading_date=target.isoformat(), mode=plan.mode,
                    missed_sessions=plan.missed_sessions, generated_at=now_ist(), window_start=ws,
                    window_end=we, market_mood=mood, india_vix=vix, india_vix_change_pct=vix_chg,
                    nifty_prev_close=nifty_close, market_trend=market_trend, events=events, source_stats=source_stats,
                    pipeline_stats=stats, items=digest_items)
    from pipeline.output import write_digest
    day_path, latest = write_digest(digest)
    log.info("Wrote %s and %s (%d items)", day_path.name, latest.name, len(digest_items))
    log.info("LLM spend estimate: $%.4f (%d calls, %d in / %d out / %d cache-read tokens)",
             judge.tracker.usd, judge.tracker.calls, judge.tracker.input_tokens,
             judge.tracker.output_tokens, judge.tracker.cache_read_tokens)
    log.info("Per-source counts: %s", {k: v["count"] for k, v in source_stats.items()})
    log.info("Pipeline stats: %s", stats)
    return 0


def build_forecasts(digest_items: list[DigestItem], prices, settings: dict):
    """One trend forecast per distinct symbol, blending its candles with every digest item
    that names it, plus the market (NIFTY 50) forecast. Returns (market_trend, forecasts)."""
    from volatility.ranges import yahoo_ticker
    from volatility.trend import NewsSignal, forecast
    signals: dict[tuple[str, bool], list[NewsSignal]] = {}
    severity: dict[tuple[str, bool], int] = {}
    for it in digest_items:
        for st in it.stocks:
            key = (st.symbol, st.is_index)
            signals.setdefault(key, []).append(
                NewsSignal(it.direction, it.severity, it.confidence, st.relation))
            severity[key] = max(severity.get(key, 1), it.severity)
    market_key = (settings["mapping"]["index_symbol"], True)
    signals.setdefault(market_key, [])
    forecasts = {}
    for key, sigs in signals.items():
        df = prices.get(yahoo_ticker(key[0], key[1]))
        try:
            forecasts[key] = forecast(key[0], df, sigs, severity.get(key, 1)) \
                if df is not None else None
        except Exception as exc:  # noqa: BLE001 - one symbol must not stop the run
            log.warning("Trend forecast for %s failed: %s", key[0], exc)
            forecasts[key] = None
    return forecasts.get(market_key), forecasts


def publish_candles(digest_items: list[DigestItem], market_trend, forecasts, prices,
                    now: datetime) -> dict:
    from pipeline.candles import publish
    from volatility.ranges import yahoo_ticker
    entries: dict[tuple[str, bool], dict] = {}
    if market_trend:
        name = config.settings()["mapping"]["index_symbol"]
        entries[(name, True)] = {"symbol": name, "name": name, "is_index": True, "expected": None}
    for it in digest_items:
        for st in it.stocks:
            e = entries.setdefault((st.symbol, st.is_index), {
                "symbol": st.symbol, "name": st.name, "is_index": st.is_index, "expected": None})
            # The chart shows the range from the most severe item naming the symbol.
            if st.expected_range and e["expected"] is None:
                e["expected"] = st.expected_range
    tickers = [yahoo_ticker(s, i) for s, i in entries]
    prices.fetch_intraday(tickers)
    for (sym, idx), e in entries.items():
        t = yahoo_ticker(sym, idx)
        e.update(daily=prices.get(t), intraday=prices.get_intraday(t),
                 trend=forecasts.get((sym, idx)))
    return publish(list(entries.values()), now)


def evaluate_trend_calls(now: datetime, prices, hols) -> int:
    from pipeline.output import digests_dir, load_digest
    from pipeline.trend_eval import append_rows, done_keys, evaluate_trends, forecasts_in, \
        pending, trend_eval_path
    from volatility.ranges import yahoo_ticker
    tcfg = config.settings()["trend"]
    horizons = [int(h["sessions"]) for h in tcfg["horizons"]]
    ecfg = tcfg.get("evaluation", {})
    path = trend_eval_path()
    dates = [p.stem for p in digests_dir().glob("????-??-??.json")]
    todo = pending(dates, horizons, now.date(), done_keys(path), hols,
                   int(ecfg.get("lookback_digests", 40)))
    total = 0
    for d, h in todo:
        digest = load_digest(digests_dir() / f"{d}.json")
        prices.fetch([yahoo_ticker(s, i) for s, i in forecasts_in(digest)])
        rows = evaluate_trends(digest, h, lambda sym, idx: prices.get(yahoo_ticker(sym, idx)),
                               float(ecfg.get("sideways_atr_fraction", 0.3)))
        total += append_rows(rows, path)
        if rows:
            hits = sum(r["hit"] for r in rows)
            log.info("Trend calls for %s, %d-session horizon: %d/%d right", d, h, hits, len(rows))
    return total


def evaluate_previous(now: datetime, prices) -> int:
    from pipeline.evaluation import append_rows, eval_path, evaluate_digest, evaluated_dates, \
        pending_digests
    from pipeline.output import digests_dir, load_digest
    from volatility.ranges import yahoo_ticker
    path = eval_path()
    pending = pending_digests(list(digests_dir().glob("????-??-??.json")), now.date(),
                              evaluated_dates(path))
    total = 0
    for p in pending:
        d = load_digest(p)
        tickers = [yahoo_ticker(s.symbol, s.is_index) for it in d.items for s in it.stocks
                   if s.expected_range]
        prices.fetch(tickers)
        rows = evaluate_digest(d, lambda sym, idx: prices.get(yahoo_ticker(sym, idx)))
        total += append_rows(rows, path)
        log.info("Evaluated digest %s: %d stock rows", d.trading_date, len(rows))
    return total


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help=argparse.SUPPRESS)  # old flag; no-op
    ap.parse_args()
    setup_logging()
    return run()


if __name__ == "__main__":
    sys.exit(main())
