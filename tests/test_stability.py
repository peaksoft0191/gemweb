"""Fault-injection tests for gemweb's queue. Run with the vetted venv python, -I."""
import asyncio
import json
import os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PRIV = HERE / "stab_private"
shutil.rmtree(PRIV, ignore_errors=True)
PRIV.mkdir()
os.environ["GEMWEB_PRIVATE"] = str(PRIV)
GEMWEB_DIR = str(Path(__file__).resolve().parent.parent)  # the gemweb folder this test belongs to
sys.path.insert(0, GEMWEB_DIR)
import gemweb  # noqa: E402
from gemini_webapi.exceptions import AuthError, UsageLimitExceededError, TimeoutError as GemTimeout  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 2000
JPG = b"\xff\xd8\xff\xe0" + b"\0" * 2000
OUT = HERE / "stab_out"
gemweb.DL_ATTEMPTS = 2
_REAL_SLEEP = asyncio.sleep


class Img:
    def __init__(s, url): s.url = url


class Out:
    def __init__(s, imgs, text="", cid="c_t"): s.images, s.text, s.metadata = imgs, text, [cid]


class Resp:
    def __init__(s, code, body): s.status_code, s.content = code, body


class Live:
    def __init__(s, route): s.route, s.urls = route, []
    async def get(s, url, headers=None):
        s.urls.append(url)
        return s.route(url)


class Client:
    """script: list of behaviours consumed per generate call."""
    def __init__(s, script, route=None, hang=False):
        s.script, s.calls, s.closed, s._running = list(script), 0, 0, True
        s._live_client = Live(route or (lambda u: Resp(200, JPG)))
        s.active = 0; s.max_active = 0
    async def init(s, **kw): s._running = True
    async def close(s): s.closed += 1; s._running = False
    async def delete_chat(s, cid):
        s.deleted = getattr(s, "deleted", []) + [cid]
    async def generate_content(s, prompt, files=None, model=None, temporary=False, **kw):
        s.calls += 1; s.active += 1; s.max_active = max(s.max_active, s.active)
        try:
            await _REAL_SLEEP(0.05)
            b = s.script.pop(0) if s.script else "ok"
            if b == "hang": await _REAL_SLEEP(60)
            if isinstance(b, Exception): raise b
            if b == "refuse": return Out([], "I can't make that image.")
            if b == "empty": return Out([], "")
            return Out([Img("https://lh3.googleusercontent.com/gg/x=s1024-rj")])
        finally:
            s.active -= 1


def run(coro): return asyncio.run(coro)


async def q(client, jobs, **kw):
    kw.setdefault("echo", False)
    itype = kw.pop("image_type", Img)
    return await gemweb.run_queue(client, jobs, kw.pop("parallel", 4), OUT, None, True, itype, **kw)


results = []
def check(name, cond): results.append((name, bool(cond)))


# speed: shrink sleeps in retry paths
_orig_sleep = asyncio.sleep
async def fast_sleep(t, *a, **k): await _orig_sleep(min(t, 0.01), *a, **k)
gemweb.asyncio.sleep = fast_sleep  # gemweb uses asyncio.sleep via the module

shutil.rmtree(OUT, ignore_errors=True)

# 1 transient error then success: retried once, saved
c = Client([GemTimeout("slow"), "ok"])
saved, failed, notes = run(q(c, ["a"]))
check("transient error retried then saved", len(saved) == 1 and c.calls == 2 and not failed)

# 2 refusal (text, no image): not retried
c = Client(["refuse"])
saved, failed, _ = run(q(c, ["b"]))
check("refusal not retried (saves quota)", c.calls == 1 and failed and "can't" in failed[0][2])

# 3 empty reply: retried
c = Client(["empty", "ok"])
saved, failed, _ = run(q(c, ["c"]))
check("empty reply retried", c.calls == 2 and len(saved) == 1)

# 4 persistent transient: gives up after GEN_ATTEMPTS
c = Client([GemTimeout("x")] * 5)
saved, failed, _ = run(q(c, ["d"]))
check(f"gives up after {gemweb.GEN_ATTEMPTS} tries", c.calls == gemweb.GEN_ATTEMPTS and failed)

