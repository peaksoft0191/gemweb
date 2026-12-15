"""Picking the Google account by address: the accounts list, set-account <address>, --account
<address>, the extension's helper, and (with GEMWEB_FORWARDER set to a forwarding gemweb.py) that
forwarder. Fake clients only: no network, and the private
folder is a fresh temp folder. The addresses are made up."""
import asyncio
import contextlib
import io
import json
import os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="gemweb_acct_"))
os.environ["GEMWEB_PRIVATE"] = str(ROOT / "private")  # before the import: never the real folder
os.environ["GEMINI_ACCOUNT_INDEX"] = "3"
os.environ.pop("GEMWEB_ADDRESS", None)
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import gemweb  # noqa: E402
import gemini_webapi as GW  # noqa: E402

CHECKS = []
ADDRS = ["first.hare@example.com", "second.owl@example.org", "third.elk@example.net", "painter.fox@example.com"]
MINE = ADDRS[3]


def check(name, good, detail=""):
    CHECKS.append(bool(good))
    print(("PASS " if good else "FAIL ") + name + (f" ({detail})" if detail and not good else ""), flush=True)


class Page:
    def __init__(s, text):
        s.text, s.status_code = text, 200


def page_for(address):
    return f'<script>window.WIZ = {{"x":1,"oPEP7c":"{address}","y":2}}</script>'


class Live:
    def __init__(s, owner):
        s.owner = owner

    async def get(s, url, headers=None):
        Client.gets.append(url)
        if url == "https://gemini.google.com/app":
            n = 0
        else:
            n = int(url.split("/u/")[1].split("/")[0])
        if n < len(Client.accounts):
            return Page(page_for(Client.accounts[n]))
        if Client.past_end == "repeat":   # Google shows the first account again
            return Page(page_for(Client.accounts[0]))
        if Client.past_end == "error":
            raise ConnectionResetError("no route")
        return Page("<html>no account here</html>")


class Client:
    """Stands in for the library client of a browser signed in to `accounts`, in that order."""
    made, gets, accounts, past_end, init_index = [], [], list(ADDRS), "repeat", []
    _running = True

    def __init__(s, cookies=None, **kw):
        s.closed = 0
        s._live_client = Live(s)
        s.cookies = type("Jar", (), {"jar": []})()
        Client.made.append(s)

    async def init(s, **kw):
        Client.init_index.append(os.environ.get("GEMINI_ACCOUNT_INDEX"))

    async def close(s):
        s.closed += 1


def reset(accounts=ADDRS, past_end="repeat", pin=None, account=3):
    Client.made, Client.gets, Client.accounts, Client.past_end, Client.init_index = [], [], list(accounts), past_end, []
    gemweb.PRIVATE.mkdir(parents=True, exist_ok=True)
    gemweb.SETTINGS.write_text(json.dumps({"account": account, **({"pin": pin} if pin else {})}), encoding="utf-8")
    gemweb.PIN_MARK.unlink(missing_ok=True)
    gemweb.COOKIES.write_text(json.dumps({"cookies": {"__Secure-1PSID": "psid-A", "__Secure-1PSIDTS": "ts"}}),
                              encoding="utf-8")


async def outcome(coro):
    """(result, error text, printed text)"""
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            return await coro, None, out.getvalue()
    except SystemExit as e:
        return None, str(e.code), out.getvalue()
    except Exception as e:
        return None, f"{type(e).__name__}: {e}", out.getvalue()


def no_full_address(*texts):
    return not any(a in t for t in texts for a in ADDRS)


