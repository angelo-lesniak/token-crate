// Models per role for a project with work/: the `<role>-model` keys of
// PROJECT.md's frontmatter (the orchestrating skill's references/work-tree.md)
// resolved against pi's model registry, filled into each subagent launch,
// and listed for the session by the work_models tool. The format rules are
// those of the skill's scripts/work.mjs check.

export const ROLES = ["worker", "reviewer", "scout", "orchestrator", "milestone"];
const LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];
const DEFAULT_LEVEL = "high";
const MODEL = /^([A-Za-z0-9][\w.-]*)\/(\S+)$/;
// The provider TokenCrate's renderer writes the local profiles under
// (tokencrate/agentmodels.py); every other available provider is a cloud one.
const LOCAL_PROVIDER = "tokencrate";
const LIST_LIMIT = 15;
const CLOSEST = 3;
// The agents of the roles feature; a work project launches no other.
export const AGENTS = ["scout", "worker", "reviewer", "orchestrator"];
// The calls that launch children: a launch, `resume` with a `chain` to
// attach, and `append-step`.
const LAUNCHING = [undefined, "resume", "append-step"];
// A milestone review's brief, as `work.mjs brief M<n> reviewer` prints it,
// has a `Verdict:` line with reports/M<n>.review.md and no `Task:` line
// with a task file; with `--dir`, both paths are absolute and may hold
// spaces or a directory named like a task.
const MILESTONE_VERDICT = /^\s*Verdict:\s*(?:.*\/)?reports\/M\d+\.review\.md(?:\s|$)/m;
const TASK_LINE = /^\s*Task:.*?\b(T-\d{3,})-[a-z0-9-]+\.md\b/m;

// `provider/id` with an optional `:<thinking level>` suffix, or undefined.
export function parseModel(value) {
  const text = String(value ?? "").trim();
  const colon = text.lastIndexOf(":");
  const level = colon > 0 && LEVELS.includes(text.slice(colon + 1)) ? text.slice(colon + 1) : undefined;
  const ref = level ? text.slice(0, colon) : text;
  const match = MODEL.exec(ref);
  return match ? { ref, provider: match[1], id: match[2], level } : undefined;
}

// Role -> value; `review-model` stands for `milestone-model`.
export function projectModels(fields) {
  const models = {};
  for (const role of ROLES) {
    const value = fields?.[`${role}-model`] ?? (role === "milestone" ? fields?.["review-model"] : undefined);
    if (value) models[role] = value;
  }
  return models;
}

function distance(a, b) {
  const row = Array.from({ length: b.length + 1 }, (_, j) => j);
  for (let i = 1; i <= a.length; i++) {
    let diagonal = row[0];
    row[0] = i;
    for (let j = 1; j <= b.length; j++) {
      const above = row[j];
      row[j] = Math.min(row[j] + 1, row[j - 1] + 1, diagonal + (a[i - 1] === b[j - 1] ? 0 : 1));
      diagonal = above;
    }
  }
  return row[b.length];
}

const refOf = (model) => `${model.provider}/${model.id}`;

function closest(value, available) {
  const wanted = value.toLowerCase();
  return available
    .map((model) => ({ ref: refOf(model), score: distance(wanted, refOf(model).toLowerCase()) }))
    .sort((a, b) => a.score - b.score)
    .slice(0, CLOSEST)
    .map((entry) => entry.ref);
}

// Each role's value with the model pi knows and the launch value, or the
// problem that sends the role to its default model: `unknown` (no such
// model, or not `provider/id`) or `no key` (pi knows it, the session has no
// credential for its provider).
export function resolveModels(models, registry) {
  const roles = {};
  for (const [role, value] of Object.entries(models)) {
    const parsed = parseModel(value);
    const model = parsed && registry?.find(parsed.provider, parsed.id);
    const entry = { role, value, parsed, model };
    if (!model) entry.problem = "unknown";
    else if (!registry.hasConfiguredAuth(model)) entry.problem = "no key";
    else {
      const level = parsed.level ?? (model.reasoning ? DEFAULT_LEVEL : undefined);
      entry.launch = level ? `${parsed.ref}:${level}` : parsed.ref;
    }
    roles[role] = entry;
  }
  return roles;
}

// Such as `models: worker claude-haiku-5-5, reviewer gpt-6 (unknown)`.
export function modelsStatus(roles) {
  const parts = Object.values(roles).map(({ role, value, parsed, problem }) => {
    const shown = parsed?.id ?? value;
    return problem ? `${role} ${shown} (${problem})` : `${role} ${shown}`;
  });
  return parts.length > 0 ? `models: ${parts.join(", ")}` : undefined;
}

