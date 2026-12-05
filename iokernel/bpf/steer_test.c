/*
 * steer_test.c - checks the bpfhash XDP program against the C parser and hash
 *
 * Loads afxdp_steer.bpf.o (which also exercises the kernel verifier), fills
 * its table with afxdp_build_hash_tbl(), and runs packets through it with
 * BPF_PROG_TEST_RUN. For every packet the metadata the program writes must
 * agree with afxdp_validate_headers() and afxdp_flow_hash(), the functions
 * the iokernel uses in software mode. No NIC is needed.
 *
 * Usage (root, or CAP_BPF + CAP_NET_ADMIN): steer_test afxdp_steer.bpf.o
 * See run_steer_test.sh.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <linux/bpf.h>
#include <bpf/bpf.h>
#include <bpf/libbpf.h>

#include "../afxdp_hash.h"

#define ETH_LEN		14
#define IP_LEN		20
#define MAX_PKT		1514

static int prog_fd, stats_fd;
static const uint8_t *key = afxdp_default_rss_key;
static unsigned long n_checked, n_valid, n_failed;
static uint32_t rng = 0x12345678;

static uint32_t rnd(void)
{
	rng ^= rng << 13;
	rng ^= rng >> 17;
	rng ^= rng << 5;
	return rng;
}

static void put16(uint8_t *p, uint16_t v)
{
	p[0] = v >> 8;
	p[1] = v;
}

static void put32(uint8_t *p, uint32_t v)
{
	p[0] = v >> 24;
	p[1] = v >> 16;
	p[2] = v >> 8;
	p[3] = v;
}

static void dump(const char *why, const uint8_t *pkt, uint32_t len)
{
	uint32_t i;

	fprintf(stderr, "FAIL: %s (len %u)\n ", why, len);
	for (i = 0; i < len && i < 64; i++)
		fprintf(stderr, " %02x", pkt[i]);
	fprintf(stderr, "\n");
}

/* runs one packet through the program and compares with the C code */
static void check(const uint8_t *pkt, uint32_t len)
{
	uint8_t out[MAX_PKT + 64];
	struct afxdp_meta meta;
	struct afxdp_packet ref;
	bool want;
	uint32_t hash;
	int err;
	LIBBPF_OPTS(bpf_test_run_opts, opts,
		.data_in = pkt,
		.data_size_in = len,
		.data_out = out,
		.data_size_out = sizeof(out),
		.repeat = 1,
	);

	n_checked++;
	err = bpf_prog_test_run_opts(prog_fd, &opts);
	if (err) {
		n_failed++;
		dump(strerror(-err), pkt, len);
		return;
	}
	/* test_mode skips the socket check; the redirect then falls back */
	if (opts.retval != XDP_DROP) {
		n_failed++;
		dump("unexpected XDP verdict", pkt, len);
		return;
	}

	/* the program prepends the metadata to the packet */
	if (opts.data_size_out != len + sizeof(meta) ||
	    memcmp(out + sizeof(meta), pkt, len)) {
		n_failed++;
		dump("no metadata in front of the packet, or packet changed",
		     pkt, len);
		return;
	}
	memcpy(&meta, out, sizeof(meta));
	if (meta.magic != AFXDP_META_MAGIC) {
		n_failed++;
		dump("bad magic", pkt, len);
		return;
	}

	want = afxdp_validate_headers(pkt, len, &ref);
	if (meta.valid != want) {
		n_failed++;
		dump(want ? "XDP rejected a packet the C parser accepts" :
			    "XDP accepted a packet the C parser rejects",
		     pkt, len);
		return;
	}
	if (!want)
		return;

	n_valid++;
	hash = afxdp_flow_hash(key, pkt, ref.hash_len);
	if (meta.dst_ip != ref.dst_ip || meta.hash != hash) {
		n_failed++;
		fprintf(stderr, "XDP hash %#x dst %#x, C hash %#x dst %#x\n",
			meta.hash, meta.dst_ip, hash, ref.dst_ip);
		dump("hash or destination mismatch", pkt, len);
	}
}

