# Pine-GNSS
A repository for the analysis of the GNSS data from ME-6 &amp; ME-4 flux sites. Pulls raw GNSS logs off Emlid Reach M2 receivers over SFTP, files them by site, and copies them into Box. Written for the Metolius VOD deployment.

## 1. Repo layout
 
```
Pine-GNSS/
├── .venv/                        virtual environment
├── receivers.yaml                YOUR config - never commit this
├── receivers.example.yaml        template, safe to commit
├── requirements.txt
├── run_gnss.sh                   wrapper for scheduled runs
├── pull.log                      written by run_gnss.sh
└── Python/py_source/
    └── gnss_pull.py

```
 
All commands below are run from the repo root, with the venv active.

---

## 2. Python environment

This repository primarily contains Jupyter notebooks that use common scientific Python libraries. To create a reproducible Python environment you can either use a virtual environment (venv) or conda. Two example environment files are provided: `requirements.txt` (pip) and `environment.yml` (conda).

Recommended quick start (venv + pip):

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt

cp receivers.example.yaml receivers.yaml
chmod 600 receivers.yaml
```

Quick smoke test after installing:

```bash
python -c "import numpy, pandas, xarray, matplotlib, statsmodels; print('basic imports OK')"
```

Notes:
- Some imports in notebooks are commented out (e.g. `georinex`, `qgrid`) — install them only if you need those features.

---

## 3. Confirm you can reach a receiver
 
Check the port is open, then log in by hand:
 
```bash
# Me6
# Young foot print: ReachJ
nc -zv 166.140.15.131 2202
sftp -P 2202 reach@166.140.15.131

# Me4
# Tower: ReachMC
nc -zv 166.148.84.97 2204
sftp -P 2204 reach@166.148.84.97

# Flox trees: ReachMD
nc -zv 166.148.84.97 2203
sftp -P 2203 reach@166.148.84.97

# Mixed aged foot print: ReachH
nc -zv 166.148.84.97 2202
sftp -P 2202 reach@166.148.84.97

# Old growth foot prin: ReachI
nc -zv 166.148.84.97 2201 
sftp -P 2201 reach@166.148.84.97

# Receivers in the lab
nc -zv 192.168.42.1 22
sftp -P 22 reach@192.168.42.1

```
 
Accept the host key with `yes`. Enter the reciever password, it will not echo as
you type. After the `sftp>` prompt:
 
```
ls logs
bye
```
 
If you see `ReachJ_*.zip` files, the script will work.
 
Now check the whole config at once — connectivity, login, and how many files
match, downloading nothing:
 
```bash
python Python/py_source/gnss_pull.py --config receivers.yaml --test
```

For receivers in the lab, always change the receiver name at the end!!!
```bash
python Python/py_source/gnss_pull.py --config receivers.yaml --test --receiver Reach-08
```
---
 
## 4. First run
 
**Adopt what you already have.** If you have downloaded logs by hand into Box,
tell the manifest so they are not fetched again. At ~106 MB per file over
cellular this matters:
 
```bash
python Python/py_source/gnss_pull.py --config receivers.yaml --adopt-existing
```

Read-only. Nothing is moved or deleted.

For receivers in the lab, always change the receiver name at the end!!!
```bash
python Python/py_source/gnss_pull.py --config receivers.yaml --adopt-existing --receiver Reach-08
``` 

**Check destinations.** Prints paths, transfers nothing:
 
```bash
python Python/py_source/gnss_pull.py --config receivers.yaml --dry-run
```

For receivers in the lab, always change the receiver name at the end!!!
```bash
python Python/py_source/gnss_pull.py --config receivers.yaml --dry-run --receiver Reach-08
``` 

Paths shown are the staging directory, not Box. Box is written during the
upload phase, which `--dry-run` skips.
 
**Run it.** With `max_age_days: 3` this is three files:
 
```bash
python Python/py_source/gnss_pull.py --config receivers.yaml
```

For receivers in the lab. Replace the receiver name!!!
```bash
python Python/py_source/gnss_pull.py --config receivers.yaml --receiver Reach-08 --no-wifi
```

Confirm they appear in Box under the right site, then move on to backfill.
 
---

## 5. Backfill
 
Files are ~106 MB. Roughly 90 of them is about 10 GB, so go in stages rather
than one long run. Raise `max_age_days`, run, repeat:
 
```
max_age_days: 7    →  run  →  14  →  run  →  30  →  run  →  90
```
 
Each pass only fetches what earlier passes missed. Progress appears every five
seconds:
 
```
  fetching ReachJ_20260829235940.zip (106.4 MB)
    ReachJ_20260829235940.zip  34%  36.2/106.4 MB  0.87 MB/s  eta 0:01:20
  done: 106.4 MB in 122s (0.87 MB/s)
