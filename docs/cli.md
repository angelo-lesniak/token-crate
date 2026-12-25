# CLI reference

Run commands as `bash bin/tokencrate <command> ...`; `bash bin/tokencrate
help` prints the usage of every command, and `bash bin/tokencrate
<command> --help` (or `-h`) that of one command and its subcommands.
The syntax blocks below show every command and flag. Use the wrapper
rather than direct Compose calls, which skip TokenCrate's checks and
generated configuration. "The model server" on
this page is llama-server in router mode, which routes each request to a
profile by its `model` field.

General rules:

- Commands run on the host as your user. The
  [README](../README.md#start-here) lists host tools and engine
  requirements. [Privacy and containment](privacy.md#what-leaves-the-machine)
  lists commands that use the network.
- Between `up` and `down`, every command uses the engine `up` recorded
  ([When a change takes effect](configuration.md#when-a-change-takes-effect)).
- `--profile <id>` selects a profile instead of `LLM_DEFAULT_PROFILE` for
  `doctor`, `smoke`, `agent`, and `ui`; `bench --profiles <ids>` takes a
  list. `smoke`, `bench`, `agent`, and `ui` refuse when neither names a
  profile.
- With `LLM_MODEL_SERVER=false` ([Without a local
  model](agents.md#without-a-local-model)), `up`, `logs`, `smoke`,
  `bench`, and `--profile` are refused, `agent pi` and `ui` need
  [`--cloud`](#agent), `smoke --agent pi` needs `--egress` and probes no
  model endpoint, and `doctor` skips the GPU and port checks of the
  model server.
- Every flag that takes a value is refused when given twice, except
  `--publish`, whose entries add up. A list (`--features`, `--skills`,
  `--skill-sets`, `--weights`, `--profiles`) is comma-separated and
  parsed like the list settings in [The `.env`
  file](configuration.md#the-env-file).
- The commands that start or stop containers (`up`, `down`, `ui`, and
  `smoke --agent`) take one lock per checkout and Compose project,
  `build/locks/<COMPOSE_PROJECT_NAME>.lock`; a waiting command names the
  holder. A terminal `agent` session never takes it: its pre-flight
  checks refuse on their own when the running containers change. Do not
  delete `build/locks/`: the lock is an `flock` on the open file, so a
  command that starts after the deletion takes a new lock and starts or
  stops containers while the holder still does.

## init

```text
bin/tokencrate init
```

Creates the host storage directories and, if missing, a `.env` that
holds only a comment; an existing `.env` keeps its content. Either way
the `.env` gets mode `0600`. The cloud keys file is not created
([Cloud providers](agents.md#cloud-providers)).

## doctor

```text
bin/tokencrate doctor [--profile id]
```

Checks the host and prints one `[ok]`, `[warn]`, or `[fail]` line per
check. `up` runs the same checks before it downloads anything and stops
on a `[fail]` line; a `[warn]` line is something `up` can start without,
such as a profile waiting behind the [build gate](models.md#build-gate).
The profile checks compare the host with the `[requires]` of the
[profile](models.md) file, so nothing needs to be rendered or downloaded
first; with no profile selected they are skipped. System memory is
compared with `ram_gib` with 5 percent of slack for what the firmware
and kernel reserve (a 96 GB machine reports about 93 GiB).

```bash
bash bin/tokencrate doctor --profile qwen3.8-27b-q4-mtp-160k
```

## up

```text
bin/tokencrate up [--weights names] [--timeout seconds]
```

In order:

1. Runs the checks of [`doctor`](#doctor) for `LLM_DEFAULT_PROFILE` and
   stops on a `[fail]` line.
2. Refuses, before downloading, an existing internal network that
   breaks the [internal-network rule](privacy.md#internal-networks).
3. Removes what a killed wrapper left ([`agent`](#agent)).
4. Downloads and verifies only the weights named with `--weights`.
   Plain `up` downloads nothing, and the default profile's files must be
   present or startup fails.
5. Renders every profile whose files are present into `build/`: the
   llama.cpp preset file `models.ini` and the agent model lists. A profile
   behind the [build gate](models.md#build-gate) is left out.
6. Builds the runtime image when it is missing or its inputs changed.
7. Under the lock, starts the llama container and `llama-forward`, which
   publishes the llama API ([Networks](privacy.md#networks)), and records
   the engine in `build/stack.json`. Compose recreates a container only
   when the rendered `models.ini` or its service configuration changed.
8. Waits for the router to answer and for `LLM_DEFAULT_PROFILE` to be
   ready. On a model server that was already running, if another profile
   occupies the slot, `up` reports it and leaves the default to load on
   first request; with `LLM_JUDGE_SERVER=true` and the judge on the
   model server's GPU, it loads the default in that profile's place,
   because `doctor` checked the room for the judge beside the default
   only. The wait fails if the container exits or disappears (a `down`
   meanwhile, since the build and the wait run without the lock), the
   profile's llama-server process exits while loading, or the timeout
   expires.
9. With `LLM_JUDGE_SERVER=true`, starts the [judge
   service](configuration.md#judge-service) and waits until it answers.
   That wait fails if the judge container stops (as when Kev-4B does
   not fit beside the default profile) or the timeout expires.
10. Names each running session, UI, and session proxy that holds
    another address for `llama` than `llama-forward`'s
    ([Networks](privacy.md#networks) says why to restart it).

| Flag | Meaning |
| --- | --- |
| `--weights <names>` | Download and verify these weights first |
| `--timeout <seconds>` | Maximum time to wait for readiness; default `600`. On expiry the container keeps loading; `status` shows the profile once it is loaded, and a second `up` keeps the container |

```bash
bash bin/tokencrate up --weights qwen3.8-27b-ud-q4-k-xl
bash bin/tokencrate up
```

## down

```text
bin/tokencrate down
```

Stops and removes the model server, terminal-agent containers, all
browser UIs, the port forwarders, the session proxies, the judge
service, the Compose networks and session networks, and
`build/sessions/`, which ends active agent sessions. Images and host data, the proxy logs
included, are kept. `down` finds its containers and networks by the
Compose project labels, so it works even when the pins are invalid. A
network of the project's name made without those labels is left alone,
and `up` refuses until it is removed by hand.

## status

```text
bin/tokencrate status
```

Shows all containers of the selected Compose project, each browser UI
with its forwarder, address, mounted project, and its access: `cloud`
for the keys file, and `filtered` (an allowlist) or `report`; each port
forwarder with its target and ports; and, while the model server runs,
the state the router reports for each rendered profile. It works
without valid pins or rendered files and does not wait for a start or
stop in progress.

## logs

```text
bin/tokencrate logs
```

Follows the llama container logs, including the output of every
llama-server process the router starts for a profile (prefixed with the
process's port), until interrupted.

## smoke

```text
bin/tokencrate smoke [--profile id] [--basic]
bin/tokencrate smoke --agent pi [--profile id] [--stack name] [--features names] [--ui name] [--skills names] [--skill-sets names] [--egress report|<allowlists,features,hosts>] [--publish ports]
```

**Model checks:** without `--agent`, runs the API probes of
[`probe.py`](../tokencrate/probe.py) for one profile against the published
port, prints the report, and writes it to `reports/smoke-<timestamp>.md`.
The first chat completion loads the profile, which can take minutes for a
large model. `--basic` skips the checks that need a capable model, so
that a tiny model can still check the transport and template.

**Agent checks:** with `--agent`, `smoke` starts the container the way
[`agent`](#agent) does, against a scratch project and home in a
temporary directory, and needs what `agent` needs. It checks from inside
the container that there is no route out, no name resolution, no
reachable browser UI, port forwarder, or agent or session proxy of
another session, and on Docker no gateway address, plus the user, home,
project, skills, and read-only root filesystem
([`agent-check.sh`](../services/agents/agent-check.sh) defines the
checks). With the model server, it also checks that the model answers
through the session proxy's relay, and that the llama and judge
containers sit on internal networks alone and resolve no public name
([What leaves the machine](privacy.md#what-leaves-the-machine)). It
saves no report, and it proves that the routes are absent, not what the
reachable model does.
For pi, `--features` overrides `LLM_FEATURES`, and each selected
feature's `check` lines ([Write a feature](features.md#write-a-feature))
add one line per feature. `--ui <name>` builds that
[UI](features.md#uis) into the checked image too, so its `check` lines
run; the container is still a terminal agent's. `--skills`,
`--skill-sets`, and `--stack` select as for [`agent`](#agent). A browser
UI, a port forwarder, or another session is probed only while it runs;
with no other session running, the check says so in a warning.

`--egress` and `--publish` place the container as they place an
[`agent`](#agent) session, and the check never carries a provider key:

- An allowlist or `report`: a connection that ignores the [session
  proxy](privacy.md#session-proxy) must fail, the proxy must answer
  `403` for an address, the model by name, port 22, and, with an
  allowlist, an unlisted name. Which listed host answers is not
  probed.
- `--publish`: the host must reach each port through the session's port
  forwarder, published on `127.0.0.1` alone.

```bash
bash bin/tokencrate smoke
bash bin/tokencrate smoke --agent pi
bash bin/tokencrate smoke --agent pi --egress report
bash bin/tokencrate smoke --agent pi --egress npm --publish 5173
```

## bench

```text
bin/tokencrate bench [--profiles ids] [--iterations n] [--long]
```

Measures prompt-processing and generation tokens per second per profile
from llama-server's `timings`, averaged over `--iterations` requests
(default 3); `--long` adds a run with a long prompt. Without
`--profiles`, the default profile is measured. Profiles are loaded in turn,
so measuring several profiles swaps models. The report is printed and
written to `reports/bench-<timestamp>.md`, with the per-iteration
measurements in `reports/bench-<timestamp>.json`.

```bash
bash bin/tokencrate bench --profiles qwen3.8-27b-q4-mtp-2x128k,qwen3.8-27b-q4-mtp-160k
```

## stats

```text
bin/tokencrate stats [--since when]
bin/tokencrate stats --serve [--port port] [--since when]
```

Summarizes the retained transcripts below `LLM_AGENTS_DIR` ([storage
layout](configuration.md#storage-layout)), so it works with no
container running; each transcript with at least one model answer counts as one
session. `smoke --agent` adds nothing, and deleting a project's
directories removes it from the report. The command reads usage numbers
and metadata only, never message content; the Markdown report carries no
conversation text, session names, or project paths.

The report is printed and written to `reports/stats-<timestamp>.md` and,
as a self-contained page that loads nothing external,
`reports/stats-<timestamp>.html`. Its first table judges every profile
[`up`](#up) rendered against the context of every request in the
report, so it also judges a profile you have not run yet; the report's
Definitions list defines each measure. pi records request timings only
when the [`metrics` feature](features.md#shipped-features), part of the
default selection, is loaded. The page also has an Egress table: one
row per [session proxy](privacy.md#session-proxy) log with a request in
the `--since` scope, naming the session, its project directory's name,
and the hosts its proxy reached and refused, with the bytes sent and
received.

`--since <when>` keeps the sessions whose last message is at or after a
duration back from now (`30m`, `12h`, `7d`, `2w`) or an ISO date or
date-time in local time (`2026-09-20`, `2026-09-20T10:00`); a session
that spans the cutoff counts whole, while the Egress table counts only
the requests at or after the cutoff. With `--serve`, the cutoff is fixed
when the server starts.

`--serve` serves the page at `http://127.0.0.1:4210/` (`--port` selects
another [port](configuration.md#ports)) and saves nothing. It runs in
the foreground until Ctrl-C; [`down`](#down) does not stop it. Below a
header with the status line and the history range, the page has three
bands:

- **Now**: the last 60 seconds, updated every 5 seconds: generated and
  prompt tokens per second, requests running and queued, GPU memory on
  `nvidia`, and draft acceptance for a profile that drafts with MTP;
  then the verdict on the loaded profile.
- **History**: how fast each profile ran, how busy the model server
  was, and, on `nvidia`, how much GPU memory and power it used, over
  the range picked in the header, from 15 minutes to 90 days (`6h` by
  default, kept in the URL as `?range=`), or a stretch dragged across a
  chart. It reloads every 60 seconds.
- **Usage**: the report, re-read every 60 seconds and replaced in place.

Now and History show the samples of the [metrics
collector](configuration.md#metrics-collector), which runs only with
`LLM_DASHBOARD=true`; without them, the header and the Now band say why
and what to run. A speed is tokens over llama.cpp's own busy seconds;
a stretch with under 0.1 s of them, such as a 1-token request, shows
no speed. llama.cpp counts a request when it completes, so a long
answer shows at its end. The page never loads a profile.

The server binds loopback only and answers `/` and `/history`, the
collector's samples as JSON, only for requests whose `Host` header names
its own address. Anything local that can open the port can read the
report's numbers, the history, and the Egress table.

```bash
bash bin/tokencrate stats --serve
bash bin/tokencrate stats --since 7d
```

## transcripts

```text
bin/tokencrate transcripts [--dir path] [--since when] [--follow]
```

Prints the retained transcripts below `LLM_AGENTS_DIR` one line per
event, so you can see turn by turn what an agent session did or is
doing: the first line of each prompt and answer, each tool call with its
main argument (a path, command, or pattern), failed tool calls,
compactions, changes of model and thinking level, and each answer's
context, output tokens, and stop reason. A subagent's transcript follows
its session, labeled `child <id>`. Unlike [`stats`](#stats), the output
contains conversation text and project paths; nothing is saved, and it
works with no container running. Each field is cut to one line of at
most 160 characters, and control and format characters print as spaces,
so transcript text cannot change the terminal.

`--dir` selects the project directory that `agent` or `ui` ran in, also
a deleted one; without it, every project is shown. `--since` keeps the
transcripts written to at or after the cutoff, given as for [`stats
--since`](#stats).

`--follow` keeps printing what the sessions write until Ctrl-C. A
transcript that exists when it starts is printed from its end, or whole
when `--since` selects it; one that appears later is printed whole.

```bash
bash bin/tokencrate transcripts --dir ~/src/my-project --since 2h
bash bin/tokencrate transcripts --follow --since 30m
```

## agent

```text
bin/tokencrate agent pi [--profile id] [--stack name] [--features names] [--skills names] [--skill-sets names] [--dir path] [--egress report|<allowlists,features,hosts>] [--cloud [report|<allowlists,features,hosts>]] [--memory project|global] [--publish ports] [-- args]
```

Opens pi in a container with the project directory mounted read-write
at the same absolute path it has on the host. `--features` overrides
`LLM_FEATURES` for this session (an empty string selects plain pi), and
a feature brings the features it requires; each feature selection has
its own image, built before its first session ([Features](features.md)).

`--skills` and `--skill-sets` replace `LLM_SKILL_SETS` and `LLM_SKILLS`
for this session when either is given; the skills its features name
load either way, so `--skills ''` loads only those and what they
require. A skill is named `<skill>`, or `<source>/<skill>` when the bare
name is in several sources. [Skills](agents.md#skills) says what a
start selects and when it fetches.

`--stack <name>` selects a [stack](features.md#stacks) for one launch in
place of `--features`, `--skill-sets`, and `--skills`; it is refused with
any of them.

The project defaults to the current directory; `--dir` selects
another. After symbolic links are resolved, the project directory must:

- lie below your home directory or an `LLM_PROJECT_ROOTS` entry, without
  being that directory itself or the root;
- not be, contain, or lie inside the TokenCrate checkout, a storage
  directory, the cloud keys file, or the Git tokens file, because the
  next start trusts what those contain;
- carry no space, comma, colon, dollar sign, or quote, which a Compose
  mount cannot express.

The container sees only the project directory, so Git works there only
when the repository's `.git` data lies inside it. A start is refused on
a `.git` file or symbolic link (a linked worktree or a submodule), a
worktree's `commondir`, or a repository above the project, below your
home directory or its `LLM_PROJECT_ROOTS` entry; choose the repository
root or a standalone clone.

Without `--egress` or `--cloud`, the session has no route out.
`--egress <value>` gives it one through its [session
proxy](privacy.md#session-proxy), on ports 443 and 80, and `--egress`
without a value is refused:

- `report`: every public host name, logged; the session is unfiltered
  while it runs, and no value reaches more;
- a comma-separated list of [allowlists](privacy.md#allowlists),
  features, which add the allowlists of their `egress` key, and hosts,
  each a token with a dot. The session reaches those hosts and nothing
  else.

`report` absorbs the allowlists and hosts. The start prints each
allowlist with its class and the log file, and warns about lists of
class `full`; [Egress](privacy.md#egress) says what an allowlist limits
and what it does not. When the session ends, the wrapper prints on
standard error the hosts the session reached and was refused, and the
log file ([Session proxy](privacy.md#session-proxy)). No value reaches
an SSH Git remote, another port, UDP, the local network, or a service
on the host: do that work on the host. A start with allowlists that
admit a host of the Git tokens file gets a copy of that host's token
line, checked like the cloud keys file below, and warns that every
process in the session can read it ([Git over
HTTPS](agents.md#git-over-https)).

`--cloud` (pi only) also mounts, read-only into this one session, a
copy of the lines of the cloud keys file that `LLM_CLOUD_KEYS_FILE`
names whose variables its allowlists name, or every line with `report`.
Its value takes the form of `--egress`, so `--cloud anthropic` is
`--cloud --egress anthropic`; with both values the session reaches both
and gets the key lines of both values' allowlists.
`--cloud` without a value needs `--egress <value>`. Put the value after
the agent's name: in `agent --cloud pi` the flag has none. The wrapper
names the variables the session gets and warns that every process in
the session can read those keys and that the conversation and file
contents sent to a cloud model leave this machine. `--cloud` refuses a
file that is missing, not a regular file, open to group or others
(`chmod 600` fixes it), carries `:` or `,` in its path, or lies inside
the project, a storage directory, `config/`, `local/features/`,
`services/`, or `build/agents/pi/`, which containers mount or image
builds read, and a line it cannot use, naming it; [Cloud
providers](agents.md#cloud-providers) states the line rule and which
lines a session gets.
`--egress` alone hands the container no cloud key.

`--memory project|global` needs the `memory` feature ([Memory between
sessions](agents.md#memory-between-sessions)) and works with any
`--egress` and `--cloud` value. With `--cloud`, the command warns that
the store's notes go to the cloud model; with `--memory global` and a
route out, that the session can send every project's notes off the
machine.

`--publish <ports>` publishes ports of the session on the host's
`127.0.0.1` until the session ends. An entry is `<port>`, the same port
on the host and in the session, or `<host port>:<session port>`; entries
are comma-separated, and a repeated flag adds its entries. A host port
below `net.ipv4.ip_unprivileged_port_start` is refused; rootless Podman
also refuses a session port below `1024`. A server in the session must
listen on `0.0.0.0`, not on `localhost`; the agent's global context
says so, and [A published port closes the connection without an
answer](troubleshooting.md#a-published-port-closes-the-connection-without-an-answer)
gives the commands. [Published ports](privacy.md#published-ports) says
who else reaches the ports.

The session container is named `tokencrate-agent-<id>`, its session
proxy `tokencrate-proxy-agent-<id>`, and its port forwarder
`tokencrate-publish-agent-<id>`. A hang-up, `SIGTERM`, or Ctrl-C to the
wrapper stops the session and removes the proxy, the forwarder, and the
session network. A `SIGKILL` leaves the session running with the keys
it exported until `down` or the agent exits; the next `up` or `agent`,
`smoke --agent`, or `ui` start after that removes the forwarder, the
proxy, and the session network the wrapper left.

The command refuses to start unless:

- the last `up` added the profile to the router, which it does when the
  profile's model files are downloaded and the pinned llama.cpp build can
  load them;
- the model server runs the configuration the last `up` rendered; after
  a failed `up`, fix its error and run `up` again;
- the skill selection resolves, and every selected skill is fetched or
  its fetch succeeds ([Skills](agents.md#skills) gives the rules);
- the internal networks satisfy the [internal-network
  rule](privacy.md#internal-networks).

Arguments after `--` are passed to the agent binary; with pi's `-p`, the
agent answers one prompt and exits. Compose attaches your terminal only
when both standard streams are a terminal and the wrapper runs in the
foreground; otherwise (under `timeout`, in a pipeline, from cron) a
terminal it cannot read from is replaced by `/dev/null`, so a scripted
call needs no redirection and a pipe on standard input still reaches the
agent. [Coding agents and skills](agents.md) says what the container can
and cannot touch.

```bash
bash bin/tokencrate agent pi --dir ~/src/my-project
bash bin/tokencrate agent pi --profile qwen3.8-27b-q4-mtp-160k --egress npm,github --dir ~/src/my-project
bash bin/tokencrate agent pi --cloud anthropic,web --dir ~/src/my-project
bash bin/tokencrate agent pi --dir ~/src/my-project -- -p "Summarize this repository"
bash bin/tokencrate agent pi --stack web-game --dir ~/src/my-game --publish 5173
```

## features

```text
bin/tokencrate features list
```

Prints every feature under `config/features` and `local/features`
with its description and, in brackets, the features it requires and the
skills it names, then the current `LLM_FEATURES`.
[Features](features.md) says what a feature is and how to write one.

## allowlists

```text
bin/tokencrate allowlists list
bin/tokencrate allowlists learn <name> [--dir path] [--since when] [--replace]
```

`list` prints every allowlist under `config/allowlists` and
`local/allowlists` (marked `[local]`) with its class, description, hosts,
denied hosts, and the cloud keys a `--cloud` session gets with it. [Allowlists](privacy.md#allowlists) says what a class
means and how to write a list; `--egress` and `--cloud` name lists for
one start ([`agent`](#agent)).

`learn` writes `local/allowlists/<name>.toml` (mode `0600`) from the
[session proxy](privacy.md#session-proxy) log of a session in the
current directory, or in the project that `--dir` names, also a deleted
one. It reads the newest log that holds a request; `--since`, given as
for [`stats --since`](#stats), reads every log with a request at or after
the cutoff instead. Run it after a session started with `--egress
report`, which reaches every public host name on ports 443 and 80
([Egress](privacy.md#egress)). The list holds each host
that answered with a `2xx` or `3xx` status, with class `full`.
Comments in the file name the hosts it leaves out: the ones the proxy
refused, the ones that answered only with an error or not at all, and
addresses and local names. The command prints the class and asks you
to review the file before you start with `--egress <name>`.

`learn` refuses a name that a list cannot have, the name of a shipped
list, and a log with no host to list. It does not overwrite a private
list unless you give `--replace`.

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

`ui list` prints each [UI](features.md#uis) under `config/uis` and
`local/uis` with its default host port and description.

`ui <name>` starts one instance of that UI in the background and
prints its loopback address; a feature name is refused. The image
contains `LLM_FEATURES`, or `--features` or `--stack` for this launch, plus the
named UI. The project directory, `--profile`, the skill selection
(`--skills`, `--skill-sets`), `--stack`, and pre-flight checks are those of
[`agent`](#agent). A launch does not remember options from
an earlier one and replaces only the named UI; other UIs and the model
server keep running. A terminal session and a UI can use one project
([Use several clients with one
model](agents.md#use-several-clients-with-one-model)).

`--port` selects a host port for this launch only; without it the
forwarder publishes the manifest's `host_port` ([Ports](configuration.md#ports)).
An occupied port is accepted only when the named UI's own forwarder
holds it. Rootless Podman cannot publish a port below
`net.ipv4.ip_unprivileged_port_start` (normally `1024`).

The UI container is named `tokencrate-ui-<name>` and its forwarder
`tokencrate-ui-forward-<name>`, so two Compose projects on one engine
cannot run the same UI at once; the second launch is refused before
it changes anything. The command waits up to 90 seconds for the
forwarder to answer HTTP, which does not prove that the assistant
answers. A failed build leaves the previous UI intact; a failed start
leaves the UI in place for `ui logs <name>`, a retry, or `ui stop <name>`.

`--publish <ports>` publishes further ports of the UI container, as for
[`agent`](#agent).

`ui stop <name>` removes that UI, its forwarders, and its session proxy
and session network, if any; plain `ui stop` removes every UI. Neither
removes the model server, the shared networks, the proxy log, or saved
sessions and UI state. `ui logs <name>` follows the UI daemon
output; plain `ui logs` selects the only UI present.

`--egress` and `--cloud` take the values and grant the UI container the
access described for [`agent`](#agent); the forwarder receives neither
internet access nor keys. The UI holds its access until `ui stop
<name>`, `down`, or a launch of the UI without the flag. [Cloud
providers](agents.md#cloud-providers) explains who can use the keys
while the UI runs; [Egress](privacy.md#egress) explains its network
access.

```bash
bash bin/tokencrate ui pi-web --dir ~/src/my-project
bash bin/tokencrate ui pi-web --cloud anthropic --dir ~/src/my-project
bash bin/tokencrate ui stop pi-web
```

## display

```text
bin/tokencrate display view [--container name] [--display :n] [--port port]
```

Serves a view-only copy of the virtual display of a running pi session
or browser UI with the [`display` feature](features.md#display) to a
VNC viewer on the host. The viewer connects to `127.0.0.1:4212` (`--port`
selects another [port](configuration.md#ports)); its keys, pointer, and
clipboard do not reach the display, and the display's clipboard does not
reach the viewer. [Display viewer](privacy.md#display-viewer) says who
else can watch. The command runs in the foreground until Ctrl-C and
serves one viewer at a time.

Each connection shows the newest display of `tokencrate-display run`,
or display `:<n>` with `--display`; `run` prints the number. When that
display stops, the viewer is disconnected. With no such display, the
connection closes and the command prints the container's reason. With
several sessions or UIs running, `--container` names one (`status`
lists them as `tokencrate-agent-<id>` and `tokencrate-ui-<name>`).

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
every pending file of the named weights into `LLM_WEIGHTS_DIR`; shared
files are downloaded once. `all` selects all shipped weights, including
those behind the [build gate](models.md#build-gate).

`status` runs the same verification without network access and prints
one state per file. A file is read in full once, and its checksum match
is recorded in a `<file>.tokencrate-verified` stamp beside it; later
runs of `status`, `fetch`, and `up --weights` trust the stamp while
the file's size and modification time are unchanged. `status --verify`
re-reads every present file and rewrites the stamps.

`draft` prints a manifest for one Hugging Face GGUF file, pinned to the
repository's current commit, with `TODO` markers for the fields the Hub
does not provide. It also reads the file's header (at most its first
32 MiB) and sets `mtp` from it, with comments that name the architecture
and say when no chat template is embedded; when the header cannot be
read, the draft says why and sets `mtp = false`. For a split GGUF, name
the first shard (`00001`); the draft includes the remaining shards and
reads the header of the first only.

```bash
bash bin/tokencrate weights fetch qwen3.8-27b-ud-q4-k-xl
bash bin/tokencrate weights status --verify all
bash bin/tokencrate weights draft hf:unsloth/Qwen3.8-27B-GGUF:Qwen3.8-27B-UD-Q6_K_XL.gguf   # prints a manifest draft
```

[Hugging Face access and
storage](models.md#hugging-face-access-and-storage) covers the token,
download resume, and free-space check; [Manifest
keys](models.md#manifest-keys) lists the keys of a weights manifest.

## profiles

```text
bin/tokencrate profiles list
bin/tokencrate profiles check
```

`list` prints each profile's weights, memory requirements, description,
and any newer llama.cpp build it needs ([Build gate](models.md#build-gate)).
`check` validates every profile and weights manifest without writing
anything or inspecting model files; run it after editing a profile.

```bash
bash bin/tokencrate profiles check
```

## skills

```text
bin/tokencrate skills list
bin/tokencrate skills fetch <source> [<source> ...] | all
bin/tokencrate skills status <source> [<source> ...] | all
```

[Skills](agents.md#skills) says what a skill source is; the source
`local`, your private skills, is never fetched.

`list` prints, without network access, each source with its skills,
their state (`ready`, `not at its pin`, or `not fetched`), and what each
requires, then the private skills and the selection settings.

`fetch` downloads every skill of the named sources that is not `ready`
into `LLM_SKILLS_DIR/<source>/<skill>`, from the Git hosts in
`config/skill-sources/allowed-git-hosts.txt`, and checks its tree digest
and the frontmatter of its `SKILL.md`. It then deletes every other skill
directory in the source's folder, so a skill you put there yourself is
lost on the next fetch. An [`agent`](#agent) start fetches the missing
skills it selects by itself; run `fetch` to move fetched skills to a
changed pin. `status` checks, without network access, that the fetched
files match their pinned digests, and exits with status 1 otherwise.

```bash
bash bin/tokencrate skills list
bash bin/tokencrate skills fetch pocock skill-crate
bash bin/tokencrate skills status all
```

## skill-sets

```text
bin/tokencrate skill-sets list
```

Prints every skill set under `config/skill-sets` and `local/skill-sets`
(marked `[local]`) with its description and its skills as
`<source>/<skill>`, then the selection settings. `LLM_SKILL_SETS` and
`--skill-sets` select sets ([`agent`](#agent)). A set name in both
directories is refused.

## stacks

```text
bin/tokencrate stacks list
```

Prints every [stack](features.md#stacks) under `config/stacks` and
`local/stacks` (marked `[local]`) with its description, its features,
and its skill sets and skills. `--stack` selects one for a pi start
([`agent`](#agent)). A stack name in both directories is refused.

## pins

```text
bin/tokencrate pins
bin/tokencrate pins check [component|all]
```

With no arguments, prints the non-comment lines of `pins.env`.

`pins check` prints, per component, the current value and the latest
eligible upstream version, for one component or all of them (the
default). A component is named by its key without `_TAG` or `_VERSION`,
in lower case with hyphens (`NODE_TAG` is `node`). The four llama.cpp
image pins are one component, `llama-cpp`, which resolves to the newest
build GHCR has an image of for every backend; its output also links the
releases between the two builds and lists the weights waiting for a
newer build. For pi, it names the pi the newest pi-web pins, which
`PI_VERSION` must equal. When an update is available, the output ends
with `KEY=VALUE` lines to paste into `pins.env`, an image's tag and
digest together; the command writes nothing. A pin whose source cannot
be read is marked `lookup failed`, and the command exits with status 1.

`RESOLVERS` in `tokencrate/checkpins.py` holds each component's
selection policy; a pin without a resolver is set by hand as [Upgrade a
pin](configuration.md#upgrade-a-pin) says, which also names the checks
that follow an upgrade.

```bash
bash bin/tokencrate pins
bash bin/tokencrate pins check llama-cpp
```
