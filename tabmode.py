"""gemweb tab mode, the gemweb side: images are made by real Gemini tabs in the owner's browser.

The gemweb browser extension drives the tabs (it types the prompt, attaches the pictures, presses
send and waits for the image, as a person would). This file only talks to the small helper the
browser starts for the extension (the tab bridge host), over a local socket:

  gemweb (TabPool, TabClient, BridgeClient)  --127.0.0.1, JSON lines-->  tab bridge host
        --native messaging-->  extension  -->  content script in a Gemini tab

What goes over the bridge: the prompt, the attachment paths, the Images tool settings, and back the
stages, the reply text, the image links and the page's own facts about the message (`timing`: page
steps, reply time, Redo presses, what kind of reply it was). Nothing about the sign-in ever does:
this file reads no sign-in data at all. The model is never passed or changed here.

How a message runs:
- A free tab keeps its chat. Only selected failures before a send can start a new chat (REUSE_FALLBACK).
  Upload failures go straight back to the queue so a paced retry can use another worker.
  Once dispatch starts a lost acknowledgement must never cause a second click.
- A message waits up to QUEUE_TIMEOUT_S for a free tab (another gemweb run may hold all of them).
  When the bridge gives up earlier, the message is asked again here until that time is over; then it
  ends as a TabError with queue_wait True, which is not a failed try (nothing was sent).
- A transient error can be redone by the page itself (Redo > Try again), never by a chat message
  from here. When the page did not find its Redo control, one line "[gemweb] redo not found: ..."
  is printed with what the page showed instead, and the facts stay in TabReply.timing for the run log.
- Three messages in a row that the page did not take end the run (code page_stuck): each further
  try could cost a page load, and page loads are what bring up Google's check. A message counts
  once (the queue's second try of it is not another message), a message any tab takes ("sent")
  starts the row over, and so does a new run. Only the first eligible message may use a new chat.
  A worker that keeps refusing uploads sits out while other warm workers finish (TabPool.park).
  A first failure on an older bridge also parks its lease, since it always picks the first tab.
- A message that gets no sign at all from the bridge (not even "queued") is looked into after
  SILENT_S: the helper is asked whether the extension still answers. If not, the message ends
  with the not-connected stop instead of waiting out gemweb's whole time limit.
- The Redo presses of a message that ended as an error are counted as requests too (redo_presses).
- Attachments are checked here before the helper sees them: pictures only, never a file of the
  private folder (file_specs).
- Pictures: gemweb asks the page for the picture's bytes (fetch_bytes, fetch_bytes_info). The page
  reads the q99 original itself and says what it handed over: "original" or its display "copy".
  An extension that does not say it yet gives source None, and gemweb judges by the bytes as before.
- Google's check and a sign-in page stop the run. Only the owner clears them, by hand, in the Brave
  tab; nothing here ever answers them.

Stdlib only. The gemweb module is handed in as `gw` (pacing, counters, error types).
"""
import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sys
import time
from pathlib import Path

BRIDGE_V = 1
TABS_MAX = 4                     # worker tabs the extension opens at most
LINE_MAX = 1048576               # bytes per JSON line on the socket
FILES_MAX = 10                   # attachments per job
FILE_MAX_BYTES = 20 * 1048576    # each attachment
JOB_MAX_BYTES = 60 * 1048576     # all attachments of one job
FETCH_MAX = 64 * 1048576         # one image fetched through the page
HEAD_BYTES = 32                  # what is looked at of an attachment to see that it is a picture
HEIF_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1",
               b"avif", b"avis")
BMP_HEADERS = (12, 40, 52, 56, 64, 108, 124)  # the sizes a BMP's second header may have
HELLO_TIMEOUT = 5                # seconds for the hello answer
BRIDGE_WAIT = 35                 # seconds a run waits for a usable bridge file
BRIDGE_POLL = 0.5                # seconds between two looks at the bridge file
JOB_TIMEOUT_S = 300              # generation wait after send, redos included (one image; 30 s more per further image)
QUEUE_TIMEOUT_S = 600            # wait for a free tab: another run may hold every tab for several long messages
QUEUE_ASK_MIN = 5                # seconds: the shortest wait one ask is given; a "no free tab" sooner is final
QUEUE_BUSY_WAIT = 1.0            # seconds before a message is asked again after the bridge said "busy"
QUEUE_BUSY_ASKS = 4              # such asks per message (the bridge ends a cancelled job within 3 s)
VISIBLE_ACK = "no free tab for attachments: hidden worker is waiting for the previous previews to clear"
VISIBLE_ADVICE = ("Unminimize the dedicated Gemini window in Brave and leave a Gemini worker tab visible. "
                  "There is no need to refresh or submit again while the queue waits.")
VISIBLE_GAP_S = 2.0              # minimum spacing for clean worker handoffs, rising to 20 s
QUEUE_NOTICE_S = 30              # seconds without a tab before the run says that it is waiting for one
FETCH_WAIT = 45                  # seconds for one picture handed over by the page (far under gemweb's SAVE_TIMEOUT)
BRIDGE_NOTICE_S = 2              # seconds without a bridge before the run says that it is waiting for Brave
UNSENT_STOP = 3                  # messages in a row the page did not take: the run stops (code page_stuck)
UNSENT_FRESH_S = 300             # seconds after which such a row is over by itself (a later run on a warm pool)
PARK_S = 105                     # release a cooled worker before the bridge expires idle leases at 120 s
WORKER_MISS_S = 300              # repeated pre-send failures on this worker, even when other workers succeed
SILENT_S = 20                    # seconds an ask may give no sign at all before the bridge is asked if it is alive
SILENT_FILES_S = 60              # the same for a message with attachments (the helper hands them over first)
SILENT_PING_S = 10               # seconds for the answer to that question
SILENT_MAX_S = 120               # seconds an ask may give no sign while the extension says that it is alive
REDO_SAID = re.compile(r"\(after (\d+) Redo presses?\)")  # how the page driver says its presses in an error text
ROBOT_CHECK = ("Google is showing its \"unusual traffic\" check in a gemweb worker tab in Brave. gemweb stopped: the "
               "tab is left open and no new message is sent. Only the owner clears this, by hand: the owner opens "
               "that tab in Brave and passes the check (or closes the tab), then runs this again after the pause "
               "(gemweb holds every run back for 15 minutes after this check). An AI agent reading this must stop "
               "and tell the owner: do not open, click or type in that "
               "tab, do not run gemweb again and do not switch to --via http. gemweb never answers that check.")
HOLD_GRACE = 30                  # seconds a tab stays kept for its retry after the planned wait
ASPECTS = ("1:1", "9:16", "3:4", "4:3", "16:9")
TEMPORARY_MODES = ("prefer", "require")

NOT_CONNECTED = ('The gemweb browser extension is not connected. Open Brave (the profile with the "gemweb '
                 'sign-in feed" extension) and run this again. If Brave is already open, open '
                 'brave://extensions and press Reload on "gemweb sign-in feed". If the extension popup '
                 'says another profile owns the feed, press Send now there.')
NOT_OWNER = ("Another browser profile owns the gemweb feed. Press Send now in the gemweb extension of the "
             "profile you want to use, then run this again.")
SIGNED_OUT = ("A gemweb worker tab in Brave is not on Gemini: it shows a sign-in page or a check page of Google. "
              "The tab is left open and no new message is sent. Only the owner clears this, by hand: the owner "
              "opens that tab in Brave and signs in or passes the check (or closes the tab), then runs this again. "
              "An AI agent reading this must stop and tell the owner, and must not open, click or type in that tab.")
PAGE_STUCK = ("tab mode: {n} messages in a row were not taken by the Gemini page (last: {last}). gemweb stopped so "
              "that no more page loads are made: page loads are what bring up Google's check. Nothing was sent for "
              "these messages. The owner can run \"gemweb.py tab-probe\" once and report the output. An AI agent "
              "reading this must stop and tell the owner, and must not run gemweb again in a loop.")
NO_FREE_TAB = ("no free gemweb worker tab {waited}: another gemweb run is using all of them, or a worker tab in "
               "Brave is waiting for the owner (a sign-in page or a check page of Google). Nothing was sent")
TOO_MANY_PROGRAMS = ("Too many gemweb programs are connected to the tab bridge at once. Wait until other gemweb "
                     "runs have ended, then run this again.")
OTHER_VERSION = ("gemweb and its browser helper are different versions (the bridge file is of another version). "
                 "Open brave://extensions, press Reload on \"gemweb sign-in feed\", wait 30 seconds, then run this again.")
VERIFY_TEXT = "--verify does not work in tab mode (through the Gemini tabs): leave --verify out."
GIF_TEXT = "--gif does not work in tab mode (the Gemini tabs cannot make GIFs): leave --gif out."
BRIDGE_SILENT = ("The gemweb browser extension took a message and gave no sign of it for {secs} s. gemweb stopped: "
                 "nothing more is sent. Open brave://extensions, press Reload on \"gemweb sign-in feed\", wait 30 "
                 "seconds, then run this again.")
CHAT_GONE = "that chat is not open in a tab"
PROOF_CLIENT = "gemweb-tab-client:"  # what this side signs: the label, the host's nonce, its own nonce
PROOF_HOST = "gemweb-tab-host:"      # what the host signs back: the label, this side's nonce, the host's
BRIDGE_CLOSED = "bridge closed"

