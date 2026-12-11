#!/usr/bin/env python3
"""
gnss_viewer_data.py - data for the local, lab-only interactive viewer (viewer/).

viewer/data/ is gitignored: these data are NOT for the public website (docs/),
which shows fixed images only (gnss_site_data.py).

Reads what the weekly chain writes (gnss_weekly_report.py and the scripts it
runs) and writes the JSON file that viewer/index.html loads. No CSV downloads:
the data are not public.

  viewer/data/vod.json     stands (labels, units, swaps), 15-min VOD1 per stand,
                         daily means with 95 % CI, common-mode spike days,
                         summary numbers, generation time

The 15-min series are stored on a regular UTC grid (start + step + values) with
the local-time offset change points, so the browser can show local time
without one timestamp per value.

Inputs (default <vod dir>/<site>/):
  timeseries/{site}_{stand}_vod_timeseries_record_15min_elev20_masked.csv
  season/{site}_VOD1_season_daily.csv
Stands and labels come from the metadata CSV, as in gnss_weekly_report.py.

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_viewer_data.py --metadata Me4_Metadata.csv
    python -m http.server 8001 -d viewer      # http://localhost:8001, never publish
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gnss_weekly_report import load_stands  # noqa: E402
from gnss_site_data import to_season_level  # noqa: E402

log = logging.getLogger("gnss_viewer_data")
TAG = "record_15min_elev20_masked"


def r(x, nd=4):
    """Round for JSON; NaN -> None."""
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), nd)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--metadata", type=Path, action="append", required=True)
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--tz", default="America/Los_Angeles")
    ap.add_argument("--vod-dir", default="~/gnss_staging/vod")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[2] / "viewer" / "data"))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    vod = Path(args.vod_dir).expanduser()
    base = vod / args.site
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stands = load_stands(args.metadata, args.site, vod)

    # 15-min series on one shared UTC grid
    series = {}
    for s in stands:
        f = base / "timeseries" / f"{args.site}_{s['key']}_vod_timeseries_{TAG}.csv"
        if not f.exists():
            log.warning("missing %s - %s left out", f.name, s["key"])
            continue
        x = pd.read_csv(f, usecols=["Epoch_UTC", "VOD1_anom"])
        x.index = pd.to_datetime(x.pop("Epoch_UTC"), utc=True)
        series[s["key"]] = x["VOD1_anom"].sort_index()
    if not series:
        log.error("no time series found in %s", base / "timeseries")
        return 1
    start = min(v.index.min() for v in series.values())
    end = max(v.index.max() for v in series.values())
    grid = pd.date_range(start, end, freq="15min", tz="UTC")
    local = grid.tz_convert(args.tz)
    offs = (local.tz_localize(None) - grid.tz_localize(None)).total_seconds() // 60
    change = [[0, int(offs[0])]] + [[int(i), int(offs[i])] for i in np.flatnonzero(np.diff(offs)) + 1]

    daily = pd.read_csv(base / "season" / f"{args.site}_VOD1_season_daily.csv")
    daily = daily[daily["series"] == "processed"]


    out_stands = []
    for s in stands:
        k = s["key"]
        if k not in series:
            continue
        # 15-min on the same level as the daily (season) values
        season = daily[daily["receiver"] == k].set_index("date")["mean"]
        v = to_season_level(series[k], season, args.tz).reindex(grid)
        d = daily[daily["receiver"] == k].dropna(subset=["mean"])
        last7 = d.tail(7)["mean"].mean() if len(d) else np.nan
        # every day from first to last, so missing days break the line in the chart
        dd = d.set_index("date").reindex(pd.date_range(d["date"].min(), d["date"].max())
                                         .strftime("%Y-%m-%d")) if len(d) else d.set_index("date")
        out_stands.append(dict(
            key=k, label=s["label"], stand=s["stand"], desc=s["desc"], name=s["name"], units=s["units"],
            vod15=[r(a) for a in v.values],
            daily=dict(date=dd.index.tolist(), mean=[r(a) for a in dd["mean"]],
                       ci=[r(a) for a in dd["ci95"]]),
            summary=dict(days=int(len(d)), first=d["date"].min() if len(d) else None,
                         last=d["date"].max() if len(d) else None,
                         season_mean=r(d["mean"].mean(), 3), last7_mean=r(last7, 3))))

    # unit swaps of joined tree groups (first day of each later unit, from the metadata)
    md = pd.concat([pd.read_csv(p) for p in args.metadata])
    md = md[md["site"] == args.site]
    swaps = []
    for s in stands:
        if len(s["units"]) > 1:
            rows = md[md["receiver"].isin(s["units"][1:])].sort_values("start_date")
            swaps += [dict(stand=s["key"], date=row.start_date, unit=row.receiver)
                      for row in rows.itertuples()]

    # common-mode spike days (all stands jump together: wet canopy, rain or snow): mean across
    # stands of (daily VOD - 15-day running median) > 3 robust SD, as in gnss_phenocam.py
    w = daily.pivot_table(index="date", columns="receiver", values="mean")
    w.index = pd.to_datetime(w.index)
    w = w.reindex(pd.date_range(w.index.min(), w.index.max()))
    an = pd.concat([w[c] - w[c].rolling(15, center=True, min_periods=5).median() for c in w], axis=1).mean(axis=1)
    mad = 1.4826 * (an - an.median()).abs().median()
    spikes = [d.strftime("%Y-%m-%d") for d in an.index[an > 3 * mad]]

    data = dict(site=args.site, tz=args.tz, generated=datetime.now(timezone.utc).isoformat(timespec="minutes"),
                grid=dict(start_ms=int(grid[0].value // 10**6), step_min=15, n=len(grid),
                          offsets=change),
                stands=out_stands, swaps=swaps, spike_days=spikes)
    p = out / "vod.json"
    p.write_text(json.dumps(data, separators=(",", ":"), allow_nan=False))
    log.info("wrote %s (%.1f MB, %d stands, %d 15-min steps)", p, p.stat().st_size / 1e6,
             len(out_stands), len(grid))
    return 0


if __name__ == "__main__":
    sys.exit(main())
