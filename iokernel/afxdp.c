/*
 * afxdp.c - AF_XDP packet I/O for the iokernel (alternative to DPDK)
 *
 * The UMEM is registered directly on the shared ingress region, so packets
 * land in memory that runtimes can already read. One socket is bound to one
 * NIC queue; libxdp's default XDP program redirects that queue to it.
 *
 * Every UMEM frame is in exactly one state. The ledger catches a frame the
 * kernel returns twice, a runtime returning a frame it doesn't own, and leaks.
 *
 * RX frames (the first AFXDP_NR_RX_FRAMES):
 *   FREE      - on the iokernel's RX free list
 *   KERNEL    - on the Fill or RX ring; the kernel/NIC may write into it
 *   IOKERNEL  - taken off the RX ring, being handled by the dataplane
 *   RUNTIME   - lent to a runtime, returned with TXCMD_NET_COMPLETE
 *
 * TX frames (the last AFXDP_NR_TX_FRAMES):
 *   TX_FREE   - on the iokernel's TX free list
 *   TX_KERNEL - on the TX or Completion ring; the kernel/NIC may read it
 *
 * Transmit copies each runtime packet into a TX frame, because AF_XDP can
 * only send from the UMEM and runtime egress buffers live outside it. The
 * copy lets the runtime's buffer be completed immediately.
 *
 * Only the dataplane thread touches the rings and the ledger.
 *
 * Flow hashing: by default the dataplane parses each packet and computes its
 * Toeplitz hash in software. With the "bpfhash" option, our own XDP program
 * (bpf/afxdp_steer.bpf.c) does both in the kernel and prepends the results
 * to the packet (struct afxdp_meta, stripped before the runtime sees it);
 * libxdp's default program is not loaded in that mode.
 */

#include <errno.h>
#include <inttypes.h>
#include <net/if.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <unistd.h>

#include <linux/if_link.h>
#include <linux/if_xdp.h>
#include <rte_hash.h>
#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <xdp/xsk.h>

#include <base/log.h>
#include <base/time.h>
#include <iokernel/afxdp_meta.h>
#include <iokernel/queue.h>

#include "defs.h"
#include "afxdp.h"
#include "afxdp_hash.h"

struct afxdp_cfg afxdp_cfg;

/* the compiled XDP steering program (afxdp_steer_obj.S) */
extern const char afxdp_steer_obj[], afxdp_steer_obj_end[];

#ifndef SOL_XDP
#define SOL_XDP 283
#endif

#define AFXDP_FILL_BATCH	256U
#define AFXDP_COMP_BATCH	256U

BUILD_ASSERT(AFXDP_UMEM_SIZE <= INGRESS_MBUF_SHM_SIZE);
BUILD_ASSERT(AFXDP_RING_SIZE_MAX <= AFXDP_NR_RX_FRAMES);
BUILD_ASSERT(AFXDP_NR_TX_FRAMES < AFXDP_NR_FRAMES);
/*
 * At most AFXDP_COMP_RING_SIZE TX frames are in flight, so neither the TX
 * ring nor the Completion ring can overflow.
 */
BUILD_ASSERT(AFXDP_COMP_RING_SIZE <= AFXDP_TX_RING_SIZE);
BUILD_ASSERT(AFXDP_COMP_RING_SIZE <= AFXDP_NR_TX_FRAMES);
BUILD_ASSERT(IOKERNEL_TX_BURST_SIZE <= AFXDP_COMP_RING_SIZE);

enum {
	FRAME_FREE = 0,
	FRAME_KERNEL,
	FRAME_IOKERNEL,
	FRAME_RUNTIME,
	FRAME_TX_FREE,
	FRAME_TX_KERNEL,
	FRAME_NR_STATES,
};

static const char *const frame_state_names[] = {
	"free", "kernel", "iokernel", "runtime", "tx free", "tx kernel",
};

struct afxdp_frame {
	struct proc	*owner;		/* set while FRAME_RUNTIME */
	uint8_t		state;
};

struct afxdp_stats {
	uint64_t	rx_packets;
	uint64_t	rx_bytes;
	uint64_t	wakeups;
	uint64_t	wakeup_errors;
	uint64_t	bad_desc;	/* descriptor outside UMEM or its frame */
	uint64_t	ledger_errors;	/* invalid ownership transition */
	uint64_t	bad_returns;	/* runtime returned a frame it didn't own */
	uint64_t	meta_invalid;	/* bpfhash: missing or corrupt metadata */
	uint64_t	hash_mismatch;	/* bpfhash, DEBUG: BPF != software hash */

	uint64_t	tx_packets;	/* submitted to the TX ring */
	uint64_t	tx_bytes;
	uint64_t	tx_completed;	/* reclaimed from the Completion ring */
	uint64_t	tx_wakeups;
	uint64_t	tx_wakeup_errors;
	uint64_t	tx_thread_kicks; /* txthread: kicks made by the TX thread */
	uint64_t	tx_bad_len;	/* runtime packet too short or too long */
	uint64_t	tx_bad_comp;	/* Completion entry not an in-flight frame */
	uint64_t	tx_compl_drops;	/* runtime completion queues were full */
	uint64_t	loopback;	/* delivered to a runtime on this host */
	uint64_t	loopback_drops;	/* no free RX frame for loopback */
};

static struct {
	struct xsk_umem		*umem;
	struct xsk_socket	*xsk;
	struct xsk_ring_prod	fill;
	struct xsk_ring_cons	comp;
	struct xsk_ring_cons	rx;
	struct xsk_ring_prod	tx;
	int			fd;
	void			*base;
	int			ifindex;
	uint32_t		ring_size;	/* Fill and RX ring entries */

