"""What a killed wrapper leaves behind, and `sweep`, which removes it.

A start removes everything its session owns when it ends (`session.Launch`),
unless SIGKILL cuts the wrapper short. What is left may be a proxy with a
route out and a publisher that holds host ports, so `up` and every `agent`,
`smoke --agent`, and `ui` start run `sweep` before their own checks.
"""

from __future__ import annotations

from . import TokenCrateError, warn
from .containers import ROLE_LABEL, SESSION_LABEL, WRAPPER_LABEL
from .engine import Engine, label, name_of, state_of
from .runtime import STOPPED_STATES
from .session import end_session, process_alive


def orphans(engine: Engine) -> list[str]:
    """The sessions that no longer have an owner: neither the wrapper that
    started them, by the mark on everything they own, nor their agent or UI
    container. A UI outlives its wrapper, and one that failed stays for its
    logs until `ui stop`; a terminal agent counts while it runs. The mark
    protects only a wrapper in this PID namespace: a start from another one
    (a toolbox) may lose its helpers before its container runs."""
    containers = engine.containers()
    owned = [item for item in [*containers, *engine.volumes()] if label(item, SESSION_LABEL)]
    alive = {label(item, SESSION_LABEL) for item in owned if process_alive(label(item, WRAPPER_LABEL))}
    for item in containers:
        session = label(item, SESSION_LABEL)
        if name_of(item) == f"tokencrate-{session}":
            if label(item, ROLE_LABEL) == "ui" or state_of(item) not in STOPPED_STATES:
                alive.add(session)
    return sorted({label(item, SESSION_LABEL) for item in owned} - alive)


def sweep(engine: Engine) -> None:
    """Remove the sessions nobody owns, in this project alone (its label).
    They are listed again under the stack lock, which a start holds while
    it creates what a session owns. One that cannot be removed is named and
    left to the next start."""
    if not orphans(engine):
        return
    with engine.lock("sweep"):
        for session in orphans(engine):
            try:
                end_session(engine, session)
            except TokenCrateError as error:
                warn(f"the ended session {session} left something behind: {error}")
            if engine.interrupted:
                raise KeyboardInterrupt
