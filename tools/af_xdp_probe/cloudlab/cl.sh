#!/bin/sh
# Thin wrapper for working with the CloudLab nodes in hosts.env.
#
#   cl.sh run NODE CMD...     run a command on NODE (node0, node1, ... or a hostname)
#   cl.sh ssh NODE            interactive shell
#   cl.sh sync NODE           copy the repo's source (uncommitted edits too) onto
#                             the node's checkout; keeps its builds and build/config.
#                             On a fresh node it first starts the checkout from
#                             public upstream Caladan, so no clone is needed
#   cl.sh iface NODE          print the interface holding the node's experiment IP
#   cl.sh info NODE           kernel, NIC, driver, queues, libxdp availability
#   cl.sh deps NODE           install distro prerequisites (libxdp itself: see
#                             install_libxdp.sh; jammy has no libxdp-dev)
#   cl.sh client NODE         install traffic-generation tools on a client node
#   cl.sh build NODE          sync, then make the probe and run its tests

set -eu
here=$(cd "$(dirname "$0")" && pwd)
env_file=$here/hosts.env
[ -f "$env_file" ] || { echo "Copy $here/hosts.env.example to hosts.env and fill it in." >&2; exit 1; }
. "$env_file"

# nodeN -> $NODEN / $NODEN_IP from hosts.env; anything else is a hostname
resolve() {
	case "$1" in
	node[0-9]*) eval "echo \"\${$(echo "$1" | tr a-z A-Z):?$1 is not set in hosts.env}\"" ;;
	*) echo "$1" ;;
	esac
}
node_ip() {
	case "$1" in
	node[0-9]*) eval "echo \"\${$(echo "$1" | tr a-z A-Z)_IP:-}\"" ;;
	*) echo "" ;;
	esac
}

SSH="ssh -i $SSH_KEY -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30"

cmd=${1:?usage: cl.sh run|ssh|sync|iface|info|deps|build NODE [CMD...]}
node=${2:?missing NODE}
host=$(resolve "$node")
shift 2

case "$cmd" in
run)
	exec $SSH "$SSH_USER@$host" "$@"
	;;
ssh)
	exec $SSH "$SSH_USER@$host"
	;;
sync)
	# Copies the whole repository's source onto the node's checkout: every
	# tracked file plus new files that aren't gitignored, as they are on
	# disk (uncommitted edits included). tar over ssh rather than rsync:
	# macOS ships openrsync, which cannot talk to the Ubuntu rsync.
	#
	# Files are overlaid, never deleted, so the node keeps its built
	# submodules (dpdk, rdma-core, ...) and build outputs. Not copied:
	#   - submodules (built on the node; local copies are empty)
	#   - build/config (the node keeps its own, e.g. CONFIG_NO_UINTR=y);
	#     pass SYNC_CONFIG=1 to copy it too
	#   - gitignored files (hosts.env, binaries, objects) and .DS_Store
	# A file deleted locally stays on the node until removed there.
	#
	# A fresh node needs no clone: if $REMOTE_DIR isn't a git repo yet, it
	# is first started from public upstream Caladan at BASE_COMMIT, because
	# `make submodules` needs git (submodule update, then git am of
	# build/patches). Our files are then copied on top. This is only valid
	# while our submodule commits match BASE_COMMIT's, which is checked here.
	repo=$(git -C "$here" rev-parse --show-toplevel)
	base_repo=${BASE_REPO:-https://github.com/shenango/caladan.git}
	base_commit=${BASE_COMMIT:-bdb4ddebc2198cd95991079ed20e44a5f210d6d3}
	if ! git -C "$repo" cat-file -e "$base_commit^{commit}" 2>/dev/null; then
		echo "sync: base commit $base_commit is not in this repo; set BASE_COMMIT" >&2
		exit 1
	fi
	if git -C "$repo" diff --raw "$base_commit" HEAD | awk '$1 ~ /160000/ || $2 ~ /160000/ {f=1} END {exit !f}'; then
		echo "sync: submodule commits differ from $base_commit; set BASE_COMMIT to a" >&2
		echo "      public commit with the same submodules, or clone on the node" >&2
		exit 1
	fi
	$SSH "$SSH_USER@$host" "set -e
		if [ ! -d $REMOTE_DIR/.git ]; then
			echo 'sync: $REMOTE_DIR is not a git repo; starting it from $base_repo at $base_commit' >&2
			mkdir -p $REMOTE_DIR && cd $REMOTE_DIR
			git init -q
			git remote add upstream $base_repo
			git fetch -q --depth 1 upstream $base_commit
			git checkout -q -f FETCH_HEAD
		fi"

	list=$(mktemp)
	trap 'rm -f "$list"' EXIT
	(
		cd "$repo"
		submodules=$(git ls-files -s | awk '$1 == 160000 {print $4}')
		git ls-files --cached --others --exclude-standard |
		while IFS= read -r f; do
			case "$f" in
			.DS_Store|*/.DS_Store) continue ;;
			build/config) [ "${SYNC_CONFIG:-0}" = 1 ] || continue ;;
			esac
			# skip submodules and tracked files deleted locally
			printf '%s\n' "$submodules" | grep -qxF -- "$f" && continue
			[ -f "$f" ] || [ -L "$f" ] || continue
			printf '%s\n' "$f"
		done
	) > "$list"
	echo "sync: copying $(wc -l < "$list" | tr -d ' ') files to $host:$REMOTE_DIR" >&2
	COPYFILE_DISABLE=1 tar -C "$repo" --no-xattrs -czf - -T "$list" |
	$SSH "$SSH_USER@$host" "mkdir -p $REMOTE_DIR && tar -xzf - -C $REMOTE_DIR"
	;;
