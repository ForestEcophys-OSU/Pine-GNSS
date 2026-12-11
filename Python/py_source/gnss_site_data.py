#!/usr/bin/env python3
"""
gnss_site_data.py - refresh the fixed figures on the public website (docs/).

The public site shows pictures only, never data files: the VOD data are not
public. This script writes

  docs/figures/vod_12h.png     VOD1 per stand, 12-hour means (local time,
                               00-12 h and 12-24 h) with 95 % CI, unit swaps
                               and common-mode spike days marked
  docs/figures/hemi_latest.png mean VOD per sky cell over the last --hemi-days
                               days, one panel per stand (its current unit),
                               smoothed with a --hemi-smooth degree Gaussian
                               (gnss_figures.py hemi --smooth)

and updates the dates in docs/index.html (between the <!--meta--> markers) and
the ?v= tags on the image links, so browsers load the new week's pictures.

The lab-only interactive viewer (zoom dial, 15-min data) is viewer/, fed by
gnss_viewer_data.py; its data are gitignored and must not go into docs/.

Inputs (default <vod dir>/<site>/):
  timeseries/{site}_{stand}_vod_timeseries_record_15min_elev20_masked.csv
  season/{site}_VOD1_season_daily.csv
  the per-unit VOD files gnss_figures.py hemi reads
Stands and labels come from the metadata CSV, as in gnss_weekly_report.py.

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_site_data.py --metadata Me4_Metadata.csv
"""
from __future__ import annotations

import argparse
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gnss_weekly_report import load_stands  # noqa: E402

log = logging.getLogger("gnss_site_data")
TAG = "record_15min_elev20_masked"
REPO = HERE.parents[1]
# categorical slots 1-3 of the site palette (docs/assets/style.css)
COLORS = ["#257de0", "#f47230", "#00b894"]
INK, INK2, GRID = "#1f2328", "#5b636e", "#e3e5e8"
MIN_N = 24          # 15-min values a 12-hour bin needs (half of 48)


def to_season_level(v: pd.Series, season: pd.Series, tz: str) -> pd.Series:
    """Put a 15-min series (UTC index) on the level of the season daily series.

    gnss_vod_timeseries.py adds back the mean of all kept observations; the
    season (gnss_weekly.py, used in the report) adds back the mean of the kept
    cells' baselines. Same anomalies, a different constant (0.04-0.13 VOD at
    Me4, day-to-day spread of the difference ~0.004), so shift by the mean
    daily difference over the days both have."""
    loc = v.index.tz_convert(tz)
    d = v.groupby(loc.strftime("%Y-%m-%d")).mean()
    common = d.index.intersection(season.index)
    if not len(common):
        return v
    return v + float((season.loc[common] - d.loc[common]).mean())


def twelve_hour(v: pd.Series, tz: str) -> pd.DataFrame:
    """15-min VOD (UTC index) -> 12-hour local-time bins: mean, n, ci95."""
    x = v.dropna()
    x.index = x.index.tz_convert(tz).tz_localize(None)
    g = x.resample("12h", origin="start_day")
    out = pd.DataFrame({"mean": g.mean(), "sd": g.std(), "n": g.count()})
    out.loc[out["n"] < MIN_N, ["mean", "sd"]] = np.nan
    out["ci95"] = 1.96 * out["sd"] / np.sqrt(out["n"])
    return out


def spike_days(daily: pd.DataFrame) -> pd.DatetimeIndex:
    """Common-mode spike days: mean across stands of (daily VOD - 15-day running
    median) > 3 robust SD, as in gnss_phenocam.py and gnss_viewer_data.py."""
    w = daily.pivot_table(index="date", columns="receiver", values="mean")
    w.index = pd.to_datetime(w.index)
    w = w.reindex(pd.date_range(w.index.min(), w.index.max()))
    an = pd.concat([w[c] - w[c].rolling(15, center=True, min_periods=5).median() for c in w],
                   axis=1).mean(axis=1)
    mad = 1.4826 * (an - an.median()).abs().median()
    return an.index[an > 3 * mad]


def swaps(metadata: list[Path], site: str, stands: list[dict]) -> list[tuple]:
    md = pd.concat([pd.read_csv(p) for p in metadata])
    md = md[md["site"] == site]
    out = []
    for i, s in enumerate(stands):
        if len(s["units"]) > 1:
            rows = md[md["receiver"].isin(s["units"][1:])].sort_values("start_date")
            out += [(pd.Timestamp(r.start_date), r.receiver, i) for r in rows.itertuples()]
    return out


