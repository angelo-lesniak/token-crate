// Keeps an orchestrating session on the project state in work/ (tree.js
// reads it): a status in pi's footer and in pi-web, such as `work: 2 ready,
// 1 doing, 5/12 done`; STATE.md steered back in after every compaction,
// because a model does not notice that its summary lost the file trail; a
// bounded nudge to go on while an autopilot project has ready tasks and the
// last stretch closed one; every subagent launch held in the foreground,
// on the role files the feature ships; and the models PROJECT.md names per
// role (models.js) filled into each subagent launch, with the work_models
// tool listing the exact ids. Each steer and nudge is a `work` entry in the
// session file, which the model never reads. A session without work/ gets
// none of it but the tool.
import { readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { applyModels, launches, listModels, modelProblems, modelsStatus, projectModels, resolveModels } from "./models.js";
import { readTree, statusText, summarize } from "./tree.js";

const KEY = "work";
const MODELS_KEY = "work-models";
// What a session hands its children while its subagent calls run, as a
// JSON map from its session file to its root session's project directory,
// model, and run models: a root's own, a child's its root's. pi-subagents
// writes the launching session's file as `parentSession` into the header of
// each child's session file and puts the child's file under childRoot() of
// it, so a session whose parentSession is a key and whose file lies there is
// a child, and every other one, such as a fork pi makes, a root. Keyed by
// session because pi-web runs all its sessions, and the foreground children,
// in one process; an async child runs in a runner that inherits the map when
// it spawns. A session removes its key when its last call ends or it shuts
// down, and a session without a file (--no-session) hands nothing on.
const PARENT_ENV = "TOKENCRATE_WORK_ROOT";
const STATE_LIMIT = 6000;
const TITLE_LIMIT = 100; // a title is the model's text and may be a paragraph
const MAX_NUDGES = 5; // per prompt the user types

// pi-subagents 0.91.0's getSubagentSessionRoot (src/extension/index.js);
// TokenCrate sets no defaultSessionDir, and a work launch no sessionDir.
const childRoot = (launcher) => join(dirname(launcher), basename(launcher, ".jsonl"));

// Whether `target` is `dir` or lies under it.
function within(dir, target) {
  const rel = relative(dir, target);
  return rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel);
}

const refOf = (model) => (model ? `${model.provider}/${model.id}` : undefined);
const parents = () => (process.env[PARENT_ENV] ? JSON.parse(process.env[PARENT_ENV]) : {});

function setParents(map) {
  if (Object.keys(map).length > 0) process.env[PARENT_ENV] = JSON.stringify(map);
  else delete process.env[PARENT_ENV];
}

// The directory whose work/ a session runs on: its cwd, or for a child the
// nearest directory at or above its cwd with work/PROJECT.md, searched up
// to the root session's project or the filesystem root.
function projectDir(cwd, stop) {
  if (stop !== undefined) {
    for (let dir = resolve(cwd); ; dir = dirname(dir)) {
      if (statSync(join(dir, "work", "PROJECT.md"), { throwIfNoEntry: false })?.isFile()) return dir;
      if (dir === stop || dirname(dir) === dir) break;
    }
  }
  return cwd;
}

// The tree is the model's working files and often half-written; a read that
// fails, like the ctx of a session pi has replaced, leaves this hook without
// a tree instead of failing it in the user's session.
function load(ctx, parent) {
  try {
    const dir = projectDir(ctx?.cwd ?? process.cwd(), parent?.dir);
    const tree = readTree(dir);
    return tree && { dir, tree, summary: summarize(tree) };
  } catch {
    return undefined;
  }
}

// pi-subagents runs a role whose file names no model (worker, scout) on
// subagents.defaultModel of pi's settings, which TokenCrate sets in a
// --cloud session with a profile, else on the launching session's model.
function subagentDefaultModel() {
  const file = join(process.env.PI_CODING_AGENT_DIR || join(homedir(), ".pi", "agent"), "settings.json");
  if (!statSync(file, { throwIfNoEntry: false })?.isFile()) return undefined;
  return JSON.parse(readFileSync(file, "utf8")).subagents?.defaultModel;
}

// The block reason for a launch that would leave the project: a `cwd`
// outside it or a worktree, where a child finds no work/.
function leaves(input, cwd, dir) {
  const shared = resolve(cwd, typeof input.cwd === "string" ? input.cwd : ".");
  for (const item of launches(input)) {
    const target = resolve(shared, typeof item.cwd === "string" && item !== input ? item.cwd : ".");
    if (!within(dir, target)) {
      return `subagent: cwd ${target} is outside the project (${dir}); a child of a work/ project runs in it.`;
    }
    if (item.worktree === true || input.worktree === true) {
      return "subagent: a child of a work/ project runs in the project, not in a worktree.";
    }
  }
  return undefined;
}

