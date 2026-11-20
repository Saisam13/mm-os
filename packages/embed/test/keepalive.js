/*
 * DOM-free test for packages/embed/keepalive.js, in the same style as smoke.js: plain Node,
 * the real unmodified source run in a `vm` sandbox, with a fake clock, fake fetch, fake
 * localStorage and a stub document. Ticks are driven by hand through MMOSKeepAlive.tick.
 *
 * Run: node packages/embed/test/keepalive.js  (exits non-zero on any failure)
 */
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const SRC = fs.readFileSync(path.join(__dirname, "..", "keepalive.js"), "utf8");
const MIN = 60 * 1000;
const OS = "https://m-mines.in";
const APP = "https://po.m-mines.in";

function response(status, body) {
  return Promise.resolve({ ok: status >= 200 && status < 300, status, json: () => Promise.resolve(body) });
}

// routes: { renew: () => Promise<response>, session: () => Promise<response> }
function setup({ referrer = "", navType = "navigate", hostname = "po.m-mines.in", storage = {}, routes = {} } = {}) {
  const clock = { now: 1_000_000_000_000 };
  const calls = [];
  const listeners = {};
  const store = Object.assign({}, storage);
  const renewRoute = routes.renew || (() => response(200, { access_token: "tok-" + calls.length, expires_in: 900 }));
  const sessionRoute = routes.session || (() => response(200, { ok: true }));

  const sandbox = {
    URL,
    JSON,
    Math,
    console,
    Date: { now: () => clock.now },
    setInterval: () => 0,
    fetch(url, opts) {
      calls.push({ url, opts: opts || {} });
      if (url === OS + "/api/token/renew") return renewRoute();
      if (url === "/_mmos/session") return sessionRoute();
      return Promise.reject(new Error("unexpected fetch " + url));
    },
    localStorage: {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
    },
    performance: { getEntriesByType: () => [{ type: navType }] },
    location: { hostname, href: "https://" + hostname + "/orders", origin: "https://" + hostname },
    document: {
      referrer,
      hidden: false,
      currentScript: { getAttribute: (n) => (n === "src" ? OS + "/keepalive.js" : null) },
      getElementsByTagName: () => [],
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(SRC, sandbox);

  const ka = sandbox.MMOSKeepAlive;
  return {
    sandbox, ka, calls, store, listeners, clock,
    advance(ms) { clock.now += ms; },
    act() { (listeners.keydown || []).forEach((fn) => fn({})); },
    async tick() { ka.tick(); await settle(); },
  };
}

async function settle() {
  for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
}

const renewCalls = (t) => t.calls.filter((c) => c.url === OS + "/api/token/renew");
const sessionCalls = (t) => t.calls.filter((c) => c.url === "/_mmos/session");

const tests = [];
const run = (name, fn) => tests.push([name, fn]);

run("a page just opened from the tile does not renew at once", async () => {
  const t = setup({ referrer: APP + "/_mmos/accept" });
  await settle();
  assert.strictEqual(t.calls.length, 0);
  assert.ok(t.ka.expiresAt - t.clock.now === 15 * MIN, "fresh pass assumed to run 15 minutes");
});

run("activity after 3 minutes renews: MM OS first, then the service's own session", async () => {
  const t = setup({ referrer: APP + "/_mmos/accept" });
  t.advance(1 * MIN); t.act();
  await t.tick();
  assert.strictEqual(t.calls.length, 0, "pass younger than 3 minutes is left alone");

  t.advance(2 * MIN);
  await t.tick();
  assert.strictEqual(renewCalls(t).length, 1);
  const r = renewCalls(t)[0].opts;
  assert.strictEqual(r.method, "POST");
  assert.strictEqual(r.credentials, "include", "must send the MM OS session cookie");
  assert.strictEqual(r.body, undefined, "no body, so the browser sends it without a preflight");
  assert.strictEqual(r.headers, undefined);

  assert.strictEqual(sessionCalls(t).length, 1);
  const s = sessionCalls(t)[0].opts;
  assert.strictEqual(s.method, "POST");
  assert.strictEqual(s.credentials, "same-origin");
  assert.strictEqual(JSON.parse(s.body).token, "tok-1");
  assert.strictEqual(t.ka.renewals, 1);
  assert.strictEqual(t.ka.expiresAt, t.clock.now + 15 * MIN);
  assert.strictEqual(JSON.parse(t.store["mmos.keepalive"]).expiresAt, t.ka.expiresAt, "shared with other tabs");
});

run("no activity since the last renewal means no renewal", async () => {
  const t = setup({ referrer: APP + "/_mmos/accept" });
  t.advance(5 * MIN);
  await t.tick();
  assert.strictEqual(t.calls.length, 0);
});

run("a long form: steady typing keeps the pass alive for an hour", async () => {
  const t = setup({ referrer: APP + "/_mmos/accept" });
  for (let i = 0; i < 120; i++) {      // 60 minutes in 30 s ticks, typing all along
    t.advance(30 * 1000); t.act();
    await t.tick();
    assert.ok(t.ka.expiresAt > t.clock.now, "pass must never lapse while the person is active");
  }
  assert.strictEqual(t.ka.stopped, null);
  assert.ok(t.ka.renewals >= 15 && t.ka.renewals <= 20, "about one renewal per 3 minutes, got " + t.ka.renewals);
});

run("15 minutes idle: the pass runs out and is not brought back", async () => {
  const t = setup({ referrer: APP + "/_mmos/accept" });
  for (let m = 1; m <= 16; m++) { t.advance(MIN); await t.tick(); }
  assert.strictEqual(t.ka.stopped, "expired");
  t.act();
  await t.tick();
  assert.strictEqual(t.calls.length, 0, "activity after the pass ran out must not renew it");
});

run("unknown pass age (reload, no record) renews straight away", async () => {
  const t = setup({ referrer: APP + "/_mmos/accept", navType: "reload" });
  await settle();
  assert.strictEqual(renewCalls(t).length, 1);
  assert.strictEqual(sessionCalls(t).length, 1);
});

run("a live pass recorded by another tab is reused, not renewed", async () => {
  const now = 1_000_000_000_000;
  const t = setup({ storage: { "mmos.keepalive": JSON.stringify({ issuedAt: now - MIN, expiresAt: now + 14 * MIN }) } });
  await settle();
  assert.strictEqual(t.calls.length, 0);
  assert.strictEqual(t.ka.expiresAt, now + 14 * MIN);
});

run("another tab keeping the pass alive revives a tab that had given up", async () => {
  const t = setup({ referrer: APP + "/_mmos/accept" });
  t.advance(16 * MIN);
  await t.tick();
  assert.strictEqual(t.ka.stopped, "expired");
  t.store["mmos.keepalive"] = JSON.stringify({ issuedAt: t.clock.now - MIN, expiresAt: t.clock.now + 14 * MIN });
  t.act();
  await t.tick();
  assert.strictEqual(t.ka.stopped, null);
});

run("MM OS refusing (signed out / access removed) stops for good", async () => {
  const t = setup({ routes: { renew: () => response(401, { error: "session_expired" }) } });
  await settle();
  assert.strictEqual(t.ka.stopped, "refused");
  assert.strictEqual(sessionCalls(t).length, 0, "nothing handed to the service");
  t.advance(10 * MIN); t.act();
  await t.tick();
  assert.strictEqual(renewCalls(t).length, 1, "no further attempts");
});

run("a service without /_mmos/session stops for good", async () => {
  const t = setup({ routes: { session: () => response(404, {}) } });
  await settle();
  assert.strictEqual(t.ka.stopped, "unsupported");
  assert.strictEqual(t.ka.renewals, 0);
});

run("a redirect from /_mmos/session is not taken for success", async () => {
  const opaque = () => Promise.resolve({ ok: false, status: 0, type: "opaqueredirect", json: () => Promise.reject(new Error("opaque")) });
  const t = setup({ routes: { session: opaque } });
  await settle();
  assert.strictEqual(sessionCalls(t)[0].opts.redirect, "manual", "must not follow redirects");
  assert.strictEqual(t.ka.stopped, "unsupported");
  assert.strictEqual(t.ka.renewals, 0);
  assert.strictEqual(t.store["mmos.keepalive"], undefined, "no renewal recorded");
});

run("a network failure backs off and tries again", async () => {
  let fail = true;
  const t = setup({
    routes: { renew: () => (fail ? Promise.reject(new Error("offline")) : response(200, { access_token: "late", expires_in: 900 })) },
  });
  await settle();
  assert.strictEqual(t.ka.stopped, null);
  assert.strictEqual(t.ka.failures, 1);
  await t.tick();
  assert.strictEqual(renewCalls(t).length, 1, "waits out the back-off");
  fail = false;
  t.advance(61 * 1000); t.act();
  await t.tick();
  assert.strictEqual(renewCalls(t).length, 2);
  assert.strictEqual(t.ka.renewals, 1);
  assert.strictEqual(t.ka.failures, 0);
});

run("does nothing on MM OS's own pages", async () => {
  const t = setup({ hostname: "m-mines.in" });
  await settle();
  assert.strictEqual(t.ka.stopped, "same_origin");
  assert.strictEqual(t.calls.length, 0);
  assert.strictEqual(Object.keys(t.listeners).length, 0);
});

run("is idempotent when included twice", async () => {
  const t = setup({ referrer: APP + "/_mmos/accept" });
  const before = t.ka;
  vm.runInContext(SRC, t.sandbox);
  assert.strictEqual(t.sandbox.MMOSKeepAlive, before);
  assert.strictEqual(t.listeners.keydown.length, 1);
});

(async function main() {
  for (const [name, fn] of tests) {
    try {
      await fn();
      console.log("ok  -", name);
    } catch (e) {
      console.error("FAIL -", name);
      console.error(e);
      process.exitCode = 1;
    }
  }
  console.log(process.exitCode ? "\nkeepalive.js test: FAILED" : "\nkeepalive.js test: all checks passed");
})();