	/* bpfhash mode only */
	struct bpf_object	*bpf_obj;
	bool			prog_attached;
	int			steer_stats_fd;

	uint32_t		nr_free;
	uint32_t		free_list[AFXDP_NR_RX_FRAMES];
	uint32_t		tx_nr_free;
	uint32_t		tx_free_list[AFXDP_NR_TX_FRAMES];
	uint32_t		count[FRAME_NR_STATES];
	struct afxdp_frame	frames[AFXDP_NR_FRAMES];

	/* txthread mode only */
	pthread_t		tx_thread;
	bool			tx_thread_running;
	volatile bool		tx_thread_stop;
	uint64_t		tx_thread_kicks;	/* written by the TX thread */
	uint64_t		tx_thread_errors;	/* written by the TX thread */

	struct afxdp_stats	stats;
	struct afxdp_stats	logged;
	uint64_t		next_log_us;
} ax;

static volatile sig_atomic_t stop_requested;

/*
 * Frame ownership ledger
 */

static bool frame_move(uint32_t idx, uint8_t from, uint8_t to)
{
	struct afxdp_frame *f = &ax.frames[idx];

	if (unlikely(f->state != from)) {
		ax.stats.ledger_errors++;
		log_err_ratelimited("afxdp: frame %u is %s, expected %s",
				    idx, frame_state_names[f->state],
				    frame_state_names[from]);
		return false;
	}

	ax.count[from]--;
	ax.count[to]++;
	f->state = to;
	return true;
}

/* returns the TX frame index for a UMEM offset, or false if not one */
static inline bool tx_frame_idx(uint64_t off, uint32_t *idx)
{
	uint64_t i = off / AFXDP_FRAME_SIZE;

	if (unlikely(off % AFXDP_FRAME_SIZE || i < AFXDP_NR_RX_FRAMES ||
		     i >= AFXDP_NR_FRAMES))
		return false;
	*idx = (uint32_t)i;
	return true;
}

/* returns the RX frame index for a UMEM offset, or false if out of range */
static inline bool rx_frame_idx(uint64_t off, uint32_t *idx)
{
	uint64_t i = off / AFXDP_FRAME_SIZE;

	if (unlikely(i >= AFXDP_NR_RX_FRAMES))
		return false;
	*idx = (uint32_t)i;
	return true;
}

/* gives a frame the iokernel holds back to the free list */
static void frame_recycle(uint32_t idx)
{
	if (frame_move(idx, FRAME_IOKERNEL, FRAME_FREE))
		ax.free_list[ax.nr_free++] = idx;
}

bool afxdp_frame_return(struct proc *p, shmptr_t off)
{
	uint32_t idx;

	if (unlikely(!rx_frame_idx(off, &idx) ||
		     ax.frames[idx].state != FRAME_RUNTIME ||
		     ax.frames[idx].owner != p)) {
		ax.stats.bad_returns++;
		return false;
	}

	ax.frames[idx].owner = NULL;
	frame_move(idx, FRAME_RUNTIME, FRAME_FREE);
	ax.free_list[ax.nr_free++] = idx;
	return true;
}

void afxdp_reclaim_proc_frames(struct proc *p)
{
	uint32_t idx, n = 0;

	for (idx = 0; idx < AFXDP_NR_RX_FRAMES; idx++) {
		if (ax.frames[idx].state != FRAME_RUNTIME ||
		    ax.frames[idx].owner != p)
			continue;
		ax.frames[idx].owner = NULL;
		frame_move(idx, FRAME_RUNTIME, FRAME_FREE);
		ax.free_list[ax.nr_free++] = idx;
		n++;
	}

	if (n)
		log_info("afxdp: reclaimed %u frames from exiting runtime", n);
}

/*
 * Ring handling
 */

static void kick_rx(void)
{
	ax.stats.wakeups++;
	/* these are expected transient results per the kernel docs */
	if (recvfrom(ax.fd, NULL, 0, MSG_DONTWAIT, NULL, NULL) < 0 &&
	    errno != EBUSY && errno != EAGAIN && errno != ENOBUFS &&
	    errno != ENETDOWN)
		ax.stats.wakeup_errors++;
}

/*
 * Moves free frames onto the Fill ring. Every frame on the Fill ring is in
 * the KERNEL state, so the ring has at least (size - KERNEL count) free slots
 * and the reservation below cannot fail.
 */
static void fill_refill(void)
{
	uint32_t n, i, pos, idx;

	n = MIN(ax.nr_free, ax.ring_size - ax.count[FRAME_KERNEL]);
	n = MIN(n, AFXDP_FILL_BATCH);
	if (!n)
		return;

	if (unlikely(xsk_ring_prod__reserve(&ax.fill, n, &pos) != n)) {
		log_warn_ratelimited("afxdp: unexpected Fill ring reservation failure");
		return;
	}

	for (i = 0; i < n; i++) {
		idx = ax.free_list[--ax.nr_free];
		WARN_ON(!frame_move(idx, FRAME_FREE, FRAME_KERNEL));
		*xsk_ring_prod__fill_addr(&ax.fill, pos + i) =
			(uint64_t)idx * AFXDP_FRAME_SIZE;
	}
	xsk_ring_prod__submit(&ax.fill, n);
}

