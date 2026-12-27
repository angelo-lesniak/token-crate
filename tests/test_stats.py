"""The stats report over synthetic transcripts: what it counts, what it
never prints, and the command around it."""

from __future__ import annotations

import json
import os
import unittest
import unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.support import Scratch
from tokencrate import TokenCrateError, stats
from tokencrate.stats import page as statspage
from tokencrate.stats import tables, transcripts
from tokencrate.stats.report import meta_text, recent_clause

CWD_DIRECTORY = "--srv-PROJECTSECRET--"


def entry(**fields) -> str:
    return json.dumps(fields)


def assistant(provider: str, model: str, stop: str, usage: dict | None, at: str = "16:00:00", **extra) -> str:
    message: dict = {"role": "assistant", "provider": provider, "model": model, "stopReason": stop, **extra}
    message["content"] = [{"type": "text", "text": "TOPSECRET-ANSWER"}]
    if usage is not None:
        message["usage"] = {"cost": {"total": 0}, **usage}
    return entry(type="message", id="e1", timestamp=f"2026-09-21T{at}.000Z", message=message)


def user(at: str) -> str:
    return entry(
        type="message",
        id="u",
        timestamp=f"2026-09-21T{at}.000Z",
        message={"role": "user", "content": "TOPSECRET-PROMPT"},
    )


def tokens(input: int, output: int, cache_read: int, cache_write: int = 0) -> dict:
    return {
        "input": input,
        "output": output,
        "cacheRead": cache_read,
        "cacheWrite": cache_write,
        "reasoning": 0,
        "totalTokens": input + output + cache_read + cache_write,
    }


PI_SESSION = "\n".join(
    [
        entry(type="session", version=3, id="a", timestamp="2026-09-21T16:00:00.000Z", cwd="/srv/PROJECTSECRET"),
        entry(type="session_info", id="i", name="TOPSECRET-NAME"),
        # pi writes the level before the first message; the level entry
        # and the session header carry timestamps the duration ignores.
        entry(type="thinking_level_change", id="l", timestamp="2026-09-21T15:00:00.000Z", thinkingLevel="xhigh"),
        user("16:00:00"),
        assistant("tokencrate", "qwen-fixture", "toolUse", tokens(500, 100, 1000), "16:00:10"),
        entry(
            type="message",
            id="t",
            timestamp="2026-09-21T16:00:11.000Z",
            message={"role": "toolResult", "toolName": "read", "isError": False},
        ),
        "{not json",
        # Timed by the metrics feature's extension (`ttft`, `duration`).
        assistant("tokencrate", "qwen-fixture", "stop", tokens(400, 100, 16000), "16:01:00", ttft=300, duration=900),
        entry(type="compaction", id="c", tokensBefore=16500, summary="TOPSECRET-SUMMARY"),
        # Another extension's entry, and timing fields that are not numbers.
        entry(type="custom", id="x", customType="TOPSECRET-EXT", data={"note": "TOPSECRET-DATA", "ttft": 5}),
        # A level change mid-session, a malformed level, and a malformed
        # timestamp on the last request.
        entry(type="thinking_level_change", id="l2", thinkingLevel="low"),
        entry(type="thinking_level_change", id="l3", thinkingLevel="<b>TOPSECRET</b>"),
        user("16:04:00"),
        entry(type="thinking_level_change", id="l4", thinkingLevel="low"),
        assistant(
            "tokencrate",
            "qwen-fixture",
            "stop",
            tokens(3000, 200, 0, 800),
            "not-a-time",
            ttft="TOPSECRET-TTFT",
            duration=[1],
        ),
    ]
)
CLOUD_SESSION = assistant("openrouter", "acme/model|x", "stop", tokens(2000, 50, 0), "18:00:00")
# A second project's session: an hour long, a failing tool, an errored turn.
SECOND_SESSION = "\n".join(
    [
        entry(type="session", version=3, id="b", timestamp="2026-09-21T17:00:00.000Z", cwd="/srv/PROJECTSECRET"),
        entry(type="thinking_level_change", id="l", timestamp="2026-09-21T17:00:00.000Z", thinkingLevel="high"),
        user("17:00:00"),
        assistant(
            "tokencrate",
            "qwen-fixture",
            "stop",
            tokens(19000, 40, 0),
            "17:00:04",
            ttft=1200.5,
            duration=3400.5,
            contextSnapshot={"promptTokens": 19000, "nonMessageTokens": 16000, "compactionEpoch": 0},
        ),
        entry(type="message", id="t", message={"role": "toolResult", "toolName": "bash", "isError": True}),
        assistant("tokencrate", "qwen-fixture", "error", None, "17:30:00", errorMessage="boom"),
        assistant(
            "tokencrate", "qwen-fixture", "toolUse", tokens(100, 60, 19000), "18:12:30", ttft=800.0, duration=1500.0
        ),
    ]
)


