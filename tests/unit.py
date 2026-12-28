"""The unit tests, side by side: every test of tests/test_*.py, a few tests
of one class per process, at most JOBS processes at a time. Some of them
fail in one process that runs them all.

    python3 -m tests.unit [JOBS]        JOBS defaults to the processors

Each group runs in a fork of this process, which has imported every test
module and run none, so no group sees another's environment, working
directory, or patched modules. A group that prints more than its result is
shown as it ends; the failed groups are shown whole at the end, above the
one summary line, which has unittest's wording. SIGTERM and Ctrl-C stop the
run and show the failed groups and what was running. The exit status is 0
only when every discovered test ran and none failed."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The most tests of a class in one process: few, since the slowest class
# takes longer than all the others need side by side.
GROUP = 4
STOPS = (signal.SIGINT, signal.SIGTERM)


def cases(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    found: list[unittest.TestCase] = []
    for item in suite:
        found += cases(item) if isinstance(item, unittest.TestSuite) else [item]
    return found


def groups(tests: list[unittest.TestCase]) -> list[list[unittest.TestCase]]:
    """The tests of each class in groups of at most GROUP, the largest class
    first: a slow test that starts last runs on alone."""
    by_class: dict[type, list[unittest.TestCase]] = {}
    for test in tests:
        by_class.setdefault(type(test), []).append(test)
    classes = sorted(by_class.values(), key=len, reverse=True)
    return [members[first : first + GROUP] for members in classes for first in range(0, len(members), GROUP)]


def run_group(tests: list[unittest.TestCase], report: Path) -> None:
    """In the child: run the tests and leave the result in `report`."""
    expected = [test.id() for test in tests]
    stream = io.StringIO()
    warnings = None if sys.warnoptions else "default"
    ran: list[str] = []

    class Result(unittest.TextTestResult):
        def startTest(self, test: unittest.TestCase) -> None:
            ran.append(test.id())
            super().startTest(test)

    runner = unittest.TextTestRunner(stream=stream, resultclass=Result, warnings=warnings)
    result = runner.run(unittest.TestSuite(tests))
    counts = {
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "expected failures": len(result.expectedFailures),
        "unexpected successes": len(result.unexpectedSuccesses),
    }
    ok, text = result.wasSuccessful(), stream.getvalue()
    # Only a skip in setUpClass or setUpModule, which no test's id names, excuses tests that did not run.
    skipped = not ran and any(test.id() not in expected for test, _ in result.skipped)
    if ok and ran != expected and not skipped:
        ok, text = False, f"{text}did not run: {', '.join(name for name in expected if name not in ran)}\n"
    document = {"ok": ok, "ran": len(ran), "counts": counts, "text": text}
    document["skips"] = [f"{test.id()}: {reason}" for test, reason in result.skipped]
    report.write_text(json.dumps(document), encoding="utf-8")


def start(tests: list[unittest.TestCase], base: Path) -> int:
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid:
        return pid
    status = 1
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, STOPS)
        # Descriptors, not sys.stderr: a test's subprocesses write there too.
        output = os.open(base.with_suffix(".out"), os.O_WRONLY | os.O_CREAT, 0o600)
        os.dup2(output, 1)
        os.dup2(output, 2)
        run_group(tests, base.with_suffix(".json"))
        status = 0
    except BaseException:
        traceback.print_exc()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(status)


def printed(base: Path) -> str:
    output = base.with_suffix(".out")
    return output.read_text(encoding="utf-8", errors="replace") if output.exists() else ""


def listed(tests: list[unittest.TestCase]) -> str:
    return "".join(f"  {test.id()}\n" for test in tests)


def run(discovered: list[unittest.TestCase], jobs: int) -> int:
    """Run the tests and print the result; the exit status."""
    began = time.monotonic()
    waiting = list(enumerate(groups(discovered)))[::-1]
    running: dict[int, tuple[Path, list[unittest.TestCase]]] = {}
    totals: dict[str, int] = {}
    failed: list[str] = []
    ran = 0
    scratch = tempfile.mkdtemp(prefix="tokencrate-unit-")
    runner = os.getpid()

    def stop(*_: object) -> None:
        # A test process inherits the handler and has nothing to show.
        (sys.exit if os.getpid() == runner else os._exit)(128 + signal.SIGTERM)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        while waiting or running:
            while waiting and len(running) < jobs:
                number, tests = waiting.pop()
                base = Path(scratch) / str(number)
                # A stop during the fork would be lost in an at-fork callback of
                # a library, and one right after it would leave the process
                # running and out of the report.
                signal.pthread_sigmask(signal.SIG_BLOCK, STOPS)
                running[start(tests, base)] = (base, tests)
                signal.pthread_sigmask(signal.SIG_UNBLOCK, STOPS)
            pid, status = os.wait()
            base, tests = running.pop(pid)
            name = f"{type(tests[0]).__module__}.{type(tests[0]).__qualname__}"
            output = printed(base)
            report = base.with_suffix(".json")
            if status or not report.exists():
                code = os.waitstatus_to_exitcode(status)
                failed.append(f"{name}: no result, status {code}, from:\n{listed(tests)}{output}")
                continue
            document = json.loads(report.read_text(encoding="utf-8"))
            ran += document["ran"]
            for kind, count in document["counts"].items():
                totals[kind] = totals.get(kind, 0) + count
            for skip in document["skips"]:
                print(f"skipped {skip}", flush=True)
            if not document["ok"]:
                failed.append(f"{name}:\n{output}{document['text']}")
            elif output:
                print(f"{name} printed:\n{output}", end="", flush=True)
        if not discovered:
            failed.append("no tests were discovered\n")
    except BaseException:
        for pid, (base, tests) in running.items():
            failed.append(f"interrupted while these ran:\n{listed(tests)}{printed(base)}")
            # One that has ended already waits to be reaped, so its pid is still its own.
            with contextlib.suppress(ProcessLookupError, ChildProcessError):
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
        raise
    finally:
        signal.signal(signal.SIGTERM, previous)
        shutil.rmtree(scratch, ignore_errors=True)
        for text in failed:
            print(f"{'=' * 70}\n{text}", flush=True)
    print(f"{'-' * 70}\nRan {ran} tests in {time.monotonic() - began:.3f}s\n")
    detail = ", ".join(f"{kind}={count}" for kind, count in totals.items() if count)
    print(("FAILED" if failed else "OK") + (f" ({detail})" if detail else ""))
    return 1 if failed else 0


def main() -> int:
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), "test_*.py", str(ROOT))
    return run(cases(suite), int(sys.argv[1]) if len(sys.argv) > 1 else len(os.sched_getaffinity(0)))


if __name__ == "__main__":
    sys.exit(main())
