#!/usr/bin/env python3
"""
Plots tools/bench/fig4/run.py results as Caladan Figure 4-style charts.

  tools/bench/fig4/plot.py RESULT_DIR [RESULT_DIR ...] [--out DIR]

Merges the given result directories (later directories replace earlier
sweeps of the same backend/antagonist/batching when they have at least one
clean point, so re-runs supersede failed sweeps). For each interrupt
batching setting it writes fig4-<setting>.png: median and 99.9th-percentile
latency against achieved load, one line per backend, solid = alone,
dashed = with stream-DRAM. It also writes summary.md (every variant: last
clean point, latency at fixed loads, how many points were excluded).

A point is "clean" when loadgen reported results, nothing was dropped and
schedule adherence was >= 99% (lower adherence means the client stalled).
Needs matplotlib.
"""

import argparse
import csv
import json
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FixedLocator, NullLocator, ScalarFormatter  # noqa: E402

# Validated categorical slots 1-4 (light mode), fixed order, never cycled.
PLOTTED = [
    ("dpdk", "DPDK", "#257de0"),
    ("afxdp-zc-bpf", "AF_XDP zero-copy + bpfhash", "#f47230"),
    ("afxdp-zc", "AF_XDP zero-copy", "#00b894"),
    ("afxdp-copy", "AF_XDP copy", "#f2a600"),
    ("dpdk-afxdp-pmd-zc", "DPDK AF_XDP PMD zero-copy", "#8e5cd9"),
    ("dpdk-afxdp-pmd-copy", "DPDK AF_XDP PMD copy", "#d6457a"),
    ("dpdk-afpacket", "DPDK AF_PACKET PMD", "#7a7a7a"),
]
ALL_VARIANTS = ["dpdk", "afxdp-zc-bpf", "afxdp-zc", "afxdp-zc-rings16k",
                "afxdp-copy", "afxdp-copy-bpf", "afxdp-copy-rings16k",
                "dpdk-afxdp-pmd-zc", "dpdk-afxdp-pmd-copy", "dpdk-afpacket"]
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"


def load(dirs):
    """{(variant, antagonist, coalesce): (dir, [rows])}, later dirs win."""
    sweeps = {}
    for d in dirs:
        with open(os.path.join(d, "meta.json")) as f:
            coalesce = json.load(f)["args"].get("coalesce", "default")
        per = {}
        with open(os.path.join(d, "results.csv")) as f:
            for r in csv.DictReader(f):
                if r["point"] == "":
                    continue
                per.setdefault((r["variant"], r["antagonist"], coalesce), []).append(r)
        for key, rows in per.items():
            if key in sweeps and not any(clean(r) for r in rows):
                continue  # a failed re-run never replaces real data
            sweeps[key] = (d, rows)
    return sweeps


def clean(r):
    try:
        return (float(r["actual"]) > 0 and int(r["dropped"]) == 0 and
                float(r["adherence"]) >= 99.0)
    except (ValueError, KeyError):
        return False


def series(rows):
    pts = sorted((float(r["actual"]) / 1e6, float(r["p50"]), float(r["p999"]))
                 for r in rows if clean(r))
    return [p[0] for p in pts], [p[1] for p in pts], [p[2] for p in pts]


def style_axes(ax, ylabel, log):
    ax.set_facecolor("white")
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(TEXT2)
    ax.tick_params(colors=TEXT2, labelsize=9)
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    if log:
        ax.set_yscale("log")
        ax.yaxis.set_major_locator(FixedLocator([100, 150, 200, 300, 400, 500, 700]))
        ax.yaxis.set_minor_locator(NullLocator())
        ax.yaxis.set_major_formatter(ScalarFormatter())
    ax.set_xlabel("Achieved load (million requests/s)", color=TEXT, fontsize=10)
    ax.set_ylabel(ylabel, color=TEXT, fontsize=10)


def place_labels(fig, ax, ends):
    """Direct labels at line ends. Tries right of, above and below each end
    point and keeps the first spot that covers no plotted line segment and
    no label already placed."""
    fig.canvas.draw()
    rend = fig.canvas.get_renderer()
    to_px = ax.transData.transform
    segs = []  # every plotted segment, in pixels
    for line in ax.get_lines():
        pts = to_px(list(zip(*line.get_data())))
        segs += list(zip(pts[:-1], pts[1:]))
    taken = []

    def hits(bb):
        if any(bb.overlaps(t) for t in taken):
            return True
        for (x0, y0), (x1, y1) in segs:
            for f in (i / 8 for i in range(9)):
                if bb.contains(x0 + (x1 - x0) * f, y0 + (y1 - y0) * f):
                    return True
        return False

    for x, y, text in sorted(ends, key=lambda e: -e[1]):
        for dx, dy, ha, va in ((7, 0, "left", "center"), (0, 9, "center", "bottom"),
                               (0, -9, "center", "top"), (7, 11, "left", "bottom"),
                               (7, -11, "left", "top")):
            t = ax.annotate(text, (x, y), xytext=(dx, dy), textcoords="offset points",
                            ha=ha, va=va, fontsize=8, color=TEXT,
                            annotation_clip=False)
            bb = t.get_window_extent(rend).expanded(1.05, 1.15)
            if not hits(bb):
                break
            t.remove()
        else:  # nothing free: keep the default spot
            t = ax.annotate(text, (x, y), xytext=(7, 0), textcoords="offset points",
                            ha="left", va="center", fontsize=8, color=TEXT)
            bb = t.get_window_extent(rend)
        taken.append(bb)


