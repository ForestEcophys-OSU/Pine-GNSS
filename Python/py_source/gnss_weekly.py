#!/usr/bin/env python3
"""
gnss_weekly.py - the VODAnalysis_GVG.ipynb analysis (Step 3 "Calculate
anomalies" onward), repeated for every week of data, plus Humphrey &
Frankenberg (2023) Fig. 9-style diurnal cycles.

Commands
  weekly   (default) the notebook steps below, one figure per week
  diurnal  Fig. 9a-style mean diurnal cycle per --period (month or week):
           every processed value in the period pooled by local time of day
           into --slot-min (15) minute slots; median line, 25-75th percentile
           band. Shows which part of the weekly diurnal shape survives when
           a month of satellite geometry is averaged.
  season   whole-season daily mean VOD (processed and raw) per receiver, with
           a 95 % confidence envelope. Each day: mean of its --bin (30 min)
           values, CI = t(0.975, n-1) * sd / sqrt(n), n = bins that day
           (days with < --min-bins bins are left blank).

Elevation filtering, as in VODAnalysis_GVG.ipynb Step 3: the per-cell
baseline is computed from ALL elevations, and only afterwards is the
processed series restricted to elevation >= --min-elev (20). (The baseline of
a cell does not depend on other cells, so this order only matters for the
constant added back, taken over the cells that pass the elevation filter.)

Sky mask (all commands, --sky-mask auto). Sky cells with no canopy between
the forest receiver and the satellite (canopy gaps) carry no vegetation
signal: their forest - tower SNR difference (dSNR) is ~0 dB plus receiver
noise. They are found from the data:
  - per sky cell (--cell-res grid), mean dSNR over the whole record, with
    dSNR = -VOD / sin(elevation) * 10 / ln(10)  (VOD formula inverted);
  - the cell means form a broad canopy spread (-15 to -2 dB) plus a narrow
    gap peak near 0 dB. The peak's centre (mode) is found between -4 and
    +4 dB, and its noise width sigma from the cells ABOVE the mode (no canopy
    there, so pure gap + noise);
  - cells with mean dSNR > mode - --sky-k (2) * sigma are gaps and dropped.
  --sky-db sets a fixed threshold instead; --sky-mask off keeps every cell.
  The mask and its diagnostics are written to <vod dir>/<site>/skymask/.
  A fisheye-photo canopy mask can replace this later (same CellID grid).

Reads the monthly VOD files written by gnss_vod.py
({site}_{receiver}_vod_anom_YYYY-MM.parquet) and, per receiver and per week:

  Step 3  anomalies ("processed VOD"), as in Humphrey & Frankenberg (2023,
          Biogeosciences 20:1789, Sect. 2.6, Eqs. 12-13), with the notebook's
          elevation filtering:
            - baseline = long-term mean VOD per sky cell over the WHOLE record,
              on a --cell-res (1 deg) hemispheric grid. The paper averages
              within 0.5 deg of each point of a 0.1 deg grid; 1 deg equal-area
              cells are the closest the gnssvod grid offers (a 0.5 deg-radius
              disc has 0.79 deg2, a 1 deg cell 1 deg2).
            - processed = VOD - cell baseline + mean of the cell baselines
              ("the average VOD_mean across all phi and theta is added back")
            - then keep elevation >= --min-elev (20, notebook; the paper
              uses 10, i.e. incidence angle <= 80 deg)
            - averaged into --bin (30 min) bins
  Step 4  daily predawn and midday processed VOD: mean of all observations in
          each window (paper Sect. 3.2: 04:00-06:00 and 12:00-14:00 LT)
  Step 5  mean diurnal cycle of the raw ("clean") VOD
  Step 6/7 mean diurnal cycle of the anomaly series, 1-99 % quantile filter,
          GAM smooth (pygam)
  Boxplot predawn vs midday of the anomaly series, Welch t-test, delta VOD

Why the baseline spans the whole record: the anomaly removes the fixed
canopy structure seen in each sky cell (which satellites happen to cross which
branches). A whole-record baseline keeps the weeks on a common reference, so
week-to-week changes are comparable.

TIME ZONE. The VOD files are in UTC. Predawn/midday and the diurnal cycles are
computed in local time (--tz, default America/Los_Angeles). At Me4, 02:00 UTC is
19:00 PDT, so using UTC hours would label the evening as "predawn".

Outputs (default <vod dir>/<site>/weekly/):
  {site}_{band}_week_YYYY-MM-DD.png    one figure per week: a row per receiver,
                                       columns = steps 3, 4, 5, 6/7, boxplot
  {site}_{band}_weekly_summary.csv     one row per receiver x week: days, means,
                                       predawn / midday medians, delta VOD, t, p,
                                       diurnal amplitudes
  {site}_{band}_weekly_summary.png     delta VOD and predawn/midday medians by week

  diurnal (default <vod dir>/<site>/diurnal/):
  {site}_{band}_diurnal_{YYYY-MM}.png  one figure per period, receivers side by side
  {site}_{band}_diurnal_{period}_overview.png  median cycles of all periods
  {site}_{band}_diurnal_{period}.csv   median, quartiles, mean, n per slot

  season (default <vod dir>/<site>/season/):
  {site}_{band}_season.png             daily mean VOD with 95 % CI envelope
  {site}_{band}_season_daily.csv       date, receiver, mean, ci95, n bins

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_weekly.py --receiver H --receiver I
    python Python/py_source/gnss_weekly.py diurnal --receiver H --receiver I --period month
    python Python/py_source/gnss_weekly.py season  --receiver H --receiver I
    python Python/py_source/gnss_weekly.py --receiver H --receiver I --start 2026-06-01 --end 2026-09-30
    python Python/py_source/gnss_weekly.py season --receiver H --receiver flox=Reach-07,ReachS-Me4,MD

Joined receivers (--receiver NAME=RX1,RX2,...): successive units that view the
same trees are loaded as ONE record named NAME, so they share one sky mask and
one per-cell baseline. Separate masks and baselines per unit put each unit on
its own level (at Me4 a unit whose mask dropped 56 % instead of 38 % of the
sky stepped up by ~0.2 VOD at the swap). The season figure marks each swap
with a dotted line.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from scipy.stats import t as t_dist, ttest_ind  # noqa: E402

log = logging.getLogger("gnss_weekly")



def _date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def _window(s: str) -> tuple[time, time]:
    """'04:00-06:00' -> (04:00, 06:00): start inclusive, end exclusive."""
    a, b = s.split("-")
    return time.fromisoformat(a), time.fromisoformat(b)


# ---------------------------------------------------------------------------
# Data: whole record per receiver, anomaly against the per-cell baseline
# ---------------------------------------------------------------------------

def parse_spec(spec: str) -> tuple[str, list[str]]:
    """--receiver value -> (name, member receivers). 'H' is one receiver;
    'flox=Reach-07,ReachS-Me4,MD' joins successive receivers that view the
    same trees into one record called 'flox' (one sky mask, one baseline)."""
    if "=" in spec:
        name, members = spec.split("=", 1)
        return name, [m for m in members.split(",") if m]
    return spec, [spec]


def member_files(vod_dir: Path, site: str, members: list[str]) -> list[Path]:
    files = []
    for rx in members:
        f = sorted((vod_dir / site / rx).glob(f"{site}_{rx}_vod_anom_*.parquet"))
        if not f:
            raise SystemExit(f"no VOD files for {rx} in {vod_dir / site / rx}")
        files += f
    return files


def load_receiver(vod_dir: Path, site: str, rx: str, band: str, tz: str,
                  hemi, members: list[str] | None = None) -> pd.DataFrame:
    """All VOD values of one receiver above the horizon: Epoch (local,
    tz-naive), band, Elevation, CellID on the hemi grid. The elevation cut
    comes later (add_anomaly), after the baseline, as in the notebook.
    members: receivers joined into this one record (default [rx]). Each
    member's files hold only its own deployment days (gnss_vod.py pairs by
    metadata date range); df.attrs["swaps"] lists (first day, member) for
    every member after the first."""
    members = members or [rx]
    parts, swaps = [], []
    for i, m in enumerate(members):
        d = pd.concat(pd.read_parquet(f, columns=["Epoch", band, "Azimuth", "Elevation"])
                      for f in member_files(vod_dir, site, [m]))
        if i and len(d):
            swaps.append((d["Epoch"].min(), m))
        parts.append(d)
    df = pd.concat(parts)
    # unique row index first: each monthly file starts at 0, and add_CellID
    # aligns on the index, so repeated labels would duplicate rows
    df = df[df["Elevation"] > 0].dropna(subset=[band]).reset_index(drop=True)
    df = hemi.add_CellID(df).drop(columns=["Azimuth"])
    df["Elevation"] = df["Elevation"].astype("float32")
    # UTC -> local wall-clock time, then drop the zone so 30-min grouping and
    # hour-of-day work directly on local time.
    df["Epoch"] = (df["Epoch"].dt.tz_localize("UTC").dt.tz_convert(tz).dt.tz_localize(None))
    df = df.reset_index(drop=True)
    df.attrs["swaps"] = [(pd.Timestamp(t).tz_localize("UTC").tz_convert(tz).tz_localize(None), m)
                         for t, m in swaps]
    return df


def add_anomaly(df: pd.DataFrame, band: str, min_elev: float) -> pd.DataFrame:
    """Notebook Step 3 order with the paper's Eqs. 12-13:
      1. baseline = mean VOD per sky cell over df, ALL elevations;
      2. anomaly = VOD - baseline of its cell;
      3. keep elevation >= min_elev;
      4. add back one constant: the mean of the baselines of the cells left.
    (The notebook added each period's own mean VOD back instead; that adds a
    different constant per period and doubles any change in level between
    periods, so weekly levels were not comparable.)"""
    base = df.groupby("CellID")[band].mean()
    out = df[df["Elevation"] >= min_elev].drop(columns=["Elevation"])
    kept = base.loc[out["CellID"].unique()]
    out = out.assign(**{f"{band}_anom": out[band] - out["CellID"].map(base) + kept.mean()})
    return out.reset_index(drop=True)


def sky_mask(df: pd.DataFrame, band: str, k: float, fixed_db, min_n: int = 30):
    """Per-cell mean dSNR (dB, forest - tower) and a gap/canopy flag.
    Returns (cells, info): cells indexed by CellID with dsnr, n, sky."""
    dsnr = -df[band] / np.sin(np.radians(df["Elevation"])) * (10 / np.log(10))
    cells = dsnr.groupby(df["CellID"]).agg(["mean", "size"])
    cells.columns = ["dsnr", "n"]
    ok = cells[cells["n"] >= min_n]["dsnr"]
    # gap peak: mode of the cell means between -4 and +4 dB (0.25 dB bins,
    # 3-bin running mean so a single noisy bin cannot win)
    edges = np.arange(-4, 4.001, 0.25)
    h, _ = np.histogram(ok, bins=edges)
    h = np.convolve(h, np.ones(3) / 3, mode="same")
    mode = float(edges[h.argmax()] + 0.125)
    above = ok[ok > mode] - mode
    sigma = float(np.sqrt((above ** 2).mean())) if len(above) else np.nan
    thr = float(fixed_db) if fixed_db is not None else mode - k * sigma
    cells["sky"] = (cells["dsnr"] > thr) & (cells["n"] >= min_n)
    info = dict(mode_db=mode, sigma_db=sigma, threshold_db=thr,
                cells=int((cells["n"] >= min_n).sum()), sky_cells=int(cells["sky"].sum()),
                obs_dropped=float(df["CellID"].map(cells["sky"]).mean()))
    return cells, info


def plot_sky_mask(cells, info, patches, title: str, path: Path, dpi: int):
    """dSNR map, resulting mask, and the histogram with mode / threshold."""
    from matplotlib.collections import PatchCollection
    fig = plt.figure(figsize=(17, 6.2))
    axs = [fig.add_subplot(1, 3, 1, projection="polar"),
           fig.add_subplot(1, 3, 2, projection="polar"), fig.add_subplot(1, 3, 3)]
    ip = pd.concat([patches, cells], join="inner", axis=1)
    for ax, vals, cmap, clim, lab in [
            (axs[0], ip["dsnr"].values, "viridis_r", (-15, 2), "mean dSNR (dB), forest − tower"),
            (axs[1], np.where(ip["sky"], 1.0, 0.0), matplotlib.colors.ListedColormap(
                ["#2e7d32", "#90caf9"]), (0, 1), None)]:
        pc = PatchCollection(ip.Patches, array=vals, cmap=cmap, edgecolor="face", linewidth=0.3)
        pc.set_clim(clim)
        ax.add_collection(pc)
        ax.set_rlim([0, 90]); ax.set_theta_zero_location("N"); ax.set_theta_direction(-1)
        ax.set_yticks([30, 60]); ax.set_yticklabels(["60°", "30°"], fontsize=8, color="0.3")
        if lab:
            fig.colorbar(pc, ax=ax, location="bottom", shrink=0.7, pad=0.08, label=lab)
    axs[0].set_title("Mean signal loss per sky cell", pad=18)
    axs[1].set_title(f"Mask: green = canopy (kept), blue = gap (dropped)\n"
                     f"{info['sky_cells']} of {info['cells']} cells, "
                     f"{100 * info['obs_dropped']:.0f} % of observations", pad=18)
    ok = cells.loc[cells["n"] >= 30, "dsnr"]
    axs[2].hist(ok, bins=np.arange(-20, 5.01, 0.25), color="0.55")
    axs[2].axvline(info["mode_db"], color="tab:blue", label=f"gap peak {info['mode_db']:.2f} dB")
    axs[2].axvline(info["threshold_db"], color="tab:red", ls="--",
                   label=f"threshold {info['threshold_db']:.2f} dB "
                         f"(σ = {info['sigma_db']:.2f} dB)")
    axs[2].set_xlabel("mean dSNR per cell (dB)"); axs[2].set_ylabel("cells")
    axs[2].legend(fontsize=9); axs[2].set_title("Cells to the right of the red line are gaps")
    fig.suptitle(title, fontsize=13)
    fig.tight_layout(rect=(0, 0, 1, 0.9))
    fig.savefig(path, dpi=dpi)
    plt.close(fig)


def week_series(df: pd.DataFrame, band: str, bin_: str) -> pd.DataFrame:
    """Raw and processed VOD averaged into bin_ (e.g. 30 min) time bins."""
    return df.set_index("Epoch")[[band, f"{band}_anom"]].resample(bin_).mean()


# ---------------------------------------------------------------------------
# Steps 4-7 and the predawn / midday test
# ---------------------------------------------------------------------------

def in_window(idx: pd.DatetimeIndex, w: tuple[time, time]) -> np.ndarray:
    t = idx.time
    return (t >= w[0]) & (t < w[1])


def daily_windows(wk, col, predawn, midday):
    """Step 4: each day's mean of ALL observations in the predawn and midday
    windows (paper Sect. 3.2), not of the time bins."""
    idx = pd.DatetimeIndex(wk["Epoch"])
    p = wk.loc[in_window(idx, predawn), ["Epoch", col]]
    m = wk.loc[in_window(idx, midday), ["Epoch", col]]
    return (p.groupby(p["Epoch"].dt.date)[col].mean(),
            m.groupby(m["Epoch"].dt.date)[col].mean())


def diurnal(ts, col):
    """Steps 5/6: mean and std per time-of-day bin (index = hour, e.g. 0-23.5)."""
    tod = ts.index.hour + ts.index.minute / 60
    g = ts[col].groupby(tod)
    return g.mean(), g.std()


def gam_smooth(x, y):
    try:
        from pygam import LinearGAM, s
    except ImportError:
        return None
    if len(x) <= 5:
        return None
    gam = LinearGAM(s(0)).fit(np.asarray(x).reshape(-1, 1), np.asarray(y))
    xx = np.linspace(min(x), max(x), 100)
    return xx, gam.predict(xx.reshape(-1, 1))


def predawn_midday(ts, col, predawn, midday):
    """Boxplot / t-test cells: anomaly-series bins in each window, 1-99 %
    quantile filter on both together, Welch t-test, median difference."""
    p = ts.loc[in_window(ts.index, predawn), col].dropna()
    m = ts.loc[in_window(ts.index, midday), col].dropna()
    both = pd.concat([p, m])
    if both.empty:
        return p, m, {}
    lo, hi = both.quantile(0.01), both.quantile(0.99)
    p, m = p[(p >= lo) & (p <= hi)], m[(m >= lo) & (m <= hi)]
    res = dict(n_predawn=len(p), n_midday=len(m),
               median_predawn=p.median() if len(p) else np.nan,
               median_midday=m.median() if len(m) else np.nan)
    res["delta_vod"] = res["median_midday"] - res["median_predawn"]
    if len(p) > 1 and len(m) > 1:
        t, pv = ttest_ind(p, m, equal_var=False)
        res.update(t_stat=t, p_value=pv)
    else:
        res.update(t_stat=np.nan, p_value=np.nan)
    return p, m, res


def stars(p):
    if not np.isfinite(p):
        return ""
    return "***" if p < 0.001 else "**" if p < 0.01 else "*" if p < 0.05 else "NS"


# ---------------------------------------------------------------------------
# One week: analysis + figure
# ---------------------------------------------------------------------------

COLS = ["Step 3: raw vs processed VOD", "Step 4: daily predawn / midday (processed)",
        "Step 5: diurnal cycle (raw VOD)", "Step 6/7: diurnal cycle (processed)",
        "Predawn vs midday (processed)"]


def analyse_week(args, data, w0, w1, out: Path) -> list[dict]:
    band, a = args.band, f"{args.band}_anom"
    t0, t1 = pd.Timestamp(w0), pd.Timestamp(w1 + timedelta(days=1))
    rows, panels = [], []
    for rx in args.receiver:
        df = data[rx]
        wk = df[(df["Epoch"] >= t0) & (df["Epoch"] < t1)]
        days = wk["Epoch"].dt.normalize().nunique()
        row = dict(receiver=rx, week_start=w0, week_end=w1, days=days)
        if days < args.min_days:
            rows.append(row)
            panels.append((rx, days, None))
            continue
        ts = week_series(wk, band, args.bin)
        dp, dm = daily_windows(wk, a, args.predawn_w, args.midday_w)
        dmean, dstd = diurnal(ts, band)
        amean, astd = diurnal(ts, a)
        p, m, res = predawn_midday(ts, a, args.predawn_w, args.midday_w)
        row.update(mean_vod=ts[band].mean(),
                   diurnal_amp_vod=dmean.max() - dmean.min(),
                   diurnal_amp_anom=amean.max() - amean.min(), **res)
        rows.append(row)
        panels.append((rx, days, dict(ts=ts, dp=dp, dm=dm, dmean=dmean, dstd=dstd,
                                      amean=amean, astd=astd, p=p, m=m, res=res)))

    if all(pn[2] is None for pn in panels):
        log.info("week %s: no receiver with >= %d days, skipped", w0, args.min_days)
        return rows

    n = len(panels)
    fig, axes = plt.subplots(n, 5, figsize=(26, 4.6 * n), squeeze=False)
    for i, (rx, days, r) in enumerate(panels):
        name = args.names.get(rx, rx)
        for j in range(5):
            ax = axes[i, j]
            ax.set_title(f"{name} — {COLS[j]}", fontsize=11)
            ax.grid(True, alpha=0.3)
        if r is None:
            for ax in axes[i]:
                ax.text(0.5, 0.5, f"{name}: {days} day(s) of data", ha="center",
                        va="center", transform=ax.transAxes, color="0.4")
            continue
        ts = r["ts"]
        # Step 3
        ax = axes[i, 0]
        ax.plot(ts.index, ts[band], lw=0.8, label=band)
        ax.plot(ts.index, ts[a], lw=0.8, label=f"{band} processed")
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d-%b"))
        ax.set_ylabel(f"GNSS-VOD ({band})")
        ax.legend(loc="best", fontsize=8)
        ax.set_title(f"{name} — {COLS[0]}, {days} days", fontsize=11)
        # Step 4
        ax = axes[i, 1]
        ax.plot(list(r["dp"].index), r["dp"].values, "o-", color="tab:blue", ms=5,
                label=f"Predawn ({args.predawn})")
        ax.plot(list(r["dm"].index), r["dm"].values, "s-", color="tab:red", ms=5,
                label=f"Midday ({args.midday})")
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d-%b"))
        ax.set_ylabel(f"{band} (processed)")
        ax.legend(loc="best", fontsize=8)
        # Step 5
        ax = axes[i, 2]
        x = r["dmean"].index
        ax.plot(x, r["dmean"], "o-", color="tab:blue", ms=3)
        ax.fill_between(x, r["dmean"] - r["dstd"], r["dmean"] + r["dstd"],
                        color="tab:blue", alpha=0.2)
        ax.set_ylabel(f"Mean {band}")
        # Step 6/7: quantile-filtered anomaly diurnal cycle + GAM
        ax = axes[i, 3]
        am, sd = r["amean"], r["astd"]
        keep = (am >= am.quantile(0.01)) & (am <= am.quantile(0.99))
        x = am.index[keep]
        ax.fill_between(x, (am - sd)[keep], (am + sd)[keep], color="grey", alpha=0.3)
        ax.plot(x, am[keep], "o-", color="black", ms=3)
        g = gam_smooth(x, am[keep].values)
        if g is not None:
            ax.plot(*g, color="red", ls="--", lw=2, label="GAM smooth")
            ax.legend(loc="best", fontsize=8)
        ax.set_ylabel(f"{band} (processed)")
        for ax in axes[i, 2:4]:
            ax.set_xticks(range(0, 25, 4))
            ax.set_xlim(0, 24)
            ax.set_xlabel(f"Hour of day ({args.tz_label})")
        # Boxplot
        ax = axes[i, 4]
        res = r["res"]
        ax.grid(False)
        if len(r["p"]) and len(r["m"]):
            ax.boxplot([r["p"], r["m"]], patch_artist=True,
                       boxprops=dict(facecolor="lightblue"),
                       medianprops=dict(color="red", linewidth=2))
            ax.set_xticks([1, 2], [f"Predawn\n{args.predawn}", f"Midday\n{args.midday}"])
            st = stars(res.get("p_value", np.nan))
            ax.text(0.5, 0.97, f"ΔVOD = {res['delta_vod']:.2f}   {st}\n"
                    f"n = {res['n_predawn']} / {res['n_midday']}",
                    ha="center", va="top", transform=ax.transAxes, fontsize=11)
            lo = min(r["p"].min(), r["m"].min())
            hi = max(r["p"].max(), r["m"].max())
            ax.set_ylim(lo - 0.1 * (hi - lo), hi + 0.45 * (hi - lo))
        ax.set_ylabel(f"{band} (processed)")

    fig.suptitle(f"{args.site} — {band}, week {w0:%d %b} – {w1:%d %b %Y}   "
                 f"(elevation ≥ {args.min_elev:g}°, {args.cell_res:g}° cells, {args.mask_label}, "
                 f"whole-record baseline, {args.bin} bins, times {args.tz_label})", fontsize=14)
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    p = out / f"{args.site}_{band}_week_{w0:%Y-%m-%d}.png"
    fig.savefig(p, dpi=args.dpi)
    plt.close(fig)
    log.info("week %s: %s -> %s", w0,
             ", ".join(f"{r['receiver']} {r['days']}d" for r in rows), p.name)
    return rows


def summary_figure(args, summ: pd.DataFrame, out: Path):
    fig, axes = plt.subplots(2, 1, figsize=(11, 7.5), sharex=True)
    for rx, g in summ.groupby("receiver", sort=False):
        # keep weeks without data as NaN so the lines break across gaps
        x = pd.to_datetime(g["week_start"]) + pd.Timedelta(days=args.week_days / 2)
        name = args.names.get(rx, rx)
        l, = axes[0].plot(x, g["delta_vod"], "o-", label=name)
        for xi, yi, pv in zip(x, g["delta_vod"], g["p_value"]):
            s = stars(pv)
            if s and s != "NS":
                axes[0].annotate(s, (xi, yi), textcoords="offset points", xytext=(0, 5),
                                 ha="center", fontsize=8, color=l.get_color())
        axes[1].plot(x, g["median_predawn"], "o-", color=l.get_color(),
                     label=f"{name} predawn")
        axes[1].plot(x, g["median_midday"], "s--", color=l.get_color(),
                     label=f"{name} midday")
    axes[0].axhline(0, color="0.5", lw=0.8)
    axes[0].set_ylabel(f"ΔVOD (midday − predawn)\nmedian, {args.band} processed")
    axes[1].set_ylabel(f"Median {args.band} (processed)")
    for ax in axes:
        ax.grid(True, alpha=0.3)
        ax.legend(fontsize=9, ncol=2)
    axes[1].xaxis.set_major_formatter(mdates.DateFormatter("%d-%b"))
    fig.suptitle(f"{args.site} — weekly predawn vs midday {args.band} "
                 f"(predawn {args.predawn}, midday {args.midday} {args.tz_label}; "
                 f"* p<0.05 ** p<0.01 *** p<0.001)", fontsize=11)
    fig.tight_layout()
    p = out / f"{args.site}_{args.band}_weekly_summary.png"
    fig.savefig(p, dpi=args.dpi)
    plt.close(fig)
    log.info("wrote %s", p.name)


# ---------------------------------------------------------------------------
# diurnal: Humphrey & Frankenberg (2023) Fig. 9a style
# ---------------------------------------------------------------------------

def periods(start: date, end: date, kind: str, week_days: int):
    """(first, last) day of each calendar month, or of each week_days block."""
    if kind == "month":
        for m in pd.period_range(start, end, freq="M"):
            yield max(m.start_time.date(), start), min(m.end_time.date(), end)
    else:
        w0 = start
        while w0 <= end:
            w1 = min(w0 + timedelta(days=week_days - 1), end)
            yield w0, w1
            w0 = w1 + timedelta(days=1)


def diurnal_stats(d: pd.DataFrame, col: str, slot_min: int) -> pd.DataFrame:
    """All values pooled by local time of day into slot_min slots."""
    e = d["Epoch"]
    slot = ((e.dt.hour * 60 + e.dt.minute) // slot_min) * slot_min / 60.0
    g = d[col].groupby(slot.values)
    st = g.quantile([0.25, 0.5, 0.75]).unstack()
    st.columns = ["q25", "median", "q75"]
    st["mean"] = g.mean()
    st["n"] = g.size()
    # Day-to-day view: mean of each day's slot, then mean and 95 % CI across
    # days (days as the independent samples; the 15 s values within a day are not)
    daily = d[col].groupby([e.dt.date.values, slot.values]).mean().unstack()
    st["day_mean"] = daily.mean()
    st["ci95"] = 1.96 * daily.std() / np.sqrt(daily.notna().sum())
    st["n_days"] = daily.notna().sum()
    st.index.name = "hour"
    return st


def cmd_diurnal(args, data, out: Path) -> None:
    a = f"{args.band}_anom"
    start = args.start or min(d["Epoch"].min().date() for d in data.values())
    end = args.end or max(d["Epoch"].max().date() for d in data.values())
    allrows, curves = [], {rx: [] for rx in args.receiver}
    for p0, p1 in periods(start, end, args.period, args.week_days):
        t0, t1 = pd.Timestamp(p0), pd.Timestamp(p1 + timedelta(days=1))
        panels = []
        for rx in args.receiver:
            d = data[rx]
            d = d[(d["Epoch"] >= t0) & (d["Epoch"] < t1)]
            days = d["Epoch"].dt.normalize().nunique()
            if days < args.min_days:
                panels.append((rx, days, None))
                continue
            st = diurnal_stats(d, a, args.slot_min)
            panels.append((rx, days, st))
            curves[rx].append((p0, p1, days, st))
            allrows.append(st.reset_index().assign(receiver=rx, period_start=p0,
                                                   period_end=p1, days=days))
        if all(st is None for _, _, st in panels):
            log.info("%s – %s: no receiver with >= %d days, skipped", p0, p1, args.min_days)
            continue
        fig, axes = plt.subplots(2, len(panels), figsize=(7.5 * len(panels), 8.6),
                                 squeeze=False, sharey="row")
        for ax, (rx, days, st) in zip(axes[1], panels):
            for w, c in [(args.predawn_w, "tab:blue"), (args.midday_w, "tab:red")]:
                ax.axvspan(w[0].hour + w[0].minute / 60, w[1].hour + w[1].minute / 60,
                           color=c, alpha=0.07)
            if st is not None:
                x = st.index + args.slot_min / 120
                ax.fill_between(x, st["day_mean"] - st["ci95"], st["day_mean"] + st["ci95"],
                                color="tab:green", alpha=0.25, label="95 % CI across days")
                ax.plot(x, st["day_mean"], color="tab:green", lw=1.6, label="mean of daily values")
                ax.legend(loc="upper right", fontsize=8)
            ax.set_title(f"{args.names.get(rx, rx)} — day-averaged (zoomed)", fontsize=11)
            ax.set_xticks(range(0, 25, 3)); ax.set_xlim(0, 24)
            ax.set_xlabel(f"Hour of day ({args.tz_label})")
            ax.grid(True, alpha=0.3)
        axes[1][0].set_ylabel(f"{args.band} (processed)")
        for ax, (rx, days, st) in zip(axes[0], panels):
            name = args.names.get(rx, rx)
            for w, c in [(args.predawn_w, "tab:blue"), (args.midday_w, "tab:red")]:
                ax.axvspan(w[0].hour + w[0].minute / 60, w[1].hour + w[1].minute / 60,
                           color=c, alpha=0.07)
            if st is None:
                ax.text(0.5, 0.5, f"{days} day(s) of data", ha="center", va="center",
                        transform=ax.transAxes, color="0.4")
            else:
                x = st.index + args.slot_min / 120   # plot at slot centre
                ax.fill_between(x, st["q25"], st["q75"], color="grey", alpha=0.3,
                                label="25–75th percentile")
                ax.plot(x, st["median"], color="black", lw=1.6, label="median")
                ax.legend(loc="upper right", fontsize=8)
            ax.set_title(f"{name} — {days} days: all values (Humphrey Fig. 9a style)",
                         fontsize=11)
            ax.set_xticks(range(0, 25, 3)); ax.set_xlim(0, 24)
            ax.grid(True, alpha=0.3)
        axes[0][0].set_ylabel(f"{args.band} (processed)")
        fig.suptitle(f"{args.site} — mean diurnal cycle, {p0:%d %b} – {p1:%d %b %Y}  "
                     f"({args.slot_min}-min slots, all values pooled; shaded: predawn "
                     f"{args.predawn} / midday {args.midday}; {args.mask_label})", fontsize=11)
        fig.tight_layout()
        tag = f"{p0:%Y-%m}" if args.period == "month" else f"{p0:%Y-%m-%d}"
        fig.savefig(out / f"{args.site}_{args.band}_diurnal_{tag}.png", dpi=args.dpi)
        plt.close(fig)
        log.info("%s – %s: %s", p0, p1,
                 ", ".join(f"{rx} {days}d" for rx, days, _ in panels))

    # overview: the median cycle of every period, one panel per receiver
    fig, axes = plt.subplots(1, len(args.receiver), figsize=(7.5 * len(args.receiver), 4.8),
                             squeeze=False, sharey=True)
    for ax, rx in zip(axes[0], args.receiver):
        cs = curves[rx]
        cmap = plt.get_cmap("viridis", max(len(cs), 2))
        for i, (p0, p1, days, st) in enumerate(cs):
            lab = f"{p0:%b}" if args.period == "month" else f"{p0:%d %b}"
            ax.plot(st.index + args.slot_min / 120, st["median"], color=cmap(i), lw=1.4,
                    label=f"{lab} ({days} d)")
        ax.set_title(args.names.get(rx, rx)); ax.set_xticks(range(0, 25, 3)); ax.set_xlim(0, 24)
        ax.set_xlabel(f"Hour of day ({args.tz_label})"); ax.grid(True, alpha=0.3)
        ax.legend(fontsize=8, ncol=2)
    axes[0][0].set_ylabel(f"Median {args.band} (processed)")
    fig.suptitle(f"{args.site} — median diurnal cycle per {args.period} ({args.mask_label})",
                 fontsize=12)
    fig.tight_layout()
    fig.savefig(out / f"{args.site}_{args.band}_diurnal_{args.period}_overview.png", dpi=args.dpi)
    plt.close(fig)
    if allrows:
        pd.concat(allrows).to_csv(out / f"{args.site}_{args.band}_diurnal_{args.period}.csv",
                                  index=False, float_format="%.5g")
    log.info("wrote diurnal figures and CSV to %s", out)


# ---------------------------------------------------------------------------
# season: daily mean VOD over the whole record, 95 % CI envelope
# ---------------------------------------------------------------------------

def daily_ci(ts: pd.Series, min_bins: int) -> pd.DataFrame:
    """Daily mean of a binned series with a t-based 95 % CI; the bins of a
    day are the samples. Days with fewer than min_bins bins -> NaN."""
    g = ts.dropna().groupby(ts.dropna().index.normalize())
    d = pd.DataFrame({"mean": g.mean(), "sd": g.std(), "n": g.size()})
    d["ci95"] = t_dist.ppf(0.975, (d["n"] - 1).clip(lower=1)) * d["sd"] / np.sqrt(d["n"])
    d.loc[d["n"] < min_bins, ["mean", "ci95"]] = np.nan
    return d


def cmd_season(args, data, out: Path) -> None:
    band, a = args.band, f"{args.band}_anom"
    start = args.start or min(d["Epoch"].min().date() for d in data.values())
    end = args.end or max(d["Epoch"].max().date() for d in data.values())
    days = pd.date_range(start, end, freq="D")
    fig, axes = plt.subplots(2, 1, figsize=(13, 8), sharex=True)
    rows = []
    for rx in args.receiver:
        d = data[rx]
        d = d[(d["Epoch"] >= pd.Timestamp(start)) & (d["Epoch"] < pd.Timestamp(end) + pd.Timedelta(days=1))]
        ts = d.set_index("Epoch")[[band, a]].resample(args.bin).mean()
        name = args.names.get(rx, rx)
        color = None
        for ax, col, what in [(axes[0], a, "processed"), (axes[1], band, "raw")]:
            dc = daily_ci(ts[col], args.min_bins).reindex(days)   # NaN days break the line
            x = dc.index + pd.Timedelta(hours=12)
            # whole-season mean with a 95 % CI across days
            v = dc["mean"].dropna()
            sm = v.mean()
            sci = t_dist.ppf(0.975, max(len(v) - 1, 1)) * v.std() / np.sqrt(len(v))
            l, = ax.plot(x, dc["mean"], lw=1.4, color=color,
                         label=f"{name}: season mean {sm:.3f} ± {sci:.3f} ({len(v)} days)")
            color = l.get_color()
            ax.fill_between(x, dc["mean"] - dc["ci95"], dc["mean"] + dc["ci95"],
                            color=color, alpha=0.25, lw=0)
            for t, m in args.swaps.get(rx, []):
                ax.axvline(t, color=color, ls=":", lw=1)
                if what == "processed":
                    ax.annotate(f"→ {m}", (t, 1), xycoords=("data", "axes fraction"),
                                xytext=(3, -12), textcoords="offset points", fontsize=8,
                                color=color)
            rows.append(dc.drop(columns="sd").rename_axis("date").reset_index()
                        .assign(receiver=rx, series=what))
    axes[0].set_ylabel(f"{band} processed (daily mean)")
    axes[1].set_ylabel(f"{band} raw (daily mean)")
    axes[0].set_title("Processed VOD (sky-cell baseline removed)", fontsize=11)
    axes[1].set_title("Raw VOD", fontsize=11)
    for ax in axes:
        ax.grid(True, alpha=0.3)
        ax.legend(fontsize=9, loc="upper left")
    axes[1].xaxis.set_major_formatter(mdates.DateFormatter("%d-%b"))
    fig.suptitle(f"{args.site} — daily mean {band}, {start:%d %b} – {end:%d %b %Y}; "
                 f"shading: 95 % CI ({args.bin} bins per day as samples)\n"
                 f"elevation ≥ {args.min_elev:g}°, {args.cell_res:g}° cells, {args.mask_label}; "
                 f"days with < {args.min_bins} bins left blank", fontsize=11)
    fig.tight_layout()
    p = out / f"{args.site}_{band}_season.png"
    fig.savefig(p, dpi=args.dpi)
    plt.close(fig)
    pd.concat(rows).to_csv(out / f"{args.site}_{band}_season_daily.csv", index=False,
                           float_format="%.5g")
    log.info("wrote %s and daily CSV", p.name)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", nargs="?", default="weekly", choices=["weekly", "diurnal", "season"])
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--receiver", action="append", required=True)
    ap.add_argument("--name", action="append", default=[], help="RX=Label")
    ap.add_argument("--band", default="VOD1", choices=["VOD1", "VOD2"])
    ap.add_argument("--start", type=_date, help="first day (local); default: first data day")
    ap.add_argument("--end", type=_date, help="last day, inclusive; default: last data day")
    ap.add_argument("--week-days", type=int, default=7)
    ap.add_argument("--min-days", type=int, default=3,
                    help="days a receiver needs in a week to be analysed (default 3)")
    ap.add_argument("--min-elev", type=float, default=20,
                    help="elevation cut after the baseline (default 20, notebook; paper: 10)")
    ap.add_argument("--min-bins", type=int, default=12,
                    help="season: time bins a day needs to be plotted (default 12 = 6 h)")
    ap.add_argument("--cell-res", type=float, default=1,
                    help="sky-cell size (deg) for the baseline (default 1)")
    ap.add_argument("--bin", default="30min", help="time bin, e.g. 30min or 1h")
    ap.add_argument("--predawn", default="04:00-06:00",
                    help="local, start inclusive / end exclusive (paper: 04:00-06:00)")
    ap.add_argument("--midday", default="12:00-14:00",
                    help="local, start inclusive / end exclusive (paper: 12:00-14:00)")
    ap.add_argument("--period", choices=["month", "week"], default="month",
                    help="diurnal: pool by calendar month (default) or --week-days blocks")
    ap.add_argument("--slot-min", type=int, default=15, help="diurnal: slot length (min)")
    ap.add_argument("--sky-mask", choices=["auto", "off"], default="auto",
                    help="drop canopy-gap sky cells found from dSNR (default auto)")
    ap.add_argument("--sky-k", type=float, default=2,
                    help="gap threshold = gap peak - k * noise sigma (default 2)")
    ap.add_argument("--sky-db", type=float,
                    help="fixed gap threshold in dB instead (cells above it are dropped)")
    ap.add_argument("--tz", default="America/Los_Angeles")
    ap.add_argument("--dpi", type=int, default=150)
    ap.add_argument("--vod-dir", default="~/gnss_staging/vod")
    ap.add_argument("--out-dir", help="default: <vod dir>/<site>/<command>")
    args = ap.parse_args()
    args.names = dict(n.split("=", 1) for n in args.name)
    specs = [parse_spec(r) for r in args.receiver]
    args.receiver = [k for k, _ in specs]
    args.swaps = {}
    args.predawn_w, args.midday_w = _window(args.predawn), _window(args.midday)
    args.tz_label = "local" if args.tz != "UTC" else "UTC"

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    vod_dir = Path(args.vod_dir).expanduser()
    out = (Path(args.out_dir).expanduser() if args.out_dir
           else vod_dir / args.site / args.command)
    out.mkdir(parents=True, exist_ok=True)
    args.mask_label = "gap cells masked" if args.sky_mask == "auto" else "no gap mask"

    import gnssvod as gv
    hemi = gv.hemibuild(args.cell_res)
    patches = None
    data = {}
    for rx, members in specs:
        df = load_receiver(vod_dir, args.site, rx, args.band, args.tz, hemi, members)
        args.swaps[rx] = df.attrs.get("swaps", [])
        if len(members) > 1:
            log.info("%s: joined record of %s", rx, " -> ".join(members))
        if args.sky_mask == "auto":
            # whole-record mask: the canopy is treated as fixed in time
            cells, info = sky_mask(df, args.band, args.sky_k, args.sky_db)
            mdir = vod_dir / args.site / "skymask"
            mdir.mkdir(parents=True, exist_ok=True)
            stem = mdir / f"{args.site}_{rx}_{args.band}_skymask"
            cells.to_csv(f"{stem}.csv", float_format="%.4g")
            if patches is None:
                patches = hemi.patches()
            plot_sky_mask(cells, info, patches,
                          f"{args.site} {args.names.get(rx, rx)} — canopy-gap mask "
                          f"({args.band}, {args.cell_res:g}° cells, all elevations)",
                          Path(f"{stem}.png"), args.dpi)
            log.info("%s sky mask: gap peak %.2f dB, sigma %.2f dB, threshold %.2f dB -> "
                     "%d of %d cells, %.1f %% of observations dropped", rx, info["mode_db"],
                     info["sigma_db"], info["threshold_db"], info["sky_cells"], info["cells"],
                     100 * info["obs_dropped"])
            df = df[~df["CellID"].map(cells["sky"]).fillna(False).astype(bool)]
        data[rx] = df = add_anomaly(df, args.band, args.min_elev)
        log.info("%s: %d values, %s to %s", rx, len(df), df["Epoch"].min().date(),
                 df["Epoch"].max().date())

    if args.command == "diurnal":
        cmd_diurnal(args, data, out)
        return 0
    if args.command == "season":
        cmd_season(args, data, out)
        return 0

    start = args.start or min(d["Epoch"].min().date() for d in data.values())
    end = args.end or max(d["Epoch"].max().date() for d in data.values())
    rows = []
    w0 = start
    while w0 <= end:
        w1 = min(w0 + timedelta(days=args.week_days - 1), end)
        rows += analyse_week(args, data, w0, w1, out)
        w0 = w1 + timedelta(days=1)

    summ = pd.DataFrame(rows)
    csv = out / f"{args.site}_{args.band}_weekly_summary.csv"
    summ.to_csv(csv, index=False, float_format="%.5g")
    log.info("wrote %s (%d rows)", csv.name, len(summ))
    if "delta_vod" in summ:
        summary_figure(args, summ, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
