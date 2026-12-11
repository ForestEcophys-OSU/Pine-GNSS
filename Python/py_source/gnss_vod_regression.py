#!/usr/bin/env python3
"""
gnss_vod_regression.py - regressions of daily mean VOD between forest stands.

Input: the daily CSVs written by `gnss_weekly.py season` (daily mean VOD with
the sky mask and elevation cut already applied), from one or more folders,
e.g. <vod dir>/Me4/season and <vod dir>/Me4/season_flox.

Each pair (--pair Y=X, both receiver names or a group of receivers) is matched
on the days both have data. A group (--group NAME=RX1,RX2,...) is fitted per
member as well as pooled, because successive units looking at the same trees
can differ by an offset.

Statistics per fit: n days, OLS slope +/- SE, intercept, R^2, p, reduced major
axis (RMA) slope (both axes carry error), Spearman rho.

Outputs: <out dir>/{site}_{band}_regression.csv and .png

Usage (from the repo root, venv active)
---------------------------------------
    python Python/py_source/gnss_vod_regression.py \
        --daily ~/gnss_staging/vod/Me4/season/Me4_VOD1_season_daily.csv \
        --daily ~/gnss_staging/vod/Me4/season_flox/Me4_VOD1_season_daily.csv \
        --group "Flox trees=Reach-07,ReachS-Me4,MD" \
        --pair "I=H" --pair "Flox trees=H" --pair "Flox trees=I" \
        --name "H=H (mixed stand)" --name "I=I (old growth)"
"""
from __future__ import annotations

import argparse
import textwrap
import logging
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from scipy import stats  # noqa: E402

log = logging.getLogger("gnss_vod_regression")

# Same colours as the season figures (matplotlib default cycle), one per
# receiver in the order given; marker shapes as a second cue.
COLORS = ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd"]
MARKERS = ["o", "s", "^", "D", "v"]


def fit(x: np.ndarray, y: np.ndarray) -> dict:
    n = len(x)
    if n < 3:
        return dict(n=n)
    r = stats.linregress(x, y)
    rma = np.sign(r.rvalue) * np.std(y, ddof=1) / np.std(x, ddof=1)
    rho = stats.spearmanr(x, y).statistic
    return dict(n=n, slope=r.slope, slope_se=r.stderr, intercept=r.intercept,
                r2=r.rvalue ** 2, p=r.pvalue, rma_slope=rma,
                rma_intercept=np.mean(y) - rma * np.mean(x), spearman=rho)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--daily", action="append", required=True, type=Path,
                    help="season daily CSV (date, mean, receiver, series)")
    ap.add_argument("--pair", action="append", required=True, help="Y=X")
    ap.add_argument("--group", action="append", default=[], help="NAME=RX1,RX2,...")
    ap.add_argument("--name", action="append", default=[], help="RX=Label")
    ap.add_argument("--series", default="processed", choices=["processed", "raw"])
    ap.add_argument("--site", default="Me4")
    ap.add_argument("--band", default="VOD1")
    ap.add_argument("--out-dir", type=Path, default=Path("~/gnss_staging/vod/Me4/regression"))
    ap.add_argument("--dpi", type=int, default=150)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")

    d = pd.concat([pd.read_csv(p.expanduser()) for p in args.daily])
    d = d[d["series"] == args.series]
    wide = d.pivot_table(index="date", columns="receiver", values="mean")
    names = dict(s.split("=", 1) for s in args.name)
    groups = {k: v.split(",") for k, v in (s.split("=", 1) for s in args.group)}

    def members(key: str) -> list[str]:
        return groups.get(key, [key])

    rows = []
    pairs = [p.split("=", 1) for p in args.pair]
    fig, axs = plt.subplots(1, len(pairs), figsize=(5.2 * len(pairs), 5.9), squeeze=False)
    for ax, (ykey, xkey) in zip(axs[0], pairs):
        lo, hi = np.inf, -np.inf
        pooled_x, pooled_y = [], []
        ymem, xmem = members(ykey), members(xkey)
        many = len(ymem) > 1 or len(xmem) > 1
        for i, (yr, xr) in enumerate([(a, b) for a in ymem for b in xmem]):
            if yr not in wide or xr not in wide:
                log.warning("%s or %s has no daily data, skipped", yr, xr)
                continue
            m = wide[[xr, yr]].dropna()
            if m.empty:
                continue
            x, y = m[xr].to_numpy(), m[yr].to_numpy()
            pooled_x.append(x)
            pooled_y.append(y)
            res = fit(x, y)
            rows.append(dict(y=yr, x=xr, fit="member" if many else "pair",
                             first=m.index.min(), last=m.index.max(), **res))
            if len(ymem) > 1:
                lab = names.get(yr, yr)
            elif len(xmem) > 1:
                lab = names.get(xr, xr)
            else:
                lab = "OLS fit"
            ax.scatter(x, y, s=22, color=COLORS[i % 5], marker=MARKERS[i % 5],
                       edgecolor="white", linewidth=0.5, alpha=0.85,
                       label=f"{lab}: R² {res.get('r2', np.nan):.2f}, "
                             f"slope {res.get('slope', np.nan):.2f}, n {res['n']}")
            if res["n"] >= 3:
                xs = np.linspace(x.min(), x.max(), 2)
                ax.plot(xs, res["intercept"] + res["slope"] * xs, color=COLORS[i % 5], lw=2)
            lo, hi = min(lo, x.min(), y.min()), max(hi, x.max(), y.max())
            log.info("%s ~ %s: n %d, R2 %.3f, OLS slope %.3f, RMA slope %.3f, rho %.3f",
                     yr, xr, res["n"], res.get("r2", np.nan), res.get("slope", np.nan),
                     res.get("rma_slope", np.nan), res.get("spearman", np.nan))
        if many and pooled_x:
            x, y = np.concatenate(pooled_x), np.concatenate(pooled_y)
            res = fit(x, y)
            rows.append(dict(y=ykey, x=xkey, fit="pooled", **res))
            log.info("%s ~ %s pooled: n %d, R2 %.3f, slope %.3f", ykey, xkey, res["n"],
                     res.get("r2", np.nan), res.get("slope", np.nan))
        if np.isfinite(lo):
            pad = 0.02 * (hi - lo)
            ax.plot([lo - pad, hi + pad], [lo - pad, hi + pad], color="0.6", ls="--",
                    lw=1, label="1:1")
            ax.set_xlim(lo - pad, hi + pad)
            ax.set_ylim(lo - pad, hi + pad)
            ax.set_aspect("equal")
        yl, xl = names.get(ykey, ykey), names.get(xkey, xkey)
        ax.set_xlabel(f"{xl}: daily mean {args.band}")
        ax.set_ylabel("\n".join(textwrap.wrap(f"{yl}: daily mean {args.band}", 45)))
        ax.set_title(f"{yl}\nvs {xl}", fontsize=11)
        ax.grid(color="0.92")
        ax.legend(fontsize=8, loc="upper left", frameon=False)
    fig.suptitle(f"{args.site}: daily mean {args.band} ({args.series}) between stands, "
                 "OLS fit per pair; sky mask on, elevation ≥ 20°")
    fig.tight_layout(rect=(0, 0, 1, 0.96))

    out = args.out_dir.expanduser()
    out.mkdir(parents=True, exist_ok=True)
    stem = out / f"{args.site}_{args.band}_regression"
    fig.savefig(f"{stem}.png", dpi=args.dpi)
    pd.DataFrame(rows).round(5).to_csv(f"{stem}.csv", index=False)
    log.info("wrote %s.png and .csv", stem)
    return 0


if __name__ == "__main__":
    sys.exit(main())
