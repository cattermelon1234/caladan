#!/usr/bin/env python3
"""
Caladan OSDI '20 Figure 8b on CloudLab, per I/O backend.

The paper runs 11 synthetic latency-critical (LC) apps (exponential service
times, mean 5 us, 2 guaranteed cores each) beside 2 non-interfering
best-effort (BE) apps, and plots the LC apps' aggregate 99.9th-percentile
latency against total load for three core-allocation mechanisms. Here:

  mechanisms  ksched  Caladan's normal dynamic allocation (IAS + KSCHED)
              pinned  each LC app spins on its guaranteed cores; no
                      reallocation for LC apps
  backends    dpdk, afxdp-zc-bpf (any key of fig4 VARIANTS)

The paper's third line (Linux scheduling mechanisms) needs a mechanism
backend this tree no longer has: the iokernel and every runtime require
/dev/ksched.

Scaled to an xl170 (16 application hyperthreads): --apps 6 LC apps x 2
guaranteed cores. Each LC app is `loadgen --mode spawner-server` (UDP,
sqrt fake work) with its own IP; each BE app is apps/netbench/stress (sqrt
loop). The 5 us mean is converted to fake-work iterations by calibrating on
the server (loadgen --calibrate) once per run.

Clients (node1, node2) send open-loop Poisson UDP load spread over all LC
apps; the leader's aggregate latency line is the result. Core reallocations
per second come from the server iokernel's CORE_RUN counter (iokerneld
`stats`, printed every second).

  tools/bench/fig8b/run.py --backends dpdk,afxdp-zc-bpf --mechanisms ksched,pinned

Results: tools/bench/results/<timestamp>-<label>/{meta.json,results.csv,
<run>/...}.
"""

import argparse
import csv
import datetime
import importlib.util
import json
import os
import re
import statistics
import subprocess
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
IFACE, PCI, NET = fig4.IFACE, fig4.PCI, fig4.NET
NETMASK, GATEWAY = fig4.NETMASK, fig4.GATEWAY
SERVER_CORES, IRQ_CPU = fig4.SERVER_CORES, fig4.IRQ_CPU
CLIENT_THREADS, VARIANTS = fig4.CLIENT_THREADS, fig4.VARIANTS
IpPool, Node, load_hosts, local = fig4.IpPool, fig4.Node, fig4.load_hosts, fig4.local

LC_PORT = 5190
LC_IP0 = 100            # LC apps at .100, .101, ...
BE_IPS = [NET + "90", NET + "91"]
GUARANTEED = 2          # per LC app, as in the paper
MECHANISMS = ("ksched", "pinned")

COMMON = fig4.COMMON + """
stop_all_8b() {
	pkill -x loadgen; pkill -x stress
	stop_all
	pkill -9 -x stress
	true
}
"""


def lc_ips(n):
    return [NET + str(LC_IP0 + i) for i in range(n)]


def nic_setup(variant):
    nic = VARIANTS[variant]["nic"]
    return {
        "dpdk": "",
        "copy": "sudo ethtool -X $IF equal 1",
        # every runtime uses the host MAC (afxdp publish_host_mac), so one
        # rule steers all LC and BE apps to the zero-copy queue
        "zc": ("sudo ethtool -K $IF ntuple on\n"
               "sudo ethtool -N $IF flow-type ether dst "
               "$(cat /sys/class/net/$IF/address) action 20 loc 100"),
    }[nic]


def runtime_config(ip, kthreads, guaranteed, spinning, prio, netsig=None):
    lines = [f"host_addr {ip}", f"host_netmask {NETMASK}",
             f"host_gateway {GATEWAY}", f"runtime_kthreads {kthreads}",
             f"runtime_guaranteed_kthreads {guaranteed}",
             f"runtime_spinning_kthreads {spinning}",
             f"runtime_priority {prio}"]
    if prio == "lc":
        lines.append("runtime_qdelay_us 10")
    if netsig:  # (rxq_occ_thresh, rate_headroom_pct); 0 = off
        lines.append(f"runtime_rxq_occ_thresh {netsig[0]}")
        lines.append(f"runtime_rate_headroom_pct {netsig[1]}")
    return "\n".join(lines)


