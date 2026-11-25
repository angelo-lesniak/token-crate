#!/usr/bin/env bash
# Entrypoint shared by the agent images. It runs as the host user on a
# read-only root filesystem: the only writable paths are the agent home
# (/home/agent, a fresh tmpfs at every start with the retained transcript
# and UI directories bound from the host), the project directory, /tmp,
# and /run/tokencrate (tmpfs). It never writes into the project directory.
set -Eeuo pipefail

# TOKENCRATE_PREFIX puts the fixed container paths below a temporary root
# for the entrypoint test of the static gate; it is empty in the container.
readonly PREFIX=${TOKENCRATE_PREFIX:-}
readonly RUN_DIR="$PREFIX/run/tokencrate"
readonly SKILLS_ROOT="$RUN_DIR/skills"
readonly STATIC_CONFIG="$PREFIX/etc/tokencrate/agent"
readonly GENERATED_CONFIG="$PREFIX/etc/tokencrate/agent-generated"
readonly FETCHED_SKILLS="$PREFIX/opt/tokencrate/skills"
readonly LOCAL_SKILLS="$PREFIX/opt/tokencrate/skills-local"
# Owned by the image: the pi packages it ships (one absolute directory per
# line) and the files it seeds into the agent home.
readonly IMAGE_PACKAGES="$PREFIX/opt/tokencrate/pi-packages.txt"
readonly HOME_SEED="$PREFIX/opt/tokencrate/home-seed"
# Bound read-only by the `run -v` of a `--cloud` start (`agent pi --cloud`,
# `ui <set> --cloud`), which also sets TOKENCRATE_CLOUD; absent otherwise.
readonly CLOUD_KEYS="$PREFIX/etc/tokencrate/cloud-keys"

die() {
  printf 'TokenCrate agent: %s\n' "$*" >&2
  exit 1
}

agent=${TOKENCRATE_AGENT:-}
[[ "$agent" == pi || "$agent" == omp ]] || die "TOKENCRATE_AGENT must be pi or omp"
home=${HOME:-}
[[ -n "$home" && -d "$home" && -w "$home" ]] || die "agent home is missing or not writable: ${home:-unset}"
project=${TOKENCRATE_PROJECT_DIR:-}
[[ -n "$project" && -d "$project" ]] || die "project directory is not mounted: ${project:-unset}"
preset=${TOKENCRATE_PRESET:-}
[[ "$preset" =~ ^[a-z0-9][a-z0-9.-]*$ ]] || die "TOKENCRATE_PRESET must name a rendered preset (got: ${preset:-unset})"
umask "${UMASK:-0002}"
# The run directory is a per-container tmpfs; the merged skills view is
# built from scratch.
mkdir -p "$RUN_DIR"
rm -rf "$SKILLS_ROOT"
mkdir -p "$SKILLS_ROOT"