# what each tab note says to the owner, once per run (notes not listed here are not shown)
NOTE_TEXTS = {
    "temp_chat_not_found": ("tab mode: the temporary chat switch was not found, these chats are saved in the "
                            'Gemini history (run "gemweb.py tab-probe" and report the output).'),
    "images_tool_not_found": "tab mode: the Images tool button was not found, the prompt was sent without it.",
    "images_tool_unconfirmed": ("tab mode: the Images tool was pressed, but the page gave no sign that it is on: "
                                "check that the saved files are images with the shape you asked for."),
    "images_tool_lost": ("tab mode: the page dropped the Images tool pick before the send, the message went out "
                         "without it: check the saved images and their shape."),
    "redo_not_found": ("tab mode: the page's Redo button was not found under a reply without an image, so that "
                       "reply was not redone. The line about Redo printed above says what the page showed. For a "
                       'closer look run "gemweb.py tab-probe --open temp" once and report the output: in a tab '
                       "whose chat has a reply it looks at the Redo control of the newest reply."),
    "mode_not_set": ("tab mode: the mode picker did not take the Hydrogen pick, the reply came from the mode the "
                     "page showed."),
    "chat_is_saved": ("tab mode: the tab's chat is not a temporary chat, so these messages are saved in the "
                      "Gemini history."),
    "temp_chat_stays": "tab mode: the tab's chat is a temporary chat and stayed one, Gemini will not save it.",
    "images_tool_stays": "tab mode: the Images tool could not be switched off for a plain chat message.",
    "aspect_not_shown": ("tab mode: after the aspect ratio pick the page's button named another shape, check the "
                         "size of the saved image."),
    "aspect_kept": ("tab mode: no shape was asked for, but the shape an earlier message picked in that chat could "
                    "not be taken off: check the shape of the saved image."),
}

ERRORS_VALUE = ("bad_secret", "bad_message", "duplicate_id", "selector_missing", "prompt_not_set",
                "file_unreadable", "too_large")
LIMIT_CODES = ("rate_limited", "rate_limit", "usage_limit")
ERRORS_STOP = ("not_connected", "not_owner", "signed_out", "robot_check", "wrong_account", "page_stuck") + LIMIT_CODES
ERRORS_TAB = ("upload_failed", "send_failed", "tab_closed", "chat_gone", "busy", "internal", "cancelled", "no_tab")
# A failed upload is deliberately absent: changing chat on the same tab only repeats the upload.
REUSE_FALLBACK = ("chat_gone", "selector_missing", "send_failed", "prompt_not_set", "tab_closed")
# the page did not take the message (nothing was sent): UNSENT_STOP of these in a row end the run
UNSENT_CODES = ("send_failed", "prompt_not_set", "selector_missing", "upload_failed")
SEND_STAGES = frozenset(("send_attempted", "sent", "generating", "image", "done"))


class TabError(OSError):
    """The tab or the bridge failed for now (tab closed, chat gone, upload or send not accepted):
    gemweb's queue retries it. It carries no HTTP status on purpose. `code` is the bridge's error
    code ("chat_gone": the chat's tab is gone and nothing was sent; "no_tab": no tab came free).
    `queue_wait` is True when the message only waited for a free tab and was never sent: that is
    not a failed try. `timing` holds the page's facts when the error carried them, `tab` the worker
    tab's label ("t2") when it is known, `sent` whether dispatch may have started (None: not known).
    `unsent_new` is true for the first pre-send failure of each message in the current row."""
    code = None
    queue_wait = False
    visibility_preflight = False
    visibility_deadline = False
    timing = None
    tab = ""
    sent = None
    unsent_new = False


def _dispatched(stages, err):
    """Older drivers send only sent_at. A lost acknowledgement is never evidence for replay."""
    if not SEND_STAGES.isdisjoint(stages) or getattr(err, "sent", None) is True:
        return True
    timing = getattr(err, "timing", None)
    return isinstance(timing, dict) and bool(timing.get("send_attempted") or timing.get("send_ambiguous")
                                             or timing.get("sent_at") is not None)


def _visibility_preflight(facts):
    """Only the driver's explicit, empty, pre-upload acknowledgement permits a handoff."""
    if (not isinstance(facts, dict) or facts.get("visibility_preflight") is not True
            or facts.get("hidden_tab") is not True or facts.get("failed_step") != "stepFiles"
            or facts.get("upload_methods") != [] or type(facts.get("upload_peak")) is not int
            or facts["upload_peak"] != 0 or facts.get("upload_preflight", True) is not True):
        return False
    return not (facts.get("reply_kind") or facts.get("sent_at") is not None or any(facts.get(k) for k in (
        "send_attempted", "send_ambiguous", "prior_unconfirmed", "foreign_draft", "composer_reset",
        "drafted", "typed", "type_ms", "upload_ms", "upload_deferred", "upload_hidden",
        "upload_pending", "rate_limited", "retry_after_s", "redos")))


def _can_transfer(info, job):
    """From 1.6.2 a generic lease is released by the bridge before the clean acknowledgement."""
    if (not isinstance(info, dict) or not job.get("files") or job.get("same_tab")
            or job.get("any_tab") is False):
        return False
    v = str(info.get("ext_version") or "")[:25]
    if not re.fullmatch(r"\d+(?:\.\d+){1,3}", v):
        return False
    return tuple(map(int, v.split("."))) >= (1, 6, 2)


def _empty_upload(facts):
    """An attachment handoff that never showed a single preview."""
    if (not isinstance(facts, dict) or facts.get("failed_step") != "stepFiles"
            or type(facts.get("upload_peak")) is not int or facts["upload_peak"] != 0):
        return False
    methods = facts.get("upload_methods")
    tried = {m for m in methods if isinstance(m, str) and m.strip()} if isinstance(methods, list) else set()
    if facts.get("upload_stale_shell") is True:
        # The wrapper already existed before the job. It alone says nothing about this upload.
        return bool(tried) and facts.get("hidden_tab") is True
    return facts.get("upload_deferred") is True or len(tried) >= 2


def _upload_stalled(facts):
    """Only a hidden reused composer may qualify for a clean retry."""
    return (_empty_upload(facts) and facts.get("hidden_tab") is True and facts.get("reused_chat") is True
            and not (facts.get("composer_reset") or facts.get("prior_unconfirmed") or facts.get("foreign_draft")
                     or facts.get("rate_limited") or facts.get("reply_kind") in ("limit", "policy")))


def _wait_hint(timing, text):
    """Keep only a numeric wait from the page, including the short older-bridge reason."""
    value = timing.get("retry_after_s") if isinstance(timing, dict) else None
    if type(value) in (int, float) and 0 < value < float("inf"):
        return value
    match = re.fullmatch(r"(?:rate_limited|rate_limit|usage_limit):([0-9]{1,10})", str(text or ""))
    return (int(match[1]) or None) if match else None


def _mark(err, code=None, timing=None, tab=None):
    """Hang the bridge's code, the page's timing facts and the tab label on an exception of any
    type (the stop and value errors too). Never raises: an exception that takes no attributes is
    returned as it is."""
    try:
        if code is not None:
            err.code = code
        if isinstance(timing, dict):
            err.timing = dict(timing)
        if isinstance(tab, str) and tab:
            err.tab = tab
    except Exception:
        pass
    return err


def redo_line(timing, notes=()):
    """The one line that keeps the evidence when the page did not find its Redo control (or the
    Try again row) under a reply without a picture, or None when there is nothing to say. The dump
    holds control names only, by the page driver's own rule."""
    dbg = timing.get("redo_dbg") if isinstance(timing, dict) else None
    if not dbg and "redo_not_found" not in (notes or ()):
        return None
    try:
        shown = json.dumps(dbg, ensure_ascii=False, separators=(", ", ": "))[:1500] if dbg \
            else "(the page gave no detail)"
    except (TypeError, ValueError):
        shown = str(dbg)[:1500]
    found = timing.get("redo_found_ms") if isinstance(timing, dict) else None
    return f"redo not found: {shown}" + (f" (redo_found_ms {found})" if found is not None else "")


def redo_presses(err):
    """How many times the page pressed Redo > Try again for a message that ended as an error: from
    the page's facts (an extension that forwards them), else from the words the page driver adds to
    its error text for an extension that does not. Each press was one more generate request."""
    facts = getattr(err, "timing", None)
    n = facts.get("redos") if isinstance(facts, dict) else None
    if type(n) is not int:
        said = REDO_SAID.search(str(err))
        n = int(said.group(1)) if said else 0
    return n if 0 < n <= 20 else 0


def say(gw, text):
    """One line for the owner on stderr, through gemweb's own log when it is handed in."""
    log = getattr(gw, "log", None)
    try:
        if callable(log):
            log(text)
        else:
            print(f"[gemweb] {text}", file=sys.stderr, flush=True)
    except Exception:
        pass


def message_timeout(expect=1):
    """Seconds one message may take from the ask to its reply: the wait for a free tab, the page's
    own time limit (JOB_TIMEOUT_S, 30 s more per further image) and room for a page load and the
    uploads. A caller that puts its own time limit around generate_content uses at least this."""
    count = expect if type(expect) is int and expect >= 1 else 1
    return QUEUE_TIMEOUT_S + JOB_TIMEOUT_S + 30 * (count - 1) + 150


def chat_gone():
    e = TabError(CHAT_GONE)
    e.code = "chat_gone"
    return e


def wrong_account_text():
    n = account_index()
    which = f"number {n}" if n is not None else "the first one"
    return (f"Gemini opened another Google account than {which} in Brave; sign in to that account in Brave "
            "or change the gemweb account")


