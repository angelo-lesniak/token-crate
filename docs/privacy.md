# Privacy and containment

A session, in your terminal or in a browser UI, has no network: it reaches
the local model through a Unix socket and nothing else outside its
container ([What a session reaches](#what-a-session-reaches)). No setting
changes that. [`smoke --agent`](cli.md#smoke) checks it from inside a
container.

`--egress` and `--cloud` give one session a route out. It always leads
through a proxy that logs each request and, with
[allowlists](#allowlists), connects only to the hosts they name. `--cloud`
also gives the session keys from the cloud keys file ([Cloud
providers](agents.md#cloud-providers)).

With `LLM_MODEL_SERVER=false` ([Without a local
model](agents.md#without-a-local-model)), every session is a `--cloud` one,
and every request, those of its subagents included, goes to a cloud
provider.

<p align="center">
  <img src="assets/boundary.svg" width="640" alt="The agent container on your Linux host: it mounts one project directory read-write, reaches the local model through a Unix socket, has no network, and leaves for the internet only through a proxy that --egress or --cloud opens per session; pinned base images, weights, and skills arrive separately through the tokencrate command.">
</p>

## What leaves the machine

| Activity | Destination | When |
| --- | --- | --- |
| `weights fetch`, `weights draft`, and `up --weights` | huggingface.co and the Hugging Face CDN hosts it redirects to (`*.cdn.hf.co` and similar) | Only when you run them |
| `skills fetch` | The allowlisted Git hosts in `config/skill-sources/allowed-git-hosts.txt` | Only when you run it, for each skill not at its pin |
| An `agent`, `ui`, or `smoke --agent` start | The same allowlisted Git hosts | Only when a selected skill is not fetched yet |
| `pins check` | api.github.com and ghcr.io (llama.cpp releases and images), registry.npmjs.org, hub.docker.com | Only when you run it |
| The runtime image build | ghcr.io (the llama.cpp server image of each [device](configuration.md#devices) in use) | At `up`, when the image is missing or its inputs changed |
| An agent image build | docker.io (the Node base image), the Debian and npm mirrors, and the `url` of every asset and Git checkout in the selected [features](features.md) and UI, with the hosts those URLs redirect to | At an `agent`, `smoke --agent`, or `ui <name>` start, when the image of that selection is missing or its inputs changed |
| The session proxy's image build | The Debian mirrors (the Squid package), and docker.io when the Node base image is missing | At a start with `--egress` or `--cloud`, when the image is missing or its inputs changed |
| The image pull for the containers that publish ports | docker.io (the Node image) | At the first `up`, `ui <name>`, or `--publish` |
| `--egress` and `--cloud` sessions and browser UIs | With `report`, every public host that the agent, the UI, or your commands contact on ports 443 and 80; with an allowlist, its hosts ([Egress](#egress)) | Only when you ask for it |
| The `search` feature's tools | `web_search`: Exa's keyless endpoint (`mcp.exa.ai`), or Exa, Brave, Tavily, or Jina with a key that the session gets from the keys file; `fetch_content`: the page's host, or Firecrawl or Crawl4AI when the session's keys set one up | When the model calls them in a session whose `--egress` or `--cloud` value reaches that host |
| The conversation so far: every prompt, file content, and tool output of the session, the turns the local model answered included; with `--memory`, the memory store's notes; with the `roles` feature, what its orchestrator and reviewer read, what a child reads that runs on a cloud model `work/PROJECT.md` names ([Long projects](projects.md)) | The provider whose model you picked in the agent or `work/PROJECT.md` names, over its own endpoint | Only in a `--cloud` session or browser UI, with each request to that model |

Commands not listed above reach only loopback ports or use no network;
requests to local APIs bypass host HTTP proxy settings.

The model server and the judge service have no network. llama-server
downloads an image URL that a chat request names, and no option turns that
off; without a network the download fails. A profile's `[server.extra]`
accepts only a short list of options, so a profile cannot enable the
server's tools, MCP proxy, file serving, or remote compute. The built-in
chat UI keeps conversations in the browser.

## Telemetry switches

TokenCrate switches off the known telemetry and update checks of its
bundled components, so they stay off even with a route out:

| Component | Switched off |
| --- | --- |
| pi | The update checks, package installs, and the model-catalogue refresh, so a cloud provider offers the model list bundled with the pinned package; pi's prompt-cache warming (`cacheWarming`), which sends extra requests to a cloud model; pi's MCP client, unless the `mcp` feature or a trusted project's settings turn it on |
| pi-warden (`guard` feature) | The cloud review of risky actions, until `/warden enable` in a session with a route out (for that container) or `PI_WARDEN_ENABLED=1` and `TYPESAFE_API_KEY` among the session's cloud keys; pi-warden then sends redacted summaries of requests, commands, written content, and tool output to `api.typesafe.ai` |
| pi-lens (`coding` feature) | On-demand installs of language servers and tools; tsserver's typings acquisition, which asks the npm registry for the project's dependency names |
| .NET SDK (`dotnet` feature) | Usage telemetry and the workload update check; NuGet sources point at the image cache |
| pi-web (`pi-web` UI) | The release check, Next.js telemetry, the model-catalogue refresh, and plugin update checks |

These parts are not switched off, and with a route out they can reach the
internet:

- in pi-web's settings: skill search, installs, and update checks, plugin
  installs, model discovery and the models.dev catalogue, provider usage,
  and the connection test of "Add MCP", which starts the server's command
  or contacts its URL even with pi's MCP client off;
- pi-web's browser notifications;
- the `browser` feature's `playwright-cli` and `playwright test`;
- the `search` feature's tools;
- pi-warden's `/warden model download` (Hugging Face and the npm
  registry);
- pi-lens's download of a tree-sitter grammar it does not bundle
  (unpkg.com).

## Routes out of a session

### What a session reaches

The container of a session has the loopback as its only network
interface, without a route or a nameserver. The names `llama` and
`judge` point at that loopback. Up to three ports there are connected to
Unix sockets, and nothing else leads out of the container:

| Address in the session | Leads to | Present |
| --- | --- | --- |
| `http://llama:4201` | The model server's whole API, so an agent can also load another profile (`POST /models/load`, or a request that names it), which unloads the one in use | Unless `LLM_MODEL_SERVER=false` |
| `http://judge:4202` | The judge service | With the `judge` feature, when the judge service runs at the start |
| `http://127.0.0.1:3128` | The session's own [session proxy](#session-proxy) | With `--egress` or `--cloud` |

A session cannot put another server in the place of a socket, and it
reaches no other session, no proxy but its own, and no service on the
host.

Sessions still share the model server and its prompt cache ([One model
server for all sessions](../SECURITY.md#one-model-server-for-all-sessions)),
the judge service, and, in one project, the project directory and the
saved transcripts.

### Egress

[`agent`](cli.md#agent) gives the values of `--egress` and `--cloud`.
With an allowlist, the session reaches only the hosts that its values
name. With `report`, it reaches every public host name and can send the
mounted project to any of them.

No value reaches an SSH Git remote, a port other than 443 and 80, UDP,
an address on the local network, or a service on the host. Do that work
on the host, or use Git over HTTPS ([Git over
HTTPS](agents.md#git-over-https)). A machine of yours whose name resolves
to a public address counts as a public host.

The proxy decides by host name and port alone and never decrypts a
connection, so the allowlist limits where the session connects, not what
it sends. An agent can still exfiltrate the mounted project, its cloud
keys, and its Git tokens through any listed host that accepts uploads or
relays requests, and can still download and run code from any listed
registry. A host that shares a content delivery network with other sites
may let a connection reach those sites. Use an allowlist to keep a session
away from hosts you did not name, not to make a private project safe to
put online.

TLS interception is a non-goal, and so is what needs it, such as content
inspection and rules on a request's method or path ([Settled
decisions](../CONTRIBUTING.md#settled-decisions) gives the reason).

### Session proxy

A session started with `--egress` or `--cloud` has a session proxy, a Squid
container of its own that is removed when the session ends. The proxy is
the only route out: a program that ignores the proxy settings gets no
connection, and when the proxy dies, the session is offline. It answers
`403` to:

- an address in place of a name;
- with an allowlist, a name no list holds, without a DNS lookup;
- a port other than 443 and 80;
- a name that does not resolve;
- a name with any private, loopback, link-local, or other non-internet
  address, also when such an IPv4 address lies inside the NAT64 prefix
  `64:ff9b::/96`, or with an address of the local-use prefix
  `64:ff9b:1::/48`.

The proxy logs one JSON object per request, allowed or refused: the
time, method, host, port, status, Squid's result, and the bytes sent and
received, never a path, a query, a header, or a key. The log is
`LLM_AGENTS_DIR/egress/<project>-<hash>/<session>.jsonl`, outside every
agent mount; each terminal session writes its own file, and a browser UI
appends to one across its launches. In the summary at a session's end and
in [`stats`](cli.md#stats), a host counts as reached whether or not it
answered.

### Allowlists

An allowlist names the hosts a session can reach, and a class: a label
for how far data can travel through those hosts. Nothing enforces the
class; the proxy connects to every listed host whatever its class. Shipped
allowlists are `config/allowlists/<name>.toml`, private ones
`local/allowlists/<name>.toml`; `allowlists list` prints them, and
[`allowlists learn`](cli.md#allowlists) writes a private one from what a
session reached.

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
| `description` | Required; one line |
| `class` | Required: `downloads`, `uploads`, or `full`, from the table below |
| `hosts` | Required, at least one host |
| `deny` | Hosts refused although a list or the command line allows them; a denial wins |
| `keys` | The variables of the cloud keys file that a `--cloud` session gets with this list, such as `["ANTHROPIC_API_KEY"]` ([Cloud providers](agents.md#cloud-providers)) |

A host is a lowercase DNS name with a dot. `*.example.com` admits
`example.com` and every name below it, and is refused over a suffix where
anyone can publish, such as `*.github.io` or `*.co.uk`.

The start prints each list with its class in words, and warns about a
list of class `full`:

| Class | Start prints | How far data can travel | Shipped allowlists |
| --- | --- | --- | --- |
| `full` | `equivalent to full egress` | To anyone: anyone can publish there or relay through the hosts | `anthropic`, `deepseek`, `gemini`, `groq`, `mistral`, `openai`, `openrouter`, `xai` (each provider's API host), `github`, `search-providers` |
| `uploads` | `uploads possible with a credential` | To an account there, with a credential that a prompt can supply | `npm`, `docker-hub`, `ghcr` |
| `downloads` | `downloads only` | Only in the URL and headers of a request; the hosts are said to take no uploads | `nuget`, `pypi`, `mcr` |

A host that the `--egress` or `--cloud` value names itself has no class
unless a selected list holds it; the start prints `unclassified (treat
as equivalent to full egress)` for it.

## Ports on the host

Every host port listens on `127.0.0.1` only, and no setting exposes it
on another address ([Ports](configuration.md#ports) lists them). Docker
Engine before 28 lets machines on the same network segment reach such a
port, so TokenCrate refuses to publish one there. Access from another
machine needs a reverse proxy with authentication and TLS on this host;
TokenCrate ships none, and no run covers one. The ports of the [llama
API](#llama-api), a [browser UI](#browser-uis), and the stats server check
the `Host` header; [published ports](#published-ports) do not.

### llama API

The llama API on `LLM_PORT` has no password: every process on the host
can use all of it, a model load (`POST /models/load`) included. It keeps
other sites' web pages out, DNS rebinding included, and returns `403` with
the reason for:

- a `Host` that is not `127.0.0.1`, `localhost`, or `[::1]`, with any
  port or none;
- an `Origin` that is not `http://` or `https://` with one of these names;
- without an `Origin`, a `Sec-Fetch-Site` value other than `same-origin`,
  `same-site`, or `none`.

An SSH tunnel can therefore end on any local port, but a reverse proxy
must send one of the three names as `Host`. The pages of a web app on
another local port cannot call the API, because the server refuses an
`Origin` that differs from the request's `Host`; the app's own server can.

In the built-in chat UI, as in a [browser UI](#browser-uis), the browser
loads images and media only from the server itself, so an image URL in an
answer carries no text of the conversation away.

### Browser UIs

pi-web runs without a password. Every process on the host can use the UI
port, and with it the agent's access to the project. Inside the
container, the agent's own commands can use pi-web's API too, so in
pi-web they can answer the `guard` feature's hold dialogs themselves.

The UI's port returns `403` for a cross-site request or a foreign `Host`,
DNS rebinding included. It accepts `127.0.0.1`, `localhost`, and `[::1]`
with the UI's own port, and an `Origin` only with `http://`; without an
`Origin`, `Sec-Fetch-Site` must be `same-origin` or `none`. The browser
loads images and media only from the UI, so a remote image in the model's
output, which could carry project data in its URL, is not fetched;
pi-web's "Render on plantuml.com" switch therefore sends no diagram.

### Published ports

`--publish` ([`agent`](cli.md#agent)) passes plain TCP to the published
ports of one session, without a `Host` check: a published app answers every
process on the host and a web page in your browser whose name resolves to
`127.0.0.1` (DNS rebinding). Publish a port only while you need it, and let
an app that matters check `Host` itself.

### Display viewer

The VNC port of [`display view`](cli.md#display) has no password: every
process on the host can watch the agent's display, and none can type
into it. A connection that sends data within half a second, as a web
page's WebSocket does, is refused.

## Containers

### Networks

Only containers that run no code of a session have a network. A port
container publishes a port on the host and does nothing else; a session
proxy forwards requests:

| Container | Does | Mounts the socket of |
| --- | --- | --- |
| `<project>-llama-publish` | Publishes the [llama API](#llama-api) on `LLM_PORT` | The model server |
| `tokencrate-ui-forward-<name>` | Publishes a browser UI ([Browser UIs](#browser-uis)) | That UI |
| `tokencrate-publish-<session>` | Publishes the ports of `--publish` | That session |
| `tokencrate-proxy-<session>` | Forwards the requests of a session with a route out ([Session proxy](#session-proxy)) | That session |

`<project>` is the setting `COMPOSE_PROJECT_NAME`. The first three, the
port containers, connect only to the sockets they mount. On rootless Podman
each container has a network stack of its own (`pasta`), with a route out.
On Docker the port containers are on the bridge `<project>_pub`, which has
no route to the internet, and the proxies on `<project>_out`; the containers
of a bridge cannot reach each other, but they can reach host services that
listen on all interfaces.

### Services

Every container runs as your user with a read-only root filesystem, no
Linux capabilities, `no-new-privileges`, a process limit, and a
size-limited tmpfs `/tmp`. Agent and UI containers also load Docker's
default seccomp profile on both engines and have a memory limit
(`LLM_AGENT_MEMORY_LIMIT`); no other container has a memory limit. No
container gets the HTTP proxy settings of your shell or of the Docker
client's `config.json`.

### Metrics directory

With `LLM_DASHBOARD=true` ([Metrics
collector](configuration.md#metrics-collector)), the model server, which
receives every conversation, writes numbers and profile names to
`data/metrics` in the checkout, never request content. A process that took
over llama-server could write any file there or fill the disk; it still
has no network. No other container mounts the directory, and `stats
--serve` reads it as untrusted input: it follows no link and skips every
sample whose fields are not numbers or profile names. `up` refuses a place
for it that a container mounts or could mount as a project.
