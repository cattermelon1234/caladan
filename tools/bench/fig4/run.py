#!/usr/bin/env python3
"""
Caladan OSDI '20 Figure 4 on CloudLab, per I/O backend.

memcached (the paper's build, tools/bench/memcached/build.sh) runs on node0
behind the iokernel under test. loadgen (apps/loadgen) runs on one or more
client nodes, each behind its own DPDK iokernel, and offers open-loop
Poisson load; the leader splits rate and connections across clients.

Each (backend, antagonist) pair is one run: node0 is reset and started once,
then every load point is a separate loadgen invocation, so a failure at an
overloaded point loses only that point. Keys are preloaded by the first
successful point of each run (--no_preload afterwards). Workarounds, see
README.md:
  - client iokernels are restarted for every point: the DPDK iokernel
    segfaults in mlx5_common_mr.c when a runtime exits;
  - every point uses fresh client IPs: an exiting runtime never closes its
    TCP connections and memcached keeps them, so reusing an IP and port
    collides with the stale connection.

Runs from the machine holding tools/af_xdp_probe/cloudlab/hosts.env, over
the management network only.

  tools/bench/fig4/run.py --variants dpdk,afxdp-copy --antagonists none \\
      --mpps 3.2 --points 16 --runtime 20

Results: tools/bench/results/<timestamp>-<label>/{meta.json,results.csv,
<run>/...}.
"""

import argparse
import concurrent.futures
import csv
import datetime
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
HOSTS_ENV = os.path.join(REPO, "tools/af_xdp_probe/cloudlab/hosts.env")

# --- testbed (xl170: E5-2640 v4, 10 cores / 20 hyperthreads, CX-4 Lx) -------

IFACE = "ens1f1np1"
PCI = "0000:03:00.1"
NET = "192.168.1."
# runtime addresses, kept clear of the nodes' own Linux addresses (.1, .2, ...)
SERVER_IP, BE_IP = NET + "100", NET + "101"
CLIENT_IP_POOL = range(110, 250)  # fresh addresses per point, see above
NETMASK, GATEWAY = "255.255.255.0", NET + "1"
PORT = 11211

# iokernel control/dataplane on CPUs 0/10; CPUs 9/19 are left out of every
# variant so AF_XDP's NIC interrupt has its own physical core (pinned to 9)
# and all variants give applications the same 16 hyperthreads.
SERVER_CORES = "0-8,10-18"
IRQ_CPU = 9
LC_THREADS = 16
CLIENT_THREADS = 18

