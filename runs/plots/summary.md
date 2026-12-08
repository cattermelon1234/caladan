| Backend | Batching | BE task | Overall p99.9 (µs) | Drops | Window p99.9 outside GC, median (µs) | Window p99.9 during GC, median / max (µs) | BE Mops/s | Collections | Mean GC (ms) | GC period (s) | Source |
|---|---|---|---|---|---|---|---|---|---|---|---|
| dpdk | n/a (polls) | gc | 240.0 | 0 | 78 | 75 / 355 | 0.50 | 35 | 200 | 4.1 | 20261205-193212-fig5-dpdkgc |
| dpdk | n/a (polls) | none | 215.0 | 0 | 87 | – / – | – | – | 198 | 4.0 | 20261205-142549-fig5 |
| afxdp-zc-bpf | default | gc | 310.0 | 0 | 127 | 124 / 434 | 0.49 | 35 | 199 | 4.2 | 20261205-142549-fig5 |
| afxdp-zc-bpf | default | none | 265.0 | 0 | 140 | – / – | – | – | 198 | 4.0 | 20261205-142549-fig5 |
| afxdp-zc | default | gc | 306.0 | 0 | 129 | 128 / 441 | 0.49 | 35 | 197 | 4.2 | 20261205-160315-fig5-redo |
| afxdp-zc | default | none | 265.0 | 0 | 142 | – / – | – | – | 199 | 4.2 | 20261205-142549-fig5 |
| afxdp-copy | default | gc | – | – | – | – / – | – | 0 | – | – | 20261205-142549-fig5 |
| afxdp-copy | default | none | inf | 20391277 | 3950268 | – / – | – | – | 199 | 4.2 | 20261205-142549-fig5 |
