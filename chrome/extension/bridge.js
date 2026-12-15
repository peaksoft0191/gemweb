// gemweb tab mode: the bridge between the local gemweb helper and real Gemini tabs.
// Loaded by background.js. It keeps one native messaging port to the helper (the helper lives as
// long as that port), a small pool of worker tabs that only this file creates, and a queue of jobs.
// Each job is handed to the page driver (content.js) in a worker tab; the page itself talks to
// Google. Nothing here reads or carries sign-in values, and no network request is made from here.
(function () {
  "use strict";
  const G = globalThis;
  const api = G.chrome;
  if (!api || !api.runtime || !api.runtime.connectNative) return;

  const NATIVE = typeof HOST === "string" ? HOST : "com.gemweb.cookies";
  const BRIDGE_V = 1;
  // The bridge_hello version is the capability indicator for passive upload
  // handoff (>=1.6.2). A client can retry a confirmed, unsent visibility_preflight
  // within its original queue deadline. Older drivers and bridges never require it.
  const EXT_VERSION = "1.6.3";
  const UPLOAD_QUEUE_CAP_S = 600;
  const VISIBILITY_TICK_MS = 2000;
  const VISIBLE_ACK = "no free tab for attachments: hidden worker is waiting for the previous previews to clear";
  const TABS_MAX = 4;
  const TAB_LAYOUT = "window";      // "window": all worker tabs in one window; "windows": one window per worker tab
  const NATIVE_MAX = 1048576;
  const FILES_MAX = 10;
  const FILE_MAX_BYTES = 20 * 1048576;
  const JOB_FILES_BYTES = 60 * 1048576;
  const HELLO_TIMEOUT_MS = 5000;
  const JOB_TIMEOUT_S = 600;
  const QUEUE_TIMEOUT_S = 900;
  const NAV_TIMEOUT_MS = 30000;
  const UPLOAD_TIMEOUT_MS = 60000;
  const LEASE_IDLE_MS = 120000;
  const POOL_IDLE_MS = 12 * 3600000;  // the worker tabs and their chats are kept between runs: closed only after 12 h without a job
  const TICK_MS = 250;              // the page driver counts in ms: a shorter tick only shortens its waits
  const CLICK_GAP_MS = 2000;       // actual Send and Try again clicks across all worker pages
  const GRANT_MS = 1000;           // a tick delayed in a sleeping tab cannot spend its slot later
  const SLEPT_MS = 5000;            // this side stood still for longer than that: the PC slept
  const FETCH_GUARD_MS = 45000;     // an image fetch that hands over nothing for this long is given up (the page's own limit for the original is 20 s)
  const PRESEND_MS = 120000;        // from the run order to the send: longer than every wait of the page driver before the send together
  const AFTER_SEND_MS = 30000;      // after the send: the job's own timeout (the page driver ends there by itself) plus this
  // Treat an unconfirmed click as in flight too. A limit in a sibling tab must never cancel a paid draw.
  const SENT_STAGES = ["send_attempted", "sent", "generating", "image", "done"];
  const TAB_COOLDOWN_MS = 60000;   // prefer another warm tab for a minute after a pre-send failure
  const RATE_WAIT_S = 120;         // local stop when the page names no wait, also enforced by Python
  const RATE_CODES = ["rate_limited", "rate_limit", "usage_limit"];
  // Error codes that say nothing about the page's state: the job was ended from outside (cancel,
  // release, the helper left), the page is signed out, or the page itself went away (another page
  // stands there now). They are not counted in tab.fails.
  const NO_BLAME = ["cancelled", "signed_out", "tab_closed", ...RATE_CODES];
  const HEAL_MAX = 4;               // at most this many healing page loads ...
  const HEAL_WINDOW_MS = 1800000;   // ... in this long; past that a marked tab is used as it stands
  const STUCK_MS = 20000;           // a page driver that answered ticks and then says nothing for this long is given up
  const RETRY_MS = 2000;
  const LOAD_GAP_MS = 5000;         // the least time between two page loads this bridge starts
  const REFUSED_RETRY_MS = 600000;  // after "another profile owns the feed": the helper is not asked again sooner
  const STRAY_WAIT_MS = 2000;       // after a Reload: when the worker tabs of the old instance are closed
  const ASPECTS = ["1:1", "9:16", "3:4", "4:3", "16:9"];
  const TEMPORARY = ["off", "prefer", "require"];
  const MODES = ["keep", "hydrogen"];  // the page's mode picker: the configured mode, or left as the page shows it
  // Google's unusual traffic check: only this start of a tab's address is ever looked at
  const SORRY = /^https:\/\/(?:www\.)?google\.com\/sorry\//i;
  const RESULT_FIELDS = ["images", "text", "thoughts", "chat_url", "cid", "temporary", "notes"];

  let port = null;          // the native port to the helper
  let ready = false;        // the helper answered bridge_ready
  let refused = false;      // the helper said another profile owns the feed
  let retried = false;      // the one quick reconnect after a drop was used
  let helloTimer = null;
  let refusedText = "";
  let refusedAt = 0;
  let startedUp = false;    // the browser itself just started: saved tab numbers mean nothing any more
  // tabs: {key, tabId, windowId, lease, leaseAt, job, fresh, fails, driver}. fresh: the address a new
  // tab was made on, or "reload" when the page needs one healing load (a page driver that never
  // ended, a page that refused the driver); null once a job loaded it. fails: page errors in a
  // row. driver: the page driver was put into the page that stands in the tab now.
  const pool = {windowId: null, tabs: []};
  let heals = [];           // when the last healing page loads were started (see mayHeal)
  const jobs = new Map();   // id -> entry (job, probe or fetch), running or queued
  const visibilityPorts = new Map();  // worker -> local heartbeat port, only while an upload waits
  const queue = [];         // entries waiting for a tab, first in first out
  const clicks = new Map(); // one outstanding ready action per job, in ready order
  let clickAfter = 0, clickId = 0;
  const loads = new Map();  // tabId -> page load waiter
  let creating = 0;
  let createChain = Promise.resolve();
  let lastJobAt = Date.now();
  let dropping = false;     // the helper just went away: nothing new is started
  let lastLoadAt = 0;       // when this bridge last started a page load
  let loadChain = Promise.resolve();
  let hold = null;          // {tabId, code, message}: a worker tab left Gemini; nothing runs or loads until it is back or closed
  let rateUntil = 0;       // a page limit applies to the whole browser, even after that tab is closed

  const session = api.storage && api.storage.session;
  const local = api.storage && api.storage.local;

  // ------------------------------------------------------------------ small helpers
  function fault(code, message) {
    const e = new Error(message);
    e.code = code;
    return e;
  }

  // the only two addresses a worker tab is ever sent to, from the account number alone
  function tabUrl(account) {
    if (account === null || account === undefined) return "https://gemini.google.com/app";
    if (Number.isInteger(account) && account >= 0 && account <= 9) return "https://gemini.google.com/u/" + account + "/app";
    return null;
  }

  // the address of a tab when it is Gemini over https, else null. A tab that is anywhere else
  // reports no address at all (the extension may only see Gemini's), which gives null too.
  function geminiUrl(url) {
    try {
      const u = new URL(String(url || ""));
      return u.protocol === "https:" && u.hostname === "gemini.google.com" ? u : null;
    } catch (e) { return null; }
  }

  // whether the page's path is the asked account's: /u/N/... for 1..9; for the browser's first
  // account no /u/ part, or /u/0/
  function pageAccount(pathname) {
    const m = /^\/u\/(\d+)(?:\/|$)/.exec(String(pathname || ""));
    return m ? Number(m[1]) : 0;
  }

  function accountOk(pathname, account) {
    return pageAccount(pathname) === (Number.isInteger(account) ? account : 0);
  }

  // A passive hint, never a reason to select a tab. An activation outside the worker set
  // clears the old selection in that window without looking up or recording the other tab.
  function selectedIn(windowId, tabId) {
    if (!Number.isInteger(windowId) || !Number.isInteger(tabId)) return;
    for (const t of pool.tabs) if (t.windowId === windowId) {
      t.selected = t.tabId === tabId;
      if (!t.selected) t.visible = false;  // a selected tab may still be in a minimized window
    }
  }

  function warmChat(info, at) {
    return !!(at && info.status === "complete" && !info.discarded && chatPath(at.pathname));
  }

  const encoder = typeof TextEncoder === "function" ? new TextEncoder() : null;
  // the size of a message on the native port: UTF-8 bytes of its JSON
  function bytesOf(msg) {
    const json = JSON.stringify(msg);
    return encoder ? encoder.encode(json).length : json.length * 3;
  }

  function send(msg) {
    if (!port) return false;
    try {
      const limit = NATIVE_MAX - 4096;
      if (bytesOf(msg) > limit) {
        if (msg.type === "result" && msg.probe) {
          for (const keep of [150, 40, 0]) {
            for (const k of ["header", "reply", "input", "overlay"]) {
              if (Array.isArray(msg.probe[k])) msg.probe[k] = msg.probe[k].slice(0, keep);
            }
            msg.probe.trimmed = true;
            if (bytesOf(msg) <= limit) break;
          }
        }
        if (bytesOf(msg) > limit) {
          msg = {type: "error", id: msg.id === undefined ? null : msg.id, code: "internal", message: "an answer was too large for the bridge"};
        }
      }
      port.postMessage(msg);
      return true;
    } catch (e) {
      return false;
    }
  }

  function status() {
    if (!local) return;
    const n = pool.tabs.length;
    const busy = pool.tabs.filter(t => t.job).length;
    const stopped = hold || rateHold();
    const text = ready ? "Tab bridge: connected, " + n + (n === 1 ? " worker tab" : " worker tabs") + (n ? " (" + busy + " busy)" : "")
        + (stopped ? "; stopped: " + stopped.message : "")
      : refused ? "Tab bridge: " + (refusedText || "another browser profile owns the gemweb feed")
      : port ? "Tab bridge: connecting to the gemweb helper"
      : "Tab bridge: not connected (the gemweb helper is not running the bridge)";
    try {
      const p = local.set({bridge_status: {connected: ready, text, at: Date.now(), tabs: n, busy}});
      if (p && p.catch) p.catch(() => {});
    } catch (e) { /* storage is gone */ }
  }

  // an older page driver kept two debug records here: they are taken out, nothing writes them any more
  try {
    const p = local && local.remove && local.remove(["gemweb_last_reply", "gemweb_last_links"]);
    if (p && p.catch) p.catch(() => {});
  } catch (e) { /* storage is gone */ }

  // what the extension's own storage held when this worker started, read before anything is saved:
  // the worker tabs of an instance that a Reload ended (see strays)
  const leftover = (async () => {
    if (!local) return null;
    try {
      const got = await local.get("bridge_tabs");
      return (got && got.bridge_tabs) || null;
    } catch (e) { return null; }
  })();

  // the worker tab list is kept twice: in session storage (it survives a worker restart, and the
  // tabs are adopted again), and in local storage (it survives a Reload of the extension, after
  // which the old instance's tabs are closed)
  function persist() {
    try {
      if (session) {
        const p = session.set({bridge_tabs: {
          windowId: pool.windowId,
          tabs: pool.tabs.map(t => ({key: t.key, tabId: t.tabId, windowId: t.windowId, lease: t.lease, leaseAt: t.leaseAt,
            coolUntil: t.coolUntil || 0})),
        }});
        if (p && p.catch) p.catch(() => {});
      }
      if (local) {
        const p = local.set({bridge_tabs: {tabs: pool.tabs.map(t => ({tabId: t.tabId, windowId: t.windowId}))}});
        if (p && p.catch) p.catch(() => {});
      }
    } catch (e) { /* storage is gone */ }
  }

  // small values that must outlive a restart of this worker (session storage)
  function remember(values) {
    try {
      const p = session && session.set(values);
      if (p && p.catch) p.catch(() => {});
    } catch (e) { /* storage is gone */ }
  }

  // After a Reload of the extension (not a browser start, where tab numbers start over): the worker
  // tabs the old instance left open are closed. Only tabs that are still in the window they were
  // made in and still on Gemini; a tab of the owner's is never in that list.
  async function strays() {
    const saved = await leftover;
    if (startedUp || !saved || !Array.isArray(saved.tabs) || !api.tabs) return;
    const ids = [];
    for (const t of saved.tabs.slice(0, 2 * TABS_MAX)) {
      if (!t || !Number.isInteger(t.tabId) || pool.tabs.some(x => x.tabId === t.tabId)) continue;
      try {
        const info = await api.tabs.get(t.tabId);
        if (info && info.windowId === t.windowId && geminiUrl(info.url)) ids.push(t.tabId);
      } catch (e) { /* that tab is gone */ }
    }
    if (startedUp || !ids.length) return;
    try {
      const p = api.tabs.remove(ids);
      if (p && p.catch) p.catch(() => {});
    } catch (e) { /* already closed */ }
    persist();
  }

  // after a worker restart: worker tabs that still exist and are still on Gemini are adopted,
  // their leases are cleared. The one tab that stopped the bridge (see halt) is adopted as it is.
  const restored = (async () => {
    if (!session || !api.tabs) return;
    try {
      const paced = await session.get("bridge_load_at");
      if (paced && Number(paced.bridge_load_at) > 0) lastLoadAt = Math.min(Date.now(), Number(paced.bridge_load_at));
      const pause = await session.get("bridge_rate_until");
      if (pause && Number.isSafeInteger(pause.bridge_rate_until)) rateUntil = pause.bridge_rate_until;
      const last = await session.get("bridge_click_after");
      if (last && Number.isSafeInteger(last.bridge_click_after)) clickAfter = Math.min(last.bridge_click_after, Date.now() + GRANT_MS + CLICK_GAP_MS);
      const healed = await session.get("bridge_heals");
      if (healed && Array.isArray(healed.bridge_heals)) {
        heals = healed.bridge_heals.filter(x => Number(x) > 0).map(x => Math.min(Date.now(), Number(x))).slice(-HEAL_MAX);
      }
      const kept = await session.get("bridge_hold");
      const was = kept && kept.bridge_hold;
      const got = await session.get("bridge_tabs");
      const saved = got && got.bridge_tabs;
      if (!saved || !Array.isArray(saved.tabs)) return;
      for (const t of saved.tabs.slice(0, TABS_MAX)) {
        if (!t || !Number.isInteger(t.tabId) || !/^t[1-4]$/.test(t.key || "")) continue;
        try {
          const info = await api.tabs.get(t.tabId);
          const stopped = !!(info && was && was.tabId === t.tabId && !geminiUrl(info.url));
          if (!info || (!geminiUrl(info.url) && !stopped) || pool.tabs.some(x => x.tabId === t.tabId || x.key === t.key)) continue;
          const at = geminiUrl(info.url);
          pool.tabs.push({key: t.key, tabId: t.tabId, windowId: info.windowId, lease: null, leaseAt: 0, job: null, fresh: null,
            selected: info.active === true, warm: warmChat(info, at),
            account: at ? pageAccount(at.pathname) : undefined, coolUntil: Math.min(Number(t.coolUntil) || 0, Date.now() + TAB_COOLDOWN_MS),
            fails: 0, driver: false});
          if (stopped) hold = {tabId: t.tabId, code: "signed_out", message: String(was.message || "the worker tab is not on Gemini").slice(0, 200)};
          if (TAB_LAYOUT === "window" && Number.isInteger(saved.windowId) && info.windowId === saved.windowId) pool.windowId = saved.windowId;
        } catch (e) { /* that tab is gone */ }
      }
      persist();
    } catch (e) { /* nothing saved */ }
  })();

  // ------------------------------------------------------------------ the port to the helper
  async function profile() {
    if (typeof profileId === "function") return profileId();
    const got = await local.get("profile");
    return typeof got.profile === "string" ? got.profile : "unknown-profile";
  }

  function connect() {
    if (port) return;
    let p;
    try {
      p = api.runtime.connectNative(NATIVE);
    } catch (e) {
      status();
      return;
    }
    port = p;
    ready = false;
    p.onMessage.addListener(msg => { if (port === p) gate(() => fromHost(msg)); });
    p.onDisconnect.addListener(() => {
      void (api.runtime.lastError && api.runtime.lastError.message);
      dropped(p);
    });
    profile().then(id => {
      if (port !== p) return;
      p.postMessage({type: "bridge_hello", v: BRIDGE_V, profile: id, version: EXT_VERSION, tabs_max: TABS_MAX});
    }).catch(() => {});
    clearTimeout(helloTimer);
    helloTimer = setTimeout(() => {
      if (port === p && !ready) {
        try { p.disconnect(); } catch (e) { /* already closed */ }
        dropped(p);
      }
    }, HELLO_TIMEOUT_MS);
    status();
  }

  // the helper went away: every job and lease of it is over (its clients are gone too)
  function dropped(p) {
    if (port !== p) return;
    port = null;
    const wasReady = ready;
    ready = false;
    clearTimeout(helloTimer);
    dropping = true;
    for (const e of Array.from(jobs.values())) {
      if (e.cp) { try { e.cp.postMessage({cmd: "cancel"}); } catch (err) { /* tab gone */ } }
      finish(e, null);
    }
    dropping = false;
    queue.length = 0;
    for (const t of pool.tabs) { t.lease = null; t.job = null; }
    persist();
    status();
    if (!refused && (wasReady || !retried)) {
      retried = true;
      setTimeout(connect, RETRY_MS);
    }
  }

  // messages are handled one after another, and only once the saved tab pool was looked at
  let gateChain = restored;
  function gate(fn) {
    gateChain = gateChain.then(fn).catch(e => { console.warn("bridge", e); });
  }

  function fromHost(msg) {
    if (!msg || typeof msg.type !== "string") return;
    switch (msg.type) {
      case "bridge_ready":
        ready = true;
        refused = false;
        retried = false;
        remember({bridge_refused: null});
        clearTimeout(helloTimer);
        status();
        break;
      case "bridge_refused":
        refused = true;
        refusedAt = Date.now();
        refusedText = String(msg.error || "").slice(0, 160);
        remember({bridge_refused: {at: refusedAt, text: refusedText}});
        clearTimeout(helloTimer);
        status();
        break;
      case "ping":
        send({type: "pong", n: msg.n});
        break;
      // while a worker tab is off Gemini (see halt) a new job or probe is answered at once, nothing is started
      case "job": if (ready) return held().then(h => (h ? answerError(msg.id, h.code, h.message, h.timing) : onJob(msg))); break;
      case "file": if (ready) onFile(msg); break;
      case "probe": if (ready) return held().then(h => (h ? answerError(msg.id, h.code, h.message, h.timing) : onProbe(msg))); break;
      case "fetch": if (ready) onFetch(msg); break;
      case "cancel": if (ready) onCancel(msg); break;
      case "release": if (ready) onRelease(msg); break;
      default: break;  // unknown types are ignored
    }
  }

  // ------------------------------------------------------------------ entries
  function answerError(id, code, message, timing) {
    const out = {type: "error", id: id === undefined ? null : id, code, message: String(message || code).slice(0, 200)};
    if (timing) out.timing = timing;
    send(out);
  }

  // An entry got no answer in time and ends with code and message. One that was already in its page
  // counts as hung: its page driver never ended, so the page is told to stop and the tab gets one
  // healing load (see finish).
  function giveUp(e, code, message) {
    if (e.done) return;
    e.hung = !!e.running;
    if (e.cp && e.kind !== "fetch") { try { e.cp.postMessage({cmd: "cancel"}); } catch (err) { /* tab gone */ } }
    finishError(e, code, message + (e.hung && e.step ? " (page step: " + e.step + ")" : ""));
  }

  // the one clock of an entry, set again at each of its phases
  function arm(e, ms, code, message) {
    clearTimeout(e.guard);
    e.guard = setTimeout(() => giveUp(e, code, message), ms);
  }

  // whether one more healing page load may be started now: page loads are what brings up Google's
  // check, so they are counted, and past HEAL_MAX in HEAL_WINDOW_MS a marked tab is used as it stands
  function mayHeal() {
    const t = Date.now();
    heals = heals.filter(x => t - x < HEAL_WINDOW_MS);
    return heals.length < HEAL_MAX;
  }

  function progress(e, stage, detail) {
    if (e.kind !== "job" || e.done || e.stages.has(stage)) return;
    e.stages.add(stage);
    const msg = {type: "progress", id: e.id, lease: e.lease, stage, t: Date.now() / 1000};
    if (detail !== undefined && detail !== null) msg.detail = String(detail).slice(0, 80);
    send(msg);
  }

  // ends an entry exactly once; out is the final message for the helper (null: say nothing)
  function finish(e, out) {
    if (e.done) return;
    e.done = true;
    clicks.delete(e);
    clearInterval(e.tick);
    clearTimeout(e.guard);
    clearTimeout(e.queueTimer);
    clearTimeout(e.visibilityTimer);
    clearTimeout(e.cancelTimer);
    clearTimeout(e.pauseTimer);
    if (e.cp) { try { e.cp.disconnect(); } catch (err) { /* gone */ } e.cp = null; }
    e.chunks = [];
    jobs.delete(e.id);
    const at = queue.indexOf(e);
    if (at >= 0) queue.splice(at, 1);
    const tab = e.tab;
    let changed = false;  // a lease was given back
    if (tab) {
      const w = loads.get(tab.tabId);
      if (w && w.entry === e) w.fail(fault("cancelled", "the job ended while its page loaded"));
      if (tab.job === e.id) tab.job = null;
      tab.leaseAt = Date.now();
      // A job that ended in the page without a result costs no page load: the page driver cleans up
      // by itself at the next job (it stops a reply still drawing, closes a menu left open, removes
      // left attachments, types over the box, starts a new chat with the page's own control), and
      // page loads are what brings up Google's check. A cancel, a release, a helper that left, a
      // failure before the send and a page error code all leave the tab as it is. The tab is marked
      // for one healing load only when its page driver truly stopped answering: it never ended and
      // the job's clock ran out (hung). tab.fails only counts the page errors in a row, for state().
      if (e.kind === "job" && e.running && !e.preflightEnded) {
        if (out && out.type === "result") {
          tab.fails = 0;
          tab.coolUntil = 0;
          if (tab.fresh === "reload") tab.fresh = null;  // the page works: a load that was put off is not needed
        } else if (e.hung) {
          tab.fresh = "reload";
        } else if (out && out.type === "error" && !NO_BLAME.includes(out.code)) {
          tab.fails = (tab.fails || 0) + 1;
          if (!e.sent) tab.coolUntil = Date.now() + TAB_COOLDOWN_MS;
        }
      }
      // a probe without a lease gives its tab back; so does a job whose tab was not on Gemini
      if ((e.ownLease || e.dropLease) && tab.lease === e.lease) { tab.lease = null; changed = true; }
    }
    lastJobAt = Date.now();
    if (out) send(out);
    // an image fetch changes nothing that is saved or shown (no job, no lease): nothing is written for it
    if (e.kind !== "fetch" || changed) {
      persist();
      status();
    }
    scan();
  }

  function finishError(e, code, message, timing) {
    const out = {type: "error", id: e.id, code, message: String(message || code).slice(0, 200)};
    if (e.kind === "job" && e.tab) out.tab = e.tab.key;  // which worker tab the job failed in
    if (timing) out.timing = timing;
    finish(e, out);
  }

  function tabOf(lease) {
    return pool.tabs.find(t => t.lease === lease) || null;
  }

  function leaseBusy(lease) {
    for (const e of jobs.values()) if (e.lease === lease && e.kind !== "fetch") return true;
    return false;
  }

  function badId(msg) {
    return typeof msg.id !== "string" || !msg.id || msg.id.length > 80;
  }

  function onJob(msg) {
    if (badId(msg)) return answerError(null, "bad_message", "a job needs an id");
    if (jobs.has(msg.id)) return answerError(msg.id, "duplicate_id", "that id is already running");
    const url = tabUrl(msg.account === undefined ? null : msg.account);
    const files = Array.isArray(msg.files) ? msg.files : [];
    if (typeof msg.lease !== "string" || !msg.lease || msg.lease.length > 80 || typeof msg.prompt !== "string"
        || typeof msg.new_chat !== "boolean" || !url
        || (msg.temporary !== undefined && !TEMPORARY.includes(msg.temporary))
        || (msg.tool !== undefined && msg.tool !== null && msg.tool !== "images")
        || (msg.aspect !== undefined && msg.aspect !== null && !ASPECTS.includes(msg.aspect))
        || (msg.mode !== undefined && msg.mode !== null && !MODES.includes(msg.mode))) {
      return answerError(msg.id, "bad_message", "the job has a missing or wrong field");
    }
    let total = 0;
    for (const f of files) {
      const size = f && Number.isInteger(f.size) ? f.size : -1;
      if (size < 0) return answerError(msg.id, "bad_message", "an attachment has no size");
      total += size;
      if (size > FILE_MAX_BYTES || total > JOB_FILES_BYTES) return answerError(msg.id, "too_large", "the attachments are too large");
    }
    if (files.length > FILES_MAX) return answerError(msg.id, "too_large", "at most " + FILES_MAX + " attachments per message");
    if (leaseBusy(msg.lease)) return answerError(msg.id, "busy", "that lease is already running a job");
    const job = {
      new_chat: msg.new_chat, prompt: msg.prompt,
      files: files.map((f, index) => ({index, name: String(f.name || ""), mime: String(f.mime || ""), size: f.size})),
      temporary: msg.temporary || "off", tool: msg.tool || null, aspect: msg.aspect || null,
      mode: msg.mode || "hydrogen",
      expect: Number.isInteger(msg.expect) && msg.expect > 0 ? msg.expect : 1,
      timeout_s: Number(msg.timeout_s) > 0 ? Number(msg.timeout_s) : JOB_TIMEOUT_S,
    };
    // An older client supplies no budget and keeps the driver's default. Never raise a supplied cap.
    if (msg.redo_max !== undefined) job.redo_max = Number.isInteger(msg.redo_max)
      ? Math.max(0, Math.min(2, msg.redo_max)) : 0;
    const queueSeconds = Number(msg.queue_s) > 0 ? Number(msg.queue_s) : QUEUE_TIMEOUT_S;
    const e = {
      movable: msg.same_tab !== true && msg.any_tab !== false && !tabOf(msg.lease),
      kind: "job", id: msg.id, lease: msg.lease, url, job, navigate: msg.new_chat, stages: new Set(), chunks: [],
      account: msg.account === undefined ? null : msg.account,
      flushed: 0, at: Date.now(), done: false,
      queueMs: (files.length ? Math.min(UPLOAD_QUEUE_CAP_S, queueSeconds) : queueSeconds) * 1000,
      // The clocks of a job, one after the other (see arm and the tick in run): guardMs until the
      // page driver has its order (page loads and putting the driver in); preMs from there to the
      // send (more with attachments); postMs after the send, the job's own timeout plus a margin.
      // A page driver that never ends is so given up about two minutes after its order when it
      // has not sent, and half a minute after the job's own timeout once it has.
      guardMs: 2 * NAV_TIMEOUT_MS + 60000,
      preMs: PRESEND_MS + (files.length ? UPLOAD_TIMEOUT_MS + Math.floor(total / 1048576) * 3000 : 0),
      postMs: job.timeout_s * 1000 + AFTER_SEND_MS,
    };
    jobs.set(e.id, e);
    progress(e, "queued");
    // a new prompt may take any free tab; a message that continues one chat (same_tab true or
    // any_tab false, whichever the client sends) only that chat's own tab, else chat_gone
    place(e, msg.same_tab !== true && msg.any_tab !== false);
  }

  function onFile(msg) {
    const e = jobs.get(msg.id);
    if (!e || e.kind !== "job" || e.done || !Number.isInteger(msg.index) || typeof msg.data !== "string") return;
    e.chunks.push({cmd: "file", index: msg.index, seq: msg.seq, last: msg.last === true, data: msg.data});
    flush(e);
  }

  function flush(e) {
    if (!e.cp || !e.running) return;
    while (e.flushed < e.chunks.length) {
      try { e.cp.postMessage(e.chunks[e.flushed]); } catch (err) { return; }
      e.chunks[e.flushed++] = null;
    }
  }

  function onProbe(msg) {
    if (badId(msg)) return answerError(null, "bad_message", "a probe needs an id");
    if (jobs.has(msg.id)) return answerError(msg.id, "duplicate_id", "that id is already running");
    const url = tabUrl(msg.account === undefined ? null : msg.account);
    if (!url) return answerError(msg.id, "bad_message", "the account must be null or 0 to 9");
    const own = typeof msg.lease !== "string" || !msg.lease;
    const lease = own ? "probe:" + msg.id : msg.lease;
    if (leaseBusy(lease)) return answerError(msg.id, "busy", "that lease is already running a job");
    const e = {
      // "redo" (the look at the newest reply's Redo control) is taken by the page driver as a value of
      // its own; the driver filters the value again, so one it does not know is a plain probe there
      kind: "probe", id: msg.id, lease, ownLease: own, url, open: ["tools", "aspect", "temp", "image", "redo"].includes(msg.open) ? msg.open : null,
      account: msg.account === undefined ? null : msg.account,
      navigate: !tabOf(lease), stages: new Set(), chunks: [], flushed: 0, at: Date.now(), done: false,
      queueMs: (Number(msg.queue_s) > 0 ? Number(msg.queue_s) : QUEUE_TIMEOUT_S) * 1000,
      guardMs: 2 * NAV_TIMEOUT_MS + 60000,
    };
    jobs.set(e.id, e);
    place(e, true);
  }

  function onFetch(msg) {
    if (badId(msg)) return answerError(null, "bad_message", "a fetch needs an id");
    if (jobs.has(msg.id)) return answerError(msg.id, "duplicate_id", "that id is already running");
    if (typeof msg.lease !== "string" || typeof msg.url !== "string" || !msg.url) {
      return answerError(msg.id, "bad_message", "a fetch needs a lease and a url");
    }
    const tab = tabOf(msg.lease);
    if (!tab) return answerError(msg.id, "chat_gone", "that lease has no tab any more");
    const e = {kind: "fetch", id: msg.id, lease: msg.lease, fetchUrl: msg.url, navigate: false, stages: new Set(), chunks: [],
      flushed: 0, at: Date.now(), done: false, guardMs: FETCH_GUARD_MS};
    jobs.set(e.id, e);
    start(e, tab);
  }

  function onCancel(msg) {
    const e = jobs.get(msg.id);
    if (!e || e.done) return;
    clicks.delete(e);
    if (e.cp && e.running) {
      try { e.cp.postMessage({cmd: "cancel"}); } catch (err) { /* tab gone */ }
      e.cancelTimer = setTimeout(() => finishError(e, "cancelled", "cancelled"), 3000);
    } else {
      finishError(e, "cancelled", "cancelled");
    }
  }

  function onRelease(msg) {
    if (typeof msg.lease !== "string") return;
    for (const e of Array.from(jobs.values())) {
      if (e.lease !== msg.lease) continue;
      if (e.cp) { try { e.cp.postMessage({cmd: "cancel"}); } catch (err) { /* tab gone */ } }
      finishError(e, "cancelled", "the lease was released");
    }
    const tab = tabOf(msg.lease);
    if (tab) { tab.lease = null; tab.leaseAt = Date.now(); }
    persist();
    status();
    scan();
  }

  // ------------------------------------------------------------------ the tab pool
  // gives the entry its lease's tab, or queues it for a free one
  function place(e, mayLease) {
    expire();
    const tab = tabOf(e.lease);
    if (tab) return start(e, tab);
    if (!mayLease) return finishError(e, "chat_gone", "that chat's tab is gone (the lease ended)");
    queue.push(e);
    e.queueTimer = setTimeout(() => { if (!e.tab) queueTimeout(e); }, e.queueMs);
    scan();
  }

  function expire() {
    const t = Date.now();
    for (const tab of pool.tabs) {
      if (tab.lease && !tab.job && !leaseBusy(tab.lease) && t - tab.leaseAt > LEASE_IDLE_MS) tab.lease = null;
    }
  }

  function queueTimeout(e) {
    if (!e.waitVisible) return finishError(e, "timeout", "no free tab");
    finishError(e, "timeout", VISIBLE_ACK,
      {visibility_preflight:true, visibility_released:false, hidden_tab:true, failed_step:"stepFiles",
        upload_methods:[], upload_want:e.job.files.length, upload_peak:0, upload_preflight:true,
        visibility_wait_ms:Math.max(0, Date.now() - e.at)});
  }

  function upload(e) {
    return e.kind === "job" && e.job.files.length > 0;
  }

  // The first blocked upload constrains only attachment jobs for that account.
  // Its worker does not become usable merely because a generic cooldown ran out.
  function restricted(e) {
    return upload(e) && (e.waitVisible || pool.tabs.some(t => t.previewBlocked && t.account === (e.account || 0)));
  }

  function uploadChoices(e) {
    const usable = pool.tabs.filter(t => t.warm && !t.fresh && !t.previewBlocked && t.account === (e.account || 0));
    const lit = usable.filter(t => t.visible === true && !(t.coolUntil > Date.now()));
    // A healthy visible worker might still be downloading its previous reply.
    // Preserve its lease and wait for release instead of replaying on a hidden page.
    return lit.length ? lit : usable;
  }

  function beforeUpload(e) {
    return upload(e) && !e.done && !e.sent && !e.pause && !e.cancelTimer && !e.noClicks
      && !hold && !rateHold() && !dropping && !e.stages.has("files") && !e.stages.has("typed")
      && !clicks.has(e) && !e.ticket && e.tab && e.tab.job === e.id;
  }

  function tryHandoff(e) {
    if (!e.awaitVisible || !e.movable || e.yieldAsked || !e.cp || !beforeUpload(e) || !e.tab.previewBlocked) return;
    const left = e.at + e.queueMs - Date.now();
    if (left > 0 && !uploadChoices(e).some(t => t !== e.tab && !t.job && !t.lease && !(t.coolUntil > Date.now()))) {
      // A preflight at the tail of a long queue inherits the original wait budget.
      if (!e.visibilityTimer) e.visibilityTimer = setTimeout(() => tryHandoff(e), left);
      return;
    }
    // An offer is not a cancellation. The driver acknowledges only if no typing,
    // attachment handoff or send has begun and the worker remains hidden.
    e.yieldAsked = true;
    try { e.cp.postMessage({cmd:"yield_visible"}); } catch (err) { /* the regular timeout still applies */ }
  }

  function cleanPreflight(e, m) {
    const facts = timingOf(m);
    if (m.code !== "timeout" || m.message !== VISIBLE_ACK || !e.awaitVisible || !e.movable || !beforeUpload(e)
        || facts?.visibility_preflight !== true || facts.hidden_tab !== true || facts.failed_step !== "stepFiles"
        || facts.upload_preflight !== true || facts.upload_want !== e.job.files.length || facts.upload_peak !== 0
        || !Array.isArray(facts.upload_methods) || facts.upload_methods.length || facts.sent_at != null) return false;
    return !["send_attempted", "send_ambiguous", "prior_unconfirmed", "foreign_draft", "composer_reset", "drafted",
      "typed", "type_ms", "upload_ms", "upload_deferred", "upload_hidden", "upload_pending", "reply_kind",
      "rate_limited", "retry_after_s", "redos"].some(k => facts[k]);
  }

  function unwatch(tab) {
    const current = visibilityPorts.get(tab);
    if (!current) return;
    visibilityPorts.delete(tab);
    clearInterval(current.timer);
    try { current.cp.disconnect(); } catch (err) { /* the page is gone */ }
  }

  function visibility(tab, value) {
    if (typeof value !== "boolean" || !pool.tabs.includes(tab)) return;
    if (tab.visible === value && !(value && tab.previewBlocked)) return;
    tab.visible = value;
    if (value) tab.previewBlocked = false;
    scan();
  }

  // The sender may have released a worker while its window was minimized.
  // Reuse the isolated driver's idle heartbeat on that same page. This reads
  // only document visibility, never a draft, and cannot navigate or start a job.
  function watchVisibility() {
    const waiting = dropping || hold || rateHold() ? [] : queue.filter(e => !e.done && restricted(e));
    const want = t => t.previewBlocked && t.driver && t.warm && !t.fresh && !t.lease && !t.job
      && (t.selected || !api.tabs.onActivated) && pool.tabs.includes(t)
      && waiting.some(e => t.account === (e.account || 0));
    for (const t of visibilityPorts.keys()) if (!want(t)) unwatch(t);
    if (!waiting.length) return;
    for (const t of pool.tabs) {
      if (!want(t) || visibilityPorts.has(t)) continue;
      try {
        const cp = api.tabs.connect(t.tabId, {name:"gemweb-tab2"});
        const live = () => visibilityPorts.get(t)?.cp === cp;
        const tick = () => {
          if (!live()) return;
          try { cp.postMessage({cmd:"tick"}); } catch (err) { unwatch(t); }
        };
        visibilityPorts.set(t, {cp, timer:setInterval(tick, VISIBILITY_TICK_MS)});
        cp.onMessage.addListener(m => { if (live() && m?.ev === "alive") visibility(t, m.visible); });
        cp.onDisconnect.addListener(() => {
          void (api.runtime.lastError && api.runtime.lastError.message);
          if (live()) unwatch(t);
        });
        tick();
      } catch (err) { unwatch(t); }  // never inject, reload or open a replacement for a passive check
    }
  }

  function scan() {
    for (const e of jobs.values()) tryHandoff(e);
    if (!queue.length || dropping || hold || rateHold()) { watchVisibility(); return; }
    expire();
    for (const e of queue.slice()) {
      if (e.done || e.tab) continue;
      if (Date.now() - e.at >= e.queueMs) { queueTimeout(e); continue; }
      // Prefer a healthy page of this account. A recent pre-send failure loses to any healthy
      // warm page, but never forces a new tab, a reload or a wait on a one-tab pool.
      if (restricted(e)) e.waitVisible = true;
      const idle = (e.waitVisible ? uploadChoices(e) : pool.tabs).filter(t => !t.lease && !t.job);
      const now = Date.now();
      const cost = t => {
        if (t.fresh === e.url) return 2;  // a load that is already in progress
        if (t.fresh || (t.account !== undefined && t.account !== (e.account || 0))) return 3;
        if (t.coolUntil > now) return 1;
        // Hidden pages sometimes stall while rendering an attachment preview. Break ties
        // only for uploads, after the normal lease, account, load and health checks.
        if (upload(e) && t.warm && t.account === (e.account || 0)) {
          if (t.visible === true) return -2;
          if (t.selected) return -1;
        }
        return 0;
      };
      const free = idle.sort((a, b) => cost(a) - cost(b))[0];
      if (free) {
        queue.splice(queue.indexOf(e), 1);
        free.lease = e.lease;
        start(e, free);
        continue;
      }
      if (e.waitVisible) {
        progress(e, "waiting_visible", "queued");
        continue;
      }
      if (e.making) continue;
      if (pool.tabs.length + creating >= TABS_MAX) continue;
      e.making = true;
      creating++;
      // no tab is opened for an entry that ended or got another tab while it waited for its turn
      createChain = createChain.then(() => ((e.done || e.tab) ? null : createTab(e.url, e))).then(tab => {
        creating--;
        e.making = false;
        if (!tab) { scan(); return; }
        pool.tabs.push(tab);
        if (!e.done && !e.tab && queue.includes(e)) {
          queue.splice(queue.indexOf(e), 1);
          tab.lease = e.lease;
          start(e, tab);
        }
        persist();
        scan();
      }, err => {
        creating--;
        e.making = false;
        // the entry may run in a tab that became free meanwhile: only one still waiting fails here
        if (!e.done && !e.tab) {
          finishError(e, (err && err.code) || "internal",
            err && err.code ? err.message : "could not open a worker tab: " + ((err && err.message) || err));
        }
        else scan();
      });
    }
    watchVisibility();
  }

  // one page load at a time and never two within LOAD_GAP_MS: a burst of page loads brings up
  // Google's check. With an entry: one that ended while it waited takes no turn, and with forTab
  // (the load is a new worker tab for it) neither does one that got another tab meanwhile.
  // Resolves true when the turn was taken.
  function paceLoad(entry, forTab) {
    const turn = loadChain.then(async () => {
      const wait = lastLoadAt + LOAD_GAP_MS - Date.now();
      if (wait > 0) await new Promise(resolve => setTimeout(resolve, wait));
      if (entry && (entry.done || (forTab && (entry.tab || restricted(entry))))) return false;
      if (hold) throw fault(hold.code, hold.message);
      const rate = rateHold();
      if (rate) throw fault(rate.code, rate.message);
      lastLoadAt = Date.now();
      remember({bridge_load_at: lastLoadAt});
      return true;
    });
    loadChain = turn.catch(() => {});
    return turn;
  }

  // what a worker tab that is not on Gemini stands for. Of other pages only the address of Google's
  // check page is visible to the extension; any other page shows no address at all.
  function offGemini(seen) {
    return SORRY.test(String((seen && seen.url) || ""))
      ? fault("signed_out", "Google shows its unusual traffic check in the worker tab")
      : fault("signed_out", "the tab left gemini.google.com (a sign-in page?)");
  }

  // A worker tab is off Gemini. It stays open and stays the pool's: the owner signs in or passes
  // the check in it. Nothing new runs or loads until that tab shows Gemini again or is closed (see
  // held). No page load is made into it. The jobs of the other tabs stop too: one that has not
  // reached a page, or is in its page but has not sent its message yet, ends now with the same
  // error (nothing more goes out to Google). One whose reply is being drawn may finish (it is paid
  // for), but its page is told to press Try again no more ("calm"; a page driver that does not know
  // the word ignores it). Image fetches and probes go on.
  function halt(tab, err) {
    hold = {tabId: tab.tabId, code: err.code, message: err.message};
    remember({bridge_hold: hold});
    stopPending(hold);
  }

  // A request to slow down is unrelated to the URL of any one worker. Do not poll or navigate
  // to clear it. Pass remaining seconds to new clients so they can observe the same deadline.
  function rateHold() {
    const seconds = Math.ceil((rateUntil - Date.now()) / 1000);
    if (seconds <= 0) return null;
    return {code: "rate_limited", message: "Gemini requested a pause. Wait " + seconds + " s before sending more.",
      timing: {retry_after_s: seconds}};
  }

  function pauseForRate(source, m) {
    if (source.localOnly) return; // saving an existing display copy must never renew a pause
    const timing = timingOf(m);
    const reason = source.kind === "fetch" && /^rate_limited(?::(\d+))?$/.exec(String(m.why || m.message || ""));
    if (!RATE_CODES.includes(m.code) && !(timing && (timing.reply_kind === "limit" || timing.rate_limited === true)) && !reason) return;
    const hint = (timing && timing.retry_after_s) || (reason && Number(reason[1]));
    // A request already on the wire can still report a longer wait of its own. A copy echoing
    // the sibling's pause is just the local fallback and must not start a new clock.
    if (source.calmWait && !(hint > source.calmWait)) return;
    const delay = Number.isFinite(hint) && hint > 0 ? Math.ceil(hint) : RATE_WAIT_S;
    const until = Date.now() + delay * 1000;
    rateUntil = Math.max(rateUntil, Number.isSafeInteger(until) ? until : Date.now() + RATE_WAIT_S * 1000);
    remember({bridge_rate_until: rateUntil});
    stopPending(rateHold(), source);
  }

  function stopPending(err, source) {
    const rate = err.code === "rate_limited";
    clicks.clear();
    for (const x of Array.from(jobs.values())) {
      if (x === source) continue;
      if (x.kind === "fetch") {
        if (rate && x.cp) {
          // Let a download already in progress finish the current hop. Subsequent hops may use
          // the existing display copy only. Do not start another clock when the copy arrives.
          x.calmWait = err.timing.retry_after_s;
          try { x.cp.postMessage({cmd: "calm", retry_after_s: err.timing.retry_after_s}); } catch (e) { /* tab gone */ }
        }
        continue;
      }
      if (!x.running) { finishError(x, err.code, err.message, err.timing); continue; }
      if (x.kind !== "job" || !x.cp) continue;
      x.noClicks = true;
      if (x.sent) {
        try { x.cp.postMessage({cmd: "calm"}); } catch (e) { /* tab gone */ }
      } else if (rate) {
        // The click may already have happened on the page while its progress frame is still
        // on the way. Ask the driver to stop only an unsent job, then wait for its acknowledgement.
        x.pause = err;
        if (x.pauseTimer) continue;
        try { x.cp.postMessage({cmd: "cancel", if_unsent: true}); } catch (e) { /* tab gone */ }
        x.pauseTimer = setTimeout(() => {
          if (!x.done && !x.sent && x.pause) finishError(x, x.pause.code, x.pause.message, x.pause.timing);
        }, 3000);
      } else {
        try { x.cp.postMessage({cmd: "cancel"}); } catch (e) { /* tab gone */ }
        finishError(x, err.code, err.message, err.timing);
      }
    }
    status();
  }

  // the stop, or null once the stopped tab is back on Gemini or closed
  async function held() {
    if (!hold) return rateHold();
    const h = hold;
    let back = true;
    try {
      const seen = await api.tabs.get(h.tabId);
      back = !!geminiUrl(seen && seen.url);
    } catch (e) { /* that tab was closed */ }
    if (back && hold === h) {
      hold = null;
      remember({bridge_hold: null});
      const tab = pool.tabs.find(t => t.tabId === h.tabId);
      if (tab) { tab.fresh = null; tab.fails = 0; }  // the owner just loaded it: no second page load
      status();
    }
    return hold || rateHold();
  }

  // a worker tab that cannot be used any more leaves the pool and is closed; a new one is made on demand
  function retire(tab) {
    const at = pool.tabs.indexOf(tab);
    if (at >= 0) pool.tabs.splice(at, 1);
    try {
      const p = api.tabs.remove(tab.tabId);
      if (p && p.catch) p.catch(() => {});
    } catch (err) { /* already closed */ }
  }

  // a new worker tab for the entry, or null when the entry needs none any more
  async function createTab(url, entry) {
    // throws while a tab that left Gemini stops the bridge
    if (!(await paceLoad(entry, true))) return null;
    let info = null, windowId = null;
    if (TAB_LAYOUT === "window" && pool.windowId !== null) {
      const target = pool.windowId;
      try {
        // A user may move our last tab away or add a personal tab to this window. Never
        // add a worker to such a window. Only compare IDs in the dedicated window.
        const ours = new Set(pool.tabs.filter(t => t.windowId === target).map(t => t.tabId));
        const current = api.tabs.query ? await api.tabs.query({windowId: target}) : null;
        if (entry.done || entry.tab || hold || rateHold() || restricted(entry)) return null;
        if (target === pool.windowId && ours.size && (!current || (current.length && current.every(t => ours.has(t.id))))) {
          info = await api.tabs.create({windowId: target, url, active: false});
          windowId = target;
        }
      } catch (e) {
        // A closed worker window is replaced below. Never add to the current browser window.
      }
      if (!info && pool.windowId === target) pool.windowId = null;
    }
    if (!info) {
      // A queued job can be withdrawn while tabs.create is rejecting a closed window.
      if (entry.done || entry.tab || hold || rateHold() || restricted(entry)) return null;
      // Only the first creation asks for minimization. Never change the state of a window
      // the owner may have restored to inspect, and never fall back to opening it visibly.
      const w = await api.windows.create({url, focused: false, type: "normal", state: "minimized"});
      info = w && w.tabs && w.tabs[0];
      if (!info) throw new Error("the new window has no tab");
      windowId = w.id;
      if (TAB_LAYOUT === "window") pool.windowId = w.id;
    }
    try {
      const p = api.tabs.update(info.id, {autoDiscardable: false});
      if (p && p.catch) p.catch(() => {});
    } catch (e) { /* older browser */ }
    const used = new Set(pool.tabs.map(t => t.key));
    const key = ["t1", "t2", "t3", "t4"].find(k => !used.has(k)) || "t" + (pool.tabs.length + 1);
    return {key, tabId: info.id, windowId, lease: null, leaseAt: Date.now(), job: null, fresh: url, fails: 0, driver: false,
      selected: info.active === true, warm: false};
  }

  // waits for the tab's page to finish loading; with navigate it is sent to url first
  function load(e, tab, url, navigate) {
    return new Promise((resolve, reject) => {
      const old = loads.get(tab.tabId);
      if (old) old.fail(fault("cancelled", "another job took the tab"));  // an ended entry's waiter
      const w = {loading: !navigate, entry: e};
      const timer = setTimeout(() => w.fail(fault("timeout", "the Gemini page did not finish loading")), NAV_TIMEOUT_MS);
      const drop = () => { clearTimeout(timer); if (loads.get(tab.tabId) === w) loads.delete(tab.tabId); };
      w.done = () => { drop(); resolve(); };
      w.fail = err => { drop(); reject(err); };
      loads.set(tab.tabId, w);
      if (navigate) {
        api.tabs.update(tab.tabId, {url}).catch(() => w.fail(fault("tab_closed", "the worker tab is gone")));
      } else {
        api.tabs.get(tab.tabId).then(info => { if (info && info.status === "complete") w.done(); },
          () => w.fail(fault("tab_closed", "the worker tab is gone")));
      }
    });
  }

  function start(e, tab) {
    unwatch(tab);
    e.tab = tab;
    clearTimeout(e.queueTimer);
    if (e.kind !== "fetch") tab.job = e.id;
    tab.leaseAt = Date.now();
    e.startedAt = Date.now();
    progress(e, "tab", tab.key);
    arm(e, e.guardMs, "timeout", "the tab gave no answer in time");
    // an image fetch changes nothing that is saved or shown: nothing is written for it
    if (e.kind !== "fetch") {
      persist();
      status();
    }
    launch(e);
  }

  function launch(e) {
    const tab = e.tab;
    run(e).catch(err => {
      // a tab the browser no longer knows, or one that takes no page driver, leaves the pool: else
      // every later job placed on it fails too
      if (err && err.code === "tab_closed" && pool.tabs.includes(tab)) retire(tab);
      finishError(e, (err && err.code) || "internal", (err && err.message) || String(err));
    });
  }

  // the chat page of an account: /app, /app/<chat>, /u/N/app, /u/N/app/<chat>
  function chatPath(pathname) {
    return /^(?:\/u\/\d+)?\/app(?:\/|$)/.test(String(pathname || ""));
  }

  async function run(e) {
    const tab = e.tab;
    const t0 = Date.now();
    let moved = false;
    let info = null;
    const read = async () => {
      try { return await api.tabs.get(tab.tabId); } catch (err) { throw fault("tab_closed", "the worker tab is gone"); }
    };
    // one page load of the tab, in its turn (see paceLoad)
    const go = async () => {
      await paceLoad(e);
      if (e.done) return;
      tab.driver = false;  // the page that held the driver goes away
      await load(e, tab, e.url, true);
      moved = true;
    };
    // The only page loads a job brings: a tab just made, a tab marked for a healing load (its page
    // driver never ended, or the page refused the driver), and (below) a tab on another account or
    // another Gemini page. A new chat is no reason for one, a job that failed before the send or
    // was cancelled is none either, and a tab that is off Gemini is never sent back there: that
    // would be one more page load into a sign-in page or Google's check.
    if (tab.fresh && e.kind !== "fetch") {
      const why = tab.fresh;
      tab.fresh = null;
      if (why === e.url) {
        await load(e, tab, e.url, false);  // just created on this very address: it is loading already
        moved = true;
      } else if (why !== "reload") {
        await go();  // made for another account's address
      } else {
        info = await read();
        if (e.done) return;
        if (geminiUrl(info && info.url)) {
          if (info.status === "loading") { await load(e, tab, e.url, false); moved = true; }  // loading already
          else if (mayHeal()) {
            heals.push(Date.now());
            remember({bridge_heals: heals});
            tab.fails = 0;
            await go();
          } else {
            tab.fresh = "reload";  // too many healing loads lately: used as it stands, the mark stays
          }
        }
      }
      if (e.done) return;
    }
    // Before the page driver goes in, every time: the tab must be on Gemini over https, on the asked
    // account. The owner or the page may have moved it since the last job.
    info = await read();
    if (e.done) return;
    if (!moved && e.kind !== "fetch") {
      // a kept tab is used as it stands when it shows the asked account's chat page. One that is
      // still loading is waited for; one on another account, or for a job on another Gemini page,
      // is sent to the chat page once.
      if (info && info.status === "loading" && geminiUrl(info.url)) {
        // a load that never ends is not waited for twice: the page driver's own bound follows
        try { await load(e, tab, e.url, false); } catch (err) { if (!err || err.code !== "timeout") throw err; }
        if (e.done) return;
        info = await read();
        if (e.done) return;
      }
      const seen = geminiUrl(info && info.url);
      if (seen && (!accountOk(seen.pathname, e.account) || (e.kind === "job" && !chatPath(seen.pathname)))) {
        await go();
        if (e.done) return;
        info = await read();
        if (e.done) return;
      }
    }
    const at = geminiUrl(info && info.url);
    if (!at) {
      if (e.kind === "fetch") {
        e.dropLease = true;
        throw fault("chat_gone", "that chat's tab is not on Gemini any more");
      }
      const err = offGemini(info);
      halt(tab, err);
      throw err;
    }
    if (e.kind !== "fetch" && !accountOk(at.pathname, e.account)) {
      e.dropLease = true;
      throw fault("wrong_account", "Gemini opened another Google account than the one asked for");
    }
    tab.account = pageAccount(at.pathname);  // scheduling hint only, rechecked above on every use
    tab.warm = warmChat(info, at) && info.windowId === tab.windowId;
    if (info.active === true && info.windowId === tab.windowId) selectedIn(tab.windowId, tab.tabId);
    else if (info.active === false) tab.selected = false;
    if (moved) progress(e, "navigated");
    e.navMs = Date.now() - t0;
    // An image fetch comes right after the job that drew the picture: the page that stands in the
    // tab already holds the page driver, so the port is opened at once and the two files are not
    // put in again. When nobody answers that port (see below) the fetch starts over the full way.
    const direct = e.kind === "fetch" && tab.driver === true && !e.again;
    if (!direct) {
      let slow = null;
      try {
        await Promise.race([
          api.scripting.executeScript({target: {tabId: tab.tabId}, files: ["selectors.js", "content.js"], world: "ISOLATED"}),
          new Promise((resolve, reject) => {
            slow = setTimeout(() => reject(fault("tab_closed", "the page driver could not be put into the tab")), NAV_TIMEOUT_MS);
          }),
        ]);
      } catch (err) {
        // the page refused the driver (an error page?): it is loaded before the next job
        if (!(err && err.code)) tab.fresh = "reload";
        throw err;
      } finally {
        clearTimeout(slow);
      }
      tab.driver = true;
      if (e.done) return;
    }
    // "gemweb-tab2": only the page driver just injected answers this name. A driver of an older
    // build that is still listening in a kept page answers "gemweb-tab" only, so it stays out.
    const cp = api.tabs.connect(tab.tabId, {name: "gemweb-tab2"});
    e.cp = cp;
    cp.onMessage.addListener(m => fromPage(e, m));
    cp.onDisconnect.addListener(() => {
      void (api.runtime.lastError && api.runtime.lastError.message);
      if (e.cp === cp) e.cp = null;
      if (e.done) return;
      if (direct && !e.spoke) {
        // the port was opened without putting the driver in and nobody answered it (the page was
        // loaded again since the job): once more, the full way
        e.again = true;
        e.running = false;
        tab.driver = false;
        launch(e);
        return;
      }
      // the page went away under the job: the tab was closed, loaded again, or it left Gemini
      api.tabs.get(tab.tabId).then(seen => {
        if (e.done) return;
        if (e.kind === "fetch" || geminiUrl(seen && seen.url)) return finishError(e, "tab_closed", "the tab went away before the answer");
        const err = offGemini(seen);
        halt(tab, err);
        finishError(e, err.code, err.message);
      }, () => finishError(e, "tab_closed", "the tab went away before the answer"));
    });
    if (e.kind === "job") cp.postMessage({cmd: "run", job: e.job, paced: true});
    else if (e.kind === "probe") cp.postMessage({cmd: "probe", open: e.open});
    else {
      // Keep the paid result available after a limit, using an already displayed blob/data copy.
      const rate = rateHold();
      e.localOnly = !!rate;
      cp.postMessage(rate ? {cmd: "fetch", url: e.fetchUrl, local_only: true, retry_after_s: rate.timing.retry_after_s}
        : {cmd: "fetch", url: e.fetchUrl});
    }
    e.running = true;
    e.heardAt = e.tickAt = e.runAt = Date.now();
    // the whole job from here: the time to the send and the job's own timeout after it. It is set
    // again, shorter, when the page reports the send (see fromPage).
    if (e.kind === "job") arm(e, e.preMs + e.postMs, "timeout", "the tab gave no answer in time");
    flush(e);
    if (e.kind !== "fetch") {
      e.tick = setInterval(() => {
        const t = Date.now();
        if (t - e.tickAt > SLEPT_MS) {  // this side stood still (the PC slept): the page is not blamed
          e.heardAt = t;
          e.runAt += t - e.tickAt;
        }
        e.tickAt = t;
        // A page driver that answers ticks but has not reached the send preMs after its order hangs
        // in one of its steps before the send. Nothing was sent, and the error says so: the client
        // sends the message again by itself. (One that never answers a tick is an older driver and
        // is left to the job's clock.)
        if (e.kind === "job" && e.alive && !e.sent && t - e.runAt > e.preMs) {
          giveUp(e, "send_failed", "the page driver did not reach the send");
          return;
        }
        // a page driver that answers ticks (ev "alive") and then stops answering is frozen or hung:
        // the job fails in seconds and its tab is closed. One that never answers a tick is an
        // older driver and is left to the job's guard.
        if (e.alive && t - e.heardAt > STUCK_MS) {
          retire(tab);
          finishError(e, "tab_closed", "the worker tab stopped answering");
          return;
        }
        if (clicks.size) grantClick();
        try { if (e.cp) e.cp.postMessage({cmd: "tick"}); } catch (err) { /* tab gone */ }
      }, TICK_MS);
    }
  }

  // A slow upload can make several tabs ready at once even if the jobs started seconds apart.
  // A grant is one immediate tick. Until the tab confirms the click, reserve through its expiry.
  function grantClick() {
    const now = Date.now();
    if (now < clickAfter || !ready || dropping || hold || rateHold()) return;
    for (const [e, kind] of clicks) {
      clicks.delete(e);
      if (e.done || !e.cp || e.noClicks || e.cancelTimer || e.pause || (kind === "redo") !== !!e.sent) continue;
      e.ticket = ++clickId;
      e.expires = now + GRANT_MS;
      clickAfter = e.expires + CLICK_GAP_MS;
      remember({bridge_click_after: clickAfter});
      try { e.cp.postMessage({cmd: "tick", grant: kind, ticket: e.ticket, expires: e.expires}); } catch (err) { /* tab gone */ }
      return;
    }
  }

  function fromPage(e, m) {
    if (e.done || !m || typeof m.ev !== "string") return;
    e.heardAt = Date.now();  // any message, also the "alive" answer to a tick
    e.spoke = true;
    if (m.ev === "want" && e.kind === "job" && (m.kind === "send" || m.kind === "redo")) {
      if (!e.noClicks && !e.cancelTimer && !e.pause && !hold && !rateHold() && !(e.ticket && Date.now() <= e.expires)) {
        clicks.set(e, m.kind);
        grantClick();
      }
      return;
    }
    if (m.ev === "grant_done") {
      if (e.ticket && m.ticket === e.ticket && e.ticket === clickId) {
        e.ticket = null;
        clickAfter = m.used === false ? 0 : Date.now() + CLICK_GAP_MS;
        remember({bridge_click_after: clickAfter});
        grantClick();
      }
      return;
    }
    if (m.ev === "need_visible") {
      if (beforeUpload(e) && typeof m.preflight === "boolean" && m.visible !== true) {
        e.tab.previewBlocked = true;
        e.tab.visible = false;
        // Once a handoff may have happened, a late duplicate event cannot undo it.
        if (!m.preflight) e.pendingUpload = true;
        e.awaitVisible = m.preflight && !e.pendingUpload;
        scan();
      }
      return;
    }
    if (m.ev === "alive") {
      e.alive = true;
      if (e.kind !== "fetch") visibility(e.tab, m.visible);
      // a newer page driver says which step it is in: kept for the text of a job that hangs
      if (typeof m.step === "string" || typeof m.step === "number") e.step = String(m.step).slice(0, 40);
      return;
    }
    if (m.ev === "progress") {
      if (typeof m.stage !== "string") return;
      if (upload(e) && (m.stage === "files" || SENT_STAGES.includes(m.stage))) {
        e.awaitVisible = false;
        e.tab.previewBlocked = false;
      }
      if (e.kind === "job" && !e.sent && SENT_STAGES.includes(m.stage)) {
        // the message is out: from here the job's own timeout counts (the page driver ends there by itself)
        e.sent = true;
        if (e.pause) { clearTimeout(e.pauseTimer); e.pause = null; }
        arm(e, e.postMs, "timeout", "the tab gave no answer in time");
      }
      progress(e, m.stage, m.detail);
    } else if (m.ev === "chunk") {
      if (e.kind !== "fetch") return;
      arm(e, FETCH_GUARD_MS, "timeout", "the tab gave no answer in time");  // bytes are flowing: the clock starts again
      const out = {type: "chunk", id: e.id, seq: m.seq, last: m.last === true, data: String(m.data || "")};
      if (m.seq === 0) { out.mime = String(m.mime || ""); out.size = m.size; }
      send(out);
    } else if (m.ev === "result") {
      pauseForRate(e, m);
      const out = {type: "result", id: e.id, ok: true};
      if (e.kind === "job") {
        out.lease = e.lease;
        for (const k of RESULT_FIELDS) if (m[k] !== undefined) out[k] = m[k];
        out.timing = Object.assign({}, timingOf(m) || {}, {queued_ms: e.startedAt - e.at, nav_ms: e.navMs || 0});
        out.tab = e.tab.key;  // which worker tab drew it
      } else if (e.kind === "probe") {
        out.probe = m.probe || {};
      } else {
        out.bytes = m.bytes;
        // a newer page driver says what it handed over: the "original" or the page's display "copy"
        // (and why). An older one says nothing and the fields stay away.
        if (typeof m.source === "string") out.source = m.source.slice(0, 20);
        if (typeof m.why === "string") out.why = m.why.slice(0, 80);
        if (timingOf(m)) out.timing = m.timing;
      }
      finish(e, out);
    } else if (m.ev === "error") {
      if (m.code === "cancelled" && e.pause && !e.sent) {
        return finishError(e, e.pause.code, e.pause.message, Object.assign({}, timingOf(m), e.pause.timing));
      }
      pauseForRate(e, m);
      if (cleanPreflight(e, m)) {
        e.dropLease = true;
        e.preflightEnded = true;
      }
      const code = typeof m.code === "string" ? m.code : "internal";
      // a sign-in link inside the Gemini page: the lease is given back (no later message goes there)
      if (code === "signed_out" && e.kind !== "fetch") e.dropLease = true;
      const out = {type: "error", id: e.id, code, message: String(m.message || code).slice(0, 200)};
      if (e.kind === "job") {
        // what the page driver measured up to the failure (a newer driver sends it along)
        const timing = timingOf(m);
        if (timing) out.timing = Object.assign({}, timing, {queued_ms: e.startedAt - e.at, nav_ms: e.navMs || 0});
        // Only the bridge knows whether this was a movable, unbound lease.
        // The page must never be able to attest that fact on its own.
        if (out.timing?.visibility_preflight === true) out.timing.visibility_released = !!e.preflightEnded;
        out.tab = e.tab.key;
      } else if (timingOf(m)) out.timing = m.timing;
      finish(e, out);
    }
  }

  // the timing object of a page driver message, or null when it has none
  function timingOf(m) {
    return m.timing && typeof m.timing === "object" && !Array.isArray(m.timing) ? m.timing : null;
  }

  // ------------------------------------------------------------------ browser events
  if (api.tabs && api.tabs.onActivated && typeof api.tabs.onActivated.addListener === "function") {
    api.tabs.onActivated.addListener(event => {
      if (!event) return;
      selectedIn(event.windowId, event.tabId);
      if (queue.length && pool.tabs.some(t => t.windowId === event.windowId)) scan();
    });
  }
  if (api.tabs && api.tabs.onUpdated) {
    api.tabs.onUpdated.addListener((tabId, change) => {
      if (!change) return;
      if (change.status === "loading") {
        // a page load: the page that held the page driver is gone (see run, the image fetch)
        const own = pool.tabs.find(t => t.tabId === tabId);
        if (own) {
          unwatch(own);
          own.driver = false; own.account = undefined; own.warm = false;
          own.visible = undefined; own.previewBlocked = false;
        }
      }
      const w = loads.get(tabId);
      if (!w) return;
      if (change.status === "loading") w.loading = true;
      else if (change.status === "complete" && w.loading) w.done();
    });
  }

  if (api.tabs && api.tabs.onRemoved) {
    api.tabs.onRemoved.addListener((tabId, gone) => {
      // the whole worker window is closing: the next tab goes into a new window
      if (gone && gone.isWindowClosing && gone.windowId === pool.windowId) pool.windowId = null;
      if (hold && hold.tabId === tabId) { hold = null; remember({bridge_hold: null}); status(); }  // the stopped tab was closed
      const at = pool.tabs.findIndex(t => t.tabId === tabId);
      if (at < 0) return;
      const tab = pool.tabs[at];
      unwatch(tab);
      pool.tabs.splice(at, 1);
      const w = loads.get(tabId);
      if (w) w.fail(fault("tab_closed", "the worker tab was closed"));
      for (const e of Array.from(jobs.values())) {
        if (e.tab === tab) finishError(e, "tab_closed", "the worker tab was closed");
      }
      persist();
      status();
      scan();
    });
  }

  if (api.windows && api.windows.onRemoved) {
    api.windows.onRemoved.addListener(windowId => {
      if (pool.windowId === windowId) { pool.windowId = null; persist(); }
    });
  }

  // leases that ran out, a pool nobody uses any more, and the reconnect
  function housekeeping() {
    expire();
    if (rateUntil && rateUntil <= Date.now()) {
      rateUntil = 0;
      remember({bridge_rate_until: 0});
      status();
    }
    if (hold) { held().catch(() => {}); return; }  // the stopped tab stays open for the owner: no tab is closed or opened
    if (!jobs.size && !queue.length && !creating && pool.tabs.length && Date.now() - lastJobAt > POOL_IDLE_MS) {
      const ids = pool.tabs.map(t => t.tabId);  // only the tabs this pool made
      pool.tabs.length = 0;
      pool.windowId = null;
      try {
        const p = api.tabs.remove(ids);
        if (p && p.catch) p.catch(() => {});
      } catch (e) { /* already closed */ }
      persist();
      status();
    }
    scan();
  }

  if (api.alarms) {
    api.alarms.onAlarm.addListener(alarm => {
      if (!alarm || alarm.name !== "bridge") return;
      // a helper that said "another profile owns the feed" is asked again only now and then (and on
      // Send now, a browser start or a Reload), not twice a minute
      recalled.then(() => { if (!port && (!refused || Date.now() - refusedAt >= REFUSED_RETRY_MS)) connect(); });
      restored.then(housekeeping);
    });
    Promise.resolve(api.alarms.get("bridge")).then(alarm => {
      if (!alarm || alarm.periodInMinutes !== 0.5) return api.alarms.create("bridge", {periodInMinutes: 0.5});
    }).catch(() => {});
  }
  if (api.runtime.onStartup) api.runtime.onStartup.addListener(() => { startedUp = true; connect(); });
  if (api.runtime.onInstalled) {
    api.runtime.onInstalled.addListener(() => {
      connect();
      setTimeout(() => { strays().catch(() => {}); }, STRAY_WAIT_MS);
    });
  }

  G.__gemwebBridge = {
    connect, tabUrl, housekeeping, strays,
    state: () => ({connected: ready, refused, tabs: pool.tabs.map(t => Object.assign({}, t)), windowId: pool.windowId,
      queued: queue.map(e => e.id), jobs: Array.from(jobs.keys()), stopped: (hold || rateHold() || {}).message || null}),
    constants: {BRIDGE_V, EXT_VERSION, UPLOAD_QUEUE_CAP_S, VISIBILITY_TICK_MS, TABS_MAX, TAB_LAYOUT, LEASE_IDLE_MS, POOL_IDLE_MS, NAV_TIMEOUT_MS, TICK_MS,
      STUCK_MS, LOAD_GAP_MS, FETCH_GUARD_MS, PRESEND_MS, AFTER_SEND_MS, HEAL_MAX, HEAL_WINDOW_MS, TAB_COOLDOWN_MS, RATE_WAIT_S},
  };

  // A worker that starts again has forgotten that the helper refused this profile. The last refusal
  // is read back first, so the helper is not started again before REFUSED_RETRY_MS are over.
  const recalled = (async () => {
    try {
      const got = session ? await session.get("bridge_refused") : null;
      const r = got && got.bridge_refused;
      if (r && !port && Number(r.at) > 0 && Date.now() - Number(r.at) < REFUSED_RETRY_MS) {
        refused = true;
        refusedAt = Number(r.at);
        refusedText = String(r.text || "").slice(0, 160);
        status();
        return;
      }
    } catch (e) { /* nothing saved */ }
    connect();
  })();
})();
