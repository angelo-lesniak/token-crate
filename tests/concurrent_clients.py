"""Real sequential prompts with live clients, plus independent UI lifecycle.

Called by integration.py; terminal binaries stay alive in RPC mode. pi-web
uses its browser HTTP API. Browser rendering and terminal screen interaction are separate
manual checks, not claimed by this test.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from tests.support import free_port
from tokencrate import engine, env, runtime, uis

RPC_TIMEOUT = float(os.environ.get("RPC_TIMEOUT", "1200"))


def request(url: str, body: dict | None = None) -> object:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as response:
        return json.load(response)


def until(probe, timeout=600):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(1)
    raise AssertionError("acceptance condition did not complete before its timeout")


def assistant_text(message: dict) -> str:
    if message.get("role") != "assistant":
        return ""
    return "".join(part.get("text", "") for part in message.get("content", []) if part.get("type") == "text").strip()


class RpcClient:
    def __init__(self, root: Path, name: str, project: Path):
        self.events = queue.Queue()
        self.output = []
        args = ["bash", "bin/tokencrate", "agent", name, "--profile", "ci-small", "--dir", str(project)]
        args += ["--features", "", "--", "--mode", "rpc"]
        self.process = subprocess.Popen(
            args,
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )

        def read():
            for line in self.process.stdout:
                self.output.append(line)
                try:
                    self.events.put(json.loads(line))
                except ValueError:
                    pass

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def send(self, value):
        self.process.stdin.write(json.dumps(value) + "\n")
        self.process.stdin.flush()

    def receive(self, predicate):
        deadline = time.monotonic() + RPC_TIMEOUT
        while time.monotonic() < deadline:
            try:
                event = self.events.get(timeout=1)
            except queue.Empty:
                if self.process.poll() is not None:
                    raise AssertionError("RPC process exited: " + "".join(self.output)[-5000:]) from None
                continue
            if predicate(event):
                return event
        raise AssertionError(f"RPC response timeout ({RPC_TIMEOUT:g}s, RPC_TIMEOUT): " + "".join(self.output)[-5000:])

    def prompt(self, marker: str):
        self.send({"type": "get_state", "id": "state"})
        state = self.receive(lambda event: event.get("id") == "state" and event.get("type") == "response")
        assert state.get("success"), state
        assert state["data"]["model"]["id"] == "ci-small", state
        self.send({"type": "prompt", "message": f"Reply with the single word {marker}. Do not use tools."})
        message = self.receive(
            lambda event: event.get("type") == "message_end" and assistant_text(event.get("message", {}))
        )["message"]
        assert message.get("model") == "ci-small", message
        assert assistant_text(message), message
        self.receive(lambda event: event.get("type") == "agent_end")
        print(f"RPC assistant: {assistant_text(message)!r}, model={message['model']}", flush=True)

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(timeout=20)
        self.reader.join(timeout=2)
        self.process.stdout.close()


def run(root: Path, project: Path) -> None:
    settings = env.load(root)
    selected = engine.detect(settings)

    def cli(*args, check=True):
        result = subprocess.run(
            ["bash", "bin/tokencrate", *args],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=600,
        )
        if check and result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        return result

    def identity():
        cid = selected.container("llama")["Id"]
        # PID plus kernel start time for every router/model process, inside
        # the stable PID namespace. Neither a reused PID nor only a router ID
        # can hide a model reload.
        script = "for p in /proc/[0-9]*; do case $(cat $p/comm 2>/dev/null) in llama-server) cat $p/stat;; esac; done"
        return cid, selected.command("exec", cid, "sh", "-c", script, capture=True).stdout.splitlines()

    def stable_identity():
        cid, stats = identity()
        return cid, sorted((line.split()[0], line.split()[21]) for line in stats)

    def ui_ids(name):
        """The UI's container and its forwarder's."""
        return tuple(uis.containers(selected, role).get(name, {}).get("Id") for role in ("ui", "ui-forward"))

    port = str(free_port())
    before = stable_identity()
    assert len(before[1]) == 2, before
    cli("ui", "pi-web", "--features", "", "--dir", str(project), "--port", port)
    first = ui_ids("pi-web")
    assert all(first), first
    assert before == stable_identity()
    print(f"client start: router/processes={before}, pi-web={first}, port={port}", flush=True)
    # The forwarder refuses another loopback origin as well as foreign hosts.
    # Its own text tells its answer from one of pi-web, which has a check too.
    for headers in (
        {"Origin": "http://evil.example.com"},
        {"Host": f"evil.example.com:{port}"},
        {"Origin": f"http://127.0.0.1:{free_port()}"},
    ):
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/", headers=headers)).close()
            answer = "accepted"
        except urllib.error.HTTPError as error:
            with error:
                answer = error.read().decode()
        assert answer.startswith("TokenCrate: refused"), (headers, answer[:200])
    clients = []
    try:
        clients = [RpcClient(root, "pi", project)]
        clients[0].prompt("hello")
        base = f"http://127.0.0.1:{port}"
        prompt = {"type": "prompt", "message": "Reply with the single word hello. Do not use tools."}
        created = request(base + "/api/agent/new", {"cwd": str(project), **prompt})
        print("pi-web session:", created, flush=True)
        assert created["model"] == {"provider": "tokencrate", "modelId": "ci-small"}, created
        sid = created["sessionId"]
        agent = f"{base}/api/agent/{urllib.parse.quote(sid)}"

        def web_answers():
            page = request(f"{base}/api/sessions/{urllib.parse.quote(sid)}")
            return [m for m in page["context"]["messages"] if assistant_text(m)]

        answer = until(web_answers)[0]
        print("pi-web assistant:", answer, flush=True)
        assert answer.get("model") == "ci-small", answer
        until(lambda: not request(agent, {"type": "get_state"})["data"]["isStreaming"])
        # The sidebar state (here a pin) is the one pi-web file the UI retains.
        state = request(base + "/api/sessions/ui-state", {"action": "set", "ids": [sid], "pinned": True})
        assert state["state"]["sessions"][sid]["pinnedAt"], state
        clients[0].prompt("hello")
        assert all(c.process.poll() is None for c in clients), "a terminal client stopped"
        assert first == ui_ids("pi-web"), "pi-web was replaced"
        assert before == stable_identity(), (before, stable_identity())
        assert runtime.model_states(settings)["ci-small"] == "loaded"
        print(f"{len(clients) + 1} clients answered with the same router/model process identity", flush=True)
        other = project.with_name(project.name + "-peer")
        other.mkdir(exist_ok=True)
        # A failed custom UI launch leaves the running UI available.
        failing = root / "local/uis/concurrent-failure"
        failing.mkdir(parents=True)
        try:
            (failing / "ui.toml").write_text(
                'schema = 1\ndescription = "Failure fixture"\n[ui]\ncommand = "false"\nport = 15555\n'
                'state = ".concurrent-failure"\n'
            )
            failed = cli(
                "ui",
                "concurrent-failure",
                "--features",
                "",
                "--dir",
                str(other),
                "--port",
                str(free_port()),
                check=False,
            )
            stopped = "the container tokencrate-ui-concurrent-failure is exited before it was ready"
            assert failed.returncode and stopped in failed.stderr, failed
            assert first == ui_ids("pi-web"), "pi-web was replaced"
            logs = selected.command("logs", "tokencrate-ui-concurrent-failure", capture=True)
            assert logs.returncode == 0
            cli("ui", "stop", "concurrent-failure")
            # Another UI on a held port is refused before anything starts.
            refused = cli(
                "ui", "concurrent-failure", "--features", "", "--dir", str(other), "--port", port, check=False
            )
            assert refused.returncode and "belongs to the container" in refused.stderr, refused
            assert first == ui_ids("pi-web"), "pi-web was replaced"
        finally:
            shutil.rmtree(failing)
        assert before == stable_identity()
        # Stop and restart pi-web alone: the model stays, and the saved
        # session and its pin are retained and the session answers again.
        cli("ui", "stop", "pi-web")
        assert ui_ids("pi-web") == (None, None)
        assert before == stable_identity()
        cli("ui", "pi-web", "--features", "", "--dir", str(project), "--port", port)
        assert web_answers(), "pi-web transcript was not retained"
        assert request(base + "/api/sessions/ui-state")["state"]["sessions"][sid]["pinnedAt"], (
            "the pin was not retained"
        )
        assert before == stable_identity()
        request(agent, prompt)
        # The fast fixture may have completed before the first poll; the
        # recorded transcript itself supplies the count of completed answers.
        until(lambda: len(web_answers()) >= 2)
        # A different project, selection and port apply to the replaced UI
        # and leave the model alone.
        cli("ui", "pi-web", "--features", "coding", "--dir", str(other), "--port", str(free_port()))
        assert before == stable_identity()
        changed = uis.environment(uis.containers(selected, "ui")["pi-web"])
        assert changed["TOKENCRATE_PROJECT_DIR"] == str(other), changed
        assert changed["TOKENCRATE_PROFILE"] == "ci-small", changed
        cli("ui", "stop")
        assert ui_ids("pi-web") == (None, None)
        assert before == stable_identity()
        print("UI lifecycle, retained state, and failed launches passed", flush=True)
        # The terminal client still runs: `down` ends its container first,
        # since an engine keeps a volume that a container uses.
        cli("down")
        assert not selected.containers(), "down left project containers behind"
        assert not selected.volumes(), "down left project volumes behind"
        assert clients[0].process.wait(timeout=20), "the client of a removed container exits 0"
        cli("up")
        print("whole-stack shutdown with a live terminal client passed", flush=True)
    finally:
        for client in clients:
            client.close()
        cli("ui", "stop", check=False)


if __name__ == "__main__":
    import sys

    run(Path.cwd(), Path(sys.argv[1]))
