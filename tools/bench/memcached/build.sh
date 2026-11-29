#!/bin/sh
# Builds the memcached used in the Caladan paper (shenango/memcached, the
# 2019 port to the Shenango/Caladan runtime) against this Caladan checkout.
#
#   tools/bench/memcached/build.sh [DEST]     # default DEST: ~/apps/memcached
#
# Run on the server node after Caladan itself is built (make, so that
# libruntime.a, libnet.a and libbase.a exist). Needs autoconf, automake,
# libtool and libevent-dev.
#
# The 2019 code needs small fixes for current Caladan and GCC 11, all in
# caladan-current.patch (headers only; no behaviour change), plus:
#   -fcommon      hash.h defines a global in a header (GCC 10+ errors)
#   RUNTIME_LIBS  current libruntime.a also needs libnuma, rdma-core and mlx5;
#                 taken from build/shared.mk so it tracks this checkout

set -eu
here=$(cd "$(dirname "$0")" && pwd)
caladan=$(cd "$here/../../.." && pwd)
dest=${1:-$HOME/apps/memcached}
rev=ad87f9344e15fb2a8a127d89a0703aec4af0f035	# shenango/memcached HEAD

if [ ! -d "$dest/.git" ]; then
	git clone -q https://github.com/shenango/memcached.git "$dest"
fi
cd "$dest"
git checkout -q "$rev"
git checkout -q -- .
git apply "$here/caladan-current.patch"

[ -f Makefile ] || { ./autogen.sh && ./configure --with-shenango="$caladan"; }

runtime_libs=$(make -s -C "$caladan" -f build/shared.mk ROOT_PATH=. \
	print-RUNTIME_LIBS | sed "s/^RUNTIME_LIBS = //; s#\./#$caladan/#g")
libs="$(sed -n 's/^LIBS = //p' Makefile) $runtime_libs"
cflags="$(sed -n 's/^CFLAGS = //p' Makefile) -fcommon"

make clean >/dev/null
make -j"$(nproc)" memcached CFLAGS="$cflags" LIBS="$libs"
ls -l "$dest/memcached"
