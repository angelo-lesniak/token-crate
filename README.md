<h1 align="center">
  <img src="docs/assets/brand/tokencrate-banner.svg" width="640" alt="TokenCrate">
</h1>

A local coding agent, kept away from the rest of your machine.

TokenCrate runs the coding agent pi in a Docker or Podman container on
x86-64 Linux, on a model that llama.cpp serves from your own graphics card.
One command downloads and starts the model, and one opens pi in a project.

- **The agent sees one project directory.** Its container has no network
  and reaches only the local model.
- **You open each way out yourself.** `--egress` lets one session reach the
  hosts you name, through a proxy that logs every request. `--cloud` adds a
  cloud model to one session, with your key for it.
- **What the agent writes is not checked.** The container protects your
  machine while the session runs, but code that the agent leaves in the
  project can run on your machine later. Give the agent a clone of its own,
  as the steps below show ([Keep the agent in its own
  clone](docs/agents.md#keep-the-agent-in-its-own-clone)).

## What your machine needs

| Your graphics card | What you get | Start with |
| --- | --- | --- |
| NVIDIA, 32 GB | Qwen3.8-27B with vision and two conversations at once, 128K tokens each: an agent beside its subagents or the chat page | [Run a local model](#run-a-local-model) |
| NVIDIA, 24 GB | gpt-oss-20b with two conversations of 128K tokens: fast chat; an agent on it misses more of a long conversation than on Qwen | [Run a local model](#run-a-local-model), with the names for your card |
| NVIDIA, 16 GB | Qwen3.8-27B in 3 bits with 32K tokens: chat and short tasks; larger agent tasks [advance slowly](docs/troubleshooting.md#pi-compacts-after-almost-every-tool-call-on-a-32k-profile) | [Run a local model](#run-a-local-model), with the names for your card |
| None of these | pi on cloud models, in the same container; no model download | [Use cloud models only](#use-cloud-models-only) |

The profiles for 24 GB and 16 GB have only been measured on a 32 GB card.
AMD graphics cards and the CPU can serve the model too
([Devices](docs/configuration.md#devices)). Hosts with SELinux in enforcing
mode, the default on Fedora and RHEL, are untested, and the containers run
[without its protection](SECURITY.md#the-container-shares-the-hosts-kernel)
there.

## Start here

Install Bash, Git, Python 3.11 or newer, and one container engine:

- rootless
  [Podman](https://github.com/podman-container-tools/podman/blob/main/docs/tutorials/rootless_tutorial.md)
  6 or newer with `crun` (recommended), or
- [Docker Engine](https://docs.docker.com/engine/install/) 29 or newer, for
  a distribution with an older Podman, such as Ubuntu 24.04 or Debian 13.
  Docker's daemon runs as root, so an escape from a container does more harm
  than on rootless Podman. TokenCrate supports Docker and tests it in CI
  without a GPU; it has never been tested with an NVIDIA GPU.

Then get TokenCrate and create its settings file `.env`:

```bash
git clone https://github.com/angelo-lesniak/token-crate.git tokencrate
cd tokencrate
bash bin/tokencrate init
```

If both engines are installed, TokenCrate uses Podman; to use Docker, run
`echo CONTAINER_ENGINE=docker >> .env`.

### Run a local model

1. Install the [NVIDIA Container
   Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
   and let containers use the card. Repeat the first command after every
   driver upgrade:

   ```bash
   sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
   nvidia-ctk cdi list   # must list nvidia.com/gpu=all
   ```

2. On a 24 GB or 16 GB card only, select the profile for it, and use its
   weights in step 3:

   | Card | Command | Weights |
   | --- | --- | --- |
   | 24 GB | `echo LLM_DEFAULT_PROFILE=gpt-oss-20b-2x128k >> .env` | `gpt-oss-20b-mxfp4` (12.1 GB) |
   | 16 GB | `echo LLM_DEFAULT_PROFILE=qwen3.8-27b-q3-32k >> .env` | `qwen3.8-27b-ud-q3-k-xl` (13.1 GB) |

3. Check the machine, then download and start the model. The default
   weights are 18.6 GB. With the server's image, allow 25 GB of disk and
   tens of minutes. To keep the weights on another disk, set
   `LLM_WEIGHTS_DIR=/path` in `.env` first. `up` prints the model's license
   and downloads without asking: stop it with Ctrl-C if you do not accept
   the license.

   ```bash
   bash bin/tokencrate doctor
   bash bin/tokencrate up --weights qwen3.8-27b-ud-q4-k-xl   # smaller card: the weights of step 2
   bash bin/tokencrate smoke
   ```

   `doctor` must print no `[fail]` line, `up` ends with `TokenCrate is
   ready`, and every row of the `smoke` table must say `pass`. A chat page
   for the model is now at <http://127.0.0.1:4207/>; if that is all you need,
   stop here.

4. Give the agent a clone of your project and open pi in it. The project
   must lie below your home directory. The first start fetches a skill from
   GitHub and builds the agent's image, which downloads a few hundred
   megabytes and takes several minutes:

   ```bash
   git clone ~/src/my-project ~/src/my-project-agent
   bash bin/tokencrate smoke --agent pi   # proves that the container has no network
   bash bin/tokencrate agent pi --dir ~/src/my-project-agent
   ```

   `smoke --agent` must report 0 failures. Continue with [After the first
   session](#after-the-first-session).

### Use cloud models only

The provider receives the conversation and every file the agent reads, and
every process in the session can read your key. Use `--cloud` only in a
project you trust ([Cloud providers](docs/agents.md#cloud-providers)).

1. Turn off the local model server and create the file for your keys:

   ```bash
   echo LLM_MODEL_SERVER=false >> .env
   cp cloud-keys.env.example local/cloud-keys.env
   chmod 600 local/cloud-keys.env
   ```

2. In `local/cloud-keys.env`, remove the `# ` before your provider's variable
   and fill in the key.

3. Give the agent a clone of your project and open pi in it. The first start
   fetches a skill from GitHub and builds the agent's image, which downloads
   a few hundred megabytes and takes several minutes. Replace `anthropic`
   with your provider; `bash bin/tokencrate allowlists list` prints the
   names:

   ```bash
   git clone ~/src/my-project ~/src/my-project-agent
   bash bin/tokencrate doctor
   bash bin/tokencrate smoke --agent pi --egress anthropic
   bash bin/tokencrate agent pi --cloud anthropic --dir ~/src/my-project-agent
   ```

   `doctor` must print no `[fail]` line, and `smoke --agent` must report 0
   failures.

`/model` in pi picks another model. Some commands need the local model and
are refused ([Without a local model](docs/agents.md#without-a-local-model)).

### Run fully orchestrated projects

A cloud model plans the project and reviews the work, and your local model
writes the code. The provider receives the whole conversation, and the code
that the reviewer reads. With the local model running:

1. Create the keys file as [Use cloud models only](#use-cloud-models-only)
   shows, but leave `LLM_MODEL_SERVER` on.
2. For commits made in the container, set `GIT_AUTHOR_NAME` and
   `GIT_AUTHOR_EMAIL` in `.env`.
3. Open pi with a stack, a ready selection of tools and skills, here the one
   for browser games. Its first start builds another image, about 2 GB
   larger. `--cloud anthropic,web` reaches your provider and the npm
   registry:

   ```bash
   git init ~/src/my-game-agent
   bash bin/tokencrate agent pi --stack web-game --cloud anthropic,web --dir ~/src/my-game-agent
   ```

4. Pick a cloud model with `/model`, then describe the project:

   ```text
   /project A browser snake game with a high-score table
   ```

pi asks you questions, shows its plan, and starts after your approval. [Long
projects](docs/projects.md) says how to follow the work, choose a model per
role, and answer the agent's questions.

### After the first session

Leave pi with Ctrl-D, or with Ctrl-C pressed twice quickly. The conversation
is saved per project; reopen it with the options you started it with:

```bash
bash bin/tokencrate agent pi --dir ~/src/my-project-agent -- --continue   # the last one
bash bin/tokencrate agent pi --dir ~/src/my-project-agent -- --resume     # pick one from a list
```

Bring the agent's work into your own copy with `git fetch`, and run no Git
command or editor in the agent's clone ([Keep the agent in its own
clone](docs/agents.md#keep-the-agent-in-its-own-clone) says why and how).

`bash bin/tokencrate down` stops everything and keeps models, conversations,
and images; `up` starts the model again, also after a reboot. If a command
fails, start with [Troubleshooting](docs/troubleshooting.md).

## How a session is put together

Each part of a session is a small file: which model it runs, which skills it
loads, and which tools its image contains. The shipped files are in
`config/`; your own go below `local/`, which Git ignores.

<p align="center">
  <img src="docs/assets/concepts.svg" width="640" alt="TokenCrate's concepts in two lanes that meet in one agent session. Agent lane: a pinned skill source provides skills, skill sets group skills, and a stack combines features, skill sets, and single skills. Model lane: pinned weights are run by one or more profiles, the session's local model; --cloud adds cloud models. The session is pi in a container on one project, started with agent pi --stack and --profile.">
</p>

| Part | What it is | Commands |
| --- | --- | --- |
| Weights | One model, pinned to a Hugging Face commit and its checksums | `weights list`, `weights fetch` |
| Profile | How llama.cpp runs weights: the context, how many conversations at once, and the GPU memory it needs | `profiles list`, `--profile` |
| Feature | Tools built into the agent's image, such as a language toolchain, browsers, or a virtual display | `features list`, `--features` |
| Skill source | The skills of one Git repository, pinned at a commit | `skills list`, `--skills` |
| Skill set | Skills for one use case | `skill-sets list`, `--skill-sets` |
| Stack | The features and skills for one kind of project | `stacks list`, `--stack` |

The shipped features cover .NET, TypeScript and Vue, Odin, Godot, and
browser tests; [Stacks](docs/features.md#stacks) lists the stacks and shows
how to write your own.

## Choose what to do next

| Goal | Start here |
| --- | --- |
| Look up any command or flag | [CLI reference](docs/cli.md) |
| Fix a failing command or check | [Troubleshooting](docs/troubleshooting.md) |
| Measure speed, or see token usage and GPU memory over time | [`bench`](docs/cli.md#bench), [`stats`](docs/cli.md#stats) |
| Pick another profile, write one for another card, or add a GGUF model | [Models and profiles](docs/models.md) |
| Use pi in the browser | [Browser UIs](docs/agents.md#browser-uis) |
| Give a session network access, a Git token, a cloud model, or skills | [Coding agents and skills](docs/agents.md) |
| Run a project larger than one context with subagents | [Long projects](docs/projects.md) |
| Add a language, browsers, or other tools to the agent's image | [Features](docs/features.md) |
| Understand what leaves the machine | [Privacy and containment](docs/privacy.md) |
| Change a setting, a storage path, or a port; update or remove TokenCrate | [Configuration](docs/configuration.md) |
| See what is validated, or validate a change | [Validation](docs/validation.md) |
| Contribute a change | [Contributing](CONTRIBUTING.md) |
| See what TokenCrate protects against, or report a security problem | [Security policy](SECURITY.md) |

## Scope and support

TokenCrate does not run in native Windows containers, on macOS, or on ARM64.
A computer that several people use is not supported ([Threat
model](SECURITY.md#threat-model)). If you want a desktop application with a
model catalogue, or a server for several users, other projects are simpler.
[Validation](docs/validation.md#status) records the machines and engines
checked.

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
