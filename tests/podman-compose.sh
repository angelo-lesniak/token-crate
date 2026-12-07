#!/usr/bin/env bash
# Renders each Compose file combination the wrapper can produce with the
# pinned standalone podman-compose parser and checks the network placement
# the privacy model depends on. No container engine is used: the fake podman
# only answers the probes that podman-compose performs.
set -Eeuo pipefail

PROJECT_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
readonly PROJECT_ROOT
cd "$PROJECT_ROOT"

command -v podman-compose >/dev/null 2>&1 \
  || { printf 'podman-compose compatibility: podman-compose is required\n' >&2; exit 1; }

unset FAKE_PODMAN_LOG LLM_AGENT_PROJECT_DIR TOKENCRATE_PROFILE
# The Compose files require every setting and the five values the wrapper
# derives on each call (compose.yaml, the interpolation note). The
# settings come from the reference at their documented defaults, which
# bin/tokencrate keeps shell-literal; the storage paths are then pointed
# at a scratch directory.
set -a
# shellcheck source=/dev/null
. ./.env.example
set +a
export COMPOSE_PROJECT_NAME=tokencrate
export TOKENCRATE_HOME_OWNER=U
export TOKENCRATE_JUDGE_TIMEOUT_MS=5000
export TOKENCRATE_ROOT="$PROJECT_ROOT"
HOST_UID=$(id -u)
HOST_GID=$(id -g)
export HOST_UID HOST_GID
TEST_ROOT=$(mktemp -d)
trap 'rm -rf -- "$TEST_ROOT"' EXIT
export LLM_WEIGHTS_DIR="$TEST_ROOT/models"
export LLM_AGENTS_DIR="$TEST_ROOT/agents"
export TOKENCRATE_AGENT_HOME="$TEST_ROOT/agent-home"
export LLM_SKILLS_DIR="$TEST_ROOT/skills"
export LLM_LOCAL_SKILLS_DIR="$TEST_ROOT/local-skills"
export LLM_AGENT_PROJECT_DIR="$TEST_ROOT/project"
mkdir -p "$LLM_WEIGHTS_DIR" "$LLM_AGENTS_DIR/pi" "$LLM_AGENTS_DIR/omp" \
  "$LLM_SKILLS_DIR" "$LLM_LOCAL_SKILLS_DIR" "$LLM_AGENT_PROJECT_DIR" build/agents/pi build/agents/omp local
network_log="$TEST_ROOT/network.log"

fake_engine="$PROJECT_ROOT/tests/fixtures/podman-compose-bin/podman"
chmod +x "$fake_engine"
python_bin=python3
command -v python3 >/dev/null 2>&1 || python_bin=python
# The pi service builds a Dockerfile the wrapper renders per feature
# selection; render the empty selection so Compose can resolve the path.
TOKENCRATE_FEATURES_TAG=$("$python_bin" -c 'from tokencrate import PROJECT_ROOT, features; print(features.render(PROJECT_ROOT, PROJECT_ROOT / "build", features.select(PROJECT_ROOT, "")))')
export TOKENCRATE_FEATURES_TAG

# podman-compose warns about every network the selected services leave
# unused; its output is shown only when a render fails.
quiet() {
  local output
  output=$("$@" 2>&1 >/dev/null) || { printf '%s\n' "$output" >&2; return 1; }
}

render() {
  quiet podman-compose "$@" --env-file pins.env --podman-path "$fake_engine" config
}

# The file combinations bin/tokencrate can pass, in its order: base, the
# model services' overlays (engine.model_files: every pair of backends,
# no overlay for a service on the CPU, and the render-group overlays of
# AMD nodes), Podman overlay, and the egress overlay with both agent Compose
# profiles; the wrapper always adds an engine overlay (engine.compose).
# The AMD node and group are examples.
export TOKENCRATE_AMD_RENDER_NODE=/dev/dri/renderD128 TOKENCRATE_AMD_RENDER_GROUP=keep-groups
for llama in cuda vulkan rocm cpu; do
  for judge in cuda vulkan rocm cpu; do
    files=(--file compose.yaml)
    [[ "$llama" == cpu ]] || files+=(--file "compose/llama-$llama.yaml")
    [[ "$judge" == cpu ]] || files+=(--file "compose/judge-$judge.yaml")
    render "${files[@]}" --file compose/podman.yaml --profile judge
  done
done
render --file compose.yaml --file compose/llama-vulkan.yaml --file compose/judge-rocm.yaml \
  --file compose/llama-render-group.yaml --file compose/judge-render-group.yaml --file compose/podman.yaml \
  --profile judge
render --file compose.yaml --file compose/llama-cuda.yaml --file compose/podman.yaml
render --file compose.yaml --file compose/llama-cuda.yaml --file compose/podman.yaml \
  --file compose/agent-egress.yaml --profile agent-pi --profile agent-omp
