// gemweb sign-in feed: hands the cookies Chrome sends to gemini.google.com to the local gemweb
// helper (native messaging host com.gemweb.cookies), whenever Chrome refreshes the session cookies,
// when the browser starts, on Send now, and as a safety resend every 60 minutes. No network request is ever made from here, and no value is stored here:
// only the outcome of the last hand-over (time, count, a short session fingerprint, or an error).
// The popup also shows gemweb's Google accounts in a menu (asked from the helper each time).
// Each browser profile keeps a random id and sends it along: the helper takes automatic hand-overs
// from one profile only, so two browsers or profiles with this extension never replace each other's
// sign-in.

const HOST = "com.gemweb.cookies";
const SITE = "https://gemini.google.com/app";
const WATCH = new Set(["__Secure-1PSID", "__Secure-1PSIDTS", "__Secure-3PSIDTS"]);
const EVERY_MINUTES = 60;  // safety resend only: real cookie changes are sent as they happen
let timer = null;
let chain = Promise.resolve();  // hand-overs run one at a time, each reading the cookies when its turn comes
let profileP = null;

function newId() {
  if (globalThis.crypto && crypto.randomUUID) return crypto.randomUUID();
  return Array.from({length: 4}, () => Math.random().toString(36).slice(2, 10).padEnd(8, "0")).join("-");
}

// this profile's id: made once, kept in this profile's extension storage (it is not a secret)
function profileId() {
  profileP = profileP || (async () => {
    const got = await chrome.storage.local.get("profile");
    if (typeof got.profile === "string" && /^[A-Za-z0-9-]{8,64}$/.test(got.profile)) return got.profile;
    const profile = newId();
    await chrome.storage.local.set({profile});
    return profile;
  })().catch(e => { profileP = null; throw e; });
  return profileP;
}

function googleDomain(domain) {
  const d = (domain || "").toLowerCase();
  return d === "google.com" || d === ".google.com" || d.endsWith(".google.com");
}

// .google.com first, the more specific hosts last: when a name exists twice, the specific one wins
function specificity(c) {
  return c.domain.replace(/^\./, "").split(".").length + (c.domain.startsWith(".") ? 0 : 0.5);
}

function push(reason) {
  const run = chain.then(() => handOver(reason));
  chain = run.catch(() => {});
  return run;
}

async function handOver(reason) {
  let status;
  try {
    const all = await chrome.cookies.getAll({url: SITE});
    const list = all.filter(c => googleDomain(c.domain) && c.name && c.value)
      .sort((a, b) => specificity(a) - specificity(b))
      .map(c => ({name: c.name, value: c.value, domain: c.domain}));
    const names = new Set(list.map(c => c.name));
    if (!names.has("__Secure-1PSID")) {
      status = {ok: false, error: "This browser profile is not signed in to Google."};
    } else if (!names.has("__Secure-1PSIDTS")) {
      status = {ok: false, wait: true,
        error: "Chrome has not refreshed the Google session yet (asleep or offline?). It is sent when Chrome renews it."};
    } else {
      const at = Date.now();
      const profile = await profileId();
      const reply = await chrome.runtime.sendNativeMessage(HOST, {type: "cookies", reason, at, profile, cookies: list});
      status = reply && reply.ok
        ? {ok: true, count: reply.count, session: reply.session, changed: reply.changed}
        : {ok: false, paused: !!(reply && reply.paused), other: !!(reply && reply.other),
           error: (reply && reply.error) || "The gemweb helper gave no answer."};
    }
  } catch (e) {
    const text = String((e && e.message) || e);
    status = {ok: false, error: /not found/i.test(text)
      ? "The gemweb helper is not registered. Run: python gemweb.py chrome-setup" : text.slice(0, 200)};
  }
  status.at = Date.now();
  status.reason = reason;
  await chrome.storage.local.set({status});
  await chrome.action.setBadgeText({text: status.ok ? "" : status.other ? "-" : status.paused ? "||" : status.wait ? "…" : "!"});
  await chrome.action.setBadgeBackgroundColor({color: status.ok || status.other || status.paused || status.wait ? "#666666" : "#c0392b"});
  return status;
}

function soon(reason) {
  clearTimeout(timer);
  timer = setTimeout(() => push(reason), 3000);  // one hand-over for a burst of cookie changes
}

// an alarm left by an older version (every 10 minutes) is replaced: creating one with the same name
// replaces it
async function ensureAlarm() {
  const alarm = await chrome.alarms.get("feed");
  if (!alarm || alarm.periodInMinutes !== EVERY_MINUTES) {
    await chrome.alarms.create("feed", {periodInMinutes: EVERY_MINUTES, delayInMinutes: 1});
  }
}

chrome.cookies.onChanged.addListener(({cookie, removed, cause}) => {
  if (!WATCH.has(cookie.name) || !googleDomain(cookie.domain)) return;
  if (removed && cause === "overwrite") return;  // the new value arrives as its own event
  soon("refreshed");
});

chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === "feed") push("timer");
});

// a fresh install takes the feed over; a reload, an extension update or a Chrome update does not
chrome.runtime.onInstalled.addListener(details => {
  ensureAlarm();
  push(details && details.reason === "install" ? "installed" : "updated");
});
chrome.runtime.onStartup.addListener(() => { ensureAlarm(); push("startup"); });

// The popup's account menu: the helper lists the Google accounts gemweb's sign-in holds and makes
// the one picked gemweb's default. Nothing about the accounts is kept here.
async function askHelper(message) {
  try {
    const profile = await profileId();
    return await chrome.runtime.sendNativeMessage(HOST, {...message, profile}) || {ok: false, error: "The gemweb helper gave no answer."};
  } catch (e) {
    const text = String((e && e.message) || e);
    return {ok: false, error: /not found/i.test(text)
      ? "The gemweb helper is not registered. Run: python gemweb.py chrome-setup" : text.slice(0, 200)};
  }
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  // only the extension's own pages (the popup): never a script that runs in a tab
  if (sender.id !== chrome.runtime.id || sender.tab || !msg) return false;
  if (msg.cmd === "push") {
    push("button").then(status => {
      // Send now may have made this profile the feed's owner: the tab bridge asks the helper again
      try { if (globalThis.__gemwebBridge) globalThis.__gemwebBridge.connect(); } catch (e) { /* no bridge */ }
      return status;
    }).then(reply);
  } else if (msg.cmd === "accounts") {
    askHelper({type: "accounts", refresh: msg.refresh === true}).then(reply);
  } else if (msg.cmd === "set_account" && Number.isInteger(msg.number) && typeof msg.address === "string") {
    askHelper({type: "set_account", number: msg.number, address: msg.address}).then(reply);
  } else {
    return false;
  }
  return true;  // the reply comes later
});

ensureAlarm();
if (typeof importScripts === "function") { try { importScripts("bridge.js"); } catch (e) { console.warn("bridge", e); } }
