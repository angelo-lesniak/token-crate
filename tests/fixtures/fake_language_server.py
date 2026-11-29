"""A language server stand-in for tests/test_refs_extension.py: it answers
over stdio from a scenario file and records every message it receives.

FAKE_LSP_SCENARIO names a JSON object: per method, the list of answers to
give in turn (the last one repeats). Other keys: "progress": true begins a
work-done progress at `initialized` and ends it before the last answer to
workspace/symbol; "hang" lists methods it never answers. FAKE_LSP_LOG
names the JSON-lines record, which starts with the server's pid and
arguments."""

from __future__ import annotations

import json
import os
import sys


def read_message(stream) -> dict | None:
    length = 0
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        name, _, value = line.decode().partition(":")
        if name.lower() == "content-length":
            length = int(value)
    return json.loads(stream.read(length))


def write_message(message: dict) -> None:
    body = json.dumps({"jsonrpc": "2.0", **message}).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    sys.stdout.buffer.flush()


def main() -> None:
    with open(os.environ["FAKE_LSP_SCENARIO"], encoding="utf-8") as file:
        scenario = json.load(file)
    calls: dict[str, int] = {}
    with open(os.environ["FAKE_LSP_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps({"pid": os.getpid(), "argv": sys.argv[1:]}) + "\n")
        log.flush()
        while (message := read_message(sys.stdin.buffer)) is not None:
            log.write(json.dumps(message) + "\n")
            log.flush()
            method = message.get("method")
            if method == "initialized" and scenario.get("progress"):
                write_message({"method": "$/progress", "params": {"token": "load", "value": {"kind": "begin"}}})
            if "id" not in message or method in scenario.get("hang", []):
                continue
            if method == "initialize":
                write_message({"id": message["id"], "result": {"capabilities": {}}})
                continue
            answers = scenario.get(method, [None])
            call = calls.get(method, 0)
            calls[method] = call + 1
            if method == "workspace/symbol" and scenario.get("progress") and call + 1 >= len(answers):
                write_message({"method": "$/progress", "params": {"token": "load", "value": {"kind": "end"}}})
            write_message({"id": message["id"], "result": answers[min(call, len(answers) - 1)]})


if __name__ == "__main__":
    main()
