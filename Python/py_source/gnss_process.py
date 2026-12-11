#!/usr/bin/env python3
"""
gnss_process.py - turn raw Reach logs into analysis-ready NetCDF, in parallel.

Where this sits in the workflow
-------------------------------
  1. gnss_pull.py      receivers -> ~/gnss_staging and Box  (raw .zip per day)
  2. gnss_process.py   raw .zip  -> processed .nc            (this script)
  3. (next stage)      tower + forest .nc -> VOD per pair    (gather_stations / calc_vod)

Stages
------
  pairs       Print which sky (tower) receiver each forest receiver is paired
              with, day by day, from the site metadata CSV. Changes nothing.
  preprocess  Raw Reach .zip  ->  one .nc per log file, holding the S* (SNR)
              columns at 15 s plus Azimuth/Elevation. Same result as
              notebooks 01/02 (gv.preprocess), but:
                * the RINEX observation file is streamed out of the zip and
                  split into hour-aligned chunks, so a worker needs ~1/4 of
                  the memory gv.preprocess needs for a whole day
                  (measured: 2.0 GB instead of 7.6 GB for one 1 Hz day);
                * several files are processed at once;
                * orbit/clock files are downloaded once into a shared cache
                  instead of into a fresh temporary folder on every run;
                * files that already have an .nc are skipped, so it is safe to
                  rerun after every pull.

What is inside a Reach zip, and which file is used
--------------------------------------------------
    ReachH_raw_20260520235940_RINEX_3_03/ReachH_raw_20260520235940.26O   <- used
    ReachH_raw_20260520235940_RINEX_3_03/ReachH_raw_20260520235940.26P   navigation, ignored
    ReachH_raw_20260520235940_RINEX_3_03/ReachH_raw_20260520235940.26B   navigation, ignored
    Reach_tower_solution_....LLH / ....RTCM3                              ignored

  Only the RINEX observation file is read. Its extension is the two-digit
  year followed by "O": .25O for 2025 data, .26O for 2026, and so on. It
  holds the SNR (S*) columns that VOD is computed from.

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_process.py pairs      --metadata Me4_Metadata.csv
    python Python/py_source/gnss_process.py preprocess --metadata Me4_Metadata.csv --dry-run
    python Python/py_source/gnss_process.py preprocess --metadata Me4_Metadata.csv --receiver H --receiver I

Metadata CSV (one per site, or several sites in one file)
---------------------------------------------------------
    site,receiver,sky,forest,start_date,end_date,notes
    Me4,MC,TRUE,FALSE,2026-11-02,,tower gnss receiver
    Me4,H,FALSE,TRUE,2026-05-20,,Mixed stand

  receiver    the folder name under {site}/ in Box (and in the staging dir)
  sky         TRUE for a receiver looking at open sky (the tower reference)
  forest      TRUE for a receiver under the canopy
  start_date  first UTC day of data to use (inclusive)
  end_date    last UTC day of data to use (inclusive); empty = still running

Output layout
-------------
    <Box>/Project_MetoliusGNSS/VOD/Data/GNSS/processed/{site}/{receiver}/<obs file name>.nc
    e.g. .../processed/Me4/H/ReachH_raw_20260520235940.nc
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

import yaml

# Reuse helpers from the pull script (same folder) so both scripts agree on
# which UTC day a file belongs to and where Box lives on this machine.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from gnss_pull import data_date, expand, find_box_root  # noqa: E402

log = logging.getLogger("gnss_process")

# ----------------------------------------------------------------------------
# Processing constants
# ----------------------------------------------------------------------------

# The RINEX observation file inside each zip: "." + two-digit year + "O",
# e.g. ReachH_raw_20250912235940.25O or ReachH_raw_20260520235940.26O.
# The .yyP / .yyB navigation files and .LLH / .RTCM3 files do not match.
RINEX_OBS_RE = re.compile(r"\.\d\d[Oo]$")

# Columns kept from the RINEX file. S1C, S1X, S2X, S7I... are the
# carrier-to-noise density (SNR, dB-Hz) per frequency band; VOD only needs
# these. Azimuth and Elevation are added afterwards from the orbit files.
# Same as keepvars=['S?','S??'] in process_RINEX_multistation.ipynb.
KEEPVARS = ["S?", "S??"]

# Readings are averaged into 15 s bins (from 1 Hz), as in the notebooks.
INTERVAL = "15s"

# Memory model used to choose a safe default number of workers.
# Measured: gv.preprocess on one 374 MB, 1 Hz daily .O peaks at 7.6 GB.
# Peak scales with the chunk length; WORKER_OVERHEAD_GB covers Python,
# pandas and gnssvod themselves.
GB_PER_DAY_OF_DATA = 7.6
WORKER_OVERHEAD_GB = 0.8

# Seconds an orbit/clock download may stall before it is abandoned (that day
# is retried on the next run). A normal file arrives in a few seconds.
ORBIT_TIMEOUT_S = 60
# Passes over days whose orbits failed, and the pause between passes.
ORBIT_ATTEMPTS = 3
ORBIT_RETRY_PAUSE_S = 30


# --------------------------------------------------------------------------
# Metadata and pairing
# --------------------------------------------------------------------------

@dataclass
class Deployment:
    """One row of the metadata CSV: a receiver at a site over a date range.

    The same receiver can appear on several rows if it was moved or paused;
    each row is its own date range.
    """
    site: str
    receiver: str
    sky: bool
    forest: bool
    start: date
    end: Optional[date]          # None = still running
    notes: str = ""

    def covers(self, day: date) -> bool:
        """True if `day` falls inside this row's dates (both ends inclusive)."""
        return self.start <= day and (self.end is None or day <= self.end)