/*
 * Lends a received frame to the runtime that owns @dst_ip. Returns true if
 * the frame was lent (it comes back through afxdp_frame_return()), or false
 * if the caller should recycle it now.
 *
 * The runtime reads the packet from shared UMEM and returns its offset after
 * copying it. Keep the frame out of the Fill ring until that completion.
 */
static bool rx_deliver(uint32_t idx, uint64_t off, uint32_t len,
		       uint32_t dst_ip, uint32_t hash)
{
	struct proc *p;
	union rxq_cmd cmd = {0};

	if (unlikely(rte_hash_lookup_data(dp.ip_to_proc, &dst_ip,
					 (void **)&p) < 0 ||
		     p->kill || p->has_directpath))
		return false;

	cmd.rxcmd = RX_NET_RECV;
	cmd.len = len;
	cmd.csum_type = CHECKSUM_TYPE_NEEDED;
	p->rx_pkts++;	/* arrivals, including ones the RXQ can't take */

	/* Only this dataplane thread handles ownership and completions. */
	if (unlikely(!frame_move(idx, FRAME_IOKERNEL, FRAME_RUNTIME)))
		return false;
	ax.frames[idx].owner = p;
	if (unlikely(!rx_send_to_runtime(p, hash, cmd.lrpc_cmd, off))) {
		ax.frames[idx].owner = NULL;
		frame_move(idx, FRAME_RUNTIME, FRAME_IOKERNEL);
		return false;
	}
	return true;
}

/*
 * Handles one received packet by parsing and hashing it in software. Used
 * for every packet by default, and for loopback packets in bpfhash mode
 * (they never pass through the XDP program).
 */
static bool rx_one(uint32_t idx, uint64_t off, const void *data, uint32_t len)
{
	struct afxdp_packet packet;
	uint32_t hash;

	ax.stats.rx_packets++;
	ax.stats.rx_bytes += len;

	if (unlikely(!afxdp_validate_headers(data, len, &packet)))
		return false;

	hash = afxdp_flow_hash(iok_info->rss_key, data, packet.hash_len);
	return rx_deliver(idx, off, len, packet.dst_ip, hash);
}

/*
 * Handles one received packet in bpfhash mode: the XDP program already
 * validated it and computed its hash, and put them in a struct afxdp_meta
 * at the start of the descriptor, ahead of the Ethernet header. The runtime
 * is given only the packet after it.
 */
static bool rx_one_meta(uint32_t idx, uint64_t off, const void *data,
			uint32_t len)
{
	struct afxdp_meta meta;

	ax.stats.rx_packets++;

	if (unlikely(len < sizeof(meta))) {
		ax.stats.meta_invalid++;
		return false;
	}
	memcpy(&meta, data, sizeof(meta));
	if (unlikely(meta.magic != AFXDP_META_MAGIC)) {
		ax.stats.meta_invalid++;
		log_err_ratelimited("afxdp: RX frame %u has no XDP metadata", idx);
		return false;
	}

	/* the frame is still found from any offset inside it (rx_frame_idx) */
	data = (const char *)data + sizeof(meta);
	off += sizeof(meta);
	len -= sizeof(meta);
	ax.stats.rx_bytes += len;

	if (unlikely(!meta.valid || !len))
		return false;

#ifdef DEBUG
	{
		struct afxdp_packet packet;
		uint32_t hash;

		if (!afxdp_validate_headers(data, len, &packet)) {
			ax.stats.hash_mismatch++;
			log_err_ratelimited("afxdp: XDP accepted a packet the "
					    "software checks reject");
		} else {
			hash = afxdp_flow_hash(iok_info->rss_key, data,
					       packet.hash_len);
			if (hash != meta.hash || packet.dst_ip != meta.dst_ip) {
				ax.stats.hash_mismatch++;
				log_err_ratelimited("afxdp: XDP hash %#x dst %#x, "
						    "software hash %#x dst %#x",
						    meta.hash, meta.dst_ip, hash,
						    packet.dst_ip);
			}
		}
	}
#endif

	return rx_deliver(idx, off, len, meta.dst_ip, meta.hash);
}

bool afxdp_rx_poll(void)
{
	const struct xdp_desc *desc;
	uint32_t pos, n, i, idx, len;
	uint64_t off;
	const void *data;
	bool delivered;

	n = xsk_ring_cons__peek(&ax.rx, IOKERNEL_RX_BURST_SIZE, &pos);

	for (i = 0; i < n; i++) {
		desc = xsk_ring_cons__rx_desc(&ax.rx, pos + i);
		off = desc->addr;
		len = desc->len;

		if (unlikely(!rx_frame_idx(off, &idx))) {
			/* not one of ours; nothing safe to recycle */
			ax.stats.bad_desc++;
			log_err_ratelimited("afxdp: RX descriptor %#" PRIx64
					    " is outside UMEM", off);
			continue;
		}

		/* a frame the kernel didn't own is left alone (ledger error) */
		if (unlikely(!frame_move(idx, FRAME_KERNEL, FRAME_IOKERNEL)))
			continue;

		if (unlikely(!len || off % AFXDP_FRAME_SIZE + len >
			     AFXDP_FRAME_SIZE)) {
			ax.stats.bad_desc++;
			frame_recycle(idx);
			continue;
		}

		data = xsk_umem__get_data(ax.base, off);
		delivered = afxdp_cfg.bpf_hash ?
			rx_one_meta(idx, off, data, len) :
			rx_one(idx, off, data, len);
		if (!delivered)
			frame_recycle(idx);
	}

	if (n)
		xsk_ring_cons__release(&ax.rx, n);

	fill_refill();
	if (!n && xsk_ring_prod__needs_wakeup(&ax.fill))
		kick_rx();

	STAT_INC(RX_PULLED, n);
	return n > 0;
}

