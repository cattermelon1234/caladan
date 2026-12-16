# Notes for coding agents

This is a fork of [Caladan](https://github.com/shenango/caladan) that adds an
**AF_XDP packet I/O backend to the iokernel**, so Caladan runs on NICs and
kernels without DPDK or directpath support. The work happens on branch
`afxdp-tx-bpfhash`. The fork adds:
- AF_XDP RX and TX;
- optional flow hashing in eBPF (`bpfhash`);
- benchmarks that reproduce the OSDI '20 paper's Figures 4 and 5.

## Where to start

| Task | Read |
|---|---|
| Set up CloudLab nodes from scratch, run or plot benchmarks | `tools/bench/README.md` |
| The AF_XDP backend's design and history | `tools/af_xdp_probe/README.md`, `tools/af_xdp_probe/MIGRATION.md` |
| AF_XDP backend code | `iokernel/afxdp.c`, `iokernel/afxdp.h`, `iokernel/afxdp_hash.h` |
| XDP program, and its test against the C reference | `iokernel/bpf/afxdp_steer.bpf.c`, `iokernel/bpf/run_steer_test.sh` |
| iokernel command line (`afxdp IFACE QUEUE copy\|zc [bpfhash] [rings N] [txthread CPU]`) | `parse_afxdp_args()` in `iokernel/main.c` |

## Things that are easy to get wrong

- **Build flags.** AF_XDP builds only with `CONFIG_AF_XDP=y` in `build/config`, and `make` needs `PKG_CONFIG_PATH=/usr/local/lib/pkgconfig`, where `install_libxdp.sh` puts libxdp. On Ubuntu 22.04, also set `CONFIG_NO_UINTR=y`.
- **Zero-copy queues on mlx5 (Linux 5.15)** are numbered `20 + channel`, and RSS never feeds them. Steer to them with an ntuple MAC rule.
- **Copy mode** uses queue 0 with `ethtool -X IFACE equal 1`.
- **The XDP program prepends its metadata** with `bpf_xdp_adjust_head`, not `adjust_meta`, which mlx5 on 5.15 doesn't support. The iokernel strips the 12 bytes.
- **Hardware is hard-coded.** The benchmark harnesses assume xl170 nodes: interface `ens1f1np1`, PCI `0000:03:00.1`, NIC interrupt on CPU 9. These are constants at the top of `tools/bench/fig4/run.py`.
- **Secrets.** `tools/af_xdp_probe/cloudlab/hosts.env` holds per-user hostnames and is gitignored; never commit it.
- **Results.** `tools/bench/results/` is gitignored.
- **No GC runtime support.** Upstream removed it (`5c6ea08`), so the GC benchmark uses the synthetic `apps/netbench/stress_gc` instead of the paper's swaptions-GC.
