"""The containers and networks of an older TokenCrate, which started them with
Compose: found by Compose's own project label, never by a name.

Containers of this version reach each other through sockets, so an older
stack is of no use to them, but it holds the model port and the GPU. `up`
replaces its model services, `down` removes all of it, and a session beside
it is refused.
"""

from __future__ import annotations

from . import TokenCrateError
from .engine import Engine, label, name_of, publishes, state_of

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
MODEL_SERVICES = ("llama", "llama-forward", "judge", "judge-forward")


def containers(engine: Engine) -> list[dict]:
    return engine.containers(owner=PROJECT_LABEL)


def holds_port(engine: Engine, port: str) -> bool:
    return any(publishes(item, port) for item in containers(engine))


def require_no_session(engine: Engine) -> None:
    """Before `up` replaces the model services: a session they serve could
    not reach the new ones, and it is the user's to end."""
    names = sorted(
        name_of(item)
        for item in containers(engine)
        if state_of(item) == "running" and label(item, SERVICE_LABEL) not in MODEL_SERVICES
    )
    if names:
        raise TokenCrateError(
            f"sessions of an older TokenCrate version are running: {', '.join(names)}; "
            "end them, or end all of them with: bash bin/tokencrate down"
        )


def problem(engine: Engine) -> str:
    """What a session that starts, and `status`, say about them."""
    if not containers(engine):
        return ""
    command = "up" if engine.settings.model_server else "down"
    return f"containers of an older TokenCrate version are present; run: bash bin/tokencrate {command}"


def refuse(engine: Engine) -> None:
    if found := problem(engine):
        raise TokenCrateError(found)


def remove(engine: Engine) -> None:
    """Every container of the older stack, its pods, and its networks. The
    caller holds the stack lock."""
    owned = containers(engine)
    # podman-compose passes depends_on as --requires, and Podman refuses to
    # remove a container that another one requires.
    required = {dependency for item in owned for dependency in item.get("Dependencies") or ()}
    engine.remove_containers(item["Id"] for item in sorted(owned, key=lambda item: item["Id"] in required))
    pods = sorted({item["Pod"] for item in owned if item.get("Pod")})
    if pods:
        engine.command("pod", "rm", *pods, capture=True)
    engine.remove_all("network", owner=PROJECT_LABEL)
