// Keeps an orchestrating session on the project state in work/ (tree.js
// reads it): a status in pi's footer and in pi-web, such as `work: 2 ready,
// 1 doing, 5/12 done`; STATE.md steered back in after every compaction,
// because a model does not notice that its summary lost the file trail; a
// bounded nudge to go on while an autopilot project has ready tasks and the
// last stretch closed one; and subagent workflows held in the foreground.
// Each steer and nudge is a `work` entry in the session file, which the
// model never reads. A session without work/ gets none of it.
import { readTree, statusText, summarize } from "./tree.js";

const KEY = "work";
const STATE_LIMIT = 6000;
const TITLE_LIMIT = 100; // a title is the model's text and may be a paragraph
const MAX_NUDGES = 5; // per prompt the user types

// The tree is the model's working files and often half-written; a read that
// fails, like the ctx of a session pi has replaced, leaves this hook without
// a tree instead of failing it in the user's session.
function load(ctx) {
  try {
    const tree = readTree(ctx?.cwd ?? process.cwd());
    return tree && { tree, summary: summarize(tree) };
  } catch {
    return undefined;
  }
}

function show(ctx, work) {
  try {
    ctx?.ui?.setStatus?.(KEY, work ? statusText(work.summary) : undefined);
  } catch {
    // the ctx of a session pi has replaced
  }
}

function named(task) {
  const title = task.title.length > TITLE_LIMIT ? `${task.title.slice(0, TITLE_LIMIT - 3)}...` : task.title;
  return `${task.id} ${title}`;
}

function compactionSteer({ tree, summary }) {
  const state = tree.state.trim();
  const ready = summary.ready.slice(0, 10).map((task) => `- ${named(task)}`);
  return [
    "The context was compacted. The project state, from work/STATE.md:",
    "",
    state.length > STATE_LIMIT ? `${state.slice(0, STATE_LIMIT)}\n[STATE.md continues; read the file.]` : state,
    "",
    ready.length > 0 ? `Ready tasks:\n${ready.join("\n")}` : "Ready tasks: none.",
    "",
    "Re-read work/PROJECT.md and the task files you work on before you go on, and trust `git log` over your memory of what landed.",
  ].join("\n");
}

function nudge({ summary }) {
  const ids = summary.ready.slice(0, 3).map((task) => task.id);
  const open = [];
  if (ids.length > 0) open.push(`ready: ${ids.join(", ")}${summary.ready.length > 3 ? ", ..." : ""}`);
  if (summary.review.length > 0) open.push(`${summary.review.length} in review`);
  return `work/ still has open tasks (${open.join("; ")}). Continue with the next task in your scope, or return if none is yours. Stop only for a stop condition in work/PROJECT.md or a blocker.`;
}

export default function (pi) {
  let nudges = 0;
  let doneBefore = 0; // the done count at the last nudge, or at the user's prompt
  let offered; // the nudge agent_before_settle returned, until pi continues with it
  let running = false; // between agent_start and agent_end
  let compacted; // the reason of a compaction outside a run, until the next run starts

  function steer(ctx, reason) {
    const work = load(ctx);
    if (!work?.tree.state) return;
    pi.sendMessage({ customType: KEY, content: compactionSteer(work), display: true }, { deliverAs: "steer" });
    pi.appendEntry(KEY, { kind: "steer", reason, ready: work.summary.ready.map((task) => task.id) });
  }

  // pi-subagents 0.89.0 runs a `tasks` or `chain` call in the background
  // unless the call says `async: false`, whatever asyncByDefault says
  // (src/runs/foreground/subagent-executor.js l.5057: `asyncWorkflow =
  // requestParams.async !== false`), and its tool description asks the
  // model for `async: true` (src/extension/tool-description.js). A parent
  // that keeps talking while its children run takes a third slot on a
  // two-slot profile, so every workflow runs in the foreground, whatever the
  // call says. The tool runs with the input as
  // handlers leave it.
  pi.on("tool_call", (event) => {
    const input = event.input;
    if (event.toolName !== "subagent" || !input) return undefined;
    if (Array.isArray(input.tasks) || Array.isArray(input.chain)) input.async = false;
    return undefined;
  });

  pi.on("session_start", (_event, ctx) => {
    const work = load(ctx);
    doneBefore = work?.summary.done ?? 0;
    show(ctx, work);
  });

  pi.on("input", (event, ctx) => {
    // A message to a running agent (a steer or a queued follow-up) starts no
    // run, and a prompt an extension sends is not the user's.
    if (event.streamingBehavior || event.source === "extension") return;
    nudges = 0;
    doneBefore = load(ctx)?.summary.done ?? 0;
  });

  pi.on("turn_end", (_event, ctx) => show(ctx, load(ctx)));

  // A steer reaches the model before the run's next request only inside a
  // low-level run. Between turns pi compacts in prepareNextTurnWithContext
  // (_compactBeforeNextAssistantResponse) and polls steering again before
  // turn_start, so the steer goes out at once. After agent_end, pi 1.5.2's
  // _handlePostAgentRun -> _checkCompaction -> _runAutoCompaction returns
  // agent.hasQueuedMessages(), and a queued steer would make _startRun call
  // agent.continue() for a run after the final answer. A compaction outside
  // a run (that one, the check before a prompt in _prepareRun, or a /compact
  // while idle) is therefore held until the next agent_start, which a
  // prompt, an overflow retry, or a settle continuation fires; the loop
  // polls steering before its first request.
  pi.on("session_compact", (event, ctx) => {
    if (running) steer(ctx, event?.reason);
    else compacted = event?.reason ?? "manual";
  });

  pi.on("agent_start", (_event, ctx) => {
    running = true;
    if (offered) {
      nudges++;
      doneBefore = offered.done;
      pi.appendEntry(KEY, { kind: "nudge", nudge: nudges, ...offered });
      offered = undefined;
    }
    if (compacted !== undefined) {
      const reason = compacted;
      compacted = undefined;
      steer(ctx, reason);
    }
  });

  pi.on("agent_end", () => {
    running = false;
  });

  // pi commits the entries agent_before_settle returns even when it does not
  // continue (an abort, a later handler's `continue: false`, or no runnable
  // context: _runBeforeSettleBoundary), so a nudge counts once the
  // continuation's agent_start fires, and agent_settled, which follows a
  // settle without continuation, drops it.
  pi.on("agent_settled", () => {
    offered = undefined;
  });

  // pi runs agent_before_settle handlers in extension load order (the order
  // of the selected features); each sees the entries and the continue decision
  // proposed so far, and a field it returns replaces that field
  // (extensions.md, "Handler Composition" and agent_before_settle). The
  // nudge keeps the entries before it and stands aside when an earlier
  // handler, such as the judge's done check, already continues the run: the
  // next settle asks again with the same done count. A handler that runs
  // after the nudge adds its message to the same continuation.
  pi.on("agent_before_settle", (event, ctx) => {
    offered = undefined;
    if (event.outcome !== "completed" || event.continue || nudges >= MAX_NUDGES) return undefined;
    const work = load(ctx);
    if (work?.tree.project.autopilot !== "true") return undefined;
    const { ready, review, done } = work.summary;
    if (ready.length + review.length === 0 || done <= doneBefore) return undefined;
    offered = { done, ready: ready.map((task) => task.id), review: review.length };
    return {
      entries: [...event.entries, { type: "custom_message", customType: KEY, content: nudge(work), display: true }],
      continue: true,
    };
  });
}
