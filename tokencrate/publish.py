"""Per-session port publishing (`--publish`): the ports a start names, the
refusals made before anything starts, and the forwarder container that
publishes them on loopback.

A session container sits only on internal networks, where Docker programs
no published port, so a forwarder of its own publishes them, as a browser
UI's does. It starts on `port-publish`, joins its target's network, and
forwards plain TCP to that one container (services/agents/port-forward.js).
It lives as long as its target: `forwarder` removes it when a session
ends, `uis.start` and `ui stop` with its UI, `down` with the rest, and
`sweep` once its target is gone.
"""

from __future__ import annotations

import contextlib
import socket
import subprocess
import threading
from dataclasses import dataclass

from . import TokenCrateError, warn
from .engine import SERVICE_LABEL, Engine
from .env import PORT_RE
from .session import Launch

SERVICE = "port-forward"
COMPOSE_PROFILE = "publish"
NETWORK = "port-publish"
# What the containment check sends to each published port and what the
# listener of services/agents/agent-check.sh answers.
CHECK_GREETING = "tokencrate-publish-check"
SPEC = "a comma-separated list of ports, each <port> or <host port>:<session port>"


@dataclass(frozen=True)
class Port:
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
    would be two listeners on one port in the forwarder."""
    ports: list[Port] = []
    for entry in ",".join(values).split(",") if values else ():
        host, colon, session = entry.partition(":")
        port = Port(port_number(host, entry), port_number(session if colon else host, entry))
        for known in ports:
            if port.host == known.host:
                raise TokenCrateError(f"--publish names host port {port.host} twice")
            if port.session == known.session:
                raise TokenCrateError(f"--publish names session port {port.session} twice")
        ports.append(port)
    return tuple(ports)


def check(engine: Engine, ports: tuple[Port, ...], owner: str = "") -> None:
    """Refuse before anything starts: on rootless Podman a session port
    below 1024, where no process in a container may listen; then a host
    port another process or container holds, naming the container, or one
    the user may not bind. The container named `owner`, a UI's own
    forwarder that a launch replaces, may hold its ports. Run `sweep`
    first, so that a forwarder whose target is gone holds nothing."""
    if engine.name == "podman":
        for port in ports:
            if port.session < 1024:
                raise TokenCrateError(
                    f"session port {port.session} is below 1024, where no process in a rootless Podman "
                    "container may listen; let the server listen on another port"
                )
    for port in ports:
        engine.require_port(owner, str(port.host))


def sweep(engine: Engine) -> None:
    """Remove each forwarder whose target is not running (its wrapper was
    killed): the target's address passes to the next container started on
    that network, published or not. `up` and every session and UI start
    run this."""
    for item in forwarders(engine):
        name = (item.get("Name") or "").lstrip("/")
        if engine.container_state(target_name(name)) != "running":
            remove(engine, name)


def forwarder_name(target: str) -> str:
    """`tokencrate-publish-agent-<id>` for the session `tokencrate-agent-<id>`,
    `tokencrate-publish-ui-<name>` for the UI container `tokencrate-ui-<name>`:
    no other container name starts with `tokencrate-publish-`."""
    return "tokencrate-publish-" + target.removeprefix("tokencrate-")


def target_name(forwarder: str) -> str:
    return "tokencrate-" + forwarder.removeprefix("tokencrate-publish-")


def pairs(ports: tuple[Port, ...]) -> str:
    """TOKENCRATE_PUBLISH, for the published container (its tools note) and
    its forwarder (which listens on each session port)."""
    return ",".join(f"{port.host}:{port.session}" for port in ports)


def publish_arguments(ports: tuple[Port, ...]) -> tuple[str, ...]:
    """The `run` arguments that publish the forwarder's ports, on 127.0.0.1
    alone: this is the only place their address is written."""
    arguments: list[str] = []
    for port in ports:
        arguments += ["--publish", f"127.0.0.1:{port.host}:{port.session}"]
    return tuple(arguments)


def session_options(ports: tuple[Port, ...]) -> tuple[str, ...]:
    """The `run` options of the published container."""
    return ("-e", f"TOKENCRATE_PUBLISH={pairs(ports)}")


def shown(ports: tuple[Port, ...]) -> str:
    return ", ".join(f"127.0.0.1:{port.host} -> {port.session}" for port in ports)


def start(
    engine: Engine,
    target: str,
    network: str,
    address: str,
    ports: tuple[Port, ...],
    variables: dict[str, str],
) -> None:
    """Start the forwarder of the container `target`, at `address` on the
    Compose network `network`, and join it to that network: whichever one
    the target sits on, so the forwarder follows its target. It gets
    neither keys nor addresses beyond its target's, and neither the
    terminal nor the output of a session that already runs."""
    name = forwarder_name(target)
    engine.compose(
        "run",
        "--detach",
        "--no-deps",
        "-T",
        *publish_arguments(ports),
        "--name",
        name,
        SERVICE,
        compose_profiles=(COMPOSE_PROFILE,),
        capture=True,
        stdin=subprocess.DEVNULL,
        **variables,
        TOKENCRATE_PUBLISH_TARGET=address,
        TOKENCRATE_PUBLISH=pairs(ports),
    )
    engine.command("network", "connect", f"{engine.settings.project_name}_{network}", name, capture=True)


def remove(engine: Engine, name: str) -> None:
    engine.remove_containers([{"Id": name}])


@contextlib.contextmanager
def forwarder(engine: Engine, launch: Launch, session: str, ports: tuple[Port, ...]):
    """The terminal session's `run` options, with its forwarder started as
    soon as the session has its address, while the block runs the session
    in the foreground. The forwarder is removed when the block ends; the
    wrapper turns a hang-up and SIGTERM into an unwind
    (`cli.install_signal_handlers`), and `sweep` removes a forwarder that a
    second signal or SIGKILL left behind. A forwarder that fails to start
    stops the session and is the block's error; one that exited while the
    session ran is reported with its last output."""
    if not ports:
        yield ()
        return
    name = forwarder_name(session)
    stop = threading.Event()
    started = threading.Event()
    failure: list[TokenCrateError] = []

    def publish_when_running() -> None:
        address = ""
        while not stop.is_set() and not address:
            address = engine.network_address(session, launch.network)
            if not address:
                stop.wait(0.2)
        if not address:
            return
        try:
            start(engine, session, launch.network, address, ports, launch.variables)
            started.set()
        except TokenCrateError as error:
            failure.append(error)
            engine.command("stop", "--time", "5", session, capture=True, check=False)

    print(f"Published ports: {shown(ports)}", flush=True)
    thread = threading.Thread(target=publish_when_running, daemon=True)
    thread.start()
    try:
        yield session_options(ports)
    finally:
        stop.set()
        thread.join()
        if started.is_set() and engine.container_state(name) == "exited":
            output = engine.command("logs", "--tail", "5", name, capture=True, check=False)
            last = (output.stderr or output.stdout or "").strip()
            warn(f"the port forwarder {name} exited while the session ran: {last}")
        remove(engine, name)
        if failure:
            raise failure[0]


def is_forwarder(container: dict) -> bool:
    return (container.get("Config", {}).get("Labels") or {}).get(SERVICE_LABEL) == SERVICE


def published(container: dict) -> list[str]:
    """`127.0.0.1:<host> -> <session port>` for each port a forwarder
    publishes, from the engine's port table: it listens on the session
    port."""
    table = (container.get("NetworkSettings") or {}).get("Ports") or {}
    return [
        f"{bound['HostIp']}:{bound['HostPort']} -> {key.split('/')[0]}"
        for key, bindings in sorted(table.items(), key=lambda item: int(item[0].split("/")[0]))
        for bound in bindings or []
    ]


def forwarders(engine: Engine, *, all_states: bool = True) -> list[dict]:
    return sorted(
        (item for item in engine.containers(all_states=all_states) if is_forwarder(item)),
        key=lambda item: item.get("Name", ""),
    )


def print_status(engine: Engine) -> None:
    """One line per forwarder: its target and the ports it publishes."""
    for item in forwarders(engine):
        state = (item.get("State") or {}).get("Status", "unknown")
        ports = ", ".join(published(item)) or "no port"
        print(f"Published for {target_name((item.get('Name') or '').lstrip('/'))}: {ports} ({state})")


def peer_targets(engine: Engine) -> str:
    """The `port-publish` address and the ports of every running forwarder,
    for the containment check: no session reaches that network, which has
    a route out."""
    network = f"{engine.settings.project_name}_{NETWORK}"
    targets = []
    for item in forwarders(engine, all_states=False):
        settings = item.get("NetworkSettings") or {}
        if address := ((settings.get("Networks") or {}).get(network) or {}).get("IPAddress"):
            targets += [f"{address}:{key.split('/')[0]}" for key in settings.get("Ports") or {}]
    return " ".join(targets)


def reach(port: Port, stop: threading.Event, reached: set[int]) -> None:
    """Connect to the host port until the containment check's listener in
    the session answers through the forwarder, or `stop` is set."""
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


def host_findings(engine: Engine, session: str, ports: tuple[Port, ...], reached: set[int]) -> int:
    """The containment check's lines from the host: each port reached
    through the forwarder, and the engine's port table publishing it on
    127.0.0.1 alone. Returns the number of failures."""
    failures = 0
    name = forwarder_name(session)
    found = [item for item in forwarders(engine) if (item.get("Name") or "").lstrip("/") == name]
    table = published(found[0]) if found else []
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
