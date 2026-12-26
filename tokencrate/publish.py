"""Per-session port publishing (`--publish`): the ports a start names, the
refusals made before anything starts, and what `status` and the containment
check say about them.

The ports are published by a container of their own (`services.publisher`),
which starts before the session it belongs to and goes with it
(`session.Launch`): the session has no network, and offers each port on a
socket that the publisher mounts.
"""

from __future__ import annotations

import contextlib
import socket
import threading
from typing import NamedTuple

from . import TokenCrateError, allowlists, services
from .containers import ROLE_LABEL
from .engine import Engine, label, name_of, state_of
from .env import PORT_RE

# What the containment check sends to each published port and what the
# listener of services/agents/agent-check.sh answers.
CHECK_GREETING = "tokencrate-publish-check"
SPEC = "a comma-separated list of ports, each <port> or <host port>:<session port>"
# What listens on a session's loopback already (`services`).
SESSION_PORTS = {
    services.MODEL_PORT: "the model",
    services.JUDGE_PORT: "the judge",
    allowlists.FORWARD_PORT: "the proxy",
}


class Port(NamedTuple):
    """One published port: the host port on 127.0.0.1 and the session's."""

    host: int
    session: int


def port_number(value: str, entry: str) -> int:
    if not PORT_RE.fullmatch(value) or int(value) > 65535:
        raise TokenCrateError(f"--publish entry {entry!r} is not a port from 1 to 65535 or <host port>:<session port>")
    return int(value)


def parse(values: list[str]) -> tuple[Port, ...]:
    """The ports of every `--publish`, each a comma-separated list of
    entries `port` (the same port on the host) or `host:session`. A host
    port given twice would be published twice; a session port given twice
    would be two listeners on one port in the publisher. The ports at which
    a session finds the model, the judge, and its proxy are refused: no
    server of the project can listen there, and publishing one would offer
    that service on the host."""
    ports: list[Port] = []
    for entry in ",".join(values).split(",") if values else ():
        host, colon, session = entry.partition(":")
        port = Port(port_number(host, entry), port_number(session if colon else host, entry))
        if used := SESSION_PORTS.get(port.session):
            raise TokenCrateError(
                f"--publish names session port {port.session}, where a session reaches {used}; "
                "let the server listen on another port"
            )
        for known in ports:
            if port.host == known.host:
                raise TokenCrateError(f"--publish names host port {port.host} twice")
            if port.session == known.session:
                raise TokenCrateError(f"--publish names session port {port.session} twice")
        ports.append(port)
    return tuple(ports)


def check(engine: Engine, ports: tuple[Port, ...], owner: str = "") -> None:
    """Refuse before anything starts a host port another process or
    container holds, naming the container, or one the user may not bind.
    The container named `owner`, a UI's own publisher that a launch
    replaces, may hold its ports. Run `stale.sweep` first, so that what a
    killed session left holds nothing."""
    for port in ports:
        engine.require_port(owner, str(port.host))


def shown(ports: tuple[Port, ...]) -> str:
    return ", ".join(f"127.0.0.1:{port.host} -> {port.session}" for port in ports)


def published(container: dict) -> list[str]:
    """`127.0.0.1:<host> -> <session port>` for each port a publisher
    publishes, from the engine's port table: it listens on the session
    port."""
    table = (container.get("NetworkSettings") or {}).get("Ports") or {}
    return [
        f"{bound['HostIp']}:{bound['HostPort']} -> {key.split('/')[0]}"
        for key, bindings in sorted(table.items(), key=lambda item: int(item[0].split("/")[0]))
        for bound in bindings or []
    ]


def print_status(engine: Engine) -> None:
    """One line per session with published ports."""
    for item in sorted(engine.containers(only=f"{ROLE_LABEL}=publish"), key=name_of):
        ports = ", ".join(published(item)) or "no port"
        print(f"Published for tokencrate-{label(item, services.SESSION_LABEL)}: {ports} ({state_of(item)})")


def reach(port: Port, stop: threading.Event, reached: set[int]) -> None:
    """Connect to the host port until the containment check's listener in
    the session answers through the publisher, or `stop` is set."""
    expected = f"{CHECK_GREETING} {port.session}\n".encode()
    while not stop.is_set():
        answer = b""
        try:
            with socket.create_connection(("127.0.0.1", port.host), timeout=2) as connection:
                connection.sendall(f"{CHECK_GREETING}\n".encode())
                while chunk := connection.recv(256):
                    answer += chunk
        except OSError:
            pass
        if answer == expected:
            reached.add(port.host)
            return
        stop.wait(0.5)


@contextlib.contextmanager
def host_probe(ports: tuple[Port, ...]):
    """The host ports reached while the block runs: one thread per port
    keeps trying until the session answers."""
    stop = threading.Event()
    reached: set[int] = set()
    threads = [threading.Thread(target=reach, args=(port, stop, reached), daemon=True) for port in ports]
    for thread in threads:
        thread.start()
    try:
        yield reached
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=5)


def host_findings(engine: Engine, session_id: str, ports: tuple[Port, ...], reached: set[int]) -> int:
    """The containment check's lines from the host: each port reached
    through the publisher, and the engine's port table publishing it on
    127.0.0.1 alone. Returns the number of failures."""
    failures = 0
    found = engine.containers(only=f"{services.SESSION_LABEL}={session_id}")
    table = [line for item in found if label(item, ROLE_LABEL) == "publish" for line in published(item)]
    for port in ports:
        if port.host in reached:
            print(f"[ok] the host reached session port {port.session} at 127.0.0.1:{port.host}")
        else:
            failures += 1
            print(f"[fail] the host did not reach session port {port.session} at 127.0.0.1:{port.host}")
        bindings = [line for line in table if line.endswith(f" -> {port.session}")]
        if bindings == [f"127.0.0.1:{port.host} -> {port.session}"]:
            print(f"[ok] the engine publishes host port {port.host} on 127.0.0.1 alone")
        else:
            failures += 1
            print(f"[fail] the engine publishes host port {port.host} as {', '.join(bindings) or 'nothing'}")
    return failures
