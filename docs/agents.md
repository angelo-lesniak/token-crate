# Coding agents and skills

TokenCrate runs pi, a coding agent, in a container without a network. It
reaches the local model through a Unix socket and sees exactly one
project directory, mounted read-write at its host path, plus a temporary
home with selected state from `LLM_AGENTS_DIR`.

A *session* is one run of pi on one project: in your terminal with `bash
bin/tokencrate agent pi`, or in the browser with a [browser
UI](#browser-uis), each with the [features](features.md) you select. pi
reads the selected skills, the `AGENTS.md` in your project, and a model
list with every profile that could load when `up` last ran. After you
download weights, run `up` again to add their profiles to the list.

pi compacts a conversation, replacing its older part with a summary, when
the slot is nearly full; a slot is the context that one conversation gets.
A compaction near the end of a 128K slot takes about a minute. When
compaction becomes frequent, run [`stats`](cli.md#stats): its Profile fit
table compares your sessions with the slot of every profile that can load.

## What the container can and cannot do

- It can read and change every file below the project directory, including
  files ignored by Git. Do not use a directory that contains secrets or
  unrelated data as a project, and not the engine's own state
  (`~/.local/share/containers`, `~/.config/containers`, `~/.docker`),
  which decides what your next container runs.
- It can run any command installed in the image, but it cannot install
  system packages; a [feature](features.md) is how a package gets into the
  image. The root filesystem is read-only, and memory is limited by
  `LLM_AGENT_MEMORY_LIMIT`, tmpfs mounts included.
- It has no network. It reaches the model server and, when the session
  asks for them, the judge service and a session proxy ([What a session
  reaches](privacy.md#what-a-session-reaches)). When a task needs the
  network, for example to install packages, start the session with the
  allowlist it needs, such as `--egress pypi` ([`agent`](cli.md#agent)).
- It can serve the host on the ports `--publish` names ([Published
  ports](privacy.md#published-ports)).
- It has no GPU or other hardware device, except with the
  [`igpu`](features.md#igpu) feature: then it can open the AMD GPU's
  render node, so the host kernel's amdgpu driver runs its commands, and
  a flaw in that driver is reachable from the container. Only the driver
  isolates it from the host's other GPU programs, the desktop included,
  and a GPU hang or reset can disturb the host's display. When the node is
  not open to everyone, rootless Podman also gives the container all your
  supplementary groups for access to the mounted files.
- It reads the skills and any `AGENTS.md` inside the project, so a cloned
  repository can instruct the agent. Project-local code runs inside the
  container as soon as the agent loads it. With the shipped
  `defaultProjectTrust: ask`, pi's `.pi/` resources (subagent
  definitions, extensions, prompts, skills, MCP servers) are expected
  not to load until you accept a prompt.
- Files it writes can run on the host later: source and tests, Makefiles,
  package scripts, `.envrc`, `.git/hooks`, and `core.hooksPath`,
  `core.fsmonitor`, or `credential.helper` in `.git/config`. Some of them
  run without any action of yours, as when an editor runs `git status`.
  [Keep the agent in its own clone](#keep-the-agent-in-its-own-clone)
  keeps Git and editors out of the agent's repository.
- Its home is reset when the container stops, except the transcript, UI,
  and memory directories that [Storage
  layout](configuration.md#storage-layout) lists.
- Its Git commits need `GIT_AUTHOR_NAME` and `GIT_AUTHOR_EMAIL` in `.env`.

## Keep the agent in its own clone

TokenCrate does not protect `.git` from the agent, and Git runs the
programs that a repository's own `.git/config` and hooks name. Keep the
agent's repository apart from your own working copy:

1. Clone the repository for the agent and start its sessions in the
   clone:

   ```bash
   git clone ~/src/my-project ~/src/my-project-agent
   bash bin/tokencrate agent pi --dir ~/src/my-project-agent
   ```

   Use a clone, not a `git worktree`: a worktree shares `.git/config` and
   the hooks with your copy.
2. Run no Git command and no editor in the agent's clone. Git's manual
   calls it unsafe to run Git in a repository whose `.git` comes from an
   untrusted source (`git help git`, section SECURITY).
3. Fetch the agent's branch into your own copy and review it there:

   ```bash
   cd ~/src/my-project
   git fetch ~/src/my-project-agent <branch>
   git diff ...FETCH_HEAD
   ```

   Git's manual says that such a fetch still carries some risk. To avoid
   it, let the agent push to a forge with a token ([Git over
   HTTPS](#git-over-https)), and fetch its branch from there.

As an option, set `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=core.fsmonitor`,
and `GIT_CONFIG_VALUE_0=false` in a file under `~/.config/environment.d/`:
from the next login, every Git call of your desktop session, editors
included, ignores `core.fsmonitor` in every repository, your own included.
It does not block hooks or the other keys.

## Cloud providers

`--cloud <allowlist>` offers cloud models beside the local profile in
`agent pi` and `ui <name>`; the value names the provider's
[allowlist](privacy.md#allowlists), such as `anthropic`, or `report`. The
keys live in the file that `LLM_CLOUD_KEYS_FILE` names. Start from the
template and make the file private to you:

```bash
cp cloud-keys.env.example local/cloud-keys.env
chmod 600 local/cloud-keys.env
bash bin/tokencrate agent pi --cloud anthropic --dir ~/src/my-project
```

Each line is `NAME=value`. A start refuses the file while group or others
have any access to it, when it lies inside a directory that containers
mount, and on a malformed line; the refusal never names the value.

A session gets a read-only copy of only some lines of the file:

- With allowlists, the lines whose variables the allowlists name in their
  `keys`, whether `--cloud` or `--egress` names the list: `--cloud
  anthropic` gets `ANTHROPIC_API_KEY` alone, and `--egress openai --cloud
  anthropic` gets `OPENAI_API_KEY` too.
- With `report`, which reaches every host, every line.
- A host that the value names itself brings no line. For a provider or
  a setting that no shipped list names, write a private
  [allowlist](privacy.md#allowlists) with its hosts and `keys`, such as
  `TYPESAFE_API_KEY` and `PI_WARDEN_ENABLED` for pi-warden.

The start says which lines the session gets. The copy goes when the session
ends; after `kill -9` of the command, `down` removes it, or the next start
once pi has exited.

A session starts on the local profile; pick a cloud model with `/model`, or
start on one with `-- --model <provider>/<model>`. The `roles` feature's
orchestrator and reviewer run on the session's model, its scout and worker
on the local profile, unless `work/PROJECT.md` names a model for the role
([Long projects](projects.md)). TokenCrate does not set up a provider that
needs a login or a second variable, such as pi's ChatGPT subscription
(`openai-codex`).

Use `--cloud` only in a project you trust:

- The whole conversation leaves the machine, the turns the local model
  answered included ([What leaves the
  machine](privacy.md#what-leaves-the-machine)).
- Every process in the session can read the keys it got and use the route
  out, so a project whose `AGENTS.md` or scripts ask for the keys can send
  them to any host the session reaches; with `report` that is every key in
  the file. A provider's API is itself a way out: data sent there with
  another person's key reaches that person's account. A key printed into a
  transcript stays in the project's agent home, which later sessions and
  browser UIs of that project mount.
- A browser UI started with `--cloud` holds its copy until it stops
  ([`ui`](cli.md#ui) says what stops it), and every local process can use
  its keys through its port. Stop it when the work is done.

### Without a local model

On a host that cannot run llama.cpp, set `LLM_MODEL_SERVER=false` in
`.env`: no model server starts, `up` is not needed, and pi runs on cloud
models only. Every `agent pi` and `ui` start then needs `--cloud` and the
keys file above. pi starts on its own default model of the first provider
with a key, and every `roles` subagent runs on the session's model. What
needs the local model is refused: the judge service, the metrics collector
(`LLM_DASHBOARD=true`), and the commands [CLI reference](cli.md) lists.

## Git over HTTPS

A session pushes and fetches over HTTPS with a token from the Git tokens
file (`LLM_GIT_TOKENS_FILE`), to a forge host that its `--egress`
allowlists admit. The forge must accept the token as the password of
HTTPS basic auth, as GitHub does. SSH remotes stay on the host
([Egress](privacy.md#egress)). Start from the template and name the
forge's allowlist or host:

```bash
cp git-tokens.env.example local/git-tokens.env   # fill in GIT_TOKEN_GITHUB_COM
chmod 600 local/git-tokens.env
git clone https://github.com/<owner>/<repository>.git ~/src/my-project-agent
bash bin/tokencrate agent pi --egress github --dir ~/src/my-project-agent
```

Each line is `GIT_TOKEN_<HOST>=<token>`: the host upper-cased, with `.`
and `-` as `_`. The file follows the rules of the cloud keys file ([Cloud
providers](#cloud-providers)), and one wrong line refuses every start with
allowlists.

A session gets only the lines of the hosts that its allowlists admit; a
start with `report` gets none. A forge URL with a port, such as
`https://git.example.com:8443/`, gets no token.

Every process in the session can read the token and send it to any
host the allowlists admit, the forge included, so limit what the token
can do:

- Use a fine-grained token for one repository, with contents
  permission only, no `workflows` permission, and a short expiry.
- A push that triggers CI runs the agent's code with the secrets the
  repository gives push events. Push to a branch or repository whose CI
  has no secrets.
- A token printed into a transcript stays in the project's agent home.
  A browser UI started with a forge's allowlist holds the token until it
  stops.

## Skills

Skills follow the Agent Skills standard: a directory with a `SKILL.md`
whose frontmatter carries `name` and `description`. Agents read the
description at start and load the body only when a task matches.

Skills come from sources:

- A skill source, `config/skill-sources/<source>.toml`, pins skills of
  one public repository at one commit. `skills list` prints every source
  with its skills. No shipped skill set selects the skills of
  `superpowers` and `anthropic`; two of `anthropic` need care:
  - `frontend-design`, for a landing or marketing page, and the
    `ux-design` skill of `skill-crate` give opposite advice for an app,
    so select one of them.
  - `mcp-builder`, for writing an MCP server, fetches the SDK documentation,
    which needs `--egress` with the documentation's hosts. Its evaluation
    step runs only with `--cloud anthropic,pypi` and an Anthropic key.
- Your private skills, one directory each in
  `LLM_LOCAL_SKILLS_DIR/<skill>`, form the source `local`. They are
  never fetched or committed, and load only when selected.

A skill set, `config/skill-sets/<set>.toml` or a private one of the same
format in `local/skill-sets/`, names `<source>/<skill>` entries for one use case. The
shipped skill sets are `core`, the default, with `orchestrating`; `poc`,
for a throwaway prototype; and `game-dev`, for game development.

A start selects the members of the skill sets in `LLM_SKILL_SETS`, the
skills in `LLM_SKILLS`, each written `<skill>` or `<source>/<skill>`, and
the skills its pi features name, plus every skill they require. `--skills`
or `--skill-sets` replaces both settings for that start; the features'
skills still load:

```bash
bash bin/tokencrate agent pi --skill-sets poc --skills tdd --dir ~/src/my-project
```

A start fetches, on the host, each selected skill that is missing. A skill
whose copy differs from its pin is used with a warning that names the
[`skills fetch`](cli.md#skills) command to update it.

The whole fetched-skills directory is mounted read-only, so unselected
skills remain readable by agent tools.

## Memory between sessions

With the `memory` feature, `agent pi --memory project` keeps its store for
the project, `--memory global` one store for all projects. Without
`--memory`, and in a browser UI, the store lasts until the container
stops. The store holds Markdown files ([Storage
layout](configuration.md#storage-layout) says where); delete a file to
remove that memory.

An instruction planted in a memory reaches later sessions, and with
`global` other projects.

## MCP servers

The `mcp` feature turns on pi's MCP client. Add a server to the project's
`.pi/mcp.json`, which pi reads after you accept the trust prompt;
`~/.pi/agent/mcp.json` is lost when the container stops. Use `deferred`
exposure: it declares one `tool_search` tool, where pi's default
`codemode` exposure lists the server's tools in every request:

```json
{ "mcpServers": { "<name>": { "command": "<command>", "args": [], "exposure": "deferred" } } }
```

A stdio server's command runs in the container, so a
[feature](features.md#write-a-feature) must install it in the image;
`npx` needs `--egress npm`, and a remote server `--egress` with its host.

## Browser UIs

The shipped UI is `pi-web`: [agegr's
pi-web](https://github.com/agegr/pi-web), with a session tree, a file
browser, Git diffs, and a terminal ([`ui`](cli.md#ui) starts it). It runs
inside a pi container and shares its pi transcripts with terminal sessions.

The UI has no password, and its terminal and file editor have the
agent's access to the project; [Browser UIs](privacy.md#browser-uis)
says who can reach it.

## Use several clients with one model

Terminal sessions and pi-web can work on one project at once. Start each
with the same `--profile` and `--dir`, and give each client its own
conversation: concurrent writes to one conversation are not safe. On a
profile with one slot, their requests queue.

## Agent configuration

At every start, the container's
[entrypoint](../services/agents/entrypoint.sh) writes the agent settings
([`settings.json`](../config/agents/pi/settings.json)) into the fresh home.
Edit these files to change the next container's defaults; TokenCrate has no
separate input for private agent settings, themes, or keybindings.

A running UI container serves one project and one home, shared by its
conversations. An agent in one conversation can change what later
conversations and sessions execute or read: project hooks and scripts,
`AGENTS.md`, `.pi/`, saved transcripts, and UI configuration.
Stop the UI between tasks that must not trust each other, and inspect
the project and the saved UI directories before trusting a later
session.
