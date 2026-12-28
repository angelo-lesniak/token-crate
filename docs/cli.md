# CLI reference

Run commands on the host as `bash bin/tokencrate <command> ...`;
`<command> --help` prints the usage of that command and its subcommands,
and `help` that of all. The model server is llama.cpp's llama-server in a
container; it loads one [profile](models.md) at a time, the one that a
request names in its `model` field.

- `--profile <id>` selects a profile instead of `LLM_DEFAULT_PROFILE`.
- With `LLM_MODEL_SERVER=false` ([Without a local
  model](agents.md#without-a-local-model)), `up`, `logs`, `smoke`,
  `bench`, and `--profile` are refused, `agent pi` and `ui` need
  [`--cloud`](#agent), and `smoke --agent pi` needs `--egress`.
- Lists are comma-separated. A flag that takes a value is refused when
  given twice, except `--publish`, whose entries add up.
- Commands that start or stop containers wait for each other on a lock in
  `build/locks/`. Do not delete that directory: a command that starts
  after the deletion does not wait for the one that still holds the old
  lock.

## init

```text
bin/tokencrate init
```

Creates the host storage directories and, if missing, a `.env` that
holds only a comment; an existing `.env` keeps its content and gets mode
`0600`. The cloud keys file is not created ([Cloud
providers](agents.md#cloud-providers)).

## doctor

```text
bin/tokencrate doctor [--profile id]
```

Checks the host and prints one `[ok]`, `[warn]`, or `[fail]` line per
check. It compares the host with the `[requires]` of the
[profile](models.md), so nothing needs to be downloaded first. `up` runs
the same checks and stops on a `[fail]` line.

```bash
bash bin/tokencrate doctor --profile qwen3.8-27b-q4-mtp-160k
```

## up

```text
bin/tokencrate up [--weights names] [--timeout seconds]
```

In order:

1. Runs the checks of [`doctor`](#doctor) for `LLM_DEFAULT_PROFILE`.
2. Fails when the weights of the default profile or of the judge service
   are neither present nor named with `--weights`, then downloads and
   verifies the named ones. Plain `up` downloads nothing.
3. Prepares every profile whose files are present and names them; the
   others wait for a download or, behind the [build
   gate](models.md#build-gate), for a newer llama.cpp build.
4. Builds the server's image when it is missing or its inputs changed.
5. Starts the model server and the container that publishes its port. A
   running model server is kept, and with it the loaded model, unless its
   image, its settings, a prepared profile, a chat template, or
   [`ui-config.json`](configuration.md#built-in-chat-ui) changed. Running
   sessions reach a replaced model server without a restart.
6. Waits until `LLM_DEFAULT_PROFILE` is loaded. When a running model
   server holds another profile, the default loads on its first request
   instead, unless a judge service shares the GPU.
7. With `LLM_JUDGE_SERVER=true`, starts the [judge
   service](configuration.md#judge-service) and waits until it answers.

`--timeout` limits the wait (default `600` seconds). When it expires, the
container keeps loading; `status` shows the profile once it is loaded.

```bash
bash bin/tokencrate up --weights qwen3.8-27b-ud-q4-k-xl
bash bin/tokencrate up
```

## down

```text
bin/tokencrate down
```

Removes every container of this `COMPOSE_PROJECT_NAME`, its volumes, and
on Docker its networks. Running sessions and browser UIs end. Images and
host data, the proxy logs included, are kept.

## status

```text
bin/tokencrate status
```

Shows the containers of this `COMPOSE_PROJECT_NAME`; each browser UI with
its address, its project, and, unless it is offline, its access (`cloud`
for cloud keys, `filtered` for an allowlist, or `report`); the published ports of each session; and the
state of each profile the model server can load.

## logs

```text
bin/tokencrate logs
```

Follows the log of the model server until interrupted. The server process
of each loaded profile writes there too, its lines prefixed with the
process's port.

## smoke

```text
bin/tokencrate smoke [--profile id] [--basic]
bin/tokencrate smoke --agent pi [--profile id] [--stack name] [--features names] [--ui name] [--skills names] [--skill-sets names] [--egress report|<allowlists,features,hosts>] [--publish ports]
```

**Model checks:** without `--agent`, runs the API probes of
[`probe.py`](../tokencrate/probe.py) for one profile, and writes the
report to `reports/smoke-<timestamp>.md`. `--basic` skips the checks that
need a capable model. The first chat completion loads the profile, which
can take minutes for a large model.

**Agent checks:** with `--agent`, starts the container the way
[`agent`](#agent) does, against a scratch project and home, and checks
from inside it that nothing but the ports of [What a session
reaches](privacy.md#what-a-session-reaches) leads out. It also runs the
`check` lines of each selected [feature](features.md#write-a-feature) and,
with `--ui <name>`, of that [UI](features.md#uis).
[`agent-check.sh`](../services/agents/agent-check.sh) defines the checks.
They prove that the routes are absent, not what the reachable model does,
and never carry a provider key.

- `--egress`: a connection that ignores the [session
  proxy](privacy.md#session-proxy) must fail, and the proxy must refuse
  what the value does not admit. The check does not contact the listed
  hosts.
- `--publish`: the host must reach each port, published on `127.0.0.1`
  alone.

```bash
bash bin/tokencrate smoke
bash bin/tokencrate smoke --agent pi
bash bin/tokencrate smoke --agent pi --egress npm --publish 5173
```

## bench

```text
bin/tokencrate bench [--profiles ids] [--iterations n] [--long]
```

Measures prompt-processing and generation tokens per second per profile,
averaged over `--iterations` requests (default `3`); `--long` adds a run
with a long prompt. Without `--profiles`, the default profile is measured;
several profiles load in turn. The report goes to
`reports/bench-<timestamp>.md`, and the measurements of each iteration to
the `.json` file beside it.

```bash
bash bin/tokencrate bench --profiles qwen3.8-27b-q4-mtp-2x128k,qwen3.8-27b-q4-mtp-160k
```

## stats

```text
bin/tokencrate stats [--since when]
bin/tokencrate stats --serve [--port port] [--since when]
```

Summarizes the saved transcripts below `LLM_AGENTS_DIR` ([storage
layout](configuration.md#storage-layout)); no container needs to run, and
deleting a project's directories removes it from the report. The Markdown
report, `reports/stats-<timestamp>.md`, carries no conversation text,
session names, or project paths. The page beside it, the `.html` file,
loads nothing external; its Egress table names each session with a route
out, its project directory's name, and the hosts it reached and was
refused.

The first table, Profile fit, compares the context of every request with
the slot of every profile that can load, so it also judges a profile you
have not run yet. The report's Definitions list defines each measure. Its
timings need the [`metrics` feature](features.md#shipped-features), part
of the default selection.

`--since <when>` keeps the sessions whose last message is at or after a
duration back from now (`30m`, `12h`, `7d`, `2w`) or an ISO date or
date-time in local time (`2026-09-20`, `2026-09-20T10:00`). A session that
spans the cutoff counts whole; the Egress table counts only the requests
after it.

`--serve` serves the page at `http://127.0.0.1:4210/` (`--port` selects
another [port](configuration.md#ports)) until Ctrl-C and saves nothing.
Above the report, it shows the last 60 seconds (Now) and up to 90 days
(History) of the model server's speed, load, and, on `nvidia`, GPU memory
and power. Both need the [metrics
collector](configuration.md#metrics-collector), which runs only with
`LLM_DASHBOARD=true`. A request counts when it completes, so a long answer
shows at its end. Every local process can read the page.

```bash
bash bin/tokencrate stats --serve
bash bin/tokencrate stats --since 7d
```

## transcripts

```text
bin/tokencrate transcripts [--dir path] [--since when] [--follow]
```

Prints the saved transcripts below `LLM_AGENTS_DIR`, one line per event:
the first line of each prompt and answer, each tool call with its main
argument, failures, compactions, and each answer's context, output tokens,
and stop reason. A subagent's transcript follows its session, labeled
`child <id>`. Unlike [`stats`](#stats), the output contains conversation
text and project paths.

`--dir` selects the project directory that `agent` or `ui` ran in, also a
deleted one; without it, every project is shown. `--since` takes the
values of [`stats --since`](#stats). `--follow` prints what the sessions
write from its start on, and with `--since` first the transcripts that it
selects.

```bash
bash bin/tokencrate transcripts --dir ~/src/my-project --since 2h
bash bin/tokencrate transcripts --follow --since 30m
```

## agent

```text
bin/tokencrate agent pi [--profile id] [--stack name] [--features names] [--skills names] [--skill-sets names] [--dir path] [--egress report|<allowlists,features,hosts>] [--cloud [report|<allowlists,features,hosts>]] [--memory project|global] [--publish ports] [-- args]
```

Opens pi in a container with the project directory mounted read-write
at the same absolute path it has on the host. [Coding agents and
skills](agents.md) says what the container can and cannot touch.

`--features` overrides `LLM_FEATURES` for this session; an empty string
selects plain pi. Each selection has its own image, built before its first
session ([Features](features.md)). When `--skills` or `--skill-sets` is
given, the two replace `LLM_SKILLS` and `LLM_SKILL_SETS`
([Skills](agents.md#skills)). `--stack <name>` selects a
[stack](features.md#stacks) in place of all three.

The project defaults to the current directory; `--dir` selects another. It
must lie below your home directory or an `LLM_PROJECT_ROOTS` entry. A start
refuses a directory that is, contains, or lies inside the TokenCrate
checkout, a storage directory, the cloud keys file, or the Git tokens file,
because the next start trusts what those contain. It also refuses a
linked worktree, a submodule, and a directory inside a larger repository,
whose Git data lies outside the mount; choose the repository root or a
standalone clone.

Without `--egress` or `--cloud`, the session has no route out. `--egress
<value>` gives it one through a [session
proxy](privacy.md#session-proxy). The value is:

- `report`: every public host name, logged;
- or a comma-separated list. An [allowlist](privacy.md#allowlists) adds
  its hosts, a feature the allowlists of its `egress` key, and a token
  with a dot is a host. The session reaches those hosts and nothing else.

When the session ends, the command prints on standard error the hosts that
the session reached and was refused, and the log file.
[Egress](privacy.md#egress) says what an allowlist does not limit. An
allowlist that admits a host of the Git tokens file also gives the session
that host's token ([Git over HTTPS](agents.md#git-over-https)).

`--cloud <value>` takes the values of `--egress` and also gives the
session the keys that its allowlists name, or with `report` every key in
the cloud keys file. Every process in the session can read those keys,
and what the session sends to a cloud model leaves this machine ([Cloud
providers](agents.md#cloud-providers)). With both flags, the session
reaches the hosts of both values and gets the keys of both; `--cloud`
without a value uses the value of `--egress`.

`--memory project|global` needs the `memory` feature and keeps its store
([Memory between sessions](agents.md#memory-between-sessions)). With
`--cloud`, the store's notes go to the cloud model; with `--memory global`
and a route out, the session can send every project's notes off the
machine.

`--publish <ports>` publishes ports of the session on the host's
`127.0.0.1` until the session ends. An entry is `<port>`, the same port on
the host and in the session, or `<host port>:<session port>`. A server in
the session may listen on `localhost` or on all interfaces, on any port
but `4201`, `4202`, and `3128`, which the session uses itself. [Published
ports](privacy.md#published-ports) says who else reaches the ports.

A hang-up or `SIGTERM` to the command stops the session, its proxy, and
its published ports. After `kill -9` of the command, the
session keeps running, with its keys, until pi exits or you run `down`.

To leave pi, press Ctrl-D, or Ctrl-C twice quickly. Arguments after `--`
go to pi: `-- --continue` reopens the last session of the project,
`-- --resume` lists the saved ones, and `-- -p "<prompt>"` answers one
prompt and exits. A scripted call (under `timeout`, in a pipeline, from
cron) needs no redirection, and a pipe on standard input reaches pi.

```bash
bash bin/tokencrate agent pi --dir ~/src/my-project
bash bin/tokencrate agent pi --profile qwen3.8-27b-q4-mtp-160k --egress npm,github --dir ~/src/my-project
bash bin/tokencrate agent pi --cloud anthropic,web --dir ~/src/my-project
bash bin/tokencrate agent pi --dir ~/src/my-project -- --continue
bash bin/tokencrate agent pi --stack web-game --dir ~/src/my-game --publish 5173
```

## features

```text
bin/tokencrate features list
```

Prints every shipped and private [feature](features.md) with its
description, the features it requires, and the skills it names, then the
current `LLM_FEATURES`.

## allowlists

```text
bin/tokencrate allowlists list
bin/tokencrate allowlists learn <name> [--dir path] [--since when] [--replace]
```

`list` prints every shipped and private [allowlist](privacy.md#allowlists)
with its class, description, hosts, denied hosts, and the cloud keys a
`--cloud` session gets with it.

`learn` writes `local/allowlists/<name>.toml` from the [session
proxy](privacy.md#session-proxy) log of a session in the current
directory, or in the project that `--dir` names. Run it after a session
started with `--egress report`. It reads the newest log with a request;
`--since`, given as for [`stats --since`](#stats), reads every log with a
request after the cutoff. A browser UI appends to one log across its
starts, so give `--since` for the newest one alone.

The list holds each host that answered with a `2xx` or `3xx` status, with
class `full`, because a log cannot show whether a host accepts uploads.
Comments in the file name the hosts it leaves out. Review the file before
you start with `--egress <name>`: remove each host the session must not
reach, and set a narrower class only when it holds for every host.

```bash
bash bin/tokencrate agent pi --egress report --dir ~/src/my-project
bash bin/tokencrate allowlists learn my-project --dir ~/src/my-project
bash bin/tokencrate agent pi --egress my-project --dir ~/src/my-project
```

## ui

```text
bin/tokencrate ui <name> [--profile id] [--stack name] [--features names] [--skills names] [--skill-sets names] [--dir path] [--port port] [--egress report|<allowlists,features,hosts>] [--cloud [report|<allowlists,features,hosts>]] [--publish ports]
bin/tokencrate ui list
bin/tokencrate ui stop [<name>]
bin/tokencrate ui logs [<name>]
```

`ui <name>` starts one instance of that [UI](features.md#uis) in the
background and prints its loopback address. A launch replaces only the
named UI and does not remember options from an earlier one.

The flags work as for [`agent`](#agent), with two differences. `--port`
selects the host port for this launch instead of the `host_port` of the
UI's manifest ([Ports](configuration.md#ports)). A UI started with
`--egress` or `--cloud` keeps its access, and its keys, until `ui stop
<name>`, `down`, or a launch of the UI without the flag.

The command waits up to 90 seconds for the UI to answer HTTP, which does
not prove that the model answers. A UI that does not answer stays for `ui
logs <name>`. Two values of `COMPOSE_PROJECT_NAME` on one engine cannot
run the same UI at once.

`ui stop` without a name stops every UI. It keeps the model server, the
proxy log, saved sessions, and UI state.

```bash
bash bin/tokencrate ui pi-web --dir ~/src/my-project
bash bin/tokencrate ui pi-web --cloud anthropic --dir ~/src/my-project
bash bin/tokencrate ui stop pi-web
```

## display

```text
bin/tokencrate display view [--container name] [--display :n] [--port port]
```

Serves a view-only copy of the virtual display of a running session or
browser UI with the [`display` feature](features.md#display) to a VNC
viewer on the host, at `127.0.0.1:4212` (`--port` selects another
[port](configuration.md#ports)). The viewer's keys, pointer, and clipboard
do not reach the display. [Display viewer](privacy.md#display-viewer) says
who else can watch. The command serves one viewer at a time until Ctrl-C.

Each connection shows the newest display of `tokencrate-display run`, or
display `:<n>` with `--display`. With several sessions or UIs running,
`--container` names one; `status` lists them.

```bash
bash bin/tokencrate display view
vncviewer -AcceptClipboard=0 127.0.0.1::4212   # TigerVNC; any VNC viewer works
```

## weights

```text
bin/tokencrate weights list
bin/tokencrate weights fetch <name> [<name> ...] | all
bin/tokencrate weights status [--verify] <name> [<name> ...] | all
bin/tokencrate weights draft hf:<owner>/<repo>:<file.gguf>
```

`fetch` prints the licenses and model cards, then downloads and verifies
the named weights into `LLM_WEIGHTS_DIR`. `all` includes the weights
behind the [build gate](models.md#build-gate). [Hugging Face access and
storage](models.md#hugging-face-access-and-storage) covers the token,
download resume, and the free-space check.

`status` runs the same verification without network access. A file is read
in full once, and its checksum match is recorded in a
`<file>.tokencrate-verified` stamp beside it; later runs trust the stamp
while the file's size and modification time are unchanged. `status
--verify` reads every present file again. `up` reads no model file; it
warns about one whose size or stamp is not the pinned one, and serves it.

`draft` prints a manifest for one Hugging Face GGUF file ([Add a
model](models.md#add-a-model)). For a split GGUF, name the first shard
(`00001`); the draft includes the others.

```bash
bash bin/tokencrate weights fetch qwen3.8-27b-ud-q4-k-xl
bash bin/tokencrate weights status --verify all
bash bin/tokencrate weights draft hf:unsloth/Qwen3.8-27B-GGUF:Qwen3.8-27B-UD-Q6_K_XL.gguf
```

## profiles

```text
bin/tokencrate profiles list
bin/tokencrate profiles check
```

`list` prints each profile's weights, memory requirements, description,
and any newer llama.cpp build it needs ([Build
gate](models.md#build-gate)). Run `check` after editing a profile or a
weights manifest; it does not inspect model files.

## skills

```text
bin/tokencrate skills list
bin/tokencrate skills fetch <source> [<source> ...] | all
bin/tokencrate skills status <source> [<source> ...] | all
```

[Skills](agents.md#skills) says what a skill source is. `list` prints each
source with its skills and their state (`ready`, `not at its pin`, or `not
fetched`), the private skills, and the selection settings.

`fetch` downloads every skill of the named sources that is not `ready`
into `LLM_SKILLS_DIR/<source>/<skill>` and checks its tree digest. It then
deletes every other skill directory in the source's folder, so a skill you
put there yourself is lost. A session start fetches the missing skills it
selects by itself; run `fetch` to move fetched skills to a changed pin.
`status` exits with status 1 when a skill is missing or does not match its
pinned digest.

```bash
bash bin/tokencrate skills fetch pocock skill-crate
bash bin/tokencrate skills status all
```

## skill-sets

```text
bin/tokencrate skill-sets list
```

Prints every shipped and private skill set with its skills, then the
selection settings ([Skills](agents.md#skills)).

## stacks

```text
bin/tokencrate stacks list
```

Prints every shipped and private [stack](features.md#stacks) with its
features, skill sets, and skills.

## pins

```text
bin/tokencrate pins
bin/tokencrate pins check [component|all]
```

With no arguments, prints the pins of `pins.env`.

`pins check` prints, per component, the current value and the latest
eligible upstream version. A component is named by its key without `_TAG`
or `_VERSION`, in lower case with hyphens (`NODE_TAG` is `node`); the four
llama.cpp image pins are one component, `llama-cpp`. For pi, it also prints
the pi version that the newest pi-web release requires, and
`PI_VERSION` must be that version. When an update is available, the output ends with `KEY=VALUE`
lines to paste into `pins.env`; the command writes nothing.

[Upgrade a pin](../CONTRIBUTING.md#upgrade-a-pin) names the checks that
follow an upgrade.

```bash
bash bin/tokencrate pins
bash bin/tokencrate pins check llama-cpp
```
