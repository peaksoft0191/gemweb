"""Property-based regression tests for gemweb: one or more properties per historical bug (B01..B41).

Run with the vetted venv python and -I:
    <the library's venv python> -I test_properties.py

Offline only: fake clients, fake HTTP, fake cookies. GEMWEB_PRIVATE points at a fresh temp folder
before gemweb is imported, so the real private folder and its run log are never touched. The only
socket ever opened is gemweb's own cookie page on 127.0.0.1 (B29), talked to without a proxy.

Each property draws its inputs from random.Random seeded with SEED (override: GEMWEB_PROP_SEED), runs
the real gemweb code against fakes and checks the property on every case. On a failure the seed, the
first failing input and the smallest failing input found by simple shrinking are printed.
Temp base folder: GEMWEB_TEST_TMP if set, else the system temp folder. Everything is removed at the end.

Lines marked STRICT are properties the bug's fix is meant to give but that the current code does not
hold everywhere. They are kept failing on purpose until gemweb is fixed; do not weaken them.
"""
import ast
import asyncio
import builtins
import contextlib
import copy
import dis
import hashlib
import io
import json
import os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
os.environ.setdefault("GEMWEB_FAST_DROP_SECS", "0")  # instant stand-in replies are not dropped prompts here
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
BIN = HERE.parent
GEMWEB_PY = BIN / "gemweb.py"
TMP = Path(os.environ.get("GEMWEB_TEST_TMP") or tempfile.gettempdir()) / f"gemweb_prop_{uuid.uuid4().hex[:12]}"
PRIV = TMP / "private"
OUT = TMP / "out"
PRIV.mkdir(parents=True)
OUT.mkdir()
os.environ["GEMWEB_PRIVATE"] = str(PRIV)
os.environ["GEMINI_COOKIE_PATH"] = str(PRIV / "cache")
for _k in ("GEMWEB_ACCOUNT", "GEMINI_ACCOUNT_INDEX"):
    os.environ.pop(_k, None)
sys.path.insert(0, str(BIN))
import gemweb  # noqa: E402
import gemini_webapi as GW  # noqa: E402
import gemini_webapi.utils.rotate_1psidts  # noqa: E402,F401
from gemini_webapi import constants as C  # noqa: E402
from gemini_webapi.exceptions import (APIError, AuthError, ImageGenerationError,  # noqa: E402
                                      ModelInvalidError, TemporarilyBlockedError,
                                      UsageLimitExceededError)
from gemini_webapi.exceptions import TimeoutError as GemTimeout  # noqa: E402

RM = sys.modules["gemini_webapi.utils.rotate_1psidts"]
SEED = int(os.environ.get("GEMWEB_PROP_SEED", "20261209"))
REAL_SLEEP = asyncio.sleep      # fakes wait through this reference, captured before any patching (B37)
REAL_TSLEEP = time.sleep
REAL_REPLACE = os.replace
REAL_LOG = gemweb.log
gemweb.log = lambda msg: None   # keep stderr quiet; the CLI and MCP checks put the real one back
T_START = time.monotonic()
RESULTS = []
SLEEPS = []                     # every delay gemweb asked asyncio.sleep for while patched
CASE_TIMEOUT = 30               # seconds: an async case that hangs (deadlock) is reported, not waited on
SHRINK_BUDGET = 15              # seconds spent looking for a smaller failing input, per property
_counter = iter(range(10 ** 9))
PSID, TS = "__Secure-1PSID", "__Secure-1PSIDTS"


# ---------------------------------------------------------------- harness

