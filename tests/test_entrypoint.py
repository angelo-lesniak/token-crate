"""The agent entrypoint (services/agents/entrypoint.sh) run against a
temporary root that stands in for the container's fixed paths."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.support import SOURCE_ROOT
from tokencrate import skills

ENTRYPOINT = SOURCE_ROOT / "services" / "agents" / "entrypoint.sh"
PI_SETTINGS = SOURCE_ROOT / "config" / "agents" / "pi" / "settings.json"


@unittest.skipUnless(shutil.which("node"), "node is required to run the entrypoint")
class EntrypointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.prefix = Path(tempfile.mkdtemp(prefix="tokencrate-entrypoint-"))
        self.addCleanup(shutil.rmtree, self.prefix, True)
        self.home = self.prefix / "home"
        self.project = self.prefix / "project"
        self.static = self.prefix / "etc" / "tokencrate" / "agent"
        self.generated = self.prefix / "etc" / "tokencrate" / "agent-generated"
        self.image = self.prefix / "opt" / "tokencrate"
        self.fetched = self.image / "skills"
        self.local_skills = self.image / "skills-local"
        for path in (
            self.project,
            self.static,
            self.generated,
            self.fetched,
            self.local_skills,
        ):
            path.mkdir(parents=True)
        shutil.copy(PI_SETTINGS, self.static / "settings.json")
        shutil.copy(SOURCE_ROOT / "config" / "agents" / "omp" / "config.yml", self.static / "config.yml")
        shutil.copy(SOURCE_ROOT / "config" / "agents" / "omp" / "AGENTS.md", self.static / "AGENTS.md")
        (self.generated / "models.json").write_text(
            '{"providers":{"tokencrate":{"models":[{"id":"fixture-profile","contextWindow":131072},'
            '{"id":"small-profile","contextWindow":32768}]}}}\n'
        )
        (self.generated / "models.yml").write_text(
            '{"providers": {"tokencrate": {"models": [{"id": "fixture-profile"}]}}}\n'
        )
        (self.project / "README.md").write_text("project file\n")

    def make_skill(self, root: Path, name: str) -> None:
        (root / name).mkdir(parents=True)
        (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: fixture\n---\n")

    def run_entrypoint(self, agent: str, *command: str, **extra: str) -> subprocess.CompletedProcess:
        # The container home is a fresh tmpfs at every start.
        shutil.rmtree(self.home, ignore_errors=True)
        self.home.mkdir()
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "TOKENCRATE_AGENT": agent,
            "TOKENCRATE_PROJECT_DIR": str(self.project),
            "TOKENCRATE_PROFILE": "fixture-profile",
            "TOKENCRATE_PREFIX": str(self.prefix),
        }
        env.update(extra)
        return subprocess.run(["bash", str(ENTRYPOINT), *command], env=env, capture_output=True, text=True, check=False)

    def settings(self) -> dict:
        return json.loads((self.home / ".pi" / "agent" / "settings.json").read_text())

    def test_pi_links_the_selected_skills_writes_settings_and_leaves_the_project_alone(self) -> None:
        self.make_skill(self.fetched / "pocock", "tdd")
        self.make_skill(self.fetched / "pocock", "unselected")
        self.make_skill(self.local_skills, "private-skill")
        self.make_skill(self.local_skills, "private-unselected")
        before = sorted(str(path) for path in self.project.rglob("*"))
        result = self.run_entrypoint(
            "pi",
            "bash",
            "-c",
            'printf "cwd=%s\\n" "$PWD"; ls -1 "$HOME/.agents/skills"; '
            "git config --global --get user.name; git config --global --get safe.directory",
            TOKENCRATE_SKILLS="pocock/tdd,local/private-skill",
            GIT_AUTHOR_NAME="Fixture",
            GIT_AUTHOR_EMAIL="fixture@example.invalid",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"cwd={self.project}", result.stdout)
        for name in ("tdd", "private-skill"):
            self.assertIn(name, result.stdout)
        # Only the selection is linked, private skills included.
        for name in ("unselected", "private-unselected"):
            self.assertNotIn(name, result.stdout)
        self.assertIn("Fixture", result.stdout)
        self.assertIn("*", result.stdout)
        self.assertTrue((self.home / ".agents" / "skills").is_symlink())
        settings = self.settings()
        self.assertIs(settings["enableAnalytics"], False)
        self.assertEqual((settings["defaultProvider"], settings["defaultModel"]), ("tokencrate", "fixture-profile"))
        self.assertTrue((self.home / ".pi" / "agent" / "models.json").is_file())
        self.assertEqual(before, sorted(str(path) for path in self.project.rglob("*")))

    def test_the_settings_are_the_repository_file_plus_the_profile_and_the_image_package_list(self) -> None:
        # The image declares the pi packages it ships and the files it seeds
        # into the agent home.
        packages = ["/opt/tokencrate/features/coding/node_modules/pi-lens", "/opt/tokencrate/features/roles/extension"]
        (self.image / "pi-packages.txt").write_text("".join(f"{package}\n" for package in packages))
        seed = self.image / "home-seed"
        (seed / ".pi" / "agent" / "extensions" / "subagent").mkdir(parents=True)
        (seed / ".pi" / "agent" / "AGENTS.md").write_text("tools note\n")
        (seed / ".pi" / "agent" / "extensions" / "subagent" / "config.json").write_text("{}\n")
        (seed / ".nuget" / "NuGet").mkdir(parents=True)
        (seed / ".nuget" / "NuGet" / "NuGet.Config").write_text("<configuration/>\n")
        result = self.run_entrypoint("pi", "true")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = json.loads(PI_SETTINGS.read_text())
        expected.update(defaultProvider="tokencrate", defaultModel="fixture-profile", packages=packages)
        # A 128K slot keeps the repository's values; a 32K slot gets a quarter
        # of its context for each.
        expected["compaction"]["modelOverrides"] = {
            "tokencrate/fixture-profile": {"reserveTokens": 20480, "keepRecentTokens": 20000},
            "tokencrate/small-profile": {"reserveTokens": 8192, "keepRecentTokens": 8192},
        }
        self.assertEqual(self.settings(), expected)
        self.assertEqual((self.home / ".pi" / "agent" / "AGENTS.md").read_text(), "tools note\n")
        self.assertEqual((self.home / ".pi" / "agent" / "extensions" / "subagent" / "config.json").read_text(), "{}\n")
        self.assertTrue((self.home / ".nuget" / "NuGet" / "NuGet.Config").is_file())

    def test_a_compaction_override_in_the_settings_wins_over_the_slot_cap(self) -> None:
        settings = json.loads(PI_SETTINGS.read_text())
        written = {"reserveTokens": 8192, "keepRecentTokens": 12000}
        settings["compaction"]["modelOverrides"] = {"tokencrate/small-profile": written}
        (self.static / "settings.json").write_text(json.dumps(settings))
        self.assertEqual(self.run_entrypoint("pi", "true").returncode, 0)
        overrides = self.settings()["compaction"]["modelOverrides"]
        self.assertEqual(overrides["tokencrate/small-profile"], written)
        self.assertEqual(overrides["tokencrate/fixture-profile"], {"reserveTokens": 20480, "keepRecentTokens": 20000})

    def test_a_session_with_a_route_out_trusts_no_host_in_the_guard(self) -> None:
        # The guard feature's seed, as its build step installs it.
        seeded = self.image / "home-seed" / ".pi" / "agent" / "pi-warden" / "config.json"
        seeded.parent.mkdir(parents=True)
        shutil.copy(SOURCE_ROOT / "config" / "features" / "guard" / "pi-warden.json", seeded)
        shipped = json.loads(seeded.read_text())
        self.assertEqual(shipped["taint"]["allowHosts"], ["llama", "judge", "hindsight"])
        written = self.home / ".pi" / "agent" / "pi-warden" / "config.json"
        for egress, hosts in (("", shipped["taint"]["allowHosts"]), ("1", [])):
            with self.subTest(egress=egress):
                result = self.run_entrypoint("pi", "true", TOKENCRATE_EGRESS=egress)
                self.assertEqual(result.returncode, 0, result.stderr)
                config = json.loads(written.read_text())
                self.assertEqual(config["taint"]["allowHosts"], hosts)
                self.assertEqual({**config, "taint": shipped["taint"]}, shipped)
        # Without the guard there is nothing to change.
        seeded.unlink()
        self.assertEqual(self.run_entrypoint("pi", "true", TOKENCRATE_EGRESS="1").returncode, 0)
        self.assertFalse(written.exists())

    def test_without_an_image_package_list_no_package_is_configured(self) -> None:
        self.assertEqual(self.run_entrypoint("pi", "true").returncode, 0)
        self.assertEqual(self.settings()["packages"], [])

    def test_omp_settings_are_the_repository_file_plus_the_default_model(self) -> None:
        result = self.run_entrypoint("omp", "bash", "-c", 'printf "%s\\n" "$PI_CONFIG_FILES"')
        self.assertEqual(result.returncode, 0, result.stderr)
        # The repository file is the overlay, which outranks the home copy;
        # the home copy is the file oh-my-pi reads and rewrites, so a model
        # chosen in a session applies to it.
        self.assertEqual(result.stdout.strip(), f"{self.static}/config.yml")
        config = self.home / ".omp" / "agent" / "config.yml"
        written = config.read_text()
        self.assertIn("shellPath: /bin/bash", written)
        self.assertIn("modelRoles:\n  default: tokencrate/fixture-profile\n", written)
        self.assertTrue(os.access(config, os.W_OK), "oh-my-pi must be able to save its settings for the session")
        self.assertTrue((self.home / ".omp" / "agent" / "models.yml").is_file())

    def test_the_published_ports_are_named_in_the_global_context_file(self) -> None:
        seed = self.image / "home-seed" / ".pi" / "agent"
        seed.mkdir(parents=True)
        (seed / "AGENTS.md").write_text("tools note\n")
        omp_note = (SOURCE_ROOT / "config" / "agents" / "omp" / "AGENTS.md").read_text()
        for agent, note, before in (
            ("pi", self.home / ".pi" / "agent" / "AGENTS.md", "tools note\n"),
            ("omp", self.home / ".omp" / "agent" / "AGENTS.md", omp_note),
        ):
            with self.subTest(agent=agent):
                self.assertEqual(self.run_entrypoint(agent, "true").returncode, 0)
                self.assertEqual(note.read_text(), before)
                result = self.run_entrypoint(agent, "true", TOKENCRATE_PUBLISH="5000:5000,47080:80")
                self.assertEqual(result.returncode, 0, result.stderr)
                written = note.read_text()
                self.assertTrue(written.startswith(before))
                self.assertIn(
                    "The host reaches port 5000 at 127.0.0.1:5000, port 80 at 127.0.0.1:47080, "
                    "and no other port of this container.",
                    written,
                )
                self.assertIn("--no-launch-profile", written)

    def test_the_mounted_keys_file_is_exported_and_nothing_else_is(self) -> None:
        show = 'printf "%s|%s\\n" "${ANTHROPIC_API_KEY-unset}" "${OPENAI_API_KEY-unset}"'
        without = self.run_entrypoint("omp", "bash", "-c", show)
        self.assertEqual((without.returncode, without.stdout), (0, "unset|unset\n"), without.stderr)
        keys = self.prefix / "etc" / "tokencrate" / "cloud-keys"
        # The .env grammar: comments and blank lines, matching quotes removed,
        # every other character of a value kept, trailing `=` included.
        keys.write_text('# keys\n\nANTHROPIC_API_KEY="sk-ant=x=" \n')
        mounted = self.run_entrypoint("omp", "bash", "-c", show, TOKENCRATE_CLOUD="1")
        self.assertEqual((mounted.returncode, mounted.stdout), (0, "sk-ant=x=|unset\n"), mounted.stderr)
        for content, message in (
            ("not a key line\n", "line 1 is not NAME=value"),
            ("OPENAI_API_KEY=sk\r\n", "line 1 has a carriage return"),
            ("# fine\nPATH=/evil\n", "line 2 sets PATH, which the agent image owns"),
            ("TOKENCRATE_PROFILE=other\n", "sets TOKENCRATE_PROFILE"),
            # The judge's address, which only the wrapper passes.
            ("TOKENCRATE_JUDGE_URL=http://example.invalid\n", "sets TOKENCRATE_JUDGE_URL"),
            # The directories pi and the features read their seeded configuration from.
            ("PI_CODING_AGENT_DIR=/tmp/x\n", "sets PI_CODING_AGENT_DIR"),
            ("XDG_CONFIG_HOME=/tmp/x\n", "sets XDG_CONFIG_HOME"),
            ("XDG_STATE_HOME=/tmp/x\n", "sets XDG_STATE_HOME"),
            ("IFS=x\n", "sets IFS"),
            # The image's privacy switches (services/agents/Dockerfile and the
            # features' ENV lines) and the variables that load code into node.
            ("PI_OFFLINE=0\n", "sets PI_OFFLINE"),
            ("PI_SKIP_VERSION_CHECK=0\n", "sets PI_SKIP_VERSION_CHECK"),
            ("PI_LENS_DISABLE_TOOL_INSTALL=0\n", "sets PI_LENS_DISABLE_TOOL_INSTALL"),
            ("DOTNET_CLI_TELEMETRY_OPTOUT=0\n", "sets DOTNET_CLI_TELEMETRY_OPTOUT"),
            ("DOTNET_NOLOGO=0\n", "sets DOTNET_NOLOGO"),
            ("NUGET_PACKAGES=/tmp/x\n", "sets NUGET_PACKAGES"),
            ("NPM_CONFIG_UPDATE_NOTIFIER=true\n", "sets NPM_CONFIG_UPDATE_NOTIFIER"),
            ("NODE_OPTIONS=--require=/tmp/x.js\n", "sets NODE_OPTIONS"),
            # The memory features' store and server, which `agent pi --memory` sets.
            ("PI_MEMORY_DIR=/tmp/x\n", "sets PI_MEMORY_DIR"),
            ("HINDSIGHT_API_URL=https://example.invalid\n", "sets HINDSIGHT_API_URL"),
            ("HINDSIGHT_OPT_IN_PATHS=/\n", "sets HINDSIGHT_OPT_IN_PATHS"),
            ("PI_WEB_SKIP_VERSION_CHECK=0\n", "sets PI_WEB_SKIP_VERSION_CHECK"),
            ("NEXT_TELEMETRY_DISABLED=0\n", "sets NEXT_TELEMETRY_DISABLED"),
            ("NEXT_PRIVATE_DEBUG=1\n", "sets NEXT_PRIVATE_DEBUG"),
            ("SKILLS_API_URL=https://example.invalid\n", "sets SKILLS_API_URL"),
            ("PI_OAUTH_CALLBACK_HOST=0.0.0.0\n", "sets PI_OAUTH_CALLBACK_HOST"),
            # The proxy settings, which would take a filtered session's
            # requests past or off its session proxy.
            ("HTTPS_PROXY=http://example.invalid:3128\n", "sets HTTPS_PROXY"),
            ("HTTP_PROXY=http://example.invalid:3128\n", "sets HTTP_PROXY"),
            ("NO_PROXY=*\n", "sets NO_PROXY"),
            ("ALL_PROXY=socks5://example.invalid\n", "sets ALL_PROXY"),
            ("NODE_USE_ENV_PROXY=0\n", "sets NODE_USE_ENV_PROXY"),
            ("PLAYWRIGHT_MCP_PROXY_BYPASS=*\n", "sets PLAYWRIGHT_MCP_PROXY_BYPASS"),
            ("https_proxy=http://example.invalid:3128\n", "line 1 is not NAME=value"),
        ):
            with self.subTest(content=content):
                keys.write_text(content)
                refused = self.run_entrypoint("omp", "true")
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(message, refused.stderr)
        # A session that asked for the keys refuses to start without the
        # file, and a directory in its place (an engine creates one for a
        # missing bind source) is no file.
        keys.unlink()
        self.assertEqual(self.run_entrypoint("omp", "true").returncode, 0)
        missing = self.run_entrypoint("omp", "true", TOKENCRATE_CLOUD="1")
        self.assertIn("not mounted as a regular file", missing.stderr)
        keys.mkdir()
        self.assertIn("not mounted as a regular file", self.run_entrypoint("omp", "true").stderr)

    def test_a_cloud_session_keeps_subagents_without_a_model_of_their_own_on_the_profile(self) -> None:
        (self.prefix / "etc" / "tokencrate" / "cloud-keys").write_text("OPENAI_API_KEY=sk\n")
        for extra, expected in (
            ({"TOKENCRATE_CLOUD": "1"}, {"defaultModel": "tokencrate/fixture-profile"}),
            # Offline, the subagents inherit the session model, the profile.
            ({}, None),
        ):
            with self.subTest(extra=extra):
                result = self.run_entrypoint("pi", "true", **extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                settings = self.settings()
                self.assertEqual(
                    (settings["defaultProvider"], settings["defaultModel"]), ("tokencrate", "fixture-profile")
                )
                self.assertEqual(settings.get("subagents"), expected)

    def test_without_a_profile_pi_gets_no_default_model_and_its_subagents_inherit_the_session_model(self) -> None:
        # LLM_MODEL_SERVER=false: the wrapper mounts a list with no provider,
        # and pi picks the default model of a provider with a key.
        (self.generated / "models.json").write_text('{"providers": {}}\n')
        (self.prefix / "etc" / "tokencrate" / "cloud-keys").write_text("OPENAI_API_KEY=sk\n")
        result = self.run_entrypoint("pi", "true", TOKENCRATE_PROFILE="", TOKENCRATE_CLOUD="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        settings = self.settings()
        for key in ("defaultProvider", "defaultModel", "subagents"):
            self.assertNotIn(key, settings)
        self.assertEqual(settings["compaction"]["modelOverrides"], {})
        written = json.loads((self.home / ".pi" / "agent" / "models.json").read_text())
        self.assertEqual(written, {"providers": {}})
        # oh-my-pi has no cloud models here, so it still needs a profile.
        omp = self.run_entrypoint("omp", "true", TOKENCRATE_PROFILE="")
        self.assertIn("TOKENCRATE_PROFILE must name a rendered profile", omp.stderr)

    def test_children_get_the_listed_features_extensions_and_their_roles_tools(self) -> None:
        # A roles child loads no extension of the session; child-tools.json
        # names the packages every child loads and the tools each role adds
        # for the features the image ships.
        roles = self.image / "features" / "roles"
        source = SOURCE_ROOT / "config" / "features" / "roles"
        shutil.copytree(source / "extension" / "agents", roles / "extension" / "agents")
        shutil.copy(source / "child-tools.json", roles / "child-tools.json")
        guard = ["/opt/tokencrate/features/guard/node_modules/pi-warden", "/opt/tokencrate/features/guard/loop"]
        lens = "/opt/tokencrate/features/coding/node_modules/pi-lens"
        search = "/opt/tokencrate/features/search/node_modules/pi-web-access"
        packages = [
            "/opt/tokencrate/features/roles/extension",
            *guard,
            lens,
            "/opt/tokencrate/features/coding/node_modules/@narumitw/pi-plan-mode",
            search,
            "/opt/tokencrate/features/judge/judge",
        ]
        (self.image / "pi-packages.txt").write_text("".join(f"{package}\n" for package in packages))
        result = self.run_entrypoint("pi", "true")
        self.assertEqual(result.returncode, 0, result.stderr)
        subagents = self.settings()["subagents"]
        self.assertEqual(subagents["defaultSubagentOnlyExtensions"], [*guard, lens, search])
        overrides = {role: entry["tools"] for role, entry in subagents["agentOverrides"].items()}
        self.assertEqual(
            overrides,
            {
                "scout": [
                    "read",
                    "grep",
                    "find",
                    "ls",
                    "write",
                    "web_search",
                    "fetch_content",
                    "get_search_content",
                ],
                "worker": ["read", "bash", "edit", "write", "lens_diagnostics"],
                "reviewer": ["read", "grep", "find", "ls", "bash", "write", "lens_diagnostics"],
            },
        )
        # Without the roles feature there are no children to configure.
        shutil.rmtree(roles)
        self.assertEqual(self.run_entrypoint("pi", "true").returncode, 0)
        self.assertNotIn("subagents", self.settings())

    def test_a_skill_whose_frontmatter_name_differs_from_its_directory_is_refused(self) -> None:
        self.make_skill(self.fetched / "one", "tdd")
        self.make_skill(self.local_skills, "private-skill")
        selected = "one/tdd,local/private-skill"
        self.assertEqual(self.run_entrypoint("pi", "true", TOKENCRATE_SKILLS=selected).returncode, 0)
        # The check applies to every source: here the private skill lies.
        skill_file = self.local_skills / "private-skill" / "SKILL.md"
        skill_file.write_text("---\nname: 'other-name'\ndescription: x\n---\n")
        result = self.run_entrypoint("pi", "true", TOKENCRATE_SKILLS=selected)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "skill private-skill: SKILL.md frontmatter name is 'other-name', not the directory name", result.stderr
        )
        # The rule of the host's check: CRLF line ends, quotes, and
        # whitespace around the value are accepted.
        for text in (
            "---\r\nname: private-skill\r\ndescription: x\r\n---\r\n",
            "---\nname: private-skill   \ndescription: x\n---\n",
            '---\nname: "private-skill"  \ndescription: x\n---\n',
        ):
            with self.subTest(text=text):
                skill_file.write_text(text)
                self.assertEqual(self.run_entrypoint("pi", "true", TOKENCRATE_SKILLS=selected).returncode, 0)
                skills.validate_skill_document(skill_file.parent, "private-skill")
        skill_file.write_text("no frontmatter\n")
        result = self.run_entrypoint("pi", "true", TOKENCRATE_SKILLS=selected)
        self.assertIn("frontmatter name is 'missing'", result.stderr)

    def test_rejections(self) -> None:
        self.assertIn("must be pi or omp", self.run_entrypoint("claude", "true").stderr)
        self.assertIn("must be pi or omp", self.run_entrypoint("pi-odin", "true").stderr)
        self.assertIn("is not fetched", self.run_entrypoint("pi", "true", TOKENCRATE_SKILLS="missing/skill").stderr)
        self.assertIn("unsafe skill name", self.run_entrypoint("pi", "true", TOKENCRATE_SKILLS="../x/y").stderr)
        self.assertIn("unsafe skill name", self.run_entrypoint("pi", "true", TOKENCRATE_SKILLS="bare").stderr)
        self.assertIn("has no SKILL.md", self.run_entrypoint("pi", "true", TOKENCRATE_SKILLS="local/absent").stderr)
        self.make_skill(self.fetched / "one", "shared")
        self.make_skill(self.fetched / "two", "shared")
        result = self.run_entrypoint("pi", "true", TOKENCRATE_SKILLS="one/shared,two/shared")
        self.assertIn("duplicate skill name", result.stderr)
        self.assertNotEqual(self.run_entrypoint("pi", "true", TOKENCRATE_PROFILE="../bad").returncode, 0)
        shutil.rmtree(self.project)
        self.assertIn("project directory is not mounted", self.run_entrypoint("pi", "true").stderr)


if __name__ == "__main__":
    unittest.main()
