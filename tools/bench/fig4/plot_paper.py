#!/usr/bin/env python3
"""
Paper versions of Figure 4: one figure per antagonist (alone, with
stream-DRAM), each with median latency on the left and 99.9th-percentile
latency on the right, one line per I/O backend.

  tools/bench/fig4/plot_paper.py RESULT_DIR [RESULT_DIR ...] --out DIR

Reads the same result directories as plot.py (later directories replace
earlier sweeps). Writes fig4-paper-alone.{pdf,png} and
fig4-paper-streamdram.{pdf,png},
sized for a full-width figure* in the USENIX template. No titles: the
caption goes in LaTeX. AF_PACKET is left out.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from plot import load, series, TEXT, TEXT2, GRID, plt  # noqa: E402
from matplotlib.ticker import MultipleLocator  # noqa: E402

# (variant, label, color, linestyle, marker): the same validated colors as
# plot.py; DPDK's own AF_XDP PMD is dashed so it reads as "same mode, via
# DPDK" next to the native backend.
BACKENDS = [
    ("dpdk", "DPDK (mlx5)", "#257de0", "-", "o"),
    ("afxdp-zc-bpf", "AF_XDP zero-copy + bpfhash", "#f47230", "-", "D"),
    ("afxdp-zc", "AF_XDP zero-copy", "#00b894", "-", "^"),
    ("afxdp-copy", "AF_XDP copy", "#f2a600", "-", "s"),
    ("dpdk-afxdp-pmd-zc", "DPDK AF_XDP PMD zero-copy", "#8e5cd9", "--", "^"),
    ("dpdk-afxdp-pmd-copy", "DPDK AF_XDP PMD copy", "#d6457a", "--", "s"),
]
ANTAGONISTS = [("none", "alone"), ("streamdram", "streamdram")]
# (column, panel title, y label, y range, tick step): linear, evenly spaced,
# with room for every point of every line
PANELS = [
    (1, "Median", "Median latency (µs)", (0, 225), 25),
    (2, "99.9th percentile", "99.9th-pct. latency (µs)", (100, 600), 50),
]

plt.rcParams.update({
    "font.size": 8, "axes.labelsize": 8, "xtick.labelsize": 7.5,
    "ytick.labelsize": 7.5, "legend.fontsize": 7.5,
    "pdf.fonttype": 42, "ps.fonttype": 42,  # embed TrueType, not Type 3
})


def lookup(sweeps, variant, antagonist, coalesce):
    if variant == "dpdk":  # polls the NIC: interrupt batching doesn't apply
        return next((v for k, v in sweeps.items()
                     if k[0] == "dpdk" and k[1] == antagonist), None)
    return sweeps.get((variant, antagonist, coalesce))


def style(ax, ylim, step):
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(TEXT2)
        ax.spines[s].set_linewidth(0.8)
    ax.tick_params(colors=TEXT2, length=2.5, width=0.8)
    ax.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.set_xlim(0, 3.3)
    ax.set_xticks([0, 0.5, 1, 1.5, 2, 2.5, 3])
    ax.yaxis.set_major_locator(MultipleLocator(step))
    ax.set_ylim(*ylim)


def plot(sweeps, antagonist, name, coalesce, out):
    fig, axes = plt.subplots(1, 2, figsize=(7.0, 3.0))
    for ax, (col, title, ylabel, ylim, step) in zip(axes, PANELS):
        for variant, label, color, ls, marker in BACKENDS:
            s = lookup(sweeps, variant, antagonist, coalesce)
            if not s:
                continue
            xs, *ys = series(s[1])
            if not xs:
                continue
            ax.plot(xs, ys[col - 1], ls, color=color, linewidth=1.4,
                    marker=marker, markersize=3.2, markeredgecolor="white",
                    markeredgewidth=0.5, label=label, clip_on=False)
        ax.set_title(title, fontsize=8.5, color=TEXT, loc="left", pad=3)
        ax.set_xlabel("Load (million requests/s)", color=TEXT)
        ax.set_ylabel(ylabel, color=TEXT)
        style(ax, ylim, step)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=3, frameon=False,
               bbox_to_anchor=(0.5, 1.0), handlelength=2.4, columnspacing=1.4,
               labelcolor=TEXT)
    fig.tight_layout(rect=(0, 0, 1, 0.86), w_pad=1.2)
    paths = []
    for ext in ("pdf", "png"):
        p = os.path.join(out, f"fig4-paper-{name}.{ext}")
        fig.savefig(p, dpi=300, facecolor="white")
        paths.append(p)
    plt.close(fig)
    return paths


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--coalesce", default="default")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    sweeps = load(a.dirs)
    for antagonist, name in ANTAGONISTS:
        for p in plot(sweeps, antagonist, name, a.coalesce, a.out):
            print(p)


if __name__ == "__main__":
    sys.exit(main())
