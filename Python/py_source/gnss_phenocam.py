#!/usr/bin/env python3
"""
gnss_phenocam.py - daily GNSS-VOD against PhenoCam canopy greenness.

Downloads the PhenoCam daily products for the site (default: the site name in
lower case, e.g. me4 -> https://phenocam.nau.edu/webcam/sites/me4/) and
compares them with the daily mean processed VOD1 of each stand, as written by
`gnss_weekly.py season` ({site}_VOD1_season_daily.csv).

PhenoCam series (evergreen needleleaf ROI, EN_1000 by default):
  gcc_90   90th percentile of the green chromatic coordinate G/(R+G+B) over
           the day's images: the standard PhenoCam greenness index, robust
           to illumination. Days flagged as outliers are dropped.
  ndvi_50  median camera NDVI (uncalibrated: compare its changes, not its
           level).

VOD spikes: days when all stands jump together (wet canopy, rain or snow,
not phenology) would dominate any correlation. A day is a common-mode spike
when the mean, across stands, of (daily VOD - its 15-day running median)
exceeds 3 robust SD (1.4826 x MAD). Those days are dropped from the
"no spikes" and 15-day correlations and marked in the figure.

Correlations per stand and PhenoCam series:
  daily      all days both have data
  no spikes  spike days dropped
  15-day median / 15-day mean
             15-day centred running median, and running mean, of the
             spike-free series: the seasonal-scale relation. The median
             ignores leftover spikes; the mean keeps every value.
For each: Pearson r, Spearman rho, n, and an effective sample size n_eff for
the p-value, because neighbouring days are not independent: for daily series
n_eff = n (1 - a1 b1) / (1 + a1 b1) (lag-1 autocorrelations a1, b1;
Bretherton et al. 1999); for 15-day series n_eff = n / 15, the number of
non-overlapping windows (the lag-1 formula collapses for smoothed series).
The 15-day relation is also split into periods of the record (--split).

Outputs (default <vod dir>/<site>/phenocam/):
  {site}_phenocam_raw_{roi}_1day.csv, ..._ndvi_1day.csv  downloaded products
  {site}_VOD1_phenocam_daily.csv         joined daily table with spike flag
  {site}_VOD1_phenocam_correlation.csv   the correlation table
  {site}_VOD1_phenocam.png               time series (VOD, GCC, NDVI) and
                                          15-day scatter per stand

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_phenocam.py --name "H=H (mixed stand)"
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
import urllib.request
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from scipy import stats  # noqa: E402

log = logging.getLogger("gnss_phenocam")
URL = "https://phenocam.nau.edu/data/archive/{cam}/ROI/{cam}_{roi}_{product}.csv"
WIN = 15


def fetch(cam: str, roi: str, product: str, out: Path, max_age_h: float) -> Path:
    """Download one PhenoCam product unless a fresh copy exists."""
    f = out / f"{cam}_phenocam_raw_{roi}_{product}.csv"
    if f.exists() and time.time() - f.stat().st_mtime < max_age_h * 3600:
        return f
    url = URL.format(cam=cam, roi=roi, product=product)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "gnss-vod-analysis"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
        tmp = f.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(f)
        log.info("downloaded %s (%d kB)", url, len(data) // 1024)
    except Exception as exc:  # keep the old copy if the site is down
        if not f.exists():
            raise SystemExit(f"cannot download {url}: {exc}")
        log.warning("download failed (%s); using the copy from %s", exc,
                    time.strftime("%Y-%m-%d", time.localtime(f.stat().st_mtime)))
    return f


def neff(x: pd.Series, y: pd.Series) -> float:
    a, b = x.autocorr(1), y.autocorr(1)
    a, b = (0 if np.isnan(a) else a), (0 if np.isnan(b) else b)
    return len(x) * (1 - a * b) / (1 + a * b)


def corr(x: pd.Series, y: pd.Series, window: int = 1) -> dict:
    d = pd.concat([x, y], axis=1).dropna()
    if len(d) < 10:
        return dict(n=len(d))
    r = stats.pearsonr(d.iloc[:, 0], d.iloc[:, 1])[0]
    rho = stats.spearmanr(d.iloc[:, 0], d.iloc[:, 1])[0]
    ne = max(len(d) / window if window > 1 else neff(d.iloc[:, 0], d.iloc[:, 1]), 3)
    t = r * np.sqrt((ne - 2) / max(1 - r * r, 1e-12))
    p = 2 * stats.t.sf(abs(t), ne - 2)
    return dict(n=len(d), n_eff=round(ne, 1), r=r, rho=rho, p_eff=p)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--camera", help="PhenoCam site name (default: site in lower case)")
    ap.add_argument("--roi", default="EN_1000", help="PhenoCam ROI (default EN_1000)")
    ap.add_argument("--daily", help="season daily CSV (default <vod>/<site>/season/<site>_VOD1_season_daily.csv)")
    ap.add_argument("--name", action="append", default=[], help="RX=Label")
    ap.add_argument("--split", default="2026-09-01",
                    help="dates splitting the record into periods for the 15-day fit (comma list)")
    ap.add_argument("--max-age-h", type=float, default=20, help="re-download after this many hours")
    ap.add_argument("--vod-dir", default="~/gnss_staging/vod")
    ap.add_argument("--out-dir")
    ap.add_argument("--dpi", type=int, default=150)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    vod = Path(args.vod_dir).expanduser()
    out = Path(args.out_dir).expanduser() if args.out_dir else vod / args.site / "phenocam"
    out.mkdir(parents=True, exist_ok=True)
    cam = args.camera or args.site.lower()
    names = dict(n.split("=", 1) for n in args.name)

    g = pd.read_csv(fetch(cam, args.roi, "1day", out, args.max_age_h), comment="#",
                    parse_dates=["date"]).set_index("date")
    g.loc[g["outlierflag_gcc_90"].eq(1), "gcc_90"] = np.nan
    try:
        nd = pd.read_csv(fetch(cam, args.roi, "ndvi_1day", out, args.max_age_h), comment="#",
                         parse_dates=["date"]).set_index("date")
        nd.loc[nd["outlierflag_ndvi_50"].eq(1), "ndvi_50"] = np.nan
    except SystemExit as exc:
        log.warning("%s - NDVI left out", exc)
        nd = pd.DataFrame(columns=["ndvi_50"])

    daily = Path(args.daily).expanduser() if args.daily else \
        vod / args.site / "season" / f"{args.site}_VOD1_season_daily.csv"
    v = pd.read_csv(daily, parse_dates=["date"])
    v = v[v["series"] == "processed"]
    order = list(dict.fromkeys(v["receiver"]))
    v = v.pivot_table(index="date", columns="receiver", values="mean")[order]
    idx = pd.date_range(v.index.min(), v.index.max(), freq="D")
    v = v.reindex(idx)
    pc = pd.DataFrame({"gcc_90": g["gcc_90"], "ndvi_50": nd.get("ndvi_50")}).reindex(idx)

    # common-mode spike days
    an = pd.concat([v[c] - v[c].rolling(WIN, center=True, min_periods=5).median() for c in v],
                   axis=1).mean(axis=1)
    mad = 1.4826 * (an - an.median()).abs().median()
    spike = an > 3 * mad
    log.info("%d common-mode spike days dropped from the no-spike / 15-day fits", spike.sum())

    vs = v.where(~spike, axis=0)
    sm = vs.rolling(WIN, center=True, min_periods=8).median()
    pcs = pc.rolling(WIN, center=True, min_periods=8).median()
    sa = vs.rolling(WIN, center=True, min_periods=8).mean()
    pca = pc.rolling(WIN, center=True, min_periods=8).mean()
    cuts = [idx.min()] + [pd.Timestamp(s) for s in args.split.split(",") if s] + [idx.max() + pd.Timedelta(days=1)]
    rows = []
    for rx in order:
        for col, lab in [("gcc_90", "GCC90"), ("ndvi_50", "NDVI")]:
            if pc[col].notna().sum() < 10:
                continue
            spans = [(None, None)] + ([(cuts[i], cuts[i + 1]) for i in range(len(cuts) - 1)]
                                      if len(cuts) > 2 else [])
            for kind, x, y, a, b in [("daily", v[rx], pc[col], None, None),
                                     ("no spikes", vs[rx], pc[col], None, None)] + \
                    [(k, xs[rx], ys[col], a, b)
                     for k, xs, ys in [("15-day median", sm, pcs), ("15-day mean", sa, pca)]
                     for a, b in spans]:
                if a is not None:
                    x, y = x[a:b - pd.Timedelta(days=1)], y[a:b - pd.Timedelta(days=1)]
                c = corr(x, y, WIN if kind.startswith("15-day") else 1)
                d = pd.concat([x, y], axis=1).dropna()
                slope = np.polyfit(d.iloc[:, 1], d.iloc[:, 0], 1)[0] if len(d) >= 10 else np.nan
                rows.append(dict(stand=rx, phenocam=lab, series=kind,
                                 period=(f"{a:%Y-%m-%d} to {b - pd.Timedelta(days=1):%Y-%m-%d}"
                                         if a is not None else "whole record"),
                                 **c, slope_vod_per_unit=slope))
    res = pd.DataFrame(rows)
    res.to_csv(out / f"{args.site}_VOD1_phenocam_correlation.csv", index=False, float_format="%.4g")
    pd.concat([v, pc, spike.rename("vod_spike")], axis=1).rename_axis("date").to_csv(
        out / f"{args.site}_VOD1_phenocam_daily.csv", float_format="%.5g")

    # figure: time series (one axis per quantity, shared x) + 15-day scatter per stand
    colors = plt.get_cmap("tab10").colors
    has_ndvi = pc["ndvi_50"].notna().sum() >= 10
    nts = 3 if has_ndvi else 2
    fig = plt.figure(figsize=(14, 3.0 * nts + 4.6))
    gs = fig.add_gridspec(nts + 1, len(order), height_ratios=[1.15] + [0.8] * (nts - 1) + [1.35],
                          hspace=0.42, wspace=0.28, top=0.935)
    ax0 = fig.add_subplot(gs[0, :])
    for i, rx in enumerate(order):
        ax0.plot(idx, v[rx], color=colors[i], lw=0.7, alpha=0.45)
        ax0.plot(idx, sm[rx], color=colors[i], lw=2, label=f"{names.get(rx, rx)}")
        ax0.plot(idx, sa[rx], color=colors[i], lw=1.2, ls="--")
    ax0.scatter(idx[spike], np.full(spike.sum(), np.nanmin(v.values) - 0.02), marker="|", s=60,
                color="0.35", label="common-mode spike day")
    ax0.set_ylabel("VOD1 processed\n(daily mean)")
    ax0.plot([], [], color="0.3", lw=2, label="15-day median, spikes dropped")
    ax0.plot([], [], color="0.3", lw=1.2, ls="--", label="15-day mean, spikes dropped")
    ax0.legend(fontsize=8.5, loc="upper left", ncol=3, frameon=False)
    ax0.set_title("GNSS-VOD per stand: daily (thin), 15-day running median (thick) and mean (dashed)",
                  fontsize=11)
    axes = [ax0]
    for j, (col, lab, ttl) in enumerate([("gcc_90", "GCC90", "PhenoCam greenness (GCC, 90th percentile)"),
                                         ("ndvi_50", "camera NDVI", "PhenoCam camera NDVI (median; uncalibrated)")]
                                        [: nts - 1]):
        ax = fig.add_subplot(gs[1 + j, :], sharex=ax0)
        ax.plot(idx, pc[col], color="0.55", lw=0.7)
        ax.plot(idx, pcs[col], color="#2e7d32", lw=2, label="15-day median")
        ax.plot(idx, pca[col], color="#2e7d32", lw=1.2, ls="--", label="15-day mean")
        ax.legend(fontsize=8.5, loc="upper right", frameon=False)
        ax.set_ylabel(lab)
        ax.set_title(f"{ttl}, {cam} {args.roi}", fontsize=11)
        axes.append(ax)
    for ax in axes:
        ax.grid(color="0.92")
    for ax in axes[:-1]:
        plt.setp(ax.get_xticklabels(), visible=False)
    axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%d-%b"))
    months = sm.index.month
    for i, rx in enumerate(order):
        ax = fig.add_subplot(gs[nts, i])
        d = pd.concat([sm[rx], pcs["gcc_90"]], axis=1).dropna()
        d.columns = ["v", "g"]
        sc = ax.scatter(d["g"], d["v"], c=months[sm.index.isin(d.index)], cmap="viridis", s=12,
                        vmin=months.min(), vmax=months.max())
        q = res.query("stand == @rx and phenocam == 'GCC90' and period == 'whole record'").set_index("series")
        if {"15-day median", "15-day mean"} <= set(q.index) and "r" in q:
            ax.set_title(f"{names.get(rx, rx)}\nmedian r = {q.loc['15-day median', 'r']:.2f}, "
                         f"mean r = {q.loc['15-day mean', 'r']:.2f} (n_eff "
                         f"{q.loc['15-day median', 'n_eff']:.0f})", fontsize=10)
        ax.set_xlabel("GCC90 (15-day median)")
        if i == 0:
            ax.set_ylabel("VOD1 (15-day median)")
        ax.grid(color="0.92")
    cb = fig.colorbar(sc, ax=fig.axes[-len(order):], location="right", shrink=0.9, pad=0.02)
    cb.set_label("month")
    fig.suptitle(f"{args.site}: GNSS-VOD and PhenoCam greenness, "
                 f"{idx.min():%d %b} – {idx.max():%d %b %Y}", fontsize=13)
    p = out / f"{args.site}_VOD1_phenocam.png"
    fig.savefig(p, dpi=args.dpi, bbox_inches="tight")
    plt.close(fig)
    log.info("wrote %s, correlation and daily CSV", p.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