def plot(sweeps, coalesce, out):
    ends = []
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.8), dpi=200)
    panels = [(axes[0], 1, "Median latency (µs)", False),
              (axes[1], 2, "99.9th-percentile latency (µs, log)", True)]
    for ax, col, ylabel, log in panels:
        style_axes(ax, ylabel, log)
        for variant, label, color in PLOTTED:
            # DPDK polls the NIC; batching does not apply, so it is shown in both
            for antagonist, ls in (("none", "-"), ("streamdram", "--")):
                key = (variant, antagonist, coalesce)
                if variant == "dpdk":
                    key = next((k for k in sweeps if k[0] == "dpdk" and
                                k[1] == antagonist), key)
                if key not in sweeps:
                    continue
                xs, *ys = series(sweeps[key][1])
                if not xs:
                    continue
                y = ys[col - 1]
                ax.plot(xs, y, ls, color=color, linewidth=2,
                        marker="o" if antagonist == "none" else "s",
                        markersize=4.5, markeredgecolor="white",
                        markeredgewidth=0.8,
                        label=f"{label}" + ("" if antagonist == "none"
                                            else " + stream-DRAM"))
                if antagonist == "none" and not log:  # direct label at line end
                    ends.append((xs[-1], y[-1], label.replace("AF_XDP ", "")))
        ax.set_xlim(0, 3.35)
    axes[0].set_ylim(bottom=0)
    place_labels(fig, axes[0], ends)
    handles, labels = axes[1].get_legend_handles_labels()
    # grow the figure by one strip per legend row so the legend never
    # overlaps the axis labels
    rows = -(-len(labels) // 4)
    legend_in = 0.22 * rows + 0.15
    height = 4.8 + legend_in
    fig.set_size_inches(12, height)
    fig.legend(handles, labels, loc="lower center", ncol=4, frameon=False,
               fontsize=8, labelcolor=TEXT, bbox_to_anchor=(0.5, 0.005),
               columnspacing=1.2, handlelength=2.2)
    setting = ("AF_XDP interrupt batching off" if coalesce == "off" else
               "AF_XDP with the driver's default interrupt batching")
    fig.suptitle(f"memcached latency vs. load per I/O backend ({setting})",
                 color=TEXT, fontsize=12, x=0.01, ha="left")
    fig.text(0.01, 1 - 0.46 / height,
             "Solid: alone. Dashed: with stream-DRAM. Clean points only "
             "(no drops, client adherence ≥ 99%). 1 repetition per sweep; "
             "the sweep stops at 3.2 Mpps, so lines ending there did not saturate.",
             color=TEXT2, fontsize=8.5)
    fig.tight_layout(rect=(0, (legend_in + 0.1) / height, 1, 1 - 0.5 / height))
    path = os.path.join(out, f"fig4-{coalesce}.png")
    fig.savefig(path, facecolor="white")
    plt.close(fig)
    return path


def at(rows, mpps, field):
    for r in rows:
        if clean(r) and abs(float(r["offered_mpps"]) - mpps) < 1e-6:
            return r[field].split(".")[0]
    return "–"


def summary(sweeps, out):
    lines = ["| Backend | Batching | Antagonist | Last clean point (Mpps) | "
             "Median @0.2 / 1.0 / 2.0 Mpps (µs) | p99.9 @0.2 / 1.0 / 2.0 Mpps (µs) "
             "| Excluded points | Source |",
             "|---|---|---|---|---|---|---|---|"]
    order = {v: i for i, v in enumerate(ALL_VARIANTS)}
    for key in sorted(sweeps, key=lambda k: (k[2], order.get(k[0], 99), k[1])):
        variant, antagonist, coalesce = key
        d, rows = sweeps[key]
        good = [float(r["offered_mpps"]) for r in rows if clean(r)]
        excluded = sum(1 for r in rows if r.get("target") and not clean(r))
        lines.append(
            f"| {variant} | {'n/a (polls)' if variant == 'dpdk' else coalesce} | "
            f"{antagonist} | {max(good) if good else 'none'} | "
            f"{' / '.join(at(rows, m, 'p50') for m in (0.2, 1.0, 2.0))} | "
            f"{' / '.join(at(rows, m, 'p999') for m in (0.2, 1.0, 2.0))} | "
            f"{excluded} | {os.path.basename(d.rstrip('/'))} |")
    path = os.path.join(out, "summary.md")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    out = a.out or a.dirs[-1]
    os.makedirs(out, exist_ok=True)
    sweeps = load(a.dirs)
    for c in sorted({k[2] for k in sweeps}):
        print(plot(sweeps, c, out))
    print(summary(sweeps, out))


if __name__ == "__main__":
    sys.exit(main())