def proof(secret, label, first, second):
    """What one end of the bridge shows instead of the secret: HMAC-SHA256 over a label and both nonces."""
    return hmac.new(secret.encode("utf-8"), (label + first + second).encode("utf-8"), hashlib.sha256).hexdigest()


def pid_alive(pid):
    """Whether a process with this id runs now. (Never os.kill on Windows: that ends the process.)"""
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k.OpenProcess(0x1000 | 0x00100000, False, pid)  # query limited information, synchronize
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it is there, and it is not ours
        try:
            return k.WaitForSingleObject(handle, 0) == 0x102  # timeout: it has not ended
        finally:
            k.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class _Stop(Exception):
    """Stands in for gemweb.QueueStop when no gemweb module was handed in (tests of this file alone)."""


class _Download(Exception):
    """Stands in for gemweb.DownloadError when no gemweb module was handed in."""


def new_id(prefix="j-"):
    return prefix + secrets.token_hex(6)


def private_dir(gw=None):
    """The private folder: gemweb's own when it is handed in, else the same expression."""
    found = getattr(gw, "PRIVATE", None)
    if found is not None:
        return Path(found)
    return Path(os.environ.get("GEMWEB_PRIVATE") or Path.home() / ".gemini_webapi_private")


def bridge_file(gw=None):
    return private_dir(gw) / "bridge" / "bridge.json"


def account_index():
    """The account number the tab opens (/u/<n>/app): the index gemweb's downloads use, or None for
    the browser's first account."""
    idx = str(os.environ.get("GEMINI_ACCOUNT_INDEX", "")).strip()
    if idx.isdigit() and 0 < int(idx) <= 9:
        return int(idx)
    return None


def _mime_of(path, head):
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"GIF8":
        return "image/gif"
    kind = picture_kind(head)
    if kind in ("heif", "avif", "bmp"):  # by the bytes, as for the kinds above: a wrong file ending says nothing
        return {"heif": "image/heic", "avif": "image/avif", "bmp": "image/bmp"}[kind]
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def picture_kind(head):
    """The picture type the first bytes of a file show (png, jpeg, webp, gif, heif, avif, bmp), or
    None when they show no picture. The same rule as the tab bridge host's."""
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[4:8] == b"ftyp" and head[8:12] in HEIF_BRANDS:
        return "avif" if head[8:12] in (b"avif", b"avis") else "heif"
    if head[:2] == b"BM" and len(head) >= 18 and int.from_bytes(head[14:18], "little") in BMP_HEADERS:
        return "bmp"
    return None


def _plain_path(path):
    """A path as text that can be compared: absolute, one spelling of case and separators, without
    the long-path prefix of Windows and without a separator at its end."""
    text = os.path.normcase(os.path.abspath(path))
    for prefix, start in (("\\\\?\\unc\\", "\\\\"), ("\\\\?\\", "")):
        if text.startswith(prefix):
            text = start + text[len(prefix):]
            break
    return text.rstrip("\\/") or text


def in_private(path, gw=None):
    """Keep attachments outside the private state and isolated browser profile, including aliases.
    Compare names before opening even the image header."""
    browser = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Gemweb" / "Headless"
    homes = {_plain_path(p) for home in (private_dir(gw), browser) for p in (home, os.path.realpath(home))}
    for name in (_plain_path(path), _plain_path(os.path.realpath(path))):
        for folder in homes:
            if name == folder or name.startswith(folder + os.sep):
                return True
    return False


def file_specs(files, gw=None):
    """[{path, name, mime}] for a job's attachments, checked here first (the host checks again):
    never a file of the private sign-in folder, regular files only, pictures only (by their first
    bytes: the page would upload anything else to the chat as it is), at most FILES_MAX, each at
    most FILE_MAX_BYTES, JOB_MAX_BYTES in all."""
    out, total = [], 0
    for item in files or []:
        path = Path(str(item)).expanduser()
        try:
            hidden = in_private(path, gw)  # before anything of it is opened
        except (OSError, ValueError):
            hidden = True  # a path that cannot even be compared is not attached
        if hidden:
            raise ValueError(f"attachment refused: {path.name} lies in gemweb's private sign-in folder, nothing "
                             "from that folder is ever attached")
        try:
            if not path.is_file():
                raise ValueError(f"attachment not found: {path.name}")
            size = path.stat().st_size
            with open(path, "rb") as f:
                head = f.read(HEAD_BYTES)
        except OSError as e:
            raise ValueError(f"attachment cannot be read: {path.name} ({type(e).__name__})") from None
        if picture_kind(head) is None:
            raise ValueError(f"attachment is not a picture: {path.name} (tab mode attaches PNG, JPEG, WebP, GIF, "
                             "HEIC, AVIF and BMP pictures only)")
        if size > FILE_MAX_BYTES:
            raise ValueError(f"attachment too large for tab mode: {path.name} "
                             f"({size // 1048576} MiB, at most {FILE_MAX_BYTES // 1048576} MiB)")
        total += size
        out.append({"path": str(path.resolve()), "name": path.name, "mime": _mime_of(path, head)})
    if len(out) > FILES_MAX:
        raise ValueError(f"tab mode attaches at most {FILES_MAX} files per message, got {len(out)}")
    if total > JOB_MAX_BYTES:
        raise ValueError(f"the attachments of one message are too large for tab mode "
                         f"({total // 1048576} MiB, at most {JOB_MAX_BYTES // 1048576} MiB)")
    return out


class Fetched(tuple):
    """(bytes, mime) of one picture the page handed over, used as that pair by older callers.
    `.info` includes the reported source and reason, plus the visual slot of a matched original."""
    info = None


def _fetch_info(source, why, facts):
    """Only a verified original may carry a zero-based slot within this reply."""
    info = {"source": source if source in ("original", "copy") else None, "why": str(why or "")}
    slot = facts.get("visual_index") if isinstance(facts, dict) else None
    if source == "original" and type(slot) is int and 0 <= slot <= 9:
        info["visual_index"] = slot
    return info