```
 
What that rate means:
 
| Throughput | Per file | ~90 files |
|---|---|---|
| 0.2 MB/s | 8.8 min | 13 hours |
| 0.5 MB/s | 3.5 min | 5.3 hours |
| 1 MB/s | 1.8 min | 2.6 hours |
| 2 MB/s | 0.9 min | 1.3 hours |
 
`Ctrl+C` is safe at any point. Downloads land in a `.part` file and are renamed
only after the size matches; the manifest is saved after each completed file.
Rerunning resumes. The one cost is that an interrupted file restarts from zero.
 
The script finishing does not mean the data is in Box — it copies into the Box
Drive folder and Box uploads in the background. Watch the sync icons in Finder.
 
---
 
## 6. Scheduling
 
`cron` and `launchd` run with a bare environment. `source .venv/bin/activate`
in a crontab does nothing. Call the venv interpreter by absolute path instead,
which is what `run_gnss.sh` does:
 
```bash
chmod +x run_gnss.sh
./run_gnss.sh --receiver J
```
 
Reach runs on UTC and closes each session just after 00:00 UTC. Scheduling at
01:00 UTC picks up the file that just closed and does not drift with daylight
saving:
 
```cron
0  1 * * * /Users/you/Pine-GNSS/run_gnss.sh --receiver J
30 1 * * * /Users/you/Pine-GNSS/run_gnss.sh --receiver K
```
 
Stagger receivers so two cellular pulls do not overlap. Output goes to
`pull.log`.
 
**macOS.** Scheduled jobs need Full Disk Access to read
`~/Library/CloudStorage`, where Box Drive lives. Without it the job runs and
then fails on upload with an error that does not look like a permissions
problem. Grant it to `/usr/sbin/cron` under System Settings → Privacy &
Security. A sleeping Mac mini also runs nothing — disable sleep, or use
`launchd`, which catches up on missed runs.
 
---
 
## 7. Adding a receiver
 
Receivers behind a router are reached on a forwarded port, not 22. Find it:
 
```bash
python Python/py_source/gnss_pull.py --probe 166.140.15.131
```
 
A **timeout** means no forwarding rule exists for that port; **refused** means
something is there. If only the web port answers, someone with router access
has to add a rule pointing an external port at the receiver's LAN address on
port 22.
 
Then add an entry:
 
```yaml
  - name: K              # device; also {device} in layout
    site: Me4            # folder name; also {site} in layout
    mode: network
    host: "___.___.___.___"
    port: 2201
```
 
`name` must be unique — it is the manifest key. `site` is just a folder, so two
receivers at one site can share it.
 
**The script does not know where receivers are.** `site` comes only from this
file. Getting it wrong files data under the wrong tower, so keep a note of
which physical unit sits where.
 
---
 
## 8. Lab receivers on their own hotspot
 
```yaml
  - name: LAB_A
    site: LAB
    mode: hotspot
    ssid: "reach:12:ab"     # from the device or Emlid Flow
    host: "192.168.42.1"    # same on every Reach in hotspot mode
```
 
Joining a Reach hotspot takes the machine off the internet, so Box is
unreachable exactly when you have the data. The script handles this by doing
network receivers first, then each hotspot in turn, then rejoining `home_ssid`
and uploading everything. `--upload-pending` reruns just the upload phase.
 
Because every hotspot Reach uses the same address, these are told apart by
SSID. The manifest keys on `name`, so the shared IP does not collide.
 
Do not schedule these on a shared machine — WiFi switching takes the whole
computer offline for the duration.
 
---
 
## 9. Config reference
 
```yaml
staging_dir: "~/gnss_staging"     # local scratch before Box
manifest: "~/gnss_staging/manifest.json"
 
layout: "{site}/{device}"         # {site} {device} {year} {doy} {month} {day} {date}
midnight_grace_minutes: 2         # see section 10
 
box:
  mode: drive                     # or "api" for a headless server
  drive_root: auto                # auto-detects the Box Drive folder
  drive_subpath: "Project_MetoliusGNSS/VOD/Data/GNSS"
 
wifi:
  home_ssid: "OSU-Secure"         # network to rejoin after each hotspot
 
defaults:                         # per-receiver keys override these
  port: 22
  username: "reach"
  password: "emlidreach"
  remote_dirs: ["/home/reach/logs"]
  patterns: ["Reach*.zip"]
  max_age_days: 3
  recursive: false
  delete_after_download: false
