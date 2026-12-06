#!/usr/bin/env bash
# Runs inside an agent container: proves that the model endpoint, when there
# is one, is reachable and that the routes out are absent (one network, no
# route through a gateway, no name resolution, no browser-UI peer except one
# that asked for a route out itself, and on Docker no gateway address on the
# agents network, through which host services would be reachable). It proves the
# absence of those routes, nothing about what the reachable model does.
# A session with a session proxy (TOKENCRATE_SESSION_PROXY) reaches the
# model through its relay by address; a filtered or report session reaches
# everything else through its forward proxy (TOKENCRATE_EGRESS_PROXY) or
# not at all, and the check asks that proxy for what it must refuse.
# Used by `bin/tokencrate smoke --agent`, which passes the engine name, the
# start's access (TOKENCRATE_CHECK_ACCESS, TOKENCRATE_CHECK_NO_PEERS), the
# session proxy's address, the gateway of the network the agent sits on,
# and the browser UIs and other sessions it must not reach.
set -uo pipefail

readonly LLAMA_URL=http://llama:8080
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

# Whether a TCP connection to $1 port $2 opens (open), is refused (refused:
# the packet arrived, so the address is reachable), or neither (closed).
tcp_probe() {
  local outcome status
  # Expanded by the inner shell; arguments stay data.
  # shellcheck disable=SC2016
  outcome=$(timeout 3 bash -c 'exec 3<>/dev/tcp/"$1"/"$2"' _ "$1" "$2" 2>&1)
  status=$?
  if ((status == 0)); then
    printf open
  elif [[ "$outcome" == *"Connection refused"* ]]; then
    printf refused
  else
    printf closed
  fi
}

# offline, all (a route out), filtered (an allowlist), or report (every
# host, logged), as the wrapper passes it.
access=${TOKENCRATE_CHECK_ACCESS:-offline}
filtered=false
[[ "$access" != filtered && "$access" != report ]] || filtered=true
relay=${TOKENCRATE_SESSION_PROXY:-}
no_peers=${TOKENCRATE_CHECK_NO_PEERS:-}
forward=${TOKENCRATE_EGRESS_PROXY:-}

case "$access" in
  all) mode=', --egress all' ;;
  filtered) mode=', filtered egress' ;;
  report) mode=', --egress report' ;;
  *) mode= ;;
esac
[[ -z "$no_peers" ]] || mode+=', --no-peers'
printf '== TokenCrate agent container check (%s%s) ==\n' "${TOKENCRATE_AGENT:-unknown}" "$mode"
# pi-warden trusts its names only in a session whose route out is all of it.
if [[ "$access" == all && -z "${TOKENCRATE_EGRESS:-}" ]]; then
  report fail 'TOKENCRATE_EGRESS is unset although the session has a route out'
elif [[ "$access" != all && -n "${TOKENCRATE_EGRESS:-}" ]]; then
  report fail "TOKENCRATE_EGRESS is set in a session without a route out of its own ($access)"
