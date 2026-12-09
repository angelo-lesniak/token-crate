"""The stats report as a self-contained HTML page.

`html` renders the `tables.build_tables` aggregation as one page with no
external scripts, styles, or fonts, so the saved file works from
`file://`. The page skeleton, stylesheet, and scripts are the assets under
`pages/` beside this module; the charts are drawn by uPlot, inlined from
the hash-pinned files under `pages/vendor/`. The skeleton is a
`string.Template` whose slots receive only finished, pre-escaped HTML -
every transcript-supplied string is escaped at the call site that formats
it, and the JSON data island carries only profile names from the rendered
configuration and numbers, with `</` escaped.

The saved page is the Usage band alone. The served page (`Served`) puts a
sticky header with the status line, the history range, and the band links
above three bands: Now (the last 60 s of the metrics collector's samples
and the verdict on the loaded profile), History (the selected range or a
zoom: the server's takeaway, the profile band, five charts on one time
axis, and the profiles of the range), and Usage. Its script reads
`/history` and fetches the page again every 60 s, and at once when the Now
band sees another profile than the verdict judged, to replace the Usage
band and the verdict in place; the band's key tells it whether anything
but the read time changed. The Usage band ends with the session proxies' logs
(`egresslog`) when the caller read them: one row per session in the
`--since` scope.
"""

from __future__ import annotations

import functools
import hashlib
import html as html_text
import json
import math
import re
import time
from collections import Counter
from dataclasses import dataclass
from importlib.resources import files
from string import Template

from .. import TokenCrateError
from ..egresslog import Summary
from .history import DEFAULT_RANGE, RANGES, bucket_for
from .report import RECENT_HOURS, counts_text, plural, since_text
from .tables import DEFINITIONS, build_tables, fit_verdict, percentile, share
from .transcripts import Filter, Request, Session

# How often the served page reads the transcripts again, in seconds.
USAGE_SECONDS = 60
RANGE_LABELS = {"15m": "15 min", "1h": "1 h", "6h": "6 h", "24h": "24 h", "7d": "7 d", "30d": "30 d", "90d": "90 d"}
# The History band's charts, top to bottom: name, title, what a point
# shows, plot height (px), and whether it needs a GPU reading.
HISTORY_CHARTS = (
    ("generation", "Generation speed, tokens/s", "while a request ran", 140, False),
    ("prompt", "Prompt speed, tokens/s", "while a request ran", 90, False),
    ("requests", "Requests running and queued", "highest per point · dashed: queued", 70, False),
    ("memory", "GPU memory, GiB", "highest per point · dashed: installed", 80, True),
    ("power", "GPU power, W", "average per point", 70, True),
)
PROFILE_COLUMNS = (
    ("Profile", False),
    ("Loaded", True),
    ("Generated tokens", True),
    ("Generation tokens/s p50", True),
    ("p90", True),
    ("Prompt tokens/s p50", True),
    ("Queued", True),
    ("GPU memory, highest (GiB)", True),
    ("Draft acceptance", True),
)


# The Egress table: the hosts a cell names before the rest fold away, and
# the most it names at all (a report session can reach thousands).
EGRESS_HOSTS = 5
EGRESS_HOST_LIMIT = 100
EGRESS_DEFINITIONS = (
    (
        "Hosts reached",
        "the hosts a session's proxy forwarded a request to, whether or not the host answered, the most bytes first.",
    ),
    (
        "Hosts refused",
        "the hosts the proxy refused: unlisted or denied names, names that do not resolve or resolve to a private "
        "address, addresses, and ports it does not serve; the most refusals first.",
    ),
    (
        "Sent, Received",
        "the bytes a session sent through its proxy, request headers included, and the bytes it got back, refusal "
        "pages included; a CONNECT tunnel counts every byte each way. The proxy's log holds no path, query, user, "
        "or header. A line without byte counts, from an older TokenCrate's log, is a request of unknown size: a "
        "session with only such lines reads not recorded, one with some sums the others.",
    ),
    (
        "Egress scope",
        "one row per session proxy log. With `--since`, only the requests at or after the cutoff count, while the "
        "tables above count a session whole.",
    ),
)


