"""The session proxies' logs: the format Squid writes and the reader that
sums one session's hosts and bytes."""

from __future__ import annotations

import json
import os
import re
import unittest
import unittest.mock
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.support import SOURCE_ROOT
from tokencrate import egresslog

# Lines as Squid 6.13 writes them with `logformat tokencrate`: a CONNECT
# tunnel that carried 3,000 bytes up and 5,000 down (the 57-byte CONNECT
# request and the 39-byte "200 Connection established" on top), a CONNECT
# a rule refused, and a plain POST a host answered with 403 itself.
TUNNEL = (
    '{"time":"1796766298.465","method":"CONNECT","host":"api.example.com","port":"443","status":"200",'
    '"result":"TCP_TUNNEL","sent":"3057","received":"5039"}'
)
REFUSED = (
    '{"time":"1796766299.466","method":"CONNECT","host":"iana.org","port":"443","status":"403",'
    '"result":"TCP_DENIED","sent":"57","received":"3380"}'
)
ANSWERED_403 = (
    '{"time":"1796766300.069","method":"POST","host":"Upload.Example.com","port":"80","status":"403",'
    '"result":"TCP_MISS","sent":"517","received":"881"}'
)
PROJECT = "PROJECTSECRET-0123456789ab"


def entry(**values: str) -> str:
    fields = json.loads(TUNNEL)
    fields.update(values)
    return json.dumps(fields)


class EgressLogTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory(prefix="tokencrate-egress-")
        self.addCleanup(tmp.cleanup)
        self.agents_dir = Path(tmp.name)
        self.logs = self.agents_dir / "egress" / PROJECT
        self.logs.mkdir(parents=True)

    def write(self, name: str, *lines: str) -> Path:
        path = self.logs / name
        path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        return path

    def test_the_format_logs_the_fields_the_reader_takes_and_no_path_query_user_or_header(self) -> None:
        conf = (SOURCE_ROOT / "services/egress/squid.conf").read_text(encoding="utf-8")
        (line,) = [line for line in conf.splitlines() if line.startswith("logformat tokencrate ")]
        template = line.removeprefix("logformat tokencrate ")
        self.assertEqual(tuple(re.findall(r'"(\w+)":"', template)), egresslog.FIELDS)
        # Bytes from the session (%>st) and to it (%<st): Squid 6.13 adds a
        # CONNECT tunnel's bytes to both.
        self.assertTrue(template.endswith(',"sent":"%>st","received":"%<st"}'))
        # Squid's codes for the URL, path, query, user names, and headers.
        for code in ("%ru", "%>ru", "%rp", "%un", "%ul", "%ue", "%ui", "%>h", "%<h", "%>ha", "%note"):
            self.assertNotIn(code, template)

    def test_a_connect_counts_its_tunnel_and_a_refusal_counts_against_its_host(self) -> None:
        tunnel, refused, answered = (egresslog.parse_line(line) for line in (TUNNEL, REFUSED, ANSWERED_403))
        self.assertEqual(tunnel, egresslog.Entry(1796766298.465, "api.example.com", False, 3057, 5039, "200"))
        self.assertEqual(refused, egresslog.Entry(1796766299.466, "iana.org", True, 57, 3380, "403"))
        # A 403 the host sent is an answer, not the proxy's refusal.
        self.assertEqual(answered, egresslog.Entry(1796766300.069, "upload.example.com", False, 517, 881, "403"))
        # Only a 2xx or 3xx answer serves; a refusal never does.
        self.assertEqual((tunnel.served, refused.served, answered.served), (True, False, False))
        self.assertTrue(egresslog.parse_line(entry(status="302", result="TCP_MISS")).served)
        self.assertFalse(egresslog.parse_line(entry(status="-", result="NONE_NONE")).served)
        self.assertEqual(egresslog.parse_line(entry(sent="-", received="-")).sent, 0)

    def test_a_line_that_is_not_exactly_the_format_is_skipped(self) -> None:
        malformed = [
            "",
            "not json",
            TUNNEL[:-10],
            "[]",
            '"text"',
            "[" * 100_000,
            # One byte field without the other, an extra field, a field missing.
            TUNNEL.replace(',"sent":"3057"', ""),
            TUNNEL.replace(',"received":"5039"', ""),
            json.dumps({**json.loads(TUNNEL), "path": "/v1/messages"}),
            json.dumps({key: value for key, value in json.loads(TUNNEL).items() if key != "host"}),
            # Values of another type or shape than Squid prints.
            entry(sent=3057),
            entry(sent="-1"),
            entry(time="yesterday"),
            entry(host="-"),
            entry(host="<script>alert(1)</script>"),
            entry(host="a b"),
            entry(status="200 OK"),
            entry(result="TCP_TUNNEL\n"),
            entry(method="get"),
            "x" * (egresslog.LINE_LIMIT + 1),
        ]
        for line in malformed:
            with self.subTest(line=line[:80]):
                self.assertIsNone(egresslog.parse_line(line))
        # An IPv6 literal a rule refused is a host like any other.
        self.assertEqual(egresslog.parse_line(entry(host="[::1]", result="TCP_DENIED")).host, "[::1]")

    def test_a_log_sums_hosts_and_bytes_and_counts_what_it_skipped(self) -> None:
        path = self.write(
            "agent-0123456789ab.jsonl",
            TUNNEL,
            "garbage",
            REFUSED,
            entry(time="1796766301.000"),
            REFUSED.replace("1796766299", "1796766302"),
            ANSWERED_403,
            "",
            '{"time":"1796766303.000"',
        )
        summary = egresslog.read_log(path, self.agents_dir.resolve())
        self.assertEqual((summary.project, summary.session), ("PROJECTSECRET", "agent-0123456789ab"))
        self.assertEqual(summary.requests, 5)
        self.assertEqual(summary.skipped, 2)
        self.assertEqual(summary.reached, {"api.example.com": 2 * (3057 + 5039), "upload.example.com": 517 + 881})
        self.assertEqual(summary.refused, {"iana.org": 2})
        self.assertEqual(summary.served, {"api.example.com": 2})
        self.assertEqual(summary.sent, 2 * 3057 + 2 * 57 + 517)
        self.assertEqual(summary.received, 2 * 5039 + 2 * 3380 + 881)
        self.assertEqual((summary.first_at, summary.last_at), (1796766298.465, 1796766302.466))
        # `since` keeps the requests at or after it.
        later = egresslog.read_log(path, self.agents_dir.resolve(), since=1796766300.069)
        self.assertEqual((later.requests, later.refused, later.sent), (3, {"iana.org": 1}, 3057 + 57 + 517))

    def test_a_line_without_both_byte_fields_is_a_request_of_unknown_size(self) -> None:
        legacy = TUNNEL.replace(',"sent":"3057","received":"5039"', "")
        self.assertEqual(
            egresslog.parse_line(legacy), egresslog.Entry(1796766298.465, "api.example.com", False, None, None, "200")
        )
        # A log written before the format had byte fields.
        old = self.write("ui-pi-web.jsonl", legacy, REFUSED.replace(',"sent":"57","received":"3380"', ""))
        summary = egresslog.read_log(old, self.agents_dir.resolve())
        self.assertEqual((summary.requests, summary.unsized, summary.skipped), (2, 2, 0))
        self.assertEqual((summary.reached, summary.refused), ({"api.example.com": 0}, {"iana.org": 1}))
        self.assertEqual((summary.sent, summary.received, summary.sized), (0, 0, False))
        # Such a log the proxy appended to sums the bytes it records.
        mixed = self.write("agent-0123456789ab.jsonl", legacy, TUNNEL, ANSWERED_403)
        summary = egresslog.read_log(mixed, self.agents_dir.resolve())
        self.assertEqual((summary.requests, summary.unsized, summary.skipped, summary.sized), (3, 1, 0, True))
        self.assertEqual(summary.reached, {"api.example.com": 3057 + 5039, "upload.example.com": 517 + 881})
        self.assertEqual((summary.sent, summary.received), (3057 + 517, 5039 + 881))
        # A line missing one byte field is no format's line.
        one = self.write("agent-1123456789ab.jsonl", TUNNEL.replace(',"received":"5039"', ""), TUNNEL)
        summary = egresslog.read_log(one, self.agents_dir.resolve())
        self.assertEqual((summary.requests, summary.unsized, summary.skipped), (1, 0, 1))

    def test_logs_are_read_newest_first_within_the_scope(self) -> None:
        self.write("pi-web.jsonl", TUNNEL)
        self.write("agent-0123456789ab.jsonl", REFUSED)
        self.write("empty.jsonl", "")
        other = self.agents_dir / "egress" / "other-ba9876543210"
        other.mkdir()
        (other / "agent-ba9876543210.jsonl").write_text(ANSWERED_403 + "\n", encoding="utf-8")
        # Not a project directory, or not a log name: not read.
        (self.agents_dir / "egress" / "loose").mkdir()
        (self.agents_dir / "egress" / "loose" / "x.jsonl").write_text(TUNNEL + "\n", encoding="utf-8")
        self.write("bad name!.jsonl", TUNNEL)
        found = egresslog.read_logs(self.agents_dir)
        self.assertEqual(
            [(summary.project, summary.session) for summary in found],
            [("other", "agent-ba9876543210"), ("PROJECTSECRET", "agent-0123456789ab"), ("PROJECTSECRET", "pi-web")],
        )
        scoped = egresslog.read_logs(self.agents_dir, 1796766299.0)
        self.assertEqual([summary.session for summary in scoped], ["agent-ba9876543210", "agent-0123456789ab"])
        # A log last written before `since` is not opened at all.
        os.utime(self.logs / "pi-web.jsonl", (1000, 1000))
        self.assertNotIn("pi-web", [summary.session for summary in egresslog.read_logs(self.agents_dir, 2000.0)])
        self.assertEqual(egresslog.read_logs(self.agents_dir / "missing"), [])

    def test_a_torn_or_overlong_line_is_one_line_and_a_torn_tail_waits(self) -> None:
        path = self.write(
            "pi-web.jsonl", "x" * (egresslog.LINE_LIMIT + 1) + TUNNEL, "y" * 3 * egresslog.LINE_LIMIT, REFUSED
        )
        summary = egresslog.read_log(path, self.agents_dir.resolve())
        self.assertEqual((summary.skipped, summary.requests, summary.refused), (2, 1, {"iana.org": 1}))
        # A line Squid has not finished is left for the next read.
        with path.open("a", encoding="utf-8") as stream:
            stream.write(TUNNEL[:40])
        summary, offset = egresslog.read_from(path, self.agents_dir.resolve(), None)
        self.assertEqual((summary.skipped, summary.requests), (2, 1))
        self.assertEqual(offset, path.stat().st_size - 40)

    def test_the_cache_opens_an_unchanged_log_never_and_a_grown_one_from_its_end(self) -> None:
        path = self.write("agent-0123456789ab.jsonl", TUNNEL)
        cache: dict = {}
        reads = []
        real = egresslog.read_from

        def counting(*arguments):
            reads.append(arguments[3][1] if arguments[3] else 0)
            return real(*arguments)

        with unittest.mock.patch.object(egresslog, "read_from", counting):
            (first,) = egresslog.read_logs(self.agents_dir, None, cache)
            self.assertEqual(egresslog.read_logs(self.agents_dir, None, cache), [first])
            self.assertEqual(reads, [0])
            with path.open("a", encoding="utf-8") as stream:
                stream.write(REFUSED + "\n" + TUNNEL[:30])
            (grown,) = egresslog.read_logs(self.agents_dir, None, cache)
            self.assertEqual(reads, [0, len(TUNNEL) + 1])
            self.assertEqual((grown.requests, grown.refused, first.requests), (2, {"iana.org": 1}, 1))
            with path.open("a", encoding="utf-8") as stream:
                stream.write(TUNNEL[30:] + "\n")
            (finished,) = egresslog.read_logs(self.agents_dir, None, cache)
            self.assertEqual((finished.requests, finished.skipped, finished.sent), (3, 0, 2 * 3057 + 57))
            # A new file under the same name (a new inode) is read whole, and
            # another scope is a read of its own.
            path.unlink()
            self.write("agent-0123456789ab.jsonl", REFUSED)
            (replaced,) = egresslog.read_logs(self.agents_dir, None, cache)
            self.assertEqual((replaced.requests, reads[-1]), (1, 0))
            self.assertEqual(egresslog.read_logs(self.agents_dir, 1796766299.5, cache), [])

    def test_a_link_or_a_pipe_in_place_of_a_log_is_not_followed(self) -> None:
        outside = TemporaryDirectory(prefix="tokencrate-foreign-")
        self.addCleanup(outside.cleanup)
        foreign = Path(outside.name) / "foreign.jsonl"
        foreign.write_text(TUNNEL + "\n", encoding="utf-8")
        (self.logs / "link.jsonl").symlink_to(foreign)
        (self.logs / "inside.jsonl").symlink_to(self.write("pi-web.jsonl", REFUSED))
        os.mkfifo(self.logs / "pipe.jsonl")
        root = self.agents_dir.resolve()
        for name in ("link.jsonl", "inside.jsonl", "pipe.jsonl"):
            with self.subTest(name=name):
                self.assertIsNone(egresslog.read_log(self.logs / name, root))
        self.assertEqual([summary.session for summary in egresslog.read_logs(self.agents_dir)], ["pi-web"])

    def test_a_session_reads_its_log_from_where_the_log_stood_at_its_start(self) -> None:
        path = self.write("agent-0123456789ab.jsonl", TUNNEL)
        start = path.stat().st_size
        with path.open("a", encoding="utf-8") as stream:
            stream.write(REFUSED + "\n")
        summary = egresslog.read_log(path, self.agents_dir.resolve(), start=start)
        self.assertEqual((summary.requests, summary.reached, summary.refused), (1, {}, {"iana.org": 1}))