# 5 auth error stops the queue: later jobs skipped, not sent
c = Client([AuthError("expired")] + ["ok"] * 9)
saved, failed, notes = run(q(c, ["e"] * 6, parallel=1))
check("auth error stops queue", c.calls == 1 and len(failed) == 6
      and sum(f[2].startswith("skipped:") for f in failed) == 5
      and any(n.startswith("queue stopped:") and "cookie-ui" in n for n in notes))

# 6 usage limit stops queue
c = Client([UsageLimitExceededError("limit")] + ["ok"] * 3)
saved, failed, notes = run(q(c, ["f"] * 3, parallel=1))
check("usage limit stops queue", c.calls == 1 and any("usage limit" in n for n in notes))
check("usage limit starts the machine-wide backoff (no retry of any run until it ends)",
      gemweb.backoff_state() is not None and "usage limit" in gemweb.backoff_state()["reason"])
gemweb.BACKOFF_FILE.unlink()  # the checks below are not about the backoff

# 7 download: =d-I and =d 404, then =s0 works -> saved; the image has no original entry, so one note names the copy
route = lambda u: Resp(404, b"") if u.endswith("=d") or u.endswith("=d-I") else Resp(200, PNG)
c = Client(["ok"], route)
saved, failed, notes = run(q(c, ["g"]))
check("=d fails, =s0 fallback saves", len(saved) == 1 and saved[0].endswith(".png")
      and len(notes) == 1 and "full-quality original unavailable" in notes[0] and "the =s0 copy" in notes[0])

# 8 download: only 2048 copy available -> saved with note
route = lambda u: Resp(200, JPG) if u.endswith("=s2048-rj") else Resp(500, b"")
c = Client(["ok"], route)
saved, failed, notes = run(q(c, ["h"]))
check("2048 fallback noted", len(saved) == 1 and any("2048" in n for n in notes))

# 9 download returns HTML login page -> not saved as image, job fails, no regeneration
route = lambda u: Resp(200, b"<html>sign in</html>" * 100)
c = Client(["ok"], route)
saved, failed, _ = run(q(c, ["i"]))
check("HTML instead of image rejected, no regen", not saved and failed and c.calls == 1)
check("no stray files from failed download", not list(OUT.glob("i_*")))

# 10 hung stream: timeout, client reset, retried
gemweb.JOB_TIMEOUT = 0.3
c = Client(["hang", "ok"])
saved, failed, _ = run(q(c, ["j"]))
check("hung stream times out, resets client, retries", len(saved) == 1 and c.closed >= 1 and c.calls == 2)
gemweb.JOB_TIMEOUT = 900

# 11 one failure does not touch the other jobs
c = Client(["ok", GemTimeout("t"), "ok", "ok"])
saved, failed, _ = run(q(c, ["k"] * 4))
check("parallel failures isolated", len(saved) == 4 and not failed)

# 12 Pool lease is exclusive: each client serves one job at a time
async def pool_test():
    p = gemweb.Pool(2)
    p.clients = [Client([]), Client([])]
    p.free = asyncio.Queue()
    for x in p.clients: p.free.put_nowait(x)
    s, f, _ = await gemweb.run_queue(p, ["l"] * 6, 4, OUT, None, True, Img, echo=False)
    return s, p.clients
s, clients = run(pool_test())
check("pool: 6 jobs over 2 exclusive clients", len(s) == 6 and all(x.max_active == 1 for x in clients)
      and sum(x.calls for x in clients) == 6)