@dataclass(frozen=True)
class Served:
    """What only the served page knows: the profile the verdict judges
    (`loaded`) and whether the model server did not answer (`down`), the
    history range in the URL, whether the metrics collector is switched
    on, the llama service's device, and the rendered profiles that draft
    with MTP."""

    loaded: str | None = None
    down: bool = False
    range: str = DEFAULT_RANGE
    collector: bool = False
    device: str = ""
    mtp: tuple[str, ...] = ()


@functools.cache
def asset(name: str) -> str:
    """One file under `pages/` beside this module, read once per process."""
    try:
        return files(__package__).joinpath("pages").joinpath(name).read_text(encoding="utf-8")
    except OSError as error:
        # A partial copy of the checkout is the one way this happens.
        raise TokenCrateError(f"the stats page asset tokencrate/stats/pages/{name} is missing: {error}") from None


def prose(text: str) -> str:
    """Fixed report prose as HTML: escaped, with backtick pairs as code."""
    return re.sub(r"`([^`]*)`", r"<code>\1</code>", html_text.escape(text))


# Columns the page styles by their header: a share gets a meter under its
# percentage, a model name is set in monospace. The Markdown is untouched.
SHARE_COLUMNS = ("Cache-read share", "over 16K", "over 32K", "over 48K")
MONO_COLUMNS = ("Model",)


def tags(name: str, values: tuple[str, ...] | list[str], numeric: tuple[bool, ...], header=()) -> list[str]:
    """One header or data cell per column; numeric columns align right, a
    whole number gets its thousands separators (the Markdown keeps the
    plain digits), a share carries its meter, and a header is a button
    that sorts the table."""
    cells = []
    for index, (value, is_numeric) in enumerate(zip(values, numeric, strict=True)):
        classes = ["n"] if is_numeric else []
        text = html_text.escape(value)
        style = ""
        if name == "th":
            text = f'<button type="button">{text}</button>'
        elif is_numeric and value.isdigit():
            text = f"{int(value):,}"
        elif header and header[index] in SHARE_COLUMNS and value.endswith("%") and value[:-1].isdigit():
            classes.append("share")
            style = f' style="--share: {value}"'
        elif header and header[index] in MONO_COLUMNS:
            classes.append("mono")
        scope = ' scope="col"' if name == "th" else ""
        attributes = f' class="{" ".join(classes)}"' if classes else ""
        cells.append(f"<{name}{attributes}{scope}{style}>{text}</{name}>")
    return cells


def slug(title: str) -> str:
    """A section id from its title: `Profile fit` -> `profile-fit`."""
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def ecdf_points(requests: list[Request]) -> list[list[float]]:
    """The distribution as (context, share of requests at or below it),
    one point per distinct context, decimated to keep the page small."""
    contexts = sorted(request.context for request in requests)
    points: list[list[float]] = []
    for index, value in enumerate(contexts):
        cumulative = round((index + 1) / len(contexts), 4)
        if points and points[-1][0] == value:
            points[-1][1] = cumulative
        else:
            points.append([value, cumulative])
    if len(points) > 300:
        step = len(points) / 299
        points = [points[min(len(points) - 1, round(index * step))] for index in range(299)] + [points[-1]]
    return points


def slot_mark(sessions: list[Session], slots: dict[str, int], loaded: str | None) -> tuple[str, int] | None:
    """The one profile whose slot the chart marks: the loaded one on the
    served page when it is rendered, otherwise the rendered profile that
    served the most requests (a local request's model is its profile)."""
    if loaded in slots:
        return f"{loaded} slot (loaded)", slots[loaded]
    served = Counter(
        request.model for session in sessions for request in session.requests if request.model in slots
    ).most_common(1)
    if served:
        return f"{served[0][0]} slot (most used)", slots[served[0][0]]
    return None


