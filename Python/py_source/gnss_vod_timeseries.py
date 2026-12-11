#!/usr/bin/env python3
"""
gnss_vod_timeseries.py - VOD time series exactly as in the gnssvod example
"Calculating and plotting VOD", section "Calculation of VOD time series"
(V. Humphrey, https://gnssvod.readthedocs.io/en/latest/examples/04_demo_gnss_vod.html).

The example's steps, unchanged:
  1. hemi = gv.hemibuild(2); vod = hemi.add_CellID(vod).drop(columns=['Azimuth','Elevation'])
  2. vod_avg = vod.groupby(['CellID']).agg(['mean', 'std', 'count'])   (columns flattened)
  3. vod_anom = vod.join(vod_avg, on='CellID')
     vod_anom['VODx_anom'] = vod_anom['VODx'] - vod_anom['VODx_mean']
  4. vod_ts = vod_anom.groupby(pd.Grouper(freq='1h', level='Epoch')).mean()
  5. vod_ts['VODx_anom'] = vod_ts['VODx_anom'] + vod_ts['VODx'].mean()

By default: no elevation cut, no sky mask, no minimum count per cell (the
example applies count > 40 only to its hemispheric plot), times in UTC as in
the data - i.e. exactly the example.

Optional additions (off by default), applied around the example's steps:
  --sky-mask auto  drop canopy-gap sky cells before step 2. Gap cells are found
                   from the whole record on the same 2 deg grid, by mean
                   forest - tower SNR difference (see gnss_weekly.py, "Sky
                   mask"); the mask figure / CSV are written next to the output.
  --min-elev 20    VODAnalysis_GVG.ipynb Step 3 order: the cell baseline (step 2)
                   still uses all elevations; values below min_elev are dropped
                   after the anomaly (step 3), before the hourly average (step 4),
                   so the mean added back (step 5) is that of the kept values.

Input: the output of gv.calc_vod for each forest receiver, as saved by
gnss_vod.py ({site}_{receiver}_vod_anom_YYYY-MM.parquet: Epoch, SV, VOD1, VOD2,
Azimuth, Elevation; the other columns in those files are not used). The
example's bands are VOD1 (S1/S1X/S1C) and VOD7; these receivers record L1/L2,
so the second band here is VOD2 (S2/S2X/S2C), as computed by gnss_vod.py.

Baseline period (--period):
  record  (default) one baseline over each receiver's whole record, i.e. the
          example's code applied to all the data at once
  month   the same code run separately for each calendar month. The example
          notes that for series of several months "the baseline should be
          regularly updated"; this is the simplest version of that.

Outputs (default <vod dir>/<site>/timeseries/):
  {site}_{receiver}_vod_timeseries_{period}[_elevNN][_masked].csv
                                                  vod_ts as the example builds
      it: hourly Epoch (UTC), VOD1, VOD1_anom, VOD2, VOD2_anom, then the
      example's other averaged columns (VODx_mean/std/count, CellID - hourly
      means of per-observation values, kept only for completeness)
  {site}_{receiver}_vod_timeseries_{period}.png   the example's comparison plot
      (VOD1 vs VOD1_anom)

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_vod_timeseries.py --receiver H --receiver I
    python Python/py_source/gnss_vod_timeseries.py --receiver H --receiver I --period month
    python Python/py_source/gnss_vod_timeseries.py --receiver H --receiver I --min-elev 20 --sky-mask auto
    python Python/py_source/gnss_vod_timeseries.py --receiver flox=Reach-07,ReachS-Me4,MD --min-elev 20 --sky-mask auto

--receiver NAME=RX1,RX2,... joins successive receivers that view the same trees
into one record called NAME: one sky mask and one per-cell baseline for all of
them, so a change of unit does not shift the level (see gnss_weekly.py).
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

log = logging.getLogger("gnss_vod_timeseries")

BANDS = ["VOD1", "VOD2"]
FREQ = "1h"   # the example's hourly average (--freq)


def load_vod(vod_dir: Path, site: str, members: list[str]) -> pd.DataFrame:
    """calc_vod output for one receiver, or for several successive receivers
    joined into one record: index (Epoch, SV), columns VOD1, VOD2, Azimuth,
    Elevation - the same structure gv.calc_vod returns."""
    from gnss_weekly import member_files
    df = pd.concat(pd.read_parquet(f, columns=["Epoch", "SV", *BANDS, "Azimuth", "Elevation"])
                   for f in member_files(vod_dir, site, members))
    df = df.set_index(["Epoch", "SV"]).sort_index()
    return df[~df.index.duplicated(keep="first")]


def vod_timeseries(vod: pd.DataFrame, min_elev=None) -> pd.DataFrame:
    """The example's code, step for step. vod already has CellID (step 1) and
    still carries Elevation for the optional min_elev cut."""
    elev = vod.pop("Elevation")
    # get average value per grid cell
    vod_avg = vod.groupby(["CellID"]).agg(["mean", "std", "count"])
    # flatten the columns
    vod_avg.columns = ["_".join(x) for x in vod_avg.columns.to_flat_index()]
    # merge statistics with the original VOD measurements
    vod_anom = vod.join(vod_avg, on="CellID")
    for b in BANDS:
        vod_anom[f"{b}_anom"] = vod_anom[b] - vod_anom[f"{b}_mean"]
    if min_elev is not None:
        # notebook Step 3: elevation filter after the anomaly
        vod_anom = vod_anom[elev >= min_elev]
    # hourly average
    vod_ts = vod_anom.groupby(pd.Grouper(freq=FREQ, level="Epoch")).mean()
    # add the mean VOD back, otherwise the anomaly series is centred on zero
    for b in BANDS:
        vod_ts[f"{b}_anom"] = vod_ts[f"{b}_anom"] + vod_ts[b].mean()
    return vod_ts


def plot(vod_ts: pd.DataFrame, title: str, path: Path) -> None:
    """The example's comparison plot, widened for a longer record."""
    width = max(10, min(30, len(vod_ts) / 150))
    fig, ax = plt.subplots(1, figsize=(width, 5))
    for iname in ["VOD1", "VOD1_anom"]:
        ax.plot(vod_ts.index.get_level_values("Epoch"), vod_ts[iname], label=iname, lw=0.8)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d-%b"))
    ax.set_ylabel("GNSS-VOD (L1)")
    ax.legend()
    ax.set_title(title)
    fig.savefig(path, facecolor="white", transparent=False, bbox_inches="tight", dpi=150)
    plt.close(fig)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--receiver", action="append", required=True)
    ap.add_argument("--period", choices=["record", "month"], default="record",
                    help="baseline over the whole record (default) or per calendar month")
    ap.add_argument("--vod-dir", default="~/gnss_staging/vod")
    ap.add_argument("--out-dir", help="default: <vod dir>/<site>/timeseries")
    ap.add_argument("--no-plot", action="store_true")
    ap.add_argument("--min-elev", type=float,
                    help="drop values below this elevation after the anomaly (off by default)")
    ap.add_argument("--sky-mask", choices=["off", "auto"], default="off",
                    help="drop canopy-gap sky cells (off by default)")
    ap.add_argument("--sky-k", type=float, default=2)
    ap.add_argument("--sky-db", type=float)
    ap.add_argument("--freq", default="1h", help="time-series average (example: 1h)")
    args = ap.parse_args()
    global FREQ
    FREQ = args.freq
    tag = args.period
    if args.freq != "1h":
        tag += f"_{args.freq}"
    if args.min_elev is not None:
        tag += f"_elev{args.min_elev:g}"
    if args.sky_mask == "auto":
        tag += "_masked"

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    import gnssvod as gv
    hemi = gv.hemibuild(2)
    vod_dir = Path(args.vod_dir).expanduser()
    out = Path(args.out_dir).expanduser() if args.out_dir else vod_dir / args.site / "timeseries"
    out.mkdir(parents=True, exist_ok=True)

    from gnss_weekly import parse_spec
    for rx, members in map(parse_spec, args.receiver):
        vod = load_vod(vod_dir, args.site, members)
        if len(members) > 1:
            log.info("%s: joined record of %s", rx, " -> ".join(members))
        log.info("%s: %d VOD values, %s to %s", rx, len(vod),
                 vod.index.get_level_values("Epoch").min(), vod.index.get_level_values("Epoch").max())
        # step 1: classify vod into grid cells (Azimuth no longer needed)
        vod = hemi.add_CellID(vod).drop(columns=["Azimuth"])
        if args.sky_mask == "auto":
            from gnss_weekly import plot_sky_mask, sky_mask
            cells, info = sky_mask(vod, "VOD1", args.sky_k, args.sky_db)
            mstem = out / f"{args.site}_{rx}_skymask_2deg"
            cells.to_csv(f"{mstem}.csv", float_format="%.4g")
            plot_sky_mask(cells, info, hemi.patches(),
                          f"{args.site} {rx} — canopy-gap mask (VOD1, 2° cells, all elevations)",
                          Path(f"{mstem}.png"), 150)
            vod = vod[~vod["CellID"].map(cells["sky"]).fillna(False).astype(bool)]
            log.info("%s sky mask: threshold %.2f dB, %d of %d cells, %.1f %% of values dropped",
                     rx, info["threshold_db"], info["sky_cells"], info["cells"],
                     100 * info["obs_dropped"])
        if args.period == "record":
            vod_ts = vod_timeseries(vod, args.min_elev)
        else:
            months = vod.index.get_level_values("Epoch").to_period("M")
            vod_ts = pd.concat(vod_timeseries(vod[months == m], args.min_elev)
                               for m in months.unique())
        # the example's key columns first; then its other averaged columns
        first = ["VOD1", "VOD1_anom", "VOD2", "VOD2_anom"]
        vod_ts = vod_ts[first + [c for c in vod_ts.columns if c not in first]]
        stem = out / f"{args.site}_{rx}_vod_timeseries_{tag}"
        vod_ts.to_csv(f"{stem}.csv", float_format="%.6g", index_label="Epoch_UTC")
        log.info("%s: %d rows of %s (%d with VOD1) -> %s.csv", rx, len(vod_ts), FREQ,
                 vod_ts["VOD1"].notna().sum(), stem.name)
        if not args.no_plot:
            plot(vod_ts, f"GNSS-VOD at {args.site} {rx} ({tag.replace('_', ', ')})",
                 Path(f"{stem}.png"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