```
 
`python Python/py_source/gnss_pull.py --find-box` prints the detected Box
folder if `auto` picks the wrong one.
 
### Reach defaults
 
| | |
|---|---|
| SSH user | `reach` (root access is closed) |
| Password | `emlidreach` |
| Logs | `/home/reach/logs` |
| Filenames | `ReachX_YYYYMMDDHHMMSS.zip` |
| Hotspot IP | `192.168.42.1` |
 
---
 
## 10. How it decides what to fetch
 
A file is downloaded when it matches `patterns`, is newer than `max_age_days`,
is not already in the manifest at the same size, and was not modified in the
last two minutes.
 
That last check matters. The session currently being written has no `.zip`
extension yet, so `Reach*.zip` skips it — along with `logs_db.sqlite` and
`meta`. Grabbing the open session would produce a truncated file the manifest
then treats as complete.
 
### The UTC midnight problem
 
Reach filenames carry the time the session *started*, and Reach opens each
session about twenty seconds before UTC midnight. So
`ReachJ_20260830235940.zip` is named for August 30 but holds August 31 data.
 
The script parses the timestamp and adds `midnight_grace_minutes` before taking
the date. A 23:59:40 file rolls into the next day; everything else stays put.
This also handles restarts after an interruption — a file starting at noon
stays on its own day, where a "look for yesterday's date" rule would miss it.
 
| Filename | Filed under |
|---|---|
| `ReachJ_20260830235940.zip` | 2026-08-31 |
| `ReachJ_20260529164620.zip` | 2026-05-29 (restart) |
| `ReachJ_20260131235500.zip` | 2026-01-31 (not a rollover) |
| `ReachJ_20251231235940.zip` | 2026-01-01 (year boundary) |
 
Keep the window small. The real offset is seconds; at five minutes genuine
23:5x files get dragged into the next day. Files with no parseable timestamp
fall back to mtime.
 
The current layout, `{site}/{device}`, has no date folders, so this affects
naming and ordering rather than placement. It matters if you switch to a
date-based layout later.
 
---
 
## 11. SSH keys
 
Worth doing once the pull works, especially for receivers on public ports.
There is no `nano` on Reach:
 
```bash
ssh-copy-id -p 2202 reach@166.140.15.131
```
 
If that is unavailable, do it by hand:
 
```bash
ssh -p 2202 reach@166.140.15.131
mkdir -p .ssh && chmod 700 .ssh
vi .ssh/authorized_keys        # paste your public key, then :wq
chmod 600 .ssh/authorized_keys
```

```bash
# Young foot print: ReachJ
nc -zv 166.140.15.131 2202
sftp -P 2202 reach@166.140.15.131

# Mixed aged foot print: ReachH
nc -zv 166.148.84.97 2202
sftp -P 2202 reach@166.148.84.97

# Old growth foot prin: ReachI
nc -zv 166.148.84.97 2201 
sftp -P 2201 reach@166.148.84.97

```
Then set `key_file` in the config and delete the `password` line.


```bash
# Young foot print: ReachJ
cat ~/.ssh/id_ed25519.pub | ssh -p 2202 reach@166.140.15.131 "mkdir -p .ssh && chmod 700 .ssh && cat >> .ssh/authorized_keys && chmod 600 .ssh/authorized_keys"

# Me4
# Mixed aged foot print: ReachH
cat ~/.ssh/id_ed25519.pub | ssh -p 2202 reach@166.148.84.97 "mkdir -p .ssh && chmod 700 .ssh && cat >> .ssh/authorized_keys && chmod 600 .ssh/authorized_keys"

# Old growth foot prin: ReachI
cat ~/.ssh/id_ed25519.pub | ssh -p 2201 reach@166.148.84.97 "mkdir -p .ssh && chmod 700 .ssh && cat >> .ssh/authorized_keys && chmod 600 .ssh/authorized_keys"

# Tower: ReachMC
cat ~/.ssh/id_ed25519.pub | ssh -p 2204 reach@166.148.84.97 "mkdir -p .ssh && chmod 700 .ssh && cat >> .ssh/authorized_keys && chmod 600 .ssh/authorized_keys"

# Flox trees: ReachMC
cat ~/.ssh/id_ed25519.pub | ssh -p 2203 reach@166.148.84.97 "mkdir -p .ssh && chmod 700 .ssh && cat >> .ssh/authorized_keys && chmod 600 .ssh/authorized_keys"

# Lab receiver Reach-08
cat ~/.ssh/id_ed25519.pub | ssh -p 22 reach@192.168.42.1 "mkdir -p .ssh && chmod 700 .ssh && cat >> .ssh/authorized_keys && chmod 600 .ssh/authorized_keys"
```

If you need to edit the key file
 
 ```bash
# Open the config file
nano ~/.ssh/config

 # Paste the following
Host 192.168.42.1
  StrictHostKeyChecking no
  UserKnownHostsFile /dev/null

# To save and close the file: Ctrl+O, Enter, Ctrl+X
# Then
chmod 600 ~/.ssh/config

# Then run the key generator
cat ~/.ssh/id_ed25519.pub | ssh reach@192.168.42.1 "mkdir -p .ssh && chmod 700 .ssh && cat >> .ssh/authorized_keys && chmod 600 .ssh/authorized_keys"
 ```

---

## 12. Troubleshooting
 
**Connection times out.** Nothing is listening. Wrong address, wrong port, or
no forwarding rule. Check with `nc -zv host port` before anything else.
 
**Permission denied after the password.** Wrong password, or that unit was
changed from the default.
 
**SSH handshake fails before the password prompt.** Old firmware offering
algorithms modern clients no longer prefer. Set `legacy_algorithms: true` for
that receiver.
 
**Files download but never appear in Box.** Box Drive is still syncing, or a
scheduled job lacks Full Disk Access. See section 6.
 
**Everything re-downloads.** The manifest was deleted or moved. Run
`--adopt-existing` to rebuild it from what is in Box.
 
**Wrong site folder.** `site` in `receivers.yaml`. Nothing else sets it.
 
**A receiver goes quiet after weeks of working.** Cellular addresses rotate.
Dynamic DNS on the router, and a hostname instead of an IP in `host:`, avoids
this.
