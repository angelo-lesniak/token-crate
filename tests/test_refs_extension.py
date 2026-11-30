"""The `refs` feature's pi extension (config/features/refs/refs), driven under
node with a fake `pi` against a scripted language server: which bash
commands count as a search for one identifier, which references it
appends, how it bounds them, and that any failure leaves the result as it
was."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.support import SOURCE_ROOT

EXTENSION = SOURCE_ROOT / "config" / "features" / "refs" / "refs"
FAKE_SERVER = SOURCE_ROOT / "tests" / "fixtures" / "fake_language_server.py"

# argv: the extension directory and a JSON request. {"parse": [commands]}
# prints parseSearch for each; otherwise the request is one bash result
# for the tool_result handler, given `calls` times in one session (at once
# with `parallel`), and the driver prints what the handler returned and
# the entries it appended.
DRIVER = r"""
import { pathToFileURL } from "node:url";
const [directory, raw] = process.argv.slice(1);
const request = JSON.parse(raw);
if (request.parse) {
  const { parseSearch } = await import(pathToFileURL(`${directory}/search.js`).href);
  console.log(JSON.stringify(request.parse.map((command) => parseSearch(command) ?? null)));
} else {
  const handlers = {};
  const entries = [];
  (await import(pathToFileURL(`${directory}/index.js`).href)).default({
    on(name, handler) { handlers[name] = handler; },
    appendEntry(type, data) { entries.push({ type, data }); },
  });
  const content = [{ type: "text", text: request.output }];
  const event = {
    toolName: request.tool ?? "bash",
    toolCallId: "c1",
    parentToolCallId: request.parent,
    input: { command: request.command },
    content,
    isError: request.exit !== 0,
    ...(request.exit === null ? {} : { structuredContent: { output: request.output, exit_code: request.exit } }),
  };
  const controller = new AbortController();
  if (request.abortAfterMs !== undefined) setTimeout(() => controller.abort(), request.abortAfterMs);
  const started = Date.now();
  const call = () => handlers.tool_result(event, { cwd: request.cwd, signal: controller.signal });
  const calls = Array.from({ length: request.calls ?? 1 });
  const results = [];
  if (request.parallel) results.push(...(await Promise.all(calls.map(call))));
  else for (const _ of calls) results.push(await call());
  console.log(JSON.stringify({ result: results[0] ?? null, results, entries, ms: Date.now() - started }));
}
"""

RATES = "export function resolveRate(kg: number) {\n  return kg * 2;\n}\n"
INDEX = 'export { resolveRate as rateFor } from "./rates";\n'
TOTAL = 'import { rateFor } from "./index";\nexport const total = rateFor(3);\n'
CARD = "export const resolveRateCard = (kg: number) => resolveRate(kg);\n"
DEP = "export const rateFor = 1;\n"
HITS = (
    "src/billing/rates.ts:1:export function resolveRate(kg: number) {\n"
    'src/billing/index.ts:1:export { resolveRate as rateFor } from "./rates";\n'
)


def location(path: Path, line: int, character: int, length: int, end_line: int | None = None) -> dict:
    end = {"line": line if end_line is None else end_line, "character": character + length}
    return {"uri": path.as_uri(), "range": {"start": {"line": line, "character": character}, "end": end}}


@unittest.skipUnless(shutil.which("node"), "node is required to drive the extension")
class SearchTests(unittest.TestCase):
    def parse(self, commands: list[str]) -> list[dict | None]:
        run = subprocess.run(
            ["node", "--input-type=module", "-e", DRIVER, str(EXTENSION), json.dumps({"parse": commands})],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(run.stdout)

    def test_a_search_for_one_identifier_qualifies(self) -> None:
        cases = {
            "rg resolveRate": ("rg", False, [], []),
            "rg -n -w resolveRate src": ("rg", True, ["src"], []),
            'rg -n "\\bresolveRate\\b" src/api src/web': ("rg", True, ["src/api", "src/web"], []),
            "grep -rn resolveRate src/ 2>/dev/null | grep -v test": ("grep", False, ["src/"], ["test"]),
            "grep -rnw resolveRate .": ("grep", True, ["."], []),
            "grep -n '\\<resolveRate\\>' src/billing/rates.ts": ("grep", True, ["src/billing/rates.ts"], []),
            "rg -e resolveRate --type-add 'web:*.vue'": ("rg", False, [], []),
            "rg -C 2 --max-columns 200 resolveRate src | grep -v node_modules | rg -v .spec.": (
                "rg",
                False,
                ["src"],
                ["node_modules", ".spec."],
            ),
            "rg -Fn resolveRate -- src": ("rg", False, ["src"], []),
            "grep -rn --color --line-number resolveRate src": ("grep", False, ["src"], []),
            "grep -rn --color=auto -E resolveRate src": ("grep", False, ["src"], []),
            "rg --color never --no-heading -s resolveRate src": ("rg", False, ["src"], []),
        }
        for command, parsed in zip(cases, self.parse(list(cases)), strict=True):
            tool, word, paths, drops = cases[command]
            expected = {"tool": tool, "name": "resolveRate", "word": word, "paths": paths, "drops": drops}
            self.assertEqual(parsed, expected, command)

    def test_the_first_search_of_a_list_counts_after_a_leading_cd(self) -> None:
        cases = {
            "cd /work/project && rg -n 'resolveRate' src": ("/work/project", ["src"]),
            'cd /work/project && find src -type f | sort && rg -n "resolveRate" --no-heading src && echo --- '
            "&& cat src/a.ts; rg -n lookupTariffRate src": ("/work/project", ["src"]),
            'rg -n "resolveRate" . 2>&1 | grep -v node_modules || true': (None, ["."]),
            "cd /work/project && ls && pwd && rg -n resolveRate src": ("/work/project", ["src"]),
            # A `;` runs the search whether the commands before it fail.
            "cd /work/project && fd -e ts . src && ls src; rg -n resolveRate src": ("/work/project", ["src"]),
            'cd /work/project; rg -n "resolveRate|rateFor" src; echo ---; rg -n resolveRate src': (
                "/work/project",
                ["src"],
            ),
        }
        for command, parsed in zip(cases, self.parse(list(cases)), strict=True):
            cd, paths = cases[command]
            drops = ["node_modules"] if "grep -v" in command else []
            expected = {"tool": "rg", "name": "resolveRate", "word": False, "paths": paths, "drops": drops}
            self.assertEqual(parsed, {**expected, **({"cd": cd} if cd else {})}, command)

    def test_exclusions_heads_and_cat_qualify(self) -> None:
        cases = {
            'rg -n "resolveRate" --no-heading | cat': {},
            "rg -n resolveRate | cat - | grep -v test": {"drops": ["test"]},
            "rg -n resolveRate -g '!node_modules' .": {"paths": ["."], "excludes": ["!node_modules"]},
            "rg -ng'!*.test.ts' --glob='!src/checkout/**' resolveRate": {
                "excludes": ["!*.test.ts", "!src/checkout/**"]
            },
            "grep -rn --exclude-dir=node_modules/ --exclude '*.test.ts' resolveRate src": {
                "tool": "grep",
                "paths": ["src"],
                "excludes": ["!node_modules/", "!*.test.ts"],
            },
            "rg -n resolveRate | head": {"limit": 10},
            "rg -n resolveRate | head -5": {"limit": 5},
            "rg -n resolveRate | head -n 3 | grep -v test": {"drops": ["test"], "limit": 3},
            "rg -n resolveRate | head -n12 | head --lines=8": {"limit": 8},
            "cd /work/project && fd -t f . src | sort && echo ---- && rg -n \"resolveRate\" -g '!node_modules' .": {
                "paths": ["."],
                "excludes": ["!node_modules"],
                "cd": "/work/project",
            },
        }
        for command, parsed in zip(cases, self.parse(list(cases)), strict=True):
            expected = {"tool": "rg", "name": "resolveRate", "word": False, "paths": [], "drops": [], **cases[command]}
            self.assertEqual(parsed, expected, command)

    def test_anything_else_is_left_alone(self) -> None:
        commands = [
            "rg 'resolve.*Rate'",  # a regex
            "rg 'resolveRate('",
            "rg -i resolveRate",  # another match than grep's
            "rg -nS resolveRate",
            "rg -v resolveRate",
            "grep -rx resolveRate .",
            "rg -e rateFor -e resolveRate",  # two patterns
            "rg -f patterns.txt src",
            "rg --files src",
            "rg --files-without-match resolveRate",
            "rg -F '\\bresolveRate\\b'",  # a literal backslash
            "grep -n resolveRate",  # grep reads its standard input
            "rg resolveRate src/*.ts",  # the shell expands a glob
            "rg resolveRate src/{api,web}",
            "rg resolveRate ~/src",
            "rg resolveRate | grep src",  # a filter that keeps lines
            "rg -n resolveRate src | head -c 100",  # a filter that cuts lines
            "rg -n resolveRate src | head -0",
            "rg -n resolveRate src | head -n -3",
            "rg -n resolveRate src | head notes.txt",
            "rg -n resolveRate src | tail -5",
            "rg resolveRate | cat -n",
            "rg resolveRate | cat notes.txt",
            "rg resolveRate | cut -d: -f1 | sort -u",
            "rg resolveRate | wc -l",
            "rg resolveRate | grep -v '\\.d\\.ts'",  # a drop pattern other than a word
            "rg resolveRate | grep -vi test",
            "rg -c resolveRate",  # counts or files, not lines
            "rg -l resolveRate src",
            "rg --count-matches resolveRate",
            "rg -o resolveRate",
            "rg -m 1 resolveRate",
            "grep -rl resolveRate .",
            "grep -rc resolveRate .",
            "grep -rq resolveRate .",
            "rg -g 'src/**' resolveRate",  # a file filter that selects
            "rg -g '!checkout/**' -g '*.ts' resolveRate",
            "rg -g '!' resolveRate",
            "rg --iglob '!checkout' resolveRate",
            "rg --glob-case-insensitive -g '!checkout' resolveRate",
            "rg -t ts resolveRate",
            "rg --type=ts resolveRate",
            "rg --max-depth 2 resolveRate",
            "rg --maxdepth=2 resolveRate",  # an alias
            "grep -rn --inc='*.md' resolveRate .",  # GNU grep takes a prefix: --include
            "grep -rn --exclude-d=checkout resolveRate .",  # --exclude-dir, unchecked
            "grep -rn --ignore-c resolveRate .",
            "grep -rn --max=1 resolveRate .",
            "grep -rn --files-with resolveRate .",
            "grep -rn -d skip resolveRate .",  # skips the directories
            "rg --pre cat resolveRate",  # searches what a preprocessor prints
            "rg -u resolveRate",  # an option not known to be harmless
            "grep -rn --include=*.ts resolveRate .",
            "grep -rn --exclude='[ab].ts' resolveRate .",  # a glob beyond * and ?
            "grep -rn --exclude-dir=checkout resolveRate src/checkout/",  # grep skips a named path too
            "grep -rn --exclude-dir='.*' resolveRate",
            "rg resolveRate src &",  # in the background
            "cd src && echo $(rg resolveRate)",  # a substitution
            "echo `rg resolveRate`",
            "rg resolveRate <<EOF",
            "echo start && cd src && rg resolveRate",  # a later cd
            "npm test && rg -n resolveRate src",  # skipped when the tests fail
            "cd src && ls billing && rg resolveRate",  # skipped when billing is missing
            "fd -e ts . src && echo --- && rg resolveRate",
            'rg -n "resolveRate|rateFor" src && rg -n resolveRate src',  # skipped when nothing matched
            "cd src || rg resolveRate",
            "ls || true; rg resolveRate",
            "eval 'cd ..' && rg resolveRate",  # what may change the directory or the shell
            "source env.sh && rg resolveRate",
            ". env.sh && rg resolveRate",
            "trap 'cd /' DEBUG; rg resolveRate",
            "export GREP_COLORS=x; rg resolveRate",
            "set -o noexec; rg resolveRate",
            "alias rg=true; rg resolveRate",
            "npx tsc --noEmit; rg resolveRate",
            'cd "$HOME/p/sub" && rg resolveRate',  # a directory the parser cannot read
            "cd ~/p && rg resolveRate",
            "echo $PWD; rg resolveRate",  # any command it cannot read
            "read() { :; }; rg resolveRate",  # a function could stand for rg
            "pushd sub && rg resolveRate",  # another change of directory
            "cd p && popd && rg resolveRate",
            "builtin cd sub && rg resolveRate",
            "command cd sub && rg resolveRate",
            "ls | command tee x && rg resolveRate",
            "cd src/* && rg resolveRate",
            "rg $NAME src",
            'rg "$NAME" src',
            "rg resolveRate > hits.txt",
            "rg -l resolveRate | xargs sed -i s/a/b/",  # a pipe into a command
            "rg id",  # too short to be a symbol
            "git grep resolveRate",
            "rg 'resolveRate",  # unterminated
            "",
        ]
        self.assertEqual(self.parse(commands), [None] * len(commands))


@unittest.skipUnless(shutil.which("node") and shutil.which("rg"), "node and rg are required to drive the extension")
class AppendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.scratch)
        self.project = self.scratch / "project"
        files = {
            "src/billing/rates.ts": RATES,
            "src/billing/index.ts": INDEX,
            "src/checkout/total.ts": TOTAL,
            "src/billing/card.ts": CARD,
            "node_modules/dep/index.ts": DEP,
            "README.md": "resolveRate prices parcels.\n",
        }
        for name, text in files.items():
            (self.project / name).parent.mkdir(parents=True, exist_ok=True)
            (self.project / name).write_text(text, encoding="utf-8")
        self.rates = self.project / "src/billing/rates.ts"
        self.index = self.project / "src/billing/index.ts"
        self.total = self.project / "src/checkout/total.ts"
        self.card = self.project / "src/billing/card.ts"
        self.bin = self.scratch / "bin"
        self.bin.mkdir()
        self.log = self.scratch / "log.jsonl"
        self.install("typescript-language-server")

    def install(self, name: str) -> None:
        server = self.bin / name
        server.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_SERVER}" "$@"\n', encoding="utf-8")
        server.chmod(0o755)

    def symbol(self, path: Path | None = None, name: str = "resolveRate") -> dict:
        # The whole declaration, as some servers give it: the name is found in it.
        return {"name": name, "kind": 12, "location": location(path or self.rates, 0, 0, 1, end_line=2)}

    def references(self) -> list[dict]:
        return [
            location(self.rates, 0, 16, 11),
            location(self.index, 0, 9, 11),
            location(self.index, 0, 24, 7),
            location(self.total, 0, 9, 7),
            location(self.total, 1, 21, 7),
            location(self.project / "node_modules/dep/index.ts", 0, 13, 7),
        ]

    def run_handler(
        self,
        scenario: dict | None = None,
        *,
        command: str = "rg -n resolveRate",
        output: str = HITS,
        exit: int | None = 0,
        env: dict[str, str] | None = None,
        **extra,
    ) -> dict:
        scenario_file = self.scratch / "scenario.json"
        default = {"workspace/symbol": [[self.symbol()]], "textDocument/references": [self.references()]}
        scenario_file.write_text(json.dumps(scenario if scenario is not None else default), encoding="utf-8")
        environment = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LSP_SCENARIO": str(scenario_file),
            "FAKE_LSP_LOG": str(self.log),
            "PI_LENS_CONFIG_PATH": str(self.scratch / "absent.json"),
            **(env or {}),
        }
        request = {"command": command, "output": output, "exit": exit, "cwd": str(self.project), **extra}
        # node by its path on this runner's PATH: a test may narrow the
        # handler's PATH to hide a language server, and node need not be in it.
        run = subprocess.run(
            [shutil.which("node"), "--input-type=module", "-e", DRIVER, str(EXTENSION), json.dumps(request)],
            capture_output=True,
            text=True,
            env=environment,
            timeout=30,
            check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def received(self, method: str) -> list[dict]:
        if not self.log.exists():
            return []
        messages = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return [message for message in messages if message.get("method") == method]

    def server_pids(self) -> list[int]:
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [json.loads(line)["pid"] for line in lines if "pid" in json.loads(line)]

    def assert_ended(self, pid: int) -> None:
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f"the language server {pid} outlived the search")

    def test_the_references_the_search_cannot_match_follow_its_output(self) -> None:
        ran = self.run_handler()
        note = (
            "LSP: 2 references to resolveRate (src/billing/rates.ts:1) under other names, such as renamed "
            "imports and re-exports, which this search cannot match:\n"
            'src/checkout/total.ts:1:import { rateFor } from "./index";\n'
            "src/checkout/total.ts:2:export const total = rateFor(3);"
        )
        self.assertEqual(
            ran["result"],
            {
                "content": [{"type": "text", "text": HITS}, {"type": "text", "text": note}],
                "structuredContent": {"output": HITS, "exit_code": 0},
            },
        )
        (entry,) = ran["entries"]
        self.assertEqual(entry["type"], "refs")
        self.assertEqual(
            {key: value for key, value in entry["data"].items() if key != "ms"},
            {
                "name": "resolveRate",
                "outcome": "missed",
                "server": "typescript-language-server",
                "lines": 2,
                "files": ["src/checkout/total.ts"],
            },
        )
        (symbol,) = self.received("workspace/symbol")
        self.assertEqual(symbol["params"], {"query": "resolveRate"})
        (references,) = self.received("textDocument/references")
        # The name inside the declaration's range, not the range's start.
        self.assertEqual(references["params"]["position"], {"line": 0, "character": 16})
        self.assertEqual(references["params"]["context"], {"includeDeclaration": True})
        opened = [message["params"]["textDocument"]["uri"] for message in self.received("textDocument/didOpen")]
        self.assertEqual(opened, [self.rates.as_uri()], "the first hit file opens the project")
        (initialize,) = self.received("initialize")
        self.assertEqual(
            initialize["params"]["initializationOptions"],
            {"tsserver": {"useSyntaxServer": "never"}, "disableAutomaticTypingAcquisition": True},
        )
        self.assertEqual(initialize["params"]["rootUri"], self.project.as_uri())
        self.assert_ended(self.server_pids()[0])

    def test_only_the_searched_paths_count(self) -> None:
        ran = self.run_handler(command="rg -n resolveRate src/billing")
        self.assertIsNone(ran["result"])
        self.assertEqual(ran["entries"][0]["data"]["outcome"], "none")

    def test_a_search_without_hits_takes_the_server_of_the_searched_files(self) -> None:
        ran = self.run_handler(command="rg -n resolveRate src/checkout", output="", exit=1)
        self.assertEqual(ran["entries"][0]["data"]["files"], ["src/checkout/total.ts"])
        opened = [message["params"]["textDocument"]["uri"] for message in self.received("textDocument/didOpen")]
        self.assertEqual(opened[0], self.total.as_uri())

    def test_files_rg_ignores_are_left_out(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        (self.project / ".gitignore").write_text("total.ts\n", encoding="utf-8")
        self.assertEqual(self.run_handler()["entries"][0]["data"]["outcome"], "none")
        (self.project / ".gitignore").unlink()
        (self.project / "src/.ignore").write_text("checkout/\n", encoding="utf-8")
        self.assertEqual(self.run_handler()["entries"][0]["data"]["outcome"], "none")
        (self.project / "src/.ignore").unlink()
        self.assertEqual(self.run_handler()["entries"][0]["data"]["outcome"], "missed")

    def test_a_declaration_in_an_ignored_file_is_not_located(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        (self.project / ".gitignore").write_text("rates.ts\n", encoding="utf-8")
        note = self.run_handler()["result"]["content"][1]["text"]
        self.assertTrue(note.startswith("LSP: 2 references to resolveRate under other names"), note)
        self.assertNotIn("rates.ts", note)

    def test_a_reference_a_grep_v_filter_would_drop_is_left_out(self) -> None:
        ran = self.run_handler(command="rg -n resolveRate | grep -v checkout")
        self.assertEqual(ran["entries"][0]["data"]["outcome"], "none")
        # `.` is any character, as in grep: `t.tal` drops total.ts too.
        ran = self.run_handler(command="rg -n resolveRate | grep -v t.tal")
        self.assertEqual(ran["entries"][0]["data"]["outcome"], "none")
        ran = self.run_handler(command="rg -n resolveRate | grep -v billing")
        self.assertEqual(ran["entries"][0]["data"]["files"], ["src/checkout/total.ts"])

    def test_a_reference_in_an_excluded_file_is_left_out(self) -> None:
        for command in [
            "rg -n resolveRate -g '!checkout'",
            "rg -n resolveRate --glob '!src/checkout/**'",
            "rg -n resolveRate -g '!total.ts' src",
            "grep -rn --exclude-dir=checkout resolveRate .",
            "grep -rn --exclude=tot?l.ts resolveRate src",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.run_handler(command=command)["entries"][0]["data"]["outcome"], "none")
        ran = self.run_handler(command="cd src && rg -n resolveRate -g '!billing/**' -g '!*.js'")
        self.assertEqual(ran["entries"][0]["data"]["files"], ["src/checkout/total.ts"])
        ran = self.run_handler(command="grep -rn --exclude-dir=billing --exclude='*.js' resolveRate .")
        self.assertEqual(ran["entries"][0]["data"]["files"], ["src/checkout/total.ts"])

    def test_a_file_over_the_size_cap_is_neither_opened_nor_read(self) -> None:
        with self.rates.open("a", encoding="utf-8") as file:
            file.write("// " + "x" * (2 * 1024 * 1024) + "\n")
        ran = self.run_handler()
        # The symbol lies in the large file, so nothing is asked about it.
        self.assertEqual(ran["entries"][0]["data"]["outcome"], "none")
        opened = [message["params"]["textDocument"]["uri"] for message in self.received("textDocument/didOpen")]
        self.assertEqual(opened, [self.index.as_uri()])
        self.assertEqual(self.received("textDocument/references"), [])
        self.rates.write_text(RATES, encoding="utf-8")
        with self.total.open("a", encoding="utf-8") as file:
            file.write("// " + "x" * (2 * 1024 * 1024) + "\n")
        self.assertEqual(self.run_handler()["entries"][0]["data"]["outcome"], "none")

    def test_a_line_the_search_matches_is_not_appended(self) -> None:
        scenario = {
            "workspace/symbol": [[self.symbol()]],
            "textDocument/references": [[location(self.rates, 0, 16, 11), location(self.card, 0, 50, 11)]],
        }
        # Without -w, `resolveRateCard` matches too; with it, the call on
        # that line is still the name as a word.
        self.assertIsNone(self.run_handler(scenario)["result"])
        self.assertIsNone(self.run_handler(scenario, command="rg -nw resolveRate")["result"])
        (self.project / "src/billing/card.ts").write_text("export const resolveRateCard = 1;\n", encoding="utf-8")
        note = self.run_handler(scenario, command="rg -nw resolveRate")["result"]["content"][-1]["text"]
        self.assertIn("src/billing/card.ts:1:export const resolveRateCard = 1;", note)

    def test_the_note_is_bounded_and_counts_the_rest(self) -> None:
        many = self.project / "src/many.ts"
        many.write_text("".join(f"export const a{n} = rateFor({n});\n" for n in range(25)), encoding="utf-8")
        other = self.symbol(self.card, "resolveRate")
        scenario = {
            "workspace/symbol": [[self.symbol(), other]],
            "textDocument/references": [
                [location(many, n, 20, 7) for n in range(18)],
                [location(many, n, 20, 7) for n in range(15, 25)],
            ],
        }
        note = self.run_handler(scenario)["result"]["content"][-1]["text"].splitlines()
        self.assertEqual(note[0].split(" (")[0], "LSP: 18 references to resolveRate")
        self.assertTrue(note[19].startswith("LSP: 7 references to resolveRate (src/billing/card.ts:1) "), note[19])
        self.assertEqual(
            note[20:],
            [
                "src/many.ts:19:export const a18 = rateFor(18);",
                "src/many.ts:20:export const a19 = rateFor(19);",
                "and 5 more in src/many.ts",
            ],
        )
        self.assertEqual(sum(line.startswith("src/") for line in note), 20)

    def test_a_head_caps_the_note(self) -> None:
        many = self.project / "src/many.ts"
        many.write_text("".join(f"export const a{n} = rateFor({n});\n" for n in range(18)), encoding="utf-8")
        scenario = {
            "workspace/symbol": [[self.symbol()]],
            "textDocument/references": [[location(many, n, 20, 7) for n in range(18)]],
        }
        note = self.run_handler(scenario, command="rg -n resolveRate | head -n 3")["result"]["content"][-1]["text"]
        self.assertEqual(
            note.splitlines()[1:],
            [
                "src/many.ts:1:export const a0 = rateFor(0);",
                "src/many.ts:2:export const a1 = rateFor(1);",
                "src/many.ts:3:export const a2 = rateFor(2);",
                "and 15 more in src/many.ts",
            ],
        )
        note = self.run_handler(scenario, command="rg -n resolveRate | head")["result"]["content"][-1]["text"]
        self.assertEqual(note.splitlines()[-1], "and 8 more in src/many.ts")

    def test_past_the_budget_other_symbols_and_files_are_only_counted(self) -> None:
        names = [self.project / f"src/m{n}.ts" for n in range(5)]
        for many in names:
            many.write_text("export const a = rateFor(1);\nexport const b = rateFor(2);\n", encoding="utf-8")
        scenario = {
            "workspace/symbol": [[self.symbol(), self.symbol(self.card), self.symbol(self.index)]],
            "textDocument/references": [
                [location(many, n, 20, 7) for many in names for n in range(2)],
                [location(self.total, 1, 21, 7)],
                [location(self.total, 0, 9, 7)],
            ],
        }
        note = self.run_handler(scenario, command="rg -n resolveRate | head -1")["result"]["content"][-1]["text"]
        self.assertEqual(
            note.splitlines()[1:],
            [
                "src/m0.ts:1:export const a = rateFor(1);",
                "and 9 more in src/m0.ts, src/m1.ts, src/m2.ts and 2 other files",
                "and 2 references to 2 other symbols named resolveRate in src/checkout/total.ts",
            ],
        )

    def test_no_symbol_or_too_many_symbols_append_nothing(self) -> None:
        card = {"workspace/symbol": [[self.symbol(self.card, "resolveRateCard")]]}
        ran = self.run_handler(card)
        self.assertIsNone(ran["result"])
        self.assertEqual(ran["entries"][0]["data"]["outcome"], "no symbol")
        common = {"workspace/symbol": [[self.symbol() for _ in range(9)]]}
        ran = self.run_handler(common)
        self.assertIsNone(ran["result"])
        self.assertEqual(ran["entries"][0]["data"]["outcome"], "ambiguous")
        self.assertEqual(self.received("textDocument/references"), [])

    def test_an_empty_answer_is_asked_again_while_the_server_loads(self) -> None:
        scenario = {
            "progress": True,
            "workspace/symbol": [[], [], [self.symbol()]],
            "textDocument/references": [self.references()],
        }
        ran = self.run_handler(scenario)
        self.assertEqual(ran["entries"][0]["data"]["outcome"], "missed")
        self.assertEqual(len(self.received("workspace/symbol")), 3)

    def test_a_server_that_misses_its_deadline_is_killed_and_not_started_again(self) -> None:
        ran = self.run_handler({"hang": ["workspace/symbol"]}, calls=2)
        self.assertEqual(ran["results"], [None, None])
        first, second = (entry["data"] for entry in ran["entries"])
        self.assertEqual((first["outcome"], first["error"]), ("failed", "no answer in 3000 ms"))
        self.assertEqual((second["outcome"], second["server"]), ("skipped", "typescript-language-server"))
        self.assertEqual(second["reason"], "missed its deadline earlier in the session: no answer in 3000 ms")
        self.assertLess(ran["ms"], 5000)
        (pid,) = self.server_pids()
        self.assert_ended(pid)

    def test_one_lookup_runs_at_a_time(self) -> None:
        ran = self.run_handler(calls=2, parallel=True)
        self.assertEqual(sorted(entry["data"]["outcome"] for entry in ran["entries"]), ["missed", "skipped"])
        (skipped,) = (entry["data"] for entry in ran["entries"] if entry["data"]["outcome"] == "skipped")
        self.assertEqual(skipped["reason"], "another lookup was running")
        self.assertEqual(len(self.server_pids()), 1)

    def test_an_abort_ends_the_search_at_once(self) -> None:
        ran = self.run_handler({"hang": ["workspace/symbol"]}, abortAfterMs=300)
        self.assertIsNone(ran["result"])
        self.assertEqual(ran["entries"][0]["data"]["error"], "aborted")
        self.assertLess(ran["ms"], 2000)
        self.assert_ended(self.server_pids()[0])

    def test_a_missing_server_or_files_without_one_append_nothing(self) -> None:
        (self.bin / "typescript-language-server").unlink()
        # The handler's PATH is the fake bin alone, with this runner's rg in it,
        # so no language server installed elsewhere on the runner is found.
        (self.bin / "rg").symlink_to(shutil.which("rg"))
        ran = self.run_handler(env={"PATH": str(self.bin)}, calls=2)
        self.assertEqual(ran["results"], [None, None])
        # A failure other than a missed deadline leaves the server to the next search.
        errors = [entry["data"]["error"] for entry in ran["entries"]]
        self.assertEqual(errors, ["typescript-language-server is not installed"] * 2)
        ran = self.run_handler(command="rg -n resolveRate README.md", output="1:resolveRate prices parcels.\n")
        self.assertEqual(ran["entries"][0]["data"]["outcome"], "no language server for the searched files")

    def test_a_server_pi_lens_declares_serves_its_extensions(self) -> None:
        (self.project / "src/rates.odin").write_text("resolveRate :: proc() {}\n", encoding="utf-8")
        self.install("fake-ols")
        config = self.scratch / "pi-lens.json"
        servers = {"ols": {"extensions": [".odin"], "command": "fake-ols", "args": ["--serve"]}}
        config.write_text(json.dumps({"lsp": {"servers": servers}}), encoding="utf-8")
        ran = self.run_handler(
            {"workspace/symbol": [[]]},
            output="src/rates.odin:1:resolveRate :: proc() {}\n",
            env={"PI_LENS_CONFIG_PATH": str(config)},
        )
        self.assertEqual(ran["entries"][0]["data"]["server"], "fake-ols")
        self.assertEqual(json.loads(self.log.read_text(encoding="utf-8").splitlines()[0])["argv"], ["--serve"])

    def test_one_searched_file_is_the_hit_file_without_a_name_in_front(self) -> None:
        self.run_handler(command="rg -n resolveRate src/checkout/total.ts", output="1:x\n", exit=1)
        opened = [message["params"]["textDocument"]["uri"] for message in self.received("textDocument/didOpen")]
        self.assertEqual(opened[0], self.total.as_uri())

    def test_a_leading_cd_moves_the_searched_paths(self) -> None:
        output = "rates.ts:1:export function resolveRate(kg: number) {\n"
        ran = self.run_handler(command=f"cd {self.project}/src/billing && rg -n resolveRate .", output=output)
        self.assertEqual(ran["entries"][0]["data"]["outcome"], "none", "src/checkout is not below src/billing")
        ran = self.run_handler(command=f"cd {self.project}/src && rg -n resolveRate", output="billing/" + output)
        self.assertEqual(ran["entries"][0]["data"]["files"], ["src/checkout/total.ts"])

    def test_other_results_are_not_asked_about(self) -> None:
        cases = [
            {"exit": 2},  # the search failed
            {"exit": None},  # a timeout or an abort: no exit status
            {"tool": "read"},
            {"parent": "codemode-1"},  # a call another tool made
            {"command": "rg -n resolveRate ../elsewhere"},
            # The cd failed, so the search did not run.
            {"command": f"cd {self.project}/missing && rg -n resolveRate {self.project}/src", "exit": 1},
        ]
        for case in cases:
            with self.subTest(case=case):
                ran = self.run_handler(**case)
                self.assertIsNone(ran["result"])
                if "command" in case:
                    self.assertEqual(ran["entries"][0]["data"]["outcome"], "a path is missing or outside the project")
                else:
                    self.assertEqual(ran["entries"], [])
        self.assertFalse(self.log.exists(), "no server started")


if __name__ == "__main__":
    unittest.main()
