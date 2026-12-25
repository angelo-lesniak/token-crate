// Joins loopback TCP ports and Unix sockets, so that containers without a
// network reach each other through sockets in shared volumes. It forwards
// plain bytes, so any TCP protocol passes, and checks nothing about them.
//
// Usage: node shim.js <spec>...
//   in:<port>=<socket>   listens on 127.0.0.1:<port>, dials <socket>
//   out:<socket>=<port>  listens on <socket>, dials 127.0.0.1:<port>, then
//                        [::1]:<port>
//   pub:<port>=<socket>  listens on 0.0.0.0:<port>, dials <socket>
//
// It prints one line per listener. Status 1: a listener could not bind.
// Status 2: a spec is not one of the above.
"use strict";

const fs = require("node:fs");
const net = require("node:net");

const RETRY_MS = 20;
const RETRY_LIMIT = 500;

function parse(spec) {
  const [, kind, port, socket] = /^(in|pub):(\d{1,5})=(\/\S+)$/.exec(spec) || [];
  const [, path, target] = /^out:(\/[^\s=]+)=(\d{1,5})$/.exec(spec) || [];
  const number = Number(port || target);
  if (!(number >= 1 && number <= 65535)) return null;
  if (path) return { listen: { path }, targets: [{ host: "127.0.0.1", port: number }, { host: "::1", port: number }] };
  return { listen: { host: kind === "in" ? "127.0.0.1" : "0.0.0.0", port: number }, targets: [{ path: socket }] };
}

// Closes a connection whose other side failed. A reset tells a TCP peer
// that the answer was cut; an ordinary close would look like its end. A
// Unix socket has no reset, so its peer sees an ordinary close.
function abort(socket) {
  if (socket.remoteFamily) socket.resetAndDestroy();
  else socket.destroy();
}

// Each direction ends on its own (half-close), and a socket whose two
// directions have ended closes itself once its last byte is written, so
// only failures are handled here.
function join(client, upstream) {
  client.pipe(upstream);
  upstream.pipe(client);
  client.on("close", (failed) => {
    if (failed) abort(upstream);
  });
  upstream.on("error", () => {});
  upstream.on("close", (failed) => {
    if (!failed) return;
    // The server ended its answer and then refused more input: the client
    // still gets the whole answer, and what it sends is dropped.
    if (upstream.readableEnded) client.resume();
    else abort(client);
  });
}

function dial(client, targets, tries = 0) {
  if (client.destroyed) return;
  const [target, ...others] = targets;
  const upstream = net.connect({ ...target, allowHalfOpen: true, noDelay: true });
  const failed = (error) => {
    // A Unix socket refuses at once while its server's accept queue is
    // full, where TCP would wait.
    if (error?.code === "EAGAIN" && tries < RETRY_LIMIT) setTimeout(dial, RETRY_MS, client, targets, tries + 1);
    else if (others.length > 0) dial(client, others);
    else abort(client);
  };
  upstream.once("error", failed);
  upstream.once("connect", () => {
    upstream.off("error", failed);
    if (target.port !== undefined && upstream.localPort === target.port) {
      // Nothing listens there, and the kernel gave this connection the
      // target's own port: it is connected to itself.
      upstream.resetAndDestroy();
      failed();
    } else if (client.destroyed) upstream.destroy();
    else join(client, upstream);
  });
}

function serve(spec, { listen, targets }) {
  const server = net.createServer({ allowHalfOpen: true, noDelay: true }, (client) => {
    client.on("error", () => {});
    dial(client, targets);
  });
  server.on("error", (error) => {
    process.stderr.write(`TokenCrate shim: ${spec}: ${error.message}\n`);
    // A failed accept costs one connection, not the others.
    if (!server.listening) process.exit(1);
  });
  if (listen.path) {
    // A shim that was killed leaves its socket file, which blocks the bind.
    try {
      fs.rmSync(listen.path, { force: true });
    } catch (error) {
      process.stderr.write(`TokenCrate shim: ${spec}: ${error.message}\n`);
      process.exit(1);
    }
  }
  server.listen(listen, () => process.stdout.write(`TokenCrate shim: ${spec}\n`));
}

const specs = process.argv.slice(2).map((spec) => [spec, parse(spec)]);
const wrong = specs.find(([, parsed]) => parsed === null);
if (specs.length === 0 || wrong) {
  const reason = wrong ? `bad spec ${wrong[0]}` : "no spec";
  process.stderr.write(`TokenCrate shim: ${reason}; usage: shim.js in:<port>=<socket>|out:<socket>=<port>|pub:<port>=<socket>...\n`);
  process.exit(2);
}
for (const [spec, parsed] of specs) serve(spec, parsed);