def server_start(args, variant, mechanism):
    """iokernel (with per-second stats), calibration, LC apps, BE apps.
    Prints 'ITERS <n>' (fake-work iterations for --service_us)."""
    if mechanism == "pinned":
        kt, sp = max(args.guaranteed, 1), max(args.guaranteed, 1)
    else:
        kt, sp = args.lc_kthreads, 0
    s = fig4.server_reset() + COMMON + f"""
stop_all_8b
{nic_setup(variant)}
irq=$(grep "mlx5_comp0@pci:{PCI}" /proc/interrupts | cut -d: -f1 | tr -d ' ')
echo {IRQ_CPU} | sudo tee /proc/irq/$irq/smp_affinity_list > /dev/null
cd $C
LG=./apps/loadgen/target/release/loadgen
sudo nohup ./iokerneld ias {SERVER_CORES} stats {VARIANTS[variant]['iok']} \\
	> $B/iok.log 2>&1 < /dev/null &
wait_log $B/iok.log "running .*dataplane" 60
cat > $B/cal.config <<EOF
{runtime_config(NET + "89", 1, 0, 0, "lc")}
EOF
$LG --config $B/cal.config --calibrate {args.service_us} --fakework sqrt > $B/cal.log 2>&1
iters=$(sed -n 's/^{args.service_us} us: \\([0-9]*\\) iterations$/\\1/p' $B/cal.log | sort -n | sed -n '1p')
[ -n "$iters" ] || {{ cat $B/cal.log >&2; exit 1; }}
echo "ITERS $iters"
"""
    for i, ip in enumerate(lc_ips(args.apps)):
        s += f"""
cat > $B/lc{i}.config <<EOF
{runtime_config(ip, kt, args.guaranteed, sp, "lc", (args.rxq_occ_thresh, args.rate_headroom_pct))}
EOF
nohup $LG --config $B/lc{i}.config {ip}:{LC_PORT} --mode spawner-server \\
	--transport udp --fakework sqrt > $B/lc{i}.log 2>&1 < /dev/null &
"""
    for i, ip in enumerate(BE_IPS[:args.be_apps]):
        s += f"""
cat > $B/be{i}.config <<EOF
{runtime_config(ip, args.be_kthreads, 0, 0, "be")}
EOF
nohup nice -n 19 ./apps/netbench/stress $B/be{i}.config {args.be_kthreads} 1000 sqrt \\
	> $B/be{i}.log 2>&1 < /dev/null &
"""
    s += f"""
sleep 5
n=$(pgrep -x loadgen | wc -l); m=$(pgrep -x stress | wc -l)
echo "lc_up $n be_up $m"
[ "$n" -eq {args.apps} ] && [ "$m" -eq {args.be_apps} ] || {{
	tail -5 $B/lc*.log $B/be*.log $B/iok.log >&2; exit 1; }}
"""
    return s


def client_start(ip, server_mac, n_apps):
    arps = "\n".join(f"static_arp {a} {server_mac}" for a in lc_ips(n_apps))
    return COMMON + f"""
stop_all_8b
cat > $B/client.config <<EOF
host_addr {ip}
host_netmask {NETMASK}
host_gateway {GATEWAY}
runtime_kthreads {CLIENT_THREADS}
runtime_guaranteed_kthreads {CLIENT_THREADS}
runtime_spinning_kthreads {CLIENT_THREADS}
runtime_priority lc
{arps}
EOF
cd $C
sudo nohup ./iokerneld simple nicpci {PCI} > $B/iok.log 2>&1 < /dev/null &
wait_log $B/iok.log "running .*dataplane" 60
"""


def loadgen_cmd(args, mpps, iters, leader_ip=None, peers=1):
    lg = "./apps/loadgen/target/release/loadgen --config $B/client.config"
    if leader_ip:
        return f"{lg} --leader-ip {leader_ip}"
    targets = " ".join(f"{ip}:{LC_PORT}" for ip in lc_ips(args.apps))
    lg += (f" {targets} --mode runtime-client --protocol synthetic"
           f" --transport udp --conns {args.conns} --runtime {args.runtime}"
           f" --mpps {mpps} --start_mpps 0 --samples 1"
           f" --distribution exponential --mean {iters} --output normal")
    if peers > 1:
        lg += f" --barrier-peers {peers} --leader"
    return lg


LINE = re.compile(r"^[a-z0-9]+, [0-9]")
FIELDS = ["target", "actual", "dropped", "adherence", "min", "p50", "p90",
          "p99", "p999", "p9999", "max", "start_unix", "start_tsc"]


