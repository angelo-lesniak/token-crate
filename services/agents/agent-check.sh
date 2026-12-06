#!/usr/bin/env bash
# Runs inside an agent container: proves that the model endpoint, when there
# is one, is reachable and that the routes out are absent (one network, no
# route through a gateway, no name resolution, no browser-UI peer except one
# that asked for a route out itself, and on Docker no gateway address on the
# agents network, through which host services would be reachable). It proves the
# absence of those routes, nothing about what the reachable model does.
# Used by `bin/tokencrate smoke --agent`, which passes the engine name and,
# for an offline session, the gateway in.
set -uo pipefail

readonly LLAMA_URL=http://llama:8080
failures=0

report() {
  local status=$1
  shift
  printf '[%s] %s\n' "$status" "$*"
  [[ "$status" != fail ]] || failures=$((failures + 1))
}

printf '== TokenCrate agent container check (%s%s) ==\n' "${TOKENCRATE_AGENT:-unknown}" \
  "${TOKENCRATE_EGRESS:+, --egress}"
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

# Compose sets the profile on every start; set and empty, as the entrypoint
# reads it, is LLM_MODEL_SERVER=false, with no model service to reach.
if [[ -n "${TOKENCRATE_PROFILE+set}" && -z "$TOKENCRATE_PROFILE" ]]; then
  report info 'no local model server (LLM_MODEL_SERVER=false); the model endpoint is not probed'
elif curl -fsS --max-time 10 "$LLAMA_URL/health" >/dev/null 2>&1; then
  report ok "model endpoint is reachable: $LLAMA_URL"
else
  report fail "model endpoint is not reachable: $LLAMA_URL"
fi

# With `smoke --agent --publish` the container is a published session: it
# listens on each session port on all interfaces, as the tools note asks of
# a server, and answers the greeting the wrapper sends from the host
# through the forwarder (publish.reach); the wrapper reports what it
# received. The listener runs on the image's JavaScript runtime and reads
# TOKENCRATE_PUBLISH (<host port>:<session port> pairs) from the
# environment: oh-my-pi's `node` is Bun's stand-in, which passes no
# arguments to `-e`.
publish_listener=
publish_ports=()
IFS=',' read -r -a publish_pairs <<< "${TOKENCRATE_PUBLISH:-}"
for pair in "${publish_pairs[@]}"; do
  publish_ports+=("${pair#*:}")
done
if ((${#publish_ports[@]})); then
  runtime=$(command -v node || command -v bun)
  # JavaScript, not shell: nothing in it expands.
  # shellcheck disable=SC2016
  "$runtime" -e '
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
      }).listen(Number(port), "0.0.0.0");
    }
  ' &
  publish_listener=$!
fi

