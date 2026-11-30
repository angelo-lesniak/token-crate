// A language server over stdio, started for one search and killed after
// it. The server runs in a process group of its own, which `kill` ends with
// every process the server started (typescript-language-server starts
// tsserver), so nothing outlives the search.
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

// The language servers of the shipped language features, and how long each
// may take for a whole question. typescript-language-server answers on a
// 46-file project in about 0.7 s; csharp-ls loads a console project in
// about 3 s. Another server comes from pi-lens's configuration
// (`lsp.servers`, as the odin feature declares OLS).
const BUILTIN = [
  {
    extensions: [".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"],
    command: ["typescript-language-server", "--stdio"],
    // The syntax server answers while the project loads, with the
    // references of the open file only. typescript-language-server 6.1.0
    // leaves tsserver's automatic type acquisition on, which would `npm
    // install` @types packages for a JavaScript project in an egress session.
    initializationOptions: { tsserver: { useSyntaxServer: "never" }, disableAutomaticTypingAcquisition: true },
    deadlineMs: 3000,
  },
  { extensions: [".cs"], command: ["csharp-ls"], deadlineMs: 8000 },
];
const DECLARED_DEADLINE_MS = 3000;
export const LANGUAGE_IDS = {
  ".ts": "typescript",
  ".mts": "typescript",
  ".cts": "typescript",
  ".tsx": "typescriptreact",
  ".js": "javascript",
  ".mjs": "javascript",
  ".cjs": "javascript",
  ".jsx": "javascriptreact",
  ".cs": "csharp",
};

// Every server this container can start for a file extension: those
// pi-lens's configuration declares, then the built-in ones.
export function servers(configPath = process.env.PI_LENS_CONFIG_PATH) {
  const declared = [];
  if (configPath && fs.existsSync(configPath)) {
    const configured = JSON.parse(fs.readFileSync(configPath, "utf8")).lsp?.servers ?? {};
    for (const server of Object.values(configured)) {
      if (server.enabled === false || !Array.isArray(server.extensions)) continue;
      // pi-lens's reading of `command`: a string gets `args` (default
      // --stdio), an array is the program and its arguments.
      const command = Array.isArray(server.command)
        ? [...server.command, ...(server.args ?? [])]
        : [server.command, ...(server.args ?? ["--stdio"])];
      declared.push({ ...server, command, deadlineMs: DECLARED_DEADLINE_MS });
    }
  }
  return [...declared, ...BUILTIN];
}

export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms).unref());
}

// A JSON-RPC connection to the server, started in `root`. Every request
// fails once the server dies, sends an unreadable message, or `fail` is
// called.
export function connect(server, root) {
  const name = server.command[0];
  const child = spawn(name, server.command.slice(1), {
    cwd: root,
    env: { ...process.env, ...(server.env ?? {}) },
    stdio: ["pipe", "pipe", "ignore"],
    detached: true,
  });
  let buffer = Buffer.alloc(0);
  let nextId = 1;
  const pending = new Map();
  const progress = new Set();
  let failure;
  const kill = () => {
    try {
      process.kill(-child.pid, "SIGKILL");
    } catch {
      // The group has ended already, or the server never started.
    }
  };
  const fail = (message) => {
    failure ??= new Error(message);
    for (const { reject } of pending.values()) reject(failure);
    pending.clear();
  };
  child.on("error", (error) =>
    fail(error.code === "ENOENT" ? `${name} is not installed` : `${name}: ${error.message}`),
  );
  child.on("exit", (code, signal) => fail(`${name} exited (${signal ?? code})`));
  child.stdin.on("error", () => {});
  const send = (message) => {
    const body = Buffer.from(JSON.stringify({ jsonrpc: "2.0", ...message }));
    child.stdin.write(Buffer.concat([Buffer.from(`Content-Length: ${body.length}\r\n\r\n`), body]));
  };
  // What a server may ask of its client; anything else gets null.
  const answers = {
    "workspace/configuration": (params) => params.items.map(() => null),
    "workspace/workspaceFolders": () => [{ uri: pathToFileURL(root).href, name: path.basename(root) }],
    "workspace/applyEdit": () => ({ applied: false, failureReason: "this client only reads" }),
  };
  const receive = (message) => {
    if (message.id !== undefined && message.method) {
      send({ id: message.id, result: answers[message.method]?.(message.params) ?? null });
    } else if (message.id !== undefined) {
      const waiter = pending.get(message.id);
      pending.delete(message.id);
      if (!waiter) return;
      if (message.error) waiter.reject(new Error(`${name}: ${message.error.message}`));
      else waiter.resolve(message.result);
    } else if (message.method === "$/progress") {
      const kind = message.params.value?.kind;
      if (kind === "begin") progress.add(message.params.token);
      if (kind === "end") progress.delete(message.params.token);
    }
  };
  child.stdout.on("data", (chunk) => {
    buffer = Buffer.concat([buffer, chunk]);
    try {
      for (;;) {
        const end = buffer.indexOf("\r\n\r\n");
        if (end < 0) return;
        const length = /Content-Length: *(\d+)/i.exec(buffer.subarray(0, end).toString())?.[1];
        if (length === undefined) throw new Error("a message without Content-Length");
        if (buffer.length < end + 4 + Number(length)) return;
        const body = buffer.subarray(end + 4, end + 4 + Number(length)).toString();
        buffer = buffer.subarray(end + 4 + Number(length));
        receive(JSON.parse(body));
      }
    } catch (error) {
      fail(`${name} sent an unreadable message: ${error.message}`);
      kill();
    }
  });
  const request = (method, params) =>
    new Promise((resolve, reject) => {
      if (failure) return reject(failure);
      const id = nextId++;
      pending.set(id, { resolve, reject });
      send({ id, method, params });
    });
  const notify = (method, params) => {
    if (!failure) send({ method, params });
  };
  // Asks again while the answer is empty and the server reports work in
  // progress, which is how a server says it is still loading the project;
  // `fail` ends the wait.
  const ask = async (method, params) => {
    for (;;) {
      const result = await request(method, params);
      const empty = result == null || (Array.isArray(result) && result.length === 0);
      if (!empty || progress.size === 0) return result;
      await sleep(200);
    }
  };
  return { request, notify, ask, fail, kill, loading: () => progress.size > 0 };
}
