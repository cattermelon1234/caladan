/*
 * main.c - initialization and main dataplane loop for the iokernel
 */

#include <rte_ethdev.h>
#include <rte_lcore.h>

#include <base/init.h>
#include <base/log.h>
#include <base/stddef.h>

#include <sys/utsname.h>

#include <pthread.h>
#include <unistd.h>

#include "defs.h"
#include "sched.h"
#include "afxdp.h"

#define LOG_INTERVAL_US		(1000 * 1000)
struct iokernel_cfg cfg;
struct dataplane dp;

int dataplane_mode;
unsigned int vfio_prealloc_nrqs = 1;
bool vfio_prealloc_rmp = true;
uint32_t nr_vfio_prealloc;
bool stat_logging;
bool allowed_cores_supplied;
DEFINE_BITMAP(input_allowed_cores, NCPU);
bool is_azure;

struct init_entry {
	const char *name;
	int (*init)(void);
};

pthread_barrier_t init_barrier;

#define IOK_INITIALIZER(name) \
	{__cstr(name), &name ## _init}

/* iokernel subsystem initialization */
static const struct init_entry iok_init_handlers[] = {
	/* base */
	IOK_INITIALIZER(base),

	/* general iokernel */
	IOK_INITIALIZER(ksched),
	IOK_INITIALIZER(sched),
	IOK_INITIALIZER(simple),
	IOK_INITIALIZER(numa),
	IOK_INITIALIZER(ias),
	IOK_INITIALIZER(proc_timer),

	/* control plane */
	IOK_INITIALIZER(control),

	/* data plane */
	IOK_INITIALIZER(dpdk),
	IOK_INITIALIZER(rx),
	IOK_INITIALIZER(tx),
	IOK_INITIALIZER(dp_clients),
	IOK_INITIALIZER(dpdk_late),
	IOK_INITIALIZER(afxdp),
	IOK_INITIALIZER(directpath),
	IOK_INITIALIZER(hw_timestamp),
	IOK_INITIALIZER(dma),

};

static int run_init_handlers(const char *phase, const struct init_entry *h,
		int nr)
{
	int i, ret;

	log_debug("entering '%s' init phase", phase);
	for (i = 0; i < nr; i++) {
		log_debug("init -> %s", h[i].name);
		ret = h[i].init();
		if (ret) {
			log_debug("failed, ret = %d", ret);
			return ret;
		}
	}

	if (stat_logging) {
		ret = stats_init();
		if (ret)
			return ret;
	}

	return 0;
}

static void dataplane_loop_vfio(void)
{
	bool work_done;

	log_info("main: core %u running dataplane. [Ctrl+C to quit]",
			rte_lcore_id());
	fflush(stdout);

	/* run until quit or killed */
	for (;;) {
		work_done = false;

		/* adjust core assignments */
		sched_poll();

		work_done |= directpath_poll();

		/* handle control messages */
		if (!work_done)
			dp_clients_rx_control_lrpcs();

		STAT_INC(LOOPS, 1);
	}
}

/*
 * The dataplane loop when AF_XDP does packet I/O instead of DPDK.
 *
 * Mirrors dataplane_loop(): deliver RX packets to runtimes, send their TX
 * packets, and recycle frames the runtimes have finished with.
 */
static void dataplane_loop_afxdp(void)
{
	bool work_done;

	log_info("main: core %u running AF_XDP dataplane. [Ctrl+C to quit]",
			rte_lcore_id());
	fflush(stdout);

	while (!afxdp_stop_requested()) {
		/* handle a burst of ingress packets */
		work_done = afxdp_rx_poll();

		/* adjust core assignments */
		sched_poll();

		/* drain overflow completion queues */
		work_done |= tx_drain_completions();

		/* send a burst of egress packets */
		work_done |= afxdp_tx_poll();

		/* return frames after runtimes have copied their packets */
		work_done |= commands_rx();

		/* handle control messages */
		if (!work_done)
			dp_clients_rx_control_lrpcs();

		afxdp_log_stats();
		STAT_INC(LOOPS, 1);
	}

	afxdp_shutdown();
}

/*
 * The main dataplane thread.
 */


void dataplane_loop(void)
{
	bool work_done;
#if 0
	uint64_t next_log_time = microtime();
#endif

	if (rte_eth_dev_socket_id(dp.port) > 0
			&& rte_eth_dev_socket_id(dp.port) != (int) rte_socket_id())
		log_warn("main: port %u is on remote NUMA node to polling thread.\n\t"
				"Performance will not be optimal.", dp.port);

	log_info("main: core %u running dataplane. [Ctrl+C to quit]",
			rte_lcore_id());
	fflush(stdout);

	/* run until quit or killed */
	for (;;) {
		work_done = false;

		/* handle a burst of ingress packets */
		work_done |= rx_burst();
		work_done |= dma_dequeue();

		/* adjust core assignments */
		sched_poll();

		/* drain overflow completion queues */
		work_done |= tx_drain_completions();

		/* send a burst of egress packets */
		work_done |= tx_burst();

		/* process a batch of commands from runtimes */
		work_done |= commands_rx();

		/* handle control messages */
		if (!work_done)
			dp_clients_rx_control_lrpcs();

		STAT_INC(LOOPS, 1);

#if 0
		if (microtime() > next_log_time) {
			dpdk_print_eth_stats();
			next_log_time += LOG_INTERVAL_US;
		}
#endif
	}
}

static void print_usage(void)
{
	printf("usage: POLICY [noht/core_list/nobw/mutualpair]\n");
	printf("\tsimple: a simplified scheduler policy intended for testing\n");
	printf("\tias: the Caladan scheduler policy (manages CPU interference)\n");
	printf("\tnuma: an incomplete and experimental policy for NUMA architectures\n");
	printf("options include: afxdp IFACE QUEUE copy|zc [bpfhash] [rings N] [txthread CPU]\n"
	       "\t(AF_XDP instead of DPDK; bpfhash parses and hashes packets in an XDP\n"
	       "\tprogram; rings sets the Fill and RX ring size, default 4096; txthread\n"
	       "\tmakes the TX kicks from a thread pinned to CPU)\n");
}

/*
 * parses "afxdp IFACE QUEUE copy|zc [bpfhash] [rings N] [txthread CPU]" (options in any
 * order); returns the number of arguments used
 */
static int parse_afxdp_args(int argc, char *argv[], int i)
{
	char *end;
	unsigned long queue, rings, cpu;
	int n;

	if (i + 3 >= argc) {
		fprintf(stderr, "usage: afxdp IFACE QUEUE copy|zc [bpfhash] [rings N] [txthread CPU]\n");
		return -EINVAL;
	}

	afxdp_cfg.ifname = argv[i + 1];

	errno = 0;
	queue = strtoul(argv[i + 2], &end, 10);
	if (errno || end == argv[i + 2] || *end || queue > UINT32_MAX ||
	    argv[i + 2][0] == '-') {
		fprintf(stderr, "afxdp: invalid queue id: %s\n", argv[i + 2]);
		return -EINVAL;
	}
	afxdp_cfg.queue_id = queue;

	if (!strcmp(argv[i + 3], "copy")) {
		afxdp_cfg.zero_copy = false;
	} else if (!strcmp(argv[i + 3], "zc")) {
		afxdp_cfg.zero_copy = true;
	} else {
		fprintf(stderr, "afxdp: mode must be copy or zc, not %s\n",
			argv[i + 3]);
		return -EINVAL;
	}

	cfg.af_xdp = true;
	afxdp_cfg.tx_thread_cpu = -1;

	for (n = 4; i + n < argc; n++) {
		if (!strcmp(argv[i + n], "bpfhash")) {
			afxdp_cfg.bpf_hash = true;
		} else if (!strcmp(argv[i + n], "rings") && i + n + 1 < argc) {
			errno = 0;
			rings = strtoul(argv[i + n + 1], &end, 10);
			if (errno || *end || rings < AFXDP_RING_SIZE_MIN ||
			    rings > AFXDP_RING_SIZE_MAX || (rings & (rings - 1))) {
				fprintf(stderr, "afxdp: rings must be a power of two "
					"from %u to %u, not %s\n", AFXDP_RING_SIZE_MIN,
					AFXDP_RING_SIZE_MAX, argv[i + n + 1]);
				return -EINVAL;
			}
			afxdp_cfg.ring_size = rings;
			n++;
		} else if (!strcmp(argv[i + n], "txthread") && i + n + 1 < argc) {
			errno = 0;
			cpu = strtoul(argv[i + n + 1], &end, 10);
			if (errno || end == argv[i + n + 1] || *end ||
			    cpu >= CPU_SETSIZE || argv[i + n + 1][0] == '-') {
				fprintf(stderr, "afxdp: invalid txthread CPU: %s\n",
					argv[i + n + 1]);
				return -EINVAL;
			}
			afxdp_cfg.tx_thread_cpu = cpu;
			n++;
		} else {
			break;
		}
	}
	return n - 1;
}

int main(int argc, char *argv[])
{
	int i, ret;
	struct utsname utsname;

	if (getuid() != 0) {
		fprintf(stderr, "Error: please run as root\n");
		return -EPERM;
	}

	if (argc >= 2) {
		if (!strcmp(argv[1], "simple")) {
			sched_ops = &simple_ops;
		} else if (!strcmp(argv[1], "numa")) {
			sched_ops = &numa_ops;
			managed_numa_node = -1;
		} else if (!strcmp(argv[1], "ias")) {
			sched_ops = &ias_ops;
		} else {
			print_usage();
			return -EINVAL;
		}
	} else {
		sched_ops = &ias_ops;
	}

	for (i = 2; i < argc; i++) {
		if (!strcmp(argv[i], "noht")) {
			cfg.noht = true;
		} else if (!strcmp(argv[i], "nobw")) {
			cfg.nobw = true;
		} else if (!strcmp(argv[i], "no_hw_qdel")) {
			cfg.no_hw_qdel = true;
		} else if (!strcmp(argv[i], "stats")) {
			stat_logging = true;
		} else if (!strcmp(argv[i], "selfpair")) {
			cfg.ias_prefer_selfpair = true;
		} else if (!strcmp(argv[i], "vfioprealloc")) {
			if (i == argc - 1) {
				fprintf(stderr, "missing vfioprealloc argument\n");
				return -EINVAL;
			}
			char *token = strtok(argv[++i], ":");
			nr_vfio_prealloc = atoi(token);
			token = strtok(NULL, ":");
			if (!token) continue;
			vfio_prealloc_nrqs = atoi(token);
			token = strtok(NULL, ":");
			if (!token) continue;
			vfio_prealloc_rmp = atoi(token);
		} else if (!strcmp(argv[i], "vfio")) {
#ifndef DIRECTPATH
			log_err("please recompile with CONFIG_DIRECTPATH=y");
			return -EINVAL;
#endif
			cfg.vfio_directpath = true;
		} else if (!strcmp(argv[i], "afxdp")) {
#ifndef AF_XDP
			log_err("please recompile with CONFIG_AF_XDP=y");
			return -EINVAL;
#endif
			ret = parse_afxdp_args(argc, argv, i);
			if (ret < 0)
				return ret;
			i += ret;
		} else if (!strcmp(argv[i], "bwlimit")) {
			if (i == argc - 1) {
				fprintf(stderr, "missing bwlimit argument\n");
				return -EINVAL;
			}
			cfg.ias_bw_limit = atof(argv[++i]);
			log_info("setting bwlimit to %.5f", cfg.ias_bw_limit);
		} else if (!strcmp(argv[i], "nicpci")) {
			if (i == argc - 1) {
				fprintf(stderr, "missing nicpci argument\n");
				return -EINVAL;
			}
			nic_pci_addr_str = argv[++i];
			ret = pci_str_to_addr(nic_pci_addr_str, &nic_pci_addr);
			if (ret) {
				log_err("invalid pci address: %s", nic_pci_addr_str);
				return -EINVAL;
			}
		} else if (!strcmp(argv[i], "numanode")) {
			if (sched_ops == &numa_ops) {
				fprintf(stderr, "Can't combine numanode argument with numa scheduler");
				return -EINVAL;
			}
			if (i == argc - 1) {
				fprintf(stderr, "missing numanode argument\n");
				return -EINVAL;
			}
			managed_numa_node = atoi(argv[++i]);
		} else if (!strcmp(argv[i], "noidlefastwake")) {
			cfg.noidlefastwake = true;
		} else if (!strcmp(argv[i], "dpactiverss")) {
			cfg.directpath_active_rss = true;
		} else if (!strcmp(argv[i], "nohugepages")) {
			cfg.no_hugepages = true;
			cfg_transparent_hugepages_enabled = true;
		} else if (!strcmp(argv[i], "--")) {
			dpdk_argv = &argv[i+1];
			dpdk_argc = argc - i - 1;
			break;
		} else if (string_to_bitmap(argv[i], input_allowed_cores, NCPU)) {
			fprintf(stderr, "invalid cpu list: %s\n", argv[i]);
			fprintf(stderr, "example list: 0-24,26-48:2,49-255\n");
			return -EINVAL;
		} else {
			allowed_cores_supplied = true;
		}
	}

	if (cfg.af_xdp && (cfg.vfio_directpath || nic_pci_addr_str)) {
		fprintf(stderr, "afxdp can't be combined with vfio or nicpci\n");
		return -EINVAL;
	}

	ret = uname(&utsname);
	if (ret < 0) {
		log_err("failed to get utsname");
		return ret;
	}

	if (strstr(utsname.release, "azure")) {
		log_info("Detected Azure VM, using Azure ARP mode");
		cfg.azure_arp_mode = true;
		is_azure = true;
	}

	pthread_barrier_init(&init_barrier, NULL, 2);

	ret = run_init_handlers("iokernel", iok_init_handlers,
			ARRAY_SIZE(iok_init_handlers));
	if (ret)
		return ret;

	iok_info->cycles_per_us = cycles_per_us;
	iok_info->managed_numa_node = managed_numa_node;
	iok_info->external_directpath_enabled = cfg.vfio_directpath;
	iok_info->external_directpath_rmp = vfio_prealloc_rmp;
	iok_info->transparent_hugepages = cfg_transparent_hugepages_enabled;

	pthread_barrier_wait(&init_barrier);

	ksched_uintr_init();

	if (cfg.af_xdp)
		dataplane_loop_afxdp();
	else if (cfg.vfio_directpath)
		dataplane_loop_vfio();
	else
		dataplane_loop();
	return 0;
}
