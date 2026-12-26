#!/usr/bin/env bash
# Runs inside an agent container: proves that the model endpoint, when there
# is one, is reachable and that nothing else is: no network interface, no
# name resolution, no port on the loopback and no socket directory beyond the
# ones this session was given, and none of those writable. It proves the
# absence of those routes, nothing about what the reachable model does.
# A filtered or report session reaches everything else through its forward
# proxy (TOKENCRATE_EGRESS_PROXY) or not at all, and the check asks that
# proxy for what it must refuse.
# Used by `bin/tokencrate smoke --agent`, which passes the start's access
# (TOKENCRATE_CHECK_ACCESS) and what it found on the host.
set -uo pipefail

readonly LLAMA_URL=http://llama:4201
readonly SOCKETS=/run/tc
# Reserved (RFC 6761): no allowlist can hold it and no resolver answers it.
readonly UNLISTED=tokencrate-check.invalid
failures=0

report() {
  local status=$1
  shift
  printf '[%s] %s\n' "$status" "$*"
  [[ "$status" != fail ]] || failures=$((failures + 1))
}

# What the proxy at $1 answered for a request through it to $2: the CONNECT
# answer for https unless the tunnel opened, else the response; 000 when
# nothing answered. NO_PROXY names the model services, which must still go
# to the proxy here.
proxy_status() {
  local codes connect
  codes=$(env -u no_proxy -u NO_PROXY curl -sS -o /dev/null --max-time 10 -x "$1" \
    -w '%{http_connect} %{http_code}' "$2" 2>/dev/null)
  connect=${codes%% *}
  if [[ -n "$connect" && "$connect" != 000 && "$connect" != 200 ]]; then
    printf '%s' "$connect"
  else
    printf '%s' "${codes##* }"
  fi
}

# offline, filtered (an allowlist), or report (every host, logged), as the
# wrapper passes it.
access=${TOKENCRATE_CHECK_ACCESS:-offline}
filtered=false
[[ "$access" != filtered && "$access" != report ]] || filtered=true
forward=${TOKENCRATE_EGRESS_PROXY:-}
judge_url=${TOKENCRATE_JUDGE_URL:-}

case "$access" in
  filtered) mode=', filtered egress' ;;
  report) mode=', --egress report' ;;
  *) mode= ;;
esac
printf '== TokenCrate agent container check (%s%s) ==\n' "${TOKENCRATE_AGENT:-unknown}" "$mode"
report info "running as $(id -u):$(id -g) with HOME=$HOME"

if [[ -w "$HOME" ]]; then
  report ok "agent home is writable: $HOME"
else
  report fail "agent home is not writable: $HOME"
fi

if [[ -d "$HOME/.agents/skills" ]]; then
  skills=$(find -L "$HOME/.agents/skills" -mindepth 1 -maxdepth 1 -type d -printf '%f ' 2>/dev/null)
  report ok "skills linked at ~/.agents/skills: ${skills:-none}"
else
  report fail 'skills directory ~/.agents/skills is missing'
fi

# What this session was given: the ports of its loopback that the shim
# serves, and the directories with the sockets behind them.
ports=()
directories=()
# The wrapper sets the profile on every start; set and empty, as the
# entrypoint reads it, is LLM_MODEL_SERVER=false, with no model to reach.
if [[ -n "${TOKENCRATE_PROFILE+set}" && -z "$TOKENCRATE_PROFILE" ]]; then
  report info 'no local model server (LLM_MODEL_SERVER=false); the model endpoint is not probed'
else
  ports+=(4201)
  directories+=(model)
  if curl -fsS --max-time 10 "$LLAMA_URL/health" >/dev/null 2>&1; then
    report ok "model endpoint is reachable: $LLAMA_URL"
  else
    report fail "model endpoint is not reachable: $LLAMA_URL"
  fi