def ecdf_chart(sessions: list[Session], slot: tuple[str, int] | None = None) -> str:
    """The context-per-request distribution as one figure: an ECDF step
    line drawn by the inlined uPlot from the data island. The island
    carries aligned arrays - the x axis of every plotted context size, and
    the share of requests at or below each of them, forward-filled (an
    ECDF is right-continuous, so the carried value is exact) with leading
    zeros and the flat tail to `xmax` - and the reference marks: the
    compaction p50 and `slot`, each with a short label for a narrow chart.
    The axis extends to a slot up to twice the largest context; a roomier
    slot is marked at the right edge instead, so the distribution keeps
    its width. Without a request the figure is an empty axis of one tick."""
    requests = [request for session in sessions for request in session.requests]
    points = ecdf_points(requests) if requests else []
    largest = max((point[0] for point in points), default=0)
    marks = []
    compactions = [tokens for session in sessions for tokens in session.compaction_tokens]
    if compactions:
        marks.append({"label": "compaction p50", "short": "compaction", "value": percentile(compactions, 0.5)})
    if slot is not None:
        marks.append({"label": slot[0], "short": "slot", "value": slot[1], "beyond": slot[1] > 2 * largest})
    span = max(largest, slot[1]) if slot is not None and slot[1] <= 2 * largest else largest
    tick = 8192
    while span > 8 * tick:
        tick *= 2
    xmax = max(tick, math.ceil(span / tick) * tick)
    columns = sorted({0, xmax, *(value for value, _ in points)})
    values, index, value = [], 0, 0.0
    for column in columns:
        while index < len(points) and points[index][0] <= column:
            value = points[index][1]
            index += 1
        values.append(value)

    # The island holds only profile names from the maintainer's rendered
    # configuration and numbers; the "</" escape keeps a future
    # transcript-supplied string from closing the tag.
    data = {"xmax": xmax, "tick": tick, "x": columns, "values": values, "marks": marks}
    island = json.dumps(data).replace("</", "<\\/")
    return (
        '<figure id="context">\n'
        "<figcaption>How many requests would fit in a context of a given size</figcaption>\n"
        '<div id="ecdf" role="img" tabindex="0" '
        'aria-label="Share of requests that fit at each context size; the arrow keys move the readout, '
        'and the Requests table carries the numbers"></div>\n'
        '<div id="tooltip"></div>\n'
        f'<script type="application/json" id="ecdf-data">{island}</script>\n'
        "</figure>"
    )


def verdict(sessions: list[Session], slots: dict[str, int], loaded: str | None, down: bool = False) -> str:
    """The Now band's last line: whether the loaded profile's slot fits the
    report's requests, in words, with a status mark beside them; `down`
    says the model server did not answer. `data-judged` records what it
    judged - `down`, `none`, or `profile:<name>` (a profile name has no
    colon) - so the script can tell when the Now band has moved on."""
    state = "down" if down else f"profile:{loaded}" if loaded else "none"
    judged = f' data-judged="{html_text.escape(state)}"'
    if loaded not in slots:
        if down:
            text = "Model server not reachable; "
        elif loaded:
            text = f"<b>{html_text.escape(loaded)}</b> is loaded but not in the rendered model list; "
        else:
            text = "No profile loaded; "
        return (
            f'<p class="verdict" id="verdict" data-status="none"{judged}><span class="dot" aria-hidden="true"></span>'
            f"{text}the Profile fit table judges every rendered profile.</p>"
        )
    over, _, fits = fit_verdict(sessions, slots[loaded])
    total = sum(len(session.requests) for session in sessions)
    if fits:
        status, glyph, text = "good", "✓", "every request in the usage report fits"
    else:
        status, glyph, text = (
            "critical",
            "✕",
            f"{over:,} of {total:,} requests in the usage report ({share(over, total)}) would not fit",
        )
    return (
        f'<p class="verdict" id="verdict" data-status="{status}"{judged}>'
        f'<span class="dot" aria-hidden="true">{glyph}</span>'
        f"<span><b>{html_text.escape(loaded)}</b> (slot {slots[loaded]:,} tokens, loaded): {text}.</span></p>"
    )


def points_text(range_name: str) -> str:
    """The history's resolution for a preset range, as the server buckets it."""
    bucket = bucket_for(RANGES[range_name])
    unit = f"{bucket // 3600}-h" if bucket % 3600 == 0 else f"{bucket // 60}-min" if bucket % 60 == 0 else f"{bucket}-s"
    return f"{unit} points"


