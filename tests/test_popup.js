// The popup's account menu, run in Node with a fake page and a fake chrome API (no Chrome, no helper).
// Run: node test_popup.js
const fs = require("fs");
const path = require("path");
const SRC = fs.readFileSync(path.join(__dirname, "..", "chrome", "extension", "popup.js"), "utf8");
const A = ["first.hare@example.com", "second.owl@example.org", "third.elk@example.net", "painter.fox@example.com"];
let passed = 0, failed = 0;
function check(name, good, detail) {
  if (good) passed++; else failed++;
  console.log((good ? "PASS " : "FAIL ") + name + (!good && detail ? ` (${detail})` : ""));
}

function el(tag) {
  const e = {tag, children: [], handlers: {}, disabled: false, className: "", value: "", selected: false, _text: ""};
  Object.defineProperty(e, "textContent", {
    get() { return e._text; },
    set(v) { e._text = String(v); e.children = []; },
  });
  e.appendChild = c => { e.children.push(c); };
  e.prepend = c => { e.children.unshift(c); };
  e.addEventListener = (kind, fn) => { e.handlers[kind] = fn; };
  return e;
}

async function popup(replies, stored = {}) {
  const ids = {};
  for (const id of ["state", "detail", "send", "account", "look", "acct-note"]) ids[id] = el(id);
  const sent = [];
  const document = {getElementById: id => ids[id], createElement: tag => el(tag)};
  const chrome = {
    storage: {local: {get: async () => stored}},
    runtime: {sendMessage: async msg => { sent.push(msg); const r = replies.shift(); return typeof r === "function" ? r(msg) : r; }},
  };
  new Function("document", "chrome", SRC)(document, chrome);
  await new Promise(r => setTimeout(r, 0));
  const menu = ids.account;
  menu.selectedValue = () => (menu.children.find(o => o.selected) || {}).value;
  menu.pick = async value => {
    for (const o of menu.children) o.selected = o.value === value;
    menu.value = value;
    await menu.handlers.change();
  };
  return {ids, sent, menu, note: ids["acct-note"]};
}

// The background's hand-over schedule, with a fake chrome API and a fake timer (no Chrome, no helper,
// no real cookie values: the fake cookies hold placeholders).
const BG = fs.readFileSync(path.join(__dirname, "..", "chrome", "extension", "background.js"), "utf8");
const MANIFEST = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "chrome", "extension", "manifest.json"), "utf8"));

async function background(existingAlarm) {
  const listeners = {}, native = [], created = [], delays = [];
  const on = name => ({addListener: f => { listeners[name] = f; }});
  const chrome = {
    runtime: {id: "me", onInstalled: on("installed"), onStartup: on("startup"), onMessage: on("message"),
      sendNativeMessage: async (host, msg) => { native.push(msg.type === "cookies" ? msg.reason : msg.type); return {ok: true, count: 2, session: "s", changed: 0}; }},
    cookies: {onChanged: on("changed"), getAll: async () => [
      {name: "__Secure-1PSID", value: "placeholder", domain: ".google.com"},
      {name: "__Secure-1PSIDTS", value: "placeholder", domain: ".google.com"}]},
    alarms: {get: async () => existingAlarm, create: async (n, o) => { created.push([n, o]); }, onAlarm: on("alarm")},
    storage: {local: {get: async () => ({}), set: async () => {}}},
    action: {setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {}},
  };
  const fakeSetTimeout = (fn, ms) => { delays.push(ms); return setTimeout(fn, 0); };
  new Function("chrome", "setTimeout", "clearTimeout", BG)(chrome, fakeSetTimeout, clearTimeout);
  const settle = () => new Promise(r => setTimeout(r, 20));
  await settle();
  return {listeners, native, created, delays, settle};
}

async function backgroundChecks() {
  check("the manifest version is 1.6.3", MANIFEST.version === "1.6.3", MANIFEST.version);

  let b = await background(null);
  check("with no alarm yet, the safety resend alarm is set to every 60 minutes",
        b.created.length === 1 && b.created[0][0] === "feed" && b.created[0][1].periodInMinutes === 60,
        JSON.stringify(b.created));

  b = await background({name: "feed", periodInMinutes: 10});
  check("an alarm of 10 minutes left by version 1.2 is replaced by one of 60 minutes",
        b.created.length >= 1 && b.created.every(c => c[0] === "feed" && c[1].periodInMinutes === 60),
        JSON.stringify(b.created));

  b = await background({name: "feed", periodInMinutes: 60});
  check("an alarm already at 60 minutes is left alone (no reset on each service worker wake)",
        b.created.length === 0, JSON.stringify(b.created));

  b.listeners.changed({cookie: {name: "__Secure-1PSIDTS", domain: ".google.com"}, removed: false, cause: "explicit"});
  b.listeners.changed({cookie: {name: "__Secure-1PSIDTS", domain: ".google.com"}, removed: false, cause: "explicit"});
  await b.settle();
  check("a real session cookie change is still forwarded at once (one hand-over for a burst, 3 s debounce, not the timer)",
        b.native.join() === "refreshed" && b.delays.every(ms => ms <= 3000), JSON.stringify([b.native, b.delays]));

  b.listeners.startup();
  await b.settle();
  check("browser start still sends at once", b.native[b.native.length - 1] === "startup", JSON.stringify(b.native));

  let replied = null;
  const keep = b.listeners.message({cmd: "push"}, {id: "me"}, r => { replied = r; });
  await b.settle();
  check("Send now still sends at once and answers the popup",
        keep === true && b.native[b.native.length - 1] === "button" && replied && replied.ok, JSON.stringify(b.native));

  b.listeners.alarm({name: "feed"});
  await b.settle();
  check("the alarm firing gives a timer hand-over", b.native[b.native.length - 1] === "timer", JSON.stringify(b.native));
}