def parse_loadgen(out):
    for line in out.splitlines():
        if not LINE.match(line):
            continue
        parts = [p.strip() for p in line.split(",")][1:]
        if len(parts) < 6:
            return dict(target=parts[0], actual=0, dropped=parts[1],
                        note="no responses")
        return dict(zip(FIELDS, parts))
    return None


def iok_stats(server, start_line):
    """Per-second CORE_RUN and PREEMPT deltas logged after start_line."""
    out = server.sh(f"tail -n +{start_line + 1} ~/bench/iok.log | "
                    "awk '$2==\"CORE_RUN\"||$2==\"PREEMPT\"{print $2, $3}'",
                    check=False)
    vals = {"CORE_RUN": [], "PREEMPT": []}
    for line in out.splitlines():
        k, v = line.split()
        vals[k].append(int(v))
    res = {}
    for k, xs in vals.items():
        xs = xs[1:-1] if len(xs) > 2 else xs  # drop partial seconds
        res[k.lower() + "_med"] = int(statistics.median(xs)) if xs else ""
        res[k.lower() + "_max"] = max(xs) if xs else ""
    return res


def iok_lines(server):
    return int(server.sh("wc -l < ~/bench/iok.log", check=False).strip() or 0)


def run_point(args, server, server_mac, clients, ips, mpps, iters, rdir, idx):
    for c, ip in zip(clients, ips):
        c.sh(client_start(ip, server_mac, args.apps), timeout=120)
    line0 = iok_lines(server)
    timeout = args.runtime + 90
    for c in clients[1:]:
        c.sh(COMMON + f"cd $C; nohup {loadgen_cmd(args, mpps, iters, leader_ip=ips[0])}"
             f" > $B/loadgen.out 2>&1 < /dev/null &", timeout=60)
    try:
        lead = clients[0].sh(COMMON + f"cd $C; timeout -k 10 {timeout} "
                             f"{loadgen_cmd(args, mpps, iters, peers=len(clients))}"
                             f" 2>&1; echo \"loadgen exit $?\"",
                             timeout=timeout + 60, check=False)
    except subprocess.TimeoutExpired:
        lead = "ssh timed out"
        for c in clients:
            c.sh(COMMON + "pkill -9 -x loadgen; true", check=False)
    tag = f"{idx:02d}" if isinstance(idx, int) else idx
    with open(os.path.join(rdir, f"point{tag}.out"), "w") as f:
        f.write(lead)
    row = parse_loadgen(lead)
    if row is not None:
        row.update(iok_stats(server, line0))
    return row


