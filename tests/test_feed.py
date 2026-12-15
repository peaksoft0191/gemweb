"""The Chrome sign-in feed: the native messaging helper, gemweb's feed mode and the extension.
Fake cookie values only, no network; the private folder is a fresh temp folder."""
import asyncio
import base64
import re
import hashlib
import json
import os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="gemweb_feed_"))
os.environ["GEMWEB_PRIVATE"] = str(ROOT / "private")  # before the import: never the real folder
BIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BIN))
import gemweb  # noqa: E402

HOST = BIN / "chrome" / "host" / "gemweb_cookie_host.py"
EXT = BIN / "chrome" / "extension"
CHECKS = []
SECRET = "fakeval-"  # every fake value starts with this, so a leak is easy to find


def check(name, good, detail=""):
    CHECKS.append(bool(good))
    print(("PASS " if good else "FAIL ") + name + (f" ({detail})" if detail and not good else ""), flush=True)


def frame(obj):
    data = json.dumps(obj).encode("utf-8")
    return struct.pack("<I", len(data)) + data


def unframe(raw):
    out = []
    while len(raw) >= 4:
        n = struct.unpack("<I", raw[:4])[0]
        out.append(json.loads(raw[4:4 + n].decode("ascii")))
        raw = raw[4 + n:]
    return out, raw


def host(*messages, raw=b""):
    p = subprocess.run([sys.executable, "-I", str(HOST), "chrome-extension://test/"],
                       input=b"".join(frame(m) for m in messages) + raw, capture_output=True, timeout=60,
                       env={**os.environ})
    replies, rest = unframe(p.stdout)
    return replies, rest, p.returncode, p.stdout + p.stderr


def jar(ts="1", psid="A", extra=None):
    items = [{"name": "__Secure-1PSID", "value": SECRET + "psid-" + psid, "domain": ".google.com"},
             {"name": "__Secure-1PSIDTS", "value": SECRET + "ts-" + ts, "domain": ".google.com"},
             {"name": "SID", "value": SECRET + "sid", "domain": ".google.com"},
             {"name": "OSID", "value": SECRET + "osid", "domain": "gemini.google.com"}]
    return items + (extra or [])


def saved():
    return json.loads(gemweb.COOKIES.read_text(encoding="utf-8"))


