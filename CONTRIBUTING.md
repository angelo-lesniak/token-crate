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
standard library; `bin/tokencrate` only launches it. Each module's
docstring says what it does. `services.py` holds the shape of every
container and volume, and `containers.run_arguments` alone turns a shape
into engine arguments.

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
no model, and takes about a minute. A missing optional tool prints a
`SKIPPED:` line and the gate still passes; `TOKENCRATE_STATIC_STRICT=1`,
as in CI, makes any skip a failure. CI runs the gate on a clean checkout,
so a check must not depend on local build artifacts.

```bash
python3 tests/integration.py
```

Run the integration checks after changing the package, images, chat
template, or agents; the docstring of
[`tests/integration.py`](tests/integration.py) says what they need. They
take over the containers of this checkout's `COMPOSE_PROJECT_NAME`: `up`
replaces running ones and cleanup stops them with `down`.
[`integration.yml`](.github/workflows/integration.yml) runs them on Docker
Engine, and the smoke, egress, and engine contract checks on rootless
Podman.

[Validation](docs/validation.md) holds the host acceptance procedures and
says which change needs which.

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

- `README.md`: the install, the quick start, the choice of an engine, and
  the supported platforms.
- `docs/cli.md`: every command and flag.
- `docs/configuration.md`: storage, ports, devices, the judge service,
  and the metrics collector; `.env.example` is the settings reference.
- `docs/models.md`: weights, profiles, their manifest keys, and the
  build gate.
- `docs/features.md`: features, and the manifest of a UI.
- `docs/agents.md`: skills, the use of browser UIs, the keys-file rules
  (`cloud-keys.env.example` is only the template), and the permission
  model of an agent container, except its network part.
- `docs/projects.md`: `work/`, `/project`, and models per role.
- `docs/privacy.md`: what a session reaches, the networks, the host ports
  and their checks, the session proxy, the allowlists, and their limits.
- `docs/validation.md#status`: the only statement of what is validated;
  a validated claim needs a date there. Findings go to the page that owns
  the fact.
- `docs/troubleshooting.md`: observed failures, one section each.
- `SECURITY.md`: the threat model and its accepted risks.
- This page: how to add and upgrade a pin or a feature, and the settled
  decisions.

Use one name for one thing: the *model server* is llama-server in its
container; a *session* is pi in a container on one project, in a terminal
(`agent`) or in a *browser UI* (`ui`); a *port container* publishes a port
and does nothing else; the *session proxy* is a session's route out.
"Router" names llama-server's router mode on this page only.

There is no glossary, word list, or changelog before the first tagged
release; Git history records changes.