def saturated(row, mpps):
    try:
        return (float(row["actual"]) < 0.9 * mpps * 1e6 or
                float(row["adherence"]) < 90.0)
    except (KeyError, ValueError, TypeError):
        return True


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backends", default="dpdk,afxdp-zc-bpf")
    ap.add_argument("--mechanisms", default="ksched,pinned")
    ap.add_argument("--apps", type=int, default=6,
                    help="LC apps (paper: 11; 7+ x 2 guaranteed stops replies here)")
    ap.add_argument("--guaranteed", type=int, default=GUARANTEED,
                    help="guaranteed (reserved) cores per LC app (paper: 2)")
    ap.add_argument("--rxq_occ_thresh", type=int, default=0,
                    help="LC apps: IAS network signal, RXQ occupancy trigger (0 = off)")
    ap.add_argument("--rate_headroom_pct", type=int, default=0,
                    help="LC apps: IAS network signal, provision for rate x pct/100 (0 = off)")
    ap.add_argument("--lc_kthreads", type=int, default=4,
                    help="max kthreads per LC app under ksched (burst room)")
    ap.add_argument("--be_apps", type=int, default=1,
                    help="BE apps (paper: 2; 6 LC + 2 BE stops replies here)")
    ap.add_argument("--be_kthreads", type=int, default=16)
    ap.add_argument("--service_us", type=int, default=5)
    ap.add_argument("--mpps", default="0.5,0.75,1.0,1.25,1.5,1.75,2.0,2.25,2.5,2.75,3.0",
                    help="comma-separated total offered loads")
    ap.add_argument("--runtime", type=int, default=10, help="seconds per point")
    ap.add_argument("--conns", type=int, default=128)
    ap.add_argument("--clients", default="node1,node2")
    ap.add_argument("--point_tries", type=int, default=2,
                    help="attempts per load point (the client sometimes hangs at start)")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--label", default="fig8b")
    ap.add_argument("--out", default=os.path.join(fig4.REPO, "tools/bench/results"))
    args = ap.parse_args()
    assert 1 <= args.apps <= 10 and args.be_apps <= len(BE_IPS)

    env = load_hosts()
    server = Node("node0", env["NODE0"], env)
    clients = [Node(c, env[c.upper()], env) for c in args.clients.split(",")]
    backends = args.backends.split(",")
    mechanisms = args.mechanisms.split(",")
    for b in backends:
        assert b in VARIANTS, f"unknown backend {b}"
    for m in mechanisms:
        assert m in MECHANISMS, f"unknown mechanism {m}"
    loads = [float(x) for x in args.mpps.split(",")]

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = os.path.join(args.out, f"{stamp}-{args.label}")
    os.makedirs(outdir)
    server_mac = server.sh(f"cat /sys/class/net/{IFACE}/address").strip()
    meta = dict(
        args=vars(args), started=stamp, experiment="fig8b",
        git_head=local("git rev-parse HEAD"),
        git_dirty=local("git status --porcelain"),
        server_tune=server.sh("sh ~/caladan-current/tools/bench/tune.sh show", check=False),
        server_mac=server_mac, server_cores=SERVER_CORES, irq_cpu=IRQ_CPU,
        lc_ips=lc_ips(args.apps), be_ips=BE_IPS[:args.be_apps],
        guaranteed=args.guaranteed, backends={b: VARIANTS[b] for b in backends},
    )
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(meta, f, indent=2)
    if meta["git_dirty"]:
        print("WARNING: local tree has uncommitted changes (recorded in meta.json)")

    cols = ["backend", "mechanism", "rep", "mpps", "iters"] + FIELDS + [
        "core_run_med", "core_run_max", "preempt_med", "preempt_max", "note"]
    csv_path = os.path.join(outdir, "results.csv")
    with open(csv_path, "w", newline="") as f:
        csv.DictWriter(f, cols).writeheader()

    ips = IpPool()
    for rep in range(args.reps):
        for backend in backends:
            for mech in mechanisms:
                name = f"{backend}-{mech}-r{rep}"
                rdir = os.path.join(outdir, name)
                os.makedirs(rdir)
                print(f"[{datetime.datetime.now():%H:%M:%S}] {name}", flush=True)
                try:
                    setup = server.sh(server_start(args, backend, mech), timeout=300)
                except RuntimeError as e:
                    print(f"    setup failed: {str(e)[:400]}", flush=True)
                    with open(os.path.join(rdir, "setup_error.txt"), "w") as f:
                        f.write(str(e))
                    continue
                with open(os.path.join(rdir, "setup.txt"), "w") as f:
                    f.write(setup)
                iters = int(re.search(r"ITERS (\d+)", setup).group(1))
                print(f"    {args.service_us} us = {iters} iterations", flush=True)
                over = 0
                for idx, mpps in enumerate(loads):
                    for attempt in range(args.point_tries):
                        row = run_point(args, server, server_mac, clients,
                                        ips.take(len(clients)), mpps, iters, rdir,
                                        idx if attempt == 0 else f"{idx:02d}-retry{attempt}")
                        if row is not None:
                            break
                        print(f"    {mpps:5.2f} Mpps  no result (client hang?); retrying",
                              flush=True)
                    rec = dict(backend=backend, mechanism=mech, rep=rep,
                               mpps=mpps, iters=iters)
                    if row is None:
                        rec["note"] = "no result line"
                    else:
                        rec.update({k: v for k, v in row.items() if k in cols})
                    with open(csv_path, "a", newline="") as f:
                        csv.DictWriter(f, cols).writerow(rec)
                    print(f"    {mpps:5.2f} Mpps  actual {rec.get('actual', '-')}"
                          f"  p99.9 {rec.get('p999', '-')}"
                          f"  realloc/s {rec.get('core_run_med', '-')}", flush=True)
                    over = over + 1 if row is None or saturated(row, mpps) else 0
                    if over >= 2:
                        print("    saturated twice; next run", flush=True)
                        break
                with open(os.path.join(rdir, "server.txt"), "w") as f:
                    f.write(server.sh(COMMON + "cat $B/iok.log; tail -5 $B/lc*.log $B/be*.log",
                                      check=False))
    for c in clients:
        c.sh(COMMON + "stop_all_8b", check=False)
    server.sh(fig4.server_reset() + COMMON + "stop_all_8b", check=False)
    print(f"results: {outdir}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
