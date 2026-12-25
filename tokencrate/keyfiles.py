"""The key files a session gets lines of: their mode and line rules, the
cloud keys file (`LLM_CLOUD_KEYS_FILE`) and the allowlists' `keys`, the
Git tokens file (`LLM_GIT_TOKENS_FILE`) and the forge host of each line,
and the per-session copy that holds only the lines one session gets.

A key file is refused when it is not a regular file or group or others
have any access to it (`mode_problem`), judged on the file `read_lines`
opened: a symlink is followed, and the mode of the file it names counts.
Its lines are the .env grammar: one NAME=value line per key, blank and `#`
lines skipped, matching quotes around a value removed, nothing expanded, a
carriage return refused. A copy holds each value as read, unquoted once:
the entrypoint and the Git credential helper take a copy's value as it
stands. A refusal names the file, the line number, and the variable when
it has one, never a value. A value never reaches a message, a log, or an
object's repr.
"""

from __future__ import annotations

import itertools
import os
import re
import shutil
import stat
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
# Where a `--cloud` session's copy of its cloud key lines is mounted,
# read-only; the entrypoint exports its lines.
CLOUD_KEYS_MOUNT_TARGET = "/etc/tokencrate/cloud-keys"
# Group and others: read, write, or execute. Write counts with read: a
# line someone else writes in reaches every session that gets the file's
# lines (a token or key of their account, a provider's address).
SHARED_BITS = 0o077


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


def mode_problem(path: Path, label: str, info: os.stat_result | None = None) -> str:
    """Why a key file's mode is refused, or empty: group or others have
    access (SHARED_BITS). `info` is the opened file's (`read_lines`, which
    refuses the start); without it the path's, which `doctor` reports."""
    if info is None:
        try:
            info = os.stat(path)
        except OSError:
            return ""
    mode = stat.S_IMODE(info.st_mode)
    if not mode & SHARED_BITS:
        return ""
    return f"{label} {path} is open to group or others (mode {mode:04o}); run: chmod 600 {path}"


def read_lines(path: Path, label: str) -> list[KeyLine]:
    """The NAME=value lines of a key file, by the module's rules. Its type
    and mode come from the opened file (`os.fstat`), so the file checked
    is the file read; O_NONBLOCK keeps a FIFO from blocking the open."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise TokenCrateError(f"{label} is not a regular file: {path}")
            if problem := mode_problem(path, label, info):
                raise TokenCrateError(problem)
            with open(descriptor, "rb", closefd=False) as file:
                text = file.read().decode("utf-8")
        finally:
            os.close(descriptor)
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


def cloud_keys(path: Path) -> list[KeyLine]:
    """The lines of the cloud keys file. A GIT_TOKEN_ line is refused, as
    the entrypoint refuses it in the copy; the names the image owns are
    the entrypoint's to refuse."""
    label = "the cloud keys file"
    lines = read_lines(path, label)
    for line in lines:
        if line.name.startswith(GIT_TOKEN_PREFIX):
            raise TokenCrateError(
                f"{label} line {line.number} sets {line.name}; a Git token belongs in the Git tokens file "
                "(LLM_GIT_TOKENS_FILE)"
            )
    return lines


def session_cloud_keys(path: Path, policy: allowlists.Policy) -> SessionKeys:
    """A `--cloud` start's copy of the cloud keys file: in report mode,
    which reaches every host, every line; otherwise the lines whose
    variable a selected allowlist names in `keys`. A provider without a
    line is left out, and the copy may hold none."""
    lines = cloud_keys(path)
    if policy.mode != "report":
        wanted = set(policy.keys)
        lines = [line for line in lines if line.name in wanted]
    return SessionKeys("cloud-keys", CLOUD_KEYS_MOUNT_TARGET, tuple(lines))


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
    """Write each copy, an empty one too, into a fresh private directory
    (mode 0700, files 0600, as hygiene); no copy: no directory. A line is
    written as NAME=value with the value `read_lines` gave, which its
    readers take as it stands."""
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
