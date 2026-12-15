"""Native messaging host for the gemweb sign-in feed extension (com.gemweb.cookies).

Chrome starts this program when the extension (and only that extension: see allowed_origins in
com.gemweb.cookies.json) sends a message. Each message is a 4-byte little-endian length plus JSON
on stdin; each reply goes back the same way on stdout. It saves the cookies through gemweb's own
save (lock + atomic write) into the private folder, marks them as fed by the extension, and answers with
counts and a short fingerprint only. No cookie value is ever printed, logged or sent back.

The popup's account menu asks it too: "accounts" answers the Google accounts the saved sign-in
holds (the last list, or a fresh look: a few seconds), "set_account" makes one of them gemweb's
default and pins its address. Addresses go back to the extension only, never to a log.

One browser profile owns the feed (Chrome, Brave and other Chromium browsers can all load the
extension): each profile's extension sends its own random id, and only the owner's automatic
hand-overs count. Send now or a fresh install in another profile makes that profile the owner; until
then its hand-overs and account changes are refused, so two browsers or profiles can never take
turns replacing each other's sign-in."""
import asyncio
import json
import math
import os
import re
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
PROFILE_ID = re.compile(r"[A-Za-z0-9-]{8,64}")
OTHER = ("gemweb takes its sign-in from another browser or browser profile. Click Send now here to use "
         "this one instead.")
OLD_EXT = ("This browser runs an older copy of the gemweb extension. Reload it on the extensions page "
           "(chrome://extensions or brave://extensions), then click Send now.")


def profile_of(msg):
    """The sending profile's id, or None (an older extension, or a malformed id)."""
    p = msg.get("profile") if isinstance(msg, dict) else None
    return p if isinstance(p, str) and PROFILE_ID.fullmatch(p) else None


def feed_owner():
    """The owner's id; None when there is none yet (or the file holds no valid id). Any other read
    error is raised: the helper then refuses instead of letting every profile in."""
    try:
        v = gemweb.read_text(gemweb.FEED_OWNER).strip()
    except FileNotFoundError:
        return None
    return v if PROFILE_ID.fullmatch(v) else None


def set_owner(profile):
    if profile is None:
        try:
            gemweb.FEED_OWNER.unlink()
        except OSError:
            pass
    else:
        gemweb.atomic_write(gemweb.FEED_OWNER, profile)


def not_owner_reply(msg):
    """The refusal for a profile that does not own the feed, or None when it may go on."""
    owner = feed_owner()
    if owner is None or profile_of(msg) == owner:
        return None
    return {"ok": False, "other": True, "error": OLD_EXT if profile_of(msg) is None else OTHER}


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
        def paused(state):
            when = time.strftime("%H:%M:%S", time.localtime(math.ceil(state["until"])))
            return {"ok": False, "paused_until": math.ceil(state["until"] * 1000),
                    "error": f"3gen paused account lookup until {when} local time. "
                             "This timer applies to 3gen. Manual Gemini may still work."}
        hold = gemweb.backoff_state()
        if hold:
            return paused(hold)
        try:
            found = asyncio.run(gemweb.scan_accounts())
        except Exception as e:  # the pause can begin after the menu opens
            hold = gemweb.backoff_state()
            if hold:
                return paused(hold)
            raise LookupError(gemweb.classify(e)[1]) from None
        if not found:
            raise LookupError("the Gemini page showed no account address")
        seen = gemweb.seen_accounts(who)
        at = seen[0] if seen and seen[1] == found else time.time()
    return {"ok": True, "at": int(at * 1000), "default": gemweb.saved_account(), "pin": gemweb.saved_pin(),
            "accounts": [{"number": n, "address": a} for n, a in found]}


