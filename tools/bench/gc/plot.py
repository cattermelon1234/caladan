#!/usr/bin/env python3
"""
Plots tools/bench/gc/run.py results as Caladan Figure 5-style timeseries.

  tools/bench/gc/plot.py RESULT_DIR [RESULT_DIR ...] [--out DIR]
                         [--start S] [--span S]

For each interrupt-batching setting it writes gc-<setting>.png, one column
per backend:
  1. memcached 99.9th-percentile latency per window (log scale); the run with
     the GC task in the backend's colour, the run without it in gray
  2. best-effort throughput (stress_gc mutator ops/s, same windows)
  3. memory bandwidth (1 ms PCM samples, averaged per window)
Gray bars mark garbage collections. The x-axis is seconds from the start of
the measured load; by default the first 20 s are shown, as in the paper.

It also writes summary.md: per run, overall and per-window latency inside
and outside collections, BE throughput and the collections' length and
period.

Client windows and server events are lined up by wall-clock time, so the
alignment is only as good as the nodes' clock sync (meta.json records it).
Needs matplotlib.
"""

import argparse
import json
import os
import statistics
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FixedLocator, NullLocator, ScalarFormatter  # noqa: E402

# font sizes (points); --paper swaps in larger ones for a smaller figure
FS = dict(tick=8, label=9, col=10, legend=8.5)
PAPER_FS = dict(tick=8, label=8.5, col=8.5, legend=8.5)

# Same validated categorical slots as tools/bench/fig4/plot.py.
PLOTTED = [
    ("dpdk", "DPDK", "#257de0"),
    ("afxdp-zc-bpf", "AF_XDP zero-copy + bpfhash", "#f47230"),
    ("afxdp-zc", "AF_XDP zero-copy", "#00b894"),
    ("afxdp-copy", "AF_XDP copy", "#f2a600"),
]
OTHER_COLOR = "#7a5af8"  # any other variant (rings16k, copy-bpf)
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"
BASELINE, GC_BAR = "#a6a6a6", "#d9d9d9"

# --- parsing ---------------------------------------------------------------------


def parse_windows(path):
    """[(start_ns, sent, dropped, p50, p99, p999, max)]; inf -> None."""
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path) as f:
        for line in f:
            if not line.startswith("Window: "):
                continue
            p = line.split()[1:]
            if len(p) != 7:
                continue
            num = [None if x == "inf" else int(x) for x in p]
            rows.append(tuple(num))
    return rows


def parse_summary(path):
    """The loadgen summary line as a dict (fields as in fig4/run.py)."""
    fields = ["target", "actual", "dropped", "adherence", "min", "p50", "p90",
              "p99", "p999", "p9999", "max"]
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        for line in f:
            if line.startswith("zero, "):
                parts = [x.strip() for x in line.split(",")][1:]
                return dict(zip(fields, parts))
    return {}


def parse_gc(path):
    """[(start_ns, end_ns or None)] in collection order."""
    ev = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                p = line.split()
                if len(p) == 5 and p[0] == "gc":
                    ev.setdefault(int(p[1]), {})[p[2]] = int(p[3])
    return [(e["start"], e.get("end")) for _, e in sorted(ev.items())
            if "start" in e]


def parse_shmq(path):
    """([(ns, ops)], [(ns, MB/s)]) with TSC converted to wall-clock ns."""
    ops, bw, clock = [], [], None
    if not os.path.exists(path):
        return ops, bw
    with open(path) as f:
        for line in f:
            p = line.split()
            if len(p) == 4 and p[0] == "clock":
                clock = (int(p[1]), int(p[2]), int(p[3]))
                continue
            if len(p) != 3 or clock is None:
                continue
            unix, tsc0, cyc_us = clock
            try:
                ns = unix + (int(p[2]) - tsc0) * 1000 // cyc_us
            except ValueError:
                continue
            if p[0] == "mem":
                bw.append((ns, float(p[1])))
            else:
                ops.append((ns, int(p[1])))
    return ops, bw


