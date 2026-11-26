"""Print the retained agent transcripts as one line per event (`transcripts`).

Where `stats` aggregates usage numbers and never reads content, this
module shows one session at a time, turn by turn: the first line of each
prompt and answer, every tool call with its main argument, failed tool
calls, compactions, changes of model and thinking level, and each
answer's context, output tokens, and stop reason. With `follow`, it keeps
printing what the agents append, subagent children included.

Transcripts are agent output. Each file is opened through
`stats.transcripts.open_transcript` (a regular file below the agents
directory, nothing followed), a line longer than its LINE_LIMIT is
skipped, and every printed field is cut to one line with control and
format characters replaced, so a transcript cannot move the cursor,
recolor, or retitle the terminal it is printed to. pi-subagents' redacted
copies of child transcripts (`subagent-artifacts`) are skipped; the child
transcripts themselves are read.
"""

from __future__ import annotations

import json
import os
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO

from . import TokenCrateError
from .agenthome import AGENTS, agent_home_name
from .stats.transcripts import (
    LINE_LIMIT,
    integer,
    level_name,
    open_transcript,
    read_request,
    sessions_directory,
    timestamp,
)

POLL_SECONDS = 1.0
# The longest printed field; prompts, answers, and arguments are cut there.
WIDTH = 160
ARTIFACTS = "subagent-artifacts"
# The arguments that name what a tool call acts on, in order of preference.
MAIN_ARGUMENTS = ("path", "command", "pattern", "query", "url", "agent")


@dataclass
class Cursor:
    """How far one transcript has been printed."""

    offset: int = 0
    # Inside a line longer than LINE_LIMIT, which is skipped to its end.
    skipping: bool = False
    # The provider and model of the last answer, printed when it changes.
    model: str = ""
    announced: bool = False


@dataclass(frozen=True)
class Selection:
    """Which transcripts: one agent or both, the homes of one project or of
    all, and the ones written to at or after `since` (epoch seconds)."""

    agents_dir: Path
    agent: str = ""
    project: Path | None = None
    since: float | None = None

    def homes(self) -> list[tuple[str, Path]]:
        agents = [self.agent] if self.agent else list(AGENTS)
        if self.project is None:
            return [(agent, self.agents_dir / agent) for agent in agents]
        return [(agent, self.agents_dir / agent / agent_home_name(self.project)) for agent in agents]

    def files(self) -> list[Path]:
        found = []
        for agent, base in self.homes():
            pattern = f"{sessions_directory(agent)}/**/*.jsonl"
            if self.project is None:
                pattern = "*/" + pattern
            found += [path for path in base.glob(pattern) if ARTIFACTS not in path.parts]
        return sorted(found, key=order)

    def describe(self) -> str:
        where = f"for {self.project}" if self.project else f"below {self.agents_dir}"
        when = (
            f" written since {datetime.fromtimestamp(self.since).isoformat(timespec='seconds')}" if self.since else ""
        )
        return f"{self.agent + ' ' if self.agent else ''}transcripts {where}{when}"


def order(path: Path) -> tuple[str, ...]:
    """A session before its children: pi-subagents writes them below a
    directory named like the session's own file, without `.jsonl`."""
    return (*path.parts[:-1], path.name.removesuffix(".jsonl"))


def clean(value: object, width: int = WIDTH) -> str:
    """`value` as one printable line of at most `width` characters."""
    text = "".join(" " if unicodedata.category(character)[0] == "C" else character for character in str(value))
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 3] + "..."


def text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return " ".join(
        part["text"]
        for part in content
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
    )


def first_line(text: str) -> str:
    stripped = text.strip()
    return stripped.splitlines()[0] if stripped else ""


def main_argument(arguments: object) -> str:
    if not isinstance(arguments, dict):
        return ""
    for key in MAIN_ARGUMENTS:
        if isinstance(arguments.get(key), str):
            return arguments[key]
    if isinstance(arguments.get("tasks"), list):
        return f"{len(arguments['tasks'])} tasks"
    return json.dumps(arguments, ensure_ascii=False)[:WIDTH]


