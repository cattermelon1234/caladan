/*
 * afxdp_meta.h - layout shared by the AF_XDP steering program and iokernel
 *
 * Included by both iokernel/bpf/afxdp_steer.bpf.c (compiled for BPF) and
 * iokernel/afxdp.c, so it uses only <linux/types.h>.
 *
 * With the "bpfhash" option the XDP program parses each packet, computes its
 * flow hash, and prepends a struct afxdp_meta to it with bpf_xdp_adjust_head()
 * (mlx5 on Linux 5.15 has no XDP metadata area). The iokernel reads it from
 * the start of each RX descriptor and hands the runtime only the packet after
 * it. Only packets for our socket are modified.
 */

#pragma once

#include <linux/types.h>

#define AFXDP_META_MAGIC	0xCA1AU

struct afxdp_meta {
	__u32	hash;		/* Toeplitz flow hash, 0 for ARP */
	__u32	dst_ip;		/* IPv4 dst or ARP target, host byte order */
	__u16	magic;		/* AFXDP_META_MAGIC */
	__u8	valid;		/* headers passed the iokernel's checks */
	__u8	pad;
};

/*
 * Toeplitz is linear in its input, so the hash of the 12-byte input
 * (saddr, daddr, sport, dport in network byte order) is the XOR of one
 * table entry per input byte. The iokernel fills the table from the RSS key.
 */
#define AFXDP_HASH_INPUT_LEN	12

struct afxdp_hash_tbl {
	__u32	v[AFXDP_HASH_INPUT_LEN][256];
};

/* counters kept by the XDP program (one array map entry) */
struct afxdp_steer_stats {
	__u64	meta_fail;	/* bpf_xdp_adjust_head() failed; passed to kernel */
};

/* XSKMAP size; covers mlx5 zero-copy queue ids (num_channels + channel) */
#define AFXDP_XSKMAP_SIZE	256