`tests/test_project_contracts.py` checks links and anchors, that
`docs/cli.md` shows every usage line verbatim, and that the owner pages
name every shipped feature, weights, profile, and setting. Check the facts
in the prose by hand.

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
   | `LLAMA_CPP_*_TAG` | The [NVIDIA host baseline](docs/validation.md#nvidia-host-baseline); the [Stats check](docs/validation.md#stats-check); the [router observations](#router-behavior-tokencrate-relies-on); for weights whose gate the new build opens, `smoke` and `bench` for each of their profiles; `smoke --agent pi --features judge` with the judge service on; one chat request on a vision profile with an `image_url` that names an address, which must answer with an error ([What leaves the machine](docs/privacy.md#what-leaves-the-machine)) |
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
[Stacks](docs/features.md#stacks).

The model acts on a `note` written as a trigger ("when X, run Y") more
often than on a tool description, but not reliably: what a local model must
see belongs in a result it already reads, as
[`refs`](docs/features.md#refs) does. State a limit that would cost the
model turns to find, such as no display. Write `brings` for what the model
would otherwise probe for or install, with the major version where the API
differs between versions, and without paths or pi tools.

### Upgrade a feature

Update the source pin and its verification data together:

- For a release asset, download the new file, run `sha256sum` (or
  `sha512sum` for the .NET SDK), and update `url` and checksum. The `dotnet`
  feature pins its SDK tarball by SHA-512; csharp-ls and the cached NuGet
  packages come from nuget.org by version only, without a hash. Keep Odin
  and OLS on the same monthly tag, and Godot's editor and export templates
  on one release.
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
  skills](#weights-profiles-and-skills)).
- For the `debug` feature's Git checkout, review the upstream diff of
  `extensions/dap` between the two commits before changing the pin.

Run `bash bin/tokencrate smoke --agent pi --features <selection>` (with
`--ui <name>` for a UI) to build the image and run each entry's `check`
lines, and record the result as [Validation](docs/validation.md#record-a-run)
describes.

## Weights, profiles, and skills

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
licence is open and no pinned skill does its job.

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
  `option '<key>' not recognized in preset '<name>'`.

## Settled decisions

Each entry gives the decision, its reason, and when to reconsider it;
the linked page holds the mechanism. Challenge one only with evidence
against its reason.

### Engines and containers

- **Podman is the recommended engine, and Docker stays supported.**
  Docker's daemon runs as root, so an escape from a container does more
  harm there. Docker stays because distributions such as Ubuntu 24.04
  (Podman 4.9) and Debian 13 (5.4) ship a Podman older than the validated
  6. Reconsider when a feature needs a separate design for Docker.
- **Containers start with `<engine> run`, from one description in
  Python.** A Compose file would add a second tool to install, two
  implementations that read the same file differently, and an overlay per
  option. Reconsider if a third engine or an orchestrator must start the
  containers.
- **No session, browser UI, or model service has a network.** They meet
  through Unix sockets in volumes that only the containers of one
  connection mount, so there is no address to filter ([What a session
  reaches](docs/privacy.md#what-a-session-reaches)). Reconsider if a
  session needs a protocol the sockets do not carry, such as UDP.
- **A shim inside the session serves its sockets on the loopback.** Every
  client then finds an ordinary TCP address. A sidecar that shares the
  session's network namespace would show the host's `/sys` to the session
  on rootless Podman. The shim takes about 30 MB of memory in an offline
  session; reconsider if that limits how many sessions run at once.
- **Sockets live in tmpfs volumes of the engine, not in host
  directories.** No host path has to be created, secured, or cleaned, and
  the engine refuses to remove a volume in use. Reconsider if a host
  process must connect to a socket.
- **A host port is published by a container that does nothing else.** A
  container without a network publishes none. The model port and a UI's
  port refuse other sites' pages, because neither llama-server nor pi-web
  has a password; the model port passes under any loopback port, because
  an SSH tunnel can end on another one, and a UI under its own port only,
  because another UI's page must not drive its agent. A session's ports
  are plain TCP, which carries any protocol at the price of no `Host`
  check ([Ports on the host](docs/privacy.md#ports-on-the-host)).
  Reconsider if a client needs another `Host`, or a published app needs
  the check.
- **A Podman session gets no `pasta` network.** `pasta` can forward
  chosen host ports into a session with less memory than a shim, but it
  would be a second plumbing beside Docker's, needs a newer `passt` than
  Debian 13 and Ubuntu 24.04 ship, and a host port that another session
  reuses reaches that session's proxy. Reconsider if Docker gains the same
  network mode.
- **SELinux hosts are refused, and only the socket volumes carry a
  label.** Labelling the project, the weights, and the configuration
  would rewrite the labels of the user's files. Reconsider for a setting
  by which the user consents to it, tested on an enforcing host.
- **Filesystem hardening covers the user's own storage.** The symlink
  refusals also cover the model library, which only the host writes;
  they cost code size, not behavior. Reconsider if a check refuses a
  layout a user needs.
- **Every setting has one default, in `.env.example`.** The code holds no
  second one that could disagree. Reconsider if a setting needs a default
  that depends on the host.

### Model services and devices

- **llama-server router mode.** The router loads profiles, routes by
  `model`, and serves the built-in chat UI; a separate proxy would add a
  pinned component and a configuration format. Reconsider if router mode
  loses a required feature.
- **The device is a setting per model service, not a profile key.** A
  profile describes the model and its context; a device key would split
  each profile into one per device
  ([Devices](docs/configuration.md#devices)). Reconsider if a profile
  needs settings that only one device can run.
- **One Dockerfile for the four llama.cpp images, of one build.** One
  build number keeps a profile and the router observations true on every
  device. The metrics collector needs `python3`, which an image has only
  as another package's dependency, so the build fails on an image without
  it. Reconsider if a backend's image needs a step the others cannot run,
  or drops `python3`.
- **AMD runs Vulkan and ROCm, and `auto` prefers ROCm where it runs.**
  ROCm is built for a list of GPUs only; Vulkan runs on all of them. ROCm
  is not measured on any GPU. Reconsider if a ROCm record shows no gain
  over Vulkan, or Vulkan fails on a listed card.
- **No `HSA_OVERRIDE_GFX_VERSION` and no seccomp relaxation.** The
  override makes ROCm run kernels built for another gfx target, with no
  guarantee of correct results; a GPU outside the list runs Vulkan. A ROCm
  failure under the engine's default seccomp profile is recorded, not
  worked around. Reconsider if upstream ships the target, or a validated
  ROCm run needs a named system call.
- **A device reaches an agent container only as a vendor-pinned render
  node.** `render_node` names a vendor, so no manifest can pass the NVIDIA
  card that serves the model or any other host device, which a `devices`
  list would allow. Only AMD is offered, the GPU the host validation
  used ([igpu](docs/features.md#igpu)). Reconsider if another vendor's
  integrated GPU is needed or a feature needs a device that is not a GPU.
- **The judge is a separate opt-in service, never a router profile.** The
  router holds one model (`--models-max 1`), so a judge profile would
  swap out the session's model at every check. Reconsider if the router
  keeps a second model loaded.
- **The judge feature's timeout follows the judge's device.** A done
  check takes under a second on the card and up to minutes on the CPU
  or an iGPU ([measurements](docs/configuration.md#judge-service)), so
  one timeout for all would either give up on every check off the GPU
  or let a hung judge stall each run. A judge on the CPU runs at
  llama.cpp's default priority: with `--prio -1` a competing CPU load
  kept the same 61 % of its throughput, and the check took as long.
  Reconsider if a non-blocking done check costs less than the wait.
- **The stats history comes from a collector inside the model server's
  container.** It adds no container, network, or published port, and one
  process polls `/metrics`. The price is one writable host directory for
  the container that receives every conversation ([Metrics
  directory](docs/privacy.md#metrics-directory)). Speeds are token
  counters over busy seconds: llama.cpp resets its speed gauges on every
  `/metrics` read, so another reader would skew them. The switch is not
  `LLM_METRICS`, which reads as the `metrics` feature. Reconsider if a
  backend image loses `python3`, or the CUDA image `nvidia-smi` under CDI.
- **Vision is a profile's default, not a setting.** A profile id then has
  one GPU footprint, the one its `[requires]` states; a text-only variant
  is a profile of its own ([Vision](docs/models.md#vision)). Reconsider if
  users often need the same profile with and without the projector.
- **The 96 GB RAM tier is Flash-Next and GLM-5.3-Flash.** Both fit one
  32 GB card with 96 GB of system memory ([The 96 GB RAM
  tier](docs/models.md#the-96-gb-ram-tier)). GLM ships because
  Artificial Analysis (checked 2026-09-20) scores the full model above
  the 27B on knowledge; at 2 bits that edge is expected, not measured.
  Remove GLM if its first measured tasks show no benefit over the 27B or
  Flash-Next; reconsider the tier when a comparable open model fits with
  better results.

### The agent and its tools

- **One agent, pi.** Every further agent needs its own image, pin,
  model-list dialect, entrypoint branch, mounts, and validation. pi reads
  no provider settings from project `.env` files, which `--cloud` relies
  on. Reconsider if GPU results show another agent doing better than pi
  with the shipped features; it must also be lockfile-pinned and read no
  provider settings from the project.
- **The nouns are profile, weights, feature, UI, skill source, skill
  set, stack, and allowlist.** Their flags repeat no flag of pi, which
  owns `--model`, `--models`, and `--skill` and whose flags follow `--` on
  the same command line. An allowlist has no flag of its own: the value of
  `--egress` or `--cloud` names it, so one value says how far a start
  reaches. Reconsider if pi takes one of these flag names.
- **Features select pi's tools at build time.** The image is the
  reviewed artifact and the container has no network, so a new toolchain
  is a manifest in the existing step vocabulary
  ([Features](docs/features.md)). Features leave pi's settings alone, so
  the model sees one tool vocabulary. Reconsider if pi drops
  local-directory packages, or a feature needs other pi settings or a new
  kind of step; extend the vocabulary before adding an image stage.
- **`coding`, `refs`, and `metrics` are the default features.** `coding`
  gives a first session the tools a coding agent is expected to have, at
  the cost of a larger request; its value on a local model is a
  hypothesis. `refs` adds no tool: it reaches the model in the search
  results it reads, where the navigation tools a note named went unused.
  `metrics` changes no request and fills the stats Timings table.
  Reconsider after comparing plain pi and the bundle on the same coding
  tasks with a shipped 27B profile; for `refs`, if sessions with it break
  more files than sessions without it.
- **The `browser` feature is Playwright with its own three engines.**
  Debian's Chromium with a DevTools extension covers one engine. The CLI
  is `playwright cli` from the stable `@playwright/test`, because every
  `@playwright/cli` release pins an alpha playwright-core with other
  browser builds. Playwright checks no hash of its downloads, so the
  builds are assets with a `sha256`. Reconsider if `@playwright/cli`
  depends on a stable playwright-core, or a project needs performance
  traces, Lighthouse, or heap snapshots.
- **The browser UI is agegr's pi-web, built into the pi image.** It has
  the largest community of the pi UIs; its exact pi pin holds back
  `PI_VERSION`. `config/uis` is apart from `config/features` because a UI
  has its own command, containers, port, and state. Reconsider if pi-web
  lags pi releases by weeks, pi ships its own browser UI, or a UI
  authenticates and checks origins itself.
- **`roles` is the only subagent provider.** pi fails to load a second
  extension that registers the `subagent` tool, so `coding` ships none.
  Reconsider if the manifest gains a key that declares conflicting
  features.
- **Roles are contracts, and a long project's state is plain files.**
  Persona prompts measure no gain, while a brief that points to files
  and a return block of a few lines keep the orchestrator's context
  small; a separate planner on the same model as its worker gains
  nothing. `work/` is Markdown that the human reads in a diff and any
  agent reads without a tool: with 2 to 4 slots the orchestrator assigns
  every task, so no atomic claim is needed ([Long
  projects](docs/projects.md)). Reconsider if many agents must claim
  their own tasks at once, which favors beads or Backlog.md, or if a
  planner on a stronger model is the common setup.
- **The loop guard is our own.** pi-warden's notice of a repeated
  failing call reaches only the user, and the pi loop-guard extensions
  have one author and a few stars each. Reconsider if pi-warden or pi
  ships a guard the model sees.
- **Memory is files, with no server.** A memory server that every session
  reaches would let an online session read what offline ones stored and
  plant what they recall, and it adds a container, an image pin, and
  extraction requests on the model. Reconsider if a memory server
  separates access per project and per session.
- **Web search needs `--egress`, with no SearXNG.** A search service
  that offline sessions reach would relay them to the internet.
  Reconsider for a search index that needs no route out.

### Skills and stacks

- **No repository skills.** Every skill an agent sees is a selected
  skill of a skill source or a private one; generic advice belongs to a
  skill source, and a claim about what leaves the machine to the
  documentation, where `--cloud` qualifies it. Reconsider for a
  feature-specific instruction that no manifest `note` can carry.
- **`core` is the default skill set.** It holds only `orchestrating`, which
  [Long projects](docs/projects.md) runs on, so a first session pays for one
  skill description. Reconsider if that description costs more context on a
  27B model than the skill returns.
- **Skills are selected per start, and a start fetches only what it
  lacks.** `--skills` or `--skill-sets` replaces both settings, so a start
  loads what was typed. A start with every skill present needs no network,
  and a copy off its pin warns instead of blocking an offline start.
  Reconsider if adding to the settings for one start is needed more often
  than replacing them.
- **A stack replaces the whole selection, for one start.** `--stack` is
  refused with `--features`, `--skills`, or `--skill-sets`, so neither
  the stack nor a flag is dropped silently. There is no `LLM_STACK`
  setting, which would overlap `LLM_FEATURES` and the skill settings,
  and a stack names no profile, which depends on the GPU, not the
  project. Reconsider if starts often need a stack plus one more feature
  or skill.

### Routes out and credentials

- **Filtered egress is a Squid forward proxy per session, the session's
  only route out.** A client that ignores the proxy settings gets no
  connection instead of a bypass; the proxy has no denylist mode
  ([Session proxy](docs/privacy.md#session-proxy)). It never terminates
  TLS: interception needs a CA per session that every toolchain in the
  image trusts, and breaks tools that pin certificates. No value bypasses
  it: SSH remotes, other ports, UDP, the LAN, and host services stay on
  the host. Squid has the largest community of the forward proxies
  considered; its image is Debian's package on the agent's base image,
  because a default rootless Podman cannot pull the prebuilt one.
  Reconsider when a credential forwarder is needed, when Squid loses a
  behavior `squid.conf` relies on, or when work the host does must run in
  a session.
- **`--cloud` takes an `--egress` value and has no default.** The
  allowlists decide where the session connects and which lines of the keys
  file it gets ([Cloud providers](docs/agents.md#cloud-providers)), and a
  default would have to pick a provider for the user. Reconsider a default
  when [Validation](docs/validation.md#status) dates a real-key answer
  through an allowlist on every engine column.
- **A session gets only its allowlists' key and token lines, as a copy.**
  A session for one provider cannot read another provider's key, and Git
  reads its token through a credential helper, never the environment ([Git
  over HTTPS](docs/agents.md#git-over-https)). The allowlists are the one
  provider table: pi's variable names change with `PI_VERSION`, and a
  contract test holds each list's `keys` to `cloud-keys.env.example`.
  Reconsider when a sidecar that injects the credential is proven on both
  engines with a real key.
- **No renderer entry for a cloud provider.** The pinned pi bundles
  each provider's endpoint, dialect, and model catalogue and offers a
  provider when its key variable is set. Reconsider if a pi version drops
  its bundled catalogues.
