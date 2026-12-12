// Preloaded into every Node process the competitor benchmark starts
// (NODE_OPTIONS=--require .../guard.cjs). Refuses any TCP connection or name lookup
// that is not to the loopback interface, so a tool that ignores the proxy fails with
// an error instead of reaching the network. The fake upstream is on 127.0.0.1.
"use strict";
const net = require("node:net");
const dns = require("node:dns");

globalThis.BENCH_GUARD = true;
const LOCAL = new Set(["localhost", "127.0.0.1", "::1", ""]);
const isLocal = (h) => h === undefined || LOCAL.has(String(h)) || /^127\./.test(String(h));

function refuse(what) {
  const err = new Error(`benchmark net guard: refused ${what}`);
  err.code = "BENCH_NETWORK_BLOCKED";
  return err;
}

const connect = net.Socket.prototype.connect;
net.Socket.prototype.connect = function guardedConnect(...args) {
  const opts = args[0];
  let host;
  if (Array.isArray(opts)) host = opts[0] && opts[0].host;
  else if (opts && typeof opts === "object") host = opts.path ? "" : opts.host;
  else if (typeof opts === "number") host = typeof args[1] === "string" ? args[1] : undefined;
  else if (typeof opts === "string") host = ""; // a unix socket path
  if (!isLocal(host)) {
    const err = refuse(`connection to ${host}`);
    process.nextTick(() => this.destroy(err));
    return this;
  }
  return connect.apply(this, args);
};

const lookup = dns.lookup;
dns.lookup = function guardedLookup(hostname, ...rest) {
  if (!isLocal(hostname)) {
    const cb = rest[rest.length - 1];
    process.nextTick(() => cb(refuse(`name lookup of ${hostname}`)));
    return {};
  }
  return lookup.call(this, hostname, ...rest);
};
