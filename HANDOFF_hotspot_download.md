# Handoff: download the missing Me4 tower data over the receiver's hotspot

**For:** a new Claude Code chat on the home laptop, run tonight (2026-12-02).
**Paste into the new chat:** "Read HANDOFF_hotspot_download.md in this repo and walk me through it."

## Goal

Copy the Me4 tower receiver's logs for **2026-09-08 → 2026-11-01** off the receiver
and into Box at:

```
Box/Project_MetoliusGNSS/VOD/Data/GNSS/Me4/Reach-tower-ME4/
```

This is the only gap in Me4 tower (sky) data. Without it, forest receivers H and I
have no VOD for those 55 days.

**Download only.** Do **not** run `Python/py_source/gnss_process.py` tonight. It
runs tomorrow on the office computer for all new data.

## The receiver

| | |
|---|---|
| Name in config / Box folder | `Reach-tower-ME4` (the metadata CSV calls this period `ReachT-Me4`: same unit) |
| WiFi hotspot SSID | `Reach-tower-ME4:E1:F1` |
| Address on its hotspot | `192.168.42.1`, port 22 |
| SSH user / password | `reach` / `emlidreach` (Emlid factory default) |
| Logs on device | `/home/reach/logs`, files named `Reach_tower_YYYYMMDDHHMMSS.zip` |

The receiver also has **older data from Oct 2025 – Mar 2026**. That is already in
Box, so the config below skips it (`max_age_days: 100` only reaches back to about
Aug 24, 2026).

Expect about 55 daily files, possibly more if it kept logging after Nov 1, at
roughly 100 MB each (about 5–6 GB). Over the hotspot, plan on 30–60 min. Keep the
laptop and the receiver plugged into power.

## Steps

### 1. While still on home internet: get the code and dependencies

The work is on branch `data-pipeline-development` of
`ForestEcophys-OSU/Pine-GNSS`. If the repo isn't on the laptop yet:

```bash
git clone https://github.com/ForestEcophys-OSU/Pine-GNSS.git
cd Pine-GNSS
git checkout data-pipeline-development
```

If it is already there: `git fetch && git checkout data-pipeline-development && git pull`.

Download only needs two packages, so skip the full `requirements.txt` (gnssvod
is only needed for processing):

```bash
python3 -m venv .venv
.venv/bin/pip install paramiko pyyaml
```

### 2. Create `receivers.yaml` on the laptop

`receivers.yaml` is git-ignored, so it is not in the clone. Create it at the repo
root with just this receiver:

```yaml
staging_dir: "~/gnss_staging"
manifest: "~/gnss_staging/manifest.json"

box:
  mode: drive
  drive_root: auto
  drive_subpath: "Project_MetoliusGNSS/VOD/Data/GNSS"

layout: "{site}/{device}"
midnight_grace_minutes: 2

defaults:
  port: 22
  username: "reach"
  password: "emlidreach"
  remote_dirs:
    - "/home/reach/logs"
  patterns:
    - "Reach*.zip"
  recursive: false
  max_age_days: 100        # reaches back to ~2026-08-24; older data is already in Box
  delete_after_download: false

receivers:
  - name: Reach-tower-ME4
    site: Me4
    mode: hotspot
    ssid: "Reach-tower-ME4:E1:F1"
    host: "192.168.42.1"
    port: 22
```

Then: `chmod 600 receivers.yaml`.

Check Box Drive is installed and signed in on this laptop:

```bash
.venv/bin/python Python/py_source/gnss_pull.py --find-box
```

If no Box folder is found, still go ahead: add `--stage-only` to the download
command in step 4. The files then stay in `~/gnss_staging/Me4/Reach-tower-ME4/`
and can be copied to Box afterwards (step 5).

### 3. Join the receiver's hotspot

Power on the receiver and wait for its WiFi to appear. Join
**`Reach-tower-ME4:E1:F1`** by hand from the WiFi menu (Emlid's default hotspot
password is `emlidreach`). The laptop is offline while joined; that is expected.

Check the receiver answers:

```bash
nc -zv 192.168.42.1 22
.venv/bin/python Python/py_source/gnss_pull.py --config receivers.yaml --test --receiver Reach-tower-ME4 --no-wifi
```

The test should report the receiver as reachable, logged in, with a count of new
files (about 55 or more). It downloads nothing.

- `--no-wifi` matters: without it the script tries to switch WiFi networks
  itself and rejoin the office network (`OSU-Secure`), which doesn't exist at home.
- If SSH complains about a changed host key for 192.168.42.1: every Reach
  answers on that address with its own key. Remove the old entry with
  `ssh-keygen -R 192.168.42.1` and retry.

Optional dry run, which lists the files and their dates:

```bash
.venv/bin/python Python/py_source/gnss_pull.py --config receivers.yaml --dry-run --receiver Reach-tower-ME4 --no-wifi
```

Check the dates cover 2026-09-08 → 2026-11-01. Files are named for when the
session started, so `Reach_tower_20260907235940.zip` holds Sep 8 data.

### 4. Download

```bash
.venv/bin/python Python/py_source/gnss_pull.py --config receivers.yaml --receiver Reach-tower-ME4 --no-wifi 2>&1 | tee pull_tower_20261202.log
```

(Add `--stage-only` if Box Drive wasn't found in step 2.)

- Progress prints every 5 s.
- `Ctrl+C` is safe. Rerunning resumes, and finished files are not fetched again.
- Nothing is deleted from the receiver (`delete_after_download: false`).
- At the end, check the SESSION SUMMARY: "downloaded N of N queued".

### 5. Back on home WiFi: make sure it reaches Box

Rejoin the home network.

- **If Box Drive was found:** the files were copied into the Box folder during
  the run, and Box uploads them in the background. Wait for the Finder sync
  icons to clear before shutting the laptop.
- **If you used `--stage-only`:** once Box Drive is available, run
  `.venv/bin/python Python/py_source/gnss_pull.py --config receivers.yaml --upload-pending`,
  or copy `~/gnss_staging/Me4/Reach-tower-ME4/*.zip` into
  `Box/.../GNSS/Me4/Reach-tower-ME4/` by hand.

Check:

```bash
ls ~/Library/CloudStorage/Box-Box/Project_MetoliusGNSS/VOD/Data/GNSS/Me4/Reach-tower-ME4 | grep "Reach_tower_2026" | sort | sed -n '1p;$p'
ls ~/Library/CloudStorage/Box-Box/Project_MetoliusGNSS/VOD/Data/GNSS/Me4/Reach-tower-ME4 | grep -c "Reach_tower_20260[9]\|Reach_tower_20261[01]"
```

The first should show files from early Sep 2026 to at least Nov 1. The second
counts the Sep–Nov files (about 55).

## Do not

- run `gnss_process.py`
- delete anything from the receiver or from Box
- commit `receivers.yaml` (it is git-ignored; keep it that way)

## For tomorrow at the office (not tonight)

1. In `Me4_Metadata.csv`, change the Sep 8 – Nov 1 row's receiver from
   `ReachT-Me4` to **`Reach-tower-ME4`** (the Box folder name), otherwise the
   pipeline won't find these files.
2. Run the preprocessing for all new data (it skips files already done):
   `python Python/py_source/gnss_process.py preprocess --metadata Me4_Metadata.csv --receiver Reach-tower-ME4 --receiver Reach-08 --receiver MC --receiver H --receiver I`
