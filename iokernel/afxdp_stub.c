/*
 * afxdp_stub.c - disabled backend when CONFIG_AF_XDP is not y
 *
 * The Makefile selects this file instead of afxdp.c. main() rejects the
 * afxdp option in this build, so these entry points do no packet I/O.
 */

#include "afxdp.h"

struct afxdp_cfg afxdp_cfg;

int afxdp_init(void)
{
	return 0;
}

bool afxdp_rx_poll(void)
{
	return false;
}

bool afxdp_tx_poll(void)
{
	return false;
}

void afxdp_log_stats(void)
{
}

bool afxdp_stop_requested(void)
{
	return false;
}

void afxdp_shutdown(void)
{
}

bool afxdp_frame_return(struct proc *p, shmptr_t off)
{
	return false;
}

void afxdp_reclaim_proc_frames(struct proc *p)
{
}
