#!/usr/bin/env python3
"""
gnss_weekly_report.py - the weekly analysis chain and its report, for one site.

Runs, for every forest receiver in the metadata CSV that has VOD data:
  1. time series (gnss_vod_timeseries.py): exact 1 h, and 15 min with
     elevation >= 20 deg and the sky mask
  2. diurnal analyses on the masked series (gnss_vod_diurnal.py)
  3. season figures, daily means and sky-mask figures (gnss_weekly.py season)
  4. regressions of daily mean VOD between stands (gnss_vod_regression.py)
  5. hemi-plots of mean VOD per sky cell over the record (gnss_figures.py hemi)
  6. daily VOD against PhenoCam greenness for the site (gnss_phenocam.py)
  7. daily VOD against the flux tower (air temperature, VPD, ET) and soil
     moisture, and the frozen-canopy morning dips (gnss_tower.py)
then writes one self-contained HTML report (figures embedded), overwritten on
every run:  <vod dir>/<site>/report/<site>_weekly_report.html

Stands come from the metadata `notes` column (the tree group each forest
receiver looks at). A tree group seen by one unit (e.g. H, I) is analysed
under that receiver's name. A tree group seen by several successive units
(e.g. Flox trees: Reach-07 -> ReachS-Me4 -> MD) is joined into ONE record,
named after the first word of the group (e.g. "flox"), so all its units share
one sky mask and one per-cell baseline (--receiver flox=Reach-07,ReachS-Me4,MD
in the analysis scripts). Analysed unit by unit, each unit got its own mask
and baseline, and the level jumped at every swap. Hemi-plots stay per unit.

Pulling and preprocessing are done before this by run_weekly.sh, which passes
its log with --run-log so the report can say what was pulled and processed.

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_weekly_report.py --metadata Me4_Metadata.csv
    python Python/py_source/gnss_weekly_report.py --metadata Me4_Metadata.csv --report-only
"""
from __future__ import annotations

import argparse
import base64
import html
import logging
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger("gnss_weekly_report")
SRC = Path(__file__).resolve().parent
TAG = "record_15min_elev20_masked"
MASK_RE = re.compile(r"(\S+) sky mask: gap peak (-?[\d.]+) dB, sigma ([\d.]+) dB, threshold "
                     r"(-?[\d.]+) dB -> (\d+) of (\d+) cells, ([\d.]+) % of observations dropped")


# --------------------------------------------------------------------------
# Stands from the metadata
# --------------------------------------------------------------------------

def load_stands(metadata: list[Path], site: str, vod: Path) -> list[dict]:
    """Forest tree groups with VOD data. Each entry: name (the notes text),
    stand (display name from the optional `stand` column, e.g. "Stand 1"),
    key (name used in the analysis outputs), spec (--receiver value), units
    (receivers in start-date order), label, desc (tree group and units),
    unit_labels {rx: label} for the per-unit hemi-plots. Ordered by the
    stand column when present, else single-unit stands first."""
    md = pd.concat([pd.read_csv(p, dtype=str, keep_default_na=False) for p in metadata])
    md = md[(md["site"] == site) & md["forest"].str.upper().eq("TRUE")]
    md = md.sort_values("start_date")
    has = {rx for rx in md["receiver"] if any((vod / site / rx).glob("*_vod_anom_*.parquet"))}
    stands = []
    for note, g in md.groupby("notes", sort=False):
        units = [rx for rx in dict.fromkeys(g["receiver"]) if rx in has]
        if not units:
            continue
        stand = next((v for v in g.get("stand", pd.Series(dtype=str)) if v), "")
        desc = f"{note} ({' → '.join(units)})" if len(units) > 1 else f"{note} ({units[0]})"
        label = f"{stand}: {desc}" if stand else desc
        if len(units) == 1:
            rx = units[0]
            stands.append(dict(name=note, stand=stand or rx, key=rx, spec=rx, units=units, label=label,
                               desc=desc, unit_labels={rx: label}))
        else:
            key = re.sub(r"[^a-z0-9]", "", str(note).split()[0].lower()) or "group"
            pre = f"{stand}: " if stand else ""
            stands.append(dict(name=note, stand=stand or note, key=key, spec=f"{key}={','.join(units)}",
                               units=units, label=label, desc=desc,
                               unit_labels={rx: f"{pre}{note} ({rx})" for rx in units}))
    if all(s["stand"].startswith("Stand ") for s in stands):
        return sorted(stands, key=lambda s: s["stand"])
    return sorted(stands, key=lambda s: len(s["units"]) > 1)


