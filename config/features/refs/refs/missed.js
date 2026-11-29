// The references a text search cannot match: the language server's
// references to every symbol of the searched name, kept where they lie in
// a file the search could match, on a line without that name, as a call
// through a renamed import or a re-export does.
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { LANGUAGE_IDS, connect } from "./lsp.js";

// More symbols of one name than this is a common member name, such as
// `name` or `id`, whose references would bury the search's output.
const MAX_SYMBOLS = 8;
// The appended lines, over all symbols; the rest are counted.
export const MAX_LINES = 20;
const MAX_TEXT = 160;
// The files named in a line that counts the references left out.
const MAX_NAMED = 3;
// Output lines read for the files the search hit.
const MAX_HITS = 400;
// The files listed below the searched paths; a reference in a file past
// the listing is left out.
const MAX_FILES = 20000;
const LIST_MS = 2000;
// A larger file is neither opened nor read: a generated bundle, not a
// source file.
const MAX_FILE_BYTES = 2 * 1024 * 1024;

const below = (parent, file) =>
  file === parent || file.startsWith(parent.endsWith(path.sep) ? parent : parent + path.sep);
// rg skips hidden files, and node_modules holds dependencies, not the project.
const projectFile = (root, file) =>
  below(root, file) &&
  !path
    .relative(root, file)
    .split(path.sep)
    .some((part) => part.startsWith(".") || part === "node_modules");

// The searched paths as real absolute paths, from `base`, the directory the
// search runs in, which is itself when the command names none, or undefined
// when one is missing or outside the project, or `base` is no directory: a
// leading `cd` there failed, so the search did not run.
export function searchedPaths(search, base, root) {
  const realRoot = fs.realpathSync(root);
  if (!fs.statSync(base, { throwIfNoEntry: false })?.isDirectory()) return undefined;
  const paths = [];
  for (const written of search.paths.length > 0 ? search.paths : ["."]) {
    let real;
    try {
      real = fs.realpathSync(path.resolve(base, written));
    } catch {
      return undefined; // the search failed on it too
    }
    if (!below(realRoot, real)) return undefined;
    paths.push(real);
  }
  return paths;
}

// The files rg searches below the searched paths, as a Set of absolute
// paths, at most MAX_FILES, listed in LIST_MS: rg leaves out hidden files,
// what .gitignore, .ignore, and .rgignore ignore, and what the search's
// `excludes` globs exclude, run in `base` as the search was. grep reads
// ignored files, but a reference there stays out too: it could be a local
// secret, and a --cloud session sends it on.
export function listFiles(searched, base, excludes, signal) {
  return new Promise((resolve, reject) => {
    const globs = excludes.flatMap((glob) => ["--glob", glob]);
    const child = spawn("rg", ["--files", ...globs, "--", ...searched], {
      cwd: base,
      stdio: ["ignore", "pipe", "ignore"],
      signal,
      timeout: LIST_MS,
    });
    const files = new Set();
    let rest = "";
    const add = (line) => {
      if (line && files.size < MAX_FILES) files.add(line);
    };
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      const lines = (rest + chunk).split("\n");
      rest = lines.pop();
      lines.forEach(add);
      if (files.size >= MAX_FILES) child.kill("SIGKILL");
    });
    child.on("error", (error) => reject(error.code === "ENOENT" ? new Error("rg is not installed") : error));
    // rg exits 1 when it lists nothing and 2 when it could not read a
    // directory; what it listed holds either way.
    child.on("close", () => {
      add(rest);
      resolve(files);
    });
  });
}

// The files the output names, each a file below a searched path: the one
// file when the search named only a file (no name in front of its lines),
// else the text before the first colon of each line. Lines pi adds, such
// as the exit code, name no file.
export function hitFiles(output, searched, base) {
  if (searched.length === 1 && fs.statSync(searched[0]).isFile()) return output.trim() ? [searched[0]] : [];
  const files = new Set();
  for (const line of output.split("\n").slice(0, MAX_HITS)) {
    const colon = line.indexOf(":");
    if (colon <= 0) continue;
    let file;
    try {
      file = fs.realpathSync(path.resolve(base, line.slice(0, colon)));
    } catch {
      continue;
    }
    if (searched.some((parent) => below(parent, file)) && fs.statSync(file).isFile()) files.add(file);
  }
  return [...files];
}