def load_run(d):
    return dict(
        windows=parse_windows(os.path.join(d, "loadgen.out")),
        summary=parse_summary(os.path.join(d, "loadgen.out")),
        gc=parse_gc(os.path.join(d, "gc.log")),
        shmq=parse_shmq(os.path.join(d, "shmq.log")),
    )


def load(dirs):
    """{(variant, antagonist, coalesce): (dir, run)}, later dirs win when
    they have latency windows."""
    runs = {}
    for d in dirs:
        with open(os.path.join(d, "meta.json")) as f:
            meta = json.load(f)
        coalesce = meta["args"].get("coalesce", "default")
        for name in sorted(os.listdir(d)):
            rd = os.path.join(d, name)
            if not os.path.isdir(rd) or "-r" not in name:
                continue
            base = name.rsplit("-r", 1)[0]
            variant, _, antagonist = base.rpartition("-")
            run = load_run(rd)
            key = (variant, antagonist, coalesce)
            if key in runs and not run["windows"]:
                continue  # a failed re-run never replaces real data
            runs[key] = (rd, run, meta)
    return runs

# --- analysis --------------------------------------------------------------------


def window_ns(meta):
    return meta["args"].get("window_us", 20000) * 1000


def in_gc(t0, t1, gcs):
    return any(s < t1 and (e is None or e > t0) for s, e in gcs)


def binned(samples, t0_ns, win_ns, nwin, reduce):
    bins = [[] for _ in range(nwin)]
    for ns, v in samples:
        i = (ns - t0_ns) // win_ns
        if 0 <= i < nwin:
            bins[i].append(v)
    return [reduce(b) if b else None for b in bins]