# 13 account slots shared across processes: another process holds all 4 -> we wait
holder = subprocess.Popen([sys.executable, "-I", "-c", f"""
import sys, time; sys.path.insert(0, r"{GEMWEB_DIR}")
import os; os.environ["GEMWEB_PRIVATE"] = r"{PRIV}"
import gemweb
locks = [gemweb.FileLock(gemweb.SLOT_DIR / f"slot{{i}}.lock") for i in range(4)]
assert all(l.try_acquire() for l in locks)
print("held", flush=True); time.sleep(1.5)
"""], stdout=subprocess.PIPE, text=True, env={**os.environ, "GEMWEB_PRIVATE": str(PRIV)})
assert holder.stdout.readline().strip() == "held"
gemweb.asyncio.sleep = _orig_sleep  # real waiting for this one
t0 = time.monotonic()
c = Client(["ok"])
saved, failed, _ = run(q(c, ["m"]))
waited = time.monotonic() - t0
holder.wait()
gemweb.asyncio.sleep = fast_sleep
check(f"waits for a slot held by another process ({waited:.1f}s)", len(saved) == 1 and waited > 0.8)
check("slots freed after run", gemweb.busy_slots() == 0)

# 14 persist_cookies: merges rotation; refuses when the user saved new cookies meanwhile
class Ck:
    def __init__(s, n, v): s.name, s.value = n, v
gemweb.atomic_write(gemweb.COOKIES, json.dumps({"cookies": {"__Secure-1PSID": "A", "__Secure-1PSIDTS": "old", "SID": "s"}}))
# a PSIDTS is merged only with the time of a real rotation (an older one must never replace a newer one)
wrote = gemweb.persist_cookies("A", [[Ck("__Secure-1PSIDTS", "new")]], rotated_at=time.time())
cur = json.loads(gemweb.COOKIES.read_text())["cookies"]
check("rotated cookie merged", wrote and cur["__Secure-1PSIDTS"] == "new" and cur["SID"] == "s")
gemweb.atomic_write(gemweb.COOKIES, json.dumps({"cookies": {"__Secure-1PSID": "B"}}))
wrote = gemweb.persist_cookies("A", [[Ck("__Secure-1PSIDTS", "zzz")]])
check("newer cookies.json never overwritten", not wrote and json.loads(gemweb.COOKIES.read_text())["cookies"] == {"__Secure-1PSID": "B"})
check("no temp files left", not list(PRIV.glob(".*.tmp")))

# 15 store(): concurrent saves with the same stem never collide
async def collide():
    loop = asyncio.get_running_loop()
    return await asyncio.gather(*(loop.run_in_executor(None, gemweb.store, OUT, "same", JPG) for _ in range(12)))
paths = run(collide())
check("12 concurrent saves -> 12 distinct files", len({str(p) for p in paths}) == 12 and all(p.stat().st_size == len(JPG) for p in paths))

# 16 classify sanity
from gemini_webapi.exceptions import APIError
check("HTTP 401 stops", gemweb.classify(APIError("x", status_code=401))[0] == "stop")
check("5xx retries", gemweb.classify(APIError("x", status_code=503))[0] == "retry")
check("network error retries", gemweb.classify(ConnectionResetError("reset"))[0] == "retry")

# 17 resolution picker
check("2336x1752 -> 4:3 native", gemweb.resolve_resolution("2336x1752") == ("4:3", "native"))
check("576×1024 -> 9:16 1k", gemweb.resolve_resolution("576×1024") == ("9:16", "1k"))
check("2048x2048 -> 1:1 native (not 2k)", gemweb.resolve_resolution("2048x2048") == ("1:1", "native"))
for bad, args in (("3840x2160", {}), ("2720x1530", {"aspect": "1:1"}), ("1024x576", {"size": "2k"})):
    try:
        gemweb.resolve_resolution(bad, **args); check(f"{bad} {args} rejected", False)
    except ValueError as e:
        check(f"{bad} {args} rejected", True)
check("rejection lists the options", "2720x1530" in gemweb.resolution_table())
check("15 aspect/size combos, 14 distinct resolutions", len(gemweb.resolution_options()) == 14)