def header(links: list[tuple[str, str]], served: Served | None) -> str:
    """The sticky header: the title and the section links; on the served
    page also the status line, the range control, and the band links."""
    sub = "".join(f'<a class="sub" href="#{anchor}">{label}</a>' for label, anchor in links)
    if served is None:
        return (
            '<header class="top"><div class="bar"><h1>TokenCrate stats</h1>'
            f'<nav aria-label="Sections">{sub}</nav></div></header>'
        )
    radios = "".join(
        f'<label><input type="radio" name="range" value="{name}"{" checked" if name == served.range else ""}>'
        f"<span>{label}</span></label>"
        for name, label in RANGE_LABELS.items()
    )
    options = "".join(
        f'<option value="{name}"{" selected" if name == served.range else ""}>{label}</option>'
        for name, label in RANGE_LABELS.items()
    )
    return (
        '<header class="top"><div class="bar">\n'
        "<h1>TokenCrate stats</h1>\n"
        '<p class="status" id="status" data-state="loading"><span class="dot" aria-hidden="true"></span>'
        '<span id="status-text">Reading the newest samples…</span></p>\n'
        '<fieldset class="range" id="range"><legend>History range</legend>'
        f'<div class="segments">{radios}</div>'
        f'<select id="range-select" aria-label="History range">{options}</select>'
        '<button type="button" class="custom" id="range-custom" hidden><span class="when"></span> '
        '<span aria-hidden="true">×</span><span class="visually-hidden back"></span></button></fieldset>\n'
        '<nav aria-label="Sections"><a href="#now">Now</a><a href="#history" id="history-link">History</a>'
        f'<a href="#usage">Usage</a><span class="sep" aria-hidden="true"></span>{sub}</nav>\n'
        '</div></header>\n<div class="visually-hidden" role="status" id="announce"></div>'
    )


def now_band(verdict_html: str, gpu: bool, drafts: bool = False) -> str:
    """The Now band's frame: four cells (three without a GPU) that the
    script fills, each with a skeleton until the first answer, and a draft
    acceptance cell shown while an MTP profile is loaded (`drafts` at
    first, then the script decides); the notice that replaces them in a
    state without numbers, and the verdict."""
    cells = [
        ("generation", "Generated tokens/s", " lead"),
        ("prompt", "Prompt tokens/s", ""),
        ("requests", "Requests", ""),
    ] + ([("gpu", "GPU memory", "")] if gpu else [])
    cells.append(("acceptance", "Draft acceptance", ""))
    body = "".join(
        f'<div class="cell{extra}" data-cell="{name}"{" hidden" if name == "acceptance" and not drafts else ""}>'
        f'<div class="label">{label}</div>'
        '<div class="value"><span class="skeleton"></span></div><div class="note">Reading samples…</div>'
        + ('<div class="meter" aria-hidden="true"><i></i></div>' if name == "gpu" else "")
        + "</div>"
        for name, label, extra in cells
    )
    return (
        '<section class="band" id="now" aria-labelledby="now-h">\n'
        '<h2 id="now-h" tabindex="-1">Now <small>last 60 s · updates every 5 s</small></h2>\n'
        f'<div class="now" id="now-cells" aria-busy="true">{body}</div>\n'
        '<div class="notice" id="now-notice" hidden></div>\n'
        f"{verdict_html}\n</section>"
    )


