# Pine-GNSS

**GNSS vegetation optical depth (GNSS-VOD) in ponderosa pine forests of the Metolius flux sites, Oregon.**

GNSS receivers under the canopy record how much the trees affect the signals from constellations of
global navigation satellites. Compared with a receiver above the canopy, on the flux tower, we can
calculate the loss in signal and estimate the vegetation optical depth (VOD), which rises and falls
with the water held in needles and branches. This repository holds the code that collects the
receiver logs, turns them into VOD, analyses the record, and builds the weekly report and the public
project website.

**Principal investigator:** Dr. German Vargas G.
[Forest Ecophysiology Lab](https://forestecophys.com/index.html), Oregon State University:
[Department of Botany and Plant Pathology](https://bpp.oregonstate.edu/) and
[Department of Forest Ecosystems and Society](https://www.forestry.oregonstate.edu/about/academic-departments/fes).

**Website:** the `docs/` folder is published with GitHub Pages and shows the latest figures
(no data files: the data are not public).

> Results are preliminary and not yet quality-controlled for publication.

---

## Contents

1. [Study design](#1-study-design)
2. [Processing chain at a glance](#2-processing-chain-at-a-glance)
3. [Repository layout](#3-repository-layout)
4. [Python modules](#4-python-modules)
5. [Shell scripts and scheduling](#5-shell-scripts-and-scheduling)
6. [Website and lab viewer](#6-website-and-lab-viewer)
7. [Metadata and configuration files](#7-metadata-and-configuration-files)
8. [Methods notes](#8-methods-notes)
9. [Software and references](#9-software-and-references)
10. [Data and security policy](#10-data-and-security-policy)

---

## 1. Study design

| Site | Forest | Receivers |
|---|---|---|
| **Me4** (Metolius, ponderosa pine) | three stands under the canopy | one reference receiver on the flux tower (open sky) and one receiver per stand |
| **Me6** (Metolius, young ponderosa pine) | young-stand footprint | tower and forest receivers |

At Me4 the stands are:

- **Stand 1** (flox trees): one mount seen by successive receivers (Reach-07 → ReachS-Me4 → MD), joined
  into one record;
- **Stand 2**: mixed-age stand (receiver H);
- **Stand 3**: old-growth stand (receiver I).

Hardware: Emlid Reach receivers logging RINEX 3 observations, including the signal-to-noise ratio
(SNR) of every satellite on L1 and L2, every 5 s. Network receivers are reached over a cellular modem;
others are downloaded in the field over their own Wi-Fi hotspot.

## 2. Processing chain at a glance

```
receivers ──gnss_pull──▶ raw daily zips (staging + Box)
          ──gnss_process──▶ one NetCDF per receiver-day (SNR, azimuth, elevation per satellite)
          ──gnss_vod──▶ forest/tower pairs ▶ VOD per satellite and epoch (monthly files)
          ──gnss_vod_timeseries──▶ anomaly time series (15 min / hourly, sky mask, elevation cut)
          ──gnss_weekly / diurnal / regression / figures──▶ analyses and figures
          ──gnss_weekly_report──▶ weekly HTML report (internal)
          ──gnss_site_data──▶ website figures (docs/)
```

`scripts/run_weekly.sh` runs the whole chain once a week; `scripts/run_gnss.sh` runs scheduled pulls.

## 3. Repository layout

```
Pine-GNSS/
├── Python/
│   ├── py_source/          the processing and analysis modules (section 4)
│   └── notebooks/          exploratory and reference notebooks
├── scripts/                shell wrappers, schedulers and launchd templates (section 5)
├── docs/                   public website, GitHub Pages (section 6)
├── viewer/                 lab-only interactive viewer, never published (section 6)
├── figures/                site photos, the setup diagram and legacy figures
├── Me4_Metadata.csv        which receiver was where, when (section 7)
├── receivers.example.yaml  template for the receiver configuration (section 7)
└── requirements.txt        Python dependencies
```

Git-ignored and local only: `receivers.yaml` (real configuration), `private/` (operating notes with
access details), `logs/`, `viewer/data/`, staging folders and manifests.

## 4. Python modules

All modules live in `Python/py_source/`, are command-line programs (`--help` lists every option) and
log to the console. Each one's docstring holds the full description; the summaries below list what
each module does and its main functions.

### 4.1 Data collection

**`gnss_pull.py`** downloads raw logs from the receivers over SSH/SFTP, stages them on disk, files
them by site and UTC day, and copies them to Box. Reruns are cheap: a manifest records every file
seen, so only new or changed files move.

| Function / class | Role |
|---|---|
| `load_config`, `Receiver`, `expand` | read `receivers.yaml` into receiver records with defaults applied |
| `find_box_root`, `BoxTarget` | locate the Box Drive folder (or use the Box API) and upload staged files |
| `Manifest` | JSON record of every file and its download and upload state |
| `WiFi`, `wait_for_host` | join a receiver's hotspot and wait until it answers |
| `open_sftp`, `walk_remote` | connect and list the receiver's log tree |
| `data_date`, `local_target` | assign each file to the UTC day its data actually cover (see 8.1) |
| `download_receiver`, `Session`, `Progress` | transfer with resumable `.part` files and progress reports |
| `test_receiver`, `probe_ports`, `explain_receiver` | diagnostics: reachability, login, what would be fetched and why |
| `adopt_existing`, `print_status`, `upload_pending` | adopt files already in Box, report state, retry uploads |

**`gnss_process.py`** turns raw Reach zips into analysis-ready NetCDF files, in parallel.

| Function / class | Role |
|---|---|
| `Deployment`, `load_metadata` | read and validate the metadata CSV (one row per receiver, site and date range) |
| `check_sky_overlap`, `sky_for`, `pairing_periods` | pair every forest receiver with its site's tower receiver, day by day |
| `resolve_paths`, `Paths` | work out input, output and orbit folders |
| `find_zips`, `obs_stem`, `build_jobs`, `Job` | decide which receiver-days need processing |
| `prefetch_orbits`, `_fetch_orbit_day`, `_cddis_get` | download precise orbit (SP3) and clock (CLK) files |
| `split_obs`, `process_one` | stream the RINEX file in hour chunks and run the gnssvod preprocessing (satellite positions, azimuth, elevation, SNR) |
| `default_workers`, `total_memory_gb` | choose the number of parallel workers from installed memory |
| `cmd_pairs`, `cmd_preprocess` | the `pairs` (print the pairing table) and `preprocess` commands |

### 4.2 VOD

**`gnss_vod.py`** gathers each forest receiver with its tower receiver and computes GNSS-VOD per
satellite and epoch.

| Function | Role |
|---|---|
| `nc_day`, `gathered_name`, `gather_period` | collect forest + tower NetCDF files per day (`gnssvod.gather_stations`) |
| `vod_for_forest` | `gnssvod.calc_vod` on every gathered day, with the tower the metadata assigns to that day |
| `grid_stats` | place observations on the 2° hemispheric grid; per-cell mean, SD and count |
| `hemiplot`, `write_outputs` | quick-look sky maps and the monthly VOD files |

**`gnss_vod_timeseries.py`** builds the VOD time series following the gnssvod example (Humphrey,
"Calculating and plotting VOD"): per-cell baseline removed, record mean added back, averaged in time.
Options add an elevation cut and the sky mask, and join successive receivers that view the same trees.

| Function | Role |
|---|---|
| `load_vod` | VOD of one receiver, or of several joined into one record |
| `vod_timeseries` | the example's anomaly and averaging steps |
| `plot` | raw against processed VOD |

### 4.3 Analyses

**`gnss_weekly.py`** is the main analysis module: anomalies, sky mask, weekly summaries, diurnal
cycles and the season record.

| Function | Role |
|---|---|
| `parse_spec`, `member_files`, `load_receiver` | load a receiver or a joined tree group (`flox=Reach-07,ReachS-Me4,MD`) |
| `add_anomaly` | per-cell baseline removed over all elevations, then elevation cut, then one constant added back (Humphrey & Frankenberg 2023, Eqs. 12-13) |
| `sky_mask`, `plot_sky_mask` | flag sky cells that look through canopy gaps from the forest − tower SNR difference (see 8.2) |
| `week_series`, `daily_windows`, `in_window` | time-binned series; predawn and midday means |
| `diurnal`, `diurnal_stats`, `gam_smooth` | diurnal cycles with a GAM smooth |
| `predawn_midday`, `stars` | predawn vs midday comparison (Welch t-test) |
| `analyse_week`, `summary_figure`, `periods` | one figure per week or month |
| `daily_ci`, `cmd_season` | whole-season daily means with t-based 95 % CI |
| `cmd_diurnal` | diurnal cycles per period |

**`gnss_vod_diurnal.py`** runs the diurnal analyses on the anomaly time series (`load_ts`, `main`).

**`gnss_vod_regression.py`** regresses daily mean VOD between stands (`fit`: least-squares slope with
its standard error, intercept, R², p, reduced-major-axis slope and Spearman's rho).

**`gnss_phenocam.py`** (internal, preliminary) compares daily VOD with PhenoCam canopy greenness
(`fetch` downloads the PhenoCam products; `corr` and `neff` give correlations with an effective sample
size for autocorrelated series).

**`gnss_tower.py`** (internal, preliminary) compares daily VOD with the site's flux tower (air
temperature, daytime VPD, ET) and the sub-canopy soil moisture profiles, read from the project's site
data folder (not in this repository). It flags frozen-canopy VOD (air below 0 °C in the previous 2 h)
and leaves it out of the daily values, and tabulates the early-morning VOD drop by the night's minimum
temperature.

| Function | Role |
|---|---|
| `read_tower`, `read_soil` | half-hourly tower file (ET gaps filled from FH2O) and SoilVue layers |
| `frozen_flag` | 15-min frozen-canopy flag from tower air temperature |
| `daily_drivers` | daily air temperature, daytime VPD, ET total and soil water per layer |
| `freeze_dips` | morning (03–08 h) minus afternoon (13–19 h) VOD per night |
| `scatter_grid` | VOD against each driver, per stand, with r and effective-sample-size p |
| `wetting_events` | VOD after rain, with events marked by jumps in 0–10 cm soil water (no rain gauge) |
| `dew_nights` | overnight and morning VOD change by the night's highest humidity |
| `midday_test` | midday minus pre-dawn VOD on dry days, by VPD (the water-status test) |

**`gnss_figures.py`** makes publication figures: hemispheric sky maps of mean VOD per cell for any
period, and time-lapse animations.

| Function | Role |
|---|---|
| `load_vod` | VOD for a date range, read only from the monthly files that overlap it |
| `cell_means`, `cell_stats` | mean (and count) per sky cell above a minimum number of observations |
| `smooth_cells` | optional Gaussian smoothing on the sphere (`--smooth`, degrees; see 8.4) |
| `draw`, `figure` | polar panels with a shared colour bar |
| `cmd_hemi`, `cmd_timelapse` | the `hemi` (PNG + PDF) and `timelapse` (TIFF + GIF) commands |

### 4.4 Reports and outputs

**`gnss_weekly_report.py`** runs the weekly analysis chain for a site and writes the internal HTML
report.

| Function | Role |
|---|---|
| `load_stands` | stands, display names and member receivers from the metadata |
| `analyses` | runs time series, diurnal, season, PhenoCam, regressions and hemi-plots |
| `run_summary` | what the shell part of the weekly run pulled, processed or failed |
| `build_report`, `img`, `table` | assemble the report |

**`gnss_site_data.py`** refreshes the public website's figures.

| Function | Role |
|---|---|
| `to_season_level` | put the 15-min series on the same level as the season record (see 8.3) |
| `twelve_hour` | 12-hour means (local midnight-noon, noon-midnight) with 95 % CI |
| `spike_days`, `swaps` | common-mode spike days and receiver swaps to mark on the plot |
| `plot_12h` | the season figure |
| `hemi` | smoothed sky maps of the last 30 days, one panel per stand |
| `update_page` | dates and image versions in `docs/index.html` |

**`gnss_viewer_data.py`** writes the data for the lab-only interactive viewer (`viewer/data/`,
git-ignored).

### 4.5 Notebooks

`Python/notebooks/` holds the exploratory notebooks the modules were built from: single- and
multi-station RINEX processing, SNR hemispheric plots, and `VODAnalysis_GVG.ipynb`, the reference VOD
analysis that `gnss_weekly.py` reproduces.

## 5. Shell scripts and scheduling

| Script | Role |
|---|---|
| `scripts/run_weekly.sh` | weekly run: pull, preprocess, VOD, analyses, report, copy to Box, website figures. Runs only at night and only when the last good run is 6+ days old; `--force`, `--no-pull` and `--check` override |
| `scripts/run_gnss.sh` | wrapper for scheduled pulls, with a single-instance lock and its own log |
| `scripts/publish_site.sh` | publish the week's website figures: commits only the two figures and the date line in `docs/index.html` straight to `main` (from a separate checkout, so the working branch is untouched); page edits still go through a pull request. `--dry-run` shows what would change |
| `scripts/install_weekly.sh`, `scripts/install_schedule.sh` | install the weekly and pull schedules (macOS launchd) |
| `scripts/launchd/*.plist` | launchd templates used by the installers |

Each weekly step logs `STEP <name> exit <code>`, so a failed step is easy to find in the log.

## 6. Website and lab viewer

- **`docs/`** is the public site (GitHub Pages, `main` branch, `/docs`): the setup diagram, a 12-hour
  VOD figure with 95 % CI per stand, and smoothed sky maps of the last 30 days. It contains images
  only. `gnss_site_data.py` regenerates them each week.
- **`viewer/`** is an interactive version for the lab (zoom from one day to the whole record,
  15-minute data). It reads `viewer/data/vod.json`, which is git-ignored, and runs only on a lab
  computer (`python -m http.server 8001 -d viewer`).

## 7. Metadata and configuration files

**`Me4_Metadata.csv`**: one row per receiver deployment.

| Column | Meaning |
|---|---|
| `site` | site code (Me4) |
| `receiver` | receiver name, as in the file names |
| `sky` / `forest` | TRUE for the tower (reference) or a below-canopy receiver |
| `start_date`, `end_date` | deployment period (empty end = still running) |
| `notes` | tree group the receiver views (e.g. Flox trees) |
| `stand` | display name used in figures and on the website (Stand 1, 2, 3) |

Rows of the same tree group with successive dates are joined into one record (one sky mask, one
baseline).

**`receivers.example.yaml`**: template for `receivers.yaml` (receiver names, sites, connection mode,
staging and Box folders), with placeholder values. The real `receivers.yaml` holds access details and
is never committed.

## 8. Methods notes

### 8.1 UTC day assignment
Reach receivers start a new log a few seconds before UTC midnight, so a file named for one day holds
the next day's data. `gnss_pull.data_date` assigns every file to the day its data cover; the
processing and VOD modules use the same rule.

### 8.2 Sky mask
Some sky cells look through gaps in the canopy, where the forest receiver sees almost open sky. For
each 2° cell the mean SNR difference (forest − tower, dB) is computed; the gap peak of its
distribution sets a threshold (peak − 2 SD), and cells above it are dropped. A tree group gets one
mask over its whole joined record.

### 8.3 Anomalies and levels
VOD per satellite and epoch varies mostly with the path through the canopy. Each cell's long-term mean
(the fixed canopy structure) is removed, and one constant is added back so values stay on the VOD
scale. The 15-min time series and the season record add back slightly different constants; the
website figures shift the 15-min series onto the season level (`to_season_level`), so all outputs
agree.

### 8.4 Hemispheric smoothing
`gnss_figures.py hemi --smooth S` replaces each cell by the Gaussian-weighted mean (sigma S degrees,
great-circle distance, weights × observation count) of the cells around it. Cells are drawn only
where at least half of the kernel weight falls on observed cells, so nothing is extrapolated into
unobserved sky. The website uses S = 0.75°.

### 8.5 Common-mode spikes
Days when every stand jumps together (rain, snow, dew on the canopy) are flagged: the mean across
stands of daily VOD minus its 15-day running median exceeds three robust standard deviations.

## 9. Software and references

- Python 3.9+, dependencies in `requirements.txt` (numpy, pandas, xarray, matplotlib, statsmodels,
  pygam, paramiko, pyyaml, and gnssvod from GitHub).
- **gnssvod**: Humphrey, V. and Frankenberg, C. (2023). Continuous ground monitoring of vegetation
  optical depth and water content with GPS signals. *Biogeosciences* 20, 1789-1811.
  Code and documentation: https://gnssvod.readthedocs.io/
- Precise orbits and clocks: GFZ products via NASA CDDIS (Earthdata login).

## 10. Data and security policy

- The VOD data are not public. Only figures are published, through `docs/`.
- Receiver addresses, logins, network names and personal paths stay out of the repository:
  `receivers.yaml`, `private/` and `logs/` are git-ignored. Operating instructions with access
  details are kept by the PI.
- Do not copy data files (CSV, JSON, parquet, NetCDF) into `docs/`.
