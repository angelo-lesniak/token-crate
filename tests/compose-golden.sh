#!/usr/bin/env bash
# Golden renders of the Compose files. For each file combination that
# tests/static.sh and tests/podman-compose.sh render, the goldens in
# tests/fixtures/compose-golden/ hold the Docker Compose `config --format
# json` output, podman-compose's `config` output, or the podman calls
# podman-compose makes for a `run` or `build` through the fake engine, every
# argument in order. index.tsv names each combination by id with its
# variables, files, and command. The checkout, the scratch directory, the
# host user and group, the feature tag, and the per-call names and hashes
# are placeholders, so a render depends on the tracked tree alone.
#
#   bash tests/compose-golden.sh            compare, fail on any difference
#   bash tests/compose-golden.sh --update   rewrite the goldens
#
# COMPOSE_GOLDEN_JOBS renders at a time, one per processor by default.
# Each render runs with an empty environment plus the variables named
# here, so neither the caller's settings nor a secret reaches a golden. A
# Compose version other than the one in versions.txt renders differently
# for reasons of its own: that parser's goldens are then not compared, and
# the script says so.
set -Eeuo pipefail

PROJECT_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
readonly PROJECT_ROOT
cd "$PROJECT_ROOT"

update=false
case "${1:-}" in
  --update) update=true ;;
  '') ;;
  *)
    printf 'usage: bash tests/compose-golden.sh [--update]\n' >&2
    exit 2
    ;;
esac

python_bin=python3
command -v python3 >/dev/null 2>&1 || python_bin=python
command -v podman-compose >/dev/null 2>&1 \
  || { printf 'compose-golden: podman-compose is required\n' >&2; exit 1; }
docker compose version >/dev/null 2>&1 \
  || { printf 'compose-golden: Docker Compose is required\n' >&2; exit 1; }
docker_version=$(docker compose version --short)
podman_compose_version=$(podman-compose --version 2>/dev/null | sed -n 's/^podman-compose version //p')

goldens=$PROJECT_ROOT/tests/fixtures/compose-golden
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
out="$work/out"
# Bind sources of the podman-compose renders (podman-compose creates a
# missing one), as tests/podman-compose.sh points them.
test_root="$work/root"
mkdir -p "$out" "$test_root/models" "$test_root/agents/pi" "$test_root/skills" "$test_root/local-skills" \
  "$test_root/project" "$test_root/session"
# podman-compose creates a missing bind source as a directory, and `up`
# cannot write build/models.ini over one: it renders in a copy.
checkout="$test_root/checkout"
mkdir -p "$checkout"
cp -R -- compose.yaml compose pins.env "$checkout/"
ln -s -- "$PROJECT_ROOT/config" "$PROJECT_ROOT/services" "$checkout/"
touch "$test_root/egress.jsonl"
printf 'ANTHROPIC_API_KEY=sk-fixture-not-a-key\n' > "$test_root/cloud-keys"
fake_engine="$PROJECT_ROOT/tests/fixtures/podman-compose-bin/podman"
chmod +x "$fake_engine"

# Stand-ins for the host user and group, replaced by placeholders.
readonly HOST_UID=59001 HOST_GID=59002
features_tag=$("$python_bin" -c 'import pathlib, sys; from tokencrate import PROJECT_ROOT, features; print(features.render(PROJECT_ROOT, pathlib.Path(sys.argv[1], "build"), features.select(PROJECT_ROOT, "")))' "$checkout")

# The settings at their documented defaults (.env.example is shell-literal)
# and the values the wrapper derives on each call (Engine.compose), per
# engine.
mapfile -t reference < <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' .env.example)
cd "$checkout"
common_env=("${reference[@]}" COMPOSE_PROJECT_NAME=tokencrate TOKENCRATE_JUDGE_TIMEOUT_MS=5000
  "TOKENCRATE_ROOT=$checkout" "HOST_UID=$HOST_UID" "HOST_GID=$HOST_GID" "TOKENCRATE_FEATURES_TAG=$features_tag"
  COMPOSE_REMOVE_ORPHANS=false)
