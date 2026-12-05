#!/usr/bin/env python3
"""
Caladan OSDI '20 Figure 5 (memcached colocated with a garbage-collected
best-effort task) on CloudLab, per I/O backend.

memcached runs on node0 at a fixed offered load (the paper: 0.8 Mpps for
120 s) while a best-effort task with periodic stop-the-world garbage
collections runs beside it. The paper's swaptions-GC (PARSEC swaptions on
the Boehm GC) needs runtime GC support that upstream Caladan removed in 2025
("runtime: remove broken gc support"), so the BE task is
apps/netbench/stress_gc, which reproduces its pattern: CPU-bound work with
little memory traffic, then work-driven parallel mark and sweep phases over
a large heap that saturate DRAM bandwidth (see the comment at the top of
stress_gc.cc).

Recorded per run, all on wall-clock time:
  - loadgen.out: memcached latency in 20 ms windows (loadgen --output windows)
  - gc.log: start, mark_done and end of every collection (stress_gc)
  - shmq.log: BE ops and memory bandwidth every 1 ms (stress_shm_query)
Each (backend, antagonist) pair is one run; antagonist "none" is the
baseline without the BE task. Plot with tools/bench/gc/plot.py.

  tools/bench/gc/run.py                       # default backends, none + gc
  tools/bench/gc/run.py --calibrate           # no load: GC length and period

Tune the GC to the paper's shape (100-200 ms collections every few seconds)
with --calibrate first: --heap_mb sets how long a collection takes,
--gc_every_mb how often one starts.

Runs from the machine holding tools/af_xdp_probe/cloudlab/hosts.env, like
tools/bench/fig4/run.py, whose node setup it reuses.
"""