def history_band(range_name: str, gpu: bool) -> str:
    """The History band's frame: the range and its resolution, the
    server's takeaway and the line with the range's coverage or its state,
    the notice for an error with a Retry button, the cursor readout, the
    profile band, the chart frames at their final heights (the GPU charts
    hidden without a GPU), and the profiles table, which the script fills."""
    shown = [chart for chart in HISTORY_CHARTS if gpu or not chart[4]]
    # The last chart shown also holds the time axis (X_AXIS px in served.js).
    axis = 42
    plots = "".join(
        f'<div class="chart" data-chart="{name}"{" data-gpu" if needs_gpu else ""}'
        f'{" hidden" if needs_gpu and not gpu else ""}><div class="head"><b>{title}</b><span>{note}</span></div>'
        f'<div class="plot" data-height="{height}" style="height: {height + (axis if name == shown[-1][0] else 0)}px" '
        'aria-hidden="true"></div></div>'
        for name, title, note, height, needs_gpu in HISTORY_CHARTS
    )
    columns = "".join(
        '<th scope="col"'
        + (' class="n"' if numeric else "")
        + (" data-gpu" if "GPU" in label else "")
        + (" hidden" if "GPU" in label and not gpu else "")
        + f">{label}</th>"
        for label, numeric in PROFILE_COLUMNS
    )
    return (
        '<section class="band" id="history" aria-labelledby="history-h">\n'
        f'<h2 id="history-h" tabindex="-1">History <small id="history-scope">last {RANGE_LABELS[range_name]} · '
        f"{points_text(range_name)}</small></h2>\n"
        '<p class="takeaway lead" id="history-takeaway"></p>\n'
        '<p class="takeaway" id="history-summary"></p>\n'
        '<p class="takeaway" id="history-gpu" hidden></p>\n'
        '<div class="notice" id="history-notice" hidden></div>\n'
        '<div class="charts" id="history-charts" data-state="loading">\n'
        '<p class="readout" id="history-readout" aria-live="off"></p>\n'
        '<div class="chart"><div class="head"><b id="profile-band-h">Loaded profile</b>'
        "<span>hatched: no samples (collector off or model server stopped)</span></div>"
        '<ol class="profiles" id="profile-band" aria-labelledby="profile-band-h"></ol></div>\n'
        '<div class="plots" id="history-plots" role="group" tabindex="0" aria-label="History charts; the arrow keys '
        "move the readout across all of them, and dragging across a chart zooms; the Profiles table below carries "
        f'the numbers">{plots}</div>\n'
        "</div>\n"
        '<div class="tablebox" role="region" tabindex="0" aria-labelledby="profiles-h">'
        f'<table id="profile-table"><caption id="profiles-h">Profiles in the last {RANGE_LABELS[range_name]}</caption>'
        f"<thead><tr>{columns}</tr></thead><tbody></tbody></table></div>\n"
        "</section>"
    )


def size_text(count: int) -> str:
    """A byte count in decimal units: `512 B`, `12.3 kB`, `4.1 MB`."""
    if count < 1000:
        return f"{count:,} B"
    value, unit = count / 1000, "kB"
    for larger in ("MB", "GB"):
        # Compared as printed: 999.95 kB prints as 1.0 MB, not 1,000.0 kB.
        if round(value, 1) < 1000:
            break
        value, unit = value / 1000, larger
    return f"{value:,.1f} {unit}"


def size_cell(count: int | None) -> str:
    """A byte count's table cell; None, a log that records no bytes, reads
    `not recorded` and sorts below 0 B."""
    if count is None:
        return '<td class="n nowrap" data-sort="-1">not recorded</td>'
    return f'<td class="n nowrap" data-sort="{count}">{size_text(count)}</td>'


def hosts_cell(hosts: list[str], key: str) -> str:
    """A hosts cell: the count, the first EGRESS_HOSTS names, and the rest
    up to EGRESS_HOST_LIMIT folded into a native disclosure, which `key`
    names so a refresh of the band can keep it open; it sorts by the
    count."""
    if not hosts:
        return '<td class="hosts" data-sort="0">0</td>'
    shown = html_text.escape(", ".join(hosts[:EGRESS_HOSTS]))
    rest = hosts[EGRESS_HOSTS:EGRESS_HOST_LIMIT]
    unnamed = len(hosts) - EGRESS_HOST_LIMIT
    tail = f", and {unnamed:,} more in the log" if unnamed > 0 else ""
    folded = (
        f', <details data-key="{html_text.escape(key)}"><summary>{len(hosts) - EGRESS_HOSTS:,} more</summary>'
        f"{html_text.escape(', '.join(rest))}{tail}</details>"
        if rest
        else ""
    )
    return (
        f'<td class="hosts" data-sort="{len(hosts)}"><b>{len(hosts):,}</b> '
        f'<span class="names">{shown}{folded}</span></td>'
    )