def analyse(run, meta):
    w = run["windows"]
    if not w:
        return None
    win = window_ns(meta)
    t0 = w[0][0]
    nwin = (w[-1][0] - t0) // win + 1
    gcs = run["gc"]
    ops, bw = run["shmq"]
    # ops are per-thread deltas per sample; sum per window -> ops/s
    ops_w = binned(ops, t0, win, nwin, sum)
    bw_w = binned(bw, t0, win, nwin, statistics.mean)
    lat = {(r[0] - t0) // win: r for r in w}
    xs, p999, during = [], [], []
    for i in range(nwin):
        r = lat.get(i)
        xs.append(i * win / 1e9)
        p999.append(r[5] if r else None)
        during.append(in_gc(t0 + i * win, t0 + (i + 1) * win, gcs))
    bars = [((s - t0) / 1e9, ((e if e else w[-1][0]) - t0) / 1e9) for s, e in gcs]
    return dict(xs=xs, p999=p999, during=during, bars=bars,
                ops=[o * 1e9 / win / 1e6 if o is not None else None for o in ops_w],
                bw=[b / 1000 if b is not None else None for b in bw_w])

# --- plotting --------------------------------------------------------------------


def style(ax, ylabel, log=False, xlabel=True):
    ax.set_facecolor("white")
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(TEXT2)
    ax.tick_params(colors=TEXT2, labelsize=FS["tick"])
    ax.grid(True, axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    if log:
        ax.set_yscale("log")
        ax.yaxis.set_major_locator(FixedLocator([10, 30, 100, 300, 1000, 3000,
                                                 10000, 30000, 100000]))
        ax.yaxis.set_minor_locator(NullLocator())
        ax.yaxis.set_major_formatter(ScalarFormatter())
    if ylabel:
        ax.set_ylabel(ylabel, color=TEXT, fontsize=FS["label"])
    if xlabel:
        ax.set_xlabel("Time (s)", color=TEXT, fontsize=FS["label"])


def gaps(xs, ys):
    """Line data with None kept as breaks (matplotlib: NaN)."""
    return xs, [float("nan") if y is None else y for y in ys]


def plot(runs, coalesce, out, start, span, variants=None, linear=False, lat_ylim=None,
         paper=False):
    cols = [(v, lab, c) for v, lab, c in PLOTTED
            if (v, "gc", coalesce) in runs or (v, "none", coalesce) in runs]
    known = {v for v, _, _ in PLOTTED}
    cols += [(v, v, OTHER_COLOR) for v in sorted({k[0] for k in runs
                                                  if k[2] == coalesce} - known)]
    if variants:
        cols = [c for c in cols if c[0] in variants]
    if not cols:
        return None
    # paper: full text width of a two-column page, no title
    size = (7.0, 5.4) if paper else (3.6 * len(cols) + 0.8, 7.2)
    fig, axes = plt.subplots(3, len(cols), figsize=size,
                             dpi=300 if paper else 200, sharex=True, squeeze=False)
    lat_max = 10
    for j, (variant, label, color) in enumerate(cols):
        ax_lat, ax_ops, ax_bw = axes[0][j], axes[1][j], axes[2][j]
        style(ax_lat, ("p99.9 (µs)" if paper else "99.9% latency (µs)") if j == 0 else "",
              log=not linear, xlabel=False)
        style(ax_ops, ("BE (Mops/s)" if paper else "BE throughput (Mops/s)") if j == 0 else "",
              xlabel=False)
        style(ax_bw, ("Mem. BW (GB/s)" if paper else "Memory bandwidth (GB/s)") if j == 0 else "")
        ax_lat.set_title(label, color=TEXT, fontsize=FS["col"], loc="left")
        gc_run = runs.get((variant, "gc", coalesce))
        base = runs.get((variant, "none", coalesce))
        if base:
            a = analyse(base[1], base[2])
            if a:
                ax_lat.plot(*gaps(a["xs"], a["p999"]), color=BASELINE, linewidth=1,
                            label="without the GC task")
                lat_max = max([lat_max] + [y for y in a["p999"] if y])
        if gc_run:
            a = analyse(gc_run[1], gc_run[2])
            if a:
                for s, e in a["bars"]:
                    for ax in (ax_lat, ax_ops, ax_bw):
                        ax.axvspan(s, e, color=GC_BAR, linewidth=0, zorder=0)
                ax_lat.plot(*gaps(a["xs"], a["p999"]), color=color, linewidth=1.2,
                            label="with the GC task")
                ax_ops.plot(*gaps(a["xs"], a["ops"]), color=color, linewidth=1.2)
                ax_bw.plot(*gaps(a["xs"], a["bw"]), color=color, linewidth=1.2)
                lat_max = max([lat_max] + [y for y in a["p999"] if y])
            else:
                ax_lat.text(0.5, 0.5, "no latency windows", transform=ax_lat.transAxes,
                            ha="center", color=TEXT2, fontsize=FS["label"])
        ax_ops.set_ylim(bottom=0)
        ax_bw.set_ylim(bottom=0)
        ax_lat.set_xlim(start, start + span)
    for ax in axes[0]:
        if lat_ylim:
            ax.set_ylim(*lat_ylim)
        elif linear:
            ax.set_ylim(0, lat_max * 1.1)
        else:
            ax.set_ylim(5, lat_max * 1.5)
    # share the BE and bandwidth scales across columns so backends compare
    for row in (1, 2):
        top = max(ax.get_ylim()[1] for ax in axes[row])
        for ax in axes[row]:
            ax.set_ylim(0, top)
    handles, labels = axes[0][0].get_legend_handles_labels()
    handles.append(plt.Rectangle((0, 0), 1, 1, color=GC_BAR))
    labels.append("garbage collection")
    fig.legend(handles, labels, loc="lower center", ncol=3, frameon=False,
               fontsize=FS["legend"], labelcolor=TEXT, bbox_to_anchor=(0.5, -0.005))
    if paper:
        fig.tight_layout(rect=(0, 0.05, 1, 1), h_pad=0.6, w_pad=0.8)
        paths = []
        for ext in ("pdf", "png"):
            paths.append(os.path.join(out, f"gc-{coalesce}-paper.{ext}"))
            fig.savefig(paths[-1], facecolor="white")
        plt.close(fig)
        return paths[-1]
    setting = ("AF_XDP interrupt batching off" if coalesce == "off" else
               "AF_XDP with the driver's default interrupt batching")
    fig.suptitle(f"memcached beside a garbage-collected BE task ({setting})",
                 color=TEXT, fontsize=12, x=0.01, ha="left")
    fig.text(0.01, 0.935,
             "Gray bars: collections (stress_gc, a synthetic stand-in for the paper's "
             "swaptions-GC). Latency per window; the line in the backend's colour "
             "is with the GC task, gray without it.",
             color=TEXT2, fontsize=8)
    fig.tight_layout(rect=(0, 0.04, 1, 0.925))
    path = os.path.join(out, f"gc-{coalesce}.png")
    fig.savefig(path, facecolor="white")
    plt.close(fig)
    return path

# --- summary -----------------------------------------------------------------------


def fmt(v, nd=0):
    return "–" if v is None else f"{v:.{nd}f}"


def summary(runs, out):
    lines = ["| Backend | Batching | BE task | Overall p99.9 (µs) | Drops | "
             "Window p99.9 outside GC, median (µs) | Window p99.9 during GC, "
             "median / max (µs) | BE Mops/s | Collections | Mean GC (ms) | "
             "GC period (s) | Source |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    order = {v: i for i, (v, _, _) in enumerate(PLOTTED)}
    for key in sorted(runs, key=lambda k: (k[2], order.get(k[0], 99), k[1])):
        variant, antagonist, coalesce = key
        d, run, meta = runs[key]
        a = analyse(run, meta)
        s = run["summary"]
        out_gc = [p for p, g in zip(a["p999"], a["during"]) if p and not g] if a else []
        in_gc_ = [p for p, g in zip(a["p999"], a["during"]) if p and g] if a else []
        ops = [o for o in a["ops"] if o is not None] if a else []
        gcs = [(e - st) / 1e6 for st, e in run["gc"] if e]
        starts = [st for st, _ in run["gc"]]
        period = (statistics.mean(b - x for x, b in zip(starts, starts[1:])) / 1e9
                  if len(starts) > 1 else None)
        lines.append(
            f"| {variant} | {'n/a (polls)' if variant == 'dpdk' else coalesce} | "
            f"{antagonist} | {s.get('p999', '–')} | {s.get('dropped', '–')} | "
            f"{fmt(statistics.median(out_gc) if out_gc else None)} | "
            f"{fmt(statistics.median(in_gc_) if in_gc_ else None)} / "
            f"{fmt(max(in_gc_) if in_gc_ else None)} | "
            f"{fmt(statistics.mean(ops) if ops else None, 2)} | "
            f"{len(run['gc']) if antagonist == 'gc' else '–'} | "
            f"{fmt(statistics.mean(gcs) if gcs else None)} | {fmt(period, 1)} | "
            f"{os.path.basename(os.path.dirname(d.rstrip('/')))} |")
    path = os.path.join(out, "summary.md")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", default=None)
    ap.add_argument("--start", type=float, default=0, help="first second shown")
    ap.add_argument("--span", type=float, default=20, help="seconds shown (paper: 20)")
    ap.add_argument("--variants", default=None,
                    help="comma-separated backends to plot (default: all)")
    ap.add_argument("--linear", action="store_true", help="linear latency axis")
    ap.add_argument("--lat_ylim", type=float, nargs=2, metavar=("LO", "HI"),
                    help="latency axis range in µs")
    ap.add_argument("--paper", action="store_true",
                    help="no title, larger text, 7 in wide; writes gc-<batching>-paper.{pdf,png}")
    a = ap.parse_args()
    if a.paper:
        FS.update(PAPER_FS)
        plt.rcParams.update({"pdf.fonttype": 42, "ps.fonttype": 42})
    out = a.out or a.dirs[-1]
    os.makedirs(out, exist_ok=True)
    runs = load(a.dirs)
    for c in sorted({k[2] for k in runs}):
        p = plot(runs, c, out, a.start, a.span,
                 a.variants.split(",") if a.variants else None, a.linear, a.lat_ylim,
                 a.paper)
        if p:
            print(p)
    print(summary(runs, out))


if __name__ == "__main__":
    sys.exit(main())
