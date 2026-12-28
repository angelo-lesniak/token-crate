"""The loopback server of `stats --serve`.

`serve` re-reads the transcripts and the session proxies' logs per request on a loopback-only server
that answers only its own `Host` names, serves the page, and answers
`/history` from the metrics collector's day files (`history.History`).
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import TokenCrateError
from ..egresslog import Cached, read_logs
from ..env import Settings
from ..names import PROFILE_NAME_RE
from ..profiles import CONFIG_FILE_NAME, rendered_slots
from ..runtime import model_states
from .history import DEFAULT_RANGE, RANGES, SAMPLE_INTERVAL, History, QueryError
from .page import Served, html
from .transcripts import Filter, read_sessions

# `stats --serve` without `--port`, clear of the API (4207) and UI (4224)
# defaults.
SERVE_PORT = 4210
# A collector sample older than this does not say what is loaded now.
FRESH_SECONDS = 6 * SAMPLE_INTERVAL


def loaded_profile(settings: Settings, history: History, now: float) -> tuple[str | None, bool]:
    """The profile the verdict judges and whether the model server is
    down: the newest collector sample's when it is fresh and the collector
    is switched on (switched off, a young sample is the last one before
    `down`), else what one `GET /models` reports (the router holds one
    loaded model; the first valid name by order if it ever reports
    several). Without the local model server nothing is asked: another
    program may answer on LLM_PORT."""
    if not settings.model_server:
        return None, False
    recent = history.answer(f"since={int(now) - FRESH_SECONDS}", now)
    newest = recent["newest_t"]
    ups = [up for up in recent["series"]["up"] if up is not None]
    if settings.dashboard and newest is not None and now - newest <= FRESH_SECONDS and ups:
        return recent["newest_profile"], not ups[-1]
    states = model_states(settings)
    if states is None:
        return None, True
    loaded = sorted(name for name, state in states.items() if state == "loaded" and PROFILE_NAME_RE.fullmatch(name))
    return (loaded[0] if loaded else None), False


def mtp_profiles(build_dir: Path) -> tuple[str, ...]:
    """The rendered profiles that draft with MTP: the sections of models.ini
    with `spec-type = draft-mtp`; empty before the first render."""
    try:
        text = (build_dir / CONFIG_FILE_NAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ()
    found, section = [], ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
        elif line == "spec-type = draft-mtp" and PROFILE_NAME_RE.fullmatch(section):
            found.append(section)
    return tuple(found)


def page_range(query: str) -> str:
    """The history range a page URL names (`?range=24h`), else the default."""
    asked = urllib.parse.parse_qs(query).get("range", [""])[0]
    return asked if asked in RANGES else DEFAULT_RANGE


def stats_server(
    settings: Settings,
    port: int,
    selection: Filter | None = None,
    *,
    history: History | None = None,
) -> ThreadingHTTPServer:
    """The page on 127.0.0.1:`port`, re-reading the transcripts (through
    `selection`) and the rendered profiles on every request, and
    `/history`, the model server's history from the metrics collector's
    day files. The session proxies' logs are read again only where they
    changed (`egresslog.read_logs` with this server's cache). Only the
    server's own loopback `Host` names are answered, so a page on another
    site cannot use the browser's name resolution to reach it; without
    CORS headers the response body stays unreadable cross-origin either
    way."""
    history = history or History(settings.metrics_dir)
    egress_cache: dict[Path, Cached] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_arguments) -> None:
            return

        def answer(self, status: int, body: bytes, content_type: str) -> None:
            # A reader that went away mid-response is not worth a traceback.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

        def refuse(self, status: int, message: str) -> None:
            self.answer(status, f"{message}\n".encode(), "text/plain; charset=utf-8")

        def do_GET(self) -> None:
            bound = self.server.server_address[1]
            if self.headers.get("Host", "") not in (f"127.0.0.1:{bound}", f"localhost:{bound}"):
                return self.refuse(403, "stats answers only its own loopback host names")
            path, _, query = self.path.partition("?")
            if path == "/history":
                try:
                    body = history.answer(query, time.time())
                except QueryError as error:
                    return self.refuse(400, str(error))
                return self.answer(200, json.dumps(body).encode("utf-8"), "application/json")
            if path != "/":
                return self.refuse(404, "the stats page is at /")
            try:
                loaded, down = loaded_profile(settings, history, time.time())
                since = selection.since.timestamp() if selection and selection.since else None
                page = html(
                    read_sessions(settings.agents_dir, selection),
                    selection=selection,
                    slots=rendered_slots(settings.build_dir),
                    served=Served(
                        loaded,
                        down,
                        page_range(query),
                        settings.dashboard,
                        settings.device,
                        mtp_profiles(settings.build_dir),
                    ),
                    egress=read_logs(settings.agents_dir, since, egress_cache),
                )
            except TokenCrateError as error:
                return self.refuse(503, str(error))
            self.answer(200, page.encode("utf-8"), "text/html; charset=utf-8")

    try:
        return ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as error:
        raise TokenCrateError(f"cannot serve the stats page on 127.0.0.1:{port}: {error}") from None


def serve(settings: Settings, port: int, selection: Filter | None = None) -> int:
    """Serve until interrupted; Ctrl-C, SIGHUP, or SIGTERM stop it."""
    history = History(settings.metrics_dir)
    with stats_server(settings, port, selection, history=history) as server:
        print(f"Serving the stats page at http://127.0.0.1:{server.server_address[1]}/ (Ctrl-C stops it)")
        # The day files are read in the background, so a long range
        # answers from memory once that is done.
        threading.Thread(target=history.prime, daemon=True).start()
        server.serve_forever()
    return 0