def plot_12h(bins: dict, stands: list[dict], spikes, sw, out: Path) -> None:
    plt.rcParams.update({"font.size": 10, "axes.edgecolor": GRID, "axes.labelcolor": INK2,
                         "xtick.color": INK2, "ytick.color": INK2, "font.family": "sans-serif"})
    fig, ax = plt.subplots(figsize=(12, 4.6))
    for d in spikes:
        ax.axvspan(d, d + pd.Timedelta(days=1), color="#000", alpha=0.06, lw=0, zorder=0)
    for i, s in enumerate(stands):
        b = bins.get(s["key"])
        if b is None:
            continue
        c = COLORS[i % len(COLORS)]
        mid = b.index + pd.Timedelta(hours=6)
        ax.fill_between(mid, b["mean"] - b["ci95"], b["mean"] + b["ci95"], color=c, alpha=0.25,
                        lw=0, zorder=2)
        ax.plot(mid, b["mean"], color=c, lw=1.4, zorder=3, label=s["stand"] or s["name"])
    ymax = ax.get_ylim()[1]
    for t, unit, i in sw:
        c = COLORS[i % len(COLORS)]
        ax.axvline(t, color=c, lw=1, ls=(0, (2, 2)), zorder=1)
        ax.annotate(f"→ {unit}", (t, ymax), xytext=(4, -2), textcoords="offset points",
                    color=c, fontsize=8.5, va="top")
    ax.set_ylabel("VOD1 (processed)")
    ax.grid(axis="y", color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.xaxis.set_major_locator(mdates.MonthLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %Y"))
    ax.margins(x=0.01)
    leg = ax.legend(loc="upper left", ncol=len(stands), frameon=False, bbox_to_anchor=(0, 1.1))
    for t in leg.get_texts():
        t.set_color(INK)
    fig.savefig(out, dpi=150, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def hemi(args, stands: list[dict], start: str, end: str, out: Path) -> bool:
    """Last --hemi-days days, one panel per stand, current unit of each stand."""
    cmd = [sys.executable, str(HERE / "gnss_figures.py"), "hemi", "--site", args.site,
           "--vod-dir", str(args.vod_dir), "--start", start, "--end", end, "--dpi", "130"]
    tag = ""
    if args.hemi_smooth:
        cmd += ["--smooth", f"{args.hemi_smooth:g}"]
        tag = f"_smooth{args.hemi_smooth:g}"
    rxs = []
    for s in stands:
        rx = s["units"][-1]
        rxs.append(rx)
        cmd += ["--receiver", rx, "--name", f"{rx}={s['stand'] or s['name']}"]
    with tempfile.TemporaryDirectory() as tmp:
        cmd += ["--out-dir", tmp]
        r = subprocess.run(cmd, capture_output=True, text=True)
        f = Path(tmp) / f"{args.site}_{''.join(rxs)}_VOD1_{start.replace('-', '')}-{end.replace('-', '')}{tag}.png"
        if r.returncode or not f.exists():
            log.error("hemi-plot failed:\n%s", r.stderr[-2000:])
            return False
        shutil.copy(f, out)
    return True


def update_page(page: Path, meta: str, version: str) -> None:
    s = page.read_text()
    s, n = re.subn(r"<!--meta-->.*?<!--/meta-->", f"<!--meta-->{meta}<!--/meta-->", s, flags=re.S)
    if not n:
        log.warning("no <!--meta--> markers in %s", page)
    s = re.sub(r'(src="figures/[^"?]+\.png)(\?v=[^"]*)?"', rf'\1?v={version}"', s)
    page.write_text(s)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--metadata", type=Path, action="append", required=True)
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--tz", default="America/Los_Angeles")
    ap.add_argument("--vod-dir", default="~/gnss_staging/vod")
    ap.add_argument("--hemi-days", type=int, default=30)
    ap.add_argument("--hemi-smooth", type=float, default=0.75,
                    help="Gaussian smoothing of the hemi-plots, degrees (0 = raw cells)")
    ap.add_argument("--docs", type=Path, default=REPO / "docs")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    args.vod_dir = Path(args.vod_dir).expanduser()
    base = args.vod_dir / args.site
    figs = args.docs / "figures"
    figs.mkdir(parents=True, exist_ok=True)
    stands = load_stands(args.metadata, args.site, args.vod_dir)

    daily = pd.read_csv(base / "season" / f"{args.site}_VOD1_season_daily.csv")
    daily = daily[daily["series"] == "processed"]
    bins = {}
    for s in stands:
        f = base / "timeseries" / f"{args.site}_{s['key']}_vod_timeseries_{TAG}.csv"
        if not f.exists():
            log.warning("missing %s - %s left out", f.name, s["key"])
            continue
        x = pd.read_csv(f, usecols=["Epoch_UTC", "VOD1_anom"])
        x.index = pd.to_datetime(x.pop("Epoch_UTC"), utc=True)
        season = daily[daily["receiver"] == s["key"]].set_index("date")["mean"]
        v = to_season_level(x["VOD1_anom"].sort_index(), season, args.tz)
        bins[s["key"]] = twelve_hour(v, args.tz)
    if not bins:
        log.error("no time series found in %s", base / "timeseries")
        return 1
    # one shared 12-hour index, so gaps break the lines
    idx = pd.date_range(min(b.index.min() for b in bins.values()),
                        max(b.index.max() for b in bins.values()), freq="12h")
    bins = {k: b.reindex(idx) for k, b in bins.items()}

    plot_12h(bins, stands, spike_days(daily), swaps(args.metadata, args.site, stands),
             figs / "vod_12h.png")
    log.info("wrote %s", figs / "vod_12h.png")

    first, last = daily["date"].min(), daily["date"].max()
    h_start = (pd.Timestamp(last) - pd.Timedelta(days=args.hemi_days - 1)).strftime("%Y-%m-%d")
    ok = hemi(args, stands, h_start, last, figs / "hemi_latest.png")
    if ok:
        log.info("wrote %s", figs / "hemi_latest.png")

    today = datetime.now().strftime("%Y-%m-%d")
    meta = (f"Data {first} to {last} · sky views {h_start} to {last} · updated {today}")
    update_page(args.docs / "index.html", meta, today)
    log.info("updated %s", args.docs / "index.html")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
