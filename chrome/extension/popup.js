function ago(ms) {
  const s = Math.round((Date.now() - ms) / 1000);
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return `${Math.round(s / 3600)} h ago`;
}

function show(status) {
  const state = document.getElementById("state");
  const detail = document.getElementById("detail");
  if (!status) return;
  state.className = status.ok ? "ok" : "bad";
  state.textContent = status.ok ? "gemweb has the current sign-in"
    : status.other ? "Another browser or profile feeds gemweb"
    : status.paused ? "Paused: a sign-in saved by hand is in use"
    : status.wait ? "Waiting for Chrome" : "Not handed over";
  detail.textContent = status.ok
    ? `${status.count} cookies, session ${status.session}, ${ago(status.at)}` +
      (status.changed ? ` (${status.changed} changed)` : " (unchanged)")
    : `${status.error} (${ago(status.at)})`;
}

chrome.storage.local.get("status").then(({status}) => show(status));
document.getElementById("send").addEventListener("click", async () => {
  const button = document.getElementById("send");
  button.disabled = true;
  try {
    const status = await chrome.runtime.sendMessage({cmd: "push"});
    show(status);
    if (status && status.ok) loadAccounts(false);  // the sign-in may be another one now
  } finally {
    button.disabled = false;
  }
});

// ---- the account menu: which Google account (gemini.google.com/u/N/) gemweb generates on
const menu = document.getElementById("account");
const look = document.getElementById("look");
const note = document.getElementById("acct-note");
let shown = null;  // the list the menu shows now
let last = null;   // the helper's last answer: put back when a switch fails

function say(text, kind) {
  note.textContent = text;
  note.className = kind || "";
}

function fill(reply) {
  last = reply;
  menu.textContent = "";
  shown = reply.accounts;
  let current = null;
  for (const a of reply.accounts) {
    const option = document.createElement("option");
    option.value = String(a.number);
    option.textContent = `${a.number}: ${a.address}`;
    if (a.number === reply.default) {
      current = a;
      option.selected = true;
    }
    menu.appendChild(option);
  }
  if (!current) {  // the saved number is not one of these accounts: make the user pick
    const option = document.createElement("option");
    option.textContent = `Account ${reply.default} (not signed in): pick one`;
    option.selected = true;
    option.disabled = true;
    menu.prepend(option);
  }
  menu.disabled = false;
  if (!current) say("gemweb's account is not in this sign-in. Pick one.", "bad");
  else if (reply.pin && reply.pin !== current.address) say("The pinned address is not this account: gemweb will refuse to run until you pick one.", "bad");
  else say(`Looked up ${ago(reply.at)}.`);
}

let accountLoad = 0;
let pauseTimer;
function accountWait(reply, request) {
  const placeholder = document.createElement("option");
  menu.textContent = "";
  menu.appendChild(placeholder);
  function tick() {
    if (request !== accountLoad) return;
    const remaining = Math.ceil((reply.paused_until - Date.now()) / 1000);
    placeholder.textContent = remaining > 0 ? "Account lookup paused" : "Refresh to load accounts";
    if (remaining <= 0) {
      say("The previous 3gen timer ended. Select Refresh to check accounts.");
      return;
    }
    say(reply.error + " " + remaining + " s remaining.");
    pauseTimer = setTimeout(tick, 1000);  // local clock only, never poll Gemini
  }
  tick();
}

async function loadAccounts(refresh) {
  const request = ++accountLoad;
  clearTimeout(pauseTimer);
  menu.disabled = look.disabled = true;
  say(refresh ? "Looking up the accounts (a few seconds)" : "Loading");
  try {
    const reply = await chrome.runtime.sendMessage({cmd: "accounts", refresh});
    if (request !== accountLoad) return;
    if (reply && reply.ok && Array.isArray(reply.accounts)) fill(reply);
    else if (reply && Number.isSafeInteger(reply.paused_until) && !reply.other) accountWait(reply, request);
    else {
      if (reply && reply.other) show({ok: false, other: true, error: reply.error, at: Date.now()});
      say((reply && reply.error) || "No answer from the gemweb helper.", "bad");
    }
  } finally {
    if (request === accountLoad) look.disabled = false;
  }
}

menu.addEventListener("change", async () => {
  const picked = shown && shown.find(a => String(a.number) === menu.value);
  if (!picked) return;
  menu.disabled = look.disabled = true;
  say("Switching");
  try {
    const reply = await chrome.runtime.sendMessage({cmd: "set_account", number: picked.number, address: picked.address});
    if (reply && reply.ok) {
      fill({...last, default: reply.default, pin: reply.pin});
      say(`gemweb now uses account ${reply.default} (${reply.pin}), pinned so no other account is used by mistake.`, "ok");
    } else {
      fill(last);  // the menu shows what gemweb really uses again
      say((reply && reply.error) || "No answer from the gemweb helper.", "bad");
    }
  } finally {
    menu.disabled = look.disabled = false;
  }
});

look.addEventListener("click", () => loadAccounts(true));
loadAccounts(false);

// ---- tab mode: one line saying whether the tab bridge is connected and how many worker tabs it holds
const bridgeLine = document.getElementById("bridge");
if (bridgeLine) {
  chrome.storage.local.get("bridge_status").then(got => {
    const b = got && got.bridge_status;
    bridgeLine.textContent = b && typeof b.text === "string" ? `${b.text} (${ago(b.at)})` : "Tab bridge: not started (reload the extension)";
  });
}
