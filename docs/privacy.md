# Privacy and containment

TokenCrate runs models and agents locally. A route out is a network
path that leaves this machine; by default, agent containers have none,
and no setting grants one. The container engine must run on this
machine.

`--egress` and `--cloud` grant one session or browser UI a route out,
always through a proxy that logs each request and, with allowlists,
connects only to their hosts ([Egress](#egress)). `--cloud` also gives
that one pi session or UI a copy of the cloud keys file's lines that its
allowlists name; [Cloud providers](agents.md#cloud-providers) says which
lines and what such a session exposes.

With `LLM_MODEL_SERVER=false` ([Without a local
model](agents.md#without-a-local-model)), no model runs on this
machine: every `agent` session and browser UI is a `--cloud` one, and
every request, those of its `roles` subagents included, goes to a cloud
provider.

<p align="center">
  <img src="assets/boundary.svg" width="640" alt="The agent container on your Linux host: it mounts one project directory read-write, reaches the local model over an internal network, and leaves for the internet only through a proxy that --egress or --cloud opens per session; pinned base images, weights, and skills arrive separately through the tokencrate command.">
</p>

## What leaves the machine

| Activity | Destination | When |
| --- | --- | --- |
| `weights fetch` and `weights draft` | huggingface.co and the Hugging Face CDN hosts it redirects to (`*.cdn.hf.co` and similar) | Only when you run them |
| `skills fetch` | The allowlisted Git hosts in `config/skill-sources/allowed-git-hosts.txt` | Only when you run it, for each skill not at its pin |
| An `agent`, `ui`, or `smoke --agent` start | The same allowlisted Git hosts | Only when a selected skill is not fetched yet |
| `pins check` | api.github.com and ghcr.io (llama.cpp releases and images), registry.npmjs.org, hub.docker.com | Only when you run it |
| The runtime image build | ghcr.io (the llama.cpp server image of each [device](configuration.md#devices) in use) | At `up`, when the image is missing or its inputs changed |
| An agent image build | docker.io (the Node base image), the Debian and npm mirrors, and the `url` of every asset and Git checkout in the selected [features](features.md) and UI, with the hosts those URLs redirect to | At the first `agent`, `smoke --agent`, or `ui <name>` with that selection |
| The session proxy's image build | The Debian mirrors (the Squid package), and docker.io when the Node base image is missing | At the first `agent` or `smoke --agent` start, the first `ui` start with an allowlist or `report`, and after a `NODE_TAG` or `SQUID_VERSION` change |
| The forwarders' base image pull | docker.io (the Node image) | At the first `up`, `ui <name>`, or `--publish` |
| `--egress` and `--cloud` sessions and browser UIs | With `report`, every public host that the agent, the UI, or your commands contact on ports 443 and 80; with an allowlist, its hosts ([Egress](#egress)) | Only when you ask for it |
| The `search` feature's tools | `web_search`: Exa's keyless endpoint (`mcp.exa.ai`), or Exa, Brave, Tavily, or Jina with a key that the session gets from the keys file; `fetch_content`: the page's host, or Firecrawl or Crawl4AI when the session's keys set one up | When the model calls them in a session whose `--egress` or `--cloud` value reaches that host |
| The conversation so far: every prompt, file content, and tool output of the session, the turns the local model answered included; with `--memory`, the memory store's notes; with the `roles` feature, what its orchestrator and reviewer read, what a child reads that runs on a cloud model `work/PROJECT.md` names ([Long projects](projects.md)) | The provider whose model you picked in the agent or `work/PROJECT.md` names, over its own endpoint | Only in a `--cloud` session or browser UI, with each request to that model |

Commands not listed above reach only loopback ports or use no network;
requests to local APIs bypass host HTTP proxy settings.

The model server and the judge sit on internal networks alone and have
no route out; their forwarders ([Networks](#networks)), the UI
forwarders, and the port forwarders have one, and each forwarder
connects only to its target. The [session proxy](#session-proxy) of a
filtered or `report` session is on the default network too, and forwards
only that session's requests. With the shipped profiles, the model
server, the judge, and the built-in chat UI make no outbound requests of
their own. llama-server downloads an image URL that a chat request
names, and no option turns that off; with no route out and no public
name resolving, the download fails. [`smoke --agent`](cli.md#smoke)
checks both, and sends no image URL. The chat UI keeps conversations in
the browser. llama.cpp runs in offline mode (`LLAMA_ARG_OFFLINE=1` in
`compose.yaml`), which stops model downloads at startup, and the profile
renderer passes only a short list of `[server.extra]` options through,
so a profile cannot enable the server's tools, MCP proxy, file serving,
or remote compute.

## Telemetry switches

TokenCrate switches off the known telemetry and update checks of its
bundled components, so they stay off even with a route out. The agent
`Dockerfile`, the entrypoint, `config/agents/`, the feature manifests in
`config/features/`, and the UI manifests and launchers in `config/uis/`
set the switches. Not switched off, and able to reach the internet with
a route out: what you start in pi-web's settings (skill search,
installs, and update checks, plugin installs, model discovery and the
models.dev catalogue, provider usage, and the connection test of "Add
MCP", which starts the server's command or contacts its URL even with
pi's MCP client off) and its browser notifications, the `browser`
feature's `playwright-cli` and `playwright test`, the `search` feature's
tools, pi-warden's `/warden model download` (Hugging Face and the npm
registry), and pi-lens's download of a tree-sitter grammar it does not
bundle (unpkg.com).

| Component | Switched off |
| --- | --- |
| pi | The update checks, package installs, and the model-catalogue refresh, so a cloud provider offers the model list bundled with the pinned package; pi's prompt-cache warming (`cacheWarming`), which sends extra requests to a cloud model; pi's MCP client, unless the `mcp` feature or a trusted project's settings turn it on |
| pi-warden (`guard` feature) | Jev judgments, until `/warden enable` in a session with a route out (for that container) or `PI_WARDEN_ENABLED=1` and `TYPESAFE_API_KEY` among the session's cloud keys; pi-warden then sends redacted summaries of requests, commands, written content, and tool output to `api.typesafe.ai` |
| pi-lens (`coding` feature) | On-demand installs of language servers and tools; tsserver's typings acquisition, which asks the npm registry for the project's dependency names |
| .NET SDK (`dotnet` feature) | Usage telemetry and the workload update check; NuGet sources point at the image cache |
| pi-web (`pi-web` UI) | The release check, Next.js telemetry, the model-catalogue refresh, and plugin update checks |

## Defaults and their limits

### Ports

Every host port listens on `127.0.0.1` only, and no setting exposes it
on another address ([Ports](configuration.md#ports) lists them). Access
from another machine needs a reverse proxy with authentication and TLS
on this host; TokenCrate ships none, and no run covers one. A browser
UI's forwarder and the stats server check the `Host` header; the
llama API ([llama API](#llama-api)) and the ports `--publish` names
([Published ports](#published-ports)) do not.

### Browser UIs

pi-web runs without a password. Every process on the host can use the UI
port, and with it the agent's access to the project. Inside the
container, the agent's own commands can use pi-web's API too, so in
pi-web they can answer the `guard` feature's hold dialogs themselves.

### Display viewer

The VNC port of [`display view`](cli.md#display) has no password: every
process on the host can watch the agent's display, and none can type
into it. A connection that sends data within half a second, as a web
page's WebSocket does, is refused.

### Forwarder

The forwarder returns `403` for a foreign `Host` or `Origin`, or,
without an `Origin`, a `Sec-Fetch-Site` value other than `same-origin`
or `none`; these checks cover cross-site requests and DNS rebinding.
Allowed authorities are `127.0.0.1`, `localhost`, and `[::1]` with the
UI's own port (on port `80`, also without a port), and an `Origin` must
use `http://`. An allowed `Origin` takes precedence over
`Sec-Fetch-Site`; one UI's origin does not authorize another. Its
`Content-Security-Policy` lets the browser load images and media only
from the UI, so a remote image in the model's output, which could carry
project data in its URL, is not fetched; pi-web's "Render on
plantuml.com" switch therefore shows "Couldn't load from plantuml.com"
and sends no diagram. The UI daemon listens only on the container's
`ui`-network address.

### Published ports

`--publish` ([`agent`](cli.md#agent), [`ui`](cli.md#ui)) starts one port
forwarder for the session or UI. It sits on the `port-publish` network,
which only port forwarders join, and on one network of its target
([Networks](#networks) names it for each start), and it routes nothing
(`net.ipv4.ip_forward=0`). It forwards plain TCP to that one container,
makes no other connection, and carries no keys. The containers on the
network it joins reach it too, but nothing through it that they do not
reach directly: a server on `0.0.0.0` answers every container on its
network. No session reaches the `port-publish` side.

Plain TCP means no `Host` check: a published app answers every process
on the host and a web page in your browser whose name resolves to
`127.0.0.1` (DNS rebinding). Publish a port only while you need it, and
let an app that matters check `Host` itself. The [settled
decisions](../CONTRIBUTING.md#settled-decisions) give the reason.

### llama API

The llama API on `LLM_PORT` has no `Host` check; its CORS setting
(`LLAMA_ARG_CORS_ORIGINS=localhost` in `compose.yaml`) governs only the
response header, not which requests the server accepts. A page of
another site that rebinds its name to `127.0.0.1` can therefore send
requests the server acts on and read the answers: a model load (`POST
/models/load`), a completion, the counters. The slot endpoint, whose
JSON can carry an in-flight prompt, is off (`no-slots = true` in the
rendered `[*]` section).

### Networks

The model server, the judge, and their forwarders, `llama-forward` and
`judge-forward`, share the internal `model` network, which no other
container joins. Each forwarder is also on the default network, where
`llama-forward` publishes the llama API on `LLM_PORT` and both carry the
requests of the session proxies there. A forwarder
routes nothing (`net.ipv4.ip_forward=0`) and listens on port 8080
alone. For each connection it looks up its service by name, so it
follows a recreated container, and dials the answer only on `model`:
on a network that is not loopback and does not carry its default route.
Any other answer, or none while the service is down, closes the
connection. While the service is down, the engine passes that lookup on
to the host's resolvers, which see the bare name (`llama` or `judge`)
once per connection.

Each terminal session runs on an internal network of its own, which it
shares only with its [session proxy](#session-proxy) and, with
`--publish`, its port forwarder. It reaches no other session, no UI,
and no model service directly: its proxy relays the model and the
judge. The proxy of an offline session sits on the internal `agents`
network with the model, the judge, and the other offline sessions'
proxies; no agent joins `agents`.

All browser UIs, their forwarders, and the model share the internal
`ui` network. A UI started with `--egress` or `--cloud` has a route out
through its session proxy, so while it runs every other running UI, of
any project, has a transitive route out through the shared `ui` network
(a [settled decision](../CONTRIBUTING.md#settled-decisions)). Browser
UIs are not isolated from each other: treat them as trusted peers with
access to their mounted projects.

The networks of each start, besides `port-publish` for a port forwarder:

| Start | Agent container's networks | [Port forwarder](#published-ports)'s target network | [Session proxy](#session-proxy)'s networks |
| --- | --- | --- | --- |
| Offline terminal session | The session network | The session network | `agents` and the session network |
| Terminal session with an allowlist or `report` | The session network | The session network | The default network and the session network |
| Browser UI, offline | `ui` | `ui` | No proxy |
| Browser UI with an allowlist or `report` | `ui` and the session network | The session network | The default network and the session network |

The session proxy of a filtered or `report` terminal session keeps the
address `llama-forward` had at the session's start. When `up` recreates
`llama-forward`, that address can pass to another container on the
default network, which then receives the session's conversation; `up`
names each running session proxy that holds another address than the
forwarder's: end its session and start it again.
An offline session's proxy reaches llama by name on `agents`, and
reaches a recreated llama after up to a minute of failed model
requests.

The judge service (`judge`) is on `model`, `agents`, and `ui`, publishes
no port, and calls out to nothing. A terminal session reaches the judge
through its session proxy: offline by name on `agents`, otherwise at the
address `judge-forward` had at the session's start. When `judge-forward`
is recreated, that address can pass to another container on the default
network, so the `judge` feature checks before every question that the
server serves `kev-4b`, and never asks again one that does not. A
container there that impersonates the judge still receives the request
and the edits.

### Services

Every service runs with a read-only root filesystem, no Linux
capabilities, `no-new-privileges`, a PID limit, and a size-limited tmpfs
`/tmp`. Agent and UI containers also load Docker's default seccomp
profile on both engines and have a memory limit
(`LLM_AGENT_MEMORY_LIMIT`); no other service has a memory limit.

### Metrics directory

With `LLM_DASHBOARD=true` ([Metrics
collector](configuration.md#metrics-collector)), the llama container,
which receives every conversation, writes one host directory:
`data/metrics` in the checkout, which no other container mounts. The
collector adds no network: it asks the model server on the container's
loopback and writes numbers and profile names, never request content. A
process that took over llama-server could write any file there or fill
the disk; it still has no route out.

The host reads the directory as untrusted input. `stats --serve` opens
the directory and each day file without following a link (`O_NOFOLLOW`),
reads regular files only, and uses a sample only when every field it
reads is a number, `0` or `1`, or a profile name; anything else is
skipped, never shown. `up` creates the directory with mode `0700` and
refuses one that is a link or that contains or lies inside a storage
directory that containers mount. When a `data` link leads it out of the
checkout, `up` also refuses one that contains or lies inside the home
directory or an `LLM_PROJECT_ROOTS` entry, where an agent could mount
it as a project.

### Internal networks

The internal `model`, `agents`, and `ui` networks have no route out and
no gateway through which agents reach host services. Compose keeps an
existing network's options, so `up` and every agent or UI start refuse a
network of that name that is not internal, that this Compose project did
not create, or that fails the engine check below; each refusal names its
fix. A session network is internal too, and its start refuses it when it
fails the engine check.

### Rootless Podman

The engine keeps its bridges and gateways in the user's network
namespace, which exposes no host service. The first non-internal
network turns IPv4 `forwarding` on for every bridge that already
exists, and through a bridge that forwards, a container on another
network reaches the containers on it. `up` and every agent or UI start
read the flag of each internal bridge and refuse one that forwards; a
flag they cannot read is a warning, and on a session network a
refusal.

### Docker

An ordinary internal bridge keeps a host gateway through which agents
could reach services bound to all interfaces. `compose/docker.yaml`
therefore creates the internal networks with gateway mode `isolated`
(Engine 28 or newer), and the wrapper creates the internal session
networks the same way.

### Third-party content

The model runs third-party weights and a chat template; agents run
third-party skills. Pinning makes them repeatable, not trustworthy;
[What the container can and cannot
do](agents.md#what-the-container-can-and-cannot-do) states the limits.

### Egress

[`agent`](cli.md#agent) gives the values of `--egress` and `--cloud`.
Every route out goes through a [session proxy](#session-proxy), on ports
443 and 80: a terminal session's own, and for a browser UI its own or,
through the shared `ui` network, another running UI's
([Networks](#networks)); a UI start says so with its allowlist. With
`report`, the widest value, the session reaches every public host name,
and the proxy logs each request and refuses only what it refuses for
every session: the session is unfiltered while it runs and can send the
mounted project to any host.

No value reaches an SSH Git remote, another port, UDP, an address on
the local network, or a service on the host. Do that work on the host:
push and pull over SSH there, for example. Git over HTTPS goes through
the proxy like any other request: with an allowlist that admits the
forge's host, a session pushes with a token of the Git tokens file
([Git over HTTPS](agents.md#git-over-https)).

A session started with an allowlist reaches only the hosts its
`--egress` and `--cloud` values name, through a [session
proxy](#session-proxy) of its own, and the proxy's log shows each host
the session asked for, allowed or refused. The proxy connects on ports
443 and 80 only; DNS lookups, UDP, and any program that ignores the
proxy settings fail.

The proxy decides by host name and port alone and never decrypts a
connection, so the allowlist limits where the session connects, not
what it sends. An agent can still exfiltrate the mounted project, its
cloud keys, and its Git tokens through any listed host that accepts uploads or relays
requests, and can still download and run code from any listed registry.
An allowlist's [class](#allowlists) labels what its hosts let data do;
nothing enforces it. A host that shares a content delivery network with
other sites may let a connection reach those sites.

TLS interception is a non-goal, and so is everything that needs it
([Settled decisions](../CONTRIBUTING.md#settled-decisions) gives the
reason):

- content inspection;
- rules on a request's method or path, such as limiting a host to
  downloads;
- upload scanning;
- enforcing an allowlist's class.

Use an allowlist to keep a session away from hosts you did not name,
not to make a private project safe to put online.

pi-warden's taint holds (the `guard` feature) trust loopback and the
names `llama` and `judge`.

### Session proxy

Every terminal session, and a browser UI started with an allowlist or
`report`, runs beside a session proxy: a Squid container on a network
of the session's own that the start creates ([Networks](#networks)
gives both for each start). The proxy forwards no packets
(`net.ipv4.ip_forward=0`). It accepts requests only from that network
and answers every refusal with `403` and a short page. A terminal
session's proxy relays the model and the judge, which a browser UI
reaches on `ui`; the proxy of a start with an allowlist or `report`
also forwards to the allowed hosts.

The proxy goes when its session ends; one that a killed wrapper left
goes at the next start or `up` ([`agent`](cli.md#agent)).

A relay listens on one port per service and sends each port only to its
service; the agent reaches them at the proxy's address, and model
traffic is not logged. The forward proxy of a filtered or `report`
session refuses an address in place of a name, with an allowlist a name
no list holds, a port other than 443 and 80, a name that does not
resolve, and a name with any private, loopback, link-local, or other
non-internet address. Such an IPv4 address counts inside the NAT64
prefix `64:ff9b::/96` too, where a DNS64 resolver answers an IPv4-only
host, and every address of the local-use prefix `64:ff9b:1::/48` is
refused. It checks the name rules before it resolves a name, so a
refused name causes no DNS lookup.

The forward proxy logs one JSON object per request, allowed or refused:
the time, method, host, port, status, Squid's result, and the bytes sent
and received, never a path, a query, a header, or a key. For a `CONNECT`
tunnel, the bytes are everything that passed through it each way. The
log is `LLM_AGENTS_DIR/egress/<project>-<hash>/<session>.jsonl`, outside
every agent mount; each terminal session writes its own file, and a
browser UI appends to one across its launches. After a `report` session,
[`allowlists learn`](cli.md#allowlists) writes an allowlist from its log
([Allowlists](#allowlists)).

When a terminal session with a forward proxy ends, the wrapper prints on
standard error what the session's own lines of the log hold: the bytes
sent and received, refused requests included, up to ten hosts reached with the bytes to and from
each, up to ten hosts refused with their requests, each list largest
first, and the log file. A session that sent no request prints one line
that says so; a log that cannot be read, one line that names it. The
summary never changes the session's exit status, and standard output
stays the agent's, so a scripted session (`-- --mode rpc`) reads it
unchanged.

The hosts in a log are whatever the session asked for, so the Egress
table of [`stats`](cli.md#stats) opens a log without following a link,
only as a regular file below `LLM_AGENTS_DIR`, and counts a line only
when it holds exactly the format's fields in the shapes Squid prints. A
line that lacks only the two byte counts is a request of unknown size: a
session with only such lines shows its bytes as not recorded. A host the
proxy forwarded to counts as reached whether or not it answered.

The proxy holds no credentials: a `--cloud` session reads its keys from
the copy of its lines of the keys file mounted into it ([Cloud
providers](agents.md#cloud-providers)), and Git reads a session's
tokens from the copy mounted into it ([Git over
HTTPS](agents.md#git-over-https)). A credential forwarder in the
proxy, which would add the keys to requests so that they never enter
the session, is deferred and not built.

### Router API

Agent and browser UI containers reach the router's whole API, its
management endpoints included: an agent can load another profile
(`POST /models/load`, or a request that names it), which unloads the one
in use.

## Allowlists

An allowlist names hosts and a class: a trust label that says what
reaching those hosts lets data do. The class protects nothing; the
proxy connects to every listed host whatever its class
([Egress](#egress)). Shipped allowlists are
`config/allowlists/<name>.toml`, private ones
`local/allowlists/<name>.toml`; `allowlists list` prints each with its
class, description, hosts, and keys, and [`agent`](cli.md#agent) says how
`--egress` and `--cloud` name them.

```toml
# local/allowlists/mirror.toml
schema = 1
description = "The team's package mirror"
class = "downloads"
hosts = ["packages.example.com", "*.cdn.example.com"]
deny = ["upload.cdn.example.com"]
```

| Key | Meaning |
| --- | --- |
| `schema` | Required; `1` |
| `description` | Required; one line, which `allowlists list` prints |
| `class` | Required: `downloads`, `uploads`, or `full`, from the table below |
| `hosts` | Required, at least one host |
| `deny` | Hosts refused although a list or the command line allows them; a denial wins |
| `keys` | The variables of the cloud keys file that a `--cloud` session gets with this list, such as `["ANTHROPIC_API_KEY"]` ([Cloud providers](agents.md#cloud-providers)) |

A host is a lowercase DNS name with a dot, without an address, a port,
or a trailing dot. `*.example.com` admits `example.com` and every name
below it, and is refused over a suffix where anyone can publish, such as
`*.github.io` or `*.co.uk` (`SHARED_SUFFIXES` and `PUBLIC_SECOND_LEVELS`
in [`allowlists.py`](../tokencrate/allowlists.py)). A list name is
lowercase letters, digits, `-`, and `_`; `all`, `report`, a feature's
name, and a name in both directories are refused.

The start prints each list with its class in words, and warns about a
list of class `full`:

| Class | Start prints | What reaching the hosts lets data do | Shipped allowlists |
| --- | --- | --- | --- |
| `full` | `equivalent to full egress` | Reach anyone: anyone can publish there or relay through the hosts | `anthropic`, `deepseek`, `gemini`, `groq`, `mistral`, `openai`, `openrouter`, `xai` (each provider's API host), `github`, `search-providers` |
| `uploads` | `uploads possible with a credential` | Reach an account there, with a credential that a prompt can supply | `npm`, `docker-hub`, `ghcr` |
| `downloads` | `downloads only` | Leave only inside a request to the hosts (its URL and headers); the list's author says they take no uploads | `nuget`, `pypi`, `mcr` |

A host that the `--egress` or `--cloud` value names itself has no class
unless a selected list holds it; the start prints `unclassified (treat
as equivalent to full egress)` for it.

To write a private list from what a project's sessions use, start a
session with `--egress report`, let it do its work, then run
[`allowlists learn`](cli.md#allowlists). The list holds the hosts that
answered through the proxy, with class `full`, because a log cannot show
whether a host accepts uploads. Review it before a start names it:
remove each host the session must not reach, and set a narrower class
only when it holds for every host. A host the session did not reach in
that run is refused later.

## Check the boundaries

```bash
bash bin/tokencrate smoke --agent pi                  # no route out, no other session, UI, or port forwarder (run it while a UI and a published session run)
bash bin/tokencrate smoke --agent pi --egress npm     # the session proxy as the only route out
bash bin/tokencrate smoke --agent pi --publish 5173   # the host reaches 5173, published on 127.0.0.1 alone
podman network inspect tokencrate_model tokencrate_agents tokencrate_ui --format '{{.Internal}}'   # true, true, true
docker network inspect tokencrate_agents --format '{{json .IPAM.Config}}'         # Docker only: no Gateway
```

The lines use the default `COMPOSE_PROJECT_NAME`, `tokencrate`. On
Docker, run the `network inspect` lines with `docker`.
