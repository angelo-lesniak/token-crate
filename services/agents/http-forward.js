// Offers an HTTP server that answers on a Unix socket at a published
// loopback port: the model API, or a browser UI. It runs in a container of
// its own, because the server's has no network and so publishes no port.
//
// Any web page open in a browser on this machine can send requests to a
// loopback port, and read the answers when its name resolves to 127.0.0.1
// (DNS rebinding). So a request passes only when its Host, and its Origin
// if it has one, name this machine, and when no Sec-Fetch-Site says that
// another site's page sent it without an Origin. Clients that are not
// browsers send neither Origin nor Sec-Fetch-Site.
//
// Usage: node http-forward.js <socket path> <listen port> [<UI port>]
//   <socket path>: the Unix socket the server answers on.
//   <UI port>:     the published port of a browser UI. Its requests must name
//                  that port too.
"use strict";

const http = require("node:http");
const net = require("node:net");

const RETRY_MS = 20;
const RETRY_LIMIT = 500;

const [socketPath, listenPort, uiPort] = process.argv.slice(2);
if (!listenPort) {
  process.stderr.write("usage: http-forward.js <socket path> <listen port> [<UI port>]\n");
  process.exit(2);
}

// The model API passes under any port, since an SSH tunnel may end on another
// one; llama-server itself refuses an Origin that is not its Host. A UI passes
// under its own alone, or a page of one UI could drive the agent of another.
function isLocal(authority) {
  const [name, port = "80"] = /^(?:127\.0\.0\.1|localhost|\[::1\])(?::(\d+))?$/i.exec(authority) || [];
  return name !== undefined && (uiPort === undefined || port === uiPort);
}

// What is wrong with a request, or null. The Host that is read here is the
// only one that is forwarded: Node drops a second one.
function objection({ url, headers }) {
  const { host = "(none)", origin, "sec-fetch-site": site } = headers;
  // An absolute target (http://name/path) takes precedence over Host.
  if (!url.startsWith("/")) return "a request target that is not a path";
  if (!isLocal(host)) return `Host ${host}, which is no address of this port`;
  // The browser sets Origin, and a page cannot forge it. A local one passes
  // whatever Sec-Fetch-Site says: to the browser, 127.0.0.1 and localhost
  // are different sites. "null" may be any site, from a sandboxed frame.
  if (origin !== undefined) {
    const [, scheme, authority] = /^(https?):\/\/(.*)$/.exec(origin) || [];
    const local = scheme !== undefined && isLocal(authority) && (uiPort === undefined || scheme === "http");
    return local ? null : `Origin ${origin || "(empty)"}, a page of another site`;
  }
  // Without an Origin: a link, an image, or a frame. "none" is an address
  // that the user typed; "same-site" is another port of this machine.
  const passes = uiPort === undefined ? ["none", "same-origin", "same-site"] : ["none", "same-origin"];
  return site === undefined || passes.includes(site) ? null : `Sec-Fetch-Site ${site}, a request from another site's page`;
}

function refusal(reason) {
  const advice = uiPort === undefined ? "use http://127.0.0.1:<port>/" : `open http://127.0.0.1:${uiPort}/`;
  return `TokenCrate: refused ${reason}; ${advice}\n`;
}

// Model output reaches the page of a UI, the model API's own chat UI included:
// a Markdown image or media element whose address names another site would
// make the browser send what the model put in that address there, past the
// containers' missing route out. The browser enforces this policy beside any
// the server sends, so images and media load only from the server itself and
// from data: and blob: addresses.
const POLICY = "img-src 'self' data: blob:; media-src 'self' data: blob:";

function withPolicy(headers) {
  const existing = headers["content-security-policy"];
  return { ...headers, "content-security-policy": existing === undefined ? POLICY : [].concat(existing, POLICY) };
}

// Headers that are not passed on: they describe one connection, and each side
// has its own. Node has answered Expect itself, and trailers are dropped.
const PER_CONNECTION = ["connection", "keep-alive", "transfer-encoding", "trailer", "upgrade", "expect"];

function endToEnd(headers) {
  return Object.fromEntries(Object.entries(headers).filter(([name]) => !PER_CONNECTION.includes(name)));
}

