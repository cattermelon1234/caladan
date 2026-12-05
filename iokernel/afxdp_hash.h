/*
 * afxdp_hash.h - software flow hashing for the AF_XDP receive path
 *
 * AF_XDP RX descriptors carry no NIC RSS hash, so the iokernel computes one.
 * It must match the runtime's compute_flow_affinity() (runtime/net/core.c):
 * same Toeplitz function, same key (published in iokernel_info), and the same
 * argument order. Otherwise flows still stay on one kthread, but affinity-aware
 * dialing (tcp_dial_affinity()) picks ports for the wrong kthread.
 */

#pragma once

#include <errno.h>
#include <netinet/in.h>
#include <string.h>

#include <base/stddef.h>
#include <base/byteorder.h>
#include <iokernel/afxdp_meta.h>
#include <iokernel/control.h>
#include <net/ethernet.h>
#include <net/arp.h>
#include <net/ip.h>
#include <net/tcp.h>
#include <net/udp.h>
#include <net/toeplitz.h>

/* the widely used default RSS key (Microsoft RSS verification suite) */
static const uint8_t afxdp_default_rss_key[40] = {
	0x6d, 0x5a, 0x56, 0xda, 0x25, 0x5b, 0x0e, 0xc2,
	0x41, 0x67, 0x25, 0x3d, 0x43, 0xa3, 0x8f, 0xb0,
	0xd0, 0xca, 0x2b, 0xcb, 0xae, 0x7b, 0x30, 0xb4,
	0x77, 0xcb, 0x2d, 0xa3, 0x80, 0x30, 0xf2, 0x0c,
	0x6a, 0x42, 0xb7, 0x3b, 0xbe, 0xac, 0x01, 0xfa,
};

BUILD_ASSERT(sizeof(afxdp_default_rss_key) >= TOEPLITZ_MIN_KEY_LEN);
BUILD_ASSERT(sizeof(afxdp_default_rss_key) <=
	     sizeof(((struct iokernel_info *)0)->rss_key));

/**
 * afxdp_publish_rss_key - publishes the software hash key to runtimes
 * @info: the shared iokernel info page
 *
 * Call during AF_XDP init, before any runtime attaches (runtimes read the key
 * when they start). Replaces what the DPDK path reads from the NIC.
 */
static inline void afxdp_publish_rss_key(struct iokernel_info *info)
{
	memset(info->rss_key, 0, sizeof(info->rss_key));
	memcpy(info->rss_key, afxdp_default_rss_key,
	       sizeof(afxdp_default_rss_key));
	info->rss_key_len = sizeof(afxdp_default_rss_key);
}

struct afxdp_packet {
	uint32_t dst_ip;
	uint32_t hash_len;
};

/**
 * afxdp_validate_headers - checks a received frame's headers
 * @data: the start of the Ethernet header
 * @len: the frame length
 * @packet: filled with the destination and the extent to hash
 *
 * Accepts what the runtime accepts: IPv4 without options or fragments (with
 * sane TCP/UDP header lengths) and Ethernet/IPv4 ARP requests and replies.
 * bpf/afxdp_steer.bpf.c implements the same checks; keep them in sync.
 */
static inline bool afxdp_validate_headers(const void *data, uint32_t len,
				    struct afxdp_packet *packet)
{
	const struct eth_hdr *eth = data;

	if (unlikely(len < sizeof(*eth)))
		return false;

	switch (ntoh16(eth->type)) {
	case ETHTYPE_IP: {
		struct ip_hdr ip;
		uint32_t ip_len, l4_len;
		const char *l4 = (const char *)data + sizeof(*eth) + sizeof(ip);

		if (unlikely(len < sizeof(*eth) + sizeof(ip)))
			return false;
		memcpy(&ip, eth + 1, sizeof(ip));
		ip_len = ntoh16(ip.len);

		/* Match the runtime: no IPv4 options or fragmented packets. */
		if (unlikely(ip.version != IPVERSION ||
			     ip.header_len * sizeof(uint32_t) != sizeof(ip) ||
			     (ntoh16(ip.off) & (IP_MF | IP_OFFMASK)) ||
			     ip_len < sizeof(ip) ||
			     ip_len > len - sizeof(*eth)))
			return false;

		l4_len = ip_len - sizeof(ip);
		if (ip.proto == IPPROTO_TCP) {
			struct tcp_hdr tcp;

			if (unlikely(l4_len < sizeof(tcp)))
				return false;
			memcpy(&tcp, l4, sizeof(tcp));
			if (unlikely(tcp.off * sizeof(uint32_t) < sizeof(tcp) ||
				     tcp.off * sizeof(uint32_t) > l4_len))
				return false;
		} else if (ip.proto == IPPROTO_UDP) {
			struct udp_hdr udp;

			if (unlikely(l4_len < sizeof(udp)))
				return false;
			memcpy(&udp, l4, sizeof(udp));
			if (unlikely(ntoh16(udp.len) < sizeof(udp) ||
				     ntoh16(udp.len) > l4_len))
				return false;
		}

		packet->dst_ip = ntoh32(ip.daddr);
		/* Ethernet padding must not be interpreted as transport ports. */
		packet->hash_len = sizeof(*eth) + ip_len;
		break;
	}
	case ETHTYPE_ARP: {
		struct arp_hdr arp;
		struct arp_hdr_ethip addrs;

		if (unlikely(len < sizeof(*eth) + sizeof(arp) + sizeof(addrs)))
			return false;
		memcpy(&arp, eth + 1, sizeof(arp));
		if (unlikely(ntoh16(arp.htype) != ARP_HTYPE_ETHER ||
			     ntoh16(arp.ptype) != ETHTYPE_IP ||
			     arp.hlen != sizeof(struct eth_addr) ||
			     arp.plen != sizeof(uint32_t) ||
			     (ntoh16(arp.op) != ARP_OP_REQUEST &&
			      ntoh16(arp.op) != ARP_OP_REPLY)))
			return false;
		memcpy(&addrs, (const char *)(eth + 1) + sizeof(arp),
		       sizeof(addrs));
		packet->dst_ip = ntoh32(addrs.target_ip);
		packet->hash_len = len;
		break;
	}
	default:
		return false;
	}
	return true;
}

