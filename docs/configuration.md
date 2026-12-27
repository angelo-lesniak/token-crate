# Configuration

`.env` holds the settings of one machine, and
[`.env.example`](../.env.example) is the reference for every setting and
its default.

## The `.env` file

`.env` is not committed to Git. `init` writes a `.env` that holds only a
comment; copy a line from `.env.example` into it to change a setting.

Precedence is the shell environment, then `.env`, then `.env.example`,
so a shell variable overrides `.env` for one command. [Pins](#pins)
cannot be overridden this way.

TokenCrate reads `KEY=VALUE` lines and uses each value literally: matching
quotes are removed and nothing is expanded. It refuses a value it cannot use
literally (an unquoted `$` or ` #`, or a leading `~`), a key set twice, and
an empty `LLM_*_DIR`, `LLM_CLOUD_KEYS_FILE`, or `LLM_GIT_TOKENS_FILE`; each
refusal names the key and the rule. A key that `.env.example` does not list
is reported as ignored at every start. The comma-separated lists
(`LLM_FEATURES`, `LLM_SKILL_SETS`, `LLM_SKILLS`, and the flags that replace
them) ignore spaces, empty entries, and repeats.

A storage directory must not be or contain the checkout, whose `.env`
would otherwise be mounted into every agent container. The container
engine must run on the same machine as the command: `CONTAINER_ENGINE`
(`podman` or `docker`) selects the client program, not its connection,
so select a local Docker context or Podman connection first.

## When a change takes effect

The model services are the model server and, with
`LLM_JUDGE_SERVER=true`, the [judge service](#judge-service).

| Setting | Takes effect at |
| --- | --- |
| `LLM_DEVICE`, `LLM_AMD_BACKEND`, `GPU_DEVICE`, `LLM_TMPFS_SIZE`, `LLM_PIDS_LIMIT`, `RESTART_POLICY`, `LLM_DASHBOARD` | The next `up`, which replaces the containers of the model services |
| `LLM_JUDGE_DEVICE` | The next `up` for the judge service; the next `agent`, `ui`, or `smoke --agent` start for how long the judge feature waits |
| `LLM_MODEL_SERVER` | The next command ([Without a local model](agents.md#without-a-local-model)); a running model server keeps running until `down` |
| `LLM_JUDGE_SERVER` | The next `up`; `up` with the service off leaves a running one in place, and `down` removes it |
| `COMPOSE_PROJECT_NAME` | The next command, which leaves the containers of the old name running on their ports; run `down` before changing it. Checkouts with one name on one engine replace and remove each other's containers |
| `LLM_PORT` | The next `up`, which keeps the loaded model; `status`, `smoke`, and `bench` use the new value at once, so run `up` first |
| `LLM_DEFAULT_PROFILE` | The next `up` for the profile loaded at start; the next command for the commands that use it without `--profile` |
| `LLM_FEATURES`, `LLM_SKILL_SETS`, `LLM_SKILLS`, `LLM_PROJECT_ROOTS`, `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `UMASK`, `LLM_AGENT_TMPFS_SIZE`, `LLM_AGENT_MEMORY_LIMIT`, the [agent settings files](agents.md#agent-configuration), and the [allowlists](privacy.md#allowlists) | The next `agent`, `ui`, or `smoke --agent` start; running sessions keep their values |
| `LLM_CLOUD_KEYS_FILE` and the file's contents | The next `agent --cloud` or `ui --cloud` start |
| `LLM_GIT_TOKENS_FILE` and the file's contents | The next `agent`, `ui`, or `smoke --agent` start with allowlists |
| `LLM_WEIGHTS_DIR`, `LLM_AGENTS_DIR`, `LLM_SKILLS_DIR`, `LLM_LOCAL_SKILLS_DIR`, `CONTAINER_ENGINE` | The next command; a running model server keeps its mounts until `up` replaces it. To change the engine, run `down` first |
| `HF_TOKEN` | The next `weights fetch`, `weights draft`, or `up --weights` |

## Devices

`LLM_DEVICE` sets the device of the model server, and `LLM_JUDGE_DEVICE` the
device of the [judge service](#judge-service). Each device runs the
llama.cpp image of its backend, all of one pinned build ([Pins](#pins)):

| Device | Backend | The container gets |
| --- | --- | --- |
| `nvidia` (default of `LLM_DEVICE`) | CUDA | The CDI device `GPU_DEVICE` |
| `amd` | Vulkan or ROCm, as `LLM_AMD_BACKEND` selects | The render node `/dev/dri/renderD*` of the host's AMD GPU, and with ROCm also `/dev/kfd` |
| `cpu` | CPU | No device |

With `LLM_AMD_BACKEND=auto` (the default), the backend is ROCm when your
user can open `/dev/kfd` and the GPU's gfx target is one the ROCm image is
built for (`ROCM_GFX_TARGETS` in
[`tokencrate/devices.py`](../tokencrate/devices.py)), else Vulkan. `doctor`
names the backend and why, and fails `LLM_AMD_BACKEND=rocm` for a gfx target
the image is not built for, such as the integrated Radeon 610M (gfx1036),
where the ROCm model load exits without an error message. Through Vulkan,
the 610M runs the Qwen3.8-27B Q4 weights in one 128K slot at about 2
tokens/s, too slow for agent work. The ROCm image is a 7.7 GB download and
takes about 21 GiB of disk; `LLM_AMD_BACKEND=vulkan` avoids it.

On `amd`, `up` refuses a host with no AMD render node, or with several.
For a node that not everyone may open, your user must be in its group
(usually `render`).

## Ports

Every port below listens on `127.0.0.1` only; [Privacy and
containment](privacy.md#ports-on-the-host) states what that exposes and what it
does not.

| Port | Serves | Changed by | Default |
| --- | --- | --- | --- |
| API | The model server's API and the built-in chat UI | `LLM_PORT` | `4207` |
| Browser UI | One browser UI | `--port` of [`ui <name>`](cli.md#ui), else the manifest's `host_port` | `4224` for `pi-web` |
| Published ports | Ports of one session or browser UI | `--publish` of [`agent`](cli.md#agent) and [`ui <name>`](cli.md#ui) | - |
| Stats page | `stats --serve`, a host process | `--port` of [`stats`](cli.md#stats) | `4210` |
| Display viewer | `display view`, a host process | `--port` of [`display view`](cli.md#display) | `4212` |

Inside a session, `llama:4201` is the model server, `judge:4202` the
judge service, and `127.0.0.1:3128` the session proxy ([What a session
reaches](privacy.md#what-a-session-reaches)).

## Built-in chat UI

[`config/llama/ui-config.json`](../config/llama/ui-config.json) sets the
defaults of the built-in chat UI on `LLM_PORT` for a browser's
first visit; a browser keeps the preferences it saved. `up` applies an
edited file by replacing the model server.

## Judge service

`LLM_JUDGE_SERVER=true` makes [`up`](cli.md#up) start the judge service,
which runs Nemotron-3.5-Decision-8B, a small model that answers the
checks of the `judge` feature. It runs on `LLM_JUDGE_DEVICE`
([Devices](#devices)), `cpu` by default, so that the card's memory goes
to the model's context. An agent run waits for the judge before it ends:
after a long run about 0.2 s on an RTX 5090, 25 s on a 16-core CPU, and
50 s on an integrated Radeon 610M, and twice that when no check passed
after the last edit. The feature skips a check that takes longer than 5 s
on `nvidia`, 120 s on `cpu`, or 180 s on `amd`, and stops asking after
three failed requests in a row.

`doctor` counts the judge's memory on its device: 7 GiB of the card on
`nvidia`, 7 GiB on `amd`, and 10 GiB of system memory on `cpu`. A judge on
`nvidia` needs a profile of 25 GiB or less on a 32 GB card ([Included
profiles](models.md#included-profiles)), so with the default profile,
`doctor` and `up` fail and name the remedies.

When the judge shares the model server's memory (the same GPU, both on
`cpu`, or `cpu` beside an integrated AMD GPU), `doctor` checks the room
beside the default profile only. `up` then refuses an empty
`LLM_DEFAULT_PROFILE` and, on the same GPU, loads the default in place of
another profile. Another profile can fail to load beside the judge: to
use a larger one, run `down`, then `up` with `LLM_JUDGE_DEVICE=cpu` or
`LLM_JUDGE_SERVER=false`.

## Metrics collector

With `LLM_DASHBOARD=true`, the model server's container also runs a
metrics collector, which records the numbers of the Now and History
bands of [`stats --serve`](cli.md#stats); with `LLM_MODEL_SERVER=false`,
the setting is refused. Every 5 seconds it asks the model server which
profile is loaded and reads that profile's token counters, busy seconds,
running and queued requests, and draft counters from `/metrics`; it
never loads a profile. On `nvidia` it also asks `nvidia-smi` in the
container for the first GPU's memory in use and installed and its power
draw. On `amd` and `cpu`, the history holds the model server's numbers
only.

Each sample is one line in `data/metrics/<YYYY-MM-DD>.csv` of its UTC
date; a day with a model loaded on `nvidia` writes about 2 MB. A
finished day is gzipped, and a day file more than 90 days old is
deleted. The module docstring of
[`collector.py`](../services/llama/collector.py) describes the columns.
[Metrics directory](privacy.md#metrics-directory) says where the
directory may lie and how the host reads it.

The collector reports a failure, such as a full disk or a directory it
cannot write, once in [`logs`](cli.md#logs), on a line that starts with
`tokencrate metrics collector:`.

## Storage layout

| Default path | Contents |
| --- | --- |
| `data/weights/<owner>/<repository>/<source>` | Model library (`LLM_WEIGHTS_DIR`); `<source>` is the manifest's path of the file |
| `data/weights/.../<file>.tokencrate-verified` | Verification stamp of a model file ([`weights`](cli.md#weights) says when it is trusted) |
| `data/agents/<agent>/<project>-<hash>/` | Saved state per agent and project; only the subdirectories listed below are mounted |
| `data/agents/pi/memory/` | The memory store of `agent pi --memory global`, shared by all projects |
| `data/agents/egress/<project>-<hash>/<session>.jsonl` | The request log of a filtered or `report` session's [session proxy](privacy.md#session-proxy); nothing removes it |
| `data/skills/<source>/<skill>/` | Fetched skills (`LLM_SKILLS_DIR`) |
| `data/metrics/<YYYY-MM-DD>.csv`, `.csv.gz` | The [metrics collector](#metrics-collector)'s samples, one file per UTC day; only the model server mounts the directory |
| `local/skills/<skill>/SKILL.md` | Private skills (`LLM_LOCAL_SKILLS_DIR`), read-only in agents |
| `local/features/<name>/`, `local/uis/<name>/`, `local/skill-sets/<set>.toml`, `local/stacks/<name>.toml`, `local/allowlists/<name>.toml` | Private [features, UIs, stacks](features.md), skill sets, and [allowlists](privacy.md#allowlists), beside the shipped ones in `config/` |
| `local/cloud-keys.env` | The cloud keys file (`LLM_CLOUD_KEYS_FILE`), mode `0600`; never mounted: a `--cloud` session gets a copy of its allowlists' lines ([Cloud providers](agents.md#cloud-providers)) |
| `local/git-tokens.env` | The Git tokens file (`LLM_GIT_TOKENS_FILE`), mode `0600`; never mounted: a session gets a copy of its hosts' lines ([Git over HTTPS](agents.md#git-over-https)) |
| `build/` | Generated: the prepared profiles, the agent images' build directories, and the files of running sessions, their key copies included (mode `0600`). Do not delete it while containers run, and never delete `build/locks/` alone ([CLI reference](cli.md) says why) |
| `reports/` | Smoke, bench, and stats reports |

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

| Agent | Saved subdirectories | Purpose |
| --- | --- | --- |
| pi, terminal and UI | `.pi/agent/sessions` | Transcripts, shared by terminal sessions and browser UIs; with the `roles` feature, also the child sessions and `subagent-artifacts/` |
| pi with `--memory project` | `.pi/agent/memory` | The project's memory store |
| pi in a browser UI | The UI's `state` directory: `.pi-web` | pi-web's sidebar state (pins, archive, project names) |

The home and the two directories above the transcript directory (`.pi` and
`.pi/agent`) are separate executable tmpfs mounts of 256 MiB each; `/tmp` is
limited by `LLM_AGENT_TMPFS_SIZE`. Everything else in the home disappears
when the container stops; save work in the project.

[Agent configuration](agents.md#agent-configuration) says what a
session can change for a later one through the saved directories.

Below `LLM_AGENTS_DIR`, a start refuses a symbolic link in the path of a
saved directory, because a session writes there. Deleting a per-project
directory removes its saved sessions, UI state, and memory store
permanently.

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
   need, then delete the storage directories, the cloud keys file and
   the Git tokens file that `.env` names, and the checkout.

Other projects can use the base images of `pins.env` and the CDI
specification `/etc/cdi/nvidia.yaml`; remove them only when nothing else
does.

## Pins

[`pins.env`](../pins.env) holds the tag and digest of every image, the
version of pi, the Playwright version of the `browser` feature, the Debian
Squid package of the session proxy, and `CUDA_MIN_DRIVER_MAJOR`, the minimum
NVIDIA driver major `doctor` enforces; [Add a
pin](../CONTRIBUTING.md#add-a-pin) gives the key and value rules. The
llama.cpp server has one image per backend of the [devices](#devices)
(`LLAMA_CPP_*_TAG`), all of one build; `up` builds only the images of the
devices in use.

Pins cannot be overridden: a build takes them from `pins.env` alone and
fails when one is missing. Each base image is pulled by tag and digest,
and the builds check that llama.cpp and Node report the versions their
tags name. pi's dependency tree is locked by its `npm-shrinkwrap.json`,
but images are still not bit-for-bit reproducible: distribution packages
change between rebuilds, and so does Debian's revision of Squid. An
image you have is not rebuilt for them.

[Upgrade a pin](../CONTRIBUTING.md#upgrade-a-pin) is for a change to
`pins.env`; to get the current pins, update the checkout.

## Update the checkout

1. Run `git pull`, then `bash bin/tokencrate init`, which creates missing
   directories and keeps `.env`. When the pull brought changes,
   `git diff ORIG_HEAD -- pins.env .env.example config/skill-sources`
   shows whether a pin, a default, or a skill pin moved.
2. Copy any setting you want to override from `.env.example` into
   `.env`.
3. When a skill pin moved, run `skills fetch` for that source to apply
   the changed pins and remove obsolete skills; until then, a start
   warns about each selected skill that is not at its pin.
4. Run `down`, then `up`, which rebuilds each image whose inputs
   changed. Its warning about a weights file that is not the pinned
   version says how to update it; the download is as large as the file,
   and the one you have keeps working until then.