// Whether the search matches a line: the name as a whole word (-w, \b) or
// anywhere in the line.
export function matches(search, text) {
  if (!search.word) return text.includes(search.name);
  return new RegExp(`(?<![A-Za-z0-9_])${search.name}(?![A-Za-z0-9_])`).test(text);
}

// Whether the search's `grep -v` filters keep a reference. Each pattern is
// tried on the line with the file's absolute path and with its path from
// the project, which holds every form the search could print, so a
// reference goes whenever its line could have gone.
export function kept(search, root, { file, line, text }) {
  const forms = [`${file}:${line + 1}:${text}`, `${path.relative(root, file)}:${line + 1}:${text}`];
  return search.drops.every((pattern) => !forms.some((form) => new RegExp(pattern).test(form)));
}

// The server for the extension most of `files` have, with those files.
export function choose(files, available) {
  const byServer = new Map();
  for (const file of files) {
    const server = available.find((entry) => entry.extensions.includes(path.extname(file).toLowerCase()));
    if (server) byServer.set(server, [...(byServer.get(server) ?? []), file]);
  }
  const [best] = [...byServer].sort((a, b) => b[1].length - a[1].length);
  return best && { server: best[0], files: best[1] };
}

// The lines of a file, or undefined for one over MAX_FILE_BYTES or one
// the search could not read either.
async function readText(file) {
  try {
    if ((await fs.promises.stat(file)).size > MAX_FILE_BYTES) return undefined;
    return (await fs.promises.readFile(file, "utf8")).replace(/^\uFEFF/, "").split(/\r\n|\r|\n/);
  } catch {
    return undefined;
  }
}

function readLines(cache, file) {
  if (!cache.has(file)) cache.set(file, readText(file));
  return cache.get(file);
}

// The position of the name in a symbol's range: servers differ on whether
// the range is the name or the whole declaration.
function namePosition(lines, range, name) {
  const word = new RegExp(`(?<![A-Za-z0-9_$])${name}(?![A-Za-z0-9_$])`, "g");
  for (let line = range.start.line; line <= (range.end?.line ?? range.start.line); line++) {
    word.lastIndex = line === range.start.line ? range.start.character : 0;
    const found = word.exec(lines[line] ?? "");
    if (found) return { line, character: found.index };
  }
  return range.start;
}

