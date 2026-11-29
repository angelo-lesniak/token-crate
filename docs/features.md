# Features

A feature adds toolchains, language servers, debug adapters, or
extensions to the pi image through a reviewed manifest. Features apply
to pi only; oh-my-pi keeps its built-in tools. The wrapper includes the
selected features in the image at the next pi start, and nothing is
installed at runtime. The first start of a selection builds its image
and downloads its toolchains; images for different selections coexist.
A browser UI is built into the image the same way and has its own
catalogue ([UIs](#uis)).

```bash
bash bin/tokencrate features list                   # the shipped and private features
bash bin/tokencrate agent pi --dir ~/src/my-project  # the features in LLM_FEATURES
```

`LLM_FEATURES` selects the features for `agent pi` and `ui`
([Configuration](configuration.md#when-a-change-takes-effect) says when
a change takes effect); `--features` or a [stack](#stacks) overrides it
for one launch ([`agent`](cli.md#agent)).
A selected feature also selects the features it requires and the skills
it names, which `features list` shows in brackets. The image holds each
selected feature once, after the features it requires and otherwise in
name order, so a selection builds one image however it is written.

## Shipped features

`features list` prints what each feature installs, and the manifests
hold the pinned versions. What decides a selection:

| Feature | Select it for |
| --- | --- |
| `coding` | Code intelligence ([coding](#coding)), `/plan`, and `/advisor` |
| `refs` | The references an `rg` or `grep` for a name misses, such as calls through renamed imports, added to its result ([refs](#refs)) |
| `roles` | Subagents (a scout, a worker, a reviewer, and an area orchestrator) and the state of a long project in `work/`, started with `/project` ([Long projects](agents.md#long-projects)); two children run in parallel on a profile with several slots; a child loads only these selected features: `guard`, `metrics`, `refs`, and the tools its role uses from `coding` (pi-lens), `search`, and `debug` |
| `guard` | Holds on destructive commands, masked credentials, a loop guard the model sees, and a ten-minute limit on a `bash` call that sets no timeout; also in `roles` children |
| `judge` | Advice from the judge service (`LLM_JUDGE_SERVER=true`) on unverified work, repeated failures, and edits off the task |
| `todo` | A todo list for multi-step work, shown above the editor |
| `memory` | Notes the model keeps in its system prompt, with no server ([Memory](agents.md#memory-between-sessions)) |
| `hindsight` | Memories the memory server (`LLM_MEMORY_SERVER=true`) extracts and recalls; extraction runs on the default profile's slot ([Memory](agents.md#memory-between-sessions)) |
| `search` | Web search and page extracts, which need `--egress` |
| `mcp` | pi's MCP client ([MCP servers](agents.md#mcp-servers)) |
| `debug` | A `debug` tool over the debug adapters of `dotnet` or `odin`, so select one of them too |
| `dotnet` | .NET; NuGet restores from a read-only cache warmed with four project templates, and other packages need `--egress`, an explicit source, and a writable `NUGET_PACKAGES` |
| `web` | TypeScript and Vue; `npm install` needs `--egress` |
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
add about 5 KB to a request, `guard` about 3 KB, and `hindsight` about
11 KB in a `--memory` session.

`guard` and `judge` show what they did in a status in pi's footer and
in pi-web's bottom bar, such as `guard: 2 reminders, 1 steer` or
`judge: 4 asked, 1 advised`. Each reminder, blocked call, steer, and
stopped run of the guard, and each question the judge answered with its
verdicts, is also a `loop-guard` or `judge` entry in the session file,
which the model never reads.

For one prompt, the judge sends a run back at most once, and steers it
each time its failed attempts repeat one strategy, at most once in ten
turns. The judge is a 4B model, and its advice has gaps: it sends a run
back when the run's last check failed, but lets a run end unchecked
when the run ran no check, only listed or copied files, or checked
before its last edit, and it does not call three refused edits of one
file a stall.

### browser

The `browser` feature runs Playwright's own builds of the three engines,
headless, or headed under `xvfb-run`. A headed session runs all its
`playwright-cli` commands, from `open` to `close`, in one `xvfb-run -a
bash -c` call, also beside `display`, not in a background
`tokencrate-display run`. The container is their sandbox: Chromium runs
without its own sandbox, Firefox keeps its seccomp filter but not its
namespace sandbox, and Playwright's WebKit build has none. WebGL renders
in Chromium and WebKit, and in Firefox only in a headed run; WebGPU
works only in Chromium, with the configuration file the feature's note
names. Chromium renders WebGL through ANGLE on Vulkan, which is lavapipe
on the CPU without [`igpu`](#igpu): on a Ryzen 9 7950X, about 140 fps
for eight shaded 1280x720 quads per frame, against about 30 on
Chromium's SwiftShader. A launch's own `--use-angle` overrides the
backend. Pointer lock in WebKit needs a headed run. WebKit approximates
Safari; it is not Safari. `playwright-cli` writes its snapshots, logs,
and screenshots below `/tmp/playwright-cli`, outside the project, and
prints their paths.

`playwright test` and `npx playwright test` run a project's specs
against the feature's `@playwright/test` without an install. A project
that installs another Playwright version needs that version's browser
builds, which the image lacks. A selection with `browser` raises the
container's process limit from 512 to 4096; on a host with many CPUs,
run `playwright test --workers=2`, because one worker per CPU in several
engines can still pass it and crash pages. Close idle `playwright-cli`
sessions with `playwright-cli close`: each open browser holds over a
hundred threads.

### coding

pi-lens checks every file that pi edits or writes, without a tool call:
the edit's result lists the errors in that file, and the next request
lists the errors the edit causes in at most five files that import it.
These importer errors reach the request, not the session file, so
[`transcripts`](cli.md#transcripts) does not show them. The list is
incomplete: on a 46-file TypeScript project, a signature change that
broke 14 calls in 10 files reported 5 of them, so a task should still
name the project's own check, such as `tsc --noEmit`.

### display

The `display` feature gives each `tokencrate-display run` its own Xvfb
display, 1920x1080 unless `--size` names another size; a window larger
than the screen is cropped, and `capture` warns about it. The display
listens on no file and no TCP port; programs reach it through an
abstract socket, which only processes in the same container can reach.
`run` starts the program in the background, outside the process group
of pi's bash call, with the first 16 MB of its output in a log below
`/tmp/tokencrate-display`, and returns once a window shows; with
`--wait` it returns when a program that ends by itself has ended. A run
lasts until its program exits or `tokencrate-display stop` ends every
run; a `--wait` run also ends when its `--timeout` runs out or its
`run` command is killed. `tokencrate-display --help` lists the
commands: `capture` saves a window as PNG, `key` holds each key for
50 ms (longer with `--hold`) so that a game reading keys once per frame
sees it, and `compare` counts the pixels that differ from an approved
PNG. With a profile that loads a [projector](models.md#vision), pi's
`read` tool shows the model a capture; with any other profile, pi says
it left the image out, and `compare` is the check.

OpenGL renders through Mesa's llvmpipe and Vulkan through lavapipe,
both on the CPU ([`igpu`](#igpu) moves Vulkan to the iGPU): on 12 cores
of a Ryzen 9 7950X, a simple 2D raylib scene in a 640x480 window takes
under 1 ms a frame, and 5,000 alpha-blended circles about 25 ms.
Compare a fixed frame, such as one the program saves at a set frame
number: two captures of an animation differ. ffmpeg records clips from the display that `run` prints
(`ffmpeg -f x11grab -i :<n>`) and splits recorded video into frames.

[`display view`](cli.md#display) shows a `run` display, such as a Godot
game's, to a VNC viewer on the host, view-only; a display of `xvfb-run`
is not shown.

### godot

The `godot` feature installs Godot's editor as `godot`, with the export
templates of the non-threaded web build only. Godot draws only in a
window, so run a scene under `tokencrate-display run`; with
`--headless`, Godot renders nothing and Movie Maker writes no frame.
Movie Maker renders at a fixed time step and saves every frame, however
long a frame takes on the CPU: with `--write-movie frames/f.png`, Godot
writes `frames/f00000000.png`, `frames/f00000001.png`, and so on, and
`frames/f.wav`, at 60 frames a second of game time unless
`--fixed-fps <n>` names another rate, and `--quit-after <n>` stops after
`n` frames. Keep the frames in the project: `/tmp` is a 1 GB tmpfs
(`LLM_AGENT_TMPFS_SIZE`) that caches and logs share, and `out/` holds
the web export. Check that the frames exist: Godot exits with status 0
after a movie it could not write, such as one into a directory without
write access. The frame size is the project's viewport size,
`display/window/size/viewport_width` and `viewport_height` in
`project.godot`, or `window_width_override` and `window_height_override`
in an `override.cfg` beside it; `--resolution` does not change it.

Godot resolves a relative movie or export path against the project
directory, and the `godot` command creates the directory of either path
before Godot starts. Pass `--rendering-method gl_compatibility`, or set
`renderer/rendering_method="gl_compatibility"` in `project.godot`,
unless the project needs Vulkan: on the CPU, Forward+ compiles its
shaders for about 10 s in each new container.

`godot --headless --export-release Web out/index.html` exports with the
preset named `Web` in the project's `export_presets.cfg`. For a project
without one, copy `/opt/godot/export_presets.cfg`, a minimal `Web`
preset that exports to `out/index.html`. The image holds only the
non-threaded templates, which Godot uses unless the preset sets
`variant/thread_support=true`.

A browser does not load the export from a `file://` URL. `godot-serve
out` serves the directory at `http://127.0.0.1:8060/` in the background
until `pkill -x godot-serve`; it reads each file at each request, so a
new export into the same directory needs no restart. `godot-serve`
resolves `out` against the working directory, and the export against
the project directory, so run both from the project directory. With
`browser` selected, as in the `godot-game` stack, open that address
with `playwright-cli`.

### igpu

The `igpu` feature passes the host's AMD render node, the
`/dev/dri/renderD*` whose PCI vendor in `/sys/class/drm` is `0x1002`,
into the agent container, and no other device. Mesa's RADV driver then
runs Vulkan on the integrated GPU. The feature sets
`MESA_VK_WSI_DEBUG=sw`, because Xvfb lacks the DRI3 extension through
which RADV would present a window. For one command,
`VK_DRIVER_FILES=/usr/share/vulkan/icd.d/lvp_icd.json` selects lavapipe
again.

OpenGL stays on llvmpipe. `GALLIUM_DRIVER=zink` runs a program's
OpenGL on RADV through Zink, but its windows reach Xvfb blank, so
`tokencrate-display capture` saves an empty frame; set it only for a
program that saves its own frames, such as Godot's Movie Maker, raylib's
`TakeScreenshot`, or a page that reads back its WebGL canvas.

A start refuses when the host has no AMD render node, has several, your
user cannot read and write it, or only group `root` may open it; the
group rules are those of a model service on `amd`
([Devices](configuration.md#devices)). [What the container can and
cannot do](agents.md#what-the-container-can-and-cannot-do) says what
the node exposes.

On a Radeon 610M (two RDNA 2 compute units), a Godot Forward+ frame of
a 1280x720 3D scene takes about 2 ms of GPU time against about 7 ms on
lavapipe, and Movie Maker then spends most of each frame encoding its
PNG. Against lavapipe's frames, its Forward+ frames differ in a few
pixels, which `tokencrate-display compare` passes; its Mobile frames
differ in up to 0.5 %, above the default `--max-percent` of 0.1, so
approve a Mobile frame again on the iGPU. With `GALLIUM_DRIVER=zink`,
Compatibility frames equal llvmpipe's. The image has no hardware video
encoder.

With [`browser`](#browser), Chromium renders WebGL on the iGPU (about
190 fps in the test of that section), and WebGPU only with
`playwright-cli open --browser=chromium
--config=/etc/playwright/igpu.json`; the file's flags are Chromium's, so
do not pass it to Firefox or WebKit. Such a WebGPU launch keeps
Chromium's GPU process, in which the first screenshot after a launch
failed in 2 of 30 runs. A project's `@playwright/test` configuration
takes the same `args` in a Chromium project's `launchOptions`. Firefox's
WebGL stays on llvmpipe unless Firefox starts with
`GALLIUM_DRIVER=zink`, in a headed run.

### refs

When the model runs `rg` or `grep` for one identifier, the `refs`
feature appends to the result, after a line that starts with `LSP:`, up
to 20 references that the language server finds on lines the search
cannot match, such as calls through a renamed import or a re-export, and
the count of the rest; a search that finds nothing gets them too. In
three runs of five Qwen3.8-27B sessions each on a 46-file TypeScript
rename with `coding` and `web`, 14 of the 15 sessions with `refs` listed
all 15 callers, against 10 of 15 without it, which ranged from one to
five of five between runs.

The feature handles only a search it can read exactly: one plain or
whole-word name, printing the matching lines, as the first search of a
command line, also after a `cd` and commands that only print or list,
and piped at most into `grep -v <word>`, `head`, or `cat`. A regex,
several patterns, an option that selects files or lines (`-i`, `-l`,
`-t`, `--include`, a `-g` glob without `!`), any other pipe, or a
command substitution keeps the plain result; the header of
[`search.js`](../config/features/refs/refs/search.js) gives the rules.
A listed reference lies in a file below the searched paths that `rg`
reads (not hidden, ignored, excluded by the search, or in
`node_modules`), also for a `grep` search, and the search's `grep -v`
and `head` filters apply to the references too.

The servers come from `web` (TypeScript and JavaScript), `dotnet` (C#),
and any feature that declares a server for pi-lens, such as `odin`. A
search waits at most 3 s for the server (8 s for C#; under 1 s on a
46-file TypeScript project) and then keeps its plain result, as does a
search in files that no selected server reads; a server that missed the
deadline is not started again in the session. The feature adds no tool
and no note and changes no file; each search it handled is a `refs`
entry in the session file, with the outcome.

## Common selections

```bash
# A .NET backend and Vue frontend in pi-web
bash bin/tokencrate ui pi-web --features coding,debug,dotnet,web,browser --dir ~/src/my-project
# An Odin game on a virtual display in terminal pi
bash bin/tokencrate agent pi --stack odin-game --dir ~/src/my-game
```

## Stacks

A stack names the features, skill sets, and skills for one kind of
project, so one flag selects both. `--stack <name>` stands for the
`--features`, `--skill-sets`, and `--skills` values it lists: the start
builds the same image and loads the same skills those flags would
([`agent`](cli.md#agent) says which flags it excludes). A stack replaces
`LLM_FEATURES`, so a shipped stack lists `coding`, `refs`, and
`metrics` too; `bash bin/tokencrate stacks list` prints each stack's
members.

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

A stack is `config/stacks/<name>.toml`, or `local/stacks/<name>.toml`
for a private one; a name used in both is refused:

```toml
schema = 1
description = "A browser game in TypeScript, tested in real browsers"
features = ["coding", "refs", "metrics", "guard", "roles", "web", "browser"]
skill_sets = ["game-dev"]
```

`features` names at least one feature, and `skill_sets` or `skills`
(each `<source>/<skill>`) at least one entry. A start refuses a stack
whose members do not resolve, and the refusal names the stack.

## Write a feature

Create a directory containing `feature.toml` under `config/features/<name>/`
for a shipped feature, or `local/features/<name>/` for a private one, which
is not committed but is part of the build context. The directory name is
the feature name (letters, digits, and `._-`, starting with a letter or
digit). The wrapper also refuses a name used in both locations or by a
UI, an unknown key, an invalid value, and a path that leaves the
feature directory.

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

[`smoke`](cli.md#smoke) explains the checks;
[CONTRIBUTING.md](../CONTRIBUTING.md#add-a-feature) says what a
shipped feature needs beyond that. Manifest keys:

| Key | Meaning |
| --- | --- |
| `schema` | Required; `1` |
| `description` | Required; one line, which `features list` prints |
| `env` | Variables set in the image; `PATH` is appended to the image's `PATH`, so a feature's tools never shadow `node`, `pi`, or `git` |
| `apt` | Debian packages from the base image's release at build time, without per-package pins |
| `asset` | Release assets, each with `url`, `sha256` or `sha512`, and an absolute `into`; a `.tar.gz`, `.tgz`, `.zip`, or `.tpz` (Godot's zip) is extracted into `into` (`strip`, for a tarball only, drops leading path components; `members`, for a zip only, extracts only the listed paths, so that the rest of a large archive reaches no image layer), any other file is installed at `into` with `mode` (default `0644`) |
| `npm` | Installs the feature directory's `package.json` and `package-lock.json` with `npm ci --ignore-scripts` and `npm audit signatures`; `omit_peer = true` for pi extensions, whose peers pi provides |
| `build` | Lines of one Bash script, run with `errexit` and `pipefail` in the feature directory after its files are copied into the image; it installs the feature's own files and Git checkouts (see the `debug` feature) |
| `check` | Lines of one Bash script that `smoke --agent` runs as the container user without a route out (an `--egress` check skips it), in `$CHECK_DIR`; the last line it prints is the report line. Every shipped feature needs the key, an empty list when nothing can be probed |
| `pi_packages` | Directories below the feature directory that pi loads as packages |
| `pi_lens` | Merged into pi-lens's configuration, for example a language server under `lsp.servers` |
| `brings` | What the feature puts in the container, in a few words; the tools note pi loads as global context lists it under "This container has:", after its fixed lines on the network and on `rg`, `fd`, and `jq`, in the order the image holds the features; written as the paragraphs below say |
| `note` | Lines for the tools note, after the `brings` list; written as the paragraphs below say |
| `requires` | Features that selecting this one selects too, and in turn what they require; an unknown name or a cycle refuses the selection |
| `skills` | Skills that load with the feature, each `<source>/<skill>`, as a skill set names them ([Skills](agents.md#skills)) |
| `pids_limit` | The process limit of the agent container, from 512 (the default) to 32768; a start uses the highest value of the selection |
| `render_node` | `"amd"`, the only value: the agent container gets the host's AMD render node ([igpu](#igpu)); no manifest can pass another vendor's GPU or any other device |

Write a note as triggers, "when X, run Y", with the exact command or
tool name: "After editing .vue files, run `vue-tsc --noEmit`." The model
acts on a trigger more often than on a tool description, but not
reliably: in nineteen Qwen3.8-27B sessions of a TypeScript rename, none
called a pi-lens navigation tool or a shell command a note named for
references, so what a local model must see belongs in a result it
already reads, as [`refs`](#refs) does. Also state a limit that would
cost the model turns to find, such as no display. Leave out versions,
paths, and descriptions. Keep a shipped note within 300 characters; the
gate checks the length.

Write `brings` for what the model would otherwise probe for or install,
with the major version where the API differs between versions, as in
`brings = "Godot 4.7 with web export templates"`: on a web task with
`browser`, Qwen3.8-27B tried to install packages in one of three
sessions with the list and in all three without it. Leave out patch
versions, paths, and the feature's pi tools, which the model sees in
its tool list. Keep a shipped `brings` within 50 characters; the gate
checks the length.

`env`, `apt`, and `asset` run before the feature directory is copied, so
editing a note or lockfile does not repeat those downloads. The whole
directory is copied to `/opt/tokencrate/features/<name>` in the image: keep
only required files there, and never credentials such as a private
`.npmrc`.

## UIs

A UI is a browser UI that `ui <name>` builds into the pi image with the
selected features and runs instead of `pi`
([Browser UIs](agents.md#browser-uis)). `bash bin/tokencrate ui list`
prints each UI with its default host port and description. The only
shipped UI is `pi-web`, [agegr's pi-web](https://github.com/agegr/pi-web)
on host port 4224.

A UI is a directory containing `ui.toml` under `config/uis/<name>/`, or
`local/uis/<name>/` for a private one. The manifest takes the keys of
[Write a feature](#write-a-feature) except `requires`, `skills`, and
`brings`, and a required `[ui]` table, which a feature may not have; the
image holds the directory at `/opt/tokencrate/uis/<name>`. `--features`
refuses a UI's name, and a feature and a UI never share one. The name goes into
container names, so it is lowercase letters, digits, and hyphens, at
most 41 characters, not starting with `forward-`, and not `list`,
`stop`, or `logs`.

| Key | Meaning |
| --- | --- |
| `command` | A program name on the image's `PATH`, installed by a `build` line, that the entrypoint runs instead of `pi`. It must stay in the foreground and listen on the container's `ui`-network address or on all interfaces; the shipped launcher reads that address from `/proc/net/route` and binds it alone |
| `port` | The container port it listens on, which the forwarder publishes on a loopback port |
| `state` | One directory below the agent home, such as `.pi-web`, that holds the UI's own state and persists per project |
| `path` (optional) | The path of the address `ui` prints, default `/`; `{project}` stands for the URL-encoded project directory |
| `host_port` (optional) | The loopback port the forwarder publishes unless `--port` names another; a UI without it needs `--port` |

## Upgrade a feature

Update the source pin and its verification data together:

- For a release asset, download the new file, run `sha256sum` (or
  `sha512sum` for the .NET SDK), and update `url` and checksum. The
  `dotnet` feature pins its SDK tarball by SHA-512; csharp-ls and the
  cached NuGet packages come from nuget.org by version only, without a
  hash. Keep
  Odin and OLS on the same monthly tag, and Godot's editor and export
  templates on one release: the `godot` build stops when they differ,
  and its first build line names the editor's file.
- For npm packages, set the exact version in `package.json` and run
  `npm install --package-lock-only --ignore-scripts` in the feature directory.
  Add `--omit=peer` for pi extensions.
- For the `browser` feature, set `PLAYWRIGHT_VERSION` in `pins.env` and
  `@playwright/test` in `package.json` to the new version and update the
  lockfile. Then replace each asset with the build the new
  `playwright-core/browsers.json` names, from the URL `playwright
  install` uses on Debian 13, with the `sha256` of the download, and
  move `config/skill-sources/playwright.toml` to the commit of the new
  tag and its digest ([Weights, profiles, and
  skills](../CONTRIBUTING.md#weights-profiles-and-skills)). The build
  stops when the lockfile names a build that no asset installs.
- For the `debug` feature's Git checkout, review the upstream diff of
  `extensions/dap` between the two commits before changing the pin.

Run `bash bin/tokencrate smoke --agent pi --features <selection>` (with
`--ui <name>` for a UI) to build the image and run each entry's `check`
lines, and record the result as [Validation](validation.md#record-a-run)
describes.
