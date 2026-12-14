#!/usr/bin/env python3
"""
gnss_tower.py - daily GNSS-VOD against the site's flux tower and soil moisture.

Inputs (default folder: Box Project_MetoliusGNSS/SiteData/<site>/, newest file
of each kind):
  US*.csv        AmeriFlux-style half-hourly tower file (TIMESTAMP_START,
                 local standard time, -9999 = missing). Used: TA_1_1_1 (air
                 temperature, deg C), VPD (hPa), SW_IN_1_1_1 (W m-2), ET
                 (mm h-1) and FH2O (mmol m-2 s-1). ET and FH2O are the same
                 water flux in two units (ET = 0.0648 x FH2O): gaps in ET are
                 filled from FH2O and one ET series is analysed.
  *SoilVue*.csv  Campbell TOA5 file of the sub-canopy SoilVue profiles (VWC at
                 5-100 cm, 3 probes). Zero readings are treated as missing.
                 Layers: 0-10 cm (5, 10), 20-40 cm (20, 30, 40) and 50-100 cm
                 (50, 60, 75, 100), mean over depths and probes.
VOD: the 15-min masked record of each stand
  (timeseries/<site>_<stand>_vod_timeseries_record_15min_elev20_masked.csv),
  put on the level of the season daily series (as on the website), and the
  season daily CSV for the common-mode spike days.

Frozen canopy. VOD drops 0.1-0.25 on nights below about -1 deg C: it falls
2-3 h after air temperature goes below 0 and recovers about 1 h after it rises
above 0 (water in needles and branches freezing). A 15-min VOD value is
flagged frozen when tower air temperature was below 0 deg C at any time in the
2 h up to it; frozen values are left out of the daily VOD. Days without tower
temperature get no daily VOD (frozen state unknown).

Daily series (local standard time days):
  VOD        mean of unfrozen 15-min values (>= 48 of 96)
  VOD_pd     pre-dawn mean, 00:00-05:00, unfrozen (>= 12 values)
  TA, TA_min daily mean and minimum air temperature
  VPD_day    mean VPD while SW_IN > 10 W m-2, kPa
  ET         daily total, mm d-1 (>= 36 of 48 half-hours, scaled to 48)
  VWC_*      daily mean volumetric water content per layer, m3 m-3

Correlations per stand and driver (Pearson r, Spearman rho, n, n_eff and p
with the lag-1 effective sample size, Bretherton et al. 1999):
  no spikes   daily values, common-mode spike days dropped
  day-to-day  departures of both series from their 15-day running median
              (spike days dropped): the seasonal cycle removed

Outputs (default <vod dir>/<site>/tower/):
  {site}_VOD1_tower_daily.csv         joined daily table with spike flag
  {site}_VOD1_tower_correlation.csv   the correlation table
  {site}_VOD1_tower_freeze.csv        morning dip by night minimum temperature
  {site}_VOD1_tower_timeseries.png    VOD, air temperature, VPD, ET, soil water
  {site}_VOD1_tower_scatter.png       VOD against every driver, per stand
  {site}_VOD1_tower_scatter_departures.png   the same on day-to-day departures
  {site}_VOD1_tower_freeze.png        composite of freezing nights
  {site}_VOD1_tower_wetting.csv/.png  VOD after rain (wetting) events
  {site}_VOD1_tower_dew.csv, _dew_stats.csv     overnight VOD change by night humidity
  {site}_VOD1_tower_midday.csv, _midday_rho.csv midday minus pre-dawn VOD by VPD

Surface water and water status tests:
  wetting   rain events marked by 0-10 cm soil water rising > 0.004 m3 m-3
            in 3 h (no rain gauge); events with a rise >= 0.01 are tabulated:
            VOD (hourly mean of stands) minus its 48 h pre-event mean, at lags
  dew       overnight and morning VOD change by the night's highest RH
            (>= 95 %: dew likely); cold nights and wetting events left out
  midday    midday (12-16 h) minus pre-dawn (03-06 h) VOD on dry days (RH
            < 95 %): water stress would deepen the midday drop with VPD

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_tower.py --name "flox=Stand 1"
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.ticker  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gnss_phenocam import corr  # noqa: E402
from gnss_site_data import COLORS, GRID, INK, INK2, TAG, spike_days, to_season_level  # noqa: E402

log = logging.getLogger("gnss_tower")
BOX = "~/Library/CloudStorage/Box-Box/Project_MetoliusGNSS/SiteData"
WIN = 15
ET_PER_FH2O = 0.0648            # mm h-1 per mmol m-2 s-1 (18.015 g mol-1 x 3.6)
FREEZE_LAG = pd.Timedelta(hours=2)
LAYERS = {"VWC_0_10": (5, 10), "VWC_20_40": (20, 30, 40), "VWC_50_100": (50, 60, 75, 100)}
DRIVERS = [  # column, axis label
    ("VPD_day", "VPD, daytime (kPa)"),
    ("ET", "ET (mm d⁻¹)"),
    ("VWC_0_10", "Soil water 0–10 cm (m³ m⁻³)"),
    ("VWC_20_40", "Soil water 20–40 cm (m³ m⁻³)"),
    ("VWC_50_100", "Soil water 50–100 cm (m³ m⁻³)"),
    ("TA", "Air temperature, daily mean (°C)"),
]


def newest(folder: Path, pattern: str) -> Path:
    files = sorted(folder.glob(pattern), key=lambda p: p.stat().st_mtime)
    if not files:
        sys.exit(f"no {pattern} in {folder}")
    return files[-1]


def read_tower(f: Path) -> pd.DataFrame:
    fx = pd.read_csv(f, na_values=[-9999, "-9999"])
    fx.index = pd.to_datetime(fx["TIMESTAMP_START"].astype(str), format="%Y%m%d%H%M")
    et = fx["ET"].fillna(fx["FH2O"] * ET_PER_FH2O) if "FH2O" in fx else fx["ET"]
    return pd.DataFrame({"TA": fx["TA_1_1_1"], "RH": fx["RH_1_1_1"], "VPD": fx["VPD"] / 10,
                         "SW": fx["SW_IN_1_1_1"], "ET": et})


def read_soil(f: Path) -> pd.DataFrame:
    sv = pd.read_csv(f, skiprows=[0, 2, 3], na_values=["NAN"], low_memory=False)
    sv.index = pd.to_datetime(sv["TIMESTAMP"], format="mixed")
    cols = [c for c in sv.columns if c.startswith("VWC_")]
    v = sv[cols].apply(pd.to_numeric, errors="coerce").where(lambda x: x > 0)
    depth = {c: int(c.split("_")[1].removesuffix("cm")) for c in cols}
    return pd.DataFrame({k: v[[c for c in cols if depth[c] in ds]].mean(axis=1) for k, ds in LAYERS.items()})


def frozen_flag(index: pd.DatetimeIndex, ta: pd.Series) -> pd.Series:
    """True where air temperature was below 0 at any time in the 2 h up to t;
    NaN where tower temperature is missing."""
    cold = (ta < 0).astype(float).where(ta.notna())
    cold = cold.resample("15min").ffill(limit=1)
    roll = cold.rolling(FREEZE_LAG + pd.Timedelta(minutes=15), min_periods=1).max()
    return roll.reindex(index)


def daily_drivers(tw: pd.DataFrame, soil: pd.DataFrame) -> pd.DataFrame:
    day = tw.resample("D")
    etn = tw["ET"].resample("D").count()
    et = (tw["ET"].resample("D").sum() * 0.5 * 48 / etn).where(etn >= 36)
    d = pd.DataFrame({"TA": day["TA"].mean().where(day["TA"].count() >= 36),
                      "TA_min": day["TA"].min().where(day["TA"].count() >= 36),
                      "VPD_day": tw["VPD"].where(tw["SW"] > 10).resample("D").mean(),
                      "ET": et})
    return d.join(soil.resample("D").mean(), how="outer")


def freeze_dips(v: pd.DataFrame, ta: pd.Series) -> pd.DataFrame:
    """Per local day: mean VOD 03-08 minus 13-19, and the 00-09 minimum air temperature."""
    rows = []
    for day, g in v.groupby(v.index.normalize()):
        h = g.index.hour
        t = ta[day:day + pd.Timedelta(hours=9)]
        if t.notna().sum() < 12:
            continue
        rows.append(dict(date=day, tmin=t.min(),
                         **(g[(h >= 3) & (h < 8)].mean() - g[(h >= 13) & (h < 19)].mean())))
    return pd.DataFrame(rows).set_index("date")


WET_JUMP = 0.004        # 0-10 cm VWC rise within 3 h that marks a wetting (rain) event
BIG_JUMP = 0.01         # events at least this large are tabulated
LAGS = [3, 6, 12, 24, 48, 72, 96, 144]


def wetting_events(vh: pd.DataFrame, vwc: pd.Series, rh: pd.Series) -> tuple[pd.DataFrame, list]:
    """Rain events from jumps in 0-10 cm soil water (no rain gauge). For each,
    VOD (hourly, unfrozen) minus each stand's mean over the 48 h before, averaged over stands, at
    fixed lags, and whether the air was saturated again later (more rain)."""
    sh = vwc.resample("1h").mean()
    inc = sh.diff(3)
    ev, last = [], None
    for t in inc.index[inc > WET_JUMP]:
        if last is None or t - last > pd.Timedelta(hours=48):
            ev.append(t - pd.Timedelta(hours=3))
        last = t
    rows, curves = [], []
    rhh = rh.resample("1h").mean()
    for t0 in ev:
        pre = slice(t0 - pd.Timedelta(hours=48), t0)
        jump = (sh[t0:t0 + pd.Timedelta(hours=24)] - sh[pre].mean()).max()
        base = vh[pre]
        w = vh[t0 - pd.Timedelta(hours=24):t0 + pd.Timedelta(hours=168)]
        if jump < BIG_JUMP or base.count().max() < 24 or w.count().max() < 100:
            continue
        # each stand against its own baseline, then the mean of the stands with data
        x = (w - base.mean().where(base.count() >= 24)).mean(axis=1)
        x = x.rolling(3, center=True, min_periods=1).mean()
        x.index = (x.index - t0) / pd.Timedelta(hours=1)
        later = rhh[t0 + pd.Timedelta(hours=24):t0 + pd.Timedelta(hours=144)]
        rows.append(dict(onset=f"{t0:%Y-%m-%d %H:%M}", soil_jump=jump,
                         peak=x.loc[0:24].max(), peak_h=x.loc[0:24].idxmax(),
                         **{f"h{lag}": x.reindex([lag]).iloc[0] for lag in LAGS},
                         more_rain_within_6d=bool((later >= 95).sum() >= 3)))
        curves.append(x.rename(f"{t0:%d %b}"))
    return pd.DataFrame(rows), curves


def dew_nights(vh: pd.DataFrame, ta: pd.Series, rh: pd.Series, events: list) -> tuple[pd.DataFrame, dict]:
    """Overnight (20-23 h -> 04-07 h) and morning (04-07 h -> 10-14 h) VOD change
    by the night's highest relative humidity; nights <= 0.5 deg C and within
    36 h of a wetting event left out."""
    from scipy import stats
    rows = []
    for day in pd.date_range(vh.index.min().normalize() + pd.Timedelta(days=1), ta.index.max().normalize()):
        t = ta[day:day + pd.Timedelta(hours=7)]
        if t.notna().sum() < 12 or t.min() <= 0.5:
            continue
        if any(abs((e - day) / pd.Timedelta(hours=1)) < 36 for e in events):
            continue
        m = lambda a, b: vh[day + pd.Timedelta(hours=a):day + pd.Timedelta(hours=b)].mean()  # noqa: E731
        rows.append(dict(rhmax=rh[day:day + pd.Timedelta(hours=7)].max(),
                         night=(m(4, 6) - m(-4, -1)).mean(), morning=(m(10, 13) - m(4, 6)).mean()))
    n = pd.DataFrame(rows).dropna()
    cls = pd.cut(n["rhmax"], [0, 80, 90, 95, 101], labels=["< 80", "80-90", "90-95", ">= 95 (dew likely)"])
    t = n.groupby(cls, observed=True).agg(nights=("night", "size"), overnight=("night", "mean"),
                                           morning=("morning", "mean"))
    dew = n["rhmax"] >= 95
    st = dict(n_dew=int(dew.sum()), sd_other=n.loc[~dew, "night"].std(),
              p_overnight=stats.mannwhitneyu(n.loc[dew, "night"], n.loc[~dew, "night"]).pvalue if dew.sum() > 2 else np.nan,
              p_morning=stats.mannwhitneyu(n.loc[dew, "morning"], n.loc[~dew, "morning"]).pvalue if dew.sum() > 2 else np.nan)
    return t.rename_axis("night_max_RH").reset_index(), st


def midday_test(vu: pd.DataFrame, tw: pd.DataFrame, order: list) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Midday (12-16 h) minus pre-dawn (03-06 h) VOD on dry days (RH < 95 % all
    day, no frozen values), by midday VPD: a water-status signal would show
    as a midday drop that deepens with VPD."""
    from scipy import stats
    rows = []
    for day, g in vu.groupby(vu.index.normalize()):
        if tw["RH"][day:day + pd.Timedelta(hours=23, minutes=30)].max() >= 95:
            continue
        h = g.index.hour
        pre, mid = g[(h >= 3) & (h < 6)], g[(h >= 12) & (h < 16)]
        if pre.count().min() < 8 or mid.count().min() < 10:
            continue
        vpd = tw["VPD"][day + pd.Timedelta(hours=12):day + pd.Timedelta(hours=16)].mean()
        rows.append(dict(vpd=vpd, **(mid.mean() - pre.mean())))
    d = pd.DataFrame(rows).dropna()
    d["mean"] = d[order].mean(axis=1)
    t = d.groupby(pd.cut(d["vpd"], [0, 1, 2, 3, 6]), observed=True).agg(
        days=("vpd", "size"), **{c: (c, "mean") for c in [*order, "mean"]})
    t.index = [f"{iv.left:g}-{iv.right:g}" for iv in t.index]
    rho = pd.DataFrame([dict(stand=c, n=len(d), **dict(zip(["rho", "p"], stats.spearmanr(d["vpd"], d[c]))))
                        for c in [*order, "mean"]])
    return t.rename_axis("midday_VPD_kPa").reset_index(), rho


