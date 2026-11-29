// Appends to the result of an `rg` or `grep` for one identifier the
// references the language server finds on lines the search cannot match,
// such as calls through a renamed import or a re-export. A local model
// searches with `rg` and does not call navigation tools, even when a note
// names them, so the references come where it already looks. search.js
// says which commands qualify, missed.js finds and formats the references.
//
// A failure (no server for the searched files, a server that fails or
// misses its deadline, an abort) leaves the result as it is: the model gets
// the search it ran. One lookup runs at a time, and a server that missed
// its deadline is not started again in the session; a search that comes
// then is skipped. Each search the extension handled is a `refs` entry in
// the session file with its outcome, which the model never reads.
import fs from "node:fs";
import path from "node:path";
import { choose, findMissed, format, hitFiles, listFiles, searchedPaths } from "./missed.js";
import { servers } from "./lsp.js";
import { parseSearch } from "./search.js";

const text = (content) => (content ?? []).flatMap((part) => (part.type === "text" ? [part.text] : [])).join("\n");

// The exit status of a bash result: rg and grep exit 1 when nothing
// matched, 2 on an error.
function exitCode(event) {
  const code = event.structuredContent?.exit_code;
  if (typeof code === "number") return code;
  const status = /Command exited with code (\d+)\s*$/.exec(text(event.content));
  return status ? Number(status[1]) : event.isError ? undefined : 0;
}

// What the language server adds to one search: { outcome, server, groups },
// where outcome is "missed" when groups holds references, "failed" with the
// error, or "skipped" with the reason. `late` maps a server and root that
// missed a deadline to that reason.
async function lookUp(search, event, ctx, root, late) {
  const base = path.resolve(root, search.cd ?? ".");
  const searched = searchedPaths(search, base, root);
  if (!searched) return { outcome: "a path is missing or outside the project" };
  const listed = await listFiles(searched, base, search.excludes ?? [], ctx.signal);
  const output = event.structuredContent?.output ?? text(event.content);
  // A search without hits in files of a server, such as one where every
  // use goes through a renamed import, takes the server of the files it
  // searched.
  const chosen = choose(hitFiles(output, searched, base), servers()) ?? choose([...listed], servers());
  if (!chosen) return { outcome: "no language server for the searched files" };
  const server = chosen.server.command[0];
  const key = `${server}\n${root}`;
  if (late.has(key)) return { outcome: "skipped", server, reason: late.get(key) };
  const found = await findMissed({ search, root, listed, ...chosen, signal: ctx.signal }).catch((error) => {
    if (error.deadline) late.set(key, `missed its deadline earlier in the session: ${error.message}`);
    return { outcome: "failed", error: error.message };
  });
  return { ...found, server };
}

export default function (pi) {
  let running = false;
  const late = new Map();
  pi.on("tool_result", async (event, ctx) => {
    if (event.toolName !== "bash" || event.parentToolCallId) return undefined;
    const search = parseSearch(event.input?.command);
    if (!search || ![0, 1].includes(exitCode(event))) return undefined;
    if (running) {
      pi.appendEntry("refs", { name: search.name, outcome: "skipped", reason: "another lookup was running", ms: 0 });
      return undefined;
    }
    const started = Date.now();
    const root = fs.realpathSync(ctx.cwd);
    running = true;
    // Any failure leaves the search's own result; the entry keeps the reason.
    const { outcome, groups = [], ...rest } = await lookUp(search, event, ctx, root, late)
      .catch((error) => ({ outcome: "failed", error: error.message }))
      .finally(() => {
        running = false;
      });
    const lines = groups.flatMap((group) => group.lines);
    pi.appendEntry("refs", {
      name: search.name,
      outcome,
      ...rest,
      ms: Date.now() - started,
      ...(lines.length > 0
        ? { lines: lines.length, files: [...new Set(lines.map(({ file }) => path.relative(root, file)))] }
        : {}),
    });
    if (outcome !== "missed") return undefined;
    return {
      content: [...event.content, { type: "text", text: format(search, groups, root) }],
      ...(event.structuredContent === undefined ? {} : { structuredContent: event.structuredContent }),
    };
  });
}
