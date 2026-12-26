#!/usr/bin/env bash
# The static gate (no container engine, no model): syntax and lint for the
# shell files, Ruff for the package and the tests, and the unit tests (the
# repository contracts among them). The parts run side by side, together at
# most one job per processor. A part's output is printed whole when the part
# ends, the failed parts' last, and any failed part fails the gate. An
# interrupted gate prints the failed and the unfinished parts.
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
# hard failure of its part. CI sets it so a missing tool cannot silently
# narrow the gate.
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
  services/agents/git-credential.sh
  services/egress/proxy-start.sh
  services/llama/entrypoint.sh
  config/features/browser/chromium
  config/features/browser/playwright-cli
  config/features/display/tokencrate-display
  config/features/godot/godot
  config/uis/pi-web/tokencrate-ui-pi-web
  tests/static.sh
  tests/fixtures/engine-bin/nvidia-smi
)
part_syntax() {
  for file in "${shell_files[@]}"; do
    bash -n "$file"
  done
  for file in config/features/guard/loop/*.js config/features/judge/judge/*.js config/features/roles/extension/work/*.js \
    config/features/refs/refs/*.js; do
    node --check "$file"
  done
  node --check config/features/godot/godot-serve
  node --check config/features/mcp/mcp/index.js
  node --check config/features/metrics/timings/index.js
  node --check config/uis/pi-web/prune.js
  node --check services/agents/http-forward.js
  node --check services/agents/shim.js
  node --check tokencrate/stats/pages/served.js
  node --check tokencrate/stats/pages/stats.js
  node --check tokencrate/stats/pages/vendor/uPlot.iife.js
}

# Each module imports on its own, subpackages included: the unit tests
# import them in one order, which can hide an import cycle that another
# entry point runs into.
part_imports() {
  while IFS= read -r file; do
    module=${file%.py}
    module=${module%/__init__}
    module=${module//\//.}
    [[ "$module" == *.__main__ ]] || "$python_bin" -c "import $module"
  done < <(find tokencrate -name '*.py' | sort)
}

# unittest reports a skipped test in its summary line and still passes;
# strict mode treats the skip like a missing tool.
part_unit() {
  local summary
  "$python_bin" -m tests.unit "$unit_jobs"
  summary=$(tail -n 1 "$results/unit.log")
  [[ "$summary" != *skipped=* ]] || skip "unit tests: $summary"
}

part_ruff() {
  if command -v ruff >/dev/null 2>&1; then
    ruff check tokencrate tests tests/fixtures/engine-bin/docker services/llama/collector.py
    ruff format --check tokencrate tests tests/fixtures/engine-bin/docker services/llama/collector.py
  else
    skip 'Ruff lint and format check (ruff not found)'
  fi
}

part_shellcheck() {
  if command -v shellcheck >/dev/null 2>&1; then
    shellcheck "${shell_files[@]}"
  else
    skip 'ShellCheck lint (shellcheck not found; syntax checks only)'
  fi
}

# No tracked or new file may name a machine-specific host path. /home/agent, the
# fixed home inside the agent containers, is the allowed /home literal; each
# match is printed on its own line so that a line can hold both. Binary files are skipped.
# The first alternative is spelled with a class so it does not match this
# script. Without a work tree (a `git archive` extract) the whole directory
# is scanned.
part_host_paths() {
  scan_paths() {
    if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      git ls-files -z --cached --others --exclude-standard
    else
      printf '.\0'
    fi
  }
  # The matches decide, not the status: grep also fails on a tracked file
  # that is gone, whatever it found in the others.
  local matches
  matches=$(scan_paths | xargs -0 grep -rsnoIHE '/mnt/host[s]hare|/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+' \
    | grep -Ev ':/home/agent$' || true)
  if [[ -n "$matches" ]]; then
    printf '%s\n' "$matches"
    printf 'static: machine-specific absolute host paths remain\n' >&2
    exit 1
  fi
}

# The unit tests get most of the processors, the other parts, one job each,
# the rest.
processors=$(nproc)
other_jobs=$(((processors + 3) / 4))
unit_jobs=$((processors > other_jobs ? processors - other_jobs : 1))

# Every part_* function but the unit tests, which start first.
waiting=()
for part in $(compgen -A function part_); do
  [[ "$part" == part_unit ]] || waiting+=("${part#part_}")
done
declare -A running=() started=()
failed=()
results=$(mktemp -d)

# show <part> <how it ended>
show() {
  printf '== %s: %s (%s s)\n' "$1" "$2" "$((SECONDS - started[$1]))"
  cat -- "$results/$1.log"
}

show_failed() {
  local part
  for part in "${failed[@]}"; do
    cat -- "$results/$part.failed" >&2
  done
  printf 'static: FAILED: %s\n' "${failed[*]}" >&2
}

# Each part is a process group of its own (`set -m`), so that an interrupted
# gate leaves none of its processes running.
set -m
finish() {
  local part tries
  trap '' INT TERM
  if ((${#running[@]})); then
    for part in "${!running[@]}"; do
      kill -- "-${running[$part]}" 2>/dev/null || true
    done
    for part in "${!running[@]}"; do
      # The unit tests still print which of them were running.
      for ((tries = 0; tries < 50; tries++)); do
        kill -0 -- "-${running[$part]}" 2>/dev/null || break
        sleep 0.1
      done
      kill -KILL -- "-${running[$part]}" 2>/dev/null || true
      show "$part" INTERRUPTED >"$results/$part.failed"
      failed+=("$part")
    done
    show_failed
  fi
  rm -rf -- "$results"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# In no `||` or `if`: `set -e` would be off, and the part would run on past
# a failed command.
start() {
  started[$1]=$SECONDS
  "part_$1" >"$results/$1.log" 2>&1 </dev/null &
  running[$1]=$!
}

start unit
while ((${#waiting[@]} + ${#running[@]})); do
  # The unit tests have processors of their own.
  while ((${#waiting[@]} && ${#running[@]} < other_jobs + ${running[unit]:+1}+0)); do
    start "${waiting[0]}"
    waiting=("${waiting[@]:1}")
  done
  wait -n || true
  for part in "${!running[@]}"; do
    # A part that has ended; its status is what `wait` still knows.
    kill -0 "${running[$part]}" 2>/dev/null && continue
    status=0
    wait "${running[$part]}" || status=$?
    unset "running[$part]"
    if ((status == 0)); then
      show "$part" passed
    else
      show "$part" "FAILED, status $status" >"$results/$part.failed"
      failed+=("$part")
    fi
  done
done

if ((${#failed[@]})); then
  show_failed
  exit 1
fi

printf 'TokenCrate static checks passed.\n'
