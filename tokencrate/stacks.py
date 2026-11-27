"""Stacks: a feature selection and a skill selection under one name.

A *stack* (config/stacks/<name>.toml, local/stacks/<name>.toml) names
features, skill sets, and skills for one kind of project. `--stack`
selects it for one pi start in place of `--features`, `--skill-sets`, and
`--skills`, so a stack builds the image and links the skills those flags
would.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import TokenCrateError, features, skills
from .env import Settings
from .names import NAME_RE, names_list, read_toml
from .names import description as read_description

STACKS_DIR = "stacks"


@dataclass(frozen=True)
class Stack:
    name: str
    description: str
    features: tuple[str, ...]
    skill_sets: tuple[str, ...]
    # `<source>/<skill>` references, as a skill set names them.
    skills: tuple[str, ...]
    origin: str = "config"


def read_stack(path: Path, origin: str) -> Stack:
    name = path.stem
    if not NAME_RE.fullmatch(name):
        raise TokenCrateError(f"unsafe stack filename: {path.name}")
    context = f"stack {name}"
    document = read_toml(path, {"schema", "description", "features", "skill_sets", "skills"}, context)
    description = read_description(document, context)
    selected = names_list(document, "features", context, NAME_RE, "feature name")
    sets = names_list(document, "skill_sets", context, NAME_RE, "skill set name")
    references = names_list(document, "skills", context, skills.QUALIFIED_RE, skills.QUALIFIED)
    # Without features a stack is a skill set, and without skills a --features value.
    if not selected:
        raise TokenCrateError(f"{context}: features must name at least one feature")
    if not sets and not references:
        raise TokenCrateError(f"{context}: skill_sets or skills must name at least one entry")
    return Stack(name, description, selected, sets, references, origin)


def stacks(root: Path) -> dict[str, Stack]:
    """The stacks under config/stacks and local/stacks, by name; a name in
    both is refused."""
    found: dict[str, Stack] = {}
    for origin in ("config", "local"):
        directory = root / origin / STACKS_DIR
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.toml"), key=lambda item: item.stem):
            entry = read_stack(path, origin)
            if entry.name in found:
                raise TokenCrateError(f"stack {entry.name} exists in both config/{STACKS_DIR} and local/{STACKS_DIR}")
            found[entry.name] = entry
    return dict(sorted(found.items()))


def expand(settings: Settings, name: str) -> dict[str, str]:
    """The `--features`, `--skill-sets`, and `--skills` values the named
    stack stands for, after its members and their skills resolve as the
    start resolves them: a refusal names the stack here, not later in the
    start."""
    root = settings.root
    found = stacks(root).get(name)
    if found is None:
        raise TokenCrateError(f"unknown stack: {name} (run: bash bin/tokencrate stacks list)")
    values = {
        "--features": ",".join(found.features),
        "--skill-sets": ",".join(found.skill_sets),
        "--skills": ",".join(found.skills),
    }
    try:
        selected = features.select(root, values["--features"])
        selection = skills.resolve(
            skills.catalog(settings.config_dir),
            skills.skill_sets(root),
            skills.local_skills(settings.local_skills_dir),
            values["--skills"],
            values["--skill-sets"],
            {entry.name: entry.skills for entry in selected},
        )
        skills.check_private(selection, settings.local_skills_dir)
    except TokenCrateError as error:
        raise TokenCrateError(f"stack {name}: {error}") from None
    return values
