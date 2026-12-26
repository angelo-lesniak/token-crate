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
# Its model services and their publishers, with the role that `doctor` knows
# each by. The judge has no publisher any more.
MODEL_SERVICES = {
    "llama": "llama",
    "llama-forward": "model-publish",
    "judge": "judge",
    "judge-forward": "judge",
}


def containers(engine: Engine) -> list[dict]:
    return engine.containers(owner=PROJECT_LABEL)


def by_role(engine: Engine) -> list[tuple[str, dict]]:
    """Its containers with their roles; a session's is empty."""
    return [(MODEL_SERVICES.get(label(item, SERVICE_LABEL), ""), item) for item in containers(engine)]


def holds_port(engine: Engine, port: str) -> bool:
    return any(publishes(item, port) for item in containers(engine))


def running_sessions(engine: Engine) -> str:
    """The refusal that names its terminal sessions and browser UIs that
    run, or empty. No command of this version ends one of them alone."""
    names = sorted(name_of(item) for role, item in by_role(engine) if not role and state_of(item) == "running")
    if not names:
        return ""
    return (
        f"sessions of an older TokenCrate version are running: {', '.join(names)}; exit a terminal session where it "
        "runs, or end all of them, browser UIs and the model server included, with: bash bin/tokencrate down"
    )


def require_no_session(engine: Engine) -> None:
    """Before `up` replaces the model services: a session they serve could
    not reach the new ones, and it is the user's to end. And for `ui stop`
    and `ui logs`, which find no UI of the older version."""
    if found := running_sessions(engine):
        raise TokenCrateError(found)


def problem(engine: Engine) -> str:
    """What a session that starts, and `status`, say about them."""
    if found := running_sessions(engine):
        return found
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