import argparse
import datetime
import importlib.util
import json
import os
import re
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_fig4():
    """tools/bench/fig4/run.py, by path (this file is also called run.py)."""
    spec = importlib.util.spec_from_file_location(
        "fig4_run", os.path.join(HERE, "..", "fig4", "run.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fig4 = _load_fig4()
COMMON, BE_IP, GATEWAY, NETMASK = fig4.COMMON, fig4.BE_IP, fig4.GATEWAY, fig4.NETMASK
LC_THREADS, PORT, SERVER_IP, VARIANTS = (fig4.LC_THREADS, fig4.PORT,
                                         fig4.SERVER_IP, fig4.VARIANTS)
IpPool, Node, client_start, load_hosts = (fig4.IpPool, fig4.Node,
                                          fig4.client_start, fig4.load_hosts)
local, parse_loadgen, run_point = fig4.local, fig4.parse_loadgen, fig4.run_point
server_reset, server_start = fig4.server_reset, fig4.server_start

DEFAULT_VARIANTS = ["dpdk", "afxdp-zc-bpf", "afxdp-zc", "afxdp-copy"]
ANTAGONISTS = ("none", "gc")
SHM_KEY = 0x124
SAMPLE_US = 1000          # stress_shm_query period (the artifact's tracer: 1 ms)
QUERY_CPU = 19            # outside SERVER_CORES; sibling of the IRQ core

# --- remote scripts ------------------------------------------------------------


def gc_reset():
    # a stale segment of another size would make shmget fail
    return server_reset() + f"\nsudo ipcrm -M {SHM_KEY} 2>/dev/null; true\n"


def gc_start(args):
    """Starts stress_gc as a BE task and the 1 ms sampler beside it."""
    membw = f"membw:{SAMPLE_US} " if args.membw else ""
    return COMMON + f"""
cat > $B/gc.config <<EOF
host_addr {BE_IP}
host_netmask {NETMASK}
host_gateway {GATEWAY}
runtime_kthreads {LC_THREADS}
runtime_guaranteed_kthreads 0
runtime_spinning_kthreads 0
runtime_priority be
EOF
nohup nice -n 19 $C/apps/netbench/stress_gc $B/gc.config {LC_THREADS} \\
	--heap_mb {args.heap_mb} --gc_every_mb {args.gc_every_mb} \\
	--work_iters {args.work_iters} --alloc_objs {args.alloc_objs} \\
	--shmkey {SHM_KEY} > $B/gc.log 2>&1 < /dev/null &
# the heap is filled before the clock line; the sampler must attach after
# stress_gc has created the shm segment (it creates it root-owned otherwise)
wait_log $B/gc.log "^clock " {60 + args.heap_mb // 256}
sudo nohup taskset -c {QUERY_CPU} $C/apps/netbench/stress_shm_query \\
	{membw}{SHM_KEY}:{SAMPLE_US}:{LC_THREADS} > $B/shmq.log 2>&1 < /dev/null &
sleep 2
pgrep -x stress_gc >/dev/null || {{ tail -20 $B/gc.log >&2; exit 1; }}
grep -q "^clock " $B/shmq.log || {{ tail -20 $B/shmq.log >&2; exit 1; }}
# measure only once the collector has completed a cycle
for i in $(seq {args.gc_wait * 2}); do grep -q "^gc 1 end" $B/gc.log && break; sleep 0.5; done
grep -q "^gc 1 end" $B/gc.log || echo "WARNING: no collection finished within {args.gc_wait}s" >&2
echo "stress_gc started: $(grep -c '^gc .* end' $B/gc.log) collection(s) so far"
"""


def gc_collect():
    return COMMON + """
echo "=== gc.log"; cat $B/gc.log 2>/dev/null
echo "=== shmq.log"; cat $B/shmq.log 2>/dev/null
"""


def clock_status():
    return ("timedatectl show -p NTPSynchronized --value 2>/dev/null; "
            "chronyc tracking 2>/dev/null | grep -E 'System time|Last offset' || "
            "timedatectl timesync-status 2>/dev/null | grep -E 'Offset|Server' || true")


def loadgen_windows_cmd(args):
    return (f"./apps/loadgen/target/release/loadgen --config $B/client.config"
            f" {SERVER_IP}:{PORT} --mode runtime-client --protocol memcached"
            f" --transport tcp --conns {args.conns} --runtime {args.runtime}"
            f" --mpps {args.mpps} --start_mpps 0 --samples 1 --distribution zero"
            f" --mean 842 --nvalues {args.nvalues} --no_preload"
            f" --discard_pct 0 --output windows --window_us {args.window_us}")


def split_sections(text):
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^=== (.+)$", line)
        if m:
            cur = m.group(1)
            out[cur] = []
        elif cur:
            out[cur].append(line)
    return {k: "\n".join(v) + "\n" for k, v in out.items()}


def gc_stats(gc_log):
    """(count, mean ms, mean period s) of finished collections."""
    ev = {}
    for line in gc_log.splitlines():
        p = line.split()
        if len(p) == 5 and p[0] == "gc":
            ev.setdefault(int(p[1]), {})[p[2]] = int(p[3])
    done = sorted(n for n, e in ev.items() if "start" in e and "end" in e)
    if not done:
        return 0, None, None
    lens = [(ev[n]["end"] - ev[n]["start"]) / 1e6 for n in done]
    starts = [ev[n]["start"] for n in done]
    period = (statistics.mean(b - a for a, b in zip(starts, starts[1:])) / 1e9
              if len(starts) > 1 else None)
    return len(done), statistics.mean(lens), period


def describe_gc(gc_log):
    n, ms, period = gc_stats(gc_log)
    if not n:
        return "no finished collections"
    return (f"{n} collections, mean {ms:.0f} ms"
            + (f", one every {period:.1f} s" if period else ""))

# --- main ------------------------------------------------------------------------


def calibrate(args, server):
    """stress_gc beside an idle memcached behind the DPDK iokernel: how long
    its collections take and how often they come."""
    server.sh(gc_reset())
    server.sh(server_start("dpdk", "none", args.coalesce), timeout=180)
    try:
        print(server.sh(gc_start(args), timeout=180 + args.gc_wait).strip())
        time.sleep(args.calibrate_s)
        logs = split_sections(server.sh(gc_collect(), check=False))
    finally:
        server.sh(gc_reset(), check=False)
    gc_log, shmq = logs.get("gc.log", ""), logs.get("shmq.log", "")
    print(describe_gc(gc_log))
    bw = [float(p[1]) for p in (l.split() for l in shmq.splitlines())
          if len(p) == 3 and p[0] == "mem"]
    if bw:
        print(f"memory bandwidth (MB/s, 1 ms samples): median {statistics.median(bw):.0f},"
              f" max {max(bw):.0f}")
    print("aim (paper): collections of 100-200 ms every few seconds;"
          " a longer --heap_mb lengthens them, a larger --gc_every_mb spaces them out")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variants", default=",".join(DEFAULT_VARIANTS),
                    help=f"comma list of {', '.join(VARIANTS)}")
    ap.add_argument("--antagonists", default=",".join(ANTAGONISTS))
    ap.add_argument("--client", default="node1",
                    help="client node from hosts.env (one: windows are per client)")
    ap.add_argument("--mpps", type=float, default=0.8, help="offered load (paper: 0.8)")
    ap.add_argument("--runtime", type=int, default=120, help="seconds (paper: 120)")
    ap.add_argument("--window_us", type=int, default=20000, help="paper: 20 ms")
    ap.add_argument("--conns", type=int, default=400)
    ap.add_argument("--nvalues", type=int, default=32000000)
    ap.add_argument("--coalesce", default="default", choices=["default", "off"])
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--preload_tries", type=int, default=3,
                    help="attempts at preloading keys before skipping a run")
    # stress_gc shape
    ap.add_argument("--heap_mb", type=int, default=1024)
    ap.add_argument("--gc_every_mb", type=int, default=8192)
    ap.add_argument("--work_iters", type=int, default=2000)
    ap.add_argument("--alloc_objs", type=int, default=4)
    ap.add_argument("--gc_wait", type=int, default=60,
                    help="seconds to wait for the first collection before measuring")
    ap.add_argument("--no-membw", dest="membw", action="store_false",
                    help="don't sample memory bandwidth (PCM) alongside the iokernel")
    ap.add_argument("--calibrate", action="store_true",
                    help="run stress_gc alone and report its collections, then exit")
    ap.add_argument("--calibrate_s", type=int, default=30)
    ap.add_argument("--label", default="gc")
    ap.add_argument("--out", default=os.path.join(fig4.REPO, "tools/bench/results"))
    args = ap.parse_args()

    env = load_hosts()
    server = Node("node0", env["NODE0"], env)
    if args.calibrate:
        return calibrate(args, server)

    variants = args.variants.split(",")
    antagonists = args.antagonists.split(",")
    for v in variants:
        assert v in VARIANTS, f"unknown variant {v}"
    for a in antagonists:
        assert a in ANTAGONISTS, f"unknown antagonist {a}"
    key = args.client.upper()
    assert key in env, f"{args.client} is not set in hosts.env"
    client = Node(args.client, env[key], env)

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = os.path.join(args.out, f"{stamp}-{args.label}")
    os.makedirs(outdir)
    server_mac = server.sh(f"cat /sys/class/net/{fig4.IFACE}/address").strip()
    meta = dict(
        args=vars(args), started=stamp, experiment="gc-timeseries",
        git_head=local("git rev-parse HEAD"),
        git_dirty=local("git status --porcelain"),
        server_tune=server.sh("sh ~/caladan-current/tools/bench/tune.sh show"),
        client_tune=client.sh("sh ~/caladan-current/tools/bench/tune.sh show"),
        # windows (client clock) are lined up with GC events (server clock)
        # by wall-clock time, so record how well the clocks are synchronised
        server_clock=server.sh(clock_status(), check=False),
        client_clock=client.sh(clock_status(), check=False),
        server_mac=server_mac, server_cores=fig4.SERVER_CORES,
        irq_cpu=fig4.IRQ_CPU, query_cpu=QUERY_CPU, lc_threads=LC_THREADS,
        memcached_args=fig4.MEMCACHED_ARGS,
        variants={v: VARIANTS[v] for v in variants},
    )
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(meta, f, indent=2)
    if meta["git_dirty"]:
        print("WARNING: local tree has uncommitted changes (recorded in meta.json)")

    ips = IpPool()
    for rep in range(args.reps):
        for variant in variants:
            for antagonist in antagonists:
                name = f"{variant}-{antagonist}-r{rep}"
                rdir = os.path.join(outdir, name)
                os.makedirs(rdir)
                t0 = time.time()
                print(f"[{datetime.datetime.now():%H:%M:%S}] {name}", flush=True)
                setup = ""
                try:
                    # The preload intermittently stalls (every connection stops
                    # being answered; root cause unknown, see README), so retry
                    # it on a fresh server and client address before giving up.
                    for attempt in range(1, args.preload_tries + 1):
                        client.sh(COMMON + "stop_all")
                        server.sh(gc_reset())
                        setup = server.sh(server_start(variant, "none", args.coalesce),
                                          timeout=180)
                        # keys first, before the BE task (as in fig4/run.py)
                        row, _ = run_point(args, server_mac, [client], ips.take(1),
                                           0.1, True, rdir, -1, runtime=2,
                                           name=f"preload{attempt}.out")
                        if row and "adherence" in row:
                            break
                        print(f"    preload attempt {attempt} failed", flush=True)
                    else:
                        raise RuntimeError("preload failed; see preload*.out")
                    if antagonist == "gc":
                        setup += server.sh(gc_start(args), timeout=180 + args.gc_wait)
                except Exception as e:
                    print(f"    setup failed: {str(e)[:1500]}", flush=True)
                    with open(os.path.join(rdir, "server.txt"), "w") as f:
                        f.write(setup + f"\nsetup failed: {e}\n")
                    server.sh(gc_reset(), check=False)
                    continue

                ip = ips.take(1)[0]
                timeout = args.runtime + 240
                out = ""
                try:
                    client.sh(client_start(ip, server_mac), timeout=120)
                    out = client.sh(COMMON + f"cd $C; timeout {timeout} "
                                    f"{loadgen_windows_cmd(args)} 2>&1; "
                                    "echo \"loadgen exit $?\"",
                                    timeout=timeout + 60, check=False)
                except Exception as e:
                    out += f"\nrun failed: {e}\n"
                client.sh(COMMON + "stop_all", check=False)
                with open(os.path.join(rdir, "loadgen.out"), "w") as f:
                    f.write(out)

                logs = server.sh(fig4.server_collect() + gc_collect(),
                                 check=False, timeout=300)
                server.sh(gc_reset(), check=False)
                sections = split_sections(logs)
                for sec in ("gc.log", "shmq.log"):
                    if sec in sections:
                        with open(os.path.join(rdir, sec), "w") as f:
                            f.write(sections[sec])
                with open(os.path.join(rdir, "server.txt"), "w") as f:
                    f.write(setup + "\n" + "".join(
                        f"=== {k}\n{v}" for k, v in sections.items()
                        if k not in ("gc.log", "shmq.log")))

                row = parse_loadgen(out)
                nwin = sum(1 for l in out.splitlines() if l.startswith("Window: "))
                summary = (f"actual {row.get('actual')}  drop {row.get('dropped')}"
                           f"  adh {row.get('adherence', '')}  p99.9 {row.get('p999', '')}"
                           if row else "no result (see loadgen.out)")
                print(f"    {summary}  windows {nwin}", flush=True)
                if antagonist == "gc":
                    print(f"    GC: {describe_gc(sections.get('gc.log', ''))}", flush=True)
                print(f"    ({time.time() - t0:.0f}s)", flush=True)

    print(f"results: {outdir}")


if __name__ == "__main__":
    sys.exit(main())
