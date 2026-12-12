/*
 * sw_rss.c - software RSS key for dataplanes without a hardware hash
 *
 * Kept apart from dpdk.c because afxdp_hash.h pulls in Caladan's net headers,
 * which clash with DPDK's and the system's (struct ip_timestamp etc.).
 */

#include "defs.h"
#include "afxdp_hash.h"

void dp_publish_sw_rss_key(void)
{
	afxdp_publish_rss_key(iok_info);
}