def handle(msg):
    kind = msg.get("type") if isinstance(msg, dict) else None
    if kind in ("accounts", "set_account"):
        refused = not_owner_reply(msg)  # its menu would show and change another profile's sign-in
        if refused:
            return refused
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
        return {"ok": False, "error": "this browser profile is not signed in to Google"}
    if "__Secure-1PSIDTS" not in cookies:
        return {"ok": False, "error": "Chrome has not refreshed the Google session yet; it is sent when it does"}
    session = gemweb.fingerprint(cookies)
    profile = profile_of(msg)
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "reason": reason, "count": len(cookies), "session": session}
    # compare and write under one lock: two hand-overs started close together cannot reorder
    with gemweb.FileLock(gemweb.COOKIE_LOCK):
        before, source, rotated_at, fed_at = current_file()
        seen = seen_at()
        owner = feed_owner()
        taking_over = reason in TAKE_OVER
        refused = {"ok": False, "other": True, "count": len(cookies), "session": session, "error": OTHER}
        if owner is not None and profile is None:  # an extension from before profile ids: never the owner
            feed_log({**entry, "other_profile": True, "old_extension": True})
            return {**refused, "error": OLD_EXT}
        if source != gemweb.FEED_SOURCE and before and seen is not None and rotated_at > seen \
                and not taking_over:  # a hand-saved sign-in: true for every browser, so it is said first
            feed_log({**entry, "paused": True})
            return {"ok": False, "paused": True, "count": len(cookies), "session": session,
                    "error": "A sign-in saved by hand is in use. Click Send now to let Chrome take over again."}
        if owner is not None and profile != owner and not taking_over:
            feed_log({**entry, "other_profile": True})
            return refused
        if owner is None and profile is not None and not taking_over and before \
                and source == gemweb.FEED_SOURCE and gemweb.fingerprint(before) != session:
            # no owner yet (the first hand-overs after an update): the browser that already holds
            # gemweb's sign-in claims the feed; another one has to click Send now
            feed_log({**entry, "other_profile": True})
            return refused
        switching = profile != owner
        if at is not None and source == gemweb.FEED_SOURCE and at < fed_at and not switching:
            feed_log({**entry, "stale": True})  # only the owner's own reads can be out of date
            return {"ok": True, "count": len(cookies), "session": session, "changed": 0, "stale": True}
        switched = owner is not None and switching
        changed = sorted(k for k in set(cookies) | set(before) if cookies.get(k) != before.get(k))
        if changed or source != gemweb.FEED_SOURCE:
            now = time.time()
            gemweb.atomic_write(gemweb.COOKIES, json.dumps(
                {"cookies": cookies, "rotated_at": now, "source": gemweb.FEED_SOURCE, "fed_at": at or now},
                indent=2))
        if switching:
            set_owner(profile)  # first hand-over, or a take-over by click or install; after the cookies
        gemweb.atomic_write(gemweb.FEED_SEEN, str(time.time()))  # gemweb and doctor read the time of it
    new_signin = gemweb.fingerprint(before) != session if before else None
    feed_log({**entry, "changed": changed[:40], "new_signin": new_signin, **({"profile_switch": True} if switched else {})})
    return {"ok": True, "count": len(cookies), "session": session, "changed": len(changed),
            "new_signin": bool(new_signin)}


def bridge_mode(msg, stdin, stdout):
    """Tab mode: the extension opened a lasting port and said bridge_hello first. Only the profile
    that owns the feed (or any profile while there is no owner yet) gets the bridge; the bridge
    itself lives in tab_bridge_host.py and never sees a cookie."""
    try:
        owner = feed_owner()
        refused = owner is not None and profile_of(msg) != owner
        error = OLD_EXT if profile_of(msg) is None else OTHER
    except BaseException as e:  # an owner file that cannot be read refuses, as it does for hand-overs
        refused, error = True, f"failed ({type(e).__name__})"
    if refused:
        send_message(stdout, {"type": "bridge_refused", "code": "not_owner", "error": error})
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I leaves the script's folder out
    import tab_bridge_host
    return tab_bridge_host.run(msg, stdin, stdout)


def main():
    binary_stdio()
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing but framed replies may reach the real stdout
    first = True
    while True:
        try:
            msg = read_message(stdin)
        except Exception as e:
            send_message(stdout, {"ok": False, "error": f"unreadable message ({type(e).__name__})"})
            return 1
        if msg is None:
            return 0
        if first and isinstance(msg, dict) and msg.get("type") == "bridge_hello":
            return bridge_mode(msg, stdin, stdout)  # until the extension closes the port
        first = False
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
