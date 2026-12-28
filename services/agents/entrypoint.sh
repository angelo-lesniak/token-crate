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
# The session's copy of the cloud keys file (the lines its allowlists name),
# which only a `--cloud` start mounts, read-only, and sets TOKENCRATE_CLOUD
# for; absent otherwise.
readonly CLOUD_KEYS="$PREFIX/etc/tokencrate/cloud-keys"
# Mounted read-only by a start whose allowlists admit a host with a line in
# the Git tokens file: a copy of those lines alone, which the credential
# helper the image ships reads; absent otherwise.
readonly GIT_TOKENS="$PREFIX/etc/tokencrate/git-tokens"
readonly GIT_CREDENTIAL="$PREFIX/usr/local/bin/tokencrate-git-credential"

die() {
  printf 'TokenCrate agent: %s\n' "$*" >&2
  exit 1
}

agent=${TOKENCRATE_AGENT:-}
[[ "$agent" == pi ]] || die "TOKENCRATE_AGENT must be pi"
home=${HOME:-}
[[ -n "$home" && -d "$home" && -w "$home" ]] || die "agent home is missing or not writable: ${home:-unset}"
project=${TOKENCRATE_PROJECT_DIR:-}
[[ -n "$project" && -d "$project" ]] || die "project directory is not mounted: ${project:-unset}"
profile=${TOKENCRATE_PROFILE:-}
# Empty with LLM_MODEL_SERVER=false, which serves no profile.
[[ -z "$profile" || "$profile" =~ ^[a-z0-9][a-z0-9.-]*$ ]] \
  || die "TOKENCRATE_PROFILE must name a rendered profile (got: ${profile:-unset})"
umask "${UMASK:-0002}"
# The run directory is a per-container tmpfs; the merged skills view is
# built from scratch.
mkdir -p "$RUN_DIR"
rm -rf "$SKILLS_ROOT"
mkdir -p "$SKILLS_ROOT"

