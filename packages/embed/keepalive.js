/*! MM OS keep-alive — packages/embed/keepalive.js
 * Keeps a service's MM OS pass alive while the person is working in it, and lets it run out
 * after 15 minutes without activity. One file, no build step, no dependencies, no UI.
 * A service includes it once, anywhere in its page:
 *   <script src="https://m-mines.in/keepalive.js" defer></script>
 *
 * Why: opening a tile gives the service a 15-minute pass (a JWT in the service's own
 * cookie, set by /_mmos/accept). Nothing renewed it, so anyone who spent more than 15
 * minutes on a form lost the pass when they pressed submit.
 *
 * What it does:
 *  - Typing, clicking, scrolling, touching or moving the mouse in the page is activity.
 *  - Every 30 s: if there has been activity since the pass was issued and the pass is at
 *    least 3 minutes old, it asks MM OS for a new one (POST {MM OS}/api/token/renew, sent
 *    with the MM OS session cookie) and hands it to the service (POST /_mmos/session),
 *    exactly as the tile's /_mmos/accept page does.
 *  - So the pass outlives the last activity by at least 15 minutes and runs out 15 to about
 *    18 minutes after it. Once it has run out the script stops; reopening the app from MM OS
 *    (or reloading the page) starts a new pass while the MM OS sign-in is still alive.
 *  - It never outlasts the MM OS sign-in, and stops at once when MM OS refuses (signed out,
 *    access removed, PIN change due) or the service has no /_mmos/session.
 * Every pass is still an ordinary 15-minute token: verification and revocation are unchanged.
 * Contract: docs/05-service-integration.md, "Keeping the pass alive".
 */
