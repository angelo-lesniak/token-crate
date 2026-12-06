// Publishes ports of one agent session or browser UI on loopback
// (`--publish`), and carries the model services' traffic from the default
// network (compose.yaml, llama-forward and judge-forward). It runs in its
// own container because Docker never programs a published port for a
// container that sits only on internal networks. It forwards plain TCP, so
// any protocol passes, and checks nothing about the requests: a published
// app answers every host process, and a web page that rebinds its name to
// 127.0.0.1 (docs/privacy.md says so).
//
// It connects only to its target, on the target's own port, and only to an
// address on one of its own networks. A session's forwarder gets an address
// the wrapper read from the engine after the target started, and dials it
// only once it sits on the target's network. A model service's forwarder
// gets the service's name, looked up for each connection so that it
// follows a recreated container, and dials the answer only on a network
// that is neither loopback nor the one of its default route: that leaves
// `model`, which holds the model services and their forwarders alone,
// whoever answered the name; without a default route, nowhere. It listens on all its addresses, because
// rootless Podman delivers a published connection to any of them. A peer
// on the target's network reaches nothing through it that it does not
// reach directly.
//
// TOKENCRATE_PUBLISH_TARGET: the target's IPv4 address or Compose service name.
// TOKENCRATE_PUBLISH: <host port>:<target port> or <target port>,
// comma-separated; it listens on each target port.
"use strict";

const dns = require("node:dns");
const fs = require("node:fs");
const net = require("node:net");
const os = require("node:os");

const target = process.env.TOKENCRATE_PUBLISH_TARGET || "";
const ports = (process.env.TOKENCRATE_PUBLISH || "").split(",").filter(Boolean).map((pair) => Number(pair.split(":").pop()));
const named = /^[a-z][a-z0-9-]*$/.test(target);
if (!(net.isIPv4(target) || named) || ports.length === 0 || !ports.every((port) => port >= 1 && port <= 65535)) {
  process.stderr.write("port-forward.js needs TOKENCRATE_PUBLISH_TARGET=<IPv4 address or service name> and TOKENCRATE_PUBLISH=<host>:<port>,...\n");
  process.exit(2);
}

function number(address) {
  return address.split(".").reduce((value, part) => value * 256 + Number(part), 0);
}

// The interfaces of the default route (/proc/net/route, destination 0);
// null when the table cannot be read. Either that or a table without a
// default route admits nothing for a name.
function routed() {
  try {
    const rows = fs.readFileSync("/proc/net/route", "utf8").trim().split("\n").slice(1);
    return new Set(rows.map((row) => row.trim().split(/\s+/)).filter((row) => row[1] === "00000000").map((row) => row[0]));
  } catch {
    return null;
  }
}

// Dial only an address on one of the container's networks: started on
// port-publish alone, before `network connect`, the target's address would
// leave by port-publish's route out. A name is dialled only on a network
// without the default route and not on loopback, so no answer, from the
// engine or from a resolver upstream, sends the traffic to the routed
// network, its gateway, or back into this forwarder. An address that
// became the forwarder's own would loop.
function onTargetNetwork(address) {
  const skipped = named ? routed() : new Set();
  if (skipped === null || (named && skipped.size === 0)) return false;
  const entries = Object.entries(os.networkInterfaces()).flatMap(([name, list]) =>
    list.filter((entry) => net.isIPv4(entry.address) && entry.cidr).map((entry) => ({ ...entry, name })),
  );
  return (
    !entries.some((entry) => entry.address === address) &&
    entries.some((entry) => {
      if (named && (entry.internal || skipped.has(entry.name))) return false;
      const size = 2 ** (32 - Number(entry.cidr.split("/")[1]));
      return Math.floor(number(entry.address) / size) === Math.floor(number(address) / size);
    })
  );
}

// Looked up per connection (an address comes back as it is): a client that
// goes meanwhile is no error.
function forward(client, port) {
  client.on("error", () => client.destroy());
  dns.lookup(target, { family: 4 }, (error, address) => dial(client, error ? "" : address, port));
}

function dial(client, address, port) {
  if (client.destroyed || !net.isIPv4(address) || !onTargetNetwork(address)) {
    client.destroy();
    return;
  }
  const upstream = net.connect({ host: address, port, allowHalfOpen: true });
  client.pipe(upstream);
  upstream.pipe(client);
  client.on("error", () => upstream.destroy());
  upstream.on("error", () => client.destroy());
  client.on("close", () => upstream.destroy());
  upstream.on("close", () => client.destroy());
}

for (const port of ports) {
  net.createServer({ allowHalfOpen: true }, (client) => forward(client, port)).listen(port, "0.0.0.0");
}
process.stdout.write(`TokenCrate port forwarder: ${target}, ports ${ports.join(", ")}\n`);
