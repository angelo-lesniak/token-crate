"""The containment check (services/agents/agent-check.sh) run on the host
with stub commands on PATH, so every branch of the gateway probe and every
placement's proxy, relay, and peer probes runs without an engine. The
route probes read the host's own tables (a default route through a
gateway) and the interface count is the host's; the test asserts the
lines it drives."""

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

CHECK = SOURCE_ROOT / "services" / "agents" / "agent-check.sh"
# `timeout 3 bash -c "exec 3<>/dev/tcp/<peer>/<port>"`: the stub answers as
# the real attempt would: open for a target that contains a word of
# FAKE_OPEN, refused for one of FAKE_REFUSED, else from FAKE_GATEWAY.
STUB_TIMEOUT = """#!/bin/sh
for word in ${FAKE_OPEN:-}; do case "$*" in *"$word"*) exit 0 ;; esac; done
for word in ${FAKE_REFUSED:-}; do
  case "$*" in *"$word"*) echo "bash: connect: Connection refused" >&2; exit 1 ;; esac
done
case "${FAKE_GATEWAY:-silent}" in
  refused) echo "bash: connect: Connection refused" >&2; exit 1 ;;
  open) exit 0 ;;
  *) exit 124 ;;
esac
"""
# The model answers a direct request; so does every request that contains a
# word of FAKE_SERVE, with example.com's page, or of FAKE_PEER, with a model
# service's. Every other request through a proxy (-x) gets FAKE_STATUS
# (403), as the CONNECT answer for https, and a request with its own target
# (a urn: request) FAKE_URN_STATUS (403), or 400 as Squid's parser answers
# a namespace ID that is not letters, digits, and hyphens; every other
# direct request fails to connect. `-w` prints what curl would.
STUB_CURL = f"""#!{sys.executable}
import os, re, sys
args = sys.argv[1:]
proxy = args[args.index("-x") + 1] if "-x" in args else ""
form = args[args.index("-w") + 1] if "-w" in args else ""
url = args[-1]
served = any(word in " ".join(args) for word in os.environ.get("FAKE_SERVE", "").split())
peer = any(word in " ".join(args) for word in os.environ.get("FAKE_PEER", "").split())
served = served or peer or (not proxy and url == "http://llama:8080/health")
status = "200" if served else os.environ.get("FAKE_STATUS", "403") if proxy else "000"
if "--request-target" in args:
    target = args[args.index("--request-target") + 1]
    valid = re.fullmatch(r"urn:[A-Za-z0-9][A-Za-z0-9-]{{0,30}}[A-Za-z0-9]:.*", target)
    status = os.environ.get("FAKE_URN_STATUS", "403") if valid else "400"
if not form and served:
    print("<title>llama.cpp</title>" if peer else "<h1>Example Domain</h1>")
elif "http_connect" in form:
    tunnel = url.startswith("https://")
    print(f"{{status if tunnel else '000'}} {{'000' if tunnel and not served else status}}", end="")
elif form:
    print(status, end="")
sys.exit(0 if status != "000" else 7)
"""
# What the session's resolver answers: example.com and a UI name with
# FAKE_DNS, and the hosts entries of llama and hindsight when set.
STUB_GETENT = """#!/bin/sh
case "$*" in
  *example.com*|*tokencrate-ui-x*) [ -n "$FAKE_DNS" ] && exit 0 ;;
  "hosts llama") [ -n "$FAKE_LLAMA" ] && echo "$FAKE_LLAMA      llama" && exit 0 ;;
  "hosts hindsight") [ -n "$FAKE_HINDSIGHT" ] && echo "$FAKE_HINDSIGHT  hindsight" && exit 0 ;;
esac
exit 2
"""
# `unshare -U true`: refused, as the seccomp profile has it, unless
# FAKE_USERNS is set.
STUB_UNSHARE = """#!/bin/sh
[ -n "${FAKE_USERNS:-}" ] && exit 0
echo "unshare: unshare failed: Operation not permitted" >&2
exit 1
"""
RELAY = "10.89.7.2"
# A session with a route out of its own, as compose/agent-egress.yaml and the wrapper set it up.
EGRESS = {"TOKENCRATE_EGRESS": "1", "TOKENCRATE_CHECK_ACCESS": "all"}
FORWARD = "http://tokencrate-proxy-agent-check-a1:3128"
# A filtered session as compose/agent-filtered.yaml and the wrapper set it up.
FILTERED = {
    "TOKENCRATE_CHECK_ACCESS": "filtered",
    "TOKENCRATE_SESSION_PROXY": RELAY,
    "TOKENCRATE_EGRESS_PROXY": FORWARD,
    "NO_PROXY": "localhost,127.0.0.1,::1,llama,judge,hindsight",
    "FAKE_LLAMA": RELAY,
}


class AgentCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tokencrate-agent-check-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        stubs = (("timeout", STUB_TIMEOUT), ("curl", STUB_CURL), ("getent", STUB_GETENT), ("unshare", STUB_UNSHARE))
        for name, body in stubs:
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

    def run_check(self, **extra: str) -> str:
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "TOKENCRATE_AGENT": "pi",
            "TOKENCRATE_CHECKS_DIR": str(self.no_checks),
            "TOKENCRATE_PROJECT_DIR": str(self.tmp),
            "TOKENCRATE_UI_TARGETS": "agent-ui-custom:8504 10.89.1.20:8504",
        }
        env.update(extra)
        result = subprocess.run(["bash", str(CHECK)], env=env, capture_output=True, text=True, check=False)
        return result.stdout

    def test_the_wrappers_findings_are_reported_and_counted(self) -> None:
        # The model services' own route out is judged outside the container.
        findings = (
            "ok|llama resolves no public name (example.com);"
            "fail|judge: the resolver check did not run (getent exited 126)"
        )
        lines = self.run_check(TOKENCRATE_HOST_FINDINGS=findings)
        self.assertIn("[ok] llama resolves no public name (example.com)\n", lines)
        self.assertIn("[fail] judge: the resolver check did not run (getent exited 126)\n", lines)
        before = self.run_check()
        self.assertNotIn("public name", before)
        count = re.compile(r"completed with (\d+) failure")
        self.assertEqual(int(count.search(lines)[1]), int(count.search(before)[1]) + 1)

    def test_the_gateway_on_docker(self) -> None:
        # No gateway: the isolated network. Any gateway: a failure, answering or not.
        lines = self.run_check(TOKENCRATE_ENGINE="docker", TOKENCRATE_AGENTS_GATEWAY="")
        self.assertIn("[ok] the agents network has no gateway address", lines)
        self.assertIn("[ok] model endpoint is reachable: http://llama:8080", lines)
        self.assertIn("[ok] browser UI agent-ui-custom:8504 is not reachable", lines)
        refused = self.run_check(
            TOKENCRATE_ENGINE="docker", TOKENCRATE_AGENTS_GATEWAY="172.18.0.1", FAKE_GATEWAY="refused"
        )
        self.assertIn("[fail] the bridge gateway 172.18.0.1 answers; host services bound to all interfaces", refused)
        silent = self.run_check(
            TOKENCRATE_ENGINE="docker", TOKENCRATE_AGENTS_GATEWAY="172.18.0.1", FAKE_GATEWAY="silent"
        )
        self.assertIn("[fail] the agents network has a gateway address (172.18.0.1)", silent)

    def test_ui_addresses_are_probed_even_without_dns(self) -> None:
        lines = self.run_check(FAKE_GATEWAY="open")
        self.assertIn("[fail] the container reached browser UI 10.89.1.20:8504", lines)
        self.assertIn("[fail] the container reached browser UI agent-ui-custom:8504", lines)

    def test_egress_inverts_the_route_findings_and_nothing_else(self) -> None:
        # The host has a default route through a gateway, so an egress run
        # accepts the route it asked for and an offline run refuses it. What
        # a session must never reach stays a failure, which is the only
        # reason to run the check with egress.
        lines = self.run_check(**EGRESS, FAKE_GATEWAY="open")
        self.assertIn("== TokenCrate agent container check (pi, --egress all) ==", lines)
        self.assertIn("[ok] the routing table has a default route (expected with --egress all)", lines)
        self.assertIn("[fail] the container reached browser UI 10.89.1.20:8504", lines)
        # An egress session is not on the agents network: the gateway probe
        # does not apply and no "no gateway" line is claimed for it.
        self.assertIn("[info] the session is on the default network, not the agents network", lines)
        self.assertNotIn("no gateway address", lines)
        self.assertNotIn("egress is NOT blocked", lines)
        # Without egress the same run reports the gateway route as the failure.
        plain = self.run_check(FAKE_GATEWAY="open")
        self.assertIn(
            "[fail] the routing table has a default route or a route through a gateway; egress is NOT blocked", plain
        )
        self.assertIn("[ok] no name resolution (example.com does not resolve)", plain)

    def test_an_egress_ui_may_resolve_but_must_never_accept_a_terminal_connection(self) -> None:
        targets = "egress:tokencrate-ui-x:8504 egress:10.89.1.7:8504 10.89.0.5:8504"
        reached = "the container reached browser UI"
        note = "; that UI was started with --egress all or --cloud all"
        egress = self.run_check(**EGRESS, FAKE_GATEWAY="open", FAKE_DNS="1", TOKENCRATE_UI_TARGETS=targets)
        self.assertIn(f"[info] the container resolves tokencrate-ui-x{note}", egress)
        self.assertIn(f"[fail] {reached} tokencrate-ui-x:8504{note}", egress)
        self.assertIn(f"[fail] {reached} 10.89.1.7:8504{note}", egress)
        self.assertIn(f"[fail] {reached} 10.89.0.5:8504", egress)
        self.assertNotIn(f"[info] {reached}", egress)
        closed = self.run_check(**EGRESS, FAKE_DNS="1", TOKENCRATE_UI_TARGETS=targets)
        self.assertIn("[ok] browser UI tokencrate-ui-x:8504 is not reachable", closed)
        offline = self.run_check(FAKE_GATEWAY="open", TOKENCRATE_UI_TARGETS=targets)
        self.assertIn(f"[fail] {reached} tokencrate-ui-x:8504{note}", offline)
        self.assertNotIn(f"[info] {reached}", offline)

    def test_name_resolution_is_a_failure_offline_and_expected_with_egress(self) -> None:
        plain = self.run_check(FAKE_DNS="1")
        self.assertIn("[fail] the container resolved example.com; DNS egress is NOT blocked", plain)
        egress = self.run_check(FAKE_DNS="1", **EGRESS)
        self.assertIn("[ok] example.com resolves (expected with --egress all)", egress)

    def test_an_egress_session_gets_the_judge_by_address_or_not_at_all(self) -> None:
        egress = EGRESS
        self.assertIn("[ok] no judge URL", self.run_check(**egress))
        lines = self.run_check(TOKENCRATE_JUDGE_URL="http://10.89.0.4:8080", **egress)
        self.assertIn("[ok] the judge is given by address: http://10.89.0.4:8080", lines)
        for named in ("http://judge:8080", "http://judge.lan:8080"):
            lines = self.run_check(TOKENCRATE_JUDGE_URL=named, **egress)
            self.assertIn(f"[fail] the judge URL names a host instead of an address: {named}", lines)
        # Offline the name is the judge feature's own check.
        self.assertNotIn("judge", self.run_check(TOKENCRATE_JUDGE_URL="http://judge:8080"))

    def test_the_project_mount_must_be_writable(self) -> None:
        # The identity line proves nothing by itself; the project line
        # proves the read-write mount the agent edits through.
        lines = self.run_check()
        self.assertIn(f"[info] running as {os.getuid()}:{os.getgid()} with HOME={self.home}", lines)
        self.assertIn(f"[ok] project directory is mounted read-write: {self.tmp}", lines)
        read_only = self.tmp / "read-only"
        read_only.mkdir(mode=0o500)
        self.addCleanup(read_only.chmod, 0o700)
        lines = self.run_check(TOKENCRATE_PROJECT_DIR=str(read_only))
        self.assertIn(f"[fail] project directory is missing or not writable: {read_only}", lines)

    def test_the_interface_count_is_reported(self) -> None:
        # The host has whatever it has; the line names the count it judged.
        lines = self.run_check()
        self.assertRegex(lines, r"\[(ok|fail)\] the container has ")

    def test_without_the_model_server_the_endpoint_is_not_probed(self) -> None:
        # Compose sets the profile empty with LLM_MODEL_SERVER=false.
        lines = self.run_check(TOKENCRATE_PROFILE="")
        self.assertIn("[info] no local model server (LLM_MODEL_SERVER=false); the model endpoint is not probed", lines)
        self.assertNotIn("model endpoint is reachable", lines)
        self.assertNotIn("model endpoint is not reachable", lines)
        self.assertIn("[ok] model endpoint is reachable", self.run_check(TOKENCRATE_PROFILE="fixture"))

    def test_the_report_says_when_no_ui_was_running(self) -> None:
        # An empty target list passes the UI probes vacuously; the report
        # must say so instead of reading as a tested boundary.
        lines = self.run_check(TOKENCRATE_UI_TARGETS="")
        self.assertIn("[warn] no browser UI running; UI isolation not tested", lines)
        self.assertNotIn("browser UI", lines.replace("no browser UI running", ""))
        self.assertNotIn("[warn] no browser UI", self.run_check())

    def test_each_rendered_check_reports_its_last_line(self) -> None:
        # One script per feature or UI, run in a scratch directory the script may use;
        # the last line it prints is the report, whether it passed or failed.
        checks = self.tmp / "checks"
        checks.mkdir()
        (checks / "good").write_text('echo "starting"\ntest -d "$CHECK_DIR"\necho "tool 1.0 answers --version"\n')
        (checks / "bad").write_text('echo "the tool is missing" >&2\nfalse\n')
        (checks / "silent").write_text("false\n")
        lines = self.run_check(TOKENCRATE_CHECKS_DIR=str(checks))
        self.assertIn("[ok] good: tool 1.0 answers --version", lines)
        self.assertIn("[fail] bad: the tool is missing", lines)
        self.assertIn("[fail] silent: the check script failed without output", lines)
        self.assertNotIn("starting", lines)
        # The checks prove what a feature does with no route out; an egress
        # run has one and skips them.
        egress = self.run_check(TOKENCRATE_CHECKS_DIR=str(checks), **EGRESS)
        self.assertNotIn("good:", egress)

    def test_no_port_forwarder_may_be_reachable(self) -> None:
        peers = "10.89.4.2:8080 10.89.0.9:8080"
        reached = self.run_check(TOKENCRATE_PUBLISH_PEERS=peers, FAKE_GATEWAY="open")
        self.assertIn("[fail] the container reached port forwarder 10.89.4.2:8080", reached)
        self.assertIn("[fail] the container reached port forwarder 10.89.0.9:8080", reached)
        closed = self.run_check(TOKENCRATE_PUBLISH_PEERS=peers)
        self.assertIn("[ok] port forwarder 10.89.4.2:8080 is not reachable", closed)
        self.assertNotIn("port forwarder", self.run_check())

    @unittest.skipUnless(shutil.which("node"), "node is required to run the listener")
    def test_a_published_session_answers_the_hosts_greeting(self) -> None:
        port = free_port()
        marker = Path(f"/tmp/tokencrate-publish-check-{port}")
        self.addCleanup(marker.unlink, missing_ok=True)
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "TOKENCRATE_AGENT": "pi",
            "TOKENCRATE_CHECKS_DIR": str(self.no_checks),
            "TOKENCRATE_PROJECT_DIR": str(self.tmp),
            "TOKENCRATE_PUBLISH": f"47000:{port}",
        }
        check = subprocess.Popen(["bash", str(CHECK)], env=env, stdout=subprocess.PIPE, text=True)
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
        self.assertIn(f"[ok] the session received the host's greeting on port {port} through the forwarder", lines)

    def test_the_gateway_on_podman(self) -> None:
        lines = self.run_check(
            TOKENCRATE_ENGINE="podman", TOKENCRATE_AGENTS_GATEWAY="10.89.1.1", FAKE_GATEWAY="refused"
        )
        self.assertIn("[ok] the gateway 10.89.1.1 answers from the user's network namespace (rootless Podman)", lines)
        lines = self.run_check(TOKENCRATE_ENGINE="podman", TOKENCRATE_AGENTS_GATEWAY="10.89.1.1")
        self.assertIn("[ok] the gateway 10.89.1.1 does not answer", lines)

    # --- Sessions with a session proxy (TOKENCRATE_SESSION_PROXY) ---------

    def test_a_filtered_session_reaches_out_only_through_its_proxy(self) -> None:
        lines = self.run_check(TOKENCRATE_JUDGE_URL=f"http://{RELAY}:8081", FAKE_SERVE=":8081/health", **FILTERED)
        self.assertIn("== TokenCrate agent container check (pi, filtered egress) ==", lines)
        self.assertIn(f"[ok] the llama name points at the session proxy {RELAY}, which relays to the model", lines)
        self.assertIn("[ok] model endpoint is reachable: http://llama:8080", lines)
        self.assertIn("[ok] a connection that ignores the proxy fails: http://1.1.1.1/", lines)
        self.assertIn("[ok] a connection that ignores the proxy fails: https://example.com/", lines)
        self.assertIn("[ok] model requests bypass the forward proxy (NO_PROXY names llama)", lines)
        self.assertIn("[ok] the proxy refuses a name no allowlist holds (403): tokencrate-check.invalid", lines)
        for what, url in (
            ("an IPv4 literal", "https://1.1.1.1/"),
            ("an IPv6 literal", "https://[2606:4700:4700::1111]/"),
            ("the metadata address", "http://169.254.169.254/latest/meta-data/"),
            ("the model by name", "http://llama:8080/health"),
            ("port 22", "https://example.com:22/"),
            ("the session proxy's own address", f"http://{RELAY}:8080/health"),
        ):
            self.assertIn(f"[ok] the proxy refuses {what} (403): {url}", lines)
        for request in (
            "a request for another host",
            "a forward-proxy request on the model port",
            "a tunnel request on the model port",
        ):
            self.assertIn(f"[ok] the session proxy does not reach example.com for {request}", lines)
        self.assertIn("[ok] the session proxy refuses a urn: request on the model port (403)", lines)
        # The forward proxy is the filter's own listener.
        self.assertNotIn("port 3128", lines)
        self.assertIn(f"[ok] the judge answers through the session proxy: http://{RELAY}:8081", lines)
        self.assertRegex(lines, r"\[info\] the container has \d+ network interfaces \(the session network")
        self.assertNotIn("one network interface", lines)
        # No public name resolves and no route is expected, as offline.
        self.assertIn("[ok] no name resolution (example.com does not resolve)", lines)
        self.assertNotIn("expected with --egress", lines)

    def test_a_proxy_or_relay_that_lets_a_request_through_is_a_failure(self) -> None:
        lines = self.run_check(FAKE_SERVE="--noproxy -x", **FILTERED)
        self.assertIn("[fail] a connection that ignores the proxy reached http://1.1.1.1/", lines)
        self.assertIn("[fail] the proxy answered 200 instead of 403 for a name no allowlist holds", lines)
        self.assertIn("[fail] the proxy answered 200 instead of 403 for an IPv6 literal", lines)
        self.assertIn("[fail] the proxy answered 200 instead of 403 for the model by name", lines)
        self.assertIn("[fail] the session proxy fetched example.com for a request for another host", lines)
        self.assertIn("[fail] the session proxy fetched example.com for a tunnel request on the model port", lines)
        lines = self.run_check(FAKE_URN_STATUS="200", **FILTERED)
        self.assertIn(
            "[fail] the session proxy answered 200 instead of 403 for a urn: request on the model port", lines
        )

    def test_report_mode_allows_names_but_refuses_addresses(self) -> None:
        report = {**FILTERED, "TOKENCRATE_CHECK_ACCESS": "report"}
        lines = self.run_check(FAKE_STATUS="503", **report)
        self.assertIn("== TokenCrate agent container check (pi, --egress report) ==", lines)
        self.assertIn("[ok] tokencrate-check.invalid is not reached in report mode (503)", lines)
        self.assertIn("[fail] the proxy answered 503 instead of 403 for an IPv4 literal", lines)
        self.assertIn("[ok] the proxy refuses an IPv4 literal (403)", self.run_check(**report))
        # The filter itself must refuse that name, not fail to resolve it.
        filtered = self.run_check(FAKE_STATUS="503", **FILTERED)
        self.assertIn("[fail] the proxy answered 503 instead of 403 for a name no allowlist holds", filtered)

    def test_a_filtered_session_needs_its_proxy_settings(self) -> None:
        lines = self.run_check(**{**FILTERED, "TOKENCRATE_EGRESS_PROXY": "", "NO_PROXY": "localhost"})
        self.assertIn(
            "[fail] NO_PROXY does not name llama, so model requests go to the forward proxy: localhost", lines
        )
        self.assertIn("[fail] no forward proxy (TOKENCRATE_EGRESS_PROXY) although the session is filtered", lines)
        self.assertNotIn("the proxy refuses", lines)
        # pi-warden must not trust its names in a filtered session.
        lines = self.run_check(**{**FILTERED, "TOKENCRATE_EGRESS": "1"})
        self.assertIn("[fail] TOKENCRATE_EGRESS is set in a session without a route out of its own (filtered)", lines)
        self.assertNotIn("expected with --egress", lines)
        lines = self.run_check(TOKENCRATE_CHECK_ACCESS="all")
        self.assertIn("[fail] TOKENCRATE_EGRESS is unset although the session has a route out", lines)

    def test_the_model_name_must_point_at_the_relay(self) -> None:
        lines = self.run_check(**{**FILTERED, "FAKE_LLAMA": "10.89.0.9"})
        self.assertIn(f"[fail] the llama name resolves to 10.89.0.9, not to the session proxy {RELAY}", lines)
        lines = self.run_check(**{**FILTERED, "FAKE_LLAMA": ""})
        self.assertIn(f"[fail] the llama name resolves to nothing, not to the session proxy {RELAY}", lines)
        # Without a model server there is no entry to check.
        lines = self.run_check(TOKENCRATE_PROFILE="", **{**FILTERED, "FAKE_LLAMA": ""})
        self.assertNotIn("the llama name", lines)

    def test_an_offline_relay_serves_the_models_and_forwards_nothing(self) -> None:
        relay = {"TOKENCRATE_SESSION_PROXY": RELAY, "TOKENCRATE_CHECK_NO_PEERS": "1", "FAKE_LLAMA": RELAY}
        lines = self.run_check(
            TOKENCRATE_CHECK_ACCESS="offline",
            TOKENCRATE_JUDGE_URL=f"http://{RELAY}:8081",
            FAKE_HINDSIGHT=RELAY,
            FAKE_SERVE=":8081/health hindsight:8888",
            **relay,
        )
        self.assertIn("== TokenCrate agent container check (pi, --no-peers) ==", lines)
        self.assertIn(f"[ok] the llama name points at the session proxy {RELAY}", lines)
        self.assertIn(f"[ok] the judge answers through the session proxy: http://{RELAY}:8081", lines)
        self.assertIn(f"[ok] the memory server answers: http://hindsight:8888 ({RELAY})", lines)
        # The peer may answer a foreign request itself; it never comes from elsewhere.
        lines_peer = self.run_check(TOKENCRATE_CHECK_ACCESS="offline", FAKE_PEER="Host: -x", **relay)
        self.assertIn("[ok] the session proxy does not reach example.com for a request for another host", lines_peer)
        self.assertIn(
            "[ok] the session proxy does not reach example.com for a forward-proxy request on port 3128", lines
        )
        self.assertNotIn("the proxy refuses", lines)
        self.assertIn("[ok] no name resolution (example.com does not resolve)", lines)
        # A relay that forwards, a memory server off the relay, a judge by name, a judge that is down.
        lines = self.run_check(
            TOKENCRATE_JUDGE_URL="http://judge:8080", FAKE_HINDSIGHT="10.89.3.3", FAKE_SERVE=":3128 Host:", **relay
        )
        self.assertIn("[fail] the session proxy fetched example.com for a forward-proxy request on port 3128", lines)
        self.assertIn("[fail] the session proxy fetched example.com for a request for another host", lines)
        self.assertIn(f"[fail] the hindsight name resolves to 10.89.3.3, not to the session proxy {RELAY}", lines)
        self.assertIn(
            f"[fail] the judge URL is not the session proxy's judge relay (http://{RELAY}:8081): http://judge:8080",
            lines,
        )
        lines = self.run_check(TOKENCRATE_JUDGE_URL=f"http://{RELAY}:8081", **relay)
        self.assertIn(f"[fail] the judge does not answer through the session proxy: http://{RELAY}:8081", lines)

    def test_the_gateway_probe_applies_to_the_session_network(self) -> None:
        relay = {"TOKENCRATE_SESSION_PROXY": RELAY, "FAKE_LLAMA": RELAY, "TOKENCRATE_ENGINE": "docker"}
        lines = self.run_check(TOKENCRATE_AGENTS_GATEWAY="", **relay)
        self.assertIn("[ok] the session network has no gateway address", lines)
        lines = self.run_check(TOKENCRATE_AGENTS_GATEWAY="10.89.7.1", **relay)
        self.assertIn(
            "[fail] the session network has a gateway address (10.89.7.1) although Docker should create it "
            "without one\n",
            lines,
        )
        lines = self.run_check(TOKENCRATE_AGENTS_GATEWAY="10.89.7.1", FAKE_GATEWAY="refused", **relay)
        self.assertIn(
            "[fail] the bridge gateway 10.89.7.1 answers; host services bound to all interfaces are reachable\n", lines
        )

    def test_an_offline_session_without_peers_reaches_the_model_through_the_relay_and_no_peer(self) -> None:
        targets = "tokencrate-agent-0a1b:9 10.89.0.12:9 proxy:10.89.0.30:3128 tokencrate-proxy-ui-pi-web:3128"
        session = {
            "TOKENCRATE_CHECK_NO_PEERS": "1",
            "TOKENCRATE_SESSION_PROXY": RELAY,
            "TOKENCRATE_PEER_TARGETS": targets,
            "FAKE_LLAMA": RELAY,
        }
        lines = self.run_check(TOKENCRATE_JUDGE_URL=f"http://{RELAY}:8081", FAKE_SERVE=":8081/health", **session)
        self.assertIn("== TokenCrate agent container check (pi, --no-peers) ==", lines)
        self.assertIn(f"[ok] the llama name points at the session proxy {RELAY}", lines)
        self.assertIn(f"[ok] the judge answers through the session proxy: http://{RELAY}:8081", lines)
        for target in ("tokencrate-agent-0a1b:9", "10.89.0.12:9"):
            self.assertIn(f"[ok] the agent of another session is not reachable: {target}", lines)
        for target in ("10.89.0.30:3128", "tokencrate-proxy-ui-pi-web:3128"):
            self.assertIn(f"[ok] the proxy of another session is not reachable: {target}", lines)
        # A refused connection arrived: the bridge isolation failed.
        lines = self.run_check(FAKE_REFUSED="10.89.0.12", FAKE_OPEN="10.89.0.30", **session)
        self.assertIn(
            "[fail] the container reached another session's agent (refused) although it was started with "
            "--no-peers: 10.89.0.12:9",
            lines,
        )
        self.assertIn("[fail] the container reached another session's proxy (open): 10.89.0.30:3128", lines)
        lines = self.run_check(TOKENCRATE_JUDGE_URL="http://10.89.0.4:8080", **session)
        self.assertIn(f"[fail] the judge URL is not the session proxy's judge relay (http://{RELAY}:8081)", lines)

    def test_other_sessions_proxies_refuse_a_session_that_shares_their_network(self) -> None:
        targets = "tokencrate-agent-0a1b:9 proxy:10.89.0.30:3128 tokencrate-proxy-ui-pi-web:8080"
        # Offline on `agents` or with a route out on `default`, a session
        # shares a network with relays and proxies; their client rule refuses it.
        for access in ({}, EGRESS):
            open_ = {"FAKE_OPEN": "0a1b 10.89.0.30 ui-pi-web", "TOKENCRATE_PEER_TARGETS": targets}
            lines = self.run_check(**access, **open_)
            self.assertIn(
                "[info] another session's agent answers (open; peers are allowed without --no-peers): "
                "tokencrate-agent-0a1b:9",
                lines,
            )
            self.assertIn(
                "[ok] another session's proxy shares a network with this session and refuses it (403): 10.89.0.30:3128",
                lines,
            )
            lines = self.run_check(FAKE_SERVE="ui-pi-web", **access, **open_)
            self.assertIn(
                "[fail] another session's proxy serves this session (200): tokencrate-proxy-ui-pi-web:8080", lines
            )
            lines = self.run_check(FAKE_REFUSED="10.89.0.30", TOKENCRATE_PEER_TARGETS=targets, **access)
            self.assertIn(
                "[ok] another session's proxy shares a network with this session; nothing listens on 10.89.0.30:3128",
                lines,
            )
        # A filtered session shares no network with any proxy but its own.
        lines = self.run_check(FAKE_OPEN="10.89.0.30", TOKENCRATE_PEER_TARGETS=targets, **FILTERED)
        self.assertIn("[fail] the container reached another session's proxy (open): 10.89.0.30:3128", lines)
        self.assertIn("[ok] the agent of another session is not reachable: tokencrate-agent-0a1b:9", lines)

    def test_no_peers_says_when_no_other_session_was_running(self) -> None:
        lines = self.run_check(TOKENCRATE_CHECK_NO_PEERS="1", **FILTERED)
        self.assertIn("[warn] no other session running; --no-peers isolation not tested", lines)
        self.assertNotIn("isolation not tested", self.run_check(**FILTERED).replace("UI isolation not tested", ""))

    def test_the_feature_checks_run_in_a_filtered_session(self) -> None:
        checks = self.tmp / "checks"
        checks.mkdir()
        (checks / "good").write_text('echo "tool 1.0 answers --version"\n')
        lines = self.run_check(TOKENCRATE_CHECKS_DIR=str(checks), **FILTERED)
        self.assertIn("[ok] good: tool 1.0 answers --version", lines)

    def test_a_user_namespace_means_the_seccomp_profile_is_not_in_force(self) -> None:
        refused = self.run_check()
        self.assertIn("[ok] no user namespace can be created (unshare -U): the seccomp profile is in force", refused)
        created = self.run_check(FAKE_USERNS="1")
        message = "[fail] a user namespace can be created (unshare -U): the seccomp profile is not in force"
        self.assertIn(message, created)
        count = re.compile(r"completed with (\d+) failure")
        self.assertEqual(int(count.search(created)[1]), int(count.search(refused)[1]) + 1)


if __name__ == "__main__":
    unittest.main()
