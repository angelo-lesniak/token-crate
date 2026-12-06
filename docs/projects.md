# Long projects

A project larger than one context keeps its state in files under
`work/` in the project: the goal, one file per task with its
acceptance criteria, the decisions, and the questions for you. The
`orchestrating` skill, which the default skill set `core` selects,
defines the files and the loop. The session delegates each task to a
`roles` worker, has a reviewer check it, and commits it after a pass.

```bash
bash bin/tokencrate agent pi --features coding,roles,guard --dir ~/src/my-project
```

## Start a project

Type `/project <idea>` in the session, a prompt template of the `roles`
feature in pi and pi-web. The session asks one question at a time, each
with its recommendation. It proposes a flat project, where the session dispatches every task, or a
layered one with an area orchestrator per separable part, writes
`work/`, shows you `work/PROJECT.md` with the choices you left to it,
and runs the project after your approval.

Questions the agent cannot decide go to `work/BLOCKERS.md`, each with
its recommended answer, while the work they do not block continues;
answer under the entry and send a prompt.

## What the work extension does

With a `work/` directory, the `roles` feature's work extension:

- shows a status such as `work: 2 ready, 1 doing, 5/12 done, 1 blocker`
  in pi's footer and pi-web's bottom bar;
- puts `work/STATE.md` and the ready tasks back into the conversation
  after every compaction;
- when `work/PROJECT.md` sets `autopilot: true`, continues a run that
  ends while tasks are ready or in review, at most five times for each
  prompt you send and only after a stretch that finished a task;
- runs each subagent on the model `work/PROJECT.md` names for its task
  or role, and shows them, such as `models: worker claude-haiku-5-5,
  reviewer claude-opus-5-5`;
- blocks a launch of an agent other than the four roles, or with a `cwd`
  outside the project or in a worktree, and ignores the project's own
  agent files of those names.

## Models per role

`work/PROJECT.md` names a model per role in its frontmatter
(`worker-model`, `reviewer-model`, `scout-model`, `orchestrator-model`,
`milestone-model`), and a task's `model:` line picks one for every child
of that task. A reasoning model thinks at `high` unless the value ends
in a level such as `:low`. The `work_models` tool lists the exact ids,
and `/project` offers them.

A launch may name only a role, `inherit`, your or the launching
session's model, or a `work/PROJECT.md` value. This guards against
mistakes, not a hostile project: any role with `bash` can start pi.

A change to the models in `work/PROJECT.md` applies from your next
prompt.

A cloud model needs a `--cloud` session with its provider's key and
allowlist ([Cloud providers](agents.md#cloud-providers)) and a provider
built into pi. A model without a key or an id pi does not know is marked
in the status and in one message to the session, and its role runs on
its default model. [What leaves the
machine](privacy.md#what-leaves-the-machine) lists what a cloud child
sends.

## Area orchestrators and slots

The `orchestrator` role runs one area of the project as a child that
starts its own scouts, workers, and reviewers, one level deep. A child
that waits for its children holds no slot, so on a two-slot profile one
area orchestrator at a time keeps both slots busy with its children; two
at once queue four requests on two slots. An orchestrator needs a slot
of 64K or more
([32K slots](troubleshooting.md#pi-compacts-after-almost-every-tool-call-on-a-32k-profile)).

Run a project on a profile with two or more slots, such as the default.
On a one-slot profile, the orchestrator and its children share the
slot, so each switch between them recomputes a prompt the slot no
longer holds: about 290 s per build of a six-task project on
`qwen3.8-27b-q4-mtp-256k`, against about 35 s on
`qwen3.8-27b-q4-mtp-2x128k`.

## Memory

`memory: true` in `work/PROJECT.md`, in a session with the `hindsight`
feature and `--memory project`, makes the orchestrator keep your preferences
and feedback in the memory server and ask it before decisions of taste;
project state stays in the files.