// One steer text per problem, keyed so each is sent once a session.
export function modelProblems(roles, registry) {
  const problems = [];
  const unknown = Object.values(roles).filter((entry) => entry.problem === "unknown");
  const keyless = Object.values(roles).filter((entry) => entry.problem === "no key");
  const available = unknown.length > 0 ? (registry?.getAvailable() ?? []) : [];
  for (const entry of unknown) {
    const near = closest(entry.parsed?.ref ?? entry.value, available);
    problems.push({
      key: `unknown ${entry.role} ${entry.value}`,
      text:
        `work/PROJECT.md: ${entry.role}-model ${entry.value} is not a model of this session` +
        (near.length > 0 ? `; closest: ${near.join(", ")}` : "") +
        ". Copy an exact id from work_models. Until then the role runs on its default model.",
    });
  }
  if (keyless.length > 0) {
    const named = keyless.map((entry) => `${entry.role} ${entry.parsed.ref}`).join(", ");
    problems.push({
      key: `no key ${named}`,
      text: `work/PROJECT.md names models this session has no key for (${named}); these roles run on their default model. A cloud model needs its provider's key and a session started with --cloud and the provider's allowlist (--cloud anthropic).`,
    });
  }
  return problems;
}

// The task whose file a brief names on its `Task:` line, by id, when one
// valid task file has that id.
function briefTask(text, tasks) {
  const id = TASK_LINE.exec(text ?? "")?.[1];
  const matches = id ? tasks.filter((task) => task.id === id) : [];
  return matches.length === 1 && matches[0].valid ? matches[0] : undefined;
}

const isMilestone = (text) => MILESTONE_VERDICT.test(text ?? "") && !TASK_LINE.test(text ?? "");

// Each launch of a `subagent` call, as pi-subagents picks the mode: the
// items of a non-empty `tasks` and the steps of a non-empty `chain`, a
// step's `parallel` items included, else the call itself when it names an
// agent; for `resume`, the chain it attaches; for `append-step`, its step.
// A step without a task runs on the call's task.
export function launches(input) {
  const task = input.task ?? input.message;
  const steps = (list) =>
    list.filter(isObject).flatMap((step) =>
      Array.isArray(step.parallel)
        ? step.parallel.filter(isObject).map((item) => ({ item, task: item.task }))
        : [{ item: step, task: step.task ?? task }],
    );
  if (input.action === "append-step") return isObject(input.step) ? steps([input.step]) : [];
  const chain = Array.isArray(input.chain) ? steps(input.chain) : [];
  if (input.action !== undefined) return chain;
  const tasks = Array.isArray(input.tasks) ? input.tasks.filter(isObject).map((item) => ({ item, task: item.task })) : [];
  if (tasks.length + chain.length > 0) return [...tasks, ...chain];
  return input.agent ? [{ item: input, task: input.task }] : [];
}

const isObject = (value) => value !== null && typeof value === "object";