async def main():
    # parsing
    check("address_arg takes an address (trimmed, lowercase) and refuses numbers, blanks, paths and junk",
          gemweb.address_arg("  Painter.Fox@Example.com ") == MINE
          and all(gemweb.address_arg(v) is None for v in ("3", "", None, 3, "a@b", "@x.com", "a b@c.com",
                                                          "a@b@c.com", "C:/x/a@b.com", "a@b.com/x")))
    os.environ.pop("GEMWEB_ADDRESS", None)
    reset(pin=MINE)
    plain = gemweb.wanted_address()
    os.environ["GEMWEB_ADDRESS"] = ADDRS[1].upper()
    chosen = gemweb.wanted_address()
    os.environ["GEMWEB_ADDRESS"] = "not an address"
    junk = gemweb.wanted_address()
    os.environ.pop("GEMWEB_ADDRESS", None)
    check("the run's --account address beats the pin; without one (or with junk) the pin counts",
          plain == MINE and chosen == ADDRS[1] and junk == MINE, f"{plain} {chosen} {junk}")
    gemweb.ACCOUNT_ADDRESS = ADDRS[1]
    env = gemweb.child_env()
    gemweb.ACCOUNT_ADDRESS = None
    check("child_env hands the --account address down to the real run", env.get("GEMWEB_ADDRESS") == ADDRS[1])

    real = GW.GeminiClient
    GW.GeminiClient = Client
    try:
        # scanning
        for mode in ("repeat", "none", "error"):
            reset(past_end=mode)
            found, err, _ = await outcome(gemweb.scan_accounts())
            check(f"scan lists every account in order and ends where Google has no more ({mode} past the end)",
                  found == list(enumerate(ADDRS)), f"{found} {err}")
        check("the scan signs in as account 0, one connection, never sweeps chats, and closes it",
              Client.init_index == ["0"] and len(Client.made) == 1 and Client.made[0].closed >= 1, f"{Client.init_index}")
        check("the scan leaves GEMINI_ACCOUNT_INDEX as it found it", os.environ.get("GEMINI_ACCOUNT_INDEX") == "3")
        reset()
        found, _, _ = await outcome(gemweb.scan_accounts(stop_at=ADDRS[1]))
        check("stop_at ends the scan once that address shows up (no more pages asked)",
              found == [(0, ADDRS[0]), (1, ADDRS[1])] and len(Client.gets) == 2, f"{found} {Client.gets}")
        reset(accounts=[])
        Client.past_end = "error"
        _, err, _ = await outcome(gemweb.scan_accounts())
        check("a page that fails before any account is read is an error, not an empty list",
              err and "ConnectionResetError" in err, err)
        check("GEMINI_ACCOUNT_INDEX is put back after a failed scan too", os.environ.get("GEMINI_ACCOUNT_INDEX") == "3")
        reset(accounts=[ADDRS[0], ADDRS[1], ADDRS[0], ADDRS[2]])
        found, _, _ = await outcome(gemweb.scan_accounts())
        check("an address seen before ends the list (never a duplicate number for one address)",
              found == [(0, ADDRS[0]), (1, ADDRS[1])], f"{found}")
        os.environ.pop("GEMINI_ACCOUNT_INDEX")
        reset()
        await outcome(gemweb.scan_accounts())
        check("an unset GEMINI_ACCOUNT_INDEX stays unset", "GEMINI_ACCOUNT_INDEX" not in os.environ)
        os.environ["GEMINI_ACCOUNT_INDEX"] = "3"

        # find / set / list
        reset()
        n, err, _ = await outcome(gemweb.find_account(ADDRS[2]))
        check("find_account gives the number of an address", n == 2, f"{n} {err}")
        reset(accounts=ADDRS[:2])
        n, err, _ = await outcome(gemweb.find_account(MINE))
        check("an address the sign-in does not hold exits, listing the others masked, never in full",
              n is None and err and "pa***x@example.com" in err and "0 = fi***e@example.com" in err
              and no_full_address(err), err)
        reset(pin=ADDRS[0], account=0)
        res, err, out = await outcome(gemweb.set_account_address(MINE))
        saved = json.loads(gemweb.SETTINGS.read_text(encoding="utf-8"))
        check("set-account <address> saves its number and pins it, says the old pin is replaced, masks both",
              res == 0 and saved == {"account": 3, "pin": MINE} and "/u/3/" in out and "replaced" in out
              and no_full_address(out), f"{saved} {out} {err}")
        reset(accounts=ADDRS[:2], pin=ADDRS[0], account=0)
        res, err, _ = await outcome(gemweb.set_account_address(MINE))
        saved = json.loads(gemweb.SETTINGS.read_text(encoding="utf-8"))
        check("set-account with an address that is not signed in changes nothing",
              res is None and saved == {"account": 0, "pin": ADDRS[0]}, f"{saved}")
        reset(pin=MINE, account=3)
        res, err, out = await outcome(gemweb.list_accounts())
        lines = out.splitlines()
        check("accounts prints every number with its masked address and marks the default and the pin",
              res == 0 and any(ln.split()[:2] == ["3", "pa***x@example.com"] and "default, pinned" in ln for ln in lines)
              and any(ln.split()[:2] == ["0", "fi***e@example.com"] for ln in lines) and no_full_address(out), out)
        reset(accounts=ADDRS[:2], account=3)
        res, err, out = await outcome(gemweb.list_accounts())
        check("accounts warns when the default number is not in the list", res == 0 and "not in this list" in out, out)

        # the pin check under --account <address>
        reset(pin=MINE)
        os.environ["GEMINI_ACCOUNT_INDEX"] = "1"
        os.environ["GEMWEB_ADDRESS"] = ADDRS[1]
        try:
            await gemweb.check_pin(Client(), "psid-A")
            ok = True
        except gemweb.QueueStop as e:
            ok = str(e)
        check("--account <address> runs on that account even with a pin for another (the address was named)", ok is True, ok)
        os.environ["GEMWEB_ADDRESS"] = ADDRS[2]
        try:
            await gemweb.check_pin(Client(), "psid-A")
            msg = ""
        except gemweb.QueueStop as e:
            msg = str(e)
        check("if /u/N/ is not the named address, nothing runs and the message says the run asked for it",
              "wrong Google account" in msg and "this run asked for" in msg and no_full_address(msg), msg)
        os.environ.pop("GEMWEB_ADDRESS", None)
        os.environ["GEMINI_ACCOUNT_INDEX"] = "3"
    finally:
        GW.GeminiClient = real

    # the saved list, the extension's menu and its helper
    GW.GeminiClient = Client
    try:
        who = gemweb.fingerprint({"__Secure-1PSID": "psid-A"})
        reset()
        gemweb.ACCOUNTS_SEEN.unlink(missing_ok=True)
        await outcome(gemweb.scan_accounts(stop_at=ADDRS[1]))
        partial = gemweb.seen_accounts(who)
        Client.past_end = "error"
        Client.accounts = ADDRS[:2]
        await outcome(gemweb.scan_accounts())
        cut = gemweb.seen_accounts(who)
        reset()
        await outcome(gemweb.scan_accounts())
        whole = gemweb.seen_accounts(who)
        check("only a list that ended by itself is saved (not one cut short by stop_at or a failed page)",
              partial is None and cut is None and whole and whole[1] == list(enumerate(ADDRS)), f"{partial} {cut} {whole}")
        check("the saved list belongs to its sign-in: another sign-in sees none",
              gemweb.seen_accounts("someone-else") is None)
        reset(pin=ADDRS[0], account=0)
        try:
            gemweb.choose_account(who, 2, ADDRS[1])
            wrong = None
        except LookupError as e:
            wrong = str(e)
        try:
            gemweb.choose_account("someone-else", 3, MINE)
            other = None
        except LookupError as e:
            other = str(e)
        unchanged = json.loads(gemweb.SETTINGS.read_text(encoding="utf-8"))
        picked = gemweb.choose_account(who, 3, MINE.upper())
        saved = json.loads(gemweb.SETTINGS.read_text(encoding="utf-8"))
        check("the menu can only pick a number and address the list showed together, for this sign-in",
              wrong and other and unchanged == {"account": 0, "pin": ADDRS[0]} and picked == (3, MINE)
              and saved == {"account": 3, "pin": MINE}, f"{wrong} {other} {unchanged} {saved}")

        sys.path.insert(0, str(HERE.parent / "chrome" / "host"))
        import gemweb_cookie_host as host
        reset(pin=MINE, account=3)
        Client.made = []
        r = await asyncio.to_thread(host.handle, {"type": "accounts"})
        check("helper 'accounts' answers the saved list without signing in, with the default and the pin",
              r["ok"] and Client.made == [] and [a["number"] for a in r["accounts"]] == [0, 1, 2, 3]
              and r["accounts"][3]["address"] == MINE and r["default"] == 3 and r["pin"] == MINE, f"{r}")
        Client.accounts = ADDRS[:2]
        r = await asyncio.to_thread(host.handle, {"type": "accounts", "refresh": True})
        check("helper 'accounts' with refresh looks again (one sign-in) and saves the new list",
              r["ok"] and len(Client.made) == 1 and len(r["accounts"]) == 2
              and gemweb.seen_accounts(who)[1] == list(enumerate(ADDRS[:2])), f"{r}")
        r = await asyncio.to_thread(host.handle, {"type": "accounts", "refresh": "yes"})
        check("only refresh: true forces a new look", r["ok"] and len(Client.made) == 1)
        old = gemweb.time.time() - gemweb.ACCOUNTS_FRESH - 5
        data = json.loads(gemweb.ACCOUNTS_SEEN.read_text(encoding="utf-8"))
        data["at"] = old
        gemweb.ACCOUNTS_SEEN.write_text(json.dumps(data), encoding="utf-8")
        r = await asyncio.to_thread(host.handle, {"type": "accounts"})
        check("a saved list older than a day is looked up again", r["ok"] and len(Client.made) == 2)
        r = await asyncio.to_thread(host.handle, {"type": "set_account", "number": 1, "address": ADDRS[1]})
        saved = json.loads(gemweb.SETTINGS.read_text(encoding="utf-8"))
        check("helper 'set_account' switches gemweb's default and pins that address",
              r == {"ok": True, "default": 1, "pin": ADDRS[1]} and saved == {"account": 1, "pin": ADDRS[1]}, f"{r} {saved}")
        bad = []
        for msg in ({"type": "set_account", "number": 3, "address": MINE},          # not in the current list
                    {"type": "set_account", "number": 0, "address": ADDRS[1]},      # a pair the list never showed
                    {"type": "set_account", "number": "1; x", "address": ADDRS[1]},
                    {"type": "set_account", "number": 1, "address": "not an address"},
                    {"type": "set_account"}):
            try:
                bad.append(await asyncio.to_thread(host.handle, msg))
            except LookupError as e:
                bad.append(str(e))
        check("helper 'set_account' refuses anything but a pair from the current list, and changes nothing",
              all(isinstance(b, str) and "not in the current list" in b for b in bad)
              and json.loads(gemweb.SETTINGS.read_text(encoding="utf-8")) == {"account": 1, "pin": ADDRS[1]}, f"{bad}")
        gemweb.COOKIES.write_text(json.dumps({"cookies": {}}), encoding="utf-8")
        try:
            await asyncio.to_thread(host.handle, {"type": "accounts"})
            msg = ""
        except LookupError as e:
            msg = str(e)
        check("with no sign-in saved yet the helper says to click Send now", "Send now" in msg, msg)
        reset()
        Client.accounts = []
        Client.past_end = "error"
        try:
            await asyncio.to_thread(host.handle, {"type": "accounts", "refresh": True})
            msg = ""
        except LookupError as e:
            msg = str(e)
        check("a failed look-up comes back as one plain line", msg and "Traceback" not in msg, msg)
    finally:
        GW.GeminiClient = real

    # review fixes: doctor --pin saves the number the address was read on; plain errors; MCP looks up lazily
    reset(account=0)
    gemweb.save_pin(MINE, "3")
    check("save_pin with the number it was read on stores that number, not the default",
          json.loads(gemweb.SETTINGS.read_text(encoding="utf-8")) == {"account": 3, "pin": MINE})
    from gemini_webapi.exceptions import AuthError

    async def signed_out():
        raise AuthError("signed out")
    try:
        await asyncio.to_thread(lambda: gemweb.run_signed_in(signed_out()))
        msg = ""
    except SystemExit as e:
        msg = str(e.code)
    check("a sign-in failure on the account commands is one plain line pointing at the fix",
          msg.startswith("FAILED: Google rejected"), msg)
    GW.GeminiClient = Client
    try:
        reset()
        gemweb.ACCOUNT_ADDRESS, gemweb.ACCOUNT_OVERRIDE = ADDRS[2], None
        service = gemweb.Service()
        await service._find_account()
        first = (gemweb.ACCOUNT_OVERRIDE, os.environ.get("GEMINI_ACCOUNT_INDEX"), os.environ.get("GEMWEB_ADDRESS"))
        made = len(Client.made)
        await service._find_account()
        check("mcp --account <address>: looked up once before the first pool, then the run is on that number",
              first == (2, "2", ADDRS[2]) and len(Client.made) == made, f"{first}")
        gemweb.ACCOUNT_ADDRESS, gemweb.ACCOUNT_OVERRIDE = MINE, None
        Client.accounts = ADDRS[:2]
        try:
            await service._find_account()
            err = None
        except gemweb.QueueStop as e:
            err = str(e)
        check("an address the sign-in does not hold is that call's error (QueueStop), not the end of the server",
              err and "not one of the accounts" in err and no_full_address(err), err)
    finally:
        GW.GeminiClient = real
        gemweb.ACCOUNT_ADDRESS, gemweb.ACCOUNT_OVERRIDE = None, None
        os.environ.pop("GEMWEB_ADDRESS", None)
        os.environ["GEMINI_ACCOUNT_INDEX"] = "3"

    # the command line, as a user runs it (the private folder is the temp one)
    env = dict(os.environ)
    env.pop("GEMWEB_ADDRESS", None)
    gemweb.PRIVATE.mkdir(parents=True, exist_ok=True)

    def run(*args, script=HERE.parent / "gemweb.py"):
        r = subprocess.run([sys.executable, "-I", str(script), *args], capture_output=True, text=True, env=env,
                           timeout=120)
        return r.returncode, r.stdout + r.stderr

    code, out = run("models", "--account", MINE)
    check("--account <address> with a command it does not cover is refused with the way out",
          code != 0 and "works with gen, doctor, usage and mcp" in out, out)
    code, out = run("gen", "x", "--account", "nobody")
    check("--account with neither a number nor an address is refused", code != 0 and "number or a Google address" in out, out)
    reset(pin=MINE, account=3)
    code, out = run("set-account", "2")
    check("set-account <number> still works offline (no sign-in needed)",
          code == 0 and json.loads(gemweb.SETTINGS.read_text(encoding="utf-8")) == {"account": 2}, out)
    gemweb.COOKIES.unlink(missing_ok=True)
    code, out = run("accounts", "--help")
    code2, out2 = run("set-account", "a@b.com", "-h")
    check("accounts --help and set-account --help print the help without signing in (no cookies needed)",
          code == 0 and code2 == 0 and "gemweb.py accounts" in out and "gemweb.py accounts" in out2, out + out2)
    reset()
    code, out = run("--help")
    check("the help names the accounts command and set-account by address",
          "gemweb.py accounts" in out and "set-account you@example.com" in out and "chrome/extension" in out)

    # the folder, and a forwarder if one is named
    check("the Chrome extension and its helper are found in the gemweb folder",
          gemweb.FEED_DIR == HERE.parent / "chrome" and (gemweb.FEED_DIR / "extension" / "manifest.json").is_file()
          and (gemweb.FEED_DIR / "host" / "gemweb_cookie_host.py").is_file())
    old = Path(os.environ.get("GEMWEB_FORWARDER") or HERE / "no forwarder")  # optional: a gemweb.py that forwards here
    if old.is_file():
        code, out = run("sizes", script=old)
        code2, out2 = run("sizes")
        check("the old path still works: it forwards to the real gemweb.py", code == 0 and out == out2 and "16:9" in out, out[:200])
        r = subprocess.run([sys.executable, "-I", "-c",
                            "import sys; sys.path.insert(0, sys.argv[1]); import gemweb; print(gemweb.__file__); "
                            "print(gemweb.FEED_DIR)", str(old.parent)],
                           capture_output=True, text=True, env=env, timeout=60)
        lines = r.stdout.split()
        check("importing gemweb from the old folder gives the real module (the Chrome helper still finds its files)",
              r.returncode == 0 and len(lines) == 2 and Path(lines[0]).resolve() == (HERE.parent / "gemweb.py").resolve()
              and Path(lines[1]) == HERE.parent / "chrome", r.stdout + r.stderr)


if __name__ == "__main__":
    gemweb.log = lambda msg: None
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    print(f"{sum(CHECKS)}/{len(CHECKS)} passed")
    sys.exit(0 if CHECKS and all(CHECKS) else 1)