@contextlib.contextmanager
def patched(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield old
    finally:
        setattr(obj, name, old)


async def fast_sleep(delay, result=None):
    """Stands in for asyncio.sleep inside gemweb: records the delay, still yields to the loop."""
    SLEEPS.append(delay)
    await REAL_SLEEP(0)
    return result


def newdir(tag):
    d = OUT / f"{tag}_{next(_counter)}"
    d.mkdir(parents=True)
    return d


def short(x, n=700):
    r = repr(x)
    return r if len(r) <= n else r[:n] + "..."


def record(ok, bug, title, count, unit="cases", detail=""):
    line = f"{'ok' if ok else 'FAIL'} {bug} {title} ({count} {unit})"
    RESULTS.append((ok, bug, line))
    print(line + ("" if ok or not detail else "\n" + detail), flush=True)


def _why(e):
    tb = traceback.extract_tb(e.__traceback__)
    here = [f.lineno for f in tb if f.filename == __file__]
    return f"raised {type(e).__name__}: {e} (test line {here[-1] if here else '?'})"


def _plan(key, gen, cases, maxsize, shrink):
    """Yields cases, receives the failure text (or None). Returns (cases run, first failure, smallest)."""
    first = best = None
    n = 0
    for i in range(cases):
        size = 1 + i % maxsize
        case = gen(random.Random(f"{SEED}:{key}:{i}"), size)
        why = yield case
        n += 1
        if why:
            first = best = {"index": i, "size": size, "case": case, "why": why}
            break
    if first and not first["why"].startswith("TIMEOUT"):   # shrinking a hang would only hang again
        stop_at = time.monotonic() + SHRINK_BUDGET

        def spent():
            return time.monotonic() > stop_at
        for s in range(1, first["size"] + 1):      # retry with shorter inputs
            hit = False
            for j in range(40):
                if spent():
                    break
                case = gen(random.Random(f"{SEED}:{key}:shrink:{s}:{j}"), s)
                why = yield case
                if why and len(repr(case)) < len(repr(best["case"])):
                    best, hit = {"size": s, "case": case, "why": why}, True
            if hit or spent():
                break
        if shrink:                                  # then drop parts of the input one at a time
            steps, moved = 0, True
            while moved and steps < 400 and not spent():
                moved = False
                for cand in shrink(best["case"]):
                    steps += 1
                    why = yield cand
                    if why:
                        best, moved = {"case": cand, "why": why}, True
                        break
    return n, first, best


def fresh_case():
    """Every case starts outside a backoff: a block or usage limit one case trips (the machine-wide
    backoff file) must not hold the retries of the next case."""
    with contextlib.suppress(Exception):
        gemweb.BACKOFF_FILE.unlink()
    with contextlib.suppress(Exception):
        gemweb.TRANSPORT["fives"] = 0


def prop(bug, title, gen, check, cases=200, maxsize=6, shrink=None, fast=True):
    """gen(rng, size) -> case (plain data). check(case) -> None, or a text saying what went wrong."""
    plan = _plan(f"{bug}:{title}", gen, cases, maxsize, shrink)
    if asyncio.iscoroutinefunction(check):
        async def drive():
            case = next(plan)
            while True:
                fresh_case()
                try:
                    why = await asyncio.wait_for(check(case), CASE_TIMEOUT)
                except asyncio.TimeoutError:
                    why = f"TIMEOUT: the case did not finish in {CASE_TIMEOUT}s (deadlock or hang)"
                except Exception as e:
                    why = _why(e)
                try:
                    case = plan.send(why)
                except StopIteration as st:
                    return st.value
        if fast:
            with patched(asyncio, "sleep", fast_sleep):
                n, first, best = asyncio.run(drive())
        else:
            n, first, best = asyncio.run(drive())
    else:
        case = next(plan)
        while True:
            fresh_case()
            try:
                why = check(case)
            except Exception as e:
                why = _why(e)
            try:
                case = plan.send(why)
            except StopIteration as st:
                n, first, best = st.value
                break
    if not first:
        record(True, bug, title, n)
        return True
    detail = (f"     seed {SEED}, failed at case {first['index']} (size {first['size']})\n"
              f"     first failing input:    {short(first['case'])}\n"
              f"     why:                    {short(first['why'], 400)}\n"
              f"     smallest failing input: {short(best['case'])}\n"
              f"     why:                    {short(best['why'], 400)}")
    record(False, bug, title, n, detail=detail)
    return False


def single(bug, title, fn, count=1, unit="check"):
    fresh_case()
    try:
        why = fn()
    except Exception as e:
        why = _why(e)
    record(not why, bug, title, count, unit, detail=f"     why: {short(why, 600)}" if why else "")


# ---------------------------------------------------------------- fake images and bodies

def jpeg(w, h, pad=1200, fill=0):
    return (bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffc0001108")
            + h.to_bytes(2, "big") + w.to_bytes(2, "big") + b"\x03" + bytes([fill]) * pad)


def png(w, h, pad=1200, fill=0):
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", w, h) + bytes([fill]) * pad


JPG = jpeg(2048, 2048)
PNG = png(2048, 2048)
GIF = b"GIF89a" + bytes(1500)
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + bytes(1500)
HTML = b"<html>sign in</html>" * 60
ORIG = b"\xff\xd8\xff\xe0" + b"Q" * 5000           # the true original
DCOPY = jpeg(2720, 1530, pad=900, fill=7)           # the =d re-encode
ORIG_LINK = "https://lh3.googleusercontent.com/gg/ORIG"
REFUSAL = "I can't create images of that person."
HICCUP = "I'm having a hard time fulfilling your request."
HICCUP_RE = re.compile(r"hard time fulfilling|something went wrong|try again later", re.I)


class Img:
    def __init__(s, url):
        s.url = url


class SubImg(Img):
    pass


class Other:
    """An image of a type the queue was not asked for (for example a web image)."""
    def __init__(s, url):
        s.url = url


class RawImg:
    """Generated image carrying the raw entry with the original-download token."""
    def __init__(s, n=len(ORIG), token="$TOKEN", ids=("r_1", "rc_1", "c_1"), image_id="img/0_1",
                 info=(24,), im_id="im_1", url="https://lh3.googleusercontent.com/gg/x=s1024-rj"):
        s.url = url
        s.rid, s.rcid, s.cid = ids
        listing = None if n is None else [2720, 1530, n]
        s.raw = [[None, None, None, [None, 1, "f.jpg", url, None, token, None, None, None, None, None,
                                     "image/jpeg", None, None, None, listing]],
                 [image_id], None, list(info), None, None, None, None, im_id]


class Out:
    def __init__(s, images, text="", cid="c_t"):
        s.images, s.text, s.metadata = images, text, [cid]


class Resp:
    def __init__(s, code, body):
        s.status_code, s.content = code, body


class RpcResp:
    def __init__(s, text):
        s.text = text


def rpc_reply(rpcid, inner):
    body = json.dumps([["wrb.fr", rpcid, None if inner is None else json.dumps(inner)]])
    return RpcResp(")]}'\n\n" + str(len(body) + 2) + "\n" + body + "\n")   # the length counts both newlines


def make_exc(b):
    if b == "timeout":
        return GemTimeout("slow")
    if b == "net":
        return ConnectionResetError("reset")
    if b == "auth":
        return AuthError("expired")
    if b == "limit":
        return UsageLimitExceededError("limit")
    if b == "blocked":
        return TemporarilyBlockedError("blocked")
    if isinstance(b, (tuple, list)) and b[0] == "api":
        return APIError("api", status_code=b[1])
    return None


class World:
    """Shared state of a fake Gemini. Behaviour is keyed by prompt and attempt number, never by the
    global call order, so expected results do not depend on scheduling (B38)."""
    PREFIX = gemweb.DIRECT_WRAPPER.split("{prompt}")[0]

    def __init__(s, scripts=None, route=None, yields=None):
        s.scripts = scripts or {}
        s.route = route or (lambda url: Resp(200, HTML) if "BAD" in url else Resp(200, JPG))
        s.yields = yields or (lambda key, k: 3)
        s.calls, s.sent, s.events, s.urls = {}, [], [], []
        s.cids, s.cid_key, s.deleted, s.payloads, s.polls = [], {}, [], [], {}
        s.delete_raises = False
        s.images = None            # (key, attempt, behaviour) -> list of images
        s.orig_rpc = lambda payload: rpc_reply("c8o8Fe", [ORIG_LINK])
        s.turns = None             # (key, cid, poll number) -> turn data, or raises
        s.ran_closed = s.active = s.peak = s.n = 0

    def key(s, text):
        if text.startswith(s.PREFIX):
            return text[len(s.PREFIX):]
        if text.startswith(gemweb.BATCH_PREFIX.format(n=1)):  # the word-for-word template, one line
            for k in s.scripts:
                for a in (None, *gemweb.RESOLUTIONS):
                    if gemweb.build_batch_message([{"prompt": k, "aspect": a}]) == text:
                        return k
        return text

    def rpc(s, client, reqs):
        rid = getattr(reqs[0].rpcid, "value", reqs[0].rpcid)
        payload = json.loads(reqs[0].payload)
        if rid == "c8o8Fe":
            s.payloads.append(payload)
            return s.orig_rpc(payload)
        if rid == "hNvQHb" and s.turns:
            cid = payload[0]
            s.polls[cid] = s.polls.get(cid, 0) + 1
            return rpc_reply("hNvQHb", s.turns(s.cid_key.get(cid), cid, s.polls[cid]))
        raise RuntimeError(f"unexpected RPC {rid}")


class Live:
    def __init__(s, world, client):
        s.world, s.client = world, client

    async def get(s, url, headers=None):
        s.world.urls.append(url)
        s.client.urls.append(url)
        r = s.world.route(url)
        if isinstance(r, BaseException):
            raise r
        return r


class Client:
    def __init__(s, world=None):
        s.world = world or World()
        s._running, s.closed, s.inits = True, 0, 0
        s.active = s.max_active = 0
        s.urls = []
        s._live_client = Live(s.world, s)

    async def init(s, **kw):
        s._running = True
        s.inits += 1

    async def close(s):
        s.closed += 1
        s._running = False

    async def delete_chat(s, cid):
        s.world.deleted.append(cid)
        if s.world.delete_raises:
            raise ConnectionResetError("delete failed")

    async def _batch_execute(s, reqs):
        if not s._running:
            s.world.ran_closed += 1
        return s.world.rpc(s, reqs)

    async def generate_content(s, prompt, files=None, model=None, temporary=False, **kw):
        w = s.world
        if not s._running:
            w.ran_closed += 1
        key = w.key(prompt)
        k = w.calls[key] = w.calls.get(key, 0) + 1
        w.sent.append({"text": prompt, "key": key, "files": files, "model": model,
                       "temporary": temporary, "kw": kw, "client": s})
        w.events.append(("start", key))
        s.active += 1
        s.max_active = max(s.max_active, s.active)
        w.active += 1
        w.peak = max(w.peak, w.active)
        try:
            for _ in range(max(1, w.yields(key, k))):
                await REAL_SLEEP(0)
            seq = w.scripts.get(key, ["ok"])
            b = seq[min(k, len(seq)) - 1]
            if b == "hang":
                await asyncio.Event().wait()
            exc = make_exc(b)
            if exc:
                w.events.append(("raise", key))
                raise exc
            w.n += 1
            cid = f"c{w.n}"
            w.cids.append((key, cid))
            w.cid_key[cid] = key
            if b == "refuse":
                return Out([], REFUSAL, cid)
            if b == "hiccup":
                return Out([], HICCUP, cid)
            if b == "empty":
                return Out([], "", cid)
            if isinstance(b, (tuple, list)) and b[0] == "reply":
                return Out([], b[1], cid)
            if w.images:
                return Out(w.images(key, k, b), "", cid)
            tok = f"{key}a{k}" + ("BAD" if b == "dlfail" else "")
            return Out([Img(f"https://lh3.googleusercontent.com/gg/{tok}=s1024-rj")], "", cid)
        finally:
            s.active -= 1
            w.active -= 1


def make_pool(k, world):
    p = gemweb.Pool(k)
    p.clients = [Client(world) for _ in range(k)]
    p.free = asyncio.Queue()
    for c in p.clients:
        p.free.put_nowait(c)
    return p


async def rq(target, jobs, out, parallel=4, temporary=True, image_type=Img, **kw):
    kw.setdefault("echo", False)
    return await gemweb.run_queue(target, jobs, parallel, out, None, temporary, image_type, **kw)


RETRY_B = ("timeout", "net", "hiccup", "empty")
FAIL_B = ("refuse", "dlfail")
MIX = ["ok", "ok", "ok", "timeout", "net", "hiccup", "empty", "refuse", "dlfail"]


def expected(seq):
    """(saved?, generation calls) for one job's script, from the script alone."""
    for a in range(1, gemweb.GEN_ATTEMPTS + 1):
        b = seq[min(a, len(seq)) - 1]
        if b == "ok":
            return True, a
        if b in FAIL_B:
            return False, a
    return False, gemweb.GEN_ATTEMPTS


def job_files(saved, idx):
    return [p for p in saved if re.search(rf"_j{idx}_\d+(-\d+)?\.", Path(p).name)]


def judge_jobs(jobs, scripts, world, saved, failed):
    for i, pr in enumerate(jobs, 1):
        ok, ncalls = expected(scripts[pr])
        files = job_files(saved, i)
        fl = [f for f in failed if f[0] == i]
        if len(files) != (1 if ok else 0):
            return f"job {i} {scripts[pr]}: {len(files)} file(s) saved, expected {1 if ok else 0}"
        if len(fl) != (0 if ok else 1):
            return f"job {i} {scripts[pr]}: listed as failed {len(fl)} time(s), expected {0 if ok else 1}"
        if world.calls.get(pr, 0) != ncalls:
            return f"job {i} {scripts[pr]}: {world.calls.get(pr, 0)} generation call(s), expected {ncalls}"
    return None


def gen_queue(rng, size, behaviours=MIX, script_len=3, max_jobs=9):
    n = rng.randint(1, min(max_jobs, 1 + 2 * size))
    return {"scripts": [[rng.choice(behaviours) for _ in range(rng.randint(1, script_len))] for _ in range(n)],
            "pool": rng.randint(1, 4), "parallel": rng.randint(1, 4)}


class Clock:
    """Stands in for the time module inside gemweb only: monotonic() jumps `step` seconds per call,
    so deadlines pass without waiting. Everything else is the real time module."""
    def __init__(s, step):
        s.step, s.t = step, time.monotonic()

    def monotonic(s):
        s.t += s.step
        return s.t

    def __getattr__(s, name):
        return getattr(time, name)


class Ck:
    def __init__(s, n, v):
        s.name, s.value = n, v


class Jar:
    def __init__(s, items):
        s.jar = items


class St:
    def __init__(s, n):
        s.name = n


class BrokenJar:
    def __iter__(s):
        raise RuntimeError("jar broke")


def write_cookies(d):
    gemweb.COOKIES.parent.mkdir(parents=True, exist_ok=True)
    gemweb.COOKIES.write_bytes(json.dumps({"cookies": d}, indent=2).encode())


def saved_as_given(cookies):
    """cookies.json holds exactly these cookies; a rotated_at stamp, if present, is a time not in the future."""
    data = json.loads(gemweb.COOKIES.read_text(encoding="utf-8"))
    at = data.get("rotated_at", 0)
    return (data.get("cookies") == cookies and set(data) <= {"cookies", "rotated_at"}
            and type(at) in (int, float) and 0 <= at <= time.time() + 1)


def lock_free(path):
    lk = gemweb.FileLock(path)
    if not lk.try_acquire():
        return False
    lk.release()
    return True


# ---------------------------------------------------------------- B01, B38: isolation between jobs

def b01():
    d = newdir("b01")

    async def check(case):
        scripts = {f"j{i}": s for i, s in enumerate(case["scripts"])}
        jobs, w = list(scripts), World(scripts)
        pool = make_pool(case["pool"], w)
        saved, failed, notes = await rq(pool, jobs, d, case["parallel"])
        if any(c.max_active > 1 for c in pool.clients):
            return "a client served two generations at once"
        if w.ran_closed:
            return "generate_content was called on a client that was not running"
        if pool.free.qsize() != case["pool"]:
            return "a client was not returned to the pool"
        if gemweb.busy_slots():
            return "an account slot leaked"
        return judge_jobs(jobs, scripts, w, saved, failed)

    prop("B01", "pool: one generation per client at a time, never on a closed client, each job's "
         "result and call count follow its own script only", gen_queue, check, cases=150)


def b38():
    d = newdir("b38")

    def gen(rng, size):
        c = gen_queue(rng, size)
        c["other"] = {"pool": rng.randint(1, 4), "parallel": rng.randint(1, 4)}
        c["jitter"] = [rng.randint(0, 10 ** 6), rng.randint(0, 10 ** 6)]
        return c

    async def check(case):
        scripts = {f"j{i}": s for i, s in enumerate(case["scripts"])}
        jobs, views = list(scripts), []
        for cfg, js in ((case, case["jitter"][0]), (case["other"], case["jitter"][1])):
            jr = random.Random(js)
            w = World(scripts, yields=lambda key, k: jr.randint(1, 6))
            pool = make_pool(cfg["pool"], w)
            saved, failed, notes = await rq(pool, jobs, d, cfg["parallel"])
            views.append(([len(job_files(saved, i)) for i in range(1, len(jobs) + 1)],
                          sorted((f[0], f[2]) for f in failed), dict(w.calls)))
        if views[0] != views[1]:
            return f"results changed with the schedule: {views[0]} vs {views[1]}"
        return None

    prop("B38", "fake keyed by prompt and attempt: the same scripts give the same per-job results under "
         "a different pool size, parallel setting and timing", gen, check, cases=60)


# ---------------------------------------------------------------- B02: atomic writes

class Flaky:
    """os.replace that fails with PermissionError `left` times (-1: forever)."""
    def __init__(s):
        s.left = s.calls = 0

    def __call__(s, a, b):
        s.calls += 1
        if s.left:
            if s.left > 0:
                s.left -= 1
            raise PermissionError("busy")
        return REAL_REPLACE(a, b)


def b02():
    def gen(rng, size):
        return {"writes": [[rng.randint(0, 4000), rng.choice([0, 0, 1, 2, 5, 24, 24, -1, rng.randint(0, 24)]),
                            rng.randint(0, 10 ** 6), rng.random() < 0.2] for _ in range(rng.randint(1, size + 1))]}

    def checker(who):
        def check(case):
            d = newdir("aw")
            path, fl, prev = d / "cookies.json", Flaky(), None
            with patched(os, "replace", fl), patched(time, "sleep", lambda t: None):
                for n, k, sd, as_text in case["writes"]:
                    data = random.Random(sd).randbytes(n)
                    arg, want = data, data
                    if as_text and who == "gemweb":
                        arg = data.decode("latin1")
                        want = arg.encode("utf-8")
                    fl.left, fl.calls = k, 0
                    try:
                        (gemweb.atomic_write if who == "gemweb" else RM._atomic_write_bytes)(path, arg)
                        raised = False
                    except PermissionError:
                        raised = True
                    now = path.read_bytes() if path.exists() else None
                    if k == -1:
                        if not raised or fl.calls != 25:
                            return f"replace never works: raised={raised} after {fl.calls} tries, expected PermissionError after 25"
                        if now != prev:
                            return "a failed write changed the old content"
                    else:
                        if raised or fl.calls != k + 1:
                            return f"{k} transient failures: raised={raised}, {fl.calls} replace calls"
                        if now != want:
                            return f"file holds {None if now is None else len(now)} bytes, not the last payload ({len(want)})"
                        prev = want
                    extra = [p.name for p in d.iterdir() if p.name != path.name]
                    if extra:
                        return f"left behind: {extra}"
            return None
        return check

    prop("B02", "atomic_write: file equals the last payload after every success; a write that never "
         "gets through raises, keeps the old bytes and leaves no temp file", gen, checker("gemweb"), cases=200)
    prop("B02", "library _atomic_write_bytes: same guarantee for the rotated-cookie cache", gen,
         checker("lib"), cases=200)

    def reader_check(writer):
        def run():
            d = newdir("awr")
            path = d / "c.json"
            payloads = [bytes([65 + i % 26]) * (200_000 + 9973 * i) for i in range(40)]   # big, so a torn write shows
            valid, torn, reads, stop = set(payloads), [], [0], threading.Event()
            writer(path, payloads[0])

            def reader():
                while not stop.is_set():
                    try:
                        data = path.read_bytes()
                    except OSError:
                        continue
                    reads[0] += 1
                    if data not in valid:
                        torn.append(len(data))
            t = threading.Thread(target=reader, daemon=True)
            t.start()
            try:
                for p in payloads[1:]:
                    writer(path, p)
            finally:
                stop.set()
                t.join(10)
            if torn:
                return f"a reader saw {len(torn)} torn file(s), sizes {torn[:5]}"
            if path.read_bytes() != payloads[-1] or not reads[0]:
                return f"final content wrong or reader never ran ({reads[0]} reads)"
            extra = [p.name for p in d.iterdir() if p.name != path.name]
            return f"left behind: {extra}" if extra else None
        return run

    single("B02", "atomic_write: a reader thread never sees a half-written file", reader_check(gemweb.atomic_write),
           40, "writes")
    single("B02", "library _atomic_write_bytes: a reader thread never sees a half-written file",
           reader_check(RM._atomic_write_bytes), 40, "writes")


# ---------------------------------------------------------------- B03: rotated cookies

NAMES = [PSID, TS, "SID", "HSID", "NID", "X"]


def b03():
    NOW = time.time()

    def gen(rng, size):
        cur = {n: rng.choice(["A", "B", "v1", "v2"]) for n in rng.sample(NAMES, rng.randint(1, len(NAMES)))}
        if rng.random() < 0.85:
            cur[PSID] = rng.choice(["A", "B"])
        jars = []
        for _ in range(rng.randint(0, min(4, size))):
            items = [[rng.choice(NAMES + [None, 7]), rng.choice(["A", "B", "n1", "n2", "", None, 5])]
                     for _ in range(rng.randint(0, 2 + size))]
            r = rng.random()
            jars.append("broken" if r < 0.06 else {"breaks_after": items} if r < 0.12 else items)
        r = rng.random()
        return {"file": cur if r < 0.9 else rng.choice(["absent", "garbage", "nokey"]),
                "file_at": rng.choice(["none", "none", -50, "junk", 10000, True]),   # seconds from now, or not a time
                "started": rng.choice(["A", "A", "B", None]), "jars": jars,
                "rotated": rng.choice([None, None, -100, -10])}                       # seconds from now

    class HalfJar:
        def __init__(s, items):
            s.items = items

        def __iter__(s):
            yield from (Ck(n, v) for n, v in s.items)
            raise RuntimeError("jar broke midway")

    def check(case):
        f = gemweb.COOKIES
        raw = data0 = None
        if case["file"] == "absent":
            f.unlink(missing_ok=True)
        else:
            if isinstance(case["file"], dict):
                data0 = {"cookies": case["file"], "note": "kept"}
                fa = case["file_at"]
                if fa != "none":
                    data0["rotated_at"] = fa if isinstance(fa, (str, bool)) else NOW + fa
            raw = (b"{not json" if case["file"] == "garbage" else b'{"other": 1}' if case["file"] == "nokey"
                   else json.dumps(data0, indent=2).encode())
            f.write_bytes(raw)
        jars = [BrokenJar() if j == "broken" else HalfJar(j["breaks_after"]) if isinstance(j, dict)
                else [Ck(n, v) for n, v in j] for j in case["jars"]]
        rotated_at = None if case["rotated"] is None else NOW + case["rotated"]
        wrote = gemweb.persist_cookies(case["started"], jars, rotated_at)
        after_raw = f.read_bytes() if f.exists() else None
        if not lock_free(gemweb.COOKIE_LOCK):
            return "cookie lock still held"
        if list(PRIV.glob(".*.tmp")):
            return "temp file left in the private folder"
        if not isinstance(case["file"], dict):
            return None if (wrote is False and after_raw == raw) else f"unreadable cookies.json: wrote={wrote}, changed={after_raw != raw}"
        cur, fresh = case["file"], {}
        for j in case["jars"]:
            if isinstance(j, list) and not any(n == PSID and v != case["started"] for n, v in j):
                fresh.update({n: v for n, v in j if isinstance(n, str) and isinstance(v, str) and v})
        at = data0.get("rotated_at")
        at = at if type(at) in (int, float) and 0 <= at <= NOW else 0
        newer = rotated_at is not None and rotated_at > at
        refuse = cur.get(PSID) != case["started"]
        want = cur if refuse else {**cur, **{k: v for k, v in fresh.items() if newer or not k.endswith("PSIDTS")}}
        if want == cur:
            if wrote or after_raw != raw:
                return f"file should be byte-unchanged (refuse={refuse}) but wrote={wrote}, changed={after_raw != raw}"
            return None
        data = json.loads(after_raw)
        after = data["cookies"]
        if wrote is not True or after != want or any(k not in after for k in cur):
            return f"wrote={wrote}, file={after}, expected={want}"
        if data.get("note") != "kept":
            return "another key of cookies.json was dropped by the merge"
        if data.get("rotated_at") != (rotated_at if newer else data0.get("rotated_at")):
            return f"rotated_at is {data.get('rotated_at')!r} after the merge (newer={newer})"
        return None

    prop("B03", "persist_cookies: file byte-unchanged when its sign-in differs from the run's; a jar of another "
         "sign-in or a jar that breaks adds nothing; PSIDTS only moves forward (a rotation newer than the file's); "
         "else a superset merge; returns True iff the file changed", gen, check, cases=400)

    def gen_strict(rng, size):
        cur = {PSID: "A", TS: "old", "SID": "mine"}
        jars = [[[rng.choice(NAMES), rng.choice(["A", "OTHER", "foreign", "n1"])] for _ in range(rng.randint(1, 2 + size))]
                for _ in range(rng.randint(1, 1 + size))]
        return {"file": cur, "started": "A", "jars": jars}

    def shrink_strict(case):
        for i in range(len(case["jars"])):
            c = copy.deepcopy(case)
            del c["jars"][i]
            yield c
        for i, j in enumerate(case["jars"]):
            for k in range(len(j)):
                c = copy.deepcopy(case)
                del c["jars"][i][k]
                yield c

    def check_strict(case):
        cur = case["file"]
        write_cookies(cur)
        gemweb.persist_cookies(case["started"], [[Ck(n, v) for n, v in j] for j in case["jars"]], time.time())
        after = json.loads(gemweb.COOKIES.read_text(encoding="utf-8"))["cookies"]
        clean = {}
        for j in case["jars"]:
            if not any(n == PSID and v != case["started"] for n, v in j):
                clean.update({n: v for n, v in j})
        for k, v in after.items():
            if cur.get(k) != v and clean.get(k) != v:
                return f"cookie {k}={v} came from a jar that belongs to another sign-in"
        return None

    prop("B03", "persist_cookies: a jar that carries another sign-in's PSID contributes nothing",
         gen_strict, check_strict, cases=300, shrink=shrink_strict)

    def gen_close(rng, size):
        return {"clients": [[rng.random() < 0.5, rng.random() < 0.1] for _ in range(rng.randint(1, 4))],
                "started": rng.choice(["A", "A", "A", None])}

    async def check_close(case):
        write_cookies({PSID: "A", TS: "old"})
        before = gemweb.COOKIES.read_bytes()
        p = gemweb.Pool(4)
        p.started_psid = case["started"]
        live_vals, dead_vals, clients = [], [], []
        for i, (dead, broken) in enumerate(case["clients"]):
            c = Client()
            c.account_status = St("UNAUTHENTICATED" if dead else "AVAILABLE")
            val = f"{'dead' if dead else 'live'}-{i}-{next(_counter)}"
            c.cookies = None if broken else Jar([Ck(PSID, "A"), Ck(TS, "ts-" + val), Ck("NID", val)])
            (dead_vals if dead else live_vals).append(val) if not broken else None
            clients.append(c)
        p.clients = list(clients)
        await p.close()
        text = gemweb.COOKIES.read_text(encoding="utf-8")
        if any(v in text for v in dead_vals):
            return "a signed-out client's cookie reached cookies.json"
        if any(c.closed != 1 for c in clients) or p.clients:
            return "not every client was closed exactly once"
        now = json.loads(text)["cookies"]
        want = live_vals[-1] if (live_vals and case["started"]) else None
        if now.get("NID") != want:
            return f"cookies.json holds NID={now.get('NID')}, expected {want}"
        if now[TS] != "old":
            return f"closing the pool moved the short-lived PSIDTS to {now[TS]} without a rotation"
        if want is None and gemweb.COOKIES.read_bytes() != before:
            return "file rewritten although nothing live was merged"
        return None

    prop("B03", "Pool.close: no cookie from a signed-out client reaches cookies.json, a live one's does, "
         "PSIDTS stays (no rotation happened); every client closed once", gen_close, check_close, cases=200)


# ---------------------------------------------------------------- B04: session rotation

class RC:
    """Just enough of a client for refresh_session."""
    def __init__(s, dead, running, tag):
        s._running = running
        s.account_status = St("UNAUTHENTICATED" if dead else "AVAILABLE")
        s.jar0 = Jar([Ck(PSID, "A"), Ck(TS, "jar-" + tag), Ck("EMPTY", ""), Ck(5, "x")])
        s.cookies = s.jar0
        s._live_client = object()


class StubbornRC(RC):
    """A client whose cookie jar cannot be replaced (the hand-over of rotated cookies fails)."""
    @property
    def cookies(s):
        return s.jar0

    @cookies.setter
    def cookies(s, value):
        if value is not s.jar0:
            raise RuntimeError("cannot set cookies")


def b04():
    every = gemweb.ROTATE_EVERY
    rot = {}

    async def fake_rotate(live_client, base_psid=None, **kw):
        rot["calls"].append((live_client, base_psid))
        if rot["mode"] == "auth":
            raise AuthError("401")
        if rot["mode"] == "boom":
            raise RuntimeError("boom")
        if rot["mode"] == "none":
            return None
        for c in rot["clients"]:
            if c._live_client is live_client:
                c.jar0.jar[1] = Ck(TS, "rotated-" + str(len(rot["calls"])))
        return "new"

    def gen(rng, size):
        age = rng.choice([None, rng.uniform(0, every - 6), rng.uniform(every + 6, 2 * every), -rng.uniform(60, 5000)])
        return {"clients": [[rng.random() < 0.3, rng.random() < 0.75, rng.random() < 0.1]
                            for _ in range(rng.randint(0, 2 + size))],
                "age": age, "force": rng.random() < 0.2, "held": rng.random() < 0.15,
                "mode": rng.choice(["ok", "ok", "ok", "none", "auth", "boom"])}

    async def check(case):
        clients = [(StubbornRC if stubborn else RC)(dead, running, str(i))
                   for i, (dead, running, stubborn) in enumerate(case["clients"])]
        rot.update(calls=[], mode=case["mode"], clients=clients)
        write_cookies({PSID: "A", TS: "old"})
        before = gemweb.COOKIES.read_bytes()
        RM.get_cookies_cache_path(None, base_psid="A").unlink(missing_ok=True)   # no library cache: every call sends
        mark = gemweb.ROTATE_MARK
        mark.unlink(missing_ok=True)
        if case["age"] is not None:         # a negative age is a mark from the future (clock set back): stale
            mark.touch()
            t = time.time() - case["age"]
            os.utime(mark, (t, t))
        mt = mark.stat().st_mtime if mark.exists() else None
        holder = gemweb.FileLock(gemweb.ROTATE_LOCK)
        if case["held"]:
            holder.acquire()
        was_dead = [gemweb.session_dead(c) for c in clients]
        live = [c for c in clients if c._running and not gemweb.session_dead(c)]
        try:
            got = await gemweb.refresh_session(clients, "A", force=case["force"])
        finally:
            holder.release()
        age = case["age"]
        should = bool(live) and not case["held"] and (case["force"] or age is None or age > every or age < 0)
        if len(rot["calls"]) != (1 if should else 0):
            return f"{len(rot['calls'])} rotation call(s), expected {1 if should else 0}"
        if should and rot["calls"][0] != (live[0]._live_client, "A"):
            return "rotation did not use the first live client with the run's PSID"
        rotated = should and case["mode"] == "ok"
        takers = [c for c, d in zip(clients, was_dead) if not d and not (rotated and c is live[0])]
        if got is not (rotated and not any(isinstance(c, StubbornRC) for c in takers)):
            return f"returned {got}"
        if not lock_free(gemweb.ROTATE_LOCK):
            return "rotate lock still held"
        for c, d in zip(clients, was_dead):
            auth_source = should and case["mode"] == "auth" and c is live[0]
            if gemweb.session_dead(c) is not (d or auth_source):
                return "only the client Google answered with a sign-out (401) may be marked dead"
        # a request that went out is spaced like a rotation, whatever came back (a new value, none, an error):
        # otherwise an answer without a new cookie would be asked for again on every call
        if should:
            if not mark.exists() or abs(mark.stat().st_mtime - time.time()) > 30:
                return f"a rotation request went out (answer: {case['mode']}) but the mark was not refreshed"
        elif (mark.stat().st_mtime if mark.exists() else None) != mt:
            return "rotation mark changed although no request went out"
        if rotated:
            fresh = {PSID: "A", TS: "rotated-1"}
            # the hand-over carries only what the rotation changed: handing the whole jar over would put the
            # Gemini-only cookies (OSID, COMPASS) on .google.com in the receiving client
            if any(c.cookies != {TS: "rotated-1"} for c in takers if not isinstance(c, StubbornRC)):
                return "a client that is not signed out did not get exactly the cookies the rotation changed"
            if live[0].cookies is not live[0].jar0 or any(c.cookies is not c.jar0 for c, d in zip(clients, was_dead) if d):
                return "the rotating client's or a signed-out client's cookies were touched"
            data = json.loads(gemweb.COOKIES.read_text(encoding="utf-8"))
            if data["cookies"] != fresh:
                return "rotated cookie not saved to cookies.json"
            if type(data.get("rotated_at")) is not float or abs(data["rotated_at"] - time.time()) > 30:
                return "cookies.json does not say when the rotation happened"
        else:
            if any(c.cookies is not c.jar0 for c in clients):
                return "cookies were handed around although no rotation succeeded"
            if gemweb.COOKIES.read_bytes() != before:
                return "cookies.json changed although no rotation succeeded"
        return None

    def gen_seq(rng, size):
        steps = []
        for _ in range(4 + 2 * size):
            dt_ = rng.choice([rng.uniform(0, 300), rng.uniform(0, 900)])
            steps.append([round(dt_, 1), rng.random() < 0.15, rng.choice(["ok", "ok", "ok", "ok", "auth", "none"])])
        return {"steps": steps}

    async def check_seq(case):
        c = RC(False, True, "seq")
        base, t, last = 1_800_000_000.0, 0.0, None
        write_cookies({PSID: "A", TS: "old"})
        gemweb.ROTATE_MARK.unlink(missing_ok=True)
        clock = Clock(0)
        clock.time = lambda: base + t
        with patched(gemweb, "time", clock):
            for dt_, force, mode in case["steps"]:
                t += dt_
                if last is not None and abs((t - last) - every) < 3:
                    t += 6      # stay clear of the exact boundary
                if gemweb.session_dead(c):       # Google signed that connection out: the pool reconnects
                    c = RC(False, True, "seq")
                rot.update(calls=[], mode=mode, clients=[c])
                RM.get_cookies_cache_path(None, base_psid="A").unlink(missing_ok=True)
                got = await gemweb.refresh_session([c], "A", force=force)
                should = force or last is None or (t - last) > every
                if len(rot["calls"]) != (1 if should else 0):
                    return f"t={t:.0f}s last={last}: {len(rot['calls'])} rotation call(s), expected {1 if should else 0}"
                if got and mode != "ok":
                    return f"returned True although the answer was {mode}"
                if rot["calls"]:     # the request went out: the next one waits, whatever the answer was
                    if not force and last is not None and t - last < every:
                        return f"two rotation requests {t - last:.0f}s apart without force"
                    if not gemweb.ROTATE_MARK.exists():
                        return f"a request went out (answer: {mode}) and left no mark"
                    last = t
                    os.utime(gemweb.ROTATE_MARK, (base + t, base + t))   # the mark as that moment would stamp it
        return None

    with patched(RM, "rotate_1psidts", fake_rotate):
        prop("B04", "refresh_session: rotates iff a live client exists, the lock is free and the mark is "
             "missing, stale, from the future or forced; hands what the rotation changed to every client that "
             "is not signed out, True only if all took it; a failed request changes nothing but the mark",
             gen, check, cases=300)
        prop("B04", "refresh_session over time: rotation requests are at least ROTATE_EVERY apart unless "
             "forced, whatever the answer (a new value, none, a sign-out)", gen_seq, check_seq, cases=80)
    gemweb.ROTATE_MARK.unlink(missing_ok=True)


# ---------------------------------------------------------------- B05, B07: the original download

GOOD_HOSTS = ["lh3.google.com", "lh3.googleusercontent.com", "a.b.google.com", "x-1.googleusercontent.com",
              "work.fife.usercontent.google.com"]
EVIL_HOSTS = ["evil.example.com", "google.com.evil.io", "evilgoogle.com", "lh3.google.com.evil.net",
              "googleusercontent.com.x.org", "127.0.0.1", "LH3.GOOGLE.COM", "a.google.co", "x.notgoogle.com",
              "a.google.com@evil.example", "evil.example/.google.com", "evilgoogleusercontent.com",
              "a.googleusercontent.com.evil.example"]


def chain_route(h, end="image", final=ORIG, evil_at=None, evil_host=None, code_at=None, code=503,
                hosts=GOOD_HOSTS, first_500=False, own=None):
    """Hop i answers a text link to hop i+1 until hop h, which answers `end`. `own` is what the
    image's own link + =d-I answers (the one-request original): None = 404."""
    state = {"first": first_500}

    def route(url):
        path = url.split("?")[0]
        if "/gg/ORIG" not in path and path.endswith(gemweb.ORIGINAL_SUFFIX):
            return own if own is not None else Resp(404, b"")
        if "/gg/ORIG" in path and re.search(r"=(s0-)?d-I$", path):
            i = 0
        elif "/hop" in path:
            i = int(path.rsplit("/hop", 1)[1])
        else:
            return Resp(200, DCOPY)
        if i == 0 and state["first"]:
            state["first"] = False
            return Resp(500, b"")
        if code_at is not None and i == code_at:
            return Resp(code, b"nope")
        if i >= h:
            return Resp(200, {"image": final, "html": HTML, "empty": b""}[end])
        host = evil_host if evil_at == i else hosts[i % len(hosts)]
        return Resp(200, f"\n https://{host}/hop{i + 1}?alr=yes\n".encode())
    return route


def payload_problem(pl, img, temporary=False):
    """The c8o8Fe payload; its trailing flags are [1, temporary, 1] (0 in the middle for a temporary
    chat gives error 1003, measured 2026-12-09)."""
    try:
        key = pl[0][9]
        ok = (pl[0][0][3][5] == img.raw[0][3][5] and pl[0][1] == [img.raw[1][0], 0] and pl[0][3] == img.raw[3]
              and pl[0][8] == img.raw[8] and pl[1] == [img.rid, img.rcid, img.cid, None, key]
              and isinstance(key, str) and re.fullmatch(r"[a-z0-9]{16}", key)
              and pl[2:] == [1, 1 if temporary else 0, 1])
    except (IndexError, TypeError):
        ok = False
    return None if ok else f"RPC payload malformed: {short(pl, 300)}"


def b07():
    def gen(rng, size):
        kind = rng.choice(["plain", "plain", "evil", "code"])
        h = rng.randint(0, 8)
        hosts = [rng.choice(GOOD_HOSTS) for _ in range(9)]
        c = {"kind": kind, "h": h, "hosts": hosts}
        if kind == "evil":
            c["h"] = h = rng.randint(1, 8)
            c["at"], c["host"] = rng.randrange(min(h, 5)), rng.choice(EVIL_HOSTS)
        if kind == "code":
            c["at"], c["code"] = rng.randint(0, min(h, 4)), rng.choice([302, 403, 404, 500, 503])
        return c

    async def check(case):
        h, kind = case["h"], case["kind"]
        w = World(route=chain_route(h, hosts=case["hosts"], evil_at=case.get("at") if kind == "evil" else None,
                                    evil_host=case.get("host"), code_at=case.get("at") if kind == "code" else None,
                                    code=case.get("code", 503)))
        c = Client(w)
        try:
            data, err = await gemweb.fetch_original(c, RawImg()), None
        except gemweb.DownloadError as e:
            data, err = None, str(e)
        gets = len(w.urls)
        if kind == "plain":
            if h <= 4 and (data != ORIG or gets != h + 1):
                return f"{h} hops: got {'the image' if data == ORIG else err} after {gets} GETs, expected the image after {h + 1}"
            if h >= 5 and (data is not None or gets != 5):
                return f"{h} hops: expected DownloadError after exactly 5 GETs, got {gets} GETs, data={data is not None}"
        elif kind == "evil":
            if data is not None:
                return f"accepted a chain through {case['host']}"
            if any(case["host"] in u for u in w.urls):
                return f"requested the non-Google host {case['host']}"
            if gets != case["at"] + 1:
                return f"{gets} GETs, expected {case['at'] + 1}"
        else:
            if data is not None or gets != case["at"] + 1:
                return f"HTTP {case['code']} at hop {case['at']}: data={data is not None}, {gets} GETs"
        return payload_problem(w.payloads[0], RawImg()) if len(w.payloads) == 1 else f"{len(w.payloads)} RPC calls"

    prop("B07", "fetch_original: image after exactly h+1 GETs for h <= 4 text hops, DownloadError after "
         "exactly 5 otherwise; a non-Google hop is never requested; a non-200 hop raises", gen, check, cases=400)


def b05():
    d = newdir("b05")

    def gen(rng, size):
        native = rng.random() < 0.8
        return {"size": "native" if native else rng.choice(["1k", "2k"]),
                "rpc": rng.choice(["link", "link", "link", "null", "nolist"]),
                "h": rng.choice([0, 1, 2, 2, 3, 4, 5, 6]),
                "end": rng.choice(["image", "image", "image", "html", "empty", "evil", "code"]),
                "listed": rng.choice(["match", "match", "match", "off", "zero", "none"]),
                "token": rng.random() < 0.9, "first_500": rng.random() < 0.15,
                "ids": [f"r_{rng.randint(0, 999)}", f"rc_{rng.randint(0, 999)}", f"c_{rng.randint(0, 999)}"],
                "info": [rng.randint(0, 99)], "evil": rng.choice(EVIL_HOSTS), "temporary": rng.random() < 0.5,
                "own": rng.choice(["image", "image", "404", "html", "short"])}

    async def check(case):
        h, end = case["h"], case["end"]
        if end == "evil":
            h = max(h, 1)       # the link to the foreign host is what hop h-1 (at most the 5th GET) answers
        n = {"match": len(ORIG), "off": len(ORIG) + 1, "zero": 0, "none": None}[case["listed"]]
        img = RawImg(n=n, token="$TOK" if case["token"] else "", ids=tuple(case["ids"]), info=case["info"],
                     image_id=f"img/{case['ids'][0]}", im_id=f"im_{case['ids'][2]}")
        own = {"image": Resp(200, ORIG), "404": Resp(404, b""), "html": Resp(200, HTML),
               "short": Resp(200, ORIG[:400])}[case.get("own", "404")]
        w = World(route=chain_route(h, end=end if end in ("image", "html", "empty") else "image",
                                    evil_at=min(h - 1, 4) if end == "evil" else None, evil_host=case["evil"],
                                    code_at=min(h, 4) if end == "code" else None, first_500=case["first_500"],
                                    own=own))
        w.images = lambda key, k, b: [img]
        if case["rpc"] != "link":
            w.orig_rpc = lambda pl: rpc_reply("c8o8Fe", None if case["rpc"] == "null" else [])
        c = Client(w)
        saved, failed, notes = await rq(c, ["orig"], d, size=case["size"], image_type=RawImg,
                                        temporary=case["temporary"])
        if len(saved) != 1 or failed:
            return f"job not saved: {failed}"
        data = Path(saved[0]).read_bytes()
        if any(case["evil"] in u for u in w.urls):
            return "requested a non-Google host"
        if case["size"] != "native":
            if w.payloads:
                return "the original RPC was sent for a resized copy"
            return None if data == DCOPY and not notes else f"1k/2k: wrong file or notes {notes}"
        for pl in w.payloads:
            bad = payload_problem(pl, img, case["temporary"])
            if bad:
                return bad
        listed_ok = case["listed"] in ("match", "none")
        own_ok = case.get("own") == "image" and listed_ok
        if own_ok and w.payloads:
            return "the =d-I original worked, yet the RPC was sent too"
        # the RPC chain is the fallback and is tried once (no retry: a 500 on its first hop ends it)
        want_orig = own_ok or (case["token"] and case["rpc"] == "link" and end == "image" and h <= 4 and listed_ok
                               and not case["first_500"])
        noted = [x for x in notes if "full-quality original unavailable" in x]
        if want_orig:
            return None if (data == ORIG and not notes) else f"expected the byte-exact original and no note, got notes {notes}"
        if data != DCOPY or len(noted) != 1:
            return f"expected the =d copy plus one note; original saved={data == ORIG}, notes={notes}"
        return None

    prop("B05", "native saves the byte-exact original iff =d-I on the image's own link gives it, or else the "
         "RPC gives a link and the chain ends in an image, and the size matches Google's listing; else the =d "
         "copy plus a note; 1k/2k never send the RPC; payload carries token, ids, one 16-char key and the "
         "temporary flag", gen, check, cases=300)

    def gen_noraw(rng, size):
        return {"aspect": rng.choice([None] + list(gemweb.RESOLUTIONS)), "temporary": rng.random() < 0.5}

    async def check_noraw(case):
        own_ok = case["temporary"]  # half the cases: =d-I answers, half: it is refused
        w = World(route=lambda u: (Resp(200, ORIG) if own_ok else Resp(404, b"")) if u.endswith("=d-I")
                  else Resp(200, DCOPY))
        saved, failed, notes = await rq(Client(w), ["noraw"], d, temporary=case["temporary"],
                                        image_tool={"aspect": None, "format": "image"})
        if len(saved) != 1:
            return f"not saved: {failed}"
        data = Path(saved[0]).read_bytes()
        if w.payloads:
            return "the RPC was sent for an image without a token entry"
        if own_ok:
            return None if data == ORIG and not notes else f"=d-I worked: expected the original, notes={notes}"
        if data != DCOPY or not any("original" in x for x in notes):
            return f"native image without a token entry and no =d-I saved as the =d copy with no note (notes={notes})"
        return None

    prop("B05", "STRICT native: an image without the raw token entry still gets the original through =d-I; "
         "when that is refused too it is saved as the =d copy WITH a note", gen_noraw, check_noraw, cases=20)


# ---------------------------------------------------------------- B06, B41: saved chat then deleted

def b06():
    d = newdir("b06")

    def gen(rng, size):
        gif = rng.random() < 0.25
        if gif:
            script = [rng.choice(["gif_ok", "gif_none", "timeout"]) for _ in range(rng.randint(1, 2))]
        else:
            script = [rng.choice(MIX) for _ in range(rng.randint(1, 2))]
        return {"temporary": rng.random() < 0.6, "size": "native" if gif else rng.choice(["native", "native", "2k", "1k"]),
                "gif": gif, "script": script, "delete_raises": rng.random() < 0.2}

    async def check(case):
        gif, size, temporary = case["gif"], case["size"], case["temporary"]
        script = [("reply", "Your GIF is ready!") if b.startswith("gif") else b for b in case["script"]]
        w = World({"m": script}, route=lambda u: Resp(200, HTML) if "BAD" in u else Resp(200, GIF if "/gif" in u else JPG))
        w.delete_raises = case["delete_raises"]

        def turns(key, cid, n):
            attempt = [c for _, c in w.cids].index(cid)
            return [] if case["script"][min(attempt, len(case["script"]) - 1)] == "gif_none" else \
                [[None, None, None, "https://lh3.googleusercontent.com/gg/gif1", None, None, None, None, None,
                  None, None, "image/gif"]]
        w.turns = turns
        c = Client(w)
        with patched(gemweb, "time", Clock(150)):
            saved, failed, notes = await rq(c, ["m"], d, temporary=temporary, size=size,
                                            image_tool={"aspect": None, "format": "gif" if gif else "image"})
        for call in w.sent:
            if call["temporary"] != temporary:
                return f"generate_content got temporary={call['temporary']}, asked {temporary}"
        returned = [cid for _, cid in w.cids]
        if w.deleted:
            return f"deleted {w.deleted}; new runs never delete (chats created: {returned})"
        if not gif:
            ok, ncalls = expected(case["script"])
            if len(saved) != (1 if ok else 0) or len(failed) != (0 if ok else 1) or w.calls["m"] != ncalls:
                return f"outcome changed: saved={len(saved)} failed={len(failed)} calls={w.calls['m']}"
        if any("could not remove" in x for x in notes) or any(gemweb.trash_path(c).exists() for c in returned):
            return f"a removal note or a delete-list marker for a new run: {notes}"
        return None

    prop("B06", "every run sends exactly the temporary flag it was asked for (native stills too: the "
         "original comes through =d-I), on every outcome; nothing is ever deleted or put on the delete list",
         gen, check, cases=300)

    def gen_q(rng, size):
        c = gen_queue(rng, size)
        c["temporary"] = rng.random() < 0.8
        return c

    async def check_q(case):
        scripts = {f"j{i}": s for i, s in enumerate(case["scripts"])}
        w = World(scripts)
        pool = make_pool(case["pool"], w)
        await rq(pool, list(scripts), d, case["parallel"], temporary=case["temporary"])
        if w.deleted:
            return f"deleted {sorted(w.deleted)}; new runs use temporary chats and delete nothing"
        raised = sum(1 for e in w.events if e[0] == "raise")
        total = sum(w.calls.values())
        if len(w.cids) != total - raised:
            return "bookkeeping mismatch in the fake"
        return None

    prop("B41", "queue: no deletion for any generation (temporary chats), refusals, failed downloads and "
         "raised generations included", gen_q, check_q, cases=120)


# ---------------------------------------------------------------- B08: hiccup replies

def b08():
    words = ["I", "can't", "create", "that", "image", "policy", "sorry", "person", "help", "else", "now",
             "time", "hard", "later", "wrong", "try"]
    phrases = ["hard time fulfilling", "Something went wrong", "TRY AGAIN LATER", "Hard Time Fulfilling",
               "something  went wrong", "hard time", "try again"]

    def gen_reply(rng, size):
        reply = " ".join(rng.choice(words) for _ in range(rng.randint(0, 2 * size)))
        if rng.random() < 0.45:
            reply = (reply + " " + rng.choice(phrases) + " " + rng.choice(words)).strip()
        return {"reply": reply}

    def check(case):
        want = "retry" if (not case["reply"] or HICCUP_RE.search(case["reply"])) else "fail"
        got = gemweb.classify(gemweb.NoImage(case["reply"]))
        return None if got[0] == want else f"classified {got[0]}, expected {want}"

    prop("B08", "classify(NoImage): retry iff the reply is empty or a generic hiccup phrase, else fail, "
         "never stop", gen_reply, check, cases=500)

    d = newdir("b08")

    async def check_q(case):
        w = World({"h": [("reply", case["reply"]), "ok"]})
        saved, failed, notes = await rq(Client(w), ["h"], d)
        retry = not case["reply"] or bool(HICCUP_RE.search(case["reply"]))
        if retry and (w.calls["h"] != 2 or len(saved) != 1 or failed):
            return f"hiccup then ok: {w.calls['h']} call(s), saved={len(saved)}"
        if not retry and (w.calls["h"] != 1 or saved or len(failed) != 1):
            return f"refusal: {w.calls['h']} call(s), saved={len(saved)}"
        return None

    prop("B08", "queue: hiccup then ok is exactly 2 generations and a saved file; a real refusal is "
         "exactly 1 generation", gen_reply, check_q, cases=100)


# ---------------------------------------------------------------- B09, B26, B27: files

MAGIC = {".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff", ".gif": b"GIF8", ".webp": None, ".bin": b""}


def blob(rng, ext, n=None):
    body = rng.randbytes(rng.randint(0, 300) if n is None else n)
    if ext == ".webp":
        return b"RIFF" + rng.randbytes(4) + b"WEBP" + body
    if ext == ".bin":
        while gemweb.sniff(body):
            body = b"\x00" + body
        return body
    return MAGIC[ext] + body


def b09():
    def gen(rng, size):
        return {"saves": [[rng.choice(["same", "same", "same-1", "a_b", "x", "same-1-1", "x-2"]),
                           rng.choice(list(MAGIC)), rng.randint(0, 10 ** 6)] for _ in range(rng.randint(1, 4 * size))]}

    def check(case):
        d, made = newdir("store"), {}
        for stem, ext, sd in case["saves"]:
            data = blob(random.Random(sd), ext)
            p = gemweb.store(d, stem, data)
            if p in made:
                return f"name {p.name} handed out twice"
            if p.parent != d or p.read_bytes() != data:
                return f"{p.name}: bytes differ from what was saved"
            made[p] = data
        for p, data in made.items():
            if p.read_bytes() != data:
                return f"{p.name} was changed by a later save"
        if {p.name for p in d.iterdir()} != {p.name for p in made}:
            return f"folder holds other files: {sorted(p.name for p in d.iterdir())}"
        return None

    prop("B09", "store: every save gets its own name, earlier files keep their bytes, nothing else is "
         "left in the folder", gen, check, cases=200)

    def gen_ext(rng, size):
        return {"stem": rng.choice(["a", "photo.png", "x.gif", "name.jpg.webp"]), "ext": rng.choice(list(MAGIC)),
                "seed": rng.randint(0, 10 ** 6)}

    def check_ext(case):
        data = blob(random.Random(case["seed"]), case["ext"])
        p = gemweb.store(newdir("ext"), case["stem"], data)
        return None if p.suffix == case["ext"] and p.name.startswith(case["stem"]) else f"saved as {p.name}"

    prop("B26", "store: extension comes from the magic bytes (.png .jpg .gif .webp, else .bin), never "
         "from the name", gen_ext, check_ext, cases=300)

    dq = newdir("b26q")

    def gen_q(rng, size):
        return {"prompt": rng.choice(["logo.png", "a photo.gif of x", "render.webp", "plain"]),
                "kind": rng.choice([".png", ".jpg", ".webp"]),
                "url": rng.choice(["https://lh3.googleusercontent.com/gg/pic.png", "https://lh3.googleusercontent.com/gg/pic.gif=s512"])}

    async def check_q(case):
        body = blob(random.Random(1), case["kind"], n=900)
        w = World(route=lambda u: Resp(200, body))
        w.images = lambda key, k, b: [Img(case["url"])]
        saved, failed, notes = await rq(Client(w), [case["prompt"]], dq)
        if len(saved) != 1:
            return f"not saved: {failed}"
        return None if Path(saved[0]).suffix == case["kind"] else f"saved as {Path(saved[0]).name}"

    prop("B26", "queue: the saved file's extension follows the downloaded bytes, not the prompt or the "
         "link", gen_q, check_q, cases=60)

    def threads_check():
        for rnd in range(8):
            d, got, errs = newdir("thr"), [], []

            def work(tag):
                try:
                    for i in range(5):
                        data = JPG + f"{tag}-{i}".encode()
                        got.append((gemweb.store(d, "same", data), data))
                except Exception as e:
                    errs.append(repr(e))
            ts = [threading.Thread(target=work, args=(t,)) for t in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(30)
            if errs or len({p for p, _ in got}) != 20 or any(p.read_bytes() != data for p, data in got):
                return f"round {rnd}: {len({p for p, _ in got})} distinct of 20, errors {errs[:2]}"
        return None

    single("B09", "store: 4 threads saving the same stem at once never share a name", threads_check, 160, "saves")


def b27():
    def gen(rng, size):
        return gen_queue(rng, size, max_jobs=6)

    async def check(case):
        d = newdir("b27")
        scripts = {f"j{i}": s for i, s in enumerate(case["scripts"])}
        w = World(scripts)
        saved, failed, notes = await rq(make_pool(case["pool"], w), list(scripts), d, case["parallel"])
        on_disk = {p.name: p.stat().st_size for p in d.iterdir()}
        if set(on_disk) != {Path(p).name for p in saved}:
            return f"folder {sorted(on_disk)} differs from the saved list {sorted(Path(p).name for p in saved)}"
        if any(sz == 0 for sz in on_disk.values()):
            return "zero-byte file in the output folder"
        for i in range(1, len(scripts) + 1):
            if any(f[0] == i for f in failed) and job_files(list(on_disk), i):
                return f"failed job {i} left a file behind"
        return None

    prop("B27", "a job that fails (refusal, bad download, retries used up) leaves no file: the output "
         "folder holds exactly the saved files, none empty", gen, check, cases=150)

    real_aw = gemweb.atomic_write

    def gen_w(rng, size):
        n = rng.randint(1, 3)
        return {"images": n, "bad": rng.randint(1, n), "others": rng.randint(0, 2), "always": rng.random() < 0.7,
                "sidecar": False}

    def gen_w1(rng, size):
        c = gen_w(rng, size)
        c["images"] = c["bad"] = 1
        return c

    def gen_w2(rng, size):
        c = gen_w(rng, size)
        if rng.random() < 0.35:
            c["sidecar"] = True
        else:
            c["images"] = rng.randint(2, 3)
            c["bad"] = rng.randint(2, c["images"])
        return c

    async def check_w(case):
        d = newdir("b27w")
        jobs = ["victim"] + [f"other{i}" for i in range(case["others"])]
        w = World()
        w.images = lambda key, k, b: [Img(f"https://lh3.googleusercontent.com/gg/{key}a{k}n{m}")
                                      for m in range(case["images"] if key == "victim" else 1)]
        w.turns = lambda key, cid, n: [[None, ["x", None, "what Nano Banana got, AI generated"]]]
        hits = {"n": 0}

        def flaky_write(path, data):
            name = Path(path).name
            target = name.endswith(".prompt.txt") if case["sidecar"] else bool(re.search(rf"_j1_{case['bad']}(-\d+)?\.", name)) \
                and not name.endswith(".prompt.txt")
            if "victim" in name and target and (case["always"] or hits["n"] == 0):
                hits["n"] += 1
                raise OSError(28, "No space left on device")
            return real_aw(path, data)
        with patched(gemweb, "atomic_write", flaky_write):
            saved, failed, notes = await rq(Client(w), jobs, d, temporary=False, verify=case["sidecar"])
        on_disk = sorted(p.name for p in d.iterdir())
        if not hits["n"]:
            return "the write error was never injected"
        victim_failed = any(f[0] == 1 for f in failed)
        victim_saved = job_files(saved, 1)
        if victim_failed and victim_saved:
            return "job 1 is both saved and failed"
        extra = sorted(set(on_disk) - {Path(p).name for p in saved} - {Path(p).name + ".prompt.txt" for p in saved})
        if extra:
            return (f"job 1 {'failed' if victim_failed else 'saved'} after {w.calls['victim']} generation(s), "
                    f"but files it does not report stay on disk: {extra}")
        return None

    prop("B27", "a write error on a single-image job leaves no placeholder or partial file", gen_w1, check_w, cases=60)
    prop("B27", "STRICT a write error on a later image or on the prompt sidecar leaves no unreported "
         "file of that job behind", gen_w2, check_w, cases=60)


# ---------------------------------------------------------------- B10, B36, B25: downloads

def body_of(kind, n, rng):
    if kind == "html":
        return (HTML * 20)[:n]
    if kind == "random":
        return blob(rng, ".bin", n)
    head = {"jpeg": b"\xff\xd8\xff\xe0", "png": b"\x89PNG\r\n\x1a\n", "gif": b"GIF89a",
            "webp": b"RIFF\x00\x00\x00\x00WEBP"}[kind]
    return (head + bytes(n))[:n]


def b10():
    def gen(rng, size):
        return {"code": rng.choice([200, 200, 200, 200, 302, 403, 404, 500]),
                "kind": rng.choice(["jpeg", "png", "gif", "webp", "html", "random", "raise"]),
                "len": rng.choice([0, 1, 3, 12, 400, 499, 500, 501, 502, 900, rng.randint(0, 1500)]),
                "want_gif": rng.random() < 0.3, "seed": rng.randint(0, 10 ** 6),
                "suffixes": rng.choice([["=d"], ["=d", "=s0", "=s2048-rj"], ["=d", ""], ["=s1024-rj"]])}

    async def check(case):
        body = None if case["kind"] == "raise" else body_of(case["kind"], case["len"], random.Random(case["seed"]))
        w = World(route=lambda u: ConnectionResetError("reset") if body is None else Resp(case["code"], body))
        c = Client(w)
        kind = gemweb.sniff(body) if body is not None else None
        should = (body is not None and case["code"] == 200 and kind is not None
                  and (kind == ".gif") == case["want_gif"] and len(body) > 500)
        try:
            data, suf = await gemweb.download(c, "https://lh3.googleusercontent.com/gg/abc=s1024-rj",
                                              case["suffixes"], want_gif=case["want_gif"])
        except gemweb.DownloadError as e:
            if should:
                return f"a good image was rejected: {e}"
            want = gemweb.DL_ATTEMPTS * len(case["suffixes"])
            if len(w.urls) != want:
                return f"{len(w.urls)} GETs before giving up, expected {want}"
            return None if gemweb.classify(e)[0] == "fail" else "DownloadError is not classified as fail"
        if not should:
            return f"accepted HTTP {case['code']} {kind} {len(body)} bytes (want_gif={case['want_gif']})"
        if data != body or suf != case["suffixes"][0] or len(w.urls) != 1:
            return "wrong bytes, suffix or GET count on the accepting path"
        return None

    prop("B10", "download returns the body iff HTTP 200, image magic bytes, the wanted kind and more "
         "than 500 bytes; else DownloadError after exactly DL_ATTEMPTS x suffixes GETs", gen, check, cases=500)

    def gen_q(rng, size):
        return {"code": rng.choice([200, 200, 403, 404, 500]), "kind": rng.choice(["html", "random", "gif", "jpeg"]),
                "len": rng.choice([0, 300, 500, 2000]), "seed": rng.randint(0, 10 ** 6),
                "size": rng.choice(list(gemweb.SIZES))}

    async def check_q(case):
        body = body_of(case["kind"], case["len"], random.Random(case["seed"]))
        good = case["code"] == 200 and gemweb.sniff(body) in (".jpg", ".png", ".webp") and len(body) > 500
        d = newdir("b10")
        w = World(route=lambda u: Resp(case["code"], body))
        saved, failed, notes = await rq(Client(w), ["dl"], d, size=case["size"])
        files = list(d.iterdir())
        if good:
            return None if len(saved) == 1 and len(files) == 1 else "a good download was not saved"
        if saved or files:
            return f"a bad download was saved: {[p.name for p in files]}"
        if len(failed) != 1 or w.calls["dl"] != 1:
            return f"{w.calls['dl']} generation call(s) for a failed download, expected 1"
        return None

    prop("B10", "queue: an error page or wrong-type body is never saved; the job fails with exactly "
         "one generation and no file", gen_q, check_q, cases=150)


def b36():
    def gen(rng, size):
        return {"len": rng.choice([499, 500, 501, 502, rng.randint(12, 1200)]), "kind": rng.choice(["jpeg", "png", "webp"])}

    async def check(case):
        body = body_of(case["kind"], case["len"], None)
        w = World(route=lambda u: Resp(200, body))
        del SLEEPS[:]
        try:
            await gemweb.download(Client(w), "https://lh3.googleusercontent.com/gg/abc", ["=d"])
            accepted = True
        except gemweb.DownloadError:
            accepted = False
        if accepted != (case["len"] > 500):
            return f"{case['len']} bytes: accepted={accepted}"
        if accepted:
            return None if not SLEEPS else f"slept {SLEEPS} on the accepting path"
        if len(SLEEPS) != gemweb.DL_ATTEMPTS - 1:
            return f"{len(SLEEPS)} backoff sleeps, expected {gemweb.DL_ATTEMPTS - 1} (none after the last try)"
        for a, s in enumerate(SLEEPS):
            if not (min(8, 2 ** a) <= s < min(8, 2 ** a) + 1):
                return f"backoff {a} was {s:.2f}s, expected {min(8, 2 ** a)} to {min(8, 2 ** a) + 1}"
        return None

    prop("B36", "download size threshold: a valid image is accepted iff longer than 500 bytes; a "
         "rejected one costs DL_ATTEMPTS - 1 backoffs (between tries only) of min(8, 2^n) s plus under 1 s each",
         gen, check, cases=200)


def b25():
    d = newdir("b25")
    chain = ["=d", "=s0", "=s2048-rj"]

    def gen(rng, size):
        stem = "".join(rng.choice("abcXYZ019_-") for _ in range(rng.randint(3, 6 * size)))
        return {"stem": stem, "old": rng.choice(["", "=s1024-rj", "=d", "=s0", "=w400-h300", "=s2048-rj"]),
                "size": rng.choice(list(gemweb.SIZES)), "works": [s for s in chain if rng.random() < 0.5],
                "resized_ok": rng.random() < 0.8}

    async def check(case):
        base = "https://lh3.googleusercontent.com/gg/" + case["stem"]
        size = case["size"]
        sufs = chain if size == "native" else [gemweb.SIZES[size]]
        works = case["works"] if size == "native" else (sufs if case["resized_ok"] else [])
        bodies = {s: jpeg(100 + i, 100, fill=i + 1) for i, s in enumerate(["=d", "=s0", "=s2048-rj", "=s1024-rj"])}
        seen = []

        def route(u):
            if size == "native" and u == base + gemweb.ORIGINAL_SUFFIX:
                return Resp(404, b"")  # the =d-I original is refused here: the =d chain is under test
            if not u.startswith(base) or u[len(base):] not in bodies:
                seen.append(u)
                return Resp(404, b"")
            return Resp(200, bodies[u[len(base):]]) if u[len(base):] in works else Resp(404, b"")
        w = World(route=route)
        w.images = lambda key, k, b: [Img(base + case["old"])]
        saved, failed, notes = await rq(Client(w), ["sfx"], d, size=size, temporary=False)
        if seen:
            return f"asked for something other than link + suffix: {seen[:2]}"
        got = [u[len(base):] for u in w.urls]
        if size == "native":
            if got[:1] != [gemweb.ORIGINAL_SUFFIX] or gemweb.ORIGINAL_SUFFIX in got[1:]:
                return f"native must ask the bare link + =d-I once, first: {got[:3]}"
            got = got[1:]
        if got[0] != gemweb.SIZES[size]:
            return f"first request used {got[0]!r}, expected {gemweb.SIZES[size]!r}"
        if works:
            first = next(s for s in sufs if s in works)
            want = sufs[:sufs.index(first) + 1]
            if got != want:
                return f"requested {got}, expected {want}"
            if len(saved) != 1 or Path(saved[0]).read_bytes() != bodies[first]:
                return f"did not save the {first} copy"
            want_notes = 1 if (size == "native" and first == "=s2048-rj") else 0
            if sum("2048px copy" in x for x in notes) != want_notes or any("expected" in x for x in notes):
                return f"notes {notes}, expected {want_notes} note about the 2048px copy and no size note"
        else:
            if got != sufs * gemweb.DL_ATTEMPTS or saved or len(failed) != 1:
                return f"dead link: requested {got}, saved={len(saved)}"
        return None

    prop("B25", "download asks for the bare link plus the size suffix (never a doubled suffix); 1k/2k "
         "try nothing else; native asks =d-I once, then tries =d, =s0, =s2048-rj in that order and notes "
         "the 2048px copy once",
         gen, check, cases=300)


# ---------------------------------------------------------------- B11, B37: hung streams and sleeps

def b11():
    d = newdir("b11")
    T = 0.06

    def gen(rng, size):
        n = rng.randint(2, 6)
        scripts = [["ok"] for _ in range(n)]
        for i in rng.sample(range(n), rng.randint(1, min(3, n - 1))):
            scripts[i] = rng.choice([["hang"], ["hang", "ok"], ["hang", "hang", "ok"], ["timeout", "hang"]])
        return {"scripts": scripts, "pool": rng.randint(1, 4), "parallel": rng.randint(1, 4)}

    async def check(case):
        scripts = {f"j{i}": s for i, s in enumerate(case["scripts"])}
        jobs, w = list(scripts), World(scripts)
        pool = make_pool(case["pool"], w)
        hung = 0
        for s in case["scripts"]:
            for a in range(1, gemweb.GEN_ATTEMPTS + 1):
                b = s[min(a, len(s)) - 1]
                if b == "ok":
                    break
                hung += b == "hang"
        t0 = time.monotonic()
        with patched(gemweb, "JOB_TIMEOUT", T):
            saved, failed, notes = await rq(pool, jobs, d, case["parallel"])
        took = time.monotonic() - t0
        if took > hung * T + 3:
            return f"took {took:.2f}s for {hung} hung attempt(s) at {T}s each"
        if took < T * 0.8:
            return f"finished in {took:.3f}s: the fake never really hung"
        if sum(c.closed for c in pool.clients) != hung:
            return f"{sum(c.closed for c in pool.clients)} client close(s) for {hung} timed-out attempt(s)"
        if w.ran_closed:
            return "a generation ran on a closed client"
        for i, pr in enumerate(jobs, 1):
            s = case["scripts"][i - 1]
            final = [s[min(a, len(s)) - 1] for a in range(1, gemweb.GEN_ATTEMPTS + 1)]
            ok = "ok" in final
            fl = [f for f in failed if f[0] == i]
            if ok != (len(job_files(saved, i)) == 1) or ok == bool(fl):
                return f"job {i} {s}: saved={len(job_files(saved, i))} failed={len(fl)}"
            if not ok and "timed out" not in fl[0][2]:
                return f"job {i} failed without saying it timed out: {fl[0][2]}"
        return None if not gemweb.busy_slots() else "an account slot leaked"

    prop("B11", "hung streams: the queue returns within GEN_ATTEMPTS x JOB_TIMEOUT per hung job, closes "
         "the client once per timeout, fails that job as timed out and still completes the others",
         gen, check, cases=25)


def b37():
    def ast_check():
        tree = ast.parse(GEMWEB_PY.read_text(encoding="utf-8"))
        bad = []

        def walk(node, in_async):
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, ast.AsyncFunctionDef):
                    walk(ch, True)
                elif isinstance(ch, (ast.FunctionDef, ast.Lambda)):
                    walk(ch, False)
                else:
                    if in_async and isinstance(ch, ast.Call) and isinstance(ch.func, ast.Attribute) \
                            and ch.func.attr == "sleep" and isinstance(ch.func.value, ast.Name) and ch.func.value.id == "time":
                        bad.append(ch.lineno)
                    walk(ch, in_async)
        walk(tree, False)
        n = sum(isinstance(x, ast.AsyncFunctionDef) for x in ast.walk(tree))
        if REAL_SLEEP is fast_sleep or REAL_SLEEP.__module__ != "asyncio.tasks":
            return "the fakes' sleep reference was not captured before patching"
        return f"time.sleep called directly inside async code at lines {bad}" if bad else (None if n > 10 else "no async code found")

    single("B37", "no async function in gemweb.py calls time.sleep directly; the fakes sleep through a "
           "reference captured before patching", ast_check)

    d = newdir("b37")

    def gen(rng, size):
        return gen_queue(rng, size, behaviours=["ok", "timeout", "net", "hiccup", "empty", "dlfail"])

    async def check(case):
        scripts = {f"j{i}": s for i, s in enumerate(case["scripts"])}
        w, blocked = World(scripts), []
        del SLEEPS[:]
        t0 = time.monotonic()
        def blocking_sleep(t):
            if sys._getframe(1).f_code.co_name == "atomic_write":
                return REAL_TSLEEP(t)   # Windows: a virus scanner may hold a new file for a moment
            blocked.append(t)
        with patched(time, "sleep", blocking_sleep):
            await rq(make_pool(case["pool"], w), list(scripts), d, case["parallel"])
        took = time.monotonic() - t0
        retries = sum(expected(s)[1] - 1 for s in case["scripts"])
        if blocked:
            return f"time.sleep was called {len(blocked)} time(s) inside the queue: it blocks the event loop"
        if sum(1 for s in SLEEPS if s >= 8) < retries:
            return f"{retries} retries but only {sum(1 for s in SLEEPS if s >= 8)} backoff sleeps went through asyncio.sleep"
        if took > 5:
            return f"took {took:.1f}s although every asyncio.sleep was patched (asked for {sum(SLEEPS):.0f}s)"
        return None

    prop("B37", "every wait in the queue goes through asyncio.sleep: with it patched, retries and dead "
         "downloads cost no real time and time.sleep is never called", gen, check, cases=60)


# ---------------------------------------------------------------- B12, B13, B35: sizes and GIFs

class Tripwire:
    """Stands in for gemweb.Pool: any attempt to connect is recorded and refused."""
    hits = 0

    def __init__(s, *a, **k):
        Tripwire.hits += 1

    async def start(s, eager=False):
        raise RuntimeError("tripwire: tried to connect")


async def validation(**kw):
    """What generate_jobs does with these arguments before it would connect:
    ('refused', message) or ('connects', None)."""
    Tripwire.hits = 0
    gemweb.COOKIES.unlink(missing_ok=True)
    with patched(gemweb, "Pool", Tripwire):
        try:
            await gemweb.generate_jobs(["x"], OUT / "never", **kw)
        except ValueError as e:
            return ("refused", str(e)) if not Tripwire.hits else ("connected first", str(e))
        except gemweb.QueueStop:
            return ("connects", None) if Tripwire.hits == 1 else ("odd", None)
        return ("odd", None)


def b12():
    def gen(rng, size):
        r = rng.random()
        if r < 0.25:
            s = rng.choice(["4k", "4K"])
        elif r < 0.45:
            s = rng.choice(["native", "NATIVE", "Native", "2k", "2K", "1k", "1K"])
        else:
            s = "".join(rng.choice("0123456789kKxX nativeNATIVE-=") for _ in range(rng.randint(1, 2 + size)))
        return {"size": s}

    async def check(case):
        s = case["size"]
        got, msg = await validation(size=s)
        if (OUT / "never").exists():
            return "an output folder was created"
        if s.lower() == "4k":
            return None if got == "refused" and "no 4K" in msg and "Gemini API" in msg else f"4k: {got} {msg}"
        if s.lower() in gemweb.SIZES:
            return None if got == "connects" else f"valid size: {got} {msg}"
        return None if got == "refused" and "size must be one of" in msg else f"unknown size: {got} {msg}"

    prop("B12", "generate_jobs: 4k in any case is refused with the Gemini API pointer, any size outside "
         "native/2k/1k is refused, both before any connection or cookie read", gen, check, cases=300)

    def cli_check():
        enum = gemweb.TOOLS[0]["inputSchema"]["properties"]["size"]["enum"]
        if sorted(enum) != sorted(gemweb.SIZES):
            return f"MCP size enum is {enum}"
        for s in ("4k", "4K"):
            err = io.StringIO()
            Tripwire.hits = 0
            with patched(gemweb, "Pool", Tripwire), contextlib.redirect_stderr(err):
                try:
                    asyncio.run(gemweb.gen(["a prompt", "-s", s, "-o", str(OUT / "never")]))
                    return "gen did not exit"
                except SystemExit as e:
                    if e.code != 2 or "no 4K" not in err.getvalue() or Tripwire.hits:
                        return f"-s {s}: exit {e.code}, connected={Tripwire.hits}, message {err.getvalue()[-200:]!r}"
        return None

    single("B12", "CLI: -s 4k exits with the 'no 4K' message before connecting; the MCP size enum has no 4k",
           cli_check, 2, "checks")


def gif_entry(url, mime="image/gif"):
    return [None, None, None, url, None, None, None, None, None, None, None, mime]


def b13():
    def gen_tree(rng, size):
        urls = []

        def tree(depth):
            node = [rng.choice([None, 1, "s", "image/gif", [None, "x"]]) for _ in range(rng.randint(0, 4))]
            for _ in range(rng.randint(0, 3) if depth else 0):
                node.insert(rng.randint(0, len(node)), tree(depth - 1))
            r = rng.random()
            if r < 0.35:
                u = f"https://lh3.googleusercontent.com/gg/gif{len(urls)}"
                urls.append(u)
                node.insert(rng.randint(0, len(node)), gif_entry(u))
            elif r < 0.6:   # near misses that must not count
                node.insert(rng.randint(0, len(node)), rng.choice([
                    gif_entry("https://lh3.googleusercontent.com/gg/png", "image/png"),
                    gif_entry("http://lh3.googleusercontent.com/gg/plain-http"),
                    gif_entry(None), gif_entry(17), gif_entry("https://x/short")[:11],
                    [None] * 11 + ["image/gif"]]))
            return node
        t = tree(min(size, 4))
        while len(t) > 11:      # keep the root itself from looking like an entry
            t = [t]
        return {"tree": t, "urls": urls}

    def check_tree(case):
        got = list(gemweb._gif_urls(case["tree"]))
        return None if sorted(got) == sorted(case["urls"]) else f"found {got}, planted {case['urls']}"

    prop("B13", "_gif_urls yields exactly the image/gif entries with an https link, at any depth", gen_tree,
         check_tree, cases=300)

    d = newdir("b13")

    def gen_job(rng, size):
        polls = [rng.choice(["raise", "none"]) for _ in range(rng.randint(0, 2 + size))]
        return {"polls": polls, "end": rng.choice(["links", "links", "links", "never"]),
                "links": rng.randint(1, 3), "body": rng.choice(["gif", "gif", "jpeg", "html"])}

    async def check_job(case):
        w = World({"g": [("reply", "Your GIF is ready!")]},
                  route=lambda u: Resp(200, {"gif": GIF, "jpeg": JPG, "html": HTML}[case["body"]]))
        links = [f"https://lh3.googleusercontent.com/gg/gifjob{i}" for i in range(case["links"])]

        def turns(key, cid, n):
            if n <= len(case["polls"]):
                if case["polls"][n - 1] == "raise":
                    raise ConnectionResetError("poll failed")
                return []
            return [[gif_entry(u) for u in links]] if case["end"] == "links" else []
        w.turns = turns
        clock = Clock(100) if case["end"] == "never" else time
        with patched(gemweb, "time", clock):
            saved, failed, notes = await rq(Client(w), ["g"], d, temporary=False,
                                            image_tool={"aspect": None, "format": "gif"})
        if any("no image generated" in f[2] for f in failed):
            return "a GIF job with a text reply was treated as 'no image'"
        if w.calls["g"] != 1:
            return f"{w.calls['g']} generations"
        if case["end"] == "never":
            return None if not saved and len(failed) == 1 and "did not deliver the GIF in time" in failed[0][2] \
                else f"no link ever: saved={len(saved)} failed={failed}"
        polls = sum(w.polls.values())
        if polls != len(case["polls"]) + 1:
            return f"{polls} polls, the link was there on poll {len(case['polls']) + 1}"
        if case["body"] == "gif":
            return None if len(saved) == case["links"] and all(p.endswith(".gif") for p in saved) and not failed \
                else f"saved {saved}, expected {case['links']} .gif file(s)"
        return None if not saved and len(failed) == 1 else "a body that is not a GIF was saved for a GIF job"

    prop("B13", "GIF job: a text-only reply is never 'no image'; it polls, saves one .gif per link, "
         "rejects non-GIF bodies and fails with the 'in time' message when no link appears", gen_job,
         check_job, cases=120)

    def gen_seq(rng, size):
        return {"polls": [rng.choice(["raise", "none"]) for _ in range(rng.randint(0, 3 + size))], "end": "links",
                "links": 1, "body": "gif"}

    prop("B35", "GIF polling: failed and empty polls are survived; the job is saved and the number of "
         "polls equals the position of the first poll that has the link", gen_seq, check_job, cases=120)

    def gen_bad(rng, size):
        kw = {"gif": True}
        if rng.random() < 0.5:
            kw["size"] = rng.choice(["1k", "2k", "1K", "2K"])
        else:
            kw["resolution"] = rng.choice(sorted(gemweb.resolution_options()))
            if rng.random() < 0.3:
                kw["size"] = rng.choice(["1k", "2k"])
        return kw

    async def check_bad(case):
        got, msg = await validation(**case)
        return None if got == "refused" else f"{got} {msg}"

    prop("B13", "generate_jobs(gif=True) with a size other than native or any resolution is refused "
         "before connecting", gen_bad, check_bad, cases=100)


# ---------------------------------------------------------------- B14: size check

def b14():
    def gen_dims(rng, size):
        return {"w": rng.randint(1, 65535), "h": rng.randint(1, 65535), "kind": rng.choice(["jpeg", "png"]),
                "junk": [rng.choice(["ffd8ff", "89504e470d0a1a0a", ""]), rng.randint(0, 80), rng.randint(0, 10 ** 6)]}

    def check_dims(case):
        w, h = case["w"], case["h"]
        got = gemweb.image_dims((jpeg if case["kind"] == "jpeg" else png)(w, h, pad=20))
        if got is None or tuple(got) != (w, h):
            return f"read {got}"
        head, n, sd = case["junk"]
        try:
            gemweb.image_dims(bytes.fromhex(head) + random.Random(sd).randbytes(n))
        except Exception as e:
            return f"raised {type(e).__name__} on junk bytes"
        return None

    prop("B14", "image_dims reads back any JPEG or PNG header size and never raises on junk", gen_dims,
         check_dims, cases=500)

    d = newdir("b14")
    table = sorted({wh for row in gemweb.RESOLUTIONS.values() for wh in row.values()})

    def gen_note(sizes):
        def gen(rng, size):
            aspect = rng.choice(list(gemweb.RESOLUTIONS))
            sz = rng.choice(sizes)
            wh = rng.choice([gemweb.RESOLUTIONS[aspect][sz]] * 2 + [rng.choice(table), (rng.randint(1, 4000), rng.randint(1, 4000))])
            return {"aspect": aspect, "size": sz, "wh": list(wh), "kind": rng.choice(["jpeg", "png"])}
        return gen

    async def check_note(case):
        w_, h_ = case["wh"]
        body = (jpeg if case["kind"] == "jpeg" else png)(w_, h_)
        w = World(route=lambda u: Resp(200, body))
        saved, failed, notes = await rq(Client(w), ["dims"], d, size=case["size"], temporary=False,
                                        image_tool={"aspect": case["aspect"], "format": "image"})
        if len(saved) != 1:
            return f"not saved: {failed}"
        want = gemweb.RESOLUTIONS[case["aspect"]][case["size"]]
        text = f"got {w_}x{h_}, expected {want[0]}x{want[1]}"
        about_size = [x for x in notes if "expected" in x]
        warned = [x for x in about_size if text in x]
        if (len(warned) == 1) != ((w_, h_) != tuple(want)) or len(about_size) != len(warned):
            return f"returned {w_}x{h_}, table says {want[0]}x{want[1]}, notes: {notes}"
        return None

    prop("B14", "native and 1k: a note 'got WxH, expected ...' iff the saved size differs from the "
         "table; saved either way", gen_note(["native", "1k"]), check_note, cases=200)
    prop("B14", "STRICT 2k: a note 'got WxH, expected ...' iff the saved size differs from the table",
         gen_note(["2k"]), check_note, cases=100)


# ---------------------------------------------------------------- B15, B33: MCP server

class RecService(gemweb.Service):
    made = []

    def __init__(s):
        super().__init__()
        RecService.made.append(s)


def dispose(svc):
    """After Service.shutdown(): end the leftover reaper task and close the loop."""
    svc.thread.join(10)
    if svc.loop.is_running() or svc.loop.is_closed():
        return
    tasks = asyncio.all_tasks(svc.loop)
    for t in tasks:
        t.cancel()
    if tasks:
        svc.loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
    svc.loop.close()


def wait_until(cond, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        REAL_TSLEEP(0.005)
    return cond()


def b15():
    def gen(rng, size):
        n = rng.randint(1, min(5, 1 + size))
        ops = []
        for _ in range(rng.randint(2, 4 + 2 * size)):
            ops.append(rng.choice(["ping", "ping", "ping", "list", "res", "unknown", "junk", "notif", "badtool",
                                   "batch", "cancel_unknown", "blank"]))
        return {"calls": n, "cancel": sorted(rng.sample(range(n), rng.randint(0, n - 1))), "ops": ops,
                "close_early": rng.random() < 0.3}

    def check(case):
        n = case["calls"]
        st = {"running": 0, "peak": 0, "cancelled": 0}
        release = threading.Event()

        class FakePool:
            def __init__(s, size=4):
                s.clients, s.started_psid, s.last_used = [], "A", time.monotonic()

            async def start(s, eager=False):
                return s

            async def close(s):
                pass

        async def fake_jobs(jobs, out, *a, **k):
            st["running"] += 1
            st["peak"] = max(st["peak"], st["running"])
            try:
                print("NOISE printed by a library while the job runs")
                while not release.is_set():
                    await REAL_SLEEP(0.005)
                return [str(Path(out) / "x.jpg")], [], []
            except asyncio.CancelledError:
                st["cancelled"] += 1
                raise
            finally:
                st["running"] -= 1

        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        fake_in = io.TextIOWrapper(os.fdopen(in_r, "rb"), encoding="utf-8")
        fake_out = io.TextIOWrapper(os.fdopen(out_w, "wb"), encoding="utf-8")
        writer = os.fdopen(in_w, "w", encoding="utf-8", newline="\n")
        reader = os.fdopen(out_r, "r", encoding="utf-8", newline="\n")
        err = io.StringIO()
        lines, rc = [], {}

        def pump():
            for line in reader:
                lines.append(line)

        def replies():
            out = []
            for line in list(lines):
                try:
                    out.append(json.loads(line))
                except ValueError:
                    out.append(None)
            return out

        def ids():
            return [m.get("id") for m in replies() if isinstance(m, dict)]

        def send(obj):
            writer.write((obj if isinstance(obj, str) else json.dumps(obj)) + "\n")
            writer.flush()

        saved_std = sys.stdin, sys.stdout, sys.stderr
        RecService.made = []
        why = None
        tp = threading.Thread(target=pump, daemon=True)
        ts = threading.Thread(target=lambda: rc.setdefault("rc", gemweb.mcp_serve()), daemon=True)
        try:
            with patched(gemweb, "Pool", FakePool), patched(gemweb, "generate_jobs", fake_jobs), \
                    patched(gemweb, "Service", RecService), patched(gemweb, "log", REAL_LOG):
                sys.stdin, sys.stdout, sys.stderr = fake_in, fake_out, err
                tp.start()
                ts.start()
                send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                call_ids = [1000 + i for i in range(n)]
                for cid in call_ids:
                    send({"jsonrpc": "2.0", "id": cid, "method": "tools/call", "params": {
                        "name": "generate_image", "arguments": {"prompts": [f"p{cid}"], "output": str(OUT / "mcp")}}})
                if not wait_until(lambda: st["running"] == n):
                    why = f"only {st['running']} of {n} calls running at the same time"
                want_ids, parse_errors, results = [1], 0, {}
                if not why:
                    for j, op in enumerate(case["ops"]):
                        mid = 2000 + j
                        if op == "ping":
                            send({"jsonrpc": "2.0", "id": mid, "method": "ping"})
                            results[mid] = "ping"
                        elif op == "list":
                            send({"jsonrpc": "2.0", "id": mid, "method": "tools/list"})
                            results[mid] = "list"
                        elif op == "res":
                            send({"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": {"name": "list_resolutions"}})
                            results[mid] = "res"
                        elif op == "unknown":
                            send({"jsonrpc": "2.0", "id": mid, "method": "no/such"})
                            results[mid] = "unknown"
                        elif op == "badtool":
                            send({"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": {"name": "nope"}})
                            results[mid] = "badtool"
                        elif op == "junk":
                            send("this is {not json")
                            parse_errors += 1
                        elif op == "notif":
                            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                        elif op == "cancel_unknown":
                            send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 777}})
                        elif op == "blank":
                            send("")
                        elif op == "batch":
                            send(json.dumps([{"jsonrpc": "2.0", "id": 3000 + 10 * j + m, "method": "ping"} for m in range(2)]))
                            for m in range(2):
                                results[3000 + 10 * j + m] = "ping"
                    want_ids += list(results)
                    done = wait_until(lambda: set(want_ids) <= set(ids()) and
                                      sum(1 for m in replies() if isinstance(m, dict) and m.get("id") is None) >= parse_errors)
                    if not done:
                        why = f"not answered while {n} call(s) were running: {sorted(set(want_ids) - set(ids()))}"
                    elif set(call_ids) & set(ids()):
                        why = "a blocked call was answered early"
                if not why:
                    cancel_ids = [call_ids[i] for i in case["cancel"]]
                    for cid in cancel_ids:
                        send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": cid}})
                    if not wait_until(lambda: st["cancelled"] == len(cancel_ids)):
                        why = f"{st['cancelled']} job(s) cancelled, expected {len(cancel_ids)}"
                    if case["close_early"]:
                        writer.close()
                        REAL_TSLEEP(0.05)
                    release.set()
                    live_ids = [c for c in call_ids if c not in cancel_ids]
                    if not why and not wait_until(lambda: set(live_ids) <= set(ids())):
                        why = f"calls never answered: {sorted(set(live_ids) - set(ids()))}"
                release.set()
                if not writer.closed:
                    writer.close()
                ts.join(20)
                if ts.is_alive():
                    why = why or "server still running after stdin closed"
        finally:
            sys.stdin, sys.stdout, sys.stderr = saved_std
            release.set()
            with contextlib.suppress(Exception):
                fake_out.close()
            tp.join(5)
            for f in (reader, fake_in, writer):
                with contextlib.suppress(Exception):
                    f.close()
            for svc in RecService.made:
                dispose(svc)
        if why:
            return why
        if rc.get("rc") != 0:
            return f"mcp_serve returned {rc.get('rc')}"
        msgs = replies()
        for m, line in zip(msgs, lines):
            if not (isinstance(m, dict) and m.get("jsonrpc") == "2.0" and "id" in m and ("result" in m) != ("error" in m)):
                return f"stdout line is not one JSON-RPC 2.0 reply: {line[:120]!r}"
        if "NOISE" not in err.getvalue():
            return "the job's printed text did not end up on stderr"
        got_ids = [m["id"] for m in msgs]
        for mid in want_ids + live_ids:
            if got_ids.count(mid) != 1:
                return f"id {mid} answered {got_ids.count(mid)} times"
        if any(c in got_ids for c in cancel_ids):
            return "a cancelled call got a reply"
        if got_ids.count(None) != parse_errors or any(m["id"] is None and m["error"]["code"] != -32700 for m in msgs):
            return f"{got_ids.count(None)} parse-error replies for {parse_errors} bad lines"
        if len(msgs) != len(want_ids) + len(live_ids) + parse_errors:
            return f"{len(msgs)} replies, expected {len(want_ids) + len(live_ids) + parse_errors}"
        by_id = {m["id"]: m for m in msgs if m["id"] is not None}
        for mid, kind in results.items():
            m = by_id[mid]
            ok = {"ping": lambda: m.get("result") == {},
                  "list": lambda: [t["name"] for t in m["result"]["tools"]] == ["generate_image", "list_resolutions", "check_job", "cancel_job", "check_usage"],
                  "res": lambda: m["result"]["content"][0]["text"] == gemweb.resolution_table(),
                  "unknown": lambda: m["error"]["code"] == -32601,
                  "badtool": lambda: m["result"]["isError"] is True}[kind]()
            if not ok:
                return f"wrong reply to {kind}: {short(m, 200)}"
        for cid in live_ids:
            if by_id[cid]["result"].get("isError") or "Saved 1 file" not in by_id[cid]["result"]["content"][0]["text"]:
                return f"call {cid} reply wrong: {short(by_id[cid], 200)}"
        if st["peak"] != n:
            return f"peak of {st['peak']} concurrent calls, expected {n}"
        return None

    prop("B15", "MCP: pings, lists and errors are answered while calls run; calls run at the same time; "
         "stdout carries only JSON-RPC; one reply per id, none for a cancelled call; exit 0 on stdin close",
         gen, check, cases=10, fast=False)


