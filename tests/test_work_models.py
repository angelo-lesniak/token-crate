"""The roles feature's work extension with the models of work/PROJECT.md,
driven under node with a fake `pi` and a stub model registry: how each role's
model resolves, the status and steers for an unknown or keyless model, the
models a run keeps, the `subagent` hook that fills, checks, and blocks
launches in the root session and in an area orchestrator's, and the
work_models tool."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXTENSION = PROJECT_ROOT / "config" / "features" / "roles" / "extension" / "work" / "index.js"

# Loads the extension once per session of `sessions` (`name`, session
# `file`, and the `parent` its header names), all in one process as pi-web
# runs them, and runs each step's handler in the step's `session` (the first
# by default) with a ctx whose cwd is the project (or the step's `cwd` below
# it) and whose modelRegistry knows the stub models: `find` matches exactly,
# a model with `auth` is available; `{project}` in a call's input stands
# for the project's path. A `write` step changes a file of the project; a
# `restore` step sets the variable to what the call at index `call`
# recorded, as in a runner spawned then. `env` is the variable at the
# start, its `dir`s relative to the project. Each call, call end, and
# shutdown records the variable after it.
DRIVER = r"""
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";
const [extension, cwd, specText] = process.argv.slice(1);
const spec = JSON.parse(specText);
if (spec.env) {
  const entries = Object.entries(spec.env).map(([file, root]) => [file, { ...root, dir: join(cwd, root.dir) }]);
  process.env.TOKENCRATE_WORK_ROOT = JSON.stringify(Object.fromEntries(entries));
}
const factory = (await import(pathToFileURL(extension).href)).default;
const out = { steers: [], settles: [], entries: [], statuses: {}, calls: [], tools: [] };
const sessions = {};
for (const { name, file, parent } of spec.sessions) {
  const header = { type: "session", id: name, ...(parent ? { parentSession: parent } : {}) };
  const session = { handlers: {}, tools: {}, file, header };
  out.statuses[name] = {};
  factory({
    on(event, handler) { session.handlers[event] = handler; },
    registerTool(tool) { session.tools[tool.name] = tool; },
    sendMessage(message, options) {
      out.steers.push({ session: name, content: message.content, deliverAs: options?.deliverAs });
    },
    appendEntry(type, data) { out.entries.push({ session: name, type, data }); },
  });
  sessions[name] = session;
}
const models = spec.models;
const modelRegistry = {
  find: (provider, id) => models.find((m) => m.provider === provider && m.id === id),
  getAvailable: () => models.filter((m) => m.auth),
  hasConfiguredAuth: (model) => Boolean(model.auth),
};
const model = models.find((m) => `${m.provider}/${m.id}` === spec.session);
const variable = () => JSON.parse(process.env.TOKENCRATE_WORK_ROOT ?? "null");
for (const step of spec.steps) {
  const name = step.session ?? spec.sessions[0].name;
  const { handlers, tools, file, header } = sessions[name];
  const ctx = {
    cwd: join(cwd, step.cwd ?? spec.cwd ?? ""),
    model,
    modelRegistry,
    sessionManager: { getSessionFile: () => file, getHeader: () => header },
    ui: { setStatus(key, text) { out.statuses[name][key] = text ?? null; } },
  };
  if (step.on === "write") {
    mkdirSync(dirname(join(cwd, step.path)), { recursive: true });
    writeFileSync(join(cwd, step.path), step.text);
  } else if (step.on === "restore") {
    process.env.TOKENCRATE_WORK_ROOT = JSON.stringify(out.calls[step.call].parent);
  } else if (step.on === "tool_call") {
    const input = JSON.parse(JSON.stringify(step.input).replaceAll("{project}", cwd));
    const result = handlers.tool_call({ toolName: step.tool ?? "subagent", toolCallId: step.id ?? "c", input }, ctx);
    out.calls.push({ input, result: result ?? null, parent: variable() });
  } else if (step.on === "tool_execution_end" || step.on === "session_shutdown") {
    handlers[step.on]({ toolName: "subagent", toolCallId: step.id ?? "c", reason: "quit" }, ctx);
    out.calls.push({ parent: variable() });
  } else if (step.on === "work_models") {
    const result = await tools.work_models.execute("t", step.params ?? {}, undefined, undefined, ctx);
    out.tools.push(result.content[0].text);
  } else if (step.on === "agent_before_settle") {
    const event = { outcome: "completed", entries: [], continue: false };
    out.settles.push(handlers.agent_before_settle(event, ctx)?.entries.at(-1).content ?? null);
  } else {
    handlers[step.on](step.event ?? {}, ctx);
  }
}
console.log(JSON.stringify(out));
"""

# The session files of the drive: a root session, and a child it launched,
# where pi-subagents puts it.
ROOT = "/sessions/root.jsonl"
CHILD = "/sessions/root/run1/run-0/session.jsonl"


def model(provider: str, id: str, *, auth: bool = True, reasoning: bool = True, **facts) -> dict:
    return {"provider": provider, "id": id, "name": id, "auth": auth, "reasoning": reasoning, **facts}


LOCAL = model("tokencrate", "qwen3.8-27b", contextWindow=131072, cost={"input": 0, "output": 0})
MODELS = [
    LOCAL,
    model("anthropic", "claude-haiku-4-5", contextWindow=200000, cost={"input": 1, "output": 5}),
    model("anthropic", "claude-opus-4-8", contextWindow=200000, cost={"input": 5, "output": 25}),
    model("openai", "gpt-5.5", auth=False),
    model("mistral", "codestral", reasoning=False),
]


def project(**keys: str) -> str:
    frontmatter = "".join(f"{key}: {value}\n" for key, value in keys.items())
    return f"---\nautopilot: false\n{frontmatter}verify: true\n---\n\n# Demo\n"


def task(number: int, status: str = "todo", model: str | None = None) -> str:
    line = f"model: {model}\n" if model else ""
    return (
        f"---\nid: T-00{number}\ntitle: Task {number}\nstatus: {status}\narea: core\ndeps: []\n{line}verify:\n---\n"
        "## Acceptance\n- [ ] works\n"
    )


TASK_REVIEW = (
    "Role: reviewer; follow roles/reviewer.md\n"
    "Task: work/tasks/T-001-hard.md (read it first; it is your requirements)\n"
    "Work: node work.mjs\n"
    "Verdict: work/reports/T-001.review.md (first line pass or fail: <reason>)\n"
)
# The lines `work.mjs brief M1 reviewer` prints.
MILESTONE = (
    "Role: reviewer; follow roles/reviewer.md\n"
    "Milestone: M1 Playable: one level runs\n"
    "Verify: npm test\n"
    "Verdict: work/reports/M1.review.md (first line pass or fail: <reason>)\n"
)


@unittest.skipUnless(shutil.which("node"), "node is required to drive the extension")
class WorkModelsTests(unittest.TestCase):
    def drive(
        self,
        steps: list[dict],
        *,
        files: dict[str, str] | None = None,
        session: str = "tokencrate/qwen3.8-27b",
        models: list[dict] | None = None,
        parent: dict | None = None,
        sessions: list[dict] | None = None,
        env: dict | None = None,
        cwd: str | None = None,
        settings: dict | None = None,
    ) -> dict:
        with tempfile.TemporaryDirectory() as root:
            project_dir = Path(root, "project")
            agent_dir = Path(root, "agent")
            agent_dir.mkdir()
            if settings is not None:
                (agent_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
            for rel, text in (files or {}).items():
                path = project_dir / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            project_dir.mkdir(exist_ok=True)
            spec = {"models": MODELS if models is None else models, "session": session, "steps": steps}
            if sessions is not None:
                spec["sessions"] = sessions
                spec["env"] = env
            elif parent is not None:
                spec["sessions"] = [{"name": "child", "file": CHILD, "parent": ROOT}]
                spec["env"] = {ROOT: parent}
            else:
                spec["sessions"] = [{"name": "root", "file": ROOT}]
            if cwd is not None:
                (project_dir / cwd).mkdir(parents=True, exist_ok=True)
                spec["cwd"] = cwd
            environ = {key: value for key, value in os.environ.items() if key != "TOKENCRATE_WORK_ROOT"}
            environ["PI_CODING_AGENT_DIR"] = str(agent_dir)
            run = subprocess.run(
                ["node", "--input-type=module", "-e", DRIVER, "--", str(EXTENSION), str(project_dir), json.dumps(spec)],
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
                env=environ,
            )
        return json.loads(run.stdout)

    def call(self, input: dict, **project_keys: str) -> dict:
        files = {"work/PROJECT.md": project(**project_keys)}
        steps = [{"on": "session_start"}, {"on": "tool_call", "input": input}]
        return self.drive(steps, files=files)["calls"][0]

    def test_the_status_names_each_role_and_its_problem(self) -> None:
        files = {
            "work/PROJECT.md": project(
                **{
                    "worker-model": "anthropic/claude-haiku-4-5",
                    "reviewer-model": "openai/gpt-5.5",
                    "scout-model": "anthropic/claude-opsu-4-8",
                    "review-model": "anthropic/claude-opus-4-8:max",
                }
            )
        }
        out = self.drive([{"on": "session_start"}], files=files)
        self.assertEqual(
            out["statuses"]["root"]["work-models"],
            "models: worker claude-haiku-4-5, reviewer gpt-5.5 (no key), scout claude-opsu-4-8 (unknown), "
            "milestone claude-opus-4-8",
        )

    def test_each_problem_is_steered_once_and_one_found_while_idle_waits_for_the_run(self) -> None:
        files = {
            "work/PROJECT.md": project(
                **{"reviewer-model": "openai/gpt-5.5", "scout-model": "anthropic/claude-opsu-4-8"}
            )
        }
        out = self.drive(
            [{"on": "session_start"}, {"on": "turn_end"}, {"on": "agent_start"}, {"on": "turn_end"}],
            files=files,
        )
        self.assertEqual(len(out["steers"]), 2)
        unknown, keyless = (steer["content"] for steer in out["steers"])
        self.assertIn("scout-model anthropic/claude-opsu-4-8 is not a model of this session", unknown)
        self.assertIn("closest: anthropic/claude-opus-4-8", unknown)
        self.assertNotIn("openai/gpt-5.5", unknown.split("closest:")[1])
        self.assertIn("(reviewer openai/gpt-5.5)", keyless)
        self.assertIn("--cloud", keyless)
        self.assertEqual({steer["deliverAs"] for steer in out["steers"]}, {"steer"})
        self.assertEqual([entry["data"]["kind"] for entry in out["entries"]], ["models", "models"])

    def test_every_message_says_that_it_is_not_from_the_user(self) -> None:
        # pi gives the model an extension's message in the user's role.
        files = {
            "work/PROJECT.md": project(**{"worker-model": "openai/gpt-5.5"}).replace(
                "autopilot: false", "autopilot: true"
            ),
            "work/STATE.md": "# State\nhalf way\n",
            "work/tasks/T-001-a.md": task(1),
            "work/tasks/T-002-b.md": task(2),
        }
        out = self.drive(
            [
                {"on": "session_start"},
                {"on": "input", "event": {"text": "Do T-001 only, then stop.", "source": "interactive"}},
                {"on": "agent_start"},
                {"on": "session_compact", "event": {"reason": "threshold"}},
                {"on": "write", "path": "work/tasks/T-001-a.md", "text": task(1, "done")},
                {"on": "agent_end"},
                {"on": "agent_before_settle"},
            ],
            files=files,
        )
        keyless, state = (steer["content"] for steer in out["steers"])
        (nudge,) = out["settles"]
        self.assertIn("no key", keyless)
        self.assertIn("half way", state)
        self.assertIn("ready: T-002", nudge)
        for text in (keyless, state, nudge):
            self.assertRegex(text, "^Automatic message from the work extension, not from the user, whose instructions")
        self.assertTrue(nudge.endswith("or if the user asked you to stop."), nudge)

    def test_a_run_keeps_the_models_of_its_start_and_a_change_applies_from_the_next_typed_prompt(self) -> None:
        haiku = {"worker-model": "anthropic/claude-haiku-4-5"}
        widened = {**haiku, "scout-model": "anthropic/claude-opus-4-8", "worker-model": "anthropic/nope"}
        scout = {"agent": "scout", "task": "t", "model": "anthropic/claude-opus-4-8"}
        out = self.drive(
            [
                {"on": "session_start"},
                {"on": "agent_start"},
                # A child writes PROJECT.md during the run.
                {"on": "write", "path": "work/PROJECT.md", "text": project(**widened)},
                {"on": "tool_call", "input": scout},
                {"on": "tool_call", "input": {"agent": "worker", "task": "t"}},
                {"on": "turn_end"},
                {"on": "agent_end"},
                # A prompt an extension sends starts no new run of models.
                {"on": "input", "event": {"text": "go", "source": "extension"}},
                {"on": "tool_call", "input": scout},
                {"on": "input", "event": {"text": "go", "source": "interactive"}},
                {"on": "agent_start"},
                {"on": "tool_call", "input": scout},
            ],
            files={"work/PROJECT.md": project(**haiku)},
        )
        calls = out["calls"]
        self.assertTrue(calls[0]["result"]["block"])
        self.assertEqual(calls[1]["input"]["model"], "anthropic/claude-haiku-4-5:high")
        self.assertTrue(calls[2]["result"]["block"])
        self.assertIsNone(calls[3]["result"])
        self.assertEqual(calls[3]["input"]["model"], "anthropic/claude-opus-4-8:high")
        changed, unknown = (steer["content"] for steer in out["steers"])
        self.assertIn("models changed during this run", changed)
        self.assertIn("user's next prompt", changed)
        self.assertIn("worker-model anthropic/nope is not a model of this session", unknown)
        self.assertEqual(len(out["steers"]), 2)
        self.assertEqual(out["statuses"]["root"]["work-models"], "models: worker nope (unknown), scout claude-opus-4-8")

    def test_a_launch_without_a_model_gets_its_roles_with_high_thinking_unless_the_value_names_a_level(self) -> None:
        keys = {"worker-model": "anthropic/claude-haiku-4-5", "reviewer-model": "anthropic/claude-opus-4-8:low"}
        self.assertEqual(
            self.call({"agent": "worker", "task": "t"}, **keys)["input"]["model"], "anthropic/claude-haiku-4-5:high"
        )
        self.assertEqual(
            self.call({"agent": "reviewer", "task": "t"}, **keys)["input"]["model"], "anthropic/claude-opus-4-8:low"
        )
        # A role PROJECT.md names no model for keeps its default.
        self.assertNotIn("model", self.call({"agent": "scout", "task": "t"}, **keys)["input"])
        # A model without reasoning gets no thinking level.
        out = self.call({"agent": "worker", "task": "t"}, **{"worker-model": "mistral/codestral"})
        self.assertEqual(out["input"]["model"], "mistral/codestral")

    def test_an_unknown_or_keyless_role_model_runs_on_the_default_and_is_not_refused(self) -> None:
        keys = {"worker-model": "openai/gpt-5.5", "scout-model": "anthropic/claude-opsu-4-8"}
        for agent in ("worker", "scout"):
            out = self.call({"agent": agent, "task": "t"}, **keys)
            self.assertIsNone(out["result"])
            self.assertNotIn("model", out["input"])
        # Also when the orchestrator names that role or that value.
        for value in ("worker", "openai/gpt-5.5"):
            out = self.call({"agent": "worker", "task": "t", "model": value}, **keys)
            self.assertIsNone(out["result"])
            self.assertNotIn("model", out["input"])

    def test_a_named_model_must_be_a_role_inherit_the_session_model_or_a_project_value(self) -> None:
        keys = {"worker-model": "anthropic/claude-haiku-4-5", "milestone-model": "anthropic/claude-opus-4-8"}
        named = {
            "reviewer": None,  # no reviewer-model: the role's default
            "milestone": "anthropic/claude-opus-4-8:high",
            "inherit": "inherit",
            "tokencrate/qwen3.8-27b": "tokencrate/qwen3.8-27b",
            "anthropic/claude-haiku-4-5": "anthropic/claude-haiku-4-5:high",
            "anthropic/claude-haiku-4-5:minimal": "anthropic/claude-haiku-4-5:minimal",
        }
        for value, launched in named.items():
            out = self.call({"agent": "worker", "task": "t", "model": value}, **keys)
            self.assertIsNone(out["result"], value)
            self.assertEqual(out["input"].get("model"), launched, value)
        for value in ("anthropic/claude-opus-4-8-typo", "claude-haiku-4-5", "anthropic/claude-sonnet-4"):
            out = self.call({"agent": "worker", "task": "t", "model": value}, **keys)
            self.assertTrue(out["result"]["block"], value)
            self.assertIn(
                "worker (anthropic/claude-haiku-4-5:high), milestone (anthropic/claude-opus-4-8:high), inherit",
                out["result"]["reason"],
            )

    def test_a_named_id_without_a_level_takes_the_level_of_the_launchs_own_role_first(self) -> None:
        keys = {
            "reviewer-model": "anthropic/claude-opus-4-8:low",
            "milestone-model": "anthropic/claude-opus-4-8:medium",
        }
        opus = "anthropic/claude-opus-4-8"
        milestone = MILESTONE
        cases = [
            ({"agent": "reviewer", "task": "t", "model": opus}, f"{opus}:low"),
            ({"agent": "reviewer", "task": milestone, "model": opus}, f"{opus}:medium"),
            ({"agent": "reviewer", "task": milestone, "model": f"{opus}:max"}, f"{opus}:max"),
            # A role without that model takes the first role's that has it.
            ({"agent": "worker", "task": "t", "model": opus}, f"{opus}:low"),
        ]
        for input, launched in cases:
            out = self.call(input, **keys)
            self.assertIsNone(out["result"], input)
            self.assertEqual(out["input"]["model"], launched, input)
        out = self.call(
            {"model": opus, "tasks": [{"agent": "reviewer", "task": "t"}, {"agent": "reviewer", "task": milestone}]},
            **keys,
        )
        self.assertEqual([item["model"] for item in out["input"]["tasks"]], [f"{opus}:low", f"{opus}:medium"])
        files = {"work/PROJECT.md": project(**keys), "work/tasks/T-001-hard.md": task(1, model=opus)}
        steps = [{"on": "session_start"}, {"on": "tool_call", "input": {"agent": "reviewer", "task": TASK_REVIEW}}]
        self.assertEqual(self.drive(steps, files=files)["calls"][0]["input"]["model"], f"{opus}:low")

    def test_a_milestone_review_is_a_brief_with_a_milestone_verdict_line_and_no_task_line(self) -> None:
        keys = {"reviewer-model": "anthropic/claude-haiku-4-5", "milestone-model": "anthropic/claude-opus-4-8"}
        briefs = {
            MILESTONE: "anthropic/claude-opus-4-8:high",
            MILESTONE.replace("work/reports", "/projects/game/work/reports"): "anthropic/claude-opus-4-8:high",
            # A task's review that names a milestone verdict, and prose about one.
            TASK_REVIEW + "Fixes finding 2 of work/reports/M1.review.md\n": "anthropic/claude-haiku-4-5:high",
            TASK_REVIEW.replace("T-001.review.md", "M1.review.md"): "anthropic/claude-haiku-4-5:high",
            "Role: reviewer\nMilestone M1; verdict to work/reports/M1.review.md": "anthropic/claude-haiku-4-5:high",
            # Paths of `brief --dir` with a space, and a directory named like a task.
            MILESTONE.replace("work/reports", "/projects/my game/work/reports"): "anthropic/claude-opus-4-8:high",
            TASK_REVIEW.replace("work/", "/projects/T-100-game/work/"): "anthropic/claude-haiku-4-5:high",
        }
        for brief, launched in briefs.items():
            self.assertEqual(self.call({"agent": "reviewer", "task": brief}, **keys)["input"]["model"], launched, brief)

    def test_a_milestone_review_with_task_reports_in_its_context_and_an_item_cwd_gets_the_milestone_model(self) -> None:
        # A launch an orchestrator made in a host run, cwd the project.
        brief = MILESTONE + (
            "Context: base a723a7a; code in src/slug.js, src/words.js; per-task reviews "
            "work/reports/T-001.review.md, work/reports/T-002.review.md; verify now 9/9 pass."
        )
        files = {
            "work/PROJECT.md": project(**{"milestone-model": "anthropic/claude-haiku-4-5"}),
            "work/tasks/T-001-slugify.md": task(1, "done"),
        }
        launch = {
            "tasks": [{"agent": "reviewer", "task": brief, "cwd": "{project}"}],
            "async": False,
            "label": "M1 milestone review",
        }
        steps = [
            {"on": "session_start"},
            {"on": "input", "event": {"text": "go"}},
            {"on": "tool_call", "input": launch},
        ]
        out = self.drive(steps, files=files)
        call = out["calls"][0]
        self.assertIsNone(call["result"])
        self.assertEqual(call["input"]["tasks"][0]["model"], "anthropic/claude-haiku-4-5:high")
        # A task's review whose context names the milestone verdict is a task review.
        review = TASK_REVIEW + "Context: redo after M1 fail (work/reports/M1.review.md)\n"
        out = self.call(
            {"tasks": [{"agent": "reviewer", "task": review}]}, **{"milestone-model": "anthropic/claude-haiku-4-5"}
        )
        self.assertNotIn("model", out["input"]["tasks"][0])

    def test_a_project_without_models_blocks_a_named_id_and_a_session_without_work_does_not(self) -> None:
        out = self.call({"agent": "worker", "task": "t", "model": "anthropic/claude-opus-4-8"})
        self.assertTrue(out["result"]["block"])
        self.assertIn("name one of: inherit.", out["result"]["reason"])
        out = self.drive([{"on": "tool_call", "input": {"agent": "worker", "task": "t", "model": "anthropic/x"}}])
        self.assertIsNone(out["calls"][0]["result"])
        self.assertEqual(out["calls"][0]["input"]["model"], "anthropic/x")
        self.assertIsNone(out["statuses"]["root"].get("work-models"))

    def test_every_item_of_tasks_and_chain_gets_its_model_and_the_call_model_moves_onto_them(self) -> None:
        keys = {"worker-model": "anthropic/claude-haiku-4-5", "reviewer-model": "anthropic/claude-opus-4-8"}
        out = self.call(
            {
                "tasks": [
                    {"agent": "worker", "task": "a"},
                    {"agent": "reviewer", "task": "b"},
                    {"agent": "scout", "task": "c"},
                ]
            },
            **keys,
        )
        self.assertEqual(
            [item.get("model") for item in out["input"]["tasks"]],
            ["anthropic/claude-haiku-4-5:high", "anthropic/claude-opus-4-8:high", None],
        )
        self.assertIs(out["input"]["async"], False)
        out = self.call(
            {
                "model": "reviewer",
                "options": {
                    "chain": [
                        {"agent": "scout", "task": "a"},
                        {
                            "parallel": [
                                {"agent": "worker", "task": "b"},
                                {"agent": "worker", "task": "c", "model": "inherit"},
                            ]
                        },
                        {"agent": "scout"},
                    ]
                },
            },
            **keys,
        )
        chain = out["input"]["options"]["chain"]
        self.assertNotIn("model", out["input"])
        self.assertEqual(chain[0]["model"], "anthropic/claude-opus-4-8:high")
        self.assertEqual(
            [item["model"] for item in chain[1]["parallel"]], ["anthropic/claude-opus-4-8:high", "inherit"]
        )
        self.assertEqual(chain[2]["model"], "anthropic/claude-opus-4-8:high")
        out = self.call(
            {"tasks": [{"agent": "worker", "task": "a"}, {"agent": "scout", "task": "b", "model": "x/y"}]}, **keys
        )
        self.assertTrue(out["result"]["block"])

    def test_a_task_model_applies_to_each_launch_whose_brief_names_the_task(self) -> None:
        files = {
            "work/PROJECT.md": project(
                **{"worker-model": "anthropic/claude-haiku-4-5", "milestone-model": "anthropic/claude-opus-4-8"}
            ),
            "work/tasks/T-001-hard.md": task(1, model="milestone"),
            "work/tasks/T-002-easy.md": task(2, model="anthropic/claude-haiku-4-5:low"),
            "work/tasks/T-003-plain.md": task(3),
        }
        brief = "Role: {role}\nTask: work/tasks/{file} (read it first; it is your requirements)\n"
        steps = [
            {"on": "session_start"},
            {
                "on": "tool_call",
                "input": {"agent": "worker", "task": brief.format(role="worker", file="T-001-hard.md")},
            },
            {
                "on": "tool_call",
                "input": {"agent": "reviewer", "task": brief.format(role="reviewer", file="T-001-hard.md")},
            },
            {
                "on": "tool_call",
                "input": {"agent": "worker", "task": brief.format(role="worker", file="T-002-easy.md")},
            },
            {
                "on": "tool_call",
                "input": {"agent": "worker", "task": brief.format(role="worker", file="T-003-plain.md")},
            },
            {"on": "tool_call", "input": {"agent": "reviewer", "task": MILESTONE}},
            # The path of `brief --dir`, in a directory named like a task.
            {
                "on": "tool_call",
                "input": {
                    "agent": "worker",
                    "task": brief.format(role="worker", file="T-002-easy.md").replace(
                        "work/", "/projects/T-100-game/work/"
                    ),
                },
            },
            # A model the orchestrator names wins over the task's.
            {
                "on": "tool_call",
                "input": {
                    "agent": "worker",
                    "model": "inherit",
                    "task": brief.format(role="worker", file="T-001-hard.md"),
                },
            },
        ]
        models = [call["input"].get("model") for call in self.drive(steps, files=files)["calls"]]
        self.assertEqual(
            models,
            [
                "anthropic/claude-opus-4-8:high",
                "anthropic/claude-opus-4-8:high",
                "anthropic/claude-haiku-4-5:low",
                "anthropic/claude-haiku-4-5:high",
                "anthropic/claude-opus-4-8:high",
                "anthropic/claude-haiku-4-5:low",
                "inherit",
            ],
        )

    def test_another_tool_is_left_alone_and_a_resumed_run_is_only_handed_the_root(self) -> None:
        # pi-subagents refuses `async: false` and a model on a resume itself.
        files = {"work/PROJECT.md": project(**{"worker-model": "anthropic/claude-haiku-4-5"})}
        for tool in ("bash", "subagent_status", "subagent_resume"):
            input = {"id": "r1", "message": "go on"}
            call = self.drive([{"on": "tool_call", "tool": tool, "input": input}], files=files)["calls"][0]
            self.assertIsNone(call["result"], tool)
            self.assertEqual(call["input"], input, tool)
            self.assertEqual(list(call["parent"] or {}), [ROOT] if tool == "subagent_resume" else [], tool)

    def test_every_launch_runs_in_the_foreground_and_an_empty_tasks_list_is_no_mode(self) -> None:
        out = self.call({"agent": "worker", "task": "t", "async": True})
        self.assertIs(out["input"]["async"], False)
        for input in (
            {"tasks": [], "options": {"chain": [{"agent": "worker", "task": "t", "model": "x/y"}]}},
            {"tasks": [], "agent": "worker", "task": "t", "model": "x/y"},
        ):
            self.assertTrue(self.call(input)["result"]["block"], input)

    def test_an_agent_that_is_none_of_the_roles_is_blocked_in_a_work_project(self) -> None:
        for input in ({"agent": "fast", "task": "t"}, {"agent": "Worker", "task": "t"}, {"tasks": [{"task": "t"}]}):
            out = self.call(input)
            self.assertTrue(out["result"]["block"], input)
            self.assertIn("launch one of: scout, worker, reviewer, orchestrator", out["result"]["reason"])
        out = self.drive([{"on": "tool_call", "input": {"agent": "fast", "task": "t"}}])
        self.assertIsNone(out["calls"][0]["result"])

    def test_a_task_model_is_used_only_when_work_mjs_check_accepts_it(self) -> None:
        files = {
            "work/PROJECT.md": project(
                **{"worker-model": "anthropic/claude-haiku-4-5", "reviewer-model": "anthropic/claude-opus-4-8"}
            ),
            "work/tasks/T-001-empty.md": task(1).replace("deps: []\n", "deps: []\nmodel:\n"),
            "work/tasks/T-002-inherit.md": task(2, model="inherit"),
            "work/tasks/T-003-session.md": task(3, model="tokencrate/qwen3.8-27b"),
            "work/tasks/T-004-other.md": task(4, model="anthropic/claude-sonnet-4"),
            "work/tasks/T-005-milestone.md": task(5, model="milestone"),
            "work/tasks/T-006-reviewer.md": task(6, model="reviewer"),
            "work/tasks/T-007-value.md": task(7, model="anthropic/claude-opus-4-8:low"),
        }
        steps = [{"on": "session_start"}] + [
            {"on": "tool_call", "input": {"agent": "worker", "task": f"Task: work/tasks/T-00{n}-x.md\n"}}
            for n in range(1, 8)
        ]
        models = [call["input"].get("model") for call in self.drive(steps, files=files)["calls"]]
        haiku, opus = "anthropic/claude-haiku-4-5:high", "anthropic/claude-opus-4-8"
        self.assertEqual(models, [haiku, haiku, haiku, haiku, haiku, f"{opus}:high", f"{opus}:low"])

    def test_a_launch_out_of_the_project_is_blocked(self) -> None:
        files = {"work/PROJECT.md": project()}
        for input in (
            {"agent": "worker", "task": "t", "cwd": "../elsewhere"},
            {"agent": "worker", "task": "t", "cwd": "/"},
            {"tasks": [{"agent": "worker", "task": "t", "cwd": "../.."}]},
            {"cwd": "src", "options": {"chain": [{"agent": "scout", "task": "t", "cwd": "../.."}]}},
            {"agent": "worker", "task": "t", "worktree": True},
            {"tasks": [{"agent": "worker", "task": "t"}], "worktree": True},
        ):
            out = self.drive([{"on": "session_start"}, {"on": "tool_call", "input": input}], files=files)
            self.assertTrue(out["calls"][0]["result"]["block"], input)
        inside = {"agent": "worker", "task": "t", "cwd": "src/a"}
        out = self.drive([{"on": "session_start"}, {"on": "tool_call", "input": inside}], files=files)
        self.assertIsNone(out["calls"][0]["result"])

    def test_the_root_hands_its_children_its_project_model_and_run_models_while_a_call_runs(self) -> None:
        keys = {"worker-model": "anthropic/claude-haiku-4-5"}
        out = self.drive(
            [
                {"on": "session_start"},
                {"on": "tool_call", "id": "a", "input": {"agent": "orchestrator", "task": "t"}},
                {"on": "tool_call", "id": "b", "input": {"agent": "worker", "task": "t"}},
                {"on": "tool_execution_end", "id": "a"},
                {"on": "tool_execution_end", "id": "b"},
                {"on": "tool_call", "id": "c", "input": {"agent": "worker", "task": "t", "model": "x/y"}},
                {"on": "tool_execution_end", "id": "c"},
            ],
            files={"work/PROJECT.md": project(**keys)},
        )
        first, second, after_a, after_b, blocked, _ = out["calls"]
        self.assertEqual(list(first["parent"]), [ROOT])
        self.assertTrue(first["parent"][ROOT]["dir"].endswith("/project"))
        self.assertEqual(first["parent"][ROOT]["model"], "tokencrate/qwen3.8-27b")
        self.assertEqual(first["parent"][ROOT]["models"], {"worker": "anthropic/claude-haiku-4-5"})
        # One call ends while another runs: the variable stays until the last ends.
        self.assertEqual(after_a["parent"], second["parent"])
        self.assertIsNone(after_b["parent"])
        self.assertTrue(blocked["result"]["block"])
        self.assertIsNone(blocked["parent"])

    def test_an_area_orchestrator_runs_its_children_on_the_root_sessions_models(self) -> None:
        opus = "anthropic/claude-opus-4-8"
        parent = {"dir": ".", "model": opus, "models": {"reviewer": "x/unknown", "scout": "anthropic/claude-haiku-4-5"}}
        # The child's own PROJECT.md was widened during the run; the root's models count.
        files = {"work/PROJECT.md": project(**{"worker-model": "mistral/codestral", "reviewer-model": "x/unknown"})}
        steps = [
            {"on": "session_start"},
            # The child's task, which pi-subagents sends as a prompt.
            {"on": "input", "event": {"text": "t", "source": "interactive"}},
            {"on": "agent_start"},
            {"on": "tool_call", "input": {"agent": "reviewer", "task": "t"}},
            {"on": "tool_call", "input": {"agent": "worker", "task": "t"}},
            {"on": "tool_call", "input": {"agent": "scout", "task": "t"}},
            {"on": "tool_call", "input": {"agent": "worker", "task": "t", "model": opus}},
            {"on": "tool_call", "input": {"agent": "worker", "task": "t", "model": "mistral/codestral"}},
            {"on": "turn_end"},
        ]
        session = "anthropic/claude-haiku-4-5"
        out = self.drive(steps, files=files, parent=parent, session=session, cwd="src/deep")
        reviewer, worker, scout, named, widened = out["calls"]
        self.assertEqual(reviewer["input"]["model"], opus)
        self.assertEqual(worker["input"]["model"], opus)
        self.assertEqual(scout["input"]["model"], "anthropic/claude-haiku-4-5:high")
        self.assertIsNone(named["result"])
        self.assertEqual(named["input"]["model"], opus)
        self.assertTrue(widened["result"]["block"])
        # The reviewer's unknown model is the root's to steer about.
        self.assertEqual(out["steers"], [])
        self.assertEqual(
            out["statuses"]["child"]["work-models"], "models: reviewer unknown (unknown), scout claude-haiku-4-5"
        )
        # A child hands its root's entry on to its own children.
        self.assertEqual(reviewer["parent"][CHILD], reviewer["parent"][ROOT])
        # With subagents.defaultModel the worker and scout keep it, as in the root session.
        settings = {"subagents": {"defaultModel": "tokencrate/qwen3.8-27b"}}
        out = self.drive(steps, files=files, parent={**parent, "models": {}}, session=session, settings=settings)
        reviewer, worker, scout, *_ = out["calls"]
        self.assertEqual(reviewer["input"]["model"], opus)
        self.assertNotIn("model", worker["input"])
        self.assertNotIn("model", scout["input"])

    def test_two_roots_in_one_process_keep_their_own_projects_models_and_steers(self) -> None:
        a, b = "/sessions/a.jsonl", "/sessions/b.jsonl"
        files = {
            "a/work/PROJECT.md": project(**{"worker-model": "anthropic/claude-haiku-4-5"}),
            "b/work/PROJECT.md": project(**{"worker-model": "mistral/codestral", "scout-model": "x/unknown"}),
        }
        worker = {"agent": "worker", "task": "t"}
        steps = [
            {"on": "session_start", "session": "a", "cwd": "a"},
            {"on": "tool_call", "session": "a", "cwd": "a", "id": "a", "input": worker},
            # B starts while A's call runs.
            {"on": "session_start", "session": "b", "cwd": "b"},
            {"on": "agent_start", "session": "b", "cwd": "b"},
            {"on": "tool_call", "session": "b", "cwd": "b", "id": "b", "input": worker},
            {"on": "tool_execution_end", "session": "a", "cwd": "a", "id": "a"},
            {"on": "tool_execution_end", "session": "b", "cwd": "b", "id": "b"},
        ]
        sessions = [{"name": "a", "file": a}, {"name": "b", "file": b}]
        out = self.drive(steps, files=files, sessions=sessions)
        in_a, in_b, after_a, after_b = out["calls"]
        self.assertEqual(in_a["input"]["model"], "anthropic/claude-haiku-4-5:high")
        self.assertEqual(in_b["input"]["model"], "mistral/codestral")
        self.assertEqual(in_b["parent"][b]["models"], {"worker": "mistral/codestral", "scout": "x/unknown"})
        self.assertTrue(in_b["parent"][b]["dir"].endswith("/b"))
        self.assertEqual(in_b["parent"][a], in_a["parent"][a])
        self.assertEqual([steer["session"] for steer in out["steers"]], ["b"])
        self.assertEqual(out["statuses"]["b"]["work-models"], "models: worker codestral, scout unknown (unknown)")
        # Each root removes only its own entry.
        self.assertEqual(list(after_a["parent"]), [b])
        self.assertIsNone(after_b["parent"])

    def test_a_child_of_a_child_and_a_runner_child_resolve_to_their_root(self) -> None:
        grandchild = "/sessions/root/run1/run-0/session/run2/run-0/session.jsonl"
        files = {"work/PROJECT.md": project(**{"worker-model": "mistral/codestral"})}
        root = {"dir": ".", "model": "anthropic/claude-opus-4-8", "models": {"worker": "anthropic/claude-haiku-4-5"}}
        sessions = [
            {"name": "orchestrator", "file": CHILD, "parent": ROOT},
            {"name": "reviewer", "file": grandchild, "parent": CHILD},
        ]
        steps = [
            {"on": "session_start"},
            {"on": "tool_call", "input": {"agent": "reviewer", "task": "t"}},
            {"on": "session_start", "session": "reviewer"},
            {"on": "turn_end", "session": "reviewer"},
            {"on": "tool_execution_end"},
        ]
        out = self.drive(steps, files=files, sessions=sessions, env={ROOT: root})
        launch, after = out["calls"]
        self.assertEqual(launch["input"]["model"], "anthropic/claude-opus-4-8")
        self.assertEqual(out["statuses"]["reviewer"]["work-models"], "models: worker claude-haiku-4-5")
        self.assertEqual(list(after["parent"]), [ROOT])
        # An async child's runner keeps the variable as it was when it
        # spawned, with another root's entry beside its root's.
        other = "/sessions/other.jsonl"
        sessions = [
            {"name": "root", "file": ROOT},
            {"name": "other", "file": other},
            {"name": "child", "file": CHILD, "parent": ROOT},
        ]
        worker = {"agent": "worker", "task": "t"}
        steps = [
            {"on": "session_start"},
            {"on": "tool_call", "id": "r", "input": worker},
            {"on": "session_start", "session": "other", "cwd": "other"},
            {"on": "tool_call", "session": "other", "cwd": "other", "id": "o", "input": worker},
            {"on": "tool_execution_end", "id": "r"},
            {"on": "tool_execution_end", "session": "other", "id": "o"},
            {"on": "restore", "call": 1},
            {"on": "session_start", "session": "child", "cwd": "src"},
            {"on": "tool_call", "session": "child", "cwd": "src", "input": worker},
        ]
        out = self.drive(steps, files=files, sessions=sessions)
        self.assertIsNone(out["calls"][3]["parent"])
        self.assertEqual(out["calls"][4]["input"]["model"], "mistral/codestral")

    def test_a_session_whose_parent_runs_no_call_is_a_root(self) -> None:
        # Such as a child's session pi opens after its run.
        files = {"work/PROJECT.md": project(**{"scout-model": "x/unknown"})}
        out = self.drive(
            [{"on": "session_start"}, {"on": "agent_start"}],
            files=files,
            sessions=[{"name": "child", "file": CHILD, "parent": ROOT}],
        )
        self.assertEqual(len(out["steers"]), 1)

    def test_a_fork_is_a_root_while_its_parent_runs_a_call_or_left_its_key(self) -> None:
        fork = "/sessions/fork.jsonl"
        files = {"work/PROJECT.md": project(**{"scout-model": "x/unknown"})}
        fork_steps = [{"on": "session_start", "session": "fork"}, {"on": "agent_start", "session": "fork"}]
        sessions = [{"name": "root", "file": ROOT}, {"name": "fork", "file": fork, "parent": ROOT}]
        running = [{"on": "session_start"}, {"on": "tool_call", "input": {"agent": "worker", "task": "t"}}]
        out = self.drive(running + fork_steps, files=files, sessions=sessions)
        self.assertEqual([steer["session"] for steer in out["steers"]], ["fork"])
        # A key a session left behind, as one that ended without its call's end.
        stale = {ROOT: {"dir": ".", "model": "anthropic/claude-opus-4-8", "models": {}}}
        out = self.drive(fork_steps, files=files, sessions=sessions[1:], env=stale)
        self.assertEqual(len(out["steers"]), 1)
        self.assertEqual(out["statuses"]["fork"]["work-models"], "models: scout unknown (unknown)")

    def test_a_session_that_shuts_down_during_a_call_removes_its_key(self) -> None:
        other = "/sessions/other.jsonl"
        worker = {"agent": "worker", "task": "t"}
        steps = [
            {"on": "session_start"},
            {"on": "tool_call", "id": "r", "input": worker},
            {"on": "tool_call", "session": "other", "id": "o", "input": worker},
            {"on": "session_shutdown"},
            {"on": "tool_execution_end", "id": "r"},
        ]
        sessions = [{"name": "root", "file": ROOT}, {"name": "other", "file": other}]
        out = self.drive(steps, files={"work/PROJECT.md": project()}, sessions=sessions)
        self.assertEqual(list(out["calls"][2]["parent"]), [other])
        self.assertEqual(list(out["calls"][3]["parent"]), [other])

    def test_a_work_launch_runs_the_shipped_role_files_in_the_default_session_directory(self) -> None:
        launch = {
            "agent": "worker",
            "task": "t",
            "options": {"agentScope": "both", "sessionDir": "/tmp/s", "skill": "x"},
        }
        self.assertEqual(self.call(launch)["input"]["options"], {"agentScope": "user", "skill": "x"})
        out = self.call({"tasks": [{"agent": "scout", "task": "t"}]})
        self.assertEqual(out["input"]["options"], {"agentScope": "user"})
        out = self.drive([{"on": "tool_call", "input": launch}])
        self.assertEqual(out["calls"][0]["input"], {**launch, "async": False})

    def test_only_a_child_searches_up_for_work(self) -> None:
        files = {"work/PROJECT.md": project(**{"worker-model": "anthropic/claude-haiku-4-5"})}
        steps = [{"on": "session_start"}, {"on": "tool_call", "input": {"agent": "worker", "task": "t"}}]
        out = self.drive(steps, files=files, cwd="src")
        self.assertNotIn("model", out["calls"][0]["input"])
        self.assertIsNone(out["statuses"]["root"].get("work"))
        out = self.drive(steps, files=files, cwd="src", parent={"dir": ".", "model": "tokencrate/qwen3.8-27b"})
        self.assertEqual(out["calls"][0]["input"]["model"], "anthropic/claude-haiku-4-5:high")

    def test_work_models_lists_exact_ids_of_available_models_filtered_and_capped(self) -> None:
        out = self.drive([{"on": "work_models"}, {"on": "work_models", "params": {"query": "Anthropic OPUS"}}])
        listing, opus = out["tools"]
        self.assertIn("- tokencrate/qwen3.8-27b (131K context, the session model)", listing)
        self.assertIn("- anthropic/claude-haiku-4-5 (200K context, $1/$5 per 1M tokens in/out)", listing)
        self.assertNotIn("openai/gpt-5.5", listing)
        self.assertNotIn("start it with --cloud", listing)
        self.assertIn("<role>-model: <provider/id>", listing)
        self.assertEqual(
            opus.splitlines()[0], "- anthropic/claude-opus-4-8 (200K context, $5/$25 per 1M tokens in/out)"
        )
        self.assertNotIn("haiku", opus)
        many = [LOCAL, *(model("openrouter", f"m-{n:02d}") for n in range(20))]
        out = self.drive([{"on": "work_models", "params": {"query": "m-"}}], models=many)
        lines = out["tools"][0].splitlines()
        self.assertEqual(sum(line.startswith("- ") for line in lines), 15)
        self.assertIn("5 more; narrow the query.", lines)

    def test_work_models_in_an_offline_session_names_the_cloud_flag(self) -> None:
        out = self.drive(
            [{"on": "work_models", "params": {"query": "nothing"}}], models=[LOCAL, model("anthropic", "x", auth=False)]
        )
        text = out["tools"][0]
        self.assertIn('No available model matches "nothing".', text)
        self.assertIn("No cloud provider has a key in this session: start it with --cloud", text)


if __name__ == "__main__":
    unittest.main()