const list = (def, pin, accounts = A) => ({ok: true, at: Date.now() - 5000, default: def, pin,
  accounts: accounts.map((address, number) => ({number, address}))});

(async () => {
  let p = await popup([list(3, A[3])]);
  check("on open the menu asks the helper once (no forced look-up) and lists every account",
        p.sent.length === 1 && p.sent[0].cmd === "accounts" && p.sent[0].refresh === false && p.menu.children.length === 4,
        JSON.stringify(p.sent));
  check("each entry shows the number and the address; gemweb's account is selected; the menu is usable",
        p.menu.children[3].textContent === `3: ${A[3]}` && p.menu.selectedValue() === "3" && !p.menu.disabled
        && !p.ids.look.disabled && /Looked up/.test(p.note.textContent));

  p = await popup([list(3, A[3]), msg => ({ok: true, default: msg.number, pin: msg.address})]);
  await p.menu.pick("1");
  check("picking an account sends that number with its address and says it is now in use, pinned",
        p.sent[1].cmd === "set_account" && p.sent[1].number === 1 && p.sent[1].address === A[1]
        && p.menu.selectedValue() === "1" && p.note.className === "ok" && p.note.textContent.includes(A[1])
        && !p.menu.disabled, JSON.stringify(p.sent[1]) + p.note.textContent);

  p = await popup([list(3, A[3]), {ok: false, error: "that account is not in the current list; look again"}]);
  await p.menu.pick("0");
  check("a refused switch puts the menu back on gemweb's real account and shows why",
        p.menu.selectedValue() === "3" && p.note.className === "bad" && /look again/.test(p.note.textContent),
        p.menu.selectedValue() + p.note.textContent);

  p = await popup([list(5, null, A.slice(0, 2))]);
  check("an account number not in this profile shows a disabled 'pick one' entry, selected, and a warning",
        p.menu.children.length === 3 && p.menu.children[0].disabled && p.menu.children[0].selected
        && p.note.className === "bad");

  p = await popup([list(1, A[3])]);
  check("a pin for another address than the selected account is warned about",
        p.note.className === "bad" && /pinned/.test(p.note.textContent));

  p = await popup([{ok: false, error: "gemweb has no sign-in yet; click Send now first"}]);
  check("a helper error is shown and Refresh stays usable",
        p.note.className === "bad" && /Send now/.test(p.note.textContent) && !p.ids.look.disabled && p.menu.disabled);

  p = await popup([list(3, A[3]), list(3, A[3], A.slice(0, 3))]);
  await p.ids.look.handlers.click();
  check("Refresh asks for a new look-up and redraws the menu",
        p.sent[1].cmd === "accounts" && p.sent[1].refresh === true && p.menu.children.length === 4
        && p.menu.children[0].disabled, JSON.stringify(p.sent));

  const OTHER = "gemweb takes its sign-in from another browser or browser profile. Click Send now here to use this one instead.";
  p = await popup([list(3, A[3])], {status: {ok: false, other: true, at: Date.now(), error: OTHER}});
  check("a refused automatic hand-over (stored by the background) shows that another browser or profile feeds gemweb",
        p.ids.state.textContent === "Another browser or profile feeds gemweb" && /Send now here/.test(p.ids.detail.textContent));

  p = await popup([{ok: false, other: true, error: OTHER}], {status: {ok: true, at: Date.now() - 60000, count: 27, session: "abcd1234", changed: 0}});
  check("a former owner whose stored status is still green is corrected when the helper refuses its menu",
        p.ids.state.textContent === "Another browser or profile feeds gemweb" && p.ids.state.className === "bad"
        && /Send now here/.test(p.note.textContent) && p.menu.disabled);

  p = await popup([list(3, A[3]), {ok: true, at: Date.now(), count: 27, session: "abcd1234", changed: 3}, list(0, null, A.slice(3))]);
  await p.ids.send.handlers.click();
  await new Promise(r => setTimeout(r, 0));
  check("after Send now works, the account menu is loaded again (the sign-in may be another profile's now)",
        p.sent.map(m => m.cmd).join() === "accounts,push,accounts" && p.menu.children.length === 1
        && p.menu.selectedValue() === "0", JSON.stringify(p.sent));

  await backgroundChecks();
  console.log(`${passed}/${passed + failed} passed`);
  process.exit(failed ? 1 : 0);
})();
