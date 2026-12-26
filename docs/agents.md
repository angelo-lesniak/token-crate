# Coding agents and skills

TokenCrate runs pi, a coding agent, in a container without a network. It
reaches the local model through a Unix socket and sees exactly one
project directory, mounted read-write at its host path, plus a temporary
home with selected state from `LLM_AGENTS_DIR`. The root filesystem is
read-only and Linux capabilities are dropped. On both engines the
container loads Docker's default seccomp profile
([`services/agents/seccomp.json`](../services/agents/seccomp.json)),
which refuses user namespaces (`unshare -Ur`) to a process without
capabilities, and has a memory limit, `LLM_AGENT_MEMORY_LIMIT` (8 GiB by
default), that counts its tmpfs mounts; the engine allows as much swap
again.

A *session* is one run of pi on one project: in your terminal with `bash
bin/tokencrate agent pi`, or in the browser with a [browser
UI](#browser-uis), each with the [features](features.md) you select. pi
reads the selected skills, the `AGENTS.md` in your project, and a model
list. The list has one entry per profile that could load when `up` last ran:
its model files were downloaded and it passed the [build
gate](models.md#build-gate). After you download weights or open the gate for
a profile, run `up` again to add it to the list. The profile in
`LLM_DEFAULT_PROFILE` is the model it starts with.

pi compacts a conversation, replacing its older part with a summary, when
the slot is nearly full; a slot is the context that one conversation gets.
[The settings](../config/agents/pi/settings.json) fit slots of 128K and
more, and the entrypoint scales them down for a smaller slot.

A compaction near the end of a 128K slot takes about a minute. When
compaction becomes frequent, run [`stats`](cli.md#stats): its Profile fit
table compares the context of each request in your sessions with the slot of
every profile that can load.

## What the container can and cannot do

- It can read and change every file below the project directory, including
  files ignored by Git. Do not use a directory that contains secrets or
  unrelated data as a project, and not the engine's own state
  (`~/.local/share/containers`, `~/.config/containers`, `~/.docker`),
  which decides what your next container runs. [`agent`](cli.md#agent)
  lists the directories that a start refuses.
- It can run any command installed in the image, Git and curl included,
  and in the pi image the tools of the selected
  [features](features.md). It cannot install system packages; a feature
  is how a package gets into the image.
- It has no network. It reaches the model server and, when the session
  asks for them, the judge service and a session proxy ([What a session
  reaches](privacy.md#what-a-session-reaches)). Its other host inputs are
  read-only: agent settings, its model list, and the skills.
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
  run without any action of yours, as when an editor runs `git status`
  ([What the agent writes runs on the host
  later](../SECURITY.md#what-the-agent-writes-runs-on-the-host-later)).
  [Keep the agent in its own clone](#keep-the-agent-in-its-own-clone)
  keeps Git and editors out of the agent's repository.
- Its home is writable tmpfs, reset when the container stops, except
  the transcript, UI, and memory directories that [Storage
  layout](configuration.md#storage-layout) lists.
- Commits made inside the container use `GIT_AUTHOR_NAME` and
  `GIT_AUTHOR_EMAIL` from `.env`; without them, `git commit` fails with
  `Author identity unknown`.

When a task needs the network, for example to install packages, start
the session with `--egress` and the allowlists or features it needs,
such as `--egress pypi` ([`agent`](cli.md#agent) gives the values);
[Egress](privacy.md#egress) says what an allowlist limits.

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
   the hooks with your copy. The agent can commit in its clone as it
   likes.
2. Run no Git command and no editor in the agent's clone. Git's manual
   calls it unsafe to run Git in a repository whose `.git` comes from an
   untrusted source (`git help git`, section SECURITY).
3. Fetch the agent's branch into your own copy and review it there:

   ```bash
   cd ~/src/my-project
   git fetch ~/src/my-project-agent <branch>
   git diff ...FETCH_HEAD
   ```

   The fetch runs Git's upload-pack on the agent's repository.
   Upload-pack runs fewer of the repository's options and hooks, but
   Git's manual says that it still carries some risk. A push through a
   forge avoids it: clone the agent's repository from the forge over
   HTTPS, let the agent push there with a token ([Git over
   HTTPS](#git-over-https)), and fetch its branch from the forge.

As an option, set `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=core.fsmonitor`,
and `GIT_CONFIG_VALUE_0=false` in a file under `~/.config/environment.d/`:
from the next login, every Git call of your desktop session, editors
included, ignores `core.fsmonitor` in every repository, your own included.
It does not block hooks or the other keys.

## Cloud providers

`agent pi --cloud <allowlist>` and `ui <name> --cloud <allowlist>`
offer cloud models beside the local profile; the value names the
provider's [allowlist](privacy.md#allowlists), such as `anthropic`, or
`report`. The keys live in the file that `LLM_CLOUD_KEYS_FILE` names.
Start from the template, which lists the variables the pinned pi reads
for single-key providers, and make the file private to you:

```bash
cp cloud-keys.env.example local/cloud-keys.env
chmod 600 local/cloud-keys.env
bash bin/tokencrate agent pi --cloud anthropic --dir ~/src/my-project
```

A start refuses the file while group or others can read, write, or
execute it, with a line that names the file and `chmod 600`; `doctor`
warns about it too. Write access counts because a line that someone
else adds reaches your sessions. For a symlink, the mode of the file it
points to counts. The file must not lie inside a directory that
containers mount or image builds read.

A session gets a read-only copy of only some lines of the file:

- With allowlists, the lines whose variables the allowlists name in their
  `keys` ([Allowlists](privacy.md#allowlists)), whether `--cloud` or
  `--egress` names the list or a feature brings it: `--cloud anthropic` gets
  `ANTHROPIC_API_KEY` alone, and `--egress openai --cloud anthropic` gets
  `OPENAI_API_KEY` too. `allowlists list` prints each list's keys.
- With `report`, which reaches every host, every line.
- A host that the value names itself brings no line. For a provider or
  a setting that no shipped list names, write a private allowlist with
  its hosts and `keys`, such as `TYPESAFE_API_KEY` and
  `PI_WARDEN_ENABLED` for pi-warden.

A start warns with the names of the variables the session gets, or says
that it gets none; a provider without a line in the file is left out. The
copy goes when the session ends. After `kill -9` of the command, the next
start or `down` removes it.

Each line is `NAME=value` with an upper-case name; blank lines and lines
starting with `#` are skipped, and matching quotes around a value are
removed. The start refuses a line that breaks these rules or has a carriage
return, naming the line, and a `GIT_TOKEN_` line, naming the line and the
variable; a refusal never names the value. It also refuses a name that the
agent image uses itself, such as `PATH` or `HTTPS_PROXY`.

A session starts on the local profile; pick a cloud model with `/model`, or
start on one with `-- --model <provider>/<model>`. The `roles` feature's
orchestrator and reviewer run on the session's model, its scout and worker
on the local profile, unless `work/PROJECT.md` names a model for the role
([Long projects](projects.md)). pi lists a provider when the session has its
key, and the provider answers when the `--cloud` value includes its host.
TokenCrate does not set up a provider that needs a login or a second
variable, such as pi's ChatGPT subscription (`openai-codex`).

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
`.env`: no model server starts, `up` is not needed, and pi with its
features, stacks, skills, and browser UIs runs on cloud models only.
Every `agent pi` and `ui` start then needs `--cloud` with the provider's
allowlist or `report`, and the keys file above. pi starts on its own
default model of the first provider with a key, `/model` or `-- --model
<provider>/<model>` picks another, and every `roles` subagent runs on
the session's model. What needs the local model is refused: the judge
service, the metrics collector (`LLM_DASHBOARD=true`), and the commands
[CLI reference](cli.md) lists.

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
and `-` as `_`, so `github.com` is `GIT_TOKEN_GITHUB_COM`. The rules for
the lines, the mode, and the place of the cloud keys file apply here too
([Cloud providers](#cloud-providers)). Every start with allowlists reads
the whole file, so one wrong line refuses all of them; the refusal names
the line and the variable, never the token.

A session gets only the lines of the hosts that its allowlists admit. A
start with `report` or without a route out gets none. When one variable
stands for two admitted hosts, such as `GIT_TOKEN_A_B_COM` for `a-b.com`
and `a.b.com`, the start is refused and names both.

Git in the container asks a credential helper of the image, which
answers an `https` request for a host of the copy with the user name
`tokencrate` and the token as the password; nothing puts a token in the
environment. A forge URL with a port, such as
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
description at start and load the body only when a task matches. Every
start of pi (`agent`, `ui`, `smoke --agent`) links the selected skills,
and no others, into `~/.agents/skills`.

Skills come from sources:

- A skill source, `config/skill-sources/<source>.toml`, pins skills of
  one public repository at one commit, each with the tree digest of its
  directory. Selecting a skill also selects the skills it requires.
  `skills list` prints every source with its skills. No shipped skill
  set selects the skills of `superpowers` and `anthropic`; select them
  with `LLM_SKILLS` or `--skills`. Two of `anthropic` need care:
  - `frontend-design`, for a landing or marketing page, and the
    `ux-design` skill of `skill-crate` give opposite advice for an app,
    so select one of them.
  - `mcp-builder`, for writing an MCP server, fetches the SDK documentation,
    which needs `--egress` with the documentation's hosts. Its evaluation
    step installs Python packages and calls the Anthropic API, so it runs
    only with `--cloud anthropic,pypi` and an Anthropic key.
- Your private skills, one directory each in
  `LLM_LOCAL_SKILLS_DIR/<skill>`, form the source `local`. They are
  never fetched or committed, and load only when selected.

A skill set, `config/skill-sets/<set>.toml` or a private one in
`local/skill-sets/`, names `<source>/<skill>` entries for one use case.
The shipped skill sets are `core`, the default, with `orchestrating`;
`poc`, for a throwaway prototype; and `game-dev`, for game development.
`skill-sets list` prints their skills, and `skills list` every skill
with its state.

A start selects the members of the skill sets in `LLM_SKILL_SETS`, the
skills in `LLM_SKILLS`, each written `<skill>` or `<source>/<skill>`
(`local/<skill>` for a private one), and the skills its pi features name
(the `skills` key of [Write a feature](features.md#write-a-feature)),
plus every skill they require. `--skills` or `--skill-sets` replaces both
settings for that start, so it loads what you type and the features'
skills; `--skills ''` loads only the features' skills and what they
require:

```bash
bash bin/tokencrate agent pi --skill-sets poc --skills tdd --dir ~/src/my-project
```

A [stack](features.md#stacks) selects skill sets and skills together
with features; `--stack` takes the place of all three flags.

A bare name that several sources hold is refused with the candidates,
and so are two selected skills with the same name: agents know a skill
by its name, so one would hide the other.

A start fetches, on the host, each selected skill missing from
`LLM_SKILLS_DIR/<source>/<skill>`, from a Git host listed in
`config/skill-sources/allowed-git-hosts.txt`. When every selected skill
is present, the start makes no network access for skills. A skill whose
copy differs from its pin is used with a warning that names the [`skills
fetch`](cli.md#skills) command to update it. A missing skill whose fetch
fails refuses the start, naming the skill.

The whole fetched-skills directory is mounted read-only, so unselected
skills remain readable by agent tools. A skill's directory name must
match its frontmatter `name`; the container refuses to start otherwise.

## Memory between sessions

`agent pi --memory project` keeps the `memory` feature's store for the
project, `--memory global` one store for all projects. Without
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

`bash bin/tokencrate ui <name>` starts a browser UI for pi, and `ui list`
prints the UIs ([`ui`](cli.md#ui) lists the options). The shipped UI is
`pi-web`: [agegr's pi-web](https://github.com/agegr/pi-web), with a session
tree, a file browser, Git diffs, and a terminal. The UI runs inside a pi
container, opens the project `ui` names, and shares its pi transcripts with
terminal sessions; its own state persists per project beside them.

The UI has no password, and its terminal and file editor have the
agent's access to the project; [Browser UIs](privacy.md#browser-uis)
says who can reach it. Extension dialogs appear in the browser.

## Use several clients with one model

Terminal sessions and pi-web can work on one project at once. Start each
with the same `--profile` and `--dir`, and give each client its own
conversation: concurrent writes to one conversation are not safe. On a
profile with one slot, their requests queue.

## Agent configuration

The defining files are
[`config/agents/pi/settings.json`](../config/agents/pi/settings.json),
[`services/agents/entrypoint.sh`](../services/agents/entrypoint.sh), and
the agent mounts in
[`tokencrate/services.py`](../tokencrate/services.py). Edit them to
change the next container's defaults; TokenCrate has no separate input
for private agent settings, themes, or keybindings.

The entrypoint writes the agent configuration into the fresh home at
every start. pi's bash tool reads no shell startup files from the home.

A running UI container serves one project and one home, shared by its
conversations. An agent in one conversation can change what later
conversations and sessions execute or read: project hooks and scripts,
`AGENTS.md`, `.pi/`, saved transcripts, and UI configuration.
Changes elsewhere in the agent home last until the container stops.
Stop the UI between tasks that must not trust each other, and inspect
the project and the saved UI directories before trusting a later
session.