# 18 returned size checked against the table
JPG169 = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffc0001108") + (1530).to_bytes(2, "big") + (2720).to_bytes(2, "big") + b"\x03" + b"\0" * 2000
check("jpeg dims parsed", gemweb.image_dims(JPG169) == (2720, 1530))
c = Client(["ok"], lambda u: Resp(200, JPG169))
saved, failed, notes = run(q(c, ["n"], image_tool={"aspect": "16:9", "format": "image"}))
check("matching size: no warning", len(saved) == 1 and not any("expected" in n for n in notes))
c = Client(["ok"], lambda u: Resp(200, JPG169))
saved, failed, notes = run(q(c, ["o"], image_tool={"aspect": "1:1", "format": "image"}))
check("unexpected size: warned, still saved", len(saved) == 1 and any("expected 2048x2048" in n for n in notes))

# 19 MCP lists resolutions without logging in
mp = subprocess.run([sys.executable, "-I", str(Path(GEMWEB_DIR) / "gemweb.py"), "mcp"], input="\n".join([
    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_resolutions"}})]) + "\n",
    capture_output=True, text=True, timeout=60, env={**os.environ, "GEMWEB_PRIVATE": str(PRIV)})
msgs = {m["id"]: m for m in map(json.loads, mp.stdout.splitlines())}
names = [t["name"] for t in msgs[1]["result"]["tools"]]
gen_schema = msgs[1]["result"]["tools"][0]["inputSchema"]["properties"]
check("MCP tools: generate_image, list_resolutions, check_job, cancel_job",
      names == ["generate_image", "list_resolutions", "check_job", "cancel_job", "check_usage"])
check("MCP resolution enum offered", "2336x1752" in gen_schema["resolution"]["enum"])
check("MCP list_resolutions returns table", "1752x2336" in msgs[2]["result"]["content"][0]["text"])

# 20 original-quality download: the image's own link + =d-I first; here it answers a text page, so the
# site's button flow (c8o8Fe + text hops) is the fallback under test
ORIG = b"\xff\xd8\xff\xe0" + b"Q" * 5000
class RawImg:
    def __init__(s, n=len(ORIG)):
        s.url = "https://lh3.googleusercontent.com/gg/x=s1024-rj"; s.cid, s.rid, s.rcid = "c_1", "r_1", "rc_1"
        s.raw = [[None, None, None, [None, 1, "f.jpg", s.url, None, "$TOKEN", None, None, None, None, None,
                  "image/jpeg", None, None, None, [2720, 1530, n]]], ["http://googleusercontent.com/image_generation_content/0_1"],
                 None, [24], None, None, None, None, "im_1"]
class RpcResp:
    def __init__(s, t): s.text = t
class OrigClient(Client):
    def __init__(s, rpc_ok=True, n=len(ORIG)):
        super().__init__([], lambda u: Resp(200, b"https://lh3.google.com/rd-gg/abc") if u.split("?")[0].endswith("d-I")
                         else Resp(200, ORIG) if "rd-gg" in u else Resp(200, JPG))
        s.rpc_ok, s.n, s.payloads = rpc_ok, n, []
    async def _batch_execute(s, reqs):
        s.payloads.append(json.loads(reqs[0].payload))
        body = json.dumps([["wrb.fr", "c8o8Fe", json.dumps(["https://lh3.googleusercontent.com/gg/ORIG"]) if s.rpc_ok else None]])
        return RpcResp(")]}'\n\n" + str(len(body) + 2) + "\n" + body + "\n")  # the length counts both newlines
    async def generate_content(s, prompt, **kw):
        s.calls += 1
        return Out([RawImg(s.n)])
class TextResp:
    def __init__(s, code, body): s.status_code, s.content, s.text = code, body, body.decode("latin1")
def route_orig(u):
    if "d-I" in u: return TextResp(200, b"https://lh3.google.com/rd-gg/abc")
    if "rd-gg" in u: return TextResp(200, ORIG)
    return TextResp(200, JPG)
c = OrigClient(); c._live_client = Live(route_orig)
saved, failed, notes = run(q(c, ["p"], image_type=RawImg))
check("native uses the button's original", len(saved) == 1 and open(saved[0], "rb").read() == ORIG and not notes)
pl = c.payloads[0]
check("RPC payload carries token, image id, im id, ids", pl[0][0][3][5] == "$TOKEN" and pl[0][1][0].endswith("0_1")
      and pl[0][8] == "im_1" and pl[1][:3] == ["r_1", "rc_1", "c_1"] and pl[0][9] == pl[1][4] and len(pl[0][9]) == 16)
c = OrigClient(rpc_ok=False); c._live_client = Live(route_orig)
saved, failed, notes = run(q(c, ["r"], image_type=RawImg))
check("RPC refused -> =d copy saved with a note", len(saved) == 1 and open(saved[0], "rb").read() == JPG
      and any("full-quality original unavailable" in n for n in notes))
c = OrigClient(n=999); c._live_client = Live(route_orig)
saved, failed, notes = run(q(c, ["s"], image_type=RawImg))
check("byte count must match Google's listing", len(saved) == 1 and open(saved[0], "rb").read() == JPG
      and any("Google lists 999" in n for n in notes))
c = OrigClient(); c._live_client = Live(route_orig)
saved, failed, notes = run(q(c, ["t"], size="1k", image_type=RawImg))
check("1k/2k skip the original path", not c.payloads and len(saved) == 1)

# 21 dead sessions: never persisted, and the pool refuses to start on them
class St:
    def __init__(s, n): s.name = n
dead = Client([]); dead.account_status = St("UNAUTHENTICATED")
check("session_dead detects signed-out client", gemweb.session_dead(dead) and not gemweb.session_dead(Client([])))

# 22 native originals come from temporary chats too (=d-I): nothing to delete; 1k stays temporary
c = OrigClient(); c._live_client = Live(route_orig); c.temps = []
_gc = c.generate_content
async def gc(prompt, temporary=None, **kw):
    c.temps.append(temporary); return await _gc(prompt, **kw)
c.generate_content = gc
saved, failed, notes = run(q(c, ["u"], image_type=RawImg))
check("native: generated in a temporary chat", c.temps == [True])
check("native: no chat deleted afterwards (temporary chats never show up in the history)",
      not getattr(c, "deleted", []))
c2 = OrigClient(); c2._live_client = Live(route_orig); c2.temps = []
_gc2 = c2.generate_content
async def gc2(prompt, temporary=None, **kw):
    c2.temps.append(temporary); return await _gc2(prompt, **kw)
c2.generate_content = gc2
run(q(c2, ["v"], image_type=RawImg, size="1k"))
check("1k: temporary chat, nothing deleted", c2.temps == [True] and not getattr(c2, "deleted", []))

# 23 extra text hop before the image
def route_2hops(u):
    if "d-I" in u: return TextResp(200, b"https://lh3.google.com/rd-gg/abc?alr=yes")
    if "lh3.google.com/rd-gg" in u: return TextResp(200, b"https://lh3.googleusercontent.com/rd-gg/abc?alr=yes")
    if "googleusercontent.com/rd-gg" in u: return TextResp(200, ORIG)
    return TextResp(200, JPG)
c = OrigClient(); c._live_client = Live(route_2hops)
saved, failed, notes = run(q(c, ["w"], image_type=RawImg))
check("follows two text hops to the original", len(saved) == 1 and open(saved[0], "rb").read() == ORIG and not notes)
def route_evil(u):
    if "d-I" in u: return TextResp(200, b"https://evil.example.com/x")
    return TextResp(200, JPG)
c = OrigClient(); c._live_client = Live(route_evil)
saved, failed, notes = run(q(c, ["x"], image_type=RawImg))
check("refuses hops to non-Google hosts", not any("evil" in u for u in c._live_client.urls) and len(saved) == 1)

# 24 generic hiccup reply retries, real refusal does not
check("'hard time fulfilling' retries", gemweb.classify(gemweb.NoImage("I'm having a hard time fulfilling your request."))[0] == "retry")
check("real refusal fails", gemweb.classify(gemweb.NoImage("I can't create images of that person."))[0] == "fail")

for n, ok in results:
    print(("PASS " if ok else "FAIL ") + n)
print(f"{sum(ok for _, ok in results)}/{len(results)} passed")