# --------------------------------------------------------------------------
# Running the analysis scripts
# --------------------------------------------------------------------------

def run(script: str, args: list[str]) -> str:
    cmd = [sys.executable, str(SRC / script), *args]
    log.info("RUN %s %s", script, " ".join(args[:6]) + (" ..." if len(args) > 6 else ""))
    p = subprocess.run(cmd, capture_output=True, text=True)
    out = p.stdout + p.stderr
    for line in out.splitlines():
        log.info("    %s", line)
    if p.returncode:
        log.error("%s exited %d", script, p.returncode)
    return out


def name_args(labels: dict[str, str]) -> list[str]:
    return [a for rx, lab in labels.items() for a in ("--name", f"{rx}={lab}")]


def rx_args(units: list[str]) -> list[str]:
    return [a for rx in units for a in ("--receiver", rx)]


def analyses(site: str, vod: Path, stands: list[dict]) -> dict:
    keys = [s["key"] for s in stands]
    specs = [s["spec"] for s in stands]
    labels = {s["key"]: s["label"] for s in stands}
    lab = name_args(labels)
    base = vod / site
    common = ["--site", site, "--vod-dir", str(vod)]

    run("gnss_vod_timeseries.py", [*common, *rx_args(specs)])
    run("gnss_vod_timeseries.py", [*common, *rx_args(specs), "--min-elev", "20",
                                   "--sky-mask", "auto", "--freq", "15min"])
    run("gnss_vod_diurnal.py", [*common, *rx_args(keys), *lab, "--tag", TAG,
                                "--out-dir", str(base / "timeseries" / f"diurnal_{TAG}")])
    out = run("gnss_weekly.py", ["season", *common, *rx_args(specs), *lab,
                                 "--out-dir", str(base / "season")])
    masks = [m.groups() for m in MASK_RE.finditer(out)]

    # regressions: every stand against every earlier stand
    daily = base / "season" / f"{site}_VOD1_season_daily.csv"
    pairs = [f"{b['key']}={a['key']}" for i, b in enumerate(stands) for a in stands[:i]]
    if pairs:
        reg = ["--daily", str(daily), *[a for p in pairs for a in ("--pair", p)], *lab]
        run("gnss_vod_regression.py", [*reg, "--site", site, "--out-dir", str(base / "regression")])

    # PhenoCam greenness (downloads the site's latest daily products)
    run("gnss_phenocam.py", [*common, *lab])

    # flux tower and soil moisture (Box SiteData/<site>/, newest files)
    run("gnss_tower.py", [*common, *lab])

    # hemi-plots per unit over the whole record with data
    allrx = [rx for s in stands for rx in s["units"]]
    dates = pd.read_csv(daily, usecols=["date"])["date"]
    start, end = dates.min(), dates.max()
    run("gnss_figures.py", ["hemi", *common, *rx_args(allrx),
                            *name_args({k: v for s in stands for k, v in s["unit_labels"].items()}),
                            "--start", start, "--end", end, "--dpi", "150"])
    hemi = base / "figures" / f"{site}_{''.join(allrx)}_VOD1_{start.replace('-', '')}-{end.replace('-', '')}.png"
    return dict(masks=masks, hemi=hemi, labels=labels)


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