// A Unix socket refuses at once while its server's accept queue is full,
// where TCP would wait.
function dial(done, tries = 0) {
  const socket = net.connect(socketPath);
  const failed = (error) => {
    if (error.code === "EAGAIN" && tries < RETRY_LIMIT) setTimeout(dial, RETRY_MS, done, tries + 1);
    else done(error);
  };
  socket.once("error", failed);
  socket.once("connect", () => {
    socket.off("error", failed);
    done(null, socket);
  });
}

function answer(response, status, text) {
  response.writeHead(status, withPolicy({ "content-type": "text/plain" }));
  response.end(text);
}

function forward(request, response) {
  const reason = objection(request);
  if (reason) {
    answer(response, 403, refusal(reason));
    return;
  }
  const headers = endToEnd(request.headers);
  // Node frames the body anew, but for a GET or DELETE only when told to.
  if (request.headers["transfer-encoding"] !== undefined) headers["transfer-encoding"] = "chunked";
  // One connection per request, closed after it: no bytes of one request
  // can be read as the start of another. This side closes it, once it has
  // the answer: were the server to, Node's last write could fail on the
  // closed socket, and Node would drop the answer that is already there.
  headers.connection = "keep-alive";
  const upstream = http.request(
    { method: request.method, path: request.url, headers, createConnection: (_options, done) => dial(done) },
    (reply) => {
      response.writeHead(reply.statusCode, withPolicy(endToEnd(reply.headers)));
      // An answer may stay silent for long after its headers.
      response.flushHeaders();
      reply.on("error", () => response.destroy());
      reply.pipe(response);
    },
  );
  upstream.on("error", () => {
    if (response.headersSent) response.destroy();
    else answer(response, 502, "TokenCrate: the server behind this port does not answer yet\n");
  });
  request.on("error", () => upstream.destroy());
  // The answer is complete, or the client left and the server stops working
  // on its request. What the server did not read of the body would block the
  // connection's next request.
  response.on("close", () => {
    upstream.destroy();
    upstream.socket?.destroy();
    request.unpipe(upstream);
    request.resume();
  });
  request.pipe(upstream);
}

// A WebSocket handshake becomes a tunnel, also when the server answers it as
// an ordinary request. What follows on the connection is not checked: a page
// can send nothing there but WebSocket messages.
function forwardWebSocket(request, socket, head) {
  socket.on("error", () => {});
  const reason = objection(request);
  if (reason) {
    socket.end(`HTTP/1.1 403 Forbidden\r\ncontent-type: text/plain\r\nconnection: close\r\n\r\n${refusal(reason)}`);
    return;
  }
  dial((error, upstream) => {
    if (error || socket.destroyed) {
      upstream?.destroy();
      socket.destroy();
      return;
    }
    let raw = `${request.method} ${request.url} HTTP/${request.httpVersion}\r\n`;
    for (const [name, value] of Object.entries(request.headers)) {
      for (const item of Array.isArray(value) ? value : [value]) {
        raw += `${name}: ${item}\r\n`;
      }
    }
    upstream.write(raw + "\r\n");
    if (head.length) upstream.write(head);
    socket.pipe(upstream).pipe(socket);
    upstream.on("error", () => {});
    // What the server sent last still goes out.
    upstream.on("close", () => socket.destroySoon());
    socket.on("close", () => upstream.destroy());
  });
}

const options = {
  // An upload may take as long as it needs.
  requestTimeout: 0,
  // A request without a Host gets the refusal above, not Node's bare 400.
  requireHostHeader: false,
  // Any other upgrade is an offer that the server may ignore, such as the
  // HTTP/2 that Java's client offers with every request: an ordinary request.
  shouldUpgradeCallback: ({ headers }) => headers.upgrade.toLowerCase() === "websocket",
};
const server = http.createServer(options, forward);
server.on("upgrade", forwardWebSocket);
server.on("error", (error) => {
  process.stderr.write(`TokenCrate forwarder: ${error.message}\n`);
  // A failed accept costs one connection, not the others.
  if (!server.listening) process.exit(1);
});
server.listen(Number(listenPort), "0.0.0.0", () => {
  process.stdout.write(`TokenCrate forwarder: ${listenPort} -> ${socketPath}\n`);
});
for (const signal of ["SIGTERM", "SIGINT"]) {
  process.on(signal, () => process.exit(0));
}
