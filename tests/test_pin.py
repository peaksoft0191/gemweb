"""The account pin: gemweb refuses to generate when /u/N/ is not the pinned Google address.
Fake clients only: no network, and the private folder is a fresh temp folder."""
import asyncio
import json
import os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="gemweb_pin_"))
os.environ["GEMWEB_PRIVATE"] = str(ROOT / "private")  # before the import: never the real folder
os.environ["GEMINI_ACCOUNT_INDEX"] = "3"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gemweb  # noqa: E402
import gemini_webapi as GW  # noqa: E402

CHECKS = []
MINE, OTHER = "painter.fox@example.com", "second.owl@example.org"


def check(name, good, detail=""):
    CHECKS.append(bool(good))
    print(("PASS " if good else "FAIL ") + name + (f" ({detail})" if detail and not good else ""), flush=True)


class Page:
    def __init__(s, text):
        s.text, s.status_code = text, 200


class Live:
    def __init__(s, owner):
        s.owner = owner

    async def get(s, url, headers=None):
        s.owner.gets.append(url)
        if s.owner.page is None:
            raise ConnectionResetError("no route")
        return Page(s.owner.page)


class Client:
    """Stands in for the library client: its Gemini page shows `address`."""
    made, address, generated = [], MINE, 0
    _running = True

    def __init__(s, cookies=None, **kw):
        s.gets, s.closed = [], 0
        s.page = None if Client.address == "down" else (
            "<html>no account here</html>" if Client.address is None
            else f'<script>window.WIZ = {{"x":1,"oPEP7c":"{Client.address}","y":2}}</script>')
        s._live_client = Live(s)
        s.cookies = type("Jar", (), {"jar": []})()
        Client.made.append(s)

    async def init(s, **kw):
        pass

    async def close(s):
        s.closed += 1

    async def generate_content(s, *a, **kw):
        Client.generated += 1
        raise RuntimeError("the test never generates")


def reset(address=MINE, pin=None, account=3):
    Client.made, Client.address, Client.generated = [], address, 0
    gemweb.PRIVATE.mkdir(parents=True, exist_ok=True)
    gemweb.SETTINGS.write_text(json.dumps({"account": account, **({"pin": pin} if pin else {})}), encoding="utf-8")
    gemweb.PIN_MARK.unlink(missing_ok=True)
    gemweb.COOKIES.write_text(json.dumps({"cookies": {"__Secure-1PSID": "psid-A", "__Secure-1PSIDTS": "ts"}}),
                              encoding="utf-8")


async def pin_error(client, psid="psid-A"):
    try:
        await gemweb.check_pin(client, psid)
        return None
    except gemweb.QueueStop as e:
        return str(e)