/**
 * afxdp_flow_hash - computes the flow hash of a received Ethernet frame
 * @key: the published RSS key (iok_info->rss_key)
 * @frame: the start of the Ethernet header
 * @len: the frame length
 *
 * IPv4 TCP/UDP packets hash on (saddr, daddr, sport, dport); other IPv4
 * packets and fragments hash on the addresses only. Non-IPv4 frames (e.g.
 * ARP) and truncated or malformed headers return 0.
 */
static inline uint32_t afxdp_flow_hash(const uint8_t *key, const void *frame,
				       uint32_t len)
{
	const struct eth_hdr *eth = frame;
	struct ip_hdr ip;
	uint16_t ports[2];
	uint32_t ihl;
	uint16_t sport = 0, dport = 0;

	if (unlikely(len < sizeof(*eth) + sizeof(ip)))
		return 0;
	if (ntoh16(eth->type) != ETHTYPE_IP)
		return 0;

	/* Ethernet's 14-byte header does not align the IPv4 header. */
	memcpy(&ip, eth + 1, sizeof(ip));
	ihl = ip.header_len * sizeof(uint32_t);
	if (unlikely(ip.version != IPVERSION || ihl < sizeof(ip) ||
		     len < sizeof(*eth) + ihl))
		return 0;

	/* only the first fragment has ports; hash the rest on addresses */
	if ((ip.proto == IPPROTO_TCP || ip.proto == IPPROTO_UDP) &&
	    !(ntoh16(ip.off) & (IP_MF | IP_OFFMASK)) &&
	    len >= sizeof(*eth) + ihl + 2 * sizeof(uint16_t)) {
		/* TCP and UDP headers both begin with sport, dport */
		memcpy(ports, (const char *)(eth + 1) + ihl, sizeof(ports));
		sport = ntoh16(ports[0]);
		dport = ntoh16(ports[1]);
	}

	/* same argument order as the runtime: (remote, local) for ingress */
	return toeplitz_hash(key, ntoh32(ip.saddr), ntoh32(ip.daddr),
			     sport, dport);
}

/**
 * afxdp_table_hash - computes the flow hash through the bpfhash lookup table
 * @t: a table filled by afxdp_build_hash_tbl()
 *
 * Mirrors table_hash() in bpf/afxdp_steer.bpf.c, which reads the same 12
 * bytes straight from the packet in network byte order.
 */
static inline uint32_t afxdp_table_hash(const struct afxdp_hash_tbl *t,
					uint32_t saddr, uint32_t daddr,
					uint16_t sport, uint16_t dport)
{
	const uint8_t in[AFXDP_HASH_INPUT_LEN] = {
		saddr >> 24, saddr >> 16, saddr >> 8, saddr,
		daddr >> 24, daddr >> 16, daddr >> 8, daddr,
		sport >> 8, sport, dport >> 8, dport,
	};
	uint32_t k, h = 0;

	for (k = 0; k < AFXDP_HASH_INPUT_LEN; k++)
		h ^= t->v[k][in[k]];
	return h;
}

/**
 * afxdp_build_hash_tbl - fills the bpfhash XDP program's lookup table
 * @t: the table to fill
 * @key: the published RSS key
 *
 * Toeplitz is linear over XOR, so entry [k][b] is the hash of an input whose
 * only nonzero byte is byte k with value b, and a packet's hash is the XOR of
 * its 12 bytes' entries. Building it with toeplitz_hash() keeps it identical
 * to what runtimes compute; the spot check guards against a byte order slip.
 *
 * Returns 0, or -EINVAL if the self-check fails.
 */
static inline int afxdp_build_hash_tbl(struct afxdp_hash_tbl *t,
				       const uint8_t *key)
{
	uint32_t k, b, i, x = 0x9e3779b9, saddr, daddr;
	uint16_t sport, dport;

	for (k = 0; k < AFXDP_HASH_INPUT_LEN; k++) {
		for (b = 0; b < 256; b++) {
			saddr = daddr = 0;
			sport = dport = 0;
			if (k < 4)
				saddr = b << (24 - 8 * k);
			else if (k < 8)
				daddr = b << (24 - 8 * (k - 4));
			else if (k < 10)
				sport = b << (8 * (9 - k));
			else
				dport = b << (8 * (11 - k));
			t->v[k][b] = toeplitz_hash(key, saddr, daddr, sport,
						   dport);
		}
	}

	for (i = 0; i < 1024; i++) {
		/* xorshift32 */
		x ^= x << 13; x ^= x >> 17; x ^= x << 5; saddr = x;
		x ^= x << 13; x ^= x >> 17; x ^= x << 5; daddr = x;
		x ^= x << 13; x ^= x >> 17; x ^= x << 5;
		sport = x >> 16;
		dport = x;
		if (afxdp_table_hash(t, saddr, daddr, sport, dport) !=
		    toeplitz_hash(key, saddr, daddr, sport, dport))
			return -EINVAL;
	}
	return 0;
}