// Fills or checks the model of every launch of a `subagent` call in place.
// A launch without a model gets the one PROJECT.md names for its task or
// its role; a model the orchestrator names must be a role name, `inherit`,
// one of `sessionModels` (`provider/id`), or one of PROJECT.md's values,
// else the call is blocked, as is an agent that is none of the roles. A
// role whose model is unknown or has no key runs on its default model:
// `defaults[agent]` when given, else the agent file's. Returns the block
// reason, or undefined.
export function applyModels(input, { roles, tasks, sessionModels = [], defaults = {} }) {
  if (!isObject(input) || !LAUNCHING.includes(input.action)) return undefined;
  const list = launches(input);
  if (list.length === 0) return undefined;
  const stray = list.find(({ item }) => !AGENTS.includes(item.agent));
  if (stray) {
    return `subagent: agent ${JSON.stringify(stray.item.agent)} is not a role of this project; launch one of: ${AGENTS.join(", ")}.`;
  }
  const entryOf = (name) => roles[name] ?? (name === "milestone" ? roles.reviewer : undefined);
  // Two roles may name one model at different thinking levels: a value
  // without a level takes the level of the launch's own role first.
  const byValue = (parsed, name) => {
    const own = entryOf(name);
    if (own?.parsed?.ref === parsed.ref) return own;
    return Object.values(roles).find((entry) => entry.parsed?.ref === parsed.ref);
  };
  // The launch value of a PROJECT.md value: a string, null for the role's
  // default model, or undefined when `value` is none of PROJECT.md's.
  const projectLaunch = (value, name) => {
    const parsed = parseModel(value);
    const entry = parsed && byValue(parsed, name);
    if (!entry) return undefined;
    if (!entry.launch) return null;
    return parsed.level ? value : entry.launch;
  };
  // The launch value for `value` on a launch of role `name`, as above.
  const launchOf = (value, name) => {
    if (value === "inherit") return value;
    if (ROLES.includes(value)) return entryOf(value)?.launch ?? null;
    if (sessionModels.includes(parseModel(value)?.ref)) return value;
    return projectLaunch(value, name);
  };
  // A task's model is what `work.mjs check` accepts: a role PROJECT.md
  // names a model for, or one of its values.
  const taskLaunchOf = (value, name) => {
    if (ROLES.includes(value)) return value in roles ? (roles[value].launch ?? null) : undefined;
    return projectLaunch(value, name);
  };
  const allowed = () => {
    const named = ROLES.filter((role) => entryOf(role)?.launch).map((role) => `${role} (${entryOf(role).launch})`);
    return [...named, "inherit"].join(", ");
  };
  const set = (item, value) => {
    const model = value ?? defaults[item.agent];
    if (model === undefined) delete item.model;
    else item.model = model;
  };

  // A call-level model with `tasks` or `chain` is each item's default:
  // checked once, then moved onto the items that name none, which resolve
  // it for their own role. pi-subagents refuses one on `resume`.
  if (input.action === undefined && list[0].item !== input && input.model !== undefined) {
    const value = String(input.model).trim();
    if (launchOf(value) === undefined) return blocked(input.model, allowed());
    delete input.model;
    for (const { item } of list) if (item.model === undefined) item.model = value;
  }
  for (const { item, task } of list) {
    const name = item.agent === "reviewer" && isMilestone(task) ? "milestone" : item.agent;
    if (item.model !== undefined) {
      const value = launchOf(String(item.model).trim(), name);
      if (value === undefined) return blocked(item.model, allowed());
      set(item, value);
      continue;
    }
    const own = briefTask(task, tasks)?.model;
    // A task's model that check would reject, or an empty one, leaves the
    // role's model.
    set(item, (own && taskLaunchOf(own, name)) || launchOf(name, name));
  }
  return undefined;
}

function blocked(value, allowed) {
  return `subagent: model ${JSON.stringify(value)} is not one of work/PROJECT.md's models. Omit model (each launch gets its task's or its role's model), or name one of: ${allowed}.`;
}

// The work_models tool's text: exact ids of the models this session has a
// key for, filtered by every word of `query`.
export function listModels(registry, sessionModel, query) {
  const available = registry.getAvailable();
  const words = String(query ?? "").toLowerCase().split(/\s+/).filter(Boolean);
  const matches = available.filter((model) => {
    const text = `${refOf(model)} ${model.name ?? ""}`.toLowerCase();
    return words.every((word) => text.includes(word));
  });
  const sessionRef = sessionModel ? refOf(sessionModel) : undefined;
  const lines = matches.slice(0, LIST_LIMIT).map((model) => {
    const facts = [];
    if (model.name && model.name !== model.id) facts.push(model.name);
    if (model.contextWindow) facts.push(`${Math.round(model.contextWindow / 1000)}K context`);
    if (model.cost?.input || model.cost?.output) facts.push(`$${model.cost.input}/$${model.cost.output} per 1M tokens in/out`);
    if (refOf(model) === sessionRef) facts.push("the session model");
    return `- ${refOf(model)}${facts.length > 0 ? ` (${facts.join(", ")})` : ""}`;
  });
  const out = [];
  if (lines.length === 0) out.push(words.length > 0 ? `No available model matches "${query}".` : "No model is available.");
  else out.push(...lines);
  if (matches.length > LIST_LIMIT) out.push(`${matches.length - LIST_LIMIT} more; narrow the query.`);
  if (!available.some((model) => model.provider !== LOCAL_PROVIDER)) {
    out.push(
      "No cloud provider has a key in this session: start it with --cloud and the provider's allowlist (--cloud anthropic) to use cloud models.",
    );
  }
  out.push(
    `Set a role's model in work/PROJECT.md's frontmatter as <role>-model: <provider/id> (roles: ${ROLES.join(", ")}); the thinking level is ${DEFAULT_LEVEL} unless the id ends in :<level>.`,
  );
  return out.join("\n");
}
