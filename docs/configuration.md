# Configuration

`.env` holds the settings of one machine, and
[`.env.example`](../.env.example) is the reference for every setting and
its default.

## The `.env` file

`.env` is not committed to Git. `init` writes a `.env` that holds only a
comment; copy a line from `.env.example` into it to change a setting.
The file must be owned by your user and readable by your user only
(mode `0600`); the wrapper refuses it otherwise and names the fix.

Precedence is the shell environment, then `.env`, then `.env.example`,
so a shell variable overrides `.env` for one command. [Pins](#pins)
cannot be overridden this way.

The wrapper reads `KEY=VALUE` lines and uses each value literally:
matching quotes are removed and nothing is expanded. It refuses a value
it cannot use literally (an unquoted `$` or ` #`, or a leading `~`), a
key set twice, and an empty `LLM_*_DIR` or `LLM_CLOUD_KEYS_FILE`; each
refusal names the key and the rule. A key that `.env.example` does not
list is reported as ignored at every start. The comma-separated lists
(`LLM_FEATURES`, `LLM_SKILL_SETS`, `LLM_SKILLS`, and the flags that
replace them) ignore spaces, empty entries, and repeats.

A storage directory must not be or contain the checkout, whose `.env`
would otherwise be mounted into every agent container. The container
engine must run on the same machine as the wrapper: `CONTAINER_ENGINE`
(`podman` or `docker`) selects the client program, not its connection,
so select a local Docker context or Podman connection first.

## When a change takes effect

| Setting | Takes effect at |
| --- | --- |
| `LLM_DEVICE`, `LLM_AMD_BACKEND`, `GPU_DEVICE`, `LLM_TMPFS_SIZE`, `LLM_PIDS_LIMIT`, `RESTART_POLICY` | The next `up`, which recreates the llama container |
| `LLM_JUDGE_DEVICE` | The next `up` for the judge service; the next `agent`, `ui`, or `smoke --agent` start for how long the judge feature waits |
| `LLM_MODEL_SERVER` | The next command ([Without a local model](agents.md#without-a-local-model)); a running llama service keeps running until `down` |
| `LLM_DASHBOARD`, `LLM_DASHBOARD_PORT`, `LLM_MEMORY_SERVER`, `LLM_JUDGE_SERVER` | The next `up`; `up` with a service off leaves a running one in place, and `down` removes it. `agent pi --memory` reads `LLM_MEMORY_SERVER` at its start |
| `COMPOSE_PROJECT_NAME` | The next command, which addresses a new project and leaves the old project's containers running on their ports; run `down` before changing it |
| `LLM_PORT` | The next `up`, which recreates `llama-forward` and, on Podman, the llama container, which loads the default profile again; `status`, `smoke`, and `bench` use the new value at once, so run `up` first |
| `LLM_DEFAULT_PROFILE` | The next `up` for the profile loaded at start; the next command for the commands that use it without `--profile` |
| `LLM_FEATURES`, `LLM_SKILL_SETS`, `LLM_SKILLS`, `LLM_PROJECT_ROOTS`, `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `UMASK`, `LLM_AGENT_TMPFS_SIZE`, the [agent settings files](agents.md#agent-configuration), and the [allowlists](privacy.md#allowlists) | The next `agent`, `ui`, or `smoke --agent` start; running sessions keep their values |
| `LLM_CLOUD_KEYS_FILE` and the file's contents | The next `agent --cloud` or `ui --cloud` start |
| `LLM_WEIGHTS_DIR`, `LLM_AGENTS_DIR`, `LLM_SKILLS_DIR`, `LLM_LOCAL_SKILLS_DIR`, `CONTAINER_ENGINE` | The next command; a running llama container keeps its mounts until `up` recreates it. Between `up` and `down`, a `CONTAINER_ENGINE` other than the one in `build/stack.json` is refused until `down` |
| `HF_TOKEN` | The next `weights fetch`, `weights draft`, or `up --weights` |

## Devices

`LLM_DEVICE` sets the device of the model server, and `LLM_JUDGE_DEVICE`
the device of the [judge service](#memory-server-and-judge-service).
Each device runs the llama.cpp image of its backend,
all of one pinned build ([Pins](#pins)):

| Device | Backend | The container gets |
| --- | --- | --- |
| `nvidia` (default of `LLM_DEVICE`) | CUDA | The CDI device `GPU_DEVICE` |
| `amd` | Vulkan or ROCm, as `LLM_AMD_BACKEND` selects | The render node `/dev/dri/renderD*` of the host's AMD GPU, and with ROCm also `/dev/kfd` |
| `cpu` | CPU | No device |

With `LLM_AMD_BACKEND=auto` (the default), the backend is ROCm when your
user can open `/dev/kfd` and the GPU's gfx target is one the ROCm image
is built for (`ROCM_GFX_TARGETS` in
[`tokencrate/devices.py`](../tokencrate/devices.py)), else Vulkan.
`doctor` names the backend and why, and fails `LLM_AMD_BACKEND=rocm`
for a gfx target the image is not built for, such as the integrated
Radeon 610M (gfx1036), where the ROCm model load exits without an error
message. Through Vulkan, the 610M runs the Qwen3.8-27B Q4 weights in
one 128K slot at about 2 tokens/s, too slow for agent work. The ROCm image is a 7.7 GB
download and takes about 21 GiB of disk; `LLM_AMD_BACKEND=vulkan`
avoids it.

On `amd`, `up` refuses a host with no AMD render node, or with several.
For a node that not everyone may open, your user must be in its group
(usually `render`): rootless Podman keeps your groups in the container,
and Docker adds the node's group. With ROCm on Docker, `/dev/kfd` must
belong to the same group as the render node when neither is open to
everyone.

## Ports

Every port below listens on `127.0.0.1` only; [Privacy and
containment](privacy.md#ports) states what that exposes and what it
does not.

| Port | Serves | Changed by | Default |
| --- | --- | --- | --- |
| API | The model server's API and the built-in chat UI | `LLM_PORT` | `4207` |
| Dashboard | Grafana, with `LLM_DASHBOARD=true` | `LLM_DASHBOARD_PORT`, which must differ from `LLM_PORT` | `4211` |
| Browser UI | One UI's forwarder | `--port` of [`ui <name>`](cli.md#ui), else the manifest's `host_port` | `4224` for `pi-web` |
| Published ports | Ports of one session or browser UI, through its port forwarder | `--publish` of [`agent`](cli.md#agent) and [`ui <name>`](cli.md#ui) | - |
| Stats page | `stats --serve`, a host process | `--port` of [`stats`](cli.md#stats) | `4210` |
| Display viewer | `display view`, a host process | `--port` of [`display view`](cli.md#display) | `4212` |

## Built-in chat UI

[`config/llama/ui-config.json`](../config/llama/ui-config.json) sets the
defaults of the built-in llama chat UI on `LLM_PORT` for a browser's
first visit; a browser keeps the preferences it saved. llama-server
reads the file at startup, so after editing it run `down`, then `up`;
[`down`](cli.md#down) also stops running agent and UI sessions.

## Dashboard

With `LLM_DASHBOARD=true`, [`up`](cli.md#up) starts the dashboard
services beside the model server: Grafana on `LLM_DASHBOARD_PORT`,
VictoriaMetrics, which keeps the samples under `data/dashboard/victoria/`
for 90 days, an exporter for the model server's counters, and, with
`LLM_DEVICE=nvidia`, NVIDIA's dcgm-exporter, without which the GPU panels
show no data. The exporter never loads a profile, and it is Grafana's
only way to the samples: a query gate that forwards the Prometheus read
paths and refuses everything else, writes and deletions included.

Grafana has no password: anyone on this host can read the dashboards and
query the samples as an anonymous viewer. Viewers cannot change
anything: the login form and basic authentication are off. A dashboard
is a JSON file under `config/dashboard/grafana/dashboards/`; after
editing or adding one, run `down`, then `up`. [Privacy and
containment](privacy.md#telemetry-switches) lists what TokenCrate
switches off in Grafana. Without the dashboard, the live panel of
[`stats --serve`](cli.md#stats) shows the same counters for the last ten
minutes.

## Memory server and judge service

`LLM_MEMORY_SERVER` and `LLM_JUDGE_SERVER` ([`.env.example`](../.env.example))
make [`up`](cli.md#up) start these services. The memory server takes
about 2 GB of RAM while idle and on Docker needs UID 1000, which
`doctor` checks. [Networks](privacy.md#networks) says which sessions
reach each service.

The judge service runs Kev-4B on `LLM_JUDGE_DEVICE` ([Devices](#devices)),
`cpu` by default, so that the card's memory goes to the model's
context. An agent run waits for the judge's answer before it ends: the
answer to whether a run may end takes about 0.3 s on an RTX 5090, 20 s
on the 16 cores of a Ryzen 9 7950X, and 60 s on a Radeon 610M. The judge feature waits up to 5 s for an answer on
`nvidia`, 60 s on `cpu`, and 180 s on `amd`, skips a check that takes
longer, and stops asking the judge after three failed requests in a
row. The model generates as fast with the judge on either device,
except during back-to-back judge requests on the card: ~100 instead of
~160 tokens/s on the Qwen3.8-27B Q4 weights in one 128K slot.

`doctor` counts the judge's memory on its device: 4 GiB of the card on
`nvidia`, 5 GiB on `amd`, and 6 GiB of system memory on `cpu`
([what `vram_gib` is compared with](models.md#write-a-profile-for-another-card)).
A judge on `nvidia` needs a profile of 28 GiB or less on a 32 GB card
([Included profiles](models.md#included-profiles)); with the default
profile, `doctor` and `up` fail and name the remedies. When the judge
shares the model server's memory (the same GPU, both on `cpu`, or `cpu`
beside an integrated AMD GPU), `doctor` checks the room beside the
default profile only, so `up` with `LLM_JUDGE_SERVER=true` refuses an
empty `LLM_DEFAULT_PROFILE` and, on the same GPU, loads the default in
place of another profile ([`up`](cli.md#up)). A request for a profile
without room for the judge while the judge runs makes the router load
it beside the judge, where it is expected to fail. To use such a
profile, run `down`, then `up` with `LLM_JUDGE_DEVICE=cpu` or
`LLM_JUDGE_SERVER=false`.

## Storage layout

| Default path | Contents |
| --- | --- |
| `data/weights/<owner>/<repository>/<source>` | Model library (`LLM_WEIGHTS_DIR`); `<source>` is the manifest's path of the file |
| `data/weights/.../<file>.tokencrate-verified` | Verification stamp of a model file ([`weights`](cli.md#weights) says when it is trusted) |
| `data/agents/<agent>/<project>-<hash>/` | Retained state per agent and project; only the subdirectories listed below are mounted |
| `data/agents/pi/memory/` | The memory store of `agent pi --memory global`, shared by all projects |
| `data/agents/hindsight/` | The [memory server](#memory-server-and-judge-service)'s database |
| `data/agents/egress/<project>-<hash>/<session>.jsonl` | The request log of a filtered or `report` session's [session proxy](privacy.md#session-proxy); nothing removes it |
| `data/skills/<source>/<skill>/` | Fetched skills (`LLM_SKILLS_DIR`) |
| `local/skills/<skill>/SKILL.md` | Private skills (`LLM_LOCAL_SKILLS_DIR`), read-only in agents |
| `local/features/<name>/`, `local/uis/<name>/`, `local/skill-sets/<set>.toml`, `local/stacks/<name>.toml`, `local/allowlists/<name>.toml` | Private [features, UIs, stacks](features.md), skill sets, and [allowlists](privacy.md#allowlists), beside the shipped ones in `config/` |
| `local/cloud-keys.env` | The cloud keys file (`LLM_CLOUD_KEYS_FILE`); mounted only by `agent --cloud` and `ui --cloud` |
| `build/models.ini`, `build/agents/` | Generated router profiles, agent model lists, and one `build/agents/pi/<digest>/` directory per feature selection |
| `build/sessions/<session>/` | The rendered configuration of a running session proxy; removed with the session, and by `down` |
| `build/locks/` | Locks for the steps that start or stop containers; never delete them ([CLI reference](cli.md) says why) |
| `build/stack.json` | The engine and project of the running containers, written by `up` and removed by `down` |
| `reports/` | Smoke, bench, and stats reports |
| `data/dashboard/victoria/` | The [dashboard](#dashboard)'s samples |

`data/`, `local/`, `build/`, and `reports/` are ignored by Git. To keep
the model library on another disk, point `LLM_WEIGHTS_DIR` at it;
symbolic links below `LLM_WEIGHTS_DIR` are followed only when they stay
below that directory.

Neither a `build/agents/pi/<digest>/` directory nor its image is removed
automatically; deleting both for a selection you do not use is safe. A
directory whose `Dockerfile` is missing refuses the next start (`has no
Dockerfile; remove the directory and retry`).

The container home is tmpfs. These subdirectories of the per-project
host directory are bound read-write at the same relative paths below
`/home/agent`:

| Agent | Retained subdirectories | Purpose |
| --- | --- | --- |
| pi, terminal and UI | `.pi/agent/sessions` | Transcripts shared by terminal and browser sessions; with the `roles` feature, also the child sessions and `subagent-artifacts/` |
| pi with `--memory project` | `.pi/agent/memory` | The project's memory store |
| oh-my-pi | `.omp/agent/sessions`, `.omp/agent/blobs`, `.omp/agent/terminal-sessions`, `.omp/agent/custom-session-files` | Transcripts, their images, and the state of session selection |
| pi UI only | The UI's `state` directory: `.pi-web` | pi-web's sidebar state (pins, archive, project names) |

The home and the two directories above the transcript directory
(`.pi` and `.pi/agent`, or `.omp` and `.omp/agent`) are separate
executable tmpfs mounts of 256 MiB each; `/tmp` is limited by
`LLM_AGENT_TMPFS_SIZE`. Everything else in the home disappears when the
container stops; save work in the project.

[Agent configuration](agents.md#agent-configuration) says what a
session can change for a later one through the retained directories.

Below `LLM_AGENTS_DIR` the retained mount sources and their ancestors
must be real paths: the wrapper refuses a symbolic link there, because a
session writes its home. Each per-project directory is readable by your
user only. Deleting it removes its saved sessions, UI state, and
memory store permanently; the project's Hindsight bank stays on the
memory server.

## Remove TokenCrate

1. Run `bash bin/tokencrate down`.
2. Remove the images TokenCrate built, which Podman names
   `localhost/tokencrate/...` and Docker `tokencrate/...`:

   ```bash
   podman images --filter reference='localhost/tokencrate/*'   # list them on Podman
   docker images --filter reference='tokencrate/*'             # list them on Docker
   podman image rm <image> ...                                 # or docker image rm
   ```

3. Remove the build cache with `podman image prune` (after step 2, it
   removes the intermediate images of TokenCrate's builds) or
   `docker builder prune --all`. Both also remove what other projects
   left.
4. Copy any sessions under `LLM_AGENTS_DIR` and model files you still
   need, then delete the storage directories and the cloud keys file
   that `.env` names, and the checkout.

The base images `pins.env` pins and the CDI specification
`/etc/cdi/nvidia.yaml` from [Start here](../README.md#start-here)
can remain. Other projects can use them, so remove them only when nothing
else does.

## Pins

[`pins.env`](../pins.env) holds the tag and digest of every image, the
version of each agent, the Playwright version of the `browser` feature,
the Debian Squid package of the session proxy, and
`CUDA_MIN_DRIVER_MAJOR`, the minimum NVIDIA driver major `doctor`
enforces; [Add a
pin](../CONTRIBUTING.md#add-a-pin) gives the key and value rules. The
llama.cpp server has one image per backend of the [devices](#devices)
(`LLAMA_CPP_CUDA_TAG`, `LLAMA_CPP_VULKAN_TAG`, `LLAMA_CPP_ROCM_TAG`, and
`LLAMA_CPP_CPU_TAG`), and the wrapper refuses tags of different builds;
`up` builds only the images of the devices in use.

Pins cannot be overridden: the wrapper drops every pin key from the
shell environment and `.env`, and Compose reads `pins.env` itself,
refusing to build when a pin is missing. Each base image is pulled by
tag and digest, and the builds check that llama.cpp, Node, and Bun
report the versions their tags name. Images are still not bit-for-bit
reproducible: pi's dependency tree is locked by its
`npm-shrinkwrap.json`, but oh-my-pi's has no lockfile, and distribution
packages other than Squid change between rebuilds.

The `tokencrate/*` image tags carry the pins (the session proxy's only
`NODE_TAG`, because a tag cannot hold the `+` of a Debian version) and,
for pi, the `<digest>` of the feature selection, which pairs the image with its
`build/agents/pi/<digest>/` directory. Checkouts on one engine share the
images of equal pins and selections.

### Upgrade a pin

1. Find the new value and write it into `pins.env`:

   | Pin | How to find the value |
   | --- | --- |
   | `LLAMA_CPP_*_TAG`, `PI_VERSION`, `OMP_VERSION`, `NODE_TAG`, `BUN_TAG`, `VICTORIAMETRICS_TAG`, `GRAFANA_TAG`, `PLAYWRIGHT_VERSION`, and their `*_DIGEST` keys | [`pins check`](cli.md#pins) prints the eligible versions, release links, and `KEY=VALUE` lines to paste |
   | `SQUID_VERSION` | The `squid` version of the Debian release `NODE_TAG` names, from [Debian's package list](https://qa.debian.org/madison.php?package=squid); the session proxy's build fails once Debian's mirrors drop the pinned version |
   | Every other pin `pins check` prints as `no resolver`, and a new CUDA family or VictoriaMetrics/Grafana major | By hand: the image's repository is in its `image:` line in `compose.yaml` or its `FROM` line in the Dockerfile, and the `*_DIGEST` is the registry's manifest digest for the new tag, without `sha256:` |
   | The versions a feature or UI pins | Its manifest and lockfile ([Upgrade a feature](features.md#upgrade-a-feature)); `PLAYWRIGHT_VERSION` moves with the `browser` feature's |

   Update an image's tag and digest together; changing only the tag leaves
   the build on the old image. For llama.cpp, review the
   [release changes](https://github.com/ggml-org/llama.cpp/releases)
   between the two builds, and if the new build loads weights that
   wait behind the [build gate](models.md#build-gate), write the build
   number into their weights manifest. Copy `ROCM_DOCKER_ARCH` from
   llama.cpp's `.devops/rocm.Dockerfile` at the new build into
   `ROCM_GFX_TARGETS` in `tokencrate/devices.py`.
2. Run the checks for the changed pin:

   | Changed pin | Run |
   | --- | --- |
   | Every pin | `bash tests/static.sh` and `python3 tests/integration.py` |
   | `LLAMA_CPP_*_TAG` | The [NVIDIA host baseline](validation.md#nvidia-host-baseline); the [router observations](../CONTRIBUTING.md#router-behavior-the-wrapper-relies-on); for weights whose gate the new build opens, their profiles' fallback ladder with `smoke` and `bench`; one chat request on a vision profile with an `image_url` that names an address, which must answer with an error ([What leaves the machine](privacy.md#what-leaves-the-machine)) |
   | `PI_VERSION`, `OMP_VERSION`, `NODE_TAG`, `BUN_TAG` | An agent session with a small task, then `bash bin/tokencrate smoke --agent pi` (with each `--features` selection you use) and `bash bin/tokencrate smoke --agent omp`; for `NODE_TAG`, which also runs the UI forwarder, the dashboard's exporter, and the session proxy, also one `ui pi-web` launch, the [filtered egress check](validation.md#filtered-egress-check), and, if you use it, the dashboard |
   | `SQUID_VERSION` | The [filtered egress check](validation.md#filtered-egress-check) |
   | `VICTORIAMETRICS_TAG`, `GRAFANA_TAG`, `DCGM_EXPORTER_TAG` | `up` with `LLM_DASHBOARD=true`, then open Grafana |
   | `HINDSIGHT_TAG` | `up` with `LLM_MEMORY_SERVER=true`, then an `agent pi --features hindsight --memory project` session |
   | `PLAYWRIGHT_VERSION` | `bash bin/tokencrate smoke --agent pi --features browser` |

3. Record the run as [Validation](validation.md#record-a-run)
   describes.

## Update the checkout

1. Run `git pull`, then `bash bin/tokencrate init` to create missing
   directories while keeping `.env`. `git diff ORIG_HEAD -- pins.env
   .env.example config/skill-sources` shows whether a pin, a default, or
   a skill pin moved.
2. Copy any setting you want to override from `.env.example` into
   `.env`.
3. When a skill pin moved, run `skills fetch` for that source to apply
   the changed pins and remove obsolete skills; until then, a start
   warns about each selected skill that is not at its pin.
4. Run `down`, then `up` to apply the new configuration; `up` rebuilds
   the image when its inputs changed.
