# Contributing

This page is for developers changing TokenCrate. Preserve the one
container description for Docker and Podman, host-mounted data, the single
pin file `pins.env`, and the [privacy defaults](docs/privacy.md).

## Tools

Install Bash, Python 3.11 or newer, Git, Node.js, and ShellCheck; the static
gate runs Node.js. Install the Python test dependencies in a virtual
environment and activate it before running the tests, because
`tests/static.sh` runs the `python3` on `PATH`:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
```

## Layout

Keep behavior in the `tokencrate/` package, which uses only the Python
standard library and targets Python 3.11 (`ruff.toml`); `bin/tokencrate`
only launches it. The images' shell, JavaScript, and Python (the metrics
collector) live under `services/` and `config/features/`. Each module's
docstring says what it does. `services.py` holds the shape of every
container, volume, and network (`engine.DOCKER_BRIDGES`), and
`containers.run_arguments` alone turns a shape into engine arguments.

`session.plan` prepares every agent container start: terminal sessions,
browser UIs, and the agent check. Add a new start as a caller of
`legacy.refuse` and `stale.sweep`, then of `plan` and its
`Launch.build`, `Launch.helpers`, and `Launch.run`, so it inherits the
mounts, sockets, egress, keys-file checks, and cleanup.
`Settings.storage` in `env.py` is the shared list of host paths;
`doctor` and `runtime` iterate it instead of naming directories.

## Tests

```bash
bash tests/static.sh
```

Run the static gate after every change. It needs no container engine and
no model, takes about a minute, and [`tests/static.sh`](tests/static.sh)
lists its checks. A missing optional tool prints a `SKIPPED:` line and
the gate still passes; `TOKENCRATE_STATIC_STRICT=1`, as in CI, makes any
skip a failure. CI runs the gate on a clean checkout, so a check must
not depend on local build artifacts. CI also lints the Dockerfiles with
hadolint; `.github/workflows/static.yml` pins it, ripgrep, and the
actions.

```bash
python3 tests/integration.py
```

Run the integration checks after changing the package, images, chat
template, or agents; [`tests/integration.py`](tests/integration.py)
lists the checks and what they need. They take over the containers of
this checkout's `COMPOSE_PROJECT_NAME`: `up` replaces running ones and
cleanup stops them with `down`. CI runs them on Docker Engine weekly and
for changes to the paths in `.github/workflows/integration.yml`. That
workflow's `integration (podman)` job runs `up` on the CPU fixture,
`smoke --agent pi`, [`tests/egress_filter.py`](tests/egress_filter.py),
[`tests/engine_contract.py`](tests/engine_contract.py),
[`tests/egress_learn.py`](tests/egress_learn.py),
[`tests/egress_summary.py`](tests/egress_summary.py), and
[`tests/egress_git_token.py`](tests/egress_git_token.py) with rootless
Podman in the `quay.io/podman/stable` image, which the job pins.

[Validation](docs/validation.md) holds the host acceptance procedures.

`tests/fixtures/run-golden` holds the engine arguments of every kind of
container. After an intended change, rewrite them and review the diff:

```bash
TOKENCRATE_UPDATE_GOLDEN=1 python3 -m unittest tests.test_services
```

## Documentation changes

Write and review documentation with the `documentation-guidelines` skill
from [SkillCrate](https://github.com/angelo-lesniak/skill-crate):
TokenCrate agents load it with `--skills documentation-guidelines`, and
another agent needs a copy of its `skills/documentation-guidelines`
directory. This section is the checklist the skill asks for.

Each fact has one owner page; update it instead of restating the fact
elsewhere:

- `README.md#start-here`: the install and the quick start;
  `README.md#scope-and-support`: the supported platforms.
- `docs/cli.md`: every command and flag.
- `docs/configuration.md`: storage, ports, devices, the judge service,
  and the metrics collector; `.env.example` is the settings reference.
- `docs/models.md`: weights, profiles, their manifest keys, and the
  build gate.
- `docs/features.md`: features, and the manifest of a UI.
- `docs/agents.md`: how agents load skills, the use of browser UIs, the
  keys-file rules (`cloud-keys.env.example` is only the template), and
  the permission model of an agent container, except its network part.