docker_env=("${common_env[@]}" "TOKENCRATE_HOME_OWNER=uid=$HOST_UID,gid=$HOST_GID")
podman_env=("${common_env[@]}" TOKENCRATE_HOME_OWNER=U BUILDAH_FORMAT=docker
  "LLM_WEIGHTS_DIR=$test_root/models" "LLM_AGENTS_DIR=$test_root/agents"
  "TOKENCRATE_AGENT_HOME=$test_root/agent-home" "LLM_SKILLS_DIR=$test_root/skills"
  "LLM_LOCAL_SKILLS_DIR=$test_root/local-skills" "LLM_AGENT_PROJECT_DIR=$test_root/project"
  TOKENCRATE_AMD_RENDER_NODE=/dev/dri/renderD128 TOKENCRATE_AMD_RENDER_GROUP=keep-groups)

# normalize <json|argv|yaml> <raw> <golden>: placeholders for the values
# that differ between machines and calls; JSON and argv one value a line.
normalize() {
  GOLDEN_ROOT=$checkout GOLDEN_TEST_ROOT=$test_root GOLDEN_FEATURES_TAG=$features_tag \
    GOLDEN_UID=$HOST_UID GOLDEN_GID=$HOST_GID "$python_bin" -c '
import json, os, re, shlex, sys

kind, source, target = sys.argv[1:]
values = sorted(
    ((os.environ[name], placeholder) for name, placeholder in (
        ("GOLDEN_TEST_ROOT", "<TEST_ROOT>"), ("GOLDEN_ROOT", "<ROOT>"), ("GOLDEN_FEATURES_TAG", "<FEATURES_TAG>"))),
    key=lambda pair: -len(pair[0]),
)

def norm(text):
    for value, placeholder in values:
        text = text.replace(value, placeholder)
    text = re.sub(r"\b" + os.environ["GOLDEN_UID"] + r"\b", "<HOST_UID>", text)
    text = re.sub(r"\b" + os.environ["GOLDEN_GID"] + r"\b", "<HOST_GID>", text)
    text = re.sub(r"(io\.podman\.compose\.config-hash=)[0-9a-f]{64}", r"\1<CONFIG_HASH>", text)
    return re.sub(r"(_tmp)[0-9]+\b", r"\1<N>", text)

def walk(value):
    if isinstance(value, dict):
        return {norm(key): walk(item) for key, item in value.items()}
    if isinstance(value, list):
        return [walk(item) for item in value]
    return norm(value) if isinstance(value, str) else value

with open(source, encoding="utf-8") as handle:
    raw = handle.read()
if kind == "json":
    text = json.dumps(walk(json.loads(raw)), indent=2, ensure_ascii=False) + "\n"
elif kind == "argv":
    calls = [walk(shlex.split(line)) for line in raw.splitlines() if line.strip()]
    text = json.dumps(calls, indent=1, ensure_ascii=False) + "\n"
else:
    text = norm(raw)
with open(target, "w", encoding="utf-8") as handle:
    handle.write(text)
' "$@"
}

declare -A seen=()
index="$work/index.tsv"
printf 'id\tparser\tvariables\tfiles and profiles\tcommand\n' > "$index"

# render <id> <parser> <command...>: one render into $out, run in the
# background; a failure leaves its output in $work/failed-<id>.
render() {
  local id=$1 parser=$2 raw="$work/raw-$1" log="$work/log-$1"
  shift 2
  local -a variables=("${@:1:$render_variables}") files=("${@:$((render_variables + 1)):$render_files}")
  local -a command=("${@:$((render_variables + render_files + 1))}")
  local kind=argv target="$out/$id.argv.json" status=0
  if [[ "$parser" == docker ]]; then
    kind=json target="$out/$id.json"
    env -i PATH="$PATH" HOME="$HOME" "${docker_env[@]}" "${variables[@]}" \
      docker compose "${files[@]}" --env-file pins.env config --format json >"$raw" 2>"$work/err-$id" || status=$?
  elif [[ "${command[0]}" == config ]]; then
    kind=yaml target="$out/$id.yaml"
    env -i PATH="$PATH" HOME="$HOME" "${podman_env[@]}" "${variables[@]}" \
      podman-compose "${files[@]}" --env-file pins.env --podman-path "$fake_engine" config >"$raw" 2>"$work/err-$id" \
      || status=$?
  else
    raw=$log
    env -i PATH="$PATH" HOME="$HOME" "${podman_env[@]}" "${variables[@]}" FAKE_PODMAN_LOG="$log" \
      podman-compose "${files[@]}" --env-file pins.env --podman-path "$fake_engine" "${command[@]}" \
      >/dev/null 2>"$work/err-$id" || status=$?
  fi
  if ((status == 0)); then
    normalize "$kind" "$raw" "$target" 2>>"$work/err-$id" || status=$?
  fi
  ((status == 0)) || mv -- "$work/err-$id" "$work/failed-$id"
}

