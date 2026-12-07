#!/usr/bin/env bash
# The static gate (no container engine, no model): syntax and lint for the shell files, Ruff for
# the package and the tests, the unit tests (the repository contracts among
# them), the podman-compose parser, and a Compose render with every
# installed engine.
set -Eeuo pipefail

PROJECT_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
readonly PROJECT_ROOT
cd "$PROJECT_ROOT"

python_bin=python3
command -v python3 >/dev/null 2>&1 || python_bin=python
if ! command -v "$python_bin" >/dev/null 2>&1; then
  printf 'static: required command is unavailable: python3\n' >&2
  exit 1
fi

# TOKENCRATE_STATIC_STRICT=1 turns every optional-tool skip below into a
# hard failure. CI sets it so a missing tool cannot silently narrow the gate.
skip() {
  if [[ "${TOKENCRATE_STATIC_STRICT:-0}" == 1 ]]; then
    printf 'static: STRICT: %s\n' "$1" >&2
    exit 1
  fi
  printf 'SKIPPED: %s\n' "$1"
}

shell_files=(
  bin/tokencrate
  services/agents/entrypoint.sh
  services/agents/agent-check.sh
  config/features/browser/playwright-cli
  config/features/display/tokencrate-display
  config/features/godot/godot
  tests/podman-compose.sh
  tests/static.sh
  tests/fixtures/podman-compose-bin/podman
  tests/fixtures/engine-bin/nvidia-smi
)
for file in "${shell_files[@]}"; do
  bash -n "$file"