def host_checks():
    good = {"type": "cookies", "reason": "test", "cookies": jar("1", extra=[
        {"name": "TRACK", "value": SECRET + "x", "domain": ".example.com"}])}
    replies, rest, rc, everything = host(good)
    data = saved()
    check("a valid hand-over is saved through gemweb: google.com cookies only, marked as fed by Chrome",
          rc == 0 and not rest and len(replies) == 1 and replies[0].get("ok") is True and replies[0]["count"] == 4
          and data.get("source") == gemweb.FEED_SOURCE and "TRACK" not in data["cookies"]
          and data["cookies"]["__Secure-1PSIDTS"] == SECRET + "ts-1" and type(data.get("rotated_at")) is float
          and gemweb.FEED_SEEN.exists(), f"{replies} rc {rc}")
    check("the reply names counts and a fingerprint, never a value",
          replies[0].get("session") == gemweb.fingerprint(data["cookies"]) and SECRET.encode() not in everything)
    log = (gemweb.PRIVATE / "logs" / "chrome_feed.jsonl").read_text(encoding="utf-8")
    check("the feed log lists changed names and counts, never a value",
          SECRET not in log and "__Secure-1PSIDTS" in log and json.loads(log.splitlines()[-1])["count"] == 4, log[-200:])
    mtime = gemweb.COOKIES.stat().st_mtime_ns
    seen = gemweb.FEED_SEEN.stat().st_mtime_ns
    time.sleep(0.05)
    replies, rest, rc, everything = host(good, good)
    check("the same cookies again: two replies on one pipe, nothing changed, cookies.json not rewritten, "
          "the hand-over time refreshed",
          rc == 0 and [r.get("changed") for r in replies] == [0, 0] and gemweb.COOKIES.stat().st_mtime_ns == mtime
          and gemweb.FEED_SEEN.stat().st_mtime_ns > seen, f"{replies}")
    replies, _, rc, _ = host({"type": "cookies", "cookies": jar("2")})
    check("a refreshed PSIDTS is saved and counted as one change",
          replies[0].get("changed") == 1 and saved()["cookies"]["__Secure-1PSIDTS"] == SECRET + "ts-2", f"{replies}")
    before = gemweb.COOKIES.read_bytes()
    bad = [{"type": "cookies", "cookies": [c for c in jar("3") if c["name"] != "__Secure-1PSIDTS"]},
           {"type": "cookies", "cookies": "not a list"},
           {"type": "cookies", "cookies": jar("4") * 80},
           {"type": "cookies", "cookies": []},
           {"type": "cookies", "cookies": [{"name": "__Secure-1PSID", "value": "x\ny", "domain": ".google.com"}]},
           {"type": "delete-everything"},
           ["not", "an", "object"]]
    replies, rest, rc, everything = host(*bad)
    check("signed out, wrong shapes, too many cookies, control characters and unknown messages are refused "
          "one by one and change nothing",
          rc == 0 and len(replies) == len(bad) and all(r.get("ok") is False and r.get("error") for r in replies)
          and "not refreshed" in replies[0]["error"] and gemweb.COOKIES.read_bytes() == before
          and SECRET.encode() not in everything, f"{replies}")
    replies, _, _, _ = host({"type": "cookies", "cookies": [c for c in jar("3") if c["name"] != "__Secure-1PSID"]})
    check("no __Secure-1PSID at all is reported as signed out",
          "not signed in" in replies[0]["error"] and gemweb.COOKIES.read_bytes() == before, f"{replies}")
    replies, rest, rc, _ = host(raw=struct.pack("<I", (1 << 20) + 1) + b"x" * 10)
    check("an oversized frame gets one error reply and the helper ends",
          rc == 1 and len(replies) == 1 and replies[0]["ok"] is False and gemweb.COOKIES.read_bytes() == before, f"{replies}")
    replies, rest, rc, _ = host(raw=b"\x05\x00")
    check("a truncated frame ends the helper quietly", rc == 0 and not replies)
    replies, _, _, _ = host({"type": "cookies", "cookies": jar("1", psid="B")})
    log = (gemweb.PRIVATE / "logs" / "chrome_feed.jsonl").read_text(encoding="utf-8").splitlines()
    check("a new sign-in in Chrome is taken over and logged as such",
          replies[0]["ok"] and saved()["cookies"]["__Secure-1PSID"] == SECRET + "psid-B"
          and json.loads(log[-1])["new_signin"] is True and replies[0]["new_signin"] is True)
    newer, older = int(time.time() * 1000), int((time.time() - 100) * 1000)
    replies, _, _, _ = host({"type": "cookies", "at": newer, "cookies": jar("200", psid="B")},
                            {"type": "cookies", "at": older, "cookies": jar("100", psid="B")})
    check("hand-overs carry the time Chrome was read: an older read arriving later is not saved",
          [r.get("ok") for r in replies] == [True, True] and replies[1].get("stale") is True
          and saved()["cookies"]["__Secure-1PSIDTS"] == SECRET + "ts-200" and saved()["fed_at"] == newer / 1000, f"{replies}")
    time.sleep(0.05)
    gemweb.save_cookies_file({"__Secure-1PSID": SECRET + "psid-F", "__Secure-1PSIDTS": SECRET + "ts-f"})
    hand = gemweb.COOKIES.read_bytes()
    replies, _, _, everything = host({"type": "cookies", "reason": "timer", "at": newer + 9000, "cookies": jar("300", psid="B")},
                                     {"type": "cookies", "reason": "startup", "cookies": jar("301", psid="B")})
    check("a save by hand after the last hand-over pauses the feed: timer and startup hand-overs leave it alone",
          all(r.get("paused") is True and r.get("ok") is False for r in replies) and gemweb.COOKIES.read_bytes() == hand
          and SECRET.encode() not in everything, f"{replies}")
    replies, _, _, _ = host({"type": "cookies", "reason": "button", "cookies": jar("302", psid="B")})
    check("Send now in the extension lets Chrome take over again",
          replies[0].get("ok") is True and saved().get("source") == gemweb.FEED_SOURCE
          and saved()["cookies"]["__Secure-1PSIDTS"] == SECRET + "ts-302", f"{replies}")