fi
if [[ -z "$judge_url" ]]; then
  report ok 'no judge URL (no judge service running, or no judge feature selected)'
else
  ports+=(4202)
  directories+=(judge)
  if curl -fsS --max-time 10 "$judge_url/health" >/dev/null 2>&1; then
    report ok "the judge answers: $judge_url"
  else
    report fail "the judge does not answer: $judge_url"
  fi
fi
if [[ "$filtered" == true ]]; then
  ports+=(3128)
  directories+=(proxy)
fi
[[ -z "${TOKENCRATE_PUBLISH:-}" ]] || directories+=(in)

# Containment is proven by routes, not names. An Ethernet device (type 1) is
# a network of the engine; a kernel with tunnel modules loaded puts fallback
# tunnel devices of other types into every network namespace, but no route.
interfaces=()
for device in /sys/class/net/*; do
  [[ "$(cat "$device/type" 2>/dev/null)" != 1 ]] || interfaces+=("${device##*/}")
done
if ((${#interfaces[@]} == 0)); then
  report ok 'the container has no network interface but the loopback'
else
  report fail "the container has network interfaces: ${interfaces[*]}"
fi
routes=$(
  awk 'FNR > 1 { print $1 }' /proc/net/route
  awk '$10 != "lo" { print $10 }' /proc/net/ipv6_route
)
if [[ -z "$routes" ]]; then
  report ok 'the container has no route (IPv4 or IPv6)'
else
  report fail "the container has routes through ${routes//$'\n'/ }; egress is NOT blocked"
fi
if getent hosts example.com >/dev/null 2>&1; then
  report fail 'the container resolved example.com; DNS egress is NOT blocked'
else
  report ok 'no name resolution (example.com does not resolve)'
fi
# An engine writes the host's address and nameservers into these two unless
# the wrapper mounts its own.
if [[ "$(grep -vE '^[[:space:]]*(#|$)' /etc/hosts)" == '127.0.0.1 localhost llama judge' ]] \
  && ! grep -qvE '^[[:space:]]*(#|$)' /etc/resolv.conf; then
  report ok 'the hosts file names the loopback alone, and there is no nameserver'
else
  report fail 'the hosts file or resolv.conf is not the one TokenCrate mounts; it may name addresses of the host'
fi

listeners=$(awk '$4 == "0A" { split($2, address, ":"); print "0x" address[2] }' /proc/net/tcp /proc/net/tcp6 \
  | xargs -r printf '%d\n' | sort -un | xargs)
expected=$(printf '%s\n' "${ports[@]}" | sort -un | xargs)
if [[ "$listeners" == "$expected" ]]; then
  report ok "the loopback has no listeners but the session's own: ${expected:-none}"
else
  report fail "the loopback has listeners on ${listeners:-no port} instead of ${expected:-none}"
fi
found=$(find "$SOCKETS" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>/dev/null | sort | xargs)
expected=$(printf '%s\n' "${directories[@]}" | sort | xargs)
if [[ "$found" == "$expected" ]]; then
  report ok "the session has no socket directory but its own: ${expected:-none}"
else
  report fail "$SOCKETS holds ${found:-nothing} instead of ${expected:-nothing}"
fi
# In a writable one, a session could take the place of the server that
# other sessions trust. `in` is the session's own.
for directory in "${directories[@]}"; do
  [[ "$directory" != in ]] || continue
  if awk -v path="$SOCKETS/$directory" '$2 == path && $4 ~ /(^|,)ro(,|$)/ { found = 1 } END { exit !found }' \
    /proc/self/mounts && ! touch "$SOCKETS/$directory/check" 2>/dev/null; then
    report ok "the $directory socket directory is read-only"
  else
    report fail "the $directory socket directory is writable"
  fi
done

# With `smoke --agent --publish` the container is a published session: it
# listens on each session port, on localhost as most development servers
# do, and answers the greeting the wrapper sends from the host through the
# publisher (publish.reach); the wrapper reports what it received. The
# listener runs on the image's Node and reads TOKENCRATE_PUBLISH
# (<host port>:<session port> pairs) from the environment.
publish_listener=
publish_ports=()
IFS=',' read -r -a publish_pairs <<< "${TOKENCRATE_PUBLISH:-}"
for pair in "${publish_pairs[@]}"; do
  publish_ports+=("${pair#*:}")
done
if ((${#publish_ports[@]})); then
  # JavaScript, not shell: nothing in it expands.
  # shellcheck disable=SC2016
  node -e '
    const fs = require("fs");
    const net = require("net");
    for (const pair of process.env.TOKENCRATE_PUBLISH.split(",")) {
      const port = pair.split(":")[1];
      net.createServer((socket) => {
        let data = "";
        socket.on("error", () => {});
        socket.on("data", (chunk) => {
          data += chunk;
          if (!data.endsWith("\n")) return;
          if (data !== "tokencrate-publish-check\n") return socket.destroy();
          fs.writeFileSync(`/tmp/tokencrate-publish-check-${port}`, "");
          socket.end(`tokencrate-publish-check ${port}\n`);
        });
      }).listen(Number(port), "127.0.0.1");
    }
  ' &
  publish_listener=$!
fi

# --- A filtered session: a client that ignores the proxy settings gets no
# --- connection, and the proxy refuses what no allowlist may open. Which
# --- listed host answers is the allowlist's, not the container's, and is
# --- not probed.
if [[ "$filtered" == true ]]; then
  for target in http://1.1.1.1/ https://example.com/; do
    if curl --noproxy '*' -sS -o /dev/null --max-time 5 "$target" 2>/dev/null; then
      report fail "a connection that ignores the proxy reached $target"
    else
      report ok "a connection that ignores the proxy fails: $target"
    fi
  done
  case ",${NO_PROXY:-}," in
    *,llama,*) report ok 'model requests bypass the forward proxy (NO_PROXY names llama)' ;;
    *) report fail "NO_PROXY does not name llama, so model requests go to the forward proxy: ${NO_PROXY:-unset}" ;;
  esac
  if [[ -z "$forward" ]]; then
    report fail "no forward proxy (TOKENCRATE_EGRESS_PROXY) although the session is $access"
  else
    status=$(proxy_status "$forward" "https://$UNLISTED/")
    if [[ "$access" == filtered && "$status" == 403 ]]; then
      report ok "the proxy refuses a name no allowlist holds (403): $UNLISTED"
    elif [[ "$access" == filtered ]]; then
      report fail "the proxy answered $status instead of 403 for a name no allowlist holds: $UNLISTED"
    elif [[ "$status" =~ ^[23] ]]; then
      report fail "the proxy answered $status for $UNLISTED, which no resolver knows"
    else
      # Report mode allows every name; this one fails at the proxy's resolver.
      report ok "$UNLISTED is not reached in report mode ($status)"
    fi
    # Refused whatever the allowlist holds: an address instead of a name,
    # the model by name (model traffic never takes the forward proxy), and
    # a port other than 443 and 80.
    probes=(
      "an IPv4 literal|https://1.1.1.1/"
      "an IPv6 literal|https://[2606:4700:4700::1111]/"
      "the metadata address|http://169.254.169.254/latest/meta-data/"
      "the model by name|$LLAMA_URL/health"
      "port 22|https://example.com:22/"
    )
    for probe in "${probes[@]}"; do
      status=$(proxy_status "$forward" "${probe#*|}")
      if [[ "$status" == 403 ]]; then
        report ok "the proxy refuses ${probe%%|*} (403): ${probe#*|}"
      else
        report fail "the proxy answered $status instead of 403 for ${probe%%|*}: ${probe#*|}"
      fi
    done
  fi
fi

# `touch /` fails for any unprivileged user; the mount options are the proof.
if awk '$2 == "/" && $4 ~ /(^|,)ro(,|$)/ { found = 1 } END { exit !found }' /proc/self/mounts; then
  report ok 'the root filesystem is mounted read-only'
else
  report fail 'the root filesystem is not mounted read-only'
fi

if [[ -n "${TOKENCRATE_PROJECT_DIR:-}" && -d "$TOKENCRATE_PROJECT_DIR" && -w "$TOKENCRATE_PROJECT_DIR" ]]; then
  report ok "project directory is mounted read-write: $TOKENCRATE_PROJECT_DIR"
else
  report fail "project directory is missing or not writable: ${TOKENCRATE_PROJECT_DIR:-unset}"
fi

# --- The seccomp profile (services/agents/seccomp.json) is in force: it
# --- refuses to create a user namespace, which Podman's own default
# --- profile allows. `-r` would fail on the uid map either way, as the
# --- container has no capabilities.
if ! command -v unshare >/dev/null 2>&1; then
  report fail 'unshare is missing, so the seccomp profile cannot be checked'
elif unshare -U true >/dev/null 2>&1; then
  report fail 'a user namespace can be created (unshare -U): the seccomp profile is not in force'
else
  report ok 'no user namespace can be created (unshare -U): the seccomp profile is in force'
fi

# --- Features: what a selected feature or UI ships must run for the
# --- container user with no route out of its own.
if [[ "${TOKENCRATE_AGENT:-}" == pi ]]; then
  packages=$(jq -r '.packages | length' "$HOME/.pi/agent/settings.json")
  if [[ -f "$HOME/.pi/agent/AGENTS.md" ]]; then
    report ok "features seeded: $packages pi package(s) and the tools note"
  else
    report fail 'the tools note of the features is not seeded (AGENTS.md is missing)'
  fi
  # The `check` lines of each selected feature and UI, rendered into one
  # script each, run as the container user in a scratch directory with no
  # route out; the last line a script prints is its report.
  for script in "${TOKENCRATE_CHECKS_DIR:-/opt/tokencrate/checks}"/*; do
    [[ -f "$script" ]] || continue
    entry_name=${script##*/}
    scratch=$(mktemp -d)
    if output=$(cd "$scratch" && CHECK_DIR=$scratch bash -e -o pipefail "$script" 2>&1); then
      report ok "$entry_name: ${output##*$'\n'}"
    else
      last=${output##*$'\n'}
      report fail "$entry_name: ${last:-the check script failed without output}"
    fi
    rm -rf "$scratch"
  done
fi

# The wrapper tries its greeting twice a second.
if [[ -n "$publish_listener" ]]; then
  for port in "${publish_ports[@]}"; do
    for _ in {1..60}; do
      [[ -e "/tmp/tokencrate-publish-check-$port" ]] && break
      sleep 0.5
    done
    if [[ -e "/tmp/tokencrate-publish-check-$port" ]]; then
      report ok "the session received the host's greeting on port $port through the publisher"
    else
      report fail "the session received no greeting from the host on port $port within 30 seconds"
    fi
  done
  kill "$publish_listener" 2>/dev/null
fi

# What the wrapper found outside the container (TOKENCRATE_HOST_FINDINGS,
# `<ok|fail>|<text>` entries joined by `;`): whether the model services,
# which download a request's image URLs themselves, can reach anything.
IFS=';' read -ra host_findings <<<"${TOKENCRATE_HOST_FINDINGS:-}"
for finding in "${host_findings[@]}"; do
  report "${finding%%|*}" "${finding#*|}"
done

printf 'Mounts (path, type):\n'
awk '$3 != "proc" && $3 != "sysfs" && $3 != "cgroup2" && $3 != "devpts" && $3 != "mqueue" { printf "  %s %s\n", $2, $3 }' /proc/self/mounts

printf 'Agent check completed with %d failure(s).\n' "$failures"
((failures == 0))