def _bool(text: str) -> bool:
    """Read TRUE/FALSE as written by Excel, plus a few common spellings."""
    return str(text).strip().lower() in ("true", "t", "yes", "y", "1")


def _date(text: str) -> Optional[date]:
    """YYYY-MM-DD -> date. An empty cell (open end_date) -> None."""
    text = (text or "").strip()
    if not text:
        return None
    return datetime.strptime(text, "%Y-%m-%d").date()


def load_metadata(paths: Iterable[Path]) -> list[Deployment]:
    """Read one or more site metadata CSVs and check them.

    Stops with a message naming the file and line if a row cannot be read,
    if a receiver is marked as both (or neither) sky and forest, or if two
    sky receivers at one site overlap in time.
    """
    deps: list[Deployment] = []
    for path in paths:
        # utf-8-sig drops the invisible byte-order mark Excel puts at the
        # start of CSVs, which would otherwise corrupt the first column name.
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for i, row in enumerate(csv.DictReader(fh), start=2):  # line 1 = header
                try:
                    dep = Deployment(
                        site=row["site"].strip(),
                        receiver=row["receiver"].strip(),
                        sky=_bool(row["sky"]),
                        forest=_bool(row["forest"]),
                        start=_date(row["start_date"]),
                        end=_date(row.get("end_date", "")),
                        notes=(row.get("notes") or "").strip(),
                    )
                except (KeyError, ValueError) as exc:
                    raise SystemExit(f"{path}:{i}: cannot read row ({exc}). "
                                     "Dates must be YYYY-MM-DD.")
                if dep.start is None:
                    raise SystemExit(f"{path}:{i}: start_date is empty")
                if dep.sky == dep.forest:
                    raise SystemExit(f"{path}:{i}: {dep.receiver} must be "
                                     "exactly one of sky / forest")
                deps.append(dep)
    check_sky_overlap(deps)
    return deps


def check_sky_overlap(deps: list[Deployment]) -> None:
    """Two sky receivers active at one site on the same day would make the
    pairing ambiguous. Refuse rather than guess."""
    # Sort sky rows by site then start date; any overlap shows up between
    # neighbours in that order.
    sky = sorted((d for d in deps if d.sky), key=lambda d: (d.site, d.start))
    for a, b in zip(sky, sky[1:]):
        if a.site == b.site and (a.end is None or b.start <= a.end):
            raise SystemExit(f"{a.site}: sky receivers {a.receiver} and "
                             f"{b.receiver} overlap from {b.start}. Fix the "
                             "dates so only one tower is active per day.")


def sky_for(deps: list[Deployment], site: str, day: date) -> Optional[Deployment]:
    """The sky (tower) receiver active at `site` on `day`, or None.

    This is the pairing rule: a forest receiver is always paired with its own
    site's sky receiver for that day, never with another forest receiver.
    """
    for d in deps:
        if d.sky and d.site == site and d.covers(day):
            return d
    return None


