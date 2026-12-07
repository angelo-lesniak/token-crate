<h1 align="center">
  <img src="docs/assets/brand/tokencrate-banner.svg" width="640" alt="TokenCrate">
</h1>

Coding agents in containers, assembled from small pinned manifests.

TokenCrate runs the pi coding agent in a Docker or Podman container on
x86-64 Linux, on a model that llama.cpp serves on your GPU, on cloud
models, or both. Each part of a session is a TOML file: the model it
runs, the skills it loads, and the tools in its image. The shipped ones
are in `config/`; your own skills, skill sets, features, and stacks go
below `local/`, which Git ignores.

<p align="center">
  <img src="docs/assets/concepts.svg" width="640" alt="TokenCrate's concepts in two lanes that meet in one agent session. Agent lane: a pinned skill source provides skills, skill sets group skills, and a stack combines features, skill sets, and single skills. Model lane: pinned weights are run by one or more profiles, the session's local model; --cloud adds cloud models. The session is pi in a container on one project, started with agent pi --stack and --profile.">
</p>

| Concept | What it is | Commands |
| --- | --- | --- |
| Weights | One GGUF model file, pinned to a Hugging Face commit with SHA-256 checksums | `weights draft` writes one for a Hugging Face file, `weights fetch` downloads it |
| Profile | How llama.cpp runs weights: context, slots, KV cache, and the GPU memory it needs | `profiles list`, `--profile` |
| Skill source | The skills of one Git repository, pinned at a commit with a tree digest per skill; your own skills form the source `local` | `skills list`, `skills fetch` |
| Skill set | Skills for one use case | `skill-sets list`, `--skill-sets` |
| Feature | Toolchains, language servers, and pi extensions built into the agent image, with a note that tells the agent what it has | `features list`, `--features` |
| Stack | The features, skill sets, and skills for one kind of project | `stacks list`, `--stack` |

A private stack is a few lines:

```toml
# local/stacks/vue-app.toml
schema = 1
description = "A Vue app, tested in real browsers"
features = ["coding", "refs", "metrics", "web", "browser"]
skills = ["skill-crate/ux-design", "pocock/tdd"]
```

