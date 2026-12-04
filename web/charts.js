/* Charts tab: interactive candles (TradingView Lightweight Charts, vendored), the trend
   forecast for the symbol, and rule-based analysis cards. Reads data/candles/*.json, which
   the pipeline writes. Uses esc / $ / getJSON / inr from app.js (loaded after this file, but
   only called at run time). All text from data files is escaped before display. */
"use strict";

const Charts = (() => {
  const IST_OFFSET = 19800; // seconds; intraday bars are shown in IST
  const RANGES = { "1M": 22, "3M": 66, "6M": 130, "1Y": 260 };
  const CALL = {
    up: { icon: "▲", label: "Up", cls: "up" },
    down: { icon: "▼", label: "Down", cls: "down" },
    sideways: { icon: "▬", label: "Sideways", cls: "flat" },
  };
  const st = { index: null, symbol: null, data: null, mode: "1D", range: "3M", charts: [], ready: false };
  // Charts are sized explicitly (so the initial zoom is computed on the real width) and
  // follow their container through one ResizeObserver.
  const sizes = new ResizeObserver((entries) => {
    for (const e of entries) {
      const c = e.target._lwChart; const w = Math.floor(e.contentRect.width);
      if (c && w > 0) c.applyOptions({ width: w, height: Math.floor(e.contentRect.height) });
    }
  });
  function make(box, opts) {
    const c = lib().createChart(box, { ...opts, width: box.clientWidth, height: box.clientHeight });
    box._lwChart = c; sizes.observe(box);
    return c;
  }

  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const lib = () => window.LightweightCharts;

  function horizonLabel(h) { return h === 1 ? "Next session" : h === 5 ? "Next week (5 sessions)" : `Next ${h} sessions`; }

  function callBadge(hf, small) {
    const c = CALL[hf.call] || CALL.sideways;
    return `<span class="call call-${c.cls}${small ? " small" : ""}">${c.icon} ${c.label}</span>`;
  }

  async function loadIndex() {
    if (st.index) return st.index;
    try { st.index = await getJSON("data/candles/index.json"); }
    catch { st.index = { symbols: [] }; }
    const list = $("chartSymbols");
    list.innerHTML = st.index.symbols.map((s) => `<option value="${esc(s.symbol)}">${esc(s.name)}</option>`).join("");
    return st.index;
  }

  function destroy() {
    ["chartPrice", "chartRsi"].forEach((id) => { const b = $(id); if (b) { sizes.unobserve(b); b._lwChart = null; } });
    st.charts.forEach((c) => c.remove());
    st.charts = [];
  }

  function chartOptions() {
    return {
      layout: { background: { color: "transparent" }, textColor: css("--ink-3"), fontSize: 12,
                fontFamily: getComputedStyle(document.body).fontFamily },
      grid: { vertLines: { color: css("--grid") }, horzLines: { color: css("--grid") } },
      rightPriceScale: { borderColor: css("--border") },
      timeScale: { borderColor: css("--border"), timeVisible: st.mode === "15m", secondsVisible: false },
      crosshair: { mode: 0 },
      localization: { priceFormatter: (p) => p.toLocaleString("en-IN", { maximumFractionDigits: 2 }) },
    };
  }

  function series(d) {
    const intra = st.mode === "15m";
    const src = intra ? d.intraday : d.daily;
    if (!src || !src.t.length) return null;
    const time = (i) => (intra ? src.t[i] + IST_OFFSET : src.t[i]);
    const candles = [], vol = [];
    for (let i = 0; i < src.t.length; i++) {
      candles.push({ time: time(i), open: src.o[i], high: src.h[i], low: src.l[i], close: src.c[i] });
      if (src.v) vol.push({ time: time(i), value: src.v[i], color: src.c[i] >= src.o[i] ? css("--up-soft") : css("--down-soft") });
    }
    return { candles, vol, time, n: src.t.length, src };
  }

  function draw() {
    destroy();
    const d = st.data; const L = lib();
    const box = $("chartPrice"), rsiBox = $("chartRsi");
    box.innerHTML = ""; rsiBox.innerHTML = "";
    const s = d && series(d);
    if (!s || !L) {
      box.innerHTML = `<div class="empty">${!L ? "Chart library failed to load." : st.mode === "15m" ? "No 15-minute data for this symbol." : "No price data for this symbol."}</div>`;
      return;
    }
    const daily = st.mode === "1D";
    const price = make(box, chartOptions());
    st.charts.push(price);
    const candle = price.addCandlestickSeries({
      upColor: css("--up"), downColor: css("--down"), wickUpColor: css("--up"), wickDownColor: css("--down"),
      borderVisible: false,
    });
    candle.setData(s.candles);
    if (s.vol.length && s.vol.some((v) => v.value > 0)) {
      const vs = price.addHistogramSeries({ priceScaleId: "vol", priceFormat: { type: "volume" }, lastValueVisible: false, priceLineVisible: false });
      price.priceScale("vol").applyOptions({ scaleMargins: { top: 0.8, bottom: 0 } });
      vs.setData(s.vol);
    }
    if (daily) {
      const colors = { 20: css("--ema20"), 50: css("--ema50"), 200: css("--ema200") };
      Object.entries(d.ema || {}).forEach(([p, vals]) => {
        const line = price.addLineSeries({ color: colors[p] || css("--ink-3"), lineWidth: 1.5, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
        line.setData(vals.map((v, i) => (v == null ? null : { time: s.time(i), value: v })).filter(Boolean));
      });
      // Only the nearest support / resistance gets an axis label; the others are plain lines.
      const levelLine = (v, color, title, near) => candle.createPriceLine({ price: v, color, lineWidth: 1, lineStyle: 2, axisLabelVisible: near, title: near ? title : "" });
      (d.levels?.support || []).forEach((v, i) => levelLine(v, css("--up"), "Support", i === 0));
      (d.levels?.resistance || []).forEach((v, i) => levelLine(v, css("--down"), "Resistance", i === 0));
      const h1 = d.forecast?.horizons?.[0];
      if (h1 && h1.range_low != null) {
        candle.createPriceLine({ price: h1.range_high, color: css("--band-line"), lineWidth: 1, lineStyle: 1, axisLabelVisible: false, title: "Next-session range" });
        candle.createPriceLine({ price: h1.range_low, color: css("--band-line"), lineWidth: 1, lineStyle: 1, axisLabelVisible: false, title: "" });
      }
      const dates = new Set(d.daily.t);
      // Directional patterns only (doji / inside bar are listed in the Patterns card), one
      // marker per candle, the latest six, so labels do not pile up.
      const byDay = new Map();
      (d.patterns || []).filter((p) => dates.has(p.date) && p.bias !== "neutral").forEach((p) => byDay.set(p.date, p));
      const markers = [...byDay.values()].sort((a, b) => (a.date < b.date ? -1 : 1)).slice(-6).map((p) => ({
        time: p.date,
        position: p.bias === "bearish" ? "aboveBar" : "belowBar",
        color: p.bias === "bullish" ? css("--up") : css("--down"),
        shape: p.bias === "bullish" ? "arrowUp" : "arrowDown",
        text: p.name.replace(" with follow-through", ""),
      }));
      candle.setMarkers(markers);
    }

    // OHLC readout
    const readout = $("chartReadout");
    const showBar = (i) => {
      if (i == null || i < 0 || i >= s.n) return;
      const src = s.src, chg = i > 0 ? (src.c[i] / src.c[i - 1] - 1) * 100 : null;
      const when = st.mode === "15m"
        ? new Date(src.t[i] * 1000).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false })
        : src.t[i];
      readout.innerHTML = `<b>${esc(when)}</b> O ${inr(src.o[i])} · H ${inr(src.h[i])} · L ${inr(src.l[i])} · C ${inr(src.c[i])}` +
        (chg == null ? "" : ` <span class="${chg >= 0 ? "pos" : "neg"}">${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%</span>`) +
        (src.v && src.v[i] ? ` · Vol ${Number(src.v[i]).toLocaleString("en-IN")}` : "");
    };
    const timeIndex = new Map(s.candles.map((c, i) => [c.time, i]));
    price.subscribeCrosshairMove((p) => showBar(p && p.time != null ? timeIndex.get(p.time) : s.n - 1));
    showBar(s.n - 1);

    // RSI pane, time-synced with the price chart
    if (daily && d.rsi && d.rsi.some((v) => v != null)) {
      const ro = chartOptions();
      rsiBox.hidden = false;
      const rc = make(rsiBox, { ...ro, layout: { ...ro.layout, attributionLogo: false }, timeScale: { visible: false, borderColor: css("--border") } });
      st.charts.push(rc);
      const rl = rc.addLineSeries({ color: css("--rsi"), lineWidth: 1.5, priceLineVisible: false, title: "RSI 14",
                                    autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }) });
      rl.setData(d.rsi.map((v, i) => (v == null ? { time: s.time(i) } : { time: s.time(i), value: v })));
      [30, 70].forEach((v) => rl.createPriceLine({ price: v, color: css("--ink-3"), lineWidth: 1, lineStyle: 2, axisLabelVisible: false, title: "" }));
      let syncing = false;
      const sync = (from, to) => (r) => { if (syncing || !r) return; syncing = true; to.timeScale().setVisibleLogicalRange(r); syncing = false; };
      price.timeScale().subscribeVisibleLogicalRangeChange(sync(price, rc));
      rc.timeScale().subscribeVisibleLogicalRangeChange(sync(rc, price));
      rsiBox.hidden = false;
    } else {
      rsiBox.hidden = true;
    }

    const n = daily ? RANGES[st.range] : s.n;
    price.timeScale().setVisibleLogicalRange({ from: Math.max(0, s.n - n) - 0.5, to: s.n + (daily ? 3 : 1) });
    $("chartLegend").innerHTML = daily
      ? `<span><i style="background:${css("--ema20")}"></i>EMA 20</span><span><i style="background:${css("--ema50")}"></i>EMA 50</span><span><i style="background:${css("--ema200")}"></i>EMA 200</span><span><i class="dash" style="border-color:${css("--up")}"></i>Support</span><span><i class="dash" style="border-color:${css("--down")}"></i>Resistance</span><span><i class="dot" style="border-color:${css("--band-line")}"></i>Next-session range</span>`
      : `<span>15-minute candles, last ${esc(String(new Set(s.src.t.map((t) => new Date(t * 1000).toISOString().slice(0, 10))).size))} sessions, IST</span>`;
  }

  function renderSide() {
    const d = st.data;
    const fc = d && d.forecast;
    const box = $("chartForecast");
    if (!fc) {
      box.innerHTML = `<div class="fc-card"><div class="fc-title">Trend forecast</div><p class="muted small">Not enough price history for a forecast.</p></div>`;
    } else {
      const rows = fc.horizons.map((h) => `
        <div class="fc-row">
          <div class="fc-h">${esc(horizonLabel(h.horizon))}</div>
          <div>${callBadge(h)} <span class="conv conv-${esc(h.conviction)}">${esc(h.conviction)} conviction</span></div>
          <div class="muted small">${h.range_low != null ? `Likely range ${inr(h.range_low)} – ${inr(h.range_high)}` : ""}${h.next_level != null ? ` · next ${esc(h.next_level_kind)} ${inr(h.next_level)}` : ""}</div>
        </div>`).join("");
      const why = (fc.drivers || []).length ? `<p class="small fc-why">Why: ${esc(fc.drivers.join("; "))}</p>` : "";
      const news = fc.news_score == null ? "No directional news in this digest" : `News signal ${fc.news_score > 0 ? "+" : ""}${fc.news_score.toFixed(2)}`;
      box.innerHTML = `<div class="fc-card"><div class="fc-title">Trend forecast <span class="muted small">from close ${inr(fc.prev_close)} on ${esc(fc.as_of)}</span></div>${rows}${why}<p class="muted small">${esc(news)}. Accuracy is judged on the direction only.</p></div>`;
    }
    const tone = { up: "pos", down: "neg", warn: "warn", neutral: "" };
    $("chartCards").innerHTML = (d && d.analysis || []).map((c) =>
      `<div class="a-card"><div class="a-title">${esc(c.title)}</div><div class="a-text ${tone[c.tone] || ""}">${esc(c.text)}</div></div>`).join("")
      || `<p class="muted small">No analysis available.</p>`;
  }

  async function open(symbol) {
    const idx = await loadIndex();
    const row = idx.symbols.find((s) => s.symbol.toUpperCase() === String(symbol).toUpperCase());
    st.symbol = row ? row.symbol : symbol;
    $("chartSearch").value = st.symbol;
    $("chartTitle").innerHTML = row ? `${esc(row.symbol)} <span class="muted">${esc(row.name !== row.symbol ? row.name : row.is_index ? "Index" : "")}</span>` : esc(symbol);
    st.data = null;
    if (!row) {
      $("chartPrice").innerHTML = `<div class="empty">${esc(symbol)} is not in the current digest's chart list.</div>`;
      $("chartRsi").hidden = true; renderSide(); destroy(); $("chartReadout").textContent = ""; $("chartLegend").innerHTML = "";
      return;
    }
    if (row.has_data) {
      try { st.data = await getJSON(`data/candles/${encodeURIComponent(row.file)}`); } catch { st.data = null; }
    }
    $("chartAsOf").textContent = st.data ? `Data as of ${st.data.as_of} · Yahoo Finance, refreshed each run` : "";
    draw(); renderSide();
    const h = `#chart=${encodeURIComponent(st.symbol)}`;
    if (location.hash !== h) history.replaceState(null, "", h);
  }

  function setButtons() {
    document.querySelectorAll("#chartRanges [data-range]").forEach((b) =>
      b.setAttribute("aria-pressed", String(st.mode === "1D" && b.dataset.range === st.range)));
    $("chartIntraday").setAttribute("aria-pressed", String(st.mode === "15m"));
  }

  async function show(symbol) {
    if (!st.ready) {
      st.ready = true;
      $("chartRanges").addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        if (b.id === "chartIntraday") st.mode = st.mode === "15m" ? "1D" : "15m";
        else { st.mode = "1D"; st.range = b.dataset.range; }
        setButtons(); draw();
      });
      $("chartSearch").addEventListener("change", (e) => { const v = e.target.value.trim(); if (v) open(v); });
      $("chartSearch").addEventListener("keydown", (e) => { if (e.key === "Enter") { const v = e.target.value.trim(); if (v) open(v); } });
      window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => st.data && draw());
      setButtons();
    }
    const idx = await loadIndex();
    if (!idx.symbols.length) {
      $("chartPrice").innerHTML = `<div class="empty">No chart data yet. Charts appear after the next pipeline run.</div>`;
      return;
    }
    const target = symbol || st.symbol || (idx.symbols.find((s) => s.is_index && s.has_data) || idx.symbols[0]).symbol;
    if (target !== st.symbol || !st.data) await open(target);
    else draw();
  }

  return { show, callBadge, CALL, horizonLabel };
})();