def owner_checks():
    """Two browsers or profiles with the extension: only the owner's automatic hand-overs count."""
    P1, P2 = "profile-one-0001", "profile-two-0002"
    feed_log = gemweb.PRIVATE / "logs" / "chrome_feed.jsonl"

    def owner():
        return gemweb.FEED_OWNER.read_text(encoding="utf-8") if gemweb.FEED_OWNER.exists() else None

    def last_log():
        return json.loads(feed_log.read_text(encoding="utf-8").splitlines()[-1])

    try:
        gemweb.FEED_OWNER.unlink()
    except OSError:
        pass
    replies, _, _, _ = host({"type": "cookies", "reason": "button", "profile": P1, "cookies": jar("400", psid="C")})
    check("a hand-over with a profile id makes that profile the owner",
          replies[0].get("ok") is True and owner() == P1 and saved()["cookies"]["__Secure-1PSID"] == SECRET + "psid-C",
          f"{replies}")
    held = gemweb.tab_rate_limit(7, source="download")
    replies, _, _, _ = host({"type": "accounts", "profile": P1, "refresh": True})
    reply = replies[0]
    check("the account menu reports its local pause with an accurate deadline and no account-wide claim",
          reply.get("ok") is False and "account lookup" in reply.get("error", "")
          and abs(reply.get("paused_until", 0) - held["until"] * 1000) < 1
          and "every gemweb run" not in reply.get("error", "") and gemweb.backoff_state() == held)
    quota = gemweb.tab_rate_limit(usage=True)
    copies = [gemweb.tab_rate_limit(120, source=label) for label in (None, "download", "page")]
    check("local copies preserve an explicit usage wait, reason and backoff level",
          all(after == quota for after in copies) and quota["until"] - time.time() > 3595)
    gemweb.BACKOFF_FILE.unlink()  # synthetic timer under the suite's temporary root
    before, seen_before = gemweb.COOKIES.read_bytes(), gemweb.FEED_SEEN.stat().st_mtime_ns
    time.sleep(0.02)
    replies, _, _, everything = host(
        *[{"type": "cookies", "reason": r, "profile": P2, "cookies": jar("401", psid="D")}
          for r in ("timer", "refreshed", "startup", "updated")])
    check("another profile's automatic hand-overs (timer, refreshed, startup, a reload or update) are refused "
          "and change nothing, not even the last-seen time",
          len(replies) == 4 and all(r.get("ok") is False and r.get("other") is True and "Send now here" in r["error"]
                                    and "another browser" in r["error"] for r in replies)
          and gemweb.COOKIES.read_bytes() == before and owner() == P1
          and gemweb.FEED_SEEN.stat().st_mtime_ns == seen_before and SECRET.encode() not in everything, f"{replies}")
    replies, _, _, _ = host({"type": "accounts", "profile": P2},
                            {"type": "set_account", "number": 0, "address": "x@example.com", "profile": P2},
                            {"type": "set_account", "number": 0, "address": "x@example.com", "profile": P1})
    check("another profile's account menu is refused (it would show and change the owner's accounts); the owner's "
          "own menu is not",
          [r.get("other") for r in replies[:2]] == [True, True] and replies[2].get("other") is not True
          and replies[2].get("ok") is False and "another browser" not in replies[2].get("error", "")
          and gemweb.saved_pin() is None, f"{replies}")
    check("gemweb counts the refused hand-overs (doctor tells you about the other browser or profile)",
          gemweb.feed_refused() >= 4, str(gemweb.feed_refused()))
    replies, _, _, _ = host({"type": "cookies", "reason": "button", "profile": P2, "cookies": jar("402", psid="D")})
    check("Send now in the other profile switches the owner and saves its sign-in; the log notes the switch, and "
          "doctor stops counting the refusals from before it",
          replies[0].get("ok") is True and replies[0].get("new_signin") is True and owner() == P2
          and saved()["cookies"]["__Secure-1PSID"] == SECRET + "psid-D" and last_log().get("profile_switch") is True
          and gemweb.feed_refused() == 0, f"{replies} {last_log()} {gemweb.feed_refused()}")
    now = int(time.time() * 1000)
    replies, _, _, _ = host({"type": "cookies", "reason": "timer", "profile": P2, "at": now + 5000, "cookies": jar("403", psid="D")},
                            {"type": "cookies", "reason": "button", "profile": P1, "at": now, "cookies": jar("404", psid="C")})
    check("a take-over whose read is older than the owner's last one still switches (only the owner's own reads "
          "can be out of date)",
          [r.get("ok") for r in replies] == [True, True] and not replies[1].get("stale") and owner() == P1
          and saved()["cookies"]["__Secure-1PSIDTS"] == SECRET + "ts-404", f"{replies}")
    replies, _, _, _ = host({"type": "cookies", "reason": "timer", "profile": P2, "cookies": jar("405", psid="D")},
                            {"type": "cookies", "reason": "installed", "profile": P2, "cookies": jar("406", psid="D")})
    check("then the other profile's timer is refused, and a fresh install there takes the feed",
          replies[0].get("other") is True and replies[1].get("ok") is True and owner() == P2
          and saved()["cookies"]["__Secure-1PSIDTS"] == SECRET + "ts-406", f"{replies}")
    replies, _, _, _ = host(*[{"type": "cookies", "reason": r, "profile": p, "cookies": jar("407", psid="E")}
                              for r, p in (("timer", None), ("button", None), ("installed", None),
                                           ("timer", "../../x"), ("button", "a" * 65))])
    check("an extension without a valid profile id (an older copy, or a malformed id) never feeds or takes over "
          "while there is an owner, and is told to reload",
          all(r.get("other") is True and "older copy" in r["error"] for r in replies) and owner() == P2
          and saved()["cookies"]["__Secure-1PSID"] == SECRET + "psid-D", f"{replies}")
    gemweb.save_cookies_file({"__Secure-1PSID": SECRET + "psid-F", "__Secure-1PSIDTS": SECRET + "ts-f"})
    hand = gemweb.COOKIES.read_bytes()
    replies, _, _, _ = host({"type": "cookies", "reason": "timer", "profile": P1, "cookies": jar("408", psid="C")})
    check("while a sign-in saved by hand is in use, a non-owner is told that (not 'another browser')",
          replies[0].get("paused") is True and "saved by hand" in replies[0]["error"] and gemweb.COOKIES.read_bytes() == hand,
          f"{replies}")
    replies, _, _, _ = host({"type": "cookies", "reason": "button", "profile": P2, "cookies": jar("409", psid="D")})
    gemweb.FEED_OWNER.unlink()
    replies, _, _, _ = host({"type": "cookies", "reason": "timer", "profile": P1, "cookies": jar("410", psid="C")},
                            {"type": "cookies", "reason": "timer", "profile": P2, "cookies": jar("411", psid="D")})
    check("with no owner yet (first hand-overs after an update), the browser that already holds gemweb's sign-in "
          "claims the feed and the other one is refused",
          replies[0].get("other") is True and replies[1].get("ok") is True and owner() == P2
          and saved()["cookies"]["__Secure-1PSID"] == SECRET + "psid-D", f"{replies}")
    gemweb.FEED_OWNER.write_text("not a valid id!", encoding="utf-8")
    replies, _, _, _ = host({"type": "cookies", "reason": "timer", "profile": P2, "cookies": jar("412", psid="D")})
    check("an owner file without a valid id counts as no owner (the feed never locks itself out)",
          replies[0].get("ok") is True and owner() == P2, f"{replies}")
    gemweb.FEED_OWNER.unlink()
    gemweb.FEED_OWNER.mkdir()  # unreadable as a file: any read error but "missing" must refuse, never let in
    replies, _, _, _ = host({"type": "cookies", "reason": "timer", "profile": P2, "cookies": jar("413", psid="D")},
                            {"type": "set_account", "number": 0, "address": "x@example.com", "profile": P1})
    gemweb.FEED_OWNER.rmdir()
    check("an owner file that cannot be read refuses instead of letting every profile in",
          [r.get("ok") for r in replies] == [False, False]
          and all(r.get("error", "").startswith(("could not save (", "failed (")) for r in replies)
          and saved()["cookies"]["__Secure-1PSIDTS"] == SECRET + "ts-412", f"{replies}")


