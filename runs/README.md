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
around one collection.

## Figure 8b

```sh
python3 tools/bench/fig8b/plot.py runs/20261207-230956-fig8b --out runs/20261207-230956-fig8b
```
