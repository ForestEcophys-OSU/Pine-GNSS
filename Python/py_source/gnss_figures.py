#!/usr/bin/env python3
"""
gnss_figures.py - publication figures from the VOD made by gnss_vod.py.

Reads the monthly VOD files ({site}_{receiver}_vod_anom_YYYY-MM.parquet) and
draws hemisphere plots of mean VOD per sky cell, for any date range.

  hemi       one high-resolution figure, receivers side by side, for a period
             (e.g. July-August), saved as PNG (300 dpi), PDF (vector) and
             one PNG per receiver.
  timelapse  one frame per --frame-days window (default 7 days), receivers
             side by side, saved as a multi-page TIFF (one page per frame)
             plus an animated GIF for quick viewing.

The cell means are computed only from the data inside each period, so a
July-August figure shows July-August VOD, not the whole-record mean.

--smooth S (degrees, hemi only) draws a spatially smoothed map: each cell
becomes the Gaussian-weighted mean (sigma S, great-circle distance) of the
observations in the cells around it, so cell-to-cell noise is averaged out and
one-cell holes are filled. A cell is drawn when at least half of its kernel
weight falls on cells with data, so the large unobserved patch to the north
stays empty and the map is not extrapolated past its edges. Files get a
_smooth{S} suffix.

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_figures.py hemi      --receiver H --receiver I --start 2026-07-01 --end 2026-08-31
    python Python/py_source/gnss_figures.py timelapse --receiver H --receiver I --start 2026-06-01 --end 2026-10-01

Outputs go to <vod dir>/{site}/figures/ (default vod dir: ~/gnss_staging/vod).
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib.collections import PatchCollection  # noqa: E402

log = logging.getLogger("gnss_figures")

HEMI_RESOLUTION = 2      # degrees, same grid as gnss_vod.py / the notebook
CLIM = (-0.1, 3)         # same colour range as the notebook


def _date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def load_vod(vod_dir: Path, site: str, rx: str, band: str, start: date, end: date) -> pd.DataFrame:
    """Epoch, CellID and one VOD band for start <= day <= end (UTC), read
    only from the monthly files that overlap the period."""
    folder = vod_dir / site / rx
    months = pd.period_range(start, end, freq="M")
    frames = []
    for m in months:
        f = folder / f"{site}_{rx}_vod_anom_{m}.parquet"
        if f.exists():
            frames.append(pd.read_parquet(f, columns=["Epoch", "CellID", band]))
    if not frames:
        return pd.DataFrame(columns=["Epoch", "CellID", band])
    df = pd.concat(frames)
    t0, t1 = pd.Timestamp(start), pd.Timestamp(end + timedelta(days=1))
    df = df[(df["Epoch"] >= t0) & (df["Epoch"] < t1)]
    return df.dropna(subset=[band])


def cell_means(df: pd.DataFrame, band: str, min_count: int) -> pd.Series:
    """Mean VOD per sky cell, keeping cells with more than min_count values."""
    g = df.groupby("CellID")[band].agg(["mean", "count"])
    return g.loc[g["count"] > min_count, "mean"]


def cell_stats(df: pd.DataFrame, band: str, min_count: int) -> pd.DataFrame:
    g = df.groupby("CellID")[band].agg(["mean", "count"])
    return g[g["count"] > min_count]


def smooth_cells(stats: pd.DataFrame, grid: pd.DataFrame, sigma: float,
                 cover: float = 0.5, chunk: int = 800) -> pd.Series:
    """Gaussian-weighted (great-circle distance, sigma in degrees) mean of the
    observations around each grid cell; weights = kernel x observation count."""
    az, el = np.radians(grid["azi"].values), np.radians(grid["ele"].values)
    xyz = np.c_[np.cos(el) * np.sin(az), np.cos(el) * np.cos(az), np.sin(el)]
    has = grid.index.isin(stats.index)
    src = xyz[has]
    st = stats.reindex(grid.index[has])
    cnt, val = st["count"].values.astype(float), st["mean"].values
    s2 = 2 * np.radians(sigma) ** 2
    out = np.full(len(grid), np.nan)
    for i in range(0, len(grid), chunk):
        blk = xyz[i:i + chunk]
        d_all = np.arccos(np.clip(blk @ xyz.T, -1, 1))
        k_all = np.exp(-d_all ** 2 / s2)
        k = k_all[:, has]
        ok = k.sum(1) >= cover * k_all.sum(1)
        w = k * cnt
        out[i:i + chunk] = np.where(ok, (w @ val) / np.maximum(w.sum(1), 1e-12), np.nan)
    return pd.Series(out, index=grid.index).dropna()


def draw(ax, patches: pd.Series, means: pd.Series, title: str, cmap: str):
    ax.set_rlim([0, 90])
    ax.set_theta_zero_location("N")
    ax.set_theta_direction(-1)
    ax.set_title(title, pad=22)
    # Radius is 90 - elevation: zenith at the centre, horizon at the edge.
    ax.set_yticks([30, 60])
    ax.set_yticklabels(["60°", "30°"], fontsize=8, color="0.3")   # elevation
    ax.set_rlabel_position(112.5)
    ax.tick_params(axis="x", pad=2)
    if means.empty:
        ax.text(0, 0, "no data", ha="center", va="center", fontsize=14, color="0.4",
                transform=ax.transAxes, position=(0.5, 0.5))
        return None
    ip = pd.concat([patches, means.rename("v")], join="inner", axis=1)
    pc = PatchCollection(ip.Patches, array=ip["v"].values, cmap=cmap,
                         edgecolor="face", linewidth=0.5)
    pc.set_clim(CLIM)
    ax.add_collection(pc)
    return pc


def figure(patches, panels, suptitle: str, band: str, cmap: str, size=(6.2, 6.6),
           title_y: float = 1.06):
    """panels: list of (title, means). One polar panel each, shared colour bar."""
    n = len(panels)
    fig, axes = plt.subplots(1, n, figsize=(size[0] * n, size[1]),
                             subplot_kw=dict(projection="polar"), squeeze=False)
    pc = None
    for ax, (title, means) in zip(axes[0], panels):
        pc = draw(ax, patches, means, title, cmap) or pc
    if pc is None:   # every panel empty: still draw a colour bar for consistency
        pc = plt.cm.ScalarMappable(norm=plt.Normalize(*CLIM), cmap=cmap)
    # title_y > 1 puts the title above the axes; fine for savefig with
    # bbox_inches="tight", but timelapse frames are grabbed from the canvas
    # as-is, so they pass a value inside the figure (< 1).
    fig.suptitle(suptitle, fontsize=14, y=title_y)
    fig.colorbar(pc, ax=axes[0].tolist(), location="bottom", shrink=0.45, pad=0.07,
                 label=f"GNSS-VOD ({band})")
    return fig


def cmd_hemi(args, patches, vod_dir: Path, out: Path) -> None:
    label = f"{args.start:%Y-%m-%d} to {args.end:%Y-%m-%d}"
    tag = f"_smooth{args.smooth:g}" if args.smooth else ""
    panels = []
    for rx in args.receiver:
        df = load_vod(vod_dir, args.site, rx, args.band, args.start, args.end)
        days = df["Epoch"].dt.normalize().nunique() if len(df) else 0
        if args.smooth:
            means = smooth_cells(cell_stats(df, args.band, args.min_count), args.grid, args.smooth)
        else:
            means = cell_means(df, args.band, args.min_count)
        log.info("%s: %d values over %d days, %d cells", rx, len(df), days, len(means))
        name = args.names.get(rx, rx)
        panels.append((f"{name}\n{days} days with data", means))

        # one file per receiver as well
        f1 = figure(patches, [panels[-1]], f"{args.site} {name} — {args.band}, {label}",
                    args.band, args.cmap)
        p = out / f"{args.site}_{rx}_{args.band}_{args.start:%Y%m%d}-{args.end:%Y%m%d}{tag}.png"
        f1.savefig(p, dpi=args.dpi, bbox_inches="tight")
        plt.close(f1)
        log.info("  wrote %s", p.name)

    rxs = "".join(args.receiver)
    how = (f"smoothed, σ = {args.smooth:g}°" if args.smooth
           else f"cells with > {args.min_count} observations")
    fig = figure(patches, panels, f"{args.site} — {args.band}, {label} ({how})", args.band, args.cmap)
    stem = out / f"{args.site}_{rxs}_{args.band}_{args.start:%Y%m%d}-{args.end:%Y%m%d}{tag}"
    fig.savefig(f"{stem}.png", dpi=args.dpi, bbox_inches="tight")
    fig.savefig(f"{stem}.pdf", bbox_inches="tight")
    plt.close(fig)
    log.info("  wrote %s.png / .pdf", stem.name)


def cmd_timelapse(args, patches, vod_dir: Path, out: Path) -> None:
    from PIL import Image

    data = {rx: load_vod(vod_dir, args.site, rx, args.band, args.start, args.end)
            for rx in args.receiver}
    frames = []
    w0 = args.start
    while w0 < args.end:
        w1 = min(w0 + timedelta(days=args.frame_days - 1), args.end)
        t0, t1 = pd.Timestamp(w0), pd.Timestamp(w1 + timedelta(days=1))
        panels = []
        for rx in args.receiver:
            df = data[rx]
            df = df[(df["Epoch"] >= t0) & (df["Epoch"] < t1)]
            days = df["Epoch"].dt.normalize().nunique() if len(df) else 0
            panels.append((f"{args.names.get(rx, rx)}  ({days}/{(w1 - w0).days + 1} days)",
                           cell_means(df, args.band, args.frame_min_count)))
        fig = figure(patches, panels,
                     f"{args.site} — {args.band}   {w0:%b %d} – {w1:%b %d, %Y}",
                     args.band, args.cmap, size=(5.2, 6.2), title_y=0.985)
        fig.canvas.draw()
        img = Image.frombuffer("RGBA", fig.canvas.get_width_height(),
                               fig.canvas.buffer_rgba()).convert("RGB")
        plt.close(fig)
        frames.append(img)
        log.info("  frame %s – %s: %s", w0, w1,
                 ", ".join(f"{t.splitlines()[0]}" for t, _ in panels))
        w0 = w1 + timedelta(days=1)

    rxs = "".join(args.receiver)
    stem = out / (f"{args.site}_{rxs}_{args.band}_timelapse_"
                  f"{args.start:%Y%m%d}-{args.end:%Y%m%d}_{args.frame_days}d")
    # Multi-page TIFF: one page per frame, lossless (deflate), at --timelapse-dpi.
    frames[0].save(f"{stem}.tif", save_all=True, append_images=frames[1:],
                   compression="tiff_deflate", dpi=(args.timelapse_dpi, args.timelapse_dpi))
    # Animated GIF of the same frames, smaller, opens in any browser / slide.
    small = [f.resize((f.width // 2, f.height // 2), Image.LANCZOS) for f in frames]
    small[0].save(f"{stem}.gif", save_all=True, append_images=small[1:],
                  duration=args.frame_ms, loop=0)
    log.info("wrote %s.tif (%d frames) and .gif", stem.name, len(frames))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["hemi", "timelapse"])
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--receiver", action="append", required=True)
    ap.add_argument("--name", action="append", default=[],
                    help="label for a receiver, RX=Label, e.g. H='H (mixed stand)'")
    ap.add_argument("--start", type=_date, required=True)
    ap.add_argument("--end", type=_date, required=True, help="last day, inclusive")
    ap.add_argument("--band", default="VOD1", choices=["VOD1", "VOD2"])
    ap.add_argument("--min-count", type=int, default=40,
                    help="hemi: observations a cell needs to be drawn (default 40)")
    ap.add_argument("--frame-days", type=int, default=7, help="timelapse: days per frame")
    ap.add_argument("--frame-min-count", type=int, default=5,
                    help="timelapse: observations a cell needs in one frame (default 5)")
    ap.add_argument("--frame-ms", type=int, default=700, help="GIF: ms per frame")
    ap.add_argument("--dpi", type=int, default=300, help="hemi: PNG resolution")
    ap.add_argument("--timelapse-dpi", type=int, default=200)
    ap.add_argument("--cmap", default="viridis")
    ap.add_argument("--smooth", type=float, default=0,
                    help="hemi: Gaussian smoothing sigma in degrees (0 = off)")
    ap.add_argument("--vod-dir", default="~/gnss_staging/vod")
    ap.add_argument("--out-dir", help="default: <vod dir>/<site>/figures")
    args = ap.parse_args()
    args.names = dict(n.split("=", 1) for n in args.name)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    import gnssvod as gv
    hemi = gv.hemibuild(HEMI_RESOLUTION)
    patches = hemi.patches()
    args.grid = hemi.grid
    vod_dir = Path(args.vod_dir).expanduser()
    out = Path(args.out_dir).expanduser() if args.out_dir else vod_dir / args.site / "figures"
    out.mkdir(parents=True, exist_ok=True)
    if args.command == "timelapse":
        matplotlib.rcParams["figure.dpi"] = args.timelapse_dpi
        cmd_timelapse(args, patches, vod_dir, out)
    else:
        cmd_hemi(args, patches, vod_dir, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
