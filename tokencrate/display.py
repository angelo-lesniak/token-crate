"""`display view`: a loopback port on the host that shows VNC viewers the
virtual display of a running agent container, view-only.

Nothing is published, because Docker publishes no port of a container on
internal networks only. Each viewer connection gets an `exec` into the
container whose standard input and output are the connection's socket;
inside, `tokencrate-display _view` attaches a view-only x11vnc to the
display.
"""

from __future__ import annotations

import select
import socket
import subprocess
import tempfile

from . import TokenCrateError, warn
from .engine import SERVICE_LABEL, Engine
from .transcriptlog import clean

# `display view` without `--port`, next to the stats page (4210) and the
# dashboard (4211).
VIEW_PORT = 4212
# The services whose containers run pi with the selected features.
AGENT_SERVICES = ("agent-pi", "agent-ui")
# A VNC viewer waits for the server's greeting, while a browser sends its
# WebSocket or HTTP request at once; libvncserver answers a WebSocket
# handshake, so without this a web page could watch the display.
QUIET_SECONDS = 0.5
VIEW_COMMAND = ("/usr/local/bin/tokencrate-display", "_view")


def agent_containers(engine: Engine) -> list[str]:
    """The names of this Compose project's running agent sessions and UIs."""
    return sorted(
        (item.get("Name") or "").lstrip("/")
        for item in engine.containers(all_states=False)
        if (item["Config"].get("Labels") or {}).get(SERVICE_LABEL) in AGENT_SERVICES
    )


def choose_container(names: list[str], requested: str) -> str:
    if requested:
        if requested not in names:
            running = f"; running: {', '.join(names)}" if names else ""
            raise TokenCrateError(f"no running agent session or UI is named {requested}{running}")
        return requested
    if not names:
        raise TokenCrateError(
            "no agent session or UI runs in this Compose project; "
            "start one with the display feature, such as: bash bin/tokencrate agent pi --features display"
        )
    if len(names) > 1:
        raise TokenCrateError(f"several agent containers run; name one with --container: {', '.join(names)}")
    return names[0]


def show(command: list[str], connection: socket.socket, env: dict[str, str]) -> None:
    """Run one viewer's `exec` until it ends or the viewer hangs up. An
    `exec` loses the end of input of a viewer that leaves while it starts,
    and x11vnc then waits for that viewer forever, so a hang-up ends the
    `exec` with SIGTERM, which it passes on. The container's stderr is the
    agent's text: it reaches the terminal only as one line without control
    characters, and only when the `exec` failed on its own."""
    hangup = select.poll()
    hangup.register(connection, select.POLLRDHUP)
    with tempfile.TemporaryFile() as errors:
        viewer = subprocess.Popen(command, stdin=connection, stdout=connection, stderr=errors, env=env)
        left = False
        try:
            while viewer.poll() is None:
                if hangup.poll(500):
                    left = True
                    viewer.terminate()
                    viewer.wait()
        except BaseException:
            viewer.terminate()
            viewer.wait()
            raise
        if viewer.returncode and not left:
            errors.seek(0)
            detail = clean(errors.read().decode(errors="replace")) or f"exit status {viewer.returncode}"
            warn(f"the viewer's connection ended: {detail}")


def serve(engine: Engine, requested: str, display: str, port: int) -> int:
    """Serve one viewer at a time until interrupted; Ctrl-C, SIGHUP, or
    SIGTERM stop it. One `exec` at a time bounds what viewers add to the
    container's process limit, which the agent shares; a quiet local
    connection holds the slot until it leaves."""
    container = choose_container(agent_containers(engine), requested)
    if engine.command("exec", container, "test", "-x", "/usr/bin/x11vnc", capture=True, check=False).returncode:
        raise TokenCrateError(f"{container} has no VNC server; start the session or UI with the display feature")
    try:
        listener = socket.create_server(("127.0.0.1", port))
    except OSError as error:
        raise TokenCrateError(f"cannot listen on 127.0.0.1:{port}: {error}") from error
    shown = f"display :{display}" if display else "the newest display"
    command = [engine.name, "exec", "-i", container, *VIEW_COMMAND, *([display] if display else [])]
    with listener:
        print(
            f"Showing {shown} of {container} to VNC viewers at 127.0.0.1:{port}, view-only "
            f"(such as: vncviewer 127.0.0.1::{port}); Ctrl-C stops it",
            flush=True,
        )
        while True:
            # A connection that fails (a reset, no file descriptor or
            # process left) is refused; the next one is served.
            try:
                connection, _ = listener.accept()
                with connection:
                    if select.select([connection], [], [], QUIET_SECONDS)[0]:
                        if connection.recv(1, socket.MSG_PEEK):
                            warn("refused a connection that spoke before the server did, as a web page does")
                        continue
                    show(command, connection, engine.env)
            except OSError as error:
                warn(f"refused a connection: {error}")
