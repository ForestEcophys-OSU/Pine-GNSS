#!/usr/bin/env python3
"""
gnss_vod.py - pair forest receivers with their tower and compute GNSS-VOD.

Where this sits in the workflow
-------------------------------
  1. gnss_pull.py      receivers -> raw .zip in Box
  2. gnss_process.py   raw .zip  -> processed .nc per receiver (S*, Azimuth, Elevation)
  3. gnss_vod.py       processed .nc (forest + tower) -> VOD, anomalies, hemiplots   <- this

It runs the same steps as process_RINEX_multistation.ipynb, automated for
every forest receiver in the metadata CSV:

  gather    gv.gather_stations: for each UTC day, merge the forest receiver's
            data with the sky (tower) receiver active that day. One file per
            day, so memory stays at one day at a time.
  vod       gv.calc_vod on each day, bands VOD1 = S1/S1X/S1C and
            VOD2 = S2/S2X/S2C:
              VOD = -ln(10^((SNR_forest - SNR_tower)/10)) * cos(90 - elevation)
  grid      gv.hemibuild(2): mean / std / count of VOD per sky cell over the
            whole record, anomaly = VOD - cell mean, and hourly averages.
  plots     the two hemisphere plots from the notebook: mean VOD1 and VOD2
            per cell (all cells, and only cells with more than --min-count
            observations), colour range -0.1 to 3.

Pairing rule (from the metadata CSV): each forest receiver is paired with its
own site's sky receiver for that day, never with another forest receiver.
When the tower changes (Reach-08 -> ReachT-Me4 -> MC), the pairing changes on
that day. Each VOD row records which tower it used (column `Sky`).

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_vod.py --metadata Me4_Metadata.csv
    python Python/py_source/gnss_vod.py --metadata Me4_Metadata.csv --forest H

Outputs, per forest receiver
----------------------------
  <staging>/gathered/{site}/{forest}/{site}_{forest}_<day>.nc   paired data, one per day
                                                                (local: intermediate, re-creatable)
  <Box GNSS>/vod/{site}/{forest}/
      {site}_{forest}_vod_anom_YYYY-MM.parquet   every 15 s VOD value: Epoch, SV, Sky,
                                                 Azimuth, Elevation, CellID, VOD1, VOD2,
                                                 VOD1_anom, VOD2_anom
                                                 (pandas.read_parquet; one file per month)
      {site}_{forest}_vod_hourly.csv             hourly means of the above
      {site}_{forest}_cell_stats.csv             per sky cell: VOD1/VOD2 mean, std, count
      {site}_{forest}_hemi_VOD.png               hemiplot, all cells
      {site}_{forest}_hemi_VOD_min<N>.png        hemiplot, cells with > N observations

Times are UTC (as recorded by the receivers), as in the notebooks.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import logging
import os
import shutil
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gnss_process import (Deployment, _date, load_metadata,  # noqa: E402
                          pairing_periods, resolve_paths, sky_for)
from gnss_pull import data_date  # noqa: E402

log = logging.getLogger("gnss_vod")

# Same settings as process_RINEX_multistation.ipynb.
BANDS = {"VOD1": ["S1", "S1X", "S1C"], "VOD2": ["S2", "S2X", "S2C"]}
GATHER_KEEPVARS = ["S?", "S??", "Azimuth", "Elevation"]
HEMI_RESOLUTION = 2          # degrees, gv.hemibuild(2)
CLIM = (-0.1, 3)             # colour range of the hemiplots


@contextlib.contextmanager
def quiet():
    """gnssvod prints several lines per file; keep them out of the log."""
    with contextlib.redirect_stdout(io.StringIO()):
        yield


def nc_day(path: Path) -> date:
    """UTC day a processed .nc belongs to, from the timestamp in its name
    (same midnight rule as gnss_pull / gnss_process)."""
    return data_date(path.name, path.stat().st_mtime).date()


def gathered_name(case: str, day: date) -> str:
    """File name gv.gather_stations writes for a one-day interval."""
    nxt = day + timedelta(days=1)
    return f"{case}_{day:%Y%m%d}000000_{nxt:%Y%m%d}000000.nc"


# --------------------------------------------------------------------------
# Step 1: gather (pair forest with tower), one file per day
# --------------------------------------------------------------------------

def gather_period(site: str, forest: str, sky: str, days: list[date],
                  processed: Path, gathered: Path, case: str) -> int:
    """Run gv.gather_stations for the days of one pairing period that have
    no gathered file yet. Returns the number of days written."""
    import gnssvod as gv
    import pandas as pd

    todo = [d for d in days if not (gathered / gathered_name(case, d)).exists()]
    if not todo:
        return 0

    # gather_stations opens every file matching its patterns to read their
    # time ranges. Point it at a temporary folder holding links to only the
    # files around the days needed, rather than the receiver's whole record.
    want = {d + timedelta(days=k) for d in todo for k in (-1, 0, 1)}
    tmp = Path(tempfile.mkdtemp(prefix="gnss_vod_"))
    try:
        found = {}
        for rx in (sky, forest):
            (tmp / rx).mkdir()
            n = 0
            for f in sorted((processed / site / rx).glob("*.nc")):
                if nc_day(f) in want:
                    os.symlink(f, tmp / rx / f.name)
                    n += 1
            found[rx] = n
        if not found[sky] or not found[forest]:
            missing = [rx for rx in (sky, forest) if not found[rx]]
            log.warning("  %s/%s with %s: no processed files for %s in %s..%s",
                        site, forest, sky, ", ".join(missing), todo[0], todo[-1])
            return 0

        gathered.mkdir(parents=True, exist_ok=True)
        intervals = pd.IntervalIndex.from_tuples(
            [(pd.Timestamp(d), pd.Timestamp(d + timedelta(days=1))) for d in todo],
            closed="left")
        with quiet():
            gv.gather_stations({sky: str(tmp / sky / "*.nc"),
                                forest: str(tmp / forest / "*.nc")},
                               {case: (sky, forest)},   # reference (sky) first
                               timeintervals=intervals,
                               keepvars=GATHER_KEEPVARS,
                               outputdir={case: str(gathered)},
                               encoding="default")       # compressed: ~1/10 the size
        return sum((gathered / gathered_name(case, d)).exists() for d in todo)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------
# Step 2: VOD per day, then grid statistics, anomalies, hourly means
# --------------------------------------------------------------------------

def vod_for_forest(deps: list[Deployment], f: Deployment, rows: list[Deployment],
                   gathered: Path, case: str, since, until):
    """gv.calc_vod on every gathered day of this forest receiver. Each day
    uses the tower that metadata assigns to it. Returns one DataFrame."""
    import gnssvod as gv
    import numpy as np
    import pandas as pd

    frames = []
    for path in sorted(gathered.glob(f"{case}_*.nc")):
        day = datetime.strptime(path.name[len(case) + 1:len(case) + 9], "%Y%m%d").date()
        if not any(r.covers(day) for r in rows):
            continue
        if (since and day < since) or (until and day > until):
            continue
        s = sky_for(deps, f.site, day)
        if s is None:
            continue
        try:
            with quiet():
                v = gv.calc_vod(str(path), {case: (s.receiver, f.receiver)}, BANDS)[case]
        except Exception as exc:
            log.warning("  %s: VOD failed (%s)", path.name, exc)
            continue
        # Keep only rows with a VOD value (satellites seen by both receivers
        # on at least one band).
        v = v.dropna(subset=list(BANDS), how="all")
        if v.empty:
            continue
        v = v.astype(np.float32)
        v["Sky"] = s.receiver
        frames.append(v)
    if not frames:
        return None
    out = pd.concat(frames)
    out["Sky"] = out["Sky"].astype("category")
    return out[~out.index.duplicated(keep="first")].sort_index()


def grid_stats(vod):
    """Same steps as the notebook: hemibuild(2) -> CellID -> per-cell mean /
    std / count over the whole record -> anomalies -> hourly means."""
    import gnssvod as gv
    import pandas as pd

    hemi = gv.hemibuild(HEMI_RESOLUTION)
    patches = hemi.patches()
    vod = hemi.add_CellID(vod)                    # sky cell of each value
    stats = vod[["CellID", "VOD1", "VOD2"]].groupby("CellID").agg(["mean", "std", "count"])
    stats.columns = ["_".join(c) for c in stats.columns.to_flat_index()]
    # Anomaly = value - mean of its sky cell (notebook: vod.join(vod_avg) then subtract).
    for b in ("VOD1", "VOD2"):
        vod[f"{b}_anom"] = vod[b] - vod["CellID"].map(stats[f"{b}_mean"]).astype("float32")
    hourly = (vod[["VOD1", "VOD2", "VOD1_anom", "VOD2_anom"]]
              .groupby(pd.Grouper(freq="1h", level="Epoch")).mean())
    hourly["n_obs"] = vod["VOD1"].groupby(pd.Grouper(freq="1h", level="Epoch")).count()
    return vod, stats, hourly, patches


def hemiplot(stats, patches, title: str, out: Path, min_count: Optional[int] = None) -> None:
    """Two polar panels, VOD1 and VOD2 mean per cell, as in the notebook."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import pandas as pd
    from matplotlib.collections import PatchCollection

    fig, ax = plt.subplots(1, 2, figsize=(14, 8.5), subplot_kw=dict(projection="polar"))
    pc = None
    for i, name in enumerate(("VOD1", "VOD2")):
        data = stats[f"{name}_mean"]
        if min_count is not None:
            data = data.where(stats[f"{name}_count"] > min_count)
        ip = pd.concat([patches, data.dropna()], join="inner", axis=1)
        pc = PatchCollection(ip.Patches, array=ip[f"{name}_mean"], edgecolor="face", linewidth=1)
        pc.set_clim(CLIM)
        ax[i].add_collection(pc)
        ax[i].set_rlim([0, 90])
        ax[i].set_theta_zero_location("N")
        ax[i].set_theta_direction(-1)
        ax[i].set_title(name)
    fig.suptitle(title)
    fig.colorbar(pc, ax=ax, location="bottom", shrink=0.5, pad=0.08, label="GNSS-VOD")
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)