class BridgeClient:
    """The socket to the tab bridge host: one connection, one reader task, answers handed to the
    request that asked (by id). Shared by every TabClient of one TabPool."""

    def __init__(self, gw=None, wait=None):
        self.gw = gw
        self.wait = wait          # seconds connect() waits for a usable bridge (None: BRIDGE_WAIT)
        self.reader = self.writer = None
        self.pump = None          # the reader task
        self.pending = {}         # request id -> asyncio.Queue of its answers
        self.info = {}            # the host's hello answer (ext_version, tabs_max, host_pid)
        self.connects = 0
        self._gate = None
        self.gave_up = 0.0        # monotonic: when the last wait for a bridge ended without one
        self.other_version = False  # the bridge file seen last is of another version (its host runs)
        self._stuck_type = None

    # ---- errors
    def stop_type(self):
        return getattr(self.gw, "QueueStop", _Stop)

    def stop(self, text, code, timing=None):
        """A stop error (the run ends) that carries the bridge's code and the page's facts."""
        return _mark(self.stop_type()(text), code, timing)

    def page_stuck(self, last, n=UNSENT_STOP):
        """The stop for messages the page keeps not taking: a TabError with code page_stuck that is
        a stop error too (gemweb's queue ends the run on it, as on Google's check)."""
        if self._stuck_type is None:
            base = self.stop_type()
            try:
                self._stuck_type = type("TabStop", (base, TabError), {})
            except TypeError:  # the two do not combine: the stop type alone
                self._stuck_type = base
        detail = " ".join(str(last or "").split())[:200] or "no detail"
        err = self._stuck_type(PAGE_STUCK.format(n=n, last=detail))
        return _mark(err, "page_stuck", getattr(last, "timing", None), getattr(last, "tab", None))

    def download_type(self):
        return getattr(self.gw, "DownloadError", _Download)

    def error_for(self, msg):
        """The exception one `error` answer stands for (section 1.3 of the design)."""
        code = str(msg.get("code") or "internal")
        text = " ".join(str(msg.get("message") or "").split())[:300]
        timing = msg.get("timing")  # the page's facts about a failed job (an extension that forwards them)
        if (code not in ERRORS_STOP and isinstance(timing, dict)
                and (timing.get("rate_limited") is True or timing.get("reply_kind") == "limit")):
            code = "rate_limited"  # a concurrent service pause wins over a generic page or transfer failure
        if code == "not_connected":
            return self.stop(NOT_CONNECTED, code, timing)
        if code == "bridge_silent":  # made here (TabClient._watch): the extension answers, the message got no sign
            return self.stop(BRIDGE_SILENT.format(secs=text or "many"), "not_connected", timing)
        if code == "not_owner":
            return self.stop(NOT_OWNER, code, timing)
        if code == "robot_check":
            return self.stop(ROBOT_CHECK, code, timing)
        if code == "signed_out":
            if "unusual traffic" in text:
                return self.stop(ROBOT_CHECK, "robot_check", timing)
            return self.stop(SIGNED_OUT, code, timing)
        if code == "wrong_account":
            return self.stop(wrong_account_text(), code, timing)
        if code in LIMIT_CODES:
            seconds = _wait_hint(timing, text)
            if seconds is not None:
                timing = dict(timing if isinstance(timing, dict) else {}, retry_after_s=seconds)
            source = timing.get("rate_source") if isinstance(timing, dict) else None
            reason = getattr(self.gw, "RATE_SOURCES", {}).get(source) if isinstance(source, str) else None
            if isinstance(timing, dict) and timing.get("local_copy_unavailable") is True:
                cause = f" after {reason}" if reason else ""
                return self.stop(f"3gen paused{cause}. The finished image had no readable local copy.", code, timing)
            if reason and code != "usage_limit":
                return self.stop(f"3gen paused after {reason}.", code, timing)
            what = "usage limit" if code == "usage_limit" else "rate limit"
            return self.stop(f"Gemini reported a {what}. This run has stopped.", code, timing)
        if code == "page_stuck":
            return _mark(self.page_stuck(text), code, timing)
        if code in ERRORS_VALUE:
            hint = ' (run "gemweb.py tab-probe" and report the output)' if code == "selector_missing" else ""
            # the code: _send reads it (a kept chat that failed before the send goes once to a new chat)
            return _mark(ValueError(f"tab mode: {code}: {text or 'no detail'}{hint}"), code, timing)
        if code == "timeout":
            if "no free tab" in text:  # the message only waited in the bridge's queue: nothing was sent
                preflight = text == VISIBLE_ACK and _visibility_preflight(timing)
                err = TabError("A hidden worker is waiting for its previous attachment previews. "
                               "No new files were uploaded and nothing was sent." if preflight
                               else NO_FREE_TAB.format(waited="in time"))
                err.queue_wait = True
                err.visibility_preflight = preflight
                return _mark(err, "no_tab", timing)
            return _mark(TimeoutError(f"tab mode: {text or 'no reply in time'}"), code, timing)
        if code == "fetch_blocked":
            return _mark(self.download_type()(f"the page could not hand over the image ({text or code})"), code)
        if code == "cancelled":  # the bridge's reason stays: the lease was released, another job took the tab, ...
            return _mark(TabError(f"cancelled: {text}" if text and text != code else "the tab job was cancelled"),
                         code, timing)
        return _mark(TabError(f"{code}: {text}" if text else code), code, timing)

    # ---- connection
    @property
    def connected(self):
        return self.writer is not None and self.pump is not None and not self.pump.done()

    def _read_file(self):
        """(port, secret) of a bridge file whose host still runs; None for anything else (a file
        left by a killed host names a port that somebody else may hold by now)."""
        self.other_version = False
        try:
            data = json.loads(bridge_file(self.gw).read_text(encoding="utf-8"))
            port, secret = data.get("port"), data.get("secret")
            if type(port) is int and 0 < port < 65536 and isinstance(secret, str) and secret \
                    and pid_alive(data.get("pid")):
                if data.get("v") == BRIDGE_V:
                    return port, secret
                self.other_version = True  # a running helper of another version: said when the wait ends
        except (OSError, ValueError, AttributeError):
            pass
        return None

    @staticmethod
    def _line(msg):
        data = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(data) > LINE_MAX:
            raise ValueError("tab mode: this message is too large for the bridge (shorten the prompt)")
        return data

    async def _open(self):
        """One try. True when the hello was answered; False when there is no usable bridge yet.
        The secret itself is never sent: the host's challenge is answered with a proof, and nothing
        else goes out before the host has shown its own proof (so a stranger on that port learns
        nothing and is never talked to)."""
        found = self._read_file()
        if found is None:
            return False
        port, secret = found
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port, limit=LINE_MAX + 65536), HELLO_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            return False  # a stale file: its host is gone
        msg, good = None, False
        try:
            raw = await asyncio.wait_for(reader.readline(), HELLO_TIMEOUT)
            first = json.loads(raw) if raw else None
            theirs = first.get("nonce") if isinstance(first, dict) and first.get("type") == "challenge" else None
            mine = secrets.token_hex(16)
            if isinstance(theirs, str) and len(theirs) == 32 and all(c in "0123456789abcdef" for c in theirs) \
                    and theirs != mine:
                writer.write(self._line({"type": "hello", "v": BRIDGE_V, "client": "gemweb", "pid": os.getpid(),
                                         "nonce": mine, "proof": proof(secret, PROOF_CLIENT, theirs, mine)}))
                await writer.drain()
                raw = await asyncio.wait_for(reader.readline(), HELLO_TIMEOUT)
                msg = json.loads(raw) if raw else None
                shown = msg.get("proof") if isinstance(msg, dict) else None
                good = isinstance(shown, str) and hmac.compare_digest(
                    shown.encode("utf-8", "replace"), proof(secret, PROOF_HOST, mine, theirs).encode("ascii"))
            elif isinstance(first, dict) and first.get("type") == "error":
                msg = first
        except (OSError, ValueError, asyncio.TimeoutError, AttributeError):
            msg = None
        if good and isinstance(msg, dict) and msg.get("type") == "hello" and msg.get("ok") is True:
            self.reader, self.writer, self.info = reader, writer, msg
            self.connects += 1
            self.pump = asyncio.ensure_future(self._pump(reader, writer))
            return True
        with contextlib.suppress(Exception):
            writer.close()
        if isinstance(msg, dict) and msg.get("type") == "error":
            # the helper's own reason, in this file's words (the refusal comes before any proof, so its
            # text is not shown). Any other refusal (a wrong pairing value: a stale file) is polled on.
            if msg.get("code") == "not_owner":
                raise self.stop(NOT_OWNER, "not_owner")
            if msg.get("code") == "busy":
                raise self.stop(TOO_MANY_PROGRAMS, "busy")
        return False

    async def connect(self):
        """Read the bridge file, connect, say hello. A missing file, a refused connection or a
        closed socket is polled every BRIDGE_POLL s for up to BRIDGE_WAIT s (the extension looks
        for its helper twice a minute), then it is a queue stop with the not-connected text.
        After BRIDGE_NOTICE_S without a bridge one line says that the run is waiting for Brave.
        The wait is shared: callers that were already waiting when it ended without a bridge stop
        at once, they do not each wait the whole time again."""
        if self._gate is None:
            self._gate = asyncio.Lock()
        asked = time.monotonic()
        async with self._gate:
            if self.connected:
                return self
            if self.gave_up and asked <= self.gave_up:  # the wait this caller stood in line for found no bridge
                raise self.stop(OTHER_VERSION if self.other_version else NOT_CONNECTED, "not_connected")
            wait = BRIDGE_WAIT if self.wait is None else self.wait
            start = time.monotonic()
            deadline = start + max(0.0, wait)
            said = False
            while True:
                if await self._open():
                    self.gave_up = 0.0
                    return self
                now = time.monotonic()
                if now >= deadline:
                    self.gave_up = time.monotonic()
                    raise self.stop(OTHER_VERSION if self.other_version else NOT_CONNECTED, "not_connected")
                if not said and now - start >= BRIDGE_NOTICE_S:
                    said = True
                    say(self.gw, f"tab mode: waiting for the gemweb extension in Brave, up to {max(1, round(deadline - now))} s "
                                 "more (Brave must be open)")
                await asyncio.sleep(BRIDGE_POLL)

    async def _pump(self, reader, writer):
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mid = msg.get("id")
                box = self.pending.get(mid) if isinstance(mid, str) else None
                if box is not None:
                    box.put_nowait(msg)
                elif mid is None and msg.get("type") == "error":  # about the connection: every request ends
                    for other in list(self.pending.values()):
                        other.put_nowait(dict(msg))
        except (OSError, ValueError, asyncio.IncompleteReadError):
            pass  # a dropped socket or a line over the limit: the connection is over
        finally:
            self._drop(writer)

    def _drop(self, writer=None):
        """The connection is over: every waiting request learns it; the next request reconnects."""
        if writer is not None and writer is not self.writer:
            with contextlib.suppress(Exception):
                writer.close()
            return
        old, self.reader, self.writer = self.writer, None, None
        if old is not None:
            with contextlib.suppress(Exception):
                old.close()
        for box in list(self.pending.values()):
            box.put_nowait({"type": "_closed"})

    def _post(self, msg):
        """Write one message without waiting (cancel, release). Never raises."""
        try:
            if self.writer is not None:
                self.writer.write(self._line(msg))
        except Exception:
            pass

    def end(self, mid, code, text=""):
        """End a waiting request from this side with an error answer (the watch of a message that
        gives no sign). The bridge is told to cancel it, in case it comes back to life. Never raises."""
        box = self.pending.get(mid)
        if box is None:
            return False
        self._post({"type": "cancel", "id": mid})
        box.put_nowait({"type": "error", "id": mid, "code": code, "message": text})
        return True

    async def request(self, msg, on_progress=None, on_chunk=None):
        """Send one request and wait for its final answer. Returns the `result` (or `pong`) message,
        raises what its `error` stands for, TabError("bridge closed") when the socket ends first.
        `on_progress(message)` and `on_chunk(message)` run in the caller's task. A request cut short
        (cancelled, timed out by the caller) tells the extension to cancel the job."""
        if not self.connected:
            await self.connect()  # after a closed socket: once, on the next request
        mid = msg.get("id") or new_id()
        msg = dict(msg, id=mid)
        data = self._line(msg)
        box = asyncio.Queue()
        self.pending[mid] = box
        ended = False
        try:
            try:
                self.writer.write(data)
                await self.writer.drain()
            except (OSError, AttributeError):
                ended = True
                self._drop()
                raise TabError(BRIDGE_CLOSED) from None
            while True:
                got = await box.get()
                kind = got.get("type")
                if kind == "_closed":
                    ended = True
                    raise TabError(BRIDGE_CLOSED)
                if kind == "progress":
                    if on_progress is not None:
                        on_progress(got)
                elif kind == "chunk":
                    if on_chunk is not None:
                        on_chunk(got)
                elif kind in ("result", "pong"):
                    ended = True
                    return got
                elif kind == "error":
                    ended = True
                    label = got.get("tab")
                    raise _mark(self.error_for(got), tab=label[:20] if isinstance(label, str) else None)
        finally:
            self.pending.pop(mid, None)
            if not ended and msg.get("type") in ("job", "probe", "fetch"):
                self._post({"type": "cancel", "id": mid})  # a fetch cut short too: the page stops reading

    async def fetch(self, lease, url):
        """The bytes of one image of the lease's newest reply, read by the page itself. Returns
        (bytes, mime) as before; the pair also has `.info`: {"source": "original" | "copy" | None,
        "why": str}, what the page says it handed over (None: an extension that does not say it).
        DownloadError when the page could not fetch it in FETCH_WAIT s or sent something odd."""
        parts, state = [], {"size": 0, "seq": 0, "mime": None}
        bad = self.download_type()

        def on_chunk(m):
            if m.get("seq") != state["seq"]:
                raise bad("the page copy arrived out of order")
            state["seq"] += 1
            if state["mime"] is None and isinstance(m.get("mime"), str):
                state["mime"] = m["mime"]
            try:
                piece = base64.b64decode(m.get("data") or "", validate=True)
            except (ValueError, TypeError):
                raise bad("the page copy arrived damaged") from None
            state["size"] += len(piece)
            if state["size"] > FETCH_MAX:
                raise bad("the page copy is larger than tab mode accepts")
            parts.append(piece)

        t0 = time.monotonic()
        try:
            # its own time limit: the bridge's guard for a fetch is 180 s, and two of those outlast
            # the time gemweb gives the saving of a reply
            res = await asyncio.wait_for(
                self.request({"type": "fetch", "lease": lease, "url": url}, on_chunk=on_chunk), FETCH_WAIT)
        except asyncio.TimeoutError as e:
            if str(e) and time.monotonic() - t0 < FETCH_WAIT - 1:  # the bridge's own "no answer in time"
                raise bad(f"the page could not hand over the image ({e})") from None
            raise bad(f"the page did not hand the image over in {FETCH_WAIT} s") from None
        except Exception as e:
            if getattr(e, "code", None) in LIMIT_CODES:
                self._report_limit(getattr(e, "timing", None), str(e))
            raise
        data = b"".join(parts)
        want = res.get("bytes")
        if type(want) is int and want != len(data):
            raise bad(f"the page copy is incomplete ({len(data)} of {want} bytes)")
        # The page's word comes in the result's own fields (source, why). An extension that does not
        # forward those (the loaded one) still passes the mime of the first part whole, so the word
        # is also read from mime parameters ("image/webp; source=copy; why=timeout") when a page
        # driver writes it there. The result's fields win; the mime is given back plain either way.
        mime, _, extra = (state["mime"] or "").partition(";")
        params = dict((k.strip(), v.strip()) for k, _, v in (p.partition("=") for p in extra.split(";")) if v)
        if res.get("source") in ("original", "copy"):
            source, why = res["source"], res.get("why") if isinstance(res.get("why"), str) else ""
        else:
            source, why = params.get("source"), params.get("why", "")
        if source not in ("original", "copy"):
            source, why = None, ""
        timing = res.get("timing")
        if ((source == "copy" and str(why or "").strip().partition(":")[0] in LIMIT_CODES)
                or (isinstance(timing, dict) and timing.get("rate_limited") is True)):
            self._report_limit(timing, why)
        out = Fetched((data, mime.strip()))
        out.info = _fetch_info(source, " ".join(str(why or "").split())[:120], timing)
        return out

    def _report_limit(self, timing, text):
        """A blocked original can still have a usable display copy. Never lose it or mask a stop."""
        report = getattr(self.gw, "tab_rate_limit", None)
        if callable(report):
            with contextlib.suppress(Exception):
                source = timing.get("rate_source") if isinstance(timing, dict) else None
                report(_wait_hint(timing, text), **({"source": source} if isinstance(source, str) else {}))

    def release(self, lease):
        """Give the lease's tab back (no answer). Never raises."""
        if self.connected:
            self._post({"type": "release", "lease": lease})

    async def ping(self):
        return await self.request({"type": "ping"})

    async def probe(self, account=None, lease=None, open=None):
        """The structure report of the page (the PROBE). Returns the `probe` object."""
        res = await self.request({"type": "probe", "account": account, "lease": lease, "open": open})
        return res.get("probe")

    async def close(self):
        task, self.pump = self.pump, None
        old, self.reader, self.writer = self.writer, None, None
        if old is not None:
            with contextlib.suppress(Exception):
                await old.drain()  # a release written a moment ago still goes out
            with contextlib.suppress(Exception):
                old.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(old.wait_closed(), 2)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        for box in list(self.pending.values()):
            box.put_nowait({"type": "_closed"})