- `docs/projects.md`: `work/`, `/project`, the work extension, and
  models per role.
- `docs/privacy.md`: what a session reaches, the networks, the checks on the
  ports of browser UIs and the llama API, published ports, the session
  proxy, the metrics directory, the allowlists, and their limits.
- `docs/validation.md#status`: the only statement of what is validated;
  a validated claim needs a date there. Findings go to the page that owns
  the fact.
- `docs/troubleshooting.md`: observed failures, one section each.
- `SECURITY.md`: the threat model and its accepted risks, and how to
  report a vulnerability.
- This page: how to add and upgrade a pin or a feature, and the settled
  decisions.

Use one name for one thing: the *model server* is llama-server in its
container; a *session* is pi in a container on one project, in a terminal
(`agent`) or in a *browser UI* (`ui`); a *port container* publishes a port
and does nothing else; the *session proxy* is a session's route out.
"Router" names llama-server's router mode on this page only.

There is no glossary, word list, or changelog before the first tagged
release; Git history records changes.

`tests/test_project_contracts.py` checks that links and anchors
resolve, that the README's "Choose what to do next" table links every
page, that `docs/cli.md` shows every usage line verbatim, and that every
shipped feature, weights, profile, and setting is named in code
formatting on its owner page. Usage and error text in `cli.py` are part
of the documented interface. Check the facts in the prose by hand.

## Add a pin

A pin in `pins.env` is `<NAME>_TAG` with `<NAME>_DIGEST` beside it (the
tag names the image, the manifest digest is what the build pulls),
`<NAME>_VERSION`, or `CUDA_MIN_DRIVER_MAJOR`; `env.load_pins` refuses any
other key name, and a tag or digest without its partner.

