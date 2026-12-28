"""The HTML stats page over synthetic transcripts: what it renders, what
it never carries, and the loopback server around it."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import shutil
import subprocess
import threading
import time
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from tempfile import TemporaryDirectory

from tests.test_egresslog import REFUSED, TUNNEL
from tests.test_stats import write_transcripts
from tokencrate import TokenCrateError, egresslog, env, stats
from tokencrate.stats import history
from tokencrate.stats import page as statspage
from tokencrate.stats import server as statsserver

# The vendored chart library, byte-for-byte the files of the published
# npm artifact https://registry.npmjs.org/uplot/-/uplot-1.6.32.tgz (MIT).
# A version bump must change these hashes, so it can never hide inside a
# collapsed vendor diff; git already guards the bytes themselves.
VENDOR_HASHES = {
    "vendor/uPlot.iife.js": "1b71fc5e6b5b572922ed9941ed21d067207c8e5ecac0d35de66fd65d9686e791",
    "vendor/uPlot.min.css": "df630c6a8d6f8eeaff264b50f73ce5b114f646ffd9a0bb74f049b0a00135fa04",
}


def island(page: str) -> dict:
    """The chart's JSON data island, as the page script reads it."""
    matched = re.search(r'<script type="application/json" id="ecdf-data">(.*?)</script>', page, re.DOTALL)
    assert matched
    return json.loads(matched.group(1).replace("<\\/", "</"))


def settings_for(root: Path, router_url: str) -> env.Settings:
    """Settings whose model server is the fake router and whose agents and
    build directories are below `root`."""
    values = {
        "LLM_PORT": router_url.rpartition(":")[2],
        "LLM_AGENTS_DIR": str(root / "agents"),
        "LLM_MODEL_SERVER": "true",
        "LLM_DASHBOARD": "true",
        "LLM_DEVICE": "nvidia",
    }
    return env.Settings(root, values, {}, None)


def make_session(model: str) -> stats.Session:
    request = stats.Request(
        provider="tokencrate",
        model=model,
        input=100,
        output=10,
        cache_read=0,
        cache_write=0,
        context=110,
        stop_reason="stop",
        ttft_ms=None,
        duration_ms=None,
    )
    return stats.Session("pi", requests=[request])


