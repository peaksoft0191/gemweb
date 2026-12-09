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
  * Refuses to run without cookies.json, so it never silently falls back to guest mode or to
    reading your browsers' cookies.
  * Where the cookies come from matters: a session copied out of Chrome or Edge is bound to that
    browser (Device Bound Session Credentials) and Google drops the copy within a few hours. The
    Chrome extension in chrome/ solves that by handing over Chrome's own refreshed cookies; without
    it, sign in in a Firefox private window, save its cookies, close the window.
  * gen uses a temporary chat by default (pass --keep-chat to save it to your Gemini history).
    Note: with the 4 Neon / 4 Carbon models, Google may ignore the temporary flag.

Files (all in this folder)
  gemweb.py            this tool
  chrome/extension     the Chrome extension that keeps the sign-in fresh (Load unpacked: this folder)
  chrome/host          its helper, registered by chrome-setup
  gemini_webapi        the modified Gemini-API library (AGPL-3.0) and its .venv
  tests                the test suites

Usage
  python gemweb.py accounts                         list the Google accounts the sign-in holds, with their
                                                    numbers (0 = first account in the browser)
  python gemweb.py set-account 3                    use gemini.google.com/u/3/ (multi-account browsers)
  python gemweb.py set-account you@gmail.com        find that address's number, use it and pin it
  python gemweb.py <command> --account 3            one-off account override
  python gemweb.py gen "..." --account you@gmail.com   one-off, by address (gen, doctor, mcp)
  python gemweb.py cookie-ui                       local page: paste the cookie value, it saves it
  python gemweb.py chrome-setup                    register the helper for the Chrome extension that keeps
                                                   the sign-in fresh by itself (--remove undoes it)
  python gemweb.py set-cookie --clipboard          read the copied Cookie header, then clear clipboard
  python gemweb.py set-cookie --file export.json    import a cookie-export JSON (or a header .txt)
  python gemweb.py set-cookie                       paste your gemini.google.com Cookie header
  python gemweb.py gen "a watercolor carrot"        generate image(s) into ./gemini_web_images/
  python gemweb.py gen "make it night" -i carrot.png -o out/ -m <model>
  python gemweb.py gen "<detailed prompt>" --direct -a 16:9     word-for-word prompt, real aspect ratio
  python gemweb.py gen "a paper boat in the rain" --gif          animated GIF (Images tool format)
  python gemweb.py gen "..." -s 1k                               smaller copy (default: full native size)
  python gemweb.py mcp                                           stdio MCP server (generate_image, check_job)
  python gemweb.py sizes                                         every aspect with its native/2k/1k resolution
  python gemweb.py gen "..." -r 2336x1752                        pick an exact resolution from that table
  python gemweb.py doctor [--live]                               health check (--live also makes one image)
  python gemweb.py doctor --pin                                  lock gemweb to the Google address this account
                                                                 shows now (any other is refused); --unpin undoes it
  python gemweb.py models | ask "..." | list | read <chat_id> | download <url> -o x.png
                                                    any other command goes to the library's cli.py