# --- Sockets: the session has no network. The shim (shim.js) joins ports of
# --- its loopback to the sockets of the model, the judge, and the proxy, and
# --- offers its published ports as sockets, as TOKENCRATE_SHIM lists them.
# --- It runs in a session of its own, out of reach of the terminal's Ctrl-C,
# --- under a loop that starts it again when a process here kills it; one
# --- that ends by itself (a port that is taken) is tried again every
# --- second. Its output is only for the wait at the end of this script.
readonly SHIM="$PREFIX/etc/tokencrate/shim.js"
readonly SHIM_LOG="$RUN_DIR/shim.log"
readonly SHIM_WAIT_SECONDS=10
read -r -a shim_specs <<< "${TOKENCRATE_SHIM:-}"
unset TOKENCRATE_SHIM
if ((${#shim_specs[@]} > 0)); then
  # Without SIGUSR1, which would open Node's debugger on the loopback.
  # shellcheck disable=SC2016
  (setsid bash -c '
    log=$1
    shift
    while :; do
      status=0
      node --disable-sigusr1 "$@" >"$log" 2>&1 || status=$?
      ((status > 128)) || sleep 1
    done
  ' tokencrate-shim "$SHIM_LOG" "$SHIM" "${shim_specs[@]}" </dev/null >/dev/null 2>&1 &)
fi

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
    /^---[[:space:]]*$/ { exit }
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
# --- and the package list the image ships.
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
# local provider and no default is set: pi 1.11.0 then starts on its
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
  // A roles child loads no extension of the session by itself, so it is
  // given the files settings.json lists and packages of the selected
  // features. child-tools.json names those packages (the guard holds and
  // loop stop, the timings, the tool features) and the tools each role
  // adds when such a feature is selected: a role lists every tool it may
  // call, and a listed tool that never registers fails the child, so only
  // tools of features the image ships are added.
  const feature = (path) => path.split("/")[4];
  const childFile = rolesDir + "/child-tools.json";
  if (fs.existsSync(childFile)) {
    const child = JSON.parse(fs.readFileSync(childFile, "utf8"));
    const shipped = new Set(settings.packages.map(feature));
    const fromFeatures = settings.packages.filter((path) => {
      const wanted = child.extensions[feature(path)] ?? [];
      return wanted.includes("*") || wanted.some((rel) => path.endsWith("/" + feature(path) + "/" + rel));
    });
    const extensions = [...(settings.extensions ?? []).filter((path) => path.startsWith("/")), ...fromFeatures];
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
# --- Published ports (`--publish`, which sets TOKENCRATE_PUBLISH to
# --- <host port>:<session port> pairs): the global context file names them,
# --- because a server on another port is out of the host's reach, and the
# --- user opens the host port, not the session's.
if [[ -n "${TOKENCRATE_PUBLISH:-}" ]]; then
  published=
  for pair in ${TOKENCRATE_PUBLISH//,/ }; do
    published+="port ${pair#*:} at 127.0.0.1:${pair%%:*}, "
  done
  printf '%s\n' "The host reaches ${published}and no other port of this container. A server may listen on localhost or on all interfaces, but on one of these ports. Give the user the 127.0.0.1 address." \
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
# Git over HTTPS with the session's tokens: the helper answers a request
# for a host of the mounted copy; no token enters the environment.
if [[ -e "$GIT_TOKENS" ]]; then
  [[ -f "$GIT_TOKENS" ]] || die "the Git tokens copy is not mounted as a regular file at $GIT_TOKENS"
  git config --file "$git_config" credential.helper "$GIT_CREDENTIAL $GIT_TOKENS"
fi
[[ -n "${GIT_AUTHOR_NAME:-}" ]] || unset GIT_AUTHOR_NAME GIT_COMMITTER_NAME
[[ -n "${GIT_AUTHOR_EMAIL:-}" ]] || unset GIT_AUTHOR_EMAIL GIT_COMMITTER_EMAIL
export USER=agent LOGNAME=agent

# --- Cloud-provider keys: only a `--cloud` start mounts this copy, and only
# --- it sets TOKENCRATE_CLOUD. The wrapper read the file the way it reads
# --- .env (matching quotes removed) and wrote each value as read: one
# --- NAME=value line per key, the value taken as it stands, nothing
# --- expanded, blank and # lines skipped. The names this script sets
# --- itself and the image's own settings (its telemetry and offline
# --- switches and those of the pi-web UI and its Next.js server, the
# --- Node options, the directories pi and the features read their seeded
# --- configuration from, the addresses pi-web's skill search and pi's
# --- login callback use, the memory feature's store, which `agent
# --- pi --memory` sets, and the proxy settings, which would move a filtered
# --- session's requests off its allowlist proxy or past it) are refused;
# --- every other name is the user's choice. Lower-case names fail the
# --- NAME check already. The wrapper checked the file's lines before it
# --- wrote the copy, whose line numbers are not the file's, so the refusal
# --- of a name names the variable alone.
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
      PATH | HOME | USER | LOGNAME | IFS | BASH_ENV | ENV | TOKENCRATE_* | LD_* | GIT_CONFIG_GLOBAL \
        | PI_CODING_AGENT_DIR | XDG_* | PI_SKIP_VERSION_CHECK | PI_OFFLINE | PI_LENS_* | PILENS_* | DOTNET_* | NUGET_* | NPM_CONFIG_* | NODE_OPTIONS \
        | PI_MEMORY_* | PI_WEB_* | NEXT_* | SKILLS_API_URL | PI_OAUTH_CALLBACK_HOST \
        | HTTP_PROXY | HTTPS_PROXY | NO_PROXY | ALL_PROXY | NODE_USE_ENV_PROXY | PLAYWRIGHT_MCP_PROXY_*)
        die "the cloud keys file sets $name, which the agent image owns" ;;
      GIT_TOKEN_*)
        die "the cloud keys file sets $name; a Git token belongs in the Git tokens file (LLM_GIT_TOKENS_FILE)" ;;
    esac
    export "$name=${line#*=}"
  done < "$CLOUD_KEYS"
  unset line name number
fi

# --- The shim listens on every port, and each socket it dials exists: a
# --- session without its model, judge, or proxy fails here with the reason
# --- and not at its first request.
for spec in "${shim_specs[@]}"; do
  until grep -qxF "TokenCrate shim: $spec" "$SHIM_LOG" 2>/dev/null; do
    ((SECONDS < SHIM_WAIT_SECONDS)) || die "the shim does not serve $spec: $(tail -n 1 "$SHIM_LOG" 2>/dev/null)"
    sleep 0.02
  done
  [[ "$spec" == in:* ]] || continue
  until [[ -S "${spec#*=}" ]]; do
    ((SECONDS < SHIM_WAIT_SECONDS)) || die "no server listens on ${spec#*=}; run on the host: bash bin/tokencrate status"
    sleep 0.02
  done
done
unset spec shim_specs

cd "$project"
exec "$@"