CSS = """
body{font:15px/1.5 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1d1d1f;
     max-width:1100px;margin:32px auto;padding:0 20px}
h1{font-size:26px;margin-bottom:4px} h2{font-size:20px;margin-top:36px;border-bottom:1px solid #ddd;
padding-bottom:4px} .meta{color:#666;margin-top:0}
table{border-collapse:collapse;margin:10px 0 16px;font-size:13.5px}
th,td{border:1px solid #ddd;padding:4px 9px;text-align:right} th{background:#f5f5f7}
td:first-child,th:first-child{text-align:left} img{max-width:100%;margin:8px 0 18px;border:1px solid #eee}
.note{color:#555;font-size:13.5px} code{background:#f2f2f4;padding:1px 4px;border-radius:3px}
.warn{background:#fff6e5;border-left:4px solid #f0a020;padding:8px 12px}
"""


def img(path: Path, alt: str) -> str:
    if not path.exists():
        return f'<p class="note">Figure missing: <code>{html.escape(path.name)}</code></p>'
    b64 = base64.b64encode(path.read_bytes()).decode()
    return f'<img alt="{html.escape(alt)}" src="data:image/png;base64,{b64}">'


def table(df: pd.DataFrame) -> str:
    return df.to_html(index=False, border=0, na_rep="", escape=True)