def describe(entry: dict, cursor: Cursor) -> list[str]:
    """The printed lines of one transcript entry; none for the entries
    nobody reads in a log (session headers, extension data, results of
    tool calls that worked)."""
    kind = entry.get("type")
    if kind == "compaction":
        return [f"-- compaction of {integer(entry.get('tokensBefore'))} tokens"]
    if kind == "thinking_level_change":
        return [f"-- thinking level {level_name(entry.get('thinkingLevel'))}"]
    message = entry.get("message") if kind == "message" else None
    if not isinstance(message, dict):
        return []
    role = message.get("role")
    if role == "user":
        return [f"user: {clean(first_line(text_of(message.get('content'))))}"]
    if role == "toolResult":
        if message.get("isError") is not True:
            return []
        return [
            f"   ! {clean(message.get('toolName'), 40)} failed: {clean(first_line(text_of(message.get('content'))))}"
        ]
    if role != "assistant":
        return []
    lines = []
    model = clean(f"{message.get('provider') or '?'}/{message.get('model') or '?'}", 80)
    if model != cursor.model:
        cursor.model = model
        lines.append(f"-- model {model}")
    content = message.get("content")
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str) and part["text"].strip():
            lines.append(f"says: {clean(first_line(part['text']))}")
        elif part.get("type") == "toolCall":
            lines.append(f"-> {clean(part.get('name'), 40)} {clean(main_argument(part.get('arguments')))}")
    request = read_request(message)
    if request is not None:
        lines.append(f"   ({request.context} context, {request.output} out, {clean(request.stop_reason, 20)})")
    else:
        lines.append(
            f"   (no usage, {clean(message.get('stopReason') or '?', 20)}: {clean(message.get('errorMessage') or '')})"
        )
    return lines


def label(path: Path, agents_dir: Path) -> str:
    """The project's home without its digest, and a child's id."""
    relative = path.relative_to(agents_dir)
    home = relative.parts[1].rsplit("-", 1)[0]
    if path.parent.name.startswith("run-"):
        return clean(f"{home} child {path.parent.parent.name[:8]}", 60)
    return clean(home, 60)


def entries(path: Path, cursor: Cursor, root: Path, final: bool) -> list[dict]:
    """The whole lines appended since the cursor, as entries. A line still
    being written waits for the next read, unless `final` (no next read),
    when it is parsed as it is; a line that is not an entry is skipped."""
    found = []
    with open_transcript(path, root) as handle:
        raw = handle.buffer
        if os.fstat(raw.fileno()).st_size < cursor.offset:
            # Rewritten in place: start over.
            cursor.offset, cursor.skipping = 0, False
        raw.seek(cursor.offset)
        while line := raw.readline(LINE_LIMIT):
            if not line.endswith(b"\n") and len(line) < LINE_LIMIT and not final:
                break
            cursor.offset += len(line)
            if cursor.skipping or (not line.endswith(b"\n") and len(line) >= LINE_LIMIT):
                cursor.skipping = not line.endswith(b"\n")
                continue
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(entry, dict):
                found.append(entry)
    return found


def print_new(path: Path, cursor: Cursor, selection: Selection, root: Path, out: TextIO, final: bool) -> None:
    for entry in entries(path, cursor, root, final):
        lines = describe(entry, cursor)
        if not lines:
            continue
        if not cursor.announced:
            cursor.announced = True
            out.write(f"== {clean(path.relative_to(selection.agents_dir), 400)}\n")
        at = timestamp(entry.get("timestamp"))
        clock = time.strftime("%H:%M:%S", time.localtime(at)) if at is not None else "--:--:--"
        prefix = f"[{clock} {label(path, selection.agents_dir)}]"
        out.writelines(f"{prefix} {line}\n" for line in lines)
    out.flush()


def modified(path: Path) -> float | None:
    try:
        return os.stat(path, follow_symlinks=False).st_mtime
    except OSError:
        return None


def show(selection: Selection, out: TextIO) -> None:
    """Every selected transcript once, each whole, a session before its children."""
    root = Path(os.path.realpath(selection.agents_dir))
    printed = False
    for path in selection.files():
        changed = modified(path)
        if changed is None or (selection.since is not None and changed < selection.since):
            continue
        cursor = Cursor()
        try:
            print_new(path, cursor, selection, root, out, final=True)
        except OSError:
            continue
        printed = printed or cursor.announced
    if not printed:
        raise TokenCrateError(f"no {selection.describe()} with an entry to show")


def follow(
    selection: Selection,
    out: TextIO,
    *,
    sleep: Callable[[float], None] = time.sleep,
    rounds: int | None = None,
) -> int:
    """Print what the agents append, until Ctrl-C. A transcript that exists
    at the start is printed from its end, or whole when it was written at
    or after `since`; one that appears later is printed whole. `rounds`
    bounds the polls for tests."""
    root = Path(os.path.realpath(selection.agents_dir))
    cursors: dict[Path, Cursor] = {}
    first = True
    try:
        while rounds is None or rounds > 0:
            for path in selection.files():
                if path not in cursors:
                    changed = modified(path)
                    if changed is None:
                        continue
                    cursors[path] = Cursor()
                    if first and (selection.since is None or changed < selection.since):
                        # pi appends whole lines, so the end is a line start.
                        cursors[path].offset = os.stat(path, follow_symlinks=False).st_size
                try:
                    print_new(path, cursors[path], selection, root, out, final=False)
                except OSError:
                    # Gone, or replaced by something that is not a transcript.
                    cursors.pop(path, None)
            first = False
            if rounds is not None:
                rounds -= 1
                if rounds == 0:
                    break
            sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        pass
    return 0
