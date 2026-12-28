from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tokencrate import PROJECT_ROOT, TokenCrateError, skills
from tokencrate.names import select_entries
from tokencrate.session import SkillRequest

SOURCES = PROJECT_ROOT / "config" / "skill-sources"
ALLOWED_HOSTS = SOURCES / "allowed-git-hosts.txt"
SHIPPED_SOURCES = {"anthropic", "playwright", "pocock", "skill-crate", "superpowers"}
SHIPPED_SETS = {"core", "game-dev", "poc"}
REPOSITORY = "https://github.com/example/skills"


def git(path: Path, *arguments: str) -> str:
    environment = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(path), *arguments],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    ).stdout.strip()


def source(name: str, *entries: skills.Skill, repository: str = REPOSITORY, commit: str = "a" * 40) -> skills.Source:
    return skills.Source(name, "Fixture", repository, commit, "MIT", tuple(entries))


def skill(name: str, source_name: str = "fixture", digest: str = "b" * 64, requires: tuple = ()) -> skills.Skill:
    return skills.Skill(name, source_name, f"skills/{name}", digest, requires)


class SkillManifestTests(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def write(self, name: str, text: str) -> Path:
        path = self.workdir / f"{name}.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_selection_rules(self):
        catalog = {"demo": object()}
        with self.assertRaisesRegex(TokenCrateError, "provide one or more"):
            select_entries(catalog, [], "skill source")
        with self.assertRaisesRegex(TokenCrateError, "all cannot be combined"):
            select_entries(catalog, ["all", "demo"], "skill source")
        with self.assertRaisesRegex(TokenCrateError, "unknown skill source: missing"):
            select_entries(catalog, ["missing"], "skill source")
        self.assertEqual(select_entries(catalog, ["demo", "demo"], "skill source"), [catalog["demo"]])

    def test_shipped_sources_and_skill_sets_parse_and_resolve(self):
        self.assertIn("github.com", skills.load_allowed_hosts(ALLOWED_HOSTS))
        catalog = skills.catalog(PROJECT_ROOT / "config")
        self.assertEqual(set(catalog), SHIPPED_SOURCES)
        for entry in catalog.values():
            self.assertTrue(entry.skills)
            self.assertRegex(entry.commit, r"^[0-9a-f]{40}$")
            for item in entry.skills:
                self.assertRegex(item.sha256, r"^[0-9a-f]{64}$")
        skill_sets = skills.skill_sets(PROJECT_ROOT)
        self.assertEqual({name for name, entry in skill_sets.items() if entry.origin == "config"}, SHIPPED_SETS)
        for name in SHIPPED_SETS:
            with self.subTest(skill_set=name):
                selection = skills.resolve(catalog, skill_sets, [], "", name)
                self.assertTrue(selection.references)
        # A shipped skill set's members bring their requirements along.
        poc = skills.resolve(catalog, skill_sets, [], "", "poc")
        self.assertIn("pocock/domain-modeling", poc.added)
        self.assertEqual(skills.resolve(catalog, skill_sets, [], "", "core").references, ("skill-crate/orchestrating",))

    def test_source_manifest_rules(self):
        hosts = {"github.com"}
        head = 'schema = 1\ndescription = "x"\nrepository = "https://github.com/a/b"\nlicense = "MIT"\n'
        commit = f'commit = "{"a" * 40}"\n'
        row = f'[[skill]]\nname = "demo"\npath = "skills/demo"\nsha256 = "{"b" * 64}"\n'
        cases = {
            head.replace("github.com", "example.com") + commit + row: "allowed-git-hosts",
            head + 'commit = "main"\n' + row: "full lowercase Git commit",
            head + commit: "at least one",
            head + commit + row + 'license = "MIT"\n': "at most requires",
            head + commit + row + row: "duplicate skill name",
            head + commit + row + 'requires = ["other"]\n': "requires other, which the source does not pin",
            head + commit + row + 'requires = ["demo"]\n': "requires demo",
            head.replace('license = "MIT"\n', "") + commit + row: "license must be an SPDX identifier",
        }
        for index, (text, message) in enumerate(cases.items()):
            with self.subTest(message=message), self.assertRaisesRegex(TokenCrateError, message):
                skills.read_source(self.write(f"case{index}", text), hosts)
        for reserved in ("local", "all"):
            with self.subTest(reserved=reserved), self.assertRaisesRegex(TokenCrateError, "unsafe skill source"):
                skills.read_source(self.write(reserved, head + commit + row), hosts)
        parsed = skills.read_source(
            self.write("ok", head + commit + row + row.replace("demo", "base") + 'requires = ["demo", "demo"]\n'), hosts
        )
        self.assertEqual(parsed.skill("base").requires, ("demo",))
        self.assertEqual(parsed.skill("demo").reference, "ok/demo")

    def test_skill_set_manifest_rules(self):
        cases = {
            'schema = 1\ndescription = "x"\n': "skills must name at least one skill",
            'schema = 1\ndescription = "x"\nskills = "a/b"\n': "skills must be a list of strings",
            'schema = 1\ndescription = "x"\nskills = []\n': "skills must name at least one skill",
            'schema = 1\ndescription = "x"\nskills = ["demo"]\n': "skills entry is not a <source>/<skill> name: 'demo'",
            'schema = 1\ndescription = "x"\nskills = ["a/Bad"]\n': "entry is not a <source>/<skill> name: 'a/Bad'",
            'schema = 1\ndescription = "x"\nskills = ["a/b"]\nextra = 1\n': "unknown key",
        }
        for index, (text, message) in enumerate(cases.items()):
            with self.subTest(message=message), self.assertRaisesRegex(TokenCrateError, message):
                skills.read_skill_set(self.write(f"set{index}", text), "config")
        root = self.workdir / "root"
        for origin in ("config", "local"):
            (root / origin / "skill-sets").mkdir(parents=True)
        (root / "local" / "skill-sets" / "mine.toml").write_text('schema = 1\ndescription = "x"\nskills = ["a/b"]\n')
        self.assertEqual(skills.skill_sets(root)["mine"].origin, "local")
        (root / "config" / "skill-sets" / "mine.toml").write_text('schema = 1\ndescription = "x"\nskills = ["a/b"]\n')
        with self.assertRaisesRegex(TokenCrateError, "exists in both"):
            skills.skill_sets(root)

    def test_local_skills_are_the_named_directories_with_a_skill_file(self):
        local = self.workdir / "local"
        self.assertEqual(skills.local_skills(local), [])
        for name in ("mine", "Bad", "empty"):
            (local / name).mkdir(parents=True)
        (local / "mine" / "SKILL.md").write_text("---\nname: mine\n---\n")
        (local / "Bad" / "SKILL.md").write_text("---\nname: Bad\n---\n")
        self.assertEqual(skills.local_skills(local), ["mine"])

    def test_tree_digest_is_stable_and_rejects_symlinks(self):
        root = self.workdir / "tree"
        (root / "b").mkdir(parents=True)
        (root / "b" / "x.txt").write_text("x", encoding="utf-8")
        (root / "a.txt").write_text("a", encoding="utf-8")
        first = skills.tree_digest(root)
        (root / "a.txt").write_text("a", encoding="utf-8")
        self.assertEqual(first, skills.tree_digest(root))
        (root / "a.txt").write_text("changed", encoding="utf-8")
        self.assertNotEqual(first, skills.tree_digest(root))
        os.symlink("/etc/passwd", root / "link")
        with self.assertRaisesRegex(TokenCrateError, "symbolic links"):
            skills.tree_digest(root)

    def test_malformed_repository_urls_use_the_repository_refusal(self):
        for repository in ("https://github.com:invalid/a/b", "https://github.com:70000/a/b", "https://[github.com/a/b"):
            with self.subTest(repository=repository):
                with self.assertRaisesRegex(TokenCrateError, "credential-free HTTPS"):
                    skills.validate_repository(repository, {"github.com"})

    def test_frontmatter_name_must_match_directory(self):
        root = self.workdir / "wrong"
        root.mkdir()
        (root / "SKILL.md").write_text("---\nname: other\ndescription: x\n---\n", encoding="utf-8")
        with self.assertRaisesRegex(TokenCrateError, "must equal the directory name"):
            skills.validate_skill_document(root, "wrong")

    def test_the_frontmatter_is_read_as_the_container_reads_it(self):
        root = self.workdir / "demo"
        root.mkdir()
        cases = {
            "---\nname: demo\ndescription: x\n---\n": "",
            "---\r\nname: 'demo' \r\ndescription: x\r\n---\r\n": "",
            '---\ndescription: x --- y\nname: "demo"\n---\n': "",
            "---\nname: demo\ndescription: x\n--- \nbody\n": "",
            "--- \nname: demo\ndescription: x\n---\n": "must start with YAML frontmatter",
            "---\nname:\n  demo\ndescription: x\n---\n": "must equal the directory name",
            "---\nname: demo\ndescription: x\n": "is not closed",
        }
        for document, refusal in cases.items():
            (root / "SKILL.md").write_bytes(document.encode())
            with self.subTest(document=document):
                if refusal:
                    with self.assertRaisesRegex(TokenCrateError, refusal):
                        skills.validate_skill_document(root, "demo")
                else:
                    skills.validate_skill_document(root, "demo")


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.sources = {
            "one": source(
                "one",
                skill("base", "one"),
                skill("top", "one", requires=("base", "middle")),
                skill("middle", "one", requires=("base",)),
                skill("shared", "one"),
            ),
            "two": source("two", skill("shared", "two"), skill("solo", "two")),
        }
        self.sets = {
            "pair": skills.SkillSet("pair", "x", ("one/top", "two/solo")),
            "broken": skills.SkillSet("broken", "x", ("one/missing",)),
            "clash": skills.SkillSet("clash", "x", ("one/shared",)),
        }

    def resolve(self, skills_value: str = "", sets_value: str = "", private: list[str] | None = None):
        return skills.resolve(self.sources, self.sets, private or [], skills_value, sets_value)

    def test_skill_sets_then_skills_then_requirements_each_once(self):
        selection = self.resolve("solo, one/base,solo", "pair")
        self.assertEqual(selection.references, ("one/top", "two/solo", "one/base", "one/middle"))
        self.assertEqual(selection.added, ("one/middle",))
        self.assertEqual(selection.value, "one/top,two/solo,one/base,one/middle")
        self.assertEqual(self.resolve().references, ())

    def test_bare_names_must_be_unique_and_known(self):
        with self.assertRaisesRegex(
            TokenCrateError, "skill shared is in several sources; name one: one/shared, two/shared"
        ):
            self.resolve("shared")
        self.assertEqual(self.resolve("two/shared").references, ("two/shared",))
        with self.assertRaisesRegex(TokenCrateError, "unknown skill: nothing"):
            self.resolve("nothing")
        with self.assertRaisesRegex(TokenCrateError, "unknown skill source: three"):
            self.resolve("three/solo")
        with self.assertRaisesRegex(TokenCrateError, "skill source one pins no skill solo"):
            self.resolve("one/solo")
        with self.assertRaisesRegex(TokenCrateError, "unsafe skill name: 'Bad'"):
            self.resolve("Bad")

    def test_skill_sets_must_exist_and_resolve(self):
        with self.assertRaisesRegex(TokenCrateError, "unknown skill set: absent"):
            self.resolve(sets_value="absent")
        with self.assertRaisesRegex(TokenCrateError, "skill set broken: skill source one pins no skill missing"):
            self.resolve(sets_value="broken")

    def test_two_skills_with_one_name_are_refused(self):
        with self.assertRaisesRegex(TokenCrateError, "two selected skills are named shared: one/shared and two/shared"):
            self.resolve("two/shared", "clash")

    def test_a_required_skill_names_the_skill_that_requires_it(self):
        selection = self.resolve("one/top")
        self.assertEqual(dict(selection.required_by), {"one/base": "one/top", "one/middle": "one/top"})
        self.assertIn("one/top requires it; leave one/top out", selection.origin("one/base"))
        self.assertIn("(--skills, --skill-sets, --stack, LLM_SKILLS, LLM_SKILL_SETS)", selection.origin("one/top"))

    def test_feature_skills_follow_the_selection_and_name_their_feature(self):
        chosen = {"web": ("two/solo", "one/base"), "game": ("two/solo", "local/mine")}
        selection = skills.resolve(self.sources, self.sets, ["mine"], "one/base", "", chosen)
        self.assertEqual(selection.references, ("one/base", "two/solo", "local/mine"))
        self.assertEqual(
            selection.by_feature,
            (("two/solo", "web"), ("one/base", "web"), ("two/solo", "game"), ("local/mine", "game")),
        )
        # A refusal names every way out: each feature, and the settings too
        # when they also name the skill.
        self.assertEqual(
            selection.origin("two/solo"), "the features web, game select it; leave them out of the feature selection"
        )
        self.assertEqual(
            selection.origin("one/base"),
            "the web feature selects it; leave web out of the feature selection, and leave it out of the "
            "selection (--skills, --skill-sets, --stack, LLM_SKILLS, LLM_SKILL_SETS)",
        )
        # Their requirements come along and name the feature behind them.
        required = skills.resolve(self.sources, self.sets, [], "", "", {"web": ("one/top",)})
        self.assertEqual(required.references, ("one/top", "one/base", "one/middle"))
        self.assertEqual(
            required.origin("one/base"),
            "one/top requires it; the web feature selects one/top; leave web out of the feature selection",
        )
        with self.assertRaisesRegex(
            TokenCrateError,
            "^two selected skills are named shared: two/shared and one/shared; select one: "
            "the web feature selects one/shared; leave web out of the feature selection$",
        ):
            skills.resolve(self.sources, self.sets, [], "two/shared", "", {"web": ("one/shared",)})
        for entry, message in (
            ("three/solo", "^feature web: unknown skill source: three"),
            ("one/solo", "^feature web: skill source one pins no skill solo"),
        ):
            with self.subTest(entry=entry), self.assertRaisesRegex(TokenCrateError, message):
                skills.resolve(self.sources, self.sets, [], "", "", {"web": (entry,)})

    def test_selected_private_skills_pass_the_frontmatter_rule(self):
        local = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, local, True)
        (local / "mine").mkdir()
        (local / "mine" / "SKILL.md").write_text("---\nname: other\ndescription: x\n---\n")
        selection = self.resolve("local/mine", private=["mine"])
        with self.assertRaisesRegex(TokenCrateError, "frontmatter name must equal the directory name"):
            skills.check_private(selection, local)
        (local / "mine" / "SKILL.md").write_text("---\r\nname: mine\r\ndescription: x\r\n---\r\n")
        skills.check_private(selection, local)

    def test_private_skills_are_the_local_source(self):
        self.assertEqual(self.resolve("mine", private=["mine"]).references, ("local/mine",))
        self.assertEqual(self.resolve("local/mine", private=["mine"]).references, ("local/mine",))
        with self.assertRaisesRegex(TokenCrateError, "no private skill other"):
            self.resolve("local/other", private=["mine"])
        with self.assertRaisesRegex(TokenCrateError, "several sources; name one: two/solo, local/solo"):
            self.resolve("solo", private=["solo"])

    def test_a_flag_replaces_both_settings(self):
        class Settings:
            def get(self, key):
                return {"LLM_SKILLS": "solo", "LLM_SKILL_SETS": "pair"}[key]

        settings = Settings()
        self.assertEqual(SkillRequest().values(settings), ("solo", "pair"))
        self.assertEqual(SkillRequest(skill_sets="core").values(settings), ("", "core"))
        self.assertEqual(SkillRequest(skills="one/base").values(settings), ("one/base", ""))
        self.assertEqual(SkillRequest(skills="", skill_sets="").values(settings), ("", ""))


class FetchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("git") is None:
            raise unittest.SkipTest("git is required for fetch tests")

    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)
        self.target = self.workdir / "skills"
        self.target.mkdir()

    def use_checkout(self, function) -> None:
        """Replace the Git checkout that install() calls."""
        self.addCleanup(setattr, skills, "checkout_subtree", skills.checkout_subtree)
        skills.checkout_subtree = function

    def make_repository(self) -> tuple[str, str, str]:
        origin = self.workdir / "origin"
        for name in ("demo", "other"):
            (origin / "skills" / name / "scripts").mkdir(parents=True)
            (origin / "skills" / name / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: Demo skill\n---\n\nBody\n", encoding="utf-8"
            )
            (origin / "skills" / name / "scripts" / "run.sh").write_text("echo hi\n", encoding="utf-8")
        git(origin, "init", "-q", "-b", "main")
        git(origin, "add", ".")
        git(origin, "commit", "-q", "-m", "init")
        return (
            origin.resolve().as_uri(),
            git(origin, "rev-parse", "HEAD"),
            skills.tree_digest(origin / "skills" / "demo"),
        )

    def test_fetch_requires_an_existing_directory_target(self):
        fixture = source("fixture", skill("demo"))
        with self.assertRaisesRegex(TokenCrateError, "skills directory does not exist"):
            skills.fetch([fixture], self.workdir / "missing", verify_only=True)
        link = self.workdir / "link"
        os.symlink(self.target, link, target_is_directory=True)
        with self.assertRaisesRegex(TokenCrateError, "must not be a symlink"):
            skills.fetch([fixture], link, verify_only=True)

    def test_fetch_verifies_digest_and_publishes_then_status_agrees(self):
        repository, commit, digest = self.make_repository()
        fixture = source("fixture", skill("demo", digest=digest), repository=repository, commit=commit)
        target = self.target
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(skills.fetch([fixture], target, verify_only=False), 0)
        self.assertIn("fetched", output.getvalue())
        self.assertTrue((target / "fixture" / "demo" / "SKILL.md").is_file())
        self.assertFalse(list(target.glob(".tokencrate-skill-*")))
        self.assertFalse(list((target / "fixture").glob(".tokencrate-skill-*")))
        self.assertEqual(skills.state(target, fixture.skills[0]), "ready")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(skills.fetch([fixture], target, verify_only=True), 0)

        (target / "fixture" / "demo" / "SKILL.md").write_text("tampered", encoding="utf-8")
        stale = target / "fixture" / "retired"
        stale.mkdir()
        (stale / "SKILL.md").write_text("old skill")
        hidden = target / "fixture" / ".retained"
        hidden.mkdir()
        linked = target / "fixture" / "linked"
        linked.symlink_to(self.workdir / "origin")
        plain_file = target / "fixture" / "readme"
        plain_file.write_text("keep")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(skills.fetch([fixture], target, verify_only=True), 1)
        self.assertTrue(stale.is_dir(), "status must not prune")
        self.assertIn("different-digest", output.getvalue())

        wrong = source("fixture", skill("demo", digest="0" * 64), repository=repository, commit=commit)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(TokenCrateError, "does not match the pinned"):
                skills.fetch([wrong], target, verify_only=False)
        self.assertEqual((target / "fixture" / "demo" / "SKILL.md").read_text(encoding="utf-8"), "tampered")
        self.assertFalse(list((target / "fixture").glob(".tokencrate-skill-*")))
        self.assertTrue(stale.is_dir(), "a failed fetch must not prune")

        # A fetch with the right pin repairs the tampered copy and drops the backup.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(skills.fetch([fixture], target, verify_only=False), 0)
        self.assertEqual(skills.tree_digest(target / "fixture" / "demo"), digest)
        self.assertFalse((target / "fixture" / ".demo.previous").exists())
        self.assertFalse(stale.exists())
        self.assertTrue(hidden.is_dir())
        self.assertTrue(linked.is_symlink())
        self.assertEqual(plain_file.read_text(), "keep")

    def test_a_fetch_leaves_the_repository_git_points_at_alone(self):
        repository, commit, _ = self.make_repository()
        own = self.workdir / "own"
        subprocess.run(["git", "init", "-q", str(own)], check=True, env=skills.git_environment())
        before = sorted((path, path.read_bytes()) for path in own.rglob("*") if path.is_file())
        with mock.patch.dict(os.environ, GIT_DIR=str(own / ".git"), GIT_WORK_TREE=str(own)):
            subtree = skills.checkout_subtree(repository, commit, "skills/demo", self.workdir)
        self.assertTrue((subtree / "SKILL.md").is_file())
        self.assertEqual(before, sorted((path, path.read_bytes()) for path in own.rglob("*") if path.is_file()))
        listed = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True)
        self.assertLessEqual(set(listed.stdout.split()), skills.GIT_LOCAL_VARIABLES)

    def test_a_skill_swapped_during_the_look_counts_as_missing(self):
        destination = self.workdir / "demo"
        destination.mkdir()
        (destination / "SKILL.md").write_text("x")
        with mock.patch.object(skills, "tree_digest", side_effect=FileNotFoundError("SKILL.md")):
            self.assertEqual(skills.installed_state(destination, skill("demo", "one")), "missing")

    def test_every_git_call_disables_repository_programs_and_prompts(self):
        hardening = {
            "credential.helper": "",
            "core.askPass": "/bin/false",
            "http.followRedirects": "false",
            "core.fsmonitor": "false",
            "core.hooksPath": "/dev/null",
            "core.untrackedCache": "false",
        }
        repository, commit, _ = self.make_repository()
        with mock.patch.object(skills.subprocess, "run", wraps=subprocess.run) as run:
            skills.checkout_subtree(repository, commit, "skills/demo", self.workdir)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(
            [command[command.index("-C") + 2] for command in commands],
            ["init", "remote", "fetch", "checkout", "rev-parse"],
        )
        for command in commands:
            options = command[1 : command.index("-C")]
            self.assertEqual(options[::2], ["-c"] * (len(options) // 2), command)
            values = dict(option.split("=", 1) for option in options[1::2])
            self.assertEqual({key: values.get(key) for key in hardening}, hardening, command)

    def test_a_linked_source_directory_is_refused_without_pruning_its_target(self):
        outside = self.workdir / "outside"
        (outside / "retired").mkdir(parents=True)
        (self.target / "fixture").symlink_to(outside)
        fixture = source("fixture", skill("demo"))
        for verify_only in (True, False):
            with self.assertRaisesRegex(TokenCrateError, "must not be a symlink"):
                skills.fetch([fixture], self.target, verify_only=verify_only)
            self.assertTrue((outside / "retired").is_dir())

    def test_failed_first_fetch_leaves_no_source_directory(self):
        def refuse(repository, commit, subpath, workdir):
            raise TokenCrateError("fixture: checkout refused")

        self.use_checkout(refuse)
        fixture = source("fixture", skill("demo"))
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(TokenCrateError, "checkout refused"):
                skills.fetch([fixture], self.target, verify_only=False)
        self.assertEqual([path.name for path in self.target.iterdir()], [skills.LOCK_NAME])
        self.assertEqual(skills.state(self.target, fixture.skills[0]), "missing")

    def test_a_start_fetches_only_what_it_lacks_and_never_needs_the_network_for_what_it_has(self):
        repository, commit, digest = self.make_repository()
        other = skills.tree_digest(self.workdir / "origin" / "skills" / "other")
        fixture = source(
            "fixture", skill("demo", digest=digest), skill("other", digest=other), repository=repository, commit=commit
        )
        catalog = {"fixture": fixture}
        selection = skills.Selection(("fixture/demo", "local/mine"))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            skills.ensure(catalog, selection, self.target)
        self.assertIn("Fetching skill fixture/demo", output.getvalue())
        self.assertEqual(skills.state(self.target, fixture.skills[0]), "ready")
        self.assertEqual(skills.state(self.target, fixture.skills[1]), "missing", "only the selected skill")

        calls: list[str] = []
        self.use_checkout(
            lambda *arguments: calls.append("checkout") or (_ for _ in ()).throw(TokenCrateError("offline"))
        )
        # Present and at its pin: nothing to do.
        with contextlib.redirect_stdout(io.StringIO()):
            skills.ensure(catalog, selection, self.target)
        # Present at another digest: used with a warning, still offline.
        (self.target / "fixture" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nedited\n")
        with contextlib.redirect_stderr(io.StringIO()) as warned:
            skills.ensure(catalog, selection, self.target)
        self.assertIn(
            "skill fixture/demo is not at its pin; run: bash bin/tokencrate skills fetch fixture", warned.getvalue()
        )
        self.assertEqual(calls, [])
        # Missing and the fetch fails: refused, naming the skill.
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(
                TokenCrateError, "skill fixture/other is not fetched and the fetch failed \\(offline\\)"
            ),
        ):
            skills.ensure(catalog, skills.Selection(("fixture/other",)), self.target)
        self.assertEqual(calls, ["checkout"])
        # An empty directory counts as missing and is filled by a fetch.
        shutil.rmtree(self.target / "fixture" / "other", ignore_errors=True)
        (self.target / "fixture" / "other").mkdir()
        self.assertEqual(skills.state(self.target, fixture.skills[1]), "missing")
        # A skill that came in through `requires` names its requirer.
        required = skills.Selection(
            ("fixture/demo", "fixture/other"), ("fixture/other",), (("fixture/other", "fixture/demo"),)
        )
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(
                TokenCrateError, "fixture/demo requires it; leave fixture/demo out of the selection"
            ),
        ):
            skills.ensure(catalog, required, self.target)
        (self.target / "fixture" / "other").rmdir()
        # A conflict is refused without a fetch.
        (self.target / "fixture" / "other").write_text("not a directory")
        with self.assertRaisesRegex(TokenCrateError, "skill fixture/other: conflict \\(not a directory\\)"):
            skills.ensure(catalog, skills.Selection(("fixture/other",)), self.target)


if __name__ == "__main__":
    unittest.main()
