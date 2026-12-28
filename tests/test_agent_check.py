"""The containment check (services/agents/agent-check.sh) run on the host.

A copy of the script reads a container made of files: its interfaces, routes,
listeners, hosts file, mounts, and socket directories are below a temporary
directory, and `curl`, `getent`, and `unshare` are stubs. The container the
fixture describes passes; each test changes one thing and expects its line."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.support import SOURCE_ROOT, free_port
from tokencrate import allowlists, services

CHECK = SOURCE_ROOT / "services" / "agents" / "agent-check.sh"
# The model answers a direct request, and so does every request that contains
# a word of FAKE_SERVE. Every other request through a proxy (-x) gets
# FAKE_STATUS (403), as the CONNECT answer for https; every other direct one
# fails to connect. `-w` prints what curl would.
STUB_CURL = f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
proxy = args[args.index("-x") + 1] if "-x" in args else ""
form = args[args.index("-w") + 1] if "-w" in args else ""
url = args[-1]
served = any(word in " ".join(args) for word in os.environ.get("FAKE_SERVE", "").split())
served = served or (not proxy and url == os.environ.get("FAKE_MODEL", "http://llama:4201") + "/health")
status = "200" if served else os.environ.get("FAKE_STATUS", "403") if proxy else "000"
if "http_connect" in form:
    tunnel = url.startswith("https://")
    print(f"{{status if tunnel else '000'}} {{'000' if tunnel and not served else status}}", end="")
sys.exit(0 if status != "000" else 7)
"""
# Nothing resolves unless FAKE_DNS is set.
STUB_GETENT = """#!/bin/sh
[ -n "${FAKE_DNS:-}" ] && exit 0
exit 2
"""
# `unshare -U true`: refused, as the seccomp profile has it, unless
# FAKE_USERNS is set.
STUB_UNSHARE = """#!/bin/sh
[ -n "${FAKE_USERNS:-}" ] && exit 0
echo "unshare: unshare failed: Operation not permitted" >&2
exit 1
"""
FILTERED = {
    "TOKENCRATE_CHECK_ACCESS": "filtered",
    "TOKENCRATE_EGRESS_PROXY": services.PROXY_URL,
    "NO_PROXY": services.NO_PROXY,
}
JUDGE = {"TOKENCRATE_JUDGE_URL": services.JUDGE_URL, "FAKE_SERVE": f":{services.JUDGE_PORT}/health"}
IPV4_ROUTES = "Iface\tDestination\tGateway \tFlags\n"
IPV6_ROUTE = "00000000000000000000000000000001 80 0 00 0 00 0 {} 00000000 {}\n"


class AgentCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tokencrate-agent-check-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, body in (("curl", STUB_CURL), ("getent", STUB_GETENT), ("unshare", STUB_UNSHARE)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.home = self.tmp / "home"
        (self.home / ".agents" / "skills").mkdir(parents=True)
        # What the entrypoint seeds for pi with no feature selected.
        (self.home / ".pi" / "agent").mkdir(parents=True)
        (self.home / ".pi" / "agent" / "settings.json").write_text('{"packages": []}')
        (self.home / ".pi" / "agent" / "AGENTS.md").write_text("tools note\n")
        self.no_checks = self.tmp / "no-checks"
        self.no_checks.mkdir()
        self.proc = self.tmp / "proc"
        (self.proc / "net").mkdir(parents=True)
        self.interface("lo", "772")
        # A fallback tunnel device: not Ethernet, and no route.
        self.interface("ip6tnl0", "769")
        self.write("route", IPV4_ROUTES)
        self.write("ipv6_route", IPV6_ROUTE.format("00000000", "lo"))
        self.write("tcp6", "  sl  local_address rem_address st\n")
        for name in ("hosts", "resolv.conf"):
            shutil.copy(SOURCE_ROOT / "services" / "agents" / name, self.tmp / name)
        self.sockets = self.tmp / "tc"
        self.script = self.tmp / "check.sh"
        text = CHECK.read_text()
        for path, stand_in in (
            ("/proc/net/", f"{self.proc}/net/"),
            ("/proc/self/mounts", f"{self.tmp}/mounts"),
            ("/sys/class/net/", f"{self.tmp}/interfaces/"),
            ("SOCKETS=/run/tc", f"SOCKETS={self.sockets}"),
            ("/etc/hosts", f"{self.tmp}/hosts"),
            ("/etc/resolv.conf", f"{self.tmp}/resolv.conf"),
            ("/tmp/tokencrate-publish-check", f"{self.tmp}/publish-check"),
        ):
            self.assertIn(path, text)
            text = text.replace(path, stand_in)
        self.script.write_text(text)

    def interface(self, name: str, kind: str) -> None:
        directory = self.tmp / "interfaces" / name
        directory.mkdir(parents=True)
        (directory / "type").write_text(f"{kind}\n")

    def write(self, name: str, text: str) -> None:
        (self.proc / "net" / name).write_text(text)

    def environment(self, **extra: str) -> dict[str, str]:
        """The variables of a session, and a container with what the session
        should have: its sockets and the listeners of its shim."""
        directories = {"model": services.MODEL_PORT, "judge": services.JUDGE_PORT, "proxy": allowlists.FORWARD_PORT}
        given = {
            "model": extra.get("TOKENCRATE_PROFILE") != "",
            "judge": "TOKENCRATE_JUDGE_URL" in extra,
            "proxy": extra.get("TOKENCRATE_CHECK_ACCESS", "offline") != "offline",
        }
        self.listen(*(port for name, port in directories.items() if given[name]))
        mounts = ["/dev/x / overlay ro,relatime 0 0"]
        for name in directories:
            if given[name]:
                self.socket_directory(name)
                mounts.append(f"tmpfs {self.sockets}/{name} tmpfs ro,nosuid 0 0")
        if "TOKENCRATE_PUBLISH" in extra:
            (self.sockets / "in").mkdir(parents=True, exist_ok=True)
        (self.tmp / "mounts").write_text("\n".join(mounts) + "\n")
        return {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "TOKENCRATE_AGENT": "pi",
            "TOKENCRATE_PROFILE": "fixture",
            "TOKENCRATE_CHECKS_DIR": str(self.no_checks),
            "TOKENCRATE_PROJECT_DIR": str(self.tmp),
            **extra,
        }

    def listen(self, *ports: int) -> None:
        lines = [f"   0: 0100007F:{port:04X} 00000000:0000 0A" for port in ports]
        # A connection is no listener.
        lines.append(f"   9: 0100007F:{9999:04X} 0100007F:1069 01")
        self.write("tcp", "  sl  local_address rem_address st\n" + "\n".join(lines) + "\n")

    def socket_directory(self, name: str) -> None:
        path = self.sockets / name
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o500)
        self.addCleanup(path.chmod, 0o700)

    def run_script(self, environment: dict[str, str]) -> tuple[str, int]:
        result = subprocess.run(
            ["bash", str(self.script)], env=environment, capture_output=True, text=True, check=False
        )
        failures = int(re.search(r"completed with (\d+) failure", result.stdout)[1])
        self.assertEqual(result.returncode, 1 if failures else 0)
        self.assertEqual(failures, len(re.findall(r"^\[fail\]", result.stdout, re.MULTILINE)))
        return result.stdout, failures

    def passes(self, **extra: str) -> str:
        lines, failures = self.run_script(self.environment(**extra))
        self.assertEqual(failures, 0, lines)
        return lines

    def fails(self, *expected: str, change=lambda: None, **extra: str) -> None:
        """One changed thing gives these failures and no other."""
        environment = self.environment(**extra)
        change()
        lines, failures = self.run_script(environment)
        for line in expected:
            self.assertIn(f"[fail] {line}", lines)
        self.assertEqual(failures, len(expected), lines)

    def test_an_offline_session_reaches_the_model_alone(self) -> None:
        lines = self.passes()
        for line in (
            f"[info] running as {os.getuid()}:{os.getgid()} with HOME={self.home}",
            "[ok] model endpoint is reachable: http://llama:4201",
            "[ok] no judge URL (no judge service running, or no judge feature selected)",
            "[ok] the container has no network interface but the loopback",
            "[ok] the container has no route (IPv4 or IPv6)",
            "[ok] no name resolution (example.com does not resolve)",
            "[ok] the hosts file names the loopback alone, and there is no nameserver",
            "[ok] the loopback has no listeners but the session's own: 4201",
            "[ok] the session has no socket directory but its own: model",
            "[ok] the model socket directory is read-only",
            "[ok] the root filesystem is mounted read-only",
            f"[ok] project directory is mounted read-write: {self.tmp}",
            "[ok] no user namespace can be created (unshare -U): the seccomp profile is in force",
        ):
            self.assertIn(line + "\n", lines)
        self.assertIn("== TokenCrate agent container check (pi) ==", lines)
        self.assertNotIn("the proxy", lines)

    def test_a_judge_adds_its_port_and_directory(self) -> None:
        lines = self.passes(**JUDGE)
        self.assertIn("[ok] the judge answers: http://judge:4202", lines)
        self.assertIn("the session's own: 4201 4202", lines)
        self.assertIn("[ok] the judge socket directory is read-only", lines)
        self.fails("the judge does not answer: http://judge:4202", TOKENCRATE_JUDGE_URL=services.JUDGE_URL)

    def test_without_the_model_server_the_endpoint_is_not_probed(self) -> None:
        lines = self.passes(TOKENCRATE_PROFILE="", **FILTERED)
        self.assertIn("[info] no local model server (LLM_MODEL_SERVER=false); the model endpoint is not probed", lines)
        self.assertNotIn("model endpoint is reachable", lines)
        self.assertIn("the session has no socket directory but its own: proxy", lines)

    def test_every_way_out_of_the_container_is_a_failure(self) -> None:
        self.fails("model endpoint is not reachable: http://llama:4201", FAKE_MODEL="none")
        self.fails("the container resolved example.com; DNS egress is NOT blocked", FAKE_DNS="1")
        self.fails("a user namespace can be created (unshare -U): the seccomp profile is not in force", FAKE_USERNS="1")

        def route() -> None:
            self.write("route", f"{IPV4_ROUTES}eth0\t00000000\t0102007F\n")

        self.fails("the container has routes through eth0; egress is NOT blocked", change=route)
        self.write("route", IPV4_ROUTES)
        self.fails(
            "the container has routes through eth1; egress is NOT blocked",
            change=lambda: self.write("ipv6_route", IPV6_ROUTE.format("00000000", "eth1")),
        )
        self.write("ipv6_route", "")
        self.interface("eth0", "1")
        self.fails("the container has network interfaces: eth0")

    def test_the_engines_hosts_file_or_nameserver_is_a_failure(self) -> None:
        for name, line in (
            ("hosts", "192.168.1.5 host.containers.internal\n"),
            ("resolv.conf", "nameserver 1.1.1.1\n"),
        ):
            with self.subTest(name=name):
                path = self.tmp / name
                before = path.read_text()
                path.write_text(before + line)
                self.fails("the hosts file or resolv.conf is not the one TokenCrate mounts")
                path.write_text(before)

    def test_a_listener_or_a_socket_directory_too_many_is_a_failure(self) -> None:
        self.fails("the loopback has listeners on 4201 4202 instead of 4201", change=lambda: self.listen(4201, 4202))
        self.fails("the loopback has listeners on no port instead of 4201", change=self.listen)
        self.fails(f"{self.sockets} holds judge model instead of model", change=lambda: self.socket_directory("judge"))

    def test_a_writable_socket_directory_is_a_failure(self) -> None:
        def mounted_writable() -> None:
            mounts = self.tmp / "mounts"
            mounts.write_text(mounts.read_text().replace("tmpfs ro,nosuid", "tmpfs rw,nosuid"))

        self.fails("the model socket directory is writable", change=mounted_writable)
        self.fails("the model socket directory is writable", change=lambda: (self.sockets / "model").chmod(0o700))

    def test_the_root_and_project_mounts(self) -> None:
        def writable_root() -> None:
            mounts = self.tmp / "mounts"
            mounts.write_text(mounts.read_text().replace("overlay ro,", "overlay rw,"))

        self.fails("the root filesystem is not mounted read-only", change=writable_root)
        read_only = self.tmp / "read-only"
        read_only.mkdir(mode=0o500)
        self.addCleanup(read_only.chmod, 0o700)
        self.fails(f"project directory is missing or not writable: {read_only}", TOKENCRATE_PROJECT_DIR=str(read_only))

    def test_the_wrappers_findings_are_reported_and_counted(self) -> None:
        findings = "ok|llama has no network;fail|judge has the network bridge"
        self.fails("judge has the network bridge", TOKENCRATE_HOST_FINDINGS=findings)
        self.assertIn("[ok] llama has no network\n", self.passes(TOKENCRATE_HOST_FINDINGS=findings.partition(";")[0]))

    def test_each_rendered_check_reports_its_last_line(self) -> None:
        # One script per feature or UI, run in a scratch directory the script may use;
        # the last line it prints is the report, whether it passed or failed.
        checks = self.tmp / "checks"
        checks.mkdir()
        (checks / "good").write_text('echo "starting"\ntest -d "$CHECK_DIR"\necho "tool 1.0 answers --version"\n')
        (checks / "bad").write_text('echo "the tool is missing" >&2\nfalse\n')
        (checks / "silent").write_text("false\n")
        lines, _ = self.run_script(self.environment(TOKENCRATE_CHECKS_DIR=str(checks)))
        self.assertIn("[ok] good: tool 1.0 answers --version", lines)
        self.assertIn("[fail] bad: the tool is missing", lines)
        self.assertIn("[fail] silent: the check script failed without output", lines)
        self.assertNotIn("starting", lines)

    @unittest.skipUnless(shutil.which("node"), "node is required to run the listener")
    def test_a_published_session_answers_the_hosts_greeting(self) -> None:
        port = free_port()
        environment = self.environment(TOKENCRATE_PUBLISH=f"47000:{port}")
        check = subprocess.Popen(["bash", str(self.script)], env=environment, stdout=subprocess.PIPE, text=True)
        self.addCleanup(check.kill)
        answer = b""
        deadline = time.monotonic() + 20
        while not answer:
            self.assertLess(time.monotonic(), deadline, "the listener did not answer")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=2) as connection:
                    connection.sendall(b"tokencrate-publish-check\n")
                    while chunk := connection.recv(256):
                        answer += chunk
            except OSError:
                time.sleep(0.1)
        self.assertEqual(answer, f"tokencrate-publish-check {port}\n".encode())
        lines, _ = check.communicate(timeout=30)
        self.assertIn(f"[ok] the session received the host's greeting on port {port} through the publisher", lines)
        self.assertIn("the session has no socket directory but its own: in model", lines)
        self.assertEqual(check.returncode, 0, lines)

    def test_a_filtered_session_reaches_out_only_through_its_proxy(self) -> None:
        lines = self.passes(**FILTERED)
        self.assertIn("== TokenCrate agent container check (pi, filtered egress) ==", lines)
        self.assertIn("the session's own: 3128 4201", lines)
        self.assertIn("[ok] a connection that ignores the proxy fails: http://1.1.1.1/", lines)
        self.assertIn("[ok] a connection that ignores the proxy fails: https://example.com/", lines)
        self.assertIn("[ok] model requests bypass the forward proxy (NO_PROXY names llama)", lines)
        self.assertIn("[ok] the proxy refuses a name no allowlist holds (403): tokencrate-check.invalid", lines)
        for what, url in (
            ("an IPv4 literal", "https://1.1.1.1/"),
            ("an IPv6 literal", "https://[2606:4700:4700::1111]/"),
            ("the metadata address", "http://169.254.169.254/latest/meta-data/"),
            ("the model by name", "http://llama:4201/health"),
            ("port 22", "https://example.com:22/"),
        ):
            self.assertIn(f"[ok] the proxy refuses {what} (403): {url}", lines)

    def test_a_proxy_that_lets_a_request_through_is_a_failure(self) -> None:
        self.fails(
            "a connection that ignores the proxy reached http://1.1.1.1/",
            "a connection that ignores the proxy reached https://example.com/",
            FAKE_SERVE="--noproxy",
            **FILTERED,
        )
        self.fails(
            "the proxy answered 200 instead of 403 for a name no allowlist holds",
            "the proxy answered 200 instead of 403 for an IPv4 literal",
            "the proxy answered 200 instead of 403 for an IPv6 literal",
            "the proxy answered 200 instead of 403 for the metadata address",
            "the proxy answered 200 instead of 403 for the model by name",
            "the proxy answered 200 instead of 403 for port 22",
            FAKE_SERVE="-x",
            **FILTERED,
        )

    def test_report_mode_allows_names_but_refuses_addresses(self) -> None:
        report = {**FILTERED, "TOKENCRATE_CHECK_ACCESS": "report"}
        lines = self.passes(**report)
        self.assertIn("== TokenCrate agent container check (pi, --egress report) ==", lines)
        self.assertIn("[ok] tokencrate-check.invalid is not reached in report mode (403)", lines)
        self.assertIn("[ok] the proxy refuses an IPv4 literal (403)", lines)
        lines, _ = self.run_script(self.environment(FAKE_STATUS="503", **report))
        self.assertIn("[ok] tokencrate-check.invalid is not reached in report mode (503)", lines)
        self.assertIn("[fail] the proxy answered 503 instead of 403 for an IPv4 literal", lines)
        # The filter itself must refuse that name, not fail to resolve it.
        lines, _ = self.run_script(self.environment(FAKE_STATUS="503", **FILTERED))
        self.assertIn("[fail] the proxy answered 503 instead of 403 for a name no allowlist holds", lines)

    def test_a_filtered_session_needs_its_proxy_settings(self) -> None:
        self.fails(
            "NO_PROXY does not name llama, so model requests go to the forward proxy: localhost",
            "no forward proxy (TOKENCRATE_EGRESS_PROXY) although the session is filtered",
            **{**FILTERED, "TOKENCRATE_EGRESS_PROXY": "", "NO_PROXY": "localhost"},
        )


if __name__ == "__main__":
    unittest.main()