async def main():
    check("mask_address shows two letters, the last one and the domain, never the whole name",
          gemweb.mask_address(MINE) == "pa***x@example.com" and gemweb.mask_address("abc@x.io") == "***@x.io"
          and "painter" not in gemweb.mask_address(MINE))
    reset()
    c = Client()
    check("no pin saved: nothing is asked and nothing is refused",
          await pin_error(c) is None and c.gets == [] and gemweb.saved_pin() is None)
    reset(pin=MINE)
    c = Client()
    first = await pin_error(c)
    again = await pin_error(c)
    check("the pinned address matches: one page request, and the answer is remembered (no request the second time)",
          first is None and again is None and len(c.gets) == 1 and "/u/3/" in c.gets[0] and gemweb.PIN_MARK.exists(),
          f"{first} {again} {c.gets}")
    check("another sign-in (other cookies) is asked again", await pin_error(c, "psid-B") is None and len(c.gets) == 2)
    old = time.time() - gemweb.PIN_EVERY - 5
    os.utime(gemweb.PIN_MARK, (old, old))
    check("a remembered answer older than a day is asked again", await pin_error(c, "psid-B") is None and len(c.gets) == 3)
    reset(address=OTHER, pin=MINE)
    c = Client()
    msg = await pin_error(c) or ""
    check("another Google address on this account number is refused: both addresses masked, nothing remembered",
          "wrong Google account" in msg and "se***l@example.org" in msg and "pa***x@example.com" in msg
          and MINE not in msg and OTHER not in msg and "/u/3/" in msg and not gemweb.PIN_MARK.exists(), msg)
    reset(address=MINE.upper(), pin=MINE)
    check("letter case does not matter", await pin_error(Client()) is None)
    reset(address=None, pin=MINE)
    msg = await pin_error(Client()) or ""
    check("a page that shows no address is refused too (the pin is never skipped silently)",
          "wrong Google account" in msg and "does not show" in msg, msg)
    reset(address="down", pin=MINE)
    msg = await pin_error(Client()) or ""
    check("a page that cannot be loaded is refused with a plain message that names the way out",
          "could not check which Google account" in msg and "doctor --unpin" in msg, msg)

    # the pool and the queue
    real = GW.GeminiClient
    GW.GeminiClient = Client
    try:
        reset(address=OTHER, pin=MINE)
        try:
            await gemweb.Pool(2).start()
            err = None
        except Exception as e:
            err = e
        check("Pool.start under a wrong account raises the refusal and closes every connection it opened",
              isinstance(err, gemweb.QueueStop) and len(Client.made) == 2 and all(m.closed for m in Client.made),
              f"{err!r}, closed {[m.closed for m in Client.made]}")
        reset(address=OTHER, pin=MINE)
        try:
            await gemweb.Pool(4).start(eager=True)
            err = None
        except Exception as e:
            err = e
        await asyncio.sleep(0.1)
        check("the eager start refuses as well, and no connection stays open",
              isinstance(err, gemweb.QueueStop) and Client.made and all(m.closed for m in Client.made),
              f"{err!r}, closed {[m.closed for m in Client.made]}")
        reset(address=OTHER, pin=MINE)
        try:
            await gemweb.generate_jobs(["a", "b"], ROOT / "out", size="1k", echo=False)
            err = None
        except Exception as e:
            err = e
        check("generate_jobs stops with the plain refusal before a single generation is sent",
              isinstance(err, gemweb.QueueStop) and str(err).startswith("wrong Google account")
              and Client.generated == 0 and not list((ROOT / "out").glob("*")), f"{err!r}, generated {Client.generated}")
        reset(address=MINE, pin=MINE)
        pool = await gemweb.Pool(2).start()
        ok = len(pool.clients) == 2 and sum(len(m.gets) for m in Client.made) == 1
        await pool.close()
        check("the right account starts normally: one page request for the whole pool", ok,
              f"{[len(m.gets) for m in Client.made]}")
        reset(address=OTHER, pin=MINE)
        pool = gemweb.Pool(1)
        pool.pinned = False
        await pool.start()
        ok = len(pool.clients) == 1
        await pool.close()
        check("doctor's pool (pinned = False) starts under a wrong pin, so doctor can report it and --pin can fix it", ok)
    finally:
        GW.GeminiClient = real

    # settings
    reset(pin=MINE)
    await asyncio.to_thread(gemweb.set_account, "3")
    same = gemweb.saved_pin()
    await asyncio.to_thread(gemweb.set_account, "1")
    check("set-account with the same number keeps the pin; another number removes it (it was made for the old one)",
          same == MINE and gemweb.saved_pin() is None and gemweb.saved_account() == 1, f"{same} {gemweb.saved_pin()}")
    gemweb.save_pin("  Painter.Fox@Example.com ")
    kept = json.loads(gemweb.SETTINGS.read_text(encoding="utf-8"))
    gemweb.save_pin(None)
    check("save_pin stores the address lowercase next to the account number, and None removes it",
          kept == {"account": 1, "pin": MINE} and json.loads(gemweb.SETTINGS.read_text(encoding="utf-8")) == {"account": 1},
          str(kept))
    gemweb.SETTINGS.write_text('{"account": 3, "pin": 17}', encoding="utf-8")
    odd = gemweb.saved_pin()
    gemweb.SETTINGS.write_text("not json", encoding="utf-8")
    check("a pin that is not an address, or a broken settings file, counts as no pin", odd is None and gemweb.saved_pin() is None)


if __name__ == "__main__":
    gemweb.log = lambda msg: None
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    print(f"{sum(CHECKS)}/{len(CHECKS)} passed")
    sys.exit(0 if CHECKS and all(CHECKS) else 1)