/* builds an Ethernet + IPv4 packet; returns its length */
static uint32_t build_ip(uint8_t *p, uint8_t proto, uint32_t saddr,
			 uint32_t daddr, uint16_t sport, uint16_t dport,
			 uint32_t payload, uint32_t pad)
{
	uint32_t l4 = proto == IPPROTO_TCP ? 20 :
		      proto == IPPROTO_UDP ? 8 : 0;
	uint32_t ip_len = IP_LEN + l4 + payload;

	memset(p, 0, ETH_LEN + ip_len + pad);
	memset(p, 0xaa, 12);			/* dst + src MAC */
	put16(p + 12, 0x0800);

	p[14] = 0x45;				/* IPv4, 20-byte header */
	put16(p + 16, ip_len);
	put16(p + 20, 0x4000);			/* DF */
	p[22] = 64;
	p[23] = proto;
	put32(p + 26, saddr);
	put32(p + 30, daddr);

	if (proto == IPPROTO_TCP) {
		put16(p + 34, sport);
		put16(p + 36, dport);
		p[46] = 5 << 4;			/* data offset */
	} else if (proto == IPPROTO_UDP) {
		put16(p + 34, sport);
		put16(p + 36, dport);
		put16(p + 38, 8 + payload);
	}
	return ETH_LEN + ip_len + pad;
}

static uint32_t build_arp(uint8_t *p, uint16_t op, uint32_t sip, uint32_t tip,
			  uint32_t pad)
{
	memset(p, 0, ETH_LEN + 28 + pad);
	memset(p, 0xff, 6);
	memset(p + 6, 0xaa, 6);
	put16(p + 12, 0x0806);
	put16(p + 14, 1);			/* Ethernet */
	put16(p + 16, 0x0800);			/* IPv4 */
	p[18] = 6;
	p[19] = 4;
	put16(p + 20, op);
	put32(p + 28, sip);
	put32(p + 38, tip);
	return ETH_LEN + 28 + pad;
}

static void directed_cases(void)
{
	uint8_t p[MAX_PKT];
	uint32_t len;

	/* accepted */
	check(p, build_ip(p, IPPROTO_TCP, 0xc0a80102, 0xc0a80101, 40000, 5000, 0, 0));
	check(p, build_ip(p, IPPROTO_TCP, 0xc0a80102, 0xc0a80101, 1, 65535, 1400, 0));
	check(p, build_ip(p, IPPROTO_UDP, 0x0a000001, 0x0a000002, 53, 9999, 32, 0));
	check(p, build_ip(p, IPPROTO_UDP, 0x0a000001, 0x0a000002, 7, 7, 0, 18)); /* padded */
	check(p, build_ip(p, IPPROTO_ICMP, 0x0a000001, 0x0a000002, 0, 0, 56, 0));
	check(p, build_arp(p, 1, 0xc0a80102, 0xc0a80101, 0));
	check(p, build_arp(p, 2, 0xc0a80102, 0xc0a80101, 18));

	/* rejected */
	len = build_ip(p, IPPROTO_TCP, 1, 2, 3, 4, 0, 0);
	p[14] = 0x46;				/* IPv4 options */
	check(p, len);
	len = build_ip(p, IPPROTO_TCP, 1, 2, 3, 4, 0, 0);
	put16(p + 20, 0x2000);			/* more fragments */
	check(p, len);
	len = build_ip(p, IPPROTO_UDP, 1, 2, 3, 4, 0, 0);
	put16(p + 20, 0x0010);			/* later fragment */
	check(p, len);
	len = build_ip(p, IPPROTO_TCP, 1, 2, 3, 4, 0, 0);
	check(p, len - 1);			/* truncated TCP header */
	len = build_ip(p, IPPROTO_TCP, 1, 2, 3, 4, 0, 0);
	p[46] = 4 << 4;				/* TCP data offset too small */
	check(p, len);
	len = build_ip(p, IPPROTO_UDP, 1, 2, 3, 4, 10, 0);
	put16(p + 38, 30);			/* UDP length past the IP payload */
	check(p, len);
	len = build_ip(p, IPPROTO_UDP, 1, 2, 3, 4, 10, 0);
	put16(p + 16, 200);			/* IP length past the frame */
	check(p, len);
	len = build_ip(p, IPPROTO_UDP, 1, 2, 3, 4, 10, 0);
	p[14] = 0x65;				/* IP version 6 */
	check(p, len);
	len = build_ip(p, IPPROTO_UDP, 1, 2, 3, 4, 10, 0);
	put16(p + 12, 0x86dd);			/* IPv6 ethertype */
	check(p, len);
	len = build_arp(p, 3, 1, 2, 0);		/* RARP opcode */
	check(p, len);
	len = build_arp(p, 1, 1, 2, 0);
	check(p, len - 1);			/* truncated ARP */
	check(p, ETH_LEN);			/* bare Ethernet header */
}

