"""The key file mode and line rules, the cloud keys a session's
allowlists name, the Git tokens file, the hosts a session's allowlists
give it tokens for, and the per-session copy (`keyfiles`)."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tokencrate import TokenCrateError, keyfiles
from tokencrate.allowlists import Grant, Policy

DUMMY = "dummy-not-a-token-4f1e"


def policy(*hosts: str, deny: tuple[str, ...] = (), mode: str = "filtered", keys: tuple[str, ...] = ()) -> Policy:
    return Policy(mode, (Grant("test", "full", hosts, deny, keys=keys),) if hosts else ())


class KeyFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tokencrate-keyfiles-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.file = self.tmp / "git-tokens.env"

    def write(self, text: str | bytes) -> Path:
        if isinstance(text, bytes):
            self.file.write_bytes(text)
        else:
            self.file.write_text(text)
        self.file.chmod(0o600)
        return self.file

    def test_the_line_rules_are_the_entrypoints(self) -> None:
        # Comments and blank lines skipped, matching quotes removed, trailing
        # whitespace cut, every other character kept, a last line without LF.
        lines = keyfiles.read_lines(
            self.write("# tokens\n\n   \n  # indented\nA=\"x=y\" \nB='q'\nC=\"mixed'\nD= spaced\nE=last"), "the file"
        )
        self.assertEqual(
            [(line.number, line.name, line.value) for line in lines],
            [(5, "A", "x=y"), (6, "B", "q"), (7, "C", "\"mixed'"), (8, "D", " spaced"), (9, "E", "last")],
        )
        for text, message in (
            ("A=x\r\n", "the file line 1 has a carriage return"),
            ("# fine\nnot a line\n", "the file line 2 is not NAME=value"),
            ("lower=x\n", "line 1 is not NAME=value"),
            (" A=x\n", "line 1 is not NAME=value"),
            ("export A=x\n", "line 1 is not NAME=value"),
            (b"A=\xff\n", "is not UTF-8 text"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(TokenCrateError, message):
                keyfiles.read_lines(self.write(text), "the file")

    def test_a_mode_that_lets_group_or_others_in_is_named_with_chmod_600(self) -> None:
        self.write("A=x\n")
        for mode in (0o600, 0o400, 0o700, 0o000):
            self.file.chmod(mode)
            self.assertEqual(keyfiles.mode_problem(self.file, "the file"), "", oct(mode))
        for mode in (0o644, 0o640, 0o604, 0o620, 0o602, 0o610, 0o601, 0o666):
            self.file.chmod(mode)
            self.assertEqual(
                keyfiles.mode_problem(self.file, "the file"),
                f"the file {self.file} is open to group or others (mode {mode:04o}); run: chmod 600 {self.file}",
            )
        self.assertEqual(keyfiles.mode_problem(self.tmp / "missing", "the file"), "")

    def test_reading_checks_the_file_it_opened(self) -> None:
        # The mode and type come from the opened file: a mode the path's
        # stat would pass but the open file has is refused.
        self.write(f"A={DUMMY}\n")
        real_fstat = keyfiles.os.fstat

        def shared(descriptor: int) -> os.stat_result:
            return os.stat_result((stat.S_IFREG | 0o640, *real_fstat(descriptor)[1:]))

        with (
            mock.patch.object(keyfiles.os, "fstat", side_effect=shared),
            mock.patch.object(keyfiles.os, "stat", side_effect=AssertionError("a second lookup")),
        ):
            with self.assertRaisesRegex(TokenCrateError, "is open to group or others \\(mode 0640\\)"):
                keyfiles.read_lines(self.file, "the file")
        self.file.chmod(0o640)
        with self.assertRaisesRegex(TokenCrateError, "run: chmod 600"):
            keyfiles.read_lines(self.file, "the file")
        # A symlink is followed: the mode of the file it names counts.
        link = self.tmp / "link.env"
        link.symlink_to(self.file)
        with self.assertRaisesRegex(TokenCrateError, f"the file {link} is open to group or others"):
            keyfiles.read_lines(link, "the file")
        self.file.chmod(0o600)
        self.assertEqual([line.name for line in keyfiles.read_lines(link, "the file")], ["A"])
        # A directory or a FIFO is no key file, and the FIFO does not block.
        fifo = self.tmp / "fifo"
        os.mkfifo(fifo, 0o600)
        for path in (fifo, self.tmp):
            with self.subTest(path=path), self.assertRaisesRegex(TokenCrateError, "is not a regular file"):
                keyfiles.read_lines(path, "the file")

    def test_a_copy_holds_each_value_unquoted_once(self) -> None:
        self.write('A="\'v\'"\nB="v "\nC=\'x"y\'\nD=plain \n')
        private = self.tmp / "agent-x.private"
        lines = tuple(keyfiles.read_lines(self.file, "the file"))
        keyfiles.write_copies(private, (keyfiles.SessionKeys("cloud-keys", keyfiles.CLOUD_KEYS_MOUNT_TARGET, lines),))
        self.assertEqual((private / "cloud-keys").read_text(), "A='v'\nB=v \nC=x\"y\nD=plain\n")

    def test_a_cloud_session_gets_the_lines_its_allowlists_name(self) -> None:
        self.write(f"# keys\nANTHROPIC_API_KEY='{DUMMY}'\nOPENAI_API_KEY={DUMMY}\nPI_WARDEN_ENABLED=1\n")
        for found, names in (
            (policy("api.anthropic.com", keys=("ANTHROPIC_API_KEY",)), ["ANTHROPIC_API_KEY"]),
            (policy("api.x.ai", keys=("XAI_API_KEY",)), []),
            (policy("api.anthropic.com"), []),
            (
                Policy(
                    "filtered",
                    (
                        Grant("a", "full", ("api.typesafe.ai",), keys=("PI_WARDEN_ENABLED", "TYPESAFE_API_KEY")),
                        Grant("b", "full", ("api.openai.com",), keys=("OPENAI_API_KEY",)),
                    ),
                ),
                ["OPENAI_API_KEY", "PI_WARDEN_ENABLED"],
            ),
            # Report mode reaches every host: every line, in the file's order.
            (Policy("report"), ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "PI_WARDEN_ENABLED"]),
        ):
            with self.subTest(keys=found.keys, mode=found.mode):
                copy = keyfiles.session_cloud_keys(self.file, found)
                self.assertEqual((copy.filename, copy.target), ("cloud-keys", keyfiles.CLOUD_KEYS_MOUNT_TARGET))
                self.assertEqual(list(copy.names), names)
                self.assertNotIn(DUMMY, repr(copy))
        (line,) = keyfiles.session_cloud_keys(self.file, policy("a.example", keys=("ANTHROPIC_API_KEY",))).lines
        self.assertEqual((line.number, line.value), (2, DUMMY))
        # The entrypoint's line rules, and a Git token line, refuse the
        # start naming the line, never the value.
        for text, message in (
            (f"OPENAI_API_KEY={DUMMY}\r\n", "the cloud keys file line 1 has a carriage return"),
            (
                f"# x\nGIT_TOKEN_GITHUB_COM={DUMMY}\n",
                "the cloud keys file line 2 sets GIT_TOKEN_GITHUB_COM; a Git token",
            ),
            (f"export OPENAI_API_KEY={DUMMY}\n", "the cloud keys file line 1 is not NAME=value"),
        ):
            with self.subTest(text=text):
                self.write(text)
                with self.assertRaisesRegex(TokenCrateError, message) as raised:
                    keyfiles.session_cloud_keys(self.file, Policy("report"))
                self.assertNotIn(DUMMY, str(raised.exception))
        # A copy without a line is still written: the entrypoint of a
        # --cloud start needs it mounted.
        private = self.tmp / "agent-x.private"
        keyfiles.write_copies(private, (keyfiles.SessionKeys("cloud-keys", keyfiles.CLOUD_KEYS_MOUNT_TARGET, ()),))
        self.assertEqual((private / "cloud-keys").read_text(), "")

    def test_a_line_object_never_shows_its_value(self) -> None:
        (line,) = keyfiles.read_lines(self.write(f"GIT_TOKEN_GITHUB_COM={DUMMY}\n"), "the file")
        copy = keyfiles.SessionKeys("git-tokens", keyfiles.GIT_TOKENS_MOUNT_TARGET, (line,))
        for shown in (repr(line), str(line), repr(copy), str(copy)):
            self.assertNotIn(DUMMY, shown)
        self.assertEqual(copy.names, ("GIT_TOKEN_GITHUB_COM",))

    def test_a_host_maps_to_one_variable(self) -> None:
        for host, name in (
            ("github.com", "GIT_TOKEN_GITHUB_COM"),
            ("gitlab.example-corp.org", "GIT_TOKEN_GITLAB_EXAMPLE_CORP_ORG"),
            ("dev.azure.com", "GIT_TOKEN_DEV_AZURE_COM"),
        ):
            self.assertEqual(keyfiles.git_token_name(host), name)

    def test_the_git_tokens_file_holds_only_token_lines(self) -> None:
        lines = keyfiles.git_tokens(self.write(f"GIT_TOKEN_GITHUB_COM={DUMMY}\nGIT_TOKEN_CODEBERG_ORG='{DUMMY}'\n"))
        self.assertEqual([line.name for line in lines], ["GIT_TOKEN_GITHUB_COM", "GIT_TOKEN_CODEBERG_ORG"])
        for text, message in (
            (f"ANTHROPIC_API_KEY={DUMMY}\n", "line 1 sets ANTHROPIC_API_KEY; it holds only GIT_TOKEN_<HOST> lines"),
            (f"GIT_TOKEN_={DUMMY}\n", "line 1 sets GIT_TOKEN_;"),
            ("# x\nGIT_TOKEN_GITHUB_COM=\n", "line 2 sets GIT_TOKEN_GITHUB_COM to nothing"),
            (f"GIT_TOKEN_A_COM={DUMMY}\n\nGIT_TOKEN_A_COM=other\n", "line 3 sets GIT_TOKEN_A_COM again \\(line 1\\)"),
            (f"HF_TOKEN={DUMMY}\n", "line 1 sets HF_TOKEN"),
        ):
            with self.subTest(text=text):
                with self.assertRaisesRegex(TokenCrateError, message) as raised:
                    keyfiles.git_tokens(self.write(text))
                self.assertNotIn(DUMMY, str(raised.exception))

    def test_a_session_gets_the_lines_of_the_hosts_its_allowlists_admit(self) -> None:
        self.write(
            "".join(
                f"GIT_TOKEN_{name}={DUMMY}-{name}\n"
                for name in ("GITHUB_COM", "GITLAB_COM", "GIT_EXAMPLE_ORG", "EXAMPLE_ORG", "BAD_EXAMPLE_ORG")
            )
        )

        def names(found: Policy) -> list[str]:
            return [line.name for line in keyfiles.session_git_tokens(self.file, found)]

        self.assertEqual(names(policy("github.com", "api.github.com")), ["GIT_TOKEN_GITHUB_COM"])
        # A wildcard admits its name and every name below it; deny wins.
        self.assertEqual(
            names(policy("*.example.org")),
            ["GIT_TOKEN_GIT_EXAMPLE_ORG", "GIT_TOKEN_EXAMPLE_ORG", "GIT_TOKEN_BAD_EXAMPLE_ORG"],
        )
        self.assertEqual(
            names(policy("*.example.org", deny=("bad.example.org",))),
            ["GIT_TOKEN_GIT_EXAMPLE_ORG", "GIT_TOKEN_EXAMPLE_ORG"],
        )
        self.assertEqual(names(policy("pypi.org")), [])
        # Report mode names no host, so nothing is read: a broken file passes.
        self.write("not a line\n")
        self.assertEqual(names(policy(mode="report")), [])
        self.assertEqual(names(policy()), [])
        with self.assertRaisesRegex(TokenCrateError, "line 1 is not NAME=value"):
            names(policy("github.com"))

    def test_a_line_that_stands_for_two_admitted_hosts_is_refused(self) -> None:
        self.write(f"# x\nGIT_TOKEN_A_B_COM={DUMMY}\n")
        self.assertEqual(keyfiles.spellings("GIT_TOKEN_A_B_COM"), ["a.b.com", "a.b-com", "a-b.com"])
        for found in (policy("a-b.com", "a.b.com"), policy("a-b.com", "*.b.com")):
            with self.subTest(hosts=found.hosts):
                with self.assertRaisesRegex(
                    TokenCrateError, "line 2 sets GIT_TOKEN_A_B_COM, which stands for both a.b.com and a-b.com"
                ) as raised:
                    keyfiles.session_git_tokens(self.file, found)
                self.assertNotIn(DUMMY, str(raised.exception))
        # One admitted spelling, or the other denied: the line is kept.
        for found in (policy("a-b.com"), policy("a.b.com"), policy("a-b.com", "*.b.com", deny=("a.b.com",))):
            with self.subTest(hosts=found.hosts, deny=found.deny):
                self.assertEqual(
                    [line.name for line in keyfiles.session_git_tokens(self.file, found)], ["GIT_TOKEN_A_B_COM"]
                )
        long = "GIT_TOKEN_" + "_".join(["A"] * 18)
        with self.assertRaisesRegex(TokenCrateError, f"sets {long}, whose host has more than 16"):
            keyfiles.spellings(long)

    def test_the_copy_is_private_holds_its_lines_and_is_replaced(self) -> None:
        self.write(f"GIT_TOKEN_GITHUB_COM='{DUMMY}'\nGIT_TOKEN_GITLAB_COM={DUMMY}\n")
        lines = keyfiles.session_git_tokens(self.file, policy("github.com"))
        session_dir = self.tmp / "sessions" / "agent-x"
        session_dir.mkdir(parents=True)
        private = keyfiles.private_directory(session_dir)
        self.assertEqual(private, self.tmp / "sessions" / "agent-x.private")
        (private / "stale").mkdir(parents=True)
        copy = keyfiles.SessionKeys("git-tokens", keyfiles.GIT_TOKENS_MOUNT_TARGET, lines)
        keyfiles.write_copies(private, (copy,))
        self.assertEqual(sorted(path.name for path in private.iterdir()), ["git-tokens"])
        self.assertEqual((private / "git-tokens").read_text(), f"GIT_TOKEN_GITHUB_COM={DUMMY}\n")
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((private / "git-tokens").stat().st_mode), 0o600)
        self.assertEqual(
            keyfiles.mount_arguments(private, (copy,)),
            ("-v", f"{private}/git-tokens:{keyfiles.GIT_TOKENS_MOUNT_TARGET}:ro"),
        )
        keyfiles.write_copies(private, ())
        self.assertFalse(private.exists())
        self.assertEqual(keyfiles.mount_arguments(private, ()), ())


if __name__ == "__main__":
    unittest.main()
