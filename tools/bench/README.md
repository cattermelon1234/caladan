# Benchmarks: Caladan with DPDK vs. AF_XDP on CloudLab

This directory reproduces two experiments from the Caladan paper (Fried et
al., OSDI '20) for each I/O backend of this fork's iokernel:

| Experiment | Paper | Harness | What it measures |
|---|---|---|---|
| Figure 4 | memcached latency vs. load, alone and beside stream-DRAM | `fig4/run.py`, `fig4/plot.py` | capacity and tail latency per backend under constant memory-bandwidth interference |
| Figure 5 | memcached at a fixed load beside a garbage-collected BE task | `gc/run.py`, `gc/plot.py` | how fast each backend's Caladan reacts to bursts of interference |

Backends (`VARIANTS` in `fig4/run.py`):

| Name | iokerneld arguments | Notes |
|---|---|---|
| `dpdk` | `nicpci PCI` | upstream Caladan path; the NIC is polled |
| `afxdp-copy` | `afxdp IFACE 0 copy` | AF_XDP, kernel copies packets |
| `afxdp-copy-bpf` | `afxdp IFACE 0 copy bpfhash` | plus parse + flow hash in the XDP program |
| `afxdp-zc` | `afxdp IFACE 20 zc` | AF_XDP zero-copy (mlx5 exposes zero-copy queues at `20 + channel`) |
| `afxdp-zc-bpf` | `afxdp IFACE 20 zc bpfhash` | zero-copy plus XDP parse + hash |
| `afxdp-*-rings16k` | `... rings 16384` | larger Fill/RX rings |
| `afxdp-copy-txthread` | `afxdp IFACE 0 copy txthread 19` | copy mode with the TX kicks (and the kernel's send work) on CPU 19 instead of the dataplane core |

The whole flow runs from one controller machine (a laptop is fine) that
reaches the nodes over SSH on their management network. Nothing needs to be
cloned on the nodes: `cl.sh sync` builds their checkout.

---

## 1. Testbed

Tested on CloudLab Utah, **xl170** nodes:
- Intel E5-2640 v4: 10 cores, 20 hyperthreads (siblings `i` and `i+10`), one socket, 25 MB L3
- Mellanox ConnectX-4 Lx 25G, `mlx5_core`, firmware 14.18 (no DevX, so Caladan's directpath doesn't work)
- Ubuntu 22.04, Linux 5.15
- an experiment LAN on `192.168.1.0/24`

You need at least 2 nodes:
- **node0** is the server: memcached, the BE task, and the iokernel under test.
- **node1** is the client: loadgen behind a DPDK iokernel.

A third node (**node2**) adds client capacity. One client tops out around 3 Mpps, which is also where DPDK and zero-copy + bpfhash peak in Figure 4.

The harness hard-codes this hardware in `fig4/run.py`:

| Constant | Value | Check on your node |
|---|---|---|
| `IFACE` | `ens1f1np1` | `cl.sh iface node0` |
| `PCI` | `0000:03:00.1` | `sudo ethtool -i IFACE \| grep bus-info` |
| `SERVER_CORES` | `0-8,10-18` | iokernel and application cores; CPUs 9 and 19 stay free for the NIC interrupt and samplers |
| `IRQ_CPU` | `9` | |
| `L3_BYTES` | 25 MiB | sizes stream-DRAM |

**Edit these constants if your hardware differs.** All nodes must use the same interface name and PCI address, because the client uses the same constants.

## 2. Controller machine

Needs:
- `ssh`, `git`, `python3`
- `matplotlib`, for plotting only:
  `python3 -m venv ~/benchvenv && ~/benchvenv/bin/pip install matplotlib`

```sh
git clone https://github.com/cattermelon1234/caladan.git
cd caladan
git checkout afxdp-tx-bpfhash
cp tools/af_xdp_probe/cloudlab/hosts.env.example tools/af_xdp_probe/cloudlab/hosts.env
```

Then fill in `hosts.env`, which is gitignored and never committed:

```sh
SSH_USER=your_cloudlab_username
SSH_KEY=~/.ssh/id_ed25519          # the key registered with CloudLab
NODE0=hpXXX.utah.cloudlab.us       # "List View" of the experiment
NODE1=hpYYY.utah.cloudlab.us
NODE0_IP=192.168.1.1               # experiment-LAN addresses of the nodes
NODE1_IP=192.168.1.2
EXP_IFACE=                         # blank: discovered from NODEn_IP
REMOTE_DIR=/users/$SSH_USER/caladan-current
```

Check access, the kernel and the NIC:

```sh
C=tools/af_xdp_probe/cloudlab/cl.sh
$C info node0
$C info node1
$C iface node0        # must print the IFACE above
```

## 3. Set up node0 (server), once per experiment

All commands run from the repo root on the controller unless marked
"on node0". Expect about 40 minutes, most of it `make submodules`.

```sh
C=tools/af_xdp_probe/cloudlab/cl.sh
$C sync node0     # starts ~/caladan-current from upstream Caladan, then copies this tree over it
$C deps node0     # compiler, clang/llvm, libelf, ethtool, ...
$C ssh node0
```

On node0:

```sh
cd ~/caladan-current
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y build-essential git cmake meson ninja-build pkg-config \
  libnl-3-dev libnl-route-3-dev libnuma-dev uuid-dev libssl-dev libaio-dev \
  libcunit1-dev libclang-dev libncurses-dev python3-pyelftools libarchive-dev \
  nettle-dev libacl1-dev liblzma-dev libzstd-dev liblz4-dev libbz2-dev \
  zlib1g-dev libxml2-dev clang llvm libelf-dev libpcap-dev m4 ethtool curl \
  autoconf automake libtool libevent-dev linux-headers-$(uname -r)

# build/config is per node and never overwritten by sync
sed -i 's/^CONFIG_NO_UINTR=n$/CONFIG_NO_UINTR=y/' build/config     # GCC 11 has no -muintr
grep -q '^CONFIG_AF_XDP=' build/config && sed -i 's/^CONFIG_AF_XDP=n$/CONFIG_AF_XDP=y/' build/config \
  || echo 'CONFIG_AF_XDP=y' >> build/config
grep '^CONFIG_' build/config

./tools/af_xdp_probe/cloudlab/install_libxdp.sh     # libxdp 1.4.2 + libbpf into /usr/local
make submodules                                     # DPDK (incl. its net_af_xdp PMD), rdma-core, SPDK, PCM (long)
export PKG_CONFIG_PATH=/usr/local/lib/pkgconfig     # every make below needs it (libxdp)
make -j"$(nproc)"                                   # iokerneld + libbase/libnet/libruntime
(cd ksched && make -j"$(nproc)")
make -C shim -j"$(nproc)"
make -C bindings/cc -j"$(nproc)"
make -C apps/netbench -j"$(nproc)"                  # stress_shm, stress_gc, stress_shm_query
sh tools/bench/memcached/build.sh                   # the paper's memcached -> ~/apps/memcached
sudo sh iokernel/bpf/run_steer_test.sh              # XDP program vs. the C reference
```

The last command must print `verifier accepted the program` and `0 failures`.

## 4. Set up node1 (and any other client), once per experiment

Clients use the DPDK iokernel only, so AF_XDP and libxdp aren't needed.

```sh
$C sync node1
$C ssh node1
```

On node1:

```sh
cd ~/caladan-current
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y build-essential git cmake meson ninja-build pkg-config \
  libnl-3-dev libnl-route-3-dev libnuma-dev uuid-dev libssl-dev libaio-dev \
  libcunit1-dev libclang-dev libncurses-dev python3-pyelftools libarchive-dev \
  nettle-dev libacl1-dev liblzma-dev libzstd-dev liblz4-dev libbz2-dev \
  zlib1g-dev libxml2-dev clang llvm libelf-dev libpcap-dev m4 ethtool curl \
  linux-headers-$(uname -r)
sed -i 's/^CONFIG_NO_UINTR=n$/CONFIG_NO_UINTR=y/' build/config
make submodules
make -j"$(nproc)"
(cd ksched && make -j"$(nproc)")
curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain nightly
. ~/.cargo/env
(cd apps/loadgen && cargo build --release)
```

## 5. After every boot, on every node

```sh
cd ~/caladan-current
sudo ./scripts/setup_machine.sh nouintr   # hugepages, ksched module, msr
sudo sh tools/bench/tune.sh               # turbo off, performance governor, C-states held, THP off, irqbalance off
```

`tools/bench/tune.sh show` prints the current state; the harnesses record it in `meta.json`.

**If the iokernel says "Could not initialize memory"**, `setup_machine.sh` hasn't run since the last boot.

## 6. After changing code

```sh
$C sync node0
$C sync node1
```

Then rebuild what changed: `PKG_CONFIG_PATH=/usr/local/lib/pkgconfig make -j` at the root on node0, `make -C apps/netbench` for the BE apps, `cargo build --release` in `apps/loadgen` on clients.

The harnesses record the controller's git commit, plus whether the tree was dirty, in `meta.json`. Commit before measuring.

## 7. Run Figure 4 (latency vs. load)

From the controller. Each (backend, antagonist) pair is one run:
1. node0 is reset and started.
2. Keys are preloaded.
3. stream-DRAM starts, if selected.
4. Load points run 0.2 Mpps apart, 20 s each. Each point is a fresh loadgen invocation.
5. The sweep stops after 2 saturated points in a row.

```sh
# all core backends, alone and with stream-DRAM, AF_XDP interrupt batching at the driver default
python3 tools/bench/fig4/run.py --label fig4-default
# the same with NIC interrupt batching off (one interrupt per packet)
python3 tools/bench/fig4/run.py --coalesce off --label fig4-off
# a subset, two clients
python3 tools/bench/fig4/run.py --variants dpdk,afxdp-zc-bpf --clients node1,node2
```

A full sweep of the 5 core backends × 2 antagonists takes about 1.5–2 hours.

Plot one or more result directories; later directories replace failed sweeps in earlier ones:

```sh
~/benchvenv/bin/python tools/bench/fig4/plot.py tools/bench/results/<dir> [<dir> ...] --out tools/bench/results/fig4-final
```

This writes `fig4-<batching>.png`, with median and p99.9 against achieved load, and `summary.md`.

## 8. Run Figure 5 (GC timeseries)

The paper's swaptions-GC (PARSEC swaptions on the Boehm GC) needs runtime
stop-the-world support that upstream Caladan removed in 2025 (commit
`5c6ea08`, "runtime: remove broken gc support"). `apps/netbench/stress_gc` is
a synthetic stand-in with the same pattern:
- CPU-bound mutators with little memory traffic;
- after enough allocation, parallel mark and sweep phases over a large heap that saturate DRAM bandwidth;
- collections driven by work, so they stretch when Caladan takes cores away.

See the comment at the top of `stress_gc.cc`.

Calibrate first. The goal is the paper's shape: collections of 100–200 ms every few seconds.

```sh
python3 tools/bench/gc/run.py --calibrate
# adjust: --heap_mb (collection length), --gc_every_mb (time between collections)
python3 tools/bench/gc/run.py --calibrate --heap_mb 1536 --gc_every_mb 12288
```

Then run with the chosen flags. For each backend, memcached runs at 0.8 Mpps for 120 s with and without stress_gc:

```sh
python3 tools/bench/gc/run.py --heap_mb N --gc_every_mb M
python3 tools/bench/gc/run.py --heap_mb N --gc_every_mb M --coalesce off --label gc-off
~/benchvenv/bin/python tools/bench/gc/plot.py tools/bench/results/<dir> [--start 10 --span 20]
```

`gc-<batching>.png` has one column per backend, with three panels:
- p99.9 latency per 20 ms window: with the GC task in colour, without it in gray;
- BE throughput;
- memory bandwidth.

Collections are shaded gray. `summary.md` compares per-window p99.9 inside and outside collections.

These were added on 2026-11-30 while the nodes were down. They compile, and the plotting was tested on synthetic data, but they **have not run on hardware yet**. On the first run, check:
- `gc.log` has `gc N start/end` lines;
- `shmq.log` has op and `mem` samples;
- `loadgen.out` has `Window:` lines.

## 9. Results layout

`tools/bench/results/` is gitignored. Each run creates `<timestamp>-<label>/` containing:
- `meta.json`: arguments, git commit and dirty state, tuning state, clock sync (GC), and constants;
- `results.csv`: Figure 4 only, one row per load point;
- one directory per (backend, antagonist, rep), holding:
  - per-point loadgen output;
  - `server.txt`: the iokernel log, memcached log, and NIC counter deltas;
  - `health.txt`: Figure 4 only.

## 10. Workarounds the harnesses already apply (don't undo them)

- **Client iokernels restart for every load point.** The DPDK iokernel segfaults in `mlx5_common_mr.c` (`mr_find_next_chunk`) when a runtime exits.
- **Every point uses a fresh client IP** (`192.168.1.110`–`249`). An exiting runtime never closes its TCP connections, and memcached keeps them, so reusing an address collides with the stale connection and the preload times out.
- **Runtime IPs are `.100` (memcached) and `.101` (BE task)**, kept clear of the nodes' own Linux addresses.
- **Keys are preloaded before the antagonist starts.** Preloads occasionally hang: a memcached instance stops answering some connections. Root cause unknown; it has also happened without an antagonist. The harness marks the run and moves on; re-run the affected sweep.
- **memcached must run as a normal user.** It refuses to run as root without `-u`.
- **AF_XDP NIC setup**, all done by `server_start()` and undone by `server_reset()`:
  - MTU 1500;
  - copy mode: `ethtool -X IFACE equal 1`, so all traffic reaches queue 0;
  - zero-copy: `ntuple on` plus a MAC steering rule to queue 20;
  - NIC interrupt pinned to CPU 9.
- **`stress_shm_query` has a 16-character name.** `pkill -x` can't match it, because the kernel truncates process names to 15 characters; use `pkill -f 'apps/netbench/[s]tress_shm_query'`.

## 11. Results so far (Figure 4)

One repetition, one client, 0.2 Mpps steps, 20 s per point. Numbers are the last clean point (no drops, client schedule adherence ≥ 99%), in Mpps:

| Backend | Alone | With stream-DRAM |
|---|---|---|
| DPDK | 3.0 | 3.0 |
| AF_XDP zero-copy + bpfhash | 3.0 | 2.4–2.6 |
| AF_XDP zero-copy | 2.6–2.8 | 2.0 |
| AF_XDP zero-copy, 16k rings | 2.2–2.4 | 1.8 |
| AF_XDP copy (all variants) | 0.8 | 0.6–0.8 |

Ranges cover the two interrupt-batching settings.

- DPDK and zero-copy + bpfhash alone are at the one-client limit (about 3.0–3.2 Mpps), so their real ceilings are higher.
- Median latency: about 13–21 µs for DPDK and about 45–55 µs for zero-copy.
- Under stream-DRAM, DPDK keeps its capacity; AF_XDP loses 20–25%.
- bpfhash helps zero-copy: +7–15% alone and +20–30% under stream-DRAM, because it moves parsing and hashing from the iokernel core onto the NIC interrupt core.
- Larger rings never help.
- Copy mode is limited by the TX `sendto` path on the iokernel core.

Open items:
- a second client node;
- repetitions 2 and 3;
- the preload hangs;
- the first hardware run of the GC experiment.

## 12. Other tooling

- **`tools/af_xdp_probe/cloudlab/cl.sh`**: `run`, `ssh`, `sync`, `iface`, `info`, `deps` and `client` per node. `sync` copies tracked and new non-ignored files over the node's checkout. It never copies submodules or `build/config`, unless `SYNC_CONFIG=1` is set.
- **`tools/af_xdp_probe/README.md` and `MIGRATION.md`**: the AF_XDP backend's design and history.
- **`iokernel/afxdp.c`**: the AF_XDP backend: RX/TX rings, the frame-ownership ledger, and loading the bpfhash program.
- **`iokernel/bpf/afxdp_steer.bpf.c`**: the XDP program. It prepends a 12-byte `struct afxdp_meta` with `bpf_xdp_adjust_head`, because mlx5 on 5.15 doesn't support `bpf_xdp_adjust_meta`.
- **`iokernel/bpf/run_steer_test.sh`**: checks the program against the C reference with `BPF_PROG_TEST_RUN`.
