# Validation

This page lists the validation procedures, when each last passed, and
what no run covers. A date applies only to the versions and environment
of its run; after a change a procedure covers, repeat it before relying
on the date.

## Status

| Procedure | GPU host, rootless Podman | Virtual machine, rootless Podman | Virtual machine, Docker Engine |
| --- | --- | --- | --- |
| [Static gate](#static-gate-and-cpu-integration-check) | not run (no Node.js) | 2026-12-04 in strict mode | does not apply |
| [CPU integration check](#static-gate-and-cpu-integration-check) | 2026-11-09, `LLM_DEVICE=nvidia` | 2026-12-04 | 2026-12-04, Engine 29.10.0 with Docker Compose 5.8.0 |
| [NVIDIA host baseline](#nvidia-host-baseline) | 2026-11-29 (driver 620.73.04, Podman 6.1.4): the scripted part with the `qwen3.8-27b-ud-q4-k-xl`, `qwen3.8-27b-ud-q6-k-xl`, and `gpt-oss-20b-mxfp4` weights and the commit check; for every Qwen3.8-27B profile but `qwen3.8-27b-q3-32k`, an image request (refused by `qwen3.8-27b-q4-mtp-3x56k`) and `bench --long` with the GPU memory after each, also beside the judge service for the profiles sized for it, and a prompt that fills the default profile's slot; 2026-11-09 the built-in chat UI and the sessions across `down` and `up` | does not apply | does not apply |
| [AMD iGPU (Vulkan)](#amd-device-check) | 2026-11-27 on a Radeon 610M (gfx1036): `doctor`, `up`, `smoke`, and `bench --long` for `gpt-oss-20b-igpu-32k`, and the judge service on `amd` beside the Qwen3.8-27B Q4 weights in one 128K slot on `nvidia`; also those on the 610M, with MTP drafts accepted and a correct answer to an image request | does not apply | does not apply |
| [ROCm: build and start without a device](#amd-device-check) | 2026-11-27, with `doctor` and `up` refusing `LLM_AMD_BACKEND=rocm` on the Radeon 610M | does not apply (no room for the image) | does not apply |
| [Agent check](#nvidia-host-baseline) (`smoke --agent`) | 2026-12-05, Podman 6.2.1: offline, with `--egress all`, `--egress npm --publish 47001`, `--egress report --no-peers`, and `--no-peers`, and for `judge` offline, with `--egress all`, and with `--egress npm` through the judge relay; 2026-11-29 for every feature but `igpu`, the `godot-game` stack, oh-my-pi, the judge service on `cpu` and on `nvidia`, and `guard` with pi-web started offline, with `--egress all`, and with `--cloud all`, also with `LLM_MODEL_SERVER=false`; in pi sessions, `coding,guard,judge` and orchestrated builds of a Godot game; 2026-11-27 for `igpu`, also on a Radeon 610M, and the `web-game` and `odin-game` stacks, and in pi sessions with the vision projector, `playwright-cli` in the three engines, a passing `@playwright/test` spec, an Odin and a Godot game built and their planted bugs fixed, and `display view`; 2026-11-23 beside the memory server and with `--egress all` for `roles,guard,memory,hindsight,metrics`, `hindsight,search`, and oh-my-pi | 2026-12-04 offline, with `--egress all`, `--egress npm`, and `--egress report --no-peers`, and for `judge` (a stand-in model) offline, with `--egress all`, and with `--egress npm`; 2026-11-22 for `coding,guard,judge,roles,todo`, and beside the memory server for `roles,guard,memory,hindsight,metrics`, `hindsight,search`, and oh-my-pi, the last two also with `--egress all`; 2026-11-18 for `coding`, `coding,metrics`, `coding,debug,odin`, and `coding,guard,judge,todo,mcp,search` | 2026-12-04, Engine 29.10.0: offline, with `--egress all`, `--egress npm`, and `--egress report --no-peers`, and for `judge` (a stand-in model) offline, with `--egress all`, and with `--egress npm`; 2026-11-09 for `coding`, `coding,metrics`, `coding,debug,odin`, and oh-my-pi |
| [Agent home check](#agent-home-check) | 2026-11-23 | 2026-11-22 | 2026-11-09 |
| [Cross-project containment check](#cross-project-containment-check) | 2026-12-05 with `--publish`, Podman 6.2.1; 2026-11-29, with pi-web started offline, with `--egress all`, and with `--cloud all`, also with `LLM_MODEL_SERVER=false`; 2026-11-23 with online `--memory` sessions | 2026-12-04 with `--publish` and the judge service (a stand-in model); 2026-11-22, with an `--egress all` and a `--cloud all` UI and with online `--memory` sessions | 2026-12-04 with `--publish` and the judge service (a stand-in model), Engine 29.10.0; 2026-09-20, with a `--cloud all` UI, Engine 29.8.1 |
| [Independent-client check](#independent-client-check) | 2026-11-23 scripted; 2026-09-20 by hand | 2026-11-22 | 2026-11-09 |
| [Cloud check](#cloud-check) | 2026-11-29, Anthropic through `agent pi --cloud all`: the orchestrator, workers, and task reviewers on `qwen3.8-27b-q4-mtp-2x128k`, the milestone review on the `milestone-model` | 2026-11-29, Anthropic: the orchestrator, workers, and reviewers each on the model `work/PROJECT.md` names | 2026-09-20, `ui --cloud all` with a placeholder key only, Engine 29.8.1 |
| [Cloud-only check](#cloud-only-check) | 2026-11-29 | 2026-11-29, with a real Anthropic key | not run |
| [Filtered egress check](#filtered-egress-check) | 2026-12-05, Podman 6.2.1, Squid 6.13: the `smoke --agent` commands, and every check of `tests/egress_filter.py --dns-log` on a resolver with DNS64, with `CLOUD` answered by Anthropic on a real key | 2026-12-05, Podman 6.2.0, Squid 6.13, with `--dns-log` and `--cloud-dummy`; 2026-12-04 with the judge (a stand-in model) and the memory server relayed, `dotnet restore` through `nuget`, and `--publish` on the session network | 2026-12-05, Engine 29.10.0 with Docker Compose 5.8.0, Squid 6.13, with `--dns-log` and `--cloud-dummy`; 2026-12-04 with the judge (a stand-in model) relayed, and `--publish` on the session network |
| [Dashboard and stats check](#dashboard-and-stats-check) | 2026-11-23 scripted, with the GPU exporter; 2026-11-09 for the rendered dashboard and the live panel during an agent turn | 2026-11-22, on the CPU fixture profile, without an agent turn | not run |

Each run used the pins of its date.

### Known gaps

No run covers:

- Windows 11 with WSL2 (`doctor` treats it as Linux on x86-64);
- `amd` on a GPU other than the Radeon 610M, and ROCm with a GPU: no
  run had one of `ROCM_GFX_TARGETS`, and on the 610M (gfx1036) a ROCm
  model load exits ([Devices](configuration.md#devices));
- Docker Engine with a GPU, or Docker Engine 28, the oldest `doctor`
  accepts (the runs used 29.7.2 and newer);
- on Docker Engine: the UI daemon's bind address, a `--cloud` terminal
  session and the removal of its container on `SIGTERM`, the llama API's
  CORS setting, the dashboard services, the memory server, and a machine
  on the LAN reaching a port forwarder's bridge address;
- `glm-5.3-flash-q2-uncensored-64k`, which waits behind the
  [build gate](models.md#build-gate), and on the pinned llama.cpp build
  `qwen3.8-27b-q3-32k`, `glm-5.3-flash-q2-128k`, and the Flash-Next
  profiles;
- MTP drafting in the turns after an image turn;
- a 16 GB card: `gpt-oss-20b-32k` and `qwen3.8-27b-q3-32k` were
  measured on a 32 GB card;
- an internal bridge that forwards: no recorded start met one, so the
  refusal of `up`, `agent`, and `ui` is untested, as is whether
  `llama-forward`, which `up` starts before llama, brings up the default
  network first on every host ([Rootless
  Podman](privacy.md#rootless-podman) names the per-host check);
- the `llama` hosts entry of an `--egress all` or `--cloud all` session
  ([Networks](privacy.md#networks)) while the model server is down;
- an `--egress all` session reaching host services through
  `host.containers.internal` on rootless Podman;
- judgments through the session proxy's judge relay (the agent check
  asks its `/health`); `web_search` through `search-providers` and
  oh-my-pi's fetch tool through the proxy;
- the effort pi sends on gpt-oss, whose profiles do not declare pi's
  seeded `xhigh`;
- oh-my-pi's language-server, subagent, and MCP features;
- pi's project trust: that `defaultProjectTrust: ask` keeps a project's
  `.pi/` resources from loading until the prompt is accepted;
- the dashboard services over weeks (the 90-day retention, Grafana's
  growth on its tmpfs);
- a cloud answer through pi's interactive model picker or a pi-web
  session, a paid provider, and the reported cost: every
  recorded cloud answer came from a scripted prompt on a free model;
- the [router
  observations](../CONTRIBUTING.md#router-behavior-the-wrapper-relies-on)
  on the pinned build, beyond the profile swaps and the requests with a
  model that `smoke` and `bench` make; and on any build: readiness,
  `POST /tokenize` without a model, a `/metrics` request loading a
  profile, and the profile-file rules;
- a reverse proxy in front of the loopback ports;
- the loop guard's thresholds and the `bash` time limit of `guard` in
  real sessions, the `mcp` feature with a server, and `roles` on a live
  cloud provider;
- pi-web on Docker Engine;
- `display view` on Docker Engine, and stopped with Ctrl-C at a
  terminal (the runs sent SIGTERM);
- the `igpu` feature on Docker Engine, beside `odin`, on an AMD GPU
  other than the Radeon 610M, with a render node that only its group may
  open (the measured one is open to everyone), and on a host with
  several AMD render nodes, which a start refuses;
- the stats page's `autoload=false` requests against the running model
  server: that a profile switched away from stays unloaded while the
  live panel samples;
- advice from the judge in a real session;
- the judge service beside a profile that leaves it no room: a request
  for such a profile while the judge runs;
- a `--memory` session with `hindsight` and a route out on Docker
  Engine;
- the memory server over real sessions: what it extracts, and its
  requests competing with the session for a one-slot profile;
- answer quality, refusals included: what three bits cost the 27B on
  agent work, and plain pi against the `coding` bundle on the same
  tasks.

## Hosts

**The GPU host** is Linux x86-64 with an NVIDIA GeForce RTX 5090 (32 GB),
96 GB of system memory, rootless Podman with `crun`, and no Node.js.
**The virtual machine** is Arch Linux with no GPU, 32 GB of RAM,
rootless Podman with `crun`, Docker Engine, and Node.js. Unless a
procedure or Status cell names others, a run used the default settings
of its tree's `.env.example`, `LLM_FEATURES` included
(`coding,refs,metrics` in the runs of 2026-11-29).

## Procedure

### Static gate and CPU integration check

[Contributing](../CONTRIBUTING.md#tests) gives the commands and when to
run them. Neither check establishes GPU behavior or answer quality.

### NVIDIA host baseline

On the NVIDIA host under test, with the pins under test in `pins.env`:

```bash
bash bin/tokencrate doctor
bash bin/tokencrate up --weights qwen3.8-27b-ud-q4-k-xl
bash bin/tokencrate status
bash bin/tokencrate smoke
bash bin/tokencrate bench --profiles qwen3.8-27b-q4-mtp-2x128k,qwen3.8-27b-q4-mtp-160k
```

Then `smoke --profile` and `bench --profiles` for every other shipped profile
the host can load, and these hands-on checks:

- In the built-in chat UI, send a message to the default profile and
  confirm the answer and its reasoning block; select another profile and
  confirm the swap in `status`.
- Confirm in `nvidia-smi` that llama-server holds GPU memory and that the
  bench report's generation speed rounds to the estimate in the
  [profile table](models.md#included-profiles).
- With `GIT_AUTHOR_NAME` and `GIT_AUTHOR_EMAIL` set in `.env`, ask
  `bash bin/tokencrate agent pi --dir <project>` for a one-line change
  in a small project, and confirm the file changes and a commit
  succeeds.
- Run `bash bin/tokencrate smoke --agent pi` for each `--features` selection
  you ship or use, `bash bin/tokencrate smoke --agent pi --ui pi-web`, and
  `bash bin/tokencrate smoke --agent omp`.
- Run `down` and `up`, and confirm the agent sessions under
  `LLM_AGENTS_DIR/pi/` are still present.

Repeat with `CONTAINER_ENGINE=docker` when the Docker path changed.

### AMD device check

On a host with an AMD GPU, with `LLM_DEVICE=amd` and
`LLM_DEFAULT_PROFILE=gpt-oss-20b-igpu-32k` (an integrated GPU) or a
profile that fits the card:

```bash
bash bin/tokencrate doctor
bash bin/tokencrate up
bash bin/tokencrate smoke
bash bin/tokencrate bench --profiles gpt-oss-20b-igpu-32k --long
```

`doctor` names the AMD GPU, the backend, and why; `smoke` passes; and
`mem_info_vram_used` and `mem_info_gtt_used` below
`/sys/class/drm/renderD<N>/device/` show the model's memory. Then the
judge service on `amd` beside the model server on `nvidia`, where the
agent check reports that the judge service answers:

```bash
export LLM_DEVICE=nvidia LLM_JUDGE_SERVER=true LLM_JUDGE_DEVICE=amd
bash bin/tokencrate doctor
bash bin/tokencrate up
bash bin/tokencrate smoke --agent pi --features coding,guard,judge
```

For ROCm on a GPU of `ROCM_GFX_TARGETS`, run the first commands with
`LLM_AMD_BACKEND=rocm`. On any other GPU `doctor` fails with `the ROCm
image is not built for gfx…`; build the image from the
`LLAMA_CPP_ROCM_*` pins instead, start its `llama-server` without a
device on the judge's weights, and confirm that it logs `no
ROCm-capable device is detected` and that `/health` answers
`{"status":"ok"}`, which it does only after the model has loaded on the
CPU:

```bash
podman build -f services/llama/Dockerfile -t tokencrate/llama:<LLAMA_CPP_ROCM_TAG> \
  --build-arg LLAMA_CPP_TAG=<LLAMA_CPP_ROCM_TAG> --build-arg LLAMA_CPP_DIGEST=<LLAMA_CPP_ROCM_DIGEST> .
podman run --rm -d --name rocm-cpu -v <LLM_WEIGHTS_DIR>:/models:ro -p 127.0.0.1:4299:8080 \
  --entrypoint /app/llama-server tokencrate/llama:<LLAMA_CPP_ROCM_TAG> \
  --host 0.0.0.0 --port 8080 -c 4096 -m /models/ggml-org/Kev-4B-GGUF/Kev-4B-Q4_K_M.gguf
podman logs rocm-cpu
curl -s http://127.0.0.1:4299/health
podman stop rocm-cpu
```

### Agent home check

Run on both engines after a change to the agent volumes in
`compose.yaml`, the entrypoint, or a UI launcher:

```bash
python3 tests/integration.py -k home_lifecycle
```

This runs the pi, oh-my-pi, and pi-web home checks, with the
integration setup and `down` around them. They verify the home tmpfs
ownership, that nothing outside the retained directories enters or
outlives the home, and that a transcript saved in one container reopens
in a peer and after stop/start and recreation. They run with networking
disabled and no model, so they do not test the production network,
forwarder, or model.

### Cross-project containment check

Run on both engines after a change to the Compose networks, the
forwarder, or the agent check. Create a scratch project `<project-a>`
below the home directory; `smoke --agent` uses a scratch project of its
own as the other project. Copy `tests/fixtures/weights/ci-small.toml`
into `config/weights/` and `tests/fixtures/profiles/ci-small.toml`
into `config/profiles/`, and set `LLM_DEFAULT_PROFILE=ci-small` (and
`LLM_DEVICE=cpu` without a GPU); with shipped weights loaded instead,
skip these fixture steps and pass `--profile <id>` to every `ui` and
`smoke --agent` command below.

1. `bash bin/tokencrate up --weights ci-small`, then
   `bash bin/tokencrate ui pi-web --publish 47000 --dir <project-a>`.
2. `bash bin/tokencrate smoke --agent pi --publish 47001`: the UI
   container and its forwarder unreachable by name and address, the
   UI's port forwarder unreachable, and port 47001 reached from the
   host on `127.0.0.1` alone; on Docker, no gateway address on the
   agents network.
3. `bash bin/tokencrate smoke --agent pi --egress all`: a default
   route, and every UI peer still unreachable.
4. `bash bin/tokencrate ui pi-web --egress all --dir <project-a>`, then
   both checks again: the egress check reports name resolution as
   `[info]`, every UI address and forwarder stay `not reachable`, and the
   check without `--egress` reports 0 failures.
5. `bash bin/tokencrate ui stop`, `bash bin/tokencrate down`, and remove
   the fixture copies.

### Independent-client check

`tests/integration.py` takes over the configured Compose project, so
inspect existing containers first and run it from an isolated checkout
with its own Compose project and free host ports, on each engine:

```bash
python3 tests/integration.py -k concurrent_clients
```

It checks three live clients on one router and model process,
containment from both terminal agents with and without egress, the
forwarder's `Host` and `Origin` checks, and pi-web's transcript and
sidebar state across a stop and restart.

For browser and terminal-screen acceptance, follow the [three-client
workflow](agents.md#use-three-clients-with-one-model) with separate
conversations: confirm the effective profile in each client, and record
the assistant responses and the router and model-process identities
before and after.

### Cloud check

Run after a change to the keys file handling, the session container, or
the UI launchers. Create a scratch project `<project-a>` below the home
directory and write `local/cloud-keys.env` with one placeholder key
(`ANTHROPIC_API_KEY=sk-ant-placeholder-not-a-key`), then:

1. `bash bin/tokencrate agent pi --cloud all --dir <project-a> -- --list-models anthropic`:
   the two warnings of `--cloud`, the provider's bundled catalogue, and
   no key value in the output; with `--egress all` instead, no Anthropic
   model.
2. `bash bin/tokencrate agent pi --cloud all --dir <project-a>` with no
   keys file, a directory at its path, or the file below the project,
   `bash bin/tokencrate agent pi --cloud --dir <project-a>`, and
   `bash bin/tokencrate agent omp --cloud all --dir <project-a>`: a
   one-sentence refusal each, before the pre-flight.
3. `bash bin/tokencrate ui pi-web --cloud all --dir <project-a>`, then
   inspect the UI container with the engine: the keys file mounted
   read-only, `TOKENCRATE_CLOUD=1`, addresses on the `default` and `ui`
   networks, and no key value in the document.
   `bash bin/tokencrate smoke --agent pi --egress all` reports name
   resolution as `[info]`, every UI address and forwarder as
   `not reachable`, and 0 failures.
4. With a real key for a provider that offers a free model, one prompt
   through `bash bin/tokencrate agent pi --cloud all --dir <project-a>`;
   afterwards, search the agent homes under `LLM_AGENTS_DIR` for the key
   value and find nothing.
5. `bash bin/tokencrate ui stop`, `bash bin/tokencrate down`, and remove
   the keys file.

### Cloud-only check

Run after a change to what [`LLM_MODEL_SERVER=false`](agents.md#without-a-local-model)
refuses or starts, with it set and the keys file of the cloud check,
after `bash bin/tokencrate down`:

1. `bash bin/tokencrate doctor`: the GPU and port checks skipped, and
   0 failures.
2. Each command [CLI reference](cli.md) lists as refused, and `agent pi`
   and `ui pi-web` without `--cloud`: a refusal, and no container.
3. `bash bin/tokencrate ui pi-web --cloud all --dir <project-a>`, then
   `smoke --agent pi` and `smoke --agent pi --egress all`: 0 failures
   and every UI address `not reachable`; `ui stop`.
4. `bash bin/tokencrate agent pi --cloud all --dir <project-a> -- --list-models`:
   the keyed provider's models and no `tokencrate` profile.

### Filtered egress check

Run on each engine after a change to the session proxy or its image,
the allowlists, the Compose networks, the port forwarder, or the agent
check, after `up` and with no pi-web UI running; on Docker Engine with
`CONTAINER_ENGINE=docker`:

```bash
bash bin/tokencrate smoke --agent pi --egress npm --publish 47001
bash bin/tokencrate smoke --agent pi --egress report
bash bin/tokencrate smoke --agent pi --no-peers
python3 tests/egress_filter.py
```

Each `smoke --agent` reports 0 failures. `tests/egress_filter.py`
starts a filtered and a `report` browser UI and a filtered terminal
session, runs the containment check in every placement of
[Networks](privacy.md#networks), probes them, and prints `PASS`,
`FAIL`, `SKIP`, or `MANUAL` per check with a table at the end; it exits
with status 1 when a check failed, and its docstring lists the checks.
Its `CLOUD` check sends one real prompt through the provider's
allowlist when `LLM_CLOUD_KEYS_FILE` exists. `--dns-log` adds the check
that a denied, an unlisted, and a literal name cause no DNS query, while
an allowed name that does not exist is looked up and refused with
`403`, and the check that a listed name whose IPv6 address is a public
IPv4 address inside `64:ff9b::/96` (as DNS64 answers) is served, and
one with 10.0.0.1 inside it refused; `--cloud-dummy` runs `CLOUD` with
an invalid key, expecting the provider's `401`. It removes what it
started.

### Dashboard and stats check

Run after a change to the dashboard services, the exporter, or the `stats`
modules, with `LLM_DASHBOARD=true` (and `LLM_DEVICE=nvidia` on the NVIDIA
host):

1. `bash bin/tokencrate up`, then `status`: it lists the dashboard
   services' containers.
2. In Grafana at the address `up` printed: the dashboard renders, an
   anonymous `POST /api/dashboards/db` answers 403, and a foreign `Host`
   is redirected to `127.0.0.1`.
3. After `smoke` and `bench`, Grafana's query API returns
   `llamacpp:prompt_tokens_total` and, with the GPU exporter,
   `DCGM_FI_DEV_FB_USED_BYTES`.
4. `bash bin/tokencrate stats --serve` during an agent turn: the live
   panel fills, and `/live` answers 403 for a foreign `Host`.
5. `bash bin/tokencrate down` also removes the dashboard services'
   containers and networks.

### Record a run

A run keeps its logs, reports, and transcripts in a directory of its own
outside the repository, named by purpose and UTC time. Afterwards:

- Put the run's date in the [Status](#status) table for each procedure
  that passed, with the engine or driver version when it changed; a
  procedure the run failed or did not repeat keeps its old date.
- Change a generation estimate in the [profile
  table](models.md#included-profiles) when the run's speed rounds to
  another value.
- Remove the [known gaps](#known-gaps) the run closed and add the ones
  it opened.
- Put each finding on the page that owns it: a recurring failure on
  [Troubleshooting](troubleshooting.md), a measurement that explains a
  setting on that setting's page, a choice in the [settled
  decisions](../CONTRIBUTING.md#settled-decisions).
