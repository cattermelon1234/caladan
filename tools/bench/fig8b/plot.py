#!/usr/bin/env python3
"""
Plots tools/bench/fig8b/run.py results as Caladan Figure 8b: aggregate
99.9th-percentile latency of the LC apps vs. total load (left) and core
reallocations per second (right). Colour = I/O backend, line style =
mechanism (solid ksched, dashed pinned).

  tools/bench/fig8b/plot.py RESULT_DIR [--out DIR]

Needs matplotlib.
"""

import argparse
import csv
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

# same categorical slots as tools/bench/fig4 and gc plots
BACKENDS = [("dpdk", "DPDK", "#257de0"),
            ("afxdp-zc-bpf", "AF_XDP zero-copy + bpfhash", "#f47230"),
            ("afxdp-zc", "AF_XDP zero-copy", "#00b894"),
            ("afxdp-copy", "AF_XDP copy", "#f2a600")]
MECH = {"ksched": ("KSCHED", "-", "o"), "pinned": ("pinned", "--", "s")}
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"
# font sizes (points); --paper swaps in larger ones for a smaller figure
FS = dict(tick=8, label=9, title=10, legend=8, end=7.5)
PAPER_FS = dict(tick=8, label=8.5, title=9, legend=7.5, end=7.5)


def load(d):
    rows = []
    with open(os.path.join(d, "results.csv")) as f:
        for r in csv.DictReader(f):
            try:
                r["mpps"] = float(r["mpps"])
                r["p999"] = float(r["p999"])
            except (KeyError, ValueError):
                continue
            try:
                r["realloc"] = float(r["core_run_med"]) / 1000
            except (KeyError, ValueError):
                r["realloc"] = None
            rows.append(r)
    return rows


def style(ax, ylabel):
    ax.set_facecolor("white")
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(TEXT2)
    ax.tick_params(colors=TEXT2, labelsize=FS["tick"])
    ax.grid(True, axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.set_xlabel("Total load (million requests/s)", color=TEXT, fontsize=FS["label"])
    ax.set_ylabel(ylabel, color=TEXT, fontsize=FS["label"])


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("--out", default=None)
    ap.add_argument("--paper", action="store_true",
                    help="no titles, larger text, 7 in wide; writes fig8b-paper.{pdf,png}")
    a = ap.parse_args()
    if a.paper:
        FS.update(PAPER_FS)
        plt.rcParams.update({"pdf.fonttype": 42, "ps.fonttype": 42})
    rows = load(a.dir)
    out = a.out or a.dir
    os.makedirs(out, exist_ok=True)

    fig, (ax_l, ax_r) = plt.subplots(1, 2, figsize=(7.0, 2.9) if a.paper else (11, 4.2),
                                     dpi=300 if a.paper else 200)
    style(ax_l, "99.9% latency (µs)")
    style(ax_r, "Core reallocations / s (thousands)")
    for key, label, color in BACKENDS:
        for mech, (mlabel, ls, mk) in MECH.items():
            pts = sorted((r for r in rows if r["backend"] == key and r["mechanism"] == mech),
                         key=lambda r: r["mpps"])
            if not pts:
                continue
            xs = [r["mpps"] for r in pts]
            name = f"{label}, {mlabel}"
            ax_l.plot(xs, [r["p999"] for r in pts], ls, color=color, linewidth=2,
                      marker=mk, markersize=4.5, markeredgecolor="white",
                      markeredgewidth=1, label=name)
            ax_l.annotate(f"{pts[-1]['p999']:.0f}", (xs[-1], pts[-1]["p999"]),
                          xytext=(5, 0), textcoords="offset points",
                          va="center", fontsize=FS["end"], color=TEXT2)
            if mech == "ksched":
                ys = [r["realloc"] for r in pts]
                ax_r.plot(xs, ys, ls, color=color, linewidth=2, marker=mk,
                          markersize=4.5, markeredgecolor="white",
                          markeredgewidth=1, label=label)
    ax_l.set_ylim(bottom=0)
    ax_r.set_ylim(bottom=0)
    ax_l.legend(frameon=False, fontsize=FS["legend"], labelcolor=TEXT, loc="lower right")
    ax_r.legend(frameon=False, fontsize=FS["legend"], labelcolor=TEXT, loc="lower left")
    if a.paper:  # titles go in the LaTeX caption
        fig.tight_layout(w_pad=1.5)
        for ext in ("pdf", "png"):
            path = os.path.join(out, f"fig8b-paper.{ext}")
            fig.savefig(path, facecolor="white")
            print(path)
        return
    ax_l.set_title("(a) Aggregate 99.9% latency of the LC apps", loc="left",
                   color=TEXT, fontsize=FS["title"])
    ax_r.set_title("(b) Core reallocations under KSCHED (pinned: 0)", loc="left",
                   color=TEXT, fontsize=FS["title"])
    fig.suptitle("Caladan Figure 8b on xl170: KSCHED vs. pinned cores, per I/O backend",
                 x=0.01, ha="left", color=TEXT, fontsize=12)
    fig.text(0.01, 0.905, "6 synthetic LC apps (exponential 5 µs service, 2 guaranteed "
             "cores each) beside 1 BE app; open-loop Poisson UDP load from 2 clients.",
             color=TEXT2, fontsize=8)
    fig.tight_layout(rect=(0, 0, 1, 0.9))
    path = os.path.join(out, "fig8b.png")
    fig.savefig(path, facecolor="white")
    print(path)


if __name__ == "__main__":
    sys.exit(main())