def b33():
    def service_run(ops_runner):
        made, ctl = [], {"start_fail": False, "svc": None}

        class FakePool:
            def __init__(s, size=4):
                s.clients, s.started_psid, s.last_used = [], "A", time.monotonic()
                s.closed, s.users_at_close, s.stopped = 0, [], False
                made.append(s)

            async def start(s, eager=False):
                if ctl["start_fail"]:
                    raise ConnectionResetError("no route")
                return s

            async def close(s):
                s.closed += 1
                s.users_at_close.append(ctl["svc"].users)

        gates, used = {}, {}

        async def fake_jobs(jobs, out, *a, pool=None, **k):
            tag = jobs[0]
            used[tag] = pool
            gate = gates.get(tag)
            while gate is not None and not gate.is_set():
                await REAL_SLEEP(0.002)
            if tag.startswith("exc"):
                raise RuntimeError("boom")
            if tag.startswith("stop"):
                pool.stopped = True
                return [], [(1, tag, "x")], ["queue stopped: cookies expired"]
            return [str(Path(out) / "x.jpg")], [], []

        with patched(gemweb, "Pool", FakePool), patched(gemweb, "generate_jobs", fake_jobs):
            svc = gemweb.Service()
            ctl["svc"] = svc
            try:
                why = ops_runner(svc, made, ctl, gates, used)
            finally:
                svc.shutdown()
                dispose(svc)
        if not why and any(p.closed != 1 for p in made):
            return f"after shutdown the pools were closed {[p.closed for p in made]} times, expected once each"
        return why

    def gen(rng, size):
        return {"ops": [rng.choice(["ok", "ok", "stop", "exc", "many", "fmt", "start_fail"]) for _ in range(rng.randint(1, 3 * size))]}

    def check(case):
        def runner(svc, made, ctl, gates, used):
            alive, builds, closes = False, 0, 0
            for i, op in enumerate(case["ops"]):
                args = {"prompts": [f"{op}{i}"], "output": str(OUT / "svc")}
                if op == "many":
                    args["prompts"] = [f"m{i}"] * (gemweb.MCP_MAX_JOBS + 1)
                if op == "fmt":
                    args["format"] = "webp"
                ctl["start_fail"] = op == "start_fail"
                try:
                    res, exc = svc.submit(svc.call(args)).result(10), None
                except Exception as e:
                    res, exc = None, e
                ctl["start_fail"] = False
                if op in ("many", "fmt"):
                    if not isinstance(exc, ValueError):
                        return f"{op}: expected ValueError, got {exc!r}"
                elif op == "start_fail" and not alive:
                    if not isinstance(exc, gemweb.QueueStop) or "could not connect" not in str(exc):
                        return f"failed start: got {exc!r}"
                    builds += 1
                else:
                    if not alive:
                        builds, alive = builds + 1, True
                    if op == "exc":
                        if not isinstance(exc, RuntimeError):
                            return f"exc: got {exc!r}"
                    elif exc:
                        return f"{op}: raised {exc!r}"
                    elif op == "stop":
                        alive, closes = False, closes + 1
                        if not res["isError"]:
                            return "a stopped call was reported as a success"
                if svc.users != 0:
                    return f"users == {svc.users} after {op}"
                if len(made) != builds:
                    return f"{len(made)} pools built after {case['ops'][:i + 1]}, expected {builds}"
                if (svc.pool is not None) != alive:
                    return f"after {op}: pool {'kept' if svc.pool is not None else 'dropped'}, expected {'kept' if alive else 'dropped'}"
                if sum(p.closed for p in made if p.stopped) != closes or any(p.closed > 1 for p in made):
                    return f"pool closes {[p.closed for p in made]} after {closes} queue stop(s)"
                if any(u for p in made for u in p.users_at_close):
                    return "a pool was closed while a call was still using it"
            for p in made:      # a pool whose start failed is never held
                if p is not svc.pool and not p.closed:
                    p.closed = 1
            return None
        return service_run(runner)

    prop("B33", "Service: a pool is built only when none exists, closed once and dropped after a queue "
         "stop, never closed while in use; users returns to 0 after every outcome", gen, check, cases=40, fast=False)

    def gen_c(rng, size):
        n = rng.randint(2, 4)
        kinds = [rng.choice(["ok", "stop"]) for _ in range(n)]
        kinds[rng.randrange(n)] = "stop"
        return {"kinds": kinds, "order": rng.sample(range(n), n)}

    def check_c(case):
        def runner(svc, made, ctl, gates, used):
            tags = [f"{k}{i}" for i, k in enumerate(case["kinds"])]
            futs = {}
            for t in tags:
                gates[t] = threading.Event()
                futs[t] = svc.submit(svc.call({"prompts": [t], "output": str(OUT / "svc")}))
            if not wait_until(lambda: len(used) == len(tags)):
                return "the overlapping calls did not all start"
            stopped_pools = []
            for i in case["order"]:
                gates[tags[i]].set()
                futs[tags[i]].result(10)
                if case["kinds"][i] == "stop":
                    stopped_pools.append(used[tags[i]])
            if svc.users != 0:
                return f"users == {svc.users} after all calls finished"
            if any(u for p in made for u in p.users_at_close):
                return "a pool was closed while a call was still using it"
            svc.submit(svc.call({"prompts": ["ok-after"], "output": str(OUT / "svc")})).result(10)
            if any(used["ok-after"] is p for p in stopped_pools):
                return ("a later call was handed the same pool that reported 'queue stopped' "
                        f"(finish order {[tags[i] for i in case['order']]})")
            return None
        return service_run(runner)

    prop("B33", "STRICT Service with overlapping calls: once a call reported 'queue stopped' and the "
         "calls in flight are done, a later call never gets that pool again", gen_c, check_c, cases=30, fast=False)


