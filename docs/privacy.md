# Privacy and containment

TokenCrate runs models and agents locally. A route out is a network
path that leaves this machine; by default, agent containers have none,
and no setting grants one. The container engine must run on this
machine.

`--egress` and `--cloud` grant one session or browser UI a route out:
the full one, or one through a proxy that logs each request and, with
allowlists, connects only to their hosts ([Egress](#egress)). `--cloud`
also mounts your cloud keys file, whole, into that one pi session or
UI; [Cloud providers](agents.md#cloud-providers) says what such a
session exposes.

With `LLM_MODEL_SERVER=false` ([Without a local
model](agents.md#without-a-local-model)), no model runs on this
machine: every `agent` session and browser UI is a `--cloud` one, and
every request, those of its `roles` subagents included, goes to a cloud
provider.

<p align="center">
  <img src="assets/boundary.svg" width="640" alt="The agent container on your Linux host: it mounts one project directory read-write, reaches the local model over an internal network, and leaves for the internet only through --egress or --cloud, opened per session; pinned base images, weights, and skills arrive separately through the tokencrate command.">
</p>

## What leaves the machine

| Activity | Destination | When |
| --- | --- | --- |
| `weights fetch` and `weights draft` | huggingface.co and the Hugging Face CDN hosts it redirects to (`*.cdn.hf.co` and similar) | Only when you run them |
| `skills fetch` | The allowlisted Git hosts in `config/skill-sources/allowed-git-hosts.txt` | Only when you run it, for each skill not at its pin |
| An `agent`, `ui`, or `smoke --agent` start | The same allowlisted Git hosts | Only when a selected skill is not fetched yet |
| `pins check` | api.github.com and ghcr.io (llama.cpp releases and images), registry.npmjs.org, hub.docker.com | Only when you run it |
| The runtime image build | ghcr.io (the llama.cpp server image of each [device](configuration.md#devices) in use) | At `up`, when the image is missing or its inputs changed |
| An agent image build | docker.io (the Node or Bun base image), the Debian and npm mirrors, and the `url` of every asset and Git checkout in the selected [features](features.md) and UI, with the hosts those URLs redirect to | At the first `agent`, `smoke --agent`, or `ui <name>` with that selection |
| The session proxy's image build | The Debian mirrors (the Squid package), and docker.io when the Node base image is missing | At the first `agent`, `ui`, or `smoke --agent` start with an allowlist, `report`, or `--no-peers`, and after a `NODE_TAG` or `SQUID_VERSION` change |
| The forwarders' base image pull | docker.io (the Node image) | At the first `up`, `ui <name>`, or `--publish` |
| The [dashboard](configuration.md#dashboard) image pulls | docker.io (the VictoriaMetrics, Grafana, and Node images) and, with `LLM_DEVICE=nvidia`, nvcr.io (the DCGM exporter image) | At the first `up` with `LLM_DASHBOARD=true` |
| The memory server's image pull | ghcr.io (the Hindsight API image) | At the first `up` with `LLM_MEMORY_SERVER=true` |
| `--egress` and `--cloud` sessions and browser UIs | With `all` or `report`, whatever the agent, the UI, or your commands contact; with an allowlist, its hosts ([Egress](#egress)) | Only when you ask for it |
| The `search` feature's tools | `web_search`: Exa's keyless endpoint (`mcp.exa.ai`), or Exa, Brave, Tavily, or Jina with a key from the keys file; `fetch_content`: the page's host, or Firecrawl or Crawl4AI when the keys file sets one up | When the model calls them in a session whose `--egress` or `--cloud` value reaches that host |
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
or remote compute. The [dashboard](configuration.md#dashboard) stores
the server's numeric counters, never prompt text, under
`data/dashboard`; of its containers, Grafana alone has a route out.

## Telemetry switches

TokenCrate switches off the known telemetry and update checks of its
bundled components, so they stay off even with a route out. The agent
`Dockerfile`, the entrypoint, `config/agents/`, the feature manifests in
`config/features/`, the UI manifests and launchers in `config/uis/`,
and the `grafana` service in `compose.yaml` set the switches. Not
switched off, and able to reach the internet with a route out: what you
start in pi-web's settings (skill search, installs, and update checks,
plugin installs, model discovery and the models.dev catalogue, provider
usage, and the connection test of "Add MCP", which starts the server's
command or contacts its URL even with pi's MCP client off) and its
browser notifications, the `browser` feature's `playwright-cli` and
`playwright test`, the `search` feature's tools, pi-warden's `/warden
model download` (Hugging Face and the npm registry), and pi-lens's
download of a tree-sitter grammar it does not bundle (unpkg.com).

| Component | Switched off |
| --- | --- |
| pi and oh-my-pi | The update checks, package installs, and the model-catalogue refresh, so a cloud provider offers the model list bundled with the pinned package; pi's prompt-cache warming (`cacheWarming`), which sends extra requests to a cloud model; pi's MCP client, unless the `mcp` feature or a trusted project's settings turn it on; oh-my-pi's automatic skill learning |
| pi-warden (`guard` feature) | Jev judgments, until `/warden enable` in a session with a route out (for that container) or `PI_WARDEN_ENABLED=1` and `TYPESAFE_API_KEY` in the keys file; pi-warden then sends redacted summaries of requests, commands, written content, and tool output to `api.typesafe.ai` |
| pi-lens (`coding` feature) | On-demand installs of language servers and tools; tsserver's typings acquisition, which asks the npm registry for the project's dependency names |
| .NET SDK (`dotnet` feature) | Usage telemetry and the workload update check; NuGet sources point at the image cache |
| pi-web (`pi-web` UI) | The release check, Next.js telemetry, the model-catalogue refresh, and plugin update checks |
| Grafana (dashboard services) | Usage reporting, update checks, the news feed, plugin preinstalls and key retrieval, external snapshot publishing, Gravatar lookups |

## Defaults and their limits

### Ports

Every host port listens on `127.0.0.1` only, and no setting exposes it
on another address ([Ports](configuration.md#ports) lists them). Access
from another machine needs a reverse proxy with authentication and TLS
on this host; TokenCrate ships none, and no run covers one. A browser
UI's forwarder, the stats server, and Grafana check the `Host` header; the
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
`ui`-network address, so on rootless Podman an `--egress all` session
does not reach it past the forwarder; on Docker Engine no run covers this
([Known gaps](validation.md#known-gaps)).

### Published ports

`--publish` ([`agent`](cli.md#agent), [`ui`](cli.md#ui)) starts one
port forwarder for the session or UI. It sits on the `port-publish`
network, which only port forwarders join, and on one network of its
target ([Networks](#networks) names it for each start), never `filtered`
or `memory`, and it routes nothing (`net.ipv4.ip_forward=0`). It
forwards plain TCP to that one container, makes no other connection,
and carries no keys. The
containers on the network it joins reach it too, but nothing through it
that they do not reach directly: a server on `0.0.0.0` answers every
container on its network. No session reaches the `port-publish` side.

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
requests of the sessions, UIs, and session proxies there. A forwarder
routes nothing (`net.ipv4.ip_forward=0`) and listens on port 8080
alone. For each connection it looks up its service by name, so it
follows a recreated container, and dials the answer only on `model`:
on a network that is not loopback and does not carry its default route.
Any other answer, or none while the service is down, closes the
connection. While the service is down, the engine passes that lookup on
to the host's resolvers, which see the bare name (`llama` or `judge`)
once per connection.

Offline terminal sessions share the internal `agents` network with each
other and the model, so sessions of different projects reach each
other's listeners. Terminal sessions started with an allowlist or
`report` share the internal `filtered` network the same way, without the
model; `--no-peers` keeps a terminal session off both ([Session
proxy](#session-proxy)). All browser UIs, their forwarders, and the
model share the internal `ui` network. The dashboard services share the
internal `dashboard` network with the model; no agent or UI container is
on it. Only an `--egress all` or `--cloud all` session can resolve the
name of a UI started with either, and the daemon's bind address prevents
the connection ([Forwarder](#forwarder)); no other session reaches a UI.
A UI started with `--egress` or `--cloud` has a route out as well, so
while it runs every other running UI, of any project, has a transitive
route out through the shared `ui` network (a [settled
decision](../CONTRIBUTING.md#settled-decisions)). Browser UIs are not
isolated from each other: treat them as trusted peers with access to
their mounted projects.

The networks of each start, besides `port-publish` for a port forwarder:

| Start | Agent container's networks | [Port forwarder](#published-ports)'s target network | [Session proxy](#session-proxy)'s networks |
| --- | --- | --- | --- |
| Offline terminal session | `agents` | `agents` | No proxy |
| Terminal session with `--egress all` or `--cloud all` | The default network, and `memory` with the memory server | The default network | No proxy |
| Terminal session with an allowlist or `report` | The session network, `filtered` unless `--no-peers`, and `memory` with the memory server | The session network | The default network and the session network |
| Offline terminal session with `--no-peers` | The session network | The session network | `agents` and the session network |
| Browser UI, offline or with `--egress all` or `--cloud all` | `ui`, and the default network with `all` | `ui` | No proxy |
| Browser UI with an allowlist or `report` | `ui` and the session network | The session network | The default network and the session network |

A session or UI started with `--egress all` or `--cloud all`, and the
session proxy of a filtered or `report` terminal session, keep the
address `llama-forward` had at their start. When `up` recreates
`llama-forward`, that address can pass to another container on the
default network, which then receives the session's conversation; `up`
names each running session, UI, and session proxy that holds another
address than the forwarder's: end the session or UI and start it again.
An offline `--no-peers` session's proxy reaches llama by name on
`agents`, and reaches a recreated llama after up to a minute of failed
model requests.

The memory server (`hindsight`) is on the internal `agents` and
`memory` networks, has no route out, and calls only the model. An
`agent pi --memory` session with the `hindsight` feature and a route
out, an allowlist included, joins `memory`; no other session does. The
server has no authentication between banks:
every offline session, and every session on `memory`, can read and
change every bank. An online one can therefore send every
bank off the machine, what offline sessions stored included, and web
content can plant memories that offline sessions recall.

The judge service (`judge`) is on `model`, `agents`, and `ui`,
publishes no port, and calls out to nothing. A session or UI started
with `--egress all` or `--cloud all` gets `judge-forward`'s address from
the wrapper at start and never asks for the judge by name, which that
container's resolver could send off the machine; a filtered or `report`
terminal session reaches the judge through its session proxy, which got
that address at start.
When `judge-forward` is recreated, that address can pass to another
container on the default network, so the `judge` feature checks before
every question that the server serves `kev-4b`, and never asks again one that
does not. A container there that impersonates the judge still receives
the request and the edits.

### Services

Every service runs with a read-only root filesystem, no Linux
capabilities, `no-new-privileges`, a PID limit, and a size-limited tmpfs
`/tmp`. Agent and UI containers also load Docker's default seccomp
profile on both engines and have a memory limit
(`LLM_AGENT_MEMORY_LIMIT`); no other service has a memory limit.

### Internal networks

The internal `model`, `agents`, `ui`, `dashboard`, `memory`, and
`filtered` networks have no route out and no gateway through which
agents reach host services. Compose keeps an existing network's options,
so `up` and every agent or UI start refuse a network of that name that
is not internal, that this Compose project did not create, or that fails
the engine check below; each refusal names its fix. A session network is
internal too, and its start refuses it when it fails the engine check.

### Rootless Podman

The engine keeps its bridges and gateways in the user's network
namespace, which exposes no host service. Whether a session with a route
out of its own can reach a UI peer depends on each internal bridge's
IPv4 `forwarding` flag: the first non-internal network turns it on for
every bridge that already exists. `up` and every agent or UI start
refuse an internal bridge that forwards. [`smoke --agent pi --egress
all`](cli.md#smoke), run while a browser UI runs and again after an
engine upgrade, proves that an egress session cannot connect to the UI.
It probes TCP only. UDP crosses one way: netavark 2.1.0 adds no
isolation rule for an internal bridge, so a container with a route out
(an `--egress all` or `--cloud all` session or UI) can send datagrams
into every internal network (a `--no-peers` session's network included),
where they arrive from that bridge's gateway address. Nothing comes
back, and a TCP connection never forms.

### Docker

An ordinary internal bridge keeps a host gateway through which agents
could reach services bound to all interfaces. `compose/docker.yaml`
therefore creates the internal networks with gateway mode `isolated`
(Engine 28 or newer), and the wrapper creates the internal session
networks the same way. The UDP path of [Rootless
Podman](#rootless-podman) does not exist here.

### Third-party content

The model runs third-party weights and a chat template; agents run
third-party skills. Pinning makes them repeatable, not trustworthy;
[What the container can and cannot
do](agents.md#what-the-container-can-and-cannot-do) states the limits.

### Egress

[`agent`](cli.md#agent) gives the values of `--egress` and `--cloud`.
With `all`, the session has the full route out and can exfiltrate the
mounted project; use it only for projects you would share with the
internet anyway, or pair it with a host firewall. Such a session also
reaches host services bound to non-loopback addresses: on Docker the
default network's gateway is the host, and on rootless Podman the same
is expected through `host.containers.internal`. With `report`, the
session reaches every public host name through its [session
proxy](#session-proxy), which logs each request and refuses only what
it refuses for every session: it is unfiltered while it runs.

A session started with an allowlist reaches only the hosts its
`--egress` and `--cloud` values name, through a [session
proxy](#session-proxy) of its own, and the proxy's log shows each host
the session asked for, allowed or refused. The proxy connects on ports
443 and 80 only; DNS lookups, UDP, and any program that ignores the
proxy settings fail.

A filtered session is only as filtered as the least filtered peer
running: a process in it can use a peer's listeners and, through them,
that peer's route out. A terminal session's peers are the sessions on
`filtered` ([Networks](#networks)) and, with the `hindsight` feature's
memory server, the `--egress all --memory` sessions on `memory`; a
browser UI's are the other UIs. The start names them in its `peers:`
line, or in `report` mode's warning.

The proxy decides by host name and port alone and never decrypts a
connection, so the allowlist limits where the session connects, not
what it sends. An agent can still exfiltrate the mounted project and the
keys file through any listed host that accepts uploads or relays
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

pi-warden's taint holds (the `guard` feature) trust loopback, and in a
session without a route out of its own, offline, filtered, or
`report`, also the names `llama`, `judge`, and `hindsight`; an
`--egress all` or `--cloud all` session trusts no name.

### Session proxy

A start with an allowlist, with `report`, or with `--no-peers` runs
beside a session proxy: a Squid container on a network of the session's
own that the start creates ([Networks](#networks) gives both for each
start). The proxy forwards no packets (`net.ipv4.ip_forward=0`). It
accepts requests only from that network and answers every refusal with
`403` and a short page. The proxy of a filtered or `report` start
forwards to the allowed hosts; a terminal session's also relays the
model and the judge, which a browser UI reaches on `ui`, and an offline
`--no-peers` session's only relays the model, the judge, and the memory
server, by name.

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
the time, method, host, port, status, and Squid's result, never a path,
a query, a header, or a key. The log is
`LLM_AGENTS_DIR/egress/<project>-<hash>/<session>.jsonl`, outside every
agent mount; each terminal session writes its own file, and a browser UI
appends to one across its launches. After a `report` session, the `host`
values of its log are the hosts to choose an allowlist from.

The proxy holds no credentials: a `--cloud` session reads its keys from
the keys file mounted into it ([Cloud
providers](agents.md#cloud-providers)). A credential forwarder in the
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
class, description, and hosts, and [`agent`](cli.md#agent) says how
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

## Check the boundaries

```bash
bash bin/tokencrate smoke --agent pi                  # no route out of the agent container
bash bin/tokencrate smoke --agent pi --egress all     # a route out, no UI peer or port forwarder (run it while a UI and a published session run)
bash bin/tokencrate smoke --agent pi --egress npm     # the session proxy as the only route out
bash bin/tokencrate smoke --agent pi --publish 5173   # the host reaches 5173, published on 127.0.0.1 alone
podman network inspect tokencrate_model tokencrate_agents tokencrate_ui --format '{{.Internal}}'   # true, true, true
podman network inspect tokencrate_dashboard --format '{{.Internal}}'              # true (with the dashboard)
docker network inspect tokencrate_agents --format '{{json .IPAM.Config}}'         # Docker only: no Gateway
```

The lines use the default `COMPOSE_PROJECT_NAME`, `tokencrate`. On
Docker, run the `network inspect` lines with `docker`.