/*
 * Transmit
 */

/*
 * TX descriptors submitted to the ring that the kernel hasn't read yet.
 * Safe from the TX thread too: it only reads the two shared indices.
 */
static inline uint32_t tx_unconsumed(void)
{
	return __atomic_load_n(ax.tx.producer, __ATOMIC_ACQUIRE) -
	       __atomic_load_n(ax.tx.consumer, __ATOMIC_ACQUIRE);
}

static inline bool tx_kick_errno_ok(int err)
{
	/* these are expected transient results per the kernel docs */
	return err == EBUSY || err == EAGAIN || err == ENOBUFS ||
	       err == ENETDOWN;
}

/* the kernel only sends TX ring entries when asked (XDP_USE_NEED_WAKEUP) */
static void kick_tx(void)
{
	ax.stats.tx_wakeups++;
	if (sendto(ax.fd, NULL, 0, MSG_DONTWAIT, NULL, 0) < 0 &&
	    !tx_kick_errno_ok(errno))
		ax.stats.tx_wakeup_errors++;
}

/*
 * txthread mode: a thread on its own CPU makes the TX kicks, so the kernel's
 * send work (in copy mode, skb allocation and the driver's xmit for every
 * packet) runs there instead of on the dataplane core. It busy-polls the TX
 * ring indices and never touches the frame ledger or the other rings.
 */
static void *tx_thread_main(void *arg)
{
	while (!ax.tx_thread_stop) {
		if (!tx_unconsumed() || !xsk_ring_prod__needs_wakeup(&ax.tx)) {
			cpu_relax();
			continue;
		}
		ax.tx_thread_kicks++;
		if (sendto(ax.fd, NULL, 0, MSG_DONTWAIT, NULL, 0) < 0 &&
		    !tx_kick_errno_ok(errno))
			ax.tx_thread_errors++;
	}
	return NULL;
}

static int start_tx_thread(void)
{
	cpu_set_t set;
	int ret;

	if (afxdp_cfg.tx_thread_cpu < 0)
		return 0;

	ret = pthread_create(&ax.tx_thread, NULL, tx_thread_main, NULL);
	if (ret) {
		log_err("afxdp: failed to create the TX thread: %s",
			strerror(ret));
		return -ret;
	}
	ax.tx_thread_running = true;

	CPU_ZERO(&set);
	CPU_SET(afxdp_cfg.tx_thread_cpu, &set);
	ret = pthread_setaffinity_np(ax.tx_thread, sizeof(set), &set);
	if (ret) {
		log_err("afxdp: failed to pin the TX thread to CPU %d: %s",
			afxdp_cfg.tx_thread_cpu, strerror(ret));
		return -ret;
	}
	pthread_setname_np(ax.tx_thread, "afxdp-tx");
	return 0;
}

static void stop_tx_thread(void)
{
	if (!ax.tx_thread_running)
		return;
	ax.tx_thread_stop = true;
	pthread_join(ax.tx_thread, NULL);
	ax.tx_thread_running = false;
}

/* moves frames the NIC has finished sending back to the TX free list */
static uint32_t tx_reclaim(void)
{
	uint32_t pos, n, i, idx;
	uint64_t off;

	n = xsk_ring_cons__peek(&ax.comp, AFXDP_COMP_BATCH, &pos);
	for (i = 0; i < n; i++) {
		off = *xsk_ring_cons__comp_addr(&ax.comp, pos + i);
		if (unlikely(!tx_frame_idx(off, &idx))) {
			ax.stats.tx_bad_comp++;
			log_err_ratelimited("afxdp: Completion entry %#" PRIx64
					    " is not a TX frame", off);
			continue;
		}
		if (unlikely(!frame_move(idx, FRAME_TX_KERNEL, FRAME_TX_FREE))) {
			ax.stats.tx_bad_comp++;
			continue;
		}
		ax.tx_free_list[ax.tx_nr_free++] = idx;
	}

	if (n)
		xsk_ring_cons__release(&ax.comp, n);
	ax.stats.tx_completed += n;
	return n;
}

/*
 * Delivers a packet from one runtime to another on this host. The NIC would
 * not send it back to us, so copy it into a free RX frame and take the normal
 * receive path, which validates it and routes it by destination IP.
 */
static void tx_loopback(const void *data, uint32_t len)
{
	uint32_t idx;
	uint64_t off;

	if (unlikely(!ax.nr_free)) {
		ax.stats.loopback_drops++;
		return;
	}

	idx = ax.free_list[--ax.nr_free];
	if (unlikely(!frame_move(idx, FRAME_FREE, FRAME_IOKERNEL)))
		return;

	off = (uint64_t)idx * AFXDP_FRAME_SIZE;
	memcpy(xsk_umem__get_data(ax.base, off), data, len);
	ax.stats.loopback++;

	if (!rx_one(idx, off, xsk_umem__get_data(ax.base, off), len))
		frame_recycle(idx);
}

/*
 * Handles one packet from a runtime: copies it into a TX frame (and/or loops
 * it back to a local runtime), then completes the runtime's buffer. The
 * caller guarantees a free TX frame. Returns false if the runtime was
 * removed for passing a bad buffer.
 */