def egress_section(summaries: list[Summary]) -> list[str]:
    """The Usage band's Egress section: a line with the totals, then one
    row per session log, newest first, or a note when no session in the
    scope went through a proxy. Every log-supplied string is escaped."""
    lines = ['<h3 id="egress">Egress</h3>']
    if not summaries:
        lines.append(
            "<p>No session proxy logs in this scope: a session started with <code>--egress</code> or "
            "<code>--cloud</code> logs each request its proxy forwards or refuses.</p>"
        )
        return lines
    reached = {host for summary in summaries for host in summary.reached}
    refused = {host for summary in summaries for host in summary.refused}
    sent, received = sum(summary.sent for summary in summaries), sum(summary.received for summary in summaries)
    unsized = sum(summary.unsized for summary in summaries)
    if not any(summary.sized for summary in summaries):
        sizes = "bytes not recorded"
    else:
        sizes = f"{size_text(sent)} sent, {size_text(received)} received"
        if unsized:
            sizes += f" ({plural(unsized, 'request')} without bytes recorded)"
    lines.append(
        f"<p>From the session proxies' logs: {plural(len(summaries), 'session')} reached "
        f"{plural(len(reached), 'host')}, {len(refused):,} refused; {sizes}.</p>"
    )
    header = ("Session", "Project", "Last request", "Hosts reached", "Hosts refused", "Sent", "Received")
    lines.append('<div class="scroll" role="region" tabindex="0" aria-label="Egress">')
    lines.append("<table>")
    lines.append("<thead><tr>" + "".join(tags("th", header, (False,) * 5 + (True,) * 2)) + "</tr></thead>")
    lines.append("<tbody>")
    for summary in summaries:
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(summary.last_at or 0))
        row = f"{summary.project}/{summary.session}"
        lines.append(
            f'<tr><td class="mono nowrap">{html_text.escape(summary.session)}</td>'
            f'<td class="nowrap">{html_text.escape(summary.project)}</td>'
            f'<td class="nowrap" data-sort="{summary.last_at or 0:.0f}">{last}</td>'
            + hosts_cell([host for host, _ in summary.reached.most_common()], f"{row}/reached")
            + hosts_cell([host for host, _ in summary.refused.most_common()], f"{row}/refused")
            + size_cell(summary.sent if summary.sized else None)
            + size_cell(summary.received if summary.sized else None)
            + "</tr>"
        )
    lines += ["</tbody>", "</table>", "</div>"]
    return lines