TOKENCRATE_LLAMA_ADDRESS=10.89.0.3 render --file compose.yaml --file compose/llama-cuda.yaml \
  --file compose/podman.yaml --file compose/agent-egress.yaml --file compose/agent-llama.yaml \
  --profile agent-pi --profile agent-omp --profile ui
render --file compose.yaml --file compose/podman.yaml --profile ui
render --file compose.yaml --file compose/podman.yaml --profile dashboard
render --file compose.yaml --file compose/llama-cuda.yaml --file compose/podman.yaml --profile dashboard \
  --profile dashboard-gpu
render --file compose.yaml --file compose/podman.yaml --profile memory
TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x TOKENCRATE_EGRESS_PROXY=http://tokencrate-proxy-agent-x:3128 \
  TOKENCRATE_PROXY_ADDRESS=10.90.0.2 TOKENCRATE_LLAMA_ADDRESS=10.90.0.2 TOKENCRATE_MEMORY_ADDRESS=10.89.9.2 \
  render --file compose.yaml --file compose/podman.yaml --file compose/agent-session.yaml \
  --file compose/agent-filtered.yaml --file compose/agent-peers.yaml --file compose/agent-llama.yaml \
  --file compose/agent-memory.yaml --profile agent-pi --profile agent-omp --profile ui
TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x TOKENCRATE_LLAMA_ADDRESS=10.90.0.2 \
  TOKENCRATE_MEMORY_ADDRESS=10.90.0.2 render --file compose.yaml --file compose/podman.yaml \
  --file compose/agent-session.yaml --file compose/agent-llama.yaml --file compose/agent-relay-memory.yaml \
  --profile agent-pi --profile agent-omp
TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x TOKENCRATE_LLAMA_ADDRESS=10.90.0.2 \
  render --file compose.yaml --file compose/podman.yaml \
  --file compose/agent-egress.yaml --file compose/agent-session.yaml --file compose/agent-llama.yaml \
  --profile agent-pi --profile agent-omp
TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x TOKENCRATE_SESSION_DIR=/tmp \
  TOKENCRATE_PROXY_LOG=/dev/null render --file compose.yaml --file compose/podman.yaml \
  --file compose/session-proxy.yaml --profile session-proxy
TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x TOKENCRATE_SESSION_DIR=/tmp render --file compose.yaml \
  --file compose/podman.yaml --file compose/session-proxy.yaml --file compose/session-proxy-offline.yaml \
  --profile session-proxy
TOKENCRATE_LLAMA_ADDRESS=10.89.0.3 TOKENCRATE_MEMORY_ADDRESS=10.89.9.2 render --file compose.yaml \
  --file compose/podman.yaml --file compose/agent-egress.yaml --file compose/agent-llama.yaml \
  --file compose/agent-memory.yaml --profile agent-pi
TOKENCRATE_RENDER_NODE=/dev/dri/renderD128 render --file compose.yaml \
  --file compose/podman.yaml --file compose/agent-render-node.yaml --profile agent-pi --profile ui
TOKENCRATE_RENDER_NODE=/dev/dri/renderD128 TOKENCRATE_RENDER_GROUP=keep-groups render --file compose.yaml \
  --file compose/podman.yaml --file compose/agent-render-node.yaml --file compose/agent-render-group.yaml \
  --profile agent-pi --profile ui

# Network placement: agents join only the internal network unless the egress
# overlay is added; llama joins internal networks alone, with a GPU device
# only through a device overlay.
podman_files=(--file compose.yaml --file compose/llama-cuda.yaml --file compose/judge-cuda.yaml --file compose/podman.yaml
  --env-file pins.env)
# Arguments of the `run` itself (before the service), as `agent --cloud`
# passes its `-v`; empty unless a check sets them.
run_args=()
run_logged() {
  local service=$1
  shift
  rm -f -- "$network_log"
  (
    export FAKE_PODMAN_LOG=$network_log
    quiet podman-compose "$@" --podman-path "$fake_engine" run --rm --no-deps -T "${run_args[@]}" "$service"
  )
}

run_logged agent-pi "${podman_files[@]}" --profile agent-pi
grep -Fq -- '--network=tokencrate_agents' "$network_log" \
  || { printf 'podman-compose compatibility: agent-pi does not join the agents network\n' >&2; exit 1; }
if grep -Fq -- '--network=tokencrate_default' "$network_log"; then
  printf 'podman-compose compatibility: agent-pi joined the default network without the egress overlay\n' >&2
  exit 1
fi
grep -Fq -- '--read-only' "$network_log" \
  || { printf 'podman-compose compatibility: agent-pi is not read-only\n' >&2; exit 1; }
