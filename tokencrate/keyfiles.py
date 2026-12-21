"""The key files a session gets lines of: their line rules, the Git
tokens file (`LLM_GIT_TOKENS_FILE`) and the forge host of each line, and
the per-session copy that holds only the lines one session gets.

A key file is read the way the entrypoint reads the cloud keys file: one
NAME=value line per key, blank and `#` lines skipped, matching quotes
around a value removed, nothing expanded, a carriage return refused. A
refusal names the file, the line number, and the variable, never a value.
A value never reaches a message, a log, or an object's repr.
"""

from __future__ import annotations

import itertools
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import TokenCrateError, allowlists
from .files import write_atomic

NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
BLANK_RE = re.compile(r"^\s*(#|$)")
GIT_TOKEN_PREFIX = "GIT_TOKEN_"
GIT_TOKEN_RE = re.compile(rf"^{GIT_TOKEN_PREFIX}[A-Z0-9][A-Z0-9_]*$")
# The most `_` of a variable whose host spellings are checked (2**16).
SPELLING_LIMIT = 16
# Where a session's copy of its Git token lines is mounted, read-only; the
# entrypoint points the credential helper at it.
GIT_TOKENS_MOUNT_TARGET = "/etc/tokencrate/git-tokens"


@dataclass(frozen=True)
class KeyLine:
    """One NAME=value line of a key file; `number` counts from 1."""

    number: int
    name: str
    value: str = field(repr=False)


@dataclass(frozen=True)
class SessionKeys:
    """The key lines one session gets: written to its private directory
    as `filename` (`write_copies`) and mounted read-only at `target`."""

    filename: str
    target: str
    lines: tuple[KeyLine, ...] = field(repr=False)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(line.name for line in self.lines)


def read_lines(path: Path, label: str) -> list[KeyLine]:
    """The NAME=value lines of a key file, by the module's rules."""
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise TokenCrateError(f"{label} {path} is not UTF-8 text") from None
    except OSError as error:
        raise TokenCrateError(f"{label} {path} could not be read: {error.strerror}") from None
    found = []
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    for number, line in enumerate(lines, 1):
        if BLANK_RE.match(line):
            continue
        if "\r" in line:
            raise TokenCrateError(f"{label} line {number} has a carriage return; use LF line endings")
        name, equals, value = line.partition("=")
        if not equals or not NAME_RE.fullmatch(name):
            raise TokenCrateError(f"{label} line {number} is not NAME=value")
        value = value.rstrip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        found.append(KeyLine(number, name, value))
    return found


def git_token_name(host: str) -> str:
    """The variable of a forge host's token: the host upper-cased, with
    `.` and `-` as `_` (github.com: GIT_TOKEN_GITHUB_COM)."""
    return GIT_TOKEN_PREFIX + host.upper().replace(".", "_").replace("-", "_")


def git_tokens(path: Path) -> list[KeyLine]:
    """The lines of the Git tokens file: each a GIT_TOKEN_<HOST> with a
    token, each variable once."""
    label = "the Git tokens file"
    seen: dict[str, int] = {}
    lines = read_lines(path, label)
    for line in lines:
        if not GIT_TOKEN_RE.fullmatch(line.name):
            raise TokenCrateError(
                f"{label} line {line.number} sets {line.name}; it holds only GIT_TOKEN_<HOST> lines "
                "(GIT_TOKEN_GITHUB_COM for github.com)"
            )
        if not line.value:
            raise TokenCrateError(f"{label} line {line.number} sets {line.name} to nothing")
        if line.name in seen:
            raise TokenCrateError(f"{label} line {line.number} sets {line.name} again (line {seen[line.name]})")
        seen[line.name] = line.number
    return lines


def spellings(name: str) -> list[str]:
    """Every host name a GIT_TOKEN_ variable stands for: each `_` read as
    `.` or `-`, lower-cased, kept when it is a host name."""
    parts = name.removeprefix(GIT_TOKEN_PREFIX).lower().split("_")
    if len(parts) - 1 > SPELLING_LIMIT:
        raise TokenCrateError(
            f"the Git tokens file sets {name}, whose host has more than {SPELLING_LIMIT} '.' or '-' to check"
        )
    found = []
    for separators in itertools.product(".-", repeat=len(parts) - 1):
        host = parts[0] + "".join(separator + part for separator, part in zip(separators, parts[1:], strict=True))
        if allowlists.HOST_RE.fullmatch(host):
            found.append(host)
    return found


def admits(host: str, entries: tuple[str, ...]) -> bool:
    """Whether a list of hosts admits `host`: a named host, or a
    wildcard's name and every name below it."""
    return any(
        host == entry or (entry.startswith("*.") and (host == entry[2:] or host.endswith(entry[1:])))
        for entry in entries
    )


def admitted_hosts(name: str, policy: allowlists.Policy) -> list[str]:
    """The hosts a GIT_TOKEN_ variable stands for that a policy admits and
    does not deny."""
    return [host for host in spellings(name) if admits(host, policy.hosts) and not admits(host, policy.deny)]


def session_git_tokens(path: Path, policy: allowlists.Policy) -> tuple[KeyLine, ...]:
    """The Git token lines of the hosts a filtered start's allowlists
    admit, minus the ones `deny` refuses; the file is read only for such a
    start. A line that stands for two admitted hosts (a-b.com and a.b.com)
    is refused: the helper would answer both with one token."""
    if policy.mode != "filtered" or not policy.hosts:
        return ()
    kept = []
    for line in git_tokens(path):
        hosts = admitted_hosts(line.name, policy)
        if len(hosts) > 1:
            raise TokenCrateError(
                f"the Git tokens file line {line.number} sets {line.name}, which stands for both {hosts[0]} and "
                f"{hosts[1]}, and this session's allowlists admit both; give such hosts separate sessions"
            )
        if hosts:
            kept.append(line)
    return tuple(kept)


def private_directory(directory: Path) -> Path:
    """The private directory beside a session's configuration directory
    (`session.session_names`), which the session proxy mounts: the
    session's key copies live here, mounted into its agent container
    alone."""
    return directory.with_name(f"{directory.name}.private")


def write_copies(directory: Path, copies: tuple[SessionKeys, ...]) -> None:
    """Write each copy into a fresh private directory (mode 0700, files
    0600, as hygiene); none: no directory."""
    shutil.rmtree(directory, ignore_errors=True)
    if not copies:
        return
    directory.mkdir(mode=0o700, parents=False)
    directory.chmod(0o700)
    for copy in copies:
        text = "".join(f"{line.name}={line.value}\n" for line in copy.lines)
        write_atomic(directory / copy.filename, text, mode=0o600)


def mount_arguments(directory: Path, copies: tuple[SessionKeys, ...]) -> tuple[str, ...]:
    """The `run` arguments that mount each copy read-only."""
    return tuple(item for copy in copies for item in ("-v", f"{directory / copy.filename}:{copy.target}:ro"))
