"""Features and browser UIs: reviewed manifests that add toolchains, pi
extensions, or a browser UI to the pi agent image.

A feature is a directory with a `feature.toml` (config/features/<name> in
the repository, local/features/<name> for private ones); a UI is a
directory with a `ui.toml` (config/uis/<name>, local/uis/<name>) in the
same vocabulary plus a required `[ui]` table. The user names the features
to load in LLM_FEATURES or with `--features`, a feature brings the
features it requires, and `ui <name>` adds one UI; the wrapper renders
the base pi stage plus one `agent` stage with every selected entry into
build/agents/pi/<tag>/, together with the files the entrypoint reads (the pi
package list, the tools note, the pi-lens configuration). The tag is a
digest of the selection, so images of different selections coexist and
parallel starts of different selections never share a render directory.
Nothing is installed at run time.

A manifest is code: its lines run as root while the image builds, with the
build's network access. The keys are a vocabulary that keeps a reviewer's
reading of a diff honest, not a sandbox.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import TokenCrateError
from .devices import PCI_VENDORS
from .names import NAME_RE, SHA256_RE, names_list, parse_list, read_toml, relative_path
from .names import description as read_description
from .skills import QUALIFIED, QUALIFIED_RE

MANIFEST = "feature.toml"
UI_MANIFEST = "ui.toml"
FEATURES_ROOT = "/opt/tokencrate/features"
UIS_ROOT = "/opt/tokencrate/uis"
HOME_SEED = "/opt/tokencrate/home-seed"
# Where a rendered stage puts the files the entrypoint reads.
PACKAGES_FILE = "/opt/tokencrate/pi-packages.txt"
NOTE_FILE = f"{HOME_SEED}/.pi/agent/AGENTS.md"
PI_LENS_FILE = "/opt/tokencrate/pi-lens.json"
# One script per selected entry with `check` lines; the containment check
# runs each as the container user.
CHECKS_DIR = "/opt/tokencrate/checks"
# True whichever way the session was started: the note cannot see the flag.
# The tools line names what the pi stage of services/agents/Dockerfile
# installs; pi's default tools search through bash.
NOTE_HEADER = (
    "This container has no internet unless the session was started with --egress or --cloud; "
    "without it, package installs (npm, pip, apt) fail. "
    "Try an install once before working around a missing package. "
    "With an allowlist only the listed hosts answer: `CONNECT tunnel failed, response 403`, "
    "`Proxy response (403)`, `ERR_PROXY_TUNNEL`, or a 403 from the proxy means the host is not allowed; "
    "do not retry, name the host to the user.\n"
    "`rg`, `fd` and `jq` are installed; prefer `rg` and `fd` over `grep` and `find`."
)
# Heads the selected features' `brings` lines, which follow NOTE_HEADER.
INVENTORY_HEADER = "This container has:"
# Per kind: the manifest file name, the directory below config/ and local/,
# and where the image holds an entry's files.
KINDS = {
    "feature": (MANIFEST, "features", FEATURES_ROOT),
    "ui": (UI_MANIFEST, "uis", UIS_ROOT),
}
PREFIXES = ("config", "local")

APT_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]*$")
ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
# Non-empty: an empty value renders `ENV PATH=${PATH}:`, whose trailing
# entry is the working directory, which the entrypoint has set to the project.
ENV_VALUE_RE = re.compile(r"^[^\s\"'\\$`]+$")
URL_RE = re.compile(r"^https://[A-Za-z0-9._~%+:/@-]+$")
ABSOLUTE_RE = re.compile(r"^/[A-Za-z0-9._+/@-]+$")
MODE_RE = re.compile(r"^0[0-7]{3}$")
SHA512_RE = re.compile(r"^[0-9a-f]{128}$")
KNOWN_KEYS = {
    "schema",
    "description",
    "apt",
    "asset",
    "npm",
    "env",
    "build",
    "check",
    "note",
    "brings",
    "pi_packages",
    "pi_lens",
    "ui",
    "requires",
    "skills",
    "pids_limit",
    "render_node",
    "egress",
}
ASSET_KEYS = {"url", "sha256", "sha512", "into", "strip", "mode", "members"}
UI_KEYS = {"command", "port", "state"}
UI_OPTIONAL_KEYS = {"host_port", "path"}
# A UI's name ends the names of its two containers, `tokencrate-ui-<name>`
# and `tokencrate-ui-forward-<name>`: a DNS label (63 characters), and no
# UI may name another UI's forwarder.
UI_NAME_RE = re.compile(r"^(?!forward-)[a-z0-9][a-z0-9-]{0,40}$")
# These CLI verbs cannot also name a UI.
UI_ACTIONS = ("list", "stop", "logs")
# The home directories an agent's own state occupies; a UI's state directory
# is a sibling of them, never one of them.
RESERVED_HOME_DIRECTORIES = {".", "..", ".pi", ".agents", ".config", ".local", ".cache"}
COMMAND_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# The path of the address `ui` prints: URL characters and the {project}
# placeholder, no fragment.
UI_PATH_RE = re.compile(r"^/(?:[A-Za-z0-9._~/?=&%+-]|\{project\})*$")
PROJECT_PLACEHOLDER = "{project}"
# An allowlist name, which `egress` lists and tokencrate/allowlists.py
# reads: no dot, since a token with a dot in an --egress value is a host.
EGRESS_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# The --egress values that are not lists, `report` and the retired `all`
# (allowlists.ALL_RETIRED): no allowlist or feature with an `egress` key may
# take them.
EGRESS_RESERVED = ("all", "report")
STATE_RE = re.compile(r"^\.?[A-Za-z0-9][A-Za-z0-9._-]*$")
# The process limit of an agent container (compose.yaml, x-agent-common,
# whose fallback is the same number); a selected entry's `pids_limit`
# raises it for that start.
AGENT_PIDS_LIMIT = 512
MAX_PIDS_LIMIT = 32768
# The vendors whose render node a feature may ask for (`render_node`), by
# the PCI vendor id sysfs reports. A key per vendor, not a device list: the
# NVIDIA card serves the model, and no manifest can hand it, or any other
# device, to an agent container.
RENDER_NODE_VENDORS = {"amd": PCI_VENDORS["amd"]}


@dataclass(frozen=True)
class Asset:
    """One `[[asset]]` entry: a download the build verifies and installs."""

    url: str
    sha256: str | None
    sha512: str | None
    into: str
    strip: int
    mode: str
    # How it is installed: extracted (`tar`, `zip`) or copied as one file.
    kind: str
    # The paths a zip asset extracts, so that the rest of a large archive
    # reaches no layer; empty: all of them.
    members: tuple[str, ...]


@dataclass(frozen=True)
class UiSpec:
    """A UI's `[ui]` table: the program `ui <name>` runs instead of `pi` (a
    name on the image's PATH, no arguments), the container port it listens
    on, the home directory that holds its state (the one UI path bound
    from the host per project), the host port it publishes by default
    (None: `--port`), and the path of the address `ui` prints, in which
    {project} stands for the project directory."""

    command: str
    port: int
    state: str
    host_port: int | None
    path: str = "/"


@dataclass(frozen=True)
class Feature:
    """A feature, or with `kind` "ui" a browser UI, which has `ui` set."""

    name: str
    directory: Path
    # The entry's directory relative to the repository root (the build context).
    source: str
    description: str
    apt: list[str] = field(default_factory=list)
    assets: list[Asset] = field(default_factory=list)
    npm: dict | None = None
    env: dict[str, str] = field(default_factory=dict)
    build: list[str] = field(default_factory=list)
    # What `smoke --agent` runs inside the container to prove the entry works
    # for the container user with no route out; the last line it prints is
    # the report. tests/test_features.py requires it of every shipped entry.
    check: list[str] = field(default_factory=list)
    note: str = ""
    # What the entry puts in the container for the model, in a few words;
    # one line of the inventory in the tools note.
    brings: str = ""
    pi_packages: list[str] = field(default_factory=list)
    pi_lens: dict = field(default_factory=dict)
    # A UI's `[ui]` table; None for a feature.
    ui: UiSpec | None = None
    kind: str = "feature"
    # The features selected with this one, and the skills it adds to the
    # skill selection as `<source>/<skill>`; a UI has neither.
    requires: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    # The agent container's process limit this entry needs; None: the default.
    pids_limit: int | None = None
    # The vendor (RENDER_NODE_VENDORS) whose GPU render node the agent
    # container gets; empty: none.
    render_node: str = ""
    # The allowlists `--egress <feature>` names (tokencrate/allowlists.py).
    egress: tuple[str, ...] = ()

    @property
    def target(self) -> str:
        return f"{KINDS[self.kind][2]}/{self.name}"


def fail(context: str, message: str) -> TokenCrateError:
    return TokenCrateError(f"{context}: {message}")


def expect_list_of_strings(table: dict, key: str, context: str) -> list[str]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise fail(context, f"{key} must be a list of strings")
    return value


def absolute_path(value: object, what: str, context: str) -> str:
    if not isinstance(value, str) or not ABSOLUTE_RE.fullmatch(value) or ".." in value.split("/"):
        raise fail(context, f"{what} must be an absolute path: {value!r}")
    return value


def asset_kind(url: str) -> str:
    """How an asset is installed: extracted (`tar`, `zip`) or copied as one file."""
    if url.endswith((".tar.gz", ".tgz")):
        return "tar"
    # Godot's export templates are a zip named .tpz.
    if url.endswith((".zip", ".tpz")):
        return "zip"
    return "file"


def read_asset(entry: dict, context: str) -> Asset:
    unknown = sorted(set(entry) - ASSET_KEYS)
    if unknown:
        raise fail(context, f"asset has unknown key(s): {', '.join(unknown)}")
    url = entry.get("url")
    if isinstance(url, str) and "@" in url.partition("://")[2].split("/", 1)[0]:
        raise fail(context, "asset url must not contain credentials")
    if not isinstance(url, str) or not URL_RE.fullmatch(url):
        raise fail(context, f"asset url must be an https URL of plain characters: {url!r}")
    sha256, sha512 = entry.get("sha256"), entry.get("sha512")
    if (sha256 is None) == (sha512 is None):
        raise fail(context, f"asset {url} needs exactly one of sha256 and sha512")
    if sha256 is not None and not (isinstance(sha256, str) and SHA256_RE.fullmatch(sha256)):
        raise fail(context, f"asset {url}: sha256 must be 64 hex characters")
    if sha512 is not None and not (isinstance(sha512, str) and SHA512_RE.fullmatch(sha512)):
        raise fail(context, f"asset {url}: sha512 must be 128 hex characters")
    into = absolute_path(entry.get("into"), "asset into", context)
    kind = asset_kind(url)
    strip = entry.get("strip", 0)
    if not isinstance(strip, int) or strip < 0 or (strip and kind != "tar"):
        raise fail(context, f"asset {url}: strip is a non-negative integer and applies to .tar.gz assets only")
    mode = entry.get("mode", "0644")
    if not isinstance(mode, str) or not MODE_RE.fullmatch(mode) or ("mode" in entry and kind != "file"):
        raise fail(context, f"asset {url}: mode is an octal mode such as 0755 and applies to plain files only")
    members = expect_list_of_strings(entry, "members", context)
    if members and kind != "zip":
        raise fail(context, f"asset {url}: members applies to .zip assets only")
    for member in members:
        relative_path(member, f"asset {url} members entry", context)
    return Asset(url, sha256, sha512, into, strip, mode, kind, tuple(members))


def read_npm(table: dict, directory: Path, context: str) -> dict | None:
    npm = table.get("npm")
    if npm is None:
        return None
    if not isinstance(npm, dict) or set(npm) - {"omit_peer"} or not isinstance(npm.get("omit_peer", False), bool):
        raise fail(context, "npm accepts only omit_peer (a boolean)")
    for required in ("package.json", "package-lock.json"):
        if not (directory / required).is_file():
            raise fail(context, f"npm needs {required} next to the manifest")
    return {"omit_peer": npm.get("omit_peer", False)}


def read_ui(table: dict, name: str, kind: str, context: str) -> UiSpec | None:
    ui = table.get("ui")
    if kind == "feature":
        if ui is not None:
            raise fail(context, "a feature has no [ui] table; a browser UI is a ui.toml below config/uis or local/uis")
        return None
    if ui is None:
        raise fail(context, "a UI needs a [ui] table")
    if name in UI_ACTIONS:
        raise fail(context, f"UI name {name!r} is reserved for a ui command")
    # The name goes into the containers' names, one of which resolves on
    # the ui network: a DNS label, and never a sibling's forwarder.
    if not UI_NAME_RE.fullmatch(name):
        raise fail(
            context,
            f"UI name {name!r} must be lowercase letters, digits, and hyphens, at most 41 characters, "
            "and not start with forward-",
        )
    if not isinstance(ui, dict) or not UI_KEYS <= set(ui) <= UI_KEYS | UI_OPTIONAL_KEYS:
        raise fail(context, "ui must be a table with command, port, and state, and at most host_port and path")
    if not isinstance(ui["command"], str) or not COMMAND_RE.fullmatch(ui["command"]):
        raise fail(context, f"ui command must be a program name without a path or arguments: {ui['command']!r}")
    for key in ("port", "host_port"):
        value = ui.get(key, 1024)
        if not isinstance(value, int) or isinstance(value, bool) or not 1024 <= value <= 65535:
            raise fail(context, f"ui {key} must be an integer between 1024 and 65535")
    state = ui["state"]
    if not isinstance(state, str) or not STATE_RE.fullmatch(state) or state in RESERVED_HOME_DIRECTORIES:
        raise fail(context, f"ui state must name one directory below the agent home, not the agent's own: {state!r}")
    path = ui.get("path", "/")
    if not isinstance(path, str) or not UI_PATH_RE.fullmatch(path):
        raise fail(
            context, f"ui path must start with / and hold URL characters and {PROJECT_PLACEHOLDER} only: {path!r}"
        )
    return UiSpec(ui["command"], ui["port"], state, ui.get("host_port"), path)


def read_manifest(directory: Path, source: str, kind: str = "feature") -> Feature:
    path = directory / KINDS[kind][0]
    context = str(path)
    table = read_toml(path, KNOWN_KEYS, context)
    name = directory.name
    if not NAME_RE.fullmatch(name):
        raise fail(context, f"unsafe {kind} name: {name}")
    description = read_description(table, context)

    apt = expect_list_of_strings(table, "apt", context)
    for package in apt:
        if not APT_RE.fullmatch(package):
            raise fail(context, f"apt package name is not a Debian package name: {package!r}")

    assets_raw = table.get("asset", [])
    if not isinstance(assets_raw, list) or not all(isinstance(item, dict) for item in assets_raw):
        raise fail(context, "asset must be an array of tables")
    assets = [read_asset(entry, context) for entry in assets_raw]

    env = table.get("env", {})
    if not isinstance(env, dict):
        raise fail(context, "env must be a table")
    for key, value in env.items():
        if not ENV_KEY_RE.fullmatch(key):
            raise fail(context, f"env key is not a variable name: {key!r}")
        if not isinstance(value, str) or not ENV_VALUE_RE.fullmatch(value):
            raise fail(context, f"env {key}: the value may not contain whitespace, quotes, or shell characters")

    build = expect_list_of_strings(table, "build", context)
    check = expect_list_of_strings(table, "check", context)
    for key, lines in (("build", build), ("check", check)):
        for line in lines:
            if not line.strip() or "\n" in line or line.lstrip().startswith("#"):
                raise fail(context, f"{key} lines must be single non-empty shell lines, not comments")

    note = table.get("note", "")
    if not isinstance(note, str):
        raise fail(context, "note must be a string")
    brings = table.get("brings", "")
    if not isinstance(brings, str) or "\n" in brings:
        raise fail(context, "brings must be a string of one line")

    pi_packages = [
        relative_path(item, "pi_packages entry", context)
        for item in expect_list_of_strings(table, "pi_packages", context)
    ]

    pi_lens = table.get("pi_lens", {})
    if not isinstance(pi_lens, dict):
        raise fail(context, "pi_lens must be a table")
    try:
        json.dumps(pi_lens)
    except TypeError:
        raise fail(context, "pi_lens is written as JSON and may not contain TOML dates or times") from None

    if kind == "ui" and {"requires", "skills", "brings", "egress"} & set(table):
        raise fail(context, "a UI has no requires, skills, brings, or egress; name them in a feature")
    requires = names_list(table, "requires", context, NAME_RE, "feature name")
    skills = names_list(table, "skills", context, QUALIFIED_RE, QUALIFIED)
    egress = names_list(table, "egress", context, EGRESS_NAME_RE, "allowlist name")
    # `--egress <feature>` reads the key, so the name must be one an
    # --egress value can carry.
    if egress and (not EGRESS_NAME_RE.fullmatch(name) or name in EGRESS_RESERVED):
        raise fail(context, f"--egress cannot name {name}, so its egress key would never apply; rename the feature")

    pids_limit = table.get("pids_limit")
    if pids_limit is not None and (
        not isinstance(pids_limit, int)
        or isinstance(pids_limit, bool)
        or not AGENT_PIDS_LIMIT <= pids_limit <= MAX_PIDS_LIMIT
    ):
        raise fail(context, f"pids_limit must be an integer from {AGENT_PIDS_LIMIT} to {MAX_PIDS_LIMIT}")
    render_node = table.get("render_node", "")
    if "render_node" in table and not (isinstance(render_node, str) and render_node in RENDER_NODE_VENDORS):
        raise fail(context, f"render_node must be one of: {', '.join(sorted(RENDER_NODE_VENDORS))}")

    return Feature(
        name,
        directory,
        source,
        description,
        apt,
        assets,
        read_npm(table, directory, context),
        dict(env),
        build,
        check,
        note.strip(),
        brings.strip(),
        pi_packages,
        pi_lens,
        read_ui(table, name, kind, context),
        kind,
        requires,
        skills,
        pids_limit,
        render_node,
        egress,
    )


def entry_directories(root: Path, name: str, kind: str = "feature") -> list[tuple[Path, str]]:
    """Where an entry of this kind and name exists below the checkout root:
    under config/, under local/, or both."""
    if not NAME_RE.fullmatch(name):
        raise TokenCrateError(f"unsafe {'UI' if kind == 'ui' else kind} name: {name}")
    manifest, folder, _ = KINDS[kind]
    found = []
    for prefix in PREFIXES:
        directory = root / prefix / folder / name
        if (directory / manifest).is_file():
            found.append((directory, f"{prefix}/{folder}/{name}"))
    return found


def catalog(root: Path, kind: str = "feature") -> dict[str, Feature]:
    """Every entry of the kind under config/ and local/, by name."""
    manifest, folder, _ = KINDS[kind]
    entries: dict[str, Feature] = {}
    for prefix in PREFIXES:
        base = root / prefix / folder
        if not base.is_dir():
            continue
        for directory in sorted(path for path in base.iterdir() if (path / manifest).is_file()):
            entries[directory.name] = load(root, directory.name, kind)
    return dict(sorted(entries.items()))


def load(root: Path, name: str, kind: str = "feature") -> Feature:
    """The named feature or UI. A UI and a feature never share a name: the
    image holds one check script per name."""
    found = entry_directories(root, name, kind)
    other = "ui" if kind == "feature" else "feature"
    if not found:
        if entry_directories(root, name, other):
            hint = f"start it with: bash bin/tokencrate ui {name}" if other == "ui" else "select it with --features"
            raise TokenCrateError(f"{name} is a {'UI' if other == 'ui' else 'feature'}, not a {kind}; {hint}")
        listing = "features list" if kind == "feature" else "ui list"
        raise TokenCrateError(f"unknown {'UI' if kind == 'ui' else kind}: {name} (run: bash bin/tokencrate {listing})")
    folder = KINDS[kind][1]
    if len(found) > 1:
        raise TokenCrateError(f"{kind} {name} exists in both config/{folder} and local/{folder}")
    if entry_directories(root, name, other):
        raise TokenCrateError(f"{name} names both a feature and a UI; rename one")
    directory, source = found[0]
    return read_manifest(directory, source, kind)


def load_feature(root: Path, name: str) -> Feature:
    return load(root, name, "feature")


def load_ui(root: Path, name: str) -> Feature:
    return load(root, name, "ui")


def select(root: Path, requested: str) -> list[Feature]:
    """The features named in `requested` (a comma-separated list) and every
    feature they require, each once, in a canonical order, so one set of
    features renders one image tag however it was named: a feature comes
    after the features it requires, whose tools its build lines may use,
    and otherwise in name order. Only the manifests the selection reaches
    are read."""
    reached: dict[str, Feature] = {}

    def visit(name: str, chain: tuple[str, ...]) -> None:
        if name in chain:
            cycle = " requires ".join((*chain[chain.index(name) :], name))
            raise TokenCrateError(f"features require each other: {cycle}")
        if name in reached:
            return
        try:
            entry = load_feature(root, name)
        except TokenCrateError as error:
            if not chain:
                raise
            raise TokenCrateError(f"feature {chain[-1]}: {error}") from None
        for required in entry.requires:
            visit(required, (*chain, name))
        reached[name] = entry

    for name in parse_list(requested, "feature"):
        visit(name, ())
    ordered: list[Feature] = []
    while reached:
        ready = min(name for name, entry in reached.items() if not reached.keys() & set(entry.requires))
        ordered.append(reached.pop(ready))
    return ordered


def pids_limit(selected: list[Feature]) -> int:
    """The process limit of an agent container that runs the selection:
    the default, or the highest `pids_limit` a selected entry asks for."""
    return max((AGENT_PIDS_LIMIT, *(entry.pids_limit for entry in selected if entry.pids_limit is not None)))


# --- Rendering ---------------------------------------------------------------


def run_lines(lines: list[str]) -> str:
    return "RUN " + " \\\n    && ".join(lines) + "\n"


def asset_lines(asset: Asset) -> list[str]:
    """Download to a fixed name, verify, install; the URL is only ever quoted."""
    algorithm, checksum = ("sha256", asset.sha256) if asset.sha256 else ("sha512", asset.sha512)
    download = {"tar": "/tmp/asset.tar.gz", "zip": "/tmp/asset.zip", "file": "/tmp/asset"}[asset.kind]
    lines = [f'curl -fsSL -o {download} "{asset.url}"', f'echo "{checksum}  {download}" | {algorithm}sum -c -']
    into = asset.into
    if asset.kind == "tar":
        strip = f" --strip-components={asset.strip}" if asset.strip else ""
        lines += [f"mkdir -p {into}", f"tar -xzf {download} -C {into}{strip}"]
    elif asset.kind == "zip":
        # unzip fails when the archive lacks a member.
        members = "".join(f" {member}" for member in asset.members)
        lines += [f"mkdir -p {into}", f"unzip -q {download}{members} -d {into}"]
    else:
        lines.append(f"install -D -m {asset.mode} {download} {into}")
    lines.append(f"rm -f {download}")
    return lines


# The registry sometimes answers an attestation request with "OK" instead of
# JSON, for minutes at a time, and npm stops with FETCH_ERROR before it has
# verified anything. Only that error is retried, four times
# over 7.5 minutes, each after clearing npm's cache; a package whose
# signature does not verify fails at once.
AUDIT_SIGNATURES = """\
for attempt in 1 2 3 4 5; do
  if audit=$(npm audit signatures 2>&1); then printf '%s\\n' "$audit"; break; fi
  printf '%s\\n' "$audit" >&2
  [[ $attempt -lt 5 && $audit == *"code FETCH_ERROR"* ]] || exit 1
  echo "npm audit signatures could not read the registry's answer; retrying in $((15 << attempt)) s" >&2
  npm cache clean --force
  sleep $((15 << attempt))