const sameModels = (a, b) => JSON.stringify(a) === JSON.stringify(b);

function show(ctx, work, resolved) {
  try {
    ctx?.ui?.setStatus?.(KEY, work ? statusText(work.summary) : undefined);
    ctx?.ui?.setStatus?.(MODELS_KEY, modelsStatus(resolved));
  } catch {
    // the ctx of a session pi has replaced
  }
}

function named(task) {
  const title = task.title.length > TITLE_LIMIT ? `${task.title.slice(0, TITLE_LIMIT - 3)}...` : task.title;
  return `${task.id} ${title}`;
}

// pi gives the model an extension's message in the user's role, so each one
// has to say whose it is.
const automatic = (words) =>
  `Automatic message from the work extension, not from the user, whose instructions take precedence: ${words}`;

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
  return `work/ still has open tasks (${open.join("; ")}). Continue with the next task in your scope, or return if none is yours. Stop only for a stop condition in work/PROJECT.md or a blocker, or if the user asked you to stop.`;
}

export default function (pi) {
  // A child (an area orchestrator) gets its root session's project, model,
  // and run models at session_start and keeps them; a root has none.
  let parent;
  // In a child, a role that PROJECT.md names no usable model for runs on
  // the model it gets in the root session: the reviewer on the root's
  // model, which its `model: inherit` would otherwise make the area
  // orchestrator's, and the worker and scout likewise unless pi-subagents
  // gives them its default model.
  let defaults = {};
  // The models PROJECT.md named when the user's last prompt started the
  // run (a child's: its root's), so a child that edits PROJECT.md during a
  // run widens no launch of it.
  let models = {};
  const calls = new Set(); // this session's subagent calls that run
  let own; // this session's key in PARENT_ENV while they run
  let nudges = 0;
  let doneBefore = 0; // the done count at the last nudge, or at the user's prompt
  let offered; // the nudge agent_before_settle returned, until pi continues with it
  let running = false; // between agent_start and agent_end
  let compacted; // the reason of a compaction outside a run, until the next run starts
  const warned = new Set(); // the model problems steered or held this session
  let held = []; // model problems found outside a run, until the next run starts

  function steer(ctx, reason) {
    const work = load(ctx, parent);
    if (!work?.tree.state) return;
    pi.sendMessage({ customType: KEY, content: automatic(compactionSteer(work)), display: true }, { deliverAs: "steer" });
    pi.appendEntry(KEY, { kind: "steer", reason, ready: work.summary.ready.map((task) => task.id) });
  }

  // Each model problem reaches the model once: a steer during a run, and
  // one found outside a run waits for the next, as a compaction steer does.
  function warn(problem) {
    pi.sendMessage({ customType: KEY, content: automatic(problem.text), display: true }, { deliverAs: "steer" });
    pi.appendEntry(KEY, { kind: "models", problem: problem.key });
  }

  // Only the root session is steered about models: its runs pick them up,
  // and a child has no work_models tool.
  function refresh(ctx) {
    const work = load(ctx, parent);
    const resolved = resolveModels(work ? models : {}, ctx?.modelRegistry);
    show(ctx, work, resolved);
    if (parent) return { work, resolved };
    const problems = modelProblems(resolved, ctx?.modelRegistry);
    const named = projectModels(work?.tree.project);
    if (work && !sameModels(named, models)) {
      problems.push({
        key: `changed ${JSON.stringify(named)}`,
        text: "work/PROJECT.md's models changed during this run; its launches keep the models the run started with, and the new ones apply from the user's next prompt.",
      });
    }
    for (const problem of problems) {
      if (warned.has(problem.key)) continue;
      warned.add(problem.key);
      if (running) warn(problem);
      else held.push(problem);
    }
    return { work, resolved };
  }

  pi.registerTool({
    name: "work_models",
    label: "Work models",
    description:
      "List the exact provider/id of each model this session can use, with context window and price, for the <role>-model keys of work/PROJECT.md. query filters by words of the provider, id, or name.",
    parameters: {
      type: "object",
      properties: { query: { type: "string", description: "Words that each must appear, such as \"anthropic opus\"." } },
      additionalProperties: false,
    },
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      return { content: [{ type: "text", text: listModels(ctx.modelRegistry, ctx.model, params?.query) }], details: {} };
    },
  });

  // pi-subagents 0.91.0 runs a `tasks` or `options.chain` call in the
  // background unless the call says `async: false`, whatever asyncByDefault
  // says (src/runs/foreground/subagent-executor.js: `asyncWorkflow =
  // requestParams.async !== false`), and the tool tells the model that a
  // launch runs there (src/extension/core-tools.js). A parent
  // that keeps talking while its children run takes a third slot on a
  // two-slot profile, so every launch runs in the foreground, whatever the
  // call says. The tool runs with the input as handlers leave it, so the
  // models are filled in here too; with work/, a model that is none of the
  // project's, an agent that is none of the roles, or a launch out of the
  // project blocks the call. A work launch runs the role files the feature
  // ships: under agentScope "both", the default, a project's own
  // .pi/agents/ or .agents/ file of a role's name wins, with its own model.
  // It keeps the default session directory, which tells its children from
  // other sessions (childRoot). subagent_resume continues a finished run,
  // always in the background and on that child's model: it is only handed
  // the root session, like a launch.
  pi.on("tool_call", (event, ctx) => {
    const { input, toolName } = event;
    const launch = toolName === "subagent";
    if (!launch && toolName !== "subagent_resume") return undefined;
    if (launch) input.async = false;
    const { work, resolved } = refresh(ctx);
    if (launch && work) {
      const reason =
        leaves(input, ctx?.cwd ?? process.cwd(), work.dir) ??
        applyModels(input, {
          roles: resolved,
          tasks: work.tree.tasks,
          sessionModels: [refOf(ctx?.model), parent?.model].filter(Boolean),
          defaults,
        });
      if (reason) return { block: true, reason };
      input.options = { ...input.options, agentScope: "user" };
      delete input.options.sessionDir;
    }
    own = ctx?.sessionManager?.getSessionFile();
    if (own) {
      calls.add(event.toolCallId);
      const dir = work?.dir ?? resolve(ctx?.cwd ?? process.cwd());
      const root = parent ?? { dir, model: refOf(ctx?.model), models: work ? models : undefined };
      setParents({ ...parents(), [own]: root });
    }
    return undefined;
  });

  function release() {
    const map = parents();
    delete map[own];
    setParents(map);
  }

  // Fires for every finished call, also one a later handler blocked.
  pi.on("tool_execution_end", (event) => {
    if (calls.delete(event.toolCallId) && calls.size === 0) release();
  });

  pi.on("session_shutdown", () => {
    calls.clear();
    if (own) release();
  });

  pi.on("session_start", (_event, ctx) => {
    const launcher = ctx?.sessionManager?.getHeader()?.parentSession;
    const file = ctx?.sessionManager?.getSessionFile();
    parent = launcher && file && within(childRoot(launcher), file) ? parents()[launcher] : undefined;
    defaults = parent?.model
      ? { reviewer: parent.model, ...(subagentDefaultModel() ? {} : { worker: parent.model, scout: parent.model }) }
      : {};
    models = parent?.models ?? projectModels(load(ctx, parent)?.tree.project);
    doneBefore = refresh(ctx).work?.summary.done ?? 0;
  });

  pi.on("input", (event, ctx) => {
    // A message to a running agent (a steer or a queued follow-up) starts no
    // run, and a prompt an extension sends is not the user's.
    if (event.streamingBehavior || event.source === "extension") return;
    nudges = 0;
    if (!parent) models = projectModels(load(ctx, parent)?.tree.project);
    doneBefore = refresh(ctx).work?.summary.done ?? 0;
  });

  pi.on("turn_end", (_event, ctx) => {
    refresh(ctx);
  });

  // A steer reaches the model before the run's next request only inside a
  // low-level run. Between turns pi compacts in prepareNextTurnWithContext
  // (_compactBeforeNextAssistantResponse) and polls steering again before
  // turn_start, so the steer goes out at once. After agent_end, pi 1.11.0's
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
    const problems = held;
    held = [];
    for (const problem of problems) warn(problem);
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
    const work = load(ctx, parent);
    if (work?.tree.project.autopilot !== "true") return undefined;
    const { ready, review, done } = work.summary;
    if (ready.length + review.length === 0 || done <= doneBefore) return undefined;
    offered = { done, ready: ready.map((task) => task.id), review: review.length };
    return {
      entries: [...event.entries, { type: "custom_message", customType: KEY, content: automatic(nudge(work)), display: true }],
      continue: true,
    };
  });
}