def write_transcripts(agents_dir: Path) -> None:
    pi_sessions = agents_dir / "pi" / "PROJECTSECRET-1a2b3c" / ".pi" / "agent" / "sessions" / CWD_DIRECTORY
    second_sessions = agents_dir / "pi" / "PROJECTSECRET-9z8y7x" / ".pi" / "agent" / "sessions" / CWD_DIRECTORY
    pi_sessions.mkdir(parents=True)
    second_sessions.mkdir(parents=True)
    (pi_sessions / "2026-09-21T16-00-00-000Z_a.jsonl").write_text(PI_SESSION, encoding="utf-8")
    (pi_sessions / "2026-09-21T18-00-00-000Z_c.jsonl").write_text(CLOUD_SESSION, encoding="utf-8")
    (pi_sessions / "abandoned.jsonl").write_text(entry(type="session", version=3, id="x"), encoding="utf-8")
    (second_sessions / "2026-09-21T17-00-00-000Z_b.jsonl").write_text(SECOND_SESSION, encoding="utf-8")
    # Not transcripts: a UI extension's registry below the same home, and
    # the sessions of a home that is no agent's (a removed agent's); a
    # loose glob would count both.
    registry = agents_dir / "pi" / "PROJECTSECRET-1a2b3c" / ".config" / "ui-ext" / "sessions"
    registry.mkdir(parents=True)
    (registry / "x.registry.jsonl").write_text(assistant("tokencrate", "decoy", "stop", tokens(999999, 1, 0)))
    retired = agents_dir / "retired" / "PROJECTSECRET-9z8y7x" / ".retired" / "agent" / "sessions" / CWD_DIRECTORY
    retired.mkdir(parents=True)
    (retired / "t.jsonl").write_text(assistant("tokencrate", "decoy", "stop", tokens(888888, 1, 0)))


class StatsReportTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory(prefix="tokencrate-stats-")
        self.addCleanup(tmp.cleanup)
        self.agents_dir = Path(tmp.name)
        write_transcripts(self.agents_dir)

    def test_the_report_aggregates_sessions_requests_models_and_timings(self) -> None:
        text = stats.report(stats.read_sessions(self.agents_dir))
        self.assertTrue(text.startswith("# TokenCrate stats report\n\n- Date: "), text)
        self.assertIn("- Scope: 3 sessions, 6 requests, all time; none in the last 24 h\n", text)
        # Sessions: count, requests, turns p50, duration p50/p90 (first to
        # last message; the cloud session has one message, the timed one
        # four minutes, the second project's 1h 12m), first-request p50,
        # peak context p50/p90/max, compactions with the p50 context before
        # them.
        self.assertIn("| 3 | 6 | 1 | 4m 00s | 1h 12m | 2000 | 16500 | 19160 | 19160 | 1 | 16500 |", text)
        # The headers say what they count, once each; the footnote is a
        # keyed list of definitions.
        self.assertIn("| Sessions | Requests | Turns p50 | Length p50 | Length p90 | First request p50 |", text)
        self.assertIn("| Context p50 | Context p90 | Context max | over 16K | over 32K | over 48K |", text)
        self.assertIn("| TTFT p50 ms | TTFT p90 ms | Duration p50 ms | Duration p90 ms |", text)
        self.assertIn("\n## Definitions\n\n- **Context**: one request as the server saw it", text)
        self.assertIn("\n- **Slot**: the context one request may use on a profile", text)
        # Without a rendered pi model list the fit table is its note.
        self.assertIn("## Profile fit\n\nNo profiles yet: `bash bin/tokencrate up` prepares", text)
        # Requests: input and output are summed once per request; the context
        # columns are nearest-rank percentiles and the >16K/32K/48K shares.
        self.assertIn("| 6 | 25000 | 550 | 59% | 4000 | 19160 | 19160 | 50% | 0% | 0% |", text)
        # Providers and models: local and cloud rows stay apart, and a pipe
        # in a transcript-supplied name cannot break the table.
        self.assertIn("| tokencrate | qwen-fixture | 5 |", text)
        self.assertIn("| openrouter | acme/model/x | 1 | 2000 | 50 |", text)
        # The errored turn has no stop reason of its own to count.
        self.assertIn("| 2 | 1 | stop 4, toolUse 2 |", text)
        # Thinking levels: the last change before each request; a malformed
        # level is "?", the cloud session has no level entry.
        self.assertIn("| xhigh | 2 | 100 | 100 |", text)
        self.assertIn("| low | 1 | 200 | 200 |", text)
        self.assertIn("| ? | 1 | 50 | 50 |", text)
        self.assertIn("| high | 2 | 40 | 60 |", text)
        # Timings exist only where a transcript carries numeric ttft and
        # duration.
        self.assertIn("| tokencrate | qwen-fixture | 3 | 800 | 1200 | 1500 | 3400 |", text)
        self.assertNotIn("No timed requests", text)

    def test_the_summary_says_how_much_is_from_the_last_day(self) -> None:
        # Sessions count by their last message; a --since inside the
        # window says nothing more, an older one keeps the clause.
        sessions = stats.read_sessions(self.agents_dir)
        pi_last = 1790006400.0 + 240  # 2026-09-21T16:04:00Z; the cloud and second sessions end about two hours later
        self.assertEqual(recent_clause(sessions, now=pi_last + 86400 + 1), "2 sessions and 3 requests in the last 24 h")
        self.assertEqual(recent_clause(sessions, now=pi_last + 3 * 86400), "none in the last 24 h")
        self.assertEqual(recent_clause(sessions, stats.Filter(since=stats.since_cutoff("2h")), now=None), "")
        self.assertEqual(recent_clause(sessions, stats.Filter(since=stats.since_cutoff("24h")), now=None), "")
        self.assertEqual(
            meta_text(sessions, now=pi_last + 3600),
            "3 sessions, 6 requests, all time; 3 sessions and 6 requests in the last 24 h",
        )

    def test_the_profile_fit_table_judges_every_rendered_slot(self) -> None:
        # The fixture's contexts reach 19,160 tokens: a 16K slot would have
        # refused three of the six requests (two sessions' peaks), a 32K
        # slot none. Rows are sorted by profile name.
        sessions = stats.read_sessions(self.agents_dir)
        self.assertEqual(tables.fit_verdict(sessions, 16384), (3, 2, False))
        self.assertEqual(tables.fit_verdict(sessions, 32768), (0, 0, True))
        text = stats.report(sessions, slots={"ci-small": 32768, "ci-tiny": 16384})
        self.assertIn(
            "| Profile | Slot | Requests over slot | Sessions over slot | Fit |\n| --- | ---: | ---: | ---: | --- |\n"
            "| ci-small | 32768 | 0 | 0 | fits |\n| ci-tiny | 16384 | 3 | 2 | too small |",
            text,
        )

    def test_the_report_carries_no_content_names_or_paths(self) -> None:
        text = stats.report(stats.read_sessions(self.agents_dir))
        for secret in ("TOPSECRET", "PROJECTSECRET", "/srv/", "boom", "999999", "888888", "decoy"):
            self.assertNotIn(secret, text)

    def test_an_errored_turn_and_an_abandoned_session_are_not_counted(self) -> None:
        sessions = stats.read_sessions(self.agents_dir)
        self.assertEqual([session.agent for session in sessions], ["pi", "pi", "pi"])
        self.assertEqual(sum(len(session.requests) for session in sessions), 6)

    def test_a_copied_session_counts_its_entries_once(self) -> None:
        # pi's `/clone` writes the entries into the new session's file, ids
        # and timestamps kept; the level that was current goes on in the copy.
        before = stats.read_sessions(self.agents_dir)
        sessions = self.agents_dir / "pi" / "PROJECTSECRET-9z8y7x" / ".pi" / "agent" / "sessions" / CWD_DIRECTORY
        header, *entries = SECOND_SESSION.split("\n")
        # pi stamps every entry.
        entries = [line for line in entries if '"timestamp"' in line]
        entries.append(entry(type="compaction", id="c", timestamp="2026-09-21T18:12:40.000Z", tokensBefore=9))
        (sessions / "2026-09-21T17-00-00-000Z_b.jsonl").write_text("\n".join([header, *entries]), encoding="utf-8")
        more = [user("19:00:00"), assistant("tokencrate", "qwen-fixture", "stop", tokens(7, 7, 0), "19:00:04")]
        # A session of its own, and a subagent's that started from its parent's.
        for name in ("2026-09-21T19-00-00-000Z_d.jsonl", "2026-09-21T17-00-00-000Z_b/run/session.jsonl"):
            copy = sessions / name
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_text("\n".join([header, *entries]), encoding="utf-8")
            self.assertEqual(len(stats.read_sessions(self.agents_dir)), len(before), "a copy that never went on")
            copy.write_text("\n".join([header, *entries, *more]), encoding="utf-8")
            (original, copied) = stats.read_sessions(self.agents_dir)[-2:]
            self.assertEqual((len(original.requests), original.turns, original.compaction_tokens), (2, 1, [9]))
            self.assertEqual((len(copied.requests), copied.turns, copied.compaction_tokens), (1, 1, []))
            self.assertEqual((copied.requests[0].level, copied.duration_s), ("high", 4.0))
            copy.unlink()

    def test_a_name_that_steers_a_terminal_or_does_not_encode_prints_as_spaces(self) -> None:
        # An agent writes its transcripts, so a model's name can hold any character.
        sessions = self.agents_dir / "pi" / "PROJECTSECRET-1a2b3c" / ".pi" / "agent" / "sessions" / CWD_DIRECTORY
        name = "\x1b]0;title\x07 \x1b[31mred\u202e \ud800end"
        (sessions / "hostile.jsonl").write_text(assistant(name, name, name, tokens(1, 1, 0)), encoding="utf-8")
        read = stats.read_sessions(self.agents_dir)
        for text in (stats.report(read), statspage.html(read)):
            text.encode("utf-8")
            self.assertIn("]0;title [31mred end", text)
            self.assertNotRegex(text, "[\x00-\x08\x0b-\x1f\x7f-\x9f\u202e]")

    def test_a_context_of_exactly_the_slot_fits(self) -> None:
        # A request that fills its slot was served.
        sessions = stats.read_sessions(self.agents_dir)
        peak = max(session.peak_context for session in sessions)
        self.assertEqual(tables.fit_verdict(sessions, peak), (0, 0, True))
        self.assertEqual(tables.fit_verdict(sessions, peak - 1), (1, 1, False))

    def test_since_keeps_whole_sessions(self) -> None:
        # A session counts whole when its last message is at or after the
        # cutoff; the summary names the cutoff; nothing matching is its own
        # sentence, distinct from an empty directory.
        cutoff = stats.since_cutoff("2026-09-21T17:30:00+00:00")
        kept = stats.read_sessions(self.agents_dir, stats.Filter(since=cutoff))
        self.assertEqual([session.agent for session in kept], ["pi", "pi"])
        self.assertEqual(sum(len(session.requests) for session in kept), 3)
        text = stats.report(kept, stats.Filter(since=cutoff))
        self.assertIn("- Scope: 2 sessions, 3 requests, since 2026-09-21T17:30:00+00:00", text)
        with self.assertRaises(TokenCrateError) as caught:
            stats.read_sessions(self.agents_dir, stats.Filter(since=stats.since_cutoff("2027-01-01")))
        self.assertIn("no agent transcripts match since 2027-01-01T00:00:00", str(caught.exception))

    def test_since_takes_a_duration_or_an_iso_time(self) -> None:
        from datetime import UTC, datetime, timedelta

        now = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)
        self.assertEqual(stats.since_cutoff("30m", now), now - timedelta(minutes=30))
        self.assertEqual(stats.since_cutoff("12h", now), now - timedelta(hours=12))
        self.assertEqual(stats.since_cutoff("7d", now), now - timedelta(days=7))
        self.assertEqual(stats.since_cutoff("2w", now), now - timedelta(weeks=2))
        self.assertEqual(stats.since_cutoff("2026-09-20T10:00:00Z", now), datetime(2026, 9, 20, 10, tzinfo=UTC))
        self.assertIsNotNone(stats.since_cutoff("2026-09-20").tzinfo)  # local midnight
        for bad in ("0d", "yesterday", "7", "2026-13-01", "x" * 60, "999999d", "0000-01-01", "10000-12-31T23:59:59"):
            with self.assertRaises(TokenCrateError, msg=bad):
                stats.since_cutoff(bad, now)

    def test_timestamps_and_levels_are_read_defensively(self) -> None:
        self.assertEqual(transcripts.timestamp("2026-09-21T16:00:00.000Z"), 1790006400.0)
        self.assertIsNone(transcripts.timestamp("2026-09-21T16:00:00.000Z" + "0" * 40))
        self.assertIsNone(transcripts.timestamp("0001-01-01T00:00:00"))
        self.assertIsNone(transcripts.timestamp(1789999200))
        self.assertIsNone(transcripts.timestamp("TOPSECRET"))
        self.assertEqual(transcripts.level_name("xhigh"), "xhigh")
        self.assertEqual(transcripts.level_name("X"), "?")
        self.assertEqual(transcripts.level_name(None), "?")
        self.assertEqual(tables.duration_text(38), "38s")
        self.assertEqual(tables.duration_text(270), "4m 30s")
        self.assertEqual(tables.duration_text(4320), "1h 12m")

    def test_without_transcripts_the_report_says_where_they_would_be(self) -> None:
        with TemporaryDirectory(prefix="tokencrate-stats-") as empty:
            with self.assertRaises(TokenCrateError) as caught:
                stats.read_sessions(Path(empty))
        self.assertIn("no agent transcripts below", str(caught.exception))

    def test_a_planted_symlink_cannot_route_the_reader_outside(self) -> None:
        sessions = self.agents_dir / "pi" / "PROJECTSECRET-1a2b3c" / ".pi" / "agent" / "sessions" / CWD_DIRECTORY
        with TemporaryDirectory(prefix="tokencrate-outside-") as outside:
            foreign = Path(outside) / "foreign.jsonl"
            foreign.write_text(assistant("tokencrate", "FOREIGNMODEL", "stop", tokens(1, 1, 0)), encoding="utf-8")
            (sessions / "link.jsonl").symlink_to(foreign)
            linked = Path(outside) / "linked-sessions"
            linked.mkdir()
            (linked / "x.jsonl").write_text(assistant("tokencrate", "FOREIGNMODEL", "stop", tokens(1, 1, 0)))
            (sessions / "linked").symlink_to(linked)
            text = stats.report(stats.read_sessions(self.agents_dir))
        self.assertNotIn("FOREIGNMODEL", text)

    def test_a_transcript_is_checked_as_the_object_that_is_read(self) -> None:
        # A FIFO where a transcript was would block a plain open until
        # something wrote to it; a link is refused without being followed;
        # a regular file below the directory opens and reads.
        sessions = self.agents_dir / "pi" / "PROJECTSECRET-1a2b3c" / ".pi" / "agent" / "sessions" / CWD_DIRECTORY
        root = Path(os.path.realpath(self.agents_dir))
        os.mkfifo(sessions / "pipe.jsonl")
        (sessions / "link.jsonl").symlink_to(sessions / "2026-09-21T16-00-00-000Z_a.jsonl")
        for name in ("pipe.jsonl", "link.jsonl"):
            with self.assertRaises(OSError, msg=name):
                transcripts.open_transcript(sessions / name, root)
        with transcripts.open_transcript(sessions / "2026-09-21T16-00-00-000Z_a.jsonl", root) as handle:
            self.assertIn('"type": "session"', handle.readline())
        text = stats.report(stats.read_sessions(self.agents_dir))
        self.assertIn("3 sessions, 6 requests", text)

    def test_an_integer_past_the_digit_limit_is_skipped(self) -> None:
        # json.loads raises a plain ValueError for it, not a JSONDecodeError.
        session = stats.Session("pi")
        transcripts.read_line(
            '{"type": "message", "message": {"role": "assistant", "usage": {"input": ' + "9" * 5000 + "}}}",
            session,
            set(),
        )
        self.assertEqual(session.requests, [])

    def test_a_deeply_nested_line_is_skipped(self) -> None:
        # json.loads raises RecursionError, not ValueError, for it.
        session = stats.Session("pi")
        transcripts.read_line("[" * 100000, session, set())
        self.assertEqual(session.requests, [])

    def test_a_line_beyond_the_limit_is_skipped(self) -> None:
        sessions = self.agents_dir / "pi" / "PROJECTSECRET-1a2b3c" / ".pi" / "agent" / "sessions" / CWD_DIRECTORY
        short = assistant("tokencrate", "big-model", "stop", tokens(7, 7, 0))
        (sessions / "big.jsonl").write_text(short + "\n" + "x" * 4096 + "\n", encoding="utf-8")
        with unittest.mock.patch.object(transcripts, "LINE_LIMIT", 1024):
            read = stats.read_sessions(self.agents_dir)
        models = {request.model for session in read for request in session.requests}
        self.assertIn("big-model", models)

    def test_numbers_are_read_defensively(self) -> None:
        self.assertEqual(transcripts.integer(500.0), 500)
        self.assertEqual(transcripts.integer(500.5), 0)
        self.assertEqual(transcripts.integer(True), 0)
        self.assertEqual(transcripts.integer("500"), 0)
        self.assertEqual(transcripts.integer(-5), 0)
        self.assertEqual(transcripts.integer(2**60), 2**53)
        self.assertEqual(transcripts.number(5), 5.0)
        self.assertIsNone(transcripts.number(float("nan")))
        self.assertIsNone(transcripts.number(float("inf")))
        self.assertIsNone(transcripts.number(True))
        self.assertIsNone(transcripts.number(10**400))

    def test_an_unrepresentable_timing_does_not_discard_the_request(self) -> None:
        session = transcripts.Session("pi")
        transcripts.read_line(
            assistant("tokencrate", "fixture", "stop", tokens(5, 2, 0), ttft=10**400, duration=10**400), session, set()
        )
        self.assertEqual(len(session.requests), 1)
        self.assertIsNone(session.requests[0].ttft_ms)
        self.assertIsNone(session.requests[0].duration_ms)

    def test_percentiles_are_nearest_rank_observations(self) -> None:
        self.assertEqual(tables.percentile([5], 0.9), 5)
        self.assertEqual(tables.percentile([1, 2, 3, 4], 0.5), 2)
        self.assertEqual(tables.percentile([1, 2, 3, 4], 0.9), 4)
        self.assertEqual(tables.percentile(list(range(1, 101)), 0.99), 99)

    def test_the_transcript_directories_are_the_retained_ones(self) -> None:
        self.assertEqual(transcripts.sessions_directory("pi"), ".pi/agent/sessions")


class StatsCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)

    def test_stats_needs_no_engine_and_saves_the_report(self) -> None:
        write_transcripts(self.scratch.storage / "agents")
        result = self.scratch.run("stats", PATH=self.scratch.tools)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("# TokenCrate stats report", result.stdout)
        self.assertIn("Saved stats report to", result.stdout)
        saved = list((self.scratch.root / "reports").glob("stats-*.md"))
        self.assertEqual(len(saved), 1, saved)
        self.assertIn("| 3 | 6 |", saved[0].read_text(encoding="utf-8"))
        self.assertIn("Saved stats page to", result.stdout)
        page = saved[0].with_suffix(".html")
        self.assertIn('id="ecdf-data"', page.read_text(encoding="utf-8"))

    def test_stats_refuses_options_arguments_and_an_empty_agents_directory(self) -> None:
        result = self.scratch.run("stats", PATH=self.scratch.tools)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no agent transcripts below", result.stderr)
        result = self.scratch.run("stats", "--profile", "x")
        self.assertIn("--profile is only valid with doctor, smoke, agent, or ui", result.stderr)
        result = self.scratch.run("stats", "extra")
        self.assertIn("unexpected argument for stats: extra", result.stderr)
        result = self.scratch.run("stats", "--port", "4210")
        self.assertIn("--port applies to stats --serve", result.stderr)
        result = self.scratch.run("stats", "--serve", "--port", "0")
        self.assertIn("--port requires a port from 1 to 65535", result.stderr)
        result = self.scratch.run("bench", "--serve")
        self.assertIn("--serve is only valid with stats", result.stderr)
        result = self.scratch.run("stats", "--since", "yesterday")
        self.assertIn("--since requires a duration such as 30m, 12h, 7d, or 2w", result.stderr)
        result = self.scratch.run("bench", "--since", "7d")
        self.assertIn("--since is only valid with stats", result.stderr)
        result = self.scratch.run("stats", "--agent", "pi")
        self.assertIn("--agent is only valid with smoke", result.stderr)

    def test_stats_filters_by_time(self) -> None:
        write_transcripts(self.scratch.storage / "agents")
        result = self.scratch.run("stats", "--since", "2026-09-21T17:30:00Z", PATH=self.scratch.tools)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "- Scope: 2 sessions, 3 requests, since 2026-09-21T17:30:00+00:00",
            result.stdout,
        )


if __name__ == "__main__":
    unittest.main()
