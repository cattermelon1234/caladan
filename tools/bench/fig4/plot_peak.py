#!/usr/bin/env python3
"""Peak clean load per I/O backend, alone and with stream-DRAM.

The companion to plot.py's latency curves: one bar per (backend, antagonist),
the highest offered load with no drops and >= 99% client adherence.

    plot_peak.py RESULT_DIR [RESULT_DIR ...] --out DIR [--max_mpps 3.2]

Later result directories replace sweeps in earlier ones, as in plot.py.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from plot import load, clean, TEXT, TEXT2, GRID, plt  # noqa: E402

# grouped so each comparison sits together: bypass ceiling, zero-copy, copy,
# then the pre-AF_XDP floor
ORDER = [
    ("dpdk", "DPDK + mlx5"),
    ("afxdp-zc-bpf", "Native AF_XDP zero-copy + bpfhash"),
    ("afxdp-zc", "Native AF_XDP zero-copy"),
    ("dpdk-afxdp-pmd-zc", "DPDK AF_XDP PMD zero-copy"),
    ("afxdp-copy", "Native AF_XDP copy"),
    ("dpdk-afxdp-pmd-copy", "DPDK AF_XDP PMD copy"),
    ("dpdk-afpacket", "DPDK AF_PACKET PMD"),
]
# validated pair (validate_palette.js, light): categorical slots 1 and 2
SERIES = [("none", "Alone", "#257de0"),
          ("streamdram", "With stream-DRAM", "#f47230")]


def peaks(sweeps, coalesce):
    out = {}
    for (variant, antagonist, co), (_, rows) in sweeps.items():
        if co != coalesce and variant != "dpdk":
            continue
        good = [float(r["offered_mpps"]) for r in rows if clean(r)]
        out[(variant, antagonist)] = max(good) if good else 0.0
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--coalesce", default="default")
    ap.add_argument("--max_mpps", type=float, default=3.2,
                    help="the sweep's top load: bars reaching it did not saturate")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    pk = peaks(load(args.dirs), args.coalesce)
    order = [(v, l) for v, l in ORDER if any((v, a) in pk for a, _, _ in SERIES)]

    bar_h, gap = 0.36, 0.04  # 2px-ish surface gap between the pair
    fig, ax = plt.subplots(figsize=(10, 0.62 * len(order) + 1.6), dpi=200)
    for si, (ant, label, color) in enumerate(SERIES):
        ys, xs = [], []
        for i, (v, _) in enumerate(order):
            if (v, ant) in pk:
                ys.append(i + (si - 0.5) * (bar_h + gap))
                xs.append(pk[(v, ant)])
        ax.barh(ys, xs, height=bar_h, color=color, label=label, zorder=2)
        for y, x in zip(ys, xs):
            txt = f"≥ {x:.1f}" if x >= args.max_mpps - 1e-9 else f"{x:.1f}"
            ax.text(x + 0.04, y, txt, va="center", ha="left", fontsize=8.5,
                    color=TEXT)
    ax.set_yticks(range(len(order)))
    ax.set_yticklabels([l for _, l in order], fontsize=9.5, color=TEXT)
    ax.invert_yaxis()
    ax.set_xlim(0, args.max_mpps + 0.45)
    ax.axvline(args.max_mpps, color=TEXT2, lw=1, ls=":", zorder=1)
    ax.text(args.max_mpps, -0.75, "sweep max", ha="center", va="bottom",
            fontsize=8, color=TEXT2)
    ax.set_xlabel("Highest clean load (million requests/s)", color=TEXT)
    ax.grid(axis="x", color=GRID, lw=0.8, zorder=0)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(TEXT2)
    ax.tick_params(colors=TEXT2, length=0)
    ax.legend(loc="lower right", frameon=False, fontsize=9, labelcolor=TEXT)
    fig.suptitle("Peak memcached load per I/O backend", color=TEXT,
                 fontsize=12, x=0.01, ha="left")
    fig.text(0.01, 1 - 0.5 / fig.get_figheight(),
             "Highest offered load with no drops and ≥ 99% client adherence, "
             "in 0.2 Mpps steps. 1 repetition per sweep. "
             "\"≥\": reached the sweep max without saturating.",
             color=TEXT2, fontsize=8.5)
    fig.tight_layout(rect=(0, 0, 1, 1 - 0.65 / fig.get_figheight()))
    path = os.path.join(args.out, f"fig4-peak-{args.coalesce}.png")
    fig.savefig(path, facecolor="white")
    print(path)


if __name__ == "__main__":
    main()