def write_outputs(site: str, forest: str, vod, stats, hourly, patches,
                  vod_dir: Path, min_count: int) -> None:
    import pandas as pd

    d = vod_dir / site / forest
    d.mkdir(parents=True, exist_ok=True)
    stem = f"{site}_{forest}"
    flat = vod.reset_index()
    # One parquet file per month keeps files a manageable size.
    for month, part in flat.groupby(flat["Epoch"].dt.to_period("M")):
        part.to_parquet(d / f"{stem}_vod_anom_{month}.parquet", index=False)
    hourly.to_csv(d / f"{stem}_vod_hourly.csv")
    stats.to_csv(d / f"{stem}_cell_stats.csv")

    first = flat["Epoch"].min().date()
    last = flat["Epoch"].max().date()
    towers = ", ".join(pd.unique(flat["Sky"].astype(str)))
    title = f"{site} {forest}  {first} to {last}  (sky: {towers})"
    hemiplot(stats, patches, title, d / f"{stem}_hemi_VOD.png")
    hemiplot(stats, patches, f"{title}\ncells with > {min_count} observations",
             d / f"{stem}_hemi_VOD_min{min_count}.png", min_count=min_count)
    log.info("  wrote %s", d)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", type=Path, default=Path("receivers.yaml"))
    ap.add_argument("--metadata", type=Path, action="append", required=True)
    ap.add_argument("--forest", action="append", help="only this forest receiver; repeatable")
    ap.add_argument("--since", type=lambda s: _date(s), help="first day YYYY-MM-DD")
    ap.add_argument("--until", type=lambda s: _date(s), help="last day YYYY-MM-DD")
    ap.add_argument("--min-count", type=int, default=40,
                    help="observations a cell needs for the filtered hemiplot (default 40)")
    ap.add_argument("--processed-dir", help="default: <Box GNSS>/processed")
    ap.add_argument("--gathered-dir", help="default: <staging>/gathered")
    ap.add_argument("--vod-dir", help="default: <Box GNSS>/vod")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    deps = load_metadata(args.metadata)
    with open(args.config) as fh:
        cfg = yaml.safe_load(fh) or {}
    paths = resolve_paths(cfg, args.processed_dir, None)
    processed = paths.out_root
    gathered_root = Path(args.gathered_dir).expanduser() if args.gathered_dir else paths.staging / "gathered"
    vod_dir = Path(args.vod_dir).expanduser() if args.vod_dir else paths.box_root / "vod"
    today = datetime.utcnow().date()

    forests = [d for d in deps if d.forest and (not args.forest or d.receiver in args.forest)]
    names = sorted({(d.site, d.receiver) for d in forests})
    if not names:
        log.error("no forest receivers selected")
        return 1

    t0 = time.time()
    for site, forest in names:
        rows = [d for d in forests if (d.site, d.receiver) == (site, forest)]
        case = f"{site}_{forest}"
        gathered = gathered_root / site / forest
        log.info("=== %s/%s", site, forest)

        # 1) gather, period by period (one tower per period)
        for f, sky, a, b in pairing_periods(deps, today):
            if (f.site, f.receiver) != (site, forest) or sky is None:
                continue
            days = [a + timedelta(days=i) for i in range((b - a).days + 1)]
            days = [d for d in days if (not args.since or d >= args.since)
                    and (not args.until or d <= args.until)]
            if not days:
                continue
            n = gather_period(site, forest, sky, days, processed, gathered, case)
            have = sum((gathered / gathered_name(case, d)).exists() for d in days)
            log.info("  paired with %-16s %s..%s: %d/%d days (%d new)",
                     sky, days[0], days[-1], have, len(days), n)

        # 2) VOD, grid statistics, outputs
        vod = vod_for_forest(deps, rows[0], rows, gathered, case, args.since, args.until)
        if vod is None:
            log.warning("  no VOD for %s/%s", site, forest)
            continue
        vod, stats, hourly, patches = grid_stats(vod)
        log.info("  %d VOD values, %d sky cells, %d hours", len(vod), len(stats),
                 hourly["n_obs"].gt(0).sum())
        write_outputs(site, forest, vod, stats, hourly, patches, vod_dir, args.min_count)

    log.info("done in %s", timedelta(seconds=int(time.time() - t0)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
