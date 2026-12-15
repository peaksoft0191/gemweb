"use strict";

// A single local background browser. Only gemweb's own isolated profile is opened.
// No public listener, browser debugging port, external URL parameter or login export.
// Each connection has its own leases. Page scripts and picture bytes use the same messages as
// the Brave extension, so both routes share the attachment checks, mode picker and reply logic.
const fs = require("node:fs");
const path = require("node:path");
const net = require("node:net");
const crypto = require("node:crypto");
const {chromium} = require("playwright-core");
const ext = path.resolve(__dirname, "../chrome/extension");
const source = ["selectors.js", "content.js"].map(name => fs.readFileSync(path.join(ext, name), "utf8")).join("\n");
const protocol = 1, maxPages = 4, MiB = 1048576, idleMs = 30 * 60000;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const id = () => crypto.randomBytes(16).toString("hex");
const fault = (code, message, timing) => Object.assign(new Error(message || code), {code, timing});
const expires = async (promise, ms, code) => {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, no) => {
      timer = setTimeout(() => no(fault(code)), ms);
    })]);
  } finally { clearTimeout(timer); }
};
const retryAfter = raw => {
  if (!raw) return 0;
  const seconds = /^\d+$/.test(raw) ? Number(raw) : Math.ceil((Date.parse(raw) - Date.now()) / 1000);
  return seconds > 0 && seconds <= 366 * 86400 ? seconds : 0;
};

