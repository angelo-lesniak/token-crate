# Coding agents and skills

TokenCrate runs coding agents in containers that reach the local model
without a route to the internet by default. The agent sees exactly one
project directory, mounted read-write at its host path, plus a temporary
home with selected state from `LLM_AGENTS_DIR`. The root filesystem is
read-only and Linux capabilities are dropped.

| Agent | Command | What it is |
| --- | --- | --- |
| pi | `bash bin/tokencrate agent pi` | A coding agent with the [features](features.md) you select |
| oh-my-pi | `bash bin/tokencrate agent omp` | A fork of pi with built-in tools |

Both agents read the same skills, the same `AGENTS.md` in your project,
and the same model list. The list has one entry per profile that could
load when `up` last ran: its model files were downloaded and it passed
the [build gate](models.md#build-gate). After you download weights
or open the gate for a profile, run `up` again to add it to the list.
The profile in `LLM_DEFAULT_PROFILE` is the model they start with.

pi compacts a conversation when less than `compaction.reserveTokens`
of the slot is left, and keeps the last `keepRecentTokens` of it
verbatim. [The settings](../config/agents/pi/settings.json) size both
for slots of 128K and more: the reserve holds a 16K reply plus the
margin pi keeps, and pi shortens a longer reply near the end of the slot
to what fits.
The entrypoint caps each at a quarter of a smaller slot, unless
`compaction.modelOverrides` names the profile (`tokencrate/<profile>`).
pi also sends a reasoning budget with every request (pi's
`thinkingBudgets`, 16,384 tokens at `xhigh`), which llama-server ends
the reasoning at; pi lowers it to leave at least 1,024 tokens for the
answer, so a reply or a compaction summary near the end of the slot
keeps room for its answer.

A compaction at about 110K tokens on `qwen3.8-27b-q4-mtp-128k` takes
about a minute: 50 s for the summary, then 10 s before the next
request's first token, because the shortened conversation shares no
prefix with the cached one. When compaction becomes frequent, run
[`stats`](cli.md#stats): its Profile fit table compares the context of
each request in your sessions, tool schemas and global context included,
with the slot of every loadable profile.

## What the container can and cannot do

- It can read and change every file below the project directory, including
  files ignored by Git. Do not use a directory that contains secrets or
  unrelated data as a project, and not the engine's own state
  (`~/.local/share/containers`, `~/.config/containers`, `~/.docker`),
  which decides what your next container runs. [`agent`](cli.md#agent)
  lists the directories the wrapper refuses.
- It can run any command installed in the image, Git and curl included,
  and in the pi image the tools of the selected
  [features](features.md). It cannot install system packages; a feature
  is how a package gets into the image.
- It has no route out, resolves no internet names, and reaches no browser
  UI by default ([Networks](privacy.md#networks) says which containers
  share a network). Its other host inputs are read-only: agent settings,
  its model list, and the skills.
- It has no GPU or other hardware device, except with the
  [`igpu`](features.md#igpu) feature: then it can open the AMD GPU's
  render node, so the host kernel's amdgpu driver runs its commands, and
  a flaw in that driver is reachable from the container. A render node
  offers rendering and compute, not mode setting. Isolation from the
  host's other GPU clients, the desktop included, is the driver's, and a
  GPU hang or reset can disturb the host's display. When the node is not
  open to everyone, rootless Podman passes it with `keep-groups`, which
  keeps all your supplementary groups for access to the mounted files.
- It reads the skills and any `AGENTS.md` inside the project, so a cloned
  repository can instruct the agent. Project-local code runs inside the
  container as soon as the agent loads it. With the shipped
  `defaultProjectTrust: ask`, pi's `.pi/` resources (subagent
  definitions, extensions, prompts, skills, MCP servers) are expected
  not to load until you accept a prompt; nothing gates oh-my-pi's Bun
  configuration (a `bunfig.toml` `preload`).
- Files it writes can run on the host later: `.git/hooks`, `core.hooksPath`
  or `credential.helper` in `.git/config`, Makefiles, package scripts, and
  `.envrc`. Git does not show changes below `.git/` in a diff, so inspect
  `.git/config` and `.git/hooks` after a session before running Git on the
  host.
- Its home is writable tmpfs, reset when the container stops, except
  the transcript, UI, and memory directories that [Storage
  layout](configuration.md#storage-layout) lists.
- Commits made inside the container use `GIT_AUTHOR_NAME` and
  `GIT_AUTHOR_EMAIL` from `.env`; without them, `git commit` fails with
  `Author identity unknown`.

When a task needs the network, for example to install packages, start
the session with `--egress`; [Egress](privacy.md#egress) says what else
the session then reaches.

## Cloud providers

`agent pi --cloud` and `ui <name> --cloud` offer cloud models beside the
local profile. The keys live in the file that `LLM_CLOUD_KEYS_FILE`
names; the wrapper mounts it read-only into that one session or UI and
never opens it. Start from the template, which lists the variables the
pinned pi reads for single-key providers:

```bash
cp cloud-keys.env.example local/cloud-keys.env && chmod 600 local/cloud-keys.env
bash bin/tokencrate agent pi --cloud --dir ~/src/my-project
```

Each line is `NAME=value` with an upper-case name; blank lines and
lines starting with `#` are skipped, and matching quotes around a value
are removed. The container's entrypoint exports each key without
expanding anything. It refuses a line with a carriage return and a name
the agent image owns, such as `PATH`, `LD_*`, `TOKENCRATE_*`, a
telemetry switch, or the memory features' `PI_MEMORY_*` and `HINDSIGHT_*`;
the refusal names the line and the variable, and the `case` list in
[`entrypoint.sh`](../services/agents/entrypoint.sh) is the full set.

A session starts on the local profile; pick a cloud model with `/model`,
or start on one with `-- --model <provider>/<model>`. The `roles` feature's
orchestrator and reviewer run on the session's model, its scout and
worker on the local profile, unless `work/PROJECT.md` names a model for
the role ([Long projects](#long-projects)); the reviewers, scouts, and
workers of an area orchestrator get the same models, not the area
orchestrator's. A provider is offered as soon as its key variable
is set, with the regional and plan variants that read the same
variable; `HF_TOKEN` in the file enables pi's Hugging Face provider.
The wrapper does not set up a provider that needs a login or a second
variable, such as pi's ChatGPT subscription (`openai-codex`).

Use `--cloud` only in a project you trust:

- The whole conversation leaves the machine, the turns the local model
  answered included ([What leaves the
  machine](privacy.md#what-leaves-the-machine)).
- Every process in the session can read the keys and use the route
  out, so a project whose `AGENTS.md` or scripts ask for the keys can
  send them anywhere. A key printed into a transcript stays in the
  project's agent home, which later sessions and browser UIs of that
  project mount.
- A browser UI started with `--cloud` holds the keys until it stops
  ([`ui`](cli.md#ui) says what stops it), and whatever reaches its port
  can use them, every local process and every other browser UI
  included. Run one such UI at a time and stop it when the work is
  done.
- The wrapper refuses `agent omp --cloud`: oh-my-pi fills unset
  provider settings, base URLs included, from `.env` files in its home,
  its configuration root, and the project (`.env`, `.env.local`,
  `.env.development`, `.env.development.local`), so a project could
  send a key and every prompt to a server of its choosing. For the same
  reason, an oh-my-pi session with `--egress` in a project whose `.env`
  holds a provider key reaches that provider.

### Without a local model

On a host that cannot run llama.cpp, set `LLM_MODEL_SERVER=false` in
`.env`: no model server starts, `up` is not needed, and pi with its
features, stacks, skills, and browser UIs runs on cloud models only.
Every `agent pi` and `ui` start then needs `--cloud` and the keys file
above. pi starts on its own default model of the first provider with a
key, `/model` or `-- --model <provider>/<model>` picks another, and
every `roles` subagent runs on the session's model. What needs the
local model is refused: oh-my-pi, the judge service, the memory server
(so `--memory` with the `hindsight` feature), the dashboard, and the
commands [CLI reference](cli.md) lists.

## Skills

Skills follow the Agent Skills standard: a directory with a `SKILL.md`
whose frontmatter carries `name` and `description`. Agents read the
description at start and load the body only when a task matches. Every
start of pi or oh-my-pi (`agent`, `ui`, `smoke --agent`) links the
selected skills, and no others, into `~/.agents/skills`.

Skills come from sources:

- A skill source, `config/skill-sources/<source>.toml`, pins skills of
  one public repository at one commit, each with the tree digest of its
  directory. A skill's `requires` names the skills of its source that it
  calls; selecting the skill selects them too. The shipped sources are:
  - `pocock` ([mattpocock/skills](https://github.com/mattpocock/skills)):
    engineering and productivity skills.
  - `skill-crate` ([SkillCrate](https://github.com/angelo-lesniak/skill-crate)):
    orchestration, documentation, game design, and UX design.
  - `playwright` ([microsoft/playwright](https://github.com/microsoft/playwright)):
    `playwright-cli`, which the `browser` feature names.
  - `superpowers` ([obra/superpowers](https://github.com/obra/superpowers)):
    `verification-before-completion`, which allows no success claim
    without a command run to prove it. `orchestrating` has the same rule,
    so the skill is for a session without `orchestrating`.
  - `anthropic` ([anthropics/skills](https://github.com/anthropics/skills)):
    `frontend-design`, for a landing or marketing page, and `mcp-builder`,
    for writing an MCP server. `frontend-design` and `ux-design` give
    opposite advice for an app, so select one of them. `mcp-builder`
    fetches the SDK documentation, which needs `--egress`; its evaluation
    step installs Python packages and calls the Anthropic API, so it runs
    only in a `--cloud` session with an Anthropic key.

  No shipped skill set selects the `superpowers` or `anthropic` skills;
  select them with `LLM_SKILLS` or `--skills`.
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

`agent pi --memory project` keeps the store of the `memory` and
`hindsight` features for the project, `--memory global` one store for all
projects. Without `--memory`, and in a browser UI, the `memory` store
lasts until the container stops and `hindsight` is inert.

- **`memory`** keeps Markdown files in its store ([Storage
  layout](configuration.md#storage-layout) says where); delete a file
  to remove that memory.
- **`hindsight`** uses the memory server ([`agent`](cli.md#agent) says
  which sessions reach it). To delete every bank, run `down` and empty
  `LLM_AGENTS_DIR/hindsight`.

An instruction planted in a memory reaches later sessions, and with
`global` other projects. [Networks](privacy.md#networks) says which
sessions can read and change a bank.

## Long projects

A project larger than one context keeps its state in files under
`work/` in the project: the goal, one file per task with its
acceptance criteria, the decisions, and the questions for you. The
`orchestrating` skill, which the default skill set `core` selects,
defines the files and the loop. The session delegates each task to a
`roles` worker, has a reviewer check it, and commits it after a pass.

```bash
bash bin/tokencrate agent pi --features coding,roles,guard --dir ~/src/my-project
```

To start a project, type `/project <idea>` in the session, a prompt
template of the `roles` feature in pi and pi-web. The session asks one
question at a time, each with its recommendation: the goal, when it is
done, the scope, the milestones, the verify command, autopilot, and the
stop conditions. It proposes a flat project, where the session
dispatches every task, or a layered one with an area orchestrator per
separable part, writes `work/`, shows you `work/PROJECT.md` with the
choices you left to it, and runs the project after your approval.

With a `work/` directory, the `roles` feature's work extension:

- shows a status such as `work: 2 ready, 1 doing, 5/12 done, 1 blocker`
  in pi's footer and pi-web's bottom bar;
- puts `work/STATE.md` and the ready tasks back into the conversation
  after every compaction;
- when `work/PROJECT.md` sets `autopilot: true`, continues a run that
  ends while tasks are ready or in review, at most five times for each
  prompt you send and only after a stretch that finished a task;
- runs each subagent on the model `work/PROJECT.md` names for its task
  or role, and shows them, such as `models: worker claude-haiku-5-5,
  reviewer claude-opus-5-5`;
- blocks a launch of an agent other than the four roles, or with a `cwd`
  outside the project or in a worktree, and ignores the project's own
  agent files of those names.

`work/PROJECT.md` names a model per role in its frontmatter
(`worker-model`, `reviewer-model`, `scout-model`, `orchestrator-model`,
`milestone-model`), and a task's `model:` line picks one for every child
of that task. A reasoning model thinks at `high` unless the value ends
in a level such as `:low`. The `work_models` tool lists the exact ids,
and `/project` offers them.

A launch may name only a role, `inherit`, your or the launching
session's model, or a `work/PROJECT.md` value. This guards against
mistakes, not a hostile project: any role with `bash` can start pi.

A run, its area orchestrators included, keeps the models
`work/PROJECT.md` named when your prompt started it; a change applies
from your next prompt, with one message to the session. A `/project`
run, which writes `work/`, launches on default models.

A cloud model needs a `--cloud` session with its provider's key ([Cloud
providers](#cloud-providers)) and a provider built into pi, as a child
loads only its role's extensions. A model without a key or an id pi
does not know is marked in the status and in one message to the
session, and its role runs on its default model. [What leaves the
machine](privacy.md#what-leaves-the-machine) lists what a cloud child
sends.

Questions the agent cannot decide go to `work/BLOCKERS.md`, each with
its recommended answer, while the work they do not block continues;
answer under the entry and send a prompt. The `orchestrator` role runs
one area of the project as a child that starts its own scouts,
workers, and reviewers, one level deep. A child that waits for its
children holds no slot, so on a two-slot profile one area orchestrator at
a time keeps both slots busy with its children; two at once queue four
requests on two slots. An orchestrator needs a slot of 64K or more
([32K slots](troubleshooting.md#pi-compacts-after-almost-every-tool-call-on-a-32k-profile)).

Run a project on a profile with two or more slots. On a one-slot
profile such as the default, the orchestrator and its children share
the slot, so each switch between them recomputes a prompt the slot no
longer holds: in orchestrated Qwen3.8-27B builds of a six- or seven-task
Godot game, two per profile, these cache misses cost about 290 s per
build on `qwen3.8-27b-q4-mtp-256k`, about 35 s on
`qwen3.8-27b-q4-mtp-2x128k`, and about 65 s on
`qwen3.8-27b-q4-mtp-3x80k`. Every build but one, which ran out of its
75 minutes, passed all eight hidden checks; two builds per profile do
not show whether two or three slots work better.

`memory: true` in `work/PROJECT.md`, in a session with the `hindsight`
feature and `--memory project`, makes the orchestrator keep your preferences
and feedback in the memory server and ask it before decisions of taste;
project state stays in the files.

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
`npx` and remote servers need `--egress`.

## Browser UIs

`bash bin/tokencrate ui <name>` starts a browser UI for pi, and
`ui list` prints the UIs ([`ui`](cli.md#ui) lists the options). The
shipped UI is `pi-web`:
[agegr's pi-web](https://github.com/agegr/pi-web), with a session tree,
a file browser, Git diffs, and a terminal. The UI runs inside a pi
container, opens the project `ui` names, and shares its pi transcripts
with terminal sessions; its own state persists per project beside them.

The UI has no password, and its terminal and file editor have the
agent's access to the project; [Browser UIs](privacy.md#browser-uis)
says who can reach it. Extension dialogs appear in the browser.

## Use three clients with one model

A terminal pi, a terminal oh-my-pi, and pi-web can work on one project
at once. Start each with the same `--profile` and `--dir`, and give
each client its own conversation: concurrent writes to one conversation
are not safe. On a profile with one slot, their requests queue.

## Agent configuration

The defining files are
[`config/agents/pi/settings.json`](../config/agents/pi/settings.json),
[`config/agents/omp/config.yml`](../config/agents/omp/config.yml),
`config/agents/omp/AGENTS.md` (oh-my-pi's global context),
[`services/agents/entrypoint.sh`](../services/agents/entrypoint.sh), and
the agent volumes in `compose.yaml`. Edit them to change the next
container's defaults; TokenCrate has no separate input for private agent
settings, themes, or keybindings.

The entrypoint writes the agent configuration into the fresh home at
every start. A model chosen with `/model` in oh-my-pi lasts until the
container stops, but a key that `config/agents/omp/config.yml` sets
cannot be changed in the session: that file overlays the home and the
project. Neither bash tool reads shell startup files from the home.

A running UI container serves one project and one home, shared by its
conversations. An agent in one conversation can change what later
conversations and sessions execute or read: project hooks and scripts,
`AGENTS.md`, `.pi/`, retained transcripts, and UI configuration.
Changes elsewhere in the agent home last until the container stops.
Stop the UI between tasks that must not trust each other, and inspect
the project and the retained UI directories before trusting a later
session.
