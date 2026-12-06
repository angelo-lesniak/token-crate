# Privacy and containment

TokenCrate runs models and agents locally. A route out is a network
path that leaves this machine; by default, agent containers have none,
and no setting grants one. The container engine must run on this
machine.

`--cloud` is the exception: it mounts your cloud keys file into one pi
session or browser UI and gives it a route out, which nothing restricts
to the providers you keyed. [Cloud providers](agents.md#cloud-providers)
says what such a session exposes.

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
| The forwarders' base image pull | docker.io (the Node image) | At the first `ui <name>` or `--publish` |
| The [dashboard](configuration.md#dashboard) image pulls | docker.io (the VictoriaMetrics, Grafana, and Node images) and, with `LLM_DEVICE=nvidia`, nvcr.io (the DCGM exporter image) | At the first `up` with `LLM_DASHBOARD=true` |
| The memory server's image pull | ghcr.io (the Hindsight API image) | At the first `up` with `LLM_MEMORY_SERVER=true` |
| `--egress` and `--cloud` sessions and browser UIs | Whatever the agent, the UI, or your commands contact | Only when you ask for it |
| The `search` feature's tools | `web_search`: Exa's keyless endpoint (`mcp.exa.ai`), or Exa, Brave, Tavily, or Jina with a key from the keys file; `fetch_content`: the page's host, or Firecrawl or Crawl4AI when the keys file sets one up | When the model calls them in an `--egress` or `--cloud` session |
| The conversation so far: every prompt, file content, and tool output of the session, the turns the local model answered included; with `--memory`, the memory store's notes; with the `roles` feature, what its orchestrator and reviewer read, what a child reads that runs on a cloud model `work/PROJECT.md` names ([Long projects](projects.md)) | The provider whose model you picked in the agent or `work/PROJECT.md` names, over its own endpoint | Only in a `--cloud` session or browser UI, with each request to that model |

Commands not listed above reach only loopback ports or use no network;
requests to local APIs bypass host HTTP proxy settings.

The llama container, the UI forwarders, and the port forwarders have a
route out through the networks that publish their loopback ports; each
forwarder connects only to its UI backend or its target. With the
shipped profiles, the model server and its built-in chat UI make no
outbound requests of their own; the chat UI keeps conversations in the
browser. llama.cpp runs in
offline mode (`LLAMA_ARG_OFFLINE=1` in `compose.yaml`), which stops
model downloads at startup, and the profile renderer passes only a short
list of `[server.extra]` options through, so a profile cannot enable the
server's tools, MCP proxy, file serving, or remote compute. The
[dashboard](configuration.md#dashboard) stores the server's numeric
counters, never prompt text, under `data/dashboard`; of its containers,
Grafana alone has a route out.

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
`ui`-network address, so on rootless Podman an `--egress` session does
not reach it past the forwarder; on Docker Engine no run covers this
([Known gaps](validation.md#known-gaps)).

### Published ports

`--publish` ([`agent`](cli.md#agent), [`ui`](cli.md#ui)) starts one
port forwarder for the session or UI, on the `port-publish` network,
which only port forwarders join, and on its target's network. It
forwards plain TCP to that one container, makes no other connection, and
carries no keys. The target's network peers reach it too, but nothing
through it that they do not reach directly: a server on `0.0.0.0`
answers every container on its network ([Networks](#networks)). No
session reaches the `port-publish` side.

Plain TCP means no `Host` check: a published app answers every process
on the host, those of other local users included, and a web page in
your browser whose name resolves to `127.0.0.1` (DNS rebinding). Publish
a port only while you need it, and let an app that matters check `Host`
itself. The [settled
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

Offline terminal sessions share the internal `agents` network with each
other and the model, so sessions of different projects reach each
other's listeners. All browser UIs, their forwarders, and the model
share the internal `ui` network. The dashboard services share the
internal `dashboard` network with the model; no agent or UI container is
on it. A session without a route out cannot reach any UI; an `--egress`
or `--cloud` session can resolve the name of a UI started with either
flag, but the daemon's bind address prevents a connection
([Forwarder](#forwarder)). A UI started with `--egress` or `--cloud`
joins the default network as well, so while it runs every other running
UI, of any project, has a transitive route out through the shared `ui`
network (a [settled decision](../CONTRIBUTING.md#settled-decisions)).
Browser UIs are not isolated from each other: treat them as trusted
peers with access to their mounted projects. A [port
forwarder](#published-ports) shares its target's network and has a route
out.

An `--egress` or `--cloud` session or UI keeps the address `llama` had
at its start. When `up` recreates the llama container, that address can
pass to another container on the default network, which then receives
the session's conversation; `up` names each running session and UI that
holds another address than the server's: end it and start it again.

The memory server (`hindsight`) is on the internal `agents` and
`memory` networks, has no route out, and calls only the model. An
`agent pi --memory` session with the `hindsight` feature and `--egress` or
`--cloud` joins `memory` beside the default network; no other session
does. The server has no authentication between banks: every offline
session, and every session on `memory`, can read and change every
bank. An online one can therefore send every bank off the machine, what
offline sessions stored included, and web content can plant memories
that offline sessions recall.

The judge service (`judge`) is on `agents`, `ui`, and the default
network, publishes no port, and calls out to nothing. A session or UI
with a route out gets its address from the wrapper at start and never
asks for it by name, which that container's resolver could send off the
machine. When the judge is recreated, that address can pass to another
container on the default network, so the `judge` feature checks before
every question that the server serves `kev-4b`, and never asks again one that
does not. A container there that impersonates the judge still receives
the request and the edits.

### Services

Every service runs with a read-only root filesystem, no Linux
capabilities, `no-new-privileges`, a PID limit, and a size-limited tmpfs
`/tmp`; no service has a memory limit.

### Internal networks

The internal `agents`, `ui`, `dashboard`, and `memory` networks have no
route out and no gateway through which agents reach host services.
Compose keeps an existing network's options, so `up` and every agent or
UI start refuse a network of that name that is not
internal, that this Compose project did not create, or that fails the
engine check below; each refusal names its fix.

### Rootless Podman

The engine keeps its bridges and gateways in the user's network
namespace, which exposes no host service. Whether an `--egress` or
`--cloud` session can reach a UI peer depends on each internal bridge's
IPv4 `forwarding` flag: the first non-internal network turns it on for
every bridge that already exists. `up` and every agent or UI start
refuse an internal bridge that forwards. [`smoke --agent pi
--egress`](cli.md#smoke), run while a browser UI runs and again after
an engine upgrade, proves that an egress session cannot reach the UI.

### Docker

An ordinary internal bridge keeps a host gateway through which agents
could reach services bound to all interfaces. `compose/docker.yaml`
therefore creates the internal networks with gateway mode `isolated`
(Engine 28 or newer).

### Third-party content

The model runs third-party weights and a chat template; agents run
third-party skills. Pinning makes them repeatable, not trustworthy;
[What the container can and cannot
do](agents.md#what-the-container-can-and-cannot-do) states the limits.

### Egress

An agent with `--egress` or `--cloud` can exfiltrate the mounted
project; use the flags only for projects you would share with the
internet anyway, or pair them with a host firewall. Such a session
also reaches host services bound to non-loopback addresses: on Docker
the default network's gateway is the host, and on rootless Podman the
same is expected through `host.containers.internal`.

pi-warden's taint holds (the `guard` feature) trust loopback, and in a
session without a route out also the names `llama`, `judge`, and
`hindsight`; an `--egress` or `--cloud` session trusts no name.

### Router API

Agent and browser UI containers reach the router's whole API, its
management endpoints included: an agent can load another profile
(`POST /models/load`, or a request that names it), which unloads the one
in use.

## Check the boundaries

```bash
bash bin/tokencrate smoke --agent pi            # no route out of the agent container
bash bin/tokencrate smoke --agent pi --egress   # a route out, no UI peer or port forwarder (run it while a UI and a published session run)
bash bin/tokencrate smoke --agent pi --publish 5173   # the host reaches 5173, published on 127.0.0.1 alone
podman network inspect tokencrate_agents tokencrate_ui --format '{{.Internal}}'   # true, true
podman network inspect tokencrate_dashboard --format '{{.Internal}}'              # true (with the dashboard)
docker network inspect tokencrate_agents --format '{{json .IPAM.Config}}'         # Docker only: no Gateway
```

The lines use the default `COMPOSE_PROJECT_NAME`, `tokencrate`. On
Docker, run the `network inspect` lines with `docker`.
