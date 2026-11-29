// The project state in work/, in the format the orchestrating skill's
// references/work-tree.md defines: task files with frontmatter (a task's
// optional `model` among it), STATE.md, PROJECT.md's frontmatter, and the
// open entries of BLOCKERS.md. The rules
// are those of the skill's scripts/work.mjs, so the status counts the tasks
// its `status` and `ready` count and a task it rejects is never offered.
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

const STATUSES = ["todo", "doing", "review", "done", "blocked", "dropped"];
const TASK_KEYS = ["id", "title", "status", "area", "deps", "verify"];
const TASK_ID = /^T-\d{3,}$/;
const TASK_FILE = /^(T-\d{3,})-[a-z0-9]+(?:-[a-z0-9]+)*\.md$/;
const SLUG = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;

const unquote = (value) => value.replace(/^"(.*)"$/, "$1").replace(/^'(.*)'$/, "$1");

// undefined for a path that is not a regular file, such as a directory.
function read(file) {
  if (!statSync(file, { throwIfNoEntry: false })?.isFile()) return undefined;
  return readFileSync(file, "utf8").replace(/^\uFEFF/, "");
}

// The `key: value` lines between the first two `---` lines, which must open
// the file; any other line, or a key given twice, throws.
function frontmatter(text) {
  const lines = text.split(/\r?\n/);
  const end = lines.indexOf("---", 1);
  if (lines[0] !== "---" || end < 0) throw new Error("no frontmatter");
  const fields = {};
  for (const line of lines.slice(1, end)) {
    if (!line.trim() || line.trimStart().startsWith("#")) continue;
    const pair = /^([A-Za-z][\w-]*):\s*(.*)$/.exec(line);
    if (!pair || pair[1] in fields) throw new Error(`bad frontmatter line: ${line}`);
    fields[pair[1]] = unquote(pair[2].trim());
  }
  return fields;
}

// A task file work.mjs would reject: undefined when it cannot be read or
// parsed, `valid: false` when a field is wrong. A file removed or replaced
// while the tree is read is skipped like any other rejected file.
function parseTask(file, name) {
  let fields;
  try {
    fields = frontmatter(read(file) ?? "");
  } catch {
    return undefined;
  }
  if (TASK_KEYS.some((key) => !(key in fields))) return undefined;
  const list = /^\[(.*)\]$/.exec(fields.deps);
  const deps = list && (list[1].trim() === "" ? [] : list[1].split(",").map((dep) => unquote(dep.trim())));
  if (!deps || !deps.every((dep) => TASK_ID.test(dep))) return undefined;
  const valid =
    fields.id === TASK_FILE.exec(name)[1] && Boolean(fields.title) && SLUG.test(fields.area) && STATUSES.includes(fields.status);
  return { id: fields.id, title: fields.title, status: fields.status, deps, model: fields.model, valid, name };
}

// The `## B-###` entries whose first `- Status:` line says exactly open.
function openBlockers(text) {
  const statuses = []; // per entry, its first status
  for (const line of text.split(/\r?\n/)) {
    if (line.startsWith("## ")) {
      if (/^## B-\d{3,}(?::|\s|$)/.test(line)) statuses.push(undefined);
      continue;
    }
    const field = /^- ([A-Za-z][\w ]*):\s*(.*)$/.exec(line);
    if (field?.[1] === "Status" && statuses.length > 0) statuses[statuses.length - 1] ??= field[2].trim();
  }
  return statuses.filter((status) => status === "open").length;
}

// A broken PROJECT.md frontmatter, which `work.mjs check` reports, turns
// autopilot off rather than hiding the tasks.
function project(text) {
  try {
    return frontmatter(text);
  } catch {
    return {};
  }
}

// undefined when `cwd` has no work/ directory.
export function readTree(cwd) {
  const root = join(cwd, "work");
  if (!statSync(root, { throwIfNoEntry: false })?.isDirectory()) return undefined;
  const dir = join(root, "tasks");
  const names = statSync(dir, { throwIfNoEntry: false })?.isDirectory() ? readdirSync(dir).sort() : [];
  const tasks = names
    .filter((name) => TASK_FILE.test(name))
    .map((name) => parseTask(join(dir, name), name))
    .filter(Boolean)
    .sort((a, b) => Number(a.id.slice(2)) - Number(b.id.slice(2)) || a.name.localeCompare(b.name));
  return {
    tasks,
    project: project(read(join(root, "PROJECT.md")) ?? ""),
    state: read(join(root, "STATE.md")),
    blockers: openBlockers(read(join(root, "BLOCKERS.md")) ?? ""),
  };
}

// A task is ready when it is todo and every dep is a valid done task. An id
// two files share resolves to neither, so no task waits on the wrong one and
// neither is ready; a dep that names no task keeps a task waiting. Dropped
// tasks leave the total.
export function summarize(tree) {
  const byId = new Map();
  for (const task of tree.tasks) byId.set(task.id, byId.has(task.id) ? null : task);
  const valid = tree.tasks.filter((task) => task.valid);
  const count = (status) => valid.filter((task) => task.status === status).length;
  const done = (id) => byId.get(id)?.valid && byId.get(id).status === "done";
  return {
    ready: valid.filter((task) => task.status === "todo" && byId.get(task.id) === task && task.deps.every(done)),
    review: valid.filter((task) => task.status === "review"),
    doing: count("doing"),
    blocked: count("blocked"),
    done: count("done"),
    total: valid.length - count("dropped"),
    blockers: tree.blockers,
  };
}

// Such as `work: 2 ready, 1 doing, 1 review, 5/12 done, 1 blocker`.
export function statusText(summary) {
  const parts = [`${summary.ready.length} ready`];
  if (summary.doing) parts.push(`${summary.doing} doing`);
  if (summary.review.length) parts.push(`${summary.review.length} review`);
  if (summary.blocked) parts.push(`${summary.blocked} blocked`);
  parts.push(`${summary.done}/${summary.total} done`);
  if (summary.blockers) parts.push(`${summary.blockers} ${summary.blockers === 1 ? "blocker" : "blockers"}`);
  return `work: ${parts.join(", ")}`;
}