# --- Skills: merge fetched sets and private skills into one tmpfs
# --- directory linked at ~/.agents/skills (the cross-agent path).
link_skill() {
  local source=$1
  local name=${source##*/}
  [[ -f "$source/SKILL.md" ]] || return 0
  # The frontmatter name is what the agent lists; it must be the directory
  # name for every source, as `skills fetch` already requires for fetched sets.
  local declared
  declared=$(awk '
    NR == 1 { if ($0 != "---") exit; next }
    $0 == "---" { exit }
    /^name:/ { sub(/^name:[[:space:]]*/, ""); gsub(/^["'"'"']|["'"'"']$/, ""); print; exit }
  ' "$source/SKILL.md")
  [[ "$declared" == "$name" ]] \
    || die "skill $name: SKILL.md frontmatter name is '${declared:-missing}', not the directory name"
  if [[ -e "$SKILLS_ROOT/$name" ]]; then
    die "duplicate skill name across sets: $name (already linked from $(readlink "$SKILLS_ROOT/$name"))"
  fi
  ln -s "$source" "$SKILLS_ROOT/$name"
}

IFS=',' read -r -a skill_sets <<< "${TOKENCRATE_SKILL_SETS:-}"
for skill_set in "${skill_sets[@]}"; do
  [[ -n "$skill_set" ]] || continue
  [[ "$skill_set" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "unsafe skill-set name: $skill_set"
  [[ -d "$FETCHED_SKILLS/$skill_set" ]] \
    || die "skill set $skill_set is not fetched (run on the host: bash bin/tokencrate skills fetch $skill_set)"
  for skill_dir in "$FETCHED_SKILLS/$skill_set"/*/; do
    [[ -d "$skill_dir" ]] && link_skill "${skill_dir%/}"
  done
done
if [[ -d "$LOCAL_SKILLS" ]]; then
  for skill_dir in "$LOCAL_SKILLS"/*/; do
    [[ -d "$skill_dir" ]] && link_skill "${skill_dir%/}"
  done
fi
mkdir -p "$home/.agents"
ln -s "$SKILLS_ROOT" "$home/.agents/skills"

# --- Image seeds: the files the image owns in the agent home (the tools
# --- note, the agent sets' extension settings, NuGet configuration).
[[ ! -d "$HOME_SEED" ]] || cp -R "$HOME_SEED/." "$home/"

# --- Agent configuration: static settings from the repository, generated
# --- model lists from the renderer, the selected preset as the default model,
# --- and for pi the package list the image ships.
case "$agent" in
  pi)
    config_dir="$home/.pi/agent"
    mkdir -p "$config_dir"
    cp "$GENERATED_CONFIG/models.json" "$config_dir/models.json"
    # The package list is the list the image ships: local directories, never
    # a registry.
    # The compaction values in the settings are sized for a 128K slot; a
    # smaller slot gets a quarter of its context for each, so a compaction
    # still leaves something to summarize and room to write the summary. An
    # entry the settings name in compaction.modelOverrides stays as written.
    # In a --cloud session, where the session model can be a cloud model
    # (`-- --model provider/id` or /model), subagents without a model of
    # their own run on the preset, so only the roles that inherit the
    # session model go to the cloud.
    node -e '
      const fs = require("fs");
      const [seed, preset, packagesFile, modelsFile, target, cloud, rolesDir] = process.argv.slice(1);
      const settings = JSON.parse(fs.readFileSync(seed, "utf8"));
      settings.defaultProvider = "tokencrate";
      settings.defaultModel = preset;
      if (cloud) {
        settings.subagents = { ...settings.subagents, defaultModel: "tokencrate/" + preset };
      }
      const { reserveTokens, keepRecentTokens } = settings.compaction;
      const models = JSON.parse(fs.readFileSync(modelsFile, "utf8")).providers.tokencrate.models;
      settings.compaction.modelOverrides = {
        ...Object.fromEntries(
          models.map((model) => [
            "tokencrate/" + model.id,
            {
              reserveTokens: Math.min(reserveTokens, Math.floor(model.contextWindow / 4)),
              keepRecentTokens: Math.min(keepRecentTokens, Math.floor(model.contextWindow / 4)),
            },
          ])
        ),
        ...settings.compaction.modelOverrides,
      };
      settings.packages = fs.existsSync(packagesFile)
        ? fs.readFileSync(packagesFile, "utf8").split("\n").filter(Boolean)
        : [];
      // A roles child loads no extension of the session. child-tools.json
      // names the selected sets whose packages every child loads as its own
      // (the guard holds and loop stop, the timings, the tool sets), and the
      // tools each role adds when such a set is selected: a role lists
      // every tool it may call, and a listed tool that never registers
      // fails the child, so only tools of sets the image ships are added.
      const set = (path) => path.split("/")[4];
      const childFile = rolesDir + "/child-tools.json";
      if (fs.existsSync(childFile)) {
        const child = JSON.parse(fs.readFileSync(childFile, "utf8"));
        const shipped = new Set(settings.packages.map(set));
        const extensions = settings.packages.filter((path) => {
          const wanted = child.extensions[set(path)] ?? [];
          return wanted.includes("*") || wanted.some((rel) => path.endsWith("/" + set(path) + "/" + rel));
        });
        const agentOverrides = {};
        for (const [role, bySet] of Object.entries(child.tools)) {
          const added = Object.entries(bySet).filter(([name]) => shipped.has(name)).flatMap(([, tools]) => tools);
          const agentFile = rolesDir + "/extension/agents/" + role + ".md";
          if (added.length === 0 || !fs.existsSync(agentFile)) continue;
          const line = fs.readFileSync(agentFile, "utf8").match(/^tools:(.*)$/m);
          const base = line ? line[1].split(",").map((tool) => tool.trim()).filter(Boolean) : [];
          agentOverrides[role] = { tools: [...new Set([...base, ...added])] };
        }
        if (extensions.length > 0) {
          settings.subagents = { ...settings.subagents, defaultSubagentOnlyExtensions: extensions };
        }
        if (Object.keys(agentOverrides).length > 0) {
          settings.subagents = { ...settings.subagents, agentOverrides };
        }
      }
      fs.writeFileSync(target, JSON.stringify(settings, null, 2) + "\n");
    ' "$STATIC_CONFIG/settings.json" "$preset" "$IMAGE_PACKAGES" "$config_dir/models.json" "$config_dir/settings.json" \
      "${TOKENCRATE_CLOUD:-}" "$PREFIX/opt/tokencrate/sets/roles"
    ;;
  omp)
    config_dir="$home/.omp/agent"
    mkdir -p "$config_dir"
    cp "$GENERATED_CONFIG/models.yml" "$config_dir/models.yml"
    # oh-my-pi reads and rewrites these settings in the home, so its model
    # picker can save a choice for the session; the tmpfs drops it when the
    # container stops. The repository file stays an overlay as well, which
    # keeps the keys it sets above the home file and the project.
    {
      cat "$STATIC_CONFIG/config.yml"
      printf 'modelRoles:\n  default: tokencrate/%s\n' "$preset"
    } > "$config_dir/config.yml"
    export PI_CONFIG_FILES="$STATIC_CONFIG/config.yml"
    ;;
esac

# --- Git identity: commits inside the container use the values from .env;
# --- the mounted project is trusted even when its owner UID differs. git
# --- writes the values, so a quote or line break in one cannot add a key.
git_config="$RUN_DIR/gitconfig"
export GIT_CONFIG_GLOBAL=$git_config
git config --file "$git_config" safe.directory '*'
if [[ -n "${GIT_AUTHOR_NAME:-}" && -n "${GIT_AUTHOR_EMAIL:-}" ]]; then
  git config --file "$git_config" user.name "$GIT_AUTHOR_NAME"
  git config --file "$git_config" user.email "$GIT_AUTHOR_EMAIL"
fi
[[ -n "${GIT_AUTHOR_NAME:-}" ]] || unset GIT_AUTHOR_NAME GIT_COMMITTER_NAME
[[ -n "${GIT_AUTHOR_EMAIL:-}" ]] || unset GIT_AUTHOR_EMAIL GIT_COMMITTER_EMAIL
export USER=agent LOGNAME=agent

# --- Cloud-provider keys: only a `--cloud` start mounts this file, and only
# --- it sets TOKENCRATE_CLOUD. It is read the way the wrapper reads .env:
# --- one NAME=value line per key, matching quotes removed, nothing
# --- expanded, blank and # lines skipped. The names this script sets
# --- itself and the image's own settings (its telemetry and offline
# --- switches and those of the pi-web set and its Next.js server, the
# --- Node options, the directories pi and the sets read their seeded
# --- configuration from, the addresses pi-web's skill search and pi's
# --- login callback use, the memory sets' store and server, which `agent
# --- pi --memory` sets) are refused; every other name is the user's choice.
if [[ -n "${TOKENCRATE_CLOUD:-}" || -e "$CLOUD_KEYS" ]]; then
  [[ -f "$CLOUD_KEYS" ]] || die "the cloud keys file is not mounted as a regular file at $CLOUD_KEYS"
  number=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    number=$((number + 1))
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    [[ "$line" != *$'\r'* ]] || die "cloud keys file line $number has a carriage return; use LF line endings"
    name=${line%%=*}
    [[ "$line" == *=* && "$name" =~ ^[A-Z][A-Z0-9_]*$ ]] || die "cloud keys file line $number is not NAME=value"
    case "$name" in
      PATH | HOME | USER | LOGNAME | IFS | BASH_ENV | ENV | TOKENCRATE_* | LD_* | GIT_CONFIG_GLOBAL | PI_CONFIG_FILES | PI_BASH_NO_LOGIN \
        | PI_CODING_AGENT_DIR | XDG_* | PI_TELEMETRY | PI_SKIP_VERSION_CHECK | PI_OFFLINE | PI_LENS_* | PILENS_* | DOTNET_* | NUGET_* | NPM_CONFIG_* | NODE_OPTIONS | BUN_INSTALL \
        | PI_MEMORY_* | HINDSIGHT_* | PI_WEB_* | NEXT_* | SKILLS_API_URL | PI_OAUTH_CALLBACK_HOST)
        die "cloud keys file line $number sets $name, which the agent image owns" ;;
    esac
    value=${line#*=}
    value=${value%"${value##*[![:space:]]}"}
    if [[ ${#value} -ge 2 && ( "$value" == \"*\" || "$value" == \'*\' ) ]]; then
      value=${value:1:-1}
    fi
    export "$name=$value"
  done < "$CLOUD_KEYS"
  unset line name value number
fi

cd "$project"
exec "$@"