def tower_section(site: str, base: Path, labels: dict, order: list) -> str:
    """Flux tower and soil moisture section (outputs of gnss_tower.py)."""
    d = base / "tower"
    H = ["<h2>VOD, flux tower and soil moisture</h2><p class='note'>Tower: half-hourly air "
         "temperature, VPD (daytime mean, SW<sub>in</sub> &gt; 10 W m<sup>-2</sup>) and ET (daily "
         "total; ET and FH2O are the same flux in two units, ET = 0.0648 &times; FH2O, so gaps in ET "
         "are filled from FH2O). Soil: sub-canopy SoilVue profiles (3 probes), layers 0&ndash;10, "
         "20&ndash;40 and 50&ndash;100 cm. Times in local standard time (UTC&minus;8). Daily VOD "
         "leaves out frozen-canopy values (air below 0 &deg;C in the previous 2 h); days without tower "
         "temperature get no daily VOD. 'No spikes' = daily values without the common-mode spike days; "
         "'day-to-day' = departures of both series from their 15-day running median (the seasonal "
         "cycle removed). p uses the lag-1 effective sample size.</p>",
         "<div class='warn'><b>What the tower and soil data show</b> (interpretation written 11 Dec 2026 "
         "from tower data to 8 Nov 2026; revisit when newer tower data arrive)."
         "<ul>"
         "<li><b>Clear: canopy freezing.</b> On nights below about &minus;1 &deg;C VOD drops 0.1&ndash;0.27 "
         "within 2&ndash;3 h of air reaching 0 &deg;C and recovers about 1 h after thaw. The drop goes below "
         "the previous afternoon's level, so liquid water <i>inside</i> needles and twigs is freezing; frost "
         "(surface ice) alone would not do this.</li>"
         "<li><b>Clear: rain water on the canopy.</b> After a wetting event VOD rises by up to about 0.24 within "
         "hours and is mostly gone within 1&ndash;2 days, while the air dries: intercepted water evaporating.</li>"
         "<li><b>Not detected: dew.</b> Nights near saturation show no overnight VOD rise beyond the "
         "night-to-night noise (about 0.01).</li>"
         "<li><b>Not detected: a sub-daily water-status signal.</b> On dry days the midday VOD drop does not "
         "deepen with VPD, as it would if needle water content followed daily water stress.</li>"
         "<li><b>Unexplained.</b> Day to day, VOD is lower on high-VPD days and higher when surface soil wets. "
         "Both fit canopy surface wetness (humid days are also the misty or lightly rainy days) and are "
         "not shown to be tree water status. Across the season VOD follows ET and deep soil water, but these "
         "share the seasonal cycle with air temperature and autumn needle shed, so they are not evidence "
         "of a cause.</li>"
         "<li><b>Open: a slower canopy signal.</b> VOD follows PhenoCam greenness (GCC) at the 15-day scale "
         "(see the PhenoCam section), which points to a seasonal canopy signal that may include water status "
         "as well as needle phenology and biomass. The hourly-to-daily micrometeorology above does not "
         "resolve it. Separating these needs sap flow or needle water potential, needle-fall data and a "
         "rain gauge.</li>"
         "</ul></div>"]
    f = d / f"{site}_VOD1_tower_freeze.csv"
    if f.exists():
        t = pd.read_csv(f).rename(columns={"night_min_TA_C": "Night min air temp (°C)",
                                           "nights": "Nights", "all": "Mean of stands"})
        t = t.rename(columns={k: labels.get(k, k).split(":")[0] for k in order})
        H.append("<h3>Frozen canopy: morning (03&ndash;08 h) minus afternoon (13&ndash;19 h) VOD1, "
                 "by the night's minimum air temperature</h3>" + table(t.round(3)))
    H.append(img(d / f"{site}_VOD1_tower_freeze.png", "Composite of freezing nights"))
    f = d / f"{site}_VOD1_tower_correlation.csv"
    if f.exists():
        c = pd.read_csv(f)
        dn = {"VPD_day": "VPD daytime", "ET": "ET", "VWC_0_10": "Soil water 0-10 cm",
              "VWC_20_40": "Soil water 20-40 cm", "VWC_50_100": "Soil water 50-100 cm",
              "TA": "Air temperature"}
        c = c.assign(Stand=c["stand"].map(lambda k: labels.get(k, k).split(":")[0]),
                     Driver=c["driver"].map(dn),
                     cell=c.apply(lambda r: f"{r['r']:+.2f} (p {r['p_eff']:.3f}, n_eff {r['n_eff']:.0f})"
                                  if pd.notna(r.get("r")) else "", axis=1))
        for kind in ["no spikes", "day-to-day", "pre-dawn, no spikes"]:
            t = c[c["series"] == kind].pivot_table(index="Driver", columns="Stand", values="cell",
                                                   aggfunc="first", sort=False)
            if not t.empty:
                t.columns.name = None
                H.append(f"<h3>Pearson r, VOD1 vs tower and soil: {kind}</h3>" + table(t.reset_index()))
    # surface water and water-status tests
    f = d / f"{site}_VOD1_tower_wetting.csv"
    if f.exists():
        w = pd.read_csv(f)
        if len(w):
            w = w.rename(columns={"onset": "Onset", "soil_jump": "0-10 cm jump (m³/m³)", "peak": "Peak",
                                  "peak_h": "Peak at (h)", "more_rain_within_6d": "More rain within 6 d",
                                  **{c: f"{c[1:]} h" for c in w.columns if c.startswith("h") and c[1:].isdigit()}})
            H.append("<h3>Wetting (rain) events: VOD1 minus each stand's 48 h pre-event mean, mean of "
                     "stands</h3><p class='note'>Events are marked by a rise in 0&ndash;10 cm soil water "
                     "(no rain gauge, so onset times are approximate); only events of +0.01 m³/m³ or more are "
                     "shown. Events with more rain within 6 days cannot show the decay.</p>" + table(w.round(3)))
    H.append(img(d / f"{site}_VOD1_tower_wetting.png", "VOD after wetting events"))
    f = d / f"{site}_VOD1_tower_dew.csv"
    if f.exists():
        t = pd.read_csv(f).rename(columns={"night_max_RH": "Night's highest RH (%)", "nights": "Nights",
                                           "overnight": "Overnight (04-07 h minus 20-23 h)",
                                           "morning": "Morning (10-14 h minus 04-07 h)"})
        st = pd.read_csv(d / f"{site}_VOD1_tower_dew_stats.csv", index_col=0)["value"]
        H.append("<h3>Dew: VOD1 change by the night's highest relative humidity (mean of stands)</h3>"
                 "<p class='note'>Nights at or below 0.5 &deg;C and nights within 36 h of any wetting event "
                 f"are left out. Dew-likely nights vs the rest: Mann&ndash;Whitney p = {st['p_overnight']:.2f} "
                 f"overnight, {st['p_morning']:.2f} morning; night-to-night SD {st['sd_other']:.3f}.</p>"
                 + table(t.round(4)))
    f = d / f"{site}_VOD1_tower_midday.csv"
    if f.exists():
        t = pd.read_csv(f)
        t = t.rename(columns={"midday_VPD_kPa": "Midday VPD (kPa)", "days": "Days", "mean": "Mean of stands",
                              **{k: labels.get(k, k).split(":")[0] for k in order}})
        rho = pd.read_csv(d / f"{site}_VOD1_tower_midday_rho.csv")
        rtxt = ", ".join(f"{labels.get(r.stand, r.stand).split(':')[0] if r.stand != 'mean' else 'mean'} "
                         f"&rho; {r.rho:+.2f} (p {r.p:.3f})" for r in rho.itertuples())
        H.append("<h3>Water status: midday (12&ndash;16 h) minus pre-dawn (03&ndash;06 h) VOD1 on dry days, "
                 "by midday VPD</h3><p class='note'>Days with RH below 95 % throughout and no frozen values. A "
                 "water-status signal would make this more negative as VPD rises. Spearman with VPD: "
                 f"{rtxt}.</p>" + table(t.round(4)))
    H.append(img(d / f"{site}_VOD1_tower_timeseries.png", "VOD, air temperature, VPD, ET and soil water"))
    H.append(img(d / f"{site}_VOD1_tower_scatter.png", "Scatter of daily VOD against tower and soil"))
    H.append(img(d / f"{site}_VOD1_tower_scatter_departures.png",
                 "Scatter of day-to-day departures of VOD against tower and soil"))
    return "\n".join(H)