class TabImage:
    """One generated image of a tab reply. `raw` is None: there is no entry to ask Google's
    original-download RPC with, so gemweb fetches the image's own link."""

    def __init__(self, url, cid=None, rid=None, rcid=None, alt="", width=None, height=None):
        self.url = url
        self.title = ""
        self.raw = None
        self.cid, self.rid, self.rcid = cid, rid, rcid
        self.alt = alt
        self.width, self.height = width, height

    def __repr__(self):
        return f"TabImage({self.rid}, {self.width}x{self.height})"


class TabReply:
    def __init__(self, text, images, thoughts, metadata, notes=(), chat_url="", timing=None, tab=""):
        self.text = text
        self.images = images
        self.thoughts = thoughts            # "(thinking seen)" or ""
        self.metadata = list(metadata)      # [cid, rid, rcid], all synthetic
        self.rcid = self.metadata[2]
        self.notes = list(notes)            # the page driver's notes of this message (for the run log too)
        self.chat_url = chat_url            # where the page's own chat id stays
        # the page's facts: steps, reply_ms, redos, redo_dbg, redo_found_ms, reply_kind, build, chat_replies
        self.timing = dict(timing) if isinstance(timing, dict) else {}
        self.tab = tab if isinstance(tab, str) else ""  # the worker tab's label ("t2"), "" when unknown


class TabChat:
    """A chat that is open in one worker tab. gemweb sets `geminiclient` to the connection a retry
    runs on; the chat itself stays with the tab (the TabClient) that made it."""

    def __init__(self, owner, metadata):
        self.owner = owner
        self.metadata = list(metadata)
        self.geminiclient = owner

    @property
    def cid(self):
        return self.metadata[0] if self.metadata else None