def pairing_periods(deps: list[Deployment], today: date):
    """Yield (forest, sky_or_None, first_day, last_day) runs: for each forest
    receiver, consecutive days that share the same sky receiver.

    Walks day by day from the forest receiver's start_date to its end_date
    (or today if still running) and starts a new run whenever the tower
    changes. A run with sky None is a gap with no tower: no VOD possible.
    """
    for f in (d for d in deps if d.forest):
        last = f.end or today
        run_sky, run_start, day = None, None, f.start
        while day <= last:
            s = sky_for(deps, f.site, day)
            key = s.receiver if s else None
            if run_start is None:
                run_sky, run_start = key, day          # first day: open a run
            elif key != run_sky:
                # tower changed: close the previous run, open a new one
                yield f, run_sky, run_start, day - timedelta(days=1)
                run_sky, run_start = key, day
            day += timedelta(days=1)
        if run_start is not None:
            yield f, run_sky, run_start, last           # close the final run


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------

@dataclass
class Paths:
    box_root: Path        # .../GNSS  (raw zips live in {site}/{receiver}/)
    staging: Path         # local copies from gnss_pull, read first if present
    out_root: Path        # processed .nc go to {out_root}/{site}/{receiver}/
    aux: Path             # shared orbit / clock cache


def resolve_paths(cfg: dict, out_root: Optional[str], aux: Optional[str]) -> Paths:
    """Work out every folder the script uses from receivers.yaml.

    Precedence for the output and orbit folders: command-line flag, then an
    optional `processing:` section in receivers.yaml (output_dir /
    orbit_cache), then the defaults <Box GNSS>/processed and
    <staging>/orbits.
    """
    # Box root: same logic as gnss_pull.py, so both scripts use one folder.
    box = cfg.get("box", {}) or {}
    configured = box.get("drive_root", "auto")
    if str(configured).lower() == "auto":
        found = find_box_root()
        if found is None:
            raise SystemExit("Could not find the Box Drive folder; set "
                             "box.drive_root in the config.")
        sub = box.get("drive_subpath", "")
        box_root = found / sub if sub else found
    else:
        box_root = expand(configured)
    staging = expand(cfg.get("staging_dir", "~/gnss_staging"))
    proc = cfg.get("processing", {}) or {}
    out = expand(out_root) if out_root else (
        expand(proc["output_dir"]) if proc.get("output_dir") else box_root / "processed")
    aux_dir = expand(aux) if aux else (
        expand(proc["orbit_cache"]) if proc.get("orbit_cache") else staging / "orbits")
    return Paths(box_root, staging, out, aux_dir)


# --------------------------------------------------------------------------
# Work list
# --------------------------------------------------------------------------

@dataclass
class Job:
    """One raw zip to turn into one .nc. Small and picklable, so it can be
    sent to a worker process."""
    site: str
    receiver: str
    zip_path: Path
    day: date             # UTC day the data belongs to (see data_date)
    out_path: Path


def obs_stem(zip_path: Path) -> str:
    """Name of the RINEX observation file (.25O, .26O, ...) inside a Reach
    zip, without extension, read from the zip's directory (no decompression).
    Matches the .nc names gv.preprocess produced in the notebooks, e.g.
    ReachH_raw_20260520235940."""
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            if RINEX_OBS_RE.search(name):
                return Path(name).stem
    raise ValueError("no RINEX observation (.yyO) file inside")


def find_zips(paths: Paths, site: str, receiver: str) -> dict[str, Path]:
    """All zips for a receiver, by name. The local staging copy wins over
    Box, because reading from Box Drive may force a download."""
    found: dict[str, Path] = {}
    # Box first, then staging: a name found in both ends up pointing at the
    # staging copy because it is written second.
    for root in (paths.box_root, paths.staging):
        folder = root / site / receiver
        if folder.is_dir():
            for p in folder.glob("*.zip"):
                found[p.name] = p
    return found