// Asks `server`, started in `root`, for the references of every symbol
// named `search.name`, and returns { outcome, groups }: outcome is
// "missed" with groups of { symbol: { file, line }, lines: [{ file, line,
// text }] }, or "none", "no symbol", or "ambiguous" with no groups; a
// reference counts only in a file of `listed`, and `symbol` is undefined
// for a declaration in any other file. Throws when the server
// fails, the server's `deadlineMs` passes (the error then has `deadline`
// set), or `signal` aborts; the server is killed in any case.
export async function findMissed({ search, root, listed, server, files, signal }) {
  const lsp = connect(server, root);
  const lines = new Map();
  const opened = new Set();
  // Whether the file is open, which a file over MAX_FILE_BYTES never is.
  const open = async (file) => {
    if (opened.has(file)) return true;
    const text = await readLines(lines, file);
    if (!text) return false;
    opened.add(file);
    const extension = path.extname(file).toLowerCase();
    lsp.notify("textDocument/didOpen", {
      textDocument: {
        uri: pathToFileURL(file).href,
        languageId: LANGUAGE_IDS[extension] ?? extension.slice(1),
        version: 1,
        text: text.join("\n"),
      },
    });
    return true;
  };
  const { deadlineMs } = server;
  let late = false;
  const timer = setTimeout(() => {
    late = true;
    lsp.fail(lsp.loading() ? `still loading the project after ${deadlineMs} ms` : `no answer in ${deadlineMs} ms`);
  }, deadlineMs);
  const abort = () => lsp.fail("aborted");
  signal?.addEventListener("abort", abort, { once: true });
  try {
    if (signal?.aborted) abort();
    const rootUri = pathToFileURL(root).href;
    await lsp.request("initialize", {
      processId: process.pid,
      rootUri,
      workspaceFolders: [{ uri: rootUri, name: path.basename(root) }],
      initializationOptions: server.initializationOptions,
      capabilities: {
        window: { workDoneProgress: true },
        workspace: { configuration: true, workspaceFolders: true, symbol: {} },
        textDocument: { synchronization: {}, references: {} },
      },
    });
    lsp.notify("initialized", {});
    // A TypeScript project loads when one of its files opens.
    for (const file of files) if (await open(file)) break;
    const found = (await lsp.ask("workspace/symbol", { query: search.name })) ?? [];
    const symbols = found.filter(
      (symbol) =>
        // csharp-ls names a method with its parameters: `Resolve(string region)`.
        symbol.name.replace(/\(.*$/s, "") === search.name &&
        symbol.location?.range &&
        projectFile(root, fileURLToPath(symbol.location.uri)),
    );
    if (symbols.length === 0) return { outcome: "no symbol", groups: [] };
    if (symbols.length > MAX_SYMBOLS) return { outcome: "ambiguous", groups: [] };
    const seen = new Set();
    const groups = [];
    for (const symbol of symbols) {
      const file = fileURLToPath(symbol.location.uri);
      if (!(await open(file))) continue;
      const position = namePosition(await readLines(lines, file), symbol.location.range, search.name);
      const references =
        (await lsp.ask("textDocument/references", {
          textDocument: { uri: symbol.location.uri },
          position,
          context: { includeDeclaration: true },
        })) ?? [];
      const missed = [];
      for (const reference of references) {
        const referenced = fileURLToPath(reference.uri);
        const line = reference.range.start.line;
        const key = `${referenced}:${line}`;
        if (seen.has(key)) continue;
        seen.add(key);
        if (!projectFile(root, referenced) || !listed.has(referenced)) continue;
        const text = (await readLines(lines, referenced))?.[line];
        if (text === undefined || matches(search, text)) continue;
        if (kept(search, root, { file: referenced, line, text })) missed.push({ file: referenced, line, text });
      }
      // The declaration's place only for a file the search could list: an
      // ignored file's path stays out of the result as its lines do.
      const place = listed.has(file) ? { file, line: position.line } : undefined;
      if (missed.length > 0) groups.push({ symbol: place, lines: missed });
    }
    return { outcome: groups.length > 0 ? "missed" : "none", groups };
  } catch (error) {
    if (late) error.deadline = true;
    throw error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
    lsp.kill();
  }
}

const shown = (root, file) => path.relative(root, file) || path.basename(file);

// The note appended to the search's output, in rg's `file:line:text` form,
// with at most MAX_LINES lines, or the search's `head` count when lower.
// The groups after the one that spends that budget are only counted.
export function format(search, groups, root) {
  const out = [];
  let budget = Math.min(MAX_LINES, search.limit ?? MAX_LINES);
  const sorted = groups.map(({ symbol, lines }) => ({
    symbol,
    lines: [...lines].sort((a, b) => a.file.localeCompare(b.file) || a.line - b.line),
  }));
  let index = 0;
  for (; index < sorted.length && budget > 0; index++) {
    const { symbol, lines } = sorted[index];
    out.push(
      `LSP: ${lines.length} ${lines.length === 1 ? "reference" : "references"} to ${search.name} ` +
        (symbol ? `(${shown(root, symbol.file)}:${symbol.line + 1}) ` : "") +
        `under other names, such as renamed imports and ` +
        `re-exports, which this search cannot match:`,
    );
    const listed = lines.slice(0, budget);
    budget -= listed.length;
    for (const { file, line, text } of listed) {
      const trimmed = text.trim();
      const cut = trimmed.length > MAX_TEXT ? `${trimmed.slice(0, MAX_TEXT)}…` : trimmed;
      out.push(`${shown(root, file)}:${line + 1}:${cut}`);
    }
    const rest = lines.slice(listed.length);
    if (rest.length > 0) out.push(`and ${rest.length} more in ${files(root, rest)}`);
  }
  const unshown = sorted.slice(index);
  if (unshown.length > 0) {
    const rest = unshown.flatMap(({ lines }) => lines);
    const symbols = unshown.length === 1 ? "1 other symbol" : `${unshown.length} other symbols`;
    const count = `${rest.length} ${rest.length === 1 ? "reference" : "references"}`;
    out.push(`and ${count} to ${symbols} named ${search.name} in ${files(root, rest)}`);
  }
  return out.join("\n");
}

// The files of `lines`, the first MAX_NAMED by name and the rest counted.
function files(root, lines) {
  const names = [...new Set(lines.map(({ file }) => shown(root, file)))];
  if (names.length <= MAX_NAMED) return names.join(", ");
  const more = names.length - MAX_NAMED;
  return `${names.slice(0, MAX_NAMED).join(", ")} and ${more} other ${more === 1 ? "file" : "files"}`;
}
