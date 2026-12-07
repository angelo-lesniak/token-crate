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
# `ui <name> --cloud`), which also sets TOKENCRATE_CLOUD; absent otherwise.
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
profile=${TOKENCRATE_PROFILE:-}
# Empty for pi with LLM_MODEL_SERVER=false, which serves no profile.
[[ ( -z "$profile" && "$agent" == pi ) || "$profile" =~ ^[a-z0-9][a-z0-9.-]*$ ]] \
  || die "TOKENCRATE_PROFILE must name a rendered profile (got: ${profile:-unset})"
umask "${UMASK:-0002}"
# The run directory is a per-container tmpfs; the merged skills view is
# built from scratch.
mkdir -p "$RUN_DIR"
rm -rf "$SKILLS_ROOT"
mkdir -p "$SKILLS_ROOT"

# --- Skills: link the selected skills, resolved and fetched by the wrapper
# --- as <source>/<skill> (`local` for a private one), into one tmpfs
# --- directory linked at ~/.agents/skills (the cross-agent path).
link_skill() {
  local source=$1
  local name=${source##*/}
  [[ -f "$source/SKILL.md" ]] || die "skill $name has no SKILL.md at $source"
  # The frontmatter name is what the agent lists; it must be the directory
  # name for every source, as `skills fetch` already requires for fetched ones.
  local declared
  # The rule `skills fetch` and the wrapper apply: CRLF line ends and
  # whitespace around the value are allowed, so are quotes around it.
  declared=$(awk '
    { sub(/\r$/, "") }
    NR == 1 { if ($0 != "---") exit; next }
    $0 == "---" { exit }
    /^name:/ {
      sub(/^name:[[:space:]]*/, ""); sub(/[[:space:]]+$/, "")
      gsub(/^["'"'"']|["'"'"']$/, ""); print; exit
    }
  ' "$source/SKILL.md")
  [[ "$declared" == "$name" ]] \
    || die "skill $name: SKILL.md frontmatter name is '${declared:-missing}', not the directory name"
  if [[ -e "$SKILLS_ROOT/$name" ]]; then
    die "duplicate skill name: $name (already linked from $(readlink "$SKILLS_ROOT/$name"))"
  fi
  ln -s "$source" "$SKILLS_ROOT/$name"
}

IFS=',' read -r -a selected_skills <<< "${TOKENCRATE_SKILLS:-}"
for reference in "${selected_skills[@]}"; do
  [[ -n "$reference" ]] || continue
  [[ "$reference" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*/[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$ ]] \
    || die "unsafe skill name: $reference"
  source_name=${reference%%/*}
  if [[ "$source_name" == local ]]; then
    link_skill "$LOCAL_SKILLS/${reference#*/}"
  else
    [[ -d "$FETCHED_SKILLS/$reference" ]] \
      || die "skill $reference is not fetched (run on the host: bash bin/tokencrate skills fetch $source_name)"
    link_skill "$FETCHED_SKILLS/$reference"
  fi
done
mkdir -p "$home/.agents"
ln -s "$SKILLS_ROOT" "$home/.agents/skills"

# --- Image seeds: the files the image owns in the agent home (the tools
# --- note, the features' extension settings, NuGet configuration).
[[ ! -d "$HOME_SEED" ]] || cp -R "$HOME_SEED/." "$home/"

# --- Agent configuration: static settings from the repository, generated
# --- model lists from the renderer, the selected profile as the default model,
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
    # their own run on the profile, so only the roles that inherit the
    # session model go to the cloud. Without a profile the model list has no
    # local provider and no default is set: pi 1.7.0 then starts on its
    # default model of the first provider with a key (findInitialModel), and
    # every subagent inherits the session model.
    node -e '
      const fs = require("fs");
      const [seed, profile, packagesFile, modelsFile, target, cloud, rolesDir] = process.argv.slice(1);
      const settings = JSON.parse(fs.readFileSync(seed, "utf8"));
      if (profile) {
        settings.defaultProvider = "tokencrate";
        settings.defaultModel = profile;
        if (cloud) {
          settings.subagents = { ...settings.subagents, defaultModel: "tokencrate/" + profile };
        }
      }
      const { reserveTokens, keepRecentTokens } = settings.compaction;
      const models = JSON.parse(fs.readFileSync(modelsFile, "utf8")).providers.tokencrate?.models ?? [];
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
      // names the selected features whose packages every child loads as its own
      // (the guard holds and loop stop, the timings, the tool features), and
      // the tools each role adds when such a feature is selected: a role
      // lists every tool it may call, and a listed tool that never registers
      // fails the child, so only tools of features the image ships are added.
      const feature = (path) => path.split("/")[4];
      const childFile = rolesDir + "/child-tools.json";
      if (fs.existsSync(childFile)) {
        const child = JSON.parse(fs.readFileSync(childFile, "utf8"));
        const shipped = new Set(settings.packages.map(feature));
        const extensions = settings.packages.filter((path) => {
          const wanted = child.extensions[feature(path)] ?? [];
          return wanted.includes("*") || wanted.some((rel) => path.endsWith("/" + feature(path) + "/" + rel));
        });
        const agentOverrides = {};
        for (const [role, byFeature] of Object.entries(child.tools)) {
          const added = Object.entries(byFeature).filter(([name]) => shipped.has(name)).flatMap(([, tools]) => tools);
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
    ' "$STATIC_CONFIG/settings.json" "$profile" "$IMAGE_PACKAGES" "$config_dir/models.json" "$config_dir/settings.json" \
      "${TOKENCRATE_CLOUD:-}" "$PREFIX/opt/tokencrate/features/roles"
    # The guard's taint holds trust the seeded allowHosts by name, as they
    # trust loopback. On the internal networks a Compose service name is a
    # peer or reaches nothing. With a route out (TOKENCRATE_EGRESS, set by
    # the egress overlay) a name that is no peer on the default network
    # (hindsight never is; the judge or llama when not running) goes to the
    # host's resolver, so such a session trusts no name.
    warden_config="$config_dir/pi-warden/config.json"
    if [[ -n "${TOKENCRATE_EGRESS:-}" && -f "$warden_config" ]]; then
      node -e '
        const fs = require("fs");
        const file = process.argv[1];
        const config = JSON.parse(fs.readFileSync(file, "utf8"));
        config.taint = { ...config.taint, allowHosts: [] };
        fs.writeFileSync(file, JSON.stringify(config, null, 2) + "\n");
      ' "$warden_config"
    fi
    ;;
  omp)
    config_dir="$home/.omp/agent"
    mkdir -p "$config_dir"
    cp "$GENERATED_CONFIG/models.yml" "$config_dir/models.yml"
    # oh-my-pi's global context file, which it reads from the home.
    cp "$STATIC_CONFIG/AGENTS.md" "$config_dir/AGENTS.md"
    # oh-my-pi reads and rewrites these settings in the home, so its model
    # picker can save a choice for the session; the tmpfs drops it when the
    # container stops. The repository file stays an overlay as well, which
    # keeps the keys it sets above the home file and the project.
    {
      cat "$STATIC_CONFIG/config.yml"
      printf 'modelRoles:\n  default: tokencrate/%s\n' "$profile"
    } > "$config_dir/config.yml"
    export PI_CONFIG_FILES="$STATIC_CONFIG/config.yml"
    ;;
esac

# --- Published ports (`agent --publish`, which sets TOKENCRATE_PUBLISH to
# --- <host port>:<session port> pairs): the global context file names them,
# --- because a server that listens on localhost, Kestrel's launchSettings
# --- default, is out of the forwarder's reach, and the user opens the host
# --- port, not the session's.
if [[ -n "${TOKENCRATE_PUBLISH:-}" ]]; then
  published=
  for pair in ${TOKENCRATE_PUBLISH//,/ }; do
    published+="port ${pair#*:} at 127.0.0.1:${pair%%:*}, "
  done
  printf '%s\n' "The host reaches ${published}and no other port of this container. A server on one of them must listen on all interfaces (0.0.0.0), not on localhost or 127.0.0.1, for example \`dotnet run --urls http://0.0.0.0:<port>\` (a launchSettings.json profile sets localhost and overrides ASPNETCORE_URLS; ASPNETCORE_URLS needs \`dotnet run --no-launch-profile\`) or \`vite --host 0.0.0.0 --port <port>\`. Give the user the 127.0.0.1 address." \
    >> "$config_dir/AGENTS.md"
  unset published pair
fi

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
# --- switches and those of the pi-web UI and its Next.js server, the
# --- Node options, the directories pi and the features read their seeded
# --- configuration from, the addresses pi-web's skill search and pi's
# --- login callback use, the memory features' store and server, which `agent
# --- pi --memory` sets, and the proxy settings, which would move a filtered
# --- session's requests off its allowlist proxy or past it) are refused;
# --- every other name is the user's choice. Lower-case names fail the
# --- NAME check already.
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
        | PI_CODING_AGENT_DIR | XDG_* | PI_SKIP_VERSION_CHECK | PI_OFFLINE | PI_LENS_* | PILENS_* | DOTNET_* | NUGET_* | NPM_CONFIG_* | NODE_OPTIONS | BUN_INSTALL \
        | PI_MEMORY_* | HINDSIGHT_* | PI_WEB_* | NEXT_* | SKILLS_API_URL | PI_OAUTH_CALLBACK_HOST \
        | HTTP_PROXY | HTTPS_PROXY | NO_PROXY | ALL_PROXY | NODE_USE_ENV_PROXY | PLAYWRIGHT_MCP_PROXY_*)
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
