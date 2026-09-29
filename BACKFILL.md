# Backfill runbook

One-off procedure for pulling the deployment-to-date archive off all three
receivers. After this is done, the daily scheduler handles everything and this
document is no longer needed.

---

## Adapting this to your machine

The commands below are written for one specific setup. Four things will differ
for you. Work through these before running anything.

### 1. The repo path

Every command assumes:

```
/Users/germanvargas/Documents/GithubRepos/Pine-GNSS
```

Find yours by opening a terminal in the repo and running:

```bash
pwd
```

Substitute that everywhere you see the path above. It appears in Step 1,
Step 3 and the Monitoring section.

### 2. Receiver names

`J`, `H` and `I` are the device names from `receivers.yaml`, passed to
`--receiver`. Yours will differ. List them:

```bash
grep "name:" receivers.yaml
```

### 3. Which receivers share a link

The whole reason this document exists is that some receivers share a cellular
modem and some do not. Two receivers with the **same** `host:` are behind one
modem and must run **sequentially**. Receivers with **different** hosts can run
**in parallel**.

```bash
grep -A1 "name:" receivers.yaml | grep -E "name:|host:"
```

Group by host, then adjust Steps 2 and 3: one terminal per distinct host, with
that host's receivers chained by `;` inside it.

### 4. How far back to reach

`max_age_days` in `receivers.yaml` controls the oldest file fetched, counted
from now. Set it to cover your deployment date and no further, so
pre-deployment test files stay out of the archive.

```bash
python Python/py_source/gnss_pull.py --config receivers.yaml --explain
```

That lists every file with its age in days and a verdict, so you can pick a
value that turns the files you want into `FETCH` and leaves the rest `SKIP`.
Run it again after changing the value to confirm before committing to a
multi-day transfer.

### Everything else

Log filenames (`pull_J.log`, `pull_HI.log`) are arbitrary — rename them to
match your receivers. The timing estimates come from an ~80 KB/s cellular link
and will differ on yours; the first few files in the log give you the real
rate, and the session summary computes an ETA from it.

---

## Why it is split this way

In the setup this was written for:

| Receiver | Address | Link |
|---|---|---|
| J | 166.140.15.131:2202 | its own modem |
| H | 166.148.84.97:2202 | shared modem |
| I | 166.148.84.97:2201 | shared modem |

J is on a separate cellular connection, so it can run at the same time as the
others for free. H and I share one modem — running those together would only
split the same bandwidth, so they go one after the other.

At the observed ~80 KB/s: about 76 hours sequentially, about 53 hours with J in
parallel.

---

## Before starting

**Install the updated `gnss_pull.py`.** It contains a fix that lets two runs
share `manifest.json` safely. Without it, whichever process saves last erases
the other's records, and files download twice.

**Set `max_age_days: 110` in `receivers.yaml`.** That reaches back to the May
deployment while still excluding the February pre-configuration files.

---

## Step 1 — clean state

> Substitute your own repo path.

```bash
cd /Users/germanvargas/Documents/GithubRepos/Pine-GNSS
rm -rf .gnss.lock
find ~/gnss_staging -name "*.part" -delete
ps aux | grep gnss_pull | grep -v grep
```

The last command should print nothing. If it prints a process, take the number
in the second column and `kill <PID>`.

The lock directory only clears itself on a clean exit, so a killed run leaves
it behind. `.part` files are incomplete downloads and are safe to delete —
completed files are already recorded in the manifest.

---

## Step 2 — start the receiver that has its own link

> Substitute your receiver name for `J`, and the log filename to match.

Same terminal:

```bash
nohup caffeinate -is .venv/bin/python Python/py_source/gnss_pull.py --config receivers.yaml --receiver J >> pull_J.log 2>&1 &
```

You will see something like `[1] 54321`, which is the process ID.

- `nohup ... &` detaches it, so closing the terminal will not kill it
- `caffeinate -i` blocks idle sleep, `-s` blocks system sleep, for as long as
  the command runs
- output goes to `pull_J.log`

---

## Step 3 — start the receivers that share a link

> Substitute your receiver names for `H` and `I`, your repo path, and the log
> filename. If three or more receivers share a modem, chain them all with `;`
> in the same command. If you only have one link, skip Step 2 and put every
> receiver here.