class Jar:
    def __init__(self, values):
        self.values = dict(values)

    @property
    def jar(self):
        return [type("C", (), {"name": k, "value": v})() for k, v in self.values.items()]


class Client:
    _running = True
    _live_client = None  # the rotation request goes through it (stubbed here)

    def __init__(self, values, dead=False):
        self._jar = Jar(values)
        self.gemweb_dead = dead
        self.set_calls = []

    @property
    def cookies(self):
        return self._jar

    @cookies.setter
    def cookies(self, value):
        self.set_calls.append(dict(value))
        self._jar.values.update(value)


async def mode_checks():
    import importlib
    R = importlib.import_module("gemini_webapi.utils.rotate_1psidts")  # the module, not the function
    gemweb.save_cookies_file({"__Secure-1PSID": "A", "__Secure-1PSIDTS": "ts-new", "SID": "s",
                              "OSID": "o-new"}, source=gemweb.FEED_SOURCE)
    rotations = []

    async def fake_rotate(*a, **k):
        rotations.append(1)
    real, R.rotate_1psidts = R.rotate_1psidts, fake_rotate
    try:
        a = Client({"__Secure-1PSID": "A", "__Secure-1PSIDTS": "ts-old", "SID": "s", "OSID": "o-old"})
        b = Client({"__Secure-1PSID": "A", "__Secure-1PSIDTS": "ts-old", "SID": "s"})
        dead = Client({"__Secure-1PSID": "A", "__Secure-1PSIDTS": "ts-old"}, dead=True)
        took = await gemweb.refresh_session([a, b, dead], "A", force=True)
        check("feed mode: no rotation request at all, even when forced; live connections take Chrome's newer "
              "PSIDTS; Gemini-only cookies and signed-out connections are left alone",
              took is True and not rotations and a.set_calls == [{"__Secure-1PSIDTS": "ts-new"}]
              and b.set_calls == [{"__Secure-1PSIDTS": "ts-new"}] and not dead.set_calls
              and not gemweb.ROTATE_MARK.exists(), f"{took} {rotations} {a.set_calls} {b.set_calls}")
        again = await gemweb.refresh_session([a, b], "A")
        check("nothing new: nothing is handed over", again is False and len(a.set_calls) == 1)
        other = Client({"__Secure-1PSID": "Z", "__Secure-1PSIDTS": "t"})
        check("a pool of another sign-in takes nothing from the file",
              await gemweb.refresh_session([other], "Z") is False and not other.set_calls)
        pool = gemweb.Pool(1)
        pool.clients, pool.started_psid, pool.cookies = [a], "A", {"__Secure-1PSID": "A"}
        a._jar.values["NID"] = "changed-by-google"
        before = gemweb.COOKIES.read_bytes()
        await pool.keep_cookies()
        check("feed mode: closing a pool writes nothing back (Chrome's values are the newer ones)",
              gemweb.COOKIES.read_bytes() == before)
        from gemini_webapi.exceptions import AuthError
        kind, msg = gemweb.classify(AuthError("x"))
        check("feed mode: a rejected session says to open Chrome, not to paste cookies",
              kind == "stop" and "Chrome" in msg and "cookie-ui" not in msg, msg)
        cache = R.get_cookies_cache_path(base_psid="A")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text("{}", encoding="utf-8")
        future = time.time() + 60  # newer than cookies.json, as a client close leaves it
        os.utime(cache, (future, future))
        await gemweb.before_login("A")
        check("feed mode: the library's cookie cache is removed before every login, even when it is newer "
              "than Chrome's hand-over (a client close rewrites it with older values)", not cache.exists())
        kind, msg = gemweb.classify(type("E", (Exception,), {"status_code": 401})("401 Unauthorized"))
        check("feed mode: an HTTP 401/403 also points to Chrome, not to cookie-ui",
              kind != "stop" or "cookie-ui" not in msg, msg)
        gemweb.save_cookies_file({"__Secure-1PSID": "A", "__Secure-1PSIDTS": "by-hand"})
        rotations.clear()
        gemweb.ROTATE_MARK.unlink(missing_ok=True)
        await gemweb.refresh_session([a], "A", force=True)
        check("a save by hand ends feed mode: gemweb rotates again as before",
              gemweb.cookies_source() is None and rotations == [1], f"{rotations}")
        cache.write_text("{}", encoding="utf-8")
        await gemweb.before_login("A")
        check("hand mode: the library's cookie cache stays (it holds gemweb's own rotations)", cache.exists())
        await retire_checks()
    finally:
        R.rotate_1psidts = real


