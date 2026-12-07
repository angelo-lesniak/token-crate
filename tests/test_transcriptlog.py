"""The `transcripts` command: the retained transcripts, one line per event."""

from __future__ import annotations

import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from tests.support import Scratch
from tokencrate import TokenCrateError, transcriptlog
from tokencrate.agenthome import agent_home_name

PROJECT = Path("/srv/project")
CWD_DIRECTORY = "--srv-project--"
STEM = "2026-09-21T16-00-00-000Z_a"


def entry(at: str = "16:00:00", **fields) -> str:
    return json.dumps({"timestamp": f"2026-09-21T{at}.000Z", **fields}) + "\n"


def message(role: str, at: str = "16:00:00", **fields) -> str:
    return entry(at, type="message", message={"role": role, **fields})


def answer(text: str, *calls: tuple[str, dict], stop: str = "toolUse", at: str = "16:00:10") -> str:
    content = [{"type": "thinking", "thinking": "HIDDEN-THOUGHT"}, {"type": "text", "text": text}]
    content += [{"type": "toolCall", "name": name, "arguments": arguments} for name, arguments in calls]
    usage = {"input": 500, "output": 100, "cacheRead": 1000, "cacheWrite": 0, "totalTokens": 1600}
    return message("assistant", at, provider="tokencrate", model="qwen", stopReason=stop, content=content, usage=usage)


SESSION = "".join(
    [
        entry(type="session", version=3, id="s", cwd=str(PROJECT)),
        entry(type="thinking_level_change", thinkingLevel="high"),
        message("user", content="Build the game\nwith three levels"),
        answer("Reading first.\nMore detail.", ("read", {"path": "src/main.js"}), ("bash", {"command": "ls\n-la"})),
        message(
            "toolResult",
            toolName="bash",
            isError=True,
            content=[{"type": "text", "text": "\x1b]0;owned\x07boom\x1b[2J"}],
        ),
        message("toolResult", toolName="read", isError=False, content=[{"type": "text", "text": "FILE-CONTENT"}]),
        "{not json\n",
        entry(type="compaction", tokensBefore=60000, summary="SUMMARY"),
        entry(type="custom", customType="ext", data={"x": 1}),
        answer("Done.", stop="stop", at="16:01:00"),
        message("assistant", "16:02:00", provider="tokencrate", model="other", stopReason="error", errorMessage="boom"),
    ]
)
CHILD = "".join([message("user", content="Task: review main.js"), answer("Looks fine.", stop="stop")])


def write_home(agents_dir: Path, project: Path = PROJECT, agent: str = "pi") -> Path:
    sessions = agents_dir / agent / agent_home_name(project) / f".{agent}" / "agent" / "sessions" / CWD_DIRECTORY
    (sessions / STEM / "c0ffee12-0000" / "run-0").mkdir(parents=True)
    (sessions / f"{STEM}.jsonl").write_text(SESSION, encoding="utf-8")
    (sessions / STEM / "c0ffee12-0000" / "run-0" / "session.jsonl").write_text(CHILD, encoding="utf-8")
    # pi-subagents' redacted copy of the child, which is not shown twice.
    (sessions / "subagent-artifacts").mkdir()
    (sessions / "subagent-artifacts" / "c0ffee12_worker_0_transcript.jsonl").write_text(
        message("user", content="ARTIFACT-COPY"), encoding="utf-8"
    )
    return sessions


def shown(selection: transcriptlog.Selection) -> str:
    out = io.StringIO()
    transcriptlog.show(selection, out)
    return out.getvalue()


class TranscriptLogTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory(prefix="tokencrate-transcripts-")
        self.addCleanup(scratch.cleanup)
        self.agents_dir = Path(scratch.name)
        self.sessions = write_home(self.agents_dir)

    def test_each_event_is_one_line_and_a_session_comes_before_its_children(self) -> None:
        text = shown(transcriptlog.Selection(self.agents_dir))
        lines = [line.split("] ", 1)[1] for line in text.splitlines() if not line.startswith("==")]
        self.assertEqual(
            lines[:9],
            [
                "-- thinking level high",
                "user: Build the game",
                "-- model tokencrate/qwen",
                "says: Reading first.",
                "-> read src/main.js",
                "-> bash ls -la",
                "   (1600 context, 100 out, toolUse)",
                "   ! bash failed: ]0;owned boom [2J",
                "-- compaction of 60000 tokens",
            ],
        )
        self.assertIn("   (no usage, error: boom)", lines)
        self.assertIn("-- model tokencrate/other", lines)
        self.assertLess(text.index(f"{STEM}.jsonl"), text.index("run-0/session.jsonl"))
        self.assertIn(" project child c0ffee12] user: Task: review main.js", text)
        for hidden in (
            "HIDDEN-THOUGHT",
            "FILE-CONTENT",
            "SUMMARY",
            "ARTIFACT-COPY",
            "\x1b",
            "\x07",
            "with three levels",
        ):
            self.assertNotIn(hidden, text)

    def test_a_long_field_is_cut_and_control_characters_never_reach_the_terminal(self) -> None:
        self.assertEqual(transcriptlog.clean("a‮b\tc\r\nd"), "a b c d")
        self.assertEqual(len(transcriptlog.clean("x" * 500)), transcriptlog.WIDTH)
        self.assertEqual(transcriptlog.main_argument({"tasks": [1, 2]}), "2 tasks")
        self.assertEqual(transcriptlog.main_argument({"other": 1}), '{"other": 1}')

    def test_dir_agent_and_since_select_transcripts(self) -> None:
        other = write_home(self.agents_dir, Path("/srv/elsewhere"))
        # A home below the agents directory that is no agent's (a removed
        # agent's) is never read.
        write_home(self.agents_dir, agent="retired")
        self.assertIn("elsewhere", shown(transcriptlog.Selection(self.agents_dir)))
        text = shown(transcriptlog.Selection(self.agents_dir, project=PROJECT))
        self.assertNotIn("elsewhere", text)
        self.assertNotIn("retired/", text)
        self.assertEqual(text, shown(transcriptlog.Selection(self.agents_dir, agent="pi", project=PROJECT)))
        old = 1_000_000_000
        for path in other.rglob("*.jsonl"):
            os.utime(path, (old, old))
        text = shown(transcriptlog.Selection(self.agents_dir, since=old + 1))
        self.assertIn("== pi/", text)
        self.assertNotIn("elsewhere", text)
        for path in self.sessions.rglob("*.jsonl"):
            os.utime(path, (old, old))
        with self.assertRaisesRegex(TokenCrateError, "no pi transcripts below .* written since .* with an entry"):
            shown(transcriptlog.Selection(self.agents_dir, agent="pi", since=old + 1))

    def test_a_planted_link_and_an_overlong_line_are_skipped(self) -> None:
        with TemporaryDirectory(prefix="tokencrate-outside-") as outside:
            foreign = Path(outside) / "foreign.jsonl"
            foreign.write_text(message("user", content="FOREIGN"), encoding="utf-8")
            (self.sessions / "link.jsonl").symlink_to(foreign)
            (self.sessions / "long.jsonl").write_text(
                message("user", content="L" * 400) + message("user", content="AFTER-LONG"), encoding="utf-8"
            )
            with mock.patch.object(transcriptlog, "LINE_LIMIT", 150):
                text = shown(transcriptlog.Selection(self.agents_dir))
        self.assertNotIn("FOREIGN", text)
        self.assertNotIn("LLLL", text)
        self.assertIn("user: AFTER-LONG", text)

    def test_follow_starts_at_the_end_and_waits_for_whole_lines(self) -> None:
        transcript = self.sessions / f"{STEM}.jsonl"
        new = self.sessions / "2026-09-21T17-00-00-000Z_b.jsonl"

        def append(text: str) -> None:
            with transcript.open("a", encoding="utf-8") as handle:
                handle.write(text)

        steps = [
            lambda: append(message("user", content="appended")[:20]),
            lambda: append(message("user", content="appended")[20:]),
            lambda: new.write_text(message("user", content="a new session"), encoding="utf-8"),
        ]
        out = io.StringIO()

        def sleep(_seconds: float) -> None:
            steps.pop(0)()
            out.write("--poll--\n")

        transcriptlog.follow(transcriptlog.Selection(self.agents_dir, agent="pi"), out, sleep=sleep, rounds=4)
        polls = out.getvalue().split("--poll--\n")
        self.assertEqual(polls[0], "")
        self.assertEqual(polls[1], "")
        self.assertTrue(polls[2].endswith("user: appended\n"), polls[2])
        self.assertNotIn("Build the game", out.getvalue())
        self.assertIn("2026-09-21T17-00-00-000Z_b.jsonl", polls[3])
        self.assertIn("user: a new session", polls[3])

    def test_follow_with_since_prints_recent_transcripts_whole_first(self) -> None:
        out = io.StringIO()
        transcriptlog.follow(transcriptlog.Selection(self.agents_dir, agent="pi", since=0), out, rounds=1)
        self.assertIn("user: Build the game", out.getvalue())
        self.assertIn("child c0ffee12", out.getvalue())


class TranscriptsCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)

    def test_transcripts_needs_no_engine_and_reads_one_project(self) -> None:
        agents_dir = self.scratch.storage / "agents"
        write_home(agents_dir, self.scratch.project)
        write_home(agents_dir, Path("/srv/elsewhere"))
        result = self.scratch.run("transcripts", "--dir", str(self.scratch.project), PATH=self.scratch.tools)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("user: Build the game", result.stdout)
        self.assertNotIn("elsewhere", result.stdout)

    def test_transcripts_refuses_bad_options_and_says_when_nothing_is_there(self) -> None:
        result = self.scratch.run("transcripts", PATH=self.scratch.tools)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no transcripts below", result.stderr)
        result = self.scratch.run("transcripts", "--since", "yesterday")
        self.assertIn("--since requires a duration such as 30m", result.stderr)
        result = self.scratch.run("transcripts", "--agent", "claude")
        self.assertIn("--agent requires pi", result.stderr)
        result = self.scratch.run("transcripts", "extra")
        self.assertIn("unexpected argument for transcripts: extra", result.stderr)
        result = self.scratch.run("stats", "--follow")
        self.assertIn("--follow is only valid with transcripts", result.stderr)


if __name__ == "__main__":
    unittest.main()
