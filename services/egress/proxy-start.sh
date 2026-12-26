#!/usr/bin/env bash
# Starts the session proxy: Squid on this container's loopback, then the
# shim that offers it on a Unix socket to the session. The session has no
# other route out, so the container lives only while both processes do: when
# either ends, the script stops the other and exits 1.
#
# Usage: proxy-start.sh out:<socket>=<port>
#   The shim's spec (services/agents/shim.js); <port> is the forward
#   listener of session.conf.
set -Eeuo pipefail

# TOKENCRATE_PREFIX puts the fixed container paths below a temporary root
# for the test of the static gate; it is empty in the container.
readonly PREFIX=${TOKENCRATE_PREFIX:-}
readonly READY_SECONDS=10

die() {
  printf 'TokenCrate proxy: %s\n' "$*" >&2
  exit 1
}

[[ $# -eq 1 && "$1" =~ ^out:(/[^=[:space:]]+)=([0-9]{1,5})$ ]] || die 'usage: proxy-start.sh out:<socket>=<port>'
readonly SPEC=$1 SOCKET=${BASH_REMATCH[1]} PORT=${BASH_REMATCH[2]}

pids=()
# Squid gets its own shutdown, so that it logs the tunnels still open.
# shellcheck disable=SC2329
finish() {
  local status=$?
  trap - EXIT
  trap '' TERM INT
  if ((${#pids[@]} > 0)); then
    kill "${pids[@]}" 2>/dev/null || true
    wait "${pids[@]}" 2>/dev/null || true
  fi
  exit "$status"
}
trap finish EXIT
trap 'exit 0' TERM INT

# Waits until a command succeeds, while the process it waits for lives.
wait_for() {
  local name=$1 pid=$2 deadline=$((SECONDS + READY_SECONDS))
  shift 2
  until "$@" 2>/dev/null; do
    kill -0 "$pid" 2>/dev/null || die "$name ended before it was ready"
    ((SECONDS < deadline)) || die "$name is not ready after $READY_SECONDS seconds"
    sleep 0.02
  done
}

# Whether a server listens on 127.0.0.1:$PORT. Read from the kernel's table,
# as Squid would log a connection that asks nothing.
# shellcheck disable=SC2329
listens() {
  local entry
  printf -v entry ': 0100007F:%04X 00000000:0000 0A ' "$PORT"
  [[ "$(< /proc/net/tcp)" == *"$entry"* ]]
}

squid -N -f "$PREFIX/etc/tokencrate/egress/squid.conf" &
squid=$!
pids+=("$squid")
wait_for Squid "$squid" listens

# A socket file left by an earlier shim would pass for the new one.
rm -f -- "$SOCKET"
node "$PREFIX/etc/tokencrate/shim.js" "$SPEC" &
shim=$!
pids+=("$shim")
wait_for 'the shim' "$shim" test -S "$SOCKET"
printf 'TokenCrate proxy: ready\n'

wait -n "$squid" "$shim" || true
if kill -0 "$squid" 2>/dev/null; then
  die 'the shim ended'
fi
die 'Squid ended'