/* random valid packets, then the same with random corruption */
static void fuzz_cases(unsigned int iters)
{
	static const uint8_t protos[] = {
		IPPROTO_TCP, IPPROTO_UDP, IPPROTO_ICMP, 47 /* GRE */,
	};
	uint8_t p[MAX_PKT];
	uint32_t len, i, j, n;

	for (i = 0; i < iters; i++) {
		if (rnd() % 8 == 0)
			len = build_arp(p, 1 + rnd() % 2, rnd(), rnd(), rnd() % 20);
		else
			len = build_ip(p, protos[rnd() % 4], rnd(), rnd(),
				       rnd(), rnd(), rnd() % 600, rnd() % 20);
		check(p, len);

		/* corrupt a few header bytes and/or truncate */
		n = 1 + rnd() % 3;
		for (j = 0; j < n; j++)
			p[12 + rnd() % 40] ^= 1 << (rnd() % 8);
		if (rnd() % 4 == 0)
			len = ETH_LEN + rnd() % (len - ETH_LEN + 1);
		check(p, len);
	}
}

/* sets the program's test_mode (its only read-only global) before loading */
static int set_test_mode(struct bpf_object *obj)
{
	const uint32_t on = 1;
	struct bpf_map *m;

	bpf_object__for_each_map(m, obj) {
		const char *name = bpf_map__name(m);
		size_t n = strlen(name);

		if (n >= 7 && !strcmp(name + n - 7, ".rodata"))
			return bpf_map__set_initial_value(m, &on, sizeof(on));
	}
	fprintf(stderr, "no .rodata map for test_mode\n");
	return -1;
}

int main(int argc, char *argv[])
{
	struct afxdp_steer_stats st = {0};
	struct afxdp_hash_tbl *tbl;
	struct bpf_object *obj;
	struct bpf_program *prog;
	uint32_t zero = 0;
	int map_fd;

	if (argc != 2) {
		fprintf(stderr, "usage: %s afxdp_steer.bpf.o\n", argv[0]);
		return 2;
	}

	obj = bpf_object__open_file(argv[1], NULL);
	if (!obj || set_test_mode(obj) || bpf_object__load(obj)) {
		fprintf(stderr, "failed to open or load %s (verifier log above)\n",
			argv[1]);
		return 1;
	}
	prog = bpf_object__find_program_by_name(obj, "afxdp_steer");
	map_fd = bpf_object__find_map_fd_by_name(obj, "hash_tbl");
	stats_fd = bpf_object__find_map_fd_by_name(obj, "steer_stats");
	if (!prog || map_fd < 0 || stats_fd < 0) {
		fprintf(stderr, "program or maps missing\n");
		return 1;
	}
	prog_fd = bpf_program__fd(prog);
	printf("loaded %s: verifier accepted the program\n", argv[1]);

	tbl = malloc(sizeof(*tbl));
	if (!tbl || afxdp_build_hash_tbl(tbl, key)) {
		fprintf(stderr, "hash table self-check failed\n");
		return 1;
	}
	if (bpf_map_update_elem(map_fd, &zero, tbl, BPF_ANY)) {
		perror("bpf_map_update_elem");
		return 1;
	}

	directed_cases();
	fuzz_cases(20000);

	bpf_map_lookup_elem(stats_fd, &zero, &st);
	if (st.meta_fail) {
		fprintf(stderr, "FAIL: meta_fail=%llu\n",
			(unsigned long long)st.meta_fail);
		n_failed++;
	}

	printf("%lu packets checked, %lu accepted, %lu failures\n",
	       n_checked, n_valid, n_failed);
	bpf_object__close(obj);
	free(tbl);
	return n_failed ? 1 : 0;
}