# ---------------------------------------------------------------- B16: private folder

CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import gemweb
names = ["PRIVATE", "COOKIES", "CACHE", "SETTINGS", "SLOT_DIR", "COOKIE_LOCK", "RUN_LOG", "ROTATE_LOCK", "ROTATE_MARK"]
print(json.dumps({n: str(getattr(gemweb, n)) for n in names}))
"""


@contextlib.contextmanager
def write_audit(seen):
    """Records every path gemweb opens for writing, creates, replaces or makes a folder at."""
    r_open, r_ioopen, r_osopen, r_replace, r_mkdir = builtins.open, io.open, os.open, os.replace, os.mkdir

    def a_open(file, mode="r", *a, **k):
        if isinstance(file, (str, bytes, os.PathLike)) and any(ch in mode for ch in "wax+"):
            seen.append(os.fspath(file))
        return r_open(file, mode, *a, **k)

    def a_osopen(path, flags, *a, **k):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
            seen.append(os.fspath(path))
        return r_osopen(path, flags, *a, **k)

    def a_replace(src, dst, *a, **k):
        seen.append(os.fspath(dst))
        return r_replace(src, dst, *a, **k)

    def a_mkdir(path, *a, **k):
        seen.append(os.fspath(path))
        return r_mkdir(path, *a, **k)
    builtins.open, io.open, os.open, os.replace, os.mkdir = a_open, a_open, a_osopen, a_replace, a_mkdir
    try:
        yield
    finally:
        builtins.open, io.open, os.open, os.replace, os.mkdir = r_open, r_ioopen, r_osopen, r_replace, r_mkdir


def b16():
    names = ["PRIVATE", "COOKIES", "CACHE", "SETTINGS", "SLOT_DIR", "COOKIE_LOCK", "RUN_LOG", "ROTATE_LOCK", "ROTATE_MARK"]

    def gen(rng, size):
        parts = ["".join(rng.choice("abcXYZ019 _.-") for _ in range(rng.randint(1, 8))).strip(" .") or "p"
                 for _ in range(rng.randint(1, 3))]
        return {"parts": parts}

    def check(case):
        x = TMP.joinpath("x", *case["parts"])
        r = subprocess.run([sys.executable, "-I", "-c", CHILD, str(BIN)], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "GEMWEB_PRIVATE": str(x)})
        if r.returncode:
            return f"child failed: {r.stderr[-300:]}"
        got = json.loads(r.stdout)
        for n in names:
            if not Path(got[n]).is_relative_to(x):
                return f"{n} = {got[n]} is outside GEMWEB_PRIVATE = {x}"
        return None if not x.exists() else "importing gemweb created the private folder"

    prop("B16", "any GEMWEB_PRIVATE set before import: every private path constant lies inside it "
         "(fresh interpreter per folder)", gen, check, cases=6)

    def here():
        for n in names:
            if not Path(getattr(gemweb, n)).is_relative_to(PRIV):
                return f"{n} is outside this run's private folder"
        return None

    single("B16", "this test run: every private path constant lies inside its temp private folder", here,
           len(names), "paths")

    def gen_q(rng, size):
        c = gen_queue(rng, size, max_jobs=5)
        c["verify"] = rng.random() < 0.3
        return c

    async def check_q(case):
        d = newdir("b16")
        scripts = {f"j{i}": s for i, s in enumerate(case["scripts"])}
        w, seen = World(scripts), []
        w.turns = lambda key, cid, n: [[None, ["x", None, "the rendered prompt, AI generated"]]]
        with write_audit(seen):
            await rq(make_pool(case["pool"], w), list(scripts), d, case["parallel"], verify=case["verify"],
                     temporary=False)
            gemweb.busy_slots()
        if not seen:
            return "the audit saw no writes at all"
        for p in seen:
            rp = Path(p).resolve()
            if not (rp.is_relative_to(PRIV.resolve()) or rp.is_relative_to(d.resolve()) or rp == d.resolve()):
                return f"wrote outside the private and output folders: {p}"
        if not gemweb.RUN_LOG.is_file():
            return "the run log was not written inside the private folder"
        return None

    prop("B16", "fake queue runs write only inside GEMWEB_PRIVATE and the output folder (every open "
         "for writing, replace and mkdir audited)", gen_q, check_q, cases=40)


# ---------------------------------------------------------------- B17: CLI notes

def b17():
    def gen(rng, size):
        kind = rng.choice(["triple"] * 6 + ["stop", "value"])
        notes = [f"job {rng.randint(1, 9)}/9: {rng.choice(['original unavailable, saved Google 2048px copy', 'got 1x1, expected 2x2', 'queue stopped: usage limit', 'rendered prompt 97% identical'])} #{rng.randint(0, 999)}"
                 for _ in range(rng.randint(0, 2 * size))]
        if rng.random() < 0.3 and notes:
            notes.append(notes[0])       # a repeated note is printed twice, not merged
        return {"kind": kind, "notes": notes, "saved": rng.randint(0, 3),
                "failed": [[rng.randint(1, 9), f"err {rng.randint(0, 999)}"] for _ in range(rng.randint(0, 3))]}

    def check(case):
        saved = [f"out/{i}.jpg" for i in range(case["saved"])]
        failed = [(i, "prompt", e) for i, e in case["failed"]]

        async def fake(*a, **k):
            if case["kind"] == "stop":
                raise gemweb.QueueStop("session signed out")
            if case["kind"] == "value":
                raise ValueError("bad aspect")
            return saved, failed, list(case["notes"])
        err, out, code = io.StringIO(), io.StringIO(), None
        with patched(gemweb, "generate_jobs", fake), patched(gemweb, "log", REAL_LOG), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            try:
                code = asyncio.run(gemweb.gen(["some prompt"]))
            except SystemExit as e:
                code = ("exit", e.code)
        lines = err.getvalue().splitlines()
        if case["kind"] == "stop":
            return None if code == 1 and lines == ["[gemweb] FAILED: session signed out"] else f"QueueStop: {code} {lines}"
        if case["kind"] == "value":
            return None if code == ("exit", 2) and "bad aspect" in err.getvalue() else f"ValueError: {code} {lines}"
        want = [f"[gemweb] note: {n}" for n in case["notes"]] + [f"[gemweb] job {i}: {e}" for i, e in case["failed"]]
        if lines != want:
            return f"stderr lines {lines} != expected {want}"
        want_code = 0 if not failed else (2 if saved else 1)
        return None if code == want_code and not out.getvalue() else f"exit code {code}, expected {want_code}"

    prop("B17", "gen prints every note exactly once, in order, then one line per failed job; exit code "
         "0 / 2 / 1", gen, check, cases=200)


# ---------------------------------------------------------------- B18: signed-out pools

def b18():
    plan, made = {"dead": [], "fail": []}, []
    rot = {"calls": []}
    world = {"w": World()}

    class FakeGC(Client):
        def __init__(s, cookies=None):
            super().__init__(world["w"])
            s.idx = len(made)
            made.append(s)
            s.given = cookies
            s.account_status = St("UNAUTHENTICATED" if s.idx in plan["dead"] else "AVAILABLE")
            s.cookies = Jar([Ck(PSID, "A")])
            s._running = False

        async def init(s, **kw):
            if s.idx in plan["fail"]:
                raise ConnectionResetError(f"boom{s.idx}")
            if kw.get("auto_refresh") is not False:
                raise AssertionError("auto_refresh must stay off")
            s._running = True
            s.inits += 1

    async def fake_rotate(live_client, base_psid=None, **kw):
        rot["calls"].append(live_client)
        return None

    def gen(rng, size):
        n = rng.randint(1, 4)
        kinds = [rng.choice(["live", "live", "dead", "fail"]) for _ in range(n)]
        return {"kinds": kinds, "via_jobs": rng.random() < 0.5, "jobs": rng.randint(n, n + 3)}

    async def check(case):
        kinds = case["kinds"]
        n = len(kinds)
        plan["dead"] = [i for i, k in enumerate(kinds) if k == "dead"]
        plan["fail"] = [i for i, k in enumerate(kinds) if k == "fail"]
        del made[:]
        del rot["calls"][:]
        jobs = [f"g{i}" for i in range(case["jobs"])]
        world["w"] = w = World({j: ["refuse"] for j in jobs})
        write_cookies({PSID: "A", TS: "t"})
        gemweb.ROTATE_MARK.unlink(missing_ok=True)
        live = [i for i, k in enumerate(kinds) if k == "live"]
        pool = err = None
        try:
            if case["via_jobs"]:
                await gemweb.generate_jobs(jobs, newdir("b18"), parallel=n, echo=False)
            else:
                pool = await gemweb.Pool(n).start()
        except Exception as e:
            err = e
        # the pool builds exactly n; deleting working chats may open one more connection (the janitor's
        # own), and only in a run that had a live client to generate with
        spare = 1 if case["via_jobs"] and live else 0
        if not n <= len(made) <= n + spare or any(c.given != {PSID: "A", TS: "t"} for c in made):
            return f"{len(made)} clients built for a pool of {n}"
        if live:
            if err:
                return f"start failed although {len(live)} client(s) were live: {err!r}"
            if rot["calls"] != [made[live[0]]._live_client]:
                return "the start-up rotation did not use a live client exactly once"
            if case["via_jobs"]:
                users = {c["client"].idx for c in w.sent}
                if not users <= set(live) or len(w.calls) != len(jobs):
                    return f"jobs ran on clients {sorted(users)}, live ones are {live}"
            elif [c.idx for c in pool.clients] != live or pool.free.qsize() != len(live):
                return f"pool holds clients {[c.idx for c in pool.clients]}, live ones are {live}"
            return None
        if w.sent or rot["calls"]:
            return "a generation or rotation was sent on a pool with no live client"
        if plan["dead"]:
            auth = err.__cause__ if case["via_jobs"] else err
            if not isinstance(auth, AuthError) or gemweb.classify(auth)[0] != "stop":
                return f"all signed out: got {err!r}"
            if case["via_jobs"] and not (isinstance(err, gemweb.QueueStop) and "cookie-ui" in str(err)):
                return f"generate_jobs raised {err!r}, expected QueueStop with the cookie-ui hint"
            if any(made[i].closed != 1 for i in plan["dead"]):
                return "a signed-out client was not closed"
            return None
        first = err.__cause__ if case["via_jobs"] else err
        if not isinstance(first, ConnectionResetError) or str(first) != f"boom{plan['fail'][0]}":
            return f"all connections failed: got {err!r}"
        if case["via_jobs"] and not (isinstance(err, gemweb.QueueStop) and "could not connect to Gemini" in str(err)):
            return f"generate_jobs raised {err!r}"
        return None

    with patched(GW, "GeminiClient", FakeGC), patched(RM, "rotate_1psidts", fake_rotate):
        prop("B18", "Pool.start: the pool holds exactly the live clients; all signed out raises AuthError "
             "(stop) and closes them; all failed raises the first error; no generation in those cases",
             gen, check, cases=200)
    gemweb.ROTATE_MARK.unlink(missing_ok=True)


# ---------------------------------------------------------------- B19, B20, B21: queue policy

STOPS = ["auth", "limit", "blocked", ["api", 401], ["api", 403], ["api", 429]]


def b19():
    d = newdir("b19")

    def gen(rng, size):
        n = rng.randint(2, 10)
        return {"n": n, "parallel": rng.randint(1, 4), "stop_at": rng.randrange(n), "kind": rng.choice(STOPS),
                "pool": rng.choice([0, 0, 1, 2, 4]), "jitter": rng.randint(0, 10 ** 6)}

    async def check(case):
        n, par = case["n"], case["parallel"]
        jobs = [f"s{i}" for i in range(n)]
        scripts = {j: ["ok"] for j in jobs}
        stopper = jobs[case["stop_at"]]
        scripts[stopper] = [case["kind"], "ok"]
        jr = random.Random(case["jitter"])
        w = World(scripts, yields=lambda key, k: jr.randint(1, 8))
        target = make_pool(case["pool"], w) if case["pool"] else Client(w)
        saved, failed, notes = await rq(target, jobs, d, par)
        if w.calls.get(stopper) != 1:
            return f"the stopping job made {w.calls.get(stopper)} generation calls"
        skipped = [f for f in failed if f[2].startswith("skipped: ")]
        stops = [x for x in notes if x.startswith("queue stopped: ")]
        if len(stops) != 1:
            return f"{len(stops)} 'queue stopped' notes"
        reason = stops[0][len("queue stopped: "):]
        if any(f[2] != "skipped: " + reason for f in skipped):
            return "a skipped job does not carry the stop reason"
        if len(w.calls) + len(skipped) != n:
            return f"{len(w.calls)} started + {len(skipped)} skipped != {n}"
        at = w.events.index(("raise", stopper))
        later = sum(1 for e in w.events[at:] if e[0] == "start")
        if later > par - 1:
            return f"{later} jobs started after the stop with parallel={par}"
        if len(saved) + len(failed) != n or len({f[0] for f in failed}) != len(failed):
            return f"{len(saved)} saved + {len(failed)} failed != {n}"
        if any(v != 1 for v in w.calls.values()):
            return "some job was retried"
        return None if not gemweb.busy_slots() else "an account slot leaked"

    prop("B19", "a stop-class error stops the queue: that job is not retried, jobs not yet started are "
         "skipped with the reason, at most parallel-1 start after it, one 'queue stopped' note", gen, check, cases=200)

    def table():
        rows = [(AuthError("x"), "stop"), (UsageLimitExceededError("x"), "stop"), (TemporarilyBlockedError("x"), "stop"),
                (gemweb.QueueStop("x"), "stop"), (ModelInvalidError("x"), "fail"), (ValueError("x"), "fail"),
                (gemweb.DownloadError("x"), "fail"), (GemTimeout("x"), "retry"), (asyncio.TimeoutError(), "retry"),
                (TimeoutError("x"), "retry"), (ImageGenerationError("x"), "retry"), (ConnectionResetError("x"), "retry"),
                (OSError("x"), "retry"), (RuntimeError("x"), "retry")]
        rows += [(APIError("x", status_code=c), "stop" if c in (401, 403, 429) else "retry")
                 for c in (400, 401, 403, 404, 429, 500, 502, 503, None)]
        for e, want in rows:
            got = gemweb.classify(e)
            if got[0] != want or not isinstance(got[1], str):
                return f"classify({type(e).__name__} {getattr(e, 'status_code', '')}) = {got[0]}, expected {want}"
        return None

    single("B19", "classify table: auth, usage limit, block and HTTP 401/403/429 stop; 400/5xx, timeouts "
           "and network errors retry; invalid model, ValueError and DownloadError fail", table, 23, "errors")


def b20():
    d = newdir("b20")

    def gen(rng, size):
        c = gen_queue(rng, size, script_len=4)
        c["size"] = rng.choice(list(gemweb.SIZES))
        c["shared"] = rng.random() < 0.4
        return c

    async def check(case):
        scripts = {f"j{i}": s for i, s in enumerate(case["scripts"])}
        jobs, w = list(scripts), World(scripts)
        del SLEEPS[:]
        target = Client(w) if case["shared"] else make_pool(case["pool"], w)
        saved, failed, notes = await rq(target, jobs, d, case["parallel"], size=case["size"])
        bad = judge_jobs(jobs, scripts, w, saved, failed)
        if bad:
            return bad
        nsuf = 3 if case["size"] == "native" else 1
        for pr, s in scripts.items():
            if w.calls[pr] > gemweb.GEN_ATTEMPTS:
                return f"{w.calls[pr]} generations for one job"
            if s[0] in FAIL_B and w.calls[pr] != 1:
                return f"a job whose first answer was {s[0]} was generated {w.calls[pr]} times"
            for a in range(1, w.calls[pr] + 1):
                if s[min(a, len(s)) - 1] == "dlfail":
                    gets = sum(1 for u in w.urls if f"/{pr}a{a}BAD" in u)
                    want = gemweb.DL_ATTEMPTS * nsuf + (1 if nsuf == 3 else 0)  # native: one =d-I try first
                    if gets != want:
                        return f"dead link: {gets} GETs, expected {want}"
        retries = sum(v - 1 for v in w.calls.values())
        dls = sum(1 for pr, s in scripts.items() for a in range(1, w.calls[pr] + 1) if s[min(a, len(s)) - 1] == "dlfail")
        if len(SLEEPS) != retries + dls * (gemweb.DL_ATTEMPTS - 1):  # no backoff after a download's last try
            return f"{len(SLEEPS)} sleeps for {retries} retries and {dls} dead downloads"
        return None

    prop("B20", "retry policy: at most GEN_ATTEMPTS generations per job, exactly 1 after a refusal or a "
         "failed download, saved iff an attempt in budget is ok after only transient ones; a dead link "
         "costs DL_ATTEMPTS x suffixes GETs", gen, check, cases=200)

    async def check_backoff(case):
        w = World({"r": [case["first"], "ok"]})
        del SLEEPS[:]
        saved, failed, notes = await rq(Client(w), ["r"], d)
        if len(saved) != 1 or w.calls["r"] != 2:
            return f"saved={len(saved)} calls={w.calls['r']}"
        return None if len(SLEEPS) == 1 and 8 <= SLEEPS[0] < 11 else f"backoff sleeps {SLEEPS}, expected one of 8 to 11 s"

    prop("B20", "a transient failure waits 8 to 11 s once, then the second generation is saved",
         lambda rng, size: {"first": rng.choice(RETRY_B)}, check_backoff, cases=40)


def b21():
    d = newdir("b21")

    def gen(rng, size):
        return {"n": rng.randint(1, 12), "parallel": rng.randint(1, 9), "queues": rng.choice([1, 1, 1, 2, 3]),
                "bad": rng.choice([None, None, "auth", "refuse", "timeout"])}

    async def check(case):
        n, par, k = case["n"], case["parallel"], case["queues"]
        w = World()
        client = Client(w)
        queues = [[f"q{qi}j{i}" for i in range(n)] for qi in range(k)]
        if case["bad"]:
            w.scripts[queues[0][n // 2]] = [case["bad"]]
        res = await asyncio.gather(*(rq(client, jobs, d, par, temporary=False) for jobs in queues))
        cap = min(par, gemweb.MAX_PARALLEL, n)
        limit = cap if k == 1 else gemweb.MAX_PARALLEL
        if w.peak > limit:
            return f"{w.peak} generations at once, limit {limit}"
        if k == 1 and not case["bad"] and w.peak != cap:
            return f"peak {w.peak}, expected to reach {cap}"
        if gemweb.busy_slots():
            return f"{gemweb.busy_slots()} account slot(s) still held after the queue returned"
        if sum(len(s) + len(f) for s, f, _ in res) != n * k:
            return "a job was lost"
        return None

    prop("B21", "peak simultaneous generations <= min(parallel, 4, jobs), and <= 4 across queues running "
         "side by side; no slot stays held after any outcome", gen, check, cases=120)

    def gen_slots(rng, size):
        return {"held": sorted(rng.sample(range(gemweb.MAX_PARALLEL), rng.randint(0, gemweb.MAX_PARALLEL)))}

    def check_slots(case):
        locks = [gemweb.FileLock(gemweb.SLOT_DIR / f"slot{i}.lock") for i in case["held"]]
        try:
            if not all(lk.try_acquire() for lk in locks):
                return "could not take a free slot"
            if gemweb.busy_slots() != len(locks):
                return f"busy_slots() = {gemweb.busy_slots()} with {len(locks)} held"
            for i in range(gemweb.MAX_PARALLEL):
                other = gemweb.FileLock(gemweb.SLOT_DIR / f"slot{i}.lock")
                got = other.try_acquire()
                other.release()
                if got == (i in case["held"]):
                    return f"slot {i}: second handle acquired={got} while held={i in case['held']}"
        finally:
            for lk in locks:
                lk.release()
        return None if gemweb.busy_slots() == 0 else "slots still busy after release"

    prop("B21", "a held slot cannot be taken through another handle; busy_slots counts exactly the held "
         "slots", gen_slots, check_slots, cases=100)

    def cross_process():
        code = ("import sys, json\nsys.path.insert(0, sys.argv[1])\nimport gemweb\n"
                "ids = json.loads(sys.argv[2])\n"
                "locks = [gemweb.FileLock(gemweb.SLOT_DIR / f'slot{i}.lock') for i in ids]\n"
                "print('held' if all(l.try_acquire() for l in locks) else 'failed', flush=True)\n"
                "sys.stdin.readline()\n")
        for held in ([0, 2], [0, 1, 2, 3], [3]):
            p = subprocess.Popen([sys.executable, "-I", "-c", code, str(BIN), json.dumps(held)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True, env={**os.environ, "GEMWEB_PRIVATE": str(PRIV)})
            try:
                if p.stdout.readline().strip() != "held":
                    return "the other process could not take the slots"
                busy = gemweb.busy_slots()
                mine = gemweb.FileLock(gemweb.SLOT_DIR / f"slot{held[0]}.lock")
                took = mine.try_acquire()
                mine.release()
            finally:
                p.stdin.write("\n")
                p.stdin.close()
                p.wait(30)
            if busy != len(held) or took:
                return f"another process holds {held}: busy_slots()={busy}, took its slot={took}"
            if gemweb.busy_slots() != 0:
                return "slots not free after the other process ended"
        return None

    single("B21", "slots held by another process count as busy here and cannot be taken", cross_process, 3, "holders")


# ---------------------------------------------------------------- B22, B23, B24: accounts

def b22():
    def gen(rng, size):
        path = "/".join("".join(rng.choice("abc09_") for _ in range(rng.randint(1, 5))) for _ in range(rng.randint(0, size)))
        return {"idx": rng.choice(["", "0", "1", "3", "12", "x", " 3 ", "-1", "3.0"]), "path": path,
                "other": rng.choice(["https://content-push.googleapis.com/upload", "https://accounts.google.com/RotateCookies",
                                     "https://lh3.googleusercontent.com/gg/x", "https://gemini.google.com.evil.io/app",
                                     "http://gemini.google.com/app", "https://evil.io/https://gemini.google.com/"])}

    def check(case):
        idx = case["idx"]
        n = int(idx) if idx.strip().isdigit() else 0
        u = "https://gemini.google.com/" + case["path"]
        with patched(os, "environ", {**os.environ, "GEMINI_ACCOUNT_INDEX": idx}):
            got, other = C.account_url(u), C.account_url(case["other"])
        want = f"https://gemini.google.com/u/{n}/{case['path']}" if n > 0 else u
        if got != want:
            return f"account_url({u}) = {got}, expected {want}"
        return None if other == case["other"] else f"a URL on another host was rewritten: {other}"

    prop("B22", "account_url: gemini.google.com/<path> becomes /u/<n>/<path> for n > 0, unchanged for 0 "
         "or a non-number; other hosts never change", gen, check, cases=300)


def b23():
    def gen(rng, size):
        return {"override": rng.choice([None, None, 0, 1, 3, 7]), "env": rng.choice([None, "", "0", "2", "5"]),
                "saved": rng.choice([None, 0, 4, 9, "junk"])}

    def want_account(case):
        if case["override"] is not None:
            return str(case["override"])
        if case["env"]:
            return case["env"]
        return str(case["saved"]) if isinstance(case["saved"], int) else "0"

    def setup(case, env):
        env.pop("GEMWEB_ACCOUNT", None)
        if case["env"] is not None:
            env["GEMWEB_ACCOUNT"] = case["env"]
        gemweb.SETTINGS.unlink(missing_ok=True)
        if case["saved"] == "junk":
            gemweb.SETTINGS.write_text("{broken", encoding="utf-8")
        elif case["saved"] is not None:
            gemweb.atomic_write(gemweb.SETTINGS, json.dumps({"account": case["saved"]}))

    def check(case):
        env = dict(os.environ)
        setup(case, env)
        with patched(os, "environ", env), patched(gemweb, "ACCOUNT_OVERRIDE", case["override"]):
            got = gemweb.child_env()
        want = want_account(case)
        if got["GEMINI_ACCOUNT_INDEX"] != want or got["GEMWEB_ACCOUNT"] != want:
            return f"child_env picked account {got['GEMINI_ACCOUNT_INDEX']}, expected {want}"
        return None if got["GEMINI_COOKIE_PATH"] == str(gemweb.CACHE) else "cookie cache path not handed to the child"

    prop("B23", "child_env: --account override, else inherited GEMWEB_ACCOUNT, else saved setting, else "
         "0; the same number goes to GEMINI_ACCOUNT_INDEX and the cache path is the private one",
         gen, check, cases=300)

    other_py = TMP / "not_the_venv_python.exe"
    other_py.write_bytes(b"")

    def gen_main(rng, size):
        c = gen(rng, size)
        c["cmd"] = rng.choice(["gen", "mcp", "doctor", "models", "list", "ask"])
        c["rest"] = [rng.choice(["a prompt", "-n", "2", "--gif", "-o", "out dir", "--direct"]) for _ in range(rng.randint(0, 2 + size))]
        c["pos"] = rng.randint(0, 1 + len(c["rest"]))
        return c

    def check_main(case):
        args = [case["cmd"]] + case["rest"]
        argv = list(args)
        if case["override"] is not None:
            argv[case["pos"]:case["pos"]] = ["--account", str(case["override"])]
        env = dict(os.environ)
        setup(case, env)
        write_cookies({PSID: "A", TS: "t"})
        calls = []

        def fake_call(cmd, env=None, **k):
            calls.append((list(cmd), env))
            return 0
        try:
            with patched(os, "environ", env), patched(gemweb, "VENV_PY", other_py), \
                    patched(subprocess, "call", fake_call), patched(sys, "argv", ["gemweb.py"] + argv):
                rc = gemweb.main()
        finally:
            gemweb.ACCOUNT_OVERRIDE = None
        if rc != 0 or len(calls) != 1:
            return f"main returned {rc} after {len(calls)} child launches"
        cmd, cenv = calls[0]
        want = want_account(case)
        if cenv["GEMINI_ACCOUNT_INDEX"] != want or cenv["GEMWEB_ACCOUNT"] != want:
            return f"child got account {cenv['GEMINI_ACCOUNT_INDEX']}, expected {want}"
        if case["cmd"] in ("gen", "mcp", "doctor"):
            tail = ["--account", str(case["override"])] if case["override"] is not None else []
            want_cmd = [str(other_py), "-I", str(Path(gemweb.__file__).resolve())] + args + tail
        else:
            # --no-persist: cli.py must not rewrite cookies.json outside the lock (COOKIE-WRITERS)
            want_cmd = [str(other_py), "-I", str(gemweb.CLI), "--cookies-json", str(gemweb.COOKIES), "--no-persist"] + args
        return None if cmd == want_cmd else f"child command {cmd[2:]} != expected {want_cmd[2:]}"

    prop("B23", "main: --account anywhere on the command line is stripped, re-appended for the vetted "
         "child of gen/mcp/doctor, and reaches the child's environment for every command; other commands "
         "go to cli.py with --cookies-json and --no-persist", gen_main,
         check_main, cases=200)
    gemweb.SETTINGS.unlink(missing_ok=True)


def b24():
    hosts = ["lh3.googleusercontent.com", "lh3.google.com", "a.b.google.com", "example.com", "google.com.evil.io",
             "notgoogle.com", "googleusercontent.com.evil.io", "LH3.GoogleUserContent.com"]

    def gen(rng, size):
        return {"idx": rng.choice(["", "0", "1", "3", "12", "x", " 3 "]), "host": rng.choice(hosts),
                "end": rng.choice(["", "=d", "=d-I?alr=yes", "?x=1"])}

    def check(case):
        idx, host = case["idx"], case["host"]
        n = int(idx) if idx.strip().isdigit() else 0
        url = f"https://{host}/gg/abc{case['end']}"
        with patched(os, "environ", {**os.environ, "GEMINI_ACCOUNT_INDEX": idx}):
            got = C.with_authuser(url)
            again = C.with_authuser(got)
        google = host.lower().endswith(".googleusercontent.com") or host.lower().endswith(".google.com")
        if n > 0 and google:
            if parse_qs(urlparse(got).query).get("authuser") != [str(n)] or not got.startswith(url) or again != got:
                return f"with_authuser({url}) = {got}, applied twice = {again}"
            return None
        return None if got == url else f"{url} was changed to {got}"

    prop("B24", "with_authuser: exactly one authuser=n on *.google.com and *.googleusercontent.com for "
         "n > 0, idempotent; unchanged otherwise", gen, check, cases=300)

    def gen_strict(rng, size):
        sub = "".join(rng.choice("abcxyz-") for _ in range(rng.randint(1, 2 + size))).strip("-") or "x"
        return {"host": rng.choice([f"{sub}googleusercontent.com", f"evil{sub}googleusercontent.com",
                                    f"{sub}google.com", f"{sub}.evil-google.com"]), "n": rng.choice([1, 3, 12])}

    def check_strict(case):
        url = f"https://{case['host']}/gg/abc"
        with patched(os, "environ", {**os.environ, "GEMINI_ACCOUNT_INDEX": str(case["n"])}):
            got = C.with_authuser(url)
        return None if got == url else f"look-alike host got the account number: {got}"

    prop("B24", "STRICT with_authuser: a look-alike host that merely ends in googleusercontent.com or "
         "google.com without the dot never gets authuser", gen_strict, check_strict, cases=200)

    d = newdir("b24")

    def gen_q(rng, size):
        return {"n": rng.choice(["", "0", "3", "12"]), "raw": rng.random() < 0.5, "h": rng.randint(0, 3),
                "size": rng.choice(["native", "native", "1k"]), "dead": rng.random() < 0.2}

    async def check_q(case):
        w = World(route=(lambda u: Resp(404, b"")) if case["dead"] else chain_route(case["h"]))
        if case["raw"]:
            w.images = lambda key, k, b: [RawImg()]
        with patched(os, "environ", {**os.environ, "GEMINI_ACCOUNT_INDEX": case["n"]}):
            await rq(Client(w), ["au"], d, size=case["size"], image_type=RawImg if case["raw"] else Img)
        if not w.urls:
            return "no GET was made"
        n = int(case["n"] or 0)
        for u in w.urls:
            got = parse_qs(urlparse(u).query).get("authuser")
            if got != ([str(n)] if n > 0 else None):
                return f"account {n}: GET {u} carries authuser={got}"
        return None

    prop("B24", "every image GET of download and fetch_original carries authuser=<account> (none for "
         "account 0)", gen_q, check_q, cases=120)


# ---------------------------------------------------------------- B28, B29: cookies in

ALPHA = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-./="


def cookie_forms(D, rng):
    header = "; ".join(f"{k}={v}" for k, v in D.items())
    export = [{"name": k, "value": v, "domain": rng.choice([".google.com", "gemini.google.com", "accounts.google.com"])}
              for k, v in D.items()]
    noise = [{"name": "YT", "value": "n", "domain": ".youtube.com"}, {"name": "Z", "value": "", "domain": ".google.com"},
             {"name": "EVIL", "value": "e", "domain": "google.com.evil.io"}, "not a cookie", {"name": 5, "value": "x"}]
    mixed = export + noise
    rng.shuffle(mixed)
    return {
        "raw header": header, "Cookie: header": "Cookie: " + header, "header with CRLF": header + "\r\n",
        "header with BOM": "﻿" + header, "JSON list export": json.dumps(mixed),
        "JSON {cookies: list}": json.dumps({"cookies": mixed}), "JSON {cookies: dict}": json.dumps({"cookies": D}),
        "JSON flat dict": json.dumps(D),
        "cURL bash -H": f"curl 'https://gemini.google.com/app' -H 'accept: */*' -H 'cookie: {header}' -H 'x: y'",
        "cURL -b": f"curl 'https://gemini.google.com/app' -b '{header}' -H 'x: y'",
        "cURL cmd": 'curl ^"https://gemini.google.com/app^" -H ^"accept: */*^" -H ^"cookie: ' + header + '^" -H ^"x: y^"',
        "PowerShell": "$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession\n" + "\n".join(
            f'$session.Cookies.Add((New-Object System.Net.Cookie("{k}", "{v}", "/", ".google.com")))' for k, v in D.items()),
    }


def gen_cookie_dict(rng, size):
    D = {PSID: "g.a" + "".join(rng.choice(ALPHA) for _ in range(20)),
         TS: "sidts-" + "".join(rng.choice(ALPHA) for _ in range(12))}
    for _ in range(rng.randint(0, 2 * size)):
        D["".join(rng.choice("ABCDEFGHIJKLMNOP_") for _ in range(rng.randint(2, 8)))] = \
            "".join(rng.choice(ALPHA) for _ in range(rng.randint(1, 20)))
    items = list(D.items())
    rng.shuffle(items)
    return dict(items)


def b28():
    def gen(rng, size):
        return {"cookies": gen_cookie_dict(rng, size), "seed": rng.randint(0, 10 ** 6)}

    def check(case):
        D = case["cookies"]
        for name, text in cookie_forms(D, random.Random(case["seed"])).items():
            got = gemweb.parse_cookie_text(text)
            if got != D:
                diff = {k: (D.get(k), got.get(k)) for k in set(D) | set(got) if D.get(k) != got.get(k)}
                return f"{name}: differs at {short(diff, 300)}"
        return None

    prop("B28", "parse_cookie_text: header, JSON exports, cURL bash/-b/cmd and PowerShell copies of the "
         "same cookies all parse to exactly those cookies (12 forms per case)", gen, check, cases=150)


def b29():
    core = ("SID", "HSID", "SSID", "APISID", "SAPISID")
    pool = list(gemweb.IMPORTANT) + ["NID", "AEC", "X_Y"]

    def gen(rng, size):
        chosen = {n for n in pool if rng.random() < 0.6} | set(gemweb.REQUIRED)
        mode = rng.choice(["ok", "ok", "no_psid", "no_ts", "neither"])
        if mode in ("no_psid", "neither"):
            chosen.discard(PSID)
        if mode in ("no_ts", "neither"):
            chosen.discard(TS)
        chosen = chosen or {"NID"}
        cookies = {n: "s3c" + "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(16))
                   for n in sorted(chosen)}
        return {"cookies": cookies, "form": rng.choice(["raw header", "JSON list export", "JSON {cookies: dict}",
                                                        "cURL bash -H", "PowerShell"]), "seed": rng.randint(0, 10 ** 6)}

    sentinel = {PSID: "sentinel-psid", TS: "sentinel-ts"}

    def leaks(text, cookies):
        return [n for n, v in cookies.items() if v in text]

    def check(case):
        cookies = case["cookies"]
        text = cookie_forms(cookies, random.Random(case["seed"]))[case["form"]]
        src = TMP / "export.txt"
        src.write_text(text, encoding="utf-8")
        write_cookies(sentinel)
        before = gemweb.COOKIES.read_bytes()
        out, exit_msg = io.StringIO(), None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                rc = gemweb.set_cookie(from_file=str(src))
            except SystemExit as e:
                rc, exit_msg = None, str(e.code)
        said = out.getvalue() + (exit_msg or "")
        if leaks(said, cookies):
            return f"output contains the value of {leaks(said, cookies)}"
        missing = [n for n in gemweb.REQUIRED if n not in cookies]
        if missing:
            if exit_msg is None or any(n not in exit_msg for n in missing):
                return f"missing {missing} but set_cookie said: {said[:200]!r}"
            return None if gemweb.COOKIES.read_bytes() == before else "cookies.json changed although a required cookie was missing"
        if rc != 0 or not saved_as_given(cookies):
            return "a complete cookie set was not saved as given"
        fp = hashlib.sha256(cookies[PSID].encode()).hexdigest()[:8]
        if f"Saved {len(cookies)} cookies" not in said or f"Session fingerprint: {fp}" not in said:
            return f"count or fingerprint missing from the output: {said[:200]!r}"
        return None if not list(PRIV.glob(".*.tmp")) and lock_free(gemweb.COOKIE_LOCK) else "temp file or lock left behind"

    prop("B29", "set_cookie: a set missing a required cookie writes nothing; a complete one is saved "
         "as given; output shows only the count and the 8-hex fingerprint, never a value", gen, check, cases=200)

    def page(case):
        import urllib.error
        import urllib.request
        rng = random.Random(case["seed"])
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        got, ready, rc, out = {}, threading.Event(), {}, io.StringIO()

        def post(tok, text, path="/save"):
            req = urllib.request.Request(f"http://127.0.0.1:{got['port']}{path}?t={tok}", data=text.encode("utf-8"),
                                         method="POST", headers={"Content-Type": "text/plain"})
            try:
                with opener.open(req, timeout=10) as r:
                    return r.status, r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode("utf-8")

        def on_ready(url):
            u = urlparse(url)
            got["port"], got["tok"], got["host"] = u.port, parse_qs(u.query)["t"][0], u.hostname
            ready.set()
        write_cookies(sentinel)
        before = gemweb.COOKIES.read_bytes()
        th = threading.Thread(target=lambda: rc.setdefault("rc", gemweb.cookie_ui(open_browser=False, port=0, on_ready=on_ready)),
                              daemon=True)
        why = None
        with contextlib.redirect_stdout(out), patched(time, "sleep", lambda t: REAL_TSLEEP(min(t, 0.01))):
            th.start()
            if not ready.wait(15):
                return "the cookie page did not start"
            try:
                if got["host"] != "127.0.0.1":
                    why = f"cookie page bound to {got['host']}"
                for sub in case["bad"]:
                    if why:
                        break
                    text = cookie_forms(sub["cookies"], rng)[sub["form"]]
                    code, body = post("wrong-token" if sub["wrong_token"] else got["tok"], text)
                    if leaks(body, sub["cookies"]):
                        why = "the reply contains a cookie value"
                    elif gemweb.COOKIES.read_bytes() != before:
                        why = "cookies.json changed after a refused save"
                    elif sub["wrong_token"]:
                        if code != 403:
                            why = f"a save with the wrong token got HTTP {code}"
                    else:
                        j = json.loads(body)
                        missing = [n for n in gemweb.REQUIRED if n not in sub["cookies"]]
                        if j.get("ok") is not False or any(n not in j.get("error", "") for n in missing):
                            why = f"incomplete set {sorted(sub['cookies'])} answered {body[:200]}"
            finally:
                good = case["good"]
                code, body = post(got["tok"], cookie_forms(good["cookies"], rng)[good["form"]])
                th.join(15)
        if why:
            return why
        if th.is_alive() or rc.get("rc") != 0:
            return "the cookie page did not close after a successful save"
        cookies = good["cookies"]
        j = json.loads(body)
        if code != 200 or j.get("ok") is not True or j.get("count") != len(cookies):
            return f"complete set answered {body[:200]}"
        if j.get("report") != [[k, k in cookies] for k in gemweb.IMPORTANT]:
            return f"report {j.get('report')} does not list every important cookie with its present flag"
        if j.get("missing_core") != [k for k in core if k not in cookies]:
            return f"missing_core {j.get('missing_core')}"
        if not saved_as_given(cookies):
            return "cookies.json does not hold the posted cookies"
        if leaks(body + out.getvalue(), cookies):
            return "the reply or the console output contains a cookie value"
        return None

    def gen_page(rng, size):
        bad = []
        for _ in range(8):
            c = gen(rng, size)
            while all(n in c["cookies"] for n in gemweb.REQUIRED) and rng.random() < 0.8:
                c = gen(rng, size)
            c["wrong_token"] = all(n in c["cookies"] for n in gemweb.REQUIRED) or rng.random() < 0.15
            bad.append(c)
        good = gen(rng, size)
        for n in gemweb.REQUIRED:
            good["cookies"].setdefault(n, "s3c" + "".join(rng.choice("abcdef0123456789") for _ in range(16)))
        return {"bad": bad, "good": good, "seed": rng.randint(0, 10 ** 6)}

    prop("B29", "cookie page on 127.0.0.1: incomplete sets and wrong tokens write nothing; a complete "
         "set is saved, the reply lists every important cookie and the missing core ones, no value is "
         "echoed (9 posts per case)", gen_page, page, cases=5)
    gemweb.COOKIES.unlink(missing_ok=True)


# ---------------------------------------------------------------- B30, B39: source checks

def undefined_globals(src):
    top = compile(src, "gemweb.py", "exec")
    defined = {i.argval for i in dis.get_instructions(top) if i.opname in ("STORE_NAME", "STORE_GLOBAL")}
    defined |= set(dir(builtins)) | {"__name__", "__file__", "__doc__", "__qualname__", "__module__",
                                     "__annotations__"}  # a class body with annotations (dataclasses) loads it
    bad, count = set(), 0

    def codes(co):
        yield co
        for k in co.co_consts:
            if hasattr(k, "co_code"):
                yield from codes(k)
    for co in codes(top):
        count += 1
        local = {i.argval for i in dis.get_instructions(co) if i.opname == "STORE_NAME"}
        for ins in dis.get_instructions(co):
            if ins.opname in ("LOAD_GLOBAL", "LOAD_NAME", "LOAD_FROM_DICT_OR_GLOBALS") \
                    and ins.argval not in defined and ins.argval not in local:
                bad.add((co.co_name, ins.argval))
    return bad, count


def b30():
    src = GEMWEB_PY.read_text(encoding="utf-8")
    bad, count = undefined_globals(src)
    single("B30", "every global name loaded by any code object in gemweb.py is defined at module level "
           "or is a builtin", lambda: f"undefined: {sorted(bad)[:8]}" if bad else None, count, "code objects")

    tree = ast.parse(src)
    imports = [(n.lineno, n.end_lineno, [a.asname or a.name.split(".")[0] for a in n.names])
               for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]

    def mutation():
        lines = src.splitlines(keepends=True)
        for lo, hi, names in imports:
            mutant = "".join(lines[:lo - 1] + ["\n"] * (hi - lo + 1) + lines[hi:])
            flagged = {name for _, name in undefined_globals(mutant)[0]}
            if flagged != set(names):
                return f"without the import of {names} the scan flags {sorted(flagged)}"
        return None if len(imports) >= 8 else f"only {len(imports)} top-level imports found"

    single("B30", "the scan is sharp: removing any one top-level import (time included) is flagged as "
           "exactly that missing name", mutation, len(imports), "imports")


def b39():
    files = [GEMWEB_PY] + sorted(HERE.glob("*.py"))

    def run():
        for f in files:
            text = f.read_bytes().decode("utf-8")
            bad = sorted({hex(ord(ch)) for ch in text if ord(ch) < 32 and ch not in "\t\n\r"})
            if bad:
                return f"{f.name} contains control characters {bad}"
        return None

    single("B39", "gemweb.py and every test source hold no NUL or control characters", run, len(files), "files")


# ---------------------------------------------------------------- B31: the prompt is sent as written

def b31():
    d = newdir("b31")
    tokens = ["4K", "1K", "8k", "3840x2160", "red", "kite", "16:9", "ultra", "{x}", "{prompt}", "%s", "{0}", "{}",
              "{prompt!r}", "$1", "\\n", "a\nb", "café", "{{", "}", "aspect ratio 1:1", "GIF", "-s", "2k"]

    def gen(rng, size):
        gif = rng.random() < 0.15
        chat = rng.random() < 0.15
        return {"prompt": " ".join(rng.choice(tokens) for _ in range(rng.randint(1, 2 * size))),
                "direct": rng.random() < 0.5, "size": "native" if gif else rng.choice(list(gemweb.SIZES)),
                "aspect": None if chat else rng.choice([None] + list(gemweb.RESOLUTIONS)),
                "gif": gif and not chat, "chat": chat, "keep": rng.random() < 0.5}

    async def check(case):
        pr = case["prompt"]
        w = World({pr: ["refuse"]})
        c = Client(w)
        with patched(gemweb, "time", Clock(200)):
            saved, failed, notes = await gemweb.generate_jobs(
                [pr], d, keep_chat=case["keep"], aspect=case["aspect"], gif=case["gif"], chat_mode=case["chat"],
                direct=case["direct"], parallel=1, echo=False, size=case["size"], pool=gemweb.SharedPool(c))
        if len(w.sent) != 1:
            return f"{len(w.sent)} generation calls"
        call = w.sent[0]
        # word for word = the no-think template with one numbered line (USER_DECISIONS 14, 15): the prompt
        # once, inside quotes (line breaks as spaces), plus the aspect text when one is set
        want = gemweb.build_batch_message([{"prompt": pr, "aspect": case["aspect"]}]) if case["direct"] else pr
        if call["text"] != want:
            return f"Gemini received {call['text']!r}, expected {want!r}"
        if case["direct"] and (not call["text"].startswith(gemweb.BATCH_PREFIX.format(n=1))
                               or call["text"].count(chr(10)) != 1):
            return "the template no longer holds the prompt on exactly one numbered line"
        tool = None if case["chat"] else {"aspect": case["aspect"], "format": "gif" if case["gif"] else "image"}
        if call["kw"].get("image_tool") != tool or ("image_tool" in call["kw"]) != (tool is not None):
            return f"image_tool was {call['kw'].get('image_tool')}, expected {tool}"
        if set(call["kw"]) - {"image_tool"}:
            return f"unexpected extra arguments {sorted(call['kw'])}"
        return None

    prop("B31", "the text given to generate_content is exactly the prompt, or the no-think template with "
         "the prompt put in once; aspect and format travel in image_tool", gen, check, cases=300)


# ---------------------------------------------------------------- B32: read-back never unsaves a job

def b32():
    def gen(rng, size):
        c = gen_queue(rng, size, max_jobs=6)
        c["verify"] = rng.random() < 0.7
        c["readback"] = [rng.choice(["raise", "none", "text"]) for _ in c["scripts"]]
        c["temporary"] = rng.random() < 0.5
        return c

    async def check(case):
        d = newdir("b32")
        scripts = {f"j{i}": s for i, s in enumerate(case["scripts"])}
        jobs, w = list(scripts), World(scripts)
        rb = dict(zip(jobs, case["readback"]))

        def turns(key, cid, n):
            if rb[key] == "raise":
                raise ConnectionResetError("read back failed")
            return [] if rb[key] == "none" else [[None, ["x", None, f"rendered for {key}, AI generated"]]]
        w.turns = turns
        saved, failed, notes = await rq(make_pool(case["pool"], w), jobs, d, case["parallel"],
                                        verify=case["verify"], temporary=case["temporary"])
        bad = judge_jobs(jobs, scripts, w, saved, failed)
        if bad:
            return bad
        for i, pr in enumerate(jobs, 1):
            files, fl = job_files(saved, i), [f for f in failed if f[0] == i]
            if (len(files) > 0) == (len(fl) > 0) or len(fl) > 1:
                return f"job {i}: {len(files)} saved file(s) and {len(fl)} failure entries"
            if not files:
                continue
            tag = f"job {i}/{len(jobs)}: "
            mine = [x for x in notes if x.startswith(tag) and ("read back" in x or "rendered prompt" in x)]
            side = Path(files[0] + ".prompt.txt")
            if case["verify"] and rb[pr] == "raise":
                if not any("could not read back" in x for x in mine) or side.exists():
                    return f"job {i}: read-back failed but notes are {mine}"
            elif case["verify"] and rb[pr] == "text":
                if not side.exists() or side.read_text(encoding="utf-8") != f"rendered for {pr}" \
                        or not any("identical to yours" in x for x in mine):
                    return f"job {i}: rendered prompt not saved beside the image"
            elif mine or side.exists():
                return f"job {i}: unexpected notes {mine}"
        return None

    prop("B32", "every job is either saved or failed exactly once, never both; a raising read-back "
         "keeps the image and adds a 'could not read back' note", gen, check, cases=150)


# ---------------------------------------------------------------- B34: reference files per call

def b34():
    d = newdir("b34")
    refdir = TMP / "refs"
    refdir.mkdir()
    refs = []
    for i in range(14):
        p = refdir / f"ref {i}.png"
        p.write_bytes(PNG)
        refs.append(str(p))

    def gen(rng, size):
        k = rng.randint(2, 4)
        return {"queues": [{"n": rng.randint(1, 4), "files": [f"ref{qi}_{j}.png" for j in range(rng.randint(0, 3))],
                            "parallel": rng.randint(1, 4)} for qi in range(k)], "shared": rng.random() < 0.6}

    async def check(case):
        w = World(yields=lambda key, k: 1 + len(key) % 4)
        shared = Client(w)
        runs = []
        for qi, q in enumerate(case["queues"]):
            jobs = [f"q{qi}j{i}" for i in range(q["n"])]
            runs.append(rq(shared if case["shared"] else Client(w), jobs, d, q["parallel"], files=list(q["files"])))
        await asyncio.gather(*runs)
        for call in w.sent:
            qi = int(call["key"][1:].split("j")[0])
            want = case["queues"][qi]["files"] or None
            if call["files"] != want:
                return f"job {call['key']} got files {call['files']}, its queue was started with {want}"
        if len(w.sent) != sum(q["n"] for q in case["queues"]):
            return "a job was lost"
        return None

    prop("B34", "run_queue calls running at the same time: each generation receives exactly the file "
         "list of the call that started it", gen, check, cases=100)

    def gen_refs(rng, size):
        n = rng.choice([0, 1, 3, 9, 10, 10, 11, 12, 14])
        chosen = rng.sample(refs, n)
        missing = []
        for i in range(n):
            if rng.random() < (0.15 if n else 0):
                chosen[i] = str(refdir / f"missing {rng.randint(0, 99)}.png")
                missing.append(chosen[i])
        return {"refs": chosen}

    async def check_refs(case):
        got, msg = await validation(refs=case["refs"])
        missing = [r for r in case["refs"] if not Path(r).is_file()]
        if len(case["refs"]) > gemweb.MAX_REFS:
            return None if got == "refused" and "at most 10" in msg else f"{len(case['refs'])} refs: {got} {msg}"
        if missing:
            return None if got == "refused" and msg == f"reference image not found: {missing[0]}" else f"missing ref: {got} {msg}"
        return None if got == "connects" else f"valid refs: {got} {msg}"

    prop("B34", "generate_jobs: more than 10 reference images or a missing file is refused before any "
         "connection; valid lists pass", gen_refs, check_refs, cases=150)


# ---------------------------------------------------------------- B40: only the asked image type counts

def b40():
    d = newdir("b40")
    sentences = ["Here are some pictures I found.", "Sure, here you go!", "These are from the web:\nlook.", ""]

    def gen(rng, size):
        return {"images": [rng.choice(["img", "sub", "other", "other"]) for _ in range(rng.randint(0, 2 + size))],
                "reply": rng.choice(sentences), "none": rng.random() < 0.1}

    async def check(case):
        kinds = {"img": Img, "sub": SubImg, "other": Other}

        def images(key, k, b):
            return None if case["none"] else [kinds[t](f"https://lh3.googleusercontent.com/gg/m{i}") for i, t in enumerate(case["images"])]
        w = World()
        w.images = images
        c = Client(w)
        real = c.generate_content

        async def gc(prompt, **kw):
            out = await real(prompt, **kw)
            out.text = case["reply"]
            return out
        c.generate_content = gc
        saved, failed, notes = await rq(c, ["mix"], d, temporary=False)
        match = 0 if case["none"] else sum(t in ("img", "sub") for t in case["images"])
        if match:
            return None if len(saved) == match and not failed and w.calls["mix"] == 1 else \
                f"{match} matching image(s) but {len(saved)} saved, failed={failed}"
        if saved or len(failed) != 1 or "no image generated" not in failed[0][2]:
            return f"no matching image: saved={len(saved)} failed={failed}"
        flat = case["reply"].strip().replace("\n", " ")
        if flat and (flat not in failed[0][2] or w.calls["mix"] != 1):
            return f"reply text missing from the failure or {w.calls['mix']} calls: {failed[0][2]!r}"
        if not flat and w.calls["mix"] != gemweb.GEN_ATTEMPTS:
            return f"empty reply: {w.calls['mix']} calls"
        return None

    prop("B40", "only images of the asked type are saved; with none the job fails as 'no image "
         "generated' with the reply text and one generation", gen, check, cases=200)


# ---------------------------------------------------------------- B42: what the review of the speed pass found

def b42():
    odd = ["\u732b\u3068\u72ac", "M\u00fcller caf\u00e9", "\u043a\u043e\u0442", "a\u2028b", "a\u2029b", "x\x85y",
           "\ud800", "tail\udfff", "plain", "\U0001f600", 'q"uote\\', "new\nline", "\x00\x1f", "\r", "\x0b\x0c\x1c\x1e"]
    cut = set("\x85\u2028\u2029")

    def gen_log(rng, size):
        return {"prompt": "".join(rng.choice(odd) for _ in range(1 + size))}

    def check_log(case):
        gemweb.RUN_LOG.unlink(missing_ok=True)
        entry = {"prompt": case["prompt"], "n": 1}
        gemweb.run_log(entry)
        gemweb.run_log({"prompt": "second"})
        text = gemweb.RUN_LOG.read_bytes().decode("utf-8")  # raises when a lone surrogate reached the file
        lines = text.splitlines()  # splits at U+0085, U+2028 and U+2029 too, as a log reader may
        if len(lines) != 2 or not text.endswith("\n"):
            return f"2 entries became {len(lines)} lines"
        if json.loads(lines[0]) != entry:
            return f"the line does not read back as the entry: {lines[0]!r}"
        plain = [ch for ch in case["prompt"] if ord(ch) > 0x9f and ch not in cut and not 0xd800 <= ord(ch) <= 0xdfff]
        if any(ch not in lines[0] for ch in plain):
            return f"non-ASCII text was escaped, the log no longer reads as written: {lines[0]!r}"
        return None

    prop("B42", "run_log: one entry is one line that reads back exactly; other languages stay readable, only "
         "U+0085, U+2028, U+2029 and lone surrogates are escaped", gen_log, check_log, cases=200)

    def local_error():
        async def fake(*a, **k):
            raise gemweb.LocalError("cannot use the output folder X: denied")
        err = io.StringIO()
        with patched(gemweb, "generate_jobs", fake), patched(gemweb, "log", REAL_LOG), contextlib.redirect_stderr(err):
            code = asyncio.run(gemweb.gen(["some prompt"]))
        lines = err.getvalue().splitlines()
        return None if code == 1 and lines == ["[gemweb] FAILED: cannot use the output folder X: denied"] else \
            f"exit code {code}, stderr {lines}"

    single("B42", "gen: an output folder that cannot be made after sign-in is one FAILED line and exit code 1, "
           "not a traceback", local_error)

    def fairness():
        slots = gemweb.SLOT_DIR
        slots.mkdir(parents=True, exist_ok=True)
        for p in slots.glob("waiting.*"):
            p.unlink()
        other, mine = slots / "waiting.999999999", slots / f"waiting.{os.getpid()}"
        sleeps = []

        async def rec(delay, result=None):
            sleeps.append(delay)
            await REAL_SLEEP(0)

        def aged(path, age):
            path.touch()
            t = time.time() - age
            os.utime(path, (t, t))

        async def enter():
            del sleeps[:]
            async with gemweb.account_slot():
                return list(sleeps)

        async def run():
            if await enter() != [] or list(slots.glob("waiting.*")):
                return f"nobody waits, yet it slept {sleeps} or left a waiting file"
            aged(other, 0)
            if await enter() != [0.3]:
                return f"another process waits for a slot: expected one 0.3 s yield before taking one, got {sleeps}"
            aged(other, 5)
            if await enter() != [] or not other.exists():
                return f"a waiting file 5 s old is no waiter any more: slept {sleeps}, kept {other.exists()}"
            aged(other, 120)
            if await enter() != [] or other.exists():
                return f"a waiting file left by a killed process (120 s old) was not cleared: {sleeps}"
            aged(mine, 0)
            if await enter() != []:
                return f"yielded to its own waiting file: {sleeps}"
            mine.unlink()
            held = [gemweb.FileLock(slots / f"slot{i}.lock") for i in range(gemweb.MAX_PARALLEL)]
            if not all(h.try_acquire() for h in held):
                return "could not take the four slots"
            try:
                for end in ("slot", "cancel"):
                    del sleeps[:]
                    slot = gemweb.account_slot()
                    task = asyncio.ensure_future(slot.__aenter__())
                    for _ in range(12):
                        await REAL_SLEEP(0)
                    fresh = mine.exists() and abs(time.time() - mine.stat().st_mtime) < 1
                    if not fresh or not sleeps or set(sleeps) != {0.25}:
                        return f"a waiter keeps no fresh waiting file, or does not poll every 0.25 s: {fresh} {sleeps[:4]}"
                    if end == "slot":
                        held[2].release()
                        await asyncio.wait_for(task, 5)
                        got = slot.lock.path.name
                        await slot.__aexit__(None, None, None)
                        if got != "slot2.lock" or not held[2].try_acquire():
                            return f"the waiter did not take and give back the freed slot: {got}"
                    else:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    if mine.exists():
                        return f"the waiting file stays behind after the wait ended ({end})"
            finally:
                for h in held:
                    h.release()
            return None
        with patched(asyncio, "sleep", rec):
            return asyncio.run(run())

    single("B42", "account slots: a process yields 0.3 s to another process that waits (fresh waiting file), "
           "never otherwise; a waiter keeps its own file fresh and removes it when the wait ends", fairness, 8, "cases")

    def handover():
        import importlib
        import urllib.request
        only = ("OSID", "__Secure-OSID", "COMPASS")
        base = {PSID: "A", TS: "t0", "OSID": "o", "__Secure-OSID": "so", "COMPASS": "c", "SID": "s"}
        real = importlib.import_module("gemini_webapi.client").GeminiClient

        class Offline(real):  # the library's own cookie jar and cookie setter, with no HTTP session behind them
            _live_client = None
        a, b = Offline(cookies=base), Offline(cookies=base)
        a._running = b._running = True

        def sent(client, url):
            req = urllib.request.Request(url)
            client.cookies.jar.add_cookie_header(req)  # the standard library's own matching rules
            return dict(p.strip().split("=", 1) for p in (req.get_header("Cookie") or "").split(";") if p.strip())
        chat, pics = "https://gemini.google.com/app", "https://lh3.google.com/rd-gg/x"
        before = sent(b, pics)
        if any(n in before for n in only) or not all(n in sent(b, chat) for n in only):
            return f"premise: the library scopes {only} to gemini.google.com; the image host got {sorted(before)}"

        async def rotate(live, base_psid=None, **kw):  # Google answers with a new PSIDTS and a new COMPASS
            a.cookies.set(TS, "t1", domain=".google.com")
            a.cookies.set("COMPASS", "c2", domain="gemini.google.com")
            return "t1"
        write_cookies({PSID: "A", TS: "t0"})
        RM.get_cookies_cache_path(None, base_psid="A").unlink(missing_ok=True)
        gemweb.ROTATE_MARK.unlink(missing_ok=True)
        with patched(RM, "rotate_1psidts", rotate):
            got = asyncio.run(gemweb.refresh_session([a, b], "A"))
        gemweb.ROTATE_MARK.unlink(missing_ok=True)
        to_pics, to_chat = sent(b, pics), sent(b, chat)
        if got is not True or to_pics.get(TS) != "t1" or to_chat.get(TS) != "t1":
            return f"the rotated PSIDTS did not reach the second connection: {got} {to_pics} {to_chat}"
        leaked = sorted(n for n in only if n in to_pics)
        if leaked:
            return f"after the hand-over the second connection sends {leaked} to the image host {pics}"
        if any(to_chat.get(n) != base[n] for n in only):
            return f"the Gemini-only cookies of the second connection changed: {to_chat}"
        return None

    single("B42", "refresh_session with real library clients: the hand-over gives the rotated PSIDTS to the other "
           "connection and never re-scopes OSID, __Secure-OSID or COMPASS to the image hosts", handover)


# ---------------------------------------------------------------- run

PROPS = [b01, b02, b03, b04, b05, b06, b07, b08, b09, b10, b11, b12, b13, b14, b15, b16, b17, b18, b19, b20,
         b21, b22, b23, b24, b25, b27, b28, b29, b30, b31, b32, b33, b34, b36, b37, b38, b39, b40, b42]


def main():
    only = [a.upper() for a in sys.argv[1:]]
    timings = []
    try:
        for fn in PROPS:
            if only and fn.__name__.upper() not in only:
                continue
            t0 = time.monotonic()
            try:
                fn()
            except Exception as e:
                record(False, fn.__name__.upper(), f"test harness error: {_why(e)}", 0)
            timings.append((time.monotonic() - t0, fn.__name__))
    finally:
        gemweb.log = REAL_LOG
        for _ in range(5):
            shutil.rmtree(TMP, ignore_errors=True)
            if not TMP.exists():
                break
            time.sleep(0.2)
    slow = ", ".join(f"{n} {s:.1f}s" for s, n in sorted(timings, reverse=True)[:5])
    print(f"seed {SEED}, {time.monotonic() - T_START:.1f}s total (slowest: {slow})"
          + ("" if not TMP.exists() else f", temp folder not removed: {TMP}"))
    failed = [line for ok, _, line in RESULTS if not ok]
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
