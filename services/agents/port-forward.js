// Publishes ports of one agent session or browser UI on loopback
// (`--publish`). It runs in its own container because Docker never
// programs a published port for a container that sits only on internal
// networks. It forwards plain TCP, so any protocol passes, and checks
// nothing about the requests: a published app answers every host process,
// and a web page that rebinds its name to 127.0.0.1 (docs/privacy.md says so).
//
// It connects only to its target, an address the wrapper read from the
// engine after the target started, so no name is ever looked up, on the
// target's own port, and only once it sits on the target's network. It listens on all its addresses, because rootless
// Podman delivers a published connection to any of them. A peer on the
// target's network reaches nothing through it that it does not reach
// directly.
//
// TOKENCRATE_PUBLISH_TARGET: the target's IPv4 address.
// TOKENCRATE_PUBLISH: <host port>:<target port>, comma-separated; it
// listens on each target port.
"use strict";

const net = require("node:net");
const os = require("node:os");

const target = process.env.TOKENCRATE_PUBLISH_TARGET || "";
const ports = (process.env.TOKENCRATE_PUBLISH || "").split(",").filter(Boolean).map((pair) => Number(pair.split(":")[1]));
if (!net.isIPv4(target) || ports.length === 0 || !ports.every((port) => port >= 1 && port <= 65535)) {
  process.stderr.write("port-forward.js needs TOKENCRATE_PUBLISH_TARGET=<IPv4 address> and TOKENCRATE_PUBLISH=<host>:<port>,...\n");
  process.exit(2);
}

function number(address) {
  return address.split(".").reduce((value, part) => value * 256 + Number(part), 0);
}

// Dial only once the container sits on its target's network: started on
// port-publish alone, before `network connect`, the target's address would
// leave by port-publish's route out. A target address that became the
// forwarder's own would loop.
function onTargetNetwork() {
  const entries = Object.values(os.networkInterfaces())
    .flat()
    .filter((entry) => net.isIPv4(entry.address) && entry.cidr);
  return (
    !entries.some((entry) => entry.address === target) &&
    entries.some((entry) => {
      const size = 2 ** (32 - Number(entry.cidr.split("/")[1]));
      return Math.floor(number(entry.address) / size) === Math.floor(number(target) / size);
    })
  );
}

function forward(client, port) {
  if (!onTargetNetwork()) {
    client.destroy();
    return;
  }
  const upstream = net.connect({ host: target, port, allowHalfOpen: true });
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