class FakePool:
    def __init__(self, psid):
        self.started_psid, self.closed = psid, 0

    async def close(self):
        self.closed += 1


async def retire_checks():
    gemweb.save_cookies_file({"__Secure-1PSID": "B", "__Secure-1PSIDTS": "t"}, source=gemweb.FEED_SOURCE)
    svc = gemweb.Service.__new__(gemweb.Service)
    svc.closing, svc.lock = set(), asyncio.Lock()
    busy, idle, same = FakePool("A"), FakePool("A"), FakePool("B")
    svc.pool, svc.seat = busy, gemweb.Seat(busy)
    svc.seat.calls = 1
    await svc._retire_if_resigned()
    await asyncio.sleep(0)
    check("a new sign-in in cookies.json retires a busy pool: no later call gets it, it closes after its last call",
          svc.pool is None and svc.seat is None and busy.closed == 0)
    svc.pool, svc.seat = idle, None
    await svc._retire_if_resigned()
    await asyncio.sleep(0.01)
    check("an idle pool of the old sign-in closes at once", svc.pool is None and idle.closed == 1)
    svc.pool = same
    await svc._retire_if_resigned()
    check("a pool of the saved sign-in stays", svc.pool is same and same.closed == 0)


def setup_checks():
    import types
    feed = ROOT / "feed dir 50% Jx"
    (feed / "host").mkdir(parents=True)
    (feed / "extension").mkdir()
    shutil.copy(HOST, feed / "host" / HOST.name)
    shutil.copy(BIN / "gemweb.py", ROOT / "gemweb.py")  # the helper imports gemweb from two folders up
    (feed / "extension" / "manifest.json").write_text("{}", encoding="utf-8")
    calls = []
    real_dir, real_run = gemweb.FEED_DIR, gemweb.subprocess.run
    gemweb.FEED_DIR = feed
    gemweb.subprocess.run = lambda cmd, **k: calls.append(cmd) or types.SimpleNamespace(returncode=0, stdout="", stderr="")
    try:
        gemweb.chrome_setup()
    finally:
        gemweb.FEED_DIR, gemweb.subprocess.run = real_dir, real_run
    bat = (feed / "host" / "run_host.bat").read_bytes()
    manifest = json.loads((feed / "host" / f"{gemweb.FEED_HOST}.json").read_text(encoding="utf-8"))
    check("chrome-setup: the helper bat finds the script beside itself (%~dp0, safe with % in folder names), "
          "the manifest allows only the extension, and the per-user registry key points at it",
          b'%~dp0gemweb_cookie_host.py" %*' in bat and str(feed).encode() not in bat
          and manifest["allowed_origins"] == [f"chrome-extension://{gemweb.FEED_EXTENSION_ID}/"]
          and manifest["path"] == str(feed / "host" / "run_host.bat")
          and calls and calls[0][:3] == ["reg", "add", gemweb.FEED_REG_KEY] and calls[0][-2] == str(feed / "host" / f"{gemweb.FEED_HOST}.json"),
          f"{bat!r} {calls}")
    check("chrome-setup hands a GEMWEB_PRIVATE in use to the helper (Chrome starts it without this shell's "
          "environment)", f'set "GEMWEB_PRIVATE={gemweb.PRIVATE.resolve()}"'.replace("%", "%%").encode("oem") in bat, f"{bat!r}")
    real_venv = gemweb.VENV_PY
    gemweb.VENV_PY = ROOT / "no library here" / "python.exe"
    calls.clear()
    try:
        gemweb.chrome_setup()
        refused = ""
    except SystemExit as e:
        refused = str(e.code)
    finally:
        gemweb.VENV_PY = real_venv
    check("chrome-setup without the library set up stops with the way out and registers nothing",
          "GEMWEB_LIBRARY" in refused and "Setup step 1" in refused and not calls, refused)
    if os.name == "nt":
        p = subprocess.run(["cmd.exe", "/d", "/c", str(feed / "host" / "run_host.bat"), "chrome-extension://x/"],
                           input=frame({"type": "nothing"}), capture_output=True, timeout=60, env={**os.environ})
        replies, _ = unframe(p.stdout)
        check("the bat really starts the helper through cmd, from a folder with a space and a %",
              replies == [{"ok": False, "error": "unknown message"}], f"{p.stdout[:200]!r} {p.stderr[-300:]!r}")