# stream-DRAM as in the artifact: L3 / int(0.7 * app physical cores)
L3_BYTES = 25 * 1024 * 1024
APP_PHYS_CORES = 8
STREAM_DRAM_REGION = (L3_BYTES // int(0.7 * APP_PHYS_CORES)) & ~0x3F

MEMCACHED_ARGS = (f"-t {LC_THREADS} -U {PORT} -p {PORT} -c 32768 -m 32000 "
                  "-b 32768 -o hashpower=25,no_hashexpand,lru_crawler,"
                  "lru_maintainer,idle_timeout=0,slab_reassign")

VARIANTS = {
    "dpdk": dict(iok=f"nicpci {PCI}", nic="dpdk"),
    "afxdp-copy": dict(iok=f"afxdp {IFACE} 0 copy", nic="copy"),
    "afxdp-copy-bpf": dict(iok=f"afxdp {IFACE} 0 copy bpfhash", nic="copy"),
    "afxdp-zc": dict(iok=f"afxdp {IFACE} 20 zc", nic="zc"),
    "afxdp-zc-bpf": dict(iok=f"afxdp {IFACE} 20 zc bpfhash", nic="zc"),
    "afxdp-copy-rings16k": dict(iok=f"afxdp {IFACE} 0 copy rings 16384", nic="copy"),
    "afxdp-zc-rings16k": dict(iok=f"afxdp {IFACE} 20 zc rings 16384", nic="zc"),
    # DPDK's own AF_XDP PMD behind ethdev (stock DPDK path, no native
    # backend): same queues and NIC setup as the native variants. busy_budget=0
    # turns off the PMD's preferred busy polling, which the native backend
    # doesn't use either. "--" must come last: the rest goes to DPDK's EAL.
    "dpdk-afxdp-pmd-zc": dict(
        iok=f"-- --vdev=net_af_xdp0,iface={IFACE},start_queue=20,queue_count=1,busy_budget=0",
        nic="zc"),
    "dpdk-afxdp-pmd-copy": dict(
        iok=f"-- --vdev=net_af_xdp0,iface={IFACE},start_queue=0,queue_count=1,force_copy=1,busy_budget=0",
        nic="copy"),
    # DPDK's AF_PACKET PMD: a PACKET_MMAP raw socket, the pre-AF_XDP way to
    # get raw frames past the socket API. Every packet also goes through the
    # kernel's RX path. Same NIC setup as copy mode: all traffic on queue 0,
    # whose IRQ is pinned to IRQ_CPU.
    "dpdk-afpacket": dict(
        iok=f"-- --vdev=net_af_packet0,iface={IFACE},qpairs=1",
        nic="copy"),
    # AF_PACKET diagnosis. The PMD's rings default to 512 frames; framecnt
    # raises both RX and TX. "copy-xps0" also maps every CPU to TX queue 0:
    # by default the kernel picks the TX queue from the sending CPU (the
    # iokernel's, queue 10), so TX completion interrupts land outside
    # IRQ_CPU, while AF_XDP copy mode sends on its bound queue 0.
    "dpdk-afpacket-ring4k": dict(
        iok=f"-- --vdev=net_af_packet0,iface={IFACE},qpairs=1,framecnt=4096",
        nic="copy"),
    "dpdk-afpacket-xps0": dict(
        iok=f"-- --vdev=net_af_packet0,iface={IFACE},qpairs=1",
        nic="copy-xps0"),
    "dpdk-afpacket-ring4k-xps0": dict(
        iok=f"-- --vdev=net_af_packet0,iface={IFACE},qpairs=1,framecnt=4096",
        nic="copy-xps0"),
}
CORE_VARIANTS = ["dpdk", "afxdp-copy", "afxdp-copy-bpf", "afxdp-zc",
                 "afxdp-zc-bpf"]
ANTAGONISTS = ("none", "streamdram")

# --- ssh ---------------------------------------------------------------------


def load_hosts():
    env = {}
    with open(HOSTS_ENV) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    for k in list(env):
        env[k] = env[k].replace("$SSH_USER", env.get("SSH_USER", ""))
    env["SSH_KEY"] = os.path.expanduser(env["SSH_KEY"])
    return env


class Node:
    def __init__(self, name, host, env):
        self.name, self.host, self.env = name, host, env

    def sh(self, script, timeout=120, check=True):
        """Runs a bash script on the node; returns stdout."""
        cmd = ["ssh", "-i", self.env["SSH_KEY"], "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=accept-new",
               "-o", "ServerAliveInterval=30",
               f"{self.env['SSH_USER']}@{self.host}", "bash", "-s"]
        p = subprocess.run(cmd, input="set -u\n" + script, text=True,
                           capture_output=True, timeout=timeout)
        if check and p.returncode != 0:
            raise RuntimeError(f"{self.name}: exit {p.returncode}\n"
                               f"--- stderr ---\n{p.stderr[-3000:]}\n"
                               f"--- stdout ---\n{p.stdout[-3000:]}")
        return p.stdout

# --- remote scripts ------------------------------------------------------------


COMMON = f"""
C=$HOME/caladan-current; B=$HOME/bench; IF={IFACE}
mkdir -p $B
# no node may forward experiment traffic: with AF_PACKET, and on the clients'
# bifurcated mlx5 ports, kernels see frames for Caladan IPs (ICMP redirects)
sudo sysctl -qw net.ipv4.ip_forward=0
stop_all() {{
	pkill -x loadgen; pkill -x memcached; pkill -x stress_shm; pkill -x stress_gc
	# 16 characters, too long for -x (comm is cut to 15); [s] keeps the
	# pattern from matching sudo's own command line
	sudo pkill -f 'apps/netbench/[s]tress_shm_query'
	sudo pkill -INT -x iokerneld
	for i in $(seq 20); do pgrep -x iokerneld >/dev/null || break; sleep 0.5; done
	sudo pkill -9 -x iokerneld; pkill -9 -x memcached; pkill -9 -x stress_shm
	pkill -9 -x stress_gc
	pkill -9 -x loadgen
	sleep 1
	true
}}
wait_log() {{  # file pattern seconds
	for i in $(seq $(( $3 * 2 ))); do grep -q "$2" "$1" 2>/dev/null && return 0; sleep 0.5; done
	echo "timed out waiting for '$2' in $1" >&2; tail -20 "$1" >&2; return 1
}}
"""


# every CPU sends on TX queue 0 (whose completion IRQ is pinned to IRQ_CPU)
XPS_TO_Q0 = """for q in /sys/class/net/$IF/queues/tx-*; do echo 0 | sudo tee $q/xps_cpus > /dev/null; done
echo fffff | sudo tee /sys/class/net/$IF/queues/tx-0/xps_cpus > /dev/null"""


def server_reset():
    return COMMON + """
stop_all
sudo ip link set dev $IF xdp off 2>/dev/null
sudo ethtool -N $IF delete 100 2>/dev/null
sudo ethtool -X $IF default
sudo ip link set dev $IF mtu 1500
# the driver's default XPS: CPU i sends on TX queue i (copy-xps0 changes it)
for i in $(seq 0 19); do printf '%x' $((1 << i)) | sudo tee /sys/class/net/$IF/queues/tx-$i/xps_cpus > /dev/null; done
sudo ethtool -C $IF adaptive-rx on adaptive-tx on rx-usecs 8 rx-frames 128 \
	tx-usecs 8 tx-frames 128 2>/dev/null
true
"""


def server_start(variant, antagonist, coalesce="default"):
    v = VARIANTS[variant]
    nic = {
        "dpdk": "",
        "copy": "sudo ethtool -X $IF equal 1",
        "copy-xps0": ("sudo ethtool -X $IF equal 1\n" + XPS_TO_Q0),
        "zc": ("sudo ethtool -K $IF ntuple on\n"
               "sudo ethtool -N $IF flow-type ether dst "
               "$(cat /sys/class/net/$IF/address) action 20 loc 100"),
    }[v["nic"]]
    if coalesce == "off":
        nic += ("\nsudo ethtool -C $IF adaptive-rx off adaptive-tx off "
                "rx-usecs 0 rx-frames 1 tx-usecs 0 tx-frames 1")
    return COMMON + f"""
{nic}
irq=$(grep "mlx5_comp0@pci:{PCI}" /proc/interrupts | cut -d: -f1 | tr -d ' ')
echo {IRQ_CPU} | sudo tee /proc/irq/$irq/smp_affinity_list > /dev/null
cat > $B/memcached.config <<EOF
host_addr {SERVER_IP}
host_netmask {NETMASK}
host_gateway {GATEWAY}
runtime_kthreads {LC_THREADS}
runtime_guaranteed_kthreads {LC_THREADS}
runtime_spinning_kthreads 0
runtime_priority lc
runtime_qdelay_us 10
EOF
cd $C
sudo nohup ./iokerneld ias {SERVER_CORES} {v['iok']} > $B/iok.log 2>&1 < /dev/null &
wait_log $B/iok.log "running .*dataplane" 60
sudo ethtool -S $IF > $B/ethtool.before
cat /proc/interrupts > $B/irq.before; cat /proc/softirqs > $B/softirq.before
nohup $HOME/apps/memcached/memcached $B/memcached.config {MEMCACHED_ARGS} \\
	> $B/mc.log 2>&1 < /dev/null &
wait_log $B/mc.log "spawning {LC_THREADS} kthreads" 30
sleep 3
pgrep -x memcached >/dev/null || {{ tail -20 $B/mc.log >&2; exit 1; }}
echo "irq $irq -> cpu $(cat /proc/irq/$irq/smp_affinity_list)"
"""


def antagonist_start(antagonist):
    """Started only after the keys are preloaded (see main)."""
    if antagonist != "streamdram":
        return None
    return COMMON + f"""
cat > $B/stream.config <<EOF
host_addr {BE_IP}
host_netmask {NETMASK}
host_gateway {GATEWAY}
runtime_kthreads {LC_THREADS}
runtime_guaranteed_kthreads 0
runtime_spinning_kthreads {LC_THREADS}
runtime_priority be
EOF
nohup nice -n 19 $C/apps/netbench/stress_shm $B/stream.config {LC_THREADS} 1 \\
	cacheantagonist:{STREAM_DRAM_REGION} use_barrier > $B/stream.log 2>&1 < /dev/null &
sleep 3; pgrep -x stress_shm >/dev/null || {{ tail -20 $B/stream.log >&2; exit 1; }}
echo "stream-DRAM started"
"""


HEALTH = COMMON + """
echo "memcached=$(pgrep -x memcached >/dev/null && echo up || echo DOWN)" \\
     "stress_shm=$(pgrep -x stress_shm >/dev/null && echo up || echo down)" \\
     "iokerneld=$(pgrep -x iokerneld >/dev/null && echo up || echo DOWN)" \\
     "stream_warns=$(grep -c WARN $B/stream.log 2>/dev/null || echo 0)"
"""


def client_start(ip, server_mac):
    """Fresh client iokernel and runtime config for one point."""
    return COMMON + f"""
stop_all
cat > $B/client.config <<EOF
host_addr {ip}
host_netmask {NETMASK}
host_gateway {GATEWAY}
runtime_kthreads {CLIENT_THREADS}
runtime_guaranteed_kthreads {CLIENT_THREADS}
runtime_spinning_kthreads {CLIENT_THREADS}
runtime_priority lc
static_arp {SERVER_IP} {server_mac}
EOF
cd $C
sudo nohup ./iokerneld simple nicpci {PCI} > $B/iok.log 2>&1 < /dev/null &
wait_log $B/iok.log "running .*dataplane" 60
"""


def loadgen_cmd(args, mpps, preload, leader_ip=None, peers=1, runtime=None):
    lg = (f"./apps/loadgen/target/release/loadgen --config $B/client.config")
    if leader_ip:  # follower: everything else comes from the leader
        return f"{lg} --leader-ip {leader_ip}"
    lg += (f" {SERVER_IP}:{PORT} --mode runtime-client --protocol memcached"
           f" --transport tcp --conns {args.conns} --runtime {runtime or args.runtime}"
           f" --mpps {mpps} --start_mpps 0 --samples 1 --distribution zero"
           f" --mean 842 --output normal --nvalues {args.nvalues}")
    if not preload:
        lg += " --no_preload"
    if peers > 1:
        lg += f" --barrier-peers {peers} --leader"
    return lg


def server_collect():
    return COMMON + """
sudo ethtool -S $IF > $B/ethtool.after
cat /proc/interrupts > $B/irq.after; cat /proc/softirqs > $B/softirq.after
echo "=== mlx5 irq delta (irq name cpu-affinity count)"
grep "mlx5_comp[0-9]*@pci:0000:03:00.1" $B/irq.after | while read -r line; do
	n=${line%%:*}; n=$(echo $n)
	a=$(echo "$line" | awk '{s=0; for (i=2; i<=NF && $i ~ /^[0-9]+$/; i++) s+=$i; print s}')
	b=$(grep "^ *$n:" $B/irq.before | awk '{s=0; for (i=2; i<=NF && $i ~ /^[0-9]+$/; i++) s+=$i; print s}')
	[ "$a" != "$b" ] && echo "$n $(echo "$line" | grep -o 'mlx5_comp[0-9]*') cpu$(cat /proc/irq/$n/smp_affinity_list) $((a - b))" || true
done
echo "=== NET_RX/NET_TX softirqs on cpu9 cpu10"
for t in NET_RX NET_TX; do
	echo "$t $(grep " $t:" $B/softirq.after | awk '{print $11, $12}') before $(grep " $t:" $B/softirq.before | awk '{print $11, $12}')"
done
echo "=== eth stats (socket PMDs)"; grep -A3 "^eth stats" $B/iok.log | tail -4
echo "=== iok.log"; cat $B/iok.log
echo "=== mc.log"; grep -vE "thread: created" $B/mc.log | tail -40
echo "=== stream.log"; tail -20 $B/stream.log 2>/dev/null
echo "=== ethtool delta"
join <(sed -n 's/^ *\\([a-z0-9_]*\\): \\([0-9]*\\)$/\\1 \\2/p' $B/ethtool.before | sort) \\
     <(sed -n 's/^ *\\([a-z0-9_]*\\): \\([0-9]*\\)$/\\1 \\2/p' $B/ethtool.after | sort) |
	awk '$3 != $2 {print $1, $3 - $2}' |
	grep -E "^(rx|tx)[0-9]*_(packets|xdp_redirect|xdp_drop|xsk|dropped)|rx_out_of_buffer|rx_discards_phy|rx_xdp|tx_xsk" || true
"""

# --- results --------------------------------------------------------------------


LINE = re.compile(r"^zero, ")
FIELDS = ["target", "actual", "dropped", "adherence", "min", "p50", "p90",
          "p99", "p999", "p9999", "max", "start_unix", "start_tsc"]


def parse_loadgen(out):
    for line in out.splitlines():
        if not LINE.match(line):
            continue
        parts = [p.strip() for p in line.split(",")][1:]
        if len(parts) < 6:  # "response_count <= 1" form
            return dict(target=parts[0], actual=0, dropped=parts[1],
                        note="no responses")
        return dict(zip(FIELDS, parts))
    return None


def local(cmd):
    return subprocess.run(cmd, shell=True, text=True, capture_output=True,
                          cwd=REPO).stdout.strip()


class IpPool:
    def __init__(self):
        self.i = 0

    def take(self, n):
        ips = []
        for _ in range(n):
            ips.append(NET + str(CLIENT_IP_POOL[self.i % len(CLIENT_IP_POOL)]))
            self.i += 1
        return ips


def run_point(args, server_mac, clients, ips, mpps, preload, rdir, idx,
              runtime=None, name=None):
    """One load point; returns (row or None, raw leader output)."""
    with concurrent.futures.ThreadPoolExecutor(len(clients)) as ex:
        list(ex.map(lambda ci: ci[0].sh(client_start(ci[1], server_mac),
                                        timeout=120), zip(clients, ips)))
    timeout = (runtime or args.runtime) + (240 if preload else 90)
    # followers first; they wait for the leader
    for c in clients[1:]:
        c.sh(COMMON + f"cd $C; nohup {loadgen_cmd(args, mpps, preload, leader_ip=ips[0], runtime=runtime)}"
             f" > $B/loadgen.out 2>&1 < /dev/null &", timeout=60)
    lead = clients[0].sh(COMMON + f"cd $C; timeout {timeout} "
                         f"{loadgen_cmd(args, mpps, preload, peers=len(clients), runtime=runtime)}"
                         f" 2>&1; echo \"loadgen exit $?\"",
                         timeout=timeout + 60, check=False)
    outs = [lead] + [c.sh(COMMON + "sleep 2; cat $B/loadgen.out", check=False)
                     for c in clients[1:]]
    with open(os.path.join(rdir, name or f"point{idx:02d}-{mpps:.3f}.out"), "w") as f:
        for c, o in zip(clients, outs):
            f.write(f"===== {c.name}\n{o}\n")
    for c in clients:
        c.sh(COMMON + "stop_all", check=False)
    return parse_loadgen(lead), lead


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variants", default=",".join(CORE_VARIANTS),
                    help=f"comma list of {', '.join(VARIANTS)}")
    ap.add_argument("--antagonists", default=",".join(ANTAGONISTS))
    ap.add_argument("--clients", default="node1",
                    help="comma list of client nodes from hosts.env")
    ap.add_argument("--mpps", type=float, default=3.2,
                    help="highest offered load, million requests/s")
    ap.add_argument("--points", type=int, default=16,
                    help="evenly spaced load points up to --mpps")
    ap.add_argument("--runtime", type=int, default=20, help="seconds per point")
    ap.add_argument("--conns", type=int, default=400)
    ap.add_argument("--nvalues", type=int, default=32000000)
    ap.add_argument("--preload_tries", type=int, default=6,
                    help="server restarts allowed per run for a stalled preload")
    ap.add_argument("--stop_after", type=int, default=2,
                    help="skip the rest of a sweep after this many consecutive"
                         " saturated points (0 = never)")
    ap.add_argument("--coalesce", default="default", choices=["default", "off"],
                    help="NIC interrupt coalescing on node0: the driver's "
                         "adaptive default, or off (interrupt per packet)")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--label", default="fig4")
    ap.add_argument("--out", default=os.path.join(REPO, "tools/bench/results"))
    args = ap.parse_args()

    variants = args.variants.split(",")
    antagonists = args.antagonists.split(",")
    for v in variants:
        assert v in VARIANTS, f"unknown variant {v}"
    for a in antagonists:
        assert a in ANTAGONISTS, f"unknown antagonist {a}"

    env = load_hosts()
    server = Node("node0", env["NODE0"], env)
    clients = []
    for c in args.clients.split(","):
        key = c.upper()
        assert key in env, f"{c} is not set in hosts.env"
        clients.append(Node(c, env[key], env))

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = os.path.join(args.out, f"{stamp}-{args.label}")
    os.makedirs(outdir)

    loads = [round(args.mpps * (i + 1) / args.points, 4)
             for i in range(args.points)]
    server_mac = server.sh(f"cat /sys/class/net/{IFACE}/address").strip()
    meta = dict(
        args=vars(args), loads_mpps=loads, started=stamp,
        git_head=local("git rev-parse HEAD"),
        git_dirty=local("git status --porcelain"),
        server_tune=server.sh("sh ~/caladan-current/tools/bench/tune.sh show"),
        client_tune={c.name: c.sh("sh ~/caladan-current/tools/bench/tune.sh show")
                     for c in clients},
        server_mac=server_mac, server_cores=SERVER_CORES, irq_cpu=IRQ_CPU,
        lc_threads=LC_THREADS, client_threads=CLIENT_THREADS,
        memcached_args=MEMCACHED_ARGS, stream_dram_region=STREAM_DRAM_REGION,
        variants={v: VARIANTS[v] for v in variants},
        rustc=clients[0].sh("~/.cargo/bin/rustc --version 2>/dev/null || true").strip(),
    )
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(meta, f, indent=2)
    if meta["git_dirty"]:
        print("WARNING: local tree has uncommitted changes (recorded in meta.json)")

    csv_path = os.path.join(outdir, "results.csv")
    with open(csv_path, "w", newline="") as f:
        csv.writer(f).writerow(["variant", "antagonist", "rep", "point",
                                "offered_mpps"] + FIELDS + ["note"])

    ips = IpPool()
    for rep in range(args.reps):
        for antagonist in antagonists:
            for variant in variants:
                name = f"{variant}-{antagonist}-r{rep}"
                rdir = os.path.join(outdir, name)
                os.makedirs(rdir)
                t0 = time.time()
                print(f"[{datetime.datetime.now():%H:%M:%S}] {name}", flush=True)
                setup, logs = "", ""
                # Load the keys before any antagonist starts: preloads under
                # stream-DRAM have stalled (memcached stopped answering some
                # connections), and the preload is not part of the measurement.
                # A stalled preload leaves memcached hung (the Caladan
                # scheduler bug), so restart the server and try again.
                preloaded, saturated, setup_ok = False, 0, False
                for attempt in range(1, args.preload_tries + 1):
                    try:
                        for c in clients:
                            c.sh(COMMON + "stop_all")
                        server.sh(server_reset())
                        setup = server.sh(server_start(variant, antagonist,
                                                       args.coalesce), timeout=180)
                        setup_ok = True
                    except Exception as e:
                        print(f"    setup failed: {str(e)[:1500]}")
                        server.sh(server_reset(), check=False)
                        setup_ok = False
                        break
                    try:
                        row, _ = run_point(args, server_mac, clients,
                                           ips.take(len(clients)), 0.1, True, rdir,
                                           -1, runtime=2, name="preload.out")
                        preloaded = bool(row and "adherence" in row)
                    except Exception as e:
                        print(f"    preload failed: {str(e)[:300]}")
                    if preloaded:
                        break
                    print(f"    preload attempt {attempt} failed; restarting server",
                          flush=True)
                if not setup_ok:
                    with open(csv_path, "a", newline="") as f:
                        csv.writer(f).writerow([variant, antagonist, rep, "", ""] +
                                               [""] * len(FIELDS) +
                                               ["setup failed"])
                    continue
                print(f"    preload {'ok' if preloaded else 'FAILED (points will retry)'}",
                      flush=True)
                be = antagonist_start(antagonist)
                if be:
                    try:
                        setup += server.sh(be, timeout=60)
                    except Exception as e:
                        print(f"    antagonist failed to start: {str(e)[:500]}")
                        with open(csv_path, "a", newline="") as f:
                            csv.writer(f).writerow([variant, antagonist, rep, "", ""] +
                                                   [""] * len(FIELDS) +
                                                   ["antagonist failed to start"])
                        server.sh(server_reset(), check=False)
                        continue
                for idx, mpps in enumerate(loads):
                    note = ""
                    if args.stop_after and saturated >= args.stop_after:
                        row, note = None, "skipped: saturated"
                    else:
                        try:
                            row, raw = run_point(args, server_mac, clients,
                                                 ips.take(len(clients)), mpps,
                                                 not preloaded, rdir, idx)
                        except Exception as e:
                            row, note = None, f"point failed: {str(e)[:300]}"
                        if row and row.get("note") != "no responses":
                            preloaded = True
                        ok = (row and "adherence" in row and
                              float(row["actual"]) >= 0.95 * mpps * 1e6 and
                              int(row["dropped"]) == 0)
                        saturated = 0 if ok else saturated + 1
                        if not row and not note:
                            note = "no result (loadgen failed; see point file)"
                        health = server.sh(HEALTH, check=False).strip()
                        with open(os.path.join(rdir, "health.txt"), "a") as f:
                            f.write(f"point {idx} {mpps}: {health}\n")
                        if "DOWN" in health or (antagonist != "none" and
                                                "stress_shm=down" in health):
                            note = (note + "; " if note else "") + health
                    with open(csv_path, "a", newline="") as f:
                        csv.writer(f).writerow(
                            [variant, antagonist, rep, idx, mpps] +
                            [(row or {}).get(k, "") for k in FIELDS] +
                            [(row or {}).get("note", note)])
                    if row:
                        print(f"    {mpps:6.3f} Mpps  actual {row.get('actual'):>8}"
                              f"  drop {row.get('dropped'):>6}"
                              f"  adh {row.get('adherence', ''):>6}"
                              f"  p50 {row.get('p50', ''):>6}"
                              f"  p99.9 {row.get('p999', ''):>7}", flush=True)
                    else:
                        print(f"    {mpps:6.3f} Mpps  {note}", flush=True)

                logs = server.sh(server_collect(), check=False)
                server.sh(server_reset(), check=False)
                with open(os.path.join(rdir, "server.txt"), "w") as f:
                    f.write(setup + "\n" + logs)
                print(f"    ({time.time() - t0:.0f}s)", flush=True)

    print(f"results: {outdir}")


if __name__ == "__main__":
    sys.exit(main())
