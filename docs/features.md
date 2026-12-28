# Features

A feature adds toolchains, language servers, debug adapters, or
extensions to the pi image through a reviewed manifest. Nothing is
installed at runtime: the first start of a selection builds its image and
downloads its toolchains. A browser UI is built into the image the same way
([UIs](#uis)).

`LLM_FEATURES` selects the features for `agent pi` and `ui`; `--features`
or a [stack](#stacks) overrides it for one launch. A selected feature also
selects the features it requires and the skills it names, which `features
list` shows in brackets.

## Shipped features

`features list` prints what each feature installs. What decides a
selection:

| Feature | Select it for |
| --- | --- |
| `coding` | Code intelligence ([coding](#coding)), `/plan`, and `/advisor` |
| `refs` | The references an `rg` or `grep` for a name misses, such as calls through renamed imports, added to its result ([refs](#refs)) |
| `roles` | Subagents (a scout, a worker, a reviewer, and an area orchestrator) and the state of a long project in `work/`, started with `/project` ([Long projects](projects.md)) |
| `guard` | Holds on destructive commands, masked credentials, a warning to the model when it repeats a failing call, and a ten-minute limit on a `bash` call that sets no timeout; also in `roles` children |
| `judge` | Advice from the judge service (`LLM_JUDGE_SERVER=true`) on unverified work, repeated failures, and edits off the task |
| `todo` | A todo list for multi-step work, shown above the editor |
| `memory` | Notes the model keeps in its system prompt ([Memory](agents.md#memory-between-sessions)) |
| `search` | Web search and page extracts, which need `--egress search` for the search providers, plus each page's host for an extract |
| `mcp` | pi's MCP client ([MCP servers](agents.md#mcp-servers)) |
| `debug` | A `debug` tool over the debug adapters of `dotnet` or `odin`, so select one of them too |
| `dotnet` | .NET; NuGet restores from a read-only cache warmed with four project templates, and other packages need `--egress dotnet`, an explicit source, and a writable `NUGET_PACKAGES` |
| `web` | TypeScript and Vue; `npm install` needs `--egress web` |
| `browser` | Checking web pages in Chromium, Firefox, and WebKit with `playwright-cli` and its skill, and end-to-end tests with `@playwright/test` ([browser](#browser)) |
| `metrics` | The [`stats`](cli.md#stats) Timings table; it adds no tool; also in `roles` children |
| `odin` | Odin with SDL2, raylib, and Vulkan; without `display`, SDL uses its dummy drivers and windowed programs cannot run |
| `display` | Running windowed programs on a virtual display with software OpenGL and Vulkan, and capturing, driving, and comparing their windows with `tokencrate-display` ([display](#display)) |
| `godot` | Godot 4 games: running scenes on the virtual display of `display`, which it selects, capturing exact frames with Movie Maker, and exporting for the web ([godot](#godot)) |
| `igpu` | Rendering on the host's AMD integrated GPU instead of the CPU: Vulkan on the virtual display of `display`, which it selects, and Chromium's WebGL and WebGPU; a start refuses on a host without an AMD GPU ([igpu](#igpu)) |

`browser` adds about 2.1 GB to the image, `display` 550 MB (320 MB
beside `odin`), and `godot` 170 MB beside `display`.

Every tool schema is sent with every request, so select a feature only
for projects that need it: `roles`, `memory`, `todo`, and `search` each
add about 5 KB to a request, and `guard` about 3 KB.

`guard` and `judge` show what they did in pi's footer and in pi-web's
bottom bar, such as `guard: 2 reminders, 1 steer`.

The judge is an 8B model with gaps: it can let a run end when the exit
status of its last check hid a failure, as a pipe does, and can take
different attempts at one failing test for a repeated strategy.

### browser

The `browser` feature installs Playwright's own builds of Chromium,
Firefox, and WebKit. The container is their sandbox: Chromium runs
without its own, Firefox keeps its seccomp filter but not its namespace
sandbox, and Playwright's WebKit build has none. WebKit approximates
Safari; it is not Safari.

- A headed browser runs under `xvfb-run`: put the whole `playwright-cli`
  session in one `xvfb-run -a bash -c '...'` call. WebGL in Firefox and
  pointer lock in WebKit need a headed browser. WebGPU works in Chromium
  only.
- `playwright test` runs a project's specs against the feature's
  `@playwright/test` without an install. A project that installs another
  Playwright version needs that version's browser builds, which the image
  lacks.
- On a host with many CPUs, run `playwright test --workers=2`: one worker
  per CPU in several engines can pass the container's process limit and
  crash pages.

### coding

pi-lens checks every file that pi edits or writes, without a tool call:
the edit's result lists the errors in that file, and the next request
lists the errors the edit causes in at most five files that import it.
The list is incomplete: on a 46-file TypeScript project, a signature change
that broke 14 calls in 10 files reported 5 of them, so a task should still
name the project's own check, such as `tsc --noEmit`.

### display

`tokencrate-display run -- <command>` starts a program on a virtual
display of its own and returns once a window shows;
`tokencrate-display --help` lists the commands that capture a window,
press keys in it, and compare it with an approved PNG. The model sees a
capture only with a profile that loads a [projector](models.md#vision);
with any other profile, `compare` is the check. Compare a fixed frame,
such as one the program saves at a set frame number: two captures of an
animation differ.

OpenGL and Vulkan render on the CPU ([`igpu`](#igpu) moves Vulkan to the
integrated GPU), which is enough for a simple 2D game: on 12 cores of a
Ryzen 9 7950X, 5,000 alpha-blended circles take about 25 ms a frame.
[`display view`](cli.md#display) shows the display to a VNC viewer on the
host.

### godot

Godot draws only in a window, so a scene runs under `tokencrate-display
run`; with `--headless`, it renders nothing. Godot's Movie Maker saves
every frame at a fixed time step, however long a frame takes on the CPU.
Keep the frames in the project, because `/tmp` is small, and check that
they exist: Godot exits with status 0 after a movie it could not write.

Set `renderer/rendering_method="gl_compatibility"` in `project.godot`
unless the project needs Vulkan: on the CPU, Forward+ compiles its shaders
for about 10 s in each new container.

Only the non-threaded web export is installed; it needs an export preset in
the project, such as a copy of `/opt/godot/export_presets.cfg` from the
container. To play the export in your browser, start the session with
`--publish 8060` and let the agent serve it with `godot-serve out`.

### igpu

The `igpu` feature passes the render node of the host's AMD GPU,
`/dev/dri/renderD*`, into the agent container, and no other device. Vulkan
then runs on the integrated GPU, and with [`browser`](#browser) also
Chromium's WebGL and WebGPU. OpenGL stays on the CPU: the driver that
moves it leaves windows blank in captures. [What the container can and
cannot do](agents.md#what-the-container-can-and-cannot-do) says what the
node exposes.

On a Radeon 610M, a Godot Forward+ frame of a 1280x720 3D scene takes
about 2 ms of GPU time, against about 7 ms on the CPU. Frames differ
slightly between the two, so approve reference images again after you add
the feature.

### refs

When the model searches for one plain or whole-word name with `rg` or
`grep`, the `refs` feature adds up to 20 references to the result that the
search cannot match, such as calls through a renamed import. In
Qwen3.8-27B sessions on a 46-file TypeScript rename, 14 of 15 with `refs`
listed every caller, against 10 of 15 without it.

The references come from the language servers of `web`, `dotnet`, and
`odin`, so without one of them the feature does nothing.
[`search.js`](../config/features/refs/refs/search.js) gives the rules for a
search it covers.

## Stacks

A stack names the features, skill sets, and skills for one kind of
project, and `--stack <name>` stands for the `--features`, `--skill-sets`,
and `--skills` values it lists. It replaces `LLM_FEATURES`,
`LLM_SKILL_SETS`, and `LLM_SKILLS`.

| Stack | Adds | Select it for |
| --- | --- | --- |
| `web-game` | `web`, `browser` | A browser game in TypeScript, checked in Playwright's Chromium, Firefox, and WebKit |
| `odin-game` | `odin`, `display`, `debug` | A native Odin game, run, captured, and debugged on a virtual display |
| `godot-game` | `godot`, `display`, `browser` | A Godot game, captured frame by frame on a virtual display, exported for the web, and checked in Playwright's Chromium, Firefox, and WebKit |

Each also selects `coding`, `refs`, `metrics`, `roles`, `guard` and the
`game-dev` skill set.

```bash
bash bin/tokencrate ui pi-web --stack web-game --dir ~/src/my-game
```

A private stack is `local/stacks/<name>.toml`, with at least one feature
and one skill set or skill:

```toml
schema = 1
description = "A browser game in TypeScript, tested in real browsers"
features = ["coding", "refs", "metrics", "guard", "roles", "web", "browser"]
skill_sets = ["game-dev"]
```

## Write a feature

Create a directory containing `feature.toml` under `config/features/<name>/`
for a shipped feature, or `local/features/<name>/` for a private one, which
is not committed but is part of the build context. The directory name is
the feature name. A start refuses an invalid manifest and names the reason.

A manifest runs as root during the image build, with the build's network
access. Its `env` and `into` keys can affect any image path; the manifest
format is not a sandbox. Review extensions at their pinned versions before
adding them.

```toml
schema = 1
description = "Shell and Python linters"
apt = ["shellcheck", "pyflakes3"]
note = "Run `shellcheck` after editing a shell script and `pyflakes3` after editing Python."
```

Build and check the feature, replacing `<name>` with its directory name:

```bash
bash bin/tokencrate smoke --agent pi --features <name>
```

[CONTRIBUTING.md](../CONTRIBUTING.md#add-a-feature) says what a shipped
feature needs beyond that. Manifest keys:

| Key | Meaning |
| --- | --- |
| `schema` | Required; `1` |
| `description` | Required; one line, which `features list` prints |
| `env` | Variables set in the image; `PATH` is appended to the image's `PATH`, so a feature's tools never shadow `node`, `pi`, or `git` |
| `apt` | Debian packages from the base image's release at build time, without per-package pins |
| `asset` | Release assets, each with `url`, `sha256` or `sha512`, and an absolute `into`; a `.tar.gz`, `.tgz`, `.zip`, or `.tpz` (Godot's zip) is extracted into `into` (`strip`, for a tarball only, drops leading path components; `members`, for a zip only, extracts only the listed paths), any other file is installed at `into` with `mode` (default `0644`) |
| `npm` | Installs the feature directory's `package.json` and `package-lock.json` with `npm ci --ignore-scripts` and `npm audit signatures`; `omit_peer = true` for pi extensions, whose peers pi provides |
| `build` | Lines of one Bash script, run with `errexit` and `pipefail` in the feature directory after its files are copied into the image; it installs the feature's own files and Git checkouts (see the `debug` feature) |
| `check` | Lines of one Bash script that `smoke --agent` runs as the container user without a route out of its own, in `$CHECK_DIR`; the last line it prints is the report line. Every shipped feature needs the key, an empty list when nothing can be probed |
| `pi_packages` | Directories below the feature directory that pi loads as packages |
| `pi_lens` | Merged into pi-lens's configuration, for example a language server under `lsp.servers` |
| `brings` | What the feature puts in the container, in a few words, for the tools note that pi loads as global context |
| `note` | Lines for the tools note, after the `brings` list. Write them as triggers with the exact command, such as "After editing .vue files, run `vue-tsc --noEmit`." |
| `requires` | Features that selecting this one selects too, and in turn what they require |
| `skills` | Skills that load with the feature, each `<source>/<skill>`, as a skill set names them ([Skills](agents.md#skills)) |
| `pids_limit` | The process limit of the agent container, from 512 (the default) to 32768; a start uses the highest value of the selection |
| `render_node` | `"amd"`, the only value: the agent container gets the host's AMD render node ([igpu](#igpu)); no manifest can pass another vendor's GPU or any other device |
| `egress` | [Allowlists](privacy.md#allowlists) a start reaches when its `--egress` or `--cloud` value names the feature, for the hosts the feature's tools call; selecting the feature adds none |

The whole directory is copied to `/opt/tokencrate/features/<name>` in the
image: keep only required files there, and never credentials such as a
private `.npmrc`.

## UIs

A UI is a program that `ui <name>` builds into the pi image with the
selected features and runs instead of pi's terminal interface. The only
shipped UI is `pi-web` ([Browser UIs](agents.md#browser-uis)).

A UI is a directory containing `ui.toml` under `config/uis/<name>/`, or
`local/uis/<name>/` for a private one. The manifest takes the keys of [Write
a feature](#write-a-feature) except `requires`, `skills`, `brings`, and
`egress`, and a required `[ui]` table; the image holds the directory at
`/opt/tokencrate/uis/<name>`.

| Key | Meaning |
| --- | --- |
| `command` | A program name on the image's `PATH`, installed by a `build` line, that the entrypoint runs instead of `pi`. It must stay in the foreground and listen on the port below, on the loopback or on all interfaces |
| `port` | The container port it listens on, which TokenCrate publishes on `127.0.0.1` |
| `state` | One directory below the agent home, such as `.pi-web`, that holds the UI's own state and persists per project |
| `path` (optional) | The path of the address `ui` prints, default `/`; `{project}` stands for the URL-encoded project directory |
| `host_port` (optional) | The host port, unless `--port` names another; a UI without it needs `--port` |
