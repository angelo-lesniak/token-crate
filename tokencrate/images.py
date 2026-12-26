"""The images this checkout builds, and when a start builds one.

An image is a function of its Dockerfile, the arguments of its build, and the
files its Dockerfile copies. `build` reads those once, labels the image with their
digest (INPUTS_LABEL), and builds only when the engine has no image of that
name with that label. The engine gets a build context of exactly the bytes
that were read, so nothing outside the digest can reach an image, and an edit
during a build cannot end up under the digest of the text before it. The
engine names an image when its build is complete, so a failed or interrupted
one leaves the name as it was.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from . import TokenCrateError, devices
from .engine import DEVICE_BACKENDS, Engine
from .env import LLAMA_TAG_KEYS, Settings, load_pins

INPUTS_LABEL = "io.tokencrate.inputs"
IGNORE_FILE = ".dockerignore"


@dataclass(frozen=True)
class Image:
    name: str
    # Relative to the repository root, as the paths it copies are.
    dockerfile: str
    arguments: tuple[tuple[str, str], ...]
    # The stage to build; empty: the last one.
    target: str = ""


class Entry(NamedTuple):
    """One path of a build context: its `st_mode` (type and permissions)
    and a file's content or a link's target."""

    mode: int
    data: bytes = b""


def _pinned(settings: Settings, *keys: str) -> tuple[tuple[str, str], ...]:
    path = settings.root / "pins.env"
    pins = load_pins(path)
    if missing := [key for key in keys if key not in pins]:
        raise TokenCrateError(f"pins file must define {', '.join(missing)}: {path}")
    return tuple((key, pins[key]) for key in keys)


def llama(settings: Settings, device: str) -> Image:
    """The llama.cpp image of the model services on `device`: one
    Dockerfile, with the pins of the device's backend."""
    if device == "amd":
        node = devices.vendor_render_node("amd", "a model service on amd", devices.DRM_CLASS, devices.DRI_DIRECTORY)
        backend, _ = devices.amd_backend(
            settings.amd_backend, node, devices.KFD, devices.KFD_TOPOLOGY, devices.DRM_CLASS
        )
    else:
        backend = DEVICE_BACKENDS[device]
    key = LLAMA_TAG_KEYS[backend]
    (_, tag), (_, digest) = _pinned(settings, key, key.removesuffix("_TAG") + "_DIGEST")
    return Image(
        f"tokencrate/llama:{tag}",
        "services/llama/Dockerfile",
        (("LLAMA_CPP_TAG", tag), ("LLAMA_CPP_DIGEST", digest)),
    )


def agent(settings: Settings, features_tag: str) -> Image:
    """The pi image of one feature selection, from the Dockerfile
    `features.render` wrote for it. The selection's tag is part of the
    name, so images of different selections coexist."""
    pins = _pinned(settings, "NODE_TAG", "NODE_DIGEST", "PI_VERSION")
    values = dict(pins)
    return Image(
        f"tokencrate/agent-pi:{values['PI_VERSION']}-node{values['NODE_TAG']}-{features_tag}",
        f"build/agents/pi/{features_tag}/Dockerfile",
        pins,
        "agent",
    )


def session_proxy(settings: Settings) -> Image:
    pins = _pinned(settings, "NODE_TAG", "NODE_DIGEST", "SQUID_VERSION")
    return Image(f"tokencrate/session-proxy:node{dict(pins)['NODE_TAG']}", "services/egress/Dockerfile", pins)


def node(settings: Settings) -> str:
    """The upstream Node image, which the publishers run their scripts on."""
    pins = dict(_pinned(settings, "NODE_TAG", "NODE_DIGEST"))
    return f"docker.io/library/node:{pins['NODE_TAG']}@sha256:{pins['NODE_DIGEST']}"


def copied(dockerfile: str) -> list[str]:
    """The sources of every COPY and ADD that reads the build context, in
    order. A glob, a variable, a URL, a heredoc, and the JSON form are
    refused; a `RUN --mount=type=bind` finds only what a COPY names."""
    sources: list[str] = []
    instructions = re.sub(r"(?m)^[ \t]*#.*\n", "", dockerfile).replace("\\\n", " ")
    for line in instructions.splitlines():
        instruction, *words = line.split() or [""]
        if instruction.upper() not in ("COPY", "ADD") or any(word.startswith("--from=") for word in words):
            continue
        paths = [word for word in words if not word.startswith("--")]
        # The JSON form may be one word, which is no destination.
        for path in paths[:-1] or paths:
            if re.search(r"[\[*?$]|<<|://", path):
                raise TokenCrateError(f"an image cannot copy {path}: only a plain path is supported")
            # Rooted, so that no `..` leaves the context, as the engines read it.
            sources.append(posixpath.normpath(f"/{path}")[1:])
    return sources