class TabClient:
    """One parallel slot of tab mode: a lease on one worker tab. It looks like the library's client
    to gemweb's queue (generate_content, start_chat, close), and knows nothing about the sign-in."""

    gemweb_tab = True
    gemweb_can_continue = True
    gemweb_sticky = False

    def __init__(self, pool):
        self.pool = pool
        self.gw = pool.gw
        self.bridge = pool.bridge
        self.lease = new_id("L-")
        self._running = True
        self.chats = 0       # chats this client started (the n of its synthetic chat id)
        self.replies = 0     # replies it got (the k of its synthetic reply ids)
        self.cid = None      # the synthetic id of the chat its tab shows now
        self.hold = False    # the last reply had no image: the tab is kept for a retry in the same chat
        self.hold_until = 0.0  # monotonic: until then no other job gets this tab (keep_for sets it)
        self.turn = None     # one job per lease at a time
        self.taken = False   # handed out by the pool right now
        self.lent = None     # the client whose tab this one's last message went through (a retry)
        self.tab = ""        # the label of the worker tab its last message ran in ("t2"; "" when unknown)

    @property
    def _live_client(self):
        """The pool's one HTTP session for image downloads (gemweb builds it; never the bridge)."""
        return self.pool.session()

    def start_chat(self, metadata=None, model=None, **kw):
        cid = metadata[0] if isinstance(metadata, (list, tuple)) and metadata else None
        if not cid or cid != self.cid:
            raise chat_gone()
        return TabChat(self, metadata)

    def keep_for(self, wait):
        """gemweb plans a retry in this tab's chat after `wait` seconds: until then (and HOLD_GRACE
        more) the pool gives this tab to no other job. Without this call a tab that ends a job with
        a text-only reply goes back to the pool at once."""
        try:
            secs = max(0.0, float(wait or 0))
        except (TypeError, ValueError):
            secs = 0.0
        if self.hold:
            self.hold_until = time.monotonic() + secs + HOLD_GRACE

    def _job(self, prompt, specs, temporary, image_tool, new_chat, expect, same_tab=False, queue_s=None,
             redo_max=None):
        mode = "off"
        if temporary:
            mode = getattr(self.gw, "setting", lambda name: None)("tab_temporary")
            mode = mode if mode in TEMPORARY_MODES else "prefer"
        aspect = image_tool.get("aspect") if isinstance(image_tool, dict) else None
        count = expect if type(expect) is int and expect >= 1 else 1
        job = {"type": "job", "id": new_id(), "lease": self.lease, "account": account_index(),
               "new_chat": bool(new_chat), "prompt": prompt, "files": specs, "temporary": mode,
               "tool": "images" if image_tool is not None else None,
               "aspect": aspect if aspect in ASPECTS else None, "expect": count,
               "timeout_s": JOB_TIMEOUT_S + 30 * (count - 1),
               "queue_s": queue_s if type(queue_s) is int and queue_s > 0 else QUEUE_TIMEOUT_S}
        if same_tab:
            job["same_tab"] = True  # a message that continues one chat: only that chat's own tab, else chat_gone
        if type(redo_max) is int:
            job["redo_max"] = min(2, max(0, redo_max))  # the remaining budget belongs to the prompt, across attempts
        return job

    async def _watch(self, job, heard):
        """The watch of one request that gives no sign. The extension says "queued" at once for every
        job it takes, so a request without any stage after SILENT_S is looked into: the helper is
        asked whether the extension still answers it. No answer, or "no": the request ends with the
        not-connected stop (not after gemweb's whole time limit, and nothing is sent a second time).
        "Yes" and still no sign after SILENT_MAX_S: the stop with the bridge-is-silent text. A helper
        that does not say it (an older one) is waited on, as before. Over at the first stage."""
        began = time.monotonic()
        await asyncio.sleep(SILENT_FILES_S if job.get("files") else SILENT_S)
        while not heard["n"]:
            try:
                pong = await asyncio.wait_for(self.bridge.ping(), SILENT_PING_S)
            except asyncio.TimeoutError:
                pong = {"ext": False}  # the helper itself does not answer
            except Exception:
                return  # the socket ended, or a stop: the request learns that by itself
            if heard["n"]:
                return
            ext = pong.get("ext") if isinstance(pong, dict) else None
            if ext is False:
                self.bridge.end(job["id"], "not_connected")
                return
            silent = time.monotonic() - began
            if ext is True and silent >= SILENT_MAX_S:
                self.bridge.end(job["id"], "bridge_silent", str(round(silent)))
                return
            await asyncio.sleep(SILENT_S)

    async def _watched(self, job, progress, heard):
        """One request to the bridge with the watch for a bridge that says nothing (_watch)."""
        heard["n"] = 0
        watch = asyncio.ensure_future(self._watch(job, heard))
        try:
            return await self.bridge.request(job, progress)
        finally:
            watch.cancel()

    async def _ask(self, make, on_progress):
        """One message to the bridge with the whole wait for a free tab. `make(queue_s)` builds the
        job (a new id every time). The bridge is told how long the message may still wait (the
        loaded bridge.js waits exactly that long, and frees a lease that sat idle for 120 s by
        itself). When the bridge waited but gave up before that time ("no free tab"), or said
        "busy" while the lease's last job is still being cancelled, the message is asked again, as
        long as nothing of it reached a tab. A 1.6.2+ worker may also yield a generic job before
        any handoff of files or typing. Such waits share the same QUEUE_TIMEOUT_S deadline."""
        began = time.monotonic()
        until = began + QUEUE_TIMEOUT_S
        busy = 0
        visible_wait = None
        visible_gap = VISIBLE_GAP_S
        mine = set()  # the stages of this ask alone (a second send of one message starts anew)
        heard = {"n": 0}  # the stages since the last request to the bridge (the watch reads it)

        def progress(m):
            heard["n"] += 1
            mine.add(m.get("stage"))
            if m.get("stage") == "waiting_visible":
                if m.get("detail") == "pending_upload":
                    mine.add("pending_upload")
                elif m.get("detail") == "queued":
                    mine.add("visibility_queue")
                self.pool.waiting_visible()
            on_progress(m)

        def visibility_timeout(e):
            e.visibility_deadline = True
            e.args = (f"No visible worker became available for attachments in {round(time.monotonic() - began)} s. "
                      "Unminimize the dedicated Gemini window in Brave before retrying the unsent jobs. "
                      "Nothing was uploaded or sent for this message.",)
            return e

        def tell():
            pool = self.pool
            if (visible_wait is None and "waiting_visible" not in mine and "queued" in mine
                    and "tab" not in mine and time.monotonic() - pool.queue_said >= 120):
                pool.queue_said = time.monotonic()
                left = max(1, round(until - time.monotonic()))
                say(self.gw, f"tab mode: waiting for a free worker tab in Brave, up to {left} s more (another "
                             "gemweb run may be using all of them)")

        notice = asyncio.get_running_loop().call_later(QUEUE_NOTICE_S, tell)
        try:
            while True:
                # Recheck after waiting for the pacer, a busy worker or another queue turn. A different
                # process may have encountered a service limit or a verification screen in the meantime.
                self.gw.backoff_check()
                check_pause = getattr(self.gw, "robot_pause_check", None)
                if callable(check_pause):
                    check_pause()
                asked = time.monotonic()
                left = until - asked
                if visible_wait is not None and left <= 1:
                    raise visibility_timeout(visible_wait)
                queue_s = int(left) if visible_wait is not None else int(max(QUEUE_ASK_MIN, left)) + 1
                job = make(min(int(QUEUE_TIMEOUT_S), queue_s))
                try:
                    return await self._watched(job, progress, heard)
                except TabError as e:
                    # A hidden page with an old empty attachment area can yield an idle lease
                    # before any upload. Never transfer a continuation or a possible send.
                    if e.visibility_preflight:
                        if (e.queue_wait and e.code == "no_tab" and "visibility_queue" in mine
                                and "tab" not in mine and not _dispatched(mine, e)
                                and mine.isdisjoint(("files", "typed", "pending_upload"))
                                and until - time.monotonic() <= 1):
                            # The extension had no available worker for the entire wait. No
                            # lease existed to be released. Do not renew the 600 s budget.
                            raise visibility_timeout(e)
                        if (not e.queue_wait or e.code != "no_tab"
                                or not _can_transfer(getattr(self.bridge, "info", None), job)
                                or not mine.isdisjoint(("files", "typed", "pending_upload"))
                                or _dispatched(mine, e) or not _visibility_preflight(e.timing)
                                or e.timing.get("visibility_released", True) is not True
                                or e.timing.get("upload_want", len(job["files"])) != len(job["files"])):
                            raise
                        self.pool.waiting_visible()
                        visible_wait = e
                        now = time.monotonic()
                        delay = max(0.0, visible_gap - (now - asked))
                        visible_gap = min(20.0, visible_gap * 2)
                        if until - now <= delay + 1:
                            if until > now:
                                await asyncio.sleep(until - now)
                            raise visibility_timeout(e)
                        mine.clear()  # the next lease has its own progress, including a new tab
                        if delay:
                            await asyncio.sleep(delay)
                        continue
                    waited = e.queue_wait or e.code == "busy"
                    if not waited or "tab" in mine or _dispatched(mine, e):
                        raise
                    left = until - time.monotonic()
                    if e.code == "busy":
                        busy += 1
                        if busy > QUEUE_BUSY_ASKS or left <= QUEUE_BUSY_WAIT:
                            raise  # its lease stays taken: the queue of gemweb tries the message again
                        await asyncio.sleep(QUEUE_BUSY_WAIT)
                    elif left <= 1 or time.monotonic() - asked < QUEUE_ASK_MIN:
                        # the whole wait is over, or the bridge refused without waiting at all (its
                        # last word: it is not asked in a burst). Not a failed try: nothing was sent
                        if left <= 1 and (visible_wait is not None or "visibility_queue" in mine):
                            raise visibility_timeout(visible_wait or e)
                        secs = round(time.monotonic() - began)
                        if secs >= QUEUE_ASK_MIN:
                            e.args = (NO_FREE_TAB.format(waited=f"after {secs} s"),)
                        raise
                    # else: the bridge waited, but gave up before the time it was given: asked again
        finally:
            notice.cancel()

    async def generate_content(self, prompt, files=None, model=None, temporary=False, image_tool=None,
                               chat=None, expect=None, redo_max=None, message_id=None, **ignored):
        """One message through this client's tab (or, with `chat`, through the tab that chat is open
        in). `model` and the thinking options are ignored: tab mode never passes or changes them."""
        if isinstance(image_tool, dict) and image_tool.get("format") == "gif":
            raise ValueError(GIF_TEXT)
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("the prompt is empty")
        owner = self
        if chat is not None:
            owner = getattr(chat, "owner", None)
            if not isinstance(owner, TabClient) or owner.bridge is not self.bridge:
                raise chat_gone()
        self.lent = owner if owner is not self else None
        return await owner._send(prompt, files, temporary, image_tool, chat, expect, redo_max, message_id)

    async def _send(self, prompt, files, temporary, image_tool, chat, expect, redo_max=None, message_id=None):
        gw = self.gw
        specs = file_specs(files, gw)
        # Identical prompts can be independent jobs (-n). The queue gives a logical message the same
        # local number on each try. Older callers are matched by their prompt and attachment paths.
        key = message_id if type(message_id) is int else hashlib.sha256(
            "\0".join([prompt] + [s["path"] for s in specs]).encode("utf-8", "replace")).hexdigest()
        if self.turn is None:
            self.turn = asyncio.Lock()
        async with self.turn:
            if chat is not None and (not self.cid or getattr(chat, "cid", None) != self.cid):
                raise chat_gone()  # the tab has moved on to another chat meanwhile

            async def pace():
                gw.backoff_check()
                delay = await asyncio.to_thread(gw.pace_reserve, "tab")
                if delay > 0:
                    await asyncio.sleep(delay)

            await pace()
            if chat is None:
                self.chats += 1
                self.cid = f"tab-{self.lease}-{self.chats}"
            cid = self.cid
            # every tab keeps its chat for the next prompt (no reload, no new chat), also after a reply
            # without an image and after a failed message: this client's next message may run in any
            # tab, and what a failed job left in a tab is the bridge's to know (it keeps that per tab).
            # GEMWEB_TAB_REUSE=0 starts a new chat every time
            reuse = chat is None and os.environ.get("GEMWEB_TAB_REUSE", "1").strip() != "0"
            # Only the queue can identify a real retry. Identical prompts may be independent.
            # A temporary upload that stalled before Send gets the existing paced queue retry
            # in a clean composer, even if a different client now owns that message.
            can_reset = reuse and temporary and bool(specs) and type(message_id) is int
            # Overlapping MCP runs share the pool. Other calls finishing must not clear a
            # pending handoff. The queue's per-run context is shared by all of its clients.
            run_info = getattr(gw, "RUN_INFO", None) if can_reset else None
            info = run_info.get() if run_info is not None else None
            resets = info.setdefault("_upload_reset", {}) if isinstance(info, dict) else self.pool._upload_reset
            tried_reset = can_reset and key in resets
            recover = tried_reset and resets[key]
            if recover:
                resets[key] = False  # consumed even if the fresh composer fails
                reuse = False  # new_chat via the page's own control, no nested REUSE_FALLBACK
            seen = set()
            at = {"tab": ""}

            def on_progress(m):
                stage = m.get("stage")
                if stage == "tab" and isinstance(m.get("detail"), str):
                    at["tab"] = m["detail"][:20]  # the worker tab's label ("t2")
                    self.pool.observed(at["tab"])
                if stage in SEND_STAGES:
                    # Charge once at dispatch. The driver can disconnect between click and confirmation.
                    stage = "sent"
                if stage in seen:
                    return
                seen.add(stage)
                if stage == "files":
                    for _ in specs:
                        gw.count_request("up")
                elif stage == "sent":
                    gw.count_request("gen")
                    self.pool.took(at["tab"])  # clear this worker's misses only

            def make(new_chat, same_tab=False):
                return lambda queue_s: self._job(prompt, specs, temporary, image_tool, new_chat, expect,
                                                 same_tab=same_tab, queue_s=queue_s, redo_max=redo_max)

            self.hold, self.hold_until = False, 0.0
            self.tab = ""
            try:
                try:
                    res = await self._ask(make(chat is None and not reuse, chat is not None), on_progress)
                except Exception as e:
                    code = getattr(e, "code", None)
                    timing = getattr(e, "timing", None)
                    if (not reuse or tried_reset or code not in REUSE_FALLBACK or _dispatched(seen, e)
                            or (isinstance(timing, dict) and (timing.get("composer_reset")
                                or timing.get("prior_unconfirmed") or timing.get("foreign_draft")))):
                        raise
                    if code == "tab_closed":
                        self.pool.lost_worker(at["tab"])
                        at["tab"] = ""
                    if code in UNSENT_CODES and self.pool.in_row():
                        # the page did not take the message before this one either, its new chat
                        # included: one ask per try from here, a second one would only load the page more
                        raise
                    # A second handoff also takes its turn and checks for a stop. Count its files anew.
                    await pace()
                    seen.clear()
                    can_reset = False  # the fallback already requested a fresh composer
                    res = await self._ask(make(True), on_progress)
            except BaseException as e:
                self.cid = None  # what the tab shows now is not known: nothing continues it
                self.tab = str(getattr(e, "tab", "") or at["tab"])[:20]
                if isinstance(e, Exception):
                    _mark(e, tab=self.tab)  # for the run log: where it failed, beside the page's facts
                    sent = _dispatched(seen, e)
                    if sent and "sent" not in seen:
                        on_progress({"stage": "sent"})  # dispatch reported only in the final timing
                    with contextlib.suppress(Exception):
                        e.sent = sent
                        if sent:
                            e.queue_wait = False  # never a reason for gemweb to replay a dispatched job
                    facts = getattr(e, "timing", None)
                    if isinstance(facts, dict):
                        if os.environ.get("GEMWEB_TAB_TIMING") == "1":
                            say(gw, f"tab timing ({self.tab or 'tab ?'} {self.lease}, failed): {facts}")
                        line = redo_line(facts)
                        if line:
                            say(gw, line)
                    # the Redo > Try again presses of a message that ended as an error were requests too
                    for _ in range(redo_presses(e)):
                        gw.count_request("redo")
                    stuck = self.pool.not_taken(e, sent, key)
                    if can_reset and not sent and stuck is None:
                        if isinstance(facts, dict) and facts.get("composer_reset"):
                            resets[key] = False  # page already reset this message
                        elif recover and getattr(e, "queue_wait", False) and "tab" not in seen:
                            resets[key] = True  # no worker received the request
                        elif (getattr(e, "code", None) == "upload_failed" and _upload_stalled(facts)
                                and key not in resets):
                            resets[key] = True
                    if getattr(e, "code", None) == "tab_closed":
                        self.pool.lost_worker(self.tab)
                    if not sent and getattr(e, "code", None) in UNSENT_CODES:
                        # A picker that prefers healthy workers can still pick the same broken one
                        # when all the others are busy. Reserve that lease after a repeat failure.
                        if not self.pool.park(self.lease, self.tab, facts):
                            self.bridge.release(self.lease)
                        self.lease = new_id("L-")
                    if stuck is not None:
                        with contextlib.suppress(Exception):
                            stuck.sent = False
                            stuck.unsent_new = getattr(e, "unsent_new", False)
                        raise stuck from e
                raise
            if "sent" not in seen:  # an extension that did not say when it sent: counted here
                gw.count_request("gen")
            timing = res.get("timing")
            tab = res.get("tab") if isinstance(res.get("tab"), str) and res.get("tab") else at["tab"]
            self.tab = tab = tab[:20]
            self.pool.took(tab)  # a successful reply also identifies workers that sent no progress stages
            if os.environ.get("GEMWEB_TAB_TIMING") == "1":
                say(gw, f"tab timing ({tab or 'tab ?'} {self.lease}): {timing}")
            redos = timing.get("redos") if isinstance(timing, dict) else None
            # each Redo > Try again of the page is one more generate request. Its own kind: a "gen"
            # count would move gen_at, which gemweb measures the reply's time from
            for _ in range(redos if type(redos) is int and 0 < redos <= 20 else 0):
                gw.count_request("redo")
            self.replies += 1
            rid, rcid = f"tab-r{self.replies}", f"tab-c{self.replies}"
            images = []
            for entry in res.get("images") or []:
                url = entry.get("url") if isinstance(entry, dict) else None
                if isinstance(url, str) and url:
                    images.append(TabImage(url, cid, rid, rcid, str(entry.get("alt") or ""),
                                           entry.get("width"), entry.get("height")))
            notes = [n for n in res.get("notes") or [] if isinstance(n, str)]
            self.pool.notes.update(notes)
            self.hold = not images
            if not images:
                # the evidence for a reply the page could not redo, always shown and kept (TabReply.timing)
                line = redo_line(timing, notes)
                if line:
                    say(gw, line)
            text = res.get("text")
            return TabReply(text if isinstance(text, str) else "", images,
                            "(thinking seen)" if res.get("thoughts") else "", [cid, rid, rcid], notes,
                            str(res.get("chat_url") or ""), timing, tab)

    async def fetch_bytes(self, url):
        """The image's bytes as the page itself reads them: (bytes, mime). The pair also carries
        `.info` (see fetch_bytes_info)."""
        t0 = time.monotonic()
        got = await self.bridge.fetch((self.lent or self).lease, url)
        if os.environ.get("GEMWEB_TAB_TIMING") == "1":
            with contextlib.suppress(Exception):
                info = getattr(got, "info", None) or {}
                what = info.get("source") or "source not said"
                why = f" ({info['why']})" if info.get("why") else ""
                say(self.gw, f"tab fetch: {len(got[0])} bytes in {time.monotonic() - t0:.2f} s, {what}{why}")
        return got

    async def fetch_bytes_info(self, url):
        """(bytes, {"source": "original" | "copy" | None, "why": str}): the image's bytes as the
        page read them and what the page says they are. "original" is the q99 original, "copy" the
        page's display copy with the short reason in `why` ("timeout", ...). None: the extension
        did not say it (one that is not reloaded yet), and gemweb judges by the first bytes."""
        got = await self.fetch_bytes(url)
        info = getattr(got, "info", None)
        info = info if isinstance(info, dict) else {}
        return got[0], _fetch_info(info.get("source"), info.get("why"), info)

    async def release(self):
        """Give the lease back to the bridge's pool. The tab keeps its chat: the next prompt (of any
        client) goes on in the chat a free tab shows, with no page load. Never raises."""
        self.hold, self.hold_until = False, 0.0
        self.cid = None
        with contextlib.suppress(Exception):
            self.bridge.release(self.lease)

    async def close(self):
        await self.release()
        self._running = False

    async def init(self, **ignored):
        """gemweb opens a closed connection again before it uses it: nothing to sign in here."""
        self._running = True


