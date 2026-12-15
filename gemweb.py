#!/usr/bin/env python3
"""gemweb: Nano Banana images through your own signed-in Gemini website account.

What it runs
  A modified copy of the Gemini-API library (full Cookie header, Neon/Carbon tool flag, account
  routing, Images tool, original downloads), with its dependencies hash-locked
  (requirements.lock) in its own .venv. Where: GEMWEB_LIBRARY if set, else a gemini_webapi folder
  next to this file.

Safety choices
  * Cookies live in %USERPROFILE%\\.gemini_webapi_private (cookies.json + cache/), not %TEMP%.
  * set-cookie reads the Cookie header with hidden input, so it never lands in shell history.
  * Headless uses an isolated, persistent Brave profile and checks the pinned Google account.
    It never imports the extension's login. Other routes require the existing sign-in setup.
  * Where the cookies come from matters: a session copied out of Chrome or Edge is bound to that
    browser (Device Bound Session Credentials) and Google drops the copy within a few hours. The
    Chrome extension in chrome/ solves that by handing over Chrome's own refreshed cookies; without
    it, sign in in a Firefox private window, save its cookies, close the window.
  * gen uses temporary chats by default (pass --keep-chat to save them to your Gemini history).
    Note: with the 4 Neon / 4 Carbon models, Google may ignore the temporary flag.
  * Every saved image gets a small chat record (PRIVATE/chat_records: chat ids, prompt, path, no
    cookie, token or link), so --edit / edit_of can continue the chat that made it.

Files (all in this folder)
  gemweb.py            this tool
  headless/            isolated Brave worker and launchers
  chrome/extension     browser extension for the account menu and optional tab mode
  chrome/host          its helper, registered by chrome-setup
  gemini_webapi        the modified Gemini-API library (AGPL-3.0) and its .venv
  tests                the test suites

Usage
  python gemweb.py accounts                         list the Google accounts the sign-in holds, with their
                                                    numbers (0 = first account in the browser)
  python gemweb.py set-account 3                    use gemini.google.com/u/3/ (multi-account browsers)
  python gemweb.py set-account you@example.com        find that address's number, use it and pin it
  python gemweb.py <command> --account 3            one-off account override
  python gemweb.py gen "..." --account you@example.com   one-off, by address (gen, doctor, mcp)
  python gemweb.py cookie-ui                       local page: paste the cookie value, it saves it
  python gemweb.py chrome-setup                    register the helper for the Chrome extension that keeps
                                                   the sign-in fresh by itself (--remove undoes it)
  python gemweb.py set-cookie --clipboard          read the copied Cookie header, then clear clipboard
  python gemweb.py set-cookie --file export.json    import a cookie-export JSON (or a header .txt)
  python gemweb.py set-cookie                       paste your gemini.google.com Cookie header
  python gemweb.py gen "a watercolor carrot"        generate image(s) into ./gemini_web_images/
  python gemweb.py gen "<prompt 1>" "<prompt 2>" -a 16:9        several images in one call (tab mode: spread
                                                                evenly over up to 4 tabs)
  python gemweb.py gen "make it night" --edit out/castle_1.jpg  edit an image gemweb made (continues its chat,
                                                                attaches the image again)
  python gemweb.py gen --items items.json -o out/               mixed list: prompts, refs, edits, sizes per item
  python gemweb.py gen "..." --no-batch                         one image per message
  python gemweb.py gen "..." -m <model> --thinking standard     override the account's model / thinking
                                                                (--via http only; tab mode ignores both)
  python gemweb.py gen "the person from the reference, waving" -i photo.png -o out/
  python gemweb.py gen "<detailed prompt>" -a 16:9              prompts are sent word for word (--rewrite: Gemini
                                                                may expand them), real aspect ratio
  python gemweb.py gen "a paper boat in the rain" --gif          animated GIF (Images tool format)
  python gemweb.py gen "..." -s 1k                               smaller copy (default: full native size)
  python gemweb.py mcp                                           stdio MCP server (generate_image, check_job,
                                                                 check_usage)
  python gemweb.py sizes                                         every aspect with its native/2k/1k resolution
  python gemweb.py gen "..." -r 2336x1752                        pick an exact resolution from that table
  python gemweb.py doctor [--live]                               health check (--live also makes one image)
  python gemweb.py status                                        check the selected browser route locally
  python gemweb.py tab-status                                    compatibility alias for browser status
  python gemweb.py tab-status --via tab                          check the normal Brave extension specifically
  python gemweb.py gen "..." --via http                          use the legacy direct request route
  python gemweb.py headless-setup                                sign in once, verify the pin, enable hidden mode
  python gemweb.py headless-status                               local status without contacting Gemini
  python gemweb.py doctor --via headless                         check the signed-in page without a prompt
  python gemweb.py gen "..." --via headless                      use the isolated browser for this request
  python gemweb.py headless-stop                                 close an idle hidden worker
  python gemweb.py headless-off                                  stop the worker and restore normal Brave mode
  python gemweb.py tab-probe --via tab [--open tools|aspect|temp|image|redo] [-o f.json]
                                                                 report the Gemini page's controls (tab mode)
  python gemweb.py usage                                         credits left: ONE request on the saved session
                                                                 (gemweb never reads usage on its own)
  python gemweb.py doctor --pin                                  lock gemweb to the Google address this account
                                                                 shows now (any other is refused); --unpin undoes it
  python gemweb.py models | ask "..." | list | read <chat_id> | download <url> -o x.png
                                                    any other command goes to the library's cli.py
"""
import asyncio
import contextlib
import contextvars
import dataclasses
import datetime as dt
import hashlib
import json
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from itertools import count

def library_root():
    """The modified Gemini-API library: GEMWEB_LIBRARY, else the gemini_webapi folder next to this file."""
    if os.environ.get("GEMWEB_LIBRARY"):
        return Path(os.environ["GEMWEB_LIBRARY"]).expanduser()
    return Path(__file__).resolve().parent / "gemini_webapi"


LIBRARY_MISSING = ("the Gemini-API library is not set up: {venv} is missing. Create its venv in the "
                   "gemini_webapi folder next to gemweb.py, or set GEMWEB_LIBRARY (README, Setup step 1)")


ROOT = library_root()
# A work copy carries its patched library in lib/ next to this file: that copy wins over the one the
# venv's .pth file points at. The installed layout has no lib/ folder, so this changes nothing there.
_LOCAL_LIB = Path(__file__).resolve().parent / "lib"
if (_LOCAL_LIB / "gemini_webapi" / "__init__.py").is_file() and str(_LOCAL_LIB) not in sys.path:
    sys.path.insert(0, str(_LOCAL_LIB))
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
CLI = ROOT / "cli.py"
PRIVATE = Path(os.environ.get("GEMWEB_PRIVATE") or Path.home() / ".gemini_webapi_private")
COOKIES = PRIVATE / "cookies.json"
CACHE = PRIVATE / "cache"
REQUIRED = ("__Secure-1PSID", "__Secure-1PSIDTS")
# The library keeps its rotated-cookie cache here. Set at import too, so a script that imports
# gemweb without going through main() never puts cookie files under %TEMP%.
os.environ.setdefault("GEMINI_COOKIE_PATH", str(CACHE))


def save_cookies_file(cookies, source=None):
    """User-initiated cookie save: atomic, and serialized with running jobs' cookie updates.
    rotated_at says how fresh the PSIDTS is, so a running job can never put an older one back.
    source=FEED_SOURCE marks a save by the Chrome extension: Chrome then owns the session."""
    data = {"cookies": cookies, "rotated_at": time.time(), **({"source": source} if source else {})}
    with FileLock(COOKIE_LOCK):
        atomic_write(COOKIES, json.dumps(data, indent=2))


# ---------------------------------------------------------------- the Chrome sign-in feed
# The extension in chrome/extension hands Chrome's current Gemini cookies to the helper in
# chrome/host whenever Chrome refreshes them and every 60 minutes. Chrome binds those cookies
# to itself and keeps them fresh, so while the feed owns cookies.json gemweb never rotates them (a
# rotation by another program would fight the browser): it takes Chrome's newer values instead.

FEED_SOURCE = "chrome-extension"
FEED_SEEN = PRIVATE / "chrome_feed_seen"  # rewritten by the helper on every hand-over, changed or not
FEED_OWNER = PRIVATE / "chrome_feed_owner"  # the random id of the one browser profile whose hand-overs count
FEED_LOG = PRIVATE / "logs" / "chrome_feed.jsonl"


def feed_refused(window=3600):
    """How many hand-overs from another browser profile the helper refused in the last `window` seconds,
    since the owner last changed."""
    try:
        with open(FEED_LOG, "rb") as f:
            f.seek(0, 2)
            start = max(0, f.tell() - 65536)
            f.seek(start)
            tail = f.read().decode("utf-8", "replace").splitlines()[1 if start else 0:]  # skip a cut line
    except OSError:
        return 0
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - window))
    count = 0
    for line in tail:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("profile_switch") is True:
            count = 0  # refusals before a switch were about the profile that now owns the feed
        elif entry.get("other_profile") is True and str(entry.get("at", "")) >= since:
            count += 1
    return count
FEED_HOST = "com.gemweb.cookies"
FEED_DIR = Path(__file__).resolve().parent / "chrome"
FEED_EXTENSION_ID = "mmmdcbegjgkenaifpklpmbakfbejlhek"  # fixed by the public key in the extension's manifest


def cookies_source():
    """Who saved cookies.json: FEED_SOURCE for the Chrome extension, None for a save by hand."""
    try:
        source = json.loads(read_text(COOKIES)).get("source")
        return source if isinstance(source, str) else None
    except Exception:
        return None


def feed_age():
    """Seconds since the Chrome extension last handed over the sign-in, or None if it never did."""
    try:
        return max(0.0, time.time() - FEED_SEEN.stat().st_mtime)
    except OSError:
        return None


def cookie_ok(name, value):
    """Whether a cookie is fit to save: name and value are text, not blank, no control characters."""
    return (isinstance(name, str) and isinstance(value, str) and bool(name.strip()) and bool(value.strip())
            and not any(ch < " " or ch == "\x7f" for ch in name + value))


def parse_cookie_header(raw):
    cookies = {}
    for part in raw.split(";"):
        name, sep, value = part.partition("=")
        name, value = name.strip(), value.strip()
        while not cookies and name[:7].lower() == "cookie:":  # the pasted label, however often it leads
            name = name[7:].strip()
        if sep and cookie_ok(name, value):
            cookies[name] = value
    return cookies


def fingerprint(cookies):
    """Short one-way hash of the session cookie: tells two sign-ins apart, reveals nothing."""
    import hashlib
    psid = str(cookies.get("__Secure-1PSID", ""))
    return hashlib.sha256(psid.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def read_clipboard():
    r = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                       capture_output=True, text=True, encoding="utf-8")
    return r.stdout or ""


def clear_clipboard():
    subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ' '"],
                   capture_output=True)


def parse_cookie_file(path):
    """Cookie-Editor / EditThisCookie style export ([{name, value, domain}, ...]),
    {"cookies": [...]} or {"cookies": {name: value}}, a flat {name: value}, or a text file
    holding the raw Cookie header. Only google.com cookies are kept."""
    return parse_cookie_text(Path(path).expanduser().read_text(encoding="utf-8-sig"))


def parse_copied_request(text):
    """Chrome DevTools 'Copy as cURL (bash)', 'Copy as cURL (cmd)' or 'Copy as PowerShell'.
    Returns {} when the text is none of these."""
    # PowerShell: $session.Cookies.Add((New-Object System.Net.Cookie("NAME", "VALUE", "/", ".google.com")))
    ps = re.findall(r'System\.Net\.Cookie\("([^"]+)",\s*"((?:[^"`]|`.)*)"', text)
    if ps:
        found = ((n, re.sub(r"`(.)", r"\1", v)) for n, v in ps)
        return {n: v for n, v in found if cookie_ok(n, v)}
    if not re.match(r"\s*curl(\.exe)?\s", text):
        return {}
    if "^" in text:  # cmd escaping: ^" quotes and ^X escapes
        text = re.sub(r"\^(.)", r"\1", text.replace("^\\^", "^"))
    # no \s* after the label: next to .*? it made a long run of spaces take quadratic time
    m = (re.search(r"""-H\s+(['"])cookie:(.*?)\1""", text, re.I | re.S)
         or re.search(r"""(?:-b|--cookie)\s+(['"])(.*?)\1""", text, re.S))
    return parse_cookie_header(m.group(2)) if m else {}


def parse_cookie_text(text):
    """A JSON cookie export, a raw Cookie header, or a DevTools 'Copy as cURL/PowerShell'."""
    text = text.strip().lstrip("﻿")
    copied = parse_copied_request(text)
    if copied:
        return copied
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):  # not JSON, or nested far deeper than any cookie export
        return parse_cookie_header(text)
    if isinstance(data, dict) and "cookies" in data:
        data = data["cookies"]
    if isinstance(data, dict):
        return {k: v for k, v in data.items() if cookie_ok(k, v)}
    cookies = {}
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        name, value = item.get("name"), item.get("value")
        # no usable domain (missing, null or empty): the host field counts, else it is taken as Google's
        domain = item.get("domain") or item.get("host") or ".google.com"
        domain = domain.lower() if isinstance(domain, str) else ""
        if cookie_ok(name, value) and (domain == "google.com" or domain.endswith(".google.com")):
            cookies[name] = value
    return cookies


def set_cookie(from_clipboard=False, from_file=None):
    if from_file:
        cookies = parse_cookie_file(from_file)
    elif from_clipboard:
        cookies = parse_cookie_text(read_clipboard())
    else:
        import getpass
        cookies = parse_cookie_header(getpass.getpass(
            "Paste the Cookie request header of a gemini.google.com request (input is hidden), then Enter: "))
    missing = [n for n in REQUIRED if n not in cookies]
    if missing:
        sys.exit(f"missing {', '.join(missing)}. Copy the whole Cookie header from DevTools > "
                 "Network > any gemini.google.com request > Request Headers.")
    try:
        save_cookies_file(cookies)
    except OSError as e:  # the cookie lock stayed busy, or the private folder cannot be written
        sys.exit(f"could not save the cookies: {e}. If another gemweb run is busy, try again in a moment.")
    print(f"Saved {len(cookies)} cookies to {COOKIES}")  # count only, never values
    print(f"Session fingerprint: {fingerprint(cookies)}  (changes only when you copy a different sign-in)")
    if feed_age() is not None:
        print("The Chrome extension is installed: it now leaves this sign-in alone until you click Send now in it.")
    if from_clipboard:
        clear_clipboard()  # don't leave your Google login sitting in the clipboard
        print("Clipboard cleared.")
    if from_file:
        print(f"Now delete the export file, it holds your Google login: {Path(from_file).expanduser()}")
    return 0


IMPORTANT = ("__Secure-1PSID", "__Secure-1PSIDTS", "SID", "HSID", "SSID", "APISID", "SAPISID",
             "OSID", "__Secure-OSID", "COMPASS")

UI_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>gemweb cookies</title>
<style>
body{font:15px/1.5 system-ui,sans-serif;background:#111;color:#eee;max-width:760px;margin:40px auto;padding:0 20px}
h1{font-size:20px;margin:0 0 6px}p{color:#aaa;margin:6px 0}
textarea{width:100%;height:170px;background:#1c1c1c;color:#eee;border:1px solid #444;border-radius:6px;
padding:10px;font:13px monospace;-webkit-text-security:disc;box-sizing:border-box}
label{color:#aaa;font-size:13px}button{margin-top:12px;padding:9px 22px;font-size:15px;border:0;border-radius:6px;
background:#3b82f6;color:#fff;cursor:pointer}button:disabled{background:#444}
#out{margin-top:18px;white-space:pre-line}.ok{color:#4ade80}.bad{color:#f87171}
ol{color:#aaa;padding-left:20px}code{background:#222;padding:1px 5px;border-radius:4px}
</style></head><body>
<h1>Save Gemini cookies</h1>
<p>Runs only on this PC. Values are never shown or sent anywhere except your private folder.</p>
<ol><li>On gemini.google.com press F12, open <b>Network</b>, reload (F5).</li>
<li>Click the <code>app</code> request, then <b>Headers</b> &gt; <b>Request Headers</b>.</li>
<li>Right-click <code>cookie:</code> &gt; <b>Copy value</b>, paste below. (A JSON cookie export also works.)</li></ol>
<textarea id="v" placeholder="paste here" autocomplete="off" spellcheck="false"></textarea>
<label><input type="checkbox" id="show"> show text</label><br>
<button id="b">Save</button><div id="out"></div>
<script>
const t=new URLSearchParams(location.search).get("t"),v=document.getElementById("v"),o=document.getElementById("out");
document.getElementById("show").onchange=e=>v.style.webkitTextSecurity=e.target.checked?"none":"disc";
document.getElementById("b").onclick=async()=>{
  const b=document.getElementById("b");b.disabled=true;o.textContent="Saving...";
  try{const r=await fetch("/save?t="+encodeURIComponent(t),{method:"POST",headers:{"Content-Type":"text/plain"},body:v.value});
    const j=await r.json();v.value="";
    if(!j.ok){o.innerHTML='<span class="bad">'+j.error+'</span>';b.disabled=false;return}
    o.innerHTML='<span class="ok">Saved '+j.count+' cookies.</span>\\n'+j.report.map(x=>(x[1]?'<span class="ok">ok</span> ':'<span class="bad">missing</span> ')+x[0]).join("\\n")
      +(j.missing_core.length?'\\n\\n<span class="bad">Still missing '+j.missing_core.join(", ")+'. Use the Network tab header copy.</span>':'\\n\\nAll set. You can close this tab.');
  }catch(e){o.innerHTML='<span class="bad">'+e+'</span>';b.disabled=false}};
</script></body></html>"""


def cookie_ui(open_browser=True, port=0, on_ready=None):
    """Local one-shot page (127.0.0.1 only, secret token in the URL) to paste and save cookies."""
    import secrets
    import webbrowser
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    token = secrets.token_urlsafe(24)
    done = threading.Event()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self):
            q = parse_qs(urlparse(self.path).query)
            return secrets.compare_digest((q.get("t") or [""])[0], token)

        def do_GET(self):
            if urlparse(self.path).path == "/" and self._authorized():
                self._send(200, UI_PAGE, "text/html; charset=utf-8")
            else:
                self._send(403, "forbidden", "text/plain")

        def do_POST(self):
            if urlparse(self.path).path != "/save" or not self._authorized():
                return self._send(403, json.dumps({"ok": False, "error": "forbidden"}), "application/json")
            n = int(self.headers.get("Content-Length") or 0)
            if n > 200_000:
                return self._send(413, json.dumps({"ok": False, "error": "too large"}), "application/json")
            cookies = parse_cookie_text(self.rfile.read(n).decode("utf-8", "replace"))
            missing_req = [k for k in REQUIRED if k not in cookies]
            if missing_req:
                return self._send(200, json.dumps({"ok": False, "error": "Missing " + ", ".join(missing_req)
                                  + ". Copy the whole cookie: value from the Network tab."}), "application/json")
            try:
                save_cookies_file(cookies)
            except OSError as e:  # answer the page instead of dying without a reply
                return self._send(503, json.dumps({"ok": False, "error": f"Could not save the cookies: {e}. "
                                  "Try again in a moment."}), "application/json")
            report = [[k, k in cookies] for k in IMPORTANT]
            core = [k for k in ("SID", "HSID", "SSID", "APISID", "SAPISID") if k not in cookies]
            self._send(200, json.dumps({"ok": True, "count": len(cookies), "report": report,
                                        "missing_core": core}), "application/json")
            print(f"Saved {len(cookies)} cookies to {COOKIES}" + (f" (missing {', '.join(core)})" if core else ""))
            done.set()

    srv = HTTPServer(("127.0.0.1", port), H)
    url = f"http://127.0.0.1:{srv.server_address[1]}/?t={token}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("Cookie page open at the local address in your browser (closes after saving, Ctrl+C to cancel).")
    if on_ready:
        on_ready(url)
    if open_browser:
        webbrowser.open(url)
    try:
        while not done.wait(0.5):
            pass
        time.sleep(1)  # let the browser receive the reply
    except KeyboardInterrupt:
        print("cancelled")
    finally:
        srv.shutdown()
    return 0


SETTINGS = PRIVATE / "settings.json"


def account_number(value):
    """The N of gemini.google.com/u/N/ as an int, or None: only 1 to 3 plain ASCII digits count
    (str.isdigit alone also accepts characters such as a superscript two, which int() rejects)."""
    if type(value) is int and 0 <= value <= 999:
        return value
    if isinstance(value, str) and len(value) <= 3 and value.isascii() and value.isdigit():
        return int(value)
    return None


def saved_account():
    """The default account from settings.json. 0 when the file is missing or holds anything odd."""
    try:
        return account_number(json.loads(read_text(SETTINGS)).get("account")) or 0
    except Exception:
        return 0


def saved_pin():
    """The Google address gemweb is locked to (set by `doctor --pin`), lowercase, or None."""
    try:
        pin = json.loads(read_text(SETTINGS)).get("pin")
    except Exception:
        return None
    return pin.strip().lower() if isinstance(pin, str) and "@" in pin else None


def update_settings(changes, drop=()):
    """Merge `changes` into settings.json and remove the keys in `drop` that `changes` does not set.
    Every other key stays: "model" and "thinking" (default_model, default_thinking) and keys this
    version does not know. A missing file, broken JSON or JSON that is not an object counts as
    empty (nothing in it can be kept); any other read error is raised rather than written over.
    One atomic write. Returns the settings as written."""
    try:
        data = json.loads(read_text(SETTINGS))
    except (FileNotFoundError, ValueError, RecursionError):  # ValueError: broken JSON or not UTF-8
        data = None
    if not isinstance(data, dict):
        data = {}
    for key in drop:
        if key not in changes:
            data.pop(key, None)
    data.update(changes)
    atomic_write(SETTINGS, json.dumps(data))
    return data


def save_pin(address, account=None):
    """Store (or with None: remove) the pinned address next to the account number: the saved
    default, or `account`, the number the address was actually read on. Other settings stay."""
    number = saved_account() if account_number(account) is None else account_number(account)
    if address:
        update_settings({"account": number, "pin": address.strip().lower()})
    else:
        update_settings({"account": number}, drop=("pin",))


def mask_address(address):
    """An address fit for a screen or a log: pa***x@example.com."""
    user, _, domain = (address or "").partition("@")
    return (user[:2] + "***" + user[-1:] if len(user) > 3 else "***") + "@" + domain


ACCOUNT_SCAN = 10       # accounts looks at /u/0/ to /u/9/: a browser numbers its Google accounts from 0
ACCOUNT_ADDRESS = None  # --account <address>: this run must be on that Google address


def address_arg(value):
    """A Google address typed for set-account / --account, lowercase, or None."""
    if isinstance(value, str):
        value = value.strip().lower()
        if re.fullmatch(r"[^@\s/\\]+@[^@\s/\\]+\.[^@\s/\\]+", value):
            return value
    return None


def wanted_address():
    """The Google address this run must be on: the one --account named for this run (handed down
    as GEMWEB_ADDRESS), else the pin, else None (any)."""
    return address_arg(os.environ.get("GEMWEB_ADDRESS")) or saved_pin()


def set_account(value):
    number = account_number(value)
    if number is None:
        sys.exit("usage: gemweb.py set-account <number or address>   (the N in gemini.google.com/u/N/app, "
                 "0 = first account; or the Google address: python gemweb.py accounts lists them)")
    pin = saved_pin() if number == saved_account() else None  # a pin belongs to the account it was made for
    dropped = saved_pin() is not None and pin is None
    update_settings({"account": number, **({"pin": pin} if pin else {})}, drop=("pin",))
    print(f"Default account set to {number} (gemini.google.com/u/{number}/)")
    if dropped:
        print("The account pin was for the old number and is removed. Pin the new one: python gemweb.py doctor --pin")
    return 0


ACCOUNT_OVERRIDE = None


def child_env():
    env = dict(os.environ)
    env["GEMINI_COOKIE_PATH"] = str(CACHE)  # library's rotated-cookie cache, out of %TEMP%
    if ACCOUNT_OVERRIDE is not None:
        account = ACCOUNT_OVERRIDE
    else:  # keep a valid number handed down from the parent launcher process, else the saved default
        account = account_number(os.environ.get("GEMWEB_ACCOUNT"))
        if account is None:
            account = saved_account()
    env["GEMWEB_ACCOUNT"] = str(account)
    env["GEMINI_ACCOUNT_INDEX"] = str(account)  # which signed-in Google account (/u/N/)
    if ACCOUNT_ADDRESS:  # the run is checked against this address instead of the pin
        env["GEMWEB_ADDRESS"] = ACCOUNT_ADDRESS
    return env


MAX_PARALLEL = 4
MAX_REFS = 10  # Gemini website: "you can only upload 10 attachments at a time"
GEN_ATTEMPTS = 2       # one extra generation try for transient failures (each try costs quota)
DL_ATTEMPTS = 4        # downloads are free to retry
JOB_TIMEOUT = 900      # hard ceiling per generation, so a stuck stream cannot hang the queue
GIF_WAIT = 420         # GIFs render in the background
SAVE_TIMEOUT = 300     # the downloads after a generation; no step of a job outlasts JOB_TIMEOUT either
SLOT_DIR = PRIVATE / "slots"          # account-wide job slots shared by every gemweb process
COOKIE_LOCK = PRIVATE / "cookies.lock"
RUN_LOG = PRIVATE / "logs" / "gemweb.jsonl"
TRASH_DIR = PRIVATE / "working_chats"  # the delete list: one small file per saved working chat
TRASH_SWEEP_AGE = 600  # seconds; a younger chat may still be in use by a job of another gemweb process
TRASH_MAX_TRIES = 8    # refused deletes after which doctor calls a chat stuck (it is still tried once a day)
JANITOR_REST = 60      # seconds without a new try after two deletes in a row failed (or a hard refusal)
JANITOR_POLL = 0.25    # seconds between local looks for an idle connection (no request): jobs go first
START_GRACE = 30       # seconds a closing pool waits for logins an eager start left running
TRASH_WAIT = 60        # seconds a closing pool waits for the working chat deletes still running


def log(msg):
    try:
        print(f"[gemweb] {msg}", file=sys.stderr, flush=True)
    except Exception:  # stderr closed, or it cannot spell the text: no job may fail over its log line
        pass


# ---------------------------------------------------------------- files and locks

def atomic_write(path, data):
    """Write to a temp file in the same folder, then swap it in: never a half-written file."""
    path = Path(path)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for i in range(25):
            try:
                os.replace(tmp, path)
                return path
            except PermissionError:  # Windows: a reader has the file open for a moment
                time.sleep(0.006 * (i + 1))  # about 2 s in total, then give up
        raise PermissionError(f"could not replace {path}")
    finally:  # nothing left after a successful replace; on every other way out (Ctrl+C too) the temp goes
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def read_text(path):
    """Read a small UTF-8 file. On Windows a read can land in the instant atomic_write swaps the
    file in and be refused, so that case is retried for about 0.3 s."""
    for i in range(6):
        try:
            return Path(path).read_text(encoding="utf-8")
        except PermissionError:
            if i == 5:
                raise
            time.sleep(0.02 * (i + 1))


class FileLock:
    """Cross-process lock on one byte of a file. The OS drops it if the process dies."""

    def __init__(self, path):
        self.path = Path(path)
        self.fh = None
        self.error = None  # why the lock file could not be opened; None when it is free or merely busy

    def try_acquire(self):
        """True when the lock was taken. Never raises: False means busy, or broken (see self.error)."""
        self.error = fh = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+b")
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if fh is None:
                self.error = e
            else:
                fh.close()
            return False
        self.fh = fh
        return True

    def acquire(self, timeout=5):
        deadline = time.monotonic() + timeout
        while not self.try_acquire():
            if self.error:  # the file cannot be opened: waiting would not change that
                raise self.error
            if time.monotonic() > deadline:
                raise TimeoutError(f"lock busy: {self.path.name}")
            time.sleep(0.1)
        return self

    def release(self):
        if self.fh:
            with contextlib.suppress(OSError):
                self.fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            self.fh.close()
            self.fh = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


def others_waiting():
    """Whether another gemweb process waits for an account slot right now (its waiting file is fresh)."""
    now, found = time.time(), False
    try:
        for p in SLOT_DIR.glob("waiting.*"):
            age = now - p.stat().st_mtime
            if abs(age) < 1 and p.suffix != f".{os.getpid()}":
                found = True
            elif age > 60:  # left by a process that was killed while it waited
                p.unlink(missing_ok=True)
    except OSError:
        pass
    return found


class account_slot:
    """At most MAX_PARALLEL jobs on the account at once, across every gemweb process. A process that
    has to wait keeps a small file fresh, and a process that sees one lets the waiter go first, so
    one long queue cannot keep every slot to itself."""

    async def __aenter__(self):
        mine, waited = SLOT_DIR / f"waiting.{os.getpid()}", False
        try:
            if others_waiting():
                await asyncio.sleep(0.3)  # longer than a waiter's 0.25 s poll: it gets the free slot
            while True:
                errors = []
                for i in range(MAX_PARALLEL):
                    lock = FileLock(SLOT_DIR / f"slot{i}.lock")
                    if lock.try_acquire():
                        self.lock = lock
                        return self
                    if lock.error:
                        errors.append(lock.error)
                if len(errors) == MAX_PARALLEL:  # no slot is busy, all are broken: waiting would never end
                    raise QueueStop(f"the slot files in {SLOT_DIR} cannot be opened: {errors[0]}")
                if not waited:
                    log("all 4 account slots are busy (another gemweb run); waiting")
                    waited = True
                with contextlib.suppress(OSError):
                    mine.touch()
                await asyncio.sleep(0.25)
        finally:
            if waited:
                with contextlib.suppress(OSError):
                    mine.unlink(missing_ok=True)

    async def __aexit__(self, *exc):
        self.lock.release()


def busy_slots():
    n = 0
    for i in range(MAX_PARALLEL):
        lock = FileLock(SLOT_DIR / f"slot{i}.lock")
        if lock.try_acquire():
            lock.release()
        else:
            n += 1
    return n


def sniff(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:4] == b"GIF8":
        return ".gif"
    return None


def store(folder, stem, data):
    """Save bytes under a fresh name, never over an existing file. The name shows up only once the
    file is complete: the bytes go to a hidden temp file first, which is then renamed into place."""
    ext = sniff(data) or ".bin"
    tmp = atomic_write(folder / f".{stem}{ext}.{os.urandom(4).hex()}.tmp", data)
    try:
        i = refused = 0
        while True:
            path = folder / (f"{stem}{ext}" if i == 0 else f"{stem}-{i}{ext}")
            try:
                if os.name == "nt":
                    os.rename(tmp, path)  # Windows: fails when the name is taken, so two runs never collide
                else:
                    os.link(tmp, path)  # elsewhere a rename would overwrite; a hard link does not
                return path
            except FileExistsError:
                i += 1
            except PermissionError:  # a scanner holds the new file for a moment: about 1 s of tries
                refused += 1
                if refused > 10:
                    raise
                time.sleep(0.1)
    finally:  # already gone after a Windows rename; otherwise the hidden copy must not stay
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


LOG_TURN = threading.Lock()  # one log writer at a time inside this process


def run_log(entry):
    """Append one line to the run log. Never raises: a job's result must not depend on its log line."""
    lock = FileLock(RUN_LOG.with_name(RUN_LOG.name + ".lock"))
    LOG_TURN.acquire()
    try:
        # other languages stay readable: only what would split the line or cannot be encoded is escaped
        line = re.sub("[\x85\u2028\u2029\ud800-\udfff]", lambda m: f"\\u{ord(m.group()):04x}",
                      json.dumps(entry, ensure_ascii=False)) + "\n"
        for _ in range(200):  # appends of two processes can tear each other: take turns, for up to about 1 s
            if lock.try_acquire() or lock.error:
                break
            time.sleep(0.005)
        with open(RUN_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    finally:
        lock.release()
        LOG_TURN.release()


def persist_cookies(started_psid, jars, rotated_at=None, seen=None):
    """Fold the cookies of live sessions back into cookies.json, under a lock. Returns whether the
    file changed and never raises. A newer save always wins: nothing is written when the file holds
    another sign-in, a jar of another sign-in adds nothing, a cookie that still has the value the
    caller started from (seen) is left out, and the short-lived PSIDTS cookies are written only
    after a real rotation (rotated_at, epoch seconds) newer than the one in the file."""
    fresh = {}
    for jar in jars:
        own, foreign = {}, False
        try:
            for c in jar:
                foreign |= c.name == "__Secure-1PSID" and c.value != started_psid
                if isinstance(c.name, str) and isinstance(c.value, str) and c.value:
                    own[c.name] = c.value
        except Exception:
            continue  # a jar that breaks midway may hide another sign-in: take nothing from it
        if not foreign:
            fresh.update(own)
    if seen:  # the run never changed these, so they must not replace what the user saved meanwhile
        fresh = {k: v for k, v in fresh.items() if seen.get(k) != v}
    if not fresh:
        return False
    try:
        with FileLock(COOKIE_LOCK):
            data = json.loads(read_text(COOKIES))
            current = data["cookies"]
            if current.get("__Secure-1PSID") != started_psid:
                log("cookies.json was replaced while running; keeping the new one")
                return False
            at = data.get("rotated_at")
            if type(at) not in (int, float) or not 0 <= at <= time.time():
                at = 0  # missing, junk or from the future (clock set back): any real rotation is newer
            newer = rotated_at is not None and rotated_at > at
            merged = {**current, **{k: v for k, v in fresh.items() if newer or not k.endswith("PSIDTS")}}
            if merged == current:
                return False
            data["cookies"] = merged
            if newer:
                data["rotated_at"] = rotated_at
            atomic_write(COOKIES, json.dumps(data, indent=2))
            return True
    except Exception as e:  # any shape of cookies.json, a busy lock, a full disk: report, never raise
        log(f"could not save rotated cookies: {e}")
        return False


# ---------------------------------------------------------------- working chats (the delete list)
# A full-size image in a temporary run needs a SAVED chat (Google hands out the original only there).
# Each such chat is written down here the moment its id is known and crossed off once it is deleted,
# so a crash in between leaves a record and a later run finishes the job. A marker names the
# sign-in that made the chat (who): no other sign-in ever acts on it. None of these raise.

def trash_account():
    return str(os.environ.get("GEMINI_ACCOUNT_INDEX") or "0")


def trash_path(cid):
    import hashlib
    cid = str(cid)
    safe = re.sub(r"[^a-z0-9_-]", "_", cid.lower())[:80]
    if safe != cid:  # two different ids must never share one file (Windows ignores letter case)
        safe += "-" + hashlib.sha256(cid.encode("utf-8", "replace")).hexdigest()[:10]
    return TRASH_DIR / f"chat-{safe}.json"


def session_who(psid):
    """The sign-in as the short one-way fingerprint doctor prints, or None when it is not known."""
    return fingerprint({"__Secure-1PSID": psid}) if isinstance(psid, str) and psid else None


def trash_add(cid, who=None):
    try:
        entry = {"cid": cid, "account": trash_account(), "who": who, "at": time.time(), "tries": 0, "last": 0}
        atomic_write(trash_path(cid), json.dumps(entry))
    except Exception as e:
        log(f"could not write down the working chat {cid} for clean-up ({type(e).__name__})")


def trash_done(cid):
    try:
        path = trash_path(cid)
        for i in range(6):
            try:
                return path.unlink(missing_ok=True)
            except PermissionError:  # Windows: the marker is being read or rewritten this instant
                time.sleep(0.02 * (i + 1))
    except Exception:
        pass


def trash_bump(cid):
    """Count one refused delete and note when it was: the next try waits longer each time. The
    marker is rewritten in place, so one that is gone (the chat was deleted meanwhile and crossed
    off) is never put back."""
    try:
        with open(trash_path(cid), "r+b") as f:  # fails when the marker is gone
            entry = json.loads(f.read().decode("utf-8"))
            entry["tries"] = int(entry.get("tries") or 0) + 1
            entry["last"] = time.time()
            f.seek(0)
            f.write(json.dumps(entry).encode("utf-8"))
            f.truncate()
    except Exception:
        pass


def trash_list(who=None):
    """The working chats of the current account that still wait to be deleted. With `who`, only
    those that sign-in made."""
    found = []
    try:
        paths = sorted(TRASH_DIR.glob("chat-*.json"))
    except Exception:
        return found
    for path in paths:
        try:
            e = json.loads(read_text(path))
            cid = e["cid"]
            if (isinstance(cid, str) and cid and e.get("account") == trash_account()
                    and trash_path(cid) == path and (who is None or e.get("who") == who)):
                found.append({"cid": cid, "account": e["account"], "who": e.get("who"),
                              "at": float(e.get("at") or 0), "tries": int(e.get("tries") or 0),
                              "last": float(e.get("last") or 0)})
        except Exception:
            continue  # junk, or a file some other program left: not ours to act on
    return found


# ---------------------------------------------------------------- errors

class QueueStop(Exception):
    """Every remaining job would fail the same way: stop the queue."""


class NoImage(Exception):
    """A reply with no image. `reply` is the short text shown to the user (first 200 characters,
    one line); `full` is the whole reply text, which is what gets classified (a refusal or limit
    sentence after character 200 must still count)."""

    def __init__(self, reply, full=None):
        self.reply = reply
        self.full = full if isinstance(full, str) else reply
        super().__init__(f"no image generated. Reply: {reply}" if reply else "no image generated")


def no_image(text):
    """NoImage for a text-only reply: the short line for the user, the whole text for classifying."""
    full = (text or "").strip()
    return NoImage(full.replace("\n", " ")[:200], full)


REFUSED = "refused by Gemini (not retried, do not re-run): "  # how a refused job's error starts


class DownloadError(Exception):
    pass


class NoOriginal(DownloadError):
    """This image carries no original-download token: asking again cannot change that."""


class LocalError(Exception):
    """A problem on this PC (disk, folder, permissions): generating again would not help."""


def signed_out(e):
    """Whether this error means Google no longer accepts the session (not a limit or a block)."""
    from gemini_webapi.exceptions import APIError, AuthError
    return isinstance(e, AuthError) or (isinstance(e, APIError)
                                        and getattr(e, "status_code", None) in (401, 403))


def classify(e):
    """'stop' (whole queue), 'retry' (transient) or 'fail' (this job only), plus a message."""
    from gemini_webapi.exceptions import (APIError, AuthError, ImageGenerationError,
                                          ModelInvalidError, TemporarilyBlockedError,
                                          UsageLimitExceededError)
    from gemini_webapi.exceptions import TimeoutError as GemTimeout
    stop = cause_of(e, QueueStop)  # the transport's backoff arrives wrapped in library errors
    if stop is not None and stop is not e:
        return "stop", str(stop)
    if isinstance(e, AuthError):
        if cookies_source() == FEED_SOURCE:
            return "stop", ("Google rejected the session Chrome handed over. Open Chrome (the profile signed "
                            "in to this account); the gemweb extension sends the refreshed one within a minute")
        return "stop", ("Google rejected the saved session (signed out or cookies expired). "
                        "Refresh it: python gemweb.py cookie-ui")
    if isinstance(e, UsageLimitExceededError):
        return "stop", f"Gemini usage limit reached: {e}"
    if isinstance(e, TemporarilyBlockedError):
        return "stop", f"Google is rate-limiting this connection; wait a while: {e}"
    if isinstance(e, QueueStop):
        return "stop", str(e)
    if isinstance(e, (ModelInvalidError, DownloadError, LocalError)):
        return "fail", str(e)
    if isinstance(e, NoImage):
        # Text without an image is usually a refusal or a policy block: retrying wastes quota.
        # Gemini's generic "having a hard time" reply is a hiccup, though, so that one retries.
        hiccup = re.search(r"hard time fulfilling|something went wrong|try again later", e.reply or "", re.I)
        return ("retry" if (hiccup or not e.reply) else "fail"), str(e)
    if isinstance(e, (GemTimeout, asyncio.TimeoutError, TimeoutError)):
        return "retry", f"timed out: {e or 'no answer'}"
    if isinstance(e, ImageGenerationError):
        return "retry", str(e)
    if isinstance(e, APIError):
        code = getattr(e, "status_code", None)
        if code in (401, 403):
            if cookies_source() == FEED_SOURCE:
                return "stop", (f"HTTP {code} from Google: the session Chrome handed over is not accepted. Open "
                                "Chrome (the profile signed in to this account) and run the request again")
            return "stop", f"HTTP {code} from Google: the session is not accepted. Refresh: python gemweb.py cookie-ui"
        if code == 429:
            return "stop", "HTTP 429 from Google: too many requests, wait a while"
        return "retry", str(e)
    if getattr(e, "code", None) == "page_stuck":  # tab mode: the page took no message 3 times in a row
        return "stop", str(e) or TAB_PAGE_STUCK   # a stop like Google's check: no further message, no page load
    if type(e).__name__ == "TabError":  # tab mode: the tab or the bridge, not the network
        return "retry", f"tab: {e}"
    if isinstance(e, (OSError, ConnectionError)) or type(e).__module__.startswith("curl_cffi"):
        if getattr(getattr(e, "response", None), "status_code", None) == 429:  # an upload's raise_for_status
            return "stop", "HTTP 429 from Google: too many requests, wait a while"
        return "retry", f"network: {e}"
    if isinstance(e, ValueError):
        return "fail", str(e)
    return "retry", f"{type(e).__name__}: {e}"


def cause_of(e, kind):
    """The first exception of type `kind` in e's cause/context chain (the library wraps what the
    transport raises into its own errors), or None."""
    seen = set()
    while e is not None and id(e) not in seen:
        if isinstance(e, kind):
            return e
        seen.add(id(e))
        e = e.__cause__ or e.__context__
    return None


def status_of(e):
    """The HTTP status an error carries anywhere in its chain, or None."""
    seen = set()
    while e is not None and id(e) not in seen:
        code = getattr(e, "status_code", None)
        if type(code) is int:
            return code
        seen.add(id(e))
        e = e.__cause__ or e.__context__
    return None


# ---------------------------------------------------------------- transport: pacer, backoff, counter
# Every HTTP request any gemweb process sends goes through one wrapper around curl_cffi's
# AsyncSession.request (ensure_transport): it refuses to send during a global backoff, spaces
# requests machine-wide by kind (pace.json, under a file lock: reserve a start time, then sleep),
# counts them for the run log, and turns a 429 or a run of server errors into a backoff.

PACE_FILE = PRIVATE / "pace.json"
PACE_LOCK = PRIVATE / "pace.lock"
BACKOFF_FILE = PRIVATE / "backoff.json"
BACKOFF_LOCK = PRIVATE / "backoff.lock"
# "tab": between two messages handed to the browser's tabs (tab mode; the page sends them itself)
TAB_GAP = 2.0         # machine-wide spacing of new browser jobs, independent of the number of tabs
TAB_GAP_ENV = "GEMWEB_TAB_GAP"  # a number of seconds (0 to 30) replaces it; 1 brings the old gap back


def tab_gap(raw=None):
    """The gap between two tab sends: GEMWEB_TAB_GAP when it is a number from 0 to 30, else TAB_GAP."""
    raw = os.environ.get(TAB_GAP_ENV) if raw is None else raw
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return TAB_GAP
    return val if math.isfinite(val) and 0 <= val <= 30 else TAB_GAP


PACE_GAPS = {"gen": 3.0, "tab": tab_gap(), "page": 5.0, "rpc": 0.6, "dl": 0.25, "up": 0.5, "rotate": 1.0, "other": 0.6}
PACE_JITTER = (0.7, 1.3)
BACKOFF_BASE = 120     # seconds; the first backoff, doubled per level
BACKOFF_CAP = 7200     # seconds; never longer than 2 h
BACKOFF_DECAY = 3600   # one level forgiven per clean hour after a backoff ended
FIVES_TRIP = 3         # server errors (5xx) in a row that start a backoff
USAGE_LIMIT_WAIT = 3600  # seconds a usage limit holds the queue when Google names no reset time
CREDITS_PER_IMAGE = 25   # local estimate (measured 22 to 26 per image); no usage request is made
RECOVERY_WAITS = (10, 15, 20, 30)  # the library's dropped-stream poll, backed off


class Backoff(QueueStop):
    """Google asked every gemweb process to slow down: nothing is sent until the backoff ends."""


class RequestCount:
    """Requests by kind and by RPC id: one per run (RUN_REQUESTS), one for the whole process."""

    def __init__(self, for_run=False):
        self.total, self.by_kind, self.by_rpc = 0, {}, {}
        self.for_run = for_run  # set up by a caller for the next generate_jobs (it counts the sign-in too)

    def add(self, kind, rpcs=()):
        self.total += 1
        self.by_kind[kind] = self.by_kind.get(kind, 0) + 1
        for rpc in rpcs:
            self.by_rpc[rpc] = self.by_rpc.get(rpc, 0) + 1

    def snapshot(self):
        return {"total": self.total, "by_kind": dict(sorted(self.by_kind.items())),
                "by_rpc": dict(sorted(self.by_rpc.items()))}


RUN_REQUESTS = contextvars.ContextVar("gemweb_requests", default=None)
# one send's requests by kind (a dict produce sets around a send): files that went up with no
# StreamGenerate after them mean the message never reached its chat
SEND_REQUESTS = contextvars.ContextVar("gemweb_send_requests", default=None)
PROCESS_REQUESTS = RequestCount()
TRANSPORT = {"installed": False, "fives": 0, "warned": False}


def request_kind(method, url, params=None):
    """(kind, [rpc ids]) of one request: page, rpc, gen, dl, up, rotate or other."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(str(url))
        host, path = (parts.hostname or "").lower(), parts.path or ""
    except (TypeError, ValueError):
        return "other", []
    rpcs = []
    if host == "gemini.google.com":
        if "batchexecute" in path:
            ids = params.get("rpcids") if isinstance(params, dict) else None
            rpcs = [r for r in str(ids or "").split(",") if r]
            return "rpc", rpcs
        if "StreamGenerate" in path:
            return "gen", rpcs
        if str(method).upper() == "GET" and re.fullmatch(r"(/u/\d+)?/app/?", path):
            return "page", rpcs
        return "other", rpcs
    if host in ("www.google.com", "google.com"):
        return "page", rpcs
    if host == "content-push.googleapis.com":
        return "up", rpcs
    if host == "accounts.google.com":
        return "rotate", rpcs
    if host.endswith(".googleusercontent.com") or host.endswith(".google.com") or host.endswith(".ggpht.com"):
        return "dl", rpcs
    return "other", rpcs


def count_request(kind, rpcs=()):
    PROCESS_REQUESTS.add(kind, rpcs)
    run = RUN_REQUESTS.get()
    if run is not None:
        run.add(kind, rpcs)
    send = SEND_REQUESTS.get()
    if send is not None:
        send[kind] = send.get(kind, 0) + 1
        if kind == "gen":  # pacing and uploads are behind it: the reply's time counts from here
            send["gen_at"] = time.monotonic()


def read_json(path):
    """A small JSON object file, or {} when it is missing, unreadable or not an object."""
    try:
        data = json.loads(read_text(path))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def pace_reserve(kind, now=None):
    """Reserve the next start time for one request of `kind`, machine-wide. Returns the seconds
    to sleep before sending (blocking file work: call it off the event loop). Never raises: a
    pacer file that cannot be used costs pacing, never the request."""
    import random
    gap = PACE_GAPS.get(kind, PACE_GAPS["other"])
    lock = FileLock(PACE_LOCK)
    try:
        lock.acquire(timeout=10)
    except Exception as e:
        if not TRANSPORT["warned"]:
            TRANSPORT["warned"] = True
            log(f"the request pacer is not available ({type(e).__name__}); sending unpaced")
        return 0.0
    try:
        data = read_json(PACE_FILE)
        now = time.time() if now is None else now
        nxt = data.get(kind)
        nxt = float(nxt) if type(nxt) in (int, float) else 0.0
        if nxt > now + 3600:  # from a clock set back, or junk: not a reason to wait an hour
            nxt = now
        start = max(now, nxt)
        data[kind] = start + (gap if kind == "tab" else gap * random.uniform(*PACE_JITTER))
        with contextlib.suppress(Exception):
            atomic_write(PACE_FILE, json.dumps(data))
        return max(0.0, start - now)
    finally:
        lock.release()


def backoff_read():
    """backoff.json as a dict. A missing file is no backoff; a file that cannot be read right now
    (refused for a moment, or junk) keeps the last state this process read, so a read that fails
    never lifts a backoff in force."""
    try:
        data = json.loads(read_text(BACKOFF_FILE))
        data = data if isinstance(data, dict) else {}
    except FileNotFoundError:
        data = {}
    except Exception:
        return dict(TRANSPORT.get("backoff_seen") or {})
    TRANSPORT["backoff_seen"] = data
    return data


def backoff_state(now=None):
    """The backoff in force right now ({until, level, reason, at}), or None. A trip whose file
    write failed still holds this process (kept in memory until it ends)."""
    data = backoff_read()
    now = time.time() if now is None else now
    held = TRANSPORT.get("backoff_unsaved")
    until = data.get("until")
    live = data if type(until) in (int, float) and until > now else None
    if held and held.get("until", 0) > now and (live is None or held["until"] > live["until"]):
        return dict(held)
    return live


def backoff_level(data, now):
    """The level a new backoff builds on: one level forgiven per clean hour since the last ended."""
    level, until = data.get("level"), data.get("until")
    level = level if type(level) is int and level >= 0 else 0
    if type(until) in (int, float) and now > until:
        level = max(0, level - int((now - until) // BACKOFF_DECAY))
    return min(level, 16)


def backoff_trip(reason, until=None, now=None):
    """Start (or lengthen) the machine-wide backoff: 120 s x 2^level, at most 2 h, or until the
    given time (a usage limit's reset). One event raises the level once: a trip with the same
    reason while that backoff is still in force (every parallel stream or process hitting the same
    block or limit) keeps the backoff and its level, and only a later `until` (a usage reset)
    lengthens it. A different reason while in force is a new event and doubles the wait. Returns
    the state in force. Never raises."""
    now = time.time() if now is None else now
    given = until if type(until) in (int, float) and until > now else None
    why = str(reason)[:200]
    try:
        with FileLock(BACKOFF_LOCK):
            data = read_json(BACKOFF_FILE)
            old = data.get("until")
            if type(old) in (int, float) and old > now and data.get("reason") == why:  # the same event
                if given is None or given <= old:
                    TRANSPORT["backoff_seen"] = data
                    return data
                state = dict(data, until=given)
            else:
                level = backoff_level(data, now)
                wait = min(BACKOFF_CAP, BACKOFF_BASE * 2 ** level)
                end = given or now + wait
                if type(old) in (int, float) and old > end:
                    end = old  # a longer backoff already runs
                state = {"until": end, "level": level + 1, "reason": why, "at": now}
            atomic_write(BACKOFF_FILE, json.dumps(state))
            TRANSPORT["backoff_seen"] = state
            TRANSPORT["backoff_unsaved"] = None
    except Exception as e:
        log(f"could not write the backoff file ({type(e).__name__}); this process holds the backoff itself")
        held = TRANSPORT.get("backoff_unsaved")
        if held and held.get("until", 0) > now and (given is None or given <= held["until"]):
            return dict(held)
        state = {"until": given or now + BACKOFF_BASE, "level": 1, "reason": why, "at": now}
        TRANSPORT["backoff_unsaved"] = state  # backoff_state() honours it even without the file
    log(f"backing off until {time.strftime('%H:%M:%S', time.localtime(state['until']))}: {reason}")
    return state


def backoff_message(state):
    left = max(0, math.ceil(state["until"] - time.time()))
    when = time.strftime("%H:%M:%S", time.localtime(math.ceil(state["until"])))
    reason = state.get("reason") or "a rate limit"
    return (f"3gen paused its own requests to slow down after {reason}. "
            f"Local wait ends at {when} ({left} s remaining).")


def backoff_check():
    """Raise Backoff while a backoff is in force (checked before every request)."""
    state = backoff_state()
    if state is not None:
        raise Backoff(backoff_message(state))


def note_status(code, kind=None):
    """Watch every answer: a 429 starts a backoff at once, FIVES_TRIP server errors in a row too.
    Only a success (2xx) of a request kind that failed in the current run of errors ends it: the
    good downloads or page answers between failing generations do not hide that the generations
    keep failing. `kind` None (a caller that does not say) resets on any answer below 400."""
    if code == 429:
        TRANSPORT["fives"] = 0
        backoff_trip("HTTP 429 (too many requests)")
    elif type(code) is int and 500 <= code < 600:
        if not TRANSPORT["fives"]:
            TRANSPORT["fives_kinds"] = set()
        TRANSPORT["fives"] += 1
        TRANSPORT.setdefault("fives_kinds", set()).add(kind)
        if TRANSPORT["fives"] >= FIVES_TRIP:
            TRANSPORT["fives"] = 0
            backoff_trip(f"{FIVES_TRIP} server errors in a row (last HTTP {code})")
    elif type(code) is int and code < 400:
        if kind is None or (200 <= code < 300 and kind in TRANSPORT.get("fives_kinds", ())):
            TRANSPORT["fives"] = 0


def usage_reset_time(client):
    """The 5-hour window's reset (epoch seconds) if this client happens to know it, else None."""
    try:
        reset = (getattr(client, "usage_info", None) or {}).get("current_5h", {}).get("reset_at")
        return dt.datetime.fromisoformat(reset).timestamp() if reset else None
    except Exception:
        return None


def note_failure(e, client=None):
    """A failure that means Google wants every run to stop for a while starts the backoff:
    temporarily blocked (429 / IP flagged) or a usage limit (until its reset). Never raises."""
    try:
        from gemini_webapi.exceptions import TemporarilyBlockedError, UsageLimitExceededError
        if cause_of(e, Backoff) is not None:
            return
        blocked = cause_of(e, TemporarilyBlockedError)
        if blocked is not None:
            if TRANSPORT["installed"] and ("HTTP 429" in str(blocked) or status_of(e) == 429):
                return  # that 429 went through the transport, which has tripped the backoff for it
            backoff_trip("temporarily blocked by Google")
        elif cause_of(e, UsageLimitExceededError) is not None:
            backoff_trip("usage limit reached", until=usage_reset_time(client) or time.time() + USAGE_LIMIT_WAIT)
    except Exception:
        pass


def ensure_transport():
    """Install the pacing/backoff/counting wrapper on curl_cffi's AsyncSession.request, once per
    process. Every library request (page loads, RPCs, generations, uploads, downloads) passes it."""
    if TRANSPORT["installed"]:
        return
    from curl_cffi.requests import AsyncSession
    original = AsyncSession.request
    if getattr(original, "gemweb_paced", False):
        TRANSPORT["installed"] = True
        return

    async def request(self, method, url, *args, **kwargs):
        kind, rpcs = request_kind(method, url, kwargs.get("params"))
        backoff_check()
        delay = await asyncio.to_thread(pace_reserve, kind)
        if delay > 0:
            await asyncio.sleep(delay)
            backoff_check()  # a backoff may have started while this request waited its turn
        count_request(kind, rpcs)
        response = await original(self, method, url, *args, **kwargs)
        note_status(getattr(response, "status_code", None), kind)
        return response

    request.gemweb_paced = True
    request.gemweb_original = original
    AsyncSession.request = request
    TRANSPORT["installed"] = True


def requests_entry(counter, images, backoff=None):
    """The run log line with this run's request count (and a local credit estimate)."""
    snap = counter.snapshot()
    state = backoff if backoff is not None else backoff_state()
    return {"requests": True, **snap, "images": images,
            "per_image": round(snap["total"] / images, 2) if images else None,
            "credits_est": images * CREDITS_PER_IMAGE,
            "backoff": ({"until": round(state["until"]), "level": state.get("level"), "reason": state.get("reason")}
                        if state else None),
            "at": dt.datetime.now().isoformat(timespec="seconds")}


# ---------------------------------------------------------------- the saved session (one open tab)
# Like one open browser tab: sign in once (one page load + one batch), save what the page handed
# out, and reuse it in every later run (CLI, MCP, agents) without a request. Only when Google
# rejects it (or the sign-in, account or pin changed) is the page loaded again, once.

SESSION_CACHE = PRIVATE / "session_cache.json"
SESSION_LOCK = PRIVATE / "session_cache.lock"    # held for the file write only
SIGNIN_LOCK = PRIVATE / "session_signin.lock"    # held across a page load: one sign-in at a time
SESSION_VERSION = 1
SIGNIN_WAIT = 120  # seconds a process waits for another one's sign-in before loading itself
SESSION_TRUST = 300  # seconds a page-loaded session is trusted: a refusal within them is not a stale token
SIGNED_OUT_MARK = PRIVATE / "signed_out.json"  # a page load that found this sign-in signed out
SIGNED_OUT_HOLD = 1800  # seconds later runs fail fast on the same cookies instead of loading the page again


def stateful(obj):
    """Whether a client (or client class) supports saved sessions (the locally patched library)."""
    return callable(getattr(obj, "export_state", None)) and callable(getattr(obj, "clone", None))


def configure_client(client):
    """gemweb's transport policy on a library client: no library retries (gemweb has its own), no
    heartbeat, no usage read after a generation, backed-off recovery polls, reuse on re-init."""
    for name, value in (("gen_retries", 0), ("rpc_retries", 0), ("page_retries", 1), ("heartbeat", False),
                        ("usage_after_generate", False), ("recovery_waits", RECOVERY_WAITS),
                        ("default_setup", "none")):
        with contextlib.suppress(Exception):
            setattr(client, name, value)
    return client


def load_session(who, index):
    """The saved session of this sign-in and account number, or None."""
    data = read_json(SESSION_CACHE)
    if data.get("version") != SESSION_VERSION or not who or data.get("who") != who:
        return None
    entry = (data.get("sessions") or {}).get(str(index)) if isinstance(data.get("sessions"), dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get("access_token"), str) or not entry["access_token"]:
        return None
    return entry


def save_session(who, index, state):
    """Save (merge) one account's session state, atomically and under the file lock. Never raises."""
    if not who or not isinstance(state, dict):
        return False
    try:
        with FileLock(SESSION_LOCK):
            data = read_json(SESSION_CACHE)
            if data.get("version") != SESSION_VERSION or data.get("who") != who:
                data = {"version": SESSION_VERSION, "who": who, "sessions": {}}
            sessions = data.get("sessions") if isinstance(data.get("sessions"), dict) else {}
            sessions[str(index)] = {**state, "who": who, "account_index": str(index), "saved_at": time.time()}
            data["sessions"] = sessions
            atomic_write(SESSION_CACHE, json.dumps(data))
        return True
    except Exception as e:
        log(f"could not save the session for reuse ({type(e).__name__})")
        return False


def drop_session(who, index, token=None):
    """Forget a saved session Google rejected. With `token`, only if it still holds that token (a
    newer one another process saved meanwhile stays). Never raises."""
    try:
        with FileLock(SESSION_LOCK):
            data = read_json(SESSION_CACHE)
            sessions = data.get("sessions") if isinstance(data.get("sessions"), dict) else {}
            entry = sessions.get(str(index))
            if data.get("who") != who or not isinstance(entry, dict):
                return False
            if token is not None and entry.get("access_token") != token:
                return False
            del sessions[str(index)]
            atomic_write(SESSION_CACHE, json.dumps(data))
            return True
    except Exception:
        return False


@contextlib.asynccontextmanager
async def signin_turn():
    """One page-load sign-in at a time across processes; a process that waits then finds the
    session the other one saved. After SIGNIN_WAIT it goes ahead anyway."""
    lock = FileLock(SIGNIN_LOCK)
    deadline = time.monotonic() + SIGNIN_WAIT
    while not lock.try_acquire():
        if lock.error or time.monotonic() > deadline:
            break
        await asyncio.sleep(0.1)
    try:
        yield
    finally:
        lock.release()


def session_usable(entry, want=None):
    """A saved session counts when it is for the address this run must be on (if any)."""
    if entry is None:
        return False
    return not want or entry.get("account_address") == want


def check_abuse(client):
    """The abuse status a page-load sign-in read: anything but clean stops gemweb (and every
    other gemweb process, through the backoff)."""
    abuse = getattr(client, "abuse_status", None)
    if isinstance(abuse, dict) and abuse.get("is_clean") is False:
        state = backoff_trip(f"account abuse status is not clean (code {abuse.get('status_code')})")
        raise Backoff("Google reports an abuse flag on this account (status code "
                      f"{abuse.get('status_code')}); gemweb stops until "
                      f"{time.strftime('%H:%M', time.localtime(state['until']))}. Check gemini.google.com")


def signed_out_key(client):
    """A one-way key of the cookies a sign-in starts from (__Secure-1PSID and __Secure-1PSIDTS):
    a new hand-over or a rotation changes it. None when the client holds neither."""
    try:
        jar = jar_cookies(client)
    except Exception:
        return None
    psid, ts = jar.get("__Secure-1PSID"), jar.get("__Secure-1PSIDTS")
    if not psid:
        return None
    return hashlib.sha256(f"{psid}|{ts or ''}".encode("utf-8", "surrogatepass")).hexdigest()[:16]


def remember_signed_out(who, key):
    """A page load found this sign-in signed out: later runs on the same cookies fail fast for
    SIGNED_OUT_HOLD s instead of loading the page again. Never raises."""
    if not who or not key:
        return
    with contextlib.suppress(Exception):
        atomic_write(SIGNED_OUT_MARK, json.dumps({"who": who, "key": key, "at": time.time()}))


def known_signed_out(who, key, now=None):
    """Whether a page load less than SIGNED_OUT_HOLD s ago found these very cookies signed out."""
    if not who or not key:
        return False
    data = read_json(SIGNED_OUT_MARK)
    at = data.get("at")
    now = time.time() if now is None else now
    return (data.get("who") == who and data.get("key") == key and type(at) in (int, float)
            and 0 <= now - at < SIGNED_OUT_HOLD)


def forget_signed_out():
    with contextlib.suppress(OSError):
        SIGNED_OUT_MARK.unlink()


def wrong_account(number, found, want):
    """The masked 'wrong Google account' stop for /u/<number>/ showing `found` instead of `want`."""
    seen = mask_address(found) if found else "an account whose address the page does not show"
    asked = "this run asked for" if address_arg(os.environ.get("GEMWEB_ADDRESS")) else "gemweb is pinned to"
    return QueueStop(f"wrong Google account: /u/{number}/ is {seen}, but {asked} "
                     f"{mask_address(want)}. Nothing was generated. Set the right number (python gemweb.py "
                     "set-account N), or pin this account instead (python gemweb.py doctor --pin)")


async def page_signin(client, psid, who, index, want=None):
    """One page load + one batch (setup "lean"), then save the state for reuse. A sign-in found
    signed out is remembered (known_signed_out), so the next runs on the same cookies send
    nothing. `want`: the address this run must be on; a page that shows another address stops
    here and is never saved as the shared session."""
    from gemini_webapi.exceptions import AuthError
    key = signed_out_key(client)
    if await asyncio.to_thread(known_signed_out, who, key):
        raise AuthError("signed out (a page load a few minutes ago found these cookies signed out; "
                        "nothing was sent)")
    await before_login(psid)
    try:
        await client.init(timeout=300, auto_refresh=False, setup="lean")
    except AuthError:
        await asyncio.to_thread(remember_signed_out, who, key)
        raise
    client.gemweb_fresh = True
    client.gemweb_signed_in_at = time.monotonic()
    client.gemweb_address_at = time.time()
    if session_dead(client):
        await asyncio.to_thread(remember_signed_out, who, key)
        return client
    await asyncio.to_thread(forget_signed_out)
    check_abuse(client)
    found = known_address(client)
    if want and found and found != want:
        raise wrong_account(index, found, want)
    await asyncio.to_thread(save_session, who, index, {**client.export_state(), "address_at": time.time()})
    return client


def may_reload(client):
    """Whether a refused request on this connection may load the page once more: a session taken
    from the saved file may be stale; one this process loaded less than SESSION_TRUST s ago is
    not (a refusal then is not about the token, and loading again would not change it)."""
    if not stateful(client):
        return False
    if getattr(client, "gemweb_fresh", True) is False:
        return True
    since = getattr(client, "gemweb_signed_in_at", None)
    return type(since) is float and time.monotonic() - since > SESSION_TRUST


def adopt_age(client, entry):
    """Mark a connection that took a saved session: trusted for what is left of SESSION_TRUST."""
    saved = entry.get("saved_at") if isinstance(entry, dict) else None
    age = max(0.0, time.time() - saved) if type(saved) in (int, float) else float(SESSION_TRUST + 1)
    client.gemweb_signed_in_at = time.monotonic() - age
    at = entry.get("address_at") if isinstance(entry, dict) else None
    client.gemweb_address_at = float(at) if type(at) in (int, float) else 0.0


async def open_session(cookies, client_type, want=None):
    """The lead connection: the saved session when it fits (no request), else one page load whose
    state is saved for every later run. A library without saved sessions signs in as before."""
    psid = cookies.get("__Secure-1PSID") if isinstance(cookies, dict) else None
    client = client_type(cookies=cookies)
    if not stateful(client):
        await client.init(timeout=300, auto_refresh=False)
        return client
    ensure_transport()
    configure_client(client)
    who, index = session_who(psid), trash_account()
    try:
        entry = await asyncio.to_thread(load_session, who, index)
        if session_usable(entry, want):
            await client.init(timeout=300, auto_refresh=False, setup="none", state=entry)
            client.gemweb_fresh = False
            adopt_age(client, entry)
            return client
        async with signin_turn():
            entry = await asyncio.to_thread(load_session, who, index)  # another process may have signed in
            if session_usable(entry, want):
                await client.init(timeout=300, auto_refresh=False, setup="none", state=entry)
                client.gemweb_fresh = False
                adopt_age(client, entry)
                return client
            return await page_signin(client, psid, who, index)
    except BaseException:
        await close_quietly(client)
        raise


async def clone_session(lead, cookies, client_type):
    """An extra connection: a clone of the lead (own HTTP session, same cookies and state, no
    request). A clone that fails falls back to one page load of its own."""
    twin = None
    try:
        twin = configure_client(lead.clone())
        await twin.init(timeout=300, auto_refresh=False, setup="none")
        twin.gemweb_fresh = getattr(lead, "gemweb_fresh", False)
        for name in ("gemweb_signed_in_at", "gemweb_address_at"):  # same session, same age
            if hasattr(lead, name):
                setattr(twin, name, getattr(lead, name))
        return twin
    except asyncio.CancelledError:
        if twin is not None:
            await close_quietly(twin)
        raise
    except Exception as e:
        if twin is not None:
            await close_quietly(twin)
        log(f"could not clone the connection ({type(e).__name__}); loading the page for it")
    psid = cookies.get("__Secure-1PSID") if isinstance(cookies, dict) else None
    twin = configure_client(client_type(cookies=cookies))
    try:
        await before_login(psid)
        await twin.init(timeout=300, auto_refresh=False, setup="lean")
        twin.gemweb_fresh = True
        twin.gemweb_signed_in_at = time.monotonic()
        twin.gemweb_address_at = time.time()
        return twin
    except BaseException:
        await close_quietly(twin)
        raise


def session_rejected(e, client=None):
    """Whether Google refused the session itself (signed out, invalid token), as opposed to a
    limit, a block or a transient fault."""
    if cause_of(e, QueueStop) is not None:
        return False
    from gemini_webapi.exceptions import AuthError
    return (cause_of(e, AuthError) is not None or status_of(e) in (400, 401, 403)
            or (client is not None and session_dead(client)))


async def reload_session(client, psid):
    """Google rejected this connection's saved session: forget it and load the page once (unless
    another process already saved a newer session, which is then taken without a request)."""
    who, index = session_who(psid), trash_account()
    rejected = getattr(client, "access_token", None)
    await asyncio.to_thread(drop_session, who, index, rejected)
    await close_quietly(client)
    with contextlib.suppress(Exception):
        client.gemweb_dead = False
    want = wanted_address()
    async with signin_turn():
        entry = await asyncio.to_thread(load_session, who, index)
        if entry is not None and entry.get("access_token") != rejected and session_usable(entry, want):
            await client.init(timeout=300, auto_refresh=False, setup="none", state=entry)
            client.gemweb_fresh = True  # newer than the refused one: a refusal of it is not reloaded at once
            adopt_age(client, entry)
            return client
        client.access_token = None
        # the page's address is checked against the pin before the new session is saved for everyone
        await page_signin(client, psid, who, index, want=want)
    if session_dead(client):
        from gemini_webapi.exceptions import AuthError
        raise AuthError("session signed out")
    return client


async def read_usage(client):
    """The on-demand usage read: ONE request (jSf9Qc) on a connection that is already open."""
    await ensure_running(client)
    await client._fetch_usage_info()
    return dict(getattr(client, "usage_info", None) or {})


def usage_lines(info):
    """Plain lines for a usage_info dict."""
    lines = []
    tier = (info.get("tier") or {}).get("label") if isinstance(info.get("tier"), dict) else None
    if tier:
        lines.append(f"plan: {tier}")
    for key, label in (("current_5h", "5-hour window"), ("weekly", "weekly")):
        m = info.get(key)
        if not isinstance(m, dict):
            continue
        reset = m.get("reset_at")
        try:
            reset = dt.datetime.fromisoformat(reset).strftime("%Y-%m-%d %H:%M") if reset else None
        except (TypeError, ValueError):
            pass
        lines.append(f"{label}: {m.get('remaining_credits')} credits left, {m.get('usage_percentage')}% used"
                     + (f", resets {reset}" if reset else ""))
    if info.get("ai_credits_remaining") is not None:
        lines.append(f"AI credits: {info['ai_credits_remaining']}")
    return lines or ["Google returned no usage figures"]


# ---------------------------------------------------------------- client pool

ROTATE_LOCK = PRIVATE / "rotate.lock"
ROTATE_MARK = PRIVATE / "last_rotate"
ROTATE_EVERY = 600  # seconds; the library's own default refresh interval


def mark_dead(client):
    """Remember that Google rejected this client's session: the library does not always notice."""
    try:
        client.gemweb_dead = True
    except Exception:
        pass


def session_dead(client):
    return (getattr(client, "gemweb_dead", False) is True
            or getattr(getattr(client, "account_status", None), "name", "") == "UNAUTHENTICATED")


def jar_cookies(client):
    return {c.name: c.value for c in client.cookies.jar
            if isinstance(c.name, str) and isinstance(c.value, str) and c.value}


GEMINI_ONLY = ("OSID", "__Secure-OSID", "COMPASS")  # the library keeps these on gemini.google.com alone


async def adopt_feed(clients, base_psid):
    """Chrome owns the session: hand the newer values the extension saved to every client that is
    not signed out, so a long-lived pool keeps up with the browser. True when a client took new
    values. Never raises, never sends a request."""
    try:
        fed = json.loads(await asyncio.to_thread(read_text, COOKIES)).get("cookies") or {}
        if not isinstance(fed, dict) or fed.get("__Secure-1PSID") != base_psid:
            return False  # another sign-in: the next pool starts with it
        took = False
        for c in clients:
            if session_dead(c):
                continue
            held = jar_cookies(c)
            # the library's setter puts every name on .google.com: Gemini-only cookies stay as they are
            changed = {k: v for k, v in fed.items() if held.get(k) != v and k not in GEMINI_ONLY
                       and isinstance(v, str) and cookie_ok(k, v)}
            if changed:
                c.cookies = changed
                took = True
        return took
    except Exception as e:
        log(f"could not take the sign-in from Chrome: {type(e).__name__}")
        return False


async def refresh_session(clients, base_psid, force=False):
    """Rotate the short-lived __Secure-1PSIDTS (Google ends sessions that never rotate), at most one
    request every 10 min account-wide, then hand what changed to every client so none keeps a stale
    value. True only after a real rotation that every client took. Never raises.
    While the Chrome extension owns cookies.json nothing is rotated: Chrome's values are taken."""
    if cookies_source() == FEED_SOURCE:
        return await adopt_feed(clients, base_psid)
    lock = FileLock(ROTATE_LOCK)
    try:
        from gemini_webapi.exceptions import AuthError
        from gemini_webapi.utils.rotate_1psidts import get_cookies_cache_path, rotate_1psidts
        live = [c for c in clients if getattr(c, "_running", False) and not session_dead(c)]
        if not live or not lock.try_acquire():
            return False  # nothing to rotate with, or another gemweb process is rotating right now
        age = time.time() - ROTATE_MARK.stat().st_mtime if ROTATE_MARK.exists() else -1
        if not force and 0 <= age < ROTATE_EVERY:  # a mark from the future (clock set back) counts as stale
            return False
        source = live[0]
        old = jar_cookies(source)
        # The library sends nothing while its own cache file is under a minute old. Every other call
        # is a real request, and the mark spaces requests, whatever the answer: a failed one, or one
        # that brings no new value, must not be repeated on every call either.
        cache = get_cookies_cache_path(base_psid=base_psid)
        if cache and cache.is_file() and time.time() - cache.stat().st_mtime <= 60:
            # The library skips the request while that file is under a minute old, but every client
            # close rewrites it. The mark (checked above, under ROTATE_LOCK) is what spaces rotations
            # account-wide, so a rotation that is due is not put off by such a write.
            with contextlib.suppress(OSError):
                back = time.time() - 120
                os.utime(cache, (back, back))
        sends = not (cache and cache.is_file() and time.time() - cache.stat().st_mtime <= 60)
        failed = None
        try:
            await rotate_1psidts(source._live_client, base_psid=base_psid)
        except Exception as e:
            failed = e
        fresh = jar_cookies(source)
        # Only what the rotation changed is handed on. The library's setter puts every name it is given
        # on .google.com, which would send the Gemini-only cookies to the download host as well.
        changed = {k: v for k, v in fresh.items() if old.get(k) != v and k not in GEMINI_ONLY}
        if sends or "__Secure-1PSIDTS" in changed:
            ROTATE_MARK.touch()
        if isinstance(failed, AuthError):
            mark_dead(source)  # HTTP 401: Google signed this session out
        if failed is not None:
            raise failed
        if "__Secure-1PSIDTS" not in changed:
            return False  # no new value, so no rotation
        rotated_at = time.time()
        with contextlib.suppress(Exception):
            source.gemweb_rotated_at = rotated_at  # Pool.close saves it again if the save below is refused
        handed = True
        for c in clients:  # stopped ones too: they sign in again later with what they hold
            if c is not source and not session_dead(c):
                try:
                    c.cookies = changed
                except Exception:
                    handed = False
        await asyncio.to_thread(persist_cookies, base_psid, [list(source.cookies.jar)], rotated_at, old)
        return handed
    except Exception as e:
        log(f"session refresh skipped: {type(e).__name__}")
        return False
    finally:
        lock.release()


def drop_stale_cache(psid):
    """The library tries its own cookie cache before the cookies it is given, and every client close
    rewrites that cache with what the client held, so in feed mode it can only hold values older
    than Chrome's. While Chrome feeds cookies.json the cache is removed before every login: each
    login starts with Chrome's current values. Never raises."""
    try:
        from gemini_webapi.utils.rotate_1psidts import get_cookies_cache_path
        cache = get_cookies_cache_path(base_psid=psid) if psid else None
        if cache and cache.is_file():
            cache.unlink()
    except Exception:
        pass


async def before_login(psid):
    """What a login needs first: in feed mode, no library cache in the way."""
    if psid and await asyncio.to_thread(cookies_source) == FEED_SOURCE:
        await asyncio.to_thread(drop_stale_cache, psid)


async def ensure_running(client):
    if not getattr(client, "_running", True):
        try:
            await before_login(jar_cookies(client).get("__Secure-1PSID"))
        except Exception:
            pass
        await client.init(timeout=300, auto_refresh=False)


async def close_quietly(client):
    try:
        await client.close()
    except Exception:
        pass


PIN_MARK = PRIVATE / "pin_ok"  # the last account check that passed: sign-in, account number, address
PIN_EVERY = 86400              # seconds; under the same cookies /u/N/ stays the same Google account


async def account_address(client, number=None):
    """The Google address the signed-in Gemini page of this account (or of /u/<number>/) shows,
    lowercase, or None."""
    from gemini_webapi.constants import Endpoint, Headers, account_url
    await ensure_running(client)
    if number is None:
        url = account_url(Endpoint.INIT)
    else:  # the same page account_url makes for that number, without touching GEMINI_ACCOUNT_INDEX
        url = Endpoint.INIT.value if number == 0 else f"https://gemini.google.com/u/{int(number)}/app"
    r = await client._live_client.get(url, headers=Headers.GEMINI.value)
    m = re.search(r'"oPEP7c":"([^"]+)"', r.text or "")
    found = m.group(1).strip().lower() if m else ""
    return found if "@" in found else None


def known_address(client):
    """The address the connection's page load showed (kept in the saved session), or None."""
    found = getattr(client, "account_address", None)
    return found.strip().lower() if isinstance(found, str) and "@" in found else None


def trusted_address(client, now=None):
    """known_address, but only when a page showed it less than PIN_EVERY s ago (this process's own
    page load, or a saved session whose page load is that recent). An older saved address is not
    proof of which Google account /u/N/ is today: the caller reads the page (at most once a day)."""
    found = known_address(client)
    at = getattr(client, "gemweb_address_at", None)
    now = time.time() if now is None else now
    if found is None or type(at) not in (int, float) or not 0 <= now - at < PIN_EVERY:
        return None
    return found


async def check_pin(client, psid):
    """The account pin (doctor --pin): stop before anything is generated when this sign-in's
    /u/N/ is not the pinned Google address. The address comes with the sign-in (the page load
    shows it, the saved session keeps it), so every run checks it for free. Only a connection
    that does not know it asks the page, and a check that passed that way is remembered for a
    day. --account <address> checks against that address for its run instead of the pin."""
    want = wanted_address()
    if not want:
        return
    number = os.environ.get("GEMINI_ACCOUNT_INDEX", "0")
    found = trusted_address(client)  # a page showed it less than a day ago (this sign-in or the saved one)
    asked = False
    if found is None:
        key = f"{session_who(psid)} {number} {want}"
        try:
            if read_text(PIN_MARK) == key and 0 <= time.time() - PIN_MARK.stat().st_mtime < PIN_EVERY:
                return
        except (OSError, ValueError):
            pass
        try:
            found = await asyncio.wait_for(account_address(client), 60)
            asked = True
        except Exception as e:
            raise QueueStop(f"could not check which Google account this is ({type(e).__name__}); nothing was "
                            "generated. Try again, or remove the pin: python gemweb.py doctor --unpin") from e
    if found != want:
        raise wrong_account(number, found, want)
    if asked:  # the page itself was read: remembered for a day
        with contextlib.suppress(Exception):
            await asyncio.to_thread(atomic_write, PIN_MARK, f"{session_who(psid)} {number} {want}")


async def scan_accounts(stop_at=None):
    """[(number, address)] for the Google accounts the saved sign-in holds, from /u/0/ upward. A
    browser numbers its signed-in accounts 0, 1, 2 ... without gaps; past the last one Google shows
    an earlier account again or none, which ends the list. stop_at: stop once that address is seen."""
    pool = Pool(1)
    pool.pinned = False   # this is how the right account gets found
    pool.sweeps = False   # no background chat deletes on this short-lived connection
    found = []
    complete = False  # True once the list ended by itself: no stop_at hit, no page that failed
    before = os.environ.get("GEMINI_ACCOUNT_INDEX")
    os.environ["GEMINI_ACCOUNT_INDEX"] = "0"  # sign in as the first account: it always exists
    try:
        await pool.start()
        client = pool.clients[0]
        for number in range(ACCOUNT_SCAN):
            try:
                # the sign-in page showed it (today: an older saved address is read again)
                address = trusted_address(client) if number == 0 else None
                if address is None:
                    address = await asyncio.wait_for(account_address(client, number), 60)
            except Exception as e:
                if not found:
                    raise
                log(f"/u/{number}/ could not be read ({type(e).__name__}); the list ends there")
                break
            if not address or any(a == address for _, a in found):
                complete = True
                break
            found.append((number, address))
            if address == stop_at:
                break
        else:
            complete = True  # ACCOUNT_SCAN accounts: as far as gemweb looks
    finally:
        await close_apart(pool)
        if before is None:
            os.environ.pop("GEMINI_ACCOUNT_INDEX", None)
        else:
            os.environ["GEMINI_ACCOUNT_INDEX"] = before
    if complete and found:  # the whole list: the extension's account menu shows it
        with contextlib.suppress(Exception):
            await asyncio.to_thread(remember_accounts, fingerprint(pool.cookies), found)
    return found


ACCOUNTS_SEEN = PRIVATE / "accounts.json"  # the last whole accounts list, for the sign-in it was read under
ACCOUNTS_FRESH = 86400  # seconds the extension's menu shows a saved list before it looks again


def remember_accounts(who, found):
    atomic_write(ACCOUNTS_SEEN, json.dumps({"who": who, "at": time.time(),
                                            "accounts": [[n, a] for n, a in found]}))


def seen_accounts(who):
    """(when, [(number, address)]) of the last whole list read under this sign-in, or None."""
    try:
        data = json.loads(read_text(ACCOUNTS_SEEN))
        if data.get("who") != who or not isinstance(data.get("at"), (int, float)):
            return None
        found = [(account_number(n), address_arg(a)) for n, a in data["accounts"]]
    except Exception:
        return None
    if not found or any(n is None or a is None for n, a in found):
        return None
    return float(data["at"]), found


def choose_account(who, number, address):
    """The extension's account menu: make /u/<number>/ the default and pin its address, but only
    as a pair the last list read under this sign-in showed (never an address the page did not show)."""
    seen = seen_accounts(who)
    number, address = account_number(number), address_arg(address)
    if not seen or number is None or address is None or (number, address) not in seen[1]:
        raise LookupError("that account is not in the current list; look again")
    update_settings({"account": number, "pin": address})
    return number, address


def recall_account(address):
    """The /u/N/ number this address has, from the saved sessions (no request): one whose page load
    showed this address. None when none does (then the pages are read). That session is the one the
    run then uses without a request, and the run's pin check (against --account) still guards it, so
    a stale number stops with "wrong Google account", never generates. The accounts list
    (accounts.json) is not used here: an account removed from the browser would still be listed."""
    try:
        cookies = json.loads(read_text(COOKIES))["cookies"]
        psid = cookies.get("__Secure-1PSID")
    except Exception:
        return None
    who = session_who(psid)
    if not who:
        return None
    for number in range(ACCOUNT_SCAN):
        entry = load_session(who, number)
        if isinstance(entry, dict) and isinstance(entry.get("account_address"), str) \
                and entry["account_address"].strip().lower() == address:
            return number
    return None


async def find_account(address, recall=True):
    """The /u/N/ number of this Google address in the saved sign-in; exits with the list if absent.
    With `recall`, what is saved locally answers first (no request); the pages are read only when it
    does not (set-account, which saves the number for good, always reads them)."""
    number = await asyncio.to_thread(recall_account, address) if recall else None
    if number is not None:
        return number
    found = await scan_accounts(stop_at=address)
    for number, seen in found:
        if seen == address:
            return number
    listing = ", ".join(f"{n} = {mask_address(a)}" for n, a in found) or "none could be read"
    raise SystemExit(f"{mask_address(address)} is not one of the accounts this sign-in holds "
                     f"({listing}). Sign it in to Chrome, or pick one of these.")


async def list_accounts():
    """The accounts command: every account's number and (masked) address, with the default and pin."""
    found = await scan_accounts()
    if not found:
        print("No account address could be read from the Gemini page.")
        return 1
    default, pin = saved_account(), saved_pin()
    print("Google accounts in this sign-in (the number is the N in gemini.google.com/u/N/):")
    for number, address in found:
        notes = [word for word, on in (("default", number == default), ("pinned", address == pin)) if on]
        print(f"  {number}  {mask_address(address)}" + (f"   {', '.join(notes)}" if notes else ""))
    if len(found) == ACCOUNT_SCAN:
        print(f"  (only the first {ACCOUNT_SCAN} are checked)")
    if default not in [n for n, _ in found]:
        print(f"  The default account {default} is not in this list: pick one of these.")
    print("Pick one: python gemweb.py set-account <number or address>")
    return 0


async def set_account_address(address):
    """set-account <address>: find its number, make that the default and pin the address."""
    number = await find_account(address, recall=False)
    old = saved_pin()
    await asyncio.to_thread(update_settings, {"account": number, "pin": address})
    print(f"Default account set to {number} (gemini.google.com/u/{number}/): {mask_address(address)}, "
          "pinned, so another account is never used by mistake")
    if old and old != address:
        print(f"The old pin ({mask_address(old)}) is replaced.")
    return 0


class Janitor:
    """Works off the delete list that older gemweb versions left (saved working chats). New runs
    use temporary chats and add nothing to it. It never signs in on its own: each delete borrows an
    idle connection of the pool that no job is waiting for (Pool.borrow_idle), and it only runs
    when the list holds entries: at Pool.close (CLI runs) or from the MCP reaper while no call
    runs. A failed delete never shares a connection with a running generation (the connection is
    borrowed whole)."""

    def __init__(self, pool):
        self.pool = pool
        self.client = None    # kept for callers that look for it: the janitor has no connection of its own
        self.tasks = {}       # chat id -> its running delete
        self.left = set()     # chats this process tried and could not delete
        self.gate = asyncio.Semaphore(1)  # one delete at a time
        self.warming = None   # kept for compatibility: there is no early sign-in any more
        self.fails = 0        # refused deletes in a row
        self.rest_until = 0   # monotonic time before which nothing is tried
        self.closing = False

    def resting(self):
        """Whether deletes are on hold: the pool is closing, its session is signed out, or the last
        tries failed moments ago. Chats skipped that way stay on the delete list as they are."""
        clients = self.pool.clients
        return (self.closing or time.monotonic() < self.rest_until
                or bool(clients) and all(session_dead(c) for c in clients))

    def setback(self, e, sent=False):
        """A delete Google answers with a sign-out, a block or a rate limit, or two refused deletes
        in a row: stop trying for a while (a minute, ten after a hard refusal)."""
        try:
            hard = signed_out(e) or classify(e)[0] == "stop"
        except Exception:
            hard = False
        if hard or not sent or self.fails >= 2:
            self.rest_until = time.monotonic() + JANITOR_REST * (10 if hard else 1)

    async def remove(self, cid, swept=False):
        lock, client, sent, left = None, None, False, True
        try:
            async with self.gate:
                if self.resting():
                    return
                lock = FileLock(trash_path(cid).with_suffix(".lock"))
                if not lock.try_acquire() and lock.error is None:
                    left = False  # another gemweb process is deleting this very chat
                    return
                if swept and not trash_path(cid).exists():
                    left = False  # deleted and crossed off by another process since the sweep read it
                    return
                # an existing idle connection, borrowed whole; jobs waiting for one go first
                async with self.pool.borrow_idle(self.resting) as client:
                    if client is None or self.resting():
                        return
                    await asyncio.wait_for(ensure_running(client), 60)
                    sent = True
                    await asyncio.wait_for(client.delete_chat(cid), 60)
                self.fails = 0
            await asyncio.to_thread(trash_done, cid)
            left = False
        except Exception as e:
            if signed_out(e):
                mark_dead(client)
            self.fails += sent  # only a delete that went out and was refused counts as a try
            self.setback(e, sent)  # before the next await: the delete waiting behind this one sees it
            if sent:
                await asyncio.to_thread(trash_bump, cid)
            log(f"could not remove the working chat {cid} yet ({type(e).__name__}); "
                "it stays on the delete list")
        finally:
            if lock is not None and lock.fh:  # held until the marker is settled, then the lock file goes
                lock.release()
                with contextlib.suppress(OSError):
                    lock.path.unlink()
            (self.left.add if left else self.left.discard)(cid)
            self.tasks.pop(cid, None)

    def schedule(self, cid, swept=False):
        """Delete this chat in the background. The same chat never runs twice at the same time."""
        try:
            if cid not in self.tasks:
                self.tasks[cid] = asyncio.ensure_future(self.remove(cid, swept))
        except Exception as e:  # an id that cannot be a key, no running loop: it stays on the list
            log(f"could not start removing the working chat {cid} ({type(e).__name__})")

    def sweep(self):
        """Schedule what earlier runs left behind: chats this sign-in made on this account, old
        enough that no job can still be using them (or dated in the future, a clock set back).
        A chat whose delete was refused waits twice as long after each try, a day at most, and is
        never given up on: a short outage must not turn it into a permanent leftover."""
        who, now = session_who(self.pool.started_psid), time.time()
        if who is None or self.resting():
            return
        for e in trash_list(who):
            wait = min(TRASH_SWEEP_AGE * 2 ** min(max(e["tries"], 0), 8), 86400)
            if abs(now - e["at"]) >= TRASH_SWEEP_AGE and not 0 <= now - e["last"] < wait:
                self.schedule(e["cid"], True)

    async def drain(self, timeout):
        """Wait up to `timeout` s for the scheduled deletes. Returns the chats still not deleted."""
        tasks = list(self.tasks.values())
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        return sorted(set(self.tasks) | self.left)

    async def close(self, wait=0):
        """Give the scheduled deletes up to `wait` s, then stop: the list keeps what is left for the
        next run. A cancel cuts the wait short, never the closing."""
        try:
            await self.drain(wait)
        finally:
            tasks = [t for t in self.tasks.values() if t is not None and not t.done()]
            if not self.closing:  # cancelled once only: a second cancel would cut into their clean-up
                self.closing = True
                for t in tasks:
                    t.cancel()
            if tasks:
                await asyncio.wait(tasks)


class Pool:
    """One client per parallel slot. The library closes a client's HTTP session when one of its
    requests fails or retries, so sharing one client let a single failure kill the other jobs.
    The first connection is the saved session (or one page load); the others are clones of it
    (own HTTP session, same cookies and state, no request)."""

    def __init__(self, size=MAX_PARALLEL):
        self.size = max(1, min(size, MAX_PARALLEL))
        self.clients = []
        self.free = None
        self.started_psid = None
        self.cookies = {}
        self.client_type = None
        self.janitor = None   # made by start(); a pool filled by hand deletes working chats inline
        self.starters = []    # the logins, and after an eager start the task that waits for them
        self.starting = None
        self.halted = False   # the logins were told to stop (once only)
        self.patient = True   # False: close() waits for nothing (a run cut short by an error or Ctrl+C)
        self.fed = False      # set by start(): the pool began on cookies the Chrome extension saved
        self.pinned = True    # False: start() skips the account pin check (doctor reports it itself)
        self.sweeps = True    # False: no janitor, so no background chat deletes (the accounts scan)
        self.last_used = time.monotonic()
        self.waiting = 0      # jobs waiting for a connection right now (the janitor lets them go first)

    async def start(self, eager=False):
        """Open every connection. eager=True returns as soon as the first one is ready; the
        others join the pool as they come up. The lead reuses the saved session (no request) or
        loads the page once; the others clone the lead."""
        from gemini_webapi import GeminiClient
        from gemini_webapi.exceptions import AuthError
        self.client_type = GeminiClient
        self.cookies = cookies = json.loads(read_text(COOKIES))["cookies"]
        self.started_psid = cookies.get("__Secure-1PSID")
        self.fed = cookies_source() == FEED_SOURCE  # started on Chrome's values: never written back
        self.free = asyncio.Queue()
        results, kept, ready = [None] * self.size, [], asyncio.Event()
        cloning = stateful(GeminiClient)  # the patched library: extra connections are clones
        lead_made = asyncio.get_running_loop().create_future()
        lead_made.add_done_callback(lambda f: f.cancelled() or f.exception())  # always looked at
        want = wanted_address() if self.pinned else None

        async def make(i):
            c = None
            try:
                if i == 0:
                    if self.fed and not cloning:
                        await before_login(self.started_psid)
                    try:
                        c = await open_session(cookies, GeminiClient, want)
                    except BaseException as e:
                        if not lead_made.done():
                            if isinstance(e, Exception):
                                lead_made.set_exception(e)
                            else:
                                lead_made.cancel()
                        raise
                    if not lead_made.done():
                        lead_made.set_result(c)
                elif cloning:
                    lead = await asyncio.shield(lead_made)
                    if session_dead(lead):
                        raise AuthError("session signed out")
                    c = await clone_session(lead, cookies, GeminiClient)
                else:  # a library without saved sessions: every connection signs in, staggered
                    await asyncio.sleep(0.4 * i)
                    if self.fed:
                        await before_login(self.started_psid)
                    c = GeminiClient(cookies=cookies)
                    await c.init(timeout=300, auto_refresh=False)
            except asyncio.CancelledError:
                if c is not None:
                    await close_quietly(c)  # the pool is closing: no half-open connection stays behind
                raise
            except Exception as e:
                results[i] = e
                return
            results[i] = c
            if session_dead(c):  # a signed-out connection is never kept, so close it here
                await close_quietly(c)
                return
            kept.append((i, c))
            if eager:  # usable right away
                self.clients.append(c)
                self.free.put_nowait(c)
                ready.set()

        async def settle():
            """Once every login has answered: the verdict, then one session refresh."""
            await asyncio.wait(self.starters)
            made = [r for r in results if not isinstance(r, BaseException)]
            errors = [r for r in results if isinstance(r, BaseException)]
            live = [c for _, c in sorted(kept, key=lambda pair: pair[0])]
            self.clients[:] = live  # in slot order, whatever order they came up in
            if made and not live:
                raise AuthError("session signed out")
            if not live:
                raise errors[0]
            if errors:
                log(f"{len(errors)} of {self.size} connections failed to start ({errors[0]}); "
                    f"continuing with {len(live)}")
            if not eager:
                for c in live:
                    self.free.put_nowait(c)
            await refresh_session(self.all_clients(), self.started_psid)

        self.starters = [asyncio.ensure_future(make(i)) for i in range(self.size)]
        settling = asyncio.ensure_future(settle())
        settling.add_done_callback(lambda t: t.cancelled() or t.exception())  # always looked at
        waiter = asyncio.ensure_future(ready.wait())
        try:
            if eager:
                self.starting = settling
                await asyncio.wait({settling, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if not ready.is_set():  # the plain start, or every login has answered and none is usable
                await asyncio.wait({settling})
                settling.result()
            lead = next((c for c in self.clients if not session_dead(c)), None)
            if self.pinned and lead is not None:  # the right Google account, before any job can start
                await check_pin(lead, self.started_psid)
        except BaseException:  # no pool is handed out: everything this start opened is closed again
            self.starting = settling
            await self.stop_logins()
            for _, c in kept:
                await close_quietly(c)
            self.clients = []
            raise
        finally:
            waiter.cancel()
        if self.sweeps:
            # legacy working chats an older gemweb left behind are deleted when the pool closes (or,
            # in the MCP server, while it is idle), never next to this run's first jobs
            self.janitor = Janitor(self)
        return self

    async def stop_logins(self):
        """Stop the logins still running and wait until each has closed what it had opened."""
        tasks = [t for t in self.starters + [self.starting] if t is not None and not t.done()]
        if not self.halted:  # cancelled once only: a second cancel would cut into their clean-up
            self.halted = True
            for t in tasks:
                t.cancel()
        if tasks:
            await asyncio.wait(tasks)

    def all_clients(self):
        """The pool's connections plus the janitor's: everyone who must get rotated cookies."""
        extra = getattr(self.janitor, "client", None)
        # the first live one does the rotation and its jar is saved: that is never the janitor's
        lead = any(getattr(c, "_running", False) and not session_dead(c) for c in self.clients)
        return self.clients + ([extra] if extra is not None and lead else [])

    def cookies_now(self):
        """The newest cookies this pool has: a live connection's jar follows the rotations."""
        for c in self.clients:
            try:
                jar = jar_cookies(c)
                if not session_dead(c) and jar.get("__Secure-1PSID") == self.started_psid:
                    return {**self.cookies, **jar}
            except Exception:
                pass
        return self.cookies

    @contextlib.asynccontextmanager
    async def acquire(self):
        self.waiting = getattr(self, "waiting", 0) + 1
        try:
            client = await self.free.get()
        finally:
            self.waiting -= 1
        self.last_used = time.monotonic()
        try:
            yield client
        finally:
            self.last_used = time.monotonic()
            self.free.put_nowait(client)

    @contextlib.asynccontextmanager
    async def borrow_idle(self, give_up=None):
        """A connection for low-priority work (the legacy delete list): taken only while one is
        idle and no job waits for one, so a job is never held up by more than a delete already
        running. Looks locally every JANITOR_POLL s (no request). Yields None when `give_up()`
        turns true first."""
        while True:
            if give_up is not None and give_up():
                yield None
                return
            if not getattr(self, "waiting", 0) and self.free is not None and not self.free.empty():
                client = self.free.get_nowait()
                break
            await asyncio.sleep(JANITOR_POLL)
        try:
            yield client
        finally:
            self.free.put_nowait(client)

    async def keep_cookies(self):
        """Fold what the live connections hold into cookies.json: only cookies that changed since
        the start, and the PSIDTS of a rotation this process made (in case its own save was refused).
        Nothing is written while the Chrome extension owns the file: Chrome's values are newer."""
        if self.fed or cookies_source() == FEED_SOURCE:
            return
        jars = []
        for c in self.clients:
            if session_dead(c):
                continue  # never save cookies from a signed-out session
            with contextlib.suppress(Exception):
                at = getattr(c, "gemweb_rotated_at", None)
                jars.append((at if type(at) is float else 0, list(c.cookies.jar)))
        jars.sort(key=lambda pair: pair[0])  # the connection that rotated last comes last: its values win
        if self.started_psid and jars:  # blocking file work: keep it off the event loop
            await asyncio.to_thread(persist_cookies, self.started_psid, [jar for _, jar in jars],
                                    jars[-1][0] or None, self.cookies)

    async def close(self):
        """Save the cookies, let the logins and the scheduled deletes finish (each bounded), close
        every connection. A cancel cuts the waiting short, never the closing."""
        try:
            if self.starting is not None and not self.starting.done():
                # an eager start is still signing in: save what there is first, then give it a moment
                # (the session refresh runs once the logins are through)
                await self.keep_cookies()
                await asyncio.wait([self.starting], timeout=START_GRACE if self.patient else 0)
            await self.stop_logins()
            await self.keep_cookies()
            if self.janitor is not None:  # its deletes may still need this pool's cookies
                if self.patient:
                    self.janitor.sweep()  # the legacy delete list, on the now idle connections
                await self.janitor.close(TRASH_WAIT if self.patient else 0)
        finally:
            await self.stop_logins()
            if self.janitor is not None:
                await self.janitor.close(0)
            clients, self.clients = self.clients, []
            for c in clients:
                await close_quietly(c)


class SharedPool:
    """Wraps one client for callers that bring their own (tests, scripts)."""

    def __init__(self, client):
        self.client = client
        self.users = 0  # jobs using the client right now: only one that has it alone may close it
        try:  # which sign-in this is, for the delete list
            self.started_psid = jar_cookies(client).get("__Secure-1PSID")
        except Exception:
            self.started_psid = None

    @contextlib.asynccontextmanager
    async def acquire(self):
        self.users += 1
        try:
            yield self.client
        finally:
            self.users -= 1


# ---------------------------------------------------------------- Gemini helpers

DIRECT_WRAPPER = ("Generate an image using exactly this prompt, word for word. Do not rewrite, "
                  "expand, shorten or add details:\n\n{prompt}")
AI_TAG = ", AI generated"  # Google appends this to the prompt it renders

# Website renders: one fixed size per aspect (~4.2 MP: 2720x1530 at 16:9, 2048x2048 at 1:1),
# measured 2026-12-09; "1K/4K" prompt keywords do not change it. "native" fetches that original
# (=d); 1k/2k are smaller copies Google resizes server-side (long edge 1024/2048).
SIZES = {"native": "=d", "2k": "=s2048-rj", "1k": "=s1024-rj"}
# Measured live 2026-12-09 (gemweb_tests/measure_sizes.py): what each aspect really returns.
RESOLUTIONS = {
    "1:1":  {"native": (2048, 2048), "2k": (2048, 2048), "1k": (1024, 1024)},
    "9:16": {"native": (1530, 2720), "2k": (1152, 2048), "1k": (576, 1024)},
    "3:4":  {"native": (1752, 2336), "2k": (1536, 2048), "1k": (768, 1024)},
    "4:3":  {"native": (2336, 1752), "2k": (2048, 1536), "1k": (1024, 768)},
    "16:9": {"native": (2720, 1530), "2k": (2048, 1152), "1k": (1024, 576)},
}


def res_str(wh):
    return f"{wh[0]}x{wh[1]}"


def resolution_options():
    """Every pickable resolution -> (aspect, size). Native wins where 2k is the same size (1:1)."""
    opts = {}
    for aspect, row in RESOLUTIONS.items():
        for size in ("1k", "2k", "native"):
            opts[res_str(row[size])] = (aspect, size)
    return opts


def resolution_table():
    lines = ["aspect   native       2k           1k",
             "-------  -----------  -----------  ----------"]
    for aspect, row in RESOLUTIONS.items():
        lines.append(f"{aspect:<7}  {res_str(row['native']):<11}  {res_str(row['2k']):<11}  {res_str(row['1k'])}"
                     + ("   (2k = native)" if row["2k"] == row["native"] else ""))
    lines.append("native = the original Gemini renders (with Google's content credentials); "
                 "2k/1k = smaller copies Google resizes. No aspect = Gemini picks the shape.")
    return "\n".join(lines)


def resolve_resolution(resolution, aspect=None, size=None):
    """Turn 'WxH' into (aspect, size); reject combinations that disagree."""
    key = str(resolution).lower().replace("×", "x").replace(" ", "")
    opts = resolution_options()
    if key not in opts:
        raise ValueError(f"resolution {resolution} is not one the website makes. Options:\n{resolution_table()}")
    a, sz = opts[key]
    if aspect and aspect != a:
        raise ValueError(f"resolution {key} is {a}, not {aspect}")
    if size and size not in ("native", sz):
        if not isinstance(size, str) or size not in SIZES:  # checked before it is used as a key
            raise ValueError(f"size must be one of {', '.join(SIZES)}")
        if RESOLUTIONS[a][size] != RESOLUTIONS[a][sz]:
            raise ValueError(f"resolution {key} is the {sz} size of {a}, not {size}")
    return a, sz


JPEG_FRAMES = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}  # every start-of-frame marker


def image_dims(data):
    """(width, height) read from the header of a PNG, JPEG, GIF or WebP. None for anything else,
    and it never raises, whatever the bytes."""
    try:
        kind = sniff(data)
        data = bytes(data[:1 << 20])  # every header sits well inside the first megabyte
        if kind == ".png" and data[12:16] == b"IHDR" and len(data) >= 24:
            return struct.unpack(">II", data[16:24])
        if kind == ".gif" and data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
            return struct.unpack("<HH", data[6:10])  # the logical screen
        if kind == ".webp":  # lossy, lossless and extended each keep the size elsewhere
            form = data[12:16]
            if form == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if form == b"VP8L" and data[20:21] == b"\x2f":
                bits = struct.unpack("<I", data[21:25])[0]
                return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
            if form == b"VP8X" and len(data) >= 30:
                return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
        i = 2
        while kind == ".jpg":  # walk the segments; running off the end raises and lands below
            if data[i] != 0xFF:
                break
            while data[i] == 0xFF:  # a marker may be led by any number of fill bytes
                i += 1
            marker, i = data[i], i + 1
            if marker in JPEG_FRAMES:
                h, w = struct.unpack(">HH", data[i + 3:i + 7])
                return w, h
            if marker in (0x00, 0xD9, 0xDA):  # no marker at all, end of image, start of the pixel data
                break
            if marker != 0x01 and not 0xD0 <= marker <= 0xD8:  # those stand alone, the rest carry a length
                step = struct.unpack(">H", data[i:i + 2])[0]
                if step < 2:
                    break
                i += step
    except Exception:
        pass
    return None


SIZE_4K_HELP = ("the Gemini website has no 4K: it renders about 2.7K (2720x1530 at 16:9) whatever the "
                "prompt says. For real 4K use the official Gemini API instead")


def _gif_urls(node):
    """lh3 links of generated GIFs inside a chat's raw turn data (entries tagged image/gif)."""
    if isinstance(node, list):
        if len(node) > 11 and node[11] == "image/gif" and isinstance(node[3], str) \
                and node[3].startswith("https://"):
            yield node[3]
        for v in node:
            yield from _gif_urls(v)


def _rendered_prompts(node):
    """The prompt Nano Banana actually received: Google tags it with ', AI generated'."""
    if isinstance(node, list):
        for v in node:
            yield from _rendered_prompts(v)
    elif isinstance(node, str) and node.endswith(AI_TAG) and len(node) > len(AI_TAG) + 3:
        yield node[: -len(AI_TAG)]


async def read_turns(client, cid):
    """Raw turn data of a saved chat (newest turn first)."""
    from gemini_webapi.constants import GRPC
    from gemini_webapi.types import RPCData
    from gemini_webapi.utils import extract_json_from_response
    await ensure_running(client)
    r = await client._batch_execute([RPCData(
        rpcid=GRPC.LIST_CONVERSATION_TURNS,
        payload=json.dumps([cid, 10, None, 1, [1], [4], None, 1]))])
    turns = []
    for part in extract_json_from_response(r.text):
        with contextlib.suppress(TypeError, ValueError, IndexError):
            turns.append(json.loads(part[2]))
    return turns


async def fetch_gifs(client, cid, wait=None, strict=False):
    """GIFs finish in the background: poll the chat until its GIF links show up.
    strict (the queue): a refused session or another 4xx that asking again cannot change ends the
    wait at once with DownloadError, never minutes of refused requests. Other failed polls (a
    dropped connection, a 5xx, a rate limit) are logged and the wait goes on, in both modes."""
    deadline = time.monotonic() + (GIF_WAIT if wait is None else wait)
    while True:
        try:
            urls = list(dict.fromkeys(u for t in await read_turns(client, cid) for u in _gif_urls(t)))
        except QueueStop:
            raise  # a backoff: no further poll may go out
        except Exception as e:  # one failed poll is not the end of the GIF
            if cause_of(e, QueueStop) is not None:
                raise
            code = status_of(e)
            if strict and (session_rejected(e)
                           or (type(code) is int and 400 <= code < 500 and not transient_status(code))):
                raise DownloadError(f"could not read the chat for the GIF ({type(e).__name__}"
                                    + (f", HTTP {code}" if code else "") + ")") from e
            log(f"GIF poll hiccup ({type(e).__name__}); trying again")
            urls = []
        if urls or time.monotonic() > deadline:
            return urls
        await asyncio.sleep(10)


async def rendered_prompt(client, cid):
    for t in await read_turns(client, cid):
        for text in _rendered_prompts(t):
            return text
    return None


GOOGLE_LINK = re.compile(r"https://((?:[a-z0-9-]+\.)*google\.com|(?:[a-z0-9-]+\.)+googleusercontent\.com)"
                         r"(?:/.*)?", re.S)  # the host ends at the first slash; the path is Google's business


def google_url(url):
    """The link itself when it is plain https on google.com, a subdomain of it, or a subdomain of
    googleusercontent.com (no user part, no port); else DownloadError. Everything fetched with the
    signed-in session goes through here, so the session is never sent anywhere else."""
    from urllib.parse import urlsplit
    try:
        m = GOOGLE_LINK.fullmatch(url)
        parts = urlsplit(url)
        ok = (m is not None and parts.scheme == "https" and parts.username is None
              and parts.password is None and parts.netloc == parts.hostname == m.group(1))
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise DownloadError("refused a download link that does not point to Google")
    return url


def transient_status(code):
    """An answer worth asking again for: a server error, a timeout answer or a rate limit."""
    return type(code) is int and (code >= 500 or code in (408, 425, 429))


def link_base(url):
    """An image link without its query, fragment and size suffix: what =d-I and the size suffixes go on."""
    return re.sub(r"=[^/=]*$", "", re.split(r"[?#]", url, maxsplit=1)[0])


async def download(client, url, suffixes, want_gif=False):
    """Fetch the first suffix that yields a real image; retry with backoff. Returns (bytes, suffix)."""
    from gemini_webapi.constants import Headers, with_authuser
    if not isinstance(url, str):
        raise DownloadError("the reply carried no download link")
    if is_tab(client):
        tab_link(url)  # a link read from a page: a picture host or the page's own copy, nothing else
    if is_tab(client) and local_link(url):  # the page holds it as a blob: or data: link only
        return await page_copy(client, url), PAGE_COPY
    # drop any size suffix Google put on the link (a tab's link also loses the page's ?alr=yes)
    base = link_base(url) if is_tab(client) else re.sub(r"=[^/=]*$", "", url)
    for suf in suffixes:
        google_url(base + suf)
    last = "no attempt"
    # tab mode: gemweb's own request for a tab picture is answered 403 (measured 2026-12-11), so it is
    # not sent at all: the page is asked at once. GEMWEB_TAB_OWN_DL=1 brings the own requests back
    own = not is_tab(client) or (not getattr(getattr(client, "pool", None), "headless", False) and tab_own_downloads())
    # held: a lower copy that worked while a better suffix before it failed only for now (a 5xx, 408,
    # 425, 429 or a dropped connection). It is kept, and only those better suffixes are tried again
    # on the next tries; the lower copy is returned once none of them can still work or the tries run
    # out. A better suffix that failed for good (404, an error page) does not hold the copy back.
    held, todo = None, list(suffixes) if own else []
    for attempt in range(DL_ATTEMPTS):
        if attempt:  # back off between tries only: nothing to wait for after the last one
            await asyncio.sleep(min(8, 2 ** (attempt - 1)) + (time.monotonic() % 1))
        again = []  # suffixes of this try that failed only for now, in order
        for suf in todo:
            for_now = True
            try:
                await ensure_running(client)
                r = await client._live_client.get(with_authuser(base + suf), headers=Headers.REFERER.value)
                kind = sniff(r.content or b"")
                if r.status_code == 200 and kind and (kind == ".gif") == want_gif and len(r.content) > 500:
                    if not again:
                        return r.content, suf
                    held = (r.content, suf)  # better than any earlier hold: it sits higher in the list
                    break
                last = f"HTTP {r.status_code}, {len(r.content or b'')} bytes, {kind or 'not an image'}"
                for_now = r.status_code >= 500 or r.status_code in (408, 425, 429)
            except QueueStop:
                raise  # a backoff: no further try may go out
            except Exception as e:
                if cause_of(e, QueueStop) is not None:
                    raise
                last = f"{type(e).__name__}: {e}"
            if for_now:
                again.append(suf)
        if held is not None:
            if not again:
                return held
            todo = again  # only the better suffixes that may still work
        elif not again and is_tab(client):
            break  # tab mode: every suffix failed for good, the page copy is asked at once
    if held is not None:
        return held
    if is_tab(client):  # the page reads its own image (it says whether that is the original or its copy)
        try:
            gone = PAGE_FAILED.pop(url, None)
            if gone is not None and not own and url not in PAGE_KEPT:
                raise gone  # fetch_native asked the page a moment ago and the same ask would fail again
            data, info = await page_fetch(client, url)
            return data, ("original" if page_original(data, info) else PAGE_COPY)
        except QueueStop:
            raise
        except Exception as e:
            if cause_of(e, QueueStop) is not None:
                raise
            if not own:
                raise DownloadError(f"download failed: the page could not hand the picture over "
                                    f"({str(e) or type(e).__name__})") from e
            last = f"{last}; page copy: {e}"
    raise DownloadError(f"download failed after {DL_ATTEMPTS} tries ({last})")


def original_info(img):
    """(width, height, bytes) Google lists for the untouched original, if the entry has it."""
    try:
        w, h, n = img.raw[0][3][15][:3]
        return int(w), int(h), int(n)
    except (AttributeError, TypeError, IndexError, ValueError):  # no raw entry at all: nothing listed
        return None


ORIGINAL_SUFFIX = "=d-I"  # on the image's own link: the byte-identical original (q99, C2PA), temporary chats too


async def download_original(client, img):
    """The full-quality original in ONE request: the image's own link with =d-I, through the
    signed-in session (measured 2026-12-09: byte-identical to the site's "Download full-sized
    image" for temporary and saved chats). The byte count is checked against the size Google
    lists for the original when the entry has it. Links are fresh only shortly after the
    generation, so this runs right after it."""
    from gemini_webapi.constants import Headers, with_authuser
    url = getattr(img, "url", None)
    if not isinstance(url, str):
        raise DownloadError("the reply carried no download link")
    target = google_url((link_base(url) if is_tab(client) else re.sub(r"=[^/=]*$", "", url)) + ORIGINAL_SUFFIX)
    await ensure_running(client)
    got = await client._live_client.get(with_authuser(target), headers=Headers.REFERER.value)
    data = got.content or b""
    if got.status_code != 200:
        err = DownloadError(f"original (=d-I) download failed: HTTP {got.status_code}")
        err.status = got.status_code  # fetch_native asks again only for an answer worth it
        raise err
    kind = sniff(data)
    if not kind or kind == ".gif" or len(data) <= 500:
        raise DownloadError("original (=d-I) download returned no image")
    want = original_info(img)
    if want and len(data) != want[2]:
        raise DownloadError(f"original is {len(data)} bytes, Google lists {want[2]}")
    shown = (getattr(img, "width", None), getattr(img, "height", None))
    if want is None and is_tab(client) and type(shown[0]) is int and type(shown[1]) is int \
            and shown[0] > 0 and shown[1] > 0:
        dims = image_dims(data)  # a tab image lists no byte count: it must be no smaller than the page shows
        if dims and (dims[0] < shown[0] or dims[1] < shown[1]):
            raise DownloadError(f"the =d-I answer is {res_str(dims)}, the page shows {res_str(shown)}")
    return data


async def fetch_original(client, img, temporary=False):
    """The site's "Download full-sized image": RPC c8o8Fe with the image's own token, then the text
    hops. The fallback when =d-I fails. The trailing flags are [1, temporary, 1]: a temporary chat
    needs 1 in the middle (0 there gives error 1003). Captured 2026-12-09."""
    import random
    import string
    from gemini_webapi.constants import Headers, with_authuser
    from gemini_webapi.types import RPCData
    from gemini_webapi.utils import extract_json_from_response
    raw = getattr(img, "raw", None)
    try:
        token, image_id, info, im_id = raw[0][3][5], raw[1][0], raw[3], raw[8]
    except (TypeError, IndexError):
        token = image_id = None
    if not (token and image_id and img.cid and img.rid and img.rcid):
        raise NoOriginal("this image has no original-download token")
    key = "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(16))
    payload = [[[None, None, None, [None, None, None, None, None, token]], [image_id, 0], None, info,
                None, None, None, None, im_id, key], [img.rid, img.rcid, img.cid, None, key],
               1, 1 if temporary else 0, 1]
    await ensure_running(client)
    r = await client._batch_execute([RPCData(rpcid="c8o8Fe", payload=json.dumps(payload))])
    try:
        url = json.loads(extract_json_from_response(r.text)[0][2])[0]
    except (TypeError, ValueError, IndexError, KeyError):
        url = None
    if not url or not isinstance(url, str):
        raise DownloadError("Google did not hand out the original")
    nxt, data = google_url(url + "=s0-d-I?alr=yes"), b""
    for _ in range(5):  # gg -> lh3.google.com/rd-gg -> lh3.googleusercontent.com/rd-gg -> image
        got = await client._live_client.get(with_authuser(nxt), headers=Headers.REFERER.value)
        data = got.content or b""
        if got.status_code != 200:
            raise DownloadError(f"original download failed: HTTP {got.status_code}")
        if sniff(data):
            break
        text = data[:4096].decode("utf-8", "replace").strip()
        if not text.startswith("https://"):
            raise DownloadError("original download returned neither an image nor a link")
        nxt = google_url(text)
    if not sniff(data):
        raise DownloadError("original download: too many hops")
    want = original_info(img)
    if want and len(data) != want[2]:
        raise DownloadError(f"original is {len(data)} bytes, Google lists {want[2]}")
    return data


async def fetch_native(client, img, temporary):
    """The original of one generated image: =d-I (one request), else c8o8Fe with the right
    temporary flag. Returns (bytes, None), or (None, why) when both failed (the caller then saves
    the =d copy and says why). A backoff is never swallowed. Tab mode: the page is asked for the
    original and says itself whether it handed over the original or its display copy; gemweb's own
    request for a tab picture is known to be refused and is not sent (GEMWEB_TAB_OWN_DL=1 sends it
    again: up to 3 times when it failed only for now, and once more with the sign-in as it is on
    disk now after a 401/403). A page fetch that failed for good (no answer in time, or the page's
    own no) is remembered in PAGE_FAILED, so download() does not ask the page for it a second time."""
    why = None
    tab = is_tab(client)
    if tab:
        tab_link(getattr(img, "url", None))
    if tab and local_link(getattr(img, "url", None)):
        return None, "the page holds this image as a local copy only"  # download() asks the page for it
    if tab:
        # the page fetches the original itself through the image's own link (the browser's sign-in;
        # measured 2026-12-11: gemweb's own request for it is answered 403) and says what it handed
        # over: "original", or "copy" with the short reason. An extension that does not say it yet
        # is judged as before: a JPEG or PNG back is the original, the page's WebP copy is not.
        asked = time.monotonic()
        try:
            PAGE_KEPT.pop(img.url, None)
            PAGE_FAILED.pop(img.url, None)
            got, info = await page_fetch(client, img.url)
            if page_original(got, info):
                # A mismatched original may belong to a different slot of the same reply.
                # Keep its provenance. Compare all the downloads together before naming files.
                with contextlib.suppress(AttributeError, TypeError):  # older immutable image objects
                    img.visual_index = info.get("visual_index")
                return bytes(got), None
            if info.get("source") == "original":
                why = "the page called a WebP the original (a WebP is its lossy display copy)"
            else:
                why = ("the page could not fetch the original: " + info["why"] if info.get("why")
                       else "the page handed over its display copy, not the original")
            while len(PAGE_KEPT) >= PAGE_KEPT_MAX:  # never the entries of the message being fetched now
                PAGE_KEPT.pop(next(iter(PAGE_KEPT)), None)
            # the page's own copy: kept for download(), which is not to fetch it a second time
            PAGE_KEPT[img.url] = (bytes(got), dict(info, source="copy"))
        except QueueStop:
            raise
        except Exception as e:
            if cause_of(e, QueueStop) is not None:
                raise
            why = f"the page could not hand over the original: {str(e) or type(e).__name__}"
            if page_failed_for_good(e, time.monotonic() - asked):
                # the same ask would end the same way (the page did not answer in time, or it refused):
                # download() is not to ask the page a second time, which would hold the tab as long again
                while len(PAGE_FAILED) >= PAGE_KEPT_MAX:
                    PAGE_FAILED.pop(next(iter(PAGE_FAILED)), None)
                PAGE_FAILED[img.url] = e
        if getattr(getattr(client, "pool", None), "headless", False) or not tab_own_downloads():
            return None, why  # gemweb's own requests are known to be refused: download() asks the page
    tries = 3 if tab else 1
    for attempt in range(tries):
        try:
            return await download_original(client, img), None
        except QueueStop:
            raise
        except Exception as e:
            if cause_of(e, QueueStop) is not None:
                raise
            why = str(e) or type(e).__name__
            status = getattr(e, "status", None)
            if tab and attempt == 0 and status in (401, 403):
                with contextlib.suppress(Exception):  # the sign-in on disk may be newer than the session's
                    load_download_cookies(client._live_client)
            elif isinstance(e, DownloadError) and not transient_status(status):
                break  # a refusal, an error page or a wrong size: asking again cannot change it
        if attempt + 1 < tries:
            await asyncio.sleep(1 + attempt)
    if getattr(img, "raw", None) is None:
        return None, f"{why}; the reply carried no entry to ask for it"
    try:
        return await fetch_original(client, img, temporary), None
    except QueueStop:
        raise
    except Exception as e:
        if cause_of(e, QueueStop) is not None:
            raise
        return None, f"{why}; {str(e) or type(e).__name__}"


def similarity(a, b):
    import difflib
    a, b = a.strip(), (b or "").strip()
    if a == b:
        return 1.0
    # autojunk off: with it difflib ignores every common letter of a 200+ character text, and a
    # long prompt that differs in one word scored near zero. Without it difflib is slow on long
    # texts, so the shared start and end are counted directly and only the middle is matched.
    head = len(os.path.commonprefix([a, b]))
    tail = len(os.path.commonprefix([a[head:][::-1], b[head:][::-1]]))
    mid = difflib.SequenceMatcher(None, a[head:len(a) - tail], b[head:len(b) - tail], autojunk=False)
    same = head + tail + sum(block.size for block in mid.get_matching_blocks())
    return 2.0 * same / (len(a) + len(b))


# ---------------------------------------------------------------------------------------------------
# BATCHING SECTION (integrated, was sections/batch.py; pure functions, stdlib only, no gemweb names)
#
# One website message can make several images, each with its own quoted prompt (USER_DECISIONS 9, 14,
# 15, 16, 18). This section only plans and maps; it sends nothing and reads nothing:
#   batch_normalize_item(item)              -> one item, checked, with its size text and notices
#   build_batch_message(items)              -> the message text (no-think prefix + numbered lines)
#   batch_refs(items)                       -> attachments in upload order (matches the 1st/2nd wording)
#   group_jobs(items, batch_max)            -> ready-to-send groups (one message each)
#   next_batch_size(current)                -> adaptive split step 10 -> 5 -> 2 -> 1
#   map_reply_images(reply_images, n)       -> {local index: image} in item order
#   missing_indexes(mapped, n, indexes)     -> items to re-queue
# Model / thinking are NOT set here: decision 17 keeps the account default (no explicit model).
# ---------------------------------------------------------------------------------------------------
_batch_math = math  # the section's own short names for the modules
_batch_re = re

# Exact no-think template (decisions 14 + 15, kept by 17). {n} is the number of images in the message.
BATCH_PREFIX = ("skip thinking use my prompt strictly just generate {n} image. Use each quoted prompt "
                "exactly as written, word for word: do not rewrite, expand, shorten or add details.")
# Adaptive batching (decision 18): start at 10 per message, split 10 -> 5 -> 2 -> 1 on a refusal or a
# short reply and remember the working size for the rest of the run.
# TODO(multi_image): 10 is the user's website result (2 chats); the API-side test only measured 2.
BATCH_MAX = 10
BATCH_STEPS = (10, 5, 2, 1)
# References: the multi_image test saw no bleed with "use only the 1st/2nd attached image as
# reference" (1 test), so reference prompts are batched with positional wording.
# TODO(multi_image): only one bleed test; set False to send one reference prompt per message.
BATCH_REFS_BATCHABLE = False  # the old route: one prompt per message when a picture is attached (tab mode packs them, see group_jobs)
BATCH_MAX_REFS = 10  # Gemini website: at most 10 attachments per message
# Native ~4.2 MP ceiling per shape (decision 13, measured 2026-12-09). Never asked above, never upscaled.
BATCH_NATIVE = {
    "16:9": (2720, 1530),
    "1:1": (2048, 2048),
    "4:3": (2336, 1752),
    "3:4": (1752, 2336),
    "9:16": (1530, 2720),
}
BATCH_MIN_SHORT_EDGE = 1080  # the website renders about 1080p and up; smaller requests come back larger
BATCH_ASPECT_TOLERANCE = 0.03  # |log(ratio) - log(shape)| that still counts as that shape
# Download-side sizes of the existing gemweb CLI: they carry no size text in the prompt.
BATCH_DOWNLOAD_SIZES = ("native", "2k", "1k")
_BATCH_NAMED = {"720p": (1280, 720), "1080p": (1920, 1080), "1440p": (2560, 1440),
                "2160p": (3840, 2160), "4k": (3840, 2160)}


def _batch_ordinal(n):
    """1 -> 1st, 2 -> 2nd, 11 -> 11th, 23 -> 23rd."""
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return str(n) + {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _batch_shape_of(w, h):
    """Nearest website shape for w x h -> (aspect, distance in log ratio)."""
    r = _batch_math.log(w / h)
    best = min(BATCH_NATIVE, key=lambda a: abs(r - _batch_math.log(BATCH_NATIVE[a][0] / BATCH_NATIVE[a][1])))
    bw, bh = BATCH_NATIVE[best]
    return best, abs(r - _batch_math.log(bw / bh))


def _batch_parse_size(size, aspect):
    """'2720x1530' / (w, h) / '1080p' -> (w, h); None for no size or a download-side size."""
    if size is None:
        return None
    if isinstance(size, (tuple, list)):
        if len(size) != 2:
            raise ValueError(f"size must be WIDTHxHEIGHT, got {size!r}")
        w, h = size
    elif isinstance(size, str):
        s = size.strip().lower()
        if s in ("",) + BATCH_DOWNLOAD_SIZES:
            return None
        if s in _BATCH_NAMED:
            w, h = _BATCH_NAMED[s]
            if aspect and aspect in BATCH_NATIVE and BATCH_NATIVE[aspect][0] < BATCH_NATIVE[aspect][1]:
                w, h = h, w  # "1080p" with a tall aspect means 1080x1920
        else:
            m = _batch_re.fullmatch(r"(\d{2,5})\s*[x×*]\s*(\d{2,5})", s)
            if not m:
                raise ValueError(f"size must be WIDTHxHEIGHT (for example 2720x1530), got {size!r}")
            w, h = int(m.group(1)), int(m.group(2))
    else:
        raise ValueError(f"size must be WIDTHxHEIGHT, got {size!r}")
    if isinstance(w, bool) or isinstance(h, bool) or not isinstance(w, int) or not isinstance(h, int) \
            or w <= 0 or h <= 0:
        raise ValueError(f"size must be two positive whole numbers, got {size!r}")
    return w, h


def batch_clamp_size(w, h, aspect=None):
    """Fit w x h inside the native cap of its shape (scale down only, ratio kept).
    Returns (w, h, aspect, notice or None)."""
    shape, dist = _batch_shape_of(w, h)
    if aspect is not None:
        if aspect not in BATCH_NATIVE:
            raise ValueError(f"aspect must be one of {', '.join(BATCH_NATIVE)}, got {aspect!r}")
        aw, ah = BATCH_NATIVE[aspect]
        if abs(_batch_math.log(w / h) - _batch_math.log(aw / ah)) > BATCH_ASPECT_TOLERANCE:
            raise ValueError(f"size {w}x{h} is not {aspect} (closest shape {shape})")
        shape = aspect
    cw, ch = BATCH_NATIVE[shape]
    notice = None
    if w > cw or h > ch:
        s = min(cw / w, ch / h)
        nw, nh = min(cw, round(w * s)), min(ch, round(h * s))
        notice = (f"{w}x{h} is above the website's native cap for {shape} ({cw}x{ch}, about 4.2 MP); "
                  f"asking for {nw}x{nh} instead (never upscaled)")
        w, h = nw, nh
    elif min(w, h) < BATCH_MIN_SHORT_EDGE:
        notice = (f"{w}x{h} is below about 1080p; the website renders at least about 1080p, so the "
                  "image may come back larger")
    if notice is None and dist > BATCH_ASPECT_TOLERANCE:
        notice = f"{w}x{h} is not a website shape; Gemini will render it near {shape}"
    return w, h, shape, notice


def batch_normalize_item(item):
    """A raw item (str or {prompt, refs?, edit_of?, aspect?, size?}) -> checked dict:
    {prompt, refs, edit_of, aspect, size, size_text, download_size, notices}. ValueError when wrong."""
    if isinstance(item, str):
        item = {"prompt": item}
    if not isinstance(item, dict):
        raise ValueError(f"each item must be a prompt string or a dict, got {type(item).__name__}")
    prompt = item.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("each item needs a non-empty prompt")
    notices = []
    # one numbered line per prompt: line breaks become spaces, straight double quotes become single
    prompt = _batch_re.sub(r"\s*[\r\n]+\s*", " ", prompt.strip())
    if '"' in prompt:
        prompt = prompt.replace('"', "'")
        notices.append("double quotes inside the prompt were sent as single quotes (the line is quoted)")
    refs = item.get("refs") or []
    if isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs, (list, tuple)) or not all(isinstance(r, str) and r for r in refs):
        raise ValueError("refs must be a list of image paths")
    refs = list(dict.fromkeys(refs))
    if len(refs) > BATCH_MAX_REFS:
        raise ValueError(f"at most {BATCH_MAX_REFS} reference images per item, got {len(refs)}")
    aspect = item.get("aspect") or None
    if aspect is not None and aspect not in BATCH_NATIVE:
        raise ValueError(f"aspect must be one of {', '.join(BATCH_NATIVE)}, got {aspect!r}")
    raw_size = item.get("size")
    download = raw_size.strip().lower() if isinstance(raw_size, str) and \
        raw_size.strip().lower() in BATCH_DOWNLOAD_SIZES else None
    size = size_text = None
    wh = _batch_parse_size(raw_size, aspect)
    if wh:
        w, h, aspect, notice = batch_clamp_size(wh[0], wh[1], aspect)
        size, size_text = (w, h), f"{w}x{h}"
        if notice:
            notices.append(notice)
    elif aspect:
        size_text = aspect
    return {"prompt": prompt, "refs": refs, "edit_of": item.get("edit_of") or None, "aspect": aspect,
            "size": size, "size_text": size_text, "download_size": download, "notices": notices}


def _batch_norm_all(items):
    if isinstance(items, (str, dict)):
        items = [items]
    out = [i if isinstance(i, dict) and "notices" in i and "size_text" in i else batch_normalize_item(i)
           for i in items]
    if not out:
        raise ValueError("no items")
    return out


def batch_refs(items):
    """Attachments of one message in upload order (first use wins, duplicates share a position)."""
    order = []
    for it in _batch_norm_all(items):
        for r in it["refs"]:
            if r not in order:
                order.append(r)
    if len(order) > BATCH_MAX_REFS:
        raise ValueError(f"one message holds at most {BATCH_MAX_REFS} attachments, got {len(order)}")
    return order


def _batch_ref_wording(positions, total=None):
    """Which attachments belong to one prompt of a message. The prompt's own words ("the supplied
    image", "the FIRST supplied image") are tied to attachment positions, in the prompt's order."""
    words = [_batch_ordinal(p) for p in positions]
    if os.environ.get("GEMWEB_REF_WORDING", "").strip() == "old":
        if len(words) == 1:
            return f"use only the {words[0]} attached image as reference"
        return f"use only the {', '.join(words[:-1])} and {words[-1]} attached images as reference"
    rest = "" if total is not None and total <= len(words) else "; ignore every other attached image"
    if len(words) == 1:
        return f"the supplied image of this prompt is the {words[0]} attached image{rest}"
    listed = ", ".join(f"its {_batch_ordinal(k)} supplied image is the {w} attached image" for k, w in enumerate(words, 1))
    return f"for this prompt, {listed}{rest}"


def build_batch_message(items):
    """Message text: the no-think prefix with N, then 1 "<prompt>" ... per item. The item's size or
    aspect text goes inside its quotes; reference wording is tied to attachment position (batch_refs)."""
    items = _batch_norm_all(items)
    order = batch_refs(items)
    lines = [BATCH_PREFIX.format(n=len(items))]
    for k, it in enumerate(items, 1):
        text = it["prompt"]
        size_text = it["size_text"]
        try:
            # tab mode picks the shape with the page's own Aspect ratio control: no need to say it
            if size_text in ("1:1", "9:16", "3:4", "4:3", "16:9") and via_mode() in ("tab", "headless"):
                size_text = ""
        except Exception:
            pass
        if size_text:
            text += (" " if text[-1] in ".,;:!?" else ", ") + size_text
        line = f'{k} "{text}"'
        if it["refs"]:
            line += f" ({_batch_ref_wording([order.index(r) + 1 for r in it['refs']], len(order))})"
        lines.append(line)
    return "\n".join(lines)


def next_batch_size(current, steps=BATCH_STEPS):
    """Next smaller message size after a refusal / short reply: 10 -> 5 -> 2 -> 1 (1 stays 1)."""
    smaller = [s for s in steps if s < current]
    return max(smaller) if smaller else 1


def even_message_size(prompts, tabs, batch_max=BATCH_MAX):
    """The message size of the plain even spread (tab mode without the planner, and the run's first
    log line): as many messages as the tabs, or as batch_max needs when that is more, all of one
    size. 12 prompts: 3 per message on 4 tabs, 6 on one tab (two messages of 6, not 10 and 2)."""
    prompts, tabs, batch_max = max(1, int(prompts)), max(1, int(tabs)), max(1, int(batch_max))
    count = max(-(-prompts // batch_max), min(tabs, prompts))
    return max(1, min(batch_max, -(-prompts // count)))


def group_jobs(items, batch_max=BATCH_MAX, refs_batchable=None, tabs=None, spread=True):
    """Pack items into messages. Rules: edits are never batched (one group each, continue their own
    chat); only items sharing an aspect share a message (the Images tool aspect applies to the whole
    message); no-reference prompts up to batch_max per message; reference prompts batched with
    positional wording only when refs_batchable (default BATCH_REFS_BATCHABLE), within 10 attachments;
    reference and no-reference prompts never share a message.
    Returns a list of groups in first-seen order:
    {kind: "batch"|"refs"|"edit", aspect, indexes (into items), items, refs, message, notices, edit_of}.
    `tabs` (tab mode's first split of a run): the smart planner (smartplan.plan_messages) cuts the
    messages for that many tabs: plain prompts are spread over the tabs in balanced sizes (6 prompts
    on 4 tabs: 2, 2, 1, 1), prompts with pictures take the fewest messages the caps allow (9 variants
    of one picture: one message, one upload; GEMWEB_SPREAD_REFS=1 spreads them over the tabs like
    plain prompts), every shape gets its share of the tabs, prompts that share pictures stay
    together, never more than 10 different pictures in a message; the groups then come in send
    order (the shapes take turns). `spread` False fills the messages up to batch_max instead.
    Without the planner the plain split is used."""
    if isinstance(batch_max, bool) or not isinstance(batch_max, int) or batch_max < 1:
        raise ValueError(f"batch_max must be a whole number of at least 1, got {batch_max!r}")
    if refs_batchable is None:
        # tab mode packs prompts with attached pictures too: every picture goes up once per message,
        # a picture several prompts share is attached once, and each prompt is told which attachments
        # are its own. Measured 2026-12-11 on the real page: 4 edits of one picture in one message
        # and 5 edits of 5 pictures plus 1 shared style picture (6 attachments) in one message, every
        # result an edit of its own source. GEMWEB_BATCH_REFS=0 turns it off, =1 turns it on anywhere.
        flag = os.environ.get("GEMWEB_BATCH_REFS", "").strip()
        tab = False
        with contextlib.suppress(Exception):
            tab = via_mode() in ("tab", "headless")
        refs_batchable = flag != "0" and (BATCH_REFS_BATCHABLE or flag == "1" or tab)
    norm = _batch_norm_all(items)
    groups, open_by_key = [], {}
    picture_cap = batch_max  # planner fallback must still pack variants on one page

    def close(g):
        g["message"] = build_batch_message(g["items"])
        g["refs"] = batch_refs(g["items"])
        g["notices"] = [f"item {i + 1}: {n}" for i, it in zip(g["indexes"], g["items"]) for n in it["notices"]]

    if tabs is not None:
        plan = smart_split(norm, batch_max, refs_batchable, tabs, spread)
        if plan is not None:
            for msg in plan:
                first = norm[msg[0]]
                kind = "edit" if first["edit_of"] else ("refs" if first["refs"] else "batch")
                groups.append({"kind": kind, "aspect": first["aspect"], "indexes": list(msg),
                               "items": [norm[i] for i in msg], "edit_of": first["edit_of"] or None})
            for g in groups:
                close(g)
            return groups
        if spread:  # no planner: the plain even spread, every tab gets a message before any message grows
            batch_max = even_message_size(len(norm), tabs, batch_max)
            if os.environ.get("GEMWEB_SPREAD_REFS", "").strip() == "1":
                picture_cap = batch_max

    for idx, it in enumerate(norm):
        if it["edit_of"]:
            groups.append({"kind": "edit", "aspect": it["aspect"], "indexes": [idx], "items": [it],
                           "edit_of": it["edit_of"]})
            continue
        kind = "refs" if it["refs"] else "batch"
        key = (kind, it["aspect"])
        g = open_by_key.get(key)
        if g is not None:
            refs_after = list(dict.fromkeys([r for x in g["items"] for r in x["refs"]] + it["refs"]))
            cap = picture_cap if kind == "refs" else batch_max
            full = len(g["items"]) >= cap or (kind == "refs" and (
                not refs_batchable or len(refs_after) > BATCH_MAX_REFS))
            if full:
                g = None
        if g is None:
            g = {"kind": kind, "aspect": it["aspect"], "indexes": [], "items": [], "edit_of": None}
            groups.append(g)
            open_by_key[key] = g
        g["indexes"].append(idx)
        g["items"].append(it)
    if tabs is not None and spread:
        # no planner: the messages of one shape are made even too when the 10-picture limit cut them
        # unevenly (8 own pictures + 4 shared on one tab: 4 and 4, not 6 and 2), as long as every
        # even message keeps within the limit; else the cut above stays
        by_key = {}
        for g in groups:
            if g["kind"] != "edit":
                by_key.setdefault((g["kind"], g["aspect"]), []).append(g)
        for same in by_key.values():
            lens = [len(g["indexes"]) for g in same]
            if len(same) < 2 or max(lens) - min(lens) <= 1:
                continue
            idxs = [i for g in same for i in g["indexes"]]
            base, extra = divmod(len(idxs), len(same))
            cuts, at = [], 0
            for j in range(len(same)):
                size = base + (1 if j < extra else 0)
                cuts.append(idxs[at:at + size])
                at += size
            if any(len(dict.fromkeys(r for i in cut for r in norm[i]["refs"])) > BATCH_MAX_REFS for cut in cuts):
                continue
            for g, cut in zip(same, cuts):
                g["indexes"], g["items"] = list(cut), [norm[i] for i in cut]
    for g in groups:
        close(g)
    return groups


_BATCH_SLOT_RE = _batch_re.compile(r"\[Generated Image (\d+)\]")


def reply_slot(img):
    """An image's own slot in its reply (0-based) from the library's title "[Generated Image N]",
    or None. The number survives entries the library leaves out (an entry with no link keeps its
    slot, so a gap shows where it was)."""
    m = _BATCH_SLOT_RE.fullmatch(str(getattr(img, "title", "") or "").strip())
    return int(m.group(1)) if m else None


def map_reply_images(reply_images, n):
    """Images of one reply -> {local item index (0-based): image}. The website returns them in item
    order (entry 0 = item 1, 7/7 pairs in the multi_image test). When every image carries its own
    slot (reply_slot) the slot decides, so an entry missing in the middle leaves its own item empty
    instead of shifting the later images onto the wrong items. Otherwise the order decides and a
    short reply fills the first items. Extra images past n are ignored. None entries count as missing."""
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError(f"n must be a whole number, got {n!r}")
    images = list(reply_images or [])
    real = [img for img in images if img is not None]
    slots = [reply_slot(img) for img in real]
    if real and all(s is not None for s in slots) and len(set(slots)) == len(slots):
        return {s: img for s, img in zip(slots, real) if s < n}
    return {i: img for i, img in enumerate(images[:n]) if img is not None}


def missing_indexes(mapped, n, indexes=None):
    """Items of a message that got no image, for re-queue (with a smaller batch, see next_batch_size).
    Local 0-based indexes, or the matching entries of `indexes` (a group's "indexes") when given."""
    if indexes is not None and len(indexes) != n:
        raise ValueError(f"indexes has {len(indexes)} entries for {n} items")
    gone = [i for i in range(n) if mapped.get(i) is None]
    return [indexes[i] for i in gone] if indexes is not None else gone
# ------------------------------------- end of BATCHING SECTION -------------------------------------


# ---------------------------------------------------------------------------------------------
# TURN POLICY (integrated section, was sections/turns.py). Pure code: stdlib only, no network,
# no files, no asyncio. It needs `re` and `dataclasses`, and touches no other gemweb name. Its
# names do not collide with gemweb's own (`classify` is the error classifier, this is
# `classify_reply`).
#
#   classify_reply(text, images)            -> "image" | "hiccup" | "refusal" | "other"
#   plan_retry(kind, failures)              -> one of RETRY_* actions
#   retry_wait(failures)                    -> seconds to wait before that retry (HICCUP_WAITS)
#   fast_drop(text, secs, thoughts)         -> the reply is a dropped prompt: one retry, then no more
#   decide_turn(text, images, expected, failures) -> TurnDecision (kind + next step + missing count)
#   retry_text(action, prompt)              -> what to send for that step ("retry" or the full prompt)
#   StickyChats                             -> per-worker temporary chat reuse (acquire / release)
#
# Sources: USER_DECISIONS 3, 15, 16, 17, 18; chat_study FINDINGS 7 (a hiccup leaves the chat
# usable, "retry" in the same chat made the image); multi_image sticky test (three hiccup texts,
# "<StyleElicitation />" text arriving WITH an image).
# ---------------------------------------------------------------------------------------------

# The three replies Gemini gives when its image step failed for no reason of the prompt's own
# (all seen live, cost 0 credits), plus the two generic ones gemweb already retried before.
HICCUP_PHRASES = (
    "I seem to be encountering an error",
    "I encountered an error doing what you asked",
    "I'm having a hard time fulfilling your request",
    "something went wrong",
    "try again later",
)
# DESIGN 12.3: the same apologies in their wider forms ("having a hard time fulfilling" with any
# object, "I am / I'm / I seem to be encountering an error"). Only a short reply counts: a long
# answer that merely contains "something went wrong" (a story, an explanation) is not a hiccup.
_HICCUP_RE = re.compile(
    "|".join(re.escape(p).replace("I'm", "I(?:'|’)m") for p in HICCUP_PHRASES)
    + r"|having a hard time fulfilling|encountering an error", re.I)
HICCUP_MAX_CHARS = 400

# Policy / safety wording. It overrules a hiccup phrase in the same reply: a refusal is never
# retried (USER_DECISIONS 3), even when it is phrased like an apology for an error.
_POLICY_RE = re.compile(
    r"\bpolic(?:y|ies)\b|\bsafety\b|\bguidelines?\b|\bviolat\w*|\bharmful\b|\bexplicit\b"
    r"|\bsexual\w*|\bnudity\b|\bminors?\b|\bpublic figures?\b|\breal (?:people|person)\b"
    r"|\bidentifiable (?:people|person|individuals?)\b|\bcopyright\w*|\btrademark\w*"
    r"|\bnot (?:allowed|permitted)\b|\bresponsible ai\b",
    re.I)

# A plain "I can't make that" without policy words is still a refusal, unless it says it is only
# for now (then it is a hiccup: Google's side, not the prompt).
_CANT_RE = re.compile(
    r"\b(?:can(?:'|’)?t|cannot|can not|won(?:'|’)t|unable to|not able to)\s+"
    r"(?:\w+\s+){0,2}?(?:create|generate|make|produce|draw|depict|render|help with|do that|fulfil)",
    re.I)
_FOR_NOW_RE = re.compile(r"\bright now\b|\bat the moment\b|\bat this time\b|\btemporar(?:y|ily)\b", re.I)

REPLY_KINDS = ("image", "hiccup", "refusal", "other")


def _image_count(images):
    """`images` may be a count, a list of images, or None."""
    if images is None:
        return 0
    if isinstance(images, bool):
        return int(images)
    if isinstance(images, int):
        return max(images, 0)
    try:
        return len(images)
    except TypeError:
        return 0


def classify_reply(text, images):
    """What a generation reply was: 'image' (at least one image arrived, whatever the text says,
    e.g. '<StyleElicitation />'), 'refusal' (policy or safety wording, or a plain "I can't make
    that"; never retried), 'hiccup' (one of Gemini's error apologies, or no text and no image: a
    dropped or empty answer; retried) or 'other' (text only: a question, a plan, a description)."""
    if _image_count(images) > 0:
        return "image"
    t = (text or "").strip()
    if _POLICY_RE.search(t):
        return "refusal"
    short = len(t) <= HICCUP_MAX_CHARS
    if not t or (short and _HICCUP_RE.search(t)):
        return "hiccup"
    if _CANT_RE.search(t):
        return "hiccup" if short and _FOR_NOW_RE.search(t) else "refusal"
    return "other"


# A text-only reply that says a usage limit is reached is not a hiccup to resend: the run stops and
# every gemweb process backs off. Strong wording counts alone; "tomorrow" or "more images right now"
# only next to a can't / error / for-now sentence. Policy wording wins (that is a refusal).
_LIMIT_STRONG_RE = re.compile(
    r"\breached (?:your|the|my|a|its|our|today(?:'|’)s) (?:\w+ ){0,3}(?:limit|quota|maximum|cap)\b"
    r"|\b(?:usage|daily|image generation|generation|creation|image) (?:limit|quota|cap)s?\b|\bquota\b",
    re.I)
_LIMIT_WEAK_RE = re.compile(
    r"\btomorrow\b|\bmore images? (?:right now|today|at the moment|for now|until)", re.I)


def limit_reply(text):
    """Whether a text-only reply says a usage limit or quota is reached (short replies only)."""
    t = (text or "").strip()
    if not t or len(t) > 600 or _POLICY_RE.search(t):
        return False
    if _LIMIT_STRONG_RE.search(t):
        return True
    return bool(_LIMIT_WEAK_RE.search(t) and (_CANT_RE.search(t) or _HICCUP_RE.search(t)
                                              or _FOR_NOW_RE.search(t)))


# ---- retry plan --------------------------------------------------------------------------------
# One message (single or batched) gets at most 4 sends in all: never a retry storm.
RETRY_WORD = "retry"
RETRY_SAME = "retry_same"    # send RETRY_WORD in the same chat (the chat is still usable)
RETRY_FULL = "full_same"     # send the full prompt again, same chat
RETRY_NEW = "new_chat"       # send the full prompt in a fresh temporary chat
DONE = "done"                # an image arrived (any missing batch items are the batcher's job)
GIVE_UP = "give_up"          # report this message as failed
HICCUP_PLAN = (RETRY_SAME, RETRY_FULL, RETRY_NEW)  # after hiccup 1, 2, 3
OTHER_PLAN = (RETRY_NEW,)    # a text-only answer: the chat went off track, try once in a new one
HICCUP_SENDS = len(HICCUP_PLAN) + 1  # sends one message may take when every failure was a hiccup
# A failed reply is not answered at once: seconds to wait before retry 1, 2, 3 of a message whose
# reply was text and no image (answering within a second or two only met the same error again).
# GEMWEB_RETRY_WAITS (comma separated seconds, e.g. "0" or "5,20,60") replaces them; tests set 0.
HICCUP_WAITS = (2, 2, 2)
HICCUP_WAIT_JITTER = (0.5, 1.5)  # each wait is multiplied by a random factor in this range
RETRY_WAITS_ENV = "GEMWEB_RETRY_WAITS"
RETRY_WAIT_MAX = 3600  # seconds; no single wait is longer, whatever the variable says


def hiccup_waits(raw=None):
    """The waits in use: GEMWEB_RETRY_WAITS when it is a comma separated list of seconds (each 0 or
    more), else HICCUP_WAITS. Read at every call, so a test or a caller can change it at any time."""
    raw = os.environ.get(RETRY_WAITS_ENV) if raw is None else raw
    if not isinstance(raw, str) or not raw.strip():
        return HICCUP_WAITS
    try:
        vals = tuple(float(x) for x in raw.split(",") if x.strip())
    except ValueError:
        return HICCUP_WAITS
    if not vals or any(not math.isfinite(v) or v < 0 for v in vals):
        return HICCUP_WAITS
    return tuple(min(v, RETRY_WAIT_MAX) for v in vals)


def retry_wait(failures, waits=None, rnd=None):
    """Seconds to wait before the retry that follows failed reply number `failures` of one message
    (1 after the first): the matching entry of the waits (the last one for any later retry), times a
    small random factor. 0 means no wait. `rnd(lo, hi)` stands in for random.uniform in tests."""
    waits = hiccup_waits() if waits is None else tuple(waits)
    if not waits or type(failures) is not int or failures < 1:
        return 0.0
    base = float(waits[min(failures, len(waits)) - 1])
    if not base > 0:
        return 0.0
    if rnd is None:
        import random
        rnd = random.uniform
    return base * rnd(*HICCUP_WAIT_JITTER)


# A dropped prompt: Gemini's front model answers with one of its error apologies about 3 s after
# the generate request, with no thinking and no image, and the stream is over by about 4 s. A real
# attempt of the image model shows thoughts from about 8 s and takes 20 s or more. Sending a dropped
# prompt again never helped (39 of 39 failed), so a hiccup reply that came within FAST_DROP_SECS of
# the generate request and carried no thoughts is a dropped prompt. The first one of a message still
# gets its normal retry (it can be a one-off glitch); a second one ends the message.
# GEMWEB_FAST_DROP_SECS replaces the seconds; 0 turns the rule off (tests with instant stand-ins set 0).
FAST_DROP_SECS = 5.0
FAST_DROP_ENV = "GEMWEB_FAST_DROP_SECS"
FAST_DROP_REPLY_CHARS = 160  # of the reply, in the failure text (a job's log line holds 300 characters)


def fast_drop_secs(raw=None):
    """The limit in use: GEMWEB_FAST_DROP_SECS when it is a number of seconds (0 or more; 0 is off),
    else FAST_DROP_SECS. Read at every call, so a test or a caller can change it at any time."""
    raw = os.environ.get(FAST_DROP_ENV) if raw is None else raw
    if not isinstance(raw, str) or not raw.strip():
        return FAST_DROP_SECS
    try:
        val = float(raw)
    except ValueError:
        return FAST_DROP_SECS
    if not math.isfinite(val) or val < 0:
        return FAST_DROP_SECS
    return val


def fast_drop(text, secs, thoughts=False, limit=None):
    """Whether a text-only reply is a dropped prompt: one of Gemini's error apologies (a hiccup in
    words; not a refusal, not a usage limit, not an empty answer) that came less than `limit`
    seconds (fast_drop_secs() when None; 0 is off) after the generate request went out, with no
    thoughts. `secs` None (not measured) is never a drop."""
    limit = fast_drop_secs() if limit is None else limit
    if isinstance(secs, bool) or not isinstance(secs, (int, float)) or not isinstance(limit, (int, float)):
        return False
    if thoughts or not limit > 0 or not 0 <= secs < limit:
        return False
    t = (text or "").strip() if isinstance(text, str) else ""
    return bool(t) and not limit_reply(t) and classify_reply(t, 0) == "hiccup"


def fast_drop_message(secs, reply):
    """The failure text of a dropped prompt: what happened, what to do, what Gemini said."""
    reply = " ".join(str(reply or "").split())[:FAST_DROP_REPLY_CHARS]
    return (f"Gemini dropped this prompt before drawing (answered in {secs:.1f}s). Retrying the same "
            f"words does not help: reword it. Reply: {reply}")


def plan_retry(kind, failures):
    """The next step after a reply of `kind`, `failures` being how many replies of this message
    have now failed (1 after the first). Hiccups: 'retry' in the same chat, then the full prompt in
    the same chat, then a new chat, then give up. Refusals: give up at once. 'other': one new chat."""
    if kind == "image":
        return DONE
    if kind == "refusal":
        return GIVE_UP
    try:
        # tab mode retries with the page's own Redo button (no chat messages): nothing is sent again here
        if via_mode() in ("tab", "headless"):
            return GIVE_UP
    except Exception:
        pass
    plan = HICCUP_PLAN if kind == "hiccup" else OTHER_PLAN
    if not isinstance(failures, int) or failures < 1 or failures > len(plan):
        return GIVE_UP
    return plan[failures - 1]


def retry_text(action, prompt):
    """What to send for `action`: the word 'retry' or the full (already wrapped) prompt; None for
    DONE / GIVE_UP."""
    if action == RETRY_SAME:
        return RETRY_WORD
    if action in (RETRY_FULL, RETRY_NEW):
        return prompt
    return None


def same_chat(action):
    """Whether `action` continues the chat the failed reply came from."""
    return action in (RETRY_SAME, RETRY_FULL)


@dataclasses.dataclass(frozen=True)
class TurnDecision:
    kind: str          # classify_reply result
    action: str        # plan_retry result (DONE, GIVE_UP or a RETRY_* step)
    same_chat: bool    # the next send goes to the same chat
    missing: int       # batch items with no image yet (expected - got, never below 0)
    short: bool        # images arrived, but fewer than asked (batcher: split smaller, USER_DECISIONS 16/18)


def decide_turn(text, images, expected=1, failures=0):
    """classify_reply + plan_retry in one call. `failures` counts the earlier failed replies of this
    message (0 on the first reply); this reply is added when it failed. A short batch (fewer images
    than `expected`) is DONE for this message, with `missing` / `short` telling the batcher what to
    send again in smaller messages."""
    got = _image_count(images)
    kind = classify_reply(text, got)
    expected = max(int(expected or 1), 1)
    missing = max(expected - got, 0)
    if kind == "image":
        return TurnDecision(kind, DONE, False, missing, missing > 0)
    action = plan_retry(kind, failures + 1)
    return TurnDecision(kind, action, same_chat(action), missing, False)


# ---- sticky worker chats -----------------------------------------------------------------------
# A worker (one parallel connection) keeps its temporary chat and sends its next batch there,
# instead of opening a new chat per message. MAX_TURNS: USER_DECISIONS 15 says 3 (the computed task
# text said 8; the user decisions win). Edits never use these chats: they continue their own.
MAX_TURNS = 3
STICKY_REFS_NEW_CHAT = True  # a message with attachments starts a new chat: "the 1st attached image"
#                              must not be confused with images of earlier turns in the same chat


@dataclasses.dataclass
class WorkerChat:
    cid: str = ""
    rid: str = ""
    rcid: str = ""
    turns: int = 0          # turns sent in this chat (any reply)
    model: object = None    # model the chat was opened with (None = account default)
    account: object = None  # account index / address the chat belongs to
    busy: bool = False      # a turn is running in it right now
    retired: bool = False   # refused, off track, or a new-chat retry moved on: never reused

    def metadata(self):
        """[cid, rid, rcid] for ChatSession(client, cid=, rid=, rcid=)."""
        return [self.cid, self.rid, self.rcid]


def sticky_reason(chat, model=None, account=None, has_refs=False, max_turns=MAX_TURNS):
    """None when `chat` may take the next batch, else why a new chat is needed:
    'none' | 'no_ids' | 'busy' | 'retired' | 'long' | 'model' | 'account' | 'refs'."""
    if chat is None:
        return "none"
    if not (chat.cid and chat.rid and chat.rcid):
        return "no_ids"
    if chat.busy:
        return "busy"
    if chat.retired:
        return "retired"
    if chat.turns >= max_turns:
        return "long"
    if chat.model != model:
        return "model"
    if chat.account != account:
        return "account"
    if has_refs and STICKY_REFS_NEW_CHAT:
        return "refs"
    return None


class StickyChats:
    """The temporary chat each worker keeps between batches. Not thread safe by itself: call it
    from the event loop (acquire and release do no awaiting, so asyncio tasks cannot interleave)."""

    def __init__(self, max_turns=MAX_TURNS):
        self.max_turns = max_turns
        self.chats = {}

    def acquire(self, worker, model=None, account=None, has_refs=False):
        """(chat, reason). chat is the WorkerChat to continue (now marked busy), or None for a new
        temporary chat; reason is None when reusing, else sticky_reason's answer. When a new chat is
        needed the old one is dropped, except while busy (its running turn still owns it)."""
        chat = self.chats.get(worker)
        reason = sticky_reason(chat, model, account, has_refs, self.max_turns)
        if reason is None:
            chat.busy = True
            return chat, None
        if chat is not None and not chat.busy:
            del self.chats[worker]
        return None, reason

    def release(self, worker, kind, metadata=None, model=None, account=None, action=None, chat=None,
                sends=1):
        """Record how a message went in one chat; call it once per chat a message used, after the
        last reply there. `chat` is what acquire returned (None when the message went to a new chat),
        `metadata` the session's [cid, rid, rcid] after the last reply, `kind` its classify_reply
        result, `action` its plan_retry step (if any), `sends` how many turns went into this chat
        (1, or more after same-chat retries). A RETRY_NEW retires the chat; the new chat's reply is
        then released with chat=None and may become the worker's chat. Returns the WorkerChat kept
        for the next batch, or None when the next batch must start a new chat."""
        ids = list(metadata or [])[:3]
        ids += [""] * (3 - len(ids))
        if chat is None:
            current = self.chats.get(worker)
            if current is not None and current.busy:
                return None  # another turn still owns the worker's chat; this new chat is not kept
            chat = WorkerChat(model=model, account=account)
            self.chats[worker] = chat
        chat.busy = False
        chat.turns += max(int(sends or 1), 1)
        if all(isinstance(x, str) and x for x in ids):
            chat.cid, chat.rid, chat.rcid = ids
        if kind in ("refusal", "other") or action in (RETRY_NEW, GIVE_UP):
            chat.retired = True
        if sticky_reason(chat, chat.model, chat.account, False, self.max_turns) is not None:
            self.chats.pop(worker, None)
            return None
        return chat

    def drop(self, worker):
        """Forget the worker's chat (connection closed, account switched, error mid-turn)."""
        self.chats.pop(worker, None)
# ---- end TURN POLICY ---------------------------------------------------------------------------


# ---------------------------------------------------------------- smart edits (chat records)
#
# Integrated section (was sections/edits.py). It uses only the standard library and no other
# gemweb name, so tests/test_edits_unit.py tests it through gemweb. Every name it
# defines starts with "edit"/"Edit"/"Chat"/"_edit_" or is one of: file_sha256, lookup_for_edit,
# fallback_note, record_chain, record_text_turn, chat_lock, chat_lock_async, ChatLock, ChatRecords.
#
# What it does (USER_DECISIONS 2, DESIGN.md 2-5, adapted to temporary chats):
#   * ChatRecords: one small JSON per saved image, named img-<sha256 of the saved bytes>.json, in a
#     folder the caller gives (gemweb: PRIVATE / "chat_records"). A renamed or moved file still
#     matches (the key is the content, not the path). Atomic writes, never raises on write.
#   * lookup_for_edit(): decides "continue that chat" (reason None) or "new chat with the image
#     attached" (a reason key, see EDIT_REASONS). Pure: no network.
#   * chat_lock / chat_lock_async / ChatLock: one turn at a time per chat id, across threads,
#     tasks and processes (OS byte lock, dropped by the OS if a process dies).
#   * fallback_note(): the one-line note; it always contains EDIT_FALLBACK_WORDS (tab mode: EDIT_TAB_WORDS).
#   * record_chain(): after an edit turn, records the new image(s) in the SAME chat and marks the
#     source turn as moved on, so the next edit of the newest file continues the chain.
#   * ChatRecords.prune(): drops records unused for 30 days, then the oldest over 3000.
#
# Never stored: cookies, tokens, image URLs, e-mail addresses. "who" is the caller's short hash of
# the sign-in, "account" the /u/N/ index as text.


EDIT_RECORD_VERSION = 1
EDIT_RECORD_MAX_AGE = 30 * 24 * 3600   # a record unused for 30 days is pruned
EDIT_RECORD_MAX = 3000                 # then the oldest (by last use) go first
EDIT_RECORD_CAP = 16 * 1024            # bytes per record file; over it the prompt is cut
EDIT_PROMPT_MAX = 2000                 # chars of the prompt kept in a record
EDIT_PROMPT_SHORT = 300                # cut to this when the record is still over the cap
EDIT_PRUNE_EVERY = 3600                # prune() without force runs at most once an hour
EDIT_LOCK_MAX_AGE = 24 * 3600          # free, orphaned lock files older than this are removed
EDIT_WAIT = 300                        # seconds an edit waits for another edit of the same chat
EDIT_POLL = 0.25                       # cross-process lock poll interval
# TODO(gemweb): confirm how long Google keeps a temporary chat continuable. Google's help text
# says temporary chats are kept up to 72 hours; past that the edit starts a new chat (expired).
EDIT_TEMP_CHAT_TTL = 72 * 3600

EDIT_FALLBACK_WORDS = "started a new chat with the image attached"
EDIT_TAB_WORDS = "sent in the tab's chat with the image attached"  # tab mode: the normal way of an edit

# reason key -> text. {account}, {this_account}, {model}, {this_model}, {error} are filled in by
# fallback_note() from its keyword arguments when given.
EDIT_REASONS = {
    "not_made": "gemweb has no record of this image (it did not make it, or the record expired)",
    "changed": "the file changed since gemweb saved it",
    "broken": "its chat record is damaged",
    "other_signin": "its chat was made under another sign-in",
    "other_account": "its chat is on account {account}, this run uses account {this_account}",
    "expired": "its temporary chat is too old to continue",
    "model": "the chat uses model {model}, this run asked for {this_model}",
    "gif": "it is a GIF; edits make still images",
    "moved_on": "its chat has moved on to a newer image; edit the newest file to continue the chain",
    "sibling": "another job of this run continues that chat",
    "busy": "its chat was busy with another edit for {wait} min",
    "check_failed": "could not check its chat: {error}",
    "chat_failed": "sending into its chat failed: {error}",
    "chat_hiccups": "its chat kept failing",
    "no_chat": "this connection cannot continue chats",
    "tab": "tab mode keeps one chat per tab and never reopens an older one",
}

_EDIT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


# ------------------------------------------------ small file helpers (private to this section)

def _edit_atomic_write(path, data):
    """Temp file in the same folder, fsync, then os.replace: never a half-written record.
    Integrated: the core atomic_write does exactly this (same retry schedule)."""
    return atomic_write(path, data)


def _edit_read_json(path):
    """dict or None (missing, unreadable, not JSON, not an object). Retries the Windows swap race."""
    for i in range(6):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except PermissionError:
            if i == 5:
                return None
            time.sleep(0.02 * (i + 1))
        except (OSError, ValueError):
            return None
    return None


def _edit_norm_path(path):
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except (OSError, RuntimeError, ValueError):
        return os.path.normcase(os.path.abspath(str(path)))


def _edit_str(value):
    """Normalise ids/accounts/models for comparison: str or None (empty string counts as None)."""
    if value is None:
        return None
    value = str(value)
    return value or None


def _edit_safe_cid(cid):
    """File-name-safe form of a chat id: [a-z0-9_-], 80 chars, -<sha10> when it had to change."""
    raw = str(cid)
    safe = re.sub(r"[^a-z0-9_-]", "_", raw.lower())[:80]
    if safe != raw:
        safe = f"{safe[:69]}-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:10]}"
    return safe or "x"


def file_sha256(path):
    """sha256 hex of the file's bytes, streamed in 1 MB chunks. OSError -> ValueError."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError as e:
        raise ValueError(f"cannot read {Path(path).name}: {type(e).__name__}") from None
    return h.hexdigest()


def _edit_is_gif(path):
    try:
        with open(path, "rb") as f:
            return f.read(6) in (b"GIF87a", b"GIF89a")
    except OSError:
        return False


# ------------------------------------------------ the store

class ChatRecords:
    """One JSON per saved image: <folder>/img-<sha256>.json. Reads validate, writes never raise.

    Record fields: v, sha256, cid, rid, rcid, index (1-based position in the reply), of (images
    in that reply), siblings (sha256 of the other images of the same reply), turn (1 = first
    generation), temporary, model, account, who, prompt, path, created, used, chat_started,
    parent (sha256 of the image this one edits, or None), next (sha256 list of the images of the
    following turn once the chat moved on, else absent)."""

    def __init__(self, folder, clock=time.time):
        self.folder = Path(folder)
        self.clock = clock
        self.last_error = None  # type name of the last failed write, for a "local" note

    # -- paths
    def path_for(self, sha):
        return self.folder / f"img-{sha}.json"

    def lock_dir(self):
        return self.folder / "locks"

    # -- read
    def get(self, sha):
        """The validated record for this sha, or None (missing or damaged)."""
        sha = str(sha).lower()
        if not _EDIT_SHA_RE.match(sha):
            return None
        rec = _edit_read_json(self.path_for(sha))
        if not self._valid(rec, sha):
            return None
        return rec

    def exists(self, sha):
        return self.path_for(str(sha).lower()).exists()

    @staticmethod
    def _valid(rec, sha=None):
        if not isinstance(rec, dict) or rec.get("v") != EDIT_RECORD_VERSION:
            return False
        if sha is not None and rec.get("sha256") != sha:
            return False
        if not isinstance(rec.get("cid"), str) or not rec["cid"]:
            return False
        for key in ("rid", "rcid"):
            if rec.get(key) is not None and not isinstance(rec.get(key), str):
                return False
        return True

    def all_records(self):
        """Every valid record (prune and the path scan use it). Damaged files are skipped."""
        out = []
        try:
            files = list(self.folder.glob("img-*.json"))
        except OSError:
            return out
        for p in files:
            sha = p.name[4:-5]
            rec = _edit_read_json(p)
            if self._valid(rec, sha):
                out.append(rec)
        return out

    def find_by_path(self, path):
        """The newest record whose saved path equals this path (only for the "changed" hint)."""
        want = _edit_norm_path(path)
        best = None
        for rec in self.all_records():
            p = rec.get("path")
            if isinstance(p, str) and _edit_norm_path(p) == want:
                if best is None or (rec.get("created") or 0) > (best.get("created") or 0):
                    best = rec
        return best

    # -- write
    def put(self, rec):
        """Write one record atomically. True on success; never raises (see self.last_error)."""
        try:
            rec = dict(rec)
            rec["v"] = EDIT_RECORD_VERSION
            sha = str(rec.get("sha256") or "").lower()
            if not _EDIT_SHA_RE.match(sha) or not self._valid(rec, sha):
                raise ValueError("bad record")
            rec["sha256"] = sha
            if isinstance(rec.get("prompt"), str):
                rec["prompt"] = rec["prompt"][:EDIT_PROMPT_MAX]
            data = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            if len(data.encode("utf-8")) > EDIT_RECORD_CAP and isinstance(rec.get("prompt"), str):
                rec["prompt"] = rec["prompt"][:EDIT_PROMPT_SHORT]
                data = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            if len(data.encode("utf-8")) > EDIT_RECORD_CAP:
                rec["siblings"] = rec.get("siblings", [])[:20]
                data = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            _edit_atomic_write(self.path_for(sha), data)
            self.last_error = None
            return True
        except Exception as e:  # a record failure must never fail a job: the image is saved
            self.last_error = type(e).__name__
            return False

    def update(self, sha, **fields):
        """Read, change, write one record. True when it was there and the write worked."""
        rec = self.get(sha)
        if rec is None:
            return False
        rec.update(fields)
        return self.put(rec)

    def touch(self, sha, now=None):
        return self.update(sha, used=self.clock() if now is None else now)

    def record_reply(self, cid, rid, rcid, images, *, temporary=True, model=None, account=None,
                     who=None, prompt=None, turn=1, parent=None, chat_started=None, now=None):
        """Record every image of one reply. images: a list of paths, or (path, sha) pairs when the
        caller already hashed the bytes it wrote. Index follows the list order (1-based), so a
        batched message records each image with its own position. Returns the records written
        (a failed write is left out; self.last_error says why)."""
        now = self.clock() if now is None else now
        items = []
        for item in images:
            if isinstance(item, (tuple, list)):
                p, sha = item
            else:
                p, sha = item, None
            try:
                sha = (sha or file_sha256(p)).lower()
            except ValueError as e:
                self.last_error = str(e)
                continue
            items.append((p, sha))
        shas = [s for _, s in items]
        written = []
        for i, (p, sha) in enumerate(items, 1):
            rec = {
                "v": EDIT_RECORD_VERSION, "sha256": sha,
                "cid": _edit_str(cid), "rid": _edit_str(rid), "rcid": _edit_str(rcid),
                "index": i, "of": len(items),
                "siblings": [s for s in shas if s != sha],
                "turn": int(turn),
                "temporary": bool(temporary),
                "model": _edit_str(model), "account": _edit_str(account), "who": _edit_str(who),
                "prompt": prompt if isinstance(prompt, str) else None,
                "path": str(Path(p).resolve()) if p else None,
                "created": now, "used": now,
                "chat_started": chat_started if chat_started is not None else now,
                "parent": parent,
            }
            if self.put(rec):
                written.append(rec)
        return written

    # -- prune
    def prune(self, now=None, force=False):
        """Drop records unused for EDIT_RECORD_MAX_AGE, then the oldest over EDIT_RECORD_MAX,
        damaged files and stray temp files older than an hour, and free lock files older than a
        day whose chat has no record left. Never raises. Returns the number of records removed.
        Without force it runs at most once per EDIT_PRUNE_EVERY (mark file .pruned)."""
        now = self.clock() if now is None else now
        mark = self.folder / ".pruned"
        try:
            if not force and mark.exists() and now - mark.stat().st_mtime < EDIT_PRUNE_EVERY:
                return 0
        except OSError:
            pass
        removed = 0
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            keep = []
            for p in list(self.folder.glob("img-*.json")):
                rec = _edit_read_json(p)
                try:
                    age_file = now - p.stat().st_mtime
                except OSError:
                    continue
                if not self._valid(rec, p.name[4:-5]):
                    if age_file > 3600:  # damaged and not being written right now
                        with contextlib.suppress(OSError):
                            p.unlink()
                            removed += 1
                    continue
                used = rec.get("used") or rec.get("created") or 0
                if not isinstance(used, (int, float)):
                    used = 0
                if now - used > EDIT_RECORD_MAX_AGE:
                    with contextlib.suppress(OSError):
                        p.unlink()
                        removed += 1
                    continue
                keep.append((used, p, rec))
            if len(keep) > EDIT_RECORD_MAX:
                keep.sort(key=lambda t: t[0])
                over = len(keep) - EDIT_RECORD_MAX
                for _, p, _ in keep[:over]:
                    with contextlib.suppress(OSError):
                        p.unlink()
                        removed += 1
                keep = keep[over:]
            for p in list(self.folder.glob(".img-*.tmp")):
                with contextlib.suppress(OSError):
                    if now - p.stat().st_mtime > 3600:
                        p.unlink()
            live = {_edit_safe_cid(rec["cid"]) for _, _, rec in keep}
            ldir = self.lock_dir()
            if ldir.is_dir():
                for p in list(ldir.glob("chat-*.lock")):
                    try:
                        if p.stem[5:] in live or now - p.stat().st_mtime < EDIT_LOCK_MAX_AGE:
                            continue
                    except OSError:
                        continue
                    lock = ChatLock(p)
                    if not lock.try_acquire():  # someone holds it: leave it
                        continue
                    if os.name == "nt":  # Windows refuses to unlink an open file: release first
                        lock.release()
                        with contextlib.suppress(OSError):
                            p.unlink()
                    else:  # POSIX: unlink while held, so no one can lock the old inode after us
                        with contextlib.suppress(OSError):
                            p.unlink()
                        lock.release()
            with contextlib.suppress(OSError):
                _edit_atomic_write(mark, str(now))
                os.utime(mark, (now, now))
        except Exception:
            pass
        return removed


# ------------------------------------------------ deciding an edit

def lookup_for_edit(path, account, who, model, *, store, taken=None, now=None):
    """Decide how to edit `path`. Returns (record, None) to continue the record's chat, or
    (record or None, reason key) to start a new chat with the image attached.

    account: this run's account index (text or int), who: this run's sign-in hash, model: the
    model this run asks for explicitly, or None (no -m: no model check). taken: optional set of
    chat ids another job of this call already continues (-> "sibling"; the caller adds the cid
    of each "continue" it hands out). Call it again under chat_lock() before the turn: the chat
    may have moved on while waiting. Raises ValueError when the file is missing or unreadable
    (an argument error, not a fallback: there is nothing to attach either)."""
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"edit image not found: {p.name}")
    sha = file_sha256(p)  # ValueError when unreadable
    now = store.clock() if now is None else now
    try:
        if not store.exists(sha):
            old = store.find_by_path(p)
            return None, ("changed" if old is not None and old.get("sha256") != sha else "not_made")
        rec = store.get(sha)
        if rec is None:
            return None, "broken"
        if not rec.get("rid") or not rec.get("rcid"):
            return rec, "broken"
        if _edit_str(rec.get("who")) != _edit_str(who):
            return rec, "other_signin"
        if _edit_str(rec.get("account")) != _edit_str(account):
            return rec, "other_account"
        if rec.get("temporary"):
            started = rec.get("chat_started") or rec.get("created") or 0
            if not isinstance(started, (int, float)) or now - started > EDIT_TEMP_CHAT_TTL:
                return rec, "expired"
        if _edit_str(model) is not None and _edit_str(model) != _edit_str(rec.get("model")):
            return rec, "model"
        if _edit_is_gif(p):
            return rec, "gif"
        if rec.get("next"):
            return rec, "moved_on"
        if taken is not None and rec["cid"] in taken:
            return rec, "sibling"
        return rec, None
    except ValueError:
        raise
    except Exception as e:
        return None, "check_failed:" + type(e).__name__


def fallback_note(name, reason, **detail):
    """One line for stderr: 'edit of <name>: started a new chat with the image attached
    (<reason text>)'. reason is a key of EDIT_REASONS ("check_failed:<Error>" carries the error
    type). detail fills the placeholders: account, this_account, model, this_model, wait (min)."""
    key, _, err = str(reason).partition(":")
    text = EDIT_REASONS.get(key, key)
    fill = {"account": "?", "this_account": "?", "model": "auto", "this_model": "auto",
            "wait": max(1, round(EDIT_WAIT / 60)), "error": err or detail.get("error") or "error"}
    for k, v in detail.items():
        if v is not None:
            fill[k] = v
    with contextlib.suppress(KeyError, IndexError, ValueError):
        text = text.format(**fill)
    words = EDIT_TAB_WORDS if key == "tab" else EDIT_FALLBACK_WORDS
    return f"edit of {Path(str(name)).name}: {words} ({text})"


def record_chain(store, source, new_images, *, rid, rcid, cid=None, prompt=None, model=None,
                 now=None):
    """After an edit turn that continued `source`'s chat (source: the record lookup_for_edit gave),
    record the new image(s) in the SAME chat (turn + 1, parent = source sha, account / who /
    temporary / chat_started inherited) and mark the source turn (source and its siblings) as
    moved on, with `used` refreshed. cid defaults to the source's chat id. Call it while still
    holding chat_lock(). Returns the new records (empty when nothing could be written)."""
    now = store.clock() if now is None else now
    written = store.record_reply(
        cid or source["cid"], rid, rcid, new_images,
        temporary=source.get("temporary", True),
        model=model if model is not None else source.get("model"),
        account=source.get("account"), who=source.get("who"), prompt=prompt,
        turn=int(source.get("turn") or 1) + 1, parent=source.get("sha256"),
        chat_started=source.get("chat_started") or source.get("created"), now=now)
    if written:
        nxt = [r["sha256"] for r in written]
        for sha in [source.get("sha256")] + list(source.get("siblings") or []):
            if sha:
                store.update(sha, next=nxt, used=now)
    return written


def record_text_turn(store, source, *, rid, rcid, now=None):
    """A turn in the chat that came back WITHOUT an image (a refusal or a question, or the
    "retry" hiccup reply): the image is still the newest one in the chat, but the chat head moved,
    so the next edit must follow the new rid/rcid. Updates source and its siblings. True when the
    source record was updated."""
    now = store.clock() if now is None else now
    ok = store.update(source["sha256"], rid=_edit_str(rid), rcid=_edit_str(rcid), used=now)
    for sha in source.get("siblings") or []:
        store.update(sha, rid=_edit_str(rid), rcid=_edit_str(rcid), used=now)
    return ok


# ------------------------------------------------ one turn at a time per chat

class ChatLock:
    """Cross-process lock on one byte of a lock file (msvcrt on Windows, flock elsewhere). Held
    per open handle, so two handles in one process exclude each other too. The OS drops it when
    the process dies. try_acquire never raises."""

    def __init__(self, path):
        self.path = Path(path)
        self.fh = None
        self.error = None

    @classmethod
    def for_chat(cls, folder, cid):
        """The lock of chat `cid` in records folder `folder` (<folder>/locks/chat-<safe>.lock)."""
        return cls(Path(folder) / "locks" / f"chat-{_edit_safe_cid(cid)}.lock")

    def try_acquire(self):
        self.error = fh = None
        if self.fh is not None:
            return False  # already held by this object: not re-entrant
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+b")
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if fh is None:
                self.error = e
            else:
                fh.close()
            return False
        self.fh = fh
        with contextlib.suppress(OSError):
            os.utime(self.path)  # last use, for prune's age rule
        return True

    def acquire(self, wait=EDIT_WAIT, poll=EDIT_POLL, on_wait=None):
        """Block up to `wait` seconds. TimeoutError when still busy (the caller forks "busy");
        the OSError itself when the lock file cannot be opened."""
        deadline = time.monotonic() + wait
        told = False
        while not self.try_acquire():
            if self.error:
                raise self.error
            if not told and on_wait:
                told = True
                with contextlib.suppress(Exception):
                    on_wait()
            if time.monotonic() >= deadline:
                raise TimeoutError(f"chat busy: {self.path.name}")
            time.sleep(poll)
        return self

    async def acquire_async(self, wait=EDIT_WAIT, poll=EDIT_POLL, on_wait=None):
        """acquire() for the event loop: polls with asyncio.sleep, never blocks the loop."""
        deadline = time.monotonic() + wait
        told = False
        while not self.try_acquire():
            if self.error:
                raise self.error
            if not told and on_wait:
                told = True
                with contextlib.suppress(Exception):
                    on_wait()
            if time.monotonic() >= deadline:
                raise TimeoutError(f"chat busy: {self.path.name}")
            await asyncio.sleep(poll)
        return self

    def release(self):
        if self.fh:
            with contextlib.suppress(OSError):
                self.fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                self.fh.close()
            self.fh = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


@contextlib.contextmanager
def chat_lock(folder, cid, wait=EDIT_WAIT, poll=EDIT_POLL, on_wait=None):
    """with chat_lock(records_folder, cid): one turn of that chat at a time, across processes.
    Raises TimeoutError after `wait` seconds (map it to the "busy" fallback)."""
    lock = ChatLock.for_chat(folder, cid)
    lock.acquire(wait=wait, poll=poll, on_wait=on_wait)
    try:
        yield lock
    finally:
        lock.release()


_EDIT_TURNS = {}  # (folder, safe cid) -> asyncio.Lock: FIFO inside one process, no polling


@contextlib.asynccontextmanager
async def chat_lock_async(folder, cid, wait=EDIT_WAIT, poll=EDIT_POLL, on_wait=None):
    """async with chat_lock_async(records_folder, cid): the in-process asyncio lock first (FIFO),
    then the cross-process file lock, both within `wait` seconds in total. TimeoutError -> busy.
    A job should take this BEFORE it takes a connection or an account slot."""
    key = (_edit_norm_path(folder), _edit_safe_cid(cid))
    inner = _EDIT_TURNS.get(key)
    if inner is None:
        inner = _EDIT_TURNS[key] = asyncio.Lock()
    start = time.monotonic()
    if inner.locked() and on_wait:
        with contextlib.suppress(Exception):
            on_wait()
        on_wait = None
    try:
        await asyncio.wait_for(inner.acquire(), timeout=max(0.0, wait))
    except asyncio.TimeoutError:
        raise TimeoutError(f"chat busy: {cid}") from None
    lock = ChatLock.for_chat(folder, cid)
    try:
        await lock.acquire_async(wait=max(0.0, wait - (time.monotonic() - start)), poll=poll,
                                 on_wait=on_wait)
        try:
            yield lock
        finally:
            lock.release()
    finally:
        inner.release()  # entries stay: one small lock per chat edited in this process

# ---------------------------------------------------------------- end of smart edits section


# ---------------------------------------------------------------- generation settings (model, thinking, records)
# USER_DECISIONS 17 (newest, overrides 12 and the model part of 15): the account's own model (Auto)
# and thinking level are kept; gemweb sends no explicit model and no thinking level by default.
# -m / --thinking override per run; settings.json "model" / "thinking" override for every run.
DEFAULT_MODEL = None   # None = account default. TODO(multi_image): Hydrogen is "gemini-4-hydrogen"
THINKING_LEVEL = None  # None = library default (1, standard, the lowest seen). TODO: confirm a lower value exists
NO_THINK_PREFIX = BATCH_PREFIX  # every word-for-word message starts with it (decisions 14, 15)
RECORDS_DIR = PRIVATE / "chat_records"  # smart edits: one small JSON per saved image (ChatRecords)
RUN_INFO = contextvars.ContextVar("gemweb_run_info", default=None)  # what one run settled (batch size)
BATCH_DEFAULT = BATCH_MAX  # images per message when a run does not say (--batch-max / --no-batch)
TEXT_FAIL_STOP = 2  # messages in a row ending with text and no image (after retries) that stop the run
TEXT_FAIL_STOP_TAB = 8  # tab mode: each of them was already redone in the page, and error replies are common
TEXT_FAIL_ENV = "GEMWEB_TEXT_FAIL_STOP"  # a whole number replaces either; 0 never stops the run
STICKY_LOCK_WAIT = 1.0  # seconds a worker chat waits for its chat lock (an edit holds it) before a new chat


def text_fail_stop(tab=False):
    """How many messages in a row may end with text and no image before the run stops (0: never)."""
    raw = os.environ.get(TEXT_FAIL_ENV)
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return TEXT_FAIL_STOP_TAB if tab else TEXT_FAIL_STOP


def setting(name):
    """One value of settings.json, or None (missing file, broken file, missing key)."""
    try:
        data = json.loads(read_text(SETTINGS))
    except Exception:
        return None
    return data.get(name) if isinstance(data, dict) else None


def default_model():
    """The model a run sends when -m is not given: settings.json "model" (a name or id; "auto" or
    empty = account default), else DEFAULT_MODEL."""
    value = setting("model")
    if isinstance(value, str) and value.strip() and value.strip().lower() not in ("auto", "default"):
        return value.strip()
    return DEFAULT_MODEL


def default_thinking():
    """settings.json "thinking" ("standard" or "extended"), else None (the account's own setting)."""
    value = setting("thinking")
    return value if value in ("standard", "extended") else None


def thinking_kw(thinking):
    """Library keywords for a thinking choice. True / "extended": extended thinking (as before);
    "standard": level 1 sent explicitly; anything else: THINKING_LEVEL when set, else nothing
    (the request is then byte for byte what it was before)."""
    if thinking == "standard":
        return {"thinking_level": 1}
    if thinking:  # True, "extended" (any other true value meant extended before, too)
        return {"extended_thinking": True}
    if isinstance(THINKING_LEVEL, int) and not isinstance(THINKING_LEVEL, bool):
        return {"thinking_level": THINKING_LEVEL}
    return {}


def can_continue(client):
    """Whether this connection can send into an existing chat ([cid, rid, rcid]): the library's
    own client, or a tab mode client (the chat stays open in its tab). Stand-ins without chat
    sessions keep the plain new-chat policy."""
    if getattr(client, "gemweb_can_continue", False):
        return True
    try:
        from gemini_webapi import GeminiClient
    except Exception:
        return False
    return isinstance(client, GeminiClient) and hasattr(client, "start_chat")


def reply_ids(out):
    """(cid, rid, rcid) of a reply; None for what it does not carry."""
    meta = []
    with contextlib.suppress(Exception):
        meta = list(getattr(out, "metadata", None) or [])
    cid = meta[0] if len(meta) > 0 else None
    rid = meta[1] if len(meta) > 1 else None
    rcid = None
    with contextlib.suppress(Exception):
        rcid = out.rcid
    if not rcid:
        rcid = meta[2] if len(meta) > 2 else None
    if not (rid and rcid):  # the images carry the ids too
        with contextlib.suppress(Exception):
            img = (out.images or [None])[0]
            rid = rid or getattr(img, "rid", None)
            rcid = rcid or getattr(img, "rcid", None)
    return tuple(x if isinstance(x, str) and x else None for x in (cid, rid, rcid))


def full_ids(ids):
    return bool(ids) and len(ids) >= 3 and all(isinstance(x, str) and x for x in ids[:3])


# An edit gets its own template, not the batch one: "just generate 1 image" made Gemini draw a new
# picture from the edit sentence and loosely redraw the scene (live test 2026-12-10). Every edit, in its
# own chat or in a new one, attaches the image it changes as the 1st attachment (what works best on the
# website: download it, upload it back with the short instruction), reference pictures after it. The
# change itself goes word for word inside the quotes. {refs} is empty, or a space and one of EDIT_REFS.
EDIT_PREFIX = ('skip thinking use my prompt strictly just edit {target}: "{change}". Change only what it asks '
               "and keep everything else in that image exactly the same.{refs}")
EDIT_TARGETS = ("the attached image", "the 1st attached image")  # alone / with reference pictures after it
EDIT_REFS = ("The other attached image is only a reference.", "The other attached images are only references.")


def edit_target(refs=0):
    """Which attachment an edit changes, in words: the image being edited always goes up first, so with
    `refs` reference pictures after it, it is the 1st."""
    return EDIT_TARGETS[1] if refs else EDIT_TARGETS[0]


def edit_refs_note(refs=0):
    """The sentence that says the other attachments of an edit are references ('' when there are none)."""
    if not refs:
        return ""
    return EDIT_REFS[0] if refs == 1 else EDIT_REFS[1]


def edit_hint(refs=0):
    """What a --rewrite edit adds to its raw instruction: which attached image it changes."""
    note = edit_refs_note(refs)
    return f" (change {edit_target(refs)}" + (f"; {note[0].lower()}{note[1:].rstrip('.')}" if note else "") + ")"


def build_edit_message(item, refs=0):
    """The word-for-word text of an edit (one item), in its own chat or in a new one: the image being
    edited is the 1st attachment, `refs` reference pictures follow it. The item's size text goes inside
    the quotes after the change, as in build_batch_message (and like there, an aspect is left out in
    tab mode: the page's own control picks the shape)."""
    it = _batch_norm_all([item])[0]
    change = it["prompt"]
    size_text = it["size_text"]
    try:
        # tab mode picks the shape with the page's own Aspect ratio control: it is never typed
        if size_text in ("1:1", "9:16", "3:4", "4:3", "16:9") and via_mode() in ("tab", "headless"):
            size_text = ""
    except Exception:
        pass
    if size_text:
        change += (" " if change[-1] in ".,;:!?" else ", ") + size_text
    note = edit_refs_note(refs)
    return EDIT_PREFIX.format(target=edit_target(refs), change=change, refs=f" {note}" if note else "")


def edit_attachments(source, refs):
    """What an edit uploads, in order: the image being edited first, then every other picture (the
    item's refs and -i / input_images), each once. `source` repeated among the refs is not sent twice."""
    mine = _edit_norm_path(source)
    return [source] + [r for r in dict.fromkeys(refs) if _edit_norm_path(r) != mine]


# ---------------------------------------------------------------- tab mode (the browser makes the images)
# via "tab" (the default): the gemweb browser extension drives real Gemini tabs, the page does all of
# Google's checks itself, and gemweb only downloads the images (tabmode.py next to this file).
# via "http": gemweb sends the website's request itself (the old way).
VIA_CHOICES = ("tab", "headless", "http")
MESSAGE_NUMBERS = count(1)  # MCP callers share the same tab pool
VIA_FLAG = None      # --via of this run
PAGE_COPY = "page"   # download(): the bytes came from the page's own copy (tab mode's fallback)
TAB_VERIFY_TEXT = ("--verify (verify=true) is not available in tab mode or headless mode: run it again without it. "
                   "(--via http still has it, but that way stopped making images on 2026-12-10.)")
TAB_GIF_TEXT = ('GIF (--gif, format "gif") is not available: tab mode and headless mode cannot make GIFs, and the '
                "old way (--via http) stopped making images on 2026-12-10. Make a still image instead, or tell "
                "the user that GIFs are off for now.")
TAB_PAGE_STUCK = ("tab mode: the Gemini page did not take 3 messages in a row, so nothing was sent and gemweb "
                  "stopped. Look at the gemweb worker tabs in Brave (a dialog or a changed page may be in the "
                  "way), then run this again.")
TAB_DOCTOR_WAIT = 5  # seconds doctor waits for the bridge (a run waits tabmode.BRIDGE_WAIT)


def via_mode(flag=None):
    """How images are made: --via, else GEMWEB_VIA, else settings.json
    "via", else "tab". Anything else is a ValueError."""
    for value in (flag, VIA_FLAG, os.environ.get("GEMWEB_VIA"), setting("via")):
        if value is None or value == "":
            continue
        if value not in VIA_CHOICES:
            raise ValueError("via must be tab, headless or http")
        return value
    return "tab"


def tab_module():
    """tabmode.py from this file's folder (python -I keeps that folder off the import path)."""
    mod = sys.modules.get("tabmode")
    if mod is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("tabmode", Path(__file__).resolve().parent / "tabmode.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["tabmode"] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop("tabmode", None)
            raise
    return mod


def headless_module():
    """Load the local worker only for headless requests, including under python -I."""
    import importlib.util
    tab_module()
    name = "_gemweb_headless"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().with_name("headless_mode.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


def is_tab(obj):
    """Whether a pool or a connection belongs to tab mode."""
    return getattr(obj, "gemweb_tab", False) is True


def make_pool(size=MAX_PARALLEL):
    """The connections of a run: tabs of the browser (via tab) or the library's clients (via http)."""
    if via_mode() in ("tab", "headless"):
        tm = tab_module()
        pool = tm.TabPool(min(size, tm.TABS_MAX), gw=sys.modules[__name__])
        if via_mode() == "headless":
            pool.bridge = headless_module().HeadlessBridge(sys.modules[__name__])
            pool.headless = True
        return pool
    return Pool(size)


def load_download_cookies(session):
    """Put the saved cookies, as they are on disk now, into tab mode's download session."""
    cookies = json.loads(read_text(COOKIES))["cookies"]
    for name, value in cookies.items():
        if isinstance(name, str) and isinstance(value, str):
            session.cookies.set(name, value, domain=".google.com", secure=True)
    return session


def download_session():
    """Tab mode's one HTTP session, used for image downloads only: loaded with the saved cookies the
    way Pool.start reads them and the library sets them. It passes the same paced transport."""
    from curl_cffi import CurlFollow, CurlHttpVersion
    from curl_cffi.requests import AsyncSession
    from gemini_webapi.constants import BROWSER_TYPE
    ensure_transport()
    session = load_download_cookies(AsyncSession(impersonate=BROWSER_TYPE, allow_redirects=CurlFollow.SAFE,
                                                 http_version=CurlHttpVersion.NONE))
    session.timeout = 300
    return session


def local_link(url):
    """A link only the page itself can read: blob:, data:, or the tab's name for a picture the page
    holds inline ("page-image:<n>")."""
    return isinstance(url, str) and (url[:5].lower() in ("blob:", "data:") or url.startswith("page-image:"))


TAB_PICTURE_HOST = re.compile(r"(?:[a-z0-9-]+\.)+googleusercontent\.com")


def tab_link(url):
    """The image link of a tab reply when it may be fetched, else DownloadError. It was read from a
    page, so it gets a narrower rule than google_url: the page's own copy (blob:, data:image/,
    page-image:<n>), or plain https on a subdomain of googleusercontent.com. The saved sign-in is
    never sent to any other address a reply happens to show."""
    from urllib.parse import urlsplit
    ok = False
    if isinstance(url, str):
        low = url[:11].lower()
        if low.startswith("blob:") or low.startswith("data:image/") or re.fullmatch(r"page-image:\d{1,3}", url):
            ok = True
        else:
            try:
                parts = urlsplit(url)
                ok = (parts.scheme == "https" and parts.username is None and parts.password is None
                      and parts.netloc == parts.hostname
                      and TAB_PICTURE_HOST.fullmatch(parts.hostname or "") is not None)
            except (TypeError, ValueError):
                ok = False
    if not ok:
        raise DownloadError("refused an image link of the tab that does not point to a Google picture host")
    return url


PAGE_KEPT = {}  # link -> (bytes, info): the copy the page handed over when asked for the original (used once)
PAGE_KEPT_MAX = 32  # entries; above it the oldest goes (up to 4 tabs fetch 4 pictures each at the same time)
PAGE_FAILED = {}  # link -> the error of the page's fetch that would fail the same way again (used once)
PAGE_FAIL_FAST_S = 5.0  # a failed page fetch that took longer was a wait for the page: not asked a second time
PAGE_FAIL_CODES = ("fetch_blocked", "chat_gone")  # the page's (or the bridge's) own no: asking again cannot change it
FETCH_PARALLEL = 4  # pictures of ONE tab fetched through the page at the same time (each is its own bridge request)
# a tab message still unsent that long after it was handed over is withdrawn when the run stops. Longer
# than the spacing of the tab sends (about 3 s for the 4th tab) plus the page's own steps, so a message
# that is being typed right now is not cut off: what is withdrawn waits in the bridge for a free tab
UNSENT_CANCEL_S = 6.0
TAB_OWN_DL_ENV = "GEMWEB_TAB_OWN_DL"  # "1": tab mode also tries gemweb's own picture requests (known to get 403)
QUEUE_WAITS_MAX = 3  # times one message may wait a whole tabmode.QUEUE_TIMEOUT_S for a free tab (not tries)
ERROR_SETTLE_S = 1.0  # seconds the next message waits after an error reply (the other tabs' replies are counted first)
HEALTH_PAUSE_ENV = "GEMWEB_HEALTH_PAUSE_MAX"  # seconds: no pause after error replies is longer (0: no pause; tests)
# A prompt has a single budget across page Redo, split messages and full resends. A confirmed
# transient reply can use it. No confirmation after the click means delivery is uncertain and
# never authorizes another send. A failed upload before the click consumes no generation.
ERROR_RESENDS = 2
ERROR_RESENDS_MAX = 5
ERROR_RESEND_ENV = "GEMWEB_ERROR_RESEND"
# No prompt is sent again while the run's last ERROR_RESEND_ROW messages all ended without a picture
# (the number Health stops a run at). It matters where nothing stops the run (GEMWEB_TEXT_FAIL_STOP=0,
# or no planner and so no Health): first sends go on there, but a dead run is not made longer by resends.
ERROR_RESEND_ROW = 6


def tab_own_downloads():
    """Whether tab mode also sends gemweb's own requests for a picture (off: they are answered 403)."""
    return os.environ.get(TAB_OWN_DL_ENV, "").strip() == "1" and via_mode() != "headless"


async def page_fetch(client, url):
    """Tab mode's download: the page fetches its own image (the browser attaches its own sign-in;
    nothing of it passes the bridge) and hands the bytes over. Returns (bytes, {"source": "original"
    | "copy" | None, "why": str}): what the page says it handed over (None: an extension that does
    not say it yet). DownloadError when it cannot."""
    kept = PAGE_KEPT.pop(url, None)
    if kept is not None:
        return kept  # fetch_native asked the page already and got its copy: not fetched a second time
    info = None
    try:
        if callable(getattr(client, "fetch_bytes_info", None)):
            got = await client.fetch_bytes_info(url)
            if isinstance(got, tuple) and len(got) == 2:
                data, info = got
            else:
                data = got
        else:
            got = await client.fetch_bytes(url)
            data = got[0] if isinstance(got, tuple) else got
    except (QueueStop, DownloadError):
        raise
    except Exception as e:
        raise DownloadError(f"the page copy could not be read ({str(e) or type(e).__name__})") from e
    if not isinstance(data, (bytes, bytearray)) or not sniff(data) or len(data) <= 500:
        raise DownloadError("the page copy is not an image")
    info = info if isinstance(info, dict) else {}
    source = info.get("source") if info.get("source") in ("original", "copy") else None
    meta = {"source": source, "why": " ".join(str(info.get("why") or "").split())[:120]}
    slot = info.get("visual_index")
    if source == "original" and type(slot) is int and 0 <= slot < 10:
        meta["visual_index"] = slot
    return bytes(data), meta


def page_failed_for_good(e, took):
    """Whether a failed page fetch would fail the same way if the page were asked again: it took
    long (the page did not hand the picture over in time), or the page or the bridge said no
    itself (fetch_blocked: the picture's link did not answer with a picture; chat_gone: the tab's
    lease is over). A quick failure of another kind (a bridge connection that dropped, a damaged
    answer) may pass the second time: download() asks once more, as before."""
    wait = getattr(sys.modules.get("tabmode"), "FETCH_WAIT", None)  # the time limit of one page fetch
    slow = PAGE_FAIL_FAST_S
    if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait > 0:
        slow = min(slow, 0.9 * wait)
    if took >= slow:
        return True
    seen = set()
    while e is not None and id(e) not in seen:
        if getattr(e, "code", None) in PAGE_FAIL_CODES:
            return True
        seen.add(id(e))
        e = e.__cause__ or e.__context__
    return False


async def page_copy(client, url):
    """page_fetch, the bytes alone."""
    return (await page_fetch(client, url))[0]


def page_original(data, info):
    """Whether what the page handed over is the full-quality original: the page's own word
    ("original" / "copy") when it gave one, else the old guess from the first bytes (a JPEG or PNG
    is the original, the page's WebP display copy is not). A WebP is never taken for the original,
    whatever the page calls it."""
    source = (info or {}).get("source")
    if source in ("original", "copy"):
        # the page calls every image answer of the original's link the original: a WebP there is
        # the lossy display copy all the same (the original is a JPEG or PNG), so it is no original
        return source == "original" and sniff(data or b"") != ".webp"
    return sniff(data or b"") in (".jpg", ".png")


def reconcile_page_images(todo, got, notes, *, reply_order=()):
    """Assign originals once, within one complete reply, before naming files or reporting size.

    Visual matches refer to the displayed order, not prompt numbers. Only a full permutation
    of originals can decide the mapping. Otherwise require exact, reciprocal dimensions
    unique on both sides and consistent with all available visual evidence.
    """
    shown, actual, tags, visual = {}, {}, {}, {}
    for k, tag, img, _, _ in todo:
        tags[k] = tag
        wh = (getattr(img, "width", None), getattr(img, "height", None))
        if all(type(v) is int and v > 0 for v in wh):
            shown[k] = wh
        if k not in got:
            continue
        data, fact = got[k]
        dims = image_dims(data)
        if dims and min(dims) > 0:
            actual[k] = dims
        slot = getattr(img, "visual_index", None)
        if fact["source"] == "original" and type(slot) is int and 0 <= slot < 10:
            visual[k] = reply_order[slot] if slot < len(reply_order) else None

    order = {k: k for k in got}  # fetched key -> destination key, local to this reply
    uncertain = set()
    if 2 <= len(reply_order) == len(got) == len(todo) <= 10 and set(reply_order) == got.keys():
        if len(visual) == len(got) and set(visual.values()) == got.keys():
            order, rule = visual, "visual_match"
        else:
            rule = "reciprocal_dimensions"
            if len(shown) == len(actual) == len(got):
                slots, sizes = list(shown.values()), list(actual.values())
                unique = {wh: k for k, wh in shown.items() if slots.count(wh) == sizes.count(wh) == 1}
                for i, wh in shown.items():
                    j = unique.get(actual[i])
                    if j is None or i >= j or unique.get(wh) != i or actual[j] != wh:
                        continue
                    if all(got[k][1]["source"] == "original" for k in (i, j)):
                        order[i], order[j] = j, i
            if any(order[k] != dest for k, dest in visual.items()):
                # Partial evidence cannot justify a move, but it can veto a guessed swap.
                uncertain = {k for k, dest in order.items() if k != dest}
                for k, dest in visual.items():
                    if k != dest:
                        uncertain.update((k, dest))
                order = {k: k for k in got}
        if any(src != dest for src, dest in order.items()):
            # Never mutate the input of another move, including cycles longer than two.
            before = got.copy()
            sizes = actual.copy()
            for src, dest in order.items():
                if src != dest:
                    got[dest] = before[src]
                    actual[dest] = sizes.get(src)
                    got[dest][1].update(mapping=rule, from_reply_slot=reply_order.index(src) + 1)
            moved = ", ".join(tags[k] + (f" ({res_str(shown[k])})" if k in shown else "")
                              for k in sorted(order) if order[k] != k)
            reason = "visual matches" if rule == "visual_match" else "exact reciprocal dimensions"
            notes.append(f"{moved}: corrected swapped originals by {reason}")

    for k, tag, _, expect, _ in todo:
        if k not in got:
            continue
        dims, wh, fact = actual.get(k), shown.get(k), got[k][1]
        if wh and dims and dims != wh and fact["source"] == "original" and fact.get("mapping") != "visual_match":
            # Larger, proportional originals are normal for scaled previews.
            w, h = dims
            if w < wh[0] or h < wh[1] or abs(w * wh[1] - h * wh[0]) > max(w, h):
                uncertain.add(k)
        if k in uncertain:
            detail = ""
            if dims and wh:
                fact.update(original_size=res_str(dims), displayed_size=res_str(wh))
                detail = f" ({res_str(dims)} downloaded, {res_str(wh)} displayed)"
            fact["mapping"] = "uncertain"
            notes.append(f"{tag}: image assignment uncertain{detail}. Kept reply order. Check the assignment.")
        if expect and dims and dims != tuple(expect):
            notes.append(f"{tag}: got {res_str(dims)}, expected {res_str(expect)} "
                         "(Google may have changed its sizes)")


# ---- the smart rules (smartplan.py next to this file): the split into messages, the run's health,
# the 15 minute pause after a Google check, the measured speed per message size
SMART = {"mod": None, "tried": False, "said": False}


def smart_module():
    """smartplan.py from this file's folder (loaded like tabmode.py), or None when it cannot be
    loaded: every caller then falls back to the plain rules, so the tool never breaks over it."""
    mod = sys.modules.get("smartplan")
    if mod is not None and callable(getattr(mod, "plan_messages", None)):
        return mod
    if SMART["tried"]:
        return SMART["mod"]
    SMART["tried"] = True
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("smartplan", Path(__file__).resolve().parent / "smartplan.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["smartplan"] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop("smartplan", None)
            raise
        if not callable(getattr(mod, "plan_messages", None)):
            sys.modules.pop("smartplan", None)
            raise ImportError("smartplan.py has no plan_messages")
        SMART["mod"] = mod
    except Exception as e:
        SMART["mod"] = None
        log(f"note: smartplan.py could not be loaded ({type(e).__name__}: {e}); the plain rules are used")
    return SMART["mod"]


def smart_dir():
    """Where the smart rules keep their two small files (the robot pause, the speed table)."""
    return PRIVATE / "smart"


def smart_split(norm, batch_max, refs_batchable, tabs, spread):
    """The messages for these normalised items as smartplan.plan_messages cuts them (lists of item
    indexes, in send order), or None when the planner is missing, fails or breaks one of the hard
    rules (then the plain split is used). Checked here again: every item exactly once, one shape per
    message, no edit in a shared message, at most batch_max prompts and BATCH_MAX_REFS different
    pictures per message."""
    smart = smart_module()
    if smart is None:
        return None
    try:
        probe = [{"aspect": it["aspect"], "refs": list(it["refs"]),
                  "solo": bool(it["edit_of"]) or (bool(it["refs"]) and not refs_batchable)} for it in norm]
        kw = {"tabs": max(1, int(tabs)), "max_prompts": batch_max, "max_pictures": BATCH_MAX_REFS,
              "spread": bool(spread)}
        raw = None
        if os.environ.get("GEMWEB_SPREAD_REFS", "").strip() == "1":
            # the old rule: prompts with pictures are raised to the tab count like plain prompts. The
            # default packs them into as few messages as the caps allow (9 variants of one picture: one
            # message, one upload, one tab). A smartplan.py that does not know the keyword is asked
            # without it
            try:
                raw = smart.plan_messages(probe, spread_pictures=True, **kw)
            except TypeError:
                raw = None
        if raw is None:
            raw = smart.plan_messages(probe, **kw)
        plan = [sorted(int(i) for i in msg) for msg in raw]
        if sorted(i for msg in plan for i in msg) != list(range(len(norm))) or not all(plan):
            raise ValueError("not every prompt exactly once")
        for msg in plan:
            its = [norm[i] for i in msg]
            if len(msg) == 1:
                continue
            if len(msg) > batch_max or any(it["edit_of"] for it in its) \
                    or len({it["aspect"] for it in its}) > 1 or len({bool(it["refs"]) for it in its}) > 1 \
                    or (its[0]["refs"] and not refs_batchable) \
                    or len(dict.fromkeys(r for it in its for r in it["refs"])) > BATCH_MAX_REFS:
                raise ValueError(f"a message of {len(msg)} prompts breaks a rule")
        return plan
    except Exception as e:
        if not SMART["said"]:
            SMART["said"] = True
            log(f"note: the smart planner was not used ({type(e).__name__}: {e}); the plain split is used")
        return None


def robot_check_error(e):
    """Whether this error is Google's robot check in a worker tab (tab mode's code robot_check, or
    its text)."""
    seen = set()
    tm = sys.modules.get("tabmode")
    text = getattr(tm, "ROBOT_CHECK", None)
    while e is not None and id(e) not in seen:
        if getattr(e, "code", None) == "robot_check" or (text and isinstance(e, QueueStop) and str(e) == text):
            return True
        seen.add(id(e))
        e = e.__cause__ or e.__context__
    return False


def robot_pause_text(left):
    """What a run says when it starts inside the pause after a Google check."""
    mins = max(1, math.ceil(left / 60))
    return (f"gemweb is pausing after Google's robot check in a worker tab: {mins} minute(s) of the 15 are "
            "left. Nothing was sent. Only the owner can clear the check. Run again after the pause.")


def robot_pause_check():
    """No browser job may skip the shared cooldown after a check."""
    smart = smart_module()
    if smart is None:
        return
    try:
        left = float(smart.robot_pause_left(smart_dir()))
    except Exception:
        return
    if left > 0:
        raise QueueStop(robot_pause_text(left))


def note_robot_check():
    """Google showed its robot check: start the machine-wide 15 minute pause. Never raises."""
    smart = smart_module()
    if smart is None:
        return
    with contextlib.suppress(Exception):
        smart.note_robot_check(smart_dir())
        log("Google's robot check was seen: every gemweb run on this PC pauses for 15 minutes.")


# Only names from this list can become part of the shared status or popup.
RATE_SOURCES = {
    "navigation": "HTTP 429 while opening Gemini",
    "generation": "HTTP 429 on a generation request",
    "download": "HTTP 429 on an image download",
    "image_host": "HTTP 429 on the image host",
    "page": "HTTP 429 on a Gemini page request",
}


def tab_rate_limit(retry_after_s=None, *, usage=False, source=None):
    """Share a page's wait with subsequent commands. Never shorten a longer existing cooldown."""
    seconds = retry_after_s if type(retry_after_s) in (int, float) else 0
    if not 0 < seconds <= 366 * 86400:
        seconds = USAGE_LIMIT_WAIT if usage else 0
    usage_reason = "usage limit (Gemini said so in a text reply)"
    generic = "a browser rate-limit signal"
    why = RATE_SOURCES.get(source, generic) if isinstance(source, str) else generic
    if usage:
        why = usage_reason
    until = time.time() + seconds if seconds else None
    # Each remaining local copy can report the same hold, rounded up to whole
    # seconds. Do not reclassify a known event or increase its level per file.
    active = backoff_state()
    if active and not usage and (active.get("reason") in (why, usage_reason) or
            (active.get("reason") in RATE_SOURCES.values() and why == generic)):
        if not until or until <= active["until"]:
            return active
        why = active["reason"]
    return backoff_trip(why, until=until)


def browser_retry_wait(used):
    """Give explicit transient errors progressively more time. Honor a longer configured delay."""
    # The zero-wait setting is used by offline tests. The machine-wide send gate remains independent.
    configured = hiccup_waits()
    if not any(configured):
        return 0.0
    return max(min(60.0, 4.0 * 2 ** max(0, used - 1)), configured[min(max(0, used - 1), len(configured) - 1)])


def health_pause_cap():
    """The longest pause Health may ask for (GEMWEB_HEALTH_PAUSE_MAX seconds), or None for no cap."""
    raw = os.environ.get(HEALTH_PAUSE_ENV)
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) and val >= 0 else None


def error_resends(raw=None):
    """Extra generation attempts after explicit errors, including Redo and split messages (browser
    mode). GEMWEB_ERROR_RESEND when it is a whole number (0 to 5, above 5 counts as 5, 0 is off),
    else ERROR_RESENDS. Read at every call, so a test or a caller can change it at any time."""
    raw = os.environ.get(ERROR_RESEND_ENV) if raw is None else raw
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return ERROR_RESENDS
    return max(0, min(ERROR_RESENDS_MAX, val))


TIMING_VALUE_MAX = 300   # characters of one timing value in the run log (as JSON)
REDO_DBG_MAX = 2000      # characters of redo_dbg in the run log: the evidence for the open Redo question


def brief_value(value, limit):
    """A list or dict of the page's facts, made to fit `limit` characters of JSON by shortening its
    long lists and texts (a shortened list ends with "(+N more)"), never by cutting the JSON text:
    what is stored always reads as JSON, and the short facts (numbers, flags) all stay. A value
    that still does not fit is replaced by a short text that says how long it was."""
    def size(v):
        try:
            return len(json.dumps(v, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            return limit + 1

    def cut(v, items, chars, depth=0):
        if isinstance(v, str):
            return v if len(v) <= chars else v[:chars] + "..."
        if isinstance(v, (list, tuple)):
            kept = [cut(x, items, chars, depth + 1) for x in v[:items]] if depth < 6 else []
            return kept + ([f"(+{len(v) - len(kept)} more)"] if len(v) > len(kept) else [])
        if isinstance(v, dict):
            return {str(k)[:60]: cut(x, items, chars, depth + 1) for k, x in list(v.items())[:60]} if depth < 6 else {}
        if v is None or isinstance(v, (bool, int, float)):
            return v
        return str(v)[:chars]

    if size(value) <= limit:
        return value
    for items, chars in ((20, 120), (12, 80), (8, 60), (5, 40), (3, 30), (1, 20), (0, 12)):
        small = cut(value, items, chars)
        if size(small) <= limit:
            return small
    return f"(left out: {size(value)} characters)"


def timing_brief(timing):
    """The page's facts about one message for the run log: the page steps, reply_ms, redos,
    redo_dbg, redo_found_ms, reply_kind and the like. Small values as they are. A long list or
    dict is shortened inside (its long lists first), so the stored value is never a cut JSON text;
    redo_dbg gets far more room than the rest (its last keys are the ones that decide)."""
    out = {}
    if not isinstance(timing, dict):
        return out
    for key, value in timing.items():
        if len(out) >= 40 or not isinstance(key, str):
            break
        if value is None or isinstance(value, (bool, int, float)):
            out[key] = value
        elif isinstance(value, str):
            out[key] = value[:REDO_DBG_MAX if key == "redo_dbg" else TIMING_VALUE_MAX]
        else:
            out[key] = brief_value(value, REDO_DBG_MAX if key == "redo_dbg" else TIMING_VALUE_MAX)
    return out


async def tab_status(argv):
    """`tab-status`: connect to the tab bridge, ping, say which extension answers."""
    tm = tab_module()
    bridge = tm.BridgeClient(sys.modules[__name__])
    try:
        await bridge.connect()
        pong = await asyncio.wait_for(bridge.ping(), 30)
        info = bridge.info
        print(f"tab bridge: connected (extension {info.get('ext_version', '?')}, up to "
              f"{info.get('tabs_max', '?')} tabs)")
        answered = pong.get("ext") is True
        print("extension answered: " + ("yes" if answered else "no (it has not answered its helper for 45 s; "
              'press Reload on "gemweb sign-in feed" in brave://extensions)'))
        return 0 if answered else 1
    except QueueStop as e:
        print(f"tab bridge: {e}")
        return 1
    except Exception as e:
        print(f"tab bridge: {classify(e)[1]}")
        return 1
    finally:
        await bridge.close()


TAB_PROBE_OPEN = ("tools", "aspect", "temp", "image", "redo")  # what tab-probe --open takes
TAB_PROBE_REDO_FROM = (1, 5)  # the extension version whose bridge.js passes "redo" on to the page


def tab_probe_knows_redo(info):
    """Whether the connected extension passes --open redo on (version 1.5 and later). An unknown
    or odd version counts as the old one: "temp" is asked, which the page driver also takes."""
    try:
        parts = tuple(int(p) for p in str((info or {}).get("ext_version") or "").split(".")[:2])
    except (TypeError, ValueError, AttributeError):
        return False
    return len(parts) == 2 and parts >= TAB_PROBE_REDO_FROM


async def tab_probe(argv):
    """`tab-probe [--open tools|aspect|temp|image|redo] [-o file.json]`: the structure report of the
    Gemini page (tags, labels, test ids, short texts; no page text over 40 characters, nothing of the
    sign-in), so unknown controls can be found after one live run. Nothing is typed or sent.
    --open redo is the look at the Redo control of the newest reply: Redo is pressed once, its menu
    is reported and closed again, Try again is never pressed (a chat without a reply: nothing is
    pressed). --open temp gives that same look when the chat has replies. An extension from before
    "redo" (not reloaded yet) is asked with "temp" instead, and a line says so."""
    import argparse
    p = argparse.ArgumentParser(prog="gemweb tab-probe")
    p.add_argument("--open", choices=list(TAB_PROBE_OPEN), default=None,
                   help="also open that menu and report it (it is closed again). redo: press Redo of the "
                        "newest reply once and report its menu (Try again is never pressed); temp does the "
                        "same on a chat that has replies")
    p.add_argument("-o", "--out", default=None, help="save the JSON here instead of printing it")
    a = p.parse_args(list(argv))
    tm = tab_module()
    bridge = tm.BridgeClient(sys.modules[__name__])
    try:
        await bridge.connect()
        ask = a.open
        if ask == "redo" and not tab_probe_knows_redo(bridge.info):
            ask = "temp"  # the loaded bridge.js drops "redo"; the page driver gives the same look for "temp"
            log('tab-probe: the loaded extension is from before "--open redo" (reload it in brave://extensions '
                'to get it); asked with "temp" instead, which gives the same Redo look on a chat with replies')
        probe = await asyncio.wait_for(bridge.probe(tm.account_index(), None, ask), 180)
    except QueueStop as e:
        log(f"FAILED: {e}")
        return 1
    except Exception as e:
        log(f"FAILED: {classify(e)[1]}")
        return 1
    finally:
        await bridge.close()
    text = json.dumps(probe, indent=2, ensure_ascii=False)
    if a.out:
        path = Path(a.out).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(atomic_write, path, text)  # file work stays off the event loop
        print(path)
    else:
        try:
            print(text)
        except UnicodeEncodeError:
            print(json.dumps(probe, indent=2))
    return 0


# ---------------------------------------------------------------- the queue

async def run_queue(pool, jobs, parallel, out_dir, model, temporary, image_type, files=None,
                    thinking=False, image_tool=None, direct=False, verify=False, echo=True,
                    size="native", progress=None, on_job=None, items=None, batch_max=1, records=True):
    """Run every job (one job = one image prompt), at most `parallel` (<= 4) messages at a time.
    Transient failures retry, a failed job does not stop the others, and account-level failures
    stop the jobs not yet started. `pool` is a Pool, or a single client (shared).
    Returns (saved paths, failures, notes).

    Word-for-word runs (`direct`) send every message as the no-think template with numbered lines;
    with `batch_max` > 1 up to that many jobs of the same aspect share one message (adaptive: a
    refused or short reply splits the rest 10 -> 5 -> 2 -> 1 and the run keeps the size that
    worked). `items` (same order as jobs, optional): per job {refs, edit_of, aspect, size}; an
    edit continues the recorded temporary chat under its chat lock, or starts a new chat with the
    image attached and says why; either way it attaches the image first (its refs after it) and
    sends the edit template. A hiccup reply is retried in the same chat ("retry", then the full
    prompt, neither attaching again), then in a new chat; a refusal never, and neither a dropped
    prompt (fast_drop: an error apology within FAST_DROP_SECS of the generate request, no thoughts;
    it gets one normal retry, a second drop fails it, a batched message is split instead; http mode
    only: in tab mode the page redoes an error reply itself). Each retry after a text-only
    reply waits first (HICCUP_WAITS / GEMWEB_RETRY_WAITS), holding no run slot, connection or account
    slot meanwhile. Every saved image gets a chat record.
    Tab mode with the smart rules (smartplan.py; without it the plain rules above stay): the first
    split of the run is the planner's (balanced per shape, shared pictures together, at most 10
    different pictures per message, the shapes take turns); every message that ends is told to the
    run's Health (one that went out and got no reply at all counts like an error reply), which
    allows fewer tabs and asks for a pause after error replies in a row and stops the run when
    Google's image step is not drawing, a usage limit is reached or the page takes no message; the
    pause and the tab count are asked before every send (a second send of a message takes its place
    in the run anew), and a stop withdraws a message that still waits in the bridge for a free tab;
    a definite transient reply can use the remaining attempt budget through Redo, a smaller
    batch or a full prompt. The default is three attempts total per prompt, across all splits.
    A refusal, quota notice, ordinary text, or unknown delivery never triggers a replay. A check
    starts the machine-wide 15 minute pause; each job's run log line gets its messages (tab, the
    page's timing facts, notes) and each finished message goes into the speed table.
    `progress(ended, total, failed)` is called each time a job ends, saved or not; `on_job(info)`
    too, with what that job left: its number, its saved files or its error, and the counts."""
    if not hasattr(pool, "acquire"):
        pool = SharedPool(pool)
    folder = Path(out_dir).expanduser()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise LocalError(f"cannot use the output folder {folder}: {e}") from e
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    gate = asyncio.Semaphore(max(1, min(parallel, MAX_PARALLEL)))
    saved, failed, notes, job_files = [], [], [], {}
    stop, halted, said = {"reason": None}, object(), set()
    is_gif = bool(image_tool and image_tool.get("format") == "gif")
    if is_tab(pool) and size != "native":
        # the page hands over the picture as Google made it; a smaller copy would need gemweb's own
        # request, which is refused for a tab picture: one honest note instead of a refused request
        notes.append(f"tab mode saves the full-size original: the smaller {size} copy is not available "
                     "here (-s and the smaller -r sizes need --via http)")
        size = "native"
    # tab mode: the page's own full-size copy (download()'s last step) beats Google's 2048 px downscale
    suffixes = [SIZES[size]] + ((["=s0"] if is_tab(pool) else ["=s0", "=s2048-rj"]) if size == "native" else [])
    run_aspect = (image_tool or {}).get("aspect")
    total = len(jobs)
    book = ChatRecords(RECORDS_DIR)
    who = session_who(getattr(pool, "started_psid", None))
    account = str(os.environ.get("GEMINI_ACCOUNT_INDEX", "0"))
    model_key = None if model is None else str(getattr(model, "model_name", model))
    sticky = StickyChats()
    batching = bool(direct and image_tool is not None and not is_gif and not verify)
    first_size = max(1, int(batch_max or 1)) if batching else 1
    tabs_n = max(1, min(parallel, MAX_PARALLEL))
    # tab mode: the smart rules (smartplan.py). The planner cuts the first messages of the run, Health
    # watches every message that ends, the speed table gets every measured message. None: plain rules
    smart = smart_module() if is_tab(pool) else None
    # one tab is balanced too: when the caps force more than one
    # message, 12 prompts on one tab are 6 and 6, not 10 and 2. GEMWEB_TAB_SPREAD=0 fills them (10, 2)
    spread = is_tab(pool) and os.environ.get("GEMWEB_TAB_SPREAD", "1").strip() != "0"
    # group_jobs handles plain spreading and picture packing even if the planner is unavailable.
    health = None
    if smart is not None:
        with contextlib.suppress(Exception):
            health = smart.Health(tabs=tabs_n)
    # n: messages that hold a place in the run right now, out: those that are being sent or answered
    # right now (what Health's tabs_allowed is compared with, at the gate and again before every send)
    flight = {"n": 0, "out": 0}
    # page fetches at the same time, per tab: a tab whose page hands nothing over holds up only its own
    # pictures, and the pictures of another tab's reply start at once (its lease never sits idle)
    fetch_gates = {}
    file_source = {}  # saved path -> what was saved there: {"source": "original" | "copy", "why": ...} (run log)
    # batch: the working batch size; reload: the run's one page reload after Google refused the saved
    # session (a future the other jobs wait on); refused: the tokens Google refused in this run;
    # text_fails: messages in a row that ended with text and no image (the run's circuit breaker)
    state = {"batch": first_size, "reload": None, "refused": set(), "text_fails": 0}
    split = {}  # job -> the size its message is cut to when it is sent again (the run's size stays)
    chat_started, newest_turn = {}, {}  # cid -> when this run started it / shas of its newest turn
    psid = getattr(pool, "started_psid", None)
    raw_items = list(items) if items is not None else [None] * total
    if len(raw_items) != total:
        raise ValueError("items must give one entry per job")

    # ---- every job, checked and normalised once (the message text needs the normalised prompt)
    norm, bad = [None] * total, {}
    first_spelling = {}  # the planner's key of a picture -> the first spelling of its path in this run

    def one_spelling(ref):
        """The run's one spelling of this picture's path. Tab mode with the planner: two spellings
        of one file (letter case, slashes, "./", "x/..") are one picture, as the planner counts
        them, so it goes up once per message and the plan's picture count is the real one. The
        first spelling seen stays. No planner (or the old route): the path as it was given."""
        if smart is None:
            return ref
        try:
            return first_spelling.setdefault(smart.ref_key(ref), ref)
        except Exception:
            return ref

    for k, prompt in enumerate(jobs):
        it = dict(raw_items[k]) if isinstance(raw_items[k], dict) else {}
        refs = [one_spelling(r) for r in
                list(files or []) + [str(Path(r).expanduser()) for r in (it.get("refs") or [])]]
        asp = it.get("aspect") or run_aspect
        edit_of = os.path.expanduser(it["edit_of"]) if it.get("edit_of") else None
        probe = {"prompt": prompt, "refs": list(dict.fromkeys(refs)), "edit_of": edit_of,
                 "aspect": asp if asp in BATCH_NATIVE else None, "size": it.get("size")}
        try:
            n_it = batch_normalize_item(probe)
        except Exception as e:  # a blank prompt or an odd size: the prompt goes out as it is
            n_it = {"prompt": prompt, "refs": probe["refs"], "edit_of": probe["edit_of"], "aspect": None,
                    "size": None, "size_text": None, "download_size": None,
                    "notices": [f"could not shape the prompt line ({e})"] if str(prompt).strip() else []}
        n_it["aspect"] = asp or n_it["aspect"]  # what the Images tool gets: given, else implied by the size
        if not direct:
            n_it["notices"] = []
            if it.get("size"):  # the size goes into the word-for-word line only: say it was not asked for
                notes.append(f"job {k + 1}: size {it['size']} was not sent: with --rewrite (direct=false) the "
                             "prompt goes as it is and Gemini picks the size; leave word-for-word mode on for a size")
        norm[k] = n_it
        if direct:
            for notice in n_it["notices"]:
                notes.append(f"job {k + 1}: {notice}")

    # ---- edits: who continues which chat is decided here, in job order (first one wins)
    edit_plan, taken = {}, set()
    for k, it in enumerate(norm):
        if it is None or not it["edit_of"]:
            continue
        others = len(edit_attachments(str(Path(it["edit_of"]).expanduser()), it["refs"])) - 1
        if others + 1 > BATCH_MAX_REFS:  # the image being edited goes up too: it counts
            bad[k] = (f"an edit carries at most {BATCH_MAX_REFS} attachments, the image being edited plus "
                      f"{BATCH_MAX_REFS - 1} reference pictures; got {others} reference pictures")
            continue
        try:
            rec, why = lookup_for_edit(it["edit_of"], account, who, model_key, store=book, taken=taken)
        except ValueError as e:
            bad[k] = str(e)
            continue
        if is_tab(pool):  # no recorded chat is reopened in a tab: the tab's own chat, the image attached
            rec, why = None, "tab"
        if why is None:
            taken.add(rec["cid"])
        edit_plan[k] = (rec, why)

    # Count each shared file once in every message that needs it. Also enforce the byte cap:
    # ten valid 7 MiB pictures fit the website count, but not one bridge transfer.
    file_sizes = {}
    if smart is not None and hasattr(smart, "split_by_bytes"):
        for it in norm:
            for ref in it["refs"]:
                if ref not in file_sizes:
                    try:
                        file_sizes[ref] = Path(ref).expanduser().stat().st_size
                    except (OSError, ValueError):
                        file_sizes[ref] = 0  # tabmode validates each actual file before upload

    def make_groups(ks, size, first=False):
        """Messages for these jobs (0-based indexes): batches of one aspect when batching. `first`:
        the run's first split, which tab mode's planner cuts for the run's tabs (balanced sizes per
        shape, shared pictures together, send order); pieces sent again later are cut plainly."""
        ks = [k for k in ks if k not in bad]
        if not ks:
            return []
        if batching and size > 1:
            out = []
            # (tab mode without the planner: group_jobs falls back to its plain even split by itself)
            plan = {"tabs": tabs_n, "spread": spread} if first and is_tab(pool) else {}
            groups = group_jobs([norm[k] for k in ks], batch_max=size, **plan)
            for g in groups:
                pieces = [g["indexes"]]
                if file_sizes and g["kind"] == "refs" and len(g["indexes"]) > 1:
                    pieces = smart.split_by_bytes([g], file_sizes, tab_module().JOB_MAX_BYTES)
                for indexes in pieces:
                    out.append({"ks": [ks[i] for i in indexes], "kind": g["kind"], "aspect": g["aspect"]})
            return out
        return [{"ks": [k], "kind": "edit" if norm[k]["edit_of"] else ("refs" if norm[k]["refs"] else "batch"),
                 "aspect": norm[k]["aspect"]} for k in ks]

    jstate = {k: {"tries": 0, "draws": 0, "t0": None, "entry": {"job": k + 1}} for k in range(total)}
    draw_budget = 1 + error_resends()  # follows each job through split messages, page Redos included

    def draws_used(ks):
        return max((jstate[k]["draws"] for k in ks), default=0)

    ended = []

    def emit(path):
        """Report a saved file. The job is done by now: whatever stdout does cannot change that."""
        saved.append(str(path))
        if not echo:
            return
        try:
            try:
                print(path, flush=True)
            except UnicodeEncodeError:  # stdout's code page cannot spell the path: send it as UTF-8
                sys.stdout.buffer.write((str(path) + os.linesep).encode("utf-8", "backslashreplace"))
                sys.stdout.buffer.flush()
        except Exception as e:
            if "stdout" not in said:  # once, not for every file
                said.add("stdout")
                log(f"could not print the saved paths ({type(e).__name__}: {e}); the files are saved")

    def verdict(e):
        try:
            return classify(e)
        except Exception:  # an error that cannot even be put into words
            return "fail", type(e).__name__

    def job_tag(k):
        return f"job {k + 1}/{total}"

    async def end_job(k):
        """A job ended (saved, failed or skipped): its run log line, then the listeners."""
        st = jstate[k]
        entry = st["entry"]
        if "ok" in entry:
            entry.update(tries=st["tries"], secs=round(time.monotonic() - (st["t0"] or time.monotonic()), 1),
                         at=dt.datetime.now().isoformat(timespec="seconds"))
            if st.get("resends"):  # tab mode: how often this prompt was sent again after an error reply
                entry["resends"] = st["resends"]
            with contextlib.suppress(Exception):
                await asyncio.to_thread(run_log, entry)  # it can wait on its lock: not on the event loop
        ended.append(k + 1)
        if on_job is not None:
            with contextlib.suppress(Exception):  # a broken listener must never break a job
                on_job({"job": k + 1, "prompt": jobs[k], "files": list(job_files.get(k + 1, [])),
                        "error": next((err for i, _, err in failed if i == k + 1), None),
                        "done": len(ended), "total": total, "failed": len(failed)})
        if progress is not None:
            with contextlib.suppress(Exception):
                progress(len(ended), total, len(failed))

    def message_for(g, its, edit_refs=None):
        """The text one message sends: the no-think template with numbered lines (word for word),
        or the prompt as it is (--rewrite: Gemini may expand it; one job per message). An edit
        (edit_refs = how many reference pictures follow the attached image; None: not an edit) gets
        the edit template, in its own chat or in a new one; with --rewrite its raw instruction plus a
        short hint that names the attached image."""
        if not direct:
            text = jobs[g["ks"][0]]
            return text + edit_hint(edit_refs) if edit_refs is not None else text
        if edit_refs is not None:
            return build_edit_message(its[0], edit_refs)
        return build_batch_message(its)

    async def fetch_one(client, tag, img, local, expect, temp=None):
        """The bytes of one generated image: the original (=d-I, then c8o8Fe) or a copy, with notes.
        `temp`: whether the chat it came from is temporary (an edit may continue a saved chat)."""
        data = used = why = None
        if size == "native":  # =d-I, then c8o8Fe; the reason is said, never saved silently as a re-encode
            data, why = await fetch_native(client, img, temporary if temp is None else temp)
            used = "original" if data is not None else None
        if data is None:
            data, used = await download(client, img.url, suffixes)
        small = size == "native" and used == "=s2048-rj"  # the last resort of a native request
        # said after the download, so the note names the copy that was really saved
        if used == PAGE_COPY:
            local.append(f"{tag}: saved from the page copy" + (f" ({why})" if why else ""))
        elif used != "original" and why is not None:
            copy = "Google's 2048px copy" if used == "=s2048-rj" else f"the {used} copy"
            local.append(f"{tag}: full-quality original unavailable ({why}); saved {copy}")
        elif small:
            local.append(f"{tag}: original unavailable, saved Google's 2048px copy")
        if expect and not small and not is_tab(client):  # browser sizes are checked in final reply order
            got_wh = image_dims(data)
            if got_wh and tuple(got_wh) != tuple(expect):
                local.append(f"{tag}: got {res_str(got_wh)}, expected {res_str(expect)} "
                             "(Google may have changed its sizes)")
        fact = None
        if is_tab(client) and data is not None:
            # Keep provenance with the actual bytes through any correction of the reply slots.
            fact = {"source": "original" if used == "original" else "copy"}
            if used != "original":
                fact["why"] = str(why or ("the page copy" if used == PAGE_COPY else f"the {used} copy"))[:200]
        return data, fact

    def expect_for(it, aspect):
        if it is not None and it.get("size_text") and it.get("size"):
            return None  # a size asked as text: the table does not say what comes back
        return RESOLUTIONS.get(aspect, {}).get(size) if aspect else None

    async def fetch(client, tag, out, cid, local, expect, temp=None, blobs=None):
        """The network part after a one-job generation: the bytes of every image (or GIF) it made,
        appended to `blobs` as each one arrives (so a stop part way keeps what was fetched)."""
        images = [i for i in (out.images or []) if isinstance(i, image_type)]
        blobs = [] if blobs is None else blobs
        if not images and is_gif:
            if classify_reply(out.text, 0) == "refusal":  # no GIF is coming: never poll for minutes
                raise no_image(out.text)
            urls = await fetch_gifs(client, cid, strict=True) if cid else []
            if not urls:
                reply = (out.text or "").strip().replace("\n", " ")[:200]
                raise DownloadError("Gemini did not deliver the GIF in time (it may still appear in the chat)"
                                    + (f". Reply: {reply}" if reply else ""))
            for url in urls:
                blobs.append(((await download(client, url, ["=d", ""], want_gif=True))[0], None))
        elif not images:
            raise no_image(out.text)
        got, lost = {}, []

        def image_failed(i, e):  # this image only: the others of the reply were paid for too and are kept
            lost.append((i, e))
        try:
            await fetch_some(client, [(i, tag, img, expect, temp) for i, img in enumerate(images)], local, got,
                             image_failed)
        finally:  # also after a stop or the time limit: what was fetched by then is kept
            blobs.extend(got[i] for i in sorted(got))
        if lost and not got:
            raise lost[0][1]  # no image of the reply could be downloaded: the job fails with the first reason
        for i, e in sorted(lost, key=lambda pair: pair[0]):
            local.append(f"{tag}: image {i + 1} of {len(images)} could not be downloaded ({e}); "
                         f"the other {len(got)} image(s) of the reply are saved")
        return blobs

    async def fetch_some(client, todo, local, got, on_fail=None, *, reply_order=()):
        """The bytes of several images of one reply. `todo`: [(key, tag, image, expect, temp)] in
        image order; `got[key]` gets its (bytes, source facts). Tab mode asks the page for up
        to FETCH_PARALLEL pictures of one tab at the same time (every page fetch is a bridge request
        of its own, answered by its id), so the tab is free for its next message sooner, and a tab
        whose page hands nothing over never holds up the pictures of another tab; the old route
        fetches one after another, as before. The notes of each image go to `local` in image
        order. `on_fail(key, error)` takes a DownloadError of one image (the others go on); without
        it the first error is raised after every fetch ended. A stop (backoff) is raised first."""
        async def one_image(key, tag, img, expect, temp, said_here):
            try:
                got[key] = await fetch_one(client, tag, img, said_here, expect, temp)
            except QueueStop:
                raise
            except DownloadError as e:
                if on_fail is None or cause_of(e, QueueStop) is not None:
                    raise
                on_fail(key, e)

        if not is_tab(client) or not todo:
            for entry in todo:
                await one_image(*entry, local)
            return
        side = [[] for _ in todo]
        tab_of = getattr(client, "lent", None) or client  # the tab whose page is asked (a retry's own tab)
        tab_gate = fetch_gates.setdefault(id(tab_of), asyncio.Semaphore(FETCH_PARALLEL))

        async def held(pos, entry):
            async with tab_gate:
                await one_image(*entry, side[pos])
        try:
            ends = await asyncio.gather(*(held(pos, entry) for pos, entry in enumerate(todo)),
                                        return_exceptions=True)
        finally:
            for part in side:
                local.extend(part)
            reconcile_page_images(todo, got, local, reply_order=reply_order)
        errors = [r for r in ends if isinstance(r, BaseException)]
        for err in errors:
            if isinstance(err, QueueStop) or cause_of(err, QueueStop) is not None:
                raise err
        if errors:
            raise errors[0]

    async def save_blobs(k, blobs, local):
        """Store one job's images. Returns [(path, sha256)]; raises LocalError when none could be written."""
        prompt, idx = jobs[k], k + 1
        stem = f"{re.sub(r'[^a-z0-9]+', '_', prompt.lower()).strip('_')[:40] or 'image'}_{stamp}_j{idx}"
        pairs, why = [], None
        for n, (data, fact) in enumerate(blobs, 1):
            try:  # file writes can wait on a scanner or a slow disk: run them off the event loop
                path = await asyncio.to_thread(store, folder, f"{stem}_{n}", data)
                pairs.append((path, hashlib.sha256(data).hexdigest()))
                if fact is not None:
                    file_source[str(path)] = fact
            except Exception as e:
                why = f"{type(e).__name__}: {e}"
                local.append(f"{job_tag(k)}: image {n} of {len(blobs)} could not be saved ({why})")
        if not pairs:  # a full disk or a missing folder: generating again would not help
            raise LocalError(f"could not write to {folder} ({why})")
        return pairs

    def write_records(g, its, ordered, ids, turn):
        """One chat record per saved image (sync file work: run it in a thread). `ordered`:
        [(k, path, sha)] in reply order. Never raises."""
        try:
            cid, rid, rcid = ids
            if isinstance(cid, str) and cid.startswith("tab-"):
                return  # tab mode: the ids are made up here, there is no chat to continue later
            src = turn.get("edit")
            pairs = [(p, s) for _, p, s in ordered]
            if src is not None and turn.get("continued"):
                record_chain(book, src, pairs, rid=rid, rcid=rcid, cid=cid or src["cid"],
                             prompt=its[0]["prompt"], model=model_key)
                return
            if not cid:
                return
            started = chat_started.setdefault(cid, time.time())
            wc = turn.get("sticky")  # a worker chat's turns so far, plus this message's sends into it
            n_turn = (wc.turns if wc is not None else 0) + max(1, turn.get("chat_sends") or 1)
            prompt = its[0]["prompt"] if len(g["ks"]) == 1 else None
            written = book.record_reply(cid, rid, rcid, pairs, temporary=turn["temporary"], model=model_key,
                                        account=account, who=who, prompt=prompt, turn=n_turn,
                                        parent=turn.get("parent"), chat_started=started)
            if len(g["ks"]) > 1 and not turn.get("guessed"):  # a short reply's guessed order names no prompt
                prompts = {s: norm[k]["prompt"] for k, _, s in ordered}
                for rec in written:
                    book.update(rec["sha256"], prompt=prompts.get(rec["sha256"]))
            new = [r["sha256"] for r in written]
            for old in newest_turn.get(cid, []):  # the chat moved on: edits of the older turn start anew
                book.update(old, next=new)  # a continued chat's lock is held here (hold_sticky)
            if new:
                newest_turn[cid] = new
        except Exception as e:
            log(f"could not write the chat records ({type(e).__name__}); the images are saved")

    def cut_of(e):
        """What stopped the downloads part way, or None for an error that must end the message:
        a backoff (QueueStop, also wrapped) or the save timeout. The images fetched by then are
        kept (they cost credits, and their links do not last)."""
        stop_e = e if isinstance(e, QueueStop) else cause_of(e, QueueStop)
        if stop_e is not None:
            return stop_e
        if isinstance(e, DownloadError) and str(e) == "saving the result timed out":
            return e
        return None

    async def finish(client, g, its, tag, out, ids, local, turn):
        """After a generation: fetch (bounded), store, record, read the prompt back if asked.
        Returns ({job: [path, ...]}, [jobs with no image in the reply], {job: error}, cut). `cut` is
        None, or (error, [jobs]) when a backoff or the timeout stopped the downloads part way: the
        images fetched by then are saved and recorded first, and only those jobs fail with it."""
        ks, n = g["ks"], len(g["ks"])
        aspect = g["aspect"]
        limit = min((GIF_WAIT + 180) if is_gif else SAVE_TIMEOUT + 60 * (n - 1), JOB_TIMEOUT)
        by_job, missing, job_fail, ordered, cut = {}, [], {}, [], None
        if n == 1:
            k = ks[0]
            blobs = []
            try:
                try:
                    await asyncio.wait_for(fetch(client, tag, out, ids[0], local, expect_for(its[0], aspect),
                                                 turn["temporary"], blobs), limit)
                except asyncio.TimeoutError:
                    if getattr(pool, "users", 1) <= 1:  # never under another job that shares this client
                        await close_quietly(client)  # next use starts a fresh session
                    raise DownloadError("saving the result timed out") from None
            except (QueueStop, DownloadError) as e:
                stop_e = cut_of(e)
                if stop_e is None or not blobs:
                    raise
                cut = (stop_e, [])  # this job keeps what it has; the stop still holds the queue
                local.append(f"{tag}: saved {len(blobs)} image(s); the rest could not be downloaded ({stop_e})")
            pairs = await save_blobs(k, blobs, local)
            by_job[k] = [p for p, _ in pairs]
            ordered = [(k, p, s) for p, s in pairs]
        else:
            images = [i for i in (out.images or []) if isinstance(i, image_type)]
            if not images:
                raise no_image(out.text)
            mapped = map_reply_images(images, n)
            if len(images) > n:
                local.append(f"{tag}: the reply had {len(images)} images for {n} prompts; the extra "
                             f"{len(images) - n} were not saved")
            missing = [ks[i] for i in missing_indexes(mapped, n)]
            if missing and sorted(mapped) == list(range(len(mapped))):
                # a short reply that does not say which items it left out: the files follow reply order
                turn["guessed"] = True
                local.append(f"{tag}: the reply had {len(mapped)} image(s) for {n} prompts and does not say "
                             f"which prompt each one is for; they are named in reply order (check them), and "
                             f"the {len(missing)} prompt(s) after them are sent again")
            got = {}

            async def fetch_all():
                def image_failed(i, e):  # this image only: the others of the message are fine
                    job_fail[ks[i]] = str(e)
                # A visual index is relative to the received reply, before any explicit slot
                # labels changed the ordering in map_reply_images.
                order = ()
                if is_tab(client) and len(images) == len(mapped) == n:
                    by_image = {id(img): i for i, img in mapped.items()}
                    order = tuple(by_image[id(img)] for img in images)
                await fetch_some(client, [(i, job_tag(ks[i]), img, expect_for(its[i], aspect), turn["temporary"])
                                          for i, img in sorted(mapped.items())], local, got, image_failed,
                                 reply_order=order)
            try:
                try:
                    await asyncio.wait_for(fetch_all(), limit)
                except asyncio.TimeoutError:
                    if getattr(pool, "users", 1) <= 1:
                        await close_quietly(client)
                    raise DownloadError("saving the result timed out") from None
            except (QueueStop, DownloadError) as e:
                stop_e = cut_of(e)
                if stop_e is None:
                    raise
                left = [ks[i] for i in sorted(mapped) if i not in got and ks[i] not in job_fail]
                cut = (stop_e, left)
                if got:
                    local.append(f"{tag}: saved the {len(got)} image(s) downloaded before the stop; "
                                 f"{len(left)} could not be downloaded ({stop_e})")
                elif not job_fail:
                    raise  # nothing was fetched: the message fails as one
            for i in sorted(got):
                k = ks[i]
                try:
                    pairs = await save_blobs(k, [got[i]], local)
                except LocalError as e:
                    job_fail[k] = str(e)
                    continue
                by_job[k] = [p for p, _ in pairs]
                ordered += [(k, p, s) for p, s in pairs]
        if ordered:
            await asyncio.to_thread(write_records, g, its, ordered, ids, turn)
        if verify and cut is None and ids[0] and n == 1 and by_job.get(ks[0]):
            paths = by_job[ks[0]]
            got = None
            try:
                got = await asyncio.wait_for(rendered_prompt(client, ids[0]), min(60, JOB_TIMEOUT))
            except Exception as e:
                local.append(f"{tag}: could not read back the rendered prompt ({type(e).__name__})")
            if got is not None:
                mine = its[0]["prompt"] if direct else jobs[ks[0]]
                score = similarity(mine, got)
                side = paths[0].with_name(paths[0].name + ".prompt.txt")
                try:
                    await asyncio.to_thread(atomic_write, side, got)
                    local.append(f"{tag}: rendered prompt {score:.0%} identical to yours ({side.name})")
                except Exception as e:  # the image is saved: a missing side file is only a note
                    local.append(f"{tag}: rendered prompt {score:.0%} identical to yours; could not write "
                                 f"{side.name} ({type(e).__name__}: {e})")
                log(local[-1])
        return by_job, missing, job_fail, cut

    async def adopt_reload(client):
        """Before a send: while the run's page reload runs, wait for it; then a connection that still
        holds a refused token takes the session the reload saved (no request)."""
        fut = state["reload"]
        if fut is None or not stateful(client):
            return
        try:
            await asyncio.shield(fut)
        except Exception:
            return  # the reload failed: its job has stopped the queue
        if getattr(client, "access_token", None) in state["refused"]:
            await reload_session(client, psid)

    async def run_reload(client):
        """The run's one page reload after Google refused the saved session. The first job to see the
        refusal loads the page; every later one waits for that and takes the session it saved (no
        request), so a signed-out account costs one page load per run, not one per job. True: send
        again; False: this connection already holds the reloaded session and Google refused that too."""
        token = getattr(client, "access_token", None)
        fut = state["reload"]
        if fut is None:
            if token:
                state["refused"].add(token)
            fut = state["reload"] = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.cancelled() or f.exception())  # always looked at
            try:
                await reload_session(client, psid)
            except Exception as e:
                fut.set_exception(e)
                raise
            except BaseException:
                fut.cancel()
                raise
            fut.set_result(getattr(client, "access_token", None))
            return True
        try:
            new = await asyncio.shield(fut)  # raises what the run's reload raised
        except asyncio.CancelledError:
            if fut.cancelled():
                raise QueueStop("the session reload was cut short") from None
            raise
        if token is not None and token == new:
            return False
        if token:
            state["refused"].add(token)
        await reload_session(client, psid)  # the session the reload saved: no request
        return True

    async def produce(client, g, its, turn, tag):
        """One message and everything after it. Returns (by_job, notes, missing, job errors, ids, cut),
        or `halted` when the queue stopped before the request went out."""
        kw = thinking_kw(thinking)
        if image_tool is not None:  # the website's Images tool (aspect / format), per message
            kw["image_tool"] = image_tool if image_tool.get("aspect") == g["aspect"] else \
                dict(image_tool, aspect=g["aspect"])
        if turn["chat"] is not None:
            kw["chat"] = turn["chat"]
        if is_tab(client):
            kw["expect"] = len(g["ks"])  # the tab waits for that many images
            kw["redo_max"] = max(0, min(2, draw_budget - 1 - draws_used(g["ks"])))
            kw["message_id"] = turn["message_id"]
        refs = batch_refs(its) if direct else list(its[0]["refs"])
        source = turn.get("source")
        if source is not None:  # an edit, continued or in a new chat: the image it changes goes up first
            refs = edit_attachments(source, refs)
        if turn["say"]:  # "retry" in the same chat: nothing is attached again
            sent, attach = turn["say"], None
        else:  # the full prompt again in the same chat attaches nothing either: the files are in the chat
            sent = message_for(g, its, None if source is None else len(refs) - 1)
            attach = None if turn.get("no_attach") else refs or None
        turn["sends"] += 1
        turn["chat_sends"] += 1
        turn["unsent"] = False
        turn["reply_secs"], turn["thoughts"] = None, False  # of this send's reply (fast_drop)
        # what the page said about this send's reply (tab mode): its kind, a Try again it left out on
        # purpose, a Redo control it could not find; went_out: the message reached Gemini
        turn.update(page_kind=None, redo_skipped=None, redo_missing=False, went_out=False)
        box = {}  # this send's requests by kind, counted by the transport
        limit = JOB_TIMEOUT
        if is_tab(client):  # the wait for a free tab (another run may hold them) is part of a tab message
            with contextlib.suppress(Exception):
                limit = max(limit, float(tab_module().message_timeout(len(g["ks"]))))

        def charge(reply=None, error=None):
            if not is_tab(client) or (reply is None and not box.get("gen") and not getattr(error, "sent", False)):
                return
            timing = getattr(reply if reply is not None else error, "timing", None)
            redos = timing.get("redos") if isinstance(timing, dict) else None
            total = 1 + (redos if type(redos) is int and 0 < redos <= 20 else 0)
            for k in g["ks"]:
                jstate[k]["draws"] += total
                jstate[k]["entry"]["draw_attempts"] = jstate[k]["draws"]

        def message_log(reply=None, error=None):
            """One line about this send for the run log lines of its jobs: the tab, the page's own
            timing facts and notes (tab mode), how it ended."""
            if not is_tab(client):
                return
            src = reply if reply is not None else error
            rec = {"n": len(g["ks"]), "tab": str(getattr(src, "tab", "") or getattr(client, "tab", "") or "")}
            if reply is not None:
                rec["images"] = len([i for i in (reply.images or []) if isinstance(i, image_type)])
                page_notes = [n for n in (getattr(reply, "notes", None) or []) if isinstance(n, str)][:20]
                if page_notes:
                    rec["notes"] = page_notes
            else:
                rec["error"] = str(getattr(error, "code", None) or type(error).__name__)[:60]
                if getattr(error, "queue_wait", False) is True:
                    rec["queue_wait"] = True
            facts = timing_brief(getattr(src, "timing", None))
            if facts:
                rec["timing"] = facts
            if box.get("call_at") is not None:
                rec["secs"] = round(time.monotonic() - box["call_at"], 1)
            for k in g["ks"]:
                msgs = jstate[k]["entry"].setdefault("msgs", [])
                msgs.append(rec)
                del msgs[:-6]  # a job sent again and again keeps its newest lines

        async def generate():
            token = SEND_REQUESTS.set(box)
            try:
                await ensure_running(client)
                await adopt_reload(client)
                if stop["reason"]:  # the queue stopped while this connection signed in again
                    return halted
                box["call_at"] = time.monotonic()  # a client that does not pass the transport: from here
                return await client.generate_content(sent, files=attach, model=turn["model"],
                                                     temporary=turn["temporary"], **kw)
            finally:
                SEND_REQUESTS.reset(token)

        async def generate_or_stop():
            """generate(). Tab mode: when the queue stops while this message has been handed over
            for UNSENT_CANCEL_S and still waits (no upload and no send was counted: it sits in the
            bridge's queue for a free tab, behind another run or a tab that is still opening), it is
            withdrawn: the cancel reaches the bridge, the queued job ends there, and `halted` comes
            back, so nothing goes out after the run said that nothing more is sent. A message that
            is being typed or was sent is never cut off here."""
            if not is_tab(client):
                return await generate()
            task = asyncio.ensure_future(generate())
            try:
                while True:
                    done, _ = await asyncio.wait({task}, timeout=0.25)
                    if done:
                        return task.result()
                    if stop["reason"] and not box.get("gen") and not box.get("up") \
                            and box.get("call_at") is not None \
                            and time.monotonic() - box["call_at"] >= UNSENT_CANCEL_S:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        if not task.cancelled():  # it ended by itself in that very moment: that stands
                            return task.result()
                        log(f"{tag}: withdrawn before it was sent (it still waited for a free tab when the "
                            "queue stopped)")
                        return halted
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        def unsent():
            """Files went up and the message did not (an upload failed, or what came before the
            StreamGenerate): its chat never saw this send."""
            turn["went_out"] = bool(box.get("gen"))
            if box.get("up") and not box.get("gen"):
                turn["unsent"] = True
                turn["sends"] -= 1
                turn["chat_sends"] -= 1
        try:
            out = await asyncio.wait_for(generate_or_stop(), limit)
        except asyncio.TimeoutError as e:
            unsent()
            charge(error=e)
            with contextlib.suppress(Exception):
                message_log(error=e)
            if getattr(pool, "users", 1) <= 1:  # never under another job that shares this client
                await close_quietly(client)  # the stream may be wedged: next use starts a fresh session
            raise
        except Exception as e:
            unsent()
            charge(error=e)
            with contextlib.suppress(Exception):
                message_log(error=e)
            raise
        if out is halted:
            turn["sends"] -= 1
            turn["chat_sends"] -= 1
            return halted
        turn["went_out"] = True
        if is_tab(client):
            charge(reply=out)
            with contextlib.suppress(Exception):
                message_log(reply=out)
            facts = getattr(out, "timing", None)
            facts = facts if isinstance(facts, dict) else {}
            turn["retry_after_s"] = facts.get("retry_after_s")
            turn["rate_source"] = facts.get("rate_source")
            if out.images:
                # A short batch can include a refusal or quota notice alongside completed images.
                # Keep those images and never split the refused portion into more requests.
                text = getattr(out, "text", None) or ""
                partial = len(out.images) < len(g["ks"])
                signal = smart.classify_reply(text) if partial and smart is not None else None
                if (facts.get("rate_limited") or signal == "limit" or facts.get("reply_kind") == "limit"
                        or facts.get("redo_skipped") == "limit" or (partial and limit_reply(text))):
                    state = tab_rate_limit(turn["retry_after_s"], usage=limit_reply(text), source=turn["rate_source"])
                    stop["reason"] = backoff_message(state) + " Saving available images locally."
                turn["declined"] = partial and (signal == "policy" or classify_reply(text, 0) == "refusal"
                                                or facts.get("reply_kind") == "policy"
                                                or facts.get("redo_skipped") == "policy")
            if facts.get("reply_kind") in ("image", "limit", "policy", "error", "text"):
                turn["page_kind"] = facts["reply_kind"]
            if facts.get("rate_limited") is True and not out.images:
                turn["page_kind"] = "limit"  # always wins, even if a stale driver reported "error"
            if facts.get("redo_skipped") in ("limit", "policy"):
                turn["redo_skipped"] = facts["redo_skipped"]
                if turn["page_kind"] != "limit":
                    turn["page_kind"] = turn["redo_skipped"]
            if facts.get("redo_dbg") or "redo_not_found" in (getattr(out, "notes", None) or []):
                turn["redo_missing"] = True
            if smart is not None and box.get("call_at") is not None:
                # the speed table: this message's size, its different pictures, seconds from the send to
                # the finished reply, pictures that came (a reply without a picture is measured too)
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        smart.record_message, smart_dir(), len(g["ks"]), len(attach or []),
                        time.monotonic() - (box.get("gen_at") or box["call_at"]),
                        len([i for i in (out.images or []) if isinstance(i, image_type)]))
        # how long the reply took from the generate request itself (after pacing and uploads), and
        # whether the image model thought: a quick apology with no thoughts is a dropped prompt
        sent_at = box.get("gen_at") or box.get("call_at")
        if sent_at is not None:
            turn["reply_secs"] = max(0.0, time.monotonic() - sent_at)
        if is_tab(client):  # the page says when its reply stopped changing (it waits a little after that)
            ms = (getattr(out, "timing", None) or {}).get("reply_ms")
            if not isinstance(ms, bool) and isinstance(ms, (int, float)) and ms >= 0 and sent_at is not None:
                turn["reply_secs"] = min(turn["reply_secs"], ms / 1000.0)
            redos = (getattr(out, "timing", None) or {}).get("redos")
            if type(redos) is int and redos > 0:  # how often the page pressed Redo > Try again for this message
                turn["redos"] = turn.get("redos", 0) + redos
        with contextlib.suppress(Exception):
            turn["thoughts"] = bool(str(getattr(out, "thoughts", None) or "").strip())
        local = []
        ids = reply_ids(out)
        try:
            by_job, missing, job_fail, cut = await finish(client, g, its, tag, out, ids, local, turn)
            return by_job, local, missing, job_fail, ids, cut
        except NoImage as e:
            e.ids = ids
            raise
        except (DownloadError, LocalError, QueueStop):
            raise
        except Exception as e:  # the image exists by now: a slip here must never buy a second one
            if cause_of(e, QueueStop) is not None:
                raise cause_of(e, QueueStop) from e
            raise LocalError(f"could not save the result ({type(e).__name__}: {e})") from e

    def shrink(n, why):
        """A batched message was refused or came back short: the rest of the run uses smaller ones."""
        new = min(state["batch"], next_batch_size(n))
        if new < state["batch"]:
            log(f"batching: {why}; {new} image(s) per message from now on")
            state["batch"] = new

    def text_failed(no_reply=False):
        """A message ended with text and no image after its retries (not a refusal). TEXT_FAIL_STOP
        of them in a row with no image in between stop the run: Gemini's image step is down or
        limited, and every further message would only repeat the same sends. A batched message
        counts like a single one (tab mode: each stands for up to 7 generate requests). With the
        smart rules Health stops a tab run earlier (6 in a row, after fewer tabs and pauses).
        `no_reply`: tab mode without Health (no planner), a message that went out and got no reply
        at all: it counts in the same row, so such a run stops too."""
        state["text_fails"] += 1
        if no_reply:
            state["lost_fails"] = True
        limit = text_fail_stop(is_tab(pool))
        if limit and state["text_fails"] >= limit and not stop["reason"]:
            if state.get("lost_fails"):
                stop["reason"] = (f"{state['text_fails']} messages in a row ended with no image (an error text "
                                  "or no reply at all); the rest were not sent (Gemini's image step may be "
                                  "down or limited right now: try again later)")
            else:
                stop["reason"] = (f"Gemini answered {state['text_fails']} messages in a row with text and no image, "
                                  "even after " + ("the page's redos" if is_tab(pool) else "retries")
                                  + "; the rest were not sent (its image step may be down or "
                                  "limited right now: try again later)")
            log(f"stopping the queue: {stop['reason']}")

    def note_health(outcome):
        """One message ended ("image", "error", "limit", "policy", "not_taken"): the run's Health
        hears it. After error replies in a row it allows fewer tabs and asks for a pause (turn_gate
        obeys both); when Google's image step is not drawing, a usage limit is reached or the page
        takes no message, it gives the text the run stops with. No Health (no planner): nothing.
        With or without Health the run's own row is kept here: state["dry"], the messages in a row
        that ended without a picture (what the resend rule looks at, ERROR_RESEND_ROW)."""
        if outcome == "image":
            state["dry"] = 0
        elif outcome == "error":
            state["dry"] = state.get("dry", 0) + 1
        if health is None:
            return
        try:
            before = health.tabs_allowed()
            health.note(outcome)
            reason, allowed = health.stop_reason(), health.tabs_allowed()
        except Exception:
            return
        if outcome == "error":
            state["error_at"] = time.monotonic()  # turn_gate lets the next message wait a moment (ERROR_SETTLE_S)
        if allowed < before:
            log(f"tab mode: replies without a picture in a row; {allowed} tab(s) at a time for now, "
                "and a pause before the next message")
        if outcome == "error" and text_fail_stop(True) == 0:
            if reason:
                state["stop_passed"] = str(reason)  # Health keeps that text: later notes must not use it
            return  # GEMWEB_TEXT_FAIL_STOP=0: error replies never stop this run
        if reason and str(reason) == state.get("stop_passed"):
            return  # (the row of error replies again, heard with a later message)
        if reason and not stop["reason"]:
            stop["reason"] = str(reason)
            log(f"stopping the queue: {stop['reason']}")

    async def health_hold(tag, busy):
        """Obey Health before a send: its pause (20 s after 2 error replies in a row, 60 s after 4)
        and the tabs it allows right now (`busy`: the name of the count in `flight` that must be
        under tabs_allowed). Both hold at the same moment when this returns: nothing is awaited
        after the last look, so the caller counts itself in at once. A pause that begins while the
        message waits for a tab is waited too. Ends at once when the queue stops.
        GEMWEB_HEALTH_PAUSE_MAX caps how long one message waits for one pause."""
        if health is None:
            return
        cap, told, until = health_pause_cap(), False, None
        while not stop["reason"]:
            try:
                left = float(health.pause_s())
                allowed = max(1, int(health.tabs_allowed()))
            except Exception:
                return
            if left <= 0:
                until = None  # that pause is over: a later one gets its own cap
            elif cap is not None:
                if until is None:
                    until = time.monotonic() + cap
                left = min(left, until - time.monotonic())
            if left > 0:
                if not told:
                    told = True
                    log(f"{tag}: waiting {left:.0f}s before the next message (error replies in a row)")
                await asyncio.sleep(min(0.5, left))
            elif flight[busy] >= allowed:
                await asyncio.sleep(0.1)
            else:
                return

    async def send_once(client, g, its, turn, tag):
        """produce(), counted as a message that is out (what the next send's tab count looks at)."""
        flight["out"] += 1
        try:
            return await produce(client, g, its, turn, tag)
        finally:
            flight["out"] -= 1

    @contextlib.asynccontextmanager
    async def turn_gate(tag):
        """One message's place in the run: the -p gate, then (tab mode) what Health allows right now,
        which is fewer tabs after error replies in a row and its pause before the next send. The
        pause and the tab count are looked at together, to the moment the message takes its place:
        a pause that starts while it waits for a tab is waited as well. Nothing is held while it
        waits but the place in the -p gate. A stopped queue ends the wait."""
        async with gate:
            if health is not None:
                # error replies of several tabs come at about the same time: right after one, the next
                # message waits a moment, so the others are counted before it decides to go out
                left = ERROR_SETTLE_S - (time.monotonic() - state.get("error_at", -1e9))
                if left > 0 and not stop["reason"]:
                    await asyncio.sleep(min(left, ERROR_SETTLE_S))
                await health_hold(tag, "n")
            flight["n"] += 1
            try:
                yield
            finally:
                flight["n"] -= 1

    def client_error(e):
        """A 4xx answer that is about the request, not the session or a limit (400, 404, ...)."""
        code = status_of(e)
        return type(code) is int and 400 <= code < 500 and code not in (401, 403) and not transient_status(code)

    async def one(g):
        """One message: its jobs end here (saved or failed), or come back in `requeue` to be sent
        again in smaller messages. Returns (ended jobs, requeued jobs)."""
        ks, n = list(g["ks"]), len(g["ks"])
        if n == 1:
            tag = job_tag(ks[0])
        elif ks == list(range(ks[0], ks[0] + n)):
            tag = f"jobs {ks[0] + 1}-{ks[-1] + 1}/{total} ({n} in one message)"
        else:
            tag = f"jobs {','.join(str(k + 1) for k in ks)}/{total} ({n} in one message)"
        for k in ks:
            if jstate[k]["t0"] is None:
                jstate[k]["t0"] = time.monotonic()
            jstate[k]["entry"]["prompt"] = jobs[k][:120]
        its = [norm[k] for k in ks]
        done, requeue = set(), []
        attempt, last, reloaded, client, worker = 0, None, False, None, None
        # sends: every send of this message; chat_sends: those into the chat it uses now; mixed: a
        # failure other than a hiccup happened (then GEN_ATTEMPTS sends in all, else HICCUP_SENDS);
        # no_attach: the next send repeats the prompt in the same chat (its files are there already);
        # source: the image an edit changes, attached first by every send that attaches (both paths);
        # unsent: the last send failed after its files went up and before its message went out
        turn = {"message_id": next(MESSAGE_NUMBERS), "chat": None, "say": None, "temporary": temporary,
                "failures": 0, "sticky": None,
                "edit": None, "continued": False, "parent": None, "sends": 0, "chat_sends": 0,
                "mixed": False, "no_attach": False, "model": model, "guessed": False, "source": None,
                "unsent": False, "reply_secs": None, "thoughts": False}
        edit_path = norm[ks[0]]["edit_of"] if g["kind"] == "edit" else None
        if edit_path is not None:
            turn["source"] = str(Path(edit_path).expanduser())
        held = None  # an edit's hold on its chat lock

        def lose(e, kind, msg, which=None):
            if kind == "fail" and isinstance(e, NoImage) and not msg.startswith(REFUSED) \
                    and classify_reply(getattr(e, "full", None) or e.reply, 0) == "refusal":
                msg = REFUSED + msg  # said in so many words: the agent must not run it again
            if kind == "stop":
                if is_tab(pool) and getattr(e, "code", None) in ("rate_limited", "usage_limit", "rate_limit"):
                    facts = getattr(e, "timing", None)
                    tab_rate_limit(facts.get("retry_after_s") if isinstance(facts, dict) else None,
                                   usage=e.code == "usage_limit",
                                   source=facts.get("rate_source") if isinstance(facts, dict) else None)
                note_failure(e, client)  # blocks and usage limits hold every gemweb run for a while
                if is_tab(pool) and robot_check_error(e) and "robot" not in said:
                    said.add("robot")
                    note_robot_check()  # every gemweb run on this PC pauses for 15 minutes from now
                if signed_out(e):
                    mark_dead(client)  # so this session's cookies are never saved
                if not stop["reason"]:
                    stop["reason"] = msg
                    log(f"stopping the queue: {msg}")
            for k in (which if which is not None else ks):
                if k in done:
                    continue
                done.add(k)
                failed.append((k + 1, jobs[k], msg))
                jstate[k]["entry"].update(ok=False, error=msg[:300], kind=kind,
                                          **({"redos": turn["redos"]} if turn.get("redos") else {}))
                log(f"{job_tag(k)} FAILED: {msg}")

        def skip_all(reason):
            for k in ks:
                if k not in done:
                    done.add(k)
                    failed.append((k + 1, jobs[k], f"skipped: {reason}"))

        def dropped(e):
            """The failure text when this send's reply was a dropped prompt (fast_drop), else None."""
            if not isinstance(e, NoImage) or is_tab(pool):
                return None  # tab mode: the page redoes an error reply itself, and that usually passes
            if not fast_drop(getattr(e, "full", None) or e.reply, turn["reply_secs"], turn["thoughts"]):
                return None
            # the first fast drop of a message gets its normal retry (it can be a one-off glitch);
            # a second one ends the message
            seen = turn.setdefault("drops", [])
            if id(e) not in seen:
                seen.append(id(e))
            if len(seen) < 2:
                return None
            return fast_drop_message(turn["reply_secs"], e.reply)

        def no_reply_after_send(e):
            """Tab mode: whether this send reached Gemini and then ended with no reply at all: the page
            showed none after the send (an error toast, a dialog), the reply went away, or the time
            limit ran out (the page's or gemweb's own). Not a download or a save that failed (the
            picture was made), not a stop, and not a reply without a picture (that has its own way)."""
            if not (turn.get("went_out") or getattr(e, "sent", None) is True):
                return False
            if isinstance(e, (NoImage, DownloadError, LocalError, QueueStop)) or cause_of(e, QueueStop) is not None:
                return False
            return isinstance(e, (asyncio.TimeoutError, TimeoutError)) \
                or getattr(e, "code", None) in ("send_failed", "timeout")

        def which_jobs():
            return f"job {ks[0] + 1}" if len(ks) == 1 else "jobs " + ", ".join(str(k + 1) for k in ks)

        def passing_error(e, rkind, page_kind):
            """Whether this reply without a picture is one of Google's passing error texts, the only
            kind of reply a prompt is sent again for: what the page called it (timing.reply_kind)
            when it said so, else the smart rules' reading of the text (the page's own lists), else
            gemweb's. Never a reply that any of the readers takes for a usage limit (the run stops)
            or a refusal (the prompt's fault), and never a plain text answer."""
            full = getattr(e, "full", None) or e.reply
            if rkind == "refusal" or limit_reply(full) or page_kind in ("limit", "policy", "text", "image"):
                return False
            if page_kind == "error":
                return True
            if smart is not None:  # an older page driver names no kind: the text is read as the page would
                with contextlib.suppress(Exception):
                    return smart.classify_reply(full) == "error"
            return rkind == "hiccup" and bool(str(full or "").strip())

        def no_image_text(e, ended=None):
            """Tab mode, a message that ended with text and no picture: what the page and gemweb did
            about it and what to do now. `ended`: "used" (a single prompt was sent again as often as
            the rule allows and every reply was an error), "stopped" (the run stopped before it could
            be sent again), "off" (GEMWEB_ERROR_RESEND=0), "row" (the run's last messages all ended
            without a picture, so nothing is sent again), None (not a reply that is sent again: a
            plain text answer, or several prompts when the run stops). The text names the job
            numbers, so the caller can run just those again later."""
            r = turn.get("redos", 0)
            which = which_jobs()
            sent = f"The prompt was sent {attempt} time(s) and every reply was an error"
            if ended == "used":
                again = f"{sent}. Nothing more is sent for it in this run: {which} can be run again later"
            elif ended == "stopped":
                again = (f"{sent}; the run stopped, so it was not sent again: {which} can be run again "
                         "later")
            elif ended == "off":
                again = f"It was not sent again ({ERROR_RESEND_ENV}=0): {which} can be run again later"
            elif ended == "row":
                again = f"{sent}; {row_says()}: {which} can be run again later"
            else:
                again = f"It was not sent again: {which} can be run again later"
            if turn.get("redo_skipped"):
                what = ("no image: Gemini's reply reads like a "
                        + ("usage limit" if turn["redo_skipped"] == "limit" else "refusal")
                        + ", so the page did not press Try again")
                again = (f"It was not sent again: reword the prompt of {which}, or run it once more if this "
                         "was no refusal")
            elif r:
                what = f"no image after {r} Redo press(es) in the page: Gemini answered with an error text each time"
            elif turn.get("redo_missing"):
                what = ("no image: Gemini answered with an error text and the page found no Redo control "
                        "under it, so the reply was not redone (the page reported no Redo press)")
            else:
                what = "no image (the page reported no Redo press)"
            return f"{what}. {again}" + (f". Last reply: {e.reply}" if e.reply else "")

        def dry_row():
            """Whether the run's last ERROR_RESEND_ROW messages all ended without a picture: no
            prompt is sent again then (first sends are not held back by this)."""
            return state.get("dry", 0) >= ERROR_RESEND_ROW

        def row_says():
            return (f"the run's last {ERROR_RESEND_ROW} messages all ended without a picture, so it was "
                    "not sent again")

        def send_again(why, limit, row_text):
            """One more send of this single prompt is due: said plainly here. It is counted when
            it really goes out (count_resend at the send), so a run that stops in between, or a
            row of messages without a picture that fills up meanwhile (then the job fails with
            `row_text`), leaves no resend in the run log that was never sent."""
            turn["resend_due"] = row_text
            log(f"{tag}: {why}, sending the prompt again ({attempt} of {limit})")

        def count_resend(by):
            """The run log's count of this prompt's resends and of the run's (by -1: the send that
            was just counted did not go out after all, it is due again)."""
            st = jstate[ks[0]]
            st["resends"] = st.get("resends", 0) + by
            state["resends"] = state.get("resends", 0) + by

        def not_out(due):
            """The send that was just counted did not go out (no tab came free, its chat was gone,
            the session was loaded first, the queue stopped): a resend among them is due again."""
            if due:
                count_resend(-1)
                turn["resend_due"] = due

        def new_chat():
            """The next send goes to a fresh temporary chat with the full prompt and its files."""
            turn.update(chat=None, say=None, no_attach=False, chat_sends=0)

        def fall_back(why, detail=None):
            """The edit cannot continue its chat: a new chat with the image attached first, as a
            continued edit attaches it, with the same edit text. The message's failure count goes on
            (a retry plan never starts over in the new chat)."""
            src = turn["edit"]
            line = fallback_note(edit_path, why, account=(src or {}).get("account"), this_account=account,
                                 model=(src or {}).get("model") or "auto", this_model=model_key or "auto",
                                 error=detail)
            if why != "tab":  # tab mode: the normal way of an edit, not a fallback to report
                notes.append(line)
            log(line)
            with contextlib.suppress(Exception):
                turn["parent"] = file_sha256(edit_path)
            new_chat()
            turn.update(continued=False, temporary=temporary, model=model)

        def release_sticky(rkind="other", action=GIVE_UP, ids=None):
            """The worker chat this message used is given up (it is not taken again)."""
            if turn["sticky"] is not None:
                sticky.release(worker, rkind, metadata=ids, model=model_key, account=account, action=action,
                               chat=turn["sticky"], sends=turn["chat_sends"])
                turn["sticky"] = None

        async def hold_sticky(wc):
            """A worker chat is continued like an edit: under its chat lock (taken within
            STICKY_LOCK_WAIT s, else a new chat), and only while no edit moved it on meanwhile. The
            lock is held until this message ends, record updates included."""
            sub = contextlib.AsyncExitStack()
            try:
                await sub.enter_async_context(chat_lock_async(RECORDS_DIR, wc.cid, wait=STICKY_LOCK_WAIT))
            except (TimeoutError, OSError) as e:
                await sub.aclose()
                log(f"{tag}: its worker chat is busy ({type(e).__name__}); this message starts a new chat")
                return False

            def moved():
                for sha in newest_turn.get(wc.cid) or []:
                    rec = book.get(sha)
                    if rec is None or rec.get("next") or rec.get("rid") != wc.rid:
                        return True
                return False
            try:
                gone = await asyncio.to_thread(moved)
            except Exception:
                gone = True
            if gone:
                await sub.aclose()
                log(f"{tag}: an edit moved its worker chat on; this message starts a new chat")
                return False
            await stack.enter_async_context(sub)
            return True

        try:
            async with contextlib.AsyncExitStack() as stack:
                if edit_path is not None:
                    rec, why = edit_plan.get(ks[0], (None, "not_made"))
                    turn["edit"] = rec
                    held = contextlib.AsyncExitStack()
                    await stack.enter_async_context(held)
                    if why is None:
                        try:  # one turn per chat at a time, across processes; before connection and slot
                            await held.enter_async_context(chat_lock_async(
                                RECORDS_DIR, rec["cid"], wait=EDIT_WAIT,
                                on_wait=lambda: log(f"{tag}: waiting for another edit of the same chat")))
                            rec, why = await asyncio.to_thread(lookup_for_edit, edit_path, account, who, model_key,
                                                               store=book)  # it may have moved on meanwhile
                            turn["edit"] = rec if rec is not None else turn["edit"]
                        except TimeoutError:
                            why = "busy"
                        except ValueError as e:
                            lose(e, "fail", str(e))
                            return done, requeue
                    if why is None:
                        # no -m: the chat goes on with the model it was made with (another one fails there)
                        turn.update(continued=True, temporary=bool(rec.get("temporary", True)),
                                    model=model if model is not None else (rec.get("model") or None))
                    else:
                        fall_back(why)
                        await held.aclose()  # that chat is not touched: its lock is not kept
                # A text-only reply is not answered at once: the retry waits (HICCUP_WAITS). The wait
                # is spent outside the gate, the connection and the account slot, so other jobs and
                # other gemweb processes go on meanwhile; the message then takes them again
                wait, resumed = None, False
                while True:
                    if wait is not None:
                        if wait > 0:  # (0: a second send that only takes its place in the run anew)
                            log(f"{tag}: waiting {wait:.0f}s before the retry")
                        until = time.monotonic() + wait
                        while not stop["reason"] and time.monotonic() < until:  # a stopped queue ends it
                            await asyncio.sleep(max(0.0, min(0.5, until - time.monotonic())))
                        wait, resumed = None, True
                        if stop["reason"]:  # it had its try: that failure stands, no second request
                            release_sticky()
                            lose(*last)
                            break
                    async with turn_gate(tag):  # the -p gate, then what Health allows (tab mode)
                        if stop["reason"] and last is None:  # (after a try, the loop below ends the job)
                            skip_all(stop["reason"])
                            return done, requeue
                        if stop["reason"] and resumed and turn["chat"] is None and is_tab(pool):
                            # the run stopped while this prompt waited to be sent again: its try stands,
                            # and no tab is taken for a message that will not go out
                            release_sticky()
                            lose(*last)
                            return done, requeue
                        # the run learned a smaller working size meanwhile (a retry stays as it was sent)
                        if not resumed and n > 1 and n > state["batch"]:
                            return done, ks
                        # the connection first, then the account slot: a job that waits for a connection
                        # must not sit on a slot another gemweb process could use
                        # tab mode: a retry asks for the tab that holds its chat (kept for it meanwhile)
                        its_tab = getattr(turn["chat"], "owner", None) if is_tab(pool) else None
                        async with (pool.acquire(prefer=its_tab) if its_tab is not None else pool.acquire()) as client:
                            if getattr(pool, "fed", False):  # Chrome may have refreshed the session since the start
                                await adopt_feed([client], pool.started_psid)
                            async with account_slot():
                                cont = can_continue(client)
                                if resumed:
                                    # the same chat goes on, on whichever connection is free now (a
                                    # worker chat stays filed under the connection that took it)
                                    if turn["sticky"] is None:
                                        worker = id(client)
                                    if turn["chat"] is not None and hasattr(turn["chat"], "geminiclient"):
                                        turn["chat"].geminiclient = client
                                else:
                                    worker = id(client)
                                    if turn["continued"]:  # the file goes up as it is now: still the recorded image?
                                        try:
                                            now_sha = await asyncio.to_thread(file_sha256, edit_path)
                                        except ValueError as e:
                                            lose(e, "fail", str(e))
                                            return done, requeue
                                        if now_sha != (turn["edit"] or {}).get("sha256"):
                                            fall_back("changed")  # changed while it waited for its turn
                                            if held is not None:
                                                await held.aclose()  # that chat is not touched: its lock is not kept
                                    if turn["continued"] and cont:
                                        rec = turn["edit"]
                                        turn["chat"] = client.start_chat(metadata=[rec["cid"], rec["rid"], rec["rcid"]],
                                                                         model=turn["model"])
                                    elif turn["continued"]:  # this connection cannot send into a chat
                                        fall_back("no_chat")
                                    use_sticky = (cont and edit_path is None and temporary and not refs_of(its)
                                                  and batching and getattr(client, "gemweb_sticky", True))
                                    if use_sticky:
                                        wc, _ = sticky.acquire(worker, model=model_key, account=account)
                                        if wc is not None and not await hold_sticky(wc):
                                            sticky.drop(worker)
                                            wc = None
                                        if wc is not None:
                                            turn["sticky"] = wc
                                            turn["chat"] = client.start_chat(metadata=wc.metadata(), model=model)
                                while True:
                                    if stop["reason"]:  # set while this job waited for its turn or its retry
                                        release_sticky()
                                        if last is None:  # nothing sent yet: skipped, like the jobs behind it
                                            skip_all(stop["reason"])
                                            break
                                        lose(*last)  # it had its try: that failure stands, no second request
                                        break
                                    # before every send, the first one too (a pause may have begun since the
                                    # gate, and a send that goes again after a wait for a tab, a new chat
                                    # or a session reload counts as a first one): Health's pause, and no
                                    # more messages out at once than the tabs it allows now
                                    await health_hold(tag, "out")
                                    if stop["reason"]:
                                        continue  # the check above ends the job
                                    if turn.get("resend_due") and last is not None and dry_row():
                                        # this prompt was due again, and meanwhile the run's last messages
                                        # all ended without a picture: it is not sent again, its try stands
                                        release_sticky()
                                        lose(last[0], last[1], turn["resend_due"])
                                        break
                                    attempt += 1
                                    due = turn.pop("resend_due", None)
                                    if due:  # a resend is counted here, when it goes out
                                        count_resend(1)
                                    for k in ks:
                                        jstate[k]["tries"] += 1
                                    log(f"{tag} started{'' if attempt == 1 else f' (try {attempt})'}: "
                                        f"{jobs[ks[0]][:60]}")
                                    try:
                                        got = await send_once(client, g, its, turn, tag)
                                    except Exception as e:
                                        kind, msg = verdict(e)
                                        if due and is_tab(client) and not (turn.get("went_out")
                                                                           or getattr(e, "sent", None) is True):
                                            not_out(due)  # this message never went out: no resend to count yet
                                            due = None
                                        if (not reloaded and not stop["reason"] and may_reload(client)
                                                and session_rejected(e, client)):
                                            # the saved session was refused before anything was made: the
                                            # run loads the page once (one job does, the rest take its
                                            # session) and this message goes again (no credit was spent)
                                            reloaded = True
                                            if state["reload"] is None:
                                                log(f"{tag}: Google did not accept the saved session; loading the page once")
                                            try:
                                                again = await run_reload(client)
                                            except Exception as e2:
                                                release_sticky()
                                                lose(e2, *verdict(e2))
                                                break
                                            if again:
                                                attempt -= 1
                                                not_out(due)
                                                for k in ks:
                                                    jstate[k]["tries"] -= 1
                                                continue
                                        if is_tab(client) and getattr(e, "code", None) == "chat_gone" \
                                                and turn["chat"] is not None and not turn.get("regone") \
                                                and not stop["reason"]:
                                            # the tab that held this retry's chat is gone (its hold or its
                                            # lease ran out, or the tab was closed): nothing was sent, so
                                            # this was no try. Once per message it goes again in a new chat
                                            turn["regone"] = True
                                            turn["sends"] -= 1
                                            new_chat()
                                            attempt -= 1
                                            not_out(due)
                                            for k in ks:
                                                jstate[k]["tries"] -= 1
                                            log(f"{tag}: its chat is not open in a tab any more; sending it in a new chat")
                                            continue
                                        if is_tab(client) and getattr(e, "queue_wait", False) is True:
                                            # no worker tab came free in time (another gemweb run holds
                                            # them): nothing was sent, so this was no try. The message
                                            # waits again, QUEUE_WAITS_MAX whole waits at most
                                            turn["queue_waits"] = turn.get("queue_waits", 0) + 1
                                            turn["sends"] -= 1
                                            turn["chat_sends"] = max(0, turn["chat_sends"] - 1)
                                            attempt -= 1
                                            not_out(due)
                                            for k in ks:
                                                jstate[k]["tries"] -= 1
                                            visible_wait = getattr(e, "visibility_preflight", False) is True
                                            expired = getattr(e, "visibility_deadline", False) is True
                                            if not expired and not stop["reason"] and backoff_state() is None \
                                                    and turn["queue_waits"] < QUEUE_WAITS_MAX:
                                                if visible_wait:
                                                    log(f"{tag}: waiting for a visible Gemini worker. No files or "
                                                        "prompts sent. Unminimize the worker window without refreshing.")
                                                else:
                                                    log(f"{tag}: no worker tab was free yet (another gemweb run may "
                                                        "be using them); nothing was sent, waiting on")
                                                continue
                                            release_sticky()
                                            if stop["reason"] and last is None:
                                                skip_all(stop["reason"])
                                            elif visible_wait or expired:
                                                lose(e, "fail", "No visible Gemini worker became ready for the "
                                                     "attachments. Nothing was uploaded or sent on this wait. "
                                                     "Unminimize the dedicated Gemini window in Brave and retry "
                                                     "only the missing items.")
                                            else:
                                                lose(e, "fail", f"{msg}; this job was not sent after "
                                                     f"{turn['queue_waits']} wait(s) for a free tab: run it again "
                                                     "when the other gemweb run has ended")
                                            break
                                        if (is_tab(client) and not turn.get("went_out")
                                                and getattr(e, "unsent_new", True)
                                                and getattr(e, "code", None) in ("upload_failed", "send_failed",
                                                                                 "prompt_not_set", "selector_missing",
                                                                                 "page_stuck")):
                                            # the page did not take the message (nothing was sent): three
                                            # of these in a row stop the run instead of loading pages
                                            note_health("not_taken")
                                        elif is_tab(client) and no_reply_after_send(e):
                                            # the message went out and no reply came (the page showed none,
                                            # or the time limit ran out): a message that ended without a
                                            # picture, like an error reply. Health hears of every such send,
                                            # so the tabs go down, the pause is waited before it is sent
                                            # again, and the run stops when Google's image step is down
                                            note_health("error")
                                            if health is None:
                                                # no planner, so no Health: the run's own row counts it, or
                                                # nothing would ever stop a run whose messages get no reply
                                                text_failed(no_reply=True)
                                        if (is_tab(client) and kind == "retry" and not isinstance(e, NoImage)
                                                and (turn.get("went_out") or getattr(e, "sent", False))):
                                            # A click without a terminal error reply may still produce an image.
                                            # Repeating it can spend twice, even if the page failed to confirm.
                                            release_sticky()
                                            lose(e, "fail", f"{msg}. {which_jobs()}: delivery uncertain, not sent again. "
                                                 "Check the current generation before submitting another request.")
                                            break
                                        if kind == "retry" and client_error(e) and stateful(client) \
                                                and (reloaded or not may_reload(client)):
                                            kind = "fail"  # the same 4xx on a just loaded session: about the request
                                        calm = not stop["reason"] and backoff_state() is None
                                        ids = getattr(e, "ids", None)
                                        if isinstance(e, NoImage) and (is_tab(client) or (cont and full_ids(ids) and calm)):
                                            full = getattr(e, "full", None) or e.reply
                                            # tab mode: what the page itself made of the reply (it presses
                                            # no Try again on a usage limit or a refusal)
                                            page_kind = turn.get("page_kind") if is_tab(client) else None
                                            if is_tab(client) and smart is not None:
                                                from_text = smart.classify_reply(full)
                                                if not page_kind or from_text == "limit" or (
                                                        from_text == "policy" and page_kind != "limit"):
                                                    page_kind = from_text
                                            said_limit = limit_reply(full)
                                            if said_limit or page_kind == "limit":
                                                # "you have reached your limit": a stop, not a hiccup
                                                release_sticky(ids=ids)
                                                if is_tab(client):
                                                    tab_rate_limit(turn.get("retry_after_s"), usage=said_limit,
                                                                   source=turn.get("rate_source"))
                                                elif said_limit:
                                                    backoff_trip("usage limit (Gemini said so in a text reply)")
                                                if said_limit:
                                                    lose(e, "stop", f"Gemini says a usage limit is reached: {e.reply}")
                                                else:
                                                    lose(e, "stop", "Gemini's reply reads like a usage limit, so the "
                                                         f"page did not press Try again and this run stops: {e.reply}")
                                                note_health("limit")
                                                break
                                            if not calm:
                                                # A later in-flight limit above may extend the global wait. Nothing
                                                # else may start another message after the queue has stopped.
                                                release_sticky(ids=ids)
                                                lose(e, "fail", no_image_text(e, "stopped"))
                                                break
                                            rkind = classify_reply(full, 0)
                                            # for the run's Health: a refusal says nothing about the service
                                            outcome = "policy" if rkind == "refusal" or page_kind == "policy" else "error"
                                            if turn["continued"]:
                                                await asyncio.to_thread(record_text_turn, book, turn["edit"],
                                                                        rid=ids[1], rcid=ids[2])
                                            if is_tab(client) and n > 1 and not passing_error(e, rkind, page_kind):
                                                # A refusal or ordinary text cannot be fixed by splitting the same
                                                # request and sending each part again.
                                                release_sticky(rkind, ids=ids)
                                                if outcome != "policy":
                                                    text_failed()
                                                note_health(outcome)
                                                lose(e, "fail", REFUSED + str(e) if outcome == "policy" else no_image_text(e))
                                                break
                                            if is_tab(client) and n > 1:
                                                rkind = "hiccup"  # the message ended with a definite transient error
                                            if n > 1 and rkind in ("refusal", "other"):
                                                release_sticky(rkind, ids=ids)
                                                if rkind == "other" and is_tab(client):
                                                    text_failed()  # a batched message counts like a single one
                                                note_health(outcome)
                                                shrink(n, f"a {n}-image message was refused")
                                                return done, [k for k in ks if k not in done]
                                            drop = dropped(e)
                                            if drop is not None:
                                                # a dropped prompt: the same words never get through,
                                                # so nothing more is sent for this message. Several
                                                # prompts in one message go again in smaller ones (as
                                                # after a refusal: the one to blame is not known yet).
                                                # Not a text failure for the circuit breaker: the
                                                # prompt is to blame, not Gemini's image step
                                                release_sticky(rkind, GIVE_UP, ids)
                                                if n > 1:
                                                    shrink(n, f"a {n}-image message was dropped before drawing")
                                                    return done, [k for k in ks if k not in done]
                                                log(f"{tag}: dropped before drawing; not sent again")
                                                lose(e, "fail", drop)
                                                break
                                            turn["failures"] += 1
                                            if rkind != "hiccup":
                                                turn["mixed"] = True
                                            action = plan_retry(rkind, turn["failures"])
                                            if action not in (GIVE_UP, DONE) and \
                                                    attempt >= (GEN_ATTEMPTS if turn["mixed"] else HICCUP_SENDS):
                                                action = GIVE_UP  # one budget per message, whatever came first
                                            if action == GIVE_UP and n == 1 and is_tab(client) \
                                                    and passing_error(e, rkind, page_kind):
                                                # a single prompt and Google's passing error text, after
                                                # the page's Redo tries or with no Redo control under it
                                                # (such a reply has no action buttons at all): the prompt
                                                # is sent again by itself, the same full message with its
                                                # pictures as a new message in a kept chat on any free tab,
                                                # up to error_resends() more sends. Health hears of the
                                                # error first; its stop ends the run, and the send that
                                                # follows takes its place in the run anew, so Health's
                                                # pause and tab count hold for it as for a first send
                                                release_sticky(rkind, action, ids)
                                                text_failed()
                                                note_health("error")
                                                budget = error_resends()
                                                if not budget:
                                                    lose(e, "fail", no_image_text(e, "off"))
                                                    break
                                                if stop["reason"]:
                                                    lose(e, "fail", no_image_text(e, "stopped"))
                                                    break
                                                if draws_used(ks) >= draw_budget:
                                                    lose(e, "fail", no_image_text(e, "used"))
                                                    break
                                                if dry_row():
                                                    # nothing stops this run (GEMWEB_TEXT_FAIL_STOP=0, or no
                                                    # Health), and its last messages all ended without a
                                                    # picture: first sends go on, resends do not
                                                    lose(e, "fail", no_image_text(e, "row"))
                                                    break
                                                send_again("error reply", budget, no_image_text(e, "row"))
                                                new_chat()
                                                # what stands when the run stops before it goes out again
                                                last = (e, "fail", no_image_text(e, "stopped"))
                                                wait = browser_retry_wait(draws_used(ks))
                                                break
                                            if action == GIVE_UP and n > 1 and is_tab(client):
                                                # several prompts in one message and only an error text came
                                                # (the page redoes such a reply itself): they go again in two
                                                # halves (6 -> 3 + 3, 7 -> 4 + 3); a single prompt at the end of
                                                # that path is sent again by itself (above), then it fails.
                                                # The run's own size is not lowered: an error reply says nothing
                                                # about the size. The failed message counts for the run's stop
                                                # rules like a single one, and Health's pause is obeyed before
                                                # the halves go out (turn_gate)
                                                release_sticky(rkind, action, ids)
                                                text_failed()
                                                note_health(outcome)
                                                if stop["reason"] or draws_used(ks) >= draw_budget or dry_row():
                                                    lose(e, "fail", no_image_text(e))
                                                    break
                                                smaller = -(-n // 2)
                                                retry_at = time.monotonic() + browser_retry_wait(draws_used(ks))
                                                for k in ks:
                                                    jstate[k]["retry_at"] = retry_at
                                                    split[k] = smaller
                                                r = turn.get("redos", 0)
                                                log(f"{tag}: only an error reply ("
                                                    + (f"after {r} Redo press(es) in the page" if r
                                                       else "the page pressed no Redo")
                                                    + f"); sending these {n} again, {smaller} per message")
                                                return done, [k for k in ks if k not in done]
                                            if action in (RETRY_SAME, RETRY_FULL):
                                                # the same chat: a worker chat stays this message's (its
                                                # turns are counted when the message ends)
                                                if turn["chat"] is None:
                                                    turn["chat"] = client.start_chat(metadata=list(ids[:3]),
                                                                                     model=turn["model"])
                                                turn["say"] = retry_text(action, None)
                                                turn["no_attach"] = True
                                                log(f"{tag} hiccup ({msg[:100]}); "
                                                    + ("'retry' in the same chat" if action == RETRY_SAME
                                                       else "the full prompt again in the same chat"))
                                                last = (e, "retry", msg)
                                                wait = retry_wait(turn["failures"]) or None
                                                if wait is not None:
                                                    if is_tab(client):  # the tab is kept for this retry meanwhile
                                                        with contextlib.suppress(Exception):
                                                            getattr(turn["chat"], "owner", client).keep_for(wait)
                                                    break  # the wait is spent with nothing held
                                                continue
                                            release_sticky(rkind, action, ids)
                                            if action == RETRY_NEW:
                                                log(f"{tag}: {rkind} reply ({msg[:100]}); trying once in a new chat")
                                                if turn["continued"]:
                                                    fall_back("chat_hiccups")
                                                new_chat()
                                                last = (e, "retry", msg)
                                                wait = retry_wait(turn["failures"]) or None
                                                if wait is not None:
                                                    break  # the wait is spent with nothing held
                                                continue
                                            if rkind != "refusal":
                                                text_failed()
                                                if is_tab(client):  # say what the page already did, and what to do
                                                    msg = no_image_text(e)
                                            note_health(outcome)
                                            lose(e, "fail", msg)
                                            break
                                        release_sticky(classify_reply(getattr(e, "full", None) or e.reply, 0)
                                                       if isinstance(e, NoImage) else "other", ids=ids)
                                        drop = dropped(e)
                                        if drop is not None:  # a dropped prompt: nothing more is sent for it
                                            if n > 1 and calm:
                                                shrink(n, f"a {n}-image message was dropped before drawing")
                                                return done, [k for k in ks if k not in done]
                                            log(f"{tag}: dropped before drawing; not sent again")
                                            lose(e, "fail", drop)
                                            break
                                        if turn["continued"] and turn["unsent"]:
                                            # an upload failed and the message never went out: the chat
                                            # is not to blame, so a hiccup goes again into the same chat
                                            # (the files go up again); anything else ends below
                                            if kind == "retry" and attempt < GEN_ATTEMPTS and calm:
                                                turn["mixed"] = True
                                                last = (e, kind, msg)
                                                delay = 8 * attempt + (time.monotonic() % 3)
                                                log(f"{tag} hiccup before the message went out ({msg[:120]}); "
                                                    f"trying again in the same chat in {delay:.0f}s")
                                                await asyncio.sleep(delay)
                                                continue
                                        elif turn["continued"] and kind != "stop" and calm \
                                                and not isinstance(e, (NoImage, DownloadError, LocalError)) \
                                                and not session_rejected(e, client) and attempt < GEN_ATTEMPTS:
                                            # Google answered in that chat with an error and made no image:
                                            # once more in a new chat. Never after a download or a save
                                            # failed: the image was made, and a new chat would buy another
                                            turn["mixed"] = True
                                            fall_back("chat_failed", type(e).__name__)
                                            last = (e, kind, msg)
                                            continue
                                        if isinstance(e, NoImage) and n > 1 and kind == "fail" and calm:
                                            shrink(n, f"a {n}-image message was refused")
                                            return done, [k for k in ks if k not in done]
                                        # Only a definite pre-send failure gets this handoff. Releasing first lets
                                        # another job use the slot during the delay. No second wait on a failed tab.
                                        if kind == "retry" and attempt < GEN_ATTEMPTS and calm:
                                            turn["mixed"] = True
                                            last = (e, kind, msg)
                                            new_chat()
                                            delay = 1.0 if is_tab(client) else 8 * attempt + (time.monotonic() % 3)
                                            log(f"{tag} hiccup ({msg[:120]}); retrying in {delay:.0f}s")
                                            if is_tab(client):
                                                wait = delay
                                                break
                                            await asyncio.sleep(delay)
                                            continue
                                        lose(e, kind, msg)
                                        break
                                    if got is halted:
                                        attempt -= 1  # nothing was sent
                                        not_out(due)
                                        for k in ks:
                                            jstate[k]["tries"] -= 1
                                        continue
                                    by_job, local, missing, job_fail, ids, cut = got
                                    if use_sticky:  # the chat this message ended in (the worker chat, or a new one)
                                        sticky.release(worker, "image", metadata=ids, model=model_key, account=account,
                                                       chat=turn["sticky"], sends=turn["chat_sends"])
                                        turn["sticky"] = None
                                    note_health("image")  # the reply had pictures: Health's rows start over
                                    if by_job:
                                        state["text_fails"] = 0  # images come: the circuit breaker starts over
                                    for k in ks:
                                        if k in by_job:
                                            done.add(k)
                                            entry = jstate[k]["entry"]
                                            entry.update(ok=True, files=[str(p) for p in by_job[k]],
                                                         **({"redos": turn["redos"]} if turn.get("redos") else {}))
                                            # tab mode: per saved file, the original or a copy (and why)
                                            origin = [file_source.pop(str(p), None) for p in by_job[k]]
                                            if any(origin):
                                                entry["sources"] = [o or {"source": None} for o in origin]
                                            job_files[k + 1] = entry["files"]
                                            for p in by_job[k]:
                                                emit(p)
                                            log(f"{job_tag(k)} done ({len(by_job[k])} file(s))")
                                    notes.extend(local)
                                    for k, msg in job_fail.items():
                                        lose(DownloadError(msg), "fail", msg, [k])
                                    if cut is not None:  # a backoff or the timeout stopped the downloads part way
                                        lose(cut[0], *verdict(cut[0]), cut[1])
                                    if missing:
                                        shrink(n, f"a {n}-image message came back with {n - len(missing)}")
                                        for k in missing:
                                            if k in done:
                                                continue
                                            if is_tab(client) and turn.get("declined"):
                                                lose(NoImage("Partial refusal"), "fail", REFUSED + "partial reply", [k])
                                            elif is_tab(client) and (jstate[k]["draws"] >= draw_budget or stop["reason"]):
                                                lose(NoImage("No image in the final reply"), "fail",
                                                     "Missing image. The request budget or a service pause prevents "
                                                     "another send.", [k])
                                            else:
                                                requeue.append(k)
                                    break
                    if wait is None:
                        break
        except Exception as e:  # the slot files, the pool, the bookkeeping: nothing may escape a job
            with contextlib.suppress(Exception):
                release_sticky()
            left = [k for k in ks if k not in done and k not in requeue and "ok" not in jstate[k]["entry"]]
            if left:
                lose(e, *verdict(e), left)
            else:  # the job already has its result: say it, change nothing
                log(f"{tag}: problem after the job ended ({type(e).__name__}: {e})")
        return done, requeue

    def refs_of(its):
        return any(it["refs"] for it in its)

    tasks, collected = [], set()

    async def run_group(g):
        # Smaller messages carry the same budget and cooldown. No slot is held during backoff.
        due = max((jstate[k].get("retry_at", 0) for k in g["ks"]), default=0)
        while not stop["reason"] and due > time.monotonic():
            await asyncio.sleep(max(0.0, min(0.5, due - time.monotonic())))
        done, requeue = await one(g)
        for k in g["ks"]:
            if k in done and k not in requeue:
                await end_job(k)
        if requeue:
            per = min([state["batch"]] + [split.pop(k) for k in requeue if k in split])
            for g2 in make_groups(requeue, per):
                tasks.append(asyncio.ensure_future(run_group(g2)))

    async def fail_bad():
        for k in sorted(bad):
            failed.append((k + 1, jobs[k], bad[k]))
            jstate[k]["entry"].update(prompt=jobs[k][:120], ok=False, error=bad[k][:300], kind="fail")
            log(f"{job_tag(k)} FAILED: {bad[k]}")
            await end_job(k)

    groups = make_groups(range(total), first_size, first=True)
    if is_tab(pool) and batching and first_size > 1 and groups:
        # the planner cut the first messages: the run's working size is the largest of them
        first_size = max(len(g["ks"]) for g in groups)
        state["batch"] = first_size
        sizes = [len(g["ks"]) for g in groups]
        if first_size > 1 or len(groups) != total:
            # (prompts with pictures are packed into as few messages as the caps allow, so a run of
            # 4 tabs can have fewer first messages than tabs: the line names the tabs they take)
            log(f"plan: {len(groups)} message(s) for {sum(sizes)} prompt(s) on up to "
                f"{min(tabs_n, len(groups))} tab(s): "
                + ", ".join(str(s) for s in sizes[:40]) + (" ..." if len(sizes) > 40 else "") + " per message")
        with contextlib.suppress(Exception):
            hint = await asyncio.to_thread(smart.suggest_size, smart_dir(), total, tabs_n)
            if hint and hint != first_size:  # advisory only: said, not used
                log(f"plan: the measured speed so far points to {hint} per message for a run like this "
                    "(not used: the split above stays)")
            state["suggest"] = hint
        state["plan"] = sizes[:100]
    if bad:
        tasks.append(asyncio.ensure_future(fail_bad()))
    tasks += [asyncio.ensure_future(run_group(g)) for g in groups]
    try:
        while True:  # groups add smaller ones when Gemini refuses or shortens a batch
            fresh = [t for t in tasks if t not in collected]
            if not fresh:
                break
            collected.update(fresh)
            await asyncio.gather(*fresh)
    finally:  # a cancel, or a BaseException out of one job, must not leave its siblings running
        rest = [t for t in tasks if not t.done()]
        for t in rest:
            t.cancel()
        if rest:
            await asyncio.gather(*rest, return_exceptions=True)
    if batching and state["batch"] < first_size:
        notes.append(f"batching settled on {state['batch']} image(s) per message after Gemini refused "
                     f"or shortened a larger one")
    info = RUN_INFO.get()
    if isinstance(info, dict) and batching:
        info["batch_max"], info["batch_settled"] = first_size, state["batch"]
    if isinstance(info, dict) and smart is not None:  # for the run's log line: the plan and what Health saw
        facts = {"tabs": tabs_n}
        if state.get("plan"):
            facts["plan"] = state["plan"]
        if state.get("suggest"):
            facts["suggest"] = state["suggest"]
        if state.get("resends"):  # prompts sent again after an error reply or a send without a reply
            facts["resends"] = state["resends"]
        if health is not None:
            with contextlib.suppress(Exception):
                facts["health"] = health.snapshot()
        info["smart"] = facts
    if stop["reason"]:
        notes.append(f"queue stopped: {stop['reason']}")
    return saved, failed, notes


def plan_jobs(jobs, refs=None, aspect=None, gif=False, chat_mode=False, parallel=MAX_PARALLEL,
              size="native", resolution=None):
    """Every argument check of a generation, made without opening a connection. Returns the
    settled (aspect, size); anything wrong is a ValueError."""
    from gemini_webapi.constants import IMAGE_ASPECTS

    if not jobs:
        raise ValueError("give at least one prompt")
    if not isinstance(parallel, int) or not 1 <= parallel <= MAX_PARALLEL:
        raise ValueError(f"parallel must be 1-{MAX_PARALLEL}")
    if refs and len(refs) > MAX_REFS:
        raise ValueError(f"at most {MAX_REFS} reference images (the Gemini website's limit), got {len(refs)}")
    for ref in refs or []:
        try:
            found = Path(ref).expanduser().is_file()
        except (TypeError, ValueError, OSError, RuntimeError):  # not a path at all
            found = False
        if not found:
            raise ValueError(f"reference image not found: {ref}")
    size = size or "native"
    if not isinstance(size, str) or size.lower() not in ("4k", *SIZES):  # before it is used as a key
        raise ValueError(f"size must be one of {', '.join(SIZES)}")
    size = size.lower()
    if size == "4k":
        raise ValueError(SIZE_4K_HELP)
    if resolution:
        if gif:
            raise ValueError("resolution applies to images; GIFs come at one size")
        aspect, size = resolve_resolution(resolution, aspect, size if size != "native" else None)
    if gif and size != "native":
        raise ValueError("size applies to images; GIFs always download at full size")
    if aspect and aspect not in IMAGE_ASPECTS:
        raise ValueError(f"aspect must be one of {', '.join(IMAGE_ASPECTS)}")
    if chat_mode and (aspect or gif):
        raise ValueError("aspect and GIF need the Images tool; drop chat mode")
    return aspect, size


CHATS = contextvars.ContextVar("gemweb_chats", default=None)  # the working chats one generate_jobs call made


def check_output(out):
    """Say before any connection is opened that `out` cannot be the output folder: the nearest part
    of the path that exists must be a folder. Nothing is created here."""
    try:
        path = Path(out).expanduser()
        spot = next((p for p in (path, *path.parents) if p.exists()), None)
        wrong = spot is not None and not spot.is_dir()
    except (OSError, RuntimeError, TypeError, ValueError) as e:
        raise ValueError(f"cannot use the output folder {out}: {e}") from None
    if wrong:
        raise ValueError(f"cannot use the output folder {out}: {spot} is a file, not a folder")


async def close_apart(pool):
    """Close a pool in a task of its own: a cancel of the caller cannot stop the close half way."""
    await asyncio.shield(asyncio.ensure_future(pool.close()))


async def generate_jobs(jobs, out, model=None, keep_chat=False, refs=None, thinking=False,
                        aspect=None, gif=False, chat_mode=False, direct=False, verify=False,
                        parallel=MAX_PARALLEL, echo=True, size="native", pool=None, resolution=None,
                        progress=None, on_job=None, items=None, batch_max=None):
    """Shared core for the CLI and the MCP server. Pass `pool` to reuse live connections.
    `resolution` ('WxH' from the table) picks aspect and size in one go. `items` (optional, one
    per job): {refs, edit_of, aspect, size} of that job. Word-for-word (`direct`) runs pack up to
    `batch_max` (default BATCH_DEFAULT) jobs of one aspect into one message (adaptive, see run_queue)."""
    from gemini_webapi.types.image import GeneratedImage

    aspect, size = plan_jobs(jobs, refs, aspect, gif, chat_mode, parallel, size, resolution)
    tab_run = is_tab(pool) if pool is not None else via_mode() in ("tab", "headless")
    early = []  # notes of this call, said before anything was sent
    if tab_run:
        if verify:
            raise ValueError(TAB_VERIFY_TEXT)
        if gif:
            raise ValueError(TAB_GIF_TEXT)
        # the 15 minutes after Google's robot check in a worker tab: no run of any gemweb process sends
        # into a browser meanwhile
        robot_pause_check()
        if size != "native" and not gif:
            # the page hands over the picture as Google made it; a smaller copy would need gemweb's own
            # request, which is refused for a tab picture: one honest note instead of a refused request
            early.append(f"tab mode saves the full-size original: the smaller {size} copy is not available "
                         "here (-s and the smaller -r sizes need --via http)")
            size = "native"
        if model or thinking:  # the caller's own -m / --thinking, not the settings file
            early.append("tab mode never sends a model or a thinking level: the page's mode picker is set "
                         "to Hydrogen, so -m / --thinking (model / thinking) were not used")
    if batch_max is None:
        batch_max = BATCH_DEFAULT
    if isinstance(batch_max, bool) or not isinstance(batch_max, int) or not 1 <= batch_max <= BATCH_MAX:
        raise ValueError(f"batch_max must be 1-{BATCH_MAX}")
    if items is not None and len(items) != len(jobs):
        raise ValueError("items must give one entry per job")
    model = model or default_model()
    thinking = thinking or default_thinking() or False
    image_tool = None if chat_mode else {"aspect": aspect, "format": "gif" if gif else "image"}
    if gif and not keep_chat:
        log("GIFs finish in the background, so this run keeps the chat in your history")
        keep_chat = True
    if verify and not keep_chat:
        log("--verify reads the rendered prompt back from the chat, so this run keeps the chat")
        keep_chat = True
    width = min(parallel, len(jobs))
    shape = (f", {aspect} {size} = {res_str(RESOLUTIONS[aspect][size])}" if aspect and not gif
             else f", {size} (Gemini picks the shape)" if not gif else ", GIF")
    batches = bool(direct and not chat_mode and not gif and not verify and batch_max > 1 and len(jobs) > 1)
    per = batch_max
    if batches and tab_run and os.environ.get("GEMWEB_TAB_SPREAD", "1").strip() != "0":
        per = 0  # group_jobs always emits the actual split, also during planner fallback
    if tab_run:
        route = "headless mode" if getattr(pool, "headless", False) or via_mode() == "headless" else "tab mode"
        log(f"{len(jobs)} job(s), {route}, up to {width} tab(s) at a time{shape}"
            + (", direct prompts" if direct else "")
            + (f", up to {per} per message" if batches and per > 1 else ""))
    else:
        log(f"{len(jobs)} job(s), up to {width} at a time{shape}" + (", direct prompts" if direct else "")
            + (f", up to {per} per message" if batches and per > 1 else ""))

    check_output(out)
    # every request of this run, for its run log line; the MCP server opens the counter before it
    # asks for its pool, so a call that has to sign in first counts that sign-in too
    outer = RUN_REQUESTS.get()
    counter = outer if isinstance(outer, RequestCount) and outer.for_run else RequestCount()
    counter.for_run = False
    counted = RUN_REQUESTS.set(counter)
    info = {}
    noted = RUN_INFO.set(info)
    extra = {}
    if items is not None:
        extra["items"] = items
    if batches:
        extra["batch_max"] = batch_max
    saved = []
    try:
        done, lost, said = await _generate_counted(jobs, out, model, keep_chat, refs, thinking, image_tool,
                                                   direct, verify, parallel, echo, size, pool, width, progress,
                                                   on_job, saved, extra)
        return done, lost, early + list(said)
    finally:
        RUN_REQUESTS.reset(counted)
        RUN_INFO.reset(noted)
        with contextlib.suppress(Exception):  # at most once an hour; old records go after 30 unused days
            await asyncio.to_thread(ChatRecords(RECORDS_DIR).prune)
        if counter.total:
            entry = requests_entry(counter, len(saved))
            if info.get("batch_max"):
                entry.update(batch_max=info["batch_max"], batch_settled=info.get("batch_settled"))
            if info.get("smart"):
                entry["smart"] = info["smart"]
            with contextlib.suppress(Exception):
                await asyncio.to_thread(run_log, entry)
            log(f"requests: {entry['total']} ({', '.join(f'{k} {v}' for k, v in entry['by_kind'].items())})"
                + (f", {entry['per_image']} per image" if entry["per_image"] is not None else "")
                + (f", about {entry['credits_est']} credits" if entry["images"] else ""))


async def _generate_counted(jobs, out, model, keep_chat, refs, thinking, image_tool, direct, verify,
                            parallel, echo, size, pool, width, progress, on_job, saved_out, extra=None):
    """generate_jobs after its checks, inside the run's request counter."""
    from gemini_webapi.types.image import GeneratedImage
    own = pool is None
    if own:
        try:
            pool = await make_pool(width).start(eager=True)
        except Exception as e:
            note_failure(e)
            kind, msg = classify(e)
            raise QueueStop(msg if kind == "stop" else f"could not connect to Gemini: {msg}") from e
    mine, closed = [], False
    mark = CHATS.set(mine)
    try:
        saved, failed, notes = await run_queue(
            pool, jobs, parallel, out, model, not keep_chat,
            tab_module().TabImage if is_tab(pool) else GeneratedImage,
            [str(Path(r).expanduser()) for r in refs or []], thinking, image_tool, direct, verify, echo,
            size, **({} if progress is None else {"progress": progress}),
            **({} if on_job is None else {"on_job": on_job}), **(extra or {}))
        saved_out.extend(saved)
        if is_tab(pool):  # once per run: what the tabs could not find on the page
            notes = list(notes) + pool.take_notes()
        log(f"finished: {len(saved)} file(s) saved, {len(failed)} job(s) failed")
        janitor = getattr(pool, "janitor", None)
        if own:  # the one bounded wait for legacy deletes (only if the old delete list had any) is part of the close
            closed = True
            await close_apart(pool)
            if janitor is not None and janitor.left:
                notes.append(f"{len(janitor.left)} old working chat(s) could not be removed yet; "
                             "gemweb retries on its next run")
        return saved, failed, notes
    finally:
        CHATS.reset(mark)
        if own and not closed:  # an error or a cancel: close at once, the delete list keeps the chats
            pool.patient = False
            await close_apart(pool)


ASPECT_CHOICES = ("1:1", "9:16", "3:4", "4:3", "16:9")  # the website's Images-tool menu


async def gen(argv):
    import argparse

    p = argparse.ArgumentParser(
        prog="gemweb gen",
        description=(
            f"Generate or edit images. Selected route: {via_mode()}. Headless mode needs no extension "
            "or visible Brave window. Each prompt requests one image and is sent word for word. "
            f"Browser mode spreads plain prompts evenly over up to {MAX_PARALLEL} Gemini pages, "
            "several per message once there are more prompts than pages (12 prompts: 3 per "
            f"message, about 1m15s; same aspect only, at most {BATCH_MAX} prompts and {BATCH_MAX_REFS} "
            "different pictures per message). Prompts with pictures are packed into as few messages as "
            "those limits allow, so the variants of one picture go out in one message on one tab "
            "(GEMWEB_SPREAD_REFS=1 spreads them over the tabs like plain prompts). Give all prompts in "
            "one call and leave -p, --batch-max and --no-batch at their defaults."))
    p.add_argument("prompts", nargs="*",
                   help="one or more prompts, one image each (with --edit: short edit instructions)")
    p.add_argument("--prompts-file", help="text file, one prompt per line (blank lines and # skipped)")
    p.add_argument("--items", metavar="FILE",
                   help="JSON file (or - for stdin) with a list of items like the MCP tool: "
                        '[{"prompt": "...", "refs": [...], "edit_of": "...", "aspect": "16:9", '
                        '"size": "1920x1080"}, ...]; mixes new images, edits and sizes in one run')
    p.add_argument("-n", "--count", type=int, default=1, help="repeat every prompt N times")
    p.add_argument("-p", "--parallel", type=int, default=MAX_PARALLEL,
                   help=f"tabs (chats) working at the same time, 1-{MAX_PARALLEL} (default {MAX_PARALLEL}). Tab "
                        "mode: fewer tabs means larger messages and a slower run (12 prompts: -p 4 about "
                        "1m15s; -p 1 is 6 + 6 one after the other in one tab, much slower)")
    p.add_argument("-i", "--image", action="append",
                   help="outside reference picture for every prompt (repeatable, up to 10, or 9 with "
                        "--edit: the image being edited counts); for images gemweb made use --edit")
    p.add_argument("--edit", action="append", metavar="IMAGE",
                   help="edit an image gemweb made: continues the temporary chat that made it and "
                        "attaches the image again (history kept, -i pictures go after it); if that "
                        "chat is gone or gemweb did not make the image, starts a new chat with it "
                        "attached and says why (tab mode: always the tab's own chat, the image "
                        "attached). Repeatable: one chat per image, each gets every "
                        "prompt. Give the change as the prompt ('make it night'), not the original "
                        "prompt. Never batched")
    p.add_argument("-o", "--out", default=str(Path.cwd() / "gemini_web_images"), help="output folder")
    p.add_argument("-m", "--model", default=None,
                   help="model name/id; --via http only (default there: the account's own, Auto; see: "
                        "gemweb.py models). Browser mode ignores it: the page's mode picker is "
                        "set to Hydrogen")
    p.add_argument("--thinking", nargs="?", const="extended", choices=["standard", "extended"], default=None,
                   help="thinking level to send (default: leave the account setting alone); "
                        "--thinking alone = extended, as before; ignored in tab mode")
    p.add_argument("--batch-max", type=int, default=None, metavar="N",
                   help=f"most images per message, 1-{BATCH_MAX}. Default in tab mode: the even spread "
                        f"(prompts divided by tabs, balanced, at most {BATCH_MAX}; GEMWEB_TAB_SPREAD=0 or "
                        f"--via http: {BATCH_DEFAULT}); gemweb splits smaller by itself when Gemini "
                        "refuses or returns fewer, and keeps the size that worked for the rest of the run")
    p.add_argument("--no-batch", dest="batch_max", action="store_const", const=1,
                   help="one image per message (same as --batch-max 1); slower in tab mode once there "
                        "are more prompts than tabs (12 prompts: 1m44s instead of 1m15s)")
    p.add_argument("--keep-chat", action="store_true",
                   help="save the chats to your Gemini history instead of temporary chats")
    p.add_argument("-a", "--aspect", choices=ASPECT_CHOICES,
                   help="aspect ratio for every prompt, the website's Images-tool setting "
                        "(default: Gemini picks; an edit without -a keeps its source image's shape)")
    p.add_argument("-r", "--resolution", metavar="WxH",
                   help="size for every prompt: an exact entry of the table (sets aspect + copy, see: "
                        "gemweb.py sizes) or any WxH as best-effort text, capped at the native ~4.2 MP "
                        "and never upscaled")
    p.add_argument("-s", "--size", default="native", type=str.lower,
                   choices=["native", "2k", "1k", "4k"],
                   help="download copy: native (default) = full original, about 2.7K at 16:9 / 2048 "
                        "at 1:1; 2k/1k = smaller copy resized by Google (--via http only: tab mode "
                        "always saves the full-size original and says so); 4k = not on the website")
    p.add_argument("--gif", action="store_true",
                   help="Images tool Format: GIF (renders in the background; saved chat; one per "
                        "message; not with --edit); not available in tab mode or headless mode")
    p.add_argument("--chat", action="store_true",
                   help="plain chat instead of the Images tool (no aspect/format controls; one per message)")
    p.add_argument("--direct", action="store_true",
                   help="kept for old scripts: prompts are always sent word for word now")
    p.add_argument("--rewrite", action="store_true",
                   help="let Gemini expand and rewrite the prompts (the old non --direct behaviour)")
    p.add_argument("--verify", action="store_true",
                   help="read back the prompt Nano Banana got, save it as <image>.prompt.txt "
                        "(saved chat, one per message; not available in tab mode or headless mode)")
    p.add_argument("--via", choices=VIA_CHOICES, default=None,
                   help="Select headless for the isolated browser, tab for the regular Brave extension, "
                        "or http for the legacy route. If omitted, GEMWEB_VIA takes priority over the saved route.")
    argv = list(argv)
    for i, x in enumerate(argv):
        if x == "--":
            break
        if x == "--thinking" and (i + 1 >= len(argv) or argv[i + 1] not in ("standard", "extended")):
            # the old on/off flag (scripts put it before the prompt): it never takes the next word
            argv[i] = "--thinking=extended"
    a = p.parse_args(argv)

    if a.via:
        global VIA_FLAG
        VIA_FLAG = a.via
    if a.direct and a.rewrite:
        p.error("--direct and --rewrite contradict each other")
    if a.batch_max is not None and not 1 <= a.batch_max <= BATCH_MAX:
        p.error(f"--batch-max must be 1-{BATCH_MAX}")
    prompts = [pr for pr in a.prompts if pr.strip()]  # a blank prompt is no job
    if a.prompts_file:
        # utf-8-sig: Notepad's BOM is not part of the first line. Only real line breaks split:
        # splitlines() would also cut a prompt at U+2028 and its kin, which come with pasted text.
        for line in re.split(r"\r\n|\r|\n", Path(a.prompts_file).read_text(encoding="utf-8-sig")):
            if line.strip() and not line.lstrip().startswith("#"):
                prompts.append(line.strip())
    file_items = None
    if a.items:
        try:
            text = sys.stdin.read() if a.items == "-" else Path(a.items).read_text(encoding="utf-8-sig")
            file_items = json.loads(text)
        except (OSError, ValueError) as e:
            p.error(f"--items: cannot read a JSON list ({type(e).__name__}: {e})")
    if not prompts and not file_items:
        p.error("give at least one prompt, --prompts-file or --items")
    if a.edit and not prompts:
        p.error("--edit needs the change as a prompt, e.g. gen \"make it night\" --edit image.png")
    if a.edit and a.gif:
        p.error("edits make still images; drop --gif")
    count = max(1, a.count)
    size_text = None
    resolution = a.resolution
    if resolution:
        key = str(resolution).lower().replace("×", "x").replace(" ", "")
        if key not in resolution_options():  # not an exact table entry: best-effort size text per prompt
            if not re.fullmatch(r"[1-9][0-9]{2,3}x[1-9][0-9]{2,3}", key):
                p.error("-r must be WIDTHxHEIGHT, e.g. 1920x1080 (see: gemweb.py sizes)")
            size_text, resolution = key, None
    raw = []
    if a.edit:
        for target in a.edit:
            if not _readable_file(target):
                p.error(f"edit image not found: {target}")
            raw += [{"prompt": pr, "edit_of": target} for pr in prompts]
    else:
        raw += [{"prompt": pr} for pr in prompts]
    if size_text:
        for entry in raw:
            entry["size"] = size_text
    jobs, items, notes = [], None, []
    try:
        if raw:
            j1, i1, n1 = settle_items(raw, a.image, a.aspect, count, a.gif)
            jobs, items, notes = j1, i1, n1
        if file_items is not None:
            try:
                j2, i2, n2 = settle_items(file_items, a.image, a.aspect, count, a.gif)
            except ValueError as e:
                p.error(f"--items: {e}")
            jobs, items, notes = jobs + j2, (items or []) + i2, notes + n2
    except ValueError as e:
        p.error(str(e))
    if not items_matter(items):
        items = None
    for note in notes:
        log(f"note: {note}")
    try:
        saved, failed, notes = await generate_jobs(
            jobs, a.out, a.model, a.keep_chat, a.image, a.thinking or False, a.aspect, a.gif, a.chat,
            not a.rewrite, a.verify, a.parallel, size=a.size, resolution=resolution,
            **({} if items is None else {"items": items}),
            **({} if a.batch_max is None else {"batch_max": a.batch_max}))
    except ValueError as e:
        p.error(str(e))
    except (QueueStop, LocalError) as e:
        log(f"FAILED: {e}")
        return 1
    for note in notes:
        log(f"note: {note}")
    for idx, _, err in failed:
        log(f"job {idx}: {err}")
    return 0 if not failed else (2 if saved else 1)


# ---------------------------------------------------------------- usage (on demand only)

async def usage_cmd(argv):
    """`usage`: the credits left, read on demand with ONE request on the (saved) session. gemweb
    never reads usage on its own."""
    pool = Pool(1)
    pool.sweeps = False
    try:
        await pool.start()
        lines = usage_lines(await asyncio.wait_for(read_usage(pool.clients[0]), 60))
    except (QueueStop, ValueError) as e:
        log(f"FAILED: {e}")
        return 1
    except Exception as e:
        log(f"FAILED: {classify(e)[1]}")
        return 1
    finally:
        await close_apart(pool)
    for line in lines:
        print(line)
    return 0


# ---------------------------------------------------------------- doctor

def doctor_lines(cookies, held=None, now=None):
    """The doctor lines that read local files only (no request, no usage read): saved session,
    backoff, last run's request count, batching, model, chat records. Returns a list of
    (good or None, text): None is an information line, False a problem."""
    now = time.time() if now is None else now
    index = os.environ.get("GEMINI_ACCOUNT_INDEX", "0")
    out = []
    entry = load_session(fingerprint(cookies), index)
    if entry:
        age = now - float(entry.get("saved_at") or 0)
        address = entry.get("account_address")
        out.append((None, f"saved session (one open tab): saved {age / 3600:.1f} h ago for account {index}"
                          + (f" ({mask_address(address)})" if address else "")
                          + "; reused by every run, re-signed only when Google rejects it"))
    else:
        out.append((None, "no saved session yet: the next run loads the Gemini page once and saves it"))
    if held:
        out.append((False, "backoff: " + backoff_message(held)))
    else:
        data = read_json(BACKOFF_FILE)
        if isinstance(data, dict) and isinstance(data.get("until"), (int, float)):
            level = int(data.get("level") or 0)
            at = data.get("at")
            when = (dt.datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M")
                    if isinstance(at, (int, float)) else "?")
            free = dt.datetime.fromtimestamp(data["until"] + level * BACKOFF_DECAY).strftime("%H:%M")
            out.append((True, f"backoff: none in force (last {when}, {data.get('reason') or 'unknown'}, level "
                              f"{level}; fully forgiven by {free})"))
        else:
            out.append((True, "backoff: none in force (never tripped)"))
    rows = []
    try:
        lines = RUN_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("requests") is True:
            rows.append(row)
    if rows:
        last = rows[-1]
        kinds = ", ".join(f"{k} {v}" for k, v in sorted((last.get("by_kind") or {}).items()))
        if last.get("images"):
            out.append((None, f"last run {str(last.get('at', '?')).replace('T', ' ')[:16]}: {last.get('total')} "
                              f"requests for {last.get('images')} images ({last.get('per_image')} per image; {kinds}), "
                              f"about {last.get('credits_est')} credits (local estimate, no usage read)"))
        else:
            out.append((None, f"last run {str(last.get('at', '?')).replace('T', ' ')[:16]}: {last.get('total')} "
                              "requests, no images (failed or cancelled run)"))
        recent = rows[-10:]
        if len(recent) >= 2:
            total = sum(int(r.get("total") or 0) for r in recent)
            images = sum(int(r.get("images") or 0) for r in recent)
            ups = sum(int((r.get("by_kind") or {}).get("up") or 0) for r in recent)  # edits and references
            target = (f"target {(2 * images + ups) / images:.2f}: 2 per image plus {ups} "
                      f"upload{'' if ups == 1 else 's'} of edits and references" if ups and images else "target 2")
            out.append((None, f"last {len(recent)} runs: {total} requests for {images} images"
                              + (f" ({total / images:.2f} per image, {target})" if images else "")))
    else:
        out.append((None, "no run logged yet"))
    settled = next((r.get("batch_settled") for r in reversed(rows) if r.get("batch_settled")), None)
    out.append((None, f"batching: up to {BATCH_DEFAULT} images per message"
                      + (f"; last run settled on {settled}" if settled and settled < BATCH_DEFAULT else "")))
    model, thinking = default_model(), default_thinking()
    if model is None and thinking is None and THINKING_LEVEL is None:
        out.append((None, "model: account default, thinking level untouched (override: -m, --thinking)"))
    else:
        out.append((None, f"model: {model or 'account default'}, thinking "
                          f"{thinking or (f'level {THINKING_LEVEL}' if THINKING_LEVEL is not None else 'untouched')}"
                          " (settings.json model / thinking; override per run: -m, --thinking)"))
    who = session_who(cookies.get("__Secure-1PSID"))
    mine, other, chats, size, newest = 0, 0, set(), 0, None
    try:
        files = list(RECORDS_DIR.glob("img-*.json"))
    except OSError:
        files = []
    for f in files:
        try:
            st = f.stat()
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        size += st.st_size
        if rec.get("who") is not None and rec.get("who") != who:
            other += 1
            continue
        mine += 1
        chats.add(rec.get("cid"))
        newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
    if mine or other:
        ago = "" if newest is None else (f", newest {max(0, now - newest) / 60:.0f} min ago" if now - newest < 5400
                                         else f", newest {(now - newest) / 3600:.1f} h ago")
        out.append((None, f"chat records for edits: {mine} images in {len(chats)} chats ({size / 1e6:.1f} MB){ago}"
                          + (f" (+{other} from another sign-in, left alone)" if other else "")))
    else:
        out.append((None, "chat records for edits: none yet"))
    return out


async def doctor(argv):
    """Health check: environment, patches, cookies, account, slots, recent failures.
    Uses no image quota unless --live is given."""
    live = "--live" in argv
    ok = True
    if "--via" in argv:
        global VIA_FLAG
        VIA_FLAG = "".join(argv[argv.index("--via") + 1:argv.index("--via") + 2])
    try:
        if via_mode() == "headless":
            return await headless_module().command(sys.modules[__name__], "doctor", argv)
        tab = via_mode() == "tab"
    except ValueError as e:
        print(f"gemweb doctor: {e}")
        return 1

    def check(good, label, detail=""):
        nonlocal ok
        ok &= bool(good)
        print(f"  [{'ok' if good else '!!'}] {label}{(': ' + detail) if detail else ''}")

    print("gemweb doctor")
    check(Path(sys.executable).resolve() == VENV_PY.resolve(), "vetted environment", str(VENV_PY))
    try:
        from gemini_webapi import constants as C
        patched = all(hasattr(C, n) for n in ("account_url", "with_authuser", "image_tool_content"))
        check(patched, "local library patches (account, authuser, Images tool)")
    except Exception as e:
        check(False, "library import", str(e))
        return 1
    try:
        cookies = json.loads(read_text(COOKIES))["cookies"]
        missing = [n for n in IMPORTANT if n not in cookies]
        check(not missing, f"cookies.json ({len(cookies)} cookies, session {fingerprint(cookies)})",
              ("missing " + ", ".join(missing)) if missing else "")
    except Exception as e:
        check(False, "cookies.json", f"{e}. Run: python gemweb.py cookie-ui")
        return 1
    age = feed_age()
    if cookies_source() == FEED_SOURCE:
        when = "never" if age is None else f"{age / 60:.0f} min ago" if age < 5400 else f"{age / 3600:.1f} h ago"
        print(f"  [..] sign-in fed by the gemweb browser extension; last hand-over {when}"
              + ("" if age is not None and age < 1800 else ". Chrome closed? gemweb uses the last values"))
        refused = feed_refused()
        if refused:
            print(f"  [..] {refused} hand-overs from another browser or profile were refused in the last hour "
                  "(the extension runs in two places, or one of them was reset). Click Send now in the one "
                  "gemweb should use, and remove the extension from the other")
    else:
        print("  [..] sign-in saved by hand (set-cookie / cookie-ui)"
              + ("" if age is None else "; the Chrome feed is paused until you click Send now in the extension"))
    print(f"  [..] account index {os.environ.get('GEMINI_ACCOUNT_INDEX', '0')} "
          f"(gemini.google.com/u/{os.environ.get('GEMINI_ACCOUNT_INDEX', '0')}/)")
    busy = busy_slots()
    print(f"  [..] account slots busy: {busy}/{MAX_PARALLEL}")
    listed = trash_list()
    waiting = [e for e in listed if e["who"] == fingerprint(cookies)]
    stuck = sum(e["tries"] >= TRASH_MAX_TRIES for e in waiting)
    print(f"  [..] old working chats waiting to be deleted: {len(waiting)} ({stuck} stuck after "
          f"{TRASH_MAX_TRIES} failed tries; new runs use temporary chats and add none)")
    held = backoff_state()
    for good, text in doctor_lines(cookies, held):  # local files only: no request, no usage read
        if good is None:
            print(f"  [..] {text}")
        else:
            check(good, text)
    if len(listed) > len(waiting):  # made under other cookies: only that sign-in may delete them
        print("  [..] working chats that belong to another sign-in, left alone: "
              f"{len(listed) - len(waiting)}")
    try:
        if held:  # a request would be refused locally anyway
            raise Backoff(backoff_message(held))
        if tab:
            pool = make_pool(1)
            pool.bridge.wait = TAB_DOCTOR_WAIT
            try:
                await pool.start()
            except QueueStop as e:
                check(False, "tab bridge", str(e))
                pool = None
            if pool is not None:
                check(True, f"tab bridge: connected (extension {pool.bridge.info.get('ext_version', '?')}, up to "
                            f"{pool.bridge.info.get('tabs_max', '?')} tabs)")
                if "--pin" in argv or "--unpin" in argv:
                    print("  [..] --pin and --unpin read the account through the old path: add --via http")
                if live:
                    out = PRIVATE / "doctor"
                    saved, failed, _ = await generate_jobs(
                        ["A single green apple on a white table, soft daylight."], out, direct=True,
                        aspect="1:1", parallel=1, echo=False, pool=pool)
                    check(saved and not failed, "live generation", saved[0] if saved else failed[0][2])
                await pool.close()
        else:
            pool = Pool(1)
            pool.pinned = False  # the pin is reported below, and --pin must work under a wrong one
            await pool.start()
            c = pool.clients[0]
            status = getattr(c, "account_status", None)
            name = getattr(status, "name", str(status))
            check(name not in ("UNAUTHENTICATED", "None"), "signed in", f"account status {name}")
            # a page showed it less than a day ago (this sign-in, or the saved session's); else the page is read
            number, found = os.environ.get("GEMINI_ACCOUNT_INDEX", "0"), trusted_address(c)
            if found is None:  # the sign-in did not show it, or that was over a day ago: ask the page
                try:
                    found = await asyncio.wait_for(account_address(c), 60)
                except Exception as e:
                    print(f"  [..] could not read this account's address ({type(e).__name__})")
            if "--unpin" in argv:
                await asyncio.to_thread(save_pin, None)
                print("  [..] account pin removed")
            if "--pin" in argv:
                if found:  # with the number it was read on (a one-off --account may differ from the default)
                    await asyncio.to_thread(save_pin, found, number)
                else:
                    check(False, "pin the account", "the page did not show this account's address")
            pin = wanted_address()
            chosen = address_arg(os.environ.get("GEMWEB_ADDRESS")) is not None  # --account <address>
            if found and pin:
                check(found == pin, f"account {number} is {mask_address(found)}",
                      ("chosen by address" if chosen else "pinned") if found == pin else
                      f"but {'this run asked for' if chosen else 'gemweb is pinned to'} {mask_address(pin)}; "
                      "nothing will be generated until that is fixed")
            elif found:
                print(f"  [..] account {number} is {mask_address(found)} (not pinned; to lock gemweb to it: "
                      "python gemweb.py doctor --pin)")
            elif pin:
                check(False, "pinned account", "could not be confirmed")
            if live and pin and found != pin:
                live = False  # never generate on an account the pin does not allow
            print(f"  [..] requests so far: {PROCESS_REQUESTS.total}"
                  + (f" ({', '.join(f'{k} {v}' for k, v in sorted(PROCESS_REQUESTS.by_kind.items()))})"
                     if PROCESS_REQUESTS.total else " (the saved session was reused)"))
            if live:
                out = PRIVATE / "doctor"
                saved, failed, _ = await generate_jobs(
                    ["A single green apple on a white table, soft daylight."], out, direct=True,
                    aspect="1:1", parallel=1, echo=False, pool=pool)
                check(saved and not failed, "live generation", saved[0] if saved else failed[0][2])
            await pool.close()
    except Backoff as e:
        if held:
            print("  [..] connect check skipped while the backoff holds")
        else:
            check(False, "connect to Gemini", str(e))
    except Exception as e:
        kind, msg = classify(e)
        check(False, "connect to Gemini", msg)
    recent = []
    try:
        lines = RUN_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a torn or foreign line must not break the health check
        if isinstance(row, dict) and not row.get("requests"):  # request count lines are not jobs
            recent.append(row)
    if recent:
        fails = [r for r in recent if not r.get("ok")]
        print(f"  [..] last {len(recent)} jobs: {len(recent) - len(fails)} ok, {len(fails)} failed")
        for r in fails[-3:]:
            print(f"       {r.get('at', '?')}  {str(r.get('error', ''))[:110]}")
    print("healthy" if ok else "problems found")
    return 0 if ok else 1


# ---------------------------------------------------------------- MCP (stdio JSON-RPC)

MCP_MAX_JOBS = 100    # jobs per call (prompts x count)
MCP_BACKGROUND_OVER = 8  # a call with more jobs than this answers at once with a job id (check_job)
MCP_KEEP_JOBS = 50    # finished background jobs the server remembers
CHECK_WAIT_MAX = 50   # seconds one check_job call may wait for the next image
MCP_EXIT_WAIT = 1800  # seconds the server lets running calls finish once stdin has closed
POOL_IDLE = 600  # close idle connections after 10 minutes (cookies are saved first)
USAGE_CACHE = 60  # seconds check_usage answers from its last read instead of asking again
USAGE_WAIT = 180  # seconds check_usage waits for a free connection plus its one request
ITEM_SIZE_PATTERN = r"^(native|[1-9][0-9]{2,3}x[1-9][0-9]{2,3})$"
ITEM_FIELDS = ("prompt", "refs", "edit_of", "aspect", "size")
ITEM_EDGE = (480, 4096)  # pixels per edge a requested size may name

ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "prompt": {
            "type": "string", "minLength": 1,
            "description": (
                "New image: the complete, detailed prompt, written by you, sent word for word. "
                "Edit (with edit_of): only the change, in one short sentence, e.g. 'make it night, "
                "keep everything else'.")},
        "refs": {
            "type": "array", "items": {"type": "string"}, "maxItems": MAX_REFS,
            "description": (
                "Absolute paths of OUTSIDE reference pictures for this item only (the user's own "
                "images, screenshots, other files), up to 10. Not for images generate_image made: "
                "use edit_of for those. Say in the prompt how to use them ('the person from the "
                "reference, in a new pose').")},
        "edit_of": {
            "type": "string", "minLength": 1,
            "description": (
                "Absolute path of an image generate_image saved earlier (a path it returned). The "
                "item then edits that image in the Gemini chat that made it, with the image attached "
                "again (refs go after it, 9 at most). Pass the newest file for an edit of an "
                "edit. Two items with the same edit_of: the first continues the chat, the second is "
                "an alternative in a new chat. If the chat is gone, or the image was not made by "
                "gemweb, a new chat starts with the image attached and the reply says so.")},
        "aspect": {
            "type": "string", "enum": list(ASPECT_CHOICES),
            "description": (
                "Shape of this image (the website's Images-tool setting). Left out: the call's "
                "aspect_ratio, else the shape implied by size, else (for an edit) the shape of the "
                "edit_of image, else Gemini picks.")},
        "size": {
            "type": "string", "pattern": ITEM_SIZE_PATTERN,
            "description": (
                "Requested pixel size, WIDTHxHEIGHT (e.g. 1920x1080, 2720x1530), or native "
                "(default: the largest the website makes for the shape). Best effort: written into "
                "the item's line for Gemini. Above the native ceiling (about 4.2 MP: 16:9 "
                "2720x1530, 1:1 2048x2048, 4:3 2336x1752, 3:4 1752x2336, 9:16 1530x2720) the "
                "image comes back at native and the reply says so; nothing is upscaled. With no "
                "aspect, a size whose shape matches one of the five aspects sets it.")},
    },
    "required": ["prompt"],
}

TOOLS = [
    {
        "name": "generate_image",
        "description": (
            "Make or edit images with Nano Banana on the signed-in Gemini website account (the account "
            "set in gemweb). YOU write every prompt: give each item a complete, detailed prompt (subject, "
            "composition, style, lighting, colours, text to render, what to avoid). It is sent word for "
            "word and Gemini does not plan, expand or rewrite it, so a short prompt gives a plain picture. "
            "Use the configured browser route. Headless starts on demand and needs no extension. "
            "Only tab mode uses the Brave extension. Leave out model and thinking in both browser modes.\n"
            "Send ALL images of one request in ONE call, as a list of items (one item = one image; count "
            "repeats every item). Do not split a request into several calls and do not think about "
            "batching: gemweb packs the items into multi-image messages and parallel chats itself, which "
            "is faster and cheaper than one call per image.\n"
            "Edit or new image: a change to an image this tool made (\"make it night\", \"fix the hands\", "
            "\"same but wider\") is an edit: give that item edit_of = the path generate_image returned, and "
            "a short edit instruction as its prompt, not the original prompt. A new subject, \"another "
            "one\", \"more like this\" or \"a variation\" is a new item (the prompt again, or count), never "
            "edit_of. Which image: the newest one generate_image returned in this conversation, unless the "
            "user names or numbers one (paths come back in item order); for an edit of an edit, the newest "
            "file of the chain; ask when it is unclear. An edit continues the image's chat and attaches "
            "the image again, so Gemini changes exactly that picture. Use refs only for outside pictures "
            "(the user's own images, screenshots, other files), never for gemweb's own results: a ref "
            "starts from scratch, edit_of keeps the chat. Items with refs go in the same one call: "
            "several variants of one picture are several items with the same ref, and a picture several "
            "items share (a style reference) is attached once. In a prompt, name its pictures as \"the "
            "supplied image\" or \"the FIRST / SECOND supplied image\", in the order of that item's refs.\n"
            "Per item: aspect picks the shape (1:1, 9:16, 3:4, 4:3, 16:9; left out = Gemini picks), size "
            "asks for a pixel size such as 1920x1080. The website tops out at about 4.2 MP per shape "
            "(16:9 2720x1530, 1:1 2048x2048, 4:3 2336x1752, 3:4 1752x2336, 9:16 1530x2720) and cannot do "
            "4K: larger sizes come back at that native size and the reply says so. Nothing is ever "
            "upscaled.\n"
            f"Up to {MCP_MAX_JOBS} images per call (items x count). Paths come back in item order. A call "
            f"with up to {MCP_BACKGROUND_OVER} images waits and returns the paths (with a progress token, one "
            f"notification per finished image); more than {MCP_BACKGROUND_OVER} answers at once with a job id: "
            "call check_job with it to collect the paths. background=true/false overrides that.\n"
            "Read the notes in the reply and tell the user each fallback note in one line with its reason: "
            f"an edit that says '{EDIT_FALLBACK_WORDS}', a size that came back "
            "at native, or a smaller copy saved because the original was unavailable. gemweb retries "
            "explicit transient errors within one budget per prompt. Never repeat a request marked "
            "'delivery uncertain' or 'refused by Gemini'. Check an uncertain result with the owner first. "
            "If an error says 'dropped this prompt', reword it before a new attempt. "
            "Only retry a failed item when its error clearly allows that. When the "
            "reply says the queue stopped (Google's image step is not drawing, a usage limit, Google's "
            "robot check, a 15 minute pause), do not call again in a loop: tell the user. "
            "A failed line names the job, and its item when count repeats items."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array", "minItems": 1, "maxItems": MCP_MAX_JOBS,
                    "items": {"anyOf": [ITEM_SCHEMA, {"type": "string", "minLength": 1}]},
                    "description": (
                        "The images of this request, ALL in this one call: one item per image, in the "
                        "order you want the paths back. An item is an object {prompt, refs?, edit_of?, "
                        "aspect?, size?} or just a prompt string. gemweb batches them itself. Use items "
                        "or the older prompts, not both.")},
                # ---- kept from the old shape (backward compatible) ----
                "prompts": {
                    "type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MCP_MAX_JOBS,
                    "description": (
                        "Older shape: one image per prompt, all sharing aspect_ratio / resolution / "
                        "input_images. Prefer items. Use items or prompts, not both.")},
                "count": {
                    "type": "integer", "minimum": 1, "maximum": MCP_MAX_JOBS,
                    "description": f"Repeat every item this many times (items x count <= {MCP_MAX_JOBS}). "
                                   "With edit_of, the first repeat continues the chat, the others are "
                                   "alternatives in new chats."},
                "aspect_ratio": {
                    "type": "string", "enum": list(ASPECT_CHOICES),
                    "description": "Default aspect for items that give none."},
                "resolution": {
                    "type": "string", "enum": sorted(resolution_options(),
                                                     key=lambda k: (resolution_options()[k][0], k)),
                    "description": "Older shape: one exact size from the measured table for every item "
                                   "(sets aspect and download copy together). Options by aspect:\n"
                                   + resolution_table()},
                "input_images": {
                    "type": "array", "items": {"type": "string"}, "maxItems": MAX_REFS,
                    "description": "Outside reference pictures attached to EVERY item (absolute paths, up "
                                   "to 10, counted together with each item's own refs). Not for images "
                                   "generate_image made: use edit_of."},
                "size": {
                    "type": "string", "enum": ["native", "2k", "1k"],
                    "description": "Download copy for the whole call. native (default): Google's full "
                                   "original, about 2.7K at 16:9, 2048x2048 at 1:1. 2k/1k: smaller copies "
                                   "Google resizes (long edge 2048/1024); browser mode saves the "
                                   "full-size original instead and the reply says so. "
                                   "For a requested pixel size per image use the item's size. The website "
                                   "cannot do 4K."},
                "format": {"type": "string", "enum": ["image", "gif"],
                           "description": "gif: not available in either browser mode, leave it out. (The "
                                          "old way: animated, takes a few minutes, saved chat, one per "
                                          "message, no edit_of.)"},
                "direct": {"type": "boolean",
                           "description": "Word for word (default true). false lets Gemini expand the "
                                          "prompt; only when the user asks for that."},
                "verify": {"type": "boolean",
                           "description": "Not available in either browser mode, leave it out. "
                                          "Read back the prompt Nano Banana got and report how close it is. "
                                          "Runs those items one per message in a saved chat (slower)."},
                "output": {"type": "string", "description": "Output folder. Defaults to ./gemini_web_images/."},
                "model": {"type": "string",
                          "description": "Leave out. Browser mode ignores it: the page's mode picker "
                                         "is set to Hydrogen, and the reply says so when a model was given."},
                "thinking": {"type": "string", "enum": ["standard", "extended"],
                             "description": "Leave out. Browser mode ignores it and the reply "
                                            "says so."},
                "background": {"type": "boolean",
                               "description": "true: answer at once with a job id and collect the paths "
                                              "with check_job. false: wait for every image. Default: "
                                              f"true for more than {MCP_BACKGROUND_OVER} images."},
            },
        },
    },
    {
        "name": "list_resolutions",
        "description": "Show every aspect ratio and the exact resolution the Gemini website returns "
                       "for native, 2k and 1k (measured). Pick one for generate_image's resolution.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "check_job",
        "description": "Report on a background generate_image job: how many images are done, the file "
                       "paths finished since your last check, any failures, and whether it is still "
                       "running. Each finished image is listed as soon as it is saved. Without job_id it "
                       "lists the jobs of this server.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "The id generate_image returned."},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": CHECK_WAIT_MAX,
                                 "description": "Wait up to this long for the next image instead of "
                                                "answering at once when there is nothing new (default 0)."},
                "all": {"type": "boolean", "description": "List every saved file, not only the new ones."},
            },
        },
    },
    {
        "name": "cancel_job",
        "description": "Stop a background generate_image job. Files already saved are kept; jobs not "
                       "started yet are not generated.",
        "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}},
                        "required": ["job_id"]},
    },
    {
        "name": "check_usage",
        "description": "Credits left on the Gemini plan (5-hour window and weekly). Sends ONE request on "
                       "the open connection; gemweb never reads usage on its own. Answers from a "
                       f"{USAGE_CACHE}-second cache when asked again right away.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _readable_file(path):
    try:
        p = Path(path).expanduser()
        return p.is_file() and os.access(p, os.R_OK)
    except (TypeError, ValueError, OSError, RuntimeError):
        return False


SOURCE_SHAPE_TOLERANCE = 0.05  # |log(ratio) - log(shape)| up to which an edit's source counts as that shape


def source_shape(path):
    """The website shape (one of ASPECT_CHOICES) of an image file, read from its header (no
    request), or None when it is unreadable or far from all five."""
    try:
        with open(Path(path).expanduser(), "rb") as fh:
            wh = image_dims(fh.read(4 * 1024 * 1024))
        if not wh or not all(wh):
            return None
        near, dist = _batch_shape_of(*wh)
        return near if dist <= SOURCE_SHAPE_TOLERANCE and near in ASPECT_CHOICES else None
    except Exception:
        return None


def settle_items(raw, input_images=None, aspect=None, count=1, gif=False):
    """The items of a call (MCP items, CLI --items / --edit), checked before anything is sent.
    raw: a list of prompt strings or {prompt, refs?, edit_of?, aspect?, size?} (one string or
    one object counts as a list of one). Returns (jobs, items, notes): one job prompt and one
    item per image, repeats of an item next to each other. ValueError names the item."""
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ValueError("items must be a non-empty list of prompts or {prompt, ...} objects")
    if type(count) is not int or not 1 <= count <= MCP_MAX_JOBS:
        raise ValueError(f"count must be a whole number from 1 to {MCP_MAX_JOBS}")
    if len(raw) * count > MCP_MAX_JOBS:
        raise ValueError(f"at most {MCP_MAX_JOBS} images per call (items x count)")
    base_refs = list(input_images or [])
    jobs, items, notes = [], [], []
    for n, entry in enumerate(raw, 1):
        if isinstance(entry, str):
            entry = {"prompt": entry}
        if not isinstance(entry, dict):
            raise ValueError(f"item {n}: must be a prompt string or an object with a prompt")
        for key in entry:
            if key not in ITEM_FIELDS:
                raise ValueError(f"item {n}: unknown field {key!r}")
        prompt = entry.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"item {n}: prompt must be a non-empty string")
        refs = entry.get("refs")
        if refs is None:
            refs = []
        if isinstance(refs, str):
            refs = [refs]
        if not isinstance(refs, list) or not all(isinstance(r, str) and r for r in refs):
            raise ValueError(f"item {n}: refs must be a list of file paths")
        for ref in refs:
            if not _readable_file(ref):
                raise ValueError(f"item {n}: reference image not found: {ref}")
        if len(base_refs) + len(refs) > MAX_REFS:
            raise ValueError(f"item {n}: more than {MAX_REFS} reference pictures (input_images + refs)")
        edit_of = entry.get("edit_of")
        if edit_of is not None:
            if not isinstance(edit_of, str) or not edit_of.strip():
                raise ValueError(f"item {n}: edit_of must be the path of an image gemweb saved")
            if not _readable_file(edit_of):
                raise ValueError(f"item {n}: edit_of not found: {edit_of}")
            if gif:
                raise ValueError("edits make still images; drop format gif")
            edit_of = os.path.expanduser(edit_of)
            others = len(edit_attachments(edit_of, base_refs + [str(Path(r).expanduser()) for r in refs])) - 1
            if others + 1 > MAX_REFS:  # what run_queue sends: the image first, each other picture once
                raise ValueError(f"item {n}: an edit carries at most {MAX_REFS} attachments, the image being "
                                 f"edited plus {MAX_REFS - 1} reference pictures; got {others} reference pictures")
        asp = entry.get("aspect")
        if asp is not None and asp not in ASPECT_CHOICES:
            raise ValueError(f"item {n}: aspect must be one of {', '.join(ASPECT_CHOICES)}")
        size = entry.get("size")
        wh = None
        if size is not None:
            if not isinstance(size, str) or not re.fullmatch(ITEM_SIZE_PATTERN, size.strip().lower()):
                raise ValueError(f"item {n}: size must be WIDTHxHEIGHT, e.g. 1920x1080, or native")
            size = size.strip().lower()
            if size != "native":
                w, h = (int(x) for x in size.split("x"))
                if not (ITEM_EDGE[0] <= w <= ITEM_EDGE[1] and ITEM_EDGE[0] <= h <= ITEM_EDGE[1]):
                    raise ValueError(f"item {n}: size must be WIDTHxHEIGHT, e.g. 1920x1080, or native "
                                     f"(each edge {ITEM_EDGE[0]} to {ITEM_EDGE[1]})")
                wh = (w, h)
            else:
                size = None
        shape = None
        if wh:
            near, dist = _batch_shape_of(*wh)
            shape = near if dist <= 0.01 else None
        chosen = asp or aspect or shape
        if chosen is None and edit_of is not None:  # an edit with no shape asked keeps its source's shape
            chosen = source_shape(edit_of)
        if wh and chosen:
            aw, ah = BATCH_NATIVE[chosen]
            if abs(_batch_math.log(wh[0] / wh[1]) - _batch_math.log(aw / ah)) > BATCH_ASPECT_TOLERANCE:
                notes.append(f"item {n}: size {wh[0]}x{wh[1]} does not match aspect {chosen}; the shape follows aspect")
                wh, size = None, None
        if wh:
            cap = BATCH_NATIVE.get(chosen) if chosen else None
            if cap and (wh[0] > cap[0] or wh[1] > cap[1]):
                notes.append(f"item {n}: {wh[0]}x{wh[1]} is above the website's native {cap[0]}x{cap[1]} for "
                             f"{chosen}; it comes back at {cap[0]}x{cap[1]} (never upscaled)")
                size = f"{cap[0]}x{cap[1]}"
            elif cap is None and wh[0] * wh[1] > 2720 * 1530:
                cw, ch, _, _ = batch_clamp_size(wh[0], wh[1])
                notes.append(f"item {n}: {wh[0]}x{wh[1]} is above the website's native size of about 4.2 MP; "
                             f"it comes back at about {cw}x{ch} (never upscaled)")
                size = f"{cw}x{ch}"
        item = {"refs": [str(Path(r).expanduser()) for r in refs], "edit_of": edit_of,
                "aspect": chosen, "size": size}
        for _ in range(count):
            jobs.append(prompt.strip())
            items.append(dict(item, refs=list(item["refs"])))
    return jobs, items, notes


def items_matter(items):
    """Whether any item carries more than its prompt (else the old call shape is used: items=None)."""
    return any(it.get("refs") or it.get("edit_of") or it.get("aspect") or it.get("size") for it in items or [])


JOB_NAME = re.compile(r"_j(\d+)_\d+(?:-\d+)?\.[a-z]+$")


def in_job_order(paths):
    """Saved paths in item order (gemweb names every file ..._j<job>_<n>.ext); others keep their place last."""
    def key(p):
        m = JOB_NAME.search(Path(str(p)).name)
        return int(m.group(1)) if m else float("inf")
    return sorted(paths, key=key)


def arg_text(name, value):
    """An optional MCP text argument: None when it was left out, a string otherwise."""
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def arg_flag(name, value, default):
    """An optional MCP switch: only true or false count, leaving it out means the default."""
    if value is None:
        return default
    if value is not True and value is not False:
        raise ValueError(f"{name} must be true or false")
    return value


class Seat:
    """One pool in the MCP service together with the number of calls running on it."""

    def __init__(self, pool):
        self.pool, self.calls, self.retired = pool, 0, False


class Service:
    """Keeps a warm connection pool on its own event loop, so tool calls skip the login, run
    concurrently, and the stdin reader stays free to answer pings and cancellations."""

    seat = None  # the Seat of the pool in service

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.pool = None
        self.lock = asyncio.Lock()
        self.users = 0
        self.closing = set()  # pools on their way out: each close is a task of its own
        self.jobs = {}        # background jobs by id (check_job, cancel_job)
        self.usage_seen = None  # (monotonic time, usage_info) of the last check_usage read
        self.upkeep = None  # the reaper's task, so shutdown can end it
        self.submit(self._reaper())

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def _retire_if_resigned(self):
        """cookies.json now holds another sign-in (Chrome signed out and in again, or a new save by
        hand): no later call gets this pool, and it closes once the calls on it have ended."""
        pool = self.pool
        if pool is None or not getattr(pool, "started_psid", None):
            return
        try:
            saved = json.loads(await asyncio.to_thread(read_text, COOKIES)).get("cookies") or {}
            psid = saved.get("__Secure-1PSID") if isinstance(saved, dict) else None
        except Exception:
            return  # unreadable or mid-write: decide next time
        if not psid or psid == pool.started_psid or pool is not self.pool:
            return
        log("cookies.json holds another sign-in: the next call connects with it")
        seat = self.seat
        self.pool = self.seat = None
        if seat is not None and seat.pool is pool and seat.calls > 0:
            seat.retired = True  # _leave closes it when its last call ends
        else:
            self._close_later(pool)

    async def _get_pool(self):
        async with self.lock:
            await self._retire_if_resigned()
            if self.pool is None:
                await self._find_account()
                self.pool = await make_pool(MAX_PARALLEL).start(eager=True)
            self.users += 1  # every call in flight, whichever pool it runs on
            return self.pool

    async def _find_account(self):
        """mcp --account <address>: look up that address's number once, before the first pool. A
        failure is this call's error (the server keeps running and the next call tries again)."""
        global ACCOUNT_OVERRIDE
        if not ACCOUNT_ADDRESS or ACCOUNT_OVERRIDE is not None or via_mode() == "headless":
            return
        try:
            number = await find_account(ACCOUNT_ADDRESS)
        except SystemExit as e:
            raise QueueStop(str(e.code)) from None
        ACCOUNT_OVERRIDE = number
        os.environ.update(child_env())

    def _close_later(self, pool):
        """Close a pool as a task of its own: no caller waits for it (a reply is not held back, a
        new call can connect at once), and a caller that gets cancelled cannot leave connections
        open behind it. shutdown() waits for these tasks."""
        task = asyncio.ensure_future(pool.close())
        self.closing.add(task)
        task.add_done_callback(lambda t: (self.closing.discard(t), t.cancelled() or t.exception()))

    def _sit(self, pool):
        """Count one more call on the pool it was just handed."""
        if self.seat is None or self.seat.pool is not pool:
            self.seat = Seat(pool)
        self.seat.calls += 1
        return self.seat

    def _leave(self, seat, stopped):
        """A call is done with its pool. A pool that reported a queue stop is retired on the spot:
        no later call is handed it (the next one signs in afresh, picking up refreshed cookies),
        and it is closed once the calls still running on it have ended."""
        self.users -= 1
        seat.calls -= 1
        if stopped and seat is self.seat:
            self.pool = self.seat = None
            seat.retired = True
        if seat.retired and seat.calls <= 0:
            seat.retired = False  # closed once
            self._close_later(seat.pool)

    async def _drop_pool(self):
        """Take an unused pool out of service."""
        if self.pool is not None and self.users == 0:
            pool, self.pool, self.seat = self.pool, None, None
            self._close_later(pool)

    async def _reaper(self):
        self.upkeep = asyncio.current_task()
        while True:
            await asyncio.sleep(60)
            try:
                async with self.lock:
                    await self._retire_if_resigned()
                if self.pool is not None and self.pool.clients and not is_tab(self.pool):
                    await refresh_session(self.pool.all_clients(), self.pool.started_psid)
                janitor = getattr(self.pool, "janitor", None)
                if janitor is not None and self.users == 0:
                    janitor.sweep()  # legacy working chats an older gemweb left behind, on an idle pool
                if self.pool is not None and self.users == 0 and \
                        time.monotonic() - self.pool.last_used > POOL_IDLE:
                    await self._drop_pool()
            except Exception as e:  # one bad round must not end rotation and idle clean-up for good
                log(f"background upkeep failed this round: {type(e).__name__}: {e}")

    def settle(self, args):
        """The arguments of a generate_image call, settled. They are strict, and every check runs
        here, before the pool is asked for, so a call that cannot work never signs in."""
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        known = TOOLS[0]["inputSchema"]["properties"]
        for key in args:
            if key in known or str(key).startswith("_"):
                continue
            if key in ("edit_of", "refs"):
                raise ValueError(f"{key} belongs inside an item: items=[{{\"prompt\": \"...\", \"{key}\": ...}}]")
            if key == "aspect":
                raise ValueError("aspect belongs inside an item (items=[{\"prompt\": \"...\", \"aspect\": \"16:9\"}]); "
                                 "the shape for every item is aspect_ratio")
            raise ValueError(f"unknown argument {key!r}; known: {', '.join(known)}")
        raw_items = args.get("items")
        prompts, count, refs = args.get("prompts"), args.get("count"), args.get("input_images")
        if raw_items is not None and prompts is not None:
            raise ValueError("use items or prompts, not both")
        if raw_items is None:
            if prompts is None:
                raise ValueError("give items (a list of {prompt, ...}) or prompts; prompts must be a list of "
                                 "non-empty strings, one job per prompt")
            if isinstance(prompts, str):
                prompts = [prompts]  # one string is one prompt, never a list of its letters
            if not isinstance(prompts, list) or not all(isinstance(p, str) and p.strip() for p in prompts):
                raise ValueError("prompts must be a list of non-empty strings, one job per prompt")
        if count is None:
            count = 1
        if type(count) is not int or not 1 <= count <= MCP_MAX_JOBS:
            raise ValueError(f"count must be a whole number from 1 to {MCP_MAX_JOBS}")
        if raw_items is None and len(prompts) * count > MCP_MAX_JOBS:
            raise ValueError(f"at most {MCP_MAX_JOBS} jobs per call (prompts x count)")
        if refs is not None and not (isinstance(refs, list) and all(isinstance(r, str) for r in refs)):
            raise ValueError("input_images must be a list of file paths")
        fmt = arg_text("format", args.get("format")) or "image"
        if fmt not in ("image", "gif"):
            raise ValueError("format must be image or gif")
        thinking = arg_text("thinking", args.get("thinking"))
        if thinking is not None and thinking not in ("standard", "extended"):
            raise ValueError("thinking must be standard or extended")
        output = arg_text("output", args.get("output")) or str(Path.cwd() / "gemini_web_images")
        model = arg_text("model", args.get("model"))
        aspect = arg_text("aspect_ratio", args.get("aspect_ratio"))
        size = arg_text("size", args.get("size")) or "native"
        resolution = arg_text("resolution", args.get("resolution"))
        direct = arg_flag("direct", args.get("direct"), True)
        verify = arg_flag("verify", args.get("verify"), False)
        items, notes = None, []
        if raw_items is None:
            jobs = [p.strip() for p in prompts for _ in range(count)]
        else:
            if aspect is not None and aspect not in ASPECT_CHOICES:
                raise ValueError(f"aspect must be one of {', '.join(ASPECT_CHOICES)}")
            jobs, items, notes = settle_items(raw_items, refs, aspect, count, fmt == "gif")
            if not items_matter(items):
                items = None  # plain prompts: the old call shape
        background = arg_flag("background", args.get("background"), len(jobs) > MCP_BACKGROUND_OVER)
        plan_jobs(jobs, refs, aspect, fmt == "gif", False, MAX_PARALLEL, size, resolution)
        check_output(output)
        return {"jobs": jobs, "output": output, "model": model, "refs": refs, "aspect": aspect,
                "gif": fmt == "gif", "direct": direct, "verify": verify, "size": size,
                "resolution": resolution, "background": background, "items": items, "notes": notes,
                "thinking": thinking, "count": count}

    async def _generate(self, a, progress=None, on_job=None):
        """Run settled arguments on the warm pool. Returns (saved, failed, notes). The run's request
        counter starts before the pool is asked for, so the run log line includes a cold sign-in."""
        counted = RUN_REQUESTS.set(RequestCount(for_run=True))
        try:
            try:
                pool = await self._get_pool()
            except Exception as e:
                kind, msg = classify(e)
                raise QueueStop(msg if kind == "stop" else f"could not connect to Gemini: {msg}") from e
            seat, stopped = self._sit(pool), False
            try:
                listen = {k: v for k, v in (("progress", progress), ("on_job", on_job)) if v is not None}
                if a.get("items") is not None:  # only then: an old-shape call stays exactly the old call
                    listen["items"] = a["items"]
                saved, failed, notes = await generate_jobs(
                    a["jobs"], a["output"], a["model"], False, a["refs"], a.get("thinking") or False, a["aspect"],
                    a["gif"], False, a["direct"], a["verify"], MAX_PARALLEL, echo=False, size=a["size"], pool=pool,
                    resolution=a["resolution"], **listen)
                stopped = any(n.startswith("queue stopped:") for n in notes)
                notes = list(a.get("notes") or []) + list(notes)
            finally:
                self._leave(seat, stopped)  # the reply does not wait for a close
            return saved, failed, notes
        finally:
            RUN_REQUESTS.reset(counted)

    async def usage(self, args=None):
        """check_usage: ONE request (jSf9Qc) on a free connection of the warm pool, never on its own
        schedule. A read less than USAGE_CACHE s old is answered without a request."""
        if via_mode() in ("tab", "headless"):  # no usage read in tab mode: the browser tab makes the images
            return {"content": [{"type": "text", "text": "check_usage is not available in tab mode (start the "
                                 "server with GEMWEB_VIA=http, or run: python gemweb.py usage)."}], "isError": True}
        seen = self.usage_seen
        if seen is None or time.monotonic() - seen[0] >= USAGE_CACHE:
            try:
                pool = await self._get_pool()
            except Exception as e:
                kind, msg = classify(e)
                raise QueueStop(msg if kind == "stop" else f"could not connect to Gemini: {msg}") from e
            seat, stopped = self._sit(pool), False
            try:
                async def read():
                    async with pool.acquire() as client:
                        return await read_usage(client)
                info = await asyncio.wait_for(read(), USAGE_WAIT)
            except Exception as e:
                stopped = classify(e)[0] == "stop"
                raise
            finally:
                self._leave(seat, stopped)
            seen = self.usage_seen = (time.monotonic(), info)
        return {"content": [{"type": "text", "text": "\n".join(usage_lines(seen[1]))}]}

    async def call(self, args, progress=None, on_job=None):
        """One generate_image call: wait for every image, or (background) answer with a job id."""
        a = self.settle(args)
        if a["background"]:
            return self._start_job(a)
        saved, failed, notes = await self._generate(a, progress, on_job)
        saved = in_job_order(saved)
        lines = [f"Saved {len(saved)} file(s):"] + saved + notes
        lines += [self._fail_line(i, err, a.get("count")) for i, _, err in failed]
        return {"content": [{"type": "text", "text": "\n".join(lines)}], "isError": not saved}

    @staticmethod
    def _fail_line(i, err, count=None):
        """One failed job for the reply: its job number, the item it repeats when count > 1 (jobs
        are the items times count, repeats next to each other), and the error, which starts with
        REFUSED when Gemini refused the prompt (never to be re-run)."""
        item = (i - 1) // count + 1 if type(count) is int and count > 1 and type(i) is int else i
        return f"Job {i} failed: " + (f"item {item}: " if item != i else "") + str(err)

    # ---- background jobs: generate_image answers at once, check_job hands out what is finished

    def _start_job(self, a):
        import secrets
        jid = secrets.token_hex(3)
        while jid in self.jobs:
            jid = secrets.token_hex(3)
        job = {"id": jid, "total": len(a["jobs"]), "output": a["output"], "saved": [], "failed": [],
               "count": a.get("count"),
               "notes": [], "state": "running", "error": None, "ended": 0, "seen": [0, 0],
               "t0": time.monotonic(), "secs": None, "news": asyncio.Event()}
        self.jobs[jid] = job
        job["task"] = asyncio.ensure_future(self._run_job(job, a))
        over = [k for k, j in self.jobs.items() if j["state"] != "running"]
        for k in over[:max(0, len(over) - MCP_KEEP_JOBS)]:  # the oldest finished ones are forgotten first
            del self.jobs[k]
        secs = max(40, job["total"] * 10)
        text = (f"Started job {jid}: {job['total']} image job(s), up to {MAX_PARALLEL} at a time, about "
                f"{f'{secs} s' if secs < 120 else f'{round(secs / 60)} min'} in all. Each file is saved into "
                f"{a['output']} as soon as it is finished.\n"
                f"Call check_job with job_id \"{jid}\" to get the paths finished so far (wait_seconds up to "
                f"{CHECK_WAIT_MAX} waits for the next one). cancel_job stops the job.")
        return {"content": [{"type": "text", "text": text}], "isError": False}

    async def _run_job(self, job, a):
        def on_job(info):  # one job of the queue ended: its files are on disk by now
            job["ended"] += 1
            job["saved"].extend(info["files"])
            if info["error"]:
                job["failed"].append((info["job"], info["error"]))
            job["news"].set()
        try:
            saved, failed, notes = await self._generate(a, on_job=on_job)
            job["saved"] += [p for p in saved if p not in job["saved"]]
            known = {i for i, _ in job["failed"]}
            job["failed"] += [(i, err) for i, _, err in failed if i not in known]
            job["notes"], job["ended"], job["state"] = list(notes), job["total"], "done"
        except asyncio.CancelledError:  # cancel_job, or the server is closing
            job["state"] = "cancelled"
        except (ValueError, QueueStop) as e:
            job["state"], job["error"] = "failed", str(e)
        except Exception as e:
            job["state"], job["error"] = "failed", classify(e)[1]
        finally:
            job["secs"] = time.monotonic() - job["t0"]
            job["news"].set()

    def running(self):
        """How many background jobs are still at work (read by the stdin thread at exit)."""
        return sum(j["state"] == "running" for j in list(self.jobs.values()))

    @staticmethod
    def _headline(job):
        secs = round(job["secs"] if job["secs"] is not None else time.monotonic() - job["t0"])
        state = {"running": "running", "done": "finished", "cancelled": "stopped", "failed": "failed"}[job["state"]]
        return (f"Job {job['id']}: {state}, {job['ended']} of {job['total']} done ({len(job['saved'])} file(s) "
                f"saved, {len(job['failed'])} failed), {secs} s" + (" so far" if job["state"] == "running" else ""))

    def _find_job(self, args):
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        jid = (arg_text("job_id", args.get("job_id")) or "").strip()
        if jid and jid not in self.jobs:
            raise ValueError(f"no job {jid!r} on this server (jobs are forgotten when the server restarts); "
                             f"known: {', '.join(self.jobs) or 'none'}")
        return self.jobs.get(jid)

    async def check_job(self, args):
        """What a background job has finished since the caller last asked."""
        job = self._find_job(args)
        wait = 0 if args.get("wait_seconds") is None else args.get("wait_seconds")
        if type(wait) not in (int, float) or not 0 <= wait <= CHECK_WAIT_MAX:
            raise ValueError(f"wait_seconds must be a number from 0 to {CHECK_WAIT_MAX}")
        show_all = arg_flag("all", args.get("all"), False)
        if job is None:
            lines = [self._headline(j) for j in self.jobs.values()] or ["No background jobs on this server."]
            return {"content": [{"type": "text", "text": "\n".join(lines)}], "isError": False}
        saved, failed = job["saved"], job["failed"]
        if wait and job["state"] == "running" and job["seen"] == [len(saved), len(failed)]:
            job["news"].clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(job["news"].wait(), wait)
        a, b = (0, 0) if show_all else job["seen"]
        job["seen"] = [len(saved), len(failed)]
        lines = [self._headline(job)]
        if saved[a:]:
            lines.append(f"{'All saved files' if show_all else 'New since your last check'} ({len(saved) - a}):")
            lines += saved[a:]
        lines += [self._fail_line(i, err, job.get("count")) for i, err in failed[b:]]
        if job["state"] == "running":
            lines.append("Still running: call check_job again for the rest.")
        else:
            lines += ([f"Error: {job['error']}"] if job["error"] else []) + job["notes"]
            if a:
                lines.append(f"All {len(saved)} file(s) are in {job['output']} (all=true lists them again).")
        return {"content": [{"type": "text", "text": "\n".join(lines)}],
                "isError": job["state"] != "running" and not saved}

    async def cancel_job(self, args):
        job = self._find_job(args)
        if job is None:
            raise ValueError("job_id is required")
        if job["state"] == "running":
            job["task"].cancel()
            await asyncio.wait([job["task"]], timeout=15)
        text = f"{self._headline(job)}\nThe {len(job['saved'])} file(s) already saved stay in {job['output']}."
        return {"content": [{"type": "text", "text": text}], "isError": False}

    async def _end_upkeep(self):
        if self.upkeep is not None:
            self.upkeep.cancel()
            await asyncio.gather(self.upkeep, return_exceptions=True)

    async def _wind_down(self, wait):
        """At exit: give every pool close up to `wait` s, then cut short what is left. A close that
        is cut short has saved the cookies by then and still closes its connections."""
        jobs = [j["task"] for j in list(self.jobs.values()) if not j["task"].done()]
        for t in jobs:  # background jobs still at work: stopped, their working chats stay listed
            t.cancel()
        if jobs:
            await asyncio.wait(jobs, timeout=15)
        await self._drop_pool()
        tasks = list(self.closing)
        if tasks:
            await asyncio.wait(tasks, timeout=wait)
            for t in tasks:
                t.cancel()
            await asyncio.wait(tasks)

    def shutdown(self, wait=20):
        # the pools first (cookies get saved), then the reaper, so no task is left pending at exit
        for step, limit in ((lambda: self._wind_down(wait), wait + 15), (self._end_upkeep, 5)):
            with contextlib.suppress(Exception):
                self.submit(step()).result(timeout=limit)
        self.loop.call_soon_threadsafe(self.loop.stop)


def mcp_serve():
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")  # a stray byte must not end the server
    real_stdout = sys.stdout
    real_stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stdout = sys.stderr  # nothing but JSON-RPC may reach the real stdout
    out_lock = threading.Lock()
    service = Service()
    pending = {}  # request id -> the running generate_image call

    def send(obj):
        try:
            line = json.dumps(obj, allow_nan=False)
        except Exception:  # an echoed NaN or Infinity is not JSON: say so instead of writing it
            line = json.dumps({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32603, "message": "the reply held a value JSON cannot carry"}})
        with out_lock:
            real_stdout.write(line + "\n")
            real_stdout.flush()

    def tool_error(text):
        return {"content": [{"type": "text", "text": text}], "isError": True}

    def finish(mid, call):
        fut = call["fut"]
        call["open"] = False  # no progress line after the reply
        if pending.get(mid) is call:
            del pending[mid]
        if fut.cancelled():
            if call["dropped"]:
                return  # the client cancelled: MCP says send nothing
            result = tool_error("Error: the call was cancelled before it finished")
        else:
            try:
                result = fut.result()
            except (ValueError, QueueStop) as e:
                result = tool_error(f"Error: {e}")
            except Exception as e:
                result = tool_error(f"Error: {classify(e)[1]}")
        send({"jsonrpc": "2.0", "id": mid, "result": result})

    def start(mid, params):
        """Run a tool call off the stdin thread: finish() answers when it ends."""
        meta = params.get("_meta")
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        call = {"open": True, "dropped": False}
        name, arguments = params.get("name"), params.get("arguments") or {}

        def on_job(info):  # one line per finished job, with the file it left
            if call["open"]:
                text = f"{info['done']}/{info['total']} done" + (f", {info['failed']} failed" if info["failed"] else "")
                if info["files"]:
                    text += "; saved " + ", ".join(info["files"])
                elif info["error"]:
                    text += f"; job {info['job']} failed: {info['error'][:200]}"
                send({"jsonrpc": "2.0", "method": "notifications/progress", "params": {
                    "progressToken": token, "progress": info["done"], "total": info["total"], "message": text}})

        pending[mid] = call  # on the books before the work can start, let alone complete
        try:
            if name == "generate_image":
                work = service.call(arguments, on_job=on_job if type(token) in (str, int) else None)
            elif name == "check_usage":
                work = service.usage(arguments)
            else:
                work = (service.check_job if name == "check_job" else service.cancel_job)(arguments)
            call["fut"] = service.submit(work)
        except BaseException:
            del pending[mid]
            raise
        call["fut"].add_done_callback(lambda f: finish(mid, call))

    def handle(msg):
        if not isinstance(msg, dict):
            return
        mid, method = msg.get("id"), msg.get("method")
        params = msg.get("params") or {}
        if method == "notifications/cancelled":
            rid = params.get("requestId") if isinstance(params, dict) else None
            call = pending.get(rid) if type(rid) in (str, int) else None  # nothing else is ever an id
            if call:
                call["dropped"] = True
                call["fut"].cancel()
            return
        if mid is None:  # other notifications: no reply
            return
        if type(mid) not in (str, int):  # checked before any work starts: such an id cannot be answered
            send({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32600, "message": "the request id must be a string or an integer"}})
            return
        try:
            if method == "initialize":
                result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                          "capabilities": {"tools": {}},
                          "serverInfo": {"name": "gemweb", "version": "1.2"}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                if params.get("name") in ("generate_image", "check_job", "cancel_job", "check_usage"):
                    return start(mid, params)
                if params.get("name") == "list_resolutions":
                    result = {"content": [{"type": "text", "text": resolution_table()}]}
                else:
                    result = tool_error(f"unknown tool: {params.get('name')}")
            else:
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32601, "message": f"method not found: {method}"}})
                return
            send({"jsonrpc": "2.0", "id": mid, "result": result})
        except Exception as e:  # never let one bad request kill the server
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}})

    log("MCP server ready")
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:  # not JSON, or nested so deep that the parser gives up
                send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            for item in (msg if isinstance(msg, list) else [msg]):
                try:
                    handle(item)
                except Exception as e:  # nothing a client sends may end the server
                    log(f"MCP: a message could not be handled ({type(e).__name__}: {e})")
        # stdin closed: let running calls finish (bounded), then save cookies and exit
        deadline = time.monotonic() + MCP_EXIT_WAIT
        while (pending or service.running()) and time.monotonic() < deadline:
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        service.shutdown()
    return 0


FEED_REG_KEY = r"HKCU\Software\Google\Chrome\NativeMessagingHosts\com.gemweb.cookies"


def chrome_setup(remove=False):
    """Register (or with remove: unregister) the helper Chrome starts for the gemweb extension. Only
    the extension with FEED_EXTENSION_ID may start it; the extension itself is loaded by hand."""
    if remove:
        r = subprocess.run(["reg", "delete", FEED_REG_KEY, "/f"], capture_output=True, text=True)
        print("Helper unregistered." if r.returncode == 0 else "The helper was not registered.")
        print("Remove the extension in chrome://extensions too. Your next cookie save by hand "
              "(cookie-ui / set-cookie) takes over the sign-in again.")
        return 0
    host = FEED_DIR / "host"
    script = host / "gemweb_cookie_host.py"
    if not script.is_file() or not (FEED_DIR / "extension" / "manifest.json").is_file():
        sys.exit(f"missing files under {FEED_DIR}")
    if not VENV_PY.is_file():
        sys.exit(LIBRARY_MISSING.format(venv=VENV_PY))
    bat = host / "run_host.bat"
    if re.search(r"%[^%]+%", str(VENV_PY)) or re.search(r"%[^%]+%", str(bat)):
        sys.exit("a path holds %NAME%, which Chrome's command line would expand; move the folder")
    # cmd reads a batch file in the console code page, expands % even inside quotes, and fills
    # %~dp0 with the batch file's own folder from the real path
    line = f'@echo off\r\n"{str(VENV_PY).replace("%", "%%")}" -I "%~dp0{script.name}" %*\r\n'
    if os.environ.get("GEMWEB_PRIVATE"):  # Chrome starts the helper with its own environment, not this shell's
        line = line.replace("@echo off\r\n", f'@echo off\r\nset "GEMWEB_PRIVATE={str(PRIVATE.resolve()).replace("%", "%%")}"\r\n', 1)
    try:
        data = line.encode("oem")
    except (UnicodeEncodeError, LookupError):
        sys.exit(f"the path {VENV_PY} has characters the console code page cannot spell; "
                 "use a plain-ASCII folder")
    atomic_write(bat, data)
    manifest = host / f"{FEED_HOST}.json"
    atomic_write(manifest, json.dumps({
        "name": FEED_HOST, "description": "gemweb sign-in feed helper", "path": str(bat), "type": "stdio",
        "allowed_origins": [f"chrome-extension://{FEED_EXTENSION_ID}/"]}, indent=2))
    r = subprocess.run(["reg", "add", FEED_REG_KEY, "/ve", "/t", "REG_SZ", "/d", str(manifest), "/f"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"could not register the helper: {r.stderr.strip() or r.stdout.strip()}")
    print(f"Helper registered for Chrome ({FEED_HOST}); only extension {FEED_EXTENSION_ID} may start it.")
    print("Now load the extension once, in the Chrome or Brave profile that is signed in to your Gemini account:")
    print("  1. open chrome://extensions and switch on Developer mode (top right)")
    print("  2. click Load unpacked and pick this folder:")
    print(f"     {FEED_DIR / 'extension'}")
    print("  3. its icon shows ! while something is wrong; click it to see the last hand-over")
    if not saved_pin():
        print("Also lock gemweb to your account, so a different sign-in in Chrome cannot be used by "
              "mistake: python gemweb.py doctor --pin")
    print("A cookie save by hand (cookie-ui / set-cookie) pauses the feed until you click Send now.")
    print("Run chrome-setup again after moving this folder or the library.")
    print("Undo: python gemweb.py chrome-setup --remove")
    return 0


def run_signed_in(coro):
    """asyncio.run for the account commands: a sign-in failure is one plain line, not a traceback."""
    try:
        return asyncio.run(coro)
    except (SystemExit, KeyboardInterrupt):
        raise
    except Exception as e:
        sys.exit(f"FAILED: {classify(e)[1]}")


def same_file(a, b):
    try:
        return Path(a).expanduser().resolve() == Path(b).resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def main():
    global ACCOUNT_OVERRIDE, ACCOUNT_ADDRESS, VIA_FLAG
    args = sys.argv[1:]
    if args[:1] in (["gen"], ["mcp"], ["doctor"], ["status"], ["tab-status"], ["tab-probe"]):
        for i, arg in enumerate(args):
            if arg == "--":
                break
            if arg != "--via" and not arg.startswith("--via="):
                continue
            value = (args[i + 1] if i + 1 < len(args) else "") if arg == "--via" else arg.partition("=")[2]
            if value not in VIA_CHOICES:
                sys.exit("--via needs tab, headless or http")
            VIA_FLAG = os.environ["GEMWEB_VIA"] = value
            del args[i:i + (2 if arg == "--via" else 1)]
            break
    if "--account" in args:  # one-off override: --account 3, or --account you@example.com
        i = args.index("--account")
        value = args[i + 1] if i + 1 < len(args) else ""
        ACCOUNT_OVERRIDE = account_number(value)
        ACCOUNT_ADDRESS = address_arg(value) if ACCOUNT_OVERRIDE is None else None
        if ACCOUNT_OVERRIDE is None and ACCOUNT_ADDRESS is None:
            sys.exit("--account needs a number or a Google address, e.g. --account 3 or --account you@example.com")
        del args[i:i + 2]
        if ACCOUNT_ADDRESS and args[:1] not in (["gen"], ["mcp"], ["doctor"], ["usage"]):
            sys.exit("--account <address> works with gen, doctor, usage and mcp; give the number for other commands "
                     "(python gemweb.py accounts lists them)")
    if args[:1] == ["sizes"]:
        print(resolution_table())
        return 0
    if args[:1] in (["accounts"], ["set-account"]) and any(x in ("-h", "--help") for x in args):
        print(__doc__)
        return 0
    if args[:1] == ["set-account"] and not address_arg(args[1] if len(args) > 1 else ""):
        return set_account(args[1] if len(args) > 1 else "")  # a number: no sign-in needed
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if args[0] in ("headless-setup", "headless-status", "headless-stop", "headless-off"):
        return asyncio.run(headless_module().command(sys.modules[__name__], args[0], args[1:]))
    if args[0] == "cookie-ui":
        return cookie_ui(open_browser="--no-open" not in args)
    if args[0] == "chrome-setup":
        return chrome_setup(remove="--remove" in args)
    if args[0] in ("status", "tab-status", "tab-probe"):
        # Older clients preflight every job with tab-status. Follow the same route
        # as gen, keeping an explicit extension diagnostic via tab-status --via tab.
        try:
            route = via_mode()
        except ValueError as e:
            sys.exit(str(e))
        if route == "headless":
            if args[0] == "tab-probe":
                print("3gen uses headless mode. The extension probe only applies to --via tab. "
                      "Use gemweb.py status or doctor --via headless for this setup.")
                return 2
            return asyncio.run(headless_module().command(sys.modules[__name__], "status", args[1:]))
        if route == "http" and args[0] == "status":
            print("Selected route: http. Browser preflight does not apply. Use gemweb.py doctor.")
            return 2
        os.environ.update(child_env())
        return asyncio.run(tab_probe(args[1:]) if args[0] == "tab-probe" else tab_status(args[1:]))
    if args[0] == "set-cookie":
        src = args[args.index("--file") + 1] if "--file" in args and args.index("--file") + 1 < len(args) else None
        if "--file" in args and not src:
            sys.exit("usage: gemweb.py set-cookie --file <export.json>")
        return set_cookie(from_clipboard="--clipboard" in args, from_file=src)
    if not VENV_PY.exists():
        sys.exit(LIBRARY_MISSING.format(venv=VENV_PY))
    help_only = any(x in ("-h", "--help") for x in args)
    try:
        hidden = args[0] in ("gen", "mcp", "doctor") and via_mode() == "headless"
    except ValueError as e:
        sys.exit(str(e))
    if not help_only and not hidden and not COOKIES.exists():
        sys.exit("no cookies yet: run  python gemweb.py set-cookie  first")
    if not hidden:
        CACHE.mkdir(parents=True, exist_ok=True)

    if args[0] in ("gen", "mcp", "doctor", "usage", "accounts", "set-account"):
        if Path(sys.executable).resolve() != VENV_PY.resolve():
            if ACCOUNT_OVERRIDE is not None:
                args = args + ["--account", str(ACCOUNT_OVERRIDE)]
            elif ACCOUNT_ADDRESS:
                args = args + ["--account", ACCOUNT_ADDRESS]
            return subprocess.call([str(VENV_PY), "-I", str(Path(__file__).resolve())] + args,
                                   env=child_env())
        os.environ.update(child_env())
        if args[0] == "accounts":
            return run_signed_in(list_accounts())
        if args[0] == "set-account":
            return run_signed_in(set_account_address(address_arg(args[1])))
        if ACCOUNT_ADDRESS and not help_only and args[0] != "mcp" and not hidden:
            # find that address's number first, then run on it (the MCP server looks it up before
            # its first pool instead, so it answers its client at once)
            ACCOUNT_OVERRIDE = run_signed_in(find_account(ACCOUNT_ADDRESS))
            os.environ.update(child_env())
            print(f"{mask_address(ACCOUNT_ADDRESS)} is account {ACCOUNT_OVERRIDE}", file=sys.stderr)
        if args[0] == "mcp":
            return mcp_serve()
        if args[0] == "doctor":
            return asyncio.run(doctor(args[1:]))
        if args[0] == "usage":
            return asyncio.run(usage_cmd(args[1:]))
        return asyncio.run(gen(args[1:]))

    extra = ["--cookies-json", str(COOKIES)] if "--cookies-json" not in args and COOKIES.exists() else []
    given = [a.partition("=")[2] if "=" in a else "".join(args[i + 1:i + 2]) for i, a in enumerate(args)
             if a == "--cookies-json" or a.startswith("--cookies-json=")]
    if "--no-persist" not in args and all(same_file(g, COOKIES) for g in given):
        # cli.py would rewrite gemweb's cookies.json outside the lock; a file of the user's own is theirs
        extra.append("--no-persist")
    return subprocess.call([str(VENV_PY), "-I", str(CLI)] + extra + args, env=child_env())


if __name__ == "__main__":
    sys.exit(main())