def run_summary(run_log: Path | None) -> str:
    """What the shell part of the weekly run did: pulled, processed, failed."""
    if not run_log or not run_log.exists():
        return '<p class="note">No run log given: pull and preprocessing not summarised.</p>'
    text = run_log.read_text(errors="replace")
    rows = []
    for m in re.finditer(r"STEP pull (?!retry)(\S+) start.*?(?=STEP exit)", text, re.S):
        d = re.search(r"downloaded\s+(\d+) of (\d+) queued \(([\d.]+) GB\)", m.group(0))
        err = re.search(r"(ERROR.*)", m.group(0))
        rows.append(dict(Receiver=m.group(1),
                         **({"Files downloaded": f"{d.group(1)} of {d.group(2)}", "GB": d.group(3)}
                            if d else {"Files downloaded": "no summary", "GB": ""}),
                         Problem=(err.group(1)[:120] if err else "")))
    out = ""
    if rows:
        out += "<h3>Pull (network receivers)</h3>" + table(pd.DataFrame(rows))
    proc = re.search(r"processed (\d+), failed (\d+), already done (\d+)", text)
    held = re.search(r"(\d+) file\(s\) held back", text)
    fails = re.findall(r"ERROR\s+\[\d+/\d+\] (\S+ \S+) FAILED: (.*)", text)
    if proc:
        out += (f"<p>Preprocessing: {proc.group(1)} new file(s) processed, {proc.group(2)} failed, "
                f"{proc.group(3)} already done."
                + (f" {held.group(1)} file(s) held back until their orbit files are published;"
                   " the next run picks them up." if held else "") + "</p>")
    if fails:
        out += "<ul>" + "".join(f"<li><code>{html.escape(f)}</code>: {html.escape(e)}</li>"
                                for f, e in fails) + "</ul>"
    pairs = re.findall(r"paired with (\S+)\s+(\S+): (\d+)/(\d+) days \((\d+) new\)", text)
    if pairs:
        out += f"<p>VOD pairing: {sum(int(p[4]) for p in pairs)} new day(s) paired.</p>"
    return out or '<p class="note">The run log had no pull or preprocessing summary.</p>'