1. Write it in `pins.env` as a plain value (no quotes, no whitespace);
   [Upgrade a pin](#upgrade-a-pin) says where to look up a pin without a
   resolver.
2. For a pin an image build uses, add it to the image's function in
   `tokencrate/images.py` and as a Dockerfile `ARG` without a default, so
   that `pins.env` stays the only place the value lives; tests check
   both.
3. For a pin `pins check` should resolve, add one `RESOLVERS` entry keyed
   by its component name in `tokencrate/checkpins.py` and a case in
   `tests/test_checkpins.py`.

## Upgrade a pin

1. Find the new value and write it into `pins.env`:

   | Pin | How to find the value |
   | --- | --- |
   | `LLAMA_CPP_*_TAG`, `PI_VERSION`, `NODE_TAG`, `PLAYWRIGHT_VERSION`, and their `*_DIGEST` keys | [`pins check`](docs/cli.md#pins) prints the eligible versions, release links, and `KEY=VALUE` lines to paste |
   | `SQUID_VERSION` | The upstream part (`6.13` of `6.13-2+deb13u4`) of the `squid` version in the Debian release `NODE_TAG` names, from [Debian's package list](https://qa.debian.org/madison.php?package=squid); the session proxy's build takes Debian's newest revision of it, and fails once the release serves another version |
   | Every other pin `pins check` prints as `no resolver`, and a new CUDA family | By hand: the image's repository is in the `FROM` line of its Dockerfile below `services/`, and the `*_DIGEST` is the registry's manifest digest for the new tag, without `sha256:` |
   | The versions a feature or UI pins | Its manifest and lockfile ([Upgrade a feature](#upgrade-a-feature)); `PLAYWRIGHT_VERSION` moves with the `browser` feature's |

   Update an image's tag and digest together; changing only the tag leaves
   the build on the old image. For llama.cpp, review the
   [release changes](https://github.com/ggml-org/llama.cpp/releases)
   between the two builds, and if the new build loads weights that
   wait behind the [build gate](docs/models.md#build-gate), write the build
   number into their weights manifest. Copy `ROCM_DOCKER_ARCH` from
   llama.cpp's `.devops/rocm.Dockerfile` at the new build into
   `ROCM_GFX_TARGETS` in `tokencrate/devices.py`.
2. Run the checks for the changed pin:

   | Changed pin | Run |
   | --- | --- |
   | Every pin | `bash tests/static.sh` and `python3 tests/integration.py` |
   | `LLAMA_CPP_*_TAG` | The [NVIDIA host baseline](docs/validation.md#nvidia-host-baseline); the [Stats check](docs/validation.md#stats-check); the [router observations](#router-behavior-tokencrate-relies-on); for weights whose gate the new build opens, their profiles' fallback ladder with `smoke` and `bench`; one chat request on a vision profile with an `image_url` that names an address, which must answer with an error ([What leaves the machine](docs/privacy.md#what-leaves-the-machine)) |
   | `PI_VERSION`, `NODE_TAG` | An agent session with a small task, then `bash bin/tokencrate smoke --agent pi` with each `--features` selection you use; for `NODE_TAG`, which the port containers and the session proxy use too, also one `ui pi-web` launch and the [filtered egress check](docs/validation.md#filtered-egress-check) |
   | `SQUID_VERSION` | The [filtered egress check](docs/validation.md#filtered-egress-check) |
   | `PLAYWRIGHT_VERSION` | `bash bin/tokencrate smoke --agent pi --features browser` |

3. Record the run as [Validation](docs/validation.md#record-a-run)
   describes.

## Add a feature

[Write a feature](docs/features.md#write-a-feature) holds the manifest
keys and the procedure. Before pinning a pi extension, read its source
at that version: it runs with pi's permissions inside the container. A
shipped feature also needs:

- a row in the table of [Shipped features](docs/features.md#shipped-features);
- a row in `THIRD_PARTY_NOTICES.md` for what it installs beyond Debian
  packages;
- `bash bin/tokencrate smoke --agent pi --features <selection>` for the
  changed selection, recorded as `docs/validation.md` describes.

A shipped UI needs its `THIRD_PARTY_NOTICES.md` row too, and its name in
[UIs](docs/features.md#uis). A shipped stack needs a row in
[Stacks](docs/features.md#stacks); a contract test checks it.

Write a `note` as triggers with the exact command or tool name: "when X,
run Y". The model acts on a trigger more often than on a tool
description, but not reliably: what a local model must see belongs in a
result it already reads, as [`refs`](docs/features.md#refs) does. Also
state a limit that would cost the model turns to find, such as no display.
Write `brings` for what the model would otherwise probe for or install,
with the major version where the API differs between versions. Leave out
patch versions, paths, and pi tools, which the model sees in its tool
list. The gate limits a shipped `note` to 300 characters and a shipped
`brings` to 50.

### Upgrade a feature

Update the source pin and its verification data together:

- For a release asset, download the new file, run `sha256sum` (or
  `sha512sum` for the .NET SDK), and update `url` and checksum. The `dotnet`
  feature pins its SDK tarball by SHA-512; csharp-ls and the cached NuGet
  packages come from nuget.org by version only, without a hash. Keep Odin
  and OLS on the same monthly tag, and Godot's editor and export templates
  on one release: the `godot` build stops when they differ, and its first
  build line names the editor's file.
- For npm packages, set the exact version in `package.json` and run
  `npm install --package-lock-only --ignore-scripts` in the feature directory.
  Add `--omit=peer` for pi extensions.
- For the `browser` feature, set `PLAYWRIGHT_VERSION` in `pins.env` and
  `@playwright/test` in `package.json` to the new version and update the
  lockfile. Then replace each asset with the build the new
  `playwright-core/browsers.json` names, from the URL `playwright install`
  uses on Debian 13, with the `sha256` of the download, and move
  `config/skill-sources/playwright.toml` to the commit of the new tag and
  its digest ([Weights, profiles, and
  skills](#weights-profiles-and-skills)). The build stops when the lockfile
  names a build that no asset installs.
- For the `debug` feature's Git checkout, review the upstream diff of
  `extensions/dap` between the two commits before changing the pin.

Run `bash bin/tokencrate smoke --agent pi --features <selection>` (with
`--ui <name>` for a UI) to build the image and run each entry's `check`
lines, and record the result as [Validation](docs/validation.md#record-a-run)
describes.

## Weights, profiles, and skills

Every manifest kind and every comma-separated list goes through
[`tokencrate/names.py`](tokencrate/names.py), which holds the rules they
share.

[Add a model](docs/models.md#add-a-model) holds the weights and
profile procedure.

A skill source pins a public credential-free HTTPS repository on a host
listed in `config/skill-sources/allowed-git-hosts.txt` and a full
commit; each `[[skill]]` entry gives the skill's `name`, its `path` in
the repository, the `sha256` tree digest of that directory, and in
`requires` the skills of the same source it calls by name. To obtain a
digest, pin 64 zeros as `sha256` and run `bash bin/tokencrate skills
fetch <source>`: the refusal prints the tree digest to pin. Read each
`SKILL.md` and every file under its `scripts/` directory before pinning
it; commit pinning is not a code review. Pin a skill only when its
licence is open and no pinned skill does its job; the source file says
why a candidate was left out. A skill set lists `<source>/<skill>`
entries in `skills`.

Do not commit models, tokens, `.env`, `build/`, `data/`, `local/`, or
`reports/`.

## Router behavior TokenCrate relies on

`runtime`, `probe`, and `profiles` rest on these observations
of llama-server's router mode (`--models-preset`, `--models-max 1`),
made on b13709; repeat them after a change of the llama.cpp pins.

- Readiness: `GET /health` answers `{"status":"ok"}` while the default
  profile is still `loading` in `GET /models`, so `up` polls `/models` for
  `loaded` (`runtime.wait_until_ready`).
- Swap: a request whose `model` names another profile waits for the
  running request, then the router unloads the loaded model and loads
  the other. `POST /models/load` answers 400 for the model that is
  loading or loaded and swaps the same way for another model, so `up`
  asks for a load when nothing is loaded, and with the judge service in
  place of another loaded profile.
- Failure: a profile whose model server exits leaves the router running,
  `/models` reports it `unloaded`, and a request for it answers 500; `up`
  fails when the default profile turns `unloaded` after `loading`.
- Requests without `model` answer 400 `model name is missing from the
  request`; `GET /props` without `?model=` answers the router's own
  properties, and `POST /tokenize` and `GET /metrics` need `?model=` or
  a `model` field; the probe sends one to each. A `/metrics`
  request for an unloaded profile loads it unless it carries
  `autoload=false`, which answers 400 `model is not loaded` instead
  and proxies only to a running profile; the metrics collector sends
  it.
- Preset file (`models.ini`): keys are llama-server option names without
  dashes (`ui-config-file` becomes `--webui-config-file`, `gpu-layers`
  `--n-gpu-layers`); a key given twice keeps the last value silently; keys
  in `[*]` reach every child; an unknown key stops the router at start with
  `option '<key>' not recognized in preset '<name>'`. The renderer therefore
  keeps a typed vocabulary and a short `[server.extra]` passthrough list
  ([Add a model](docs/models.md#add-a-model)).

## Settled decisions

Each entry gives the decision, its reason, and when to reconsider it;
the linked page holds the mechanism. Challenge one only with evidence
against its reason.

- **The nouns are profile, weights, feature, UI, skill source, skill
  set, stack, and allowlist.** Their flags (`--profile`, `--weights`,
  `--features`, `--skills`, `--skill-sets`, `--stack`) repeat no flag of
  pi, which owns `--model`, `--models`, and `--skill`; pi's own flags
  follow `--` on the same command line. An allowlist has no flag of its
  own: the value of `--egress` or `--cloud` names it, so one value says
  how far a start reaches. Reconsider if pi takes one of these flag
  names.
- **Features select pi's tools at build time.** The image is the
  reviewed artifact and the container has no network, so a new toolchain
  is a manifest in the existing step vocabulary
  ([Features](docs/features.md)). Reconsider if pi drops local-directory
  packages or a feature needs a new kind of step; extend the vocabulary
  before adding an image stage.
- **Shared pi configuration across features.** Features add to `PATH`,
  the tools note, pi-lens's configuration, and the package list; pi
  settings stay the same, so the model sees one tool vocabulary.
  Reconsider if a feature needs different pi settings.
- **The `browser` feature is Playwright with its own three engines.**
  One CLI drives Chromium, Firefox, and WebKit, and its skill is
  versioned with it; Debian's Chromium with a DevTools extension covers
  one engine. The CLI is `playwright cli` from the stable
  `@playwright/test`, because every `@playwright/cli` release pins an
  alpha playwright-core with other browser builds. Playwright checks no
  hash of its downloads, so the builds are assets with a `sha256`.
  Reconsider if `@playwright/cli` depends on a stable playwright-core, or
  a project needs performance traces, Lighthouse, or heap snapshots.
- **A device reaches an agent container only as a vendor-pinned render
  node.** `render_node` names a vendor, and a start passes the one
  node with that PCI vendor in sysfs, so no manifest can pass the NVIDIA
  card that serves the model or any other host device, which a `devices`
  list would allow. Only AMD is offered, the GPU the host validation
  used ([igpu](docs/features.md#igpu)). A model service on `amd` gets the
  same node, and with ROCm also `/dev/kfd`, which every ROCm process
  opens. Reconsider if another vendor's integrated GPU is needed or a
  feature needs a device that is not a GPU.
- **The device is a setting per model service, not a profile key.**
  `LLM_DEVICE` and `LLM_JUDGE_DEVICE` place the model server and the
  judge on the host's hardware, while a profile describes the model and
  its context; a device key would split each profile into one per device
  ([Devices](docs/configuration.md#devices)). Reconsider if a profile
  needs settings that only one device can run.
- **One Dockerfile for the four llama.cpp images, of one build.** The
  upstream CUDA, Vulkan, ROCm, and CPU server images all have
  `llama-server`, `curl`, and `ldconfig`, and the CUDA compat removal is
  a no-op on the others; one build number keeps a profile and the router
  observations true on every device. The metrics collector needs
  `python3`, which an image has only as another package's dependency, so
  the build imports the collector and fails on an image without it.
  Reconsider if a backend's image needs a step the others cannot run, or
  drops `python3`.
- **AMD runs Vulkan and ROCm, and `auto` prefers ROCm where it runs.**
  ROCm is built for a list of discrete and recent integrated GPUs only,
  Vulkan runs on all of them; `auto` picks ROCm for a listed gfx target
  with a usable `/dev/kfd`. ROCm is not measured on any GPU. Reconsider
  if a ROCm record shows no gain over Vulkan, or Vulkan fails on a listed
  card.
- **No `HSA_OVERRIDE_GFX_VERSION` and no seccomp relaxation.** The
  override makes ROCm run kernels built for another gfx target, which is
  a debugging aid with no guarantee of correct results; a GPU outside the
  list runs Vulkan. A ROCm failure under the engine's default seccomp
  profile is recorded, not worked around. Reconsider if upstream ships
  the target, or a validated ROCm run needs a named system call.
- **The judge feature's timeout follows the judge's device.** A done
  check takes under a second on the card and up to a minute on the CPU
  or an iGPU ([measurements](docs/configuration.md#judge-service)), so
  one timeout for all would either give up on every check off the GPU
  or let a hung judge stall each run. A judge on the CPU runs at
  llama.cpp's default priority: with `--prio -1` a competing CPU load
  kept the same 61 % of its throughput, and the check took as long.
  Reconsider if a non-blocking done check costs less than the wait.
- **A browser UI is built into the pi image like a feature.** It runs in
  a pi container with the selected features, and a separate container
  publishes its port, because a container without a network publishes
  none, and checks the `Host` and `Origin` of each request
  ([Browser UIs](docs/privacy.md#browser-uis)). Reconsider if a UI
  authenticates and checks origins itself.
- **A UI has its own catalogue.** `config/uis` is apart from
  `config/features` because a UI has its own command, containers, port,
  and state ([UIs](docs/features.md#uis)). Reconsider if a UI needs
  nothing beyond a feature's keys.
- **The browser UI is agegr's pi-web.** It has the largest community of
  the pi UIs; its exact pi pin holds back `PI_VERSION`. Reconsider if
  pi-web lags pi releases by weeks or pi ships its own browser UI.
- **Containers start with `<engine> run`, from one description in
  Python.** `services.py` describes each container once for both engines,
  and a golden test shows its arguments. A Compose file would add a
  second tool to install, two implementations that read the same file
  differently, and an overlay per option. Reconsider if a third engine or
  an orchestrator must start the containers.
- **No session, browser UI, or model service has a network.** They meet
  through Unix sockets in volumes that only the containers of one
  connection mount, so there is no address to filter, no session reaches
  another, and a UI with a route out gives none to the others ([What a
  session reaches](docs/privacy.md#what-a-session-reaches)). llama-server
  downloads an image URL that a chat request names, and no option turns
  that off; without a network the download fails. `navigator.onLine` is
  `false` in a session's browsers, which is accepted. Reconsider if a
  session needs a protocol the sockets do not carry, such as UDP.
- **A shim inside the session serves its sockets on the loopback.**
  `services/agents/shim.js` gives every client an ordinary TCP address;
  the entrypoint restarts it when it ends. A sidecar that shares the
  session's network namespace would show the host's `/sys` to the
  session on rootless Podman. The shim is a Node process per session,
  about 30 MB of memory while the session is offline (measured on
  Docker). Reconsider if its memory limits how many sessions run at
  once.
- **Session ports 4201, 4202, and 3128 are TokenCrate's.** The model and
  the judge avoid 8080 and 8081, which a project's own server often uses.
  Reconsider if a common tool needs one of the three.
- **Sockets live in tmpfs volumes of the engine, not in host
  directories.** No host path has to be created, secured, or cleaned, a
  socket file does not outlive its containers, and the engine refuses to
  remove a volume in use. Reconsider if a host process must connect to a
  socket.
- **A host port is published by a container that does nothing else.** It
  holds the model's socket volume, or one session's, read-only. A
  session's ports are plain TCP, which carries any protocol at the price
  of no `Host` check ([Published
  ports](docs/privacy.md#published-ports)). Reconsider if a published app
  needs a `Host` check.
- **The model port and a UI's port refuse other sites' pages, by different
  rules.** llama-server checks no `Host`, so without the check a page that
  rebinds its name could use the model. The model port passes under any
  loopback port ([llama API](docs/privacy.md#llama-api)), because an SSH
  tunnel can end on another one; a UI passes under its own port only
  ([Browser UIs](docs/privacy.md#browser-uis)), because the page of another
  UI must not drive its agent. Reconsider if a client needs another `Host`.
- **On Docker, port containers and session proxies sit on two bridges of
  their own.** The default bridge lets its containers reach each other;
  these two do not, and the port containers' bridge has no route to the
  internet ([Networks](docs/privacy.md#networks)). On Podman, `pasta`
  gives each container a network namespace of its own. Reconsider if a
  Docker release publishes ports without a bridge.
- **A Podman session gets no `pasta` network.** `pasta` can forward
  chosen host ports into a session and nothing else, with less memory
  than a shim. It would be a second plumbing beside Docker's, needs a
  newer `passt` than Debian 13 and Ubuntu 24.04 ship, and a host port
  that another session reuses reaches that session's proxy. Reconsider
  if Docker gains the same network mode.
- **SELinux hosts are refused, and only the socket volumes carry a
  label.** Labelling the project, the weights, and the configuration
  would rewrite the labels of the user's files. Reconsider for a setting
  by which the user consents to it, tested on an enforcing host.
- **One agent, pi.** pi with `coding` and the opt-in `roles`, `guard`,
  and `mcp` features covers the tools expected to pay off on a local
  model, and every further agent needs its own image, pin, model-list
  dialect, entrypoint branch, mounts, and validation. pi reads no
  provider settings from project `.env` files, which `--cloud` relies
  on. Reconsider if GPU results show another agent doing better than pi
  with those features; it must also be lockfile-pinned and read no
  provider settings from the project.
- **`coding`, `refs`, and `metrics` are the default features.** `coding`
  gives a first session the tools a coding agent is expected to have
  without choosing features, at the cost of more tools and a larger
  request body before a task starts; its value on a local model is a
  hypothesis. `refs` adds no tool: it reaches the model in the search
  results it reads, where the navigation tools a note named went unused
  ([refs](docs/features.md#refs)), and stays a feature of its own, so a
  selection can compare with and without it. `metrics` changes no
  request and fills the stats Timings table. Reconsider after comparing
  plain pi and the bundle on the same coding tasks with a shipped 27B
  profile: completion, wrong edits, tokens, turns, and wall time; for
  `refs`, if sessions with it break more files than sessions without
  it.
- **`roles` is the only subagent provider.** pi fails to load a second
  extension that registers the `subagent` tool, so `coding` ships none.
  Reconsider if the manifest gains a key that declares conflicting
  features.
- **Roles are contracts, and a long project's state is plain files.**
  Persona prompts measure no gain, while a brief that points to files
  and a return block of a few lines keep the orchestrator's context
  small; a separate planner on the same model as its worker gains
  nothing, so the orchestrator writes the tasks. `work/` is Markdown that
  the human reads in a diff and both pi and Claude Code read without a
  tool: with 2 to 4 slots the orchestrator assigns every task, so no
  atomic claim is needed ([Long projects](docs/projects.md)).
  Reconsider if many agents must claim their own tasks at once, which
  favors beads or Backlog.md, or if a planner on a stronger model is the
  common setup.
- **The loop guard is our own.** pi-warden's notice of a repeated
  failing call reaches only the user, and the pi loop-guard extensions
  have one author and a few stars each. Reconsider if pi-warden or pi
  ships a guard the model sees.
- **MCP is opt-in.** A session without the `mcp` feature declares no MCP
  tool. Reconsider if most selections add the feature.
- **Web search needs `--egress`, with no SearXNG.** A search service
  that offline sessions reach would relay them to the internet.
  Reconsider for a search index that needs no route out.
- **`core` is the default skill set.** It holds only `orchestrating`, which
  [Long projects](docs/projects.md) runs on, so a first session pays for one
  skill description. Reconsider if that description costs more context on a
  27B model than the skill returns.
- **Skills are selected per start, and a start fetches what it lacks.**
  Skill sets group skills for a use case and `LLM_SKILLS` adds single
  ones; `--skills` or `--skill-sets` replaces both settings, so a start
  loads what was typed; a feature's `skills` load with the feature,
  because they are the instructions for its tools. Only missing
  skills are fetched, so a start with every skill present needs no
  network, and a copy off its pin warns instead of blocking an offline
  start. Reconsider if adding to the settings for one start is needed
  more often than replacing them.
- **A stack replaces the whole selection, for one start.** `--stack` is
  refused with `--features`, `--skills`, or `--skill-sets`, so neither
  the stack nor a flag is dropped silently. There is no `LLM_STACK`
  setting, which would overlap `LLM_FEATURES` and the skill settings,
  and a stack names no profile, which depends on the GPU, not the
  project ([Stacks](docs/features.md#stacks)). Reconsider if starts
  often need a stack plus one more feature or skill.
- **Filtered egress is a Squid forward proxy per session, the session's
  only route out.** The agent container has no network, so a client that
  ignores the proxy settings gets no connection instead of a bypass; the
  proxy has no denylist mode ([Session
  proxy](docs/privacy.md#session-proxy)). The proxy never terminates
  TLS: interception needs a CA per session that every toolchain in the
  image trusts, and breaks tools that pin certificates, so everything
  that needs it is a non-goal ([Egress](docs/privacy.md#egress)). No
  value bypasses the proxy: `report` is the widest, and SSH remotes,
  other ports, UDP, the LAN, and host services stay on the host. Git
  over HTTPS is a supported session path: a session whose allowlists
  admit a forge host gets a copy of that host's line of the Git tokens
  file, beside the cloud keys file rather than in it, and Git reads it
  through a credential helper, never the environment ([Git over
  HTTPS](docs/agents.md#git-over-https)). Squid has the largest
  community of the forward proxies considered; its image is Debian's
  package on the agent's base image, because a default rootless Podman
  cannot pull the prebuilt one. Reconsider when a credential forwarder
  is needed, when Squid loses a behavior `squid.conf` relies on, or when
  work the host does now (an SSH remote, UDP, the LAN) must run in a
  session.
- **`--cloud` takes an `--egress` value and has no default.** A bare
  `--cloud` is refused: the allowlists decide where the session connects and
  which lines of the keys file it gets ([Cloud
  providers](docs/agents.md#cloud-providers)), and a default would have to
  pick a provider for the user. Reconsider a default when
  [Validation](docs/validation.md#status) dates a real-key answer through an
  allowlist on every engine column.
- **A session gets only its allowlists' cloud key lines.** For a
  `--cloud` start, TokenCrate reads the keys file and mounts a copy of
  the lines whose variables the session's allowlists name in `keys`, or
  every line with `report`, so a session for one provider cannot read
  another provider's key. The allowlists are the one provider table:
  pi's variable names change with `PI_VERSION`, and a contract test
  holds each list's `keys` to `cloud-keys.env.example` ([Cloud
  providers](docs/agents.md#cloud-providers)). The key files are refused
  while group or others may open them. Reconsider when a sidecar that
  injects the credential is proven on both engines with a real key.
- **No repository skills.** Every skill an agent sees is a selected
  skill of a skill source or a private skill below
  `LLM_LOCAL_SKILLS_DIR`; generic advice belongs to a skill source, and
  a claim about what leaves the machine belongs to the documentation,
  where `--cloud` qualifies it. Reconsider for a feature-specific
  instruction that no manifest `note` can carry.
- **No renderer entry for a cloud provider.** The pinned pi bundles
  each provider's endpoint, dialect, and model catalogue and offers a
  provider when its key variable is set; an entry would duplicate the
  bundle and add a base URL to pin. Reconsider if a pi version drops
  its bundled catalogues.
- **Every setting has one default, in `.env.example`.** The code holds no
  second one that could disagree, and a key left out of `.env` takes it.
  Reconsider if a setting needs a default that depends on the host.
- **The stats history comes from a collector inside the model server's
  container.** With `LLM_DASHBOARD`, it reads the router on the
  container's loopback and appends day files that `stats --serve` reads,
  so no container, network, or published port is added on either
  engine, and one process polls `/metrics`. The price is one writable
  host directory for the container that receives every conversation
  ([Metrics directory](docs/privacy.md#metrics-directory)). Speeds are
  token counters over busy seconds: llama.cpp resets its speed gauges on
  every `/metrics` read, so another reader would skew them. GPU numbers
  come from `nvidia-smi`, which the CUDA image runs under CDI, so `amd`
  and `cpu` get the model server's numbers only. The switch is not
  `LLM_METRICS`, which reads as the `metrics` feature. Reconsider if a
  backend image loses `python3`, or the CUDA image `nvidia-smi` under
  CDI.
- **Memory is files, with no server.** The `memory` feature keeps notes
  in a store that only an `agent pi --memory` session mounts. A memory
  server that every session reaches would let an online session read
  what offline ones stored and plant what they recall, and it adds a
  container, an image pin, and extraction requests on the model.
  Reconsider if a memory server separates access per project and per
  session.
- **llama-server router mode.** The router loads profiles, routes by
  `model`, loads the default at startup, and serves the built-in chat UI;
  a separate proxy would add a pinned component, a configuration format,
  and per-effort aliases, and clients already send `reasoning_effort` per
  request. Reconsider if router mode loses a required feature.
- **The judge is a separate opt-in service, never a router profile.** The
  router holds one model (`--models-max 1`), so a judge profile would
  swap out the session's model at every check. Reconsider if the router
  keeps a second model loaded.
- **Filesystem hardening covers the user's own storage.** The symlink
  refusals also cover the model library, which only the host writes;
  they cost code size, not behavior. Reconsider if a check refuses a
  layout a user needs.
- **Vision is a profile's default, not a setting.** A profile on weights
  with a projector loads it unless it sets `mmproj = false`, so a profile
  id has one GPU footprint, the one its `[requires]` and comments state;
  an `LLM_VISION` setting or a `--no-vision` flag would give each id two,
  and a text-only variant is a profile of its own
  ([Vision](docs/models.md#vision)). Reconsider if users often need the
  same profile with and without the projector.
- **The 96 GB RAM tier is Flash-Next and GLM-5.3-Flash.** Both fit one
  32 GB card with 96 GB of system memory ([The 96 GB RAM
  tier](docs/models.md#the-96-gb-ram-tier)). GLM ships because
  Artificial Analysis (checked 2026-09-20) scores the full model above
  the 27B on knowledge; at 2 bits that edge is expected, not measured,
  and 3 bits would leave no memory margin. Remove GLM if its first
  measured tasks show no benefit over the 27B or Flash-Next; reconsider
  the tier when a comparable open model fits with better results.
