/*
 * afxdp_steer.bpf.c - XDP program for the iokernel's "bpfhash" mode
 *
 * Replaces libxdp's default redirect program. For each packet it runs the
 * same header checks as validate_packet_headers() in iokernel/afxdp.c,
 * computes the same Toeplitz flow hash as afxdp_flow_hash(), and prepends
 * the results (struct afxdp_meta) to the packet before redirecting it to the
 * AF_XDP socket. The iokernel strips them and skips parsing.
 *
 * Built with clang -target bpf by the top-level Makefile and embedded in
 * iokerneld (iokernel/afxdp_steer_obj.S).
 */

#include <stdbool.h>

#include <linux/bpf.h>
#include <linux/if_ether.h>
#include <linux/in.h>
#include <linux/ip.h>
#include <linux/tcp.h>
#include <linux/udp.h>
#include <bpf/bpf_endian.h>
#include <bpf/bpf_helpers.h>

#include <iokernel/afxdp_meta.h>

#define IP_MF		0x2000
#define IP_OFFMASK	0x1fff

/* from <linux/if_arp.h>, which drags in userspace libc headers */
#define ARPHRD_ETHER	1
#define ARPOP_REQUEST	1
#define ARPOP_REPLY	2

struct arphdr {
	__be16	ar_hrd;
	__be16	ar_pro;
	__u8	ar_hln;
	__u8	ar_pln;
	__be16	ar_op;
};

struct {
	__uint(type, BPF_MAP_TYPE_XSKMAP);
	__uint(max_entries, AFXDP_XSKMAP_SIZE);
	__type(key, __u32);
	__type(value, __u32);
} xsks_map SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, __u32);
	__type(value, struct afxdp_hash_tbl);
} hash_tbl SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, __u32);
	__type(value, struct afxdp_steer_stats);
} steer_stats SEC(".maps");

/* the ARP payload for Ethernet/IPv4, after struct arphdr */
struct arp_ethip {
	__u8	sha[ETH_ALEN];
	__u8	sip[4];
	__u8	tha[ETH_ALEN];
	__u8	tip[4];
} __attribute__((packed));

static __always_inline __u32 table_hash(const struct afxdp_hash_tbl *t,
					const __u8 *in)
{
	__u32 h = 0;

#pragma unroll
	for (int k = 0; k < AFXDP_HASH_INPUT_LEN; k++)
		h ^= t->v[k][in[k]];
	return h;
}

/* fills @meta; returns false if the packet fails the iokernel's checks */
static __always_inline bool parse(void *data, void *end,
				  struct afxdp_meta *meta)
{
	struct ethhdr *eth = data;
	__u32 len = end - data;

	if ((void *)(eth + 1) > end)
		return false;

	if (eth->h_proto == bpf_htons(ETH_P_IP)) {
		struct iphdr *ip = (void *)(eth + 1);
		const struct afxdp_hash_tbl *t;
		__u8 in[AFXDP_HASH_INPUT_LEN] = {0};
		__u32 key = 0, ip_len, l4_len;
		void *l4;

		if ((void *)(ip + 1) > end)
			return false;
		ip_len = bpf_ntohs(ip->tot_len);

		/* match the runtime: no IPv4 options or fragmented packets */
		if (ip->version != 4 || ip->ihl != 5 ||
		    (ip->frag_off & bpf_htons(IP_MF | IP_OFFMASK)) ||
		    ip_len < sizeof(*ip) || ip_len > len - sizeof(*eth))
			return false;

		l4 = ip + 1;
		l4_len = ip_len - sizeof(*ip);
		if (ip->protocol == IPPROTO_TCP) {
			struct tcphdr *tcp = l4;

			if (l4_len < sizeof(*tcp) || (void *)(tcp + 1) > end)
				return false;
			if (tcp->doff * 4 < sizeof(*tcp) ||
			    tcp->doff * 4 > l4_len)
				return false;
			/* TCP and UDP headers both begin with sport, dport */
			__builtin_memcpy(&in[8], l4, 4);
		} else if (ip->protocol == IPPROTO_UDP) {
			struct udphdr *udp = l4;

			if (l4_len < sizeof(*udp) || (void *)(udp + 1) > end)
				return false;
			if (bpf_ntohs(udp->len) < sizeof(*udp) ||
			    bpf_ntohs(udp->len) > l4_len)
				return false;
			__builtin_memcpy(&in[8], l4, 4);
		}

		__builtin_memcpy(&in[0], &ip->saddr, 4);
		__builtin_memcpy(&in[4], &ip->daddr, 4);

		t = bpf_map_lookup_elem(&hash_tbl, &key);
		if (!t)
			return false;
		meta->hash = table_hash(t, in);
		meta->dst_ip = bpf_ntohl(ip->daddr);
		return true;
	}

	if (eth->h_proto == bpf_htons(ETH_P_ARP)) {
		struct arphdr *arp = (void *)(eth + 1);
		struct arp_ethip *addrs = (void *)(arp + 1);
		__u32 tip;

		if ((void *)(addrs + 1) > end)
			return false;
		if (arp->ar_hrd != bpf_htons(ARPHRD_ETHER) ||
		    arp->ar_pro != bpf_htons(ETH_P_IP) ||
		    arp->ar_hln != ETH_ALEN || arp->ar_pln != 4 ||
		    (arp->ar_op != bpf_htons(ARPOP_REQUEST) &&
		     arp->ar_op != bpf_htons(ARPOP_REPLY)))
			return false;

		__builtin_memcpy(&tip, addrs->tip, sizeof(tip));
		meta->hash = 0;
		meta->dst_ip = bpf_ntohl(tip);
		return true;
	}

	return false;
}

/* set only by steer_test.c, which runs without a socket in xsks_map */
const volatile __u32 test_mode = 0;

SEC("xdp")
int afxdp_steer(struct xdp_md *ctx)
{
	struct afxdp_meta meta = { .magic = AFXDP_META_MAGIC };
	struct afxdp_steer_stats *st;
	__u32 key = 0, qid = ctx->rx_queue_index;
	void *data, *end;

	/*
	 * The metadata goes in front of the Ethernet header, inside the packet
	 * the socket receives, because mlx5 on Linux 5.15 doesn't support the
	 * XDP metadata area (bpf_xdp_adjust_meta() fails). A packet modified
	 * that way must never reach the kernel stack, so leave packets on
	 * queues without our socket untouched.
	 */
	if (!test_mode && !bpf_map_lookup_elem(&xsks_map, &qid))
		return XDP_PASS;

	meta.valid = parse((void *)(long)ctx->data,
			   (void *)(long)ctx->data_end, &meta);

	/* unchanged on failure, so the kernel stack can still have it */
	if (bpf_xdp_adjust_head(ctx, -(int)sizeof(meta))) {
		st = bpf_map_lookup_elem(&steer_stats, &key);
		if (st)
			__sync_fetch_and_add(&st->meta_fail, 1);
		return XDP_PASS;
	}

	data = (void *)(long)ctx->data;
	end = (void *)(long)ctx->data_end;
	if (data + sizeof(meta) > end)
		return XDP_DROP;
	__builtin_memcpy(data, &meta, sizeof(meta));

	/* drop, not pass, if the socket went away: the packet is modified */
	return bpf_redirect_map(&xsks_map, qid, XDP_DROP);
}

char _license[] SEC("license") = "Dual BSD/GPL";