iface)
	ip=$(node_ip "$node")
	[ -n "$EXP_IFACE" ] && { echo "$EXP_IFACE"; exit 0; }
	[ -n "$ip" ] || { echo "No experiment IP known for $node" >&2; exit 1; }
	exec $SSH "$SSH_USER@$host" "ip -br -4 addr | awk '\$3 ~ /^$ip\\// {print \$1}'"
	;;
info)
	ip=$(node_ip "$node")
	exec $SSH "$SSH_USER@$host" "
		echo '== kernel =='; uname -r
		echo '== interfaces =='; ip -br -4 addr
		iface=\$(ip -br -4 addr | awk '\$3 ~ /^$ip\\// {print \$1}')
		echo \"== experiment iface: \$iface ==\"
		[ -n \"\$iface\" ] && {
			echo '-- driver --'; sudo ethtool -i \$iface | egrep 'driver|version|bus-info'
			echo '-- queues --'; sudo ethtool -l \$iface | tail -n +6
			echo '-- ntuple/rxhash --'; sudo ethtool -k \$iface | egrep 'ntuple|rx-hashing'
			echo '-- xdp attached --'; ip link show \$iface | grep -o 'xdp[a-z]*' || echo none
			echo '-- pci --'; lspci | grep -i ethernet
		}
		echo '== libxdp =='; pkg-config --modversion libxdp 2>/dev/null || echo 'not installed'
		dpkg -l libxdp-dev libbpf-dev 2>/dev/null | grep '^ii' || echo 'dev packages not installed'
		echo '== memlock =='; ulimit -l
	"
	;;
deps)
	exec $SSH "$SSH_USER@$host" "sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq build-essential pkg-config git clang llvm libelf-dev zlib1g-dev libpcap-dev m4 ethtool"
	;;
client)
	exec $SSH "$SSH_USER@$host" "sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq iperf3 ethtool"
	;;
build)
	"$0" sync "$node"
	exec $SSH "$SSH_USER@$host" "cd $REMOTE_DIR/tools/af_xdp_probe && PKG_CONFIG_PATH=/usr/local/lib/pkgconfig make && make test"
	;;
*)
	echo "unknown command: $cmd" >&2; exit 1
	;;
esac
