"""The parallel runner of the unit tests (tests/unit.py) on planted tests:
nothing a test process does lets a failure pass or hides another."""

from __future__ import annotations

import contextlib
import io
import os
import signal
import time
import unittest
from unittest import mock

from tests import unit


class RunnerTests(unittest.TestCase):
    def outcome(self, *classes: type[unittest.TestCase]) -> tuple[int, str]:
        load = unittest.defaultTestLoader.loadTestsFromTestCase
        with contextlib.redirect_stdout(io.StringIO()) as output:
            status = unit.run(unit.cases(unittest.TestSuite(map(load, classes))), jobs=2)
        return status, output.getvalue()

    def test_every_failure_is_shown_whole_below_what_passed(self) -> None:
        class Passes(unittest.TestCase):
            def test_prints(self) -> None:
                os.write(1, b"a line of a passing test\n")

        class Fails(unittest.TestCase):
            def test_fails(self) -> None:
                os.write(2, b"a line of a failing test\n")
                self.fail("planted failure")

        class Dies(unittest.TestCase):
            def test_dies(self) -> None:
                os.kill(os.getpid(), signal.SIGKILL)

        class Exits(unittest.TestCase):
            def test_exits_as_if_it_had_passed(self) -> None:
                os._exit(0)

        status, output = self.outcome(Dies, Exits, Fails, Passes)
        self.assertEqual(status, 1)
        passed, failed = output.split("=" * 70, 1)
        self.assertIn("a line of a passing test", passed)
        for text in ("a line of a failing test", "AssertionError: planted failure"):
            self.assertIn(text, failed)
        self.assertRegex(failed, r"Dies: no result, status -9, from:\n.*Dies\.test_dies\n")
        self.assertRegex(failed, r"Exits: no result, status 0, from:\n.*\.test_exits_as_if_it_had_passed\n")
        self.assertTrue(output.endswith("\nFAILED (failures=1)\n"), output)

    def test_a_skip_passes_and_is_counted_in_the_last_line(self) -> None:
        class Skips(unittest.TestCase):
            def test_skips(self) -> None:
                self.skipTest("planted skip")

        status, output = self.outcome(Skips)
        self.assertEqual(status, 0)
        self.assertRegex(output, r"skipped .*Skips.test_skips: planted skip\n")
        self.assertTrue(output.endswith("\nOK (skipped=1)\n"), output)

    def test_a_test_that_did_not_run_fails_whatever_else_skips(self) -> None:
        class Stops(unittest.TestCase):
            def run(self, result: unittest.TestResult | None = None) -> None:
                super().run(result)
                result.stop()

            def test_a(self) -> None:
                self.skipTest("planted skip")

            def test_b(self) -> None:
                pass

        class SkipsWhole(unittest.TestCase):
            @classmethod
            def setUpClass(cls) -> None:
                raise unittest.SkipTest("planted skip")

            def test_skips(self) -> None:
                pass

        self.assertEqual(self.outcome(SkipsWhole)[0], 0)
        status, output = self.outcome(SkipsWhole, Stops)
        self.assertEqual(status, 1)
        self.assertRegex(output, r"did not run: \S*Stops\.test_b\n")
        self.assertEqual(self.outcome()[0], 1)

    def test_an_interrupted_run_shows_what_failed_and_what_was_running(self) -> None:
        class Fails(unittest.TestCase):
            def test_fails(self) -> None:
                self.fail("planted failure")

        class Hangs(unittest.TestCase):
            def test_hangs(self) -> None:
                os.write(1, b"a line before it hangs\n")
                os.kill(os.getppid(), signal.SIGTERM)
                time.sleep(60)

        fork = os.fork

        def slow_fork() -> int:
            """The stop comes before the runner knows the process."""
            pid = fork()
            if pid:
                time.sleep(0.5)
            return pid

        load = unittest.defaultTestLoader.loadTestsFromTestCase
        for forks in (fork, slow_fork):
            with (
                self.subTest(forks=forks.__name__),
                mock.patch.object(os, "fork", forks),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                with self.assertRaises(SystemExit) as stopped:
                    unit.run(unit.cases(unittest.TestSuite(map(load, (Fails, Hangs)))), jobs=1)
                self.assertEqual(stopped.exception.code, 143)
                self.assertIn("AssertionError: planted failure", output.getvalue())
                self.assertRegex(
                    output.getvalue(), r"interrupted while these ran:\n.*Hangs\.test_hangs\na line before it hangs\n"
                )

    def test_every_test_of_a_class_runs_once_in_groups_that_share_no_state(self) -> None:
        seen: list[str] = []

        def test(self: unittest.TestCase) -> None:
            seen.append(self.id())
            self.assertLessEqual(len(seen), unit.GROUP)

        many = type("Many", (unittest.TestCase,), {f"test_{number}": test for number in range(3 * unit.GROUP + 1)})
        status, output = self.outcome(many)
        self.assertEqual(status, 0, output)
        self.assertIn(f"Ran {3 * unit.GROUP + 1} tests in ", output)
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