static bool tx_one(struct thread *t, union txpkt_xmit_cmd cmd,
		   unsigned long payload, struct xdp_desc *descs, uint32_t *n_desc)
{
	struct proc *p = t->p;
	shmptr_t shm = ptr_from_txpkt_payload(payload);
	const void *buf;
	bool to_wire = true;
	uint32_t idx;
	uint64_t off;

	assert(cmd.txcmd == TXPKT_NET_XMIT);

	buf = shmptr_to_ptr(&p->region, shm, cmd.len);
	if (unlikely(!buf)) {
		log_warn("afxdp: bad tx packet pointer");
		p->dataplane_error = true;
		dp_clients_remove_client(p);
		return false;
	}

	if (unlikely(cmd.len < sizeof(struct eth_hdr) ||
		     cmd.len > AFXDP_FRAME_SIZE)) {
		ax.stats.tx_bad_len++;
		log_warn_ratelimited("afxdp: dropping %u-byte TX packet",
				     (unsigned int)cmd.len);
		goto complete;
	}

	/* same policy as the DPDK path (tx_burst()) */
	if (dp.loopback_en &&
	    (cmd.olflags & (TXFLAG_LOCAL | TXFLAG_BROADCAST))) {
		tx_loopback(buf, cmd.len);
		to_wire = (cmd.olflags & TXFLAG_BROADCAST) != 0;
	}

	if (to_wire) {
		idx = ax.tx_free_list[--ax.tx_nr_free];
		WARN_ON(!frame_move(idx, FRAME_TX_FREE, FRAME_TX_KERNEL));
		off = (uint64_t)idx * AFXDP_FRAME_SIZE;
		memcpy(xsk_umem__get_data(ax.base, off), buf, cmd.len);

		descs[*n_desc].addr = off;
		descs[*n_desc].len = cmd.len;
		descs[*n_desc].options = 0;
		(*n_desc)++;
	}

complete:
	/* the bytes are copied, so the runtime can reuse its buffer now */
	if (likely(!p->kill) &&
	    unlikely(!tx_send_completion_data(p, t, shm)))
		ax.stats.tx_compl_drops++;
	return true;
}

/* puts copied packets on the TX ring */
static void tx_submit(const struct xdp_desc *descs, uint32_t n)
{
	uint32_t pos, i, idx;

	if (!n)
		return;

	/* in-flight frames are capped at the ring size; this can't fail */
	if (unlikely(xsk_ring_prod__reserve(&ax.tx, n, &pos) != n)) {
		log_warn_ratelimited("afxdp: unexpected TX ring reservation failure");
		for (i = 0; i < n; i++) {
			idx = descs[i].addr / AFXDP_FRAME_SIZE;
			if (frame_move(idx, FRAME_TX_KERNEL, FRAME_TX_FREE))
				ax.tx_free_list[ax.tx_nr_free++] = idx;
		}
		return;
	}

	for (i = 0; i < n; i++) {
		*xsk_ring_prod__tx_desc(&ax.tx, pos + i) = descs[i];
		ax.stats.tx_bytes += descs[i].len;
	}
	xsk_ring_prod__submit(&ax.tx, n);
	ax.stats.tx_packets += n;
}

bool afxdp_tx_poll(void)
{
	static unsigned int pos;
	struct xdp_desc descs[IOKERNEL_TX_BURST_SIZE];
	union txpkt_xmit_cmd cmd;
	unsigned long payload;
	uint32_t budget, n_desc = 0, n_pulled = 0, i;
	struct thread *t;
	bool work_done;

	work_done = tx_reclaim() > 0;

	budget = MIN(IOKERNEL_TX_BURST_SIZE, ax.tx_nr_free);
	budget = MIN(budget, AFXDP_COMP_RING_SIZE - ax.count[FRAME_TX_KERNEL]);

	/* poll each kthread in turn, like tx_burst() */
	for (i = 0; i < nrts && n_pulled < budget; i++) {
		if (++pos >= nrts)
			pos = 0;
		t = ts[pos];

		while (n_pulled < budget) {
			if (!lrpc_recv(&t->txpktq, &cmd.lrpc_cmd, &payload))
				break;
			n_pulled++;
			if (!tx_one(t, cmd, payload, descs, &n_desc))
				break;	/* t's runtime was removed */
		}
	}
	STAT_INC(TX_PULLED, n_pulled);

	tx_submit(descs, n_desc);

	/*
	 * Kick while the kernel has unread TX descriptors, not only after a
	 * submit: copy mode sends a limited batch per syscall and leaves the
	 * rest queued. Frames that were sent but not yet completed don't need
	 * a kick, and in copy mode needs_wakeup is always set, so kicking on
	 * them would make a futile syscall on every loop iteration.
	 */
	if (!ax.tx_thread_running && tx_unconsumed() &&
	    xsk_ring_prod__needs_wakeup(&ax.tx))
		kick_tx();

	return work_done || n_pulled > 0;
}

/*
 * Statistics
 */