def ignore_rule(text: str) -> Callable[[str], bool]:
    """Whether a .dockerignore of this text leaves a path out of the build
    context: the last pattern that matches the path or a directory above
    it decides, and `!` takes a path back in. Character classes and
    escapes are refused."""
    wildcards = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    rules = []
    for line in text.splitlines():
        pattern = line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        if re.search(r"[\[\\]", pattern):
            raise TokenCrateError(f"{IGNORE_FILE}: character classes and escapes are not supported: {pattern}")
        keep = pattern.startswith("!")
        parts = re.split(r"(\*\*/|\*\*|\*|\?)", posixpath.normpath(pattern.removeprefix("!")).lstrip("/"))
        expression = "".join(wildcards.get(part) or re.escape(part) for part in parts)
        rules.append((keep, re.compile(f"{expression}(?:/.*)?", re.DOTALL)))

    def ignored(path: str) -> bool:
        return not next((keep for keep, rule in reversed(rules) if rule.fullmatch(path)), True)

    return ignored


def read_context(root: Path, sources: list[str]) -> dict[str, Entry]:
    """Every path of the sources by its name below `root`, without what
    .dockerignore leaves out (a left-out directory with all it holds); a
    source it leaves out whole is refused."""
    ignore_file = root / IGNORE_FILE
    ignored = ignore_rule(ignore_file.read_text(encoding="utf-8") if ignore_file.is_file() else "")
    entries: dict[str, Entry] = {}

    def read(name: str) -> None:
        if ignored(name):
            return
        path = root / name
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            entries[name] = Entry(mode)
            for child in sorted(os.listdir(path)):
                read(f"{name}/{child}")
        elif stat.S_ISLNK(mode):
            entries[name] = Entry(mode, os.fsencode(os.readlink(path)))
        elif stat.S_ISREG(mode):
            entries[name] = Entry(mode, path.read_bytes())
        else:
            raise TokenCrateError(f"an image cannot copy {path}: not a file, directory, or link")

    for source in sources:
        if not source or ignored(source):
            raise TokenCrateError(f"an image cannot copy {source or '.'}: {IGNORE_FILE} leaves it out")
        read(source)
    return entries


def write_context(directory: Path, entries: dict[str, Entry]) -> None:
    for name, entry in entries.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if stat.S_ISDIR(entry.mode):
            path.mkdir(exist_ok=True)
        elif stat.S_ISLNK(entry.mode):
            path.symlink_to(os.fsdecode(entry.data))
        else:
            path.write_bytes(entry.data)
    # Last, and the deepest first: a directory may be read-only.
    for name, entry in reversed(entries.items()):
        if not stat.S_ISLNK(entry.mode):
            (directory / name).chmod(stat.S_IMODE(entry.mode))


def build_arguments(engine: Engine, image: Image, directory: Path, digest: str) -> list[str]:
    """The whole engine command; `directory` holds the Dockerfile and the
    context."""
    return [
        "build",
        # Podman's default image format drops the Dockerfile's SHELL, and
        # with it `pipefail`.
        *(("--format", "docker") if engine.name == "podman" else ()),
        *("--file", str(directory / "Dockerfile"), "--tag", image.name),
        *("--label", f"{INPUTS_LABEL}={digest}"),
        *(word for key, value in image.arguments for word in ("--build-arg", f"{key}={value}")),
        *(("--target", image.target) if image.target else ()),
        str(directory / "context"),
    ]


def inputs_digest(engine: Engine, image: Image, dockerfile: str, entries: dict[str, Entry]) -> str:
    # The command without what differs per build: a changed or added
    # option is an input like any other.
    command = build_arguments(engine, image, Path(), "")
    files = {name: (entry.mode, hashlib.sha256(entry.data).hexdigest()) for name, entry in entries.items()}
    document = json.dumps([dockerfile, command, files], sort_keys=True)
    return hashlib.sha256(document.encode()).hexdigest()


def built_from(engine: Engine, name: str) -> str:
    """The inputs digest of the engine's image of that name; empty without
    the image or the label."""
    template = f'{{{{index .Config.Labels "{INPUTS_LABEL}"}}}}'
    result = engine.command("image", "inspect", "--format", template, name, capture=True, check=False)
    return "" if result.returncode else result.stdout.strip()


def build(engine: Engine, image: Image) -> None:
    """Build the image unless the engine has it from the same inputs."""
    root = engine.settings.root
    try:
        dockerfile = (root / image.dockerfile).read_text(encoding="utf-8")
        entries = read_context(root, copied(dockerfile))
    except OSError as error:
        raise TokenCrateError(
            f"cannot read what the image {image.name} is built from: {error.filename} ({error.strerror})"
        ) from None
    digest = inputs_digest(engine, image, dockerfile, entries)
    if built_from(engine, image.name) == digest:
        return
    print(f"Building the image {image.name}.", flush=True)
    with tempfile.TemporaryDirectory(prefix="tokencrate-build-") as scratch:
        directory = Path(scratch)
        (directory / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        context = directory / "context"
        context.mkdir()
        write_context(context, entries)
        result = engine.command(*build_arguments(engine, image, directory, digest), check=False)
    if result.returncode:
        raise TokenCrateError(f"building the image {image.name} failed (status {result.returncode})")
