# Troubleshooting

Each section is one observed failure and how to recover. Most refusals
name their remedy; when one does not, start with these two commands:

```bash
bash bin/tokencrate doctor
bash bin/tokencrate logs
```

## `doctor` reports the Docker Compose plugin under Podman

Podman prefers the Docker Compose plugin when both are installed. After
installing podman-compose, select it with
`PODMAN_COMPOSE_PROVIDER=podman-compose` in your shell profile, or
`compose_providers` in `containers.conf`, and confirm that
`podman compose version` reports `podman-compose`.

## CUDA fails to initialize although `nvidia-smi` works

The log shows `no CUDA-capable device is detected` or a driver version
mismatch, or the model server loads every layer on the CPU. The likely
cause is a CDI specification left stale by a driver upgrade; under
Podman, `doctor` warns `the CDI spec references driver <version> but
the host runs <version>`. Regenerate the specification and start again:

```bash
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
bash bin/tokencrate doctor
bash bin/tokencrate up
```

The warning is gone and `bash bin/tokencrate logs` names the GPU.

## `up` fails with `crun: mount_setattr ...: Operation not permitted`

`up` stops with `podman compose up failed (status 125)` after a line
such as `crun: mount_setattr /usr/bin/nvidia-cuda-mps-control:
Operation not permitted: OCI permission denied`, and `doctor` fails
with `Podman 6.2.0 cannot start a rootless container with an NVIDIA CDI
device`. Podman 6.2.0 applies each CDI mount in a way a rootless
container may not, so no GPU service starts; the CPU path is not
affected. Install Podman 6.1 or 6.2.1 with your distribution's package
manager, then check and start again:

```bash
podman --version
bash bin/tokencrate doctor
bash bin/tokencrate up
```

`doctor` reports no failure and `up` starts the model server.

## `doctor` or `up` cannot open the AMD render node or `/dev/kfd`

The refusal names the node: `you cannot open /dev/dri/renderD128 for
reading and writing`, or for ROCm `the ROCm backend needs /dev/kfd`. The
container gets no access your user lacks. Add your user to the node's
group, usually `render`, and log in again; this does not help with `is
open to group root only`, a node no container is given:

```bash
ls -l /dev/dri/renderD* /dev/kfd
sudo usermod -aG render "$USER"
```

After the new login, `doctor` reports the AMD GPU without a failure. On
Docker Engine, `up` with ROCm also fails with `open to different groups`
when the render node and `/dev/kfd` belong to different groups and
neither is open to everyone, since Docker adds one group to the
container. Use Vulkan (`LLM_AMD_BACKEND=vulkan`) or rootless Podman,
which keeps all of your groups.

## The agent starts but every request fails