static void log_counts(const char *prefix)
{
	struct xdp_statistics ks = {0};
	socklen_t len = sizeof(ks);

	if (getsockopt(ax.fd, SOL_XDP, XDP_STATISTICS, &ks, &len))
		memset(&ks, 0, sizeof(ks));

	log_info("afxdp: %s rx=%" PRIu64 " bytes=%" PRIu64
		 " frames free=%u kernel=%u iokernel=%u runtime=%u"
		 " | wakeups=%" PRIu64 " bad_desc=%" PRIu64
		 " ledger_errors=%" PRIu64 " bad_returns=%" PRIu64
		 " | kernel rx_dropped=%" PRIu64 " rx_ring_full=%" PRIu64
		 " fill_empty=%" PRIu64,
		 prefix, ax.stats.rx_packets, ax.stats.rx_bytes,
		 ax.count[FRAME_FREE], ax.count[FRAME_KERNEL],
		 ax.count[FRAME_IOKERNEL], ax.count[FRAME_RUNTIME],
		 ax.stats.wakeups, ax.stats.bad_desc, ax.stats.ledger_errors,
		 ax.stats.bad_returns, (uint64_t)ks.rx_dropped,
		 (uint64_t)ks.rx_ring_full,
		 (uint64_t)ks.rx_fill_ring_empty_descs);
	log_info("afxdp: %s tx=%" PRIu64 " bytes=%" PRIu64
		 " completed=%" PRIu64 " frames tx_free=%u tx_kernel=%u"
		 " | tx_wakeups=%" PRIu64 " tx_wakeup_errors=%" PRIu64
		 " bad_len=%" PRIu64 " bad_comp=%" PRIu64
		 " compl_drops=%" PRIu64 " loopback=%" PRIu64
		 " loopback_drops=%" PRIu64
		 " txthread_kicks=%" PRIu64 " txthread_errors=%" PRIu64
		 " | kernel tx_invalid=%" PRIu64 " tx_ring_empty=%" PRIu64,
		 prefix, ax.stats.tx_packets, ax.stats.tx_bytes,
		 ax.stats.tx_completed, ax.count[FRAME_TX_FREE],
		 ax.count[FRAME_TX_KERNEL], ax.stats.tx_wakeups,
		 ax.stats.tx_wakeup_errors, ax.stats.tx_bad_len,
		 ax.stats.tx_bad_comp, ax.stats.tx_compl_drops,
		 ax.stats.loopback, ax.stats.loopback_drops,
		 ax.tx_thread_kicks, ax.tx_thread_errors,
		 (uint64_t)ks.tx_invalid_descs,
		 (uint64_t)ks.tx_ring_empty_descs);

	if (afxdp_cfg.bpf_hash) {
		struct afxdp_steer_stats bs = {0};
		uint32_t key = 0;

		if (ax.steer_stats_fd >= 0)
			bpf_map_lookup_elem(ax.steer_stats_fd, &key, &bs);
		log_info("afxdp: %s bpfhash meta_invalid=%" PRIu64
			 " hash_mismatch=%" PRIu64
			 " | xdp meta_fail=%" PRIu64, prefix,
			 ax.stats.meta_invalid, ax.stats.hash_mismatch,
			 (uint64_t)bs.meta_fail);
	}
}

/* logs once a second while counters are changing */
void afxdp_log_stats(void)
{
	uint64_t now = microtime();

	if (now < ax.next_log_us)
		return;
	ax.next_log_us = now + ONE_SECOND;
	ax.stats.tx_thread_kicks = ax.tx_thread_kicks;

	if (!memcmp(&ax.stats, &ax.logged, sizeof(ax.stats)))
		return;
	ax.logged = ax.stats;
	log_counts("");
}

/*
 * Setup and teardown
 */

static void afxdp_signal_handler(int sig)
{
	/* a second signal means shutdown is stuck; exit immediately */
	if (stop_requested)
		_exit(1);
	stop_requested = 1;
}

bool afxdp_stop_requested(void)
{
	return stop_requested;
}

static void afxdp_teardown(void)
{
	int ret;

	/* the TX thread uses the socket */
	stop_tx_thread();

	/* bpfhash: detach our program; libxdp only manages its own */
	if (ax.prog_attached) {
		ret = bpf_xdp_detach(ax.ifindex, XDP_FLAGS_DRV_MODE, NULL);
		if (ret)
			log_err("afxdp: failed to detach XDP program: %s",
				strerror(-ret));
		ax.prog_attached = false;
	}
	if (ax.bpf_obj) {
		bpf_object__close(ax.bpf_obj);
		ax.bpf_obj = NULL;
		ax.steer_stats_fd = -1;
	}

	/*
	 * Deleting the socket removes it from the XSKMAP and, by default,
	 * detaches the XDP program libxdp loaded for it. It must go before the
	 * UMEM.
	 */
	if (ax.xsk) {
		xsk_socket__delete(ax.xsk);
		ax.xsk = NULL;
	}
	if (ax.umem) {
		ret = xsk_umem__delete(ax.umem);
		if (ret)
			log_err("afxdp: failed to delete UMEM: %s", strerror(-ret));
		ax.umem = NULL;
	}
}

void afxdp_shutdown(void)
{
	log_info("afxdp: shutting down");
	log_counts("final");
	afxdp_teardown();
}

static int verify_mode(void)
{
	struct xdp_options opts = {0};
	socklen_t len = sizeof(opts);
	bool zero_copy;

	if (getsockopt(ax.fd, SOL_XDP, XDP_OPTIONS, &opts, &len))
		return -errno;
	if (len != sizeof(opts))
		return -EIO;

	zero_copy = (opts.flags & XDP_OPTIONS_ZEROCOPY) != 0;
	if (zero_copy != afxdp_cfg.zero_copy) {
		log_err("afxdp: socket is in %s mode, %s was requested",
			zero_copy ? "zero-copy" : "copy",
			afxdp_cfg.zero_copy ? "zero-copy" : "copy");
		return -EIO;
	}
	return 0;
}