def build_jobs(deps: list[Deployment], paths: Paths, receivers: Optional[set[str]],
               since: Optional[date], until: Optional[date],
               overwrite: bool) -> tuple[list[Job], int, list[str]]:
    """Decide which zips need processing.

    A zip is included when its data day falls inside one of that receiver's
    metadata rows (and inside --since/--until if given). It is skipped if its
    .nc already exists, unless --overwrite.

    Returns (jobs to run, number already done, problems to report).
    """
    jobs: list[Job] = []
    skipped = 0
    problems: list[str] = []

    # Group metadata rows by (site, receiver), keeping only the receivers
    # asked for with --receiver (all of them if none was given).
    by_rx: dict[tuple[str, str], list[Deployment]] = {}
    for d in deps:
        if receivers and d.receiver not in receivers:
            continue
        by_rx.setdefault((d.site, d.receiver), []).append(d)

    if receivers:
        missing = receivers - {rx for _, rx in by_rx}
        for rx in sorted(missing):
            problems.append(f"{rx}: not in the metadata CSV")

    for (site, rx), rows in sorted(by_rx.items()):
        zips = find_zips(paths, site, rx)
        if not zips:
            problems.append(f"{site}/{rx}: no .zip files in Box or staging")
            continue
        n_in = 0
        for name, zp in sorted(zips.items()):
            # Day the data belongs to. Reach starts each session ~20 s before
            # UTC midnight, so Reach..._20260907235940.zip holds Sep 8 data;
            # data_date() handles that (shared with gnss_pull.py).
            day = data_date(name, zp.stat().st_mtime).date()
            if not any(r.covers(day) for r in rows):
                continue
            if (since and day < since) or (until and day > until):
                continue
            try:
                stem = obs_stem(zp)
            except (zipfile.BadZipFile, ValueError) as exc:
                problems.append(f"{site}/{rx}/{name}: {exc}")
                continue
            out = paths.out_root / site / rx / f"{stem}.nc"
            n_in += 1
            if out.exists() and not overwrite:
                skipped += 1          # already processed on an earlier run
                continue
            jobs.append(Job(site, rx, zp, day, out))
        log.info("%s/%s: %d file(s) in the metadata date range", site, rx, n_in)
    return jobs, skipped, problems


# --------------------------------------------------------------------------
# Orbits: fetched once, serially, before the workers start. gnssvod writes
# them straight to their final name, so two workers fetching the same file
# at once could read a half-written orbit.
# --------------------------------------------------------------------------

# NASA CDDIS mirrors ESA's products/<GPS week>/ folders over HTTPS and needs
# an Earthdata login, read by curl from ~/.netrc:
#     machine urs.earthdata.nasa.gov login <user> password <password>
# When that entry exists CDDIS is tried first and ESA's FTP server (which
# refuses bursts of requests) only as a fallback.
CDDIS_ROOT = "https://cddis.nasa.gov/archive/gnss/products"
EARTHDATA_HOST = "urs.earthdata.nasa.gov"


def have_earthdata_login() -> bool:
    netrc = Path.home() / ".netrc"
    try:
        return EARTHDATA_HOST in netrc.read_text()
    except OSError:
        return False


