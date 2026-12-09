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

async function popup(replies) {
  const ids = {};
  for (const id of ["state", "detail", "send", "account", "look", "acct-note"]) ids[id] = el(id);
  const sent = [];
  const document = {getElementById: id => ids[id], createElement: tag => el(tag)};
  const chrome = {
    storage: {local: {get: async () => ({})}},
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

  console.log(`${passed}/${passed + failed} passed`);
  process.exit(failed ? 1 : 0);
})();
