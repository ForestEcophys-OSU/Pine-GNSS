#!/usr/bin/env python3
"""
gnss_vod_diurnal.py - the VODAnalysis_GVG.ipynb diurnal analyses, run on the
anomaly time series made by gnss_vod_timeseries.py (the gnssvod example's
"Calculation of VOD time series", optionally with --min-elev and --sky-mask).

Input: {site}_{receiver}_vod_timeseries_{tag}.csv (hourly by default), e.g.
tag = record_elev20_masked. The UTC epochs are converted to local time (--tz)
so predawn / midday and hour of day are local.

Analyses (same code and figure layout as gnss_weekly.py, which this imports):
  weekly figures, one per --week-days block, a row per receiver:
    - raw VOD vs anomaly series (VODx vs VODx_anom)
    - Step 4: daily predawn / midday anomaly (mean of the time-series values
      in each window)
    - Step 5: mean diurnal cycle of raw VOD (for comparison)
    - Step 6/7: mean diurnal cycle of the anomaly, 1-99 % quantile filter, GAM
    - predawn vs midday boxplot of the anomaly, Welch t-test, delta VOD
  weekly summary CSV + figure: delta VOD and predawn / midday medians by week
  monthly diurnal cycles (Humphrey & Frankenberg 2023 Fig. 9a style): all
    anomaly values of the month by hour of day, median + 25-75th percentile,
    and the day-averaged cycle with a 95 % CI across days; plus an overview.

Note on windows: with the example's hourly series, a 2-hour window holds two
values per day (04:00 and 05:00 for 04:00-06:00). Make the time series with
gnss_vod_timeseries.py --freq 30min for more values per window.

Outputs: <vod dir>/<site>/timeseries/diurnal_<tag>/

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_vod_diurnal.py --receiver H --receiver I --tag record_elev20_masked
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import timedelta
from pathlib import Path

import pandas as pd

import gnss_weekly as gw

log = logging.getLogger("gnss_vod_diurnal")


def load_ts(path: Path, band: str, tz: str) -> pd.DataFrame:
    """Time series rows with data: Epoch (local, tz-naive), band, band_anom."""
    ts = pd.read_csv(path, usecols=["Epoch_UTC", band, f"{band}_anom"],
                     parse_dates=["Epoch_UTC"])
    ts = ts.dropna(subset=[band, f"{band}_anom"])
    ts["Epoch"] = (ts.pop("Epoch_UTC").dt.tz_localize("UTC").dt.tz_convert(tz)
                   .dt.tz_localize(None))
    return ts[["Epoch", band, f"{band}_anom"]].reset_index(drop=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--receiver", action="append", required=True)
    ap.add_argument("--name", action="append", default=[], help="RX=Label")
    ap.add_argument("--tag", default="record_elev20_masked",
                    help="which time series: the part after vod_timeseries_ in the CSV name")
    ap.add_argument("--band", default="VOD1", choices=["VOD1", "VOD2"])
    ap.add_argument("--start", type=gw._date)
    ap.add_argument("--end", type=gw._date)
    ap.add_argument("--week-days", type=int, default=7)
    ap.add_argument("--min-days", type=int, default=3)
    ap.add_argument("--predawn", default="04:00-06:00", help="local, start incl. / end excl.")
    ap.add_argument("--midday", default="12:00-14:00", help="local, start incl. / end excl.")
    ap.add_argument("--tz", default="America/Los_Angeles")
    ap.add_argument("--dpi", type=int, default=150)
    ap.add_argument("--vod-dir", default="~/gnss_staging/vod")
    ap.add_argument("--out-dir", help="default: <vod dir>/<site>/timeseries/diurnal_<tag>")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    vod_dir = Path(args.vod_dir).expanduser()
    tsdir = vod_dir / args.site / "timeseries"
    out = Path(args.out_dir).expanduser() if args.out_dir else tsdir / f"diurnal_{args.tag}"
    out.mkdir(parents=True, exist_ok=True)

    data = {}
    for rx in args.receiver:
        f = tsdir / f"{args.site}_{rx}_vod_timeseries_{args.tag}.csv"
        if not f.exists():
            raise SystemExit(f"missing {f} - run gnss_vod_timeseries.py first")
        data[rx] = load_ts(f, args.band, args.tz)
        log.info("%s: %d time-series values from %s", rx, len(data[rx]), f.name)

    # Settings gnss_weekly's functions read from args.
    step = data[args.receiver[0]]["Epoch"].diff().dropna().mode()
    freq_min = int(step.iloc[0].total_seconds() // 60) if len(step) else 60
    args.names = dict(n.split("=", 1) for n in args.name)
    args.predawn_w, args.midday_w = gw._window(args.predawn), gw._window(args.midday)
    args.tz_label = "local" if args.tz != "UTC" else "UTC"
    args.bin = f"{freq_min}min"          # resampling the series at its own step = no change
    args.slot_min = freq_min             # diurnal slots = the series' step
    args.period = "month"
    elev = next((p[4:] for p in args.tag.split("_") if p.startswith("elev")), None)
    args.min_elev = float(elev) if elev else 0.0
    args.cell_res = 2
    args.mask_label = ("gap cells masked" if "masked" in args.tag else "no gap mask") + \
        ", gnssvod-example time series"

    # weekly figures + summary
    start = args.start or min(d["Epoch"].min().date() for d in data.values())
    end = args.end or max(d["Epoch"].max().date() for d in data.values())
    rows, w0 = [], start
    while w0 <= end:
        w1 = min(w0 + timedelta(days=args.week_days - 1), end)
        rows += gw.analyse_week(args, data, w0, w1, out)
        w0 = w1 + timedelta(days=1)
    summ = pd.DataFrame(rows)
    summ.to_csv(out / f"{args.site}_{args.band}_weekly_summary.csv", index=False,
                float_format="%.5g")
    if "delta_vod" in summ:
        gw.summary_figure(args, summ, out)

    # monthly Fig. 9a-style diurnal cycles
    gw.cmd_diurnal(args, data, out)
    log.info("all outputs in %s", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
