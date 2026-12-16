# Benchmark results

Each directory holds one benchmark run's `meta.json` (arguments, git commit,
tuning state) and the files the plot scripts read. Other raw logs (server,
iokernel and per-point output) are not committed.

All plot scripts need matplotlib (`pip install matplotlib`). Run them from the
repository root.

## Figure 4: memcached latency vs. load per I/O backend

```sh
D=runs/20261212-fig4-pmd
python3 tools/bench/fig4/plot.py $D/20261211-205408-fig4-pmd $D/20261211-232345-fig4-redo-a \
    $D/20261211-235746-fig4-redo-b $D/20261212-002102-fig4-redo-c --out $D/fig4-pmd-final
python3 tools/bench/fig4/plot_peak.py $D/20261211-205408-fig4-pmd $D/20261211-232345-fig4-redo-a \
    $D/20261211-235746-fig4-redo-b $D/20261212-002102-fig4-redo-c --out $D/fig4-pmd-final
```

For the paper versions (one figure per antagonist, median and p99.9 side by
side, no AF_PACKET), run `tools/bench/fig4/plot_paper.py` with the same
directories and `--out`; it writes `fig4-paper-alone.{pdf,png}` and
`fig4-paper-streamdram.{pdf,png}`.

Writes `fig4-default.png` (latency curves), `fig4-peak-default.png` (peak clean
load per backend) and `summary.md`. Later directories replace earlier sweeps of
the same backend, so the order matters.

`20261213-afpacket-diag/` holds the AF_PACKET diagnosis sweeps (ring size and
TX queue); its numbers are in `results.csv`.

## Figure 5: garbage-collection interference

```sh
python3 tools/bench/gc/plot.py runs/20261205-142549-fig5 runs/20261205-160315-fig5-redo \
    runs/20261205-193212-fig5-dpdkgc --out runs/plots
```

Writes `runs/plots/gc-default.png` and `summary.md`. The zoomed versions in
`runs/plots/zoomed*/` use the same inputs with `--start S --span S` (seconds
from the start of the measured load) and, for `zoomed-1gc`, a shorter span
around one collection. The exact commands:

```sh
G="runs/20261205-142549-fig5 runs/20261205-160315-fig5-redo runs/20261205-193212-fig5-dpdkgc"
python3 tools/bench/gc/plot.py $G --out runs/plots/zoomed \
    --variants dpdk,afxdp-zc-bpf,afxdp-zc --linear --lat_ylim 0 500
python3 tools/bench/gc/plot.py $G --out runs/plots/zoomed-1gc \
    --variants dpdk,afxdp-zc-bpf,afxdp-zc --linear --lat_ylim 0 500 --start 1.5 --span 3
```

Add `--paper` to either command (in bash; in zsh, list the directories
instead of `$G`) for the paper version: no title, larger text, 7 in wide,
written as `gc-default-paper.{pdf,png}`.

## Figure 8b

```sh
python3 tools/bench/fig8b/plot.py runs/20261207-230956-fig8b --out runs/20261207-230956-fig8b
```

With `--paper`, it writes `fig8b-paper.{pdf,png}` instead: no titles, larger
text, 7 in wide.