done"""


def render_feature(entry: Feature) -> str:
    """One feature or UI: variables, packages, and assets (which depend only
    on the manifest text) before the directory copy, so an edit to the
    manifest or another file of the entry does not repeat the downloads."""
    target = entry.target
    out = [f"\n# --- {'UI' if entry.kind == 'ui' else 'feature'} {entry.name}\n"]
    if entry.env:
        assignments = [
            f"PATH=${{PATH}}:{value}" if key == "PATH" else f"{key}={value}" for key, value in entry.env.items()
        ]
        out.append("ENV " + " \\\n    ".join(assignments) + "\n")
    if entry.apt:
        packages = " ".join(sorted(entry.apt))
        out.append(
            run_lines(
                [
                    "apt-get update",
                    f"apt-get install -y --no-install-recommends {packages}",
                    "rm -rf /var/lib/apt/lists/*",
                ]
            )
        )
    for asset in entry.assets:
        out.append(run_lines(asset_lines(asset)))
    out.append(f"COPY {entry.source} {target}\n")
    if entry.npm or entry.build:
        out.append(f"WORKDIR {target}\n")
        # The install and the build lines are one layer, so what a build line
        # removes from the install never reaches the image.
        lines = list(entry.build)
        if entry.npm:
            omit = " --omit=peer" if entry.npm["omit_peer"] else ""
            lines[:0] = [f"npm ci --ignore-scripts{omit}", AUDIT_SIGNATURES, "npm cache clean --force"]
        # JSON keeps real line breaks inside Bash's script: Dockerfile
        # continuations would let an inline comment swallow later steps.
        command = ["/bin/bash", "-e", "-o", "pipefail", "-c", "\n".join(lines)]
        out.append("RUN " + json.dumps(command) + "\n")
        out.append("WORKDIR /\n")
    return "".join(out)


def merge(base: dict, extra: dict) -> dict:
    merged = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def selection_tag(files: tuple[str, ...]) -> str:
    """A digest of the rendered files themselves, so that two renders with
    the same tag have the same content whatever produced them: a change to
    a manifest, to the base Dockerfile, or to the renderer changes the
    tag. An entry's other files reach the image through the build context,
    whose COPY layer the engine hashes itself, so an edit there rebuilds
    the image under the same tag."""
    digest = hashlib.sha256()
    for text in files:
        digest.update(text.encode() + b"\0")
    return digest.hexdigest()[:12]


@dataclass(frozen=True)
class Rendered:
    tag: str
    dockerfile: str
    packages: str
    note: str
    pi_lens: str
    # Entry name -> the check script; only entries with check lines.
    checks: dict[str, str]


def render_selection(base_dockerfile: str, selected: list[Feature]) -> Rendered:
    """The rendered files for one selection: the base Dockerfile plus one
    `agent` stage with every selected feature and UI, and the files the
    stage copies.

    A node_modules a maintainer left in an entry's directory is not part of it:
    .dockerignore keeps it out of the build context, so it reaches no
    image, and the manifest, not the directory, is what is rendered."""
    stage = [
        (
            "\n\n# The `agent` stage: the pi stage plus the selected features and UI,\n"
            "# rendered by the wrapper from the manifests under config/ and local/\n"
            "# (features/, uis/). Do not edit; edit a manifest.\n"
            "FROM pi AS agent\n"
        )
    ]
    packages: list[str] = []
    notes = [NOTE_HEADER]
    inventory = [f"- {entry.brings}" for entry in selected if entry.brings]
    if inventory:
        notes += [INVENTORY_HEADER, *inventory]
    pi_lens: dict = {}
    checks: dict[str, str] = {}
    for entry in selected:
        stage.append(render_feature(entry))
        packages += [f"{entry.target}/{package}" for package in entry.pi_packages]
        if entry.note:
            notes.append(entry.note)
        pi_lens = merge(pi_lens, entry.pi_lens)
        if entry.check:
            checks[entry.name] = (
                f"# Rendered from {entry.source}/{KINDS[entry.kind][0]} [check]; do not edit. Run by the\n"
                "# containment check as the container user, in a scratch directory.\n" + "\n".join(entry.check) + "\n"
            )
    # The Dockerfile names its own directory, so the tag is taken before
    # that line is written, over everything else the directory holds.
    stage.append("\n# The files the entrypoint and the containment check read, rendered from the selection.\n")
    dockerfile = base_dockerfile.rstrip("\n") + "".join(stage)
    files = (
        "".join(f"{package}\n" for package in packages),
        "\n".join(notes) + "\n",
        json.dumps(pi_lens, indent=2) + "\n",
    )
    tag = selection_tag((dockerfile, *files, *(f"{name}\0{script}" for name, script in sorted(checks.items()))))
    dockerfile += (
        f"COPY build/agents/pi/{tag}/pi-packages.txt {PACKAGES_FILE}\n"
        f"COPY build/agents/pi/{tag}/AGENTS.md {NOTE_FILE}\n"
        f"COPY build/agents/pi/{tag}/pi-lens.json {PI_LENS_FILE}\n"
        f"COPY build/agents/pi/{tag}/checks {CHECKS_DIR}\n"
    )
    return Rendered(tag, dockerfile, *files, checks)


def render(root: Path, build_dir: Path, selected: list[Feature]) -> str:
    """Write build/agents/pi/<tag>/{Dockerfile,pi-packages.txt,AGENTS.md,pi-lens.json}
    and checks/<name> below build_dir for the selection and return the tag.

    The tag is a digest of everything the files are a function of, so a
    directory of that name is complete: it is written beside its place
    and renamed into it, and a start that finds it does nothing. Parallel
    starts of one selection therefore never see a half-written render or
    remove each other's files."""
    base = (root / "services" / "agents" / "Dockerfile").read_text(encoding="utf-8")
    rendered = render_selection(base, selected)
    parent = build_dir / "agents" / "pi"
    output = parent / rendered.tag
    # The rename is atomic, so the Dockerfile's presence means the whole
    # directory. One without it was edited by hand: the rename replaces it
    # only when it is empty, and nothing here deletes a user's files. The
    # Dockerfile is checked last because a parallel start may rename its
    # render into place between the two looks.
    incomplete = TokenCrateError(f"build/agents/pi/{rendered.tag} has no Dockerfile; remove the directory and retry")
    if (output / "Dockerfile").is_file():
        return rendered.tag
    if output.is_dir() and any(output.iterdir()) and not (output / "Dockerfile").is_file():
        raise incomplete
    parent.mkdir(parents=True, exist_ok=True)
    # Named for .dockerignore: a staging directory a crash left behind must
    # not enter the build context.
    staging = Path(tempfile.mkdtemp(prefix=f".staging-{rendered.tag}-", dir=parent))
    try:
        # The build context is read by the engine; a temporary directory is
        # private by default.
        staging.chmod(0o755)
        (staging / "Dockerfile").write_text(rendered.dockerfile, encoding="utf-8")
        (staging / "pi-packages.txt").write_text(rendered.packages, encoding="utf-8")
        (staging / "AGENTS.md").write_text(rendered.note, encoding="utf-8")
        (staging / "pi-lens.json").write_text(rendered.pi_lens, encoding="utf-8")
        (staging / "checks").mkdir()
        for name, script in rendered.checks.items():
            (staging / "checks" / name).write_text(script, encoding="utf-8")
        try:
            staging.rename(output)
        except OSError:
            # Another start renamed its own render into place first.
            if not (output / "Dockerfile").is_file():
                raise incomplete from None
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return rendered.tag