Open a **new terminal window** (Cmd+N):

```bash
cd /Users/germanvargas/Documents/GithubRepos/Pine-GNSS
nohup caffeinate -is bash -c '.venv/bin/python Python/py_source/gnss_pull.py --config receivers.yaml --receiver H; .venv/bin/python Python/py_source/gnss_pull.py --config receivers.yaml --receiver I' >> pull_HI.log 2>&1 &
```

I starts automatically when H finishes. The `;` rather than `&&` means I runs
even if H exits with an error.

---

## Step 4 — verify both are running

Wait about thirty seconds, then:

```bash
ps aux | grep gnss_pull | grep -v grep
```

Expect one process per terminal you started — two, in this example. Then check both logs opened correctly:

```bash
tail -5 pull_J.log
tail -5 pull_HI.log
```

Each should show a line like `J: 64 file(s) to fetch, 6.55 GB`.

---

## Step 5 — confirm the Mac will stay awake

```bash
pmset -g assertions | head -20
```

Look for `PreventUserIdleSystemSleep` set to `1`, with `caffeinate` named in
the by-process list underneath.

`PreventUserIdleDisplaySleep` at `0` is correct and expected — `caffeinate -i`
deliberately lets the screen sleep. **Locking the screen does not stop a
download.** Only the machine sleeping does.

Belt and braces for a desktop on mains power:

```bash
sudo pmset -a sleep 0
```

That disables system sleep independently of caffeinate. Display sleep and
screen lock still work normally. Undo later with `sudo pmset -a sleep 10`.

---

## Monitoring

> Substitute your repo path and log filenames.

```bash
cd /Users/germanvargas/Documents/GithubRepos/Pine-GNSS

tail -f pull_J.log          # live view, Ctrl+C stops watching, not the download
tail -f pull_HI.log

python Python/py_source/gnss_pull.py --config receivers.yaml --status
grep -c "done:" pull_J.log pull_HI.log
grep -i "failed\|error" pull_J.log pull_HI.log
```

`--status` reads only the manifest, so it is safe to run mid-transfer.

Per-file progress looks like:

```
  [12/64] fetching ReachJ_20260612235940.zip (106.4 MB)
  done: 106.4 MB in 1320s (0.08 MB/s)
  [12/64] 1.27/6.55 GB | 0.08 MB/s | eta 18:24:10
```

---

## Stopping and resuming

```bash
pkill -f gnss_pull.py
```

Safe at any point. Completed files are kept and recorded; only the file in
flight is lost, and it restarts from the beginning next time. Rerun the same
commands to resume — already-downloaded files are skipped.

After killing a run, redo Step 1 before restarting.

---

## When it finishes

Confirm nothing is left:

```bash
python Python/py_source/gnss_pull.py --config receivers.yaml --explain
```

Every file from the deployment onward should read `HAVE`. Anything still
showing `FETCH` failed and will be picked up by a rerun.

Then check Box has actually synced. The script copies into the Box Drive
folder; Box uploads in its own time, so `--status` showing `staged` rather than
`box` means the copy happened but Box has not caught up.

Finally, switch to daily operation:

1. Set `max_age_days: 5` in `receivers.yaml` — the daily job only needs the
   last few days, and leaving it at 110 makes every run rescan 200+ files
   across three cellular links for nothing.
2. Install the scheduler:

```bash
./install_schedule.sh
launchctl kickstart -k gui/$UID/com.metolius.gnsspull
tail -f pull.log
```

---

## Notes

**Data volume.** The original run was about 22 GB across three receivers on
cellular links. Worth telling whoever pays for those towers before running it.

**These commands bypass the lock** in `run_gnss.sh` by calling
`.venv/bin/python` directly. That is deliberate, so J can run alongside H and
I. It also means nothing stops you starting a third run against a receiver
that is already going — don't.

**Watch the failure rate.** In the original run, J failed on three files
(2026-08-09, 08-15 and 08-18) while everything around them succeeded. Failures
are retried on the next run, so they are not lost, but a persistent rate above
a few percent is worth investigating with `grep -i failed pull_*.log` rather
than just rerunning.

**Data volume is worth checking before you start.** `--explain` prints the
total GB per receiver. Multiply by your observed rate to get a realistic
duration before committing a metered link to it.