"""
import asyncio
import contextlib
import contextvars
import datetime as dt
import json
import os
import re
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

def library_root():
    """The modified Gemini-API library: GEMWEB_LIBRARY, else the gemini_webapi folder next to this file."""
    if os.environ.get("GEMWEB_LIBRARY"):
        return Path(os.environ["GEMWEB_LIBRARY"]).expanduser()
    return Path(__file__).resolve().parent / "gemini_webapi"


LIBRARY_MISSING = ("the Gemini-API library is not set up: {venv} is missing. Create its venv in the "
                   "gemini_webapi folder next to gemweb.py, or set GEMWEB_LIBRARY (README, Setup step 1)")


ROOT = library_root()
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
# chrome/host whenever Chrome refreshes them and every 10 minutes. Chrome binds those cookies
# to itself and keeps them fresh, so while the feed owns cookies.json gemweb never rotates them (a
# rotation by another program would fight the browser): it takes Chrome's newer values instead.

FEED_SOURCE = "chrome-extension"
FEED_SEEN = PRIVATE / "chrome_feed_seen"  # rewritten by the helper on every hand-over, changed or not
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


def save_pin(address, account=None):
    """Store (or with None: remove) the pinned address next to the account number: the saved
    default, or `account`, the number the address was actually read on."""
    data = {"account": saved_account() if account_number(account) is None else account_number(account)}
    if address:
        data["pin"] = address.strip().lower()
    atomic_write(SETTINGS, json.dumps(data))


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
    atomic_write(SETTINGS, json.dumps({"account": number, **({"pin": pin} if pin else {})}))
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
JANITOR_REST = 60      # seconds without a new try after the janitor's sign-in or two deletes in a row failed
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
    def __init__(self, reply):
        self.reply = reply
        super().__init__(f"no image generated. Reply: {reply}" if reply else "no image generated")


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
    if isinstance(e, (OSError, ConnectionError)) or type(e).__module__.startswith("curl_cffi"):
        return "retry", f"network: {e}"
    if isinstance(e, ValueError):
        return "fail", str(e)
    return "retry", f"{type(e).__name__}: {e}"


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


async def check_pin(client, psid):
    """The account pin (doctor --pin): stop before anything is generated when this sign-in's
    /u/N/ is not the pinned Google address. A check that passed is remembered for a day per
    sign-in, account number and address, so most runs ask nothing. --account <address> checks
    against that address for its run instead of the pin."""
    want = wanted_address()
    if not want:
        return
    number = os.environ.get("GEMINI_ACCOUNT_INDEX", "0")
    key = f"{session_who(psid)} {number} {want}"
    try:
        if read_text(PIN_MARK) == key and 0 <= time.time() - PIN_MARK.stat().st_mtime < PIN_EVERY:
            return
    except (OSError, ValueError):
        pass
    try:
        found = await asyncio.wait_for(account_address(client), 60)
    except Exception as e:
        raise QueueStop(f"could not check which Google account this is ({type(e).__name__}); nothing was "
                        "generated. Try again, or remove the pin: python gemweb.py doctor --unpin") from e
    if found != want:
        seen = mask_address(found) if found else "an account whose address the page does not show"
        asked = "this run asked for" if address_arg(os.environ.get("GEMWEB_ADDRESS")) else "gemweb is pinned to"
        raise QueueStop(f"wrong Google account: /u/{number}/ is {seen}, but {asked} "
                        f"{mask_address(want)}. Nothing was generated. Set the right number (python gemweb.py "
                        "set-account N), or pin this account instead (python gemweb.py doctor --pin)")
    with contextlib.suppress(Exception):
        await asyncio.to_thread(atomic_write, PIN_MARK, key)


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
    atomic_write(SETTINGS, json.dumps({"account": number, "pin": address}))
    return number, address


async def find_account(address):
    """The /u/N/ number of this Google address in the saved sign-in; exits with the list if absent."""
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
    number = await find_account(address)
    old = saved_pin()
    await asyncio.to_thread(atomic_write, SETTINGS, json.dumps({"account": number, "pin": address}))
    print(f"Default account set to {number} (gemini.google.com/u/{number}/): {mask_address(address)}, "
          "pinned, so another account is never used by mistake")
    if old and old != address:
        print(f"The old pin ({mask_address(old)}) is replaced.")
    return 0


class Janitor:
    """Deletes working chats in the background, on a connection of its own: the library closes a
    client's session when one of its requests fails, so a delete must never share a connection with
    a running generation, nor with another delete. Only chats on the delete list (trash_add) ever
    get here."""

    def __init__(self, pool):
        self.pool = pool
        self.client = None    # made the first time there is something to delete
        self.tasks = {}       # chat id -> its running delete
        self.left = set()     # chats this process tried and could not delete
        self.gate = asyncio.Semaphore(1)  # one delete at a time
        self.lock = asyncio.Lock()
        self.warming = None   # the early sign-in of warm()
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
        """A failed sign-in, a delete Google answers with a sign-out, a block or a rate limit, or two
        refused deletes in a row: stop trying for a while (a minute, ten after a hard refusal), so
        the chats behind it do not each sign in again."""
        try:
            hard = signed_out(e) or classify(e)[0] == "stop"
        except Exception:
            hard = False
        if hard or not sent or self.fails >= 2:
            self.rest_until = time.monotonic() + JANITOR_REST * (10 if hard else 1)

    async def connection(self):
        async with self.lock:
            if self.client is not None and session_dead(self.client):
                await close_quietly(self.client)  # signed out: start over with the pool's cookies
                self.client = None
            if self.client is None:
                await before_login(getattr(self.pool, "started_psid", None))
                c = self.pool.client_type(cookies=self.pool.cookies_now())
                try:
                    await c.init(timeout=300, auto_refresh=False)
                    if session_dead(c):
                        from gemini_webapi.exceptions import AuthError
                        raise AuthError("session signed out")
                except BaseException:
                    await close_quietly(c)
                    raise
                self.client = c
            await ensure_running(self.client)
            return self.client

    def warm(self):
        """Sign in now, next to the first generation, so the first delete does not have to wait for
        a login once its job is done."""
        async def sign_in():
            try:
                await asyncio.wait_for(self.connection(), 60)
            except Exception as e:
                self.setback(e)
        if self.client is None and self.warming is None and not self.resting():
            self.warming = asyncio.ensure_future(sign_in())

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
                client = await asyncio.wait_for(self.connection(), 60)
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
            tasks = [t for t in [*self.tasks.values(), self.warming] if t is not None and not t.done()]
            if not self.closing:  # cancelled once only: a second cancel would cut into their clean-up
                self.closing = True
                for t in tasks:
                    t.cancel()
            if tasks:
                await asyncio.wait(tasks)
            if self.client is not None:
                client, self.client = self.client, None
                await close_quietly(client)


class Pool:
    """One client per parallel slot. The library closes a client's HTTP session when one of its
    requests fails or retries, so sharing one client let a single failure kill the other jobs."""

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

    async def start(self, eager=False):
        """Sign in every connection. eager=True returns as soon as the first one is ready; the
        others keep starting in the background and join the pool as they come up."""
        from gemini_webapi import GeminiClient
        from gemini_webapi.exceptions import AuthError
        self.client_type = GeminiClient
        self.cookies = cookies = json.loads(read_text(COOKIES))["cookies"]
        self.started_psid = cookies.get("__Secure-1PSID")
        self.fed = cookies_source() == FEED_SOURCE  # started on Chrome's values: never written back
        self.free = asyncio.Queue()
        results, kept, ready = [None] * self.size, [], asyncio.Event()

        async def make(i):
            c = None
            try:
                await asyncio.sleep(0.4 * i)  # stagger, gentler than four logins in the same instant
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
            self.janitor = Janitor(self)
            self.janitor.sweep()  # working chats an earlier run left behind; not waited for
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
        client = await self.free.get()
        self.last_used = time.monotonic()
        try:
            yield client
        finally:
            self.last_used = time.monotonic()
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


async def fetch_gifs(client, cid, wait=None):
    """GIFs finish in the background: poll the chat until its GIF links show up."""
    deadline = time.monotonic() + (GIF_WAIT if wait is None else wait)
    while True:
        try:
            urls = list(dict.fromkeys(u for t in await read_turns(client, cid) for u in _gif_urls(t)))
        except Exception as e:  # one failed poll is not the end of the GIF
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


async def download(client, url, suffixes, want_gif=False):
    """Fetch the first suffix that yields a real image; retry with backoff. Returns (bytes, suffix)."""
    from gemini_webapi.constants import Headers, with_authuser
    if not isinstance(url, str):
        raise DownloadError("the reply carried no download link")
    base = re.sub(r"=[^/=]*$", "", url)  # drop any size suffix Google put on the link
    for suf in suffixes:
        google_url(base + suf)
    last = "no attempt"
    for attempt in range(DL_ATTEMPTS):
        if attempt:  # back off between tries only: nothing to wait for after the last one
            await asyncio.sleep(min(8, 2 ** (attempt - 1)) + (time.monotonic() % 1))
        for suf in suffixes:
            try:
                await ensure_running(client)
                r = await client._live_client.get(with_authuser(base + suf), headers=Headers.REFERER.value)
                kind = sniff(r.content or b"")
                if r.status_code == 200 and kind and (kind == ".gif") == want_gif and len(r.content) > 500:
                    return r.content, suf
                last = f"HTTP {r.status_code}, {len(r.content or b'')} bytes, {kind or 'not an image'}"
            except Exception as e:
                last = f"{type(e).__name__}: {e}"
    raise DownloadError(f"download failed after {DL_ATTEMPTS} tries ({last})")


def original_info(img):
    """(width, height, bytes) Google lists for the untouched original, if the entry has it."""
    try:
        w, h, n = img.raw[0][3][15][:3]
        return int(w), int(h), int(n)
    except (TypeError, IndexError, ValueError):
        return None


async def fetch_original(client, img):
    """The site's "Download full-sized image": RPC c8o8Fe with the image's own token, then two hops.
    Returns the original file (JPEG at about quality 99, roughly 4x the =d copy). Captured 2026-12-09."""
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
                None, None, None, None, im_id, key], [img.rid, img.rcid, img.cid, None, key], 1, 0, 1]
    await ensure_running(client)
    r = await client._batch_execute([RPCData(rpcid="c8o8Fe", payload=json.dumps(payload))])
    try:
        url = json.loads(extract_json_from_response(r.text)[0][2])[0]
    except (TypeError, ValueError, IndexError, KeyError):
        url = None
    if not url or not isinstance(url, str):
        raise DownloadError("Google did not hand out the original")
    nxt, data = google_url(url + "=d-I?alr=yes"), b""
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


# ---------------------------------------------------------------- the queue

async def run_queue(pool, jobs, parallel, out_dir, model, temporary, image_type, files=None,
                    thinking=False, image_tool=None, direct=False, verify=False, echo=True,
                    size="native", progress=None, on_job=None):
    """Run every job, at most `parallel` (<= 4) at a time. Transient failures retry, a failed job
    does not stop the others, and account-level failures stop the jobs not yet started.
    `pool` is a Pool, or a single client (shared). Returns (saved paths, failures, notes).
    `progress(ended, total, failed)` is called each time a job ends, saved or not; `on_job(info)`
    too, with what that job left: its number, its saved files or its error, and the counts."""
    if not hasattr(pool, "acquire"):
        pool = SharedPool(pool)
    janitor = getattr(pool, "janitor", None)
    who = session_who(getattr(pool, "started_psid", None))  # the sign-in, for the delete list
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
    suffixes = [SIZES[size]] + (["=s0", "=s2048-rj"] if size == "native" else [])
    aspect = (image_tool or {}).get("aspect")
    expect = RESOLUTIONS.get(aspect, {}).get(size) if aspect else None
    if janitor is not None and temporary and size == "native" and not is_gif:
        janitor.warm()  # its sign-in runs next to the first generation, not after it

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

    async def produce(client, idx, prompt, tag):
        """One generation and everything after it. Returns (paths, this try's notes), or `halted`
        when the queue stopped before the request went out."""
        kw = {"extended_thinking": True} if thinking else {}
        if image_tool is not None:  # the website's Images tool (aspect / format)
            kw["image_tool"] = image_tool
        sent = DIRECT_WRAPPER.format(prompt=prompt) if direct else prompt
        # Google only keeps the full-quality original for saved chats, so a "temporary" native run
        # saves the chat, takes the original, then deletes exactly that chat again.
        cleanup = temporary and size == "native" and not is_gif

        async def generate():
            await ensure_running(client)
            if stop["reason"]:  # the queue stopped while this connection signed in again
                return halted
            return await client.generate_content(sent, files=files or None, model=model,
                                                 temporary=temporary and not cleanup, **kw)
        try:
            out = await asyncio.wait_for(generate(), JOB_TIMEOUT)
        except asyncio.TimeoutError:
            if getattr(pool, "users", 1) <= 1:  # never under another job that shares this client
                await close_quietly(client)  # the stream may be wedged: next use starts a fresh session
            raise
        if out is halted:
            return halted
        cid, local = None, []
        try:
            cid = (out.metadata or [None])[0]
            if cleanup and cid:  # on the delete list before anything else can fail
                await asyncio.to_thread(trash_add, cid, who)
            try:
                return await finish(client, idx, prompt, tag, out, cid, local), local
            except (NoImage, DownloadError, LocalError):
                raise
            except Exception as e:  # the image exists by now: a slip here must never buy a second one
                raise LocalError(f"could not save the result ({type(e).__name__}: {e})") from e
        finally:
            if cleanup and cid:
                if janitor is not None:  # its own connection, in the background: this job goes on
                    janitor.schedule(cid)
                    if CHATS.get() is not None:
                        CHATS.get().append(cid)
                else:
                    try:
                        await asyncio.wait_for(client.delete_chat(cid), min(60, JOB_TIMEOUT))
                        await asyncio.to_thread(trash_done, cid)
                    except Exception as e:
                        await asyncio.to_thread(trash_bump, cid)
                        notes.append(f"{tag}: could not remove the working chat {cid} ({type(e).__name__})")

    async def fetch(client, tag, out, cid, local):
        """The network part after a generation: the bytes of every image (or GIF) it made."""
        images = [i for i in (out.images or []) if isinstance(i, image_type)]
        blobs = []
        if not images and is_gif:
            urls = await fetch_gifs(client, cid) if cid else []
            if not urls:
                reply = (out.text or "").strip().replace("\n", " ")[:200]
                raise DownloadError("Gemini did not deliver the GIF in time (it may still appear in the chat)"
                                    + (f". Reply: {reply}" if reply else ""))
            for url in urls:
                blobs.append((await download(client, url, ["=d", ""], want_gif=True))[0])
        elif not images:
            raise NoImage((out.text or "").strip().replace("\n", " ")[:200])
        for img in images:
            data = used = why = None
            if size == "native" and getattr(img, "raw", None) is None:
                why = "the reply carried no entry to ask for it"  # said, not saved silently as a re-encode
            elif size == "native":
                for attempt in range(2):
                    try:
                        data, used = await fetch_original(client, img), "original"
                        break
                    except NoOriginal as e:  # no token: asking again cannot change that
                        why = str(e)
                        break
                    except Exception as e:
                        why = str(e)
                        if attempt == 0:
                            await asyncio.sleep(1)
            if data is None:
                data, used = await download(client, img.url, suffixes)
            small = size == "native" and used == "=s2048-rj"  # the last resort of a native request
            # said after the download, so the note names the copy that was really saved
            if used != "original" and why is not None:
                copy = "Google's 2048px copy" if used == "=s2048-rj" else f"the {used} copy"
                local.append(f"{tag}: full-quality original unavailable ({why}); saved {copy}")
            elif small:
                local.append(f"{tag}: original unavailable, saved Google's 2048px copy")
            if expect and not small:  # that fallback is the one copy the size table does not cover
                got_wh = image_dims(data)
                if got_wh and tuple(got_wh) != tuple(expect):
                    local.append(f"{tag}: got {res_str(got_wh)}, expected {res_str(expect)} "
                                 "(Google may have changed its sizes)")
            blobs.append(data)
        return blobs

    async def finish(client, idx, prompt, tag, out, cid, local):
        """After a generation: fetch (bounded), store, read the prompt back if asked. Returns the
        stored paths; `local` collects the notes of this try."""
        stem = f"{re.sub(r'[^a-z0-9]+', '_', prompt.lower()).strip('_')[:40] or 'image'}_{stamp}_j{idx}"
        try:
            blobs = await asyncio.wait_for(fetch(client, tag, out, cid, local),
                                           min(GIF_WAIT + 180 if is_gif else SAVE_TIMEOUT, JOB_TIMEOUT))
        except asyncio.TimeoutError:
            if getattr(pool, "users", 1) <= 1:  # never under another job that shares this client
                await close_quietly(client)  # next use starts a fresh session
            raise DownloadError("saving the result timed out") from None
        paths, why = [], None
        for n, data in enumerate(blobs, 1):
            try:  # file writes can wait on a scanner or a slow disk: run them off the event loop
                paths.append(await asyncio.to_thread(store, folder, f"{stem}_{n}", data))
            except Exception as e:
                why = f"{type(e).__name__}: {e}"
                local.append(f"{tag}: image {n} of {len(blobs)} could not be saved ({why})")
        if not paths:  # a full disk or a missing folder: generating again would not help
            raise LocalError(f"could not write to {folder} ({why})")
        if verify and cid:
            got = None
            try:
                got = await asyncio.wait_for(rendered_prompt(client, cid), min(60, JOB_TIMEOUT))
            except Exception as e:
                local.append(f"{tag}: could not read back the rendered prompt ({type(e).__name__})")
            if got is not None:
                score = similarity(prompt, got)
                side = paths[0].with_name(paths[0].name + ".prompt.txt")
                try:
                    await asyncio.to_thread(atomic_write, side, got)
                    local.append(f"{tag}: rendered prompt {score:.0%} identical to yours ({side.name})")
                except Exception as e:  # the image is saved: a missing side file is only a note
                    local.append(f"{tag}: rendered prompt {score:.0%} identical to yours; could not write "
                                 f"{side.name} ({type(e).__name__}: {e})")
                log(local[-1])
        return paths

    async def one(idx, prompt):
        tag = f"job {idx}/{len(jobs)}"
        t0, attempt, entry, client, last = time.monotonic(), 0, {"job": idx}, None, None

        def lose(e, kind, msg):
            if kind == "stop":
                if signed_out(e):
                    mark_dead(client)  # so this session's cookies are never saved
                if not stop["reason"]:
                    stop["reason"] = msg
                    log(f"stopping the queue: {msg}")
            failed.append((idx, prompt, msg))
            entry.update(ok=False, error=msg[:300], kind=kind)
            log(f"{tag} FAILED: {msg}")

        try:
            entry["prompt"] = prompt[:120]
            async with gate:
                if stop["reason"]:
                    failed.append((idx, prompt, f"skipped: {stop['reason']}"))
                    return
                # the connection first, then the account slot: a job that waits for a connection
                # must not sit on a slot another gemweb process could use
                async with pool.acquire() as client:
                    if getattr(pool, "fed", False):  # Chrome may have refreshed the session since the start
                        await adopt_feed([client], pool.started_psid)
                    async with account_slot():
                        while True:
                            if stop["reason"]:  # set while this job waited for its turn or its retry
                                if last is None:  # nothing sent yet: skipped, like the jobs behind it
                                    failed.append((idx, prompt, f"skipped: {stop['reason']}"))
                                    return
                                lose(*last)  # it had its try: that failure stands, no second request
                                break
                            attempt += 1
                            log(f"{tag} started{'' if attempt == 1 else f' (try {attempt})'}: {prompt[:60]}")
                            try:
                                got = await produce(client, idx, prompt, tag)
                            except Exception as e:
                                kind, msg = verdict(e)
                                if kind == "retry" and attempt < GEN_ATTEMPTS and not stop["reason"]:
                                    last = (e, kind, msg)
                                    delay = 8 * attempt + (time.monotonic() % 3)
                                    log(f"{tag} hiccup ({msg[:120]}); retrying in {delay:.0f}s")
                                    await asyncio.sleep(delay)
                                    continue
                                lose(e, kind, msg)
                                break
                            if got is halted:
                                attempt -= 1  # nothing was sent
                                continue
                            entry.update(ok=True, files=[str(p) for p in got[0]])
                            job_files[idx] = entry["files"]
                            for p in got[0]:
                                emit(p)
                            notes.extend(got[1])
                            log(f"{tag} done ({len(got[0])} file(s))")
                            break
        except Exception as e:  # the slot files, the pool, the bookkeeping: nothing may escape a job
            if "ok" not in entry:
                lose(e, *verdict(e))
            else:  # the job already has its result: say it, change nothing
                log(f"{tag}: problem after the job ended ({type(e).__name__}: {e})")
        if "ok" in entry:
            entry.update(tries=attempt, secs=round(time.monotonic() - t0, 1),
                         at=dt.datetime.now().isoformat(timespec="seconds"))
            await asyncio.to_thread(run_log, entry)  # it can wait on its lock: not on the event loop

    ended = []

    async def tracked(idx, prompt):
        await one(idx, prompt)
        ended.append(idx)
        if on_job is not None:
            with contextlib.suppress(Exception):  # the same rule as below
                on_job({"job": idx, "prompt": prompt, "files": list(job_files.get(idx, [])),
                        "error": next((err for i, _, err in failed if i == idx), None),
                        "done": len(ended), "total": len(jobs), "failed": len(failed)})
        if progress is not None:
            with contextlib.suppress(Exception):  # a broken listener must never break a job
                progress(len(ended), len(jobs), len(failed))

    tasks = [asyncio.ensure_future(tracked(i, pr)) for i, pr in enumerate(jobs, 1)]
    try:
        await asyncio.gather(*tasks)
    finally:  # a cancel, or a BaseException out of one job, must not leave its siblings running
        rest = [t for t in tasks if not t.done()]
        for t in rest:
            t.cancel()
        if rest:
            await asyncio.gather(*rest, return_exceptions=True)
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
                        progress=None, on_job=None):
    """Shared core for the CLI and the MCP server. Pass `pool` to reuse live connections.
    `resolution` ('WxH' from the table) picks aspect and size in one go."""
    from gemini_webapi.types.image import GeneratedImage

    aspect, size = plan_jobs(jobs, refs, aspect, gif, chat_mode, parallel, size, resolution)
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
    log(f"{len(jobs)} job(s), up to {width} at a time{shape}" + (", direct prompts" if direct else ""))

    check_output(out)
    own = pool is None
    if own:
        try:
            pool = await Pool(width).start(eager=True)
        except Exception as e:
            kind, msg = classify(e)
            raise QueueStop(msg if kind == "stop" else f"could not connect to Gemini: {msg}") from e
    mine, closed = [], False
    mark = CHATS.set(mine)
    try:
        saved, failed, notes = await run_queue(
            pool, jobs, parallel, out, model, not keep_chat, GeneratedImage,
            [str(Path(r).expanduser()) for r in refs or []], thinking, image_tool, direct, verify, echo,
            size, **({} if progress is None else {"progress": progress}),
            **({} if on_job is None else {"on_job": on_job}))
        log(f"finished: {len(saved)} file(s) saved, {len(failed)} job(s) failed")
        janitor = getattr(pool, "janitor", None)
        if own:  # the one bounded wait for the scheduled deletes is part of the close
            closed = True
            await close_apart(pool)
            if janitor is not None and janitor.left:
                notes.append(f"{len(janitor.left)} working chat(s) could not be removed yet; "
                             "gemweb retries on its next run")
        elif janitor is not None:  # a pool of the MCP server lives on: say what is pending, wait for nothing
            busy = sum(c in janitor.tasks or c in janitor.left for c in mine)
            if busy:
                notes.append(f"{busy} working chat(s) are still being removed; "
                             "gemweb retries in the background")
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
        description="Generate images. Several prompts / -n / --prompts-file form a queue; "
                    f"at most {MAX_PARALLEL} run at the same time.")
    p.add_argument("prompts", nargs="*", help="one or more prompts (each is a job)")
    p.add_argument("--prompts-file", help="text file, one prompt per line (blank lines and # skipped)")
    p.add_argument("-n", "--count", type=int, default=1, help="repeat every prompt N times")
    p.add_argument("-p", "--parallel", type=int, default=MAX_PARALLEL,
                   help=f"jobs at the same time, 1-{MAX_PARALLEL} (default {MAX_PARALLEL})")
    p.add_argument("-i", "--image", action="append",
                   help="reference image for every job (repeatable, up to 10)")
    p.add_argument("-o", "--out", default=str(Path.cwd() / "gemini_web_images"), help="output folder")
    p.add_argument("-m", "--model", default=None, help="model name/id (see: gemweb.py models)")
    p.add_argument("--keep-chat", action="store_true", help="save the chats to your Gemini history")
    p.add_argument("-a", "--aspect", choices=ASPECT_CHOICES,
                   help="aspect ratio, the website's Images-tool setting (default: Gemini picks)")
    p.add_argument("--gif", action="store_true",
                   help="Images tool Format: GIF (Gemini renders it in the background; saved chat)")
    p.add_argument("--chat", action="store_true",
                   help="plain chat instead of the Images tool (no aspect/format controls)")
    p.add_argument("--direct", action="store_true",
                   help="send your prompt to Nano Banana word for word (Gemini does not rewrite it)")
    p.add_argument("--verify", action="store_true",
                   help="read back the prompt Nano Banana got, save it as <image>.prompt.txt (keeps the chat)")
    p.add_argument("-s", "--size", default="native", type=str.lower,
                   choices=["native", "2k", "1k", "4k"],
                   help="native (default) = full original, about 2.7K at 16:9 / 2048 at 1:1; "
                        "2k/1k = smaller copy resized by Google; 4k = not on the website")
    p.add_argument("-r", "--resolution", metavar="WxH",
                   help="pick an exact output size from the table (sets aspect + size); "
                        "see: gemweb.py sizes")
    p.add_argument("--thinking", action="store_true", help="extended thinking (slower, more careful)")
    a = p.parse_args(argv)

    prompts = [pr for pr in a.prompts if pr.strip()]  # a blank prompt is no job
    if a.prompts_file:
        # utf-8-sig: Notepad's BOM is not part of the first line. Only real line breaks split:
        # splitlines() would also cut a prompt at U+2028 and its kin, which come with pasted text.
        for line in re.split(r"\r\n|\r|\n", Path(a.prompts_file).read_text(encoding="utf-8-sig")):
            if line.strip() and not line.lstrip().startswith("#"):
                prompts.append(line.strip())
    if not prompts:
        p.error("give at least one prompt or --prompts-file")
    jobs = [pr for pr in prompts for _ in range(max(1, a.count))]
    try:
        saved, failed, notes = await generate_jobs(
            jobs, a.out, a.model, a.keep_chat, a.image, a.thinking, a.aspect, a.gif, a.chat,
            a.direct, a.verify, a.parallel, size=a.size, resolution=a.resolution)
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


# ---------------------------------------------------------------- doctor

async def doctor(argv):
    """Health check: environment, patches, cookies, account, slots, recent failures.
    Uses no image quota unless --live is given."""
    live = "--live" in argv
    ok = True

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
        print(f"  [..] sign-in fed by Chrome (gemweb extension); last hand-over {when}"
              + ("" if age is not None and age < 1800 else ". Chrome closed? gemweb uses the last values"))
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
    print(f"  [..] working chats waiting to be deleted: {len(waiting)} ({stuck} stuck after "
          f"{TRASH_MAX_TRIES} failed tries)")
    if len(listed) > len(waiting):  # made under other cookies: only that sign-in may delete them
        print("  [..] working chats that belong to another sign-in, left alone: "
              f"{len(listed) - len(waiting)}")
    try:
        pool = Pool(1)
        pool.pinned = False  # the pin is reported below, and --pin must work under a wrong one
        await pool.start()
        c = pool.clients[0]
        status = getattr(c, "account_status", None)
        name = getattr(status, "name", str(status))
        check(name not in ("UNAUTHENTICATED", "None"), "signed in", f"account status {name}")
        number, found = os.environ.get("GEMINI_ACCOUNT_INDEX", "0"), None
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
        if live:
            out = PRIVATE / "doctor"
            saved, failed, _ = await generate_jobs(
                ["A single green apple on a white table, soft daylight."], out, direct=True,
                aspect="1:1", parallel=1, echo=False, pool=pool)
            check(saved and not failed, "live generation", saved[0] if saved else failed[0][2])
        await pool.close()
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
        if isinstance(row, dict):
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
TOOLS = [
    {
        "name": "generate_image",
        "description": (
            "Generate images with Nano Banana on the signed-in Gemini website account (the "
            "account set in gemweb), using the website's Images tool. direct=true (default) sends "
            "each prompt word for word, so write the complete, detailed prompt yourself. Several "
            f"prompts run as a queue: up to {MCP_MAX_JOBS} jobs per call (prompts x count), 4 at a "
            "time, about 37 s each, so allow roughly 10 s per image in a large batch. Files are saved "
            f"as each job finishes. A call with up to {MCP_BACKGROUND_OVER} jobs waits and returns the "
            "saved file paths (with a progress token it also gets one progress notification per finished "
            f"job, carrying that job's file path). A call with more than {MCP_BACKGROUND_OVER} jobs "
            "answers at once with a job id while the images keep generating: call check_job with that id "
            "to get the paths finished so far, as often as you like. background=true/false overrides "
            "that choice."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompts": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                            "maxItems": MCP_MAX_JOBS, "description": "One job per prompt."},
                "count": {"type": "integer", "minimum": 1, "maximum": MCP_MAX_JOBS,
                          "description": "Repeat every prompt this many times "
                                         f"(prompts x count <= {MCP_MAX_JOBS})."},
                "aspect_ratio": {"type": "string", "enum": list(ASPECT_CHOICES)},
                "format": {"type": "string", "enum": ["image", "gif"],
                           "description": "gif takes a few minutes and saves the chat to history."},
                "direct": {"type": "boolean", "description": "Word-for-word prompt (default true). "
                           "false lets Gemini expand the prompt itself."},
                "verify": {"type": "boolean", "description": "Read back the prompt Nano Banana "
                           "actually got and report how close it is (saves the chat)."},
                "input_images": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_REFS,
                                 "description": "Absolute paths of reference images (up to 10)."},
                "output": {"type": "string", "description": "Output folder. Defaults to ./gemini_web_images/."},
                "resolution": {"type": "string", "enum": sorted(resolution_options(),
                                                                key=lambda k: (resolution_options()[k][0], k)),
                               "description": "Exact output size; sets aspect_ratio and size together. "
                                              "Options by aspect:\n" + resolution_table()},
                "size": {"type": "string", "enum": ["native", "2k", "1k"],
                         "description": "native (default): the full original, about 2.7K at 16:9, "
                                        "2048x2048 at 1:1. 2k/1k: smaller copies resized by Google. "
                                        "The website cannot do 4K."},
                "model": {"type": "string", "description": "Optional website model name (see gemweb models)."},
                "background": {"type": "boolean", "description": "true: answer at once with a job id and "
                               "collect the paths with check_job. false: wait for every image. Default: "
                               f"true for more than {MCP_BACKGROUND_OVER} jobs."},
            },
            "required": ["prompts"],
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
]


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
                self.pool = await Pool(MAX_PARALLEL).start(eager=True)
            self.users += 1  # every call in flight, whichever pool it runs on
            return self.pool

    async def _find_account(self):
        """mcp --account <address>: look up that address's number once, before the first pool. A
        failure is this call's error (the server keeps running and the next call tries again)."""
        global ACCOUNT_OVERRIDE
        if not ACCOUNT_ADDRESS or ACCOUNT_OVERRIDE is not None:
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
                if self.pool is not None and self.pool.clients:
                    await refresh_session(self.pool.all_clients(), self.pool.started_psid)
                janitor = getattr(self.pool, "janitor", None)
                if janitor is not None:
                    janitor.sweep()  # working chats an earlier run left behind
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
        prompts, count, refs = args.get("prompts"), args.get("count"), args.get("input_images")
        if isinstance(prompts, str):
            prompts = [prompts]  # one string is one prompt, never a list of its letters
        if not isinstance(prompts, list) or not all(isinstance(p, str) and p.strip() for p in prompts):
            raise ValueError("prompts must be a list of non-empty strings, one job per prompt")
        if count is None:
            count = 1
        if type(count) is not int or not 1 <= count <= MCP_MAX_JOBS:
            raise ValueError(f"count must be a whole number from 1 to {MCP_MAX_JOBS}")
        if len(prompts) * count > MCP_MAX_JOBS:
            raise ValueError(f"at most {MCP_MAX_JOBS} jobs per call (prompts x count)")
        if refs is not None and not (isinstance(refs, list) and all(isinstance(r, str) for r in refs)):
            raise ValueError("input_images must be a list of file paths")
        fmt = arg_text("format", args.get("format")) or "image"
        if fmt not in ("image", "gif"):
            raise ValueError("format must be image or gif")
        output = arg_text("output", args.get("output")) or str(Path.cwd() / "gemini_web_images")
        model = arg_text("model", args.get("model"))
        aspect = arg_text("aspect_ratio", args.get("aspect_ratio"))
        size = arg_text("size", args.get("size")) or "native"
        resolution = arg_text("resolution", args.get("resolution"))
        direct = arg_flag("direct", args.get("direct"), True)
        verify = arg_flag("verify", args.get("verify"), False)
        jobs = [p.strip() for p in prompts for _ in range(count)]
        background = arg_flag("background", args.get("background"), len(jobs) > MCP_BACKGROUND_OVER)
        plan_jobs(jobs, refs, aspect, fmt == "gif", False, MAX_PARALLEL, size, resolution)
        check_output(output)
        return {"jobs": jobs, "output": output, "model": model, "refs": refs, "aspect": aspect,
                "gif": fmt == "gif", "direct": direct, "verify": verify, "size": size,
                "resolution": resolution, "background": background}

    async def _generate(self, a, progress=None, on_job=None):
        """Run settled arguments on the warm pool. Returns (saved, failed, notes)."""
        try:
            pool = await self._get_pool()
        except Exception as e:
            kind, msg = classify(e)
            raise QueueStop(msg if kind == "stop" else f"could not connect to Gemini: {msg}") from e
        seat, stopped = self._sit(pool), False
        try:
            listen = {k: v for k, v in (("progress", progress), ("on_job", on_job)) if v is not None}
            saved, failed, notes = await generate_jobs(
                a["jobs"], a["output"], a["model"], False, a["refs"], False, a["aspect"], a["gif"], False,
                a["direct"], a["verify"], MAX_PARALLEL, echo=False, size=a["size"], pool=pool,
                resolution=a["resolution"], **listen)
            stopped = any(n.startswith("queue stopped:") for n in notes)
        finally:
            self._leave(seat, stopped)  # the reply does not wait for a close
        return saved, failed, notes

    async def call(self, args, progress=None, on_job=None):
        """One generate_image call: wait for every image, or (background) answer with a job id."""
        a = self.settle(args)
        if a["background"]:
            return self._start_job(a)
        saved, failed, notes = await self._generate(a, progress, on_job)
        lines = [f"Saved {len(saved)} file(s):"] + saved + notes
        lines += [f"Job {i} failed: {err}" for i, _, err in failed]
        return {"content": [{"type": "text", "text": "\n".join(lines)}], "isError": not saved}

    # ---- background jobs: generate_image answers at once, check_job hands out what is finished

    def _start_job(self, a):
        import secrets
        jid = secrets.token_hex(3)
        while jid in self.jobs:
            jid = secrets.token_hex(3)
        job = {"id": jid, "total": len(a["jobs"]), "output": a["output"], "saved": [], "failed": [],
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
        lines += [f"Job {i} failed: {err}" for i, err in failed[b:]]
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
                if params.get("name") in ("generate_image", "check_job", "cancel_job"):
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
    print("Now load the extension once, in the Chrome profile that is signed in to your Gemini account:")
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
    global ACCOUNT_OVERRIDE, ACCOUNT_ADDRESS
    args = sys.argv[1:]
    if "--account" in args:  # one-off override: --account 3, or --account you@gmail.com
        i = args.index("--account")
        value = args[i + 1] if i + 1 < len(args) else ""
        ACCOUNT_OVERRIDE = account_number(value)
        ACCOUNT_ADDRESS = address_arg(value) if ACCOUNT_OVERRIDE is None else None
        if ACCOUNT_OVERRIDE is None and ACCOUNT_ADDRESS is None:
            sys.exit("--account needs a number or a Google address, e.g. --account 3 or --account you@gmail.com")
        del args[i:i + 2]
        if ACCOUNT_ADDRESS and args[:1] not in (["gen"], ["mcp"], ["doctor"]):
            sys.exit("--account <address> works with gen, doctor and mcp; give the number for other commands "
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
    if args[0] == "cookie-ui":
        return cookie_ui(open_browser="--no-open" not in args)
    if args[0] == "chrome-setup":
        return chrome_setup(remove="--remove" in args)
    if args[0] == "set-cookie":
        src = args[args.index("--file") + 1] if "--file" in args and args.index("--file") + 1 < len(args) else None
        if "--file" in args and not src:
            sys.exit("usage: gemweb.py set-cookie --file <export.json>")
        return set_cookie(from_clipboard="--clipboard" in args, from_file=src)
    if not VENV_PY.exists():
        sys.exit(LIBRARY_MISSING.format(venv=VENV_PY))
    help_only = any(x in ("-h", "--help") for x in args)
    if not help_only and not COOKIES.exists():
        sys.exit("no cookies yet: run  python gemweb.py set-cookie  first")
    CACHE.mkdir(parents=True, exist_ok=True)

    if args[0] in ("gen", "mcp", "doctor", "accounts", "set-account"):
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
        if ACCOUNT_ADDRESS and not help_only and args[0] != "mcp":
            # find that address's number first, then run on it (the MCP server looks it up before
            # its first pool instead, so it answers its client at once)
            ACCOUNT_OVERRIDE = run_signed_in(find_account(ACCOUNT_ADDRESS))
            os.environ.update(child_env())
            print(f"{mask_address(ACCOUNT_ADDRESS)} is account {ACCOUNT_OVERRIDE}", file=sys.stderr)
        if args[0] == "mcp":
            return mcp_serve()
        if args[0] == "doctor":
            return asyncio.run(doctor(args[1:]))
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