grep -Fq -- 'keep-id' "$network_log" \
  || { printf 'podman-compose compatibility: agent-pi does not use keep-id\n' >&2; exit 1; }
# Docker's seccomp profile and the memory limit of .env (compose.yaml).
grep -Fq -- "--security-opt seccomp=$PROJECT_ROOT/services/agents/seccomp.json" "$network_log" \
  || { printf "podman-compose compatibility: agent-pi does not load Docker's seccomp profile\n" >&2; exit 1; }
grep -Fq -- " -m $LLM_AGENT_MEMORY_LIMIT " "$network_log" \
  || { printf 'podman-compose compatibility: agent-pi has no memory limit\n' >&2; exit 1; }
if grep -Eq -- '--(device|group-add)' "$network_log"; then
  printf 'podman-compose compatibility: agent-pi got a device without the render-node overlay\n' >&2
  exit 1
fi

# The render-node overlay passes the one node the wrapper found to a
# terminal session and a browser UI; the group overlay, for a node not
# everyone may open, adds the caller's groups.
export TOKENCRATE_RENDER_NODE=/dev/dri/renderD128 TOKENCRATE_RENDER_GROUP=keep-groups
for service in agent-pi agent-ui; do
  run_logged "$service" "${podman_files[@]}" --file compose/agent-render-node.yaml --profile agent-pi --profile ui
  grep -Fq -- '--device /dev/dri/renderD128' "$network_log" \
    || { printf 'podman-compose compatibility: the render-node overlay passed no node to %s\n' "$service" >&2; exit 1; }
  test "$(grep -o -- '--device' "$network_log" | wc -l)" = 1 \
    || { printf 'podman-compose compatibility: %s got a device besides the render node\n' "$service" >&2; exit 1; }
  if grep -Fq -- '--group-add' "$network_log"; then
    printf 'podman-compose compatibility: %s got a group without the render-group overlay\n' "$service" >&2
    exit 1
  fi
  run_logged "$service" "${podman_files[@]}" --file compose/agent-render-node.yaml \
    --file compose/agent-render-group.yaml --profile agent-pi --profile ui
  grep -Fq -- '--group-add keep-groups' "$network_log" \
    || { printf 'podman-compose compatibility: the render-group overlay kept no groups for %s\n' "$service" >&2; exit 1; }
done
unset TOKENCRATE_RENDER_NODE TOKENCRATE_RENDER_GROUP

# oh-my-pi's service sits on the agents network alone, like pi's.
run_logged agent-omp "${podman_files[@]}" --profile agent-omp
grep -Fq -- '--network=tokencrate_agents' "$network_log" \
  || { printf 'podman-compose compatibility: agent-omp does not join the agents network\n' >&2; exit 1; }
if grep -Eq -- '--network=tokencrate_(default|ui|ui-publish)' "$network_log"; then
  printf 'podman-compose compatibility: agent-omp joined a network other than agents\n' >&2
  exit 1
fi

# The egress overlay replaces the network list (`!override`): the session is
# on the default network and no longer on the agents network.
run_logged agent-pi "${podman_files[@]}" --file compose/agent-egress.yaml --profile agent-pi
grep -Fq -- '--network=tokencrate_default' "$network_log" \
  || { printf 'podman-compose compatibility: the egress overlay did not add the default network\n' >&2; exit 1; }
if grep -Fq -- '--network=tokencrate_agents' "$network_log"; then
  printf 'podman-compose compatibility: an egress session is still on the agents network\n' >&2
  exit 1
fi
grep -Eq -- '(-e|--env)[ =]TOKENCRATE_JUDGE_URL=( |$)' "$network_log" \
  || { printf 'podman-compose compatibility: the egress overlay did not empty the judge URL\n' >&2; exit 1; }