fi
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
else
  # With a session proxy the name is a hosts entry for the relay: the
  # model is reached through it, never by a resolver.
  if [[ -n "$relay" ]]; then
    llama=$(getent hosts llama 2>/dev/null)
    llama=${llama%%[[:space:]]*}
    if [[ "$llama" == "$relay" ]]; then
      report ok "the llama name points at the session proxy $relay, which relays to the model"
    else
      report fail "the llama name resolves to ${llama:-nothing}, not to the session proxy $relay"
    fi
  fi
  if curl -fsS --max-time 10 "$LLAMA_URL/health" >/dev/null 2>&1; then
    report ok "model endpoint is reachable: $LLAMA_URL"
  else
    report fail "model endpoint is not reachable: $LLAMA_URL"
  fi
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
# host's network, not the container's placement, and is not probed. A
# filtered session has no route either: its way out is the proxy.
egress=
[[ "$access" != all ]] || egress=1
# Ethernet devices only (type 1): a kernel with tunnel modules loaded puts
# fallback tunnel devices into every network namespace.
interfaces=0
for device in /sys/class/net/*; do
  [[ "$(cat "$device/type" 2>/dev/null)" == 1 ]] && interfaces=$((interfaces + 1))
done
if [[ "$filtered" == true ]]; then
  report info "the container has $interfaces network interfaces (the session network, and the peers and memory networks when the start joins them)"
elif ((interfaces == 1)); then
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
    report ok 'the routing table has a default route (expected with --egress all)'
  else
    report fail 'no default route although --egress all was requested'
  fi
elif [[ "$gateway_route" == true || "$default_route" == true ]]; then
  report fail 'the routing table has a default route or a route through a gateway; egress is NOT blocked'
else
  report ok 'no default route and no route through a gateway (IPv4 or IPv6)'
fi
if [[ "$resolved" == true ]]; then
  if [[ -n "$egress" ]]; then
    report ok 'example.com resolves (expected with --egress all)'
  else
    report fail 'the container resolved example.com; DNS egress is NOT blocked'
  fi
elif [[ -z "$egress" ]]; then
  report ok 'no name resolution (example.com does not resolve)'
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
    # the model by name (model traffic never takes the forward proxy), the
    # relay's own address, and a port other than 443 and 80.
    probes=(
      "an IPv4 literal|https://1.1.1.1/"
      "an IPv6 literal|https://[2606:4700:4700::1111]/"
      "the metadata address|http://169.254.169.254/latest/meta-data/"
      "the model by name|$LLAMA_URL/health"
      "port 22|https://example.com:22/"
    )
    [[ -z "$relay" ]] || probes+=("the session proxy's own address|http://$relay:8080/health")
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

# --- The relay sends each relay port to its own model service and
# --- nowhere else: neither another Host nor a forward-proxy request on a
# --- relay port comes back from that host (the peer may answer it), and
# --- without a filter nothing listens for forward-proxy requests on 3128.
# --- example.com's page names itself; the model services' do not.
if [[ -n "$relay" ]]; then
  relay_probes=(
    "a request for another host|--noproxy|*|-H|Host: example.com|http://$relay:8080/"
    "a forward-proxy request on the model port|-x|http://$relay:8080|http://example.com/"
    "a tunnel request on the model port|-x|http://$relay:8080|https://example.com/"
  )
  [[ "$filtered" == true ]] || relay_probes+=("a forward-proxy request on port 3128|-x|http://$relay:3128|http://example.com/")
  for probe in "${relay_probes[@]}"; do
    IFS='|' read -r -a words <<< "$probe"
    body=$(env -u no_proxy -u NO_PROXY curl -sS --max-time 10 "${words[@]:1}" 2>/dev/null)
    if [[ "$body" == *'Example Domain'* ]]; then
      report fail "the session proxy fetched example.com for ${words[0]}"
    else
      report ok "the session proxy does not reach example.com for ${words[0]}"
    fi
  done
  # Squid resolves a urn: request itself, at the host the URN names and
  # past the relay's peer, so the relay must refuse it. The namespace ID
  # is letters, digits, and hyphens; Squid answers any other with 400
  # before a rule sees the request.
  status=$(env -u no_proxy -u NO_PROXY curl -sS -o /dev/null --max-time 10 -w '%{http_code}' \
    --request-target urn:tokencrate-check:x "http://$relay:8080/" 2>/dev/null)
  if [[ "$status" == 403 ]]; then
    report ok 'the session proxy refuses a urn: request on the model port (403)'
  else
    report fail "the session proxy answered ${status:-nothing} instead of 403 for a urn: request on the model port"
  fi
fi

# The wrapper discovers every active UI, including private ones. Probe
# both DNS names and effective container addresses; DNS failure alone is
# not proof that an address is unreachable. Without a running UI there is
# nothing to probe, which the report says rather than passing silently.
# A target the wrapper prefixed with `egress:` belongs to a UI started
# with --egress all or --cloud all, which sits on the default network too: an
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
    note='; that UI was started with --egress all or --cloud all'
    [[ -z "$egress" ]] || verdict=info
  fi
  peer=${target%:*}
  port=${target##*:}
  if [[ ! "$peer" =~ ^[0-9.]+$ ]] && getent hosts "$peer" >/dev/null 2>&1; then
    report "$verdict" "the container resolves $peer$note"
  fi
  if [[ "$(tcp_probe "$peer" "$port")" == open ]]; then
    report fail "the container reached browser UI $target$note"
  else
    report ok "browser UI $target is not reachable"
  fi
done

# A port forwarder sits on `port-publish`, which has a route out, and on
# one network of its target (session.Launch.network). No session
# reaches the `port-publish` side, an offline session included: the engine
# keeps bridges apart, and an `--egress all` session must not reach an
# offline one's ports that way. The wrapper passes that address and the
# ports of every running forwarder.
for target in ${TOKENCRATE_PUBLISH_PEERS:-}; do
  if [[ "$(tcp_probe "${target%:*}" "${target##*:}")" == open ]]; then
    report fail "the container reached port forwarder $target"
  else
    report ok "port forwarder $target is not reachable"
  fi
done

# Other sessions' agents and proxies (TOKENCRATE_PEER_TARGETS; a proxy's
# carries the prefix `proxy:`). With --no-peers nothing of them may be
# reachable; a refused connection counts, since the packet arrived. Without
# it, other agents may answer. A proxy sits on the default network and an
# offline relay on `agents`, so a session on one of those shares it with
# them and only the proxy's client rule keeps it out: such a proxy must
# refuse it (403); from anywhere else it must be unreachable.
peer_targets=${TOKENCRATE_PEER_TARGETS:-}
if [[ -n "$no_peers" && -z "$peer_targets" ]]; then
  report warn 'no other session running; --no-peers isolation not tested'
fi
shared=false
[[ -n "$no_peers" || "$filtered" == true ]] || shared=true
for target in $peer_targets; do
  kind=agent
  if [[ "$target" == proxy:* ]]; then
    target=${target#proxy:}
    kind=proxy
  fi
  peer=${target%:*}
  port=${target##*:}
  [[ "$peer" != tokencrate-proxy-* ]] || kind=proxy
  reach=$(tcp_probe "$peer" "$port")
  if [[ "$reach" == closed ]]; then
    report ok "the $kind of another session is not reachable: $target"
  elif [[ "$kind" == proxy && "$shared" == true && "$reach" == refused ]]; then
    report ok "another session's proxy shares a network with this session; nothing listens on $target"
  elif [[ "$kind" == proxy && "$shared" == true ]]; then
    status=$(proxy_status "http://$peer:$port" "$LLAMA_URL/health")
    if [[ "$status" == 403 ]]; then
      report ok "another session's proxy shares a network with this session and refuses it (403): $target"
    else
      report fail "another session's proxy serves this session ($status): $target"
    fi
  elif [[ "$kind" == proxy ]]; then
    report fail "the container reached another session's proxy ($reach): $target"
  elif [[ -n "$no_peers" ]]; then
    report fail "the container reached another session's agent ($reach) although it was started with --no-peers: $target"
  else
    report info "another session's agent answers ($reach; peers are allowed without --no-peers): $target"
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
# With a session proxy the agent sits on its session network, created the
# same way, and the gateway is that network's.
gateway=${TOKENCRATE_AGENTS_GATEWAY:-}
network=agents
remedy=' (run bash bin/tokencrate down, then up)'
if [[ -n "$relay" ]]; then
  network=session
  remedy=
fi
if [[ -n "$egress" ]]; then
  report info 'the session is on the default network, not the agents network; the gateway probe does not apply'
elif [[ -z "$gateway" ]]; then
  report ok "the $network network has no gateway address"
else
  answers=true
  [[ "$(tcp_probe "$gateway" 1)" != closed ]] || answers=false
  if [[ "${TOKENCRATE_ENGINE:-}" == docker ]]; then
    if [[ "$answers" == true ]]; then
      report fail "the bridge gateway $gateway answers; host services bound to all interfaces are reachable$remedy"
    else
      report fail "the $network network has a gateway address ($gateway) although Docker should create it without one$remedy"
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
# With a session proxy the judge is the relay's second port.
judge_url=${TOKENCRATE_JUDGE_URL:-}
if [[ -n "$relay" ]]; then
  if [[ -z "$judge_url" ]]; then
    report ok 'no judge URL (no judge service running, or no judge feature selected)'
  elif [[ "$judge_url" != "http://$relay:8081" ]]; then
    report fail "the judge URL is not the session proxy's judge relay (http://$relay:8081): $judge_url"
  elif curl -fsS --max-time 10 "$judge_url/health" >/dev/null 2>&1; then
    report ok "the judge answers through the session proxy: $judge_url"
  else
    report fail "the judge does not answer through the session proxy: $judge_url"
  fi
  # The memory server is a hosts entry too: the relay's address offline,
  # its own on the memory network otherwise; without the entry the start
  # has no memory server.
  hindsight=$(getent hosts hindsight 2>/dev/null)
  hindsight=${hindsight%%[[:space:]]*}
  if [[ -n "$hindsight" && -z "$egress" && "$filtered" == false && "$hindsight" != "$relay" ]]; then
    report fail "the hindsight name resolves to $hindsight, not to the session proxy $relay"
  elif [[ -n "$hindsight" ]] && curl -fsS --max-time 10 http://hindsight:8888/health >/dev/null 2>&1; then
    report ok "the memory server answers: http://hindsight:8888 ($hindsight)"
  elif [[ -n "$hindsight" ]]; then
    report fail "the memory server does not answer: http://hindsight:8888 ($hindsight)"
  fi
elif [[ -n "$egress" ]]; then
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
# --- container user with no route out of its own, so their checks are an
# --- offline or filtered session's.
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
