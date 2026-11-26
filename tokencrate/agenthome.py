"""The agent home as every module sees it: the agents, where the home is
mounted in the container, and which of its paths the host retains.

A leaf: `runtime` creates the host homes at `init`, `stats` reads the
transcripts from them, and `session` binds them, so none of them can
import the others for these names.
"""

from __future__ import annotations

AGENTS = ("pi", "omp")
# The home is a per-container tmpfs; these are the only home paths bound
# from the host, read-write. OMP externalizes transcript images to blobs;
# its other two directories retain --continue selection and references to
# custom transcript files for storage GC. Paths are relative to the home.
PERSISTENT_DIRECTORIES = {
    "pi": (".pi/agent/sessions",),
    "omp": tuple(f".omp/agent/{name}" for name in ("sessions", "blobs", "terminal-sessions", "custom-session-files")),
}
# The pi-memory store (PI_MEMORY_DIR of the memory feature), bound only for
# `agent pi --memory`: from the project's home, or for `--memory global`
# from GLOBAL_MEMORY below the pi homes, which no project home is named.
MEMORY_DIRECTORY = ".pi/agent/memory"
GLOBAL_MEMORY = "memory"


def persistent_directories(agent: str, state: str | None = None) -> tuple[str, ...]:
    """The home paths bound from the host: the transcript directories and,
    for a browser UI, the state directory its manifest declares."""
    return PERSISTENT_DIRECTORIES[agent] + ((state,) if state else ())
