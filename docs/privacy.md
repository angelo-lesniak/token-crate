# Privacy and containment

TokenCrate runs models and agents locally. A terminal session or browser
UI has no network: it reaches the local model through a Unix socket and
nothing else outside its container ([What a session
reaches](#what-a-session-reaches)). No setting changes that.

`--egress` and `--cloud` grant one session or browser UI a route out, a
path that leaves this machine: always through a proxy that logs each
request and, with allowlists, connects only to their hosts
([Egress](#egress)). `--cloud` also gives it a copy of the lines of the
cloud keys file that its allowlists name ([Cloud
providers](agents.md#cloud-providers)).

With `LLM_MODEL_SERVER=false` ([Without a local
model](agents.md#without-a-local-model)), no model runs on this
machine: every `agent` session and browser UI is a `--cloud` one, and
every request, those of its `roles` subagents included, goes to a cloud
provider.

<p align="center">
  <img src="assets/boundary.svg" width="640" alt="The agent container on your Linux host: it mounts one project directory read-write, reaches the local model through a Unix socket, has no network, and leaves for the internet only through a proxy that --egress or --cloud opens per session; pinned base images, weights, and skills arrive separately through the tokencrate command.">
</p>

## What leaves the machine

| Activity | Destination | When |
| --- | --- | --- |
| `weights fetch` and `weights draft` | huggingface.co and the Hugging Face CDN hosts it redirects to (`*.cdn.hf.co` and similar) | Only when you run them |
| `skills fetch` | The allowlisted Git hosts in `config/skill-sources/allowed-git-hosts.txt` | Only when you run it, for each skill not at its pin |
| An `agent`, `ui`, or `smoke --agent` start | The same allowlisted Git hosts | Only when a selected skill is not fetched yet |
| `pins check` | api.github.com and ghcr.io (llama.cpp releases and images), registry.npmjs.org, hub.docker.com | Only when you run it |
| The runtime image build | ghcr.io (the llama.cpp server image of each [device](configuration.md#devices) in use) | At `up`, when the image is missing or its inputs changed |
| An agent image build | docker.io (the Node base image), the Debian and npm mirrors, and the `url` of every asset and Git checkout in the selected [features](features.md) and UI, with the hosts those URLs redirect to | At an `agent`, `smoke --agent`, or `ui <name>` start, when the image of that selection is missing or its inputs changed |
| The session proxy's image build | The Debian mirrors (the Squid package), and docker.io when the Node base image is missing | At a start with `--egress` or `--cloud`, when the image is missing or its inputs changed |
| The publishers' image pull | docker.io (the Node image) | At the first `up`, `ui <name>`, or `--publish` |
| `--egress` and `--cloud` sessions and browser UIs | With `report`, every public host that the agent, the UI, or your commands contact on ports 443 and 80; with an allowlist, its hosts ([Egress](#egress)) | Only when you ask for it |
| The `search` feature's tools | `web_search`: Exa's keyless endpoint (`mcp.exa.ai`), or Exa, Brave, Tavily, or Jina with a key that the session gets from the keys file; `fetch_content`: the page's host, or Firecrawl or Crawl4AI when the session's keys set one up | When the model calls them in a session whose `--egress` or `--cloud` value reaches that host |
| The conversation so far: every prompt, file content, and tool output of the session, the turns the local model answered included; with `--memory`, the memory store's notes; with the `roles` feature, what its orchestrator and reviewer read, what a child reads that runs on a cloud model `work/PROJECT.md` names ([Long projects](projects.md)) | The provider whose model you picked in the agent or `work/PROJECT.md` names, over its own endpoint | Only in a `--cloud` session or browser UI, with each request to that model |

Commands not listed above reach only loopback ports or use no network;
requests to local APIs bypass host HTTP proxy settings.

The model server and the judge have no network. llama-server downloads
an image URL that a chat request names, and no option turns that off;
without a network the download fails. [`smoke --agent`](cli.md#smoke)
checks that both have no network and resolve no public name, and sends
no image URL. llama.cpp runs in offline mode (`LLAMA_ARG_OFFLINE=1`),
which stops model downloads at startup, and the profile renderer passes
only a short list of `[server.extra]` options through, so a profile
cannot enable the server's tools, MCP proxy, file serving, or remote
compute. The built-in chat UI keeps conversations in the browser.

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
on another address ([Ports](configuration.md#ports) lists them). Docker
Engine before 28 lets machines on the same network segment reach such a
port, so TokenCrate starts nothing there that publishes one: `up`, `ui`,
and `--publish` stop with an error, and `doctor` fails. Access from
another machine needs a reverse proxy with authentication and TLS on
this host; TokenCrate ships none, and no run covers one. The ports of
the [llama API](#llama-api), a [browser UI](#forwarder), and the stats
server check the `Host` header; [published ports](#published-ports) do
not.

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
and sends no diagram.

### Published ports

`--publish` ([`agent`](cli.md#agent), [`ui`](cli.md#ui)) starts one
publisher for the session or UI. It passes plain TCP to the published
ports of that session and can reach no other port of it, no other
session, and no key.

Plain TCP means no `Host` check: a published app answers every process
on the host and a web page in your browser whose name resolves to
`127.0.0.1` (DNS rebinding). Publish a port only while you need it, and
let an app that matters check `Host` itself.

### llama API

The llama API on `LLM_PORT` has no password: every process on the host
can use all of it, a model load (`POST /models/load`) included. Its
publisher keeps other sites' web pages out, DNS rebinding included. It
returns `403` with the reason for:

- a `Host` that is not `127.0.0.1`, `localhost`, or `[::1]`, with any
  port or none;
- an `Origin` that is not `http://` or `https://` with one of these
  names, such as the `null` of a sandboxed frame or a local file;
- without an `Origin`, a `Sec-Fetch-Site` value other than
  `same-origin`, `same-site`, or `none`;
- a request target that is not a path.

An SSH tunnel can therefore end on any local port, but a reverse proxy
must send one of the three names as `Host`. The server itself
(`LLAMA_ARG_CORS_ORIGINS=localhost`) also refuses an `Origin` that
differs from the request's `Host`, so the pages of a web app on another
local port cannot call the API; the app's own server can.

In the built-in chat UI the browser loads images and media only from the
server itself, as in a [browser UI](#forwarder), so an image URL in an
answer carries no text of the conversation away. The slot endpoint, whose
JSON can carry an in-flight prompt, is off (`no-slots = true` in the
rendered `[*]` section).

### What a session reaches

The container of a terminal session or browser UI has the loopback as
its only network interface. It has no route and no nameserver, and its
hosts file, which names no address of the host, resolves `localhost`,
`llama`, and `judge` to `127.0.0.1`. Three loopback ports lead out of
it, each to one Unix socket:

| Address in the session | Leads to | Present |
| --- | --- | --- |
| `http://llama:4201` | The model server, with its [whole API](#router-api) | Unless `LLM_MODEL_SERVER=false` |
| `http://judge:4202` | The judge service | With the `judge` feature, when the judge service runs at the start |
| `http://127.0.0.1:3128` | The session's own [session proxy](#session-proxy) | With `--egress` or `--cloud` |

Each socket lies in a volume of its own, which the session mounts
read-only, so it cannot put another server in its place. A session mounts
no volume of another session: it reaches no other session, no other
browser UI, no proxy but its own, and no service on the host. The ports
that a UI or `--publish` offers the host are sockets in one more volume,
which the session writes and only its own forwarder and publisher read.

Sessions still share the model server and its prompt cache ([One model
server for all sessions](../SECURITY.md#one-model-server-for-all-sessions)),
the judge, and, in one project, the project directory and the retained
transcripts.

### Networks

Only containers that run no code of a session have a network:

| Container | Does | Mounts the socket of |
| --- | --- | --- |
| `<project>-llama-publish` | Publishes the [llama API](#llama-api) on `LLM_PORT` | The model server |
| `tokencrate-ui-forward-<name>` | Publishes a browser UI ([Forwarder](#forwarder)) | That UI |
| `tokencrate-publish-<session>` | Publishes the ports of `--publish` | That session |
| `tokencrate-proxy-<session>` | Forwards the requests of a session with a route out ([Session proxy](#session-proxy)) | That session |

`<project>` is `COMPOSE_PROJECT_NAME`. The first three connect only to
the sockets they mount. On rootless Podman each container has a network
stack of its own (`pasta`), with a route out. On Docker the first three
are on the bridge `<project>_pub`, which gives them no route to the
internet, and the proxies on `<project>_out`; the containers of a bridge
cannot reach each other, but they can reach host services that listen on
all interfaces.

A start refuses a volume or Docker network that has one of TokenCrate's
names but that TokenCrate did not make, and names the command that
removes it.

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
collector](configuration.md#metrics-collector)), the llama container,
which receives every conversation, writes one host directory:
`data/metrics` in the checkout, which no other container mounts. The
collector asks the model server on the container's loopback and writes
numbers and profile names, never request content. A process that took
over llama-server could write any file there or fill the disk; it still
has no network.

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

### Third-party content

The model runs third-party weights and a chat template; agents run
third-party skills. Pinning makes them repeatable, not trustworthy;
[What the container can and cannot
do](agents.md#what-the-container-can-and-cannot-do) states the limits.

### Egress

[`agent`](cli.md#agent) gives the values of `--egress` and `--cloud`.
With an allowlist, the session reaches only the hosts that its values
name. With `report`, the widest value, it reaches every public host
name: the session is unfiltered while it runs and can send the mounted
project to any host.

No value reaches an SSH Git remote, a port other than 443 and 80, UDP,
an address on the local network, or a service on the host. Do that work
on the host: push and pull over SSH there, for example. Git over HTTPS
goes through the proxy like any other request ([Git over
HTTPS](agents.md#git-over-https)). The proxy judges the address alone: a
machine of yours whose name resolves to a public IPv4 or IPv6 address
counts as a public host.

The proxy decides by host name and port alone and never decrypts a
connection, so the allowlist limits where the session connects, not what
it sends. An agent can still exfiltrate the mounted project, its cloud
keys, and its Git tokens through any listed host that accepts uploads or
relays requests, and can still download and run code from any listed
registry. An allowlist's [class](#allowlists) labels what its hosts let
data do; nothing enforces it. A host that shares a content delivery
network with other sites may let a connection reach those sites. Use an
allowlist to keep a session away from hosts you did not name, not to
make a private project safe to put online.

TLS interception is a non-goal, and so is everything that needs it
([Settled decisions](../CONTRIBUTING.md#settled-decisions) gives the
reason): content inspection, upload scanning, rules on a request's
method or path, and enforcing an allowlist's class.

pi-warden's taint holds (the `guard` feature) trust loopback and the
names `llama` and `judge`.

### Session proxy

A terminal session or browser UI started with `--egress` or `--cloud`
runs beside a session proxy, a Squid container of its own that starts
before it and goes when it ends; one that a killed wrapper left goes at
the next start or `up` ([`agent`](cli.md#agent)). The proxy is the
session's only route out: a program that ignores the proxy settings gets
no connection, and when the proxy dies, the session is offline.

The proxy listens on its own loopback and on the socket that only its
session mounts. It answers every refusal with `403` and a short page. It
refuses:

- an address in place of a name;
- with an allowlist, a name no list holds;
- a port other than 443 and 80;
- a name that does not resolve;
- a name with any private, loopback, link-local, or other non-internet
  address. Such an IPv4 address counts inside the NAT64 prefix
  `64:ff9b::/96` too, where a DNS64 resolver answers an IPv4-only host,
  and every address of the local-use prefix `64:ff9b:1::/48` is refused.

It checks the name rules before it resolves a name, so a refused name
causes no DNS lookup. Model and judge traffic does not pass it.

The proxy logs one JSON object per request, allowed or refused: the
time, method, host, port, status, Squid's result, and the bytes sent and
received, never a path, a query, a header, or a key. For a `CONNECT`
tunnel, the bytes are everything that passed through it each way. The
log is `LLM_AGENTS_DIR/egress/<project>-<hash>/<session>.jsonl`, outside
every agent mount; each terminal session writes its own file, and a
browser UI appends to one across its launches.

When a terminal session with a proxy ends, the wrapper prints on
standard error what the session's own lines of the log hold: the bytes
sent and received, refused requests included, up to ten hosts reached
with the bytes to and from each, up to ten hosts refused with their
requests, each list largest first, and the log file. The summary never
changes the session's exit status, and standard output stays the
agent's, so a scripted session (`-- --mode rpc`) reads it unchanged.

The hosts in a log are whatever the session asked for, so the Egress
table of [`stats`](cli.md#stats) opens a log without following a link,
only as a regular file below `LLM_AGENTS_DIR`, and counts a line only
when it holds exactly the format's fields in the shapes Squid prints. A
host the proxy forwarded to counts as reached whether or not it
answered.

The proxy holds no credentials: a session reads its cloud keys and Git
tokens from the copies mounted into it ([Cloud
providers](agents.md#cloud-providers)).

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
bash bin/tokencrate smoke --agent pi                  # no network, and no socket but the session's own
bash bin/tokencrate smoke --agent pi --egress npm     # the session proxy as the only route out
bash bin/tokencrate smoke --agent pi --publish 5173   # the host reaches 5173, published on 127.0.0.1 alone
```