static void init_frames(void)
{
	uint32_t idx;

	memset(ax.count, 0, sizeof(ax.count));

	/* push in reverse so the lowest frames are handed out first */
	ax.nr_free = 0;
	for (idx = AFXDP_NR_RX_FRAMES; idx-- > 0;) {
		ax.frames[idx].state = FRAME_FREE;
		ax.frames[idx].owner = NULL;
		ax.free_list[ax.nr_free++] = idx;
	}
	ax.count[FRAME_FREE] = AFXDP_NR_RX_FRAMES;

	ax.tx_nr_free = 0;
	for (idx = AFXDP_NR_FRAMES; idx-- > AFXDP_NR_RX_FRAMES;) {
		ax.frames[idx].state = FRAME_TX_FREE;
		ax.frames[idx].owner = NULL;
		ax.tx_free_list[ax.tx_nr_free++] = idx;
	}
	ax.count[FRAME_TX_FREE] = AFXDP_NR_TX_FRAMES;
}

/*
 * bpfhash: loads the embedded XDP program, fills its hash table, attaches it
 * in native mode, and points its XSKMAP entry at our socket. Packets that
 * arrive before the XSKMAP update simply go to the kernel stack.
 */
static int load_steer_prog(void)
{
	struct afxdp_hash_tbl *tbl;
	struct bpf_program *prog;
	uint32_t key = 0;
	int ret, map_fd;

	ax.bpf_obj = bpf_object__open_mem(afxdp_steer_obj,
					  afxdp_steer_obj_end - afxdp_steer_obj,
					  NULL);
	if (!ax.bpf_obj) {
		ret = -errno;
		log_err("afxdp: failed to open XDP program: %s", strerror(-ret));
		return ret;
	}

	ret = bpf_object__load(ax.bpf_obj);
	if (ret) {
		log_err("afxdp: failed to load XDP program (verifier log above): %s",
			strerror(-ret));
		return ret;
	}

	prog = bpf_object__find_program_by_name(ax.bpf_obj, "afxdp_steer");
	map_fd = bpf_object__find_map_fd_by_name(ax.bpf_obj, "hash_tbl");
	ax.steer_stats_fd = bpf_object__find_map_fd_by_name(ax.bpf_obj,
							    "steer_stats");
	if (!prog || map_fd < 0 || ax.steer_stats_fd < 0) {
		log_err("afxdp: XDP program is missing its program or maps");
		return -ENOENT;
	}

	tbl = malloc(sizeof(*tbl));
	if (!tbl)
		return -ENOMEM;
	ret = afxdp_build_hash_tbl(tbl, iok_info->rss_key);
	if (ret)
		log_err("afxdp: hash table self-check failed");
	else if (bpf_map_update_elem(map_fd, &key, tbl, BPF_ANY))
		ret = -errno;
	free(tbl);
	if (ret) {
		log_err("afxdp: failed to set up the XDP hash table: %s",
			strerror(-ret));
		return ret;
	}

	ret = bpf_xdp_attach(ax.ifindex, bpf_program__fd(prog),
			     XDP_FLAGS_DRV_MODE | XDP_FLAGS_UPDATE_IF_NOEXIST,
			     NULL);
	if (ret) {
		log_err("afxdp: failed to attach XDP program to %s: %s "
			"(is another XDP program attached?)", afxdp_cfg.ifname,
			strerror(-ret));
		return ret;
	}
	ax.prog_attached = true;

	map_fd = bpf_object__find_map_fd_by_name(ax.bpf_obj, "xsks_map");
	if (map_fd < 0) {
		log_err("afxdp: XDP program has no xsks_map");
		return -ENOENT;
	}
	ret = xsk_socket__update_xskmap(ax.xsk, map_fd);
	if (ret) {
		log_err("afxdp: failed to add the socket to the XSKMAP: %s",
			strerror(-ret));
		return ret;
	}
	return 0;
}

static int setup_socket(void)
{
	const struct xsk_umem_config ucfg = {
		.fill_size = ax.ring_size,
		.comp_size = AFXDP_COMP_RING_SIZE,
		.frame_size = AFXDP_FRAME_SIZE,
		.frame_headroom = 0,
		.flags = 0,
	};
	const struct xsk_socket_config scfg = {
		.rx_size = ax.ring_size,
		.tx_size = AFXDP_TX_RING_SIZE,
		/*
		 * By default libxdp attaches its redirect program for us. With
		 * bpfhash, load_steer_prog() attaches ours instead.
		 */
		.libxdp_flags = afxdp_cfg.bpf_hash ?
			XSK_LIBXDP_FLAGS__INHIBIT_PROG_LOAD : 0,
		/* native (driver) mode only; no fallback to generic XDP */
		.xdp_flags = XDP_FLAGS_DRV_MODE,
		.bind_flags = XDP_USE_NEED_WAKEUP |
			(afxdp_cfg.zero_copy ? XDP_ZEROCOPY : XDP_COPY),
	};
	const struct rlimit unlimited = {RLIM_INFINITY, RLIM_INFINITY};
	int ret;

	/* older kernels charge UMEM against this limit */
	if (setrlimit(RLIMIT_MEMLOCK, &unlimited))
		log_warn("afxdp: could not raise RLIMIT_MEMLOCK: %s",
			 strerror(errno));

	ret = xsk_umem__create(&ax.umem, ax.base, AFXDP_UMEM_SIZE, &ax.fill,
			       &ax.comp, &ucfg);
	if (ret) {
		log_err("afxdp: failed to register the ingress region as UMEM: %s",
			strerror(-ret));
		return ret;
	}

	ret = xsk_socket__create(&ax.xsk, afxdp_cfg.ifname, afxdp_cfg.queue_id,
				 ax.umem, &ax.rx, &ax.tx, &scfg);
	if (ret) {
		log_err("afxdp: failed to create socket on %s queue %u: %s",
			afxdp_cfg.ifname, afxdp_cfg.queue_id, strerror(-ret));
		log_err("afxdp: check the queue exists (mlx5 zero-copy uses "
			"num_channels + channel), the MTU fits a %u-byte frame, "
			"and no other XDP program is attached "
			"(ip link set dev %s xdp off)", AFXDP_FRAME_SIZE,
			afxdp_cfg.ifname);
		return ret;
	}
	ax.fd = xsk_socket__fd(ax.xsk);

	ret = verify_mode();
	if (ret)
		return ret;

	return afxdp_cfg.bpf_hash ? load_steer_prog() : 0;
}