The model is still loading, the model server exited after the agent
started, or the request does not fit the profile's slot and the model
server answers `400 ... exceeds the available context size`. Check
`bash bin/tokencrate status` and `bash bin/tokencrate logs`. For a
larger slot, choose a profile whose id ends in a larger context from
[Included profiles](models.md#included-profiles).

## The browser UI answers `403` with `refused a request for host`

The forwarder in front of the UI refused the request's `Host`,
`Origin`, or `Sec-Fetch-Site` header; the response names the address to
open. Open it directly, not through a page of another site.
[Forwarder](privacy.md#forwarder) lists the values a reverse proxy must
pass on.

## A published port closes the connection without an answer

`curl` reports `Empty reply from server`: no server in the session
listens on that session port on all interfaces. A server bound to
`localhost` or `127.0.0.1` is out of the port forwarder's reach: `vite`
without `--host`, or `dotnet run` with a `launchSettings.json` profile,
whose `applicationUrl` also overrides `ASPNETCORE_URLS`. Start it on
`0.0.0.0`, for example `vite --host 0.0.0.0 --port <port>`, `dotnet run
--urls http://0.0.0.0:<port>`, or
`ASPNETCORE_URLS=http://0.0.0.0:<port> dotnet run --no-launch-profile`,
then open `http://127.0.0.1:<host port>` again. An Aspire AppHost
ignores `--urls`; start its dashboard with
`ASPNETCORE_URLS=http://0.0.0.0:<port> ASPIRE_ALLOW_UNSECURED_TRANSPORT=true dotnet run --no-launch-profile`.

## A command in the session fails with a `403` from the proxy

`CONNECT tunnel failed, response 403`, `Proxy response (403)`,
`ERR_PROXY_TUNNEL`, or a page that starts with `TokenCrate: the session
proxy refuses`, in a session started with an allowlist or `report`: the
[session proxy](privacy.md#session-proxy) refused the host. The start
printed the log file; its lines with `"status":"403"` name the refused
hosts. If the host is on the allowlist, its name did not resolve or one
of its addresses is not on the internet: check the name and the
machine's resolver (`getent ahosts <host>` lists the addresses), and
retry. A resolver with DNS64 that puts its IPv6 addresses in the
local-use prefix `64:ff9b:1::/48` gets every IPv4-only host refused;
the well-known prefix `64:ff9b::/96` works. Otherwise end the
session and start it again with the host added to the `--egress` value
or to an [allowlist](privacy.md#allowlists). An address in place of a
name, a port other than 443 and 80, a name that does not resolve, and a
name that resolves to a private address are refused whatever the value
names.

## pi reports `Summarization failed` and refuses the next prompt

After a turn that fills the profile's slot ends with `length`, pi's
compaction can fail with `Summarization failed: generation hit the
token cap and the summary is incomplete`; the agent then stays busy and
refuses the next prompt. No recovery is known; start a new session, on
a profile with a larger slot if the slot fills often.

## pi compacts after almost every tool call on a 32K profile

On a 32K slot, pi's system prompt and tools, its summary, and the 8K of
conversation it keeps fill about 17K after a compaction, and pi
compacts again at 24K, so each larger file read starts another
compaction and a task advances slowly. pi cannot compact between the
tool calls of one turn: when they return more than the slot holds, the
turn ends with `exceeds the available context size`. An orchestrator
that runs a project in `work/` is back at about 24K after each
compaction, so its replies end with `length` and every turn compacts
until a request exceeds the slot; on a 64K slot the same project ran
without a compaction. Use a profile with a 128K slot for agent work that
reads files; the 32K profiles suit short tasks.

## A `bash` call never ends

pi's `bash` tool has no default timeout, and a command that opens its
own terminal, such as `script` or `ssh -t`, waits there although the
tool's stdin is closed. Press Escape to abort the call. With `guard`
selected, a call that sets no timeout ends after ten minutes
([Shipped features](features.md#shipped-features)).

## A reply ends with `length` and no answer

At `xhigh` the model can spend the whole reply budget on reasoning and
return no answer. Lower the effort for the prompt or raise the client's
token limit ([Reasoning effort](models.md#reasoning-effort)). In
[`smoke`](cli.md#smoke), the same ending fails the `reply terminates`
check; on an abliterated profile it can also be a reasoning loop.

## The `judge` feature never advises

Look at the feature's status in pi's footer or pi-web's bottom bar:

- `judge: 0 asked, 0 advised`: the feature is loaded and had nothing to ask
  yet. The done check asks when a run ends with a final message, the
  stall check only after repeated failures.
- `judge: off` with a reason: the judge is not asked again until pi
  restarts. The reasons are a name that does not resolve (`up` did not
  run with `LLM_JUDGE_SERVER=true`), a server that does not serve
  `kev-4b`, and three failed requests in a row (refused, dropped, timed
  out, or an HTTP error). A check that outlasts the [wait for the
  judge's device](configuration.md#memory-server-and-judge-service)
  counts as failed; a busy CPU slows a judge on `cpu`. A judge that is
  restarting fails for a moment; one still loading is asked at the next
  check. A session or UI started with `--egress all` or `--cloud all`,
  and a filtered or `report` terminal session, keep the address of
  `judge-forward` they got at their start, and a recreated forwarder
  gets a new one: after `up` recreates it, restart such a session to get
  the judge back.
  The transcript holds the first failure as a `custom` entry with
  `"customType":"judge"`, such as `TypeError: EAI_AGAIN`.
- No status: the feature is not in the session's selection, or the
  session or UI got no judge address: one started with `--egress all` or
  `--cloud all`, or a terminal session with a session proxy. The wrapper
  passes the address at the start, and only when `LLM_JUDGE_SERVER` is
  true and the judge service runs.

## Ask for help

Ask a question in
[Discussions](https://github.com/angelo-lesniak/token-crate/discussions/categories/q-a);
the issue chooser links the categories. Report a failure with a
[bug report](https://github.com/angelo-lesniak/token-crate/issues/new?template=bug-report.yml).
Remove host paths, prompts, project content, and other private
information from logs and reports first. For security problems, follow
[SECURITY.md](../SECURITY.md) instead.
