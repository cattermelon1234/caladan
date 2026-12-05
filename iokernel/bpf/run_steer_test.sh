#!/bin/sh
# Builds the bpfhash XDP program and checks it against the iokernel's C
# parser and hash with BPF_PROG_TEST_RUN. Needs clang, libbpf headers and
# library, and root (or CAP_BPF + CAP_NET_ADMIN). No NIC is used.
#
#   iokernel/bpf/run_steer_test.sh            # from the repository root

set -eu
root=$(cd "$(dirname "$0")/../.." && pwd)
out=${TMPDIR:-/tmp}/afxdp_steer_test
mkdir -p "$out"
export PKG_CONFIG_PATH=${PKG_CONFIG_PATH:-}:/usr/local/lib/pkgconfig

cd "$root"
clang -O2 -g -Wall -target bpf -Iinc \
	-I/usr/include/"$(uname -m)"-linux-gnu \
	$(pkg-config --cflags libbpf) \
	-c iokernel/bpf/afxdp_steer.bpf.c -o "$out/afxdp_steer.bpf.o"

${CC:-gcc} -std=gnu11 -O2 -g -Wall -D_GNU_SOURCE -Iinc \
	$(pkg-config --cflags libbpf) \
	iokernel/bpf/steer_test.c -o "$out/steer_test" \
	$(pkg-config --libs libbpf)

if [ "$(id -u)" -eq 0 ]; then
	"$out/steer_test" "$out/afxdp_steer.bpf.o"
else
	sudo "$out/steer_test" "$out/afxdp_steer.bpf.o"
fi
