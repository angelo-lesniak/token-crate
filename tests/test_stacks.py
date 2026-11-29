from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tokencrate import PROJECT_ROOT, TokenCrateError, stacks

HEAD = 'schema = 1\ndescription = "x"\n'


class StackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="tokencrate-stacks-"))
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(PROJECT_ROOT / "config", self.root / "config", ignore=shutil.ignore_patterns("node_modules"))
        self.settings = SimpleNamespace(
            root=self.root, config_dir=self.root / "config", local_skills_dir=self.root / "local" / "skills"
        )

    def write(self, origin: str, name: str, text: str) -> Path:
        path = self.root / origin / "stacks" / f"{name}.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_manifest_rules(self) -> None:
        cases = {
            HEAD + 'skill_sets = ["core"]\n': "features must name at least one feature",
            HEAD + 'features = ["coding"]\n': "skill_sets or skills must name at least one entry",
            HEAD + 'features = ["coding"]\nskills = ["demo"]\n': "skills entry is not a <source>/<skill> name: 'demo'",
            HEAD + 'features = ["../x"]\nskill_sets = ["core"]\n': "features entry is not a feature name: '../x'",
            HEAD + 'features = ["coding"]\nskill_sets = ["../x"]\n': "skill_sets entry is not a skill set name: '../x'",
            HEAD + 'features = "coding"\nskill_sets = ["core"]\n': "features must be a list of strings",
            HEAD + 'features = ["coding"]\nskill_sets = ["core"]\nprofile = "x"\n': "unknown key",
        }
        for index, (text, message) in enumerate(cases.items()):
            with self.subTest(message=message), self.assertRaisesRegex(TokenCrateError, message):
                stacks.read_stack(self.write("config", f"case{index}", text), "config")
        parsed = stacks.read_stack(
            self.write("config", "ok", HEAD + 'features = ["web", "web"]\nskills = ["pocock/tdd"]\n'), "config"
        )
        self.assertEqual((parsed.features, parsed.skill_sets, parsed.skills), (("web",), (), ("pocock/tdd",)))

    def test_a_private_stack_never_shadows_a_shipped_one(self) -> None:
        self.write("local", "mine", HEAD + 'features = ["coding"]\nskill_sets = ["core"]\n')
        self.assertEqual(stacks.stacks(self.root)["mine"].origin, "local")
        self.write("local", "web-game", HEAD + 'features = ["coding"]\nskill_sets = ["core"]\n')
        with self.assertRaisesRegex(TokenCrateError, "stack web-game exists in both config/stacks and local/stacks"):
            stacks.stacks(self.root)

    def test_expand_names_the_stack_in_every_refusal(self) -> None:
        with self.assertRaisesRegex(TokenCrateError, r"unknown stack: nope \(run: bash bin/tokencrate stacks list\)"):
            stacks.expand(self.settings, "nope")
        for members, message in (
            ('features = ["nope"]\nskill_sets = ["core"]\n', "stack bad: unknown feature: nope"),
            ('features = ["coding"]\nskill_sets = ["nope"]\n', "stack bad: unknown skill set: nope"),
            ('features = ["coding"]\nskills = ["pocock/nope"]\n', "stack bad: skill source pocock pins no skill nope"),
        ):
            self.write("local", "bad", HEAD + members)
            with self.subTest(message=message), self.assertRaisesRegex(TokenCrateError, message):
                stacks.expand(self.settings, "bad")
        # The skills of the stack's features count too, and private skills
        # pass the rule the start applies.
        feature = self.root / "local" / "features" / "fixture"
        feature.mkdir(parents=True)
        (feature / "feature.toml").write_text(HEAD + 'check = []\nskills = ["pocock/tdd"]\n')
        for name, text in (("tdd", "---\nname: tdd\ndescription: x\n---\n"), ("loose", "no frontmatter\n")):
            (self.settings.local_skills_dir / name).mkdir(parents=True)
            (self.settings.local_skills_dir / name / "SKILL.md").write_text(text)
        for members, message in (
            ('features = ["fixture"]\nskills = ["local/tdd"]\n', "stack bad: two selected skills are named tdd"),
            ('features = ["coding"]\nskills = ["local/loose"]\n', "stack bad: skill loose: SKILL.md must start"),
        ):
            self.write("local", "bad", HEAD + members)
            with self.subTest(message=message), self.assertRaisesRegex(TokenCrateError, message):
                stacks.expand(self.settings, "bad")

    def test_the_shipped_stacks_expand_to_flags_that_resolve(self) -> None:
        shipped = stacks.stacks(PROJECT_ROOT)
        self.assertEqual(set(shipped), {"godot-game", "odin-game", "web-game"})
        self.assertEqual(
            stacks.expand(self.settings, "web-game"),
            {"--features": "coding,refs,metrics,guard,roles,web,browser", "--skill-sets": "game-dev", "--skills": ""},
        )
        for name in shipped:
            with self.subTest(stack=name):
                stacks.expand(self.settings, name)


if __name__ == "__main__":
    unittest.main()