def build_report(site: str, vod: Path, stands, res: dict, run_log, out: Path) -> None:
    base = vod / site
    labels = res["labels"]
    daily = pd.read_csv(base / "season" / f"{site}_VOD1_season_daily.csv")
    proc = daily[daily["series"] == "processed"].dropna(subset=["mean"])
    order = [s["key"] for s in stands]
    joined = [s for s in stands if len(s["units"]) > 1]

    # coverage and season means (t-based 95 % CI across days, as in the season figure)
    from scipy.stats import t as t_dist
    cov = []
    for rx in order:
        v = proc[proc["receiver"] == rx]
        if v.empty:
            continue
        n = len(v)
        ci = t_dist.ppf(0.975, max(n - 1, 1)) * v["mean"].std() / np.sqrt(n)
        cov.append({"Stand (unit)": labels[rx], "First day": v["date"].min(), "Last day": v["date"].max(),
                    "Days with VOD": n, "Season mean VOD1": f"{v['mean'].mean():.3f} ± {ci:.3f}"})
    proc = proc.assign(month=proc["date"].str[:7])
    monthly = proc.pivot_table(index="month", columns="receiver", values="mean", aggfunc="mean")
    monthly = monthly[[rx for rx in order if rx in monthly]].round(3).reset_index()
    monthly.columns = ["Month"] + [labels[c] for c in monthly.columns[1:]]
    last_day = proc["date"].max()

    # shared signal: correlation of daily means between all units
    wide = proc.pivot_table(index="date", columns="receiver", values="mean")
    corr = wide.corr(min_periods=10)

    # diurnal: midday - predawn by month and unit, from the weekly summaries
    dsum = []
    f = base / "timeseries" / f"diurnal_{TAG}" / f"{site}_VOD1_weekly_summary.csv"
    if f.exists():
        dsum.append(pd.read_csv(f))
    diurnal_tbl = None
    if dsum:
        w = pd.concat(dsum)
        w = w[w["days"] >= 3].assign(month=lambda d: d["week_start"].str[:7])
        g = w.groupby(["month", "receiver"]).agg(med=("delta_vod", "median"), n=("delta_vod", "size"),
                                                 sig=("p_value", lambda p: int((p < 0.05).sum())))
        g["cell"] = g.apply(lambda r: f"{r['med']:+.3f} ({int(r['sig'])}/{int(r['n'])})", axis=1)
        diurnal_tbl = g["cell"].unstack("receiver")
        diurnal_tbl = diurnal_tbl[[rx for rx in order if rx in diurnal_tbl]].reset_index()
        diurnal_tbl.columns = ["Month"] + [labels[c] for c in diurnal_tbl.columns[1:]]

    # regression table
    reg_f = base / "regression" / f"{site}_VOD1_regression.csv"
    reg_tbl = None
    if reg_f.exists():
        r = pd.read_csv(reg_f)
        r = r[r["fit"] != "pooled"].copy() if (r["fit"] != "pooled").any() else r
        reg_tbl = pd.DataFrame({
            "Y vs X": r["y"].map(lambda k: labels.get(k, k)) + " vs " + r["x"].map(lambda k: labels.get(k, k)), "Days": r["n"],
            "Dates": r["first"].astype(str).str[5:] + " to " + r["last"].astype(str).str[5:],
            "R²": r["r2"].round(2), "OLS slope ± SE": r.apply(
                lambda x: f"{x['slope']:.2f} ± {x['slope_se']:.2f}", axis=1),
            "Intercept": r["intercept"].round(2), "RMA slope": r["rma_slope"].round(2),
            "Spearman ρ": r["spearman"].round(2)})

    # sky-mask table (from the season runs' output)
    mask_tbl = pd.DataFrame([{"Stand (unit)": labels.get(m[0], m[0]), "Gap peak (dB)": float(m[1]),
                              "σ (dB)": float(m[2]), "Threshold (dB)": float(m[3]),
                              "Cells dropped": f"{int(m[4]):,} of {int(m[5]):,}",
                              "Observations dropped": f"{float(m[6]):.1f} %"} for m in res["masks"]])

    now = datetime.now()
    H = [f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{site} GNSS-VOD weekly report"
         f"</title><style>{CSS}</style></head><body>",
         f"<h1>{site} GNSS-VOD weekly report</h1>",
         f"<p class='meta'>Generated {now:%Y-%m-%d %H:%M} · data through {last_day} · "
         "overwritten every week by <code>run_weekly.sh</code></p>",
         "<p class='note'>All VOD here is VOD1 with elevation ≥ 20° and the canopy-gap sky mask on, "
         "unless a section says otherwise. Stands and the receivers that view them come from "
         "the metadata CSV. This report is generated automatically and gives numbers, not "
         "interpretation.</p>",
         *[f"<p class='note'>{html.escape(s['name'])}: units {html.escape(' → '.join(s['units']))} "
           "are joined into one record with one sky mask and one per-cell baseline, so a change "
           "of unit does not shift the level; swaps are dotted lines in the seasonal figure. "
           "A unit mounted at a different spot can still differ slightly.</p>" for s in joined],
         "<h2>This week's run</h2>", run_summary(run_log),
         "<h2>Coverage and season means</h2>", table(pd.DataFrame(cov)),
         "<h3>Monthly mean VOD1</h3>", table(monthly)]
    if len(wide.columns) > 1:
        lo, hi = np.nanmin(corr.where(~np.eye(len(corr), dtype=bool)).values), \
            np.nanmax(corr.where(~np.eye(len(corr), dtype=bool)).values)
        H.append(f"<p>Daily mean VOD1 correlates at {lo:.2f} to {hi:.2f} between units with "
                 "overlapping days: day-to-day changes are largely shared across the site.</p>")

    H.append("<h2>Seasonal trends</h2>")
    H.append(img(base / "season" / f"{site}_VOD1_season.png", "Daily mean VOD1 with 95 % CI"))

    H.append("<h2>Diurnal cycles</h2><p class='note'>Midday (12:00–14:00) minus predawn "
             "(04:00–06:00), local time, from the 15-minute masked series: median of weekly "
             "values per month, with (weeks with p &lt; 0.05 / weeks with ≥ 3 days).</p>")
    if diurnal_tbl is not None:
        H.append(table(diurnal_tbl))
    H.append(img(base / "timeseries" / f"diurnal_{TAG}" /
                 f"{site}_VOD1_diurnal_month_overview.png", "Median diurnal cycle per month"))

    H.append("<h2>Regression between stands</h2><p class='note'>Daily mean processed VOD1 on "
             "days both have data; joined tree groups as one record. RMA = reduced major axis.</p>")
    if reg_tbl is not None:
        H.append(table(reg_tbl))
    H.append(img(base / "regression" / f"{site}_VOD1_regression.png", "Regression scatter"))

    pc_f = base / "phenocam" / f"{site}_VOD1_phenocam_correlation.csv"
    H.append("<h2>VOD and PhenoCam greenness</h2><p class='note'>PhenoCam "
             f"<a href='https://phenocam.nau.edu/webcam/sites/{site.lower()}/'>{site.lower()}</a>, "
             "evergreen needleleaf ROI: GCC90 (90th percentile of G/(R+G+B), the standard greenness "
             "index) and camera NDVI (uncalibrated). Days when all stands jump together (common-mode "
             "VOD spikes: wet canopy, rain or snow) are dropped; '15-day median' and '15-day mean' = "
             "15-day running median and running mean of the spike-free series, the seasonal-scale "
             "relation. p uses an effective sample size: "
             "lag-1 autocorrelation for daily series, number of non-overlapping 15-day windows for "
             "the medians.</p>")
    if pc_f.exists():
        c = pd.read_csv(pc_f)
        c = c[c["series"].isin(["no spikes", "15-day median", "15-day mean"])]
        c = c.assign(Stand=c["stand"].map(lambda k: labels.get(k, k)),
                     Series=c["series"] + ", " + c["period"],
                     cell=c.apply(lambda r: f"{r['r']:+.2f} (p {r['p_eff']:.3f}, n_eff {r['n_eff']:.0f})"
                                  if pd.notna(r.get("r")) else "", axis=1))
        for pcname in ["GCC90", "NDVI"]:
            t = c[c["phenocam"] == pcname].pivot_table(index="Series", columns="Stand", values="cell",
                                                       aggfunc="first", sort=False)
            if not t.empty:
                t = t[[labels[k] for k in order if labels[k] in t]]
                t.columns.name = None
                t = t.reset_index()
                H.append(f"<h3>Pearson r, VOD1 vs {pcname}</h3>" + table(t))
    H.append(img(base / "phenocam" / f"{site}_VOD1_phenocam.png", "VOD and PhenoCam greenness"))

    H.append(tower_section(site, base, labels, order))

    H.append("<h2>Hemi-plots</h2><p class='note'>Mean VOD1 per sky cell over each unit's record "
             "(cells with more than 40 observations), sky mask not applied: canopy gaps show as "
             "dark, low-VOD cells.</p>")
    H.append(img(res["hemi"], "Hemi-plots of mean VOD per sky cell"))

    H.append("<h2>Sky masking</h2><p class='note'>Per stand (joined tree groups as one record), over the whole record: mean dSNR "
             "(forest − tower) per 1° sky cell; the open-sky peak of the histogram (mode between "
             "−4 and +4 dB) and its noise σ from the cells above it; cells above peak − 2σ are "
             "canopy gaps and dropped from every analysis.</p>")
    if not mask_tbl.empty:
        H.append(table(mask_tbl))
    for rx in order:
        H.append(img(base / "skymask" / f"{site}_{rx}_VOD1_skymask.png", f"Sky mask {rx}"))

    H.append("<h2>Files</h2><p class='note'>All outputs: Box <code>Project_MetoliusGNSS/VOD/Data/"
             f"GNSS/vod/{site}/</code> (copy in <code>~/gnss_staging/vod/{site}/</code>).</p>")
    H.append("</body></html>")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text("\n".join(H), encoding="utf-8")
    tmp.replace(out)
    log.info("wrote %s (%.1f MB)", out, out.stat().st_size / 1e6)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--metadata", type=Path, action="append", required=True)
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--vod-dir", default="~/gnss_staging/vod")
    ap.add_argument("--run-log", type=Path, help="log of run_weekly.sh, summarised in the report")
    ap.add_argument("--report-only", action="store_true",
                    help="skip the analyses; rebuild the report from existing outputs")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    vod = Path(args.vod_dir).expanduser()
    stands = load_stands(args.metadata, args.site, vod)
    for s in stands:
        log.info("stand %-18s %-8s units %s", s["name"], s["key"], ", ".join(s["units"]))
    if not stands:
        log.error("no forest receiver with VOD data in %s", vod / args.site)
        return 1
    if args.report_only:
        allrx = [rx for s in stands for rx in s["units"]]
        hemis = sorted((vod / args.site / "figures").glob(f"{args.site}_{''.join(allrx)}_VOD1_*.png"))
        masks = []
        if args.run_log and args.run_log.exists():
            masks = [m.groups() for m in MASK_RE.finditer(args.run_log.read_text(errors="replace"))]
        res = dict(masks=masks, labels={s["key"]: s["label"] for s in stands},
                   hemi=hemis[-1] if hemis else Path("missing.png"))
    else:
        res = analyses(args.site, vod, stands)
    out = vod / args.site / "report" / f"{args.site}_weekly_report.html"
    build_report(args.site, vod, stands, res, args.run_log, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
