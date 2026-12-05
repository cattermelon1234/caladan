#!/bin/sh
# Applies the Caladan paper's low-latency machine settings (OSDI '20, §7:
# TurboBoost, CPU idle states, frequency scaling and transparent hugepages
# disabled) and prints the resulting state. Run as root on every node, after
# scripts/setup_machine.sh. Settings last until reboot.
#
#   sudo tools/bench/tune.sh          # apply, then print
#   tools/bench/tune.sh show          # print only
#
# Not changed: Meltdown/MDS mitigations, which the paper disabled at boot.

set -eu
root=$(cd "$(dirname "$0")/../.." && pwd)

if [ "${1:-}" != show ]; then
	echo 1 > /sys/devices/system/cpu/intel_pstate/no_turbo
	for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
		echo performance > "$g"
	done
	echo never > /sys/kernel/mm/transparent_hugepage/enabled

	# hold /dev/cpu_dma_latency at 0 so cores never enter deep idle states
	if ! pgrep -x cstate >/dev/null; then
		gcc -O2 -o /tmp/cstate "$root/scripts/cstate.c"
		nohup /tmp/cstate 0 >/dev/null 2>&1 &
		sleep 1
	fi

	# irqbalance would undo the IRQ pinning the AF_XDP runs rely on
	systemctl stop irqbalance 2>/dev/null || true
fi

echo "no_turbo=$(cat /sys/devices/system/cpu/intel_pstate/no_turbo)" \
	"governors=$(cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor | sort | uniq -c | tr -s ' ' | tr '\n' ';')" \
	"thp=$(sed 's/.*\[\(.*\)\].*/\1/' /sys/kernel/mm/transparent_hugepage/enabled)" \
	"cstate_holder=$(pgrep -x cstate >/dev/null && echo running || echo none)" \
	"irqbalance=$(systemctl is-active irqbalance 2>/dev/null || true)" \
	"hugepages=$(cat /proc/sys/vm/nr_hugepages)" \
	"ksched=$(lsmod | grep -q '^ksched' && echo loaded || echo missing)" \
	"kernel=$(uname -r)"