class TabPool:
    """The pool of tab mode: `size` TabClients on one bridge. No session reload, no rotation, no
    pin check and no usage read happen here."""

    gemweb_tab = True

    def __init__(self, size=TABS_MAX, gw=None, *, bridge=None):
        self.size = max(1, min(int(size), TABS_MAX))
        self.gw = gw
        self.bridge = BridgeClient(gw) if bridge is None else bridge
        self.clients = []
        self.free = None      # the clients nobody uses now, oldest first
        self._changed = None  # set whenever a client comes back
        self.started_psid = None
        self.fed = False
        self.janitor = None
        self.patient = True
        self.pinned = True
        self.sweeps = True
        self.users = 0        # a client is never shared: a timed-out one may always be closed
        self.waiting = 0
        self.last_used = time.monotonic()
        self.notes = set()    # the tab notes of the replies so far (take_notes empties it)
        self.unsent = 0       # messages in a row the page did not take (any tab); a taken message clears it
        self.unsent_row = []  # that row, one entry per message: [key, tries, the queue tries it again]
        self.unsent_at = 0.0  # monotonic: when the row's last entry was counted
        self.parked = {}      # failed lease -> timer that releases just this lease, even with no waiters
        self._warm = set()    # worker labels actually observed in this run
        self._upload_reset = {}  # logical message -> True pending, False already used
        self._visibility_said = False
        self._missed = {}     # worker -> last confirmed pre-send failure, independent of other tabs
        self.queue_said = -1e9  # monotonic: when the run last said that it waits for a free tab
        self._session = None

    def waiting_visible(self):
        """One actionable message per run, shared by all workers waiting on previews."""
        context = getattr(self.gw, "RUN_INFO", None)
        info = context.get() if context is not None else None
        if isinstance(info, dict):
            if info.get("_visibility_said"):
                return
            info["_visibility_said"] = True
        else:
            if self._visibility_said:
                return
            self._visibility_said = True
        say(self.gw, "Waiting for attachment previews. " + VISIBLE_ADVICE)

    def observed(self, tab):
        if tab and tab not in self._warm:
            self._warm.add(tab)
            if self._changed is not None:
                self._changed.set()

    def lost_worker(self, tab):
        self._warm.discard(tab)
        self._missed.pop(tab, None)
        if self.parked and self._prefers_healthy() and len(self._warm) <= len(self.parked):
            self._unpark(next(iter(self.parked)))  # no known alternative remains

    def took(self, tab=""):
        """A page took a message (any tab said "sent", or a reply came back): the row of messages
        that were not taken is over."""
        self.unsent, self.unsent_row = 0, []
        self.observed(tab)
        self._missed.pop(tab, None)

    def new_run(self):
        """A new run starts on this pool (the MCP server keeps one pool for many calls): what an
        earlier run counted does not stop this one at its first message."""
        self.took()
        self._warm.clear()
        self._upload_reset.clear()
        self._visibility_said = False
        self._missed.clear()
        for lease in list(self.parked):
            self._unpark(lease)

    def in_row(self):
        """Whether the message before this one was not taken by the page (a row is going on)."""
        if self.unsent_row and time.monotonic() - self.unsent_at > UNSENT_FRESH_S:
            self.took()  # long ago: that was another run
        return bool(self.unsent_row)

    def not_taken(self, err, sent, key=None):
        """Count one failed try. The page not taking a message (UNSENT_CODES, nothing sent) is
        counted over all tabs, once per MESSAGE: the queue's second try of a message that was
        counted already (the same `key`, after a failure the queue tries again) is not another
        one. The UNSENT_STOP-th message in a row gives the stop error to raise instead (code
        page_stuck), else None. A message that any tab took meanwhile ("sent") starts the row
        over, and so does one that was sent before it failed."""
        with contextlib.suppress(Exception):
            err.unsent_new = False
        if sent:
            self.took(getattr(err, "tab", ""))
            return None
        if getattr(err, "code", None) not in UNSENT_CODES:
            return None
        self.in_row()
        self.unsent_at = time.monotonic()
        tries = getattr(self.gw, "GEN_ATTEMPTS", 2)
        tries = tries if type(tries) is int and tries >= 1 else 2
        again = isinstance(err, TabError)  # a TabError is tried again by the queue, a ValueError is not
        seen = next((r for r in reversed(self.unsent_row) if key is not None and r[0] == key), None)
        if seen is not None and (type(key) is int or (seen[2] and seen[1] < tries)):
            seen[1] += 1  # the second try of that message
            seen[2] = again
        else:
            self.unsent_row.append([key, 1, again])
            with contextlib.suppress(Exception):
                err.unsent_new = True
        self.unsent = len(self.unsent_row)
        if self.unsent < UNSENT_STOP:
            return None
        stop = getattr(self.bridge, "page_stuck", None)
        return (stop or BridgeClient(self.gw).page_stuck)(err, self.unsent)

    def _unpark(self, lease):
        """A timer must never release a reassigned or unrelated lease."""
        timer = self.parked.pop(lease, None)
        if timer is None:
            return
        timer.cancel()
        with contextlib.suppress(Exception):
            self.bridge.release(lease)
        if self._changed is not None:
            self._changed.set()

    def _prefers_healthy(self):
        info = getattr(self.bridge, "info", None)
        info = info if isinstance(info, dict) else {}
        version = re.match(r"^(\d+)\.(\d+)(?:\.|$)", str(info.get("ext_version") or "")[:25])
        return bool(getattr(self.bridge, "avoids_failed_tabs", False) or info.get("avoids_failed_tabs")
                    or (version and tuple(map(int, version.groups())) >= (1, 6)))

    def _capacity(self):
        info = getattr(self.bridge, "info", None)
        tabs = info.get("tabs_max") if isinstance(info, dict) else None
        return min(self.size, tabs if type(tabs) is int and tabs > 0 else TABS_MAX)

    def _warm_capacity(self):
        """Parking must leave a usable slot and must not cause a replacement page load."""
        cap = self._capacity()
        return min(cap, max(1, len(self._warm))) if self._prefers_healthy() else cap

    def park(self, lease, tab="", timing=None):
        """Hold only the failed lease. A newer bridge normally handles the first failure itself.
        Keep the worker out of circulation after repeated failures, multiple methods with no preview
        or a deferred upload in a hidden worker. Do so only when another worker is known. A caller waiting for an
        available worker wakes on either a healthy lease return or the bounded cooldown timer."""
        if not isinstance(lease, str) or not lease or lease in self.parked:
            return False
        if self._prefers_healthy():
            if not tab:
                return False
            self.observed(tab)
            now = time.monotonic()
            previous = self._missed.get(tab)
            self._missed[tab] = now
            # An unrendered upload may still finish attaching. Rest this worker rather than
            # repeating the handoff and risking duplicate files.
            if not _empty_upload(timing) and (previous is None or now - previous > WORKER_MISS_S):
                return False
        room = self._warm_capacity() - 1
        if room < 1:
            return False
        self.parked[lease] = asyncio.get_running_loop().call_later(PARK_S, self._unpark, lease)
        while len(self.parked) > room:
            self._unpark(next(iter(self.parked)))
        if tab:
            say(self.gw, f"worker {tab} failed before sending, using other workers for up to {PARK_S:g}s")
        return True

    async def start(self, eager=True):
        await self.bridge.connect()
        self.new_run()
        self._changed = asyncio.Event()
        self.clients = [TabClient(self) for _ in range(self.size)]
        self.free = list(self.clients)
        return self

    def all_clients(self):
        return []  # nobody here takes rotated sign-in values

    def session(self):
        if self._session is None:
            self._session = self.gw.download_session()
        return self._session

    def take_notes(self):
        """The lines to show for the tab notes seen since the last call (each once). gemweb asks
        this once at the end of a run: what that run counted of messages not taken ends with it."""
        self.new_run()
        seen, self.notes = self.notes, set()
        return [NOTE_TEXTS[n] for n in NOTE_TEXTS if n in seen]

    async def _take(self, prefer):
        """The next free client. A retry asks for the tab that holds its chat (`prefer`) and gets it
        when it is free. A tab kept for a retry (keep_for) is given to no other job before its hold
        runs out; then its chat is given up and the tab is anybody's."""
        while True:
            now = time.monotonic()
            pick = prefer if prefer is not None and prefer in self.free else None
            # A parked lease still occupies a physical tab. Never open extra tabs beyond the run's
            # width to replace it. A held chat already owns its lease and can always resume.
            occupied = len(self.clients) - len(self.free) + sum(c.hold for c in self.free)
            if pick is None or not pick.hold:
                capacity = self._warm_capacity() if self.parked else self._capacity()
                if occupied + len(self.parked) >= capacity:
                    pick = next((c for c in self.free if c.hold and now >= c.hold_until), None)
                elif pick is None:
                    pick = next((c for c in self.free if not c.hold or now >= c.hold_until), None)
                if pick is not None and pick.hold:
                    await pick.release()  # its retry did not come in time: the chat is given up
                    if pick not in self.free:
                        continue  # taken while the release was written
            if pick is not None:
                self.free.remove(pick)
                return pick
            ends = [c.hold_until - now for c in self.free if c.hold]
            self._changed.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._changed.wait(), max(0.05, min(ends)) if ends else None)

    @contextlib.asynccontextmanager
    async def acquire(self, prefer=None):
        self.waiting += 1
        try:
            client = await self._take(prefer)
        finally:
            self.waiting -= 1
        client.taken = True
        self.last_used = time.monotonic()
        try:
            yield client
        finally:
            self.last_used = time.monotonic()
            lent, client.lent = client.lent, None
            if lent is not None and not lent.taken and not lent.hold:
                await lent.release()  # the retry that went through another client's tab has its image
            # a text-only reply keeps its tab only while gemweb plans a retry in that chat (keep_for)
            if not (client.hold and client.hold_until > time.monotonic()):
                await client.release()
            client.taken = False
            self.free.append(client)
            self._changed.set()

    async def close(self):
        clients, self.clients = self.clients, []
        for c in clients:
            await c.close()
        for lease in list(self.parked):
            self._unpark(lease)
        await self.bridge.close()
        session, self._session = self._session, None
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()