def _cddis_get(final: str, aux: Path) -> bool:
    """Download <final>.gz from CDDIS into the cache (gnssvod then unzips it).
    Returns True if a valid gzip file is in place. Never raises."""
    if Path(final).exists() or Path(final + ".gz").exists():
        return True
    name = Path(final).name
    try:
        day = datetime.strptime(name.split("_")[1][:7], "%Y%j").date()
    except (IndexError, ValueError):
        return False                       # old-style names: ESA only
    week = (day - date(1980, 1, 6)).days // 7
    part = Path(final + ".gz.part")
    cookies = aux / ".cddis_cookies"
    cmd = ["curl", "--silent", "--show-error", "--fail", "--location", "--netrc",
           "--cookie", str(cookies), "--cookie-jar", str(cookies),
           "--max-time", str(ORBIT_TIMEOUT_S * 3), "--output", str(part),
           f"{CDDIS_ROOT}/{week}/{name}.gz"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
        # A failed login returns an HTML page, not gzip: check the magic bytes.
        if r.returncode == 0 and part.exists() and part.read_bytes()[:2] == b"\x1f\x8b":
            part.rename(final + ".gz")
            return True
        log.debug("CDDIS %s: %s", name, r.stderr.strip() or "not a gzip file")
    except OSError as exc:
        log.debug("CDDIS %s: %s", name, exc)
    part.unlink(missing_ok=True)
    return False


def _fetch_orbit_day(d: date, aux: Path, i: int, n: int, get_sp3, get_clock,
                     sp3FileName, clockFileName, warn: bool,
                     cddis: bool = False) -> bool:
    """Download the orbit + clock file for one day into the cache.
    Returns True if both are present afterwards. Never raises (except on
    Ctrl+C); logs a warning on failure only when `warn` (the last attempt)."""
    try:
        # Same file names gnssvod looks for when it computes Azimuth /
        # Elevation (product "gfz", clock for a 15 s interval). For today
        # (or later) gnssvod raises "not released yet", which is handled
        # below like any other unavailable day.
        sp3 = sp3FileName(d, "gfz", str(aux))
        clk = clockFileName(d, 15, "gfz", str(aux))
    except BaseException as exc:              # gnssvod raises Warning
        if isinstance(exc, KeyboardInterrupt):
            raise
        if warn:
            log.warning("  orbits for %s not available (%s)", d, exc)
        return False
    try:
        if not (Path(sp3).exists() and Path(clk).exists()):
            log.info("  orbits %d/%d: %s", i, n, d)
            if cddis:          # fetch the .gz from CDDIS; gnssvod unzips it
                _cddis_get(sp3, aux)
                _cddis_get(clk, aux)
        get_sp3(sp3)       # no-op if already present (ESA only if still missing)
        get_clock(clk)
        if not (Path(sp3).exists() and Path(clk).exists()):
            raise FileNotFoundError("download did not produce the file")
        return True
    except BaseException as exc:              # gnssvod raises Warning / SystemExit
        if isinstance(exc, KeyboardInterrupt):
            raise
        if warn:
            log.warning("  orbits for %s not available (%s)", d, exc)
        # A transfer cut off by the timeout can leave a partial .gz.
        # gnssvod would later try to unzip it as if complete, so remove it;
        # the next attempt downloads it again.
        for f in (sp3, clk):
            if not Path(f).exists():
                Path(f + ".gz").unlink(missing_ok=True)
        return False


def prefetch_orbits(days: Iterable[date], aux: Path) -> set[date]:
    """Make sure GFZ orbit (.SP3) and clock (.CLK) files are in the cache for
    every day the jobs need. Returns the days that could not be fetched.

    Azimuth/Elevation for a day need orbits for that day and the days either
    side, because gnssvod pads each file's time range by ~2 hours. Files
    already in the cache are not downloaded again.
    """
    from gnssvod.download import get_clock, get_sp3
    from gnssvod.funcs.filename import clockFileName, sp3FileName

    aux.mkdir(parents=True, exist_ok=True)
    cddis = have_earthdata_login()
    log.info("  orbit source: %s", "NASA CDDIS, then ESA" if cddis else
             "ESA (add an Earthdata login to ~/.netrc to use NASA CDDIS first)")
    need = sorted({d + timedelta(days=k) for d in days for k in (-1, 0, 1)})
    unavailable: set[date] = set()

    # gnssvod downloads over FTP with no timeout of its own: a stalled
    # transfer from the ESA server once hung a run for 18 hours. A default
    # socket timeout makes a stalled or missing file fail after
    # ORBIT_TIMEOUT_S seconds instead; that day is then held back and
    # retried on the next run.
    previous_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(ORBIT_TIMEOUT_S)
    try:
        # The ESA server fails intermittently: a file reported "not found"
        # or timed out one minute often downloads fine the next. So failed
        # days get ORBIT_ATTEMPTS passes in total before being held back.
        todo = need
        for attempt in range(1, ORBIT_ATTEMPTS + 1):
            failed: list[date] = []
            if attempt > 1:
                log.info("  retrying %d day(s) of orbits (attempt %d of %d)",
                         len(todo), attempt, ORBIT_ATTEMPTS)
                time.sleep(ORBIT_RETRY_PAUSE_S)
            for i, d in enumerate(todo, 1):
                if not _fetch_orbit_day(d, aux, i, len(todo), get_sp3, get_clock,
                                        sp3FileName, clockFileName,
                                        warn=(attempt == ORBIT_ATTEMPTS),
                                        cddis=cddis):
                    failed.append(d)
            todo = failed
            if not todo:
                break
        unavailable.update(todo)
    finally:
        socket.setdefaulttimeout(previous_timeout)
    return unavailable


# --------------------------------------------------------------------------
# Worker
# --------------------------------------------------------------------------

def split_obs(zip_path: Path, workdir: Path, chunk_hours: int) -> list[Path]:
    """Stream the RINEX observation file (.25O, .26O, ...) out of the zip
    into chunk files of `chunk_hours` each, split on whole-hour boundaries,
    each with a copy of the header.

    gnssvod averages into 15 s bins anchored at midnight, so splitting on
    whole hours never cuts a bin in two: the result is identical to reading
    the whole file at once (checked value by value on ReachH 2026-05-21).

    The file is never fully unzipped and never held in memory: lines are
    decompressed and written one at a time.
    """
    with zipfile.ZipFile(zip_path) as zf:
        member = next(n for n in zf.namelist() if RINEX_OBS_RE.search(n))
        ext = Path(member).suffix        # keep .25O / .26O so gnssvod reads it as RINEX
        stem = Path(member).stem
        header: list[str] = []
        chunks: list[Path] = []
        out = None
        key = None
        with zf.open(member) as raw:
            lines = (b.decode("latin-1") for b in raw)
            # 1) The header: everything up to and including END OF HEADER.
            #    Every chunk gets a copy, so each is a valid RINEX file.
            for line in lines:
                header.append(line)
                if "END OF HEADER" in line:
                    break
            # 2) The data. In RINEX 3 each epoch starts with a line like
            #    "> 2026  5 21  0  0  0.0000000  0 31"
            #    (year month day hour minute second flag n_satellites),
            #    followed by one line per satellite.
            for line in lines:
                if line.startswith(">"):
                    f = line[1:].split()
                    if len(f) >= 5 and f[0].isdigit():
                        # Chunk key: date + which block of `chunk_hours`
                        # the hour falls in (4 h -> 0-3, 4-7, ... 20-23).
                        new_key = (f[0], f[1], f[2], int(f[3]) // chunk_hours)
                        if new_key != key:
                            # Start a new chunk file with its own header.
                            key = new_key
                            if out:
                                out.close()
                            path = workdir / f"{stem}_c{len(chunks):02d}{ext}"
                            chunks.append(path)
                            out = open(path, "w", encoding="latin-1")
                            out.writelines(header)
                if out:
                    out.write(line)
        if out:
            out.close()
    return chunks


def process_one(job: Job, aux: str, chunk_hours: int, tmp_root: str) -> dict:
    """Turn one raw zip into one .nc. Runs inside a worker process.

    The steps per chunk are the ones gv.preprocess runs on a whole file:
    read RINEX -> keep S* columns -> 15 s averages -> Azimuth/Elevation.
    The chunks are then joined and written with gnssvod's own NetCDF writer,
    so the .nc has the same layout as those made by the notebooks.

    Never raises: returns {"ok": True/False, ...} so one bad file does not
    stop the others.
    """
    # Imported here rather than at the top so the main process (which only
    # plans jobs) starts quickly; each worker loads them once.
    import numpy as np  # noqa: F401  (loaded once per worker)
    import pandas as pd
    from gnssvod.io.exporters import export_as_nc
    from gnssvod.io.preprocess import add_azi_ele, resample_obs, subset_vars
    from gnssvod.io.readFile import read_obsFile

    t0 = time.time()
    # Private scratch folder for this file's chunks, deleted at the end.
    workdir = Path(tempfile.mkdtemp(prefix=f"{job.receiver}_", dir=tmp_root))
    try:
        chunks = split_obs(job.zip_path, workdir, chunk_hours)
        if not chunks:
            raise ValueError("no epochs in observation file")
        first = None          # first chunk's Observation: keeps header metadata
        frames = []           # processed observations of every chunk
        orbit_data = None     # reused across chunks of the same day
        for c in chunks:
            x = read_obsFile(str(c))
            if x.observation.empty:
                # e.g. a lone 23:59:59 epoch with 0 satellites before midnight
                c.unlink()
                continue
            # Keep only the SNR columns (+ epoch/SYSTEM, needed for orbits).
            x.observation = subset_vars(x.observation, KEEPVARS)
            x.observation_types = x.observation.columns.to_list()
            # 1 Hz -> 15 s averages.
            x = resample_obs(x, INTERVAL)
            # Azimuth/Elevation need the receiver position from the header
            # (the notebooks' "Missing an approximate antenna position" error).
            if x.approx_position == [0, 0, 0] or x.approx_position is None:
                raise ValueError("RINEX header has no approximate position")
            # Satellite Azimuth and Elevation, using the cached orbit files.
            x, orbit_data = add_azi_ele(x, orbit_data, aux_path=aux)
            frames.append(x.observation)
            if first is None:
                first = x
            c.unlink()        # free disk as we go
        if not frames:
            raise ValueError("no satellite observations in file")

        # Join the chunks back into one day, drop any duplicate
        # (epoch, satellite) rows as gv.preprocess does.
        obs = pd.concat(frames).sort_index()
        first.observation = obs[~obs.index.duplicated(keep="first")]
        first.observation_types = first.observation.columns.to_list()

        # Write locally first, then copy to the destination as .nc.part and
        # rename: Box never sees a half-written .nc, and an interrupted run
        # never leaves one behind that a rerun would mistake for finished.
        tmp_nc = workdir / job.out_path.name
        export_as_nc(ds=first.to_xarray(), outpath=str(tmp_nc), encoding="default")
        job.out_path.parent.mkdir(parents=True, exist_ok=True)
        part = job.out_path.with_suffix(".nc.part")
        shutil.copyfile(tmp_nc, part)
        os.replace(part, job.out_path)
        return {"ok": True, "job": job, "secs": time.time() - t0,
                "rows": len(first.observation), "chunks": len(chunks)}
    except BaseException as exc:              # gnssvod raises Warning / SystemExit
        if isinstance(exc, KeyboardInterrupt):
            raise
        return {"ok": False, "job": job, "secs": time.time() - t0,
                "error": f"{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _quiet_worker() -> None:
    """gnssvod prints a line per step; keep the worker output to our log."""
    sys.stdout = open(os.devnull, "w")


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def total_memory_gb() -> float:
    """Installed RAM in GB (macOS sysctl, with a Linux fallback)."""
    try:
        out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                             text=True, check=True).stdout
        return int(out) / 1e9
    except Exception:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9


def default_workers(chunk_hours: int) -> int:
    """How many files to process at once when --workers is not given.

    Uses at most half the installed RAM (estimated per worker from the
    chunk length) and leaves two CPU cores free for the rest of the machine.
    On a 32 GB, 10-core Mac with 4-hour chunks this gives 8.
    """
    per_worker = GB_PER_DAY_OF_DATA * chunk_hours / 24 + WORKER_OVERHEAD_GB
    by_mem = int(total_memory_gb() * 0.5 // per_worker)
    by_cpu = max(1, (os.cpu_count() or 2) - 2)
    return max(1, min(by_mem, by_cpu))


def cmd_pairs(deps: list[Deployment]) -> int:
    """`pairs` command: print the forest/sky pairing table. Changes nothing."""
    today = datetime.utcnow().date()
    print(f"{'FOREST':<18}{'SKY (reference)':<20}{'FROM':<12}{'TO':<12}DAYS")
    print("-" * 68)
    for f, sky, a, b in pairing_periods(deps, today):
        days = (b - a).days + 1
        label = sky if sky else "-- no sky receiver: no VOD --"
        to = str(b) if f.end or b < today else "(latest)"
        print(f"{f.site + '/' + f.receiver:<18}{label:<20}{str(a):<12}{to:<12}{days}")
    return 0


def cmd_preprocess(args, deps: list[Deployment], paths: Paths) -> int:
    """`preprocess` command: plan the jobs, fetch orbits, run the workers."""
    # 1) Plan: which zips still need an .nc.
    receivers = set(args.receiver) if args.receiver else None
    jobs, skipped, problems = build_jobs(deps, paths, receivers, args.since,
                                         args.until, args.overwrite)
    for p in problems:
        log.warning(p)
    log.info("Output:      %s", paths.out_root)
    log.info("Orbit cache: %s", paths.aux)
    log.info("%d file(s) to process, %d already done", len(jobs), skipped)
    if not jobs:
        return 0
    workers = args.workers or default_workers(args.chunk_hours)
    if args.dry_run:
        for j in jobs:
            log.info("  DRY RUN %s/%s %s  %s -> %s", j.site, j.receiver, j.day,
                     j.zip_path.name, j.out_path.name)
        log.info("Would run %d worker(s), %d-hour chunks", workers, args.chunk_hours)
        return 0

    # 2) Orbits, one at a time, before any worker starts. Files whose
    #    orbits could not be downloaded are held back for a later run.
    log.info("Fetching orbit / clock files")
    unavailable = prefetch_orbits({j.day for j in jobs}, paths.aux)
    if unavailable:
        held = [j for j in jobs
                if any(j.day + timedelta(days=k) in unavailable for k in (-1, 0, 1))]
        if held:
            log.warning("%d file(s) held back: orbit files for their days could not "
                        "be downloaded (not published yet, or the server refused); "
                        "they will be picked up on a later run", len(held))
            jobs = [j for j in jobs if j not in held]

    # 3) Process in parallel. Results are logged as they finish (not in
    #    submission order), with a running ETA.
    tmp_root = tempfile.mkdtemp(prefix="gnss_process_")
    log.info("Processing %d file(s) with %d worker(s), %d-hour chunks",
             len(jobs), workers, args.chunk_hours)
    t0 = time.time()
    done = failed = 0
    try:
        with ProcessPoolExecutor(max_workers=workers,
                                 initializer=None if args.verbose else _quiet_worker) as pool:
            futures = [pool.submit(process_one, j, str(paths.aux), args.chunk_hours, tmp_root)
                       for j in jobs]
            for fut in as_completed(futures):
                r = fut.result()
                j = r["job"]
                n = done + failed + 1
                elapsed = time.time() - t0
                eta = elapsed / n * (len(jobs) - n)
                if r["ok"]:
                    done += 1
                    log.info("[%d/%d] %s/%s %s  %ds  (eta %s)", n, len(jobs), j.site,
                             j.receiver, j.out_path.name, r["secs"],
                             timedelta(seconds=int(eta)))
                else:
                    failed += 1
                    log.error("[%d/%d] %s/%s %s FAILED: %s", n, len(jobs), j.site,
                              j.receiver, j.zip_path.name, r["error"])
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    log.info("=" * 62)
    log.info("processed %d, failed %d, already done %d, in %s", done, failed,
             skipped, timedelta(seconds=int(time.time() - t0)))
    # Non-zero exit if anything failed, so a scheduled run can flag it.
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["pairs", "preprocess"])
    ap.add_argument("--config", type=Path, default=Path("receivers.yaml"),
                    help="receivers.yaml: Box location and staging dir")
    ap.add_argument("--metadata", type=Path, action="append", required=True,
                    help="site metadata CSV; repeat for several sites")
    ap.add_argument("--receiver", action="append",
                    help="only this receiver (folder name); repeatable")
    ap.add_argument("--since", type=lambda s: _date(s), help="first day YYYY-MM-DD")
    ap.add_argument("--until", type=lambda s: _date(s), help="last day YYYY-MM-DD")
    ap.add_argument("--workers", type=int, help="parallel files (default: by memory)")
    ap.add_argument("--chunk-hours", type=int, default=4, choices=[1, 2, 3, 4, 6, 8, 12, 24],
                    help="hours of 1 Hz data read at once per worker (default 4)")
    ap.add_argument("--output-dir", help="default: <Box GNSS>/processed")
    ap.add_argument("--orbit-cache", help="default: <staging>/orbits")
    ap.add_argument("--overwrite", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verbose", action="store_true", help="show gnssvod's own output")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    deps = load_metadata(args.metadata)
    if args.command == "pairs":
        return cmd_pairs(deps)
    with open(args.config) as fh:
        cfg = yaml.safe_load(fh) or {}
    paths = resolve_paths(cfg, args.output_dir, args.orbit_cache)
    return cmd_preprocess(args, deps, paths)


# Required for ProcessPoolExecutor on macOS: workers re-import this file, and
# this guard stops each of them from starting its own run.
if __name__ == "__main__":
    sys.exit(main())