def style(ax) -> None:
    ax.grid(color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(INK2)
    ax.tick_params(colors=INK2, labelsize=8.5)


def scatter_grid(x: pd.DataFrame, y: pd.DataFrame, spike, res, kind, order, names, title, out, dpi):
    nr, nc = len(DRIVERS), len(order)
    fig, axs = plt.subplots(nr, nc, figsize=(3.6 * nc + 1.2, 2.55 * nr), squeeze=False)
    months = x.index.month
    sc = None
    for i, (col, lab) in enumerate(DRIVERS):
        for j, rx in enumerate(order):
            ax = axs[i, j]
            style(ax)
            ok = x[col].notna() & y[rx].notna()
            if spike is not None:
                sp = ok & spike
                ax.scatter(x.loc[sp, col], y.loc[sp, rx], s=14, facecolors="none", edgecolors="0.6",
                           lw=0.7, label="common-mode spike day")
                ok = ok & ~spike
            sc = ax.scatter(x.loc[ok, col], y.loc[ok, rx], c=months[ok], cmap="viridis", s=11,
                            vmin=5, vmax=12, lw=0)
            q = res.query("stand == @rx and driver == @col and series == @kind")
            if len(q) and pd.notna(q["r"].iloc[0]):
                r = q.iloc[0]
                ax.set_title(f"r = {r['r']:+.2f}, p = {r['p_eff']:.3f} (n {r['n']:.0f}, n_eff {r['n_eff']:.0f})",
                             fontsize=8.5, color=INK)
            if i == 0:
                ax.annotate(names.get(rx, rx), (0.5, 1.32), xycoords="axes fraction", ha="center",
                            fontsize=11.5, weight="bold", color=COLORS[j % len(COLORS)])
            if j == 0:
                ax.set_ylabel("VOD1" if kind != "day-to-day" else "VOD1 departure", fontsize=9, color=INK)
            ax.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(5))
            ax.set_xlabel(lab if kind != "day-to-day" else f"{lab}, departure", fontsize=8.5, color=INK2)
    fig.suptitle(title, fontsize=13, color=INK, y=1.0)
    fig.tight_layout(rect=(0, 0, 0.93, 0.985), h_pad=1.6)
    if sc is not None:
        cax = fig.add_axes((0.945, 0.35, 0.012, 0.3))
        cb = fig.colorbar(sc, cax=cax)
        cb.set_label("month", fontsize=9)
        cb.set_ticks(range(5, 13))
        cb.set_ticklabels(["May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], fontsize=8)
    fig.savefig(out, dpi=dpi, bbox_inches="tight")
    plt.close(fig)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--site-data", default=BOX, help="folder holding <site>/ tower and soil files")
    ap.add_argument("--tower", help="tower CSV (default: newest US*.csv in the site folder)")
    ap.add_argument("--soil", help="SoilVue CSV (default: newest *SoilVue*.csv)")
    ap.add_argument("--utc-offset", type=float, default=-8, help="hours, of the tower's local standard time")
    ap.add_argument("--name", action="append", default=[], help="RX=Label")
    ap.add_argument("--vod-dir", default="~/gnss_staging/vod")
    ap.add_argument("--out-dir")
    ap.add_argument("--dpi", type=int, default=140)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    vod = Path(args.vod_dir).expanduser()
    out = Path(args.out_dir).expanduser() if args.out_dir else vod / args.site / "tower"
    out.mkdir(parents=True, exist_ok=True)
    names = {k: v.split(":")[0] for k, v in (n.split("=", 1) for n in args.name)}  # "Stand 1: ..." -> "Stand 1"
    folder = Path(args.site_data).expanduser() / args.site
    tf = Path(args.tower) if args.tower else newest(folder, "US*.csv")
    sf = Path(args.soil) if args.soil else newest(folder, "*SoilVue*.csv")
    tw, soil = read_tower(tf), read_soil(sf)
    log.info("tower %s: %s to %s", tf.name, tw.index.min(), tw.index.max())
    log.info("soil  %s: %s to %s", sf.name, soil.index.min(), soil.index.max())

    # VOD: 15-min per stand, to local standard time and the season level
    season = pd.read_csv(vod / args.site / "season" / f"{args.site}_VOD1_season_daily.csv")
    season = season[season["series"] == "processed"]
    order = list(dict.fromkeys(season["receiver"]))
    lst = pd.Timedelta(hours=args.utc_offset)
    v = {}
    for rx in order:
        f = vod / args.site / "timeseries" / f"{args.site}_{rx}_vod_timeseries_{TAG}.csv"
        s = pd.read_csv(f, usecols=["Epoch_UTC", "VOD1_anom"], parse_dates=["Epoch_UTC"])
        s = s.set_index("Epoch_UTC")["VOD1_anom"].tz_localize("UTC")
        sd = season[season["receiver"] == rx].set_index("date")["mean"]
        s = to_season_level(s, sd, f"Etc/GMT{-int(args.utc_offset):+d}")
        s.index = s.index.tz_localize(None) + lst
        v[rx] = s
    v = pd.DataFrame(v)
    frz = frozen_flag(v.index, tw["TA"])
    log.info("%d of %d 15-min values with tower temperature flagged frozen",
             int((frz == 1).sum()), int(frz.notna().sum()))
    vu = v.where(frz == 0)
    h = vu.index.hour
    cnt = vu.resample("D").count()
    vd = vu.resample("D").mean().where(cnt >= 48)
    pd_ = vu[h < 5].resample("D").mean().where(vu[h < 5].resample("D").count() >= 12)

    drv = daily_drivers(tw, soil)
    idx = pd.date_range(vd.index.min(), min(vd.index.max(), drv.index.max()), freq="D")
    vd, pd_, drv = vd.reindex(idx), pd_.reindex(idx), drv.reindex(idx)
    spike = pd.Series(idx.isin(spike_days(season)), index=idx)
    log.info("%d days, %d common-mode spike days", len(idx), int(spike.sum()))

    # correlations
    dep = lambda d: d - d.rolling(WIN, center=True, min_periods=8).median()  # noqa: E731
    vs, ds = vd.where(~spike, axis=0), drv.where(~spike, axis=0)
    vdep, ddep = dep(vs), dep(ds)
    rows = []
    for rx in order:
        for col, _ in DRIVERS:
            for kind, x, y in [("no spikes", vs[rx], ds[col]), ("day-to-day", vdep[rx], ddep[col])]:
                rows.append(dict(stand=rx, driver=col, series=kind, **corr(x, y)))
            rows.append(dict(stand=rx, driver=col, series="pre-dawn, no spikes",
                             **corr(pd_[rx].where(~spike), ds[col])))
    res = pd.DataFrame(rows)
    res.to_csv(out / f"{args.site}_VOD1_tower_correlation.csv", index=False, float_format="%.4g")
    pd.concat([vd.add_prefix("VOD1_"), pd_.add_prefix("VOD1_predawn_"), drv,
               spike.rename("vod_spike")], axis=1).rename_axis("date").to_csv(
        out / f"{args.site}_VOD1_tower_daily.csv", float_format="%.5g")

    # freeze: morning dip by night minimum temperature
    dips = freeze_dips(v, tw["TA"])
    dips["all"] = dips[order].mean(axis=1)
    bins = [-40, -6, -3, -1, 0, 1, 3, 6, 50]
    ft = dips.groupby(pd.cut(dips["tmin"], bins), observed=True).agg(
        nights=("all", "size"), **{c: (c, "mean") for c in [*order, "all"]})
    ft.index = [f"{iv.left:g} to {iv.right:g}" for iv in ft.index]
    ft.rename_axis("night_min_TA_C").to_csv(out / f"{args.site}_VOD1_tower_freeze.csv", float_format="%.4f")

    # figure 1: time series
    panels = [("VOD", "VOD1 (daily, unfrozen)"), ("TA", "Air temperature (°C)"), ("VPD_day", "VPD, daytime (kPa)"),
              ("ET", "ET (mm d⁻¹)"), ("VWC", "Soil water (m³ m⁻³)")]
    fig, axs = plt.subplots(len(panels), 1, figsize=(12, 2.3 * len(panels)), sharex=True)
    for ax, (key, lab) in zip(axs, panels):
        style(ax)
        ax.set_ylabel(lab, fontsize=9.5, color=INK)
        if key == "VOD":
            for j, rx in enumerate(order):
                ax.plot(idx, vd[rx], color=COLORS[j % 3], lw=1.6, label=names.get(rx, rx))
            ax.scatter(idx[spike], np.full(int(spike.sum()), np.nanmin(vd.values) - 0.01), marker="|",
                       s=50, color="0.45", label="common-mode spike day")
            ax.legend(fontsize=8.5, ncol=4, frameon=False, loc="upper left")
        elif key == "TA":
            ax.plot(idx, drv["TA"], color=INK, lw=1.4, label="daily mean")
            ax.plot(idx, drv["TA_min"], color=INK2, lw=0.9, ls="--", label="daily minimum")
            ax.axhline(0, color="#257de0", lw=0.8)
            fr = drv["TA_min"] < -1
            ax.scatter(idx[fr], drv["TA_min"][fr], s=14, color="#257de0", zorder=3,
                       label="night below −1 °C (VOD flagged frozen)")
            ax.legend(fontsize=8.5, ncol=3, frameon=False, loc="lower left")
        elif key == "VWC":
            for (col, _), c in zip(LAYERS.items(), ["#9ecae1", "#4292c6", "#08519c"]):
                ax.plot(idx, drv[col], color=c, lw=1.6, label=col.replace("VWC_", "").replace("_", "–") + " cm")
            ax.legend(fontsize=8.5, ncol=3, frameon=False, loc="upper right")
        else:
            ax.plot(idx, drv[key], color=INK, lw=1.2)
    axs[-1].xaxis.set_major_formatter(mdates.DateFormatter("%d-%b"))
    fig.suptitle(f"{args.site}: GNSS-VOD, flux tower and soil water, {idx.min():%d %b} – {idx.max():%d %b %Y} "
                 "(local standard time)", fontsize=12.5, color=INK)
    fig.tight_layout()
    fig.savefig(out / f"{args.site}_VOD1_tower_timeseries.png", dpi=args.dpi)
    plt.close(fig)

    # figures 2-3: scatter grids
    scatter_grid(drv, vd, spike, res, "no spikes", order, names,
                 f"{args.site}: daily VOD1 against tower and soil (grey rings: spike days, not in r)",
                 out / f"{args.site}_VOD1_tower_scatter.png", args.dpi)
    scatter_grid(ddep, vdep, None, res, "day-to-day", order, names,
                 f"{args.site}: day-to-day departures from the 15-day running median (spike days dropped)",
                 out / f"{args.site}_VOD1_tower_scatter_departures.png", args.dpi)

    # figure 4: freezing-night composite
    cold = dips.index[dips["tmin"] <= -1]
    if len(cold):
        comp = []
        for d in cold:
            w = slice(d - pd.Timedelta(hours=6), d + pd.Timedelta(hours=14))
            base = v[d - pd.Timedelta(hours=11):d - pd.Timedelta(hours=5)].mean()
            x = (v[w] - base).resample("1h").mean().assign(TA=tw["TA"][w].resample("1h").mean())
            x.index = (x.index - d) / pd.Timedelta(hours=1)
            comp.append(x)
        c = pd.concat(comp).groupby(level=0).mean()
        fig, (a1, a2) = plt.subplots(2, 1, figsize=(8.5, 5.6), sharex=True, height_ratios=[1, 1.4])
        for ax in (a1, a2):
            style(ax)
        a1.plot(c.index, c["TA"], color=INK, lw=1.6)
        a1.axhline(0, color="#257de0", lw=0.8)
        a1.set_ylabel("Air temperature (°C)", fontsize=9.5)
        for j, rx in enumerate(order):
            a2.plot(c.index, c[rx], color=COLORS[j % 3], lw=1.8, label=names.get(rx, rx))
        a2.axhline(0, color=INK2, lw=0.8)
        a2.set_ylabel("VOD1 minus previous\nafternoon (13–19 h)", fontsize=9.5)
        a2.set_xlabel("hours from local midnight", fontsize=9.5)
        a2.legend(fontsize=8.5, frameon=False)
        fig.suptitle(f"{args.site}: mean of {len(cold)} nights below −1 °C "
                     f"({', '.join(d.strftime('%d %b') for d in cold)})", fontsize=11, color=INK)
        fig.tight_layout()
        fig.savefig(out / f"{args.site}_VOD1_tower_freeze.png", dpi=args.dpi)
        plt.close(fig)

    # surface water and water status tests
    vh = vu.resample("1h").mean()          # per stand; stands are averaged after differencing
    wet, curves = wetting_events(vh, soil["VWC_0_10"], tw["RH"])
    wet.to_csv(out / f"{args.site}_VOD1_tower_wetting.csv", index=False, float_format="%.4f")
    evt = [pd.Timestamp(o) for o in wet["onset"]] if len(wet) else []
    # dew test excludes every wetting event, small ones included
    sh = soil["VWC_0_10"].resample("1h").mean()
    small = list(sh.index[sh.diff(3) > WET_JUMP])
    dew, dst = dew_nights(vh, tw["TA"], tw["RH"], small + evt)
    dew.to_csv(out / f"{args.site}_VOD1_tower_dew.csv", index=False, float_format="%.4f")
    pd.Series(dst).to_csv(out / f"{args.site}_VOD1_tower_dew_stats.csv", header=["value"], float_format="%.4g")
    mt, mrho = midday_test(vu, tw, order)
    mt.to_csv(out / f"{args.site}_VOD1_tower_midday.csv", index=False, float_format="%.4f")
    mrho.to_csv(out / f"{args.site}_VOD1_tower_midday_rho.csv", index=False, float_format="%.4g")
    if curves:
        fig, ax = plt.subplots(figsize=(9, 3.8))
        style(ax)
        for c, col in zip(curves, ["#257de0", "#f47230", "#00b894", "#8e6bd8", "#c94f7c", "#6b7a8f"]):
            ax.plot(c.index, c.values, lw=1.6, color=col, label=c.name)
        ax.axhline(0, color=INK2, lw=0.8)
        ax.axvline(0, color=INK2, lw=0.8, ls=":")
        ax.set_xlabel("hours from the soil-water jump (rain onset)", fontsize=9.5)
        ax.set_ylabel("VOD1 minus the 48 h before\n(mean of stands, 3-h smoothed)", fontsize=9.5)
        ax.legend(fontsize=8.5, frameon=False, title="event", title_fontsize=8.5)
        ax.set_title(f"{args.site}: VOD after wetting events (0–10 cm soil water +{BIG_JUMP} m³ m⁻³ or more)",
                     fontsize=11, color=INK)
        fig.tight_layout()
        fig.savefig(out / f"{args.site}_VOD1_tower_wetting.png", dpi=args.dpi)
        plt.close(fig)
    log.info("wrote tower figures and tables to %s", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