// Classify before applying a shared hold. Never export a signed URL, request
// payload, header or account identifier. Unknown Gemini calls stay conservative.
function rateSource(response) {
  const u = new URL(response.url());
  const gemini = u.hostname === "gemini.google.com";
  const images = /(^|\.)googleusercontent\.com$/.test(u.hostname)
    || /(^|\.)usercontent\.google\.com$/.test(u.hostname);
  if (!gemini && !images) return "";
  const req = response.request(), type = req.resourceType();
  if (type === "document") return "navigation";
  if (images && /^\/(?:rd-)?gg-dl\//i.test(u.pathname)) return "download";
  if (gemini && /StreamGenerate/i.test(u.pathname)) return "generation";
  if (["GET", "HEAD"].includes(req.method())) {
    // Browser chrome and account avatars are unrelated to requests for images.
    // Never retry the asset. Never infer a generation quota from its status.
    if (type === "image" && ((gemini && u.pathname === "/favicon.ico") ||
        (images && /^\/(?:a|a-)\//.test(u.pathname)))) return "asset";
    if (gemini && ["font", "stylesheet", "script"].includes(type)
        && /^\/(?:_\/[^/]+\/(?:js|ss)\/|static\/)/.test(u.pathname)) return "asset";
  }
  return images ? "image_host" : "page";
}

function checkUrl(raw) {
  let u;
  try { u = new URL(raw); } catch { throw fault("signed_out"); }
  if ((/(^|\.)google\.com$/.test(u.hostname) && /^\/sorry(?:\/|$)/.test(u.pathname))
      || /(^|\.)recaptcha\.net$/.test(u.hostname)) throw fault("robot_check");
  if (u.origin !== "https://gemini.google.com") throw fault("signed_out");
  if (!/^\/(?:u\/0\/)?app(?:\/|$)/.test(u.pathname)) throw fault("wrong_account");
}

// Run in an isolated browser world. Re-read the current account control at each send gate.
// No full account labels or page content are exported to the host.
function install() {
  const runs = new Map();
  function status() {
    const visible = e => e.getClientRects().length > 0;
    const outsideChat = e => !e.closest("model-response,user-query,message-content,rich-textarea,chat-window,[contenteditable=true]");
    const accountLink = e => e.tagName === "A" && e.origin === "https://accounts.google.com" &&
      e.pathname === "/SignOutOptions" && !e.username && !e.password;
    const links = [...document.querySelectorAll(
      'a[aria-label*="Google Account" i],button[aria-label*="Google Account" i],' +
      'a[href*="accounts.google.com/SignOutOptions"],[data-test-id="account-button"]')]
      .filter(e => outsideChat(e) && (e.tagName !== "A" || accountLink(e)));
    const emails = new Set();
    const collect = (e, attrs) => {
      for (const a of attrs) {
        for (const hit of (e.getAttribute(a) || "").match(/[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}/ig) || []) {
          emails.add(hit.toLowerCase());
        }
      }
    };
    for (const e of links) if (visible(e)) collect(e, ["aria-label", "title", "data-email"]);
    // Gemini's sidebar layout renders an unlabelled avatar. The Google bar still owns
    // the current account label, but hides its duplicate avatar with display:none.
    // Only pair those exact controls. Never trust hidden menu entries or chat text.
    const side = links.filter(e => accountLink(e) && visible(e) && e.closest("sidenav-mavatar-footer"));
    const bar = links.filter(e => accountLink(e) && !visible(e) && e.matches('#gb a[role="button"][aria-label*="Google Account" i]') &&
      visible(e.closest("#gb")) && visible(e.parentElement) && getComputedStyle(e).display === "none");
    let activeAvatar = "";
    if (side.length === 1 && bar.length === 1) {
      // The bar can use an inline placeholder, so its image URL is not identity evidence.
      // The two Google controls must belong to the same default account as /app or /u/0/app.
      const primary = e => new URL(e.href).searchParams.getAll("authuser").every(slot => slot === "0");
      const picture = side[0].querySelector("img");
      if (primary(side[0]) && primary(bar[0]) && picture && visible(picture) && bar[0].querySelector("img")) {
        activeAvatar = picture.getAttribute("src") || "";
        if (activeAvatar) collect(bar[0], ["aria-label"]);
      }
    }
    const sel = globalThis.GEMWEB_SEL.SELECTORS;
    const shown = list => list.some(css => [...document.querySelectorAll(css)].some(visible));
    if (shown(['iframe[src*="/recaptcha/"][title*="challenge" i]', 'form[action*="/sorry/"]'])) return {error: "robot_check"};
    if (shown(sel.signin_link)) return {error:"signed_out"};
    if (emails.size > 1) return {error:"wrong_account"};
    return {editor:shown(sel.editor), email:[...emails][0] || "", activeAvatar};
  }
  let owner = "", ownerAvatar = "";
  globalThis.__gwVerify = async pin => {
    const s = status();
    if (s.error) return s.error;
    if (!s.email) return "account_unavailable";
    const bytes = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s.email)));
    if ([...bytes].map(x => x.toString(16).padStart(2,"0")).join("") !== pin) return "wrong_account";
    if (!s.editor) return "editor_unavailable";
    owner = s.email;
    ownerAvatar = s.activeAvatar;
    return "ready";
  };
  globalThis.__gwStep = (key, cmd, grant) => {
    let r = runs.get(key);
    if (cmd.cmd === "release") {
      if (r) { r.driver.stop(); runs.delete(key); }
      return [];
    }
    if (!r) {
      if (cmd.cmd !== "run" && cmd.cmd !== "fetch") return [];
      r = {events:[], wanted:false, permission:false};
      r.driver = globalThis.__gemwebTab.makeDriver({
        document, window,
        post: event => { if (event.ev !== "alive") r.events.push(event); },
        allowSend: kind => {
          if (r.denied) return false;
          if (!r.permission) {
            if (!r.wanted) r.events.push({ev:"want", kind});
            r.wanted = true;
            return false;
          }
          const s = status();
          const changed = !owner || s.email !== owner || s.activeAvatar !== ownerAvatar;
          if (s.error || changed || !s.editor) {
            r.denied = true;
            const code = !s.email ? "account_unavailable" : changed ? "wrong_account" : "editor_unavailable";
            r.events.push({ev:"error", code:s.error || code});
            return false;
          }
          r.permission = r.wanted = false;
          return true;
        }
      });
      runs.set(key, r);
    }
    r.permission = !!grant;
    if (grant) r.wanted = false;
    r.driver.handle(cmd);
    r.permission = false; // a grant cannot carry across a redraw or a new tick
    return r.events.splice(0, 4);
  };
}

class Page {
  constructor(host, key) {
    this.host = host;
    this.key = key;
    this.badUntil = 0;
    this.lease = null;
    this.busy = 0;
    this.known = new Set();
    this.assetLimits = 0;
    this.lastUsed = 0;
  }
  async call(expression, timeout = 12000) {
    const got = await expires(this.cdp.send("Runtime.evaluate", {
      contextId:this.world, expression, returnByValue:true, awaitPromise:true, timeout
    }), timeout + 1000, "timeout");
    if (got.exceptionDetails) throw fault("driver_error");
    return got.result.value;
  }
  async open(pin) {
    const host = this.host;
    if (!this.page || this.page.isClosed()) {
      await host.navigate(async () => {
        const ctx = await host.browser();
        host.allowed();
        this.page = ctx.pages().find(p => p.url() === "about:blank" && !host.pages.some(w => w.page === p))
          || await ctx.newPage();
        const p = this.page;
        p.on("framenavigated", frame => {
          if (frame !== p.mainFrame() || frame.url() === "about:blank") return;
          try { checkUrl(frame.url()); } catch (e) { host.pause(e.code); }
        });
        p.on("response", response => {
          if (response.status() !== 429) return;
          const source = rateSource(response);
          if (!source) return;
          if (source === "asset") { this.assetLimits++; return; }
          response.headerValue("retry-after").then(value => host.pause("rate_limited", retryAfter(value), source))
            .catch(() => host.pause("rate_limited", 0, source));
        });
        host.allowed();
        const response = await p.goto("https://gemini.google.com/app", {waitUntil:"domcontentloaded", timeout:35000});
        checkUrl(p.url());
        if (response && response.status() === 429) host.pause("rate_limited", retryAfter(await response.headerValue("retry-after")), "navigation");
        host.allowed();
        this.cdp = await ctx.newCDPSession(p);
        const tree = await this.cdp.send("Page.getFrameTree");
        this.world = (await this.cdp.send("Page.createIsolatedWorld", {
          frameId:tree.frameTree.frame.id, worldName:"gemweb-page"
        })).executionContextId;
        await this.call(source + "\n;(" + install.toString() + ")();");
        // Validate once before making another page. A signed-out profile costs one navigation.
        await this.verify(pin);
      });
    } else {
      await this.verify(pin);
    }
  }
  async verify(pin) {
    if (!/^[a-f0-9]{64}$/.test(pin || "")) throw fault("wrong_account");
    const until = Date.now() + 12000;
    let result;
    do {
      this.host.allowed();
      checkUrl(this.page.url());
      result = await this.call("globalThis.__gwVerify(" + JSON.stringify(pin) + ")");
      if (result === "ready") return;
      if (result === "robot_check" || result === "wrong_account") break;
      await sleep(300);
    } while (Date.now() < until);
    throw fault(result);
  }
  step(key, cmd, grant = false) {
    return this.call("globalThis.__gwStep(" + JSON.stringify(key) + "," + JSON.stringify(cmd) + "," + !!grant + ")");
  }
  async drive(entry, cmd, files) {
    const key = id(), host = this.host, fetch = cmd.cmd === "fetch";
    const end = Date.now() + (fetch ? 44000 : (cmd.job.timeout_s + 180) * 1000);
    let events = [], want = false, calmed = false;
    const next = async (message, allow = false) => {
      if (!fetch && !entry.sent && !allow) host.allowed();
      events.push(...await this.step(key, message, allow));
    };
    try {
      await next(cmd);
      for (const file of files || []) {
        if (entry.cancel || events.some(e => e.ev === "error")) break;
        await next(file);
      }
      while (Date.now() < end) {
        if (entry.cancel) throw fault("cancelled");
        checkUrl(this.page.url());
        // Drain progress already returned by the click before deciding whether a sibling's
        // pause should cancel an unsent job. Completed pictures must survive the race.
        if (!fetch && events.some(e => e.ev === "progress" &&
            ["send_attempted", "sent", "generating"].includes(e.stage))) entry.sent = true;
        if (host.hold() && !calmed) {
          calmed = true;
          if (!entry.sent && !fetch) host.allowed();
          await next({cmd:"calm", retry_after_s:host.left()});
        }
        for (const event of events.splice(0)) {
          const {ev, ...m} = event;
          if (ev === "want") { want = true; continue; }
          if (ev === "progress") {
            if (["send_attempted", "sent", "generating"].includes(m.stage)) entry.sent = true;
            entry.say({type:"progress", stage:m.stage, detail:m.detail});
          } else if (ev === "chunk") {
            entry.say({type:"chunk", ...m});
          } else if (ev === "error") {
            if (fetch && cmd.local_only && m.code === "rate_limited" &&
                !(host.hold() && host.code === "rate_limited")) {
              // This request never used the network. A separate sign-in or
              // verification pause cannot prove a new HTTP rate limit.
              throw fault("fetch_blocked", "No readable local copy during an existing pause");
            }
            throw fault(m.code, m.message, m.timing);
          } else if (ev === "result") {
            if (fetch && cmd.local_only && !(host.hold() && host.code === "rate_limited")) {
              if (m.source === "copy" && /^rate_limited/.test(m.why || "")) {
                m.why = m.why.replace(/^rate_limited(?::[0-9]+)?/, "local copy during an existing pause");
              }
              if (m.timing) {
                delete m.timing.rate_limited;
                delete m.timing.retry_after_s;
              }
            }
            if (!cmd.local_only && (m.timing?.rate_limited || m.timing?.reply_kind === "limit" ||
                m.timing?.redo_skipped === "limit" || /^rate_limited/.test(m.why || ""))) {
              host.pause("rate_limited", m.timing?.retry_after_s || Number((m.why || "").split(":")[1]));
            }
            if (!fetch) this.known = new Set((m.images || []).map(i => i.url));
            // Only an observed HTTP response may supply a new deadline here.
            // A text quota with no reset uses the CLI's longer usage-limit wait.
            if (host.hold() && host.code === "rate_limited" && host.rateSource) {
              m.timing = {...m.timing, ...host.rateFacts()};
            }
            return m;
          }
        }
        if (want && !calmed) {
          want = false;
          const granted = await host.permit(entry, async () => {
            entry.possible = true; // a disconnect inside the click has an unknown result
            await next({cmd:"tick"}, true);
          });
          if (!granted) {
            calmed = true;
            await next({cmd:"calm", retry_after_s:host.left()});
          }
        } else {
          await sleep(fetch ? 35 : 180);
          await next({cmd:"tick"});
        }
      }
      throw fault("timeout");
    } finally {
      if (entry.cancel && !fetch) await this.step(key, {cmd:"cancel", if_unsent:true}).catch(() => {});
      await this.step(key, {cmd:"release"}).catch(() => {});
    }
  }
}

class Worker {
  constructor(root, executablePath, prepare = null) {
    this.root = root;
    this.executablePath = executablePath;
    this.prepare = prepare; // isolated local fixtures only, never a wire option
    this.pages = [];
    this.navigation = this.sends = Promise.resolve();
    this.lastNav = this.lastSend = this.blockedUntil = 0;
    this.serial = 0;
    this.clients = new Set();
    this.active = 0;
    this.lastUsed = Date.now();
    this.waiters = new Set();
  }
  async browser() {
    if (!this.launching) {
      this.launching = (async () => {
        const ctx = await chromium.launchPersistentContext(path.join(this.root, "Browser"), {
          executablePath:this.executablePath, headless:true, chromiumSandbox:true,
          timeout:30000, viewport:{width:1280,height:900},
          args:["--no-first-run", "--no-default-browser-check", "--disable-sync"],
          // Brave can restore the last session alongside the new blank page. Keep the
          // dedicated context offline during startup so restored pages cannot send work.
          serviceWorkers:this.prepare ? "block" : "allow", offline:true
        });
        this.ctx = ctx;
        ctx.on("page", page => {
          page.on("dialog", dialog => dialog.dismiss().catch(() => {}));
        });
        ctx.on("close", () => {
          if (this.ctx !== ctx) return;
          this.ctx = this.launching = null;
          if (!this.closing) {
            this.pause("browser_failed");
            for (const p of this.pages) { p.page = null; p.known.clear(); }
          }
        });
        await this.park(ctx);
        if (this.prepare) await this.prepare(ctx);
        else await ctx.setOffline(false);
        return ctx;
      })();
    }
    try { return await this.launching; }
    catch {
      this.launching = null;
      if (this.ctx) await this.ctx.close().catch(() => {});
      throw fault("browser_failed");
    }
  }
  async park(ctx) {
    // Only called at startup or after the last lease ends. This persistent context
    // belongs exclusively to gemweb. Never attach to the normal browser.
    const blank = ctx.pages().find(p => p.url() === "about:blank") || await ctx.newPage();
    for (const p of ctx.pages()) {
      if (p !== blank && !p.isClosed()) await p.close({runBeforeUnload:false});
    }
    if (ctx.pages().length !== 1 || blank.isClosed() || blank.url() !== "about:blank") {
      throw fault("browser_failed");
    }
  }
  async closeBrowser() {
    const ctx = this.ctx;
    if (!ctx) return;
    this.closing = true;
    try {
      await ctx.setOffline(true);
      await this.park(ctx);
    } finally {
      await ctx.close();
    }
  }
  navigate(fn) {
    const p = this.navigation.then(async () => {
      this.allowed();
      const left = this.lastNav + 5000 - Date.now();
      if (left > 0) await sleep(left);
      this.allowed();
      this.lastNav = Date.now();
      try { return await fn(); }
      catch (e) {
        this.pause(e.code || "browser_failed");
        throw e;
      }
    });
    this.navigation = p.catch(() => {});
    return p;
  }
  permit(entry, fn) {
    const p = this.sends.then(async () => {
      const left = this.lastSend + 2000 - Date.now();
      if (left > 0) await sleep(left);
      if (entry.sent && this.hold()) return false;
      this.allowed();
      if (entry.cancel) throw fault("cancelled");
      try { await fn(); }
      finally { this.lastSend = Date.now(); }
      return true;
    });
    this.sends = p.catch(() => {});
    return p;
  }
  pause(code, seconds, source = "") {
    if (this.hold() && this.code !== "rate_limited") return;
    if (!this.hold() || this.code !== code) this.rateSource = "";
    if (source) this.rateSource = source;
    this.code = code;
    const wait = code === "rate_limited" ? (Number(seconds) || 120) : code === "robot_check" ? 900 : 60;
    this.blockedUntil = Math.max(this.blockedUntil, Date.now() + wait * 1000);
    this.wake();
  }
  left() { return Math.max(0, Math.ceil((this.blockedUntil - Date.now()) / 1000)); }
  hold() { return this.left() > 0; }
  rateFacts() {
    return this.hold() && this.code === "rate_limited" ? {
      rate_limited:true, retry_after_s:this.left(), ...(this.rateSource ? {rate_source:this.rateSource} : {})
    } : {};
  }
  allowed() {
    if (this.closing) throw fault("browser_failed");
    if (this.hold()) throw fault(this.code, this.code, {retry_after_s:this.left(), ...this.rateFacts()});
  }
  wake() {
    for (const done of this.waiters) done();
    this.waiters.clear();
  }
  async take(entry, msg) {
    const until = Date.now() + Math.min(600, Number(msg.queue_s) || 600) * 1000;
    while (true) {
      if (entry.cancel) throw fault("cancelled");
      this.allowed();
      const same = this.pages.find(p => p.lease === entry.lease);
      if (same?.busy) throw fault("busy");
      if (!same && msg.same_tab) throw fault("chat_gone");
      const free = this.pages.filter(p => !p.busy && !p.lease)
        .sort((a,b) => a.badUntil - b.badUntil || b.lastUsed - a.lastUsed);
      let page = same || free.find(p => p.badUntil <= Date.now());
      if (!page && this.pages.length < maxPages) {
        // A single replacement is useful after a failed upload. Never create a burst of
        // pages to escape a page error or a service hold.
        if (!free.some(p => p.badUntil > Date.now()) || this.pages.length === 1) {
          page = new Page(this, "h" + (++this.serial));
          this.pages.push(page);
        }
      }
      page = page || free[0];
      if (page) {
        page.busy++;
        page.lease = entry.lease;
        return page;
      }
      const left = until - Date.now();
      if (left <= 0) throw fault("timeout", "no free tab");
      await new Promise(resolve => {
        const done = () => { clearTimeout(timer); this.waiters.delete(done); resolve(); };
        const timer = setTimeout(done, Math.min(1000,left));
        this.waiters.add(done);
      });
    }
  }
  release(lease) {
    const p = this.pages.find(page => page.lease === lease);
    if (!p) return;
    if (p.busy) p.returning = true;
    else { p.lease = null; p.known.clear(); this.wake(); }
  }
  async execute(entry, m, staged) {
    let p;
    const fetch = m.type === "fetch", check = m.type === "check";
    const t0 = Date.now();
    this.active++;
    try {
      if (fetch) {
        p = this.pages.find(page => page.lease === entry.lease);
        if (!p || !p.known.has(m.url)) { p = null; throw fault("fetch_blocked", "not a result of this request"); }
        p.busy++;
        return await p.drive(entry, {cmd:"fetch", url:m.url, local_only:this.hold() || m.local_only === true,
          retry_after_s:this.left()});
      }
      entry.say({type:"progress",stage:"queued"});
      p = await this.take(entry, m);
      const assigned = Date.now();
      entry.say({type:"progress",stage:"tab",detail:p.key});
      p.assetLimits = 0;
      await p.open(m.pin);
      if (entry.cancel) throw fault("cancelled");
      this.allowed();
      if (check) return {ok:true};
      const before = Date.now();
      const job = {new_chat:m.new_chat === true, temporary:m.temporary, mode:"hydrogen",
        tool:m.tool, aspect:m.aspect, expect:m.expect, prompt:m.prompt, files:m.files,
        redo_max:m.redo_max, timeout_s:Math.min(600, Math.max(30, Number(m.timeout_s) || 300))};
      p.known.clear();
      const r = await p.drive(entry,{cmd:"run",job},staged);
      r.timing = {...r.timing, queued_ms:assigned - t0, nav_ms:before - assigned};
      if (p.assetLimits) r.timing.asset_429 = p.assetLimits;
      p.badUntil = 0;
      return {...r, tab:p.key, lease:m.lease};
    } catch (e) {
      if (["rate_limited","robot_check","signed_out","wrong_account","account_unavailable","editor_unavailable","browser_failed"].includes(e.code)) {
        this.pause(e.code,e.timing?.retry_after_s);
        if (e.code === "rate_limited") e.timing = {...e.timing, ...this.rateFacts()};
      } else if (p && !fetch && e.code !== "cancelled") {
        p.badUntil = Date.now() + 60000;
        if (e.code === "driver_error" || !e.code) {
          // A document swap invalidates an isolated world. Retire only this worker page.
          const stale = p.page;
          p.page = null;
          if (stale && !stale.isClosed()) await stale.close().catch(() => {});
        }
        if ((entry.sent || entry.possible) && !e.timing?.send_attempted) throw fault("work_lost", "", {send_attempted:true});
      }
      throw e;
    } finally {
      if (p) {
        p.busy--;
        p.lastUsed = Date.now();
        if (!p.busy && (check || p.returning || entry.cancel)) {
          p.returning = false;
          this.release(entry.lease);
        }
      }
      this.active--;
      this.lastUsed = Date.now();
      this.wake();
    }
  }
}
module.exports = {Worker, checkUrl, retryAfter, rateSource};


// The Windows pipe never accepts a URL to visit, a file path, source code, or a login value.
// Peer admission requires write access to the same user's LocalAppData, checked separately per
// connection. File frames arrive before their job and are discarded on cancellation or disconnect.
function serve(root, executable, prepare = null) {
  const host = new Worker(root, executable, prepare);
  const name = "gemweb-" + id();
  const descriptor = path.join(root, "worker.json");
  const server = net.createServer(socket => {
    const cid = id();
    const jobs = new Map(), staged = new Map(), leases = new Set();
    let joined = false, pending = "", challenge = id();
    const emit = msg => { if (!socket.destroyed) socket.write(JSON.stringify(msg) + "\n"); };
    const fail = (mid, code, message, timing) => emit({id:mid, type:"error", code, message, timing});
    const timer = setTimeout(() => socket.destroy(), 5000);
    socket.on("error", () => socket.destroy());
    socket.on("close", () => {
      clearTimeout(timer);
      host.clients.delete(socket);
      for (const entry of jobs.values()) entry.cancel = true;
      for (const l of leases) host.release(l);
      staged.clear();
      host.wake();
    });
    function handle(m) {
      if (!joined) {
        if (m.type !== "join") throw fault("bad_message");
        fs.unlinkSync(path.join(root,"client-" + challenge));
        joined = true;
        host.clients.add(socket);
        clearTimeout(timer);
        emit({type:"hello",v:protocol,tabs_max:maxPages,avoids_failed_tabs:true,ext_version:"headless"});
        return;
      }
      const mid = m.id, lease = cid + "/" + (m.lease || mid);
      if (m.type === "release") { host.release(lease); leases.delete(lease); return; }
      if (typeof mid !== "string" || mid.length > 100) throw fault("bad_message");
      if (m.type === "ping") { emit({type:"pong",id:mid,ext:true,pages:host.pages.length}); return; }
      if (m.type === "shutdown") {
        if (host.active || host.pages.some(p => p.lease) || host.closing) return fail(mid,"worker_busy");
        close().then(() => { emit({type:"result",id:mid,ok:true}); for (const client of host.clients) client.end(); });
        return;
      }
      if (m.type === "cancel") {
        const e = jobs.get(mid);
        if (e) e.cancel = true;
        staged.delete(mid);
        host.wake();
        return;
      }
      if (m.type === "file") {
        if (!staged.has(mid)) {
          if (staged.size >= maxPages) throw fault("bad_message");
          staged.set(mid,{frames:[],bytes:0});
        }
        const pieces = staged.get(mid);
        if (!Number.isInteger(m.index) || m.index < 0 || m.index >= 10 || typeof m.data !== "string"
            || m.data.length > 350000 || !/^[a-zA-Z0-9+/]+={0,2}$/.test(m.data)) throw fault("bad_message");
        pieces.bytes += Buffer.byteLength(m.data, "base64");
        if (pieces.bytes > 60 * MiB || pieces.frames.length >= 260) throw fault("too_large");
        pieces.frames.push({cmd:"file", index:m.index, seq:m.seq, last:m.last === true,data:m.data});
        return;
      }
      if (!["job","fetch","check"].includes(m.type) || jobs.has(mid)) return fail(mid,"bad_message");
      if (host.closing) return fail(mid,"worker_busy");
      const frames = staged.get(mid)?.frames || [];
      staged.delete(mid);
      if (m.type === "job") {
        if (!Array.isArray(m.files) || m.files.length > 10 || typeof m.prompt !== "string"
            || !m.prompt.trim() || !Number.isInteger(m.expect) || m.expect < 1 || m.expect > 10) return fail(mid,"bad_message");
        let index = 0, seq = 0, bytes = 0;
        for (const f of frames) {
          if (f.index !== index || f.seq !== seq++ || !m.files[index]) return fail(mid,"bad_message");
          bytes += Buffer.byteLength(f.data, "base64");
          if (bytes > 20 * MiB) return fail(mid,"too_large");
          if (f.last) {
            if (m.files[index].size !== bytes) return fail(mid,"bad_message");
            index++; bytes = seq = 0;
          }
        }
        if (seq || index !== m.files.length) return fail(mid,"bad_message");
      }
      if (m.type === "job") leases.add(lease);
      const entry = {lease, say:msg=>emit({...msg,id:mid})};
      jobs.set(mid,entry);
      host.execute(entry,m,frames).then(result => emit({...result,type:"result",id:mid}),
        err => {
          // Never send a browser stack, navigation URL or a page's raw HTML to the log.
          const safe = new Set(["rate_limited","robot_check","signed_out","wrong_account","account_unavailable","editor_unavailable","browser_failed",
            "work_lost","fetch_blocked","too_large","cancelled","chat_gone","timeout","busy","internal",
            "selector_missing","upload_failed","file_unreadable","send_failed","prompt_not_set","bad_message"]);
          const code = safe.has(err.code) ? err.code : "browser_failed";
          const info = err.timing || {};
          const known = ["selector_missing","upload_failed","file_unreadable","send_failed","prompt_not_set","fetch_blocked"];
          const reason = known.includes(code) ? String(err.message || code).slice(0,200)
            : (code === "timeout" && err.message === "no free tab") ? "no free tab" : code;
          if (code === "rate_limited" && !info.retry_after_s) info.retry_after_s = host.left();
          fail(mid, code, reason, info);
        }).finally(() => jobs.delete(mid));
    }
    socket.setEncoding("utf8");
    socket.on("data", data => {
      try {
        pending += data;
        let newline;
        while ((newline = pending.indexOf("\n")) >= 0) {
          if (newline > MiB) throw fault("bad_message");
          const line = pending.slice(0,newline);
          pending = pending.slice(newline + 1);
          handle(JSON.parse(line));
        }
        if (pending.length > MiB) throw fault("bad_message");
      } catch { socket.destroy(); }
    });
    emit({ready:challenge,v:protocol});
  });
  const reap = setInterval(() => {
    if (host.active || host.closing || Date.now() - host.lastUsed < idleMs) return;
    if (host.pages.some(p => p.lease && Date.now()-p.lastUsed < 120000)) return;
    close().then(() => { for (const client of host.clients) client.end(); });
  }, 15000);
  async function close() {
    host.closing = true;
    clearInterval(reap);
    server.close();
    await host.closeBrowser().catch(() => {});
    try {
      if (JSON.parse(fs.readFileSync(descriptor, "utf8")).name === name) fs.unlinkSync(descriptor);
    } catch { /* already gone */ }
  }
  server.on("error", () => { clearInterval(reap); process.exitCode = 1; });
  server.listen("\\\\.\\pipe\\" + name, () => {
    const tmp = descriptor + "." + process.pid;
    fs.writeFileSync(tmp, JSON.stringify({pid:process.pid, name}),{flag:"wx"});
    fs.renameSync(tmp,descriptor);
  });
  return host;
}
module.exports.serve = serve;
if (require.main === module) {
  const [root, executable] = process.argv.slice(2);
  if (process.platform !== "win32" || !root || !executable) process.exit(2);
  serve(root, executable);
}