declare -A seen=()
index="$work/index.tsv"
printf 'id\tparser\tvariables\tfiles and profiles\tcommand\n' > "$index"
parallel=${COMPOSE_GOLDEN_JOBS:-$(nproc)}

# golden <id> <docker|podman> [VARIABLE=value...] -- <files and profiles...> [-- <command...>]
# Renders one combination: `config` unless a command is given (podman only).
golden() {
  local id=$1 parser=$2
  shift 2
  local -a variables=() files=() command=(config)
  while [[ "$1" != -- ]]; do
    variables+=("$1")
    shift
  done
  shift
  while (($#)) && [[ "$1" != -- ]]; do
    files+=("$1")
    shift
  done
  if (($#)); then
    shift
    command=("$@")
  fi
  [[ -z "${seen[$id]:-}" ]] || { printf 'compose-golden: duplicate id %s\n' "$id" >&2; exit 1; }
  seen[$id]=1
  printf '%s\t%s\t%s\t%s\t%s\n' "$id" "$parser" "${variables[*]}" "${files[*]}" "${command[*]}" >> "$index"
  while (($(jobs -rp | wc -l) >= parallel)); do
    wait -n || true
  done
  render_variables=${#variables[@]} render_files=${#files[@]} \
    render "$id" "$parser" "${variables[@]}" "${files[@]}" "${command[@]}" &
}

# Docker Compose: the renders of tests/static.sh.
amd_node=TOKENCRATE_AMD_RENDER_NODE=/dev/dri/renderD128
for llama in cuda vulkan rocm cpu; do
  for judge in cuda vulkan rocm cpu; do
    files=(--file compose.yaml)
    [[ "$llama" == cpu ]] || files+=(--file "compose/llama-$llama.yaml")
    [[ "$judge" == cpu ]] || files+=(--file "compose/judge-$judge.yaml")
    golden "docker-llama-$llama-judge-$judge" docker "$amd_node" -- "${files[@]}" --file compose/docker.yaml \
      --profile judge
  done
done
golden docker-amd-render-groups docker "$amd_node" TOKENCRATE_AMD_RENDER_GROUP=989 -- --file compose.yaml \
  --file compose/llama-vulkan.yaml --file compose/judge-rocm.yaml --file compose/llama-render-group.yaml \
  --file compose/judge-render-group.yaml --file compose/docker.yaml --profile judge
golden docker-base docker -- --file compose.yaml --file compose/docker.yaml
golden docker-llama-cuda-metrics docker -- --file compose.yaml --file compose/llama-cuda.yaml \
  --file compose/llama-metrics.yaml --file compose/docker.yaml
golden docker-session-relay-ui docker TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x \
  TOKENCRATE_LLAMA_ADDRESS=10.90.0.2 -- --file compose.yaml --file compose/llama-cuda.yaml --file compose/docker.yaml \
  --file compose/agent-session.yaml --file compose/agent-llama.yaml --profile agent-pi --profile ui
golden docker-ui docker -- --file compose.yaml --file compose/docker.yaml --profile ui
golden docker-agent-render-group docker TOKENCRATE_RENDER_NODE=/dev/dri/renderD128 TOKENCRATE_RENDER_GROUP=989 -- \
  --file compose.yaml --file compose/docker.yaml --file compose/agent-render-node.yaml \
  --file compose/agent-render-group.yaml --profile agent-pi --profile ui
golden docker-session-offline-ui docker TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x -- \
  --file compose.yaml --file compose/docker.yaml --file compose/agent-session.yaml --profile agent-pi --profile ui
# The placements of tests/static.sh (`placed`), with the variables of one
# session start.
session=(TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x TOKENCRATE_SESSION_DIR=/tmp
  TOKENCRATE_PROXY_LOG=/dev/null TOKENCRATE_PROXY_ADDRESS=10.90.0.2
  TOKENCRATE_EGRESS_PROXY=http://tokencrate-proxy-agent-x:3128 TOKENCRATE_LLAMA_ADDRESS=10.90.0.2)
base=(--file compose.yaml --file compose/docker.yaml)
filtered=("${base[@]}" --file compose/agent-session.yaml --file compose/agent-filtered.yaml)
golden docker-session-filtered-pi docker "${session[@]}" -- "${filtered[@]}" --profile agent-pi
golden docker-session-filtered-ui docker "${session[@]}" -- "${filtered[@]}" --profile ui
golden docker-session-relay-pi docker "${session[@]}" -- "${base[@]}" --file compose/agent-session.yaml \
  --file compose/agent-llama.yaml --profile agent-pi
golden docker-session-proxy docker "${session[@]}" -- "${base[@]}" --file compose/session-proxy.yaml \
  --profile session-proxy
golden docker-session-proxy-offline docker "${session[@]}" -- "${base[@]}" --file compose/session-proxy.yaml \
  --file compose/session-proxy-offline.yaml --profile session-proxy
golden docker-session-env-judge docker "${session[@]}" -- "${base[@]}" --profile judge

# podman-compose `config`: the renders of tests/podman-compose.sh.
for llama in cuda vulkan rocm cpu; do
  for judge in cuda vulkan rocm cpu; do
    files=(--file compose.yaml)
    [[ "$llama" == cpu ]] || files+=(--file "compose/llama-$llama.yaml")
    [[ "$judge" == cpu ]] || files+=(--file "compose/judge-$judge.yaml")
    golden "podman-llama-$llama-judge-$judge" podman -- "${files[@]}" --file compose/podman.yaml --profile judge
  done
done
golden podman-amd-render-groups podman -- --file compose.yaml --file compose/llama-vulkan.yaml \
  --file compose/judge-rocm.yaml --file compose/llama-render-group.yaml --file compose/judge-render-group.yaml \
  --file compose/podman.yaml --profile judge
golden podman-llama-cuda podman -- --file compose.yaml --file compose/llama-cuda.yaml --file compose/podman.yaml
golden podman-llama-cuda-metrics podman -- --file compose.yaml --file compose/llama-cuda.yaml \
  --file compose/llama-metrics.yaml --file compose/podman.yaml
golden podman-session-relay-ui podman TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x \
  TOKENCRATE_LLAMA_ADDRESS=10.90.0.2 -- --file compose.yaml --file compose/llama-cuda.yaml --file compose/podman.yaml \
  --file compose/agent-session.yaml --file compose/agent-llama.yaml --profile agent-pi --profile ui
golden podman-ui podman -- --file compose.yaml --file compose/podman.yaml --profile ui
golden podman-session-filtered-relay-ui podman TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x \
  TOKENCRATE_EGRESS_PROXY=http://tokencrate-proxy-agent-x:3128 TOKENCRATE_PROXY_ADDRESS=10.90.0.2 \
  TOKENCRATE_LLAMA_ADDRESS=10.90.0.2 -- --file compose.yaml --file compose/podman.yaml \
  --file compose/agent-session.yaml --file compose/agent-filtered.yaml --file compose/agent-llama.yaml \
  --profile agent-pi --profile ui
golden podman-session-relay-pi podman TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x \
  TOKENCRATE_LLAMA_ADDRESS=10.90.0.2 -- --file compose.yaml --file compose/podman.yaml \
  --file compose/agent-session.yaml --file compose/agent-llama.yaml --profile agent-pi
golden podman-session-proxy podman TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x TOKENCRATE_SESSION_DIR=/tmp \
  TOKENCRATE_PROXY_LOG=/dev/null -- --file compose.yaml --file compose/podman.yaml --file compose/session-proxy.yaml \
  --profile session-proxy
golden podman-session-proxy-offline podman TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x \
  TOKENCRATE_SESSION_DIR=/tmp -- --file compose.yaml --file compose/podman.yaml --file compose/session-proxy.yaml \
  --file compose/session-proxy-offline.yaml --profile session-proxy
golden podman-agent-render-node podman TOKENCRATE_RENDER_NODE=/dev/dri/renderD128 -- --file compose.yaml \
  --file compose/podman.yaml --file compose/agent-render-node.yaml --profile agent-pi --profile ui
golden podman-agent-render-group podman TOKENCRATE_RENDER_NODE=/dev/dri/renderD128 \
  TOKENCRATE_RENDER_GROUP=keep-groups -- --file compose.yaml --file compose/podman.yaml \
  --file compose/agent-render-node.yaml --file compose/agent-render-group.yaml --profile agent-pi --profile ui

# podman-compose `run` and `build`: the podman calls of tests/podman-compose.sh,
# in its order and with the variables set at each.
podman_files=(--file compose.yaml --file compose/llama-cuda.yaml --file compose/judge-cuda.yaml
  --file compose/podman.yaml)
amd_files=(--file compose.yaml --file compose/llama-vulkan.yaml --file compose/judge-rocm.yaml
  --file compose/llama-render-group.yaml --file compose/podman.yaml)
run=(run --rm --no-deps -T)
golden podman-run-agent-pi podman -- "${podman_files[@]}" --profile agent-pi -- "${run[@]}" agent-pi
for service in agent-pi agent-ui; do
  golden "podman-run-$service-render-node" podman TOKENCRATE_RENDER_NODE=/dev/dri/renderD128 \
    TOKENCRATE_RENDER_GROUP=keep-groups -- "${podman_files[@]}" --file compose/agent-render-node.yaml \
    --profile agent-pi --profile ui -- "${run[@]}" "$service"
  golden "podman-run-$service-render-group" podman TOKENCRATE_RENDER_NODE=/dev/dri/renderD128 \
    TOKENCRATE_RENDER_GROUP=keep-groups -- "${podman_files[@]}" --file compose/agent-render-node.yaml \
    --file compose/agent-render-group.yaml --profile agent-pi --profile ui -- "${run[@]}" "$service"
done
golden podman-run-agent-pi-cloud-keys podman -- "${podman_files[@]}" --profile agent-pi -- "${run[@]}" \
  -v "$test_root/cloud-keys:/etc/tokencrate/cloud-keys:ro" agent-pi
golden podman-run-agent-pi-memory podman -- "${podman_files[@]}" --profile agent-pi -- "${run[@]}" \
  -v "$test_root/memory:/home/agent/.pi/agent/memory" agent-pi
session=(TOKENCRATE_SESSION_NETWORK=tokencrate_session-agent-x "TOKENCRATE_SESSION_DIR=$test_root/session"
  "TOKENCRATE_PROXY_LOG=$test_root/egress.jsonl" TOKENCRATE_PROXY_ADDRESS=10.90.0.2
  TOKENCRATE_EGRESS_PROXY=http://tokencrate-proxy-agent-x:3128 TOKENCRATE_LLAMA_ADDRESS=10.90.0.2)
filtered=(--file compose/agent-session.yaml --file compose/agent-filtered.yaml)
golden podman-run-filtered-relay-pi podman "${session[@]}" -- "${podman_files[@]}" "${filtered[@]}" \
  --file compose/agent-llama.yaml --profile agent-pi -- "${run[@]}" agent-pi
golden podman-run-filtered-pi podman "${session[@]}" -- "${podman_files[@]}" "${filtered[@]}" --profile agent-pi -- \
  "${run[@]}" agent-pi
golden podman-run-filtered-ui podman "${session[@]}" -- "${podman_files[@]}" "${filtered[@]}" --profile ui -- \
  "${run[@]}" agent-ui
golden podman-run-offline-relay-pi podman "${session[@]}" -- "${podman_files[@]}" --file compose/agent-session.yaml \
  --file compose/agent-llama.yaml --profile agent-pi -- "${run[@]}" agent-pi
golden podman-run-offline-relay-pi-judge podman "${session[@]}" -- "${podman_files[@]}" \
  --file compose/agent-session.yaml --file compose/agent-llama.yaml --profile agent-pi -- "${run[@]}" \
  -e TOKENCRATE_JUDGE_URL=http://10.90.0.2:8081 agent-pi
golden podman-run-session-proxy podman "${session[@]}" -- "${podman_files[@]}" --file compose/session-proxy.yaml \
  --profile session-proxy -- "${run[@]}" session-proxy
golden podman-run-session-proxy-offline podman "${session[@]}" TOKENCRATE_PROXY_LOG= -- "${podman_files[@]}" \
  --file compose/session-proxy.yaml --file compose/session-proxy-offline.yaml --profile session-proxy -- \
  "${run[@]}" session-proxy
golden podman-run-judge-cuda podman -- "${podman_files[@]}" --profile judge -- "${run[@]}" judge
golden podman-run-llama-cuda podman -- "${podman_files[@]}" -- "${run[@]}" llama
golden podman-run-judge-cpu podman -- --file compose.yaml --file compose/podman.yaml --profile judge -- \
  "${run[@]}" judge
golden podman-run-llama-vulkan-render-group podman -- "${amd_files[@]}" -- "${run[@]}" llama
golden podman-run-judge-rocm podman -- "${amd_files[@]}" --profile judge -- "${run[@]}" judge
golden podman-build-llama-vulkan podman -- "${amd_files[@]}" -- build llama
golden podman-run-llama-cpu podman -- --file compose.yaml --file compose/podman.yaml -- "${run[@]}" llama
ui=(TOKENCRATE_UI=x TOKENCRATE_UI_HOST_PORT=4299)
golden podman-run-ui-named podman "${ui[@]}" -- "${podman_files[@]}" --profile ui -- "${run[@]}" \
  --name tokencrate-ui-x agent-ui
golden podman-run-ui-forward podman "${ui[@]}" -- "${podman_files[@]}" --profile ui -- "${run[@]}" \
  --service-ports ui-forward
publish=("${ui[@]}" TOKENCRATE_PUBLISH_TARGET=10.89.0.5 TOKENCRATE_PUBLISH=4298:5000)
golden podman-run-port-forward podman "${publish[@]}" -- "${podman_files[@]}" --profile publish -- "${run[@]}" \
  --publish 127.0.0.1:4298:5000 port-forward
for service in llama judge; do
  golden "podman-run-$service-forward" podman "${publish[@]}" -- "${podman_files[@]}" --profile judge -- \
    "${run[@]}" "$service-forward"
done

wait
for failure in "$work"/failed-*; do
  [[ -e "$failure" ]] || continue
  printf 'compose-golden: %s failed:\n' "${failure#"$work/failed-"}" >&2
  cat -- "$failure" >&2
  exit 1
done
normalize yaml "$index" "$out/index.tsv"

if [[ "$update" == true ]]; then
  mkdir -p "$goldens"
  find "$goldens" -mindepth 1 -maxdepth 1 -type f -delete
  cp -- "$out"/* "$goldens"/
  printf 'docker compose\t%s\npodman-compose\t%s\n' "$docker_version" "$podman_compose_version" \
    > "$goldens/versions.txt"
  printf 'compose-golden: wrote %s renders to %s\n' "$(($(find "$out" -type f | wc -l) - 1))" "$goldens"
  exit 0
fi

[[ -f "$goldens/versions.txt" ]] \
  || { printf 'compose-golden: no goldens; run bash tests/compose-golden.sh --update\n' >&2; exit 1; }
excluded=(--exclude versions.txt)
recorded=$(sed -n 's/^docker compose\t//p' "$goldens/versions.txt")
if [[ "$docker_version" != "$recorded" ]]; then
  excluded+=(--exclude 'docker-*')
  printf 'compose-golden: NOT COMPARED: Docker Compose %s renders (the goldens are from %s)\n' \
    "$docker_version" "$recorded"
fi
recorded=$(sed -n 's/^podman-compose\t//p' "$goldens/versions.txt")
if [[ "$podman_compose_version" != "$recorded" ]]; then
  excluded+=(--exclude 'podman-*')
  printf 'compose-golden: NOT COMPARED: podman-compose %s renders (the goldens are from %s)\n' \
    "$podman_compose_version" "$recorded"
fi
if ! diff -ru "${excluded[@]}" "$goldens" "$out" >"$work/diff"; then
  sed -e "s|$out|<render>|g" "$work/diff" >&2
  printf 'compose-golden: the renders differ from %s; after a deliberate change, run bash tests/compose-golden.sh --update\n' \
    "$goldens" >&2
  exit 1
fi
printf 'TokenCrate golden renders match (%s combinations).\n' "${#seen[@]}"