done
for file in config/features/guard/loop/*.js config/features/judge/judge/*.js config/features/roles/extension/work/*.js \
  config/features/refs/refs/*.js; do
  node --check "$file"
done
node --check config/features/godot/godot-serve
node --check config/features/metrics/timings/index.js
node --check services/agents/ui-forward.js
node --check services/dashboard/llama-exporter.js
node --check tokencrate/stats/pages/live.js
node --check tokencrate/stats/pages/stats.js
node --check tokencrate/stats/pages/vendor/uPlot.iife.js

# Each module imports on its own, subpackages included: the unit tests
# import them in one order, which can hide an import cycle that another
# entry point runs into.
while IFS= read -r file; do
  module=${file%.py}
  module=${module%/__init__}
  module=${module//\//.}
  [[ "$module" == *.__main__ ]] || "$python_bin" -c "import $module"
done < <(find tokencrate -name '*.py' | sort)
# unittest reports a skipped test in its summary line and still exits 0;
# strict mode treats the skip like a missing tool.
unittest_log=$(mktemp)
trap 'rm -f -- "$unittest_log"' EXIT
"$python_bin" -m unittest discover -s tests -t . -p 'test_*.py' 2>&1 | tee "$unittest_log" >&2
unittest_summary=$(tail -n 1 "$unittest_log")
[[ "$unittest_summary" != *skipped=* ]] || skip "unit tests: $unittest_summary"

if command -v ruff >/dev/null 2>&1; then
  ruff check tokencrate tests tests/fixtures/engine-bin/docker
  ruff format --check tokencrate tests tests/fixtures/engine-bin/docker
else
  skip 'Ruff lint and format check (ruff not found)'
fi

compose_validated=false
if command -v podman-compose >/dev/null 2>&1; then
  # Renders every file combination with the pinned podman-compose parser
  # and checks the network placement; the Docker render below is the
  # other parser.
  bash tests/podman-compose.sh
  compose_validated=true
else
  skip 'podman-compose 1.6 compatibility (podman-compose not found)'
fi

if command -v shellcheck >/dev/null 2>&1; then
  shellcheck "${shell_files[@]}"
else
  skip 'ShellCheck lint (shellcheck not found; syntax checks only)'
fi

# No tracked file may name a machine-specific host path. /home/agent and
# /home/hindsight, the fixed homes inside the agent and memory-server
# containers, are the allowed /home literals; each match is printed on its
# own line so that a line can hold both. Binary files are skipped.
# The first alternative is spelled with a class so it does not match this
# script. Without a work tree (a `git archive` extract) the whole directory
# is scanned.
scan_paths() {
  if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    git ls-files -z
  else
    printf '.\0'
  fi
}
if scan_paths | xargs -0 grep -rsnoIHE '/mnt/host[s]hare|/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+' \
  | grep -Ev ':/home/(agent|hindsight)$'; then
  printf 'static: machine-specific absolute host paths remain\n' >&2
  exit 1
fi

# The pi service builds a Dockerfile the wrapper renders per feature
# selection; render the empty selection so Compose can resolve the path.
TOKENCRATE_FEATURES_TAG=$("$python_bin" -c 'from tokencrate import PROJECT_ROOT, features; print(features.render(PROJECT_ROOT, PROJECT_ROOT / "build", features.select(PROJECT_ROOT, "")))')
export TOKENCRATE_FEATURES_TAG
# The Compose files require every setting and the five values the wrapper
# derives on each call (compose.yaml, the interpolation note); the render
# exports the documented defaults from the reference, which bin/tokencrate
# keeps shell-literal.
set -a
# shellcheck source=/dev/null
. ./.env.example
set +a
export TOKENCRATE_HOME_OWNER=U
export TOKENCRATE_JUDGE_TIMEOUT_MS=5000
export TOKENCRATE_ROOT="$PROJECT_ROOT"
HOST_UID=$(id -u)
HOST_GID=$(id -g)
export HOST_UID HOST_GID

# Render the Compose files with the Docker Compose parser (the Podman one
# ran above); Compose interpolates every image tag from pins.env itself.
render_compose() {
  local engine=$1
  shift
  local output
  # Shown only on failure: podman-compose warns about every unused network.
  output=$("$engine" compose "$@" --env-file pins.env config 2>&1 >/dev/null) \
    || { printf '%s\n' "$output" >&2; return 1; }
}

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  compose_validated=true
  # Every pair of backends of the model services (engine.model_files: no
  # overlay for a service on the CPU), with the judge's Compose profile, and the
  # render-group overlays of AMD nodes; the node and group are examples.
  for llama in cuda vulkan rocm cpu; do
    for judge in cuda vulkan rocm cpu; do
      files=(--file compose.yaml)
      [[ "$llama" == cpu ]] || files+=(--file "compose/llama-$llama.yaml")
      [[ "$judge" == cpu ]] || files+=(--file "compose/judge-$judge.yaml")
      TOKENCRATE_AMD_RENDER_NODE=/dev/dri/renderD128 \
        render_compose docker "${files[@]}" --file compose/docker.yaml --profile judge
    done
  done
  TOKENCRATE_AMD_RENDER_NODE=/dev/dri/renderD128 TOKENCRATE_AMD_RENDER_GROUP=989 render_compose docker \
    --file compose.yaml --file compose/llama-vulkan.yaml --file compose/judge-rocm.yaml \
    --file compose/llama-render-group.yaml --file compose/judge-render-group.yaml --file compose/docker.yaml \
    --profile judge
  render_compose docker --file compose.yaml --file compose/docker.yaml
  render_compose docker --file compose.yaml --file compose/llama-cuda.yaml --file compose/docker.yaml \
    --file compose/agent-egress.yaml --profile agent-pi --profile agent-omp
  TOKENCRATE_LLAMA_ADDRESS=10.89.0.3 render_compose docker --file compose.yaml --file compose/llama-cuda.yaml \
    --file compose/docker.yaml --file compose/agent-egress.yaml --file compose/agent-llama.yaml \
    --profile agent-pi --profile agent-omp --profile ui
  render_compose docker --file compose.yaml --file compose/docker.yaml --profile ui
  render_compose docker --file compose.yaml --file compose/docker.yaml --profile dashboard
  render_compose docker --file compose.yaml --file compose/llama-cuda.yaml --file compose/docker.yaml \
    --profile dashboard --profile dashboard-gpu
  render_compose docker --file compose.yaml --file compose/docker.yaml --profile memory
  TOKENCRATE_LLAMA_ADDRESS=10.89.0.3 TOKENCRATE_MEMORY_ADDRESS=10.89.9.2 render_compose docker --file compose.yaml \
    --file compose/docker.yaml --file compose/agent-egress.yaml --file compose/agent-llama.yaml \
    --file compose/agent-memory.yaml --profile agent-pi --profile memory
  TOKENCRATE_RENDER_NODE=/dev/dri/renderD128 TOKENCRATE_RENDER_GROUP=989 render_compose docker --file compose.yaml \
    --file compose/docker.yaml --file compose/agent-render-node.yaml --file compose/agent-render-group.yaml \
    --profile agent-pi --profile ui
  # llama-server downloads a request's image URLs itself: each model service,
  # on every backend, sits on internal networks alone.
  for files in 'compose/llama-cuda.yaml compose/judge-cuda.yaml' 'compose/llama-rocm.yaml compose/judge-vulkan.yaml' ''; do
    # shellcheck disable=SC2086
    TOKENCRATE_AMD_RENDER_NODE=/dev/dri/renderD128 docker compose --file compose.yaml \
      ${files:+--file ${files% *} --file ${files#* }} --file compose/docker.yaml --profile judge --env-file pins.env \
      config --format json 2>/dev/null | "$python_bin" -c '
import json, sys
config = json.load(sys.stdin)
for name in ("llama", "judge"):
    joined = config["services"][name]["networks"]
    assert all(config["networks"][network].get("internal") for network in joined), (name, joined)
' || { printf 'static: a model service sits on a network with a route out (%s)\n' "${files:-cpu}" >&2; exit 1; }
  done
  # Every agent container loads Docker's seccomp profile and gets the
  # memory limit of .env (tests/podman-compose.sh checks the Podman run).
  TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x docker compose --file compose.yaml \
    --file compose/docker.yaml --file compose/agent-session.yaml --profile agent-pi --profile agent-omp --profile ui \
    --env-file pins.env config --format json 2>/dev/null \
    | TOKENCRATE_SECCOMP="seccomp=$PROJECT_ROOT/services/agents/seccomp.json" "$python_bin" -c '
import json, os, sys
config = json.load(sys.stdin)
for name in ("agent-pi", "agent-omp", "agent-ui"):
    service = config["services"][name]
    assert os.environ["TOKENCRATE_SECCOMP"] in service.get("security_opt", []), (name, service.get("security_opt"))
    assert service.get("mem_limit"), (name, "mem_limit")
' || { printf "static: an agent container lacks Docker's seccomp profile or the memory limit\n" >&2; exit 1; }
  # A session on its own network beside its proxy (tests/podman-compose.sh
  # checks the same placements with the other parser, in order): each
  # service joins exactly the networks named, by their Compose keys.
  placed() {
    local service=$1 expected=$2 joined
    shift 2
    joined=$(docker compose "$@" --env-file pins.env config --format json 2>/dev/null | "$python_bin" -c \
      'import json, sys; print(" ".join(sorted(json.load(sys.stdin)["services"][sys.argv[1]]["networks"])))' \
      "$service") || { render_compose docker "$@"; return 1; }
    [[ "$joined" == "$expected" ]] \
      || { printf 'static: %s joined [%s], expected [%s]\n' "$service" "$joined" "$expected" >&2; return 1; }
  }
  (
    export TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x TOKENCRATE_SESSION_DIR=/tmp
    export TOKENCRATE_PROXY_LOG=/dev/null TOKENCRATE_PROXY_ADDRESS=10.90.0.2
    export TOKENCRATE_EGRESS_PROXY=http://tokencrate-proxy-agent-x:3128
    export TOKENCRATE_LLAMA_ADDRESS=10.90.0.2 TOKENCRATE_MEMORY_ADDRESS=10.89.9.2
    base=(--file compose.yaml --file compose/docker.yaml)
    filtered=("${base[@]}" --file compose/agent-session.yaml --file compose/agent-filtered.yaml)
    placed agent-pi 'filtered memory session' "${filtered[@]}" --file compose/agent-peers.yaml \
      --file compose/agent-llama.yaml --file compose/agent-memory.yaml --profile agent-pi
    placed agent-omp 'filtered session' "${filtered[@]}" --file compose/agent-peers.yaml --profile agent-omp
    placed agent-pi 'session' "${filtered[@]}" --profile agent-pi
    placed agent-ui 'session ui' "${filtered[@]}" --profile ui
    placed agent-pi 'session' "${base[@]}" --file compose/agent-session.yaml --file compose/agent-llama.yaml \
      --file compose/agent-relay-memory.yaml --profile agent-pi
    placed agent-pi 'session' "${base[@]}" --file compose/agent-egress.yaml --file compose/agent-session.yaml \
      --file compose/agent-llama.yaml --profile agent-pi
    placed agent-pi 'default memory' "${base[@]}" --file compose/agent-egress.yaml --file compose/agent-llama.yaml \
      --file compose/agent-memory.yaml --profile agent-pi
    placed session-proxy 'default session' "${base[@]}" --file compose/session-proxy.yaml --profile session-proxy
    placed session-proxy 'agents session' "${base[@]}" --file compose/session-proxy.yaml \
      --file compose/session-proxy-offline.yaml --profile session-proxy
    # The model services on internal networks alone, their forwarders on
    # the default network and `model`.
    placed llama 'agents dashboard model ui' "${base[@]}"
    placed judge 'agents model ui' "${base[@]}" --profile judge
    placed llama-forward 'default model' "${base[@]}"
    placed judge-forward 'default model' "${base[@]}" --profile judge
  )
fi

if [[ "$compose_validated" != true ]]; then
  skip 'compose validation (neither podman-compose nor Docker Compose found)'
fi

printf 'TokenCrate static checks passed.\n'
