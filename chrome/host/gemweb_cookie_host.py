"""Native messaging host for the gemweb sign-in feed extension (com.gemweb.cookies).

Chrome starts this program when the extension (and only that extension: see allowed_origins in
com.gemweb.cookies.json) sends a message. Each message is a 4-byte little-endian length plus JSON
on stdin; each reply goes back the same way on stdout. It saves the cookies through gemweb's own
save (lock + atomic write) into the private folder, marks them as fed by Chrome, and answers with
counts and a short fingerprint only. No cookie value is ever printed, logged or sent back.

The popup's account menu asks it too: "accounts" answers the Google accounts the saved sign-in
holds (the last list, or a fresh look: a few seconds), "set_account" makes one of them gemweb's
default and pins its address. Addresses go back to the extension only, never to a log."""
import asyncio
import json
import os
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # the gemweb folder
import gemweb  # noqa: E402

MAX_MESSAGE = 1 << 20  # Chrome sends at most 4 GB; a cookie set is a few KB
MAX_COOKIES = 300


def binary_stdio():
    if sys.platform == "win32":  # no newline translation on the length-prefixed stream
        import msvcrt
        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)


def read_message(stream):
    head = stream.read(4)
    if len(head) < 4:
        return None  # Chrome closed the pipe: done
    size = struct.unpack("<I", head)[0]
    if size > MAX_MESSAGE:
        raise ValueError("message too large")
    body = stream.read(size)
    if len(body) < size:
        return None
    return json.loads(body.decode("utf-8"))


def send_message(stream, obj):
    data = json.dumps(obj, ensure_ascii=True).encode("ascii")
    stream.write(struct.pack("<I", len(data)) + data)
    stream.flush()


def feed_log(entry):
    """One line per hand-over in logs/chrome_feed.jsonl: names and counts, never values."""
    try:
        path = gemweb.PRIVATE / "logs" / "chrome_feed.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=True) + "\n")
    except Exception:
        pass


TAKE_OVER = ("button", "installed")  # a click or a fresh install: Chrome takes over again


def current_file():
    """cookies, source, rotated_at and fed_at of cookies.json ({} and Nones when unreadable)."""
    try:
        data = json.loads(gemweb.read_text(gemweb.COOKIES))
    except Exception:
        return {}, None, 0.0, 0.0
    if not isinstance(data, dict):
        return {}, None, 0.0, 0.0
    cookies = data.get("cookies")

    def num(v):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
    fed_at = num(data.get("fed_at"))
    if fed_at > time.time() + 60:
        fed_at = 0.0  # the clock was set back: do not lock out every later hand-over
    return (cookies if isinstance(cookies, dict) else {}), data.get("source"), num(data.get("rotated_at")), fed_at


def seen_at():
    try:
        return gemweb.FEED_SEEN.stat().st_mtime
    except OSError:
        return None


def current_who():
    cookies, _, _, _ = current_file()
    if "__Secure-1PSID" not in cookies:
        raise LookupError("gemweb has no sign-in yet; click Send now first")
    return gemweb.fingerprint(cookies)


def accounts_reply(refresh=False):
    """The account menu: every account's number and address, gemweb's default and its pin."""
    who = current_who()
    seen = None if refresh else gemweb.seen_accounts(who)
    if seen and 0 <= time.time() - seen[0] < gemweb.ACCOUNTS_FRESH:
        at, found = seen
    else:
        try:
            found = asyncio.run(gemweb.scan_accounts())
        except Exception as e:  # signed out, offline: the same plain words gemweb itself uses
            raise LookupError(gemweb.classify(e)[1]) from None
        if not found:
            raise LookupError("the Gemini page showed no account address")
        seen = gemweb.seen_accounts(who)
        at = seen[0] if seen and seen[1] == found else time.time()
    return {"ok": True, "at": int(at * 1000), "default": gemweb.saved_account(), "pin": gemweb.saved_pin(),
            "accounts": [{"number": n, "address": a} for n, a in found]}


def handle(msg):
    kind = msg.get("type") if isinstance(msg, dict) else None
    if kind == "accounts":
        return accounts_reply(refresh=msg.get("refresh") is True)
    if kind == "set_account":
        number, address = gemweb.choose_account(current_who(), msg.get("number"), msg.get("address"))
        return {"ok": True, "default": number, "pin": address}
    if kind != "cookies":
        return {"ok": False, "error": "unknown message"}
    items = msg.get("cookies")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_COOKIES:
        return {"ok": False, "error": "expected a list of cookies"}
    reason = str(msg.get("reason"))[:20]
    at = msg.get("at")
    at = at / 1000 if isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0 else None
    # the same filter as a cookie export file: text names and values, google.com domains only
    cookies = gemweb.parse_cookie_text(json.dumps(items))
    if "__Secure-1PSID" not in cookies:
        return {"ok": False, "error": "this Chrome profile is not signed in to Google"}
    if "__Secure-1PSIDTS" not in cookies:
        return {"ok": False, "error": "Chrome has not refreshed the Google session yet; it is sent when it does"}
    session = gemweb.fingerprint(cookies)
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "reason": reason, "count": len(cookies), "session": session}
    # compare and write under one lock: two hand-overs started close together cannot reorder
    with gemweb.FileLock(gemweb.COOKIE_LOCK):
        before, source, rotated_at, fed_at = current_file()
        seen = seen_at()
        if source != gemweb.FEED_SOURCE and before and seen is not None and rotated_at > seen                 and reason not in TAKE_OVER:
            feed_log({**entry, "paused": True})
            return {"ok": False, "paused": True, "count": len(cookies), "session": session,
                    "error": "A sign-in saved by hand is in use. Click Send now to let Chrome take over again."}
        if at is not None and source == gemweb.FEED_SOURCE and at < fed_at:
            feed_log({**entry, "stale": True})
            return {"ok": True, "count": len(cookies), "session": session, "changed": 0, "stale": True}
        changed = sorted(k for k in set(cookies) | set(before) if cookies.get(k) != before.get(k))
        if changed or source != gemweb.FEED_SOURCE:
            now = time.time()
            gemweb.atomic_write(gemweb.COOKIES, json.dumps(
                {"cookies": cookies, "rotated_at": now, "source": gemweb.FEED_SOURCE, "fed_at": at or now},
                indent=2))
        gemweb.atomic_write(gemweb.FEED_SEEN, str(time.time()))  # gemweb and doctor read the time of it
    new_signin = gemweb.fingerprint(before) != session if before else None
    feed_log({**entry, "changed": changed[:40], "new_signin": new_signin})
    return {"ok": True, "count": len(cookies), "session": session, "changed": len(changed),
            "new_signin": bool(new_signin)}


def main():
    binary_stdio()
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing but framed replies may reach the real stdout
    while True:
        try:
            msg = read_message(stdin)
        except Exception as e:
            send_message(stdout, {"ok": False, "error": f"unreadable message ({type(e).__name__})"})
            return 1
        if msg is None:
            return 0
        try:
            reply = handle(msg)
        except LookupError as e:  # a plain answer for the popup
            reply = {"ok": False, "error": str(e)[:200]}
        except BaseException as e:  # a busy lock, a full disk, a failed page: say what kind, never the data
            what = "could not save" if isinstance(msg, dict) and msg.get("type") == "cookies" else "failed"
            reply = {"ok": False, "error": f"{what} ({type(e).__name__}: {str(e)[:120]})"}
        send_message(stdout, reply)


if __name__ == "__main__":
    sys.exit(main())
