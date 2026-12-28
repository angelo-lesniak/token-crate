"""config/agents/pi/retry.js, driven under node with a fake `pi`: which
failed answers it words so that pi tries again."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest

from tests.support import SOURCE_ROOT

EXTENSION = SOURCE_ROOT / "config" / "agents" / "pi" / "retry.js"
UNPARSED = "The model produced output that does not match the expected peg-native format"

DRIVER = r"""
import { readFileSync } from "node:fs";
const source = readFileSync(process.argv[1], "utf8");
const { default: extension } = await import(`data:text/javascript,${encodeURIComponent(source)}`);
const on = {};
extension({ on: (name, handler) => (on[name] = handler) });
console.log(JSON.stringify(JSON.parse(process.argv[2]).map((message) => on.message_end({ message })?.message ?? null)));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class RetryExtensionTests(unittest.TestCase):
    def test_only_an_answer_the_server_could_not_parse_is_reworded(self) -> None:
        failed = {"role": "assistant", "stopReason": "error", "errorMessage": UNPARSED, "content": []}
        others = [
            {**failed, "errorMessage": "the request exceeds the available context size"},
            {"role": "assistant", "stopReason": "error"},
            {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": UNPARSED}]},
            {"role": "user", "content": UNPARSED},
        ]
        run = subprocess.run(
            ["node", "--input-type=module", "-e", DRIVER, "--", str(EXTENSION), json.dumps([failed, *others])],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        reworded, *unchanged = json.loads(run.stdout)
        # pi's retry pattern has `server.?error`.
        self.assertEqual(reworded, {**failed, "errorMessage": f"llama-server error: {UNPARSED}"})
        self.assertEqual(unchanged, [None] * len(others))


if __name__ == "__main__":
    unittest.main()