# With the judge running, the wrapper's `run -e` replaces the empty URL with
# the judge's address.
run_args=(-e TOKENCRATE_JUDGE_URL=http://10.89.0.9:8080)
run_logged agent-pi "${podman_files[@]}" --file compose/agent-egress.yaml --profile agent-pi
run_args=()
grep -Fq -- 'TOKENCRATE_JUDGE_URL=http://10.89.0.9:8080' "$network_log" \
  || { printf 'podman-compose compatibility: run -e did not pass the judge address\n' >&2; exit 1; }
if grep -Eq -- 'TOKENCRATE_JUDGE_URL=(http://judge|( |$))' "$network_log"; then
  printf 'podman-compose compatibility: an egress session kept a judge URL besides the address\n' >&2
  exit 1
fi

# With the model server, the llama overlay makes its name a hosts entry
# for each agent service.
export TOKENCRATE_LLAMA_ADDRESS=10.89.0.3
for service in agent-pi agent-omp agent-ui; do
  run_logged "$service" "${podman_files[@]}" --file compose/agent-egress.yaml --file compose/agent-llama.yaml \
    --profile agent-pi --profile agent-omp --profile ui
  grep -Eq -- '--add-host[= ]llama:10\.89\.0\.3' "$network_log" \
    || { printf 'podman-compose compatibility: an egress %s has no hosts entry for llama\n' "$service" >&2; exit 1; }
done
unset TOKENCRATE_LLAMA_ADDRESS

# `agent --cloud`: the `run -v` binds the key file read-only, on top of the
# service's own volumes. Only its path reaches the command line, never a key.
key_file="$TEST_ROOT/cloud-keys"
printf 'ANTHROPIC_API_KEY=sk-fixture-not-a-key\n' > "$key_file"
run_args=(-v "$key_file:/etc/tokencrate/cloud-keys:ro")
run_logged agent-pi "${podman_files[@]}" --file compose/agent-egress.yaml --profile agent-pi
run_args=()
grep -Fq -- "$key_file:/etc/tokencrate/cloud-keys:ro" "$network_log" \
  || { printf 'podman-compose compatibility: run -v did not bind the key file read-only\n' >&2; exit 1; }
grep -Fq -- '/opt/tokencrate/skills' "$network_log" \
  || { printf 'podman-compose compatibility: run -v replaced the service volumes instead of adding to them\n' >&2; exit 1; }
if grep -Fq -- 'sk-fixture-not-a-key' "$network_log"; then
  printf 'podman-compose compatibility: a key reached the podman command line\n' >&2
  exit 1
fi

# `agent pi --memory`: the `run` binds the store and passes the memory
# server's bank, on top of the service's own volumes and environment.
run_args=(-v "$TEST_ROOT/memory:/home/agent/.pi/agent/memory" -e HINDSIGHT_BANK_ID=tokencrate::x)
run_logged agent-pi "${podman_files[@]}" --profile agent-pi
run_args=()
grep -Fq -- "$TEST_ROOT/memory:/home/agent/.pi/agent/memory" "$network_log" \
  || { printf 'podman-compose compatibility: run -v did not bind the memory store\n' >&2; exit 1; }
grep -Fq -- 'HINDSIGHT_BANK_ID=tokencrate::x' "$network_log" \
  || { printf 'podman-compose compatibility: run -e did not pass the memory bank\n' >&2; exit 1; }
grep -Fq -- '/home/agent/.pi/agent/sessions' "$network_log" \
  || { printf 'podman-compose compatibility: run -v replaced the service volumes instead of adding to them\n' >&2; exit 1; }

# `agent pi --memory` with a route out and the hindsight feature: the default
# network and the server's internal one, never the agents network, and the
# server's name as a hosts entry.
export TOKENCRATE_LLAMA_ADDRESS=10.89.0.3 TOKENCRATE_MEMORY_ADDRESS=10.89.9.2
run_logged agent-pi "${podman_files[@]}" --file compose/agent-egress.yaml --file compose/agent-llama.yaml \
  --file compose/agent-memory.yaml --profile agent-pi
unset TOKENCRATE_LLAMA_ADDRESS TOKENCRATE_MEMORY_ADDRESS
for network in default memory; do
  grep -Eq -- "--network=tokencrate_$network(:|\$| )" "$network_log" \
    || { printf 'podman-compose compatibility: an online memory session does not join %s\n' "$network" >&2; exit 1; }
done
if grep -Eq -- '--network=tokencrate_(agents|ui|ui-publish|dashboard|dashboard-publish)' "$network_log"; then
  printf 'podman-compose compatibility: an online memory session joined a network other than default and memory\n' >&2
  exit 1
fi
grep -Eq -- '--add-host[= ]hindsight:10\.89\.9\.2' "$network_log" \
  || { printf 'podman-compose compatibility: an online memory session has no hosts entry for the server\n' >&2; exit 1; }
grep -Eq -- '--add-host[= ]llama:10\.89\.0\.3' "$network_log" \
  || { printf 'podman-compose compatibility: an online memory session lost the hosts entry for llama\n' >&2; exit 1; }

# A session on its own network (tokencrate/session.py, Launch.session):
# the network the wrapper created, shared with the session's proxy alone.
# The variables are the ones the wrapper derives for one start.
export TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x TOKENCRATE_SESSION_DIR="$TEST_ROOT/session"
export TOKENCRATE_PROXY_LOG="$TEST_ROOT/egress.jsonl" TOKENCRATE_PROXY_ADDRESS=10.90.0.2
export TOKENCRATE_EGRESS_PROXY=http://tokencrate-proxy-agent-x:3128
export TOKENCRATE_LLAMA_ADDRESS=10.90.0.2 TOKENCRATE_MEMORY_ADDRESS=10.89.9.2
mkdir -p "$TOKENCRATE_SESSION_DIR"
touch "$TOKENCRATE_PROXY_LOG"
# networks <service> <expected...>: the service joined exactly these
# networks (by their names after `tokencrate_`), in this order.
networks() {
  local service=$1 joined
  shift
  joined=$(grep -- ' run ' "$network_log" | grep -oE -- '--network=tokencrate_[a-z0-9-]+' | sed 's/--network=tokencrate_//' \
    | paste -sd' ')
  [[ "$joined" == "$*" ]] \
    || { printf 'podman-compose compatibility: %s joined [%s], expected [%s]\n' "$service" "$joined" "$*" >&2; exit 1; }
}
has() {
  grep -Eq -- "$2" "$network_log" || { printf 'podman-compose compatibility: %s\n' "$1" >&2; exit 1; }
}
lacks() {
  if grep -Eq -- "$2" "$network_log"; then printf 'podman-compose compatibility: %s\n' "$1" >&2; exit 1; fi
}
filtered=(--file compose/agent-session.yaml --file compose/agent-filtered.yaml)
# A filtered or report terminal session: its session network, the peers'
# network, the memory network for the memory server, nothing with a
# route out; the proxy variables, the relay's address for llama, and no
# TOKENCRATE_EGRESS.
run_logged agent-pi "${podman_files[@]}" "${filtered[@]}" --file compose/agent-peers.yaml \
  --file compose/agent-llama.yaml --file compose/agent-memory.yaml --profile agent-pi
networks agent-pi session-agent-x filtered memory
has 'a filtered session has no forward proxy' '(-e|--env)[ =]https_proxy=http://tokencrate-proxy-agent-x:3128'
# The log quotes each argument (`printf %q`), a comma as `\,`.
has 'a filtered session sends the relay to the forward proxy' \
  '(-e|--env)[ =]NO_PROXY=localhost\\,127\.0\.0\.1\\,::1\\,llama\\,judge\\,hindsight\\,10\.90\.0\.2( |$)'
has 'a filtered session has no hosts entry for the relay' '--add-host[= ]llama:10\.90\.0\.2'
has 'a filtered memory session has no hosts entry for the server' '--add-host[= ]hindsight:10\.89\.9\.2'
has 'a filtered session kept the judge name' '(-e|--env)[ =]TOKENCRATE_JUDGE_URL=( |$)'
lacks 'a filtered session claims a route out of its own' 'TOKENCRATE_EGRESS='
run_logged agent-omp "${podman_files[@]}" "${filtered[@]}" --file compose/agent-peers.yaml --profile agent-omp
networks agent-omp session-agent-x filtered
run_logged agent-pi "${podman_files[@]}" "${filtered[@]}" --profile agent-pi
networks agent-pi session-agent-x
# A filtered browser UI keeps `ui`, where its forwarder, the model, and the
# judge reach it, and the judge's name.
run_logged agent-ui "${podman_files[@]}" "${filtered[@]}" --profile ui
networks agent-ui ui session-agent-x
has 'a filtered UI has no forward proxy' '(-e|--env)[ =]HTTPS_PROXY=http://tokencrate-proxy-agent-x:3128'
has 'a filtered UI lost the judge name' '(-e|--env)[ =]TOKENCRATE_JUDGE_URL=http://judge:8080'
has 'a filtered UI cannot tell its session interface' '(-e|--env)[ =]TOKENCRATE_SESSION_PROXY=10\.90\.0\.2( |$)'
# An offline session with --no-peers: its session network alone, the
# model and the memory server through the relay.
TOKENCRATE_MEMORY_ADDRESS=10.90.0.2 run_logged agent-pi "${podman_files[@]}" --file compose/agent-session.yaml \
  --file compose/agent-llama.yaml --file compose/agent-relay-memory.yaml --profile agent-pi
networks agent-pi session-agent-x
has 'a relayed session has no hosts entry for the memory server' '--add-host[= ]hindsight:10\.90\.0\.2'
lacks 'an offline relayed session got a forward proxy' 'https?_proxy='
# The session proxy: the default network first, so its session's bridge is
# created after forwarding was switched on, then the session network;
# hardened like every service, with IPv4 forwarding off in its namespace;
# the session's log for a proxy that forwards, /dev/null for a relay alone.
run_logged session-proxy "${podman_files[@]}" --file compose/session-proxy.yaml --profile session-proxy
networks session-proxy default session-agent-x
has 'the session proxy is not read-only' '--read-only'
has 'the session proxy does not use keep-id' 'keep-id'
has 'the session proxy forwards IPv4' '--sysctl[= ]net\.ipv4\.ip_forward=0( |$)'
lacks 'the session proxy replaces its image entrypoint' '--entrypoint'
lacks 'the session proxy binds a file its image holds' 'ERR_TOKENCRATE_DENIED'
has 'the session proxy has no configuration' "$TOKENCRATE_SESSION_DIR:/etc/tokencrate/egress-session:ro"
has 'the session proxy has no log' "$TOKENCRATE_PROXY_LOG:/var/log/tokencrate/egress.jsonl( |$)"
TOKENCRATE_PROXY_LOG='' run_logged session-proxy "${podman_files[@]}" --file compose/session-proxy.yaml \
  --file compose/session-proxy-offline.yaml --profile session-proxy
networks session-proxy agents session-agent-x
has 'a relay alone has no stand-in for its log' '/dev/null:/var/log/tokencrate/egress\.jsonl( |$)'
unset TOKENCRATE_SESSION_NETWORK TOKENCRATE_SESSION_DIR TOKENCRATE_PROXY_LOG TOKENCRATE_PROXY_ADDRESS
unset TOKENCRATE_EGRESS_PROXY TOKENCRATE_LLAMA_ADDRESS TOKENCRATE_MEMORY_ADDRESS

# The memory server: the internal agents and memory networks, read-only, keep-id.
run_logged hindsight "${podman_files[@]}" --profile memory
grep -Fq -- '--network=tokencrate_agents' "$network_log" \
  || { printf 'podman-compose compatibility: hindsight does not join the agents network\n' >&2; exit 1; }
grep -Fq -- '--network=tokencrate_memory' "$network_log" \
  || { printf 'podman-compose compatibility: hindsight does not join the memory network\n' >&2; exit 1; }
if grep -Eq -- '--network=tokencrate_(default|ui|ui-publish|dashboard|dashboard-publish)' "$network_log"; then
  printf 'podman-compose compatibility: hindsight joined a network other than agents and memory\n' >&2
  exit 1
fi
grep -Fq -- '--read-only' "$network_log" \
  || { printf 'podman-compose compatibility: hindsight is not read-only\n' >&2; exit 1; }
grep -Fq -- 'keep-id' "$network_log" \
  || { printf 'podman-compose compatibility: hindsight does not use keep-id\n' >&2; exit 1; }

# The judge server: the model, agents, and ui networks, internal all
# (sessions with a route out reach it through judge-forward), read-only,
# keep-id, and the GPU device only through a device overlay.
run_logged judge "${podman_files[@]}" --profile judge
networks judge model agents ui
grep -Fq -- '--read-only' "$network_log" \
  || { printf 'podman-compose compatibility: judge is not read-only\n' >&2; exit 1; }
grep -Fq -- 'keep-id' "$network_log" \
  || { printf 'podman-compose compatibility: judge does not use keep-id\n' >&2; exit 1; }
grep -Fq -- '--device' "$network_log" \
  || { printf 'podman-compose compatibility: judge has no GPU device with the CUDA overlay\n' >&2; exit 1; }
grep -Fq -- '--entrypoint' "$network_log" \
  || { printf 'podman-compose compatibility: judge keeps the router entrypoint\n' >&2; exit 1; }
# llama-server downloads a request's image URLs itself: each model service,
# on every backend, sits on internal networks alone.
run_logged llama "${podman_files[@]}"
networks llama model agents ui dashboard
run_logged judge --file compose.yaml --file compose/podman.yaml --env-file pins.env --profile judge
networks judge model agents ui
if grep -Fq -- '--device' "$network_log"; then
  printf 'podman-compose compatibility: judge has a GPU device without a device overlay\n' >&2
  exit 1
fi

# A model service on amd gets the one render node, ROCm also /dev/kfd, and
# the group overlay the caller's groups.
amd_files=(--file compose.yaml --file compose/llama-vulkan.yaml --file compose/judge-rocm.yaml
  --file compose/llama-render-group.yaml --file compose/podman.yaml --env-file pins.env)
run_logged llama "${amd_files[@]}"
test "$(grep -o -- '--device [^ ]*' "$network_log" | tr '\n' ' ')" = '--device /dev/dri/renderD128 ' \
  || { printf 'podman-compose compatibility: llama on Vulkan does not get the render node alone\n' >&2; exit 1; }
grep -Fq -- '--group-add keep-groups' "$network_log" \
  || { printf 'podman-compose compatibility: the render-group overlay kept no groups for llama\n' >&2; exit 1; }
networks llama model agents ui dashboard
run_logged judge "${amd_files[@]}" --profile judge
networks judge model agents ui
test "$(grep -o -- '--device [^ ]*' "$network_log" | tr '\n' ' ')" = '--device /dev/kfd --device /dev/dri/renderD128 ' \
  || { printf 'podman-compose compatibility: the ROCm judge does not get /dev/kfd and the render node\n' >&2; exit 1; }
if grep -Fq -- '--group-add' "$network_log"; then
  printf 'podman-compose compatibility: the judge got a group without its render-group overlay\n' >&2
  exit 1
fi

# podman-compose appends a device overlay's build arguments to compose.yaml's
# CPU ones; Podman keeps the last value, which must be the overlay's.
rm -f -- "$network_log"
FAKE_PODMAN_LOG=$network_log quiet podman-compose "${amd_files[@]}" --podman-path "$fake_engine" build llama
llama_tag=$(grep -o -- 'LLAMA_CPP_TAG=[^ ]*' "$network_log" | tail -n 1)
test "$llama_tag" = "LLAMA_CPP_TAG=$(sed -n 's/^LLAMA_CPP_VULKAN_TAG=//p' pins.env)" \
  || { printf 'podman-compose compatibility: the Vulkan build ends with %s\n' "$llama_tag" >&2; exit 1; }

run_logged llama "${podman_files[@]}"
networks llama model agents ui dashboard
grep -Fq -- '--device' "$network_log" \
  || { printf 'podman-compose compatibility: llama has no GPU device with the CUDA overlay\n' >&2; exit 1; }
grep -Fq -- 'keep-id' "$network_log" \
  || { printf 'podman-compose compatibility: llama does not use keep-id\n' >&2; exit 1; }

run_logged llama --file compose.yaml --file compose/podman.yaml --env-file pins.env
if grep -Fq -- '--device' "$network_log"; then
  printf 'podman-compose compatibility: llama has a GPU device without a device overlay\n' >&2
  exit 1
fi
grep -Eq -- '--network=tokencrate_ui(:|$| )' "$network_log" \
  || { printf 'podman-compose compatibility: llama does not join the ui network\n' >&2; exit 1; }
grep -Eq -- '--network=tokencrate_dashboard(:|$| )' "$network_log" \
  || { printf 'podman-compose compatibility: llama does not join the dashboard network\n' >&2; exit 1; }

# The dashboard services: the exporter and VictoriaMetrics on the internal
# dashboard network alone; Grafana also on dashboard-publish for its port.
for service in llama-exporter victoriametrics; do
  run_logged "$service" "${podman_files[@]}" --profile dashboard
  grep -Eq -- '--network=tokencrate_dashboard(:|$| )' "$network_log" \
    || { printf 'podman-compose compatibility: %s does not join the dashboard network\n' "$service" >&2; exit 1; }
  if grep -Eq -- '--network=tokencrate_(agents|default|ui|ui-publish|dashboard-publish)' "$network_log"; then
    printf 'podman-compose compatibility: %s joined a network other than dashboard\n' "$service" >&2
    exit 1
  fi
  grep -Fq -- '--read-only' "$network_log" \
    || { printf 'podman-compose compatibility: %s is not read-only\n' "$service" >&2; exit 1; }
done
# The GPU exporter: the dashboard network alone, the CDI device only
# through llama's CUDA overlay, and read-only like the rest.
run_logged gpu-exporter "${podman_files[@]}" --profile dashboard-gpu
grep -Eq -- '--network=tokencrate_dashboard(:|$| )' "$network_log" \
  || { printf 'podman-compose compatibility: gpu-exporter does not join the dashboard network\n' >&2; exit 1; }
grep -Fq -- '--device' "$network_log" \
  || { printf 'podman-compose compatibility: gpu-exporter has no GPU device with the CUDA overlay\n' >&2; exit 1; }
grep -Fq -- '--read-only' "$network_log" \
  || { printf 'podman-compose compatibility: gpu-exporter is not read-only\n' >&2; exit 1; }
run_logged gpu-exporter --file compose.yaml --file compose/podman.yaml --env-file pins.env --profile dashboard-gpu
if grep -Fq -- '--device' "$network_log"; then
  printf 'podman-compose compatibility: gpu-exporter has a GPU device without the CUDA overlay\n' >&2
  exit 1
fi
run_args=(--service-ports)
run_logged grafana "${podman_files[@]}" --profile dashboard
run_args=()
grep -Fq -- '--network=tokencrate_dashboard-publish' "$network_log" \
  || { printf 'podman-compose compatibility: grafana does not join the dashboard-publish network\n' >&2; exit 1; }
grep -Fq -- "-p 127.0.0.1:$LLM_DASHBOARD_PORT:8080" "$network_log" \
  || { printf 'podman-compose compatibility: grafana does not publish its port on loopback\n' >&2; exit 1; }
if grep -Eq -- '--network=tokencrate_(agents|default|ui|ui-publish)' "$network_log"; then
  printf 'podman-compose compatibility: grafana joined an agent or UI network\n' >&2
  exit 1
fi

# The browser UI sits on the ui network only, and with the egress overlay
# on ui and default; the forwarder publishes from ui-publish, which no
# agent joins. The wrapper starts both with `run` and sets the UI
# variables per start (here: a UI name and a host port with no meaning),
# so what the log shows is what a UI gets: the UI label from the Compose
# file (podman-compose ignores `run -l`) and, for the forwarder, the
# service port through --service-ports.
export TOKENCRATE_UI=x TOKENCRATE_UI_HOST_PORT=4299
run_args=(--name tokencrate-ui-x)
run_logged agent-ui "${podman_files[@]}" --profile ui
run_args=()
grep -Eq -- '--network=tokencrate_ui(:|$| )' "$network_log" \
  || { printf 'podman-compose compatibility: agent-ui does not join the ui network\n' >&2; exit 1; }
grep -Fq -- '--name=tokencrate-ui-x' "$network_log" \
  || { printf 'podman-compose compatibility: run --name did not name the container\n' >&2; exit 1; }
if grep -Eq -- '--network=tokencrate_(agents|default|ui-publish)' "$network_log"; then
  printf 'podman-compose compatibility: agent-ui joined a network other than ui\n' >&2
  exit 1
fi
grep -Fq -- '--label io.tokencrate.ui=x' "$network_log" \
  || { printf 'podman-compose compatibility: agent-ui carries no UI label\n' >&2; exit 1; }
run_logged agent-ui "${podman_files[@]}" --file compose/agent-egress.yaml --profile ui
grep -Eq -- '--network=tokencrate_ui(:|$| )' "$network_log" \
  || { printf 'podman-compose compatibility: an egress UI left the ui network\n' >&2; exit 1; }
grep -Fq -- '--network=tokencrate_default' "$network_log" \
  || { printf 'podman-compose compatibility: the egress overlay did not add default to agent-ui\n' >&2; exit 1; }
grep -Fq -- '--label io.tokencrate.ui-egress=1' "$network_log" \
  || { printf 'podman-compose compatibility: the egress overlay did not label agent-ui\n' >&2; exit 1; }
run_args=(--service-ports)
run_logged ui-forward "${podman_files[@]}" --profile ui
run_args=()
grep -Fq -- '--network=tokencrate_ui-publish' "$network_log" \
  || { printf 'podman-compose compatibility: ui-forward does not join the ui-publish network\n' >&2; exit 1; }
grep -Fq -- "-p 127.0.0.1:$TOKENCRATE_UI_HOST_PORT:8080" "$network_log" \
  || { printf 'podman-compose compatibility: run --service-ports did not publish the forwarder port on loopback\n' >&2; exit 1; }
grep -Eq -- '--network=tokencrate_ui(:|$| )' "$network_log" \
  || { printf 'podman-compose compatibility: ui-forward does not join the ui network\n' >&2; exit 1; }
if grep -Eq -- '--network=tokencrate_(agents|default)' "$network_log"; then
  printf 'podman-compose compatibility: ui-forward joined the agents or default network\n' >&2
  exit 1
fi

# A port forwarder publishes what `run --publish` names, on loopback
# (publish.publish_arguments), from port-publish alone; the wrapper joins it
# to its target's network afterwards (publish.start). It carries no
# published port of its own, and no setting reaches its run arguments.
export TOKENCRATE_PUBLISH_TARGET=10.89.0.5 TOKENCRATE_PUBLISH=4298:5000
run_args=(--publish 127.0.0.1:4298:5000)
run_logged port-forward "${podman_files[@]}" --profile publish
run_args=()
grep -Fq -- "-p 127.0.0.1:4298:5000" "$network_log" \
  || { printf 'podman-compose compatibility: run --publish did not publish the port forwarder on loopback\n' >&2; exit 1; }
others=$(grep -Eo -- '--network=tokencrate_[a-z-]+' "$network_log" | grep -Ev -- '_port-publish$' || true)
grep -Fq -- '--network=tokencrate_port-publish' "$network_log" && [[ -z "$others" ]] \
  || { printf 'podman-compose compatibility: port-forward must join port-publish alone, joined %s\n' "$others" >&2; exit 1; }
if [[ "$(grep -o -- '-p ' "$network_log" | wc -l)" != 1 ]]; then
  printf 'podman-compose compatibility: port-forward published a port the run did not name\n' >&2
  exit 1
fi

# The model services' forwarders: the default network first, then `model`,
# hardened, with IPv4 forwarding off, each naming its service.
for service in llama judge; do
  run_logged "$service-forward" "${podman_files[@]}" --profile judge
  networks "$service-forward" default model
  has "$service-forward is not read-only" '--read-only'
  has "$service-forward does not use keep-id" 'keep-id'
  has "$service-forward forwards IPv4" '--sysctl[= ]net\.ipv4\.ip_forward=0( |$)'
  has "$service-forward does not forward to $service" "(-e|--env)[ =]TOKENCRATE_PUBLISH_TARGET=$service( |$)"
done

printf 'TokenCrate podman-compose 1.6 compatibility checks passed.\n'
