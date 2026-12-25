# Validation

This page lists the validation procedures, when each last passed, and
what no run covers. A date applies only to the versions and environment
of its run; after a change a procedure covers, repeat it before relying
on the date.

## Status

| Procedure | GPU host, rootless Podman | Virtual machine, rootless Podman | Virtual machine, Docker Engine |
| --- | --- | --- | --- |
| [Static gate](#static-gate-and-cpu-integration-check) | not run (no Node.js) | 2026-12-08 in strict mode | does not apply |
| [CPU integration check](#static-gate-and-cpu-integration-check) | 2026-11-09, `LLM_DEVICE=nvidia` | 2026-12-08 | 2026-12-09, Engine 29.10.0 with Docker Compose 5.8.0 |
| [NVIDIA host baseline](#nvidia-host-baseline) | 2026-12-09 (driver 620.73.04, Podman 6.2.1): the scripted part with the `qwen3.8-27b-ud-q4-k-xl` weights beside the judge service on `cpu`; 2026-11-29 (Podman 6.1.4): the scripted part with the `qwen3.8-27b-ud-q4-k-xl`, `qwen3.8-27b-ud-q6-k-xl`, and `gpt-oss-20b-mxfp4` weights and the commit check; for every Qwen3.8-27B profile but `qwen3.8-27b-q3-32k`, an image request (refused by `qwen3.8-27b-q4-mtp-3x56k`) and `bench --long` with the GPU memory after each, also beside the judge service for the profiles sized for it, and a prompt that fills the default profile's slot; 2026-11-09 the built-in chat UI and the sessions across `down` and `up` | does not apply | does not apply |
| [AMD iGPU (Vulkan)](#amd-device-check) | 2026-11-27 on a Radeon 610M (gfx1036): `doctor`, `up`, `smoke`, and `bench --long` for `gpt-oss-20b-igpu-32k`, and the judge service on `amd` beside the Qwen3.8-27B Q4 weights in one 128K slot on `nvidia`; also those on the 610M, with MTP drafts accepted and a correct answer to an image request | does not apply | does not apply |
| [ROCm: build and start without a device](#amd-device-check) | 2026-11-27, with `doctor` and `up` refusing `LLM_AMD_BACKEND=rocm` on the Radeon 610M | does not apply (no room for the image) | does not apply |
| [Agent check](#nvidia-host-baseline) (`smoke --agent`) | 2026-12-09 offline, with `--egress npm --publish 47001` and with `--egress report`, and for `judge` (`kev-4b` on `cpu`) offline and with `--egress npm`; 2026-11-29 for every feature but `igpu`, the `godot-game` stack, the judge service on `cpu` and on `nvidia`, and `guard` with pi-web; in pi sessions, `coding,guard,judge` and orchestrated builds of a Godot game; 2026-11-27 for `igpu`, also on a Radeon 610M, and the `web-game` and `odin-game` stacks, and in pi sessions with the vision projector, `playwright-cli` in the three engines, a passing `@playwright/test` spec, an Odin and a Godot game built and their planted bugs fixed, and `display view` | 2026-12-08 offline (also with `--publish 47001`), with `--egress npm --publish 47001` and with `--egress report`, for `judge` (a stand-in model) offline and with `--egress npm`, and for each selection of `tests/integration.py`; 2026-11-22 for `coding,guard,judge,roles,todo` | 2026-12-09 offline (also with `--publish 47001`), with `--egress npm --publish 47001` and with `--egress report`, for `judge` (a stand-in model) offline and with `--egress npm`, and for each selection of `tests/integration.py` |
| [Agent home check](#agent-home-check) | 2026-11-23 | 2026-12-08 | 2026-12-09 |
| [Cross-project containment check](#cross-project-containment-check) | not run | 2026-12-08 | 2026-12-09 |
| [Independent-client check](#independent-client-check) | 2026-11-23 scripted; 2026-09-20 by hand | 2026-12-08 | 2026-12-09 |
| [Cloud check](#cloud-check) | not run | 2026-12-25 (Podman 6.2.0), steps 1 to 3 and 5; step 4 not run (no real key) | 2026-12-25, steps 1 to 3 and 5; step 4 not run (no real key) |
| [Cloud-only check](#cloud-only-check) | not run | 2026-12-08 | 2026-12-09 |
| [Filtered egress check](#filtered-egress-check) | 2026-12-09, without `--dns-log` and with `--cloud-dummy` | 2026-12-09, without `--dns-log` and without the `CLOUD` check (no keys file) | 2026-12-09, without `--dns-log` and without the `CLOUD` check (no keys file) |
| [Egress contract check](#egress-contract-check) | not run | 2026-12-25, Podman 6.2.1 in the `quay.io/podman/stable` image of the `integration (podman)` job | 2026-12-25 |
| [Stats check](#stats-check) | 2026-12-09 on `nvidia`: steps 1 and 3 without the `logs` and `400` checks, and step 7; steps 2 and 4 to 6 not run | 2026-12-09 on `cpu` | 2026-12-09 on `cpu` |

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
  CORS setting, and a machine on the LAN reaching a port forwarder's
  bridge address;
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
  network first on every host;
- `web_search` through `search-providers`;
- the effort pi sends on gpt-oss, whose profiles do not declare pi's
  seeded `xhigh`;
- pi's project trust: that `defaultProjectTrust: ask` keeps a project's
  `.pi/` resources from loading until the prompt is accepted;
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
- Git over HTTPS with a real token: a push or fetch with a fine-grained
  token, and a forge other than GitHub (the [egress contract
  check](#egress-contract-check) sends a dummy token, which GitHub
  refuses);
- the jobs of `.github/workflows/integration.yml` on GitHub's runners
  (the `integration (podman)` job ran only in its image under Docker
  Engine on the virtual machine);
- the loop guard's thresholds and the `bash` time limit of `guard` in
  real sessions, the `mcp` feature with a server, and `roles` on a live
  cloud provider;
- pi-web in a browser on Docker Engine (the runs drove it through its
  HTTP API);
- `display view` on Docker Engine, and stopped with Ctrl-C at a
  terminal (the runs sent SIGTERM);
- the `igpu` feature on Docker Engine, beside `odin`, on an AMD GPU
  other than the Radeon 610M, with a render node that only its group may
  open (the measured one is open to everyone), and on a host with
  several AMD render nodes, which a start refuses;
- the metrics collector's `autoload=false` requests against the running
  model server: that a profile switched away from stays unloaded while
  the collector samples;
- the metrics collector on `amd`;
- advice from the judge in a real session;
- the judge service beside a profile that leaves it no room: a request
  for such a profile while the judge runs;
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
  you ship or use, and `bash bin/tokencrate smoke --agent pi --ui pi-web`.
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

This runs the pi and pi-web home checks, with the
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
   session network.
3. `bash bin/tokencrate ui stop`, `bash bin/tokencrate down`, and remove
   the fixture copies.

### Independent-client check

`tests/integration.py` takes over the configured Compose project, so
inspect existing containers first and run it from an isolated checkout
with its own Compose project and free host ports, on each engine:

```bash
python3 tests/integration.py -k concurrent_clients
```

It checks two live clients, a terminal pi and pi-web, on one router
and model process, containment from a pi container with and without
egress, the forwarder's `Host` and `Origin` checks, and pi-web's
transcript and sidebar state across a stop and restart.

For browser and terminal-screen acceptance, follow [Use several
clients with one model](agents.md#use-several-clients-with-one-model)
with separate conversations: confirm the effective profile in each
client, and record the assistant responses and the router and
model-process identities before and after.

### Cloud check

Run after a change to the keys file handling, the session container, or
the UI launchers. Create a scratch project `<project-a>` below the home
directory and write `local/cloud-keys.env` with one placeholder key
(`ANTHROPIC_API_KEY=sk-ant-placeholder-not-a-key`), then:

1. `bash bin/tokencrate agent pi --cloud anthropic --dir <project-a> -- --list-models anthropic`:
   the warning of `--cloud`, which names the variables the session
   gets, the provider's bundled catalogue, and no key value in the
   output; with `--egress anthropic` instead, no Anthropic model.
2. `bash bin/tokencrate agent pi --cloud anthropic --dir <project-a>` with no
   keys file, a directory at its path, the file below the project, or
   the file with mode `0644`, and `bash bin/tokencrate agent pi --cloud
   --dir <project-a>`: a one-sentence refusal each, before the
   pre-flight.
3. `bash bin/tokencrate ui pi-web --cloud anthropic --dir <project-a>`, then
   inspect the UI container with the engine: the session's copy of the
   keys file mounted read-only, `TOKENCRATE_CLOUD=1`, addresses on the `ui` network and
   its session network, and no key value in the document.
   `bash bin/tokencrate smoke --agent pi` reports every UI address and
   forwarder as `not reachable`, and 0 failures.
4. With a real key for a provider that offers a free model, one prompt
   through `bash bin/tokencrate agent pi --cloud report --dir <project-a>`;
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
3. `bash bin/tokencrate ui pi-web --cloud report --dir <project-a>`, then
   `smoke --agent pi --egress anthropic`: 0 failures and every UI
   address `not reachable`; `ui stop`.
4. `bash bin/tokencrate agent pi --cloud report --dir <project-a> -- --list-models`:
   the keyed provider's models and no `tokencrate` profile.

### Filtered egress check

Run on each engine after a change to the session proxy or its image,
the allowlists, the Compose networks, the port forwarder, or the agent
check, after `up` and with no pi-web UI running; on Docker Engine with
`CONTAINER_ENGINE=docker`:

```bash
bash bin/tokencrate smoke --agent pi --egress npm --publish 47001
bash bin/tokencrate smoke --agent pi --egress report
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

### Engine contract check

Run on each engine after a change to the Compose files, a service's
hardening, or port publishing, after `up`, with no pi-web UI running and
host ports 47001, 47002, 47010, and 47011 free; on Docker Engine with
`CONTAINER_ENGINE=docker`:

```bash
python3 tests/engine_contract.py --judge --down --snapshot <file>
```

It runs the agent check offline, with `--egress npm --publish 47001`,
and with `--egress report`, starts pi-web offline and with `--egress npm
--publish 47002`, and with `--judge` starts the judge service and runs
the agent check of the `judge` feature. Every container of these starts
and of the running stack must have its service's hardening and publish
its ports on `127.0.0.1` alone; the script's docstring lists the
expectations. `--judge` needs the judge's weights (`kev-4b-q4-k-m`, or
a stand-in file at its path). `--down` ends with `down` and expects no
container or network of the project to be left. `--snapshot` writes
each start's containers and networks as the engine inspects them,
normalised so that two runs of one tree on one engine are equal:
compare a later tree's snapshot with `diff`. It prints `[ok]` or
`[fail]` per expectation, exits with status 1 when one failed, and
stops the UIs and removes the scratch projects it started; the judge
service runs until `down`.

### Egress contract check

Run on each engine after a change to the session proxy or its log,
[`allowlists learn`](cli.md#allowlists), the egress summary of the
[session proxy](privacy.md#session-proxy), or the handling of the [Git
tokens file](agents.md#git-over-https) (`tokencrate/keyfiles.py`,
`services/agents/entrypoint.sh`, `services/agents/git-credential.sh`);
on Docker Engine with `CONTAINER_ENGINE=docker`. The checks need the
network and no model server:

```bash
python3 tests/egress_learn.py
python3 tests/egress_summary.py
python3 tests/egress_git_token.py
```

- `tests/egress_learn.py`: the list that `allowlists learn` writes from
  a `report` session's log holds the two hosts the session reached and
  not the one it was refused, and a session on that list reaches the two
  and is refused the third and a host it never asked for.
- `tests/egress_summary.py`: when a `report` terminal session ends,
  standard error names the host it reached, the host it was refused,
  and its proxy log, and standard output holds none of that summary.
- `tests/egress_git_token.py`: a session with `--egress github` gets a
  copy of the `github.com` line of the Git tokens file alone, in its
  agent container and not its proxy; `git credential fill` answers
  `github.com` with the token and `gitlab.com` with nothing, the
  environment holds no `GIT_TOKEN_` variable, and `git ls-remote` sends
  the token, which GitHub refuses; a session with `--egress pypi` gets
  no copy.

Each prints `PASS` or `FAIL` with one line per expectation, exits with
status 1 when one failed, and removes what it started. They use dummy
keys and tokens and print no token.

### Stats check

Run after a change to the `stats` modules, the [metrics
collector](configuration.md#metrics-collector), or the session proxy's
log format, with `LLM_DASHBOARD=true`:

1. `bash bin/tokencrate up`: `data/metrics/` holds a file named for
   today's UTC date that grows by one line every 5 seconds, and
   `bash bin/tokencrate logs` shows no line that starts with
   `tokencrate metrics collector:`.
2. `bash bin/tokencrate stats --serve`, then open
   `http://127.0.0.1:4210/?range=15m` during an agent turn: the header
   names the loaded profile, the Now band shows speeds once a request
   finishes, and the History charts show the turn, on `nvidia` with GPU
   memory and power.
3. Query `/history`:

   ```bash
   curl -s 'http://127.0.0.1:4210/history?range=1h'                    # JSON of numbers and profile names
   curl -si 'http://127.0.0.1:4210/history?range=2h' | head -n 1       # 400
   curl -si -H 'Host: example.com' http://127.0.0.1:4210/ | head -n 1  # 403
   ```

4. Replace today's day file with a link to it:

   ```bash
   day=$(date -u +%F)
   mv "data/metrics/$day.csv" "/tmp/$day.csv" && ln -s "/tmp/$day.csv" "data/metrics/$day.csv"
   ```

   `/history?range=15m` answers no sample of today (`newest_t` before
   today or `null`), and within 10 seconds `logs` shows one
   `tokencrate metrics collector:` line that names the day file. Put
   the file back with `rm "data/metrics/$day.csv" && mv
   "/tmp/$day.csv" data/metrics/`.
5. `bash bin/tokencrate down`: 30 to 40 seconds after the last sample,
   the header reads **Model server stopped** and History keeps the
   samples; `up` brings the Now band's numbers back. Stop
   `stats --serve` with Ctrl-C: the open page reads **Stats page
   stopped**.
6. Set `LLM_DASHBOARD=false`, run `down` and `up`, and start
   `stats --serve` again: the header reads **Metrics collector off**.
7. After a session started with `--egress report`, the Usage band's
   Egress table has a row for it with the hosts it reached and its
   bytes sent and received.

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
