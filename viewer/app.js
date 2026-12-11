/* Pine-GNSS website: interactive VOD time series.
   Data: data/vod.json, written weekly by Python/py_source/gnss_site_data.py. */
(() => {
  "use strict";
  const DAY = 86400000;
  const AUTO_15MIN_DAYS = 10;          // Auto resolution: 15-min data at or below this window
  const $ = (id) => document.getElementById(id);
  const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();

  let D, X15, tMin, tMax, fullW, minW = DAY;
  let view = [0, 0];                   // visible [t0, t1] in ms (local wall clock, as plotted)
  let applying = false;
  const hidden = new Set();            // stands hidden by the user (legend / card click)
  const idx = {};                      // trace indices per stand: {raw, band, lo, mean}

  const fmtDate = (ms) => new Date(ms).toISOString().slice(0, 10);
  const toMs = (s) => Date.parse(String(s).replace(" ", "T") + (String(s).length <= 10 ? "T00:00:00Z" : "Z"));

  function colors() {
    return { s: [css("--series-1"), css("--series-2"), css("--series-3")], text: css("--text-primary"),
      text2: css("--text-secondary"), grid: css("--grid"), surface: css("--surface-1"),
      border: css("--border"), green: css("--green"), spike: css("--spike") };
  }
  function alpha(hex, a) {
    const h = hex.replace("#", "");
    const n = parseInt(h.length === 3 ? h.split("").map((c) => c + c).join("") : h, 16);
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
  }

  // 15-min timestamps: regular UTC grid + local-time offset change points -> local wall clock strings
  function build15() {
    const g = D.grid, out = new Array(g.n), offs = g.offsets;
    let k = 0;
    for (let i = 0; i < g.n; i++) {
      while (k + 1 < offs.length && i >= offs[k + 1][0]) k++;
      const t = g.start_ms + i * g.step_min * 60000 + offs[k][1] * 60000;
      out[i] = new Date(t).toISOString().slice(0, 16).replace("T", " ");
    }
    return out;
  }

  function cards(C) {
    const el = $("cards");
    el.innerHTML = "";
    D.stands.forEach((s, i) => {
      const m = s.summary;
      const c = document.createElement("button");
      c.className = "card";
      c.style.setProperty("--c", C.s[i % 3]);
      c.style.textAlign = "left"; c.style.font = "inherit"; c.style.color = "inherit"; c.style.cursor = "pointer";
      c.setAttribute("aria-pressed", "true");
      c.title = "Show or hide this stand in the chart";
      c.innerHTML = `<h3><span class="swatch"></span>${s.stand || s.label}</h3>
        <div class="sub desc">${s.desc || ""}</div>
        <div class="big">${m.last7_mean?.toFixed(3) ?? "–"}</div>
        <div class="sub">VOD1, mean of the last 7 days with data (to ${m.last})</div>
        <div class="sub">Season mean ${m.season_mean?.toFixed(3) ?? "–"} · ${m.days} days since ${m.first}</div>`;
      c.addEventListener("click", () => toggleStand(s.key, c));
      el.appendChild(c);
    });
  }

  function traces(C) {
    const T = [];
    D.stands.forEach((s, i) => {
      const col = C.s[i % 3];
      const dx = s.daily.date.map((d) => d + " 12:00");
      // CI band: one closed polygon per run of consecutive days, separated by nulls
      const bx = [], by = [];
      let run = [];
      const flush = () => {
        if (run.length) {
          run.forEach((j) => { bx.push(dx[j]); by.push(s.daily.mean[j] + s.daily.ci[j]); });
          run.slice().reverse().forEach((j) => { bx.push(dx[j]); by.push(s.daily.mean[j] - s.daily.ci[j]); });
          bx.push(null); by.push(null);
        }
        run = [];
      };
      s.daily.mean.forEach((m, j) => { if (m == null || s.daily.ci[j] == null) flush(); else run.push(j); });
      flush();
      idx[s.key] = {};
      idx[s.key].band = T.length;
      T.push({ x: bx, y: by, type: "scatter", mode: "lines", line: { width: 0 }, fill: "toself",
        fillcolor: alpha(col, 0.2), hoverinfo: "skip", showlegend: false, legendgroup: s.key, connectgaps: false });
      idx[s.key].mean = T.length;
      T.push({ x: dx, y: s.daily.mean, customdata: s.daily.ci, type: "scatter", mode: "lines",
        name: s.stand || s.label, legendgroup: s.key, line: { color: col, width: 2.2 }, connectgaps: false,
        hovertemplate: "%{y:.3f} ± %{customdata:.3f}<extra>" + (s.stand || s.key) + " daily</extra>" });
      idx[s.key].raw = T.length;
      T.push({ x: [], y: [], type: "scattergl", mode: "lines", name: s.label + " (15 min)",
        legendgroup: s.key, showlegend: false, line: { color: col, width: 1.1 }, connectgaps: false,
        hovertemplate: "%{y:.3f}<extra>" + (s.stand || s.key) + " 15 min</extra>", visible: false });
    });
    return T;
  }

  function shapes(C) {
    const S = [], A = [];
    (D.spike_days || []).forEach((d) => S.push({ type: "rect", xref: "x", yref: "paper", x0: d, x1: fmtDate(toMs(d) + DAY),
      y0: 0, y1: 1, fillcolor: C.spike, line: { width: 0 }, layer: "below" }));
    (D.swaps || []).forEach((w) => {
      const i = D.stands.findIndex((s) => s.key === w.stand);
      const col = C.s[(i < 0 ? 0 : i) % 3];
      S.push({ type: "line", xref: "x", yref: "paper", x0: w.date, x1: w.date, y0: 0, y1: 1,
        line: { color: col, width: 1.2, dash: "dot" } });
      A.push({ xref: "x", yref: "paper", x: w.date, y: 1, yanchor: "top", xanchor: "left", text: "→ " + w.unit,
        showarrow: false, font: { size: 11, color: col }, xshift: 3 });
    });
    return { S, A };
  }

  function layout(C) {
    const { S, A } = shapes(C);
    return {
      paper_bgcolor: C.surface, plot_bgcolor: C.surface, font: { color: C.text, size: 13 },
      margin: { l: 64, r: 18, t: 10, b: 10 }, hovermode: "x unified", dragmode: "zoom",
      hoverlabel: { bgcolor: C.surface, bordercolor: C.border, font: { color: C.text } },
      legend: { orientation: "h", x: 0, y: 1.06, yanchor: "bottom", font: { size: 12 } },
      xaxis: { type: "date", range: [fmtDate(tMin), fmtDate(tMax)], gridcolor: C.grid, linecolor: C.border,
        rangeslider: { visible: true, thickness: 0.08, bgcolor: C.surface, bordercolor: C.border, borderwidth: 1,
          yaxis: { rangemode: "fixed", range: yRange(tMin, tMax, "daily") || undefined } },
        hoverformat: "%a %d %b %Y, %H:%M" },
      yaxis: { title: { text: "VOD1 (processed)" }, gridcolor: C.grid, zeroline: false, fixedrange: true },
      shapes: S, annotations: A, uirevision: "keep",
    };
  }

  // ---------- view logic ----------
  function windowLabel(w) {
    if (w >= fullW * 0.98) return "whole record";
    const d = w / DAY;
    if (d < 1.5) return `${Math.round(d * 24)} hours`;
    if (d < 14) return `${d.toFixed(d < 3 ? 1 : 0)} days`;
    if (d < 60) return `${(d / 7).toFixed(1)} weeks`;
    return `${(d / 30.44).toFixed(1)} months`;
  }
  const dialToW = (v) => Math.exp(Math.log(minW) + (v / 1000) * (Math.log(fullW) - Math.log(minW)));
  const wToDial = (w) => Math.round(1000 * (Math.log(w) - Math.log(minW)) / (Math.log(fullW) - Math.log(minW)));

  function clampView(t0, t1) {
    let w = Math.min(Math.max(t1 - t0, minW), fullW);
    let c = (t0 + t1) / 2;
    t0 = c - w / 2; t1 = c + w / 2;
    if (t0 < tMin) { t0 = tMin; t1 = tMin + w; }
    if (t1 > tMax) { t1 = tMax; t0 = tMax - w; }
    return [t0, t1];
  }

  function mode(w) {
    const r = $("res").value;
    return r === "auto" ? (w / DAY <= AUTO_15MIN_DAYS ? "15min" : "daily") : r;
  }

  function yRange(t0, t1, m) {
    let lo = Infinity, hi = -Infinity;
    const a = new Date(t0).toISOString().slice(0, 16).replace("T", " ");
    const b = new Date(t1).toISOString().slice(0, 16).replace("T", " ");
    D.stands.forEach((s) => {
      if (hidden.has(s.key)) return;
      if (m === "15min") {
        for (let i = 0; i < X15.length; i++) {
          if (X15[i] < a || X15[i] > b) continue;
          const v = s.vod15[i];
          if (v != null) { if (v < lo) lo = v; if (v > hi) hi = v; }
        }
      } else {
        s.daily.date.forEach((d, j) => {
          const x = d + " 12:00", v = s.daily.mean[j], c = s.daily.ci[j] || 0;
          if (x < a || x > b || v == null) return;
          if (v - c < lo) lo = v - c; if (v + c > hi) hi = v + c;
        });
      }
    });
    if (!isFinite(lo)) return null;
    const pad = Math.max((hi - lo) * 0.08, 0.005);
    return [lo - pad, hi + pad];
  }

  function apply(t0, t1, { fromChart = false } = {}) {
    [t0, t1] = clampView(t0, t1);
    view = [t0, t1];
    const w = t1 - t0, m = mode(w);
    const vis15 = [], visD = [], visBand = [], op = [], hov = [], ids15 = [], idsD = [], idsB = [];
    D.stands.forEach((s) => {
      const off = hidden.has(s.key);
      ids15.push(idx[s.key].raw); vis15.push(!off && m === "15min");
      idsD.push(idx[s.key].mean); visD.push(!off); op.push(m === "15min" ? 0.35 : 1);
      hov.push(m === "15min" ? "skip" : "all");
      idsB.push(idx[s.key].band); visBand.push(!off && m === "daily");
    });
    applying = true;
    const gd = $("chart");
    if (m === "15min") {
      const a = new Date(t0 - w).toISOString().slice(0, 16).replace("T", " ");
      const b = new Date(t1 + w).toISOString().slice(0, 16).replace("T", " ");
      let i0 = X15.findIndex((x) => x >= a); if (i0 < 0) i0 = X15.length;
      let i1 = X15.findIndex((x) => x > b); if (i1 < 0) i1 = X15.length;
      Plotly.restyle(gd, { x: D.stands.map(() => X15.slice(i0, i1)),
        y: D.stands.map((s) => s.vod15.slice(i0, i1)), visible: vis15 }, ids15);
    } else {
      Plotly.restyle(gd, { visible: vis15 }, ids15);
    }
    Plotly.restyle(gd, { visible: visD, opacity: op, hoverinfo: hov }, idsD);
    Plotly.restyle(gd, { visible: visBand }, idsB);
    const upd = { "xaxis.range": [new Date(t0).toISOString(), new Date(t1).toISOString()].map((s) => s.slice(0, 19).replace("T", " ")) };
    const yr = yRange(t0, t1, m); if (yr) upd["yaxis.range"] = yr;
    Plotly.relayout(gd, upd).then(() => { applying = false; });
    const hash = w >= fullW * 0.98 ? " " : `#from=${fmtDate(t0)}&days=${+(w / DAY).toFixed(2)}`;
    history.replaceState(null, "", hash === " " ? location.pathname : hash);
    $("zoom").value = wToDial(w);
    $("zoom-out").textContent = windowLabel(w);
    document.querySelectorAll(".presets button").forEach((b) => {
      const d = +b.dataset.days;
      b.classList.toggle("on", d === 0 ? w >= fullW * 0.98 : Math.abs(w - d * DAY) < DAY * 0.02);
    });
    $("res-note").textContent = m === "15min"
      ? "Showing 15-minute means (thin lines); daily means are faded behind. Satellite geometry repeats daily, so short wiggles are partly geometry, not trees."
      : "Showing daily means with 95 % confidence bands. Zoom in to " + AUTO_15MIN_DAYS + " days or less (Auto) to see the 15-minute data.";
  }

  function toggleStand(key, card) {
    if (hidden.has(key)) hidden.delete(key); else hidden.add(key);
    if (card) card.setAttribute("aria-pressed", String(!hidden.has(key)));
    else {
      const i = D.stands.findIndex((s) => s.key === key);
      const c = $("cards").children[i];
      if (c) { c.setAttribute("aria-pressed", String(!hidden.has(key))); c.style.opacity = hidden.has(key) ? 0.45 : 1; }
    }
    if (card) card.style.opacity = hidden.has(key) ? 0.45 : 1;
    apply(...view);
  }

  function wire() {
    const gd = $("chart");
    $("zoom").addEventListener("input", (e) => {
      const w = dialToW(+e.target.value), c = (view[0] + view[1]) / 2;
      apply(c - w / 2, c + w / 2);
    });
    document.querySelectorAll(".presets button").forEach((b) => b.addEventListener("click", () => {
      const d = +b.dataset.days;
      if (!d) return apply(tMin, tMax);
      const c = (view[0] + view[1]) / 2;
      apply(c - (d * DAY) / 2, c + (d * DAY) / 2);
    }));
    $("jump").addEventListener("change", (e) => {
      if (!e.target.value) return;
      const t = toMs(e.target.value);
      const w = view[1] - view[0];
      if (w <= 3 * DAY) apply(t, t + DAY); else apply(t + DAY / 2 - w / 2, t + DAY / 2 + w / 2);
    });
    $("res").addEventListener("change", () => apply(...view));
    gd.on("plotly_relayout", (ev) => {
      if (applying) return;
      let a = ev["xaxis.range[0]"], b = ev["xaxis.range[1]"];
      if (ev["xaxis.range"]) [a, b] = ev["xaxis.range"];
      if (ev["xaxis.autorange"]) { apply(tMin, tMax); return; }
      if (a && b) apply(toMs(a), toMs(b), { fromChart: true });
    });
    gd.on("plotly_legendclick", (ev) => {
      const t = ev.data[ev.curveNumber];
      const s = D.stands.find((x) => x.key === t.legendgroup);
      if (s) toggleStand(s.key);
      return false;
    });
    gd.on("plotly_legenddoubleclick", () => false);
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", draw);
  }

  function draw() {
    const C = colors();
    cards(C);
    Plotly.react($("chart"), traces(C), layout(C), { responsive: true, displaylogo: false,
      modeBarButtonsToRemove: ["select2d", "lasso2d", "autoScale2d"], toImageButtonOptions: { filename: "Me4_VOD" } })
      .then(() => apply(...(view[1] ? view : [tMin, tMax])));
  }

  async function init() {
    try {
      const r = await fetch("data/vod.json", { cache: "no-cache" });
      D = await r.json();
    } catch (e) {
      $("updated").textContent = "Could not load data/vod.json.";
      return;
    }
    X15 = build15();
    const days = D.stands.flatMap((s) => s.daily.date);
    tMin = Math.min(toMs(X15[0]), ...days.map(toMs));
    tMax = Math.max(toMs(X15[X15.length - 1]), ...days.map((d) => toMs(d) + DAY));
    fullW = tMax - tMin;
    $("jump").min = fmtDate(tMin); $("jump").max = fmtDate(tMax - DAY);
    const last = D.stands.map((s) => s.summary.last).sort().pop();
    const upd = new Date(D.generated).toLocaleDateString("en-CA", { timeZone: D.tz || "America/Los_Angeles" });
    $("updated").textContent = `Data ${fmtDate(tMin)} to ${last} · updated ${upd} · times in Pacific time`;
    // shareable view: #from=YYYY-MM-DD&days=N
    const h = new URLSearchParams(location.hash.slice(1));
    if (h.get("from")) {
      const t = toMs(h.get("from")), n = Math.max(+h.get("days") || 1, 1);
      if (!isNaN(t)) view = [t, t + n * DAY];
    }
    draw();
    wire();
  }

  if (window.Plotly) init(); else window.addEventListener("load", init);
})();