(function () {
  "use strict";
  if (window.MMOSKeepAlive) return;

  var PASS_MS = 15 * 60 * 1000;        // a pass's lifetime when MM OS does not say otherwise
  var RENEW_AFTER_MS = 3 * 60 * 1000;  // never renew a pass younger than this
  var TICK_MS = 30 * 1000;
  var MAX_BACKOFF_MS = 5 * 60 * 1000;
  // localStorage, not sessionStorage: the pass lives in a cookie every tab of this service
  // shares, so one tab's renewal counts for all of them.
  var STORE_KEY = "mmos.keepalive";

  var scriptEl = document.currentScript || (function () {
    var a = document.getElementsByTagName("script");
    return a[a.length - 1];
  })();
  var OS_ORIGIN = (function () {
    try { return new URL(scriptEl.getAttribute("src"), location.href).origin; }
    catch (e) { return location.origin; }
  })();

  var state = {
    version: "1",
    origin: OS_ORIGIN,
    lastActivity: Date.now(),  // opening the page counts as activity
    issuedAt: 0,               // when the current pass was issued; 0 = unknown
    expiresAt: 0,              // when it runs out; 0 = unknown
    busy: false,
    failures: 0,
    retryAt: 0,
    renewals: 0,
    stopped: null,             // why it gave up: same_origin | expired | refused | unsupported
    tick: tick                 // exposed for debugging and the smoke test
  };
  window.MMOSKeepAlive = state;

  // MM OS's own pages have no pass to keep.
  if (OS_ORIGIN === location.origin) { state.stopped = "same_origin"; return; }

  function load() {
    try {
      var v = JSON.parse(window.localStorage.getItem(STORE_KEY) || "null");
      if (v && typeof v.issuedAt === "number" && typeof v.expiresAt === "number") return v;
    } catch (e) { /* storage blocked or corrupt: behave as if nothing is known */ }
    return null;
  }

  function save(issuedAt, expiresAt) {
    state.issuedAt = issuedAt;
    state.expiresAt = expiresAt;
    try {
      window.localStorage.setItem(STORE_KEY, JSON.stringify({ issuedAt: issuedAt, expiresAt: expiresAt }));
    } catch (e) { /* this tab still remembers it */ }
  }

  // Another tab may have renewed the shared pass since this one last looked.
  function sync(now) {
    var v = load();
    if (v && v.expiresAt > now && v.expiresAt > state.expiresAt) {
      state.issuedAt = v.issuedAt;
      state.expiresAt = v.expiresAt;
    }
  }

  // /_mmos/accept stores a brand-new pass and then location.replace()s to this page.
  function openedFromMmos() {
    try {
      var perf = window.performance;
      var nav = perf && perf.getEntriesByType && perf.getEntriesByType("navigation")[0];
      if (nav && nav.type !== "navigate") return false;  // a reload or back/forward can be much later
      var ref = new URL(document.referrer);
      return ref.origin === location.origin && ref.pathname === "/_mmos/accept";
    } catch (e) { return false; }
  }

  function tick() {
    if (state.busy) return;
    var now = Date.now();
    sync(now);
    // Another tab of this service may have kept the shared pass alive after this one gave up.
    if (state.stopped === "expired" && state.expiresAt > now) state.stopped = null;
    if (state.stopped) return;
    if (state.expiresAt && now >= state.expiresAt) { state.stopped = "expired"; return; }
    if (now < state.retryAt) return;
    if (now - state.lastActivity >= PASS_MS) return;                      // idle: let it run out
    if (state.issuedAt && state.lastActivity <= state.issuedAt) return;   // nothing done since
    if (state.issuedAt && now - state.issuedAt < RENEW_AFTER_MS) return;  // still fresh
    renew(now);
  }

  function renew(startedAt) {
    var STOP = {};
    state.busy = true;
    fetch(OS_ORIGIN + "/api/token/renew", { method: "POST", credentials: "include", cache: "no-store" })
      .then(function (r) {
        if (r.status === 401 || r.status === 403) { state.stopped = "refused"; throw STOP; }
        if (!r.ok) throw new Error("renew " + r.status);  // rate limit or MM OS hiccup: back off
        return r.json();
      })
      .then(function (data) {
        var ttl = typeof data.expires_in === "number" && data.expires_in > 0 ? data.expires_in * 1000 : PASS_MS;
        return fetch("/_mmos/session", {
          method: "POST",
          credentials: "same-origin",
          cache: "no-store",
          // A redirect means this is not the standard seam (a 303 to a login page would
          // otherwise come back as a 200 page and look like success).
          redirect: "manual",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: data.access_token })
        }).then(function (r) {
          if (r.status >= 500) throw new Error("session " + r.status);
          // 404: this service has no standard MM OS seam. 401/403: it refused the pass.
          // A redirect arrives as an opaque response (status 0, not ok).
          if (!r.ok) { state.stopped = "unsupported"; throw STOP; }
          state.renewals += 1;
          state.failures = 0;
          state.retryAt = 0;
          // Timed from before the request, so the estimate never runs past the real expiry.
          save(startedAt, startedAt + ttl);
        });
      })
      .catch(function (e) {
        if (e === STOP) return;
        // Network blip, VPN drop, 429 or 5xx: try again later, backing off. The pass in hand
        // still has at least 12 minutes to run, so a few retries cost nothing.
        state.failures += 1;
        state.retryAt = Date.now() + Math.min(TICK_MS * Math.pow(2, state.failures), MAX_BACKOFF_MS);
      })
      .then(function () { state.busy = false; });
  }

  function touch() { state.lastActivity = Date.now(); }

  var now = Date.now();
  var stored = load();
  if (openedFromMmos()) save(now, now + PASS_MS);
  else if (stored && stored.expiresAt > now) { state.issuedAt = stored.issuedAt; state.expiresAt = stored.expiresAt; }
  // Otherwise the pass's age is unknown, so the first tick renews straight away.

  var EVENTS = ["pointerdown", "keydown", "input", "wheel", "touchstart", "mousemove", "scroll"];
  for (var i = 0; i < EVENTS.length; i++) {
    document.addEventListener(EVENTS[i], touch, { capture: true, passive: true });
  }
  document.addEventListener("visibilitychange", function () { if (!document.hidden) tick(); });
  setInterval(tick, TICK_MS);
  tick();
})();