`bash bin/tokencrate agent pi --stack vue-app --dir ~/src/my-app` then
builds an image with TypeScript, the Vue tools, and Playwright's
browsers, and loads the skills at their pinned commits. [Write a
feature](docs/features.md#write-a-feature) adds a toolchain the same
way; a feature's manifest runs as root during the image build, with the
build's network access.

The shipped manifests cover .NET, TypeScript and Vue, Odin, Godot,
Playwright with Chromium, Firefox, and WebKit, and a virtual display on
which the agent runs and captures windows, with stacks for web, Odin,
and Godot games. The default profile runs Qwen3.8-27B with vision in two
128K slots on a 32 GB card ([Models and profiles](docs/models.md)),
and the `roles` feature runs a project larger than one context with
subagents, each on the model you name ([Long projects](docs/projects.md)).

The agent sees one project directory, its root filesystem is read-only,
and it has no route to the internet unless the session asks for one with
`--egress` or `--cloud`, always through a proxy of its own: to the hosts
of the allowlists it names, or with `report` to every public host,
logged. On cloud models alone, every session has a route out, at least
to your provider ([Privacy and containment](docs/privacy.md)). The
container protects the host while the session runs; what the agent
leaves in the project, `.git` included, is untrusted code that can run on your host later ([Keep the
agent in its own clone](docs/agents.md#keep-the-agent-in-its-own-clone)).

## Start here

Install these host tools:

- Bash, Git, and Python 3.11 or newer (the standard library is enough);
- [Docker Engine](https://docs.docker.com/engine/install/) 28 or newer
  with [Compose v2](https://docs.docker.com/compose/install/), or
  [rootless Podman](https://github.com/podman-container-tools/podman/blob/main/docs/tutorials/rootless_tutorial.md)
  6 or newer with `crun` and
  [podman-compose](https://github.com/containers/podman-compose), which
  `podman compose` must resolve to.

Clone the repository and create the settings file:

```bash
git clone https://github.com/angelo-lesniak/token-crate.git tokencrate
cd tokencrate
bash bin/tokencrate init
```

`init` creates the storage directories and the settings file `.env`; to
change a setting, copy its line from `.env.example` into `.env`. If both
engines are installed, TokenCrate uses Podman; `CONTAINER_ENGINE=docker`
selects Docker.

Both paths below end by opening pi in a project: an existing directory
below your home directory or in `LLM_PROJECT_ROOTS`. The agent can read
and change every file in it, so the examples start it in a clone that
only the agent works in, such as `~/src/my-project-agent` from
`git clone ~/src/my-project ~/src/my-project-agent` ([Keep the agent in
its own clone](docs/agents.md#keep-the-agent-in-its-own-clone) says how
to review its work). The first agent start fetches the skills of
the default skill set from GitHub and builds the agent image, which
downloads a few hundred megabytes and takes several minutes.

- [Use cloud models only](#use-cloud-models-only): no GPU and no model
  download.
- [Run a local model](#run-a-local-model): an NVIDIA card with 32 GB, or
  16 to 24 GB with a smaller profile, and a download of about 25 GB.
- [Run fully orchestrated projects](#run-fully-orchestrated-projects):
  both of the above, with a cloud model that plans and reviews and the
  local model that writes the code.

### Use cloud models only

Turn off the local model server and create the cloud keys file from its
template:

```bash
echo LLM_MODEL_SERVER=false >> .env
cp cloud-keys.env.example local/cloud-keys.env
```

Set your provider's key in `local/cloud-keys.env`; the template lists
the variable each provider reads. A `--cloud` session sends the whole
conversation, the project files the agent reads included, to the
provider, and every process in it can read every key in the file:
start it only in a project you trust ([Cloud
providers](docs/agents.md#cloud-providers)). Replace `anthropic`
below with your provider's allowlist; `bash bin/tokencrate allowlists
list` prints them.

```bash
bash bin/tokencrate doctor
bash bin/tokencrate smoke --agent pi
bash bin/tokencrate agent pi --cloud anthropic --dir ~/src/my-project-agent
```

`doctor` must finish without a `[fail]` line; read any warnings. The
agent check must report no failures. pi starts on the default model of
the first provider with a key; `/model` picks another. [Without a local
model](docs/agents.md#without-a-local-model) lists what needs the local
model and is refused.

### Run a local model

Install the [NVIDIA Container
Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
with a driver whose major version is at least `CUDA_MIN_DRIVER_MAJOR` in
[`pins.env`](pins.env); `doctor` checks it. Generate the NVIDIA CDI
configuration, and regenerate it after every driver upgrade:

```bash
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
nvidia-ctk cdi list   # must list nvidia.com/gpu=all
```

The default profile needs 31 GiB of GPU memory, a 32 GB card. On a 16 or
24 GB card, set `LLM_DEFAULT_PROFILE=qwen3.8-27b-q3-32k` in `.env` and
pass `--weights qwen3.8-27b-ud-q3-k-xl` below; that profile is untested
on a card that small ([Known gaps](docs/validation.md#known-gaps)). Set
`LLM_WEIGHTS_DIR` to store weights on another disk.

Check the host, then download and start the model and test its API. The
default weights are 18.6 GB; with the llama.cpp server image, allow about
25 GB of disk and tens of minutes. `up --weights` prints the model's
license and starts the download without asking; stop it with Ctrl+C if
you do not accept the license:

```bash
bash bin/tokencrate doctor
bash bin/tokencrate up --weights qwen3.8-27b-ud-q4-k-xl
bash bin/tokencrate smoke
```

`doctor` must finish without a `[fail]` line; read any warnings. `up`
prints the address once the default profile is loaded. Every row of the
`smoke` table must say `pass`.

Open <http://127.0.0.1:4207/> for the built-in chat UI. If the chat UI
is all you need, stop here. Otherwise check that the agent container has
no route to the internet and open pi in a project:

```bash
bash bin/tokencrate smoke --agent pi
bash bin/tokencrate agent pi --dir ~/src/my-project-agent
```

The agent check must report no failures.

### Run fully orchestrated projects

With the local model running, create the cloud keys file and set a key
as [Use cloud models only](#use-cloud-models-only) shows, but leave
`LLM_MODEL_SERVER` on. For commits made in the container, set
`GIT_AUTHOR_NAME` and `GIT_AUTHOR_EMAIL` in `.env` ([Coding agents and
skills](docs/agents.md#what-the-container-can-and-cannot-do)). Then start
pi with a stack, here the one for browser games, in a new Git
repository. The stack's first start builds its own image, with
Playwright's browsers about 2 GB larger. `--cloud anthropic,web` reaches
your provider and, through the `web` feature's allowlist, the npm
registry:

```bash
git init ~/src/my-game-agent
bash bin/tokencrate agent pi --stack web-game --cloud anthropic,web --dir ~/src/my-game-agent
```

In the session, pick a cloud model with `/model`, then describe the
project:

```text
/project A browser snake game with a high-score table
```

The session runs on the cloud model and plans the project with you: it
asks one question at a time, each with its recommendation, writes the
plan to `work/` in the project, shows `work/PROJECT.md`, and starts after
your approval. It then delegates each task to a worker on the local
profile, whose two slots run two workers at once, and has a reviewer on
the cloud model check it. pi's footer shows the
progress, such as `work: 2 ready, 1 doing, 5/12 done`, and the models in
use. The provider receives the session's conversation and what the
session and the reviewer read ([What leaves the
machine](docs/privacy.md#what-leaves-the-machine)). [Long
projects](docs/projects.md) explains the files, a model per role, and
the questions the agent leaves in `work/BLOCKERS.md`.

### After the first session

Press Ctrl+C to leave pi; the session is kept per project. [Coding
agents and skills](docs/agents.md#what-the-container-can-and-cannot-do)
states what else the container can reach and which files it writes can
run on your host later.

`bash bin/tokencrate down` removes the containers and networks and keeps
models, sessions, and images. If a command fails, start with
[Troubleshooting](docs/troubleshooting.md).

## Choose what to do next

| Goal | Start here |
| --- | --- |
| Look up any command or flag | [CLI reference](docs/cli.md) |
| Fix a failing command or check | [Troubleshooting](docs/troubleshooting.md) |
| Measure tokens per second, or token usage across agent sessions | [`bench`](docs/cli.md#bench), [`stats`](docs/cli.md#stats) |
| Watch the model server over weeks in Grafana | [Dashboard](docs/configuration.md#dashboard) |
| Pick another profile, write one for another card, or add a GGUF model | [Models and profiles](docs/models.md) |
| Use a cloud model, a browser UI, skills, or network access | [Coding agents and skills](docs/agents.md) |
| Run a project larger than one context with subagents | [Long projects](docs/projects.md) |
| Choose or write a pi toolchain, stack, or browser UI | [Features](docs/features.md) |
| Understand what leaves the machine | [Privacy and containment](docs/privacy.md) |
| Change a setting, a storage path, or a port, or update pins | [Configuration](docs/configuration.md) |
| See what is validated, or validate a change | [Validation](docs/validation.md) |
| Contribute a change | [Contributing](CONTRIBUTING.md) |
| See what TokenCrate protects against, or report a security problem | [Security policy](SECURITY.md) |

## Scope and support

TokenCrate does not run in native Windows containers or on macOS or
ARM64. Hosts with SELinux in enforcing mode are not supported yet: the
container mounts carry no SELinux labels, so `doctor` fails on such a
host and `up` refuses to start. Instead of the NVIDIA GPU, the model
services can use an AMD GPU, through Vulkan or ROCm, or the CPU
([Devices](docs/configuration.md#devices)).
It uses one inference server, llama.cpp's `llama-server`, and runs
agents only in containers. If you want a desktop application with a
model catalogue, or a server for several users, other projects are
simpler. A computer that several people use is not supported
([Threat model](SECURITY.md#threat-model)).
[Validation](docs/validation.md#status) records the environments and
devices checked.

## Privacy

The privacy defaults do not make an unreviewed skill or model safe.
Before mounting a sensitive project, read [Privacy and
containment](docs/privacy.md) for what leaves the machine and the limits
of each default.

## License

TokenCrate is available under the [MIT License](LICENSE). Upstream
software in the images, model weights, and skills have their own
licenses; review [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) before
redistributing images.

TokenCrate is an unofficial community project. It is not affiliated with the
llama.cpp, pi, Qwen, OpenAI, NVIDIA, Docker, or Podman projects.

## Other projects

<p align="center">
  <a href="https://github.com/angelo-lesniak/token-crate"><img src="docs/assets/brand/tokencrate-lockup.svg" width="180" alt="TokenCrate"></a>&nbsp;&nbsp;
  <a href="https://github.com/angelo-lesniak/skill-crate"><img src="docs/assets/brand/skillcrate-lockup.svg" width="180" alt="SkillCrate"></a>&nbsp;&nbsp;
  <a href="https://github.com/angelo-lesniak/latent-crate"><img src="docs/assets/brand/latentcrate-lockup.svg" width="180" alt="LatentCrate"></a>
</p>

- [SkillCrate](https://github.com/angelo-lesniak/skill-crate): Agent
  Skills for long projects, documentation, games, and interfaces, each
  built on recorded research; the default skill set `core` loads its
  orchestrating skill.
- [LatentCrate](https://github.com/angelo-lesniak/latent-crate): ComfyUI
  on your local GPU, in a container that does not break when a custom
  node updates.