/*
 * Runtimes take their MAC address from iok_info. Like the DPDK path
 * (dpdk_port_init()), give them the NIC's, so the NIC's unicast filter
 * accepts their traffic without promiscuous mode.
 */
static int publish_host_mac(void)
{
	struct ifreq ifr = {0};
	const uint8_t *m;
	int fd, ret = 0;

	fd = socket(AF_INET, SOCK_DGRAM, 0);
	if (fd < 0)
		return -errno;
	strncpy(ifr.ifr_name, afxdp_cfg.ifname, IFNAMSIZ - 1);
	if (ioctl(fd, SIOCGIFHWADDR, &ifr) < 0)
		ret = -errno;
	close(fd);
	if (ret) {
		log_err("afxdp: can't read the MAC address of %s: %s",
			afxdp_cfg.ifname, strerror(-ret));
		return ret;
	}

	BUILD_ASSERT(sizeof(iok_info->host_mac) <= sizeof(ifr.ifr_hwaddr.sa_data));
	memcpy(&iok_info->host_mac, ifr.ifr_hwaddr.sa_data,
	       sizeof(iok_info->host_mac));
	m = (const uint8_t *)ifr.ifr_hwaddr.sa_data;
	log_info("afxdp: runtime MAC %02x:%02x:%02x:%02x:%02x:%02x (from %s)",
		 m[0], m[1], m[2], m[3], m[4], m[5], afxdp_cfg.ifname);
	return 0;
}

int afxdp_init(void)
{
	struct sigaction sa = {0};
	int ret;

	if (!cfg.af_xdp)
		return 0;

	ax.steer_stats_fd = -1;
	ax.ring_size = afxdp_cfg.ring_size ? afxdp_cfg.ring_size :
		       AFXDP_RING_SIZE_DEFAULT;
	ax.ifindex = if_nametoindex(afxdp_cfg.ifname);
	if (!ax.ifindex) {
		log_err("afxdp: no interface named %s", afxdp_cfg.ifname);
		return -ENODEV;
	}

	ret = publish_host_mac();
	if (ret)
		return ret;

	/*
	 * Software flow hash key; runtimes read it when they attach, and
	 * bpfhash builds the XDP program's table from it.
	 */
	afxdp_publish_rss_key(iok_info);

	/* the UMEM is the start of the shared ingress region (control_init) */
	ax.base = dp.ingress_mbuf_region.base;
	if (!ax.base) {
		log_err("afxdp: ingress region is not mapped");
		return -EINVAL;
	}
	dp.ingress_mbuf_region.len = AFXDP_UMEM_SIZE;

	init_frames();

	ret = setup_socket();
	if (ret) {
		afxdp_teardown();
		return ret;
	}

	/* hand the kernel its first batch of receive frames */
	while (ax.count[FRAME_KERNEL] < ax.ring_size)
		fill_refill();

	ret = start_tx_thread();
	if (ret) {
		afxdp_teardown();
		return ret;
	}

	/* there is no NIC checksum offload; runtimes compute checksums */
	cfg.tx_offloads_disabled = iok_info->no_tx_offloads = true;

	/* the NIC won't hairpin, so afxdp_tx_poll() loops local packets back */
	cfg.allow_loopback = true;

	dp.dataplane_mode = IOK_NET_MODE_AF_XDP;

	/* shut down cleanly so the XDP program is detached */
	sa.sa_handler = afxdp_signal_handler;
	sigemptyset(&sa.sa_mask);
	sigaction(SIGINT, &sa, NULL);
	sigaction(SIGTERM, &sa, NULL);

	log_info("afxdp: %s queue %u, %s mode, UMEM %zu MiB (%u RX + %u TX "
		 "frames of %u bytes), Fill/RX rings %u, TX/Completion rings %u/%u",
		 afxdp_cfg.ifname, afxdp_cfg.queue_id,
		 afxdp_cfg.zero_copy ? "zero-copy" : "copy",
		 AFXDP_UMEM_SIZE >> 20, AFXDP_NR_RX_FRAMES, AFXDP_NR_TX_FRAMES,
		 AFXDP_FRAME_SIZE, ax.ring_size, AFXDP_TX_RING_SIZE,
		 AFXDP_COMP_RING_SIZE);
	if (ax.tx_thread_running)
		log_info("afxdp: TX kicks on a thread on CPU %d",
			 afxdp_cfg.tx_thread_cpu);
	log_info("afxdp: flow hash: %s", afxdp_cfg.bpf_hash ?
		 "bpf (parsed and hashed by the XDP program)" : "software");
	return 0;
}
