#!/usr/bin/env python3
"""
gnss_pull.py - Automated file retrieval from GNSS receivers over SSH/SFTP,
with staging to disk and upload to Box.

Two receiver classes are supported:

  mode: network   Receiver is reachable on the LAN/VPN at a fixed IP.
  mode: hotspot   Receiver broadcasts its own WiFi AP. The host machine must
                  join that AP to talk to it, which means the internet is
                  unavailable while connected. These are downloaded to a local
                  staging directory first and uploaded to Box afterwards.

Usage:
    python gnss_pull.py --config receivers.yaml
    python gnss_pull.py --config receivers.yaml --receiver LAB_R2
    python gnss_pull.py --config receivers.yaml --stage-only
    python gnss_pull.py --config receivers.yaml --upload-pending
    python gnss_pull.py --config receivers.yaml --dry-run
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import logging
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import paramiko
import yaml

log = logging.getLogger("gnss_pull")

# Files larger than this use Box's chunked upload API.
CHUNKED_UPLOAD_THRESHOLD = 50 * 1024 * 1024


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

@dataclass
class Receiver:
    name: str                       # unique per device; used as the manifest key
    mode: str                       # "network" or "hotspot"
    host: str
    site: Optional[str] = None      # folder name; defaults to `name`
    port: int = 22
    username: str = "admin"
    password: Optional[str] = None
    key_file: Optional[str] = None
    remote_dirs: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)
    max_age_days: int = 14
    recursive: bool = True
    delete_after_download: bool = False
    # hotspot only
    ssid: Optional[str] = None
    wifi_password: Optional[str] = None
    # optional per-receiver subfolder override inside Box
    box_subpath: Optional[str] = None
    # paramiko workaround for old embedded SSH servers
    legacy_algorithms: bool = False


def load_config(path: Path) -> tuple[list[Receiver], dict[str, Any]]:
    with open(path) as fh:
        cfg = yaml.safe_load(fh)

    defaults = cfg.get("defaults", {}) or {}
    receivers: list[Receiver] = []

    for entry in cfg.get("receivers", []):
        merged = {**defaults, **entry}
        known = {f for f in Receiver.__dataclass_fields__}
        unknown = set(merged) - known
        if unknown:
            log.warning("%s: ignoring unknown config keys %s",
                        merged.get("name", "?"), sorted(unknown))
        rx = Receiver(**{k: v for k, v in merged.items() if k in known})
        if not rx.site:
            rx.site = rx.name
        receivers.append(rx)

    return receivers, cfg


def expand(p: str | os.PathLike) -> Path:
    return Path(os.path.expandvars(str(p))).expanduser().resolve()


def find_box_root() -> Optional[Path]:
    """Locate the local Box Drive / Box Sync folder on this machine.

    Box Drive uses different locations per platform and per version, so check
    the known ones in order of likelihood and return the first that exists.
    """
    home = Path.home()
    candidates: list[Path] = []

    # macOS Box Drive (File Provider, current versions). The folder name
    # varies with the account, hence the glob.
    cloud = home / "Library" / "CloudStorage"
    if cloud.is_dir():
        candidates += sorted(cloud.glob("Box-*"))

    candidates += [
        home / "Box",              # Windows Box Drive, older macOS Box Drive
        home / "Box Sync",         # legacy Box Sync client
        home / "OneDrive" / "Box", # occasionally redirected
    ]

    if platform.system() == "Windows":
        userprofile = os.environ.get("USERPROFILE")
        if userprofile:
            candidates.append(Path(userprofile) / "Box")
        # Box Drive can also be mounted as its own drive letter.
        for letter in "BDEFGHIJKLMNOPQRSTUVWXYZ":
            drive = Path(f"{letter}:/")
            if (drive / "Box").is_dir():
                candidates.append(drive / "Box")

    for path in candidates:
        if path.is_dir():
            return path
    return None


# --------------------------------------------------------------------------
# Manifest: remembers what has already been downloaded and uploaded
# --------------------------------------------------------------------------

class Manifest:
    """JSON record of every file seen, so reruns are cheap and idempotent."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.data: dict[str, dict] = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}

    @staticmethod
    def key(receiver: str, remote_path: str) -> str:
        return f"{receiver}::{remote_path}"

    def is_downloaded(self, receiver: str, remote_path: str, size: int) -> bool:
        rec = self.data.get(self.key(receiver, remote_path))
        # Re-download if the remote file grew (i.e. it was still being written
        # the last time we looked at it).
        return bool(rec) and rec.get("size") == size and rec.get("complete")

    def mark_downloaded(self, receiver: str, remote_path: str,
                        local_path: Path, size: int, mtime: float) -> None:
        self.data[self.key(receiver, remote_path)] = {
            "receiver": receiver,
            "remote_path": remote_path,
            "local_path": str(local_path),
            "size": size,
            "remote_mtime": mtime,
            "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "complete": True,
            "uploaded": False,
        }
        self.save()

    def mark_uploaded(self, receiver: str, remote_path: str) -> None:
        rec = self.data.get(self.key(receiver, remote_path))
        if rec:
            rec["uploaded"] = True
            rec["uploaded_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.save()

    def pending_uploads(self) -> list[dict]:
        return [r for r in self.data.values()
                if r.get("complete") and not r.get("uploaded")]

    def save(self) -> None:
        """Merge with whatever is on disk, then write atomically.

        Two runs against different receivers share this file. Without the
        merge, each process holds its own snapshot and the last one to save
        would erase the other's entries. Keys are unique per receiver and
        remote path, so merging cannot conflict.
        """
        try:
            disk = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            disk = {}
        disk.update(self.data)
        self.data = disk

        # Unique temp name so concurrent writers don't fight over it.
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
        tmp.replace(self.path)


# --------------------------------------------------------------------------
# WiFi control (hotspot receivers)
# --------------------------------------------------------------------------

class WiFi:
    """Thin wrapper over the platform's CLI wifi tooling."""

    def __init__(self, interface: Optional[str] = None):
        self.os = platform.system()
        self._interface = interface
        self._resolved = interface is not None

    @property
    def interface(self) -> str:
        """Resolved on first use, so constructing WiFi() costs nothing."""
        if not self._resolved:
            self._interface = self._default_interface()
            self._resolved = True
        return self._interface or ""

    def _default_interface(self) -> str:
        """Find the actual WiFi device rather than assuming a name.

        en0 is WiFi on a MacBook but Ethernet on a Mac mini, so it cannot be
        hardcoded. networksetup -listallhardwareports names the real one.
        """
        if self.os == "Darwin":
            try:
                out = subprocess.run(["networksetup", "-listallhardwareports"],
                                     capture_output=True, text=True,
                                     check=True).stdout
                port = None
                for line in out.splitlines():
                    line = line.strip()
                    if line.startswith("Hardware Port:"):
                        port = line.split(":", 1)[1].strip()
                    elif line.startswith("Device:") and port:
                        device = line.split(":", 1)[1].strip()
                        if port.lower() in ("wi-fi", "wifi", "airport"):
                            log.info("WiFi interface: %s (%s)", device, port)
                            return device
            except (subprocess.CalledProcessError, FileNotFoundError) as exc:
                log.debug("hardware port lookup failed: %s", exc)
            log.warning("No WiFi interface found. Is WiFi enabled on this "
                        "Mac? Falling back to en1.")
            return "en1"

        if self.os == "Linux":
            try:
                out = subprocess.run(
                    ["nmcli", "-t", "-f", "DEVICE,TYPE", "device"],
                    capture_output=True, text=True, check=True).stdout
                for line in out.splitlines():
                    dev, _, kind = line.partition(":")
                    if kind == "wifi":
                        return dev
            except (subprocess.CalledProcessError, FileNotFoundError):
                pass
            return "wlan0"

        return ""  # Windows selects automatically

    def power_on(self) -> None:
        """Make sure the WiFi radio is on before trying to join anything."""
        if self.os != "Darwin" or not self.interface:
            return
        try:
            state = subprocess.run(
                ["networksetup", "-getairportpower", self.interface],
                capture_output=True, text=True, check=True).stdout
            if "Off" in state:
                log.info("Turning WiFi on")
                subprocess.run(["networksetup", "-setairportpower",
                                self.interface, "on"], check=True)
                time.sleep(3)
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            log.debug("could not check WiFi power: %s", exc)

    def current_ssid(self) -> Optional[str]:
        try:
            if self.os == "Darwin":
                out = subprocess.run(
                    ["networksetup", "-getairportnetwork", self.interface],
                    capture_output=True, text=True, check=True).stdout
                # "Current Wi-Fi Network: SSID"
                return out.split(": ", 1)[1].strip() if ": " in out else None
            if self.os == "Linux":
                out = subprocess.run(
                    ["nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi"],
                    capture_output=True, text=True, check=True).stdout
                for line in out.splitlines():
                    if line.startswith("yes:"):
                        return line.split(":", 1)[1]
                return None
            if self.os == "Windows":
                out = subprocess.run(
                    ["netsh", "wlan", "show", "interfaces"],
                    capture_output=True, text=True, check=True).stdout
                for line in out.splitlines():
                    parts = line.strip().split(":", 1)
                    if len(parts) == 2 and parts[0].strip() == "SSID":
                        return parts[1].strip()
                return None
        except (subprocess.CalledProcessError, FileNotFoundError, IndexError) as exc:
            log.debug("current_ssid failed: %s", exc)
        return None

    def disconnect(self) -> None:
        """Drop the current WiFi association without joining anything else."""
        if self.os != "Darwin" or not self.interface:
            return
        try:
            subprocess.run(["networksetup", "-setairportpower",
                            self.interface, "off"], check=True)
            time.sleep(1)
            subprocess.run(["networksetup", "-setairportpower",
                            self.interface, "on"], check=True)
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            log.debug("could not cycle WiFi: %s", exc)

    def connect(self, ssid: str, password: Optional[str] = None) -> None:
        log.info("Joining WiFi network %s", ssid)
        if self.os == "Darwin":
            cmd = ["networksetup", "-setairportnetwork", self.interface, ssid]
            if password:
                cmd.append(password)
            subprocess.run(cmd, check=True)
        elif self.os == "Linux":
            cmd = ["nmcli", "device", "wifi", "connect", ssid]
            if password:
                cmd += ["password", password]
            if self.interface:
                cmd += ["ifname", self.interface]
            subprocess.run(cmd, check=True)
        elif self.os == "Windows":
            self._windows_connect(ssid, password)
        else:
            raise RuntimeError(f"WiFi switching not implemented for {self.os}")

    def _windows_connect(self, ssid: str, password: Optional[str]) -> None:
        """netsh needs a stored profile; create one on the fly if necessary."""
        if password:
            profile = f"""<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
  <name>{ssid}</name>
  <SSIDConfig><SSID><name>{ssid}</name></SSID></SSIDConfig>
  <connectionType>ESS</connectionType>
  <connectionMode>manual</connectionMode>
  <MSM><security>
    <authEncryption>
      <authentication>WPA2PSK</authentication>
      <encryption>AES</encryption>
      <useOneX>false</useOneX>
    </authEncryption>
    <sharedKey>
      <keyType>passPhrase</keyType>
      <protected>false</protected>
      <keyMaterial>{password}</keyMaterial>
    </sharedKey>
  </security></MSM>
</WLANProfile>"""
            with tempfile.NamedTemporaryFile("w", suffix=".xml",
                                             delete=False, encoding="utf-8") as fh:
                fh.write(profile)
                profile_path = fh.name
            try:
                subprocess.run(["netsh", "wlan", "add", "profile",
                                f"filename={profile_path}"], check=True)
            finally:
                os.unlink(profile_path)
        subprocess.run(["netsh", "wlan", "connect", f"name={ssid}"], check=True)


def wait_for_host(host: str, port: int, timeout: float = 60.0) -> bool:
    """Poll a TCP port until it answers. WiFi association is not instant."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=3):
                return True
        except OSError:
            time.sleep(2)
    return False


# --------------------------------------------------------------------------
# SFTP download
# --------------------------------------------------------------------------

def open_sftp(rx: Receiver) -> tuple[paramiko.SSHClient, paramiko.SFTPClient]:
    client = paramiko.SSHClient()

    # Every Reach in hotspot mode answers on the same address (192.168.42.1)
    # with its own host key, so a saved key for one unit makes the next one
    # look like an impersonation attempt and the connection is refused.
    # For hotspot receivers, skip known_hosts entirely: identity there comes
    # from which access point you joined, not from the address.
    if rx.mode != "hotspot":
        client.load_system_host_keys()

    # Receivers are frequently reimaged and rarely have stable host keys.
    # Swap this for RejectPolicy + a known_hosts file if your security posture
    # requires it.
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    kwargs: dict[str, Any] = {
        "hostname": rx.host,
        "port": rx.port,
        "username": rx.username,
        "timeout": 20,
        "banner_timeout": 30,
        "auth_timeout": 30,
        "look_for_keys": False,
        "allow_agent": False,
    }
    if rx.key_file:
        kwargs["key_filename"] = str(expand(rx.key_file))
        kwargs["look_for_keys"] = True
    if rx.password:
        kwargs["password"] = rx.password

    if rx.legacy_algorithms:
        # Some embedded SSH servers only offer old key exchange / host key
        # algorithms that modern paramiko de-prioritises. This re-enables them.
        kwargs["disabled_algorithms"] = {"pubkeys": ["rsa-sha2-512", "rsa-sha2-256"]}

    client.connect(**kwargs)

    # Default window/packet sizes are conservative and throttle throughput on
    # high-latency links such as cellular. Raising them costs nothing here.
    transport = client.get_transport()
    if transport is not None:
        try:
            transport.default_window_size = 4 * 1024 * 1024
            transport.default_max_packet_size = 512 * 1024
            transport.use_compression(False)   # zips are already compressed
        except Exception:
            pass

    return client, client.open_sftp()


def walk_remote(sftp: paramiko.SFTPClient, root: str,
                recursive: bool = True) -> Iterable[tuple[str, paramiko.SFTPAttributes]]:
    """Yield (full_remote_path, attrs) for every regular file under root."""
    try:
        entries = sftp.listdir_attr(root)
    except IOError as exc:
        log.warning("Cannot list %s: %s", root, exc)
        return

    for attrs in entries:
        full = f"{root.rstrip('/')}/{attrs.filename}"
        if stat.S_ISDIR(attrs.st_mode or 0):
            if recursive:
                yield from walk_remote(sftp, full, recursive)
        elif stat.S_ISREG(attrs.st_mode or 0):
            yield full, attrs


# Reach names logs Reach_YYYYMMDDHHMMSS.zip (sometimes with a suffix on the
# prefix, e.g. ReachD_...). The embedded stamp is when the session STARTED.
FILENAME_TS_RE = re.compile(r"(\d{8})(\d{6})")


def data_date(filename: str, fallback_mtime: float,
              grace_minutes: int = 2) -> datetime:
    """Return the UTC day whose data this file actually contains.

    Reach starts a new session a few seconds BEFORE the UTC midnight
    boundary, so Reach_20260130235940.zip is named for Jan 30 but holds
    Jan 31 data. Nudging the start time forward by a few minutes puts the
    file in the right day, and leaves mid-day files (the ones created after
    a logging interruption) in their own day where they belong.

    Falls back to the file's mtime if the name has no timestamp.
    """
    match = FILENAME_TS_RE.search(filename)
    if match:
        try:
            started = datetime.strptime(match.group(1) + match.group(2),
                                        "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            return started + timedelta(minutes=grace_minutes)
        except ValueError:
            pass
    return datetime.fromtimestamp(fallback_mtime, tz=timezone.utc)


def local_target(staging: Path, rx: Receiver, remote_path: str,
                 mtime: float, layout: str = "{site}/{year}/{doy}",
                 grace_minutes: int = 2) -> Path:
    """Build the staging path from the file's true data date."""
    name = Path(remote_path).name
    dt = data_date(name, mtime, grace_minutes)
    rel = layout.format(
        site=rx.site or rx.name,
        device=rx.name,
        year=f"{dt:%Y}",
        doy=f"{dt:%j}",
        month=f"{dt:%m}",
        day=f"{dt:%d}",
        date=f"{dt:%Y-%m-%d}",
    )
    return staging / rel / name


class Session:
    """Running totals for one invocation, so progress is reported against the
    whole job rather than just the file in flight."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.queued = 0          # files identified as needing download
        self.queued_bytes = 0
        self.done = 0
        self.done_bytes = 0
        self.failed = 0
        self.skipped_open = 0    # sessions still being written
        self.uploaded = 0
        self.adopted = 0

    @property
    def elapsed(self) -> float:
        return max(time.monotonic() - self.started, 0.001)

    @property
    def rate(self) -> float:
        return self.done_bytes / self.elapsed

    def eta(self) -> str:
        remaining = self.queued_bytes - self.done_bytes
        if remaining <= 0 or self.rate <= 0:
            return "--:--:--"
        return str(timedelta(seconds=int(remaining / self.rate)))

    def line(self) -> str:
        return (f"[{self.done}/{self.queued}] "
                f"{self.done_bytes / 1e9:.2f}/{self.queued_bytes / 1e9:.2f} GB "
                f"| {self.rate / 1e6:.2f} MB/s | eta {self.eta()}")

    def report(self) -> None:
        log.info("")
        log.info("=" * 62)
        log.info("SESSION SUMMARY")
        log.info("  elapsed          %s", str(timedelta(seconds=int(self.elapsed))))
        log.info("  downloaded       %d of %d queued (%.2f GB)",
                 self.done, self.queued, self.done_bytes / 1e9)
        if self.done:
            log.info("  average rate     %.2f MB/s", self.rate / 1e6)
        if self.failed:
            log.info("  failed           %d", self.failed)
        if self.skipped_open:
            log.info("  skipped (open)   %d session(s) still being written",
                     self.skipped_open)
        if self.adopted:
            log.info("  adopted          %d", self.adopted)
        log.info("  uploaded to Box  %d", self.uploaded)
        remaining = self.queued - self.done - self.failed
        if remaining > 0:
            log.info("  REMAINING        %d file(s) - rerun to continue", remaining)
        log.info("=" * 62)


class Progress:
    """Throttled progress reporter for a single SFTP transfer."""

    def __init__(self, name: str, total: int, every: float = 5.0):
        self.name = name
        self.total = total
        self.every = every
        self.started = time.monotonic()
        self.last = self.started
        self.seen = 0

    def __call__(self, transferred: int, total: int) -> None:
        self.seen = transferred
        now = time.monotonic()
        if now - self.last < self.every:
            return
        self.last = now
        elapsed = now - self.started
        rate = transferred / elapsed if elapsed else 0
        pct = (100.0 * transferred / total) if total else 0
        eta = ((total - transferred) / rate) if rate else 0
        log.info("    %s  %.0f%%  %.1f/%.1f MB  %.2f MB/s  eta %s",
                 self.name, pct, transferred / 1e6, total / 1e6,
                 rate / 1e6, str(timedelta(seconds=int(eta))))

    def summary(self) -> str:
        elapsed = max(time.monotonic() - self.started, 0.001)
        return (f"{self.seen / 1e6:.1f} MB in {elapsed:.0f}s "
                f"({self.seen / elapsed / 1e6:.2f} MB/s)")


def download_receiver(rx: Receiver, staging: Path, manifest: Manifest,
                      dry_run: bool = False,
                      layout: str = "{site}/{year}/{doy}",
                      grace_minutes: int = 2,
                      session: Optional["Session"] = None,
                      box: Optional["BoxTarget"] = None) -> int:
    log.info("=== %s (%s) at %s:%s ===", rx.name, rx.mode, rx.host, rx.port)

    if not wait_for_host(rx.host, rx.port, timeout=30):
        log.error("%s: no response on %s:%s, skipping", rx.name, rx.host, rx.port)
        return 0

    client = sftp = None
    downloaded = 0
    cutoff = time.time() - rx.max_age_days * 86400

    try:
        client, sftp = open_sftp(rx)

        # Pass 1: work out exactly what needs fetching, so progress can be
        # reported against a known total instead of an open-ended stream.
        todo: list[tuple[str, int, float]] = []
        for remote_dir in rx.remote_dirs:
            for remote_path, attrs in walk_remote(sftp, remote_dir, rx.recursive):
                name = Path(remote_path).name
                size = attrs.st_size or 0
                mtime = float(attrs.st_mtime or 0)

                if rx.patterns and not any(
                        fnmatch.fnmatch(name, pat) for pat in rx.patterns):
                    continue
                if mtime < cutoff:
                    continue
                if manifest.is_downloaded(rx.name, remote_path, size):
                    continue
                if time.time() - mtime < 120:
                    log.info("  skip (still being written): %s", name)
                    if session:
                        session.skipped_open += 1
                    continue
                todo.append((remote_path, size, mtime))

        todo.sort(key=lambda t: t[2])          # oldest first, so gaps close
        queued_bytes = sum(t[1] for t in todo)
        if session:
            session.queued += len(todo)
            session.queued_bytes += queued_bytes

        if not todo:
            log.info("%s: nothing new", rx.name)
            return 0
        log.info("%s: %d file(s) to fetch, %.2f GB",
                 rx.name, len(todo), queued_bytes / 1e9)

        # Pass 2: fetch.
        for idx, (remote_path, size, mtime) in enumerate(todo, 1):
                name = Path(remote_path).name
                dest = local_target(staging, rx, remote_path, mtime,
                                    layout, grace_minutes)
                if dry_run:
                    log.info("  DRY RUN would fetch %s -> %s", remote_path, dest)
                    downloaded += 1
                    continue

                dest.parent.mkdir(parents=True, exist_ok=True)
                part = dest.with_suffix(dest.suffix + ".part")
                log.info("  [%d/%d] fetching %s (%.1f MB)",
                         idx, len(todo), name, size / 1e6)
                prog = Progress(name, size)
                try:
                    sftp.get(remote_path, str(part), callback=prog)
                except KeyboardInterrupt:
                    log.warning("  interrupted during %s - partial file "
                                "discarded, rerun to resume", name)
                    part.unlink(missing_ok=True)
                    raise
                except Exception as exc:
                    log.error("  failed %s: %s", name, exc)
                    part.unlink(missing_ok=True)
                    if session:
                        session.failed += 1
                    continue
                log.info("  done: %s", prog.summary())

                if size and part.stat().st_size != size:
                    log.error("  size mismatch on %s, discarding", name)
                    part.unlink(missing_ok=True)
                    continue

                part.replace(dest)
                os.utime(dest, (mtime, mtime))
                manifest.mark_downloaded(rx.name, remote_path, dest, size, mtime)
                downloaded += 1
                if session:
                    session.done += 1
                    session.done_bytes += size

                # Copy to Box straight away rather than waiting for the whole
                # run to finish. A long backfill that gets interrupted should
                # leave its completed files already in Box, not stranded in
                # staging. Hotspot receivers cannot do this - there is no
                # internet while joined to the receiver's own access point.
                if box is not None:
                    try:
                        box.upload(dest, dest.relative_to(staging))
                        manifest.mark_uploaded(rx.name, remote_path)
                        if session:
                            session.uploaded += 1
                    except Exception as exc:
                        log.warning("  upload deferred for %s: %s", name, exc)

                if session:
                    log.info("  %s", session.line())

                if rx.delete_after_download:
                    try:
                        sftp.remove(remote_path)
                        log.info("  removed from receiver: %s", name)
                    except IOError as exc:
                        log.warning("  could not delete %s: %s", name, exc)

    except paramiko.AuthenticationException:
        log.error("%s: authentication failed", rx.name)
    except Exception as exc:
        log.error("%s: %s", rx.name, exc)
    finally:
        if sftp:
            sftp.close()
        if client:
            client.close()

    log.info("%s: %d new file(s)", rx.name, downloaded)
    return downloaded


def probe_ports(host: str, ports: Optional[list[int]] = None) -> list[int]:
    """Check which of the likely SSH / web ports answer on a host.

    Useful when a receiver sits behind a router and you don't know which
    external port (if any) has been forwarded to its SSH service.
    """
    if ports is None:
        ports = [22, 2201, 2202, 2203, 2204, 2205, 2222, 2022,
                 8022, 22022, 80, 8000, 8001, 8002, 8080, 443]
    open_ports: list[int] = []
    print(f"Probing {host} ...")
    for port in ports:
        try:
            with socket.create_connection((host, port), timeout=3):
                open_ports.append(port)
                print(f"  {port:<6} OPEN")
        except OSError:
            print(f"  {port:<6} closed/filtered")
    print()
    if not open_ports:
        print("Nothing answered. The host may be offline or fully firewalled.")
    return open_ports


def test_receiver(rx: Receiver) -> dict[str, Any]:
    """Check reachability, authentication, and log visibility without
    downloading anything. Returns a result dict for reporting."""
    result: dict[str, Any] = {
        "name": rx.name,
        "mode": rx.mode,
        "host": rx.host,
        "tcp": False,
        "auth": False,
        "dirs": {},
        "would_fetch": 0,
        "newest": None,
        "error": None,
    }

    log.info("--- testing %s (%s:%s) ---", rx.name, rx.host, rx.port)

    if not wait_for_host(rx.host, rx.port, timeout=10):
        result["error"] = (
            f"nothing listening on {rx.host}:{rx.port}. "
            "Wrong IP, receiver offline, or a firewall in between."
        )
        log.error("  %s", result["error"])
        return result
    result["tcp"] = True
    log.info("  port %s open", rx.port)

    client = sftp = None
    try:
        client, sftp = open_sftp(rx)
        result["auth"] = True
        log.info("  authenticated as %s", rx.username)

        cutoff = time.time() - rx.max_age_days * 86400
        newest = 0.0
        for remote_dir in rx.remote_dirs:
            try:
                sftp.stat(remote_dir)
            except IOError:
                result["dirs"][remote_dir] = "NOT FOUND"
                log.error("  %s: not found or not readable", remote_dir)
                continue

            total = matching = fresh = 0
            for remote_path, attrs in walk_remote(sftp, remote_dir, rx.recursive):
                total += 1
                name = Path(remote_path).name
                mtime = float(attrs.st_mtime or 0)
                newest = max(newest, mtime)
                if rx.patterns and not any(
                        fnmatch.fnmatch(name, p) for p in rx.patterns):
                    continue
                matching += 1
                if mtime >= cutoff:
                    fresh += 1

            result["dirs"][remote_dir] = f"{total} files, {matching} match patterns"
            result["would_fetch"] += fresh
            log.info("  %s: %d file(s), %d match patterns, %d within %d days",
                     remote_dir, total, matching, fresh, rx.max_age_days)

        if newest:
            result["newest"] = datetime.fromtimestamp(
                newest, tz=timezone.utc).isoformat(timespec="minutes")
            log.info("  newest file on device: %s UTC", result["newest"])

    except paramiko.AuthenticationException:
        result["error"] = (
            f"authentication failed for user '{rx.username}'. "
            "Check the password, or whether SSH is enabled on this unit."
        )
        log.error("  %s", result["error"])
    except paramiko.SSHException as exc:
        result["error"] = (
            f"SSH handshake failed: {exc}. "
            "Try legacy_algorithms: true for this receiver."
        )
        log.error("  %s", result["error"])
    except Exception as exc:
        result["error"] = str(exc)
        log.error("  %s", exc)
    finally:
        if sftp:
            sftp.close()
        if client:
            client.close()

    return result


def print_test_report(results: list[dict[str, Any]]) -> int:
    print()
    print(f"{'RECEIVER':<16} {'HOST':<18} {'PORT':<6} {'AUTH':<6} "
          f"{'NEW':<6} NOTES")
    print("-" * 88)
    failures = 0
    for r in results:
        port_ok = "ok" if r["tcp"] else "FAIL"
        auth_ok = "ok" if r["auth"] else ("FAIL" if r["tcp"] else "-")
        note = r["error"] or "; ".join(
            f"{d}: {v}" for d, v in r["dirs"].items()) or ""
        print(f"{r['name']:<16} {r['host']:<18} {port_ok:<6} {auth_ok:<6} "
              f"{r['would_fetch']:<6} {note[:40]}")
        if r["error"] or not r["auth"]:
            failures += 1
    print()
    if failures:
        print(f"{failures} receiver(s) not ready.")
    else:
        print("All receivers reachable.")
    return 1 if failures else 0


# --------------------------------------------------------------------------
# Box upload
# --------------------------------------------------------------------------

class BoxTarget:
    """Uploads staged files to Box, either via a mounted Box Drive folder
    or via the Box API using a Client Credentials Grant service account."""

    def __init__(self, cfg: dict[str, Any]):
        self.mode = cfg.get("mode", "drive")
        self.cfg = cfg
        self._client = None
        self._folder_cache: dict[str, str] = {}

        if self.mode == "drive":
            configured = cfg.get("drive_root", "auto")
            if str(configured).lower() == "auto":
                found = find_box_root()
                if found is None:
                    raise RuntimeError(
                        "Could not find a Box Drive folder on this machine. "
                        "Is Box Drive installed and signed in? Set "
                        "box.drive_root explicitly in the config, or run with "
                        "--find-box to see what was checked."
                    )
                subpath = cfg.get("drive_subpath", "")
                self.root = found / subpath if subpath else found
                log.info("Using Box Drive folder: %s", self.root)
            else:
                self.root = expand(configured)
            self.root.mkdir(parents=True, exist_ok=True)

    # -- Box Drive ---------------------------------------------------------
    def _upload_drive(self, local: Path, rel: Path) -> None:
        dest = self.root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local, dest)

    # -- Box API -----------------------------------------------------------
    @property
    def client(self):
        if self._client is None:
            from boxsdk import Client, CCGAuth
            auth = CCGAuth(
                client_id=self.cfg["client_id"],
                client_secret=self.cfg["client_secret"],
                enterprise_id=self.cfg.get("enterprise_id"),
                user=self.cfg.get("as_user_id"),
            )
            self._client = Client(auth)
        return self._client

    def _folder_id_for(self, rel_dir: Path) -> str:
        from boxsdk.exception import BoxAPIError
        folder_id = str(self.cfg["root_folder_id"])
        accumulated = Path(".")
        for part in rel_dir.parts:
            accumulated = accumulated / part
            cached = self._folder_cache.get(str(accumulated))
            if cached:
                folder_id = cached
                continue
            parent = self.client.folder(folder_id)
            found = None
            for item in parent.get_items(limit=1000):
                if item.type == "folder" and item.name == part:
                    found = item.id
                    break
            if found is None:
                try:
                    found = parent.create_subfolder(part).id
                except BoxAPIError as exc:
                    if exc.status == 409:  # created concurrently
                        found = exc.context_info["conflicts"][0]["id"]
                    else:
                        raise
            self._folder_cache[str(accumulated)] = found
            folder_id = found
        return folder_id

    def _upload_api(self, local: Path, rel: Path) -> None:
        from boxsdk.exception import BoxAPIError
        folder = self.client.folder(self._folder_id_for(rel.parent))
        size = local.stat().st_size
        try:
            if size > CHUNKED_UPLOAD_THRESHOLD:
                folder.get_chunked_uploader(str(local), file_name=rel.name).start()
            else:
                folder.upload(str(local), file_name=rel.name)
        except BoxAPIError as exc:
            if exc.status == 409:  # same name already there -> new version
                existing_id = exc.context_info["conflicts"]["id"]
                existing = self.client.file(existing_id)
                if size > CHUNKED_UPLOAD_THRESHOLD:
                    existing.get_chunked_uploader(str(local)).start()
                else:
                    existing.update_contents(str(local))
                log.info("  uploaded new version of %s", rel.name)
            else:
                raise

    # -- public ------------------------------------------------------------
    def upload(self, local: Path, rel: Path) -> None:
        if self.mode == "drive":
            self._upload_drive(local, rel)
        else:
            self._upload_api(local, rel)


def adopt_existing(receivers: list[Receiver], box: "BoxTarget", staging: Path,
                   manifest: Manifest, layout: str, grace: int,
                   dry_run: bool = False) -> int:
    """Record files already present in Box as downloaded and uploaded.

    Use this when you have been fetching logs by hand and don't want the first
    scheduled run to pull them all again. Matching is by filename, which is
    safe here because Reach filenames embed a timestamp and are unique.
    """
    if box.mode != "drive":
        log.error("--adopt-existing only works with box.mode: drive")
        return 0

    adopted = 0
    for rx in receivers:
        # Where this receiver's files would land.
        sample = local_target(staging, rx, "x/PLACEHOLDER", 0.0, layout, grace)
        rel_dir = sample.parent.relative_to(staging)
        box_dir = box.root / rel_dir

        if not box_dir.is_dir():
            log.info("%s: nothing at %s yet", rx.name, box_dir)
            continue

        remote_root = rx.remote_dirs[0].rstrip("/") if rx.remote_dirs else ""
        found = 0
        for existing in sorted(box_dir.iterdir()):
            if not existing.is_file() or existing.name.startswith("."):
                continue

            # Manually downloaded copies sometimes lack the .zip suffix, so
            # match on the name with and without it.
            name = existing.name
            variants = {name}
            if name.endswith(".zip"):
                variants.add(name[:-4])
            else:
                variants.add(name + ".zip")

            if rx.patterns and not any(
                    fnmatch.fnmatch(v, p)
                    for v in variants for p in rx.patterns):
                continue

            size = existing.stat().st_size
            mtime = existing.stat().st_mtime

            # Record every variant, since we cannot tell from here which form
            # the receiver uses.
            new_here = False
            for variant in sorted(variants):
                remote_path = f"{remote_root}/{variant}"
                if manifest.is_downloaded(rx.name, remote_path, size):
                    continue
                new_here = True
                if dry_run:
                    continue
                manifest.mark_downloaded(rx.name, remote_path, existing,
                                         size, mtime)
                manifest.mark_uploaded(rx.name, remote_path)

            if new_here:
                found += 1
                log.info("  %s %s (%.1f MB)",
                         "would adopt" if dry_run else "adopted",
                         name, size / 1e6)

        log.info("%s: adopted %d existing file(s) from %s", rx.name, found, box_dir)
        adopted += found

    log.info("Adopted %d file(s). These will not be downloaded again.", adopted)
    log.info("NOTE: matching is by filename and size is taken from the local "
             "copy. If a Box file is truncated, it will be re-fetched.")
    return adopted


def explain_receiver(rx: Receiver, manifest: Manifest) -> None:
    """List every file on the receiver with the verdict and the reason.

    Answers 'what will it fetch, what will it skip, and why' without
    transferring anything.
    """
    log.info("=== %s (%s:%s) ===", rx.name, rx.host, rx.port)
    if not wait_for_host(rx.host, rx.port, timeout=15):
        log.error("%s unreachable", rx.name)
        return

    cutoff = time.time() - rx.max_age_days * 86400
    rows: list[tuple[str, str, str, int]] = []
    client = sftp = None
    try:
        client, sftp = open_sftp(rx)
        for remote_dir in rx.remote_dirs:
            for remote_path, attrs in walk_remote(sftp, remote_dir, rx.recursive):
                name = Path(remote_path).name
                size = attrs.st_size or 0
                mtime = float(attrs.st_mtime or 0)

                if rx.patterns and not any(
                        fnmatch.fnmatch(name, pat) for pat in rx.patterns):
                    rows.append((name, "SKIP", "does not match patterns", size))
                elif manifest.is_downloaded(rx.name, remote_path, size):
                    rows.append((name, "HAVE", "already downloaded", size))
                elif mtime < cutoff:
                    age = (time.time() - mtime) / 86400
                    rows.append((name, "SKIP",
                                 f"older than max_age_days ({age:.0f}d)", size))
                elif time.time() - mtime < 120:
                    rows.append((name, "SKIP", "still being written", size))
                else:
                    rows.append((name, "FETCH", "new", size))
    except Exception as exc:
        log.error("%s: %s", rx.name, exc)
        return
    finally:
        if sftp:
            sftp.close()
        if client:
            client.close()

    rows.sort()
    print(f"\n{'FILE':<34} {'VERDICT':<9} {'MB':>7}  REASON")
    print("-" * 82)
    for name, verdict, reason, size in rows:
        print(f"{name:<34} {verdict:<9} {size / 1e6:>7.1f}  {reason}")

    counts: dict[str, int] = {}
    fetch_bytes = 0
    for _, verdict, _, size in rows:
        counts[verdict] = counts.get(verdict, 0) + 1
        if verdict == "FETCH":
            fetch_bytes += size
    print()
    print(f"  HAVE  {counts.get('HAVE', 0):>4}  already downloaded, will not fetch again")
    print(f"  SKIP  {counts.get('SKIP', 0):>4}  filtered out")
    print(f"  FETCH {counts.get('FETCH', 0):>4}  would download, {fetch_bytes / 1e9:.2f} GB")


def print_status(receivers: list[Receiver], manifest: Manifest,
                 verbose: bool = False) -> int:
    """Summarise what the manifest knows, per receiver."""
    by_rx: dict[str, list[dict]] = {}
    for rec in manifest.data.values():
        by_rx.setdefault(rec.get("receiver", "?"), []).append(rec)

    names = [rx.name for rx in receivers] or sorted(by_rx)
    for name in names:
        recs = by_rx.get(name, [])

        # The manifest stores each file with and without the .zip suffix so
        # adoption matches either spelling. Collapse them for display.
        seen: dict[str, dict] = {}
        for rec in recs:
            stem = Path(rec["remote_path"]).name
            stem = stem[:-4] if stem.endswith(".zip") else stem
            prev = seen.get(stem)
            if prev is None or (rec.get("uploaded") and not prev.get("uploaded")):
                seen[stem] = rec

        files = sorted(seen.items())
        uploaded = sum(1 for _, r in files if r.get("uploaded"))
        total_mb = sum(r.get("size", 0) for _, r in files) / 1e6

        print(f"\n{name}: {len(files)} file(s), {uploaded} in Box, "
              f"{total_mb / 1000:.1f} GB")
        if not files:
            continue

        print(f"  earliest: {files[0][0]}")
        print(f"  latest:   {files[-1][0]}")
        pending = [n for n, r in files if not r.get("uploaded")]
        if pending:
            print(f"  awaiting upload: {len(pending)}")

        if verbose:
            for n, r in files:
                mark = "box" if r.get("uploaded") else "staged"
                print(f"    {mark:<7} {n}  {r.get('size', 0) / 1e6:.1f} MB")

    if not verbose:
        print("\nRun with -v to list every file.")
    return 0


def upload_pending(manifest: Manifest, staging: Path, box: BoxTarget,
                   dry_run: bool = False) -> int:
    pending = manifest.pending_uploads()
    if not pending:
        log.info("Nothing pending upload.")
        return 0

    log.info("Uploading %d staged file(s) to Box (%s)", len(pending), box.mode)
    count = 0
    for rec in pending:
        local = Path(rec["local_path"])
        if not local.exists():
            log.warning("  missing from staging, skipping: %s", local)
            continue
        rel = local.relative_to(staging)
        if dry_run:
            log.info("  DRY RUN would upload %s", rel)
            count += 1
            continue
        try:
            box.upload(local, rel)
            manifest.mark_uploaded(rec["receiver"], rec["remote_path"])
            log.info("  uploaded %s", rel)
            count += 1
        except Exception as exc:
            log.error("  upload failed for %s: %s", rel, exc)
    return count


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Pull data from GNSS receivers into Box.")
    ap.add_argument("--config", type=Path)
    ap.add_argument("--probe", metavar="HOST",
                    help="Check which ports answer on a host, to find a "
                         "forwarded SSH port. Needs no config.")
    ap.add_argument("--find-box", action="store_true",
                    help="Print the detected Box Drive folder and exit.")
    ap.add_argument("--receiver", action="append",
                    help="Only process this receiver (repeatable).")
    ap.add_argument("--stage-only", action="store_true",
                    help="Download but do not upload to Box.")
    ap.add_argument("--no-wifi", action="store_true",
                    help="Do not switch WiFi networks. Use when you have "
                         "already joined the receiver's hotspot yourself.")
    ap.add_argument("--explain", action="store_true",
                    help="List every file on each receiver with the verdict "
                         "(HAVE / SKIP / FETCH) and the reason.")
    ap.add_argument("--status", action="store_true",
                    help="Show what the manifest knows. Add -v for every file.")
    ap.add_argument("--adopt-existing", action="store_true",
                    help="Mark files already in Box as done, so they are not "
                         "downloaded again. Run once before the first pull.")
    ap.add_argument("--upload-pending", action="store_true",
                    help="Skip downloads; upload anything already staged.")
    ap.add_argument("--test", action="store_true",
                    help="Check connectivity, login, and log visibility for "
                         "each receiver. Downloads nothing.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.probe:
        probe_ports(args.probe)
        return 0

    if args.find_box:
        found = find_box_root()
        if found:
            print(f"Box Drive folder: {found}")
            return 0
        print("No Box Drive folder found. Check that Box Drive is installed "
              "and signed in, then set box.drive_root manually.")
        return 1

    if not args.config:
        ap.error("--config is required")

    receivers, cfg = load_config(args.config)
    staging = expand(cfg.get("staging_dir", "~/gnss_staging"))

    if args.receiver:
        wanted = set(args.receiver)
        receivers = [r for r in receivers if r.name in wanted]
        if not receivers:
            log.error("No receivers matched %s", sorted(wanted))
            return 1

    # Test mode runs before Box is touched, so a misconfigured Box path
    # doesn't stop you from diagnosing the receivers.
    if args.test:
        skipped = [r for r in receivers if r.mode == "hotspot"]
        if skipped and not args.receiver:
            log.info("Skipping hotspot receivers (%s). Test those with "
                     "--test --receiver NAME while joined to their WiFi.",
                     ", ".join(r.name for r in skipped))
            receivers = [r for r in receivers if r.mode == "network"]
        return print_test_report([test_receiver(r) for r in receivers])

    staging.mkdir(parents=True, exist_ok=True)
    manifest = Manifest(expand(cfg.get("manifest", staging / "manifest.json")))
    box = BoxTarget(cfg["box"])

    if args.explain:
        for rx in receivers:
            if rx.mode == "hotspot" and not args.receiver:
                continue
            explain_receiver(rx, manifest)
        return 0

    if args.status:
        return print_status(receivers, manifest, args.verbose)

    if args.adopt_existing:
        adopt_existing(receivers, box, staging, manifest,
                       cfg.get("layout", "{site}/{year}/{doy}"),
                       int(cfg.get("midnight_grace_minutes", 2)),
                       args.dry_run)
        return 0

    if args.upload_pending:
        upload_pending(manifest, staging, box, args.dry_run)
        return 0

    network = [r for r in receivers if r.mode == "network"]
    hotspot = [r for r in receivers if r.mode == "hotspot"]

    # 1. LAN receivers first, while we still have internet.
    layout = cfg.get("layout", "{site}/{year}/{doy}")
    grace = int(cfg.get("midnight_grace_minutes", 2))
    session = Session()

    live_box = None if (args.stage_only or args.dry_run) else box
    for rx in network:
        download_receiver(rx, staging, manifest, args.dry_run, layout, grace,
                          session, live_box)

    if network and not args.stage_only:
        # Anything the inline upload could not complete.
        session.uploaded += upload_pending(manifest, staging, box, args.dry_run)

    # 2. Hotspot receivers. Each one costs us our internet connection, so
    #    everything is staged and uploaded once we are back on a real network.
    if hotspot:
        # Copying into the Box Drive folder is a local file copy, so it works
        # with no internet - Box Drive queues the sync for later. Only the
        # API mode needs a live connection, and that cannot run from a
        # receiver hotspot.
        hotspot_box = live_box if box.mode == "drive" else None
        if live_box is not None and hotspot_box is None:
            log.info("box.mode is 'api', so hotspot files are staged now and "
                     "uploaded after rejoining the network.")

        wifi = None
        home_ssid = home_password = None

        if args.no_wifi:
            log.info("--no-wifi: using whichever network is already joined.")
        else:
            wifi = WiFi(cfg.get("wifi", {}).get("interface"))
            wifi.power_on()
            home_ssid = cfg.get("wifi", {}).get("home_ssid")
            home_password = cfg.get("wifi", {}).get("home_password")
            if home_ssid:
                log.info("Will return to WiFi network %s when finished",
                         home_ssid)

        try:
            for rx in hotspot:
                if not args.no_wifi:
                    if not rx.ssid:
                        log.error("%s: hotspot mode requires an 'ssid'", rx.name)
                        continue
                    try:
                        if not args.dry_run:
                            wifi.connect(rx.ssid, rx.wifi_password)
                            if not wait_for_host(rx.host, rx.port, timeout=60):
                                log.error("%s: joined %s but %s:%s never "
                                          "answered", rx.name, rx.ssid,
                                          rx.host, rx.port)
                                continue
                    except subprocess.CalledProcessError as exc:
                        log.error("%s: could not join %s (%s)",
                                  rx.name, rx.ssid, exc)
                        continue
                download_receiver(rx, staging, manifest, args.dry_run,
                                  layout, grace, session, hotspot_box)
        finally:
            if args.no_wifi:
                log.info("--no-wifi: leaving the WiFi connection as it is.")
            elif home_ssid and wifi is not None and not args.dry_run:
                try:
                    wifi.connect(home_ssid, home_password)
                    time.sleep(5)
                except subprocess.CalledProcessError as exc:
                    log.error("Could not rejoin %s: %s", home_ssid, exc)
            elif not home_ssid and not args.dry_run:
                # Wired machine: nothing to rejoin, just drop the hotspot so
                # the WiFi radio is not left associated with a receiver.
                log.info("No home_ssid set; disconnecting from the hotspot.")
                if wifi is not None:
                    wifi.disconnect()

        if not args.stage_only:
            session.uploaded += upload_pending(manifest, staging, box,
                                               args.dry_run)

    session.report()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log.warning("Interrupted. Completed files are saved; rerun to resume.")
        sys.exit(130)