class FakeRouter:
    """A loopback stand-in for the model server's API: `/models` with one
    loaded profile (`loaded`, None for none), an unloaded one, and a
    hostile name; every path it is asked is recorded."""

    def __init__(self) -> None:
        self.loaded: str | None = "ci-small"
        self.asked: list[str] = []
        router = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_arguments) -> None:
                return

            def do_GET(self) -> None:
                router.asked.append(self.path)
                if self.path != "/models":
                    self.send_response(404)
                    self.end_headers()
                    return
                listed = [{"id": router.loaded, "status": {"value": "loaded"}}] if router.loaded else []
                body = json.dumps(
                    {
                        "data": [
                            *listed,
                            {"id": "ci-idle", "status": {"value": "unloaded"}},
                            {"id": "<script>alert(1)</script>", "status": {"value": "loaded"}},
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def write_samples(directory: Path, rows: list[tuple[int, int, str]]) -> None:
    """Collector day files with one sample per (time, up, profile)."""
    directory.mkdir(parents=True, exist_ok=True)
    for t, up, profile in rows:
        path = directory / time.strftime("%Y-%m-%d.csv", time.gmtime(t))
        # The collector's columns: its two speed gauges are not read.
        columns = (*history.COLUMNS[:3], "prompt_tokens_seconds", "predicted_tokens_seconds", *history.COLUMNS[3:])
        header = "" if path.exists() else ",".join(columns) + "\n"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"{header}{t},{up},{profile},,,{t},1,{t},1,1,0,,,\n")


class StatsPageTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory(prefix="tokencrate-stats-")
        self.addCleanup(tmp.cleanup)
        self.agents_dir = Path(tmp.name)
        write_transcripts(self.agents_dir)

    def test_the_saved_page_is_the_usage_band_with_its_chart_and_tables(self) -> None:
        page = statspage.html(stats.read_sessions(self.agents_dir))
        # An inline icon: no request for /favicon.ico, saved or served.
        self.assertIn('<title>TokenCrate stats</title>\n<link rel="icon" href="data:,">\n', page)
        self.assertIn("<title>TokenCrate stats</title>", page)
        # The saved page never reloads or polls: no meta refresh, no served
        # script, no Now or History band.
        self.assertNotIn("http-equiv", page)
        self.assertNotIn("served-script", page)
        self.assertNotIn("/history", page)
        self.assertNotIn('id="now"', page)
        self.assertNotIn('id="history"', page)
        # The chart: the inlined library, its mount, and one aligned series
        # in the data island, without a legend.
        self.assertIn("uPlot.js", page)
        self.assertIn('<div id="ecdf" role="img" tabindex="0"', page)
        self.assertIn("<figcaption>How many requests would fit in a context of a given size</figcaption>", page)
        self.assertNotIn('class="legend"', page)
        # The heading names the scope; three figures replace the tiles.
        self.assertIn(
            '<h2 id="usage-h">Usage <small>from the agent transcripts · 3 sessions, 6 requests · all time</small></h2>',
            page,
        )
        self.assertIn(
            '<p class="figures"><span>Cache-read share <b>59%</b></span><span>Requests over 32K <b>0%</b></span>'
            "<span>Sessions in the last 24 h <b>0</b></span></p>",
            page,
        )
        self.assertNotIn('class="tile"', page)
        # The tables carry the same cells as the Markdown report, in scroll
        # regions with column headers, and whole numbers get separators; one
        # agent means no Agent column and no total row.
        self.assertIn('<tr><td class="n">3</td><td class="n">6</td><td class="n">1</td><td class="n">4m 00s</td>', page)
        self.assertIn('<div class="scroll" role="region" tabindex="0" aria-label="Sessions">', page)
        self.assertIn('<th class="n" scope="col"><button type="button">Sessions</button></th>', page)
        self.assertIn('<td class="n">16,500</td>', page)
        self.assertNotIn(">Agent<", page)
        self.assertNotIn("<tfoot>", page)
        self.assertNotIn("title=", page)
        self.assertIn('<h3 id="definitions">Definitions</h3>\n<ul class="definitions">\n<li><b>Context</b>:', page)
        # The saved page has no verdict; the fit table follows the slots.
        self.assertNotIn('class="verdict"', page)
        self.assertIn("No profiles yet", page)
        fitted = statspage.html(stats.read_sessions(self.agents_dir), slots={"ci-small": 16384})
        self.assertIn('<tr><td>ci-small</td><td class="n">16,384</td><td class="n">3</td>', fitted)
        # The render time is in the footer; nothing names the directory.
        self.assertNotIn("LLM_AGENTS_DIR", page)
        self.assertRegex(page, r"<footer>Rendered 20\d\d-\d\d-\d\d \d\d:\d\d:\d\d [A-Z]+\.</footer>")
        cutoff = stats.since_cutoff("2026-09-21T17:30:00+00:00")
        filtered = statspage.html(
            stats.read_sessions(self.agents_dir, stats.Filter(since=cutoff)), selection=stats.Filter(since=cutoff)
        )
        self.assertIn("· 2 sessions, 3 requests · since 2026-09-21T17:30:00+00:00</small></h2>", filtered)
        # Section links in the sticky header, the share meters, and
        # monospace model cells.
        self.assertIn('<header class="top"><div class="bar"><h1>TokenCrate stats</h1><nav aria-label="Sections">', page)
        self.assertIn('<a class="sub" href="#context">Context</a><a class="sub" href="#profile-fit">', page)
        self.assertIn('<a class="sub" href="#definitions">Definitions</a></nav>', page)
        # The saved header keeps its links at every width: no divider, no
        # second copy in the band, and no key for a refresh.
        self.assertNotIn('class="sep"', page)
        self.assertNotIn('class="band-links"', page)
        self.assertNotIn("data-key=", page)
        self.assertIn('<h3 id="providers-and-models">', page)
        self.assertIn('<td class="n share" style="--share: 59%">59%</td>', page)
        self.assertIn('<td class="mono">acme/model/x</td>', page)
        self.assertIn('<td>openrouter</td><td class="mono">acme/model/x</td>', page)
        # Escaping: a transcript string cannot smuggle markup into the page.
        self.assertNotIn("<script>alert", statspage.html([make_session("<script>alert(1)</script>")]))
        for secret in ("TOPSECRET", "PROJECTSECRET", "/srv/"):
            self.assertNotIn(secret, page)

    def test_the_served_page_has_a_header_and_three_bands(self) -> None:
        sessions = stats.read_sessions(self.agents_dir)
        page = statspage.html(sessions, slots={"ci-small": 16384}, served=statspage.Served("ci-small", device="nvidia"))
        self.assertNotIn("http-equiv", page)
        self.assertNotIn("<footer>", page)
        # The header: status line, the range control (6 h by default, as a
        # radio group and a select for narrow windows), the band links
        # before the table links.
        self.assertIn('<p class="status" id="status" data-state="loading">', page)
        self.assertIn('<input type="radio" name="range" value="6h" checked><span>6 h</span>', page)
        self.assertIn('<option value="6h" selected>6 h</option>', page)
        self.assertEqual(page.count(" checked>"), 1)
        self.assertIn(
            '<nav aria-label="Sections"><a href="#now">Now</a><a href="#history" id="history-link">History</a>'
            '<a href="#usage">Usage</a><span class="sep" aria-hidden="true"></span><a class="sub" href="#context">',
            page,
        )
        self.assertIn('role="status" id="announce"', page)
        # The bands in order; four Now cells on nvidia, three elsewhere, and
        # draft acceptance only while an MTP profile is loaded.
        bands = re.findall(r'<section class="band" id="(\w+)"', page)
        self.assertEqual(bands, ["now", "history", "usage"])
        self.assertEqual(
            re.findall(r'class="cell[^"]*" data-cell="(\w+)">', page), ["generation", "prompt", "requests", "gpu"]
        )
        self.assertIn('<div class="cell" data-cell="acceptance" hidden>', page)
        self.assertIn('<div class="cell" data-cell="gpu">', page)
        self.assertIn('<div class="now" id="now-cells" aria-busy="true">', page)
        amd = statspage.html(sessions, served=statspage.Served(device="amd"))
        self.assertEqual(re.findall(r'class="cell[^"]*" data-cell="(\w+)">', amd), ["generation", "prompt", "requests"])
        mtp = statspage.html(sessions, served=statspage.Served("ci-mtp", device="nvidia", mtp=("ci-mtp", "x")))
        self.assertIn('<div class="cell" data-cell="acceptance"><div class="label">Draft acceptance</div>', mtp)
        self.assertIn('data-mtp="ci-mtp x"', mtp)
        self.assertIn(
            '<h2 id="history-h" tabindex="-1">History <small id="history-scope">last 6 h · 30-s points</small></h2>',
            page,
        )
        self.assertIn('<span class="read-at"> · read ', page)
        # The header's table links give way at narrow widths to the band's
        # copy at its top; Retry hands focus to a band heading.
        self.assertIn(
            '<h2 id="usage-h">Usage <small>from the agent transcripts · 3 sessions, 6 requests · all time'
            '<span class="read-at"> · read ',
            page,
        )
        self.assertRegex(
            page,
            r'</small></h2>\n<nav class="band-links" aria-label="Usage sections"><a class="sub" href="#context">Context'
            r'</a><a class="sub" href="#profile-fit">Profile fit</a>.*<a class="sub" href="#definitions">Definitions'
            r'</a></nav>\n<p class="figures">',
        )
        self.assertIn("nav .sep ~ .sub { display: none; }", page)
        self.assertIn('<h2 id="now-h" tabindex="-1">', page)
        # The script's facts sit on its tag; it reads /history and the page.
        self.assertIn(
            '<script id="served-script" data-collector="0" data-device="nvidia" data-default-range="6h" '
            'data-usage="60000" data-mtp="">',
            page,
        )
        self.assertIn('"/history?since="', page)
        self.assertIn('"/history?" + query', page)
        self.assertIn('"range=" + encodeURIComponent(asked)', page)
        self.assertNotIn("/live", page)
        # The History band: the takeaway, the readout, the profile band, and
        # five chart frames at their final heights, the last holding the
        # time axis; elsewhere than nvidia the two GPU charts and the GPU
        # column are hidden. The zoom's way back sits in the range control.
        self.assertIn('<p class="takeaway lead" id="history-takeaway"></p>', page)
        self.assertIn('<div class="charts" id="history-charts" data-state="loading">', page)
        self.assertIn('<ol class="profiles" id="profile-band" aria-labelledby="profile-band-h"></ol>', page)
        self.assertEqual(
            re.findall(r'data-chart="(\w+)"', page), ["generation", "prompt", "requests", "memory", "power"]
        )
        self.assertIn('<div class="plot" data-height="70" style="height: 112px"', page)
        self.assertIn('<caption id="profiles-h">Profiles in the last 6 h</caption>', page)
        self.assertEqual(page.count(" data-gpu hidden"), 0)
        self.assertIn('<button type="button" class="custom" id="range-custom" hidden>', page)
        self.assertEqual(amd.count(" data-gpu hidden"), 3)
        self.assertEqual(amd.count('style="height: 112px"'), 1)
        self.assertIn(
            '<div class="chart" data-chart="requests"><div class="head"><b>Requests running and queued</b>', amd
        )
        later = statspage.html(sessions, served=statspage.Served(range="24h", collector=True))
        self.assertIn('value="24h" checked', later)
        self.assertIn("last 24 h · 1-min points", later)
        self.assertIn('data-collector="1" data-device=""', later)

    def test_the_usage_key_follows_the_band_without_its_read_time(self) -> None:
        sessions = stats.read_sessions(self.agents_dir)

        def key(rendered: str) -> str:
            return re.search(r'<section class="band" id="usage" aria-labelledby="usage-h" data-key="(\w+)">', rendered)[
                1
            ]

        served = statspage.Served(device="nvidia")
        first = statspage.html(sessions, served=served)
        with unittest.mock.patch.object(statspage.time, "strftime", return_value="23:59"):
            later = statspage.html(sessions, served=served)
        self.assertIn(" · read 23:59", later)
        self.assertEqual(key(first), key(later))
        self.assertNotEqual(key(first), key(statspage.html(sessions[:1], served=served)))

    def test_the_usage_band_ends_with_one_egress_row_per_session_log(self) -> None:
        sessions = stats.read_sessions(self.agents_dir)
        # Read only when the caller read the logs; none read is a note.
        self.assertNotIn('id="egress"', statspage.html(sessions))
        empty = statspage.html(sessions, egress=[])
        self.assertIn('<h3 id="egress">Egress</h3>\n<p>No session proxy logs in this scope:', empty)
        self.assertIn('<a class="sub" href="#egress">Egress</a><a class="sub" href="#definitions">', empty)
        self.assertIn("<li><b>Sent, Received</b>:", empty)
        many = egresslog.Summary("PROJECT<b>", "agent-0123456789ab")
        for index in range(7):
            many.add(
                egresslog.Entry(1796766298.0 + index, f"h{index}.example.com", False, 100 * (7 - index), 2_500_000)
            )
        many.add(egresslog.Entry(1796766310.0, "<script>x</script>", True, 57, 3380))
        quiet = egresslog.Summary("other", "pi-web")
        quiet.add(egresslog.parse_line(TUNNEL))
        page = statspage.html(sessions, egress=[many, quiet])
        self.assertIn(
            "<p>From the session proxies' logs: 2 sessions reached 8 hosts, 1 refused; 5.9 kB sent, "
            "17.5 MB received.</p>",
            page,
        )
        self.assertIn('<div class="scroll" role="region" tabindex="0" aria-label="Egress">', page)
        self.assertIn('<th scope="col"><button type="button">Hosts reached</button></th>', page)
        self.assertIn('<th class="n" scope="col"><button type="button">Sent</button></th>', page)
        # The hosts the most bytes went to come first, five shown, the rest
        # folded; every log string is escaped; sizes sort by their bytes.
        self.assertIn(
            '<td class="hosts" data-sort="7"><b>7</b> <span class="names">h0.example.com, h1.example.com, '
            "h2.example.com, h3.example.com, h4.example.com, "
            '<details data-key="PROJECT&lt;b&gt;/agent-0123456789ab/reached">'
            "<summary>2 more</summary>h5.example.com, "
            "h6.example.com</details></span></td>",
            page,
        )
        refused = '<td class="hosts" data-sort="1"><b>1</b> <span class="names">&lt;script&gt;x&lt;/script&gt;</span>'
        self.assertIn(refused, page)
        self.assertIn('<td class="nowrap">PROJECT&lt;b&gt;</td>', page)
        self.assertNotIn("<script>x", page)
        self.assertIn(
            '<td class="n nowrap" data-sort="2857">2.9 kB</td><td class="n nowrap" data-sort="17503380">17.5 MB</td>',
            page,
        )
        self.assertIn(
            '<tr><td class="mono nowrap">pi-web</td><td class="nowrap">other</td>'
            '<td class="nowrap" data-sort="1796766298">',
            page,
        )
        self.assertIn('<td class="hosts" data-sort="0">0</td>', page)
        self.assertEqual(
            [
                statspage.size_text(count)
                for count in (0, 999, 1000, 999_949, 999_950, 12_345_678, 999_999_999, 4_000_000_000_000)
            ],
            ["0 B", "999 B", "1.0 kB", "999.9 kB", "1.0 MB", "12.3 MB", "1.0 GB", "4,000.0 GB"],
        )
        # A log without byte fields reads not recorded and sorts below 0 B;
        # one with some lines without them sums the bytes the others record.
        legacy = TUNNEL.replace(',"sent":"3057","received":"5039"', "")
        unsized = egresslog.Summary("old", "ui-pi-web")
        unsized.add(egresslog.parse_line(legacy))
        page = statspage.html(sessions, egress=[unsized])
        self.assertIn("1 session reached 1 host, 0 refused; bytes not recorded.</p>", page)
        not_recorded = '<td class="n nowrap" data-sort="-1">not recorded</td>'
        self.assertIn(f"{not_recorded}{not_recorded}</tr>", page)
        quiet.add(egresslog.parse_line(legacy))
        page = statspage.html(sessions, egress=[quiet, unsized])
        self.assertIn("3.1 kB sent, 5.0 kB received (2 requests without bytes recorded).</p>", page)
        self.assertIn('<td class="n nowrap" data-sort="3057">3.1 kB</td>', page)
        self.assertEqual(page.count(not_recorded), 2)
        # A cell names at most EGRESS_HOST_LIMIT hosts and counts the rest.
        crowded = egresslog.Summary("p", "agent-0123456789ab")
        for index in range(20_000):
            crowded.add(egresslog.Entry(1796766298.0, f"h{index:05}.example.com", False, 20_000 - index, 0))
        cell = statspage.hosts_cell([host for host, _ in crowded.reached.most_common()], "p/x/reached")
        self.assertEqual(cell.count(".example.com"), statspage.EGRESS_HOST_LIMIT)
        self.assertIn("<summary>19,995 more</summary>", cell)
        self.assertTrue(cell.endswith("h00099.example.com, and 19,900 more in the log</details></span></td>"))

    def test_each_range_names_the_resolution_the_server_buckets_it_at(self) -> None:
        self.assertEqual(
            [statspage.points_text(name) for name in history.RANGES],
            ["5-s points", "5-s points", "30-s points", "1-min points", "10-min points", "30-min points", "2-h points"],
        )
        self.assertEqual(list(statspage.RANGE_LABELS), list(history.RANGES))

    def test_the_data_island_is_aligned_bounded_and_right_continuous(self) -> None:
        data = island(statspage.html(stats.read_sessions(self.agents_dir)))
        # The fixture's largest context is 19,160 tokens: an 8,192-token
        # tick and one x axis from 0 to the next tick multiple.
        self.assertEqual(data["tick"], 8192)
        self.assertEqual(data["xmax"], 24576)
        self.assertEqual(data["x"][0], 0)
        self.assertEqual(data["x"][-1], 24576)
        self.assertEqual(data["x"], sorted(data["x"]))
        values = data["values"]
        self.assertEqual(len(values), len(data["x"]))
        # Leading zeros up to the first observed context, monotone to the
        # full share, and the flat tail out to xmax.
        self.assertEqual(values[0], 0)
        self.assertEqual(values, sorted(values))
        self.assertEqual(values[-1], 1.0)
        # A one-point distribution still spans the axis.
        data = island(statspage.html([make_session("qwen-solo")]))
        self.assertEqual((data["values"][0], data["values"][-1]), (0, 1.0))

    def test_the_chart_marks_the_compaction_and_one_slot(self) -> None:
        sessions = stats.read_sessions(self.agents_dir)
        # No rendered profiles: the compaction p50 is the only mark.
        self.assertEqual(
            island(statspage.html(sessions))["marks"],
            [{"label": "compaction p50", "short": "compaction", "value": 16500}],
        )
        # The most-used rendered profile's slot (the fixture's local model
        # is not a rendered profile, so none is marked) ...
        self.assertEqual(len(island(statspage.html(sessions, slots={"ci-small": 32768}))["marks"]), 1)
        # ... unless a request names it: the axis extends to a slot within
        # twice the largest context, and a roomier slot is marked beyond.
        slots = {"qwen-fixture": 32768, "other": 1024}
        data = island(statspage.html(sessions, slots=slots))
        self.assertEqual(
            data["marks"][1],
            {"label": "qwen-fixture slot (most used)", "short": "slot", "value": 32768, "beyond": False},
        )
        self.assertEqual(data["xmax"], 32768)
        data = island(statspage.html(sessions, slots={"qwen-fixture": 131072}))
        self.assertEqual(data["marks"][1]["beyond"], True)
        self.assertEqual(data["xmax"], 24576)
        # The served page marks the loaded profile and judges it in the Now band.
        slots = {"ci-small": 16384, "ci-big": 32768}
        served = statspage.html(sessions, slots=slots, served=statspage.Served("ci-small"))
        self.assertEqual(island(served)["marks"][1]["label"], "ci-small slot (loaded)")
        self.assertIn(
            '<p class="verdict" id="verdict" data-status="critical" data-judged="profile:ci-small"><span '
            'class="dot" aria-hidden="true">\u2715</span>'
            "<span><b>ci-small</b> (slot 16,384 tokens, loaded): 3 of 6 requests in the usage report (50%) "
            "would not fit.</span></p>\n</section>",
            served,
        )
        served = statspage.html(sessions, slots={"ci-big": 32768}, served=statspage.Served("ci-big"))
        self.assertIn(
            'data-status="good" data-judged="profile:ci-big"><span class="dot" aria-hidden="true">\u2713</span>'
            "<span><b>ci-big",
            served,
        )
        self.assertIn("(slot 32,768 tokens, loaded): every request in the usage report fits.</span></p>", served)
        served = statspage.html(sessions, slots={"ci-big": 32768}, served=statspage.Served())
        self.assertIn('data-status="none" data-judged="none">', served)
        self.assertIn("No profile loaded; the Profile fit table judges every profile that can load.", served)
        served = statspage.html(sessions, slots={"ci-big": 32768}, served=statspage.Served(down=True))
        self.assertIn('data-status="none" data-judged="down">', served)
        self.assertIn("Model server not reachable; the Profile fit table judges", served)
        served = statspage.html(sessions, served=statspage.Served("ci-big"))
        self.assertIn('data-status="none" data-judged="profile:ci-big">', served)
        self.assertIn(
            "<b>ci-big</b> is loaded, but is not a profile the last up prepared; the Profile fit table", served
        )
        # The script reads the page again when the Now band sees another
        # state than the one the verdict judged: down, none, or a profile.
        self.assertIn('seen === verdict.getAttribute("data-judged")', served)
        self.assertIn("    judgeAgain(kind, profile);\n  }", served)

    def test_the_vendored_chart_library_is_the_pinned_artifact(self) -> None:
        for name, expected in VENDOR_HASHES.items():
            blob = statspage.asset(name)
            self.assertEqual(hashlib.sha256(blob.encode("utf-8")).hexdigest(), expected, name)
            # Inlined verbatim into <script>/<style>, so these substrings
            # would end the element early; their absence is hash-frozen.
            for stop in ("</script", "</style", "<!--"):
                self.assertNotIn(stop, blob, name)
        page = statspage.html([make_session("qwen-solo")])
        self.assertIn("Copyright (c) 2025, Leon Sorokin", page)  # the license header ships with every page
        # The page's own scripts are inlined the same way.
        for name in ("stats.js", "served.js"):
            for stop in ("</script", "<!--"):
                self.assertNotIn(stop, statspage.asset(name), name)

    def test_the_skeleton_slots_are_exactly_what_the_renderer_fills(self) -> None:
        # `substitute` would raise on a slot the renderer misses; this pins
        # the other direction, a skeleton edit that drops or renames one.
        identifiers = Template(statspage.asset("stats.html")).get_identifiers()
        slots = ["bands", "footer", "header", "script", "served", "style", "vendorscript", "vendorstyle"]
        self.assertEqual(sorted(identifiers), slots)


@unittest.skipUnless(shutil.which("node"), "node is required to run the History y axis")
class HistoryAxisTests(unittest.TestCase):
    def y_axis(self, cases: list[tuple[float, bool, int]]) -> list[dict[str, float]]:
        # served.js is one browser script; its yAxis function is pure, so it
        # runs alone under node.
        found = re.search(r"\n  function yAxis\(.*?\n  }\n", statspage.asset("served.js"), re.DOTALL)
        assert found, "served.js has no yAxis function"
        driver = found.group(0) + f"console.log(JSON.stringify({json.dumps(cases)}.map((c) => yAxis(...c))));"
        run = subprocess.run(["node", "-e", driver], capture_output=True, text=True, check=True, timeout=60)
        return json.loads(run.stdout)

    def test_the_top_label_reaches_the_largest_value_in_whole_steps_for_counts(self) -> None:
        cases = [
            (3, True, 2),
            (3, True, 4),
            (7, True, 2),
            (7, True, 4),
            (1, True, 2),
            (0, True, 2),
            (2, True, 2),
            (35, False, 4),
            (479, False, 3),
            (31.8, False, 2),
            (0.9, False, 2),
            (0.3, False, 4),
            (0, False, 4),
            (575, False, 2),
            (2.2e9, False, 4),
        ]
        axes = self.y_axis(cases)
        for (largest, whole, intervals), axis in zip(cases, axes, strict=True):
            with self.subTest(largest=largest, whole=whole, intervals=intervals):
                step, top = axis["step"], axis["top"]
                self.assertGreaterEqual(top, largest)
                self.assertLessEqual(round(top / step), intervals)
                self.assertAlmostEqual(top / step, round(top / step))
                # Whole steps for counts, one decimal at most otherwise.
                self.assertAlmostEqual(step * (1 if whole else 10), round(step * (1 if whole else 10)))
        self.assertEqual(axes[0], {"step": 2, "top": 4})  # requests at most 3 on the short chart: 0, 2, 4
        self.assertEqual(axes[1], {"step": 1, "top": 3})
        self.assertEqual(axes[3], {"step": 2, "top": 8})  # at most 7: never a 2.5 step
        self.assertEqual(axes[7], {"step": 10, "top": 40})  # generation at 35 tokens/s: 0 to 40


@unittest.skipUnless(shutil.which("node"), "node is required to run the Now state")
class NowStateTests(unittest.TestCase):
    def kinds(self, cases: list[tuple[bool, list, str | None, bool]]) -> list[str]:
        # served.js's nowKind and startedDown are pure given the collector
        # flag, STALE, and loadedProfile, so they run alone under node.
        source = statspage.asset("served.js")
        found = [
            re.search(rf"\n  function {name}\(.*?\n  }}\n", source, re.DOTALL)
            for name in ("startedDown", "nowKind", "loadedProfile")
        ]
        assert all(found), "served.js lacks startedDown, nowKind, or loadedProfile"
        to = 1_800_000_000
        datas = []
        for collector, ups, profile, moved in cases:
            filled = [index for index, up in enumerate(ups) if up is not None]
            newest = to - 5 * (len(ups) - 1 - filled[-1]) if filled else None
            data = {"to": to, "newest_t": newest, "newest_profile": profile, "series": {"up": ups}}
            datas.append([collector, data, filled, moved])
        driver = (
            "var STALE = 30, collector;"
            + "".join(match.group(0) for match in found)
            + f"console.log(JSON.stringify({json.dumps(datas)}.map((c) => {{ collector = c[0]; "
            "return nowKind(c[1], c[2], c[3]); })));"
        )
        run = subprocess.run(["node", "-e", driver], capture_output=True, text=True, check=True, timeout=60)
        return json.loads(run.stdout)

    def test_the_now_state_tells_a_starting_router_and_a_switched_off_collector(self) -> None:
        empty = [None] * 13
        cases = {
            # LLM_DASHBOARD=false and `up`: the last sample before `down`,
            # 25 s old, is no profile loaded now ...
            "off": (False, [1] * 8 + [None] * 5, "ci-small", False),
            # ... unless a newer sample came since the first read.
            "normal": (False, [1] * 13, "ci-small", True),
            # The collector's first samples after `up`, the router not yet up.
            "starting": (True, empty[:11] + [0, 0], None, False),
            # A restart inside the window: the samples before the gap were up.
            "starting again": (True, [1, 1, 1, 1, None, None, None, None, None, None, 0, 0, 0], None, False),
            # A router that stopped answering while the collector ran.
            "down": (True, [1] * 10 + [0] * 3, "ci-small", False),
            "down with a late sample": (True, [1] * 9 + [None, 0, 0, 0], "ci-small", False),
            "down all window": (True, [0] * 13, None, False),
            "waiting": (True, empty, None, False),
            "idle": (True, [1] * 13, None, False),
            "first": (True, empty[:12] + [1], "ci-small", False),
            "stopped": (True, [1] * 5 + [None] * 8, "ci-small", False),
        }
        kinds = self.kinds(list(cases.values()))
        for (name, case), kind in zip(cases.items(), kinds, strict=True):
            with self.subTest(name):
                self.assertEqual(kind, name.split(" ")[0], case)


@unittest.skipUnless(shutil.which("node"), "node is required to run the Now row")
class NowRowTests(unittest.TestCase):
    # A minute of samples, 5 s each: 80 tokens over 1.5 busy seconds, then a
    # request too short to time, then none.
    SERIES = {
        "generation_busy": [None, 40, 80, None, None],
        "generated_tokens": [None, 40, 40, 1, 0],
        "prompt_busy": [None, 2000, None, None, None],
        "prompt_tokens": [None, 500, 0, 0, 0],
        "gpu_memory_mib": [None, None, None, None, 8192],
        "gpu_memory_total_mib": [None, None, None, None, 32768],
    }

    def run_script(self, names: tuple[str, ...], script: str) -> dict:
        # These functions of served.js touch no page state but what `script`
        # hands them, so they run alone under node.
        source = statspage.asset("served.js")
        found = [re.search(rf"\n  function {name}\(.*?\n  }}\n", source, re.DOTALL) for name in names]
        assert all(found), f"served.js lacks one of {names}"
        driver = "".join(match.group(0) for match in found) + script
        run = subprocess.run(["node", "-e", driver], capture_output=True, text=True, check=True, timeout=60)
        return json.loads(run.stdout)

    def test_a_speed_is_tokens_over_busy_seconds_and_memory_is_in_gib(self) -> None:
        out = self.run_script(
            ("number", "windowSpeed", "gpuParts"),
            f"var series = {json.dumps(self.SERIES)};"
            "console.log(JSON.stringify({ generation: windowSpeed(series, 'generation'),"
            " prompt: windowSpeed(series, 'prompt'), idle: windowSpeed({ generation_busy: [null],"
            " generated_tokens: [0] }, 'generation'), gpu: gpuParts(series, 4) }));",
        )
        # 80 tokens in 1 s at 40 tokens/s and 0.5 s at 80.
        self.assertAlmostEqual(out["generation"], 80 / 1.5)
        self.assertEqual((out["prompt"], out["idle"]), (2000, None))
        self.assertEqual(out["gpu"], {"parts": ["8.0", ["small", "of 32.0 GiB"]], "share": 25})

    def test_text_reaches_the_page_as_text(self) -> None:
        out = self.run_script(
            ("fill",),
            "var made = []; var document = { createTextNode: (text) => ({ text }),"
            " createElement: (tag) => { var element = { tag }; made.push(element); return element; } };"
            "var node = { children: [], appendChild(child) { this.children.push(child); } };"
            "fill(node, ['<i>a</i>', ['b', '<img onerror=x>']]); console.log(JSON.stringify(node.children));",
        )
        self.assertEqual(out, [{"text": "<i>a</i>"}, {"tag": "b", "textContent": "<img onerror=x>"}])

    def test_the_memory_chart_is_in_gib(self) -> None:
        self.assertIn("factor: 1 / 1024,", statspage.asset("served.js"))


class StatsServeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory(prefix="tokencrate-stats-")
        self.addCleanup(tmp.cleanup)
        self.router = FakeRouter()
        self.addCleanup(self.router.close)
        self.settings = settings_for(Path(tmp.name), self.router.url)
        self.agents_dir = self.settings.agents_dir
        write_transcripts(self.agents_dir)
        self.settings.build_dir.mkdir()
        pi_list = self.settings.build_dir / "agents" / "pi" / "models.json"
        pi_list.parent.mkdir(parents=True)
        pi_list.write_text(
            json.dumps({"providers": {"tokencrate": {"models": [{"id": "ci-small", "contextWindow": 16384}]}}}),
            encoding="utf-8",
        )
        self.server = statsserver.stats_server(self.settings, 0)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def fetch(self, path: str, host: str | None = None) -> tuple[int, str]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        headers = {"Host": host} if host else {}
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8")

    def test_the_page_is_served_on_its_own_loopback_names_only(self) -> None:
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        status, body = self.fetch("/")
        self.assertEqual(status, 200)
        self.assertIn("<title>TokenCrate stats</title>", body)
        # The served page carries its script and never reloads itself.
        self.assertIn('<script id="served-script" data-collector="1" data-device="nvidia"', body)
        self.assertNotIn("http-equiv", body)
        self.assertIn('<link rel="icon" href="data:,">', body)
        # Without collector samples the verdict is about the profile one
        # `/models` call reports loaded, against the rendered slots; the fake
        # router loads ci-small, whose 16K slot would refuse three requests.
        self.assertIn("<b>ci-small</b> (slot 16,384 tokens, loaded): 3 of 6 requests in the usage report (50%)", body)
        self.assertEqual(self.router.asked, ["/models"])
        self.assertIn("<tr><td>ci-small</td>", body)
        # The range in the URL is the checked one; anything else is 6 h.
        self.assertIn('value="24h" checked', self.fetch("/?range=24h")[1])
        self.assertIn('value="6h" checked', self.fetch("/?range=%3Cscript%3E")[1])
        status, _ = self.fetch("/", host=f"localhost:{self.port}")
        self.assertEqual(status, 200)
        for foreign in ("evil.example", f"evil.example:{self.port}", "127.0.0.1", "127.0.0.1:1"):
            status, body = self.fetch("/", host=foreign)
            self.assertEqual(status, 403, foreign)
            self.assertIn("loopback host names", body)
        for gone in ("/elsewhere", "/live"):
            self.assertEqual(self.fetch(gone)[0], 404, gone)

    def test_the_usage_band_reads_the_session_proxies_logs_on_every_request(self) -> None:
        self.assertIn("<p>No session proxy logs in this scope:", self.fetch("/")[1])
        logs = self.agents_dir / "egress" / "PROJECTSECRET-0123456789ab"
        logs.mkdir(parents=True)
        (logs / "agent-0123456789ab.jsonl").write_text(f"{TUNNEL}\n{REFUSED}\n", encoding="utf-8")
        body = self.fetch("/")[1]
        self.assertIn('<tr><td class="mono nowrap">agent-0123456789ab</td><td class="nowrap">PROJECTSECRET</td>', body)
        self.assertIn('<td class="hosts" data-sort="1"><b>1</b> <span class="names">iana.org</span></td>', body)
        self.assertNotIn(str(logs), body)

    def test_the_verdict_takes_the_profile_of_a_fresh_sample_else_asks_the_router(self) -> None:
        now = int(time.time())
        self.router.loaded = None
        # A fresh sample names the profile; the router is not asked.
        write_samples(self.settings.metrics_dir, [(now - 10, 1, "ci-small"), (now - 5, 1, "ci-small")])
        body = self.fetch("/")[1]
        self.assertIn("<b>ci-small</b> (slot 16,384 tokens, loaded)", body)
        self.assertEqual(self.router.asked, [])
        # A fresh sample without a profile is an idle router ...
        write_samples(self.settings.metrics_dir, [(now - 1, 1, "")])
        body = self.fetch("/")[1]
        self.assertIn('data-judged="none"><span class="dot" aria-hidden="true"></span>No profile loaded; the', body)
        # ... and one that saw the router down says so.
        write_samples(self.settings.metrics_dir, [(now, 0, "")])
        body = self.fetch("/")[1]
        self.assertIn('data-judged="down"><span class="dot" aria-hidden="true"></span>Model server not reachable', body)
        self.assertEqual(self.router.asked, [])

    def test_without_the_model_server_no_program_on_its_port_is_asked(self) -> None:
        self.settings.values.update(LLM_MODEL_SERVER="false", LLM_DASHBOARD="false")
        self.assertIn('data-judged="none"', self.fetch("/")[1])
        self.assertEqual(self.router.asked, [])

    def test_the_page_names_the_rendered_profiles_that_draft_with_mtp(self) -> None:
        self.assertIn('data-mtp=""', self.fetch("/")[1])
        (self.settings.build_dir / "models.ini").write_text(
            "[*]\nspec-type = draft-mtp\n\n[ci-small]\nctx-size = 1\n\n[ci-mtp]\nspec-type = draft-mtp\n"
            "spec-draft-n-max = 2\n\n[ci-ngram]\nspec-type = ngram\n",
            encoding="utf-8",
        )
        self.assertIn('data-mtp="ci-mtp"', self.fetch("/")[1])
        self.assertEqual(statsserver.mtp_profiles(self.settings.build_dir / "missing"), ())

    def test_a_stale_sample_leaves_the_verdict_to_one_router_call(self) -> None:
        now = int(time.time())
        write_samples(self.settings.metrics_dir, [(now - 600, 1, "ci-idle"), (now - 595, 1, "ci-idle")])
        self.assertIn("<b>ci-small</b> (slot 16,384 tokens, loaded)", self.fetch("/")[1])
        self.assertEqual(self.router.asked, ["/models"])
        self.router.close()
        self.assertIn("Model server not reachable; the Profile fit table", self.fetch("/")[1])

    def test_with_the_collector_off_a_young_sample_leaves_the_verdict_to_the_router(self) -> None:
        # The last sample before `down`, read after an `up` with
        # LLM_DASHBOARD=false: the router, not the sample, says what is loaded.
        now = int(time.time())
        self.settings.values["LLM_DASHBOARD"] = "false"
        self.router.loaded = None
        write_samples(self.settings.metrics_dir, [(now - 30, 1, "ci-small"), (now - 25, 1, "ci-small")])
        body = self.fetch("/")[1]
        self.assertIn('data-collector="0"', body)
        self.assertIn('data-judged="none"><span class="dot" aria-hidden="true"></span>No profile loaded; the', body)
        self.assertEqual(self.router.asked, ["/models"])

    def test_history_answers_json_of_numbers_and_profile_names_on_the_same_names_only(self) -> None:
        now = int(time.time()) // 5 * 5
        write_samples(self.settings.metrics_dir, [(now - 10, 1, "ci-small"), (now - 5, 1, "ci-small")])
        status, body = self.fetch("/history?range=15m")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(
            sorted(data),
            sorted(
                "bucket_s coverage from gpu newest_profile newest_t profile_table profiles series t takeaway to".split()
            ),
        )
        self.assertEqual((data["bucket_s"], data["newest_t"], data["gpu"]), (5, now - 5, False))
        self.assertEqual((data["newest_profile"], data["profile_table"][0]["name"]), ("ci-small", "ci-small"))
        self.assertEqual(data["profiles"][-1][2], "ci-small")
        self.assertIn(1, data["series"]["running"])
        status, body = self.fetch(f"/history?since={now - 5}")
        self.assertEqual((status, json.loads(body)["t"][0]), (200, now - 5))
        status, body = self.fetch("/history?range=<script>")
        self.assertEqual(status, 400)
        self.assertNotIn("script", body)
        for foreign in ("evil.example", f"evil.example:{self.port}"):
            status, _ = self.fetch("/history?range=1h", host=foreign)
            self.assertEqual(status, 403, foreign)

    def test_without_transcripts_the_server_answers_503(self) -> None:
        with TemporaryDirectory(prefix="tokencrate-stats-") as empty:
            server = statsserver.stats_server(settings_for(Path(empty), self.router.url), 0)
            self.addCleanup(server.server_close)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            port = server.server_address[1]
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            self.addCleanup(connection.close)
            connection.request("GET", "/")
            response = connection.getresponse()
            self.assertEqual(response.status, 503)
            self.assertIn("no agent transcripts below", response.read().decode("utf-8"))

    def test_an_occupied_port_is_a_one_sentence_refusal(self) -> None:
        with self.assertRaises(TokenCrateError) as caught:
            statsserver.stats_server(self.settings, self.port)
        self.assertIn(f"cannot serve the stats page on 127.0.0.1:{self.port}", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