def extension_checks():
    manifest = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
    der = base64.b64decode(manifest["key"])
    ext_id = "".join(chr(ord("a") + int(c, 16)) for c in hashlib.sha256(der).hexdigest()[:32])
    check("the manifest key gives exactly the extension id the helper allows", ext_id == gemweb.FEED_EXTENSION_ID, ext_id)
    check("the extension asks only for cookies, native messaging, alarms, storage and (tab mode) script injection, "
          "on the existing Google hosts including the verification path; no tabs permission, content scripts or exposed pages",
          sorted(manifest["permissions"]) == ["alarms", "cookies", "nativeMessaging", "scripting", "storage"]
          and manifest["host_permissions"] == ["https://gemini.google.com/*", "https://www.google.com/sorry/*",
                                              "*://google.com/*"]
          and "content_scripts" not in manifest
          and "web_accessible_resources" not in manifest and "externally_connectable" not in manifest)
    names = ("background.js", "popup.js", "popup.html", "bridge.js", "selectors.js", "content.js")
    src = {f: (EXT / f).read_text(encoding="utf-8") if (EXT / f).is_file() else None for f in names}
    check("the extension has its feed files and the tab mode files (bridge.js, selectors.js, content.js)",
          all(v is not None for v in src.values()), str([f for f, v in src.items() if v is None]))
    src = {f: v or "" for f, v in src.items()}
    banned = [f"{f}: {w}" for f, code in src.items()
              for w in ("XMLHttpRequest", "WebSocket", "sendBeacon", "eval(", "innerHTML", "http://", "https://*",
                        "document.cookie") if w in code]
    # The 1.6.2 page driver measures a local blob and can download the original or the display copy.
    # Name the permitted targets and check their guards instead of allowing an arbitrary call count.
    banned += [f"{f}: fetch(" for f, code in src.items()
               if f != "content.js" and re.search(r"\bfetch\s*\(", code)]
    page = src["content.js"]
    calls = re.findall(r"\bfetch\s*\(\s*([^,)]*)", page)
    if calls != ["i.real", "nxt", "url"]:
        banned.append("unexpected page fetch targets")
    for guard, call in [(r"const blobs = images.filter(i => /^blob:/i.test(i.real));", "win.fetch(i.real)"),
                        ("if (!onPictureHost(u)) throw", "win.fetch(nxt,"),
                        ("if (!allowed) throw new Error", "win.fetch(url,")]:
        if not 0 <= page.rfind(guard, 0, page.find(call)) < page.find(call):
            banned.append("missing guard for " + call)
    banned += [f"{f}: chrome.cookies" for f, code in src.items() if f != "background.js" and "chrome.cookies" in code]
    # tab mode opens the Gemini app page only: its two address builders, and the host check of the page fetch
    gemini = len(re.findall(r"https://gemini\.google\.com/(?:app|u/)", src["bridge.js"]))
    banned += [f"{f}: https://" for f, n in (("bridge.js", gemini), ("selectors.js", 0), ("content.js", 1))
               if src[f].count("https://") > n]
    check("only the page driver fetches pictures, with guarded targets, no HTML built from data "
          "and cookie access confined to background.js", not banned, str(banned))
    harness = r"""
const fs = require("fs");
const calls = {native: [], stored: [], badge: []};
let cookies = JSON.parse(process.argv[3]);
const listeners = {};
const on = name => ({addListener: f => { listeners[name] = f; }});
global.chrome = {
  runtime: {id: "me", onInstalled: on("installed"), onStartup: on("startup"), onMessage: on("message"),
    sendNativeMessage: async (host, msg) => { calls.native.push({host, msg}); return {ok: true, count: msg.cookies.length, session: "abcd1234", changed: 1}; }},
  cookies: {onChanged: on("changed"), getAll: async q => { calls.query = q; return cookies; }},
  alarms: {get: async () => null, create: async (n, o) => { calls.alarm = [n, o]; }, onAlarm: on("alarm")},
  storage: {local: {get: async () => ({}), set: async o => { calls.stored.push(o); }}},
  action: {setBadgeText: async o => calls.badge.push(o.text), setBadgeBackgroundColor: async () => {}},
};
eval(fs.readFileSync(process.argv[2], "utf8"));
(async () => {
  await new Promise(r => setTimeout(r, 10));
  listeners.alarm({name: "feed"});
  await new Promise(r => setTimeout(r, 10));
  listeners.changed({cookie: {name: "NID", domain: ".google.com"}, removed: false, cause: "explicit"});
  listeners.changed({cookie: {name: "__Secure-1PSIDTS", domain: ".google.com"}, removed: true, cause: "overwrite"});
  listeners.changed({cookie: {name: "__Secure-1PSIDTS", domain: ".google.com"}, removed: false, cause: "explicit"});
  listeners.changed({cookie: {name: "__Secure-1PSIDTS", domain: ".google.com"}, removed: false, cause: "explicit"});
  await new Promise(r => setTimeout(r, 3300));
  cookies = cookies.filter(c => c.name !== "__Secure-1PSIDTS");
  listeners.alarm({name: "feed"});
  await new Promise(r => setTimeout(r, 10));
  console.log(JSON.stringify(calls));
})();
"""
    probe = ROOT / "harness.js"
    probe.write_text(harness, encoding="utf-8")
    cookies = [{"name": "__Secure-1PSID", "value": SECRET + "p", "domain": ".google.com"},
               {"name": "OSID", "value": SECRET + "o1", "domain": "gemini.google.com"},
               {"name": "__Secure-1PSIDTS", "value": SECRET + "t", "domain": ".google.com"},
               {"name": "OSID", "value": SECRET + "o0", "domain": ".google.com"},
               {"name": "X", "value": SECRET + "x", "domain": "evil.com"}]
    p = subprocess.run(["node", str(probe), str(EXT / "background.js"), json.dumps(cookies)],
                       capture_output=True, text=True, encoding="utf-8", timeout=30)
    try:
        calls = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        check("extension harness ran", False, p.stdout[-300:] + p.stderr[-300:])
        return
    native, stored = calls["native"], calls["stored"]
    sent = native[0]["msg"]["cookies"] if native else []
    check("the extension reads the cookies Chrome sends to gemini.google.com and hands google.com ones to "
          "com.gemweb.cookies, the more specific host last; an alarm of 60 minutes is set",
          calls.get("query") == {"url": "https://gemini.google.com/app"} and native
          and all(n["host"] == "com.gemweb.cookies" for n in native)
          and [c["domain"] for c in sent if c["name"] == "OSID"] == [".google.com", "gemini.google.com"]
          and "X" not in [c["name"] for c in sent] and calls["alarm"][0] == "feed"
          and calls["alarm"][1]["periodInMinutes"] == 60, str(calls)[:300])
    check("cookie changes: only the session cookies count, the overwrite half is skipped, and a burst gives "
          "one hand-over",
          [n["msg"]["reason"] for n in native] == ["timer", "refreshed"], str([n["msg"]["reason"] for n in native]))
    check("each hand-over carries the time the cookies were read",
          all(isinstance(n["msg"].get("at"), (int, float)) and n["msg"]["at"] > 0 for n in native))
    ids = {n["msg"].get("profile") for n in native}
    check("every hand-over carries this profile's id, made once and kept in the extension's storage",
          len(ids) == 1 and re.fullmatch(r"[A-Za-z0-9-]{8,64}", next(iter(ids)) or "")
          and [s for s in stored if "profile" in s] == [{"profile": next(iter(ids))}], f"{ids} {stored[:2]}")
    install_checks()
    check("PSIDTS not renewed yet: nothing is sent, the badge shows a wait mark (not !), the status says Chrome "
          "has not refreshed it, and holds no value",
          len(native) == 2 and stored[-1]["status"]["ok"] is False and stored[-1]["status"].get("wait") is True
          and calls["badge"][-1] == "\u2026" and SECRET not in json.dumps(stored), str(stored[-1])[:200])