class SessionLinesTests(unittest.TestCase):
    PATH = Path("/agents/egress/project-0123456789ab/agent-0123456789ab.jsonl")

    def summary(self, **values: object) -> egresslog.Summary:
        return egresslog.Summary("project", "agent-0123456789ab", **values)

    def test_hosts_reached_with_bytes_hosts_refused_with_requests_and_the_log(self) -> None:
        summary = self.summary(
            reached=Counter({"example.org": 4_800, "api.example.com": 9_400, "b.example": 4_800}),
            refused=Counter({"localtest.me": 1, "iana.org": 3}),
            sent=3_000,
            received=11_200,
            requests=8,
        )
        self.assertEqual(
            egresslog.session_lines(summary, self.PATH),
            [
                "TokenCrate: this session's egress through its proxy, 3.0 kB sent and 11.2 kB received:",
                "  reached 3 hosts:",
                # The most bytes first, a tie by name.
                "    api.example.com  9.4 kB",
                "    b.example        4.8 kB",
                "    example.org      4.8 kB",
                "  refused 2 hosts, 4 requests:",
                "    iana.org      3 requests",
                "    localtest.me  1 request",
                f"  log: {self.PATH}",
            ],
        )

    def test_at_most_the_limit_of_hosts_each_then_how_many_more(self) -> None:
        summary = self.summary(
            reached=Counter({f"h{index:02}.example": 100 + index for index in range(13)}),
            refused=Counter({f"r{index:02}.example": 1 + index for index in range(11)}),
            requests=79,
            skipped=2,
        )
        lines = egresslog.session_lines(summary, self.PATH)
        self.assertEqual(lines[2:4], ["    h12.example  112 B", "    h11.example  111 B"])
        self.assertEqual(
            lines[11:14], ["    h03.example  103 B", "    and 3 more hosts", "  refused 11 hosts, 66 requests:"]
        )
        self.assertEqual(lines[14], "    r10.example  11 requests")
        self.assertEqual(
            lines[-4:],
            [
                "    r01.example  2 requests",
                "    and 1 more host",
                "  2 lines of the log not in the proxy's format, skipped",
                f"  log: {self.PATH}",
            ],
        )
        self.assertEqual(len(lines), 1 + 1 + 10 + 1 + 1 + 10 + 1 + 1 + 1)

    def test_a_log_without_bytes_says_so_as_the_stats_page_does(self) -> None:
        legacy = self.summary(reached=Counter({"example.com": 0}), requests=2, unsized=2)
        self.assertEqual(
            egresslog.session_lines(legacy, self.PATH),
            [
                "TokenCrate: this session's egress through its proxy, bytes not recorded:",
                "  reached 1 host:",
                "    example.com",
                "  refused 0 hosts",
                f"  log: {self.PATH}",
            ],
        )
        mixed = self.summary(reached=Counter({"example.com": 8_096}), sent=3_057, received=5_039, requests=3, unsized=2)
        self.assertEqual(
            egresslog.session_lines(mixed, self.PATH)[0],
            "TokenCrate: this session's egress through its proxy, 3.1 kB sent and 5.0 kB received "
            "(2 requests without bytes recorded):",
        )

    def test_no_request_or_an_unreadable_log_is_one_line_naming_the_log(self) -> None:
        self.assertEqual(
            egresslog.session_lines(self.summary(), self.PATH),
            [f"TokenCrate: this session sent no request through its proxy (log: {self.PATH})"],
        )
        self.assertEqual(
            egresslog.session_lines(None, self.PATH),
            [f"TokenCrate: this session's proxy log could not be read: {self.PATH}"],
        )


if __name__ == "__main__":
    unittest.main()