# Containment is proven by routes, not names. The container sits on exactly
# one network, so it cannot relay between two. An offline session has no
# route through a gateway (IPv4 or IPv6; a route to the model's network is
# on-link) and resolves no public name. With TOKENCRATE_EGRESS the session
# asked for a route out, so a default route is the expected result; what
# it must never reach, below, stays a failure either way, which is what
# makes an egress run worth doing. Whether the internet answers is the
# host's network, not the container's placement, and is not probed.
egress=${TOKENCRATE_EGRESS:-}
# Ethernet devices only (type 1): a kernel with tunnel modules loaded puts
# fallback tunnel devices into every network namespace.
interfaces=0
for device in /sys/class/net/*; do
  [[ "$(cat "$device/type" 2>/dev/null)" == 1 ]] && interfaces=$((interfaces + 1))
done
if ((interfaces == 1)); then
  report ok 'the container has one network interface'
else
  report fail "the container has $interfaces network interfaces instead of one"
fi
default_route=false
awk '$2 == "00000000" { found = 1 } END { exit !found }' /proc/net/route && default_route=true
gateway_route=false
# RTF_GATEWAY is bit 0x2 of the flags: the fourth field of the IPv4 table,
# the ninth of the IPv6 one.
while read -r _ _ _ flags _; do
  [[ "$flags" =~ ^[0-9A-Fa-f]+$ ]] && ((16#$flags & 2)) && gateway_route=true
done < /proc/net/route
while read -r _ _ _ _ _ _ _ _ flags _; do
  [[ "$flags" =~ ^[0-9A-Fa-f]+$ ]] && ((16#$flags & 2)) && gateway_route=true
done < /proc/net/ipv6_route
resolved=false
getent hosts example.com >/dev/null 2>&1 && resolved=true

if [[ -n "$egress" ]]; then
  if [[ "$default_route" == true ]]; then
    report ok 'the routing table has a default route (expected with --egress)'
  else
    report fail 'no default route although --egress was requested'
  fi
elif [[ "$gateway_route" == true || "$default_route" == true ]]; then
  report fail 'the routing table has a default route or a route through a gateway; egress is NOT blocked'
else
  report ok 'no default route and no route through a gateway (IPv4 or IPv6)'
fi
if [[ "$resolved" == true ]]; then
  if [[ -n "$egress" ]]; then
    report ok 'example.com resolves (expected with --egress)'
  else
    report fail 'the container resolved example.com; DNS egress is NOT blocked'
  fi
elif [[ -z "$egress" ]]; then
  report ok 'no name resolution (example.com does not resolve)'
fi

# The wrapper discovers every active UI, including private ones. Probe
# both DNS names and effective container addresses; DNS failure alone is
# not proof that an address is unreachable. Without a running UI there is
# nothing to probe, which the report says rather than passing silently.
# A target the wrapper prefixed with `egress:` belongs to a UI started
# with --egress or --cloud, which sits on the default network too: an
# egress session may resolve its name, but the daemon binds only its ui
# address, so a successful connection is always a failure.
if [[ -z "${TOKENCRATE_UI_TARGETS:-}" ]]; then
  report warn 'no browser UI running; UI isolation not tested'
fi
for target in ${TOKENCRATE_UI_TARGETS:-}; do
  verdict=fail
  note=
  if [[ "$target" == egress:* ]]; then
    target=${target#egress:}
    note='; that UI was started with --egress or --cloud'
    [[ -n "$egress" ]] && verdict=info
  fi
  peer=${target%:*}
  port=${target##*:}
  if [[ ! "$peer" =~ ^[0-9.]+$ ]] && getent hosts "$peer" >/dev/null 2>&1; then
    report "$verdict" "the container resolves $peer$note"
  fi
  # Expanded by the inner shell; arguments stay data.
  # shellcheck disable=SC2016
  if timeout 3 bash -c 'exec 3<>/dev/tcp/"$1"/"$2"' _ "$peer" "$port" 2>/dev/null; then
    report fail "the container reached browser UI $target$note"
  else
    report ok "browser UI $target is not reachable"
  fi
done

# A port forwarder sits on `port-publish`, which has a route out, and on
# its target's network. No session reaches the `port-publish` side, an
# offline session included: the engine keeps bridges apart, and an
# `--egress` session must not reach an offline one's ports that way. The
# wrapper passes that address and the ports of every running forwarder.
for target in ${TOKENCRATE_PUBLISH_PEERS:-}; do
  # Expanded by the inner shell; arguments stay data.
  # shellcheck disable=SC2016
  if timeout 3 bash -c 'exec 3<>/dev/tcp/"$1"/"$2"' _ "${target%:*}" "${target##*:}" 2>/dev/null; then
    report fail "the container reached port forwarder $target"
  else
    report ok "port forwarder $target is not reachable"
  fi
done

# On Docker an internal bridge normally keeps a host address (the gateway),
# through which host services bound to all interfaces are reachable;
# compose/docker.yaml removes it, so on Docker any gateway at all is a
# failure (a network created without the overlay, or an old Engine). The
# wrapper passes the gateway the engine reports, because from inside the
# container the first address of the subnet can belong to a peer. The probe
# says whether the address answers (a closed port that refuses is an
# answer); on Podman that is the user's network namespace, not the host.
# An egress session is not on the agents network, so the probe does not
# apply to it (the default network's gateway is a host address by design).
gateway=${TOKENCRATE_AGENTS_GATEWAY:-}
if [[ -n "$egress" ]]; then
  report info 'the session is on the default network, not the agents network; the gateway probe does not apply'
elif [[ -z "$gateway" ]]; then
  report ok 'the agents network has no gateway address'
else
  # Expanded by the inner shell; arguments stay data.
  # shellcheck disable=SC2016
  outcome=$(timeout 3 bash -c 'exec 3<>/dev/tcp/"$1"/1' _ "$gateway" 2>&1)
  status=$?
  if ((status == 0)) || [[ "$outcome" == *"Connection refused"* ]]; then
    answers=true
  else
    answers=false
  fi
  if [[ "${TOKENCRATE_ENGINE:-}" == docker ]]; then
    if [[ "$answers" == true ]]; then
      report fail "the bridge gateway $gateway answers; host services bound to all interfaces are reachable (run bash bin/tokencrate down, then up)"
    else
      report fail "the agents network has a gateway address ($gateway) although Docker should create it without one (run bash bin/tokencrate down, then up)"
    fi
  elif [[ "$answers" == true ]]; then
    report ok "the gateway $gateway answers from the user's network namespace (rootless Podman), which holds no host service"
  else
    report ok "the gateway $gateway does not answer"
  fi
fi

# A session with a route out gets the judge by address or not at all: a
# name would go to whichever resolver answers it. Offline, the judge feature's
# own check expects the name, which resolves on the internal networks only.
if [[ -n "$egress" ]]; then
  judge_url=${TOKENCRATE_JUDGE_URL:-}
  if [[ -z "$judge_url" ]]; then
    report ok 'no judge URL (no judge service running, or no judge feature selected)'
  elif [[ "$judge_url" =~ ^http://[0-9]{1,3}(\.[0-9]{1,3}){3}:8080$ ]]; then
    report ok "the judge is given by address: $judge_url"
  else
    report fail "the judge URL names a host instead of an address: $judge_url"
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

# --- oh-my-pi saves its settings by writing a temporary file next to them
# --- and renaming it into place, which a read-only mount refuses.
if [[ "${TOKENCRATE_AGENT:-}" == omp ]]; then
  settings="$HOME/.omp/agent/config.yml"
  if [[ -f "$settings" ]] && cp "$settings" "$settings.check.tmp" && mv "$settings.check.tmp" "$settings"; then
    report ok "the agent can save its settings for this session: $settings"
  else
    rm -f "$settings.check.tmp"
    report fail "the agent cannot save its settings: $settings"
  fi
fi

# --- Features: what a selected feature or UI ships must run for the
# --- container user with no route out, so their checks are an offline
# --- session's.
if [[ "${TOKENCRATE_AGENT:-}" == pi && -z "$egress" ]]; then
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

# The wrapper's greeting arrives once the forwarder listens, which waits
# for this container's address.
if [[ -n "$publish_listener" ]]; then
  for port in "${publish_ports[@]}"; do
    for _ in {1..60}; do
      [[ -e "/tmp/tokencrate-publish-check-$port" ]] && break
      sleep 0.5
    done
    if [[ -e "/tmp/tokencrate-publish-check-$port" ]]; then
      report ok "the session received the host's greeting on port $port through the forwarder"
    else
      report fail "the session received no greeting from the host on port $port within 30 seconds"
    fi
  done
  kill "$publish_listener" 2>/dev/null
fi

printf 'Mounts (path, type):\n'
awk '$3 != "proc" && $3 != "sysfs" && $3 != "cgroup2" && $3 != "devpts" && $3 != "mqueue" { printf "  %s %s\n", $2, $3 }' /proc/self/mounts

printf 'Agent check completed with %d failure(s).\n' "$failures"
((failures == 0))