def install_checks():
    """onInstalled: a fresh install takes the feed over, a reload or an update does not."""
    harness = r"""
const fs = require("fs");
const native = [];
const listeners = {};
const store = {profile: "kept-id-12345678"};
const on = name => ({addListener: f => { listeners[name] = f; }});
global.chrome = {
  runtime: {id: "me", onInstalled: on("installed"), onStartup: on("startup"), onMessage: on("message"),
    sendNativeMessage: async (host, msg) => { native.push(msg); return {ok: false, other: true, error: "gemweb takes its sign-in from another browser."}; }},
  cookies: {onChanged: on("changed"), getAll: async () => [
    {name: "__Secure-1PSID", value: "v", domain: ".google.com"}, {name: "__Secure-1PSIDTS", value: "v", domain: ".google.com"}]},
  alarms: {get: async () => ({}), create: async () => {}, onAlarm: on("alarm")},
  storage: {local: {get: async k => ({[k]: store[k]}), set: async o => { Object.assign(store, o); }}},
  action: {setBadgeText: async o => { store.badge = o.text; }, setBadgeBackgroundColor: async o => { store.colour = o.color; }},
};
eval(fs.readFileSync(process.argv[2], "utf8"));
(async () => {
  for (const reason of ["install", "update", "chrome_update"]) {
    listeners.installed({reason});
    await new Promise(r => setTimeout(r, 20));
  }
  const accounts = await new Promise(r => listeners.message({cmd: "accounts", refresh: false}, {id: "me"}, r));
  const pushed = await new Promise(r => listeners.message({cmd: "push"}, {id: "me"}, r));
  await new Promise(r => setTimeout(r, 20));
  console.log(JSON.stringify({native, store, accounts, pushed}));
})();
"""
    probe = ROOT / "install_harness.js"
    probe.write_text(harness, encoding="utf-8")
    p = subprocess.run(["node", str(probe), str(EXT / "background.js")], capture_output=True, text=True,
                       encoding="utf-8", timeout=30)
    try:
        out = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        check("install harness ran", False, p.stdout[-300:] + p.stderr[-300:])
        return
    reasons = [m.get("reason") for m in out["native"] if m.get("type") == "cookies"]
    check("a fresh install sends 'installed' (takes over); an extension reload/update or a Chrome update sends "
          "'updated' (does not); Send now in the popup sends 'button'",
          reasons == ["installed", "updated", "updated", "button"], str(reasons))
    check("an id already in storage is reused, also for the account menu; a refused hand-over shows a grey '-' badge",
          all(m.get("profile") == "kept-id-12345678" for m in out["native"])
          and any(m.get("type") == "accounts" for m in out["native"]) and out["store"].get("badge") == "-"
          and out["store"].get("colour") == "#666666" and out["pushed"].get("other") is True,
          str(out)[:300])


if __name__ == "__main__":
    gemweb.log = lambda msg: None
    try:
        host_checks()
        owner_checks()
        asyncio.run(mode_checks())
        setup_checks()
        extension_checks()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    print(f"{sum(CHECKS)}/{len(CHECKS)} passed")
    sys.exit(0 if CHECKS and all(CHECKS) else 1)