def usage_band(
    sessions: list[Session],
    selection: Filter | None,
    slots: dict[str, int],
    loaded: str | None,
    served: bool,
    egress: list[Summary] | None = None,
) -> tuple[str, list[tuple[str, str]]]:
    """The Usage band and the links to its sections: a heading naming the
    `--since` scope, three figures, the context chart, the tables, the
    Egress section when `egress` was read, and the definitions. On the
    served page the band also carries the links at its top, for narrow
    windows, where the header drops them, and a key of its content without
    the read time."""
    tables = build_tables(sessions, slots)
    requests = next(table for table in tables if table.title == "Requests")
    totals = dict(zip(requests.header, requests.rows[0], strict=True)) if requests.rows else {}
    cutoff = time.time() - RECENT_HOURS * 3600
    recent = sum(session.last_at is not None and session.last_at >= cutoff for session in sessions)
    figures = (
        ("Cache-read share", totals.get("Cache-read share", "-")),
        ("Requests over 32K", totals.get("over 32K", "-")),
        (f"Sessions in the last {RECENT_HOURS} h", f"{recent:,}"),
    )
    links = [("Context", "context"), ("Profile fit", "profile-fit")]
    sections = []
    for table in tables:
        anchor = slug(table.title)
        if table.title != "Profile fit":
            links.append((table.title.split(" ")[0], anchor))
        sections.append(f'<h3 id="{anchor}">{html_text.escape(table.title)}</h3>')
        if not table.rows:
            sections.append(f"<p>{prose(table.empty_note)}</p>")
            continue
        label = html_text.escape(table.title)
        sections.append(f'<div class="scroll" role="region" tabindex="0" aria-label="{label}">')
        sections.append("<table>")
        sections.append("<thead><tr>" + "".join(tags("th", table.header, table.numeric)) + "</tr></thead>")
        sections.append("<tbody>")
        sections += ["<tr>" + "".join(tags("td", row, table.numeric, table.header)) + "</tr>" for row in table.rows]
        sections.append("</tbody>")
        sections.append("</table>")
        sections.append("</div>")
    definitions = DEFINITIONS
    if egress is not None:
        links.append(("Egress", "egress"))
        sections += egress_section(egress)
        definitions += EGRESS_DEFINITIONS
    links.append(("Definitions", "definitions"))
    scope = html_text.escape(f"from the agent transcripts · {counts_text(sessions)} · {since_text(selection)}")

    def heading(read_at: str) -> str:
        return f'<h2 id="usage-h">Usage <small>{scope}{read_at}</small></h2>\n'

    band_links = (
        '<nav class="band-links" aria-label="Usage sections">'
        + "".join(f'<a class="sub" href="#{anchor}">{label}</a>' for label, anchor in links)
        + "</nav>\n"
        if served
        else ""
    )
    body = (
        band_links
        + '<p class="figures">'
        + "".join(f"<span>{label} <b>{html_text.escape(value)}</b></span>" for label, value in figures)
        + "</p>\n"
        + ecdf_chart(sessions, slot_mark(sessions, slots, loaded))
        + "\n"
        + "\n".join(sections)
        + '\n<h3 id="definitions">Definitions</h3>\n<ul class="definitions">\n'
        + "\n".join(f"<li><b>{html_text.escape(term)}</b>: {prose(text)}</li>" for term, text in definitions)
        + "\n</ul>\n"
    )
    if not served:
        return f'<section class="band" id="usage" aria-labelledby="usage-h">\n{heading("")}{body}</section>', links
    key = hashlib.sha256((heading("") + body).encode()).hexdigest()[:16]
    read_at = f'<span class="read-at"> · read {time.strftime("%H:%M")}</span>'
    band = (
        f'<section class="band" id="usage" aria-labelledby="usage-h" data-key="{key}">\n'
        f"{heading(read_at)}{body}</section>"
    )
    return band, links


def served_script(served: Served) -> str:
    """The served page's script, with the facts it cannot read from
    `/history` on its tag: whether the collector is switched on, the
    llama service's device, the range a URL without one shows, how often
    the Usage band is read again (ms), and the MTP profiles."""
    return (
        f'<script id="served-script" data-collector="{int(served.collector)}" '
        f'data-device="{html_text.escape(served.device)}" data-default-range="{DEFAULT_RANGE}" '
        f'data-usage="{USAGE_SECONDS * 1000}" data-mtp="{html_text.escape(" ".join(served.mtp))}">\n'
        f"{asset('served.js')}</script>"
    )


def html(
    sessions: list[Session],
    selection: Filter | None = None,
    slots: dict[str, int] | None = None,
    served: Served | None = None,
    egress: list[Summary] | None = None,
) -> str:
    """The stats report as one self-contained HTML page; `selection` names
    the `--since` scope the Usage heading reports, `slots` are the rendered
    profiles' contexts per slot, `served` makes it the served page, and
    `egress` holds the session proxies' logs in the same scope."""
    slots = slots or {}
    usage, links = usage_band(sessions, selection, slots, served.loaded if served else None, served is not None, egress)
    if served:
        verdict_html = verdict(sessions, slots, served.loaded, served.down)
        gpu = served.device == "nvidia"
        drafts = served.loaded in served.mtp
        bands = "\n".join((now_band(verdict_html, gpu, drafts), history_band(served.range, gpu), usage))
        footer = ""
    else:
        bands = usage
        footer = f"<footer>Rendered {time.strftime('%Y-%m-%d %H:%M:%S %Z')}.</footer>"
    return Template(asset("stats.html")).substitute(
        vendorstyle=asset("vendor/uPlot.min.css"),
        vendorscript=asset("vendor/uPlot.iife.js"),
        style=asset("stats.css"),
        header=header(links, served),
        bands=bands,
        footer=footer,
        script=asset("stats.js"),
        served=served_script(served) if served else "",
    )
