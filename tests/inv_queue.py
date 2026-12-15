#!/usr/bin/env python3
"""Invariant checks for gemweb's queue, retries, errors, downloads, originals and pool (Q01 to Q26).

Run with the vetted venv python and -I:
    <the library's venv python> -I inv_queue.py

Fake clients only: no network, no real cookies, no real private folder. Every check prints one
line: PROVED (exhaustive), HELD (property or model), COUNTEREXAMPLE (ran and observed) or
UNVERIFIED. A counterexample is a finding about gemweb.py, kept here on purpose. Exit code 1 when
any counterexample exists.
"""
import asyncio
import builtins
import collections
import inspect
import io
import itertools
import json
import os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time as _time
import traceback
import types
import urllib.parse
import uuid
from pathlib import Path

GEMWEB_DIR = str(Path(__file__).resolve().parent.parent)  # the gemweb folder this test belongs to
# ---------------------------------------------------------------- isolation (before importing gemweb)
_SCRATCH = Path(os.environ.get("GEMWEB_INV_SCRATCH")
                or Path(tempfile.gettempdir()) / "gemweb_inv_queue")
try:
    _SCRATCH.mkdir(parents=True, exist_ok=True)
except OSError:
    _SCRATCH = Path(tempfile.mkdtemp(prefix="gemweb_inv_queue_"))
RUN = _SCRATCH / f"run_{os.getpid()}_{uuid.uuid4().hex[:10]}"
PRIV = RUN / "private"
PRIV.mkdir(parents=True)
os.environ["GEMWEB_PRIVATE"] = str(PRIV)
os.environ.pop("GEMINI_ACCOUNT_INDEX", None)  # with_authuser must leave URLs alone by default
sys.path.insert(0, GEMWEB_DIR)
import gemweb  # noqa: E402

assert Path(gemweb.PRIVATE) == PRIV and ".gemini_webapi_private" not in str(gemweb.PRIVATE)
try:  # the library logs parser debug lines through loguru: keep the output to one line per invariant
    from loguru import logger as _lg
    _lg.remove()
except Exception:
    pass

import gemini_webapi  # noqa: E402
from gemini_webapi import constants as GC  # noqa: E402
from gemini_webapi.exceptions import (APIError, AuthError, GeminiError, ImageGenerationError,  # noqa: E402
                                      ModelInvalidError, TemporarilyBlockedError,
                                      UsageLimitExceededError)
from gemini_webapi.exceptions import TimeoutError as GemTimeout  # noqa: E402


class _NoRealClient:
    def __init__(self, *a, **k):
        raise AssertionError("a real GeminiClient must never be built in this test")


gemini_webapi.GeminiClient = _NoRealClient
REFRESH_CALLS = []


async def _no_refresh(clients, base_psid, force=False):
    REFRESH_CALLS.append(len(clients))
    return False


REAL_REFRESH = gemweb.refresh_session
gemweb.refresh_session = _no_refresh

# ---------------------------------------------------------------- fast, virtual time
REAL_SLEEP = asyncio.sleep


class CLOCK:
    offset = 0.0
    sleeps = []    # asyncio.sleep durations asked for by gemweb
    tsleeps = []   # time.sleep durations asked for by gemweb (these block the event loop for real)


async def fast_sleep(t=0, *a, **k):
    CLOCK.sleeps.append(t)
    CLOCK.offset += max(0.0, float(t))
    await REAL_SLEEP(0)


asyncio.sleep = fast_sleep  # gemweb calls asyncio.sleep through the module; the fakes use REAL_SLEEP


class TimeShim:
    def __getattr__(self, name):
        return getattr(_time, name)

    def monotonic(self):
        return _time.monotonic() + CLOCK.offset

    def sleep(self, t):
        CLOCK.tsleeps.append(t)
        CLOCK.offset += max(0.0, float(t))


gemweb.time = TimeShim()
LOGS = []
REAL_LOG = gemweb.log
gemweb.log = LOGS.append
REAL_FSYNC = os.fsync
os.fsync = lambda fd: None  # speed only; Q09 injects its own
ORIG = {n: getattr(gemweb, n) for n in (
    "store", "atomic_write", "log", "run_log", "GEN_ATTEMPTS", "DL_ATTEMPTS", "JOB_TIMEOUT", "SLOT_DIR",
    "GIF_WAIT", "Pool", "run_queue", "RUN_LOG", "fetch_gifs", "fetch_original", "download")}
ORIG_OS = {"fsync": os.fsync, "replace": os.replace}
ORIG_STD = (sys.stdout, sys.stderr)
ORIG_GC = gemini_webapi.GeminiClient
ORIG_ASPECTS = GC.IMAGE_ASPECTS
ORIG_GIF_DEFAULTS = gemweb.fetch_gifs.__defaults__


def restore():
    for n, v in ORIG.items():
        setattr(gemweb, n, v)
    for n, v in ORIG_OS.items():
        setattr(os, n, v)
    if "print" in vars(gemweb):
        del gemweb.print
    sys.stdout, sys.stderr = ORIG_STD
    gemini_webapi.GeminiClient = ORIG_GC
    GC.IMAGE_ASPECTS = ORIG_ASPECTS
    gemweb.fetch_gifs.__defaults__ = ORIG_GIF_DEFAULTS
    os.environ.pop("GEMINI_ACCOUNT_INDEX", None)
    G.active = G.peak = 0
    G.events = []


# ---------------------------------------------------------------- fakes
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def jpg(tag=b"", n=2000):
    return b"\xff\xd8\xff\xe0" + bytes(tag) + b"\0" * n


def jpg_dims(w, h, n=2000):
    return (bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffc0001108")
            + h.to_bytes(2, "big") + w.to_bytes(2, "big") + b"\x03" + b"\0" * n)


def png_dims(w, h, n=2000):
    return PNG_MAGIC + b"\0\0\0\rIHDR" + struct.pack(">II", w, h) + b"\0" * n


JPG = jpg()
PNG = PNG_MAGIC + b"\0" * 2000
GIF = b"GIF89a" + b"\0" * 2000
WEBP = b"RIFF\0\0\0\0WEBP" + b"\0" * 2000
HTML = b"<html>sign in</html>" * 100
GOOD = "https://lh3.googleusercontent.com/gg/good=s1024-rj"
BAD = "https://lh3.googleusercontent.com/gg/BAD=s1024-rj"


class Img:
    def __init__(s, url=GOOD):
        s.url = url


class Out:
    def __init__(s, imgs=(), text="", cid="c_t", metadata=None):
        s.images, s.text = list(imgs), text
        s.metadata = [cid] if metadata is None else metadata


class Resp:
    def __init__(s, code, body):
        s.status_code, s.content = code, body


class RpcResp:
    def __init__(s, text):
        s.text = text


def rpc_text(rpcid, inner):
    """A batchexecute style answer whose first part carries `inner` as JSON text at index 2."""
    return json.dumps([["wrb.fr", rpcid, json.dumps(inner) if inner is not None else None]])


def default_route(u):
    return Resp(404, b"") if "/BAD" in u else Resp(200, JPG)


class Live:
    def __init__(s, route=None):
        s.route, s.urls = route or default_route, []

    async def get(s, url, headers=None):
        s.urls.append(url)
        await REAL_SLEEP(0)
        r = s.route(url)
        if inspect.isawaitable(r):
            r = await r
        if isinstance(r, BaseException):
            raise r
        return r


class G:
    active = 0
    peak = 0
    events = []


class Client:
    """behave(prompt, k) says what the k-th generate call for that prompt does:
    'ok', 'ok2', 'refuse', 'empty', 'hiccup', 'dlfail', an Out, an exception or a zero-arg factory."""
    n = 0

    def __init__(s, behave=None, route=None, yields=1):
        Client.n += 1
        s.name = f"c{Client.n}"
        s.behave = behave or (lambda p, k: "ok")
        s.calls = collections.Counter()
        s.total = s.active = s.max_active = s.closed = s.inits = 0
        s._running = True
        s.deleted, s.temps, s.cids, s.kw = [], [], [], []
        s._live_client = Live(route)
        s.yields = yields

    async def init(s, **kw):
        s.inits += 1
        s._running = True

    async def close(s):
        s.closed += 1
        s._running = False

    async def delete_chat(s, cid):
        s.deleted.append(cid)

    async def generate_content(s, prompt, files=None, model=None, temporary=False, **kw):
        k = s.calls[prompt]
        s.calls[prompt] += 1
        s.total += 1
        s.active += 1
        s.max_active = max(s.max_active, s.active)
        G.active += 1
        G.peak = max(G.peak, G.active)
        s.temps.append(temporary)
        s.kw.append(kw)
        G.events.append(("start", s.name, prompt))
        try:
            for _ in range(s.yields):
                await REAL_SLEEP(0)
            b = s.behave(prompt, k)
            if inspect.isawaitable(b):
                b = await b
            if callable(b):
                b = b()
            if isinstance(b, BaseException):
                try:
                    kind, msg = gemweb.classify(b)
                except Exception:
                    kind, msg = "?", ""
                if kind == "stop":
                    G.events.append(("stopraise", s.name, prompt, msg))
                raise b
            if isinstance(b, Out):
                s.cids.append(b.metadata[0] if b.metadata else None)
                return b
            cid = f"{s.name}_chat{s.total}"
            s.cids.append(cid)
            if b == "ok":
                return Out([Img()], cid=cid)
            if b == "ok2":
                return Out([Img(), Img()], cid=cid)
            if b == "refuse":
                return Out([], "I can't make that image.", cid)
            if b == "empty":
                return Out([], "", cid)
            if b == "hiccup":
                return Out([], "I'm having a hard time fulfilling your request.", cid)
            if b == "dlfail":
                return Out([Img(BAD)], cid=cid)
            raise AssertionError(f"unknown behaviour {b!r}")
        finally:
            s.active -= 1
            G.active -= 1


def scripted(mapping):
    return lambda p, k: (mapping[p][k] if k < len(mapping[p]) else "ok")


def started_pool(clients):
    p = gemweb.Pool(len(clients))
    p.clients = list(clients)
    p.free = asyncio.Queue()
    for c in clients:
        p.free.put_nowait(c)
    return p


_dirn = itertools.count()


def newdir(name):
    return RUN / f"{name}_{next(_dirn)}"


async def rq(pool, jobs, parallel=4, out=None, temporary=True, image_type=Img, **kw):
    kw.setdefault("echo", False)
    try:  # each run starts outside a backoff: a block or usage limit an earlier case tripped is not its business
        gemweb.BACKOFF_FILE.unlink()
    except OSError:
        pass
    return await gemweb.run_queue(pool, jobs, parallel, out or newdir("out"), None, temporary,
                                  image_type, **kw)


def jobidx(path):
    m = re.search(r"_j(\d+)_\d+(?:-\d+)?\.[a-z]+$", Path(path).name)
    return int(m.group(1)) if m else None


def listing(folder):
    return sorted(p.name for p in Path(folder).iterdir()) if Path(folder).exists() else []


def short(x, n=110):
    s = repr(x)
    return s if len(s) <= n else s[:n] + "..."


CHECKS = []


def check(qid):
    def deco(fn):
        CHECKS.append((qid, fn))
        return fn
    return deco


# ================================================================ Q01
@check("Q01")
async def q01():
    FIRST = ["ok", "refuse", "empty", "retry", "stop", "dlfail"]
    conv = {"retry": lambda: GemTimeout("slow"), "stop": lambda: AuthError("expired")}

    def scripts(second):
        out = []
        for a in FIRST:
            out += [(a, b) for b in second] if a in ("empty", "retry") else [(a,)]
        return out

    full, small = scripts(FIRST), scripts(["ok", "retry", "stop"])
    bad, cases = [], 0
    folder = newdir("q01")

    async def case(scr, par):
        nonlocal cases, folder
        cases += 1
        if cases % 400 == 0:
            shutil.rmtree(folder, ignore_errors=True)
            folder = newdir("q01")
        jobs = [f"k{cases}p{i}" for i in range(1, len(scr) + 1)]  # unique stems: no name collisions
        m = {}
        for i, s in enumerate(scr):
            m[jobs[i]] = [("ok2" if (o == "ok" and i % 2 == 0) else conv.get(o, o)) for o in s]
        c = Client(scripted(m))
        try:
            saved, failed, notes = await rq(c, jobs, par, folder)
        except Exception as e:
            bad.append((scr, par, f"raised {type(e).__name__}: {e}"))
            return
        pos = collections.defaultdict(list)
        for k, p in enumerate(saved):
            pos[jobidx(p)].append(k)
        fcount = collections.Counter(f[0] for f in failed)
        why = None
        for i in range(1, len(jobs) + 1):
            ns, nf = len(pos[i]), fcount[i]
            if not ((ns >= 1 and nf == 0) or (ns == 0 and nf == 1)):
                why = f"job {i}: {ns} saved, {nf} failed"
            if ns and pos[i] != list(range(pos[i][0], pos[i][0] + ns)):
                why = f"job {i}: saved paths not contiguous"
        for f in failed:
            if not (isinstance(f, tuple) and len(f) == 3 and f[1] == jobs[f[0] - 1] and isinstance(f[2], str)):
                why = f"bad failed tuple {f!r}"
        if not all(os.path.isfile(p) for p in saved) or set(pos) - set(range(1, len(jobs) + 1)):
            why = "a saved path is missing or belongs to no job"
        if not any("stop" in s for s in scr):  # no queue stop anywhere: the exact outcome is known
            for i, s in enumerate(scr, 1):
                want_ok = s[0] == "ok" or (len(s) == 2 and s[1] == "ok")
                if want_ok != bool(pos[i]):
                    why = f"job {i} script {s}: expected {'saved' if want_ok else 'failed'}"
        if why:
            bad.append((scr, par, why))

    for n in (1, 2):
        for scr in itertools.product(full, repeat=n):
            for par in (1, 2, 3, 4):
                await case(scr, par)
    for scr in itertools.product(small, repeat=3):
        for par in (1, 2, 3, 4):
            await case(scr, par)
    exhaustive = cases
    rnd = random.Random(101)
    for _ in range(600):
        await case(tuple(rnd.choice(full) for _ in range(4)), rnd.randint(1, 4))
    shutil.rmtree(folder, ignore_errors=True)
    if bad:
        return "COUNTEREXAMPLE", f"one terminal state per job broken in {len(bad)} of {cases} schedules; input={short(bad[0], 200)}"
    # the statement has no condition on echo, so also the CLI mode with a stdout that fails (root cause: Q08)

    def pr(*a, **k):
        raise BrokenPipeError(32, "Broken pipe")
    gemweb.print = pr
    c = Client()
    s_e, f_e, _ = await rq(c, ["x"], 1, newdir("q01e"), echo=True)
    restore()
    if s_e and f_e:
        return "COUNTEREXAMPLE", (
            f"a job can end in both states; input=1 job, echo=True, print raises BrokenPipeError: job 1 has "
            f"{len(s_e)} paths in `saved` and {len(f_e)} tuple in `failed` after {c.total} generations (same root "
            f"cause as Q08). With echo=False the invariant held on all {cases} schedules ({exhaustive} exhaustive "
            f"for 1 to 3 jobs x parallel 1 to 4 over ok, refuse, empty, retryable error, stop error, download "
            f"failure per attempt, plus {cases - exhaustive} seeded 4 job schedules): one terminal state per job, "
            f"contiguous paths, 1+ files per success, exact outcome when no stop occurs")
    return "HELD", (f"each job ends saved (1+ contiguous paths) xor failed (one tuple) "
                    f"(model, {cases} cases: {exhaustive} exhaustive schedules for 1 to 3 jobs x parallel 1 to 4, "
                    f"plus {cases - exhaustive} seeded 4 job schedules; assumes nothing escapes `one`, see Q02 and Q08)")


# ================================================================ Q02
def _pending_one_tasks():
    return [t for t in asyncio.all_tasks() if not t.done() and getattr(t.get_coro(), "__name__", "") == "one"]


async def _reap(tasks):
    for t in tasks:
        t.cancel()
    for t in tasks:
        try:
            await t
        except BaseException:
            pass


@check("Q02")
async def q02():
    rnd = random.Random(202)
    pieces = ["a", "Z", " ", "\n", "\t", "\0", "/", "\\", "..", ":", "*", "?", "<", ">", "|", '"', "con", "NUL",
              "é", "ß", "İ", "日本", "\u202e", "\ufeff", "😀", "\U0010ffff", "%s", "{0}", "{prompt}", "=d", "x" * 300]
    errs = [KeyError, RuntimeError, MemoryError, RecursionError, StopAsyncIteration, AssertionError, LookupError,
            ZeroDivisionError, ConnectionResetError, PermissionError, ValueError, TypeError, AttributeError,
            GemTimeout, AuthError, GeminiError, ImageGenerationError, UnicodeError, EOFError, BufferError]
    held = 0
    raised = []
    folder = newdir("q02")
    for case in range(400):
        jobs = ["".join(rnd.choice(pieces) for _ in range(rnd.randint(0, 6))) for _ in range(rnd.randint(1, 3))]
        mode = rnd.choice(["gen", "get", "delete", "none", "rpc"])
        E = rnd.choice(errs)

        def route(u, E=E, mode=mode):
            return E("boom") if mode == "get" and rnd.random() < 0.7 else Resp(200, JPG)
        c = Client((lambda p, k, E=E, mode=mode: E("boom") if mode == "gen" and rnd.random() < 0.7 else "ok"), route)
        if mode == "delete":
            async def dc(cid, E=E):
                raise E("boom")
            c.delete_chat = dc
        try:
            await rq(c, jobs, rnd.randint(1, 4), folder, verify=(mode == "rpc"), temporary=(mode != "rpc"))
            held += 1
        except Exception as e:
            raised.append((jobs, mode, E.__name__, f"{type(e).__name__}: {e}"))
        await _reap(_pending_one_tasks())
    finds = []
    # (a) lone surrogate in a prompt: run_log (gemweb.py 465-466) raises UnicodeEncodeError after the save
    sur = json.loads('"\\ud800"')  # what an MCP client's JSON can deliver
    fa = newdir("q02a")
    c = Client()
    try:
        await rq(c, [sur], 1, fa)
        a_txt = None
    except Exception as e:
        a_txt = (f"(a) jobs=['\\ud800'] (from JSON \"\\ud800\"): run_queue raised {type(e).__name__} from run_log "
                 f"after {len(listing(fa))} image file(s) were already written; the (saved, failed, notes) result is lost")
        finds.append(a_txt)
    # (a2) same input through generate_jobs with a live pool, plus a slow sibling: a job is left running
    c = Client()

    async def slow_behave(p, k):
        if p == "slow":
            await REAL_SLEEP(0.05)
        return "ok"
    c.behave = slow_behave
    try:
        await gemweb.generate_jobs([sur, "slow"], str(newdir("q02a2")), pool=gemweb.SharedPool(c), echo=False, parallel=2)
    except Exception as e:
        left = _pending_one_tasks()
        finds.append(f"(a2) generate_jobs(['\\ud800','slow'], parallel=2) raised {type(e).__name__} "
                     f"(a ValueError, so gen() turns it into a usage error) while {len(left)} sibling job task(s) "
                     f"were still running with {c.active} generation(s) in flight")
        await _reap(left)
    # (b) stderr gone: the real log() raises at 1042, outside the try
    gemweb.log = REAL_LOG
    dead = io.StringIO()
    dead.close()
    sys.stderr = dead
    try:
        await rq(Client(), ["a"], 1, newdir("q02b"))
        b_exc = None
    except Exception as e:
        b_exc = e
    finally:
        sys.stderr = ORIG_STD[1]
        gemweb.log = LOGS.append
    if b_exc is not None:
        finds.append(f"(b) closed stderr: log() at 1042 raised {type(b_exc).__name__} out of run_queue")
    await _reap(_pending_one_tasks())
    # (c) slot folder cannot be created: FileLock.try_acquire mkdir/open (354-355) is outside its try
    blocker = RUN / "q02_blocker"
    blocker.write_bytes(b"x")
    gemweb.SLOT_DIR = blocker / "slots"
    try:
        await rq(Client(), ["a"], 1, newdir("q02c"))
        c_exc = None
    except Exception as e:
        c_exc = e
    finally:
        gemweb.SLOT_DIR = ORIG["SLOT_DIR"]
    if c_exc is not None:
        finds.append(f"(c) slot folder path blocked by a file: {type(c_exc).__name__} escaped account_slot and run_queue")
    await _reap(_pending_one_tasks())
    # (d) outside the stated domain, recorded only: a non str prompt
    try:
        await rq(Client(), [5], 1, newdir("q02d"))
        d_txt = "(d) non str prompt accepted"
    except Exception as e:
        d_txt = f"(d, outside the stated domain) jobs=[5] raises {type(e).__name__} at 1037"
    await _reap(_pending_one_tasks())
    # (e) hostile only: an exception whose __str__ raises makes classify raise inside the handler

    class BadStr(Exception):
        def __str__(self):
            raise RuntimeError("no str")
    try:
        await rq(Client(lambda p, k: BadStr()), ["a"], 1, newdir("q02e"))
        e_txt = "(e) exception with a failing __str__ handled"
    except Exception as e:
        e_txt = f"(e, hostile only) exception with a failing __str__ escapes as {type(e).__name__}"
    await _reap(_pending_one_tasks())
    base = (f"{held}/400 seeded runs with surrogate free unicode prompts and 20 exception types thrown from "
            f"generate_content, GET, delete_chat or the read back RPC returned normally")
    if raised:
        finds.insert(0, f"property run raised: {short(raised[0], 200)}")
    if finds:
        return "COUNTEREXAMPLE", f"run_queue is not total; input=jobs=['\\ud800']; " + " | ".join(finds) + f" | {d_txt} | {e_txt} | {base}"
    return "HELD", f"{base} (property, 400 cases); {d_txt}; {e_txt}"


# ================================================================ Q03
@check("Q03")
async def q03():
    kinds = {
        "ok": "ok", "refuse": "fail", "empty": "retry", "hiccup": "retry", "latehiccup": "fail", "dlfail": "fail",
        "e_timeout": "retry", "e_igen": "retry", "e_api500": "retry", "e_conn": "retry", "e_runtime": "retry",
        "e_asyncto": "retry", "e_value": "fail", "e_model": "fail", "e_auth": "stop", "e_limit": "stop",
        "e_block": "stop", "e_401": "stop", "e_403": "stop", "e_429": "stop"}
    make = {
        "latehiccup": lambda: Out([], "I cannot do that. " * 12 + "Something went wrong, try again later."),
        "e_timeout": lambda: GemTimeout("t"), "e_igen": lambda: ImageGenerationError("parse", status_code=401),
        "e_api500": lambda: APIError("x", status_code=500), "e_conn": lambda: ConnectionResetError("reset"),
        "e_runtime": lambda: RuntimeError("?"), "e_asyncto": lambda: asyncio.TimeoutError(),
        "e_value": lambda: ValueError("v"), "e_model": lambda: ModelInvalidError("m"),
        "e_auth": lambda: AuthError("a"), "e_limit": lambda: UsageLimitExceededError("l"),
        "e_block": lambda: TemporarilyBlockedError("b"), "e_401": lambda: APIError("x", status_code=401),
        "e_403": lambda: APIError("x", status_code=403), "e_429": lambda: APIError("x", status_code=429)}
    names = list(kinds)
    weights = [6 if kinds[n] != "stop" else 1 for n in names]
    rnd = random.Random(303)
    bad, cases, jobs_checked = [], 0, 0
    folder = newdir("q03")
    for case in range(1500):
        cases += 1
        if case % 300 == 299:
            shutil.rmtree(folder, ignore_errors=True)
            folder = newdir("q03")
        gemweb.GEN_ATTEMPTS = ga = rnd.randint(1, 4)
        n = rnd.randint(1, 5)
        jobs = [f"k{case}p{i}" for i in range(1, n + 1)]
        scr = {p: rnd.choices(names, weights, k=ga + 1) for p in jobs}
        c = Client(scripted({p: [make.get(o, o) for o in s] for p, s in scr.items()}))
        gemweb.RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
        gemweb.RUN_LOG.write_text("", encoding="utf-8")
        saved, failed, notes = await rq(c, jobs, rnd.randint(1, 4), folder)
        logged = {e["job"]: e for e in map(json.loads, gemweb.RUN_LOG.read_text(encoding="utf-8").splitlines())}
        skipped = {f[0] for f in failed if f[2].startswith("skipped: ")}
        any_stop = any(kinds[o] == "stop" for s in scr.values() for o in s[:ga])
        for i, p in enumerate(jobs, 1):
            jobs_checked += 1
            calls, why = c.calls[p], None
            if calls > ga:
                why = f"{calls} calls > GEN_ATTEMPTS {ga}"
            if i in skipped:
                if calls != 0 or i in logged:
                    why = f"skipped job made {calls} calls / was logged"
            else:
                if kinds[scr[p][0]] in ("fail", "stop", "ok") and calls != 1:
                    why = f"first outcome {scr[p][0]} but {calls} calls"
                if i not in logged or logged[i].get("tries") != calls:
                    why = f"run log tries {logged.get(i, {}).get('tries')} != calls {calls}"
                if not any_stop:
                    want = next((k + 1 for k, o in enumerate(scr[p][:ga]) if kinds[o] != "retry"), ga)
                    if calls != want:
                        why = f"expected exactly {want} calls, saw {calls}"
            if why:
                bad.append((ga, scr, why))
    shutil.rmtree(folder, ignore_errors=True)
    gemweb.GEN_ATTEMPTS = ORIG["GEN_ATTEMPTS"]
    if bad:
        return "COUNTEREXAMPLE", f"attempt accounting broken in {len(bad)} jobs; input={short(bad[0], 240)}"
    return "HELD", (f"generate calls <= GEN_ATTEMPTS, exactly 1 after a first fail or stop, 0 when skipped, run log "
                    f"tries == calls (property, {cases} cases, {jobs_checked} jobs, GEN_ATTEMPTS 1 to 4, 20 outcome "
                    f"kinds; a hiccup phrase past character 200 is not retried; wire level resends inside the "
                    f"library's own retry decorator are not counted)")


# ================================================================ Q04
@check("Q04")
async def q04():
    reply = "I can't make GIFs of that."

    def gif_client():
        c = Client(lambda p, k: Out([], reply, cid="c_gif"))
        c.polls = 0

        async def be(reqs):
            c.polls += 1
            return RpcResp(rpc_text("hNvQHb", []))
        c._batch_execute = be
        return c

    c = gif_client()
    v0 = CLOCK.offset
    saved, failed, _ = await rq(c, ["a gif"], 1, newdir("q04"), temporary=False,
                                image_tool={"aspect": None, "format": "gif"})
    waited, msg = CLOCK.offset - v0, failed[0][2] if failed else None
    c2 = Client(lambda p, k: Out([], reply, cid="c_img"))
    v0 = CLOCK.offset
    _, failed2, _ = await rq(c2, ["an image"], 1, newdir("q04"), temporary=False,
                             image_tool={"aspect": None, "format": "image"})
    waited2, msg2 = CLOCK.offset - v0, failed2[0][2]
    gemweb.GIF_WAIT = 1  # the default argument was bound at definition time: this changes nothing
    c3 = gif_client()
    v0 = CLOCK.offset
    await rq(c3, ["a gif"], 1, newdir("q04"), temporary=False, image_tool={"aspect": None, "format": "gif"})
    waited3 = CLOCK.offset - v0
    gemweb.GIF_WAIT = ORIG["GIF_WAIT"]
    if msg is None or "can't" not in msg or waited > 30:
        return "COUNTEREXAMPLE", (
            f"GIF refusal is slow and loses the reply; input=Out(images=[], text={reply!r}) with format gif: "
            f"polled the chat {c.polls} times over {waited:.0f} s of queue time (virtual clock), then failed with "
            f"{msg!r}; generate calls={c.total}; the same refusal as an image job failed after {waited2:.0f} s with "
            f"{msg2!r}; patching gemweb.GIF_WAIT=1 still waited {waited3:.0f} s (default bound at 825)")
    return "HELD", f"GIF refusal failed in {waited:.0f} s with the reply text (model, 3 cases)"


# ================================================================ Q05
@check("Q05")
async def q05():
    conv = {"auth": lambda: AuthError("expired"), "limit": lambda: UsageLimitExceededError("limit"),
            "retry": lambda: GemTimeout("slow")}
    auth_msg = gemweb.classify(AuthError("expired"))[1]
    cases = 0
    late = collections.Counter()      # pool kind -> runs with a generation started after the stop
    route = collections.Counter()     # which wait let the late start through
    gemweb.run_log = lambda entry: None  # speed: the run log is not under test here
    mono_bad = []
    first_late = {}
    for scr in itertools.product(["ok", "auth", "limit", "retry"], repeat=4):
        for par in (1, 2, 3, 4):
            for kind in ("shared", 1, 2, 4):
                cases += 1
                jobs = [f"k{cases}p{i}" for i in range(1, 5)]
                m = {p: [conv.get(o, o)] for p, o in zip(jobs, scr)}
                clients = [Client(scripted(m)) for _ in range(1 if kind == "shared" else kind)]
                pool = clients[0] if kind == "shared" else started_pool(clients)
                G.events = []
                saved, failed, notes = await rq(pool, jobs, par, RUN / "q05")
                ev = G.events
                stops = [k for k, e in enumerate(ev) if e[0] == "stopraise"]
                stop_notes = [n for n in notes if n.startswith("queue stopped:")]
                if stops:
                    reason = ev[stops[0]][3]
                    after = [e[2] for e in ev[stops[0] + 1:] if e[0] == "start"]
                    if after:
                        late[kind] += 1
                        first_late.setdefault(kind, (scr, par))
                        before = {e[2] for e in ev[:stops[0]] if e[0] == "start"}
                        if any(a not in before for a in after):
                            route["first start after waiting for a client (1039)"] += 1
                        if any(a in before for a in after):
                            route["regeneration after the retry delay (1059)"] += 1
                    skips = {f[2] for f in failed if f[2].startswith("skipped: ")}
                    if stop_notes != [f"queue stopped: {reason}"] or notes[-1] != stop_notes[0] \
                            or skips - {f"skipped: {reason}"}:
                        mono_bad.append((scr, par, kind, notes))
                elif stop_notes:
                    mono_bad.append((scr, par, kind, notes))
    shutil.rmtree(RUN / "q05", ignore_errors=True)
    # smallest counterexample 1: a pool with fewer clients than the gate (jobs wait at pool.acquire, line 1039)
    c = Client(scripted({"p1": [conv["auth"]], "p2": ["ok"], "p3": ["ok"], "p4": ["ok"]}))
    s1, f1, _ = await rq(started_pool([c]), ["p1", "p2", "p3", "p4"], 4, newdir("q05a"))
    cx1 = (c.total, len(s1), sum(f[2].startswith("skipped") for f in f1))
    # smallest counterexample 2: a job sitting in its retry delay (1057-1060) regenerates after the stop
    c = Client(scripted({"p1": [conv["retry"], "ok"], "p2": [conv["auth"]]}))
    G.events = []
    s2, f2, _ = await rq(c, ["p1", "p2"], 2, newdir("q05b"))
    k = next(i for i, e in enumerate(G.events) if e[0] == "stopraise")
    cx2 = [e[2] for e in G.events[k + 1:] if e[0] == "start"]
    mono = "the reason is set once and never changes" if not mono_bad else f"MONOTONIC PART BROKEN {short(mono_bad[0])}"
    if late or cx1[0] != 1 or cx2 or mono_bad:
        return "COUNTEREXAMPLE", (
            f"generations start after the queue stop; input=Pool of 1 client, parallel=4, 4 jobs, script "
            f"[AuthError, ok, ok, ok]: {cx1[0]} generate calls, {cx1[1]} files saved, {cx1[2]} skipped (expected 1 "
            f"call, 3 skipped); second route: shared client, parallel=2, script job1=[timeout, ok] job2=[AuthError]: "
            f"job(s) {cx2} generated again after the stop, saved={len(s2)}; model of {cases} schedules (4 jobs x "
            f"{{ok, auth, limit, retry}} x parallel 1 to 4 x pool {{shared, 1, 2, 4}}): late starts in "
            f"{dict(late)} runs per pool kind, by route {dict(route)}; {mono}")
    return "HELD", f"no generation starts after the stop and {mono} (model, {cases} cases)"


# ================================================================ Q06
def _mk(cls):
    """Build an instance of an exception class without knowing its signature."""
    special = {
        "UnicodeEncodeError": lambda: UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed"),
        "UnicodeDecodeError": lambda: UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        "UnicodeTranslateError": lambda: UnicodeTranslateError("x", 0, 1, "bad"),
        "ExceptionGroup": lambda: ExceptionGroup("g", [ValueError("v")]),
        "JSONDecodeError": lambda: json.JSONDecodeError("bad", "doc", 0),
        "IncompleteReadError": lambda: asyncio.IncompleteReadError(b"", 5),
        "LimitOverrunError": lambda: asyncio.LimitOverrunError("m", 1),
        "CalledProcessError": lambda: subprocess.CalledProcessError(1, "cmd"),
        "TimeoutExpired": lambda: subprocess.TimeoutExpired("cmd", 1),
    }
    if cls.__name__ in special:
        try:
            return special[cls.__name__]()
        except Exception:
            pass
    for args in (("x",), (), ("x", "y"), (1, "x"), ("x", 1, None)):
        try:
            return cls(*args)
        except Exception:
            continue
    return None


def _oracle(e):
    """The table of invariant Q06, written as an ordered rule list (OSError and curl before ValueError)."""
    hic = re.compile(r"hard time fulfilling|something went wrong|try again later", re.I)
    rules = [
        (lambda: isinstance(e, (AuthError, UsageLimitExceededError, TemporarilyBlockedError, gemweb.QueueStop)), "stop"),
        (lambda: isinstance(e, ModelInvalidError), "fail"),
        (lambda: isinstance(e, gemweb.NoImage), None),
        (lambda: isinstance(e, gemweb.DownloadError), "fail"),
        (lambda: isinstance(e, (GemTimeout, asyncio.TimeoutError, TimeoutError)), "retry"),
        (lambda: isinstance(e, ImageGenerationError), "retry"),
        (lambda: isinstance(e, APIError), None),
        (lambda: isinstance(e, OSError) or type(e).__module__.startswith("curl_cffi"), "retry"),
        (lambda: isinstance(e, ValueError), "fail"),
    ]
    for cond, kind in rules:
        if cond():
            if kind:
                return kind
            if isinstance(e, gemweb.NoImage):
                return "retry" if (not e.reply or hic.search(e.reply)) else "fail"
            return "stop" if getattr(e, "status_code", None) in (401, 403, 429) else "retry"
    return "retry"


@check("Q06")
async def q06():
    import concurrent.futures
    import socket
    import ssl
    classes = {v for v in vars(builtins).values() if isinstance(v, type) and issubclass(v, Exception)}
    import gemini_webapi.exceptions as GE
    classes |= {v for v in vars(GE).values() if isinstance(v, type) and issubclass(v, Exception)}
    classes |= {gemweb.QueueStop, gemweb.NoImage, gemweb.DownloadError, asyncio.TimeoutError,
                asyncio.InvalidStateError, asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                asyncio.QueueEmpty, asyncio.QueueFull, concurrent.futures.TimeoutError, json.JSONDecodeError,
                io.UnsupportedOperation, socket.timeout, socket.gaierror, socket.herror, ssl.SSLError,
                ssl.SSLCertVerificationError, subprocess.CalledProcessError, subprocess.TimeoutExpired,
                struct.error, re.error, shutil.Error, shutil.SameFileError}
    curl_n = 0
    try:
        import curl_cffi.requests.exceptions as CE
        import curl_cffi.curl as CC
        extra = {v for m in (CE, CC) for v in vars(m).values()
                 if isinstance(v, type) and issubclass(v, Exception) and v.__module__.startswith("curl_cffi")}
        curl_n = len(extra)
        classes |= extra
    except Exception:
        pass
    instances, unbuilt = [], []
    for cls in sorted(classes, key=lambda c: (c.__module__, c.__qualname__)):
        if cls is gemweb.NoImage:
            continue
        e = _mk(cls)
        (instances if e is not None else unbuilt).append(e if e is not None else cls.__name__)
    for code in list(range(100, 600)) + [None, 0, -1, 401.0, "401", True]:
        instances.append(APIError("x", status_code=code))
        instances.append(ImageGenerationError("x", status_code=code))
    for reply in ["", None, "I can't create that.", "I'm having a hard time fulfilling your request.",
                  "SOMETHING WENT WRONG", "Please Try Again Later.", "x" * 200, "hard  time fulfilling", " ",
                  "try again", "A" * 199 + "try again later"[:1]]:
        instances.append(gemweb.NoImage(reply))
    for text in ["", "why", "x" * 5000, "\ud800"]:
        instances.append(gemweb.QueueStop(text))
        instances.append(asyncio.TimeoutError(text) if text else asyncio.TimeoutError())
    bad, dual = [], []
    for e in instances:
        try:
            r1, r2 = gemweb.classify(e), gemweb.classify(e)
        except Exception as x:
            bad.append((type(e).__name__, f"classify raised {type(x).__name__}"))
            continue
        if not (isinstance(r1, tuple) and len(r1) == 2 and r1[0] in ("stop", "retry", "fail")
                and isinstance(r1[1], str)) or r1 != r2:
            bad.append((type(e).__name__, r1))
        elif r1[0] != _oracle(e):
            bad.append((type(e).__name__, f"{r1[0]} != table {_oracle(e)}"))
        if isinstance(e, ValueError) and (isinstance(e, OSError) or type(e).__module__.startswith("curl_cffi")) \
                and not isinstance(e, (GemTimeout, TimeoutError)):
            dual.append(f"{type(e).__name__}={r1[0]}")
    facts = [
        gemweb.classify(asyncio.TimeoutError()) == ("retry", "timed out: "),
        gemweb.classify(gemweb.QueueStop("")) == ("stop", ""),
        gemweb.classify(ImageGenerationError("x", status_code=401))[0] == "retry",
        gemweb.classify(UnicodeEncodeError("utf-8", "\ud800", 0, 1, "x"))[0] == "fail",
        gemweb.classify(json.JSONDecodeError("b", "d", 0))[0] == "fail",
        gemweb.classify(APIError("x", status_code=401.0))[0] == "stop",
        gemweb.classify(APIError("x", status_code="401"))[0] == "retry",
    ]
    if bad or not all(facts):
        return "COUNTEREXAMPLE", f"classify table broken; input={short(bad[:3], 240)} facts={facts}"
    return "PROVED", (
        f"classify returns (stop|retry|fail, str), twice the same, and matches the ordered table "
        f"(exhaustive, {len(instances)} cases: {len(classes) - 1 - len(unbuilt)} exception classes incl. every builtin, "
        f"{curl_n} curl_cffi and all 8 library classes, APIError and ImageGenerationError x status 100..599 and 6 odd "
        f"codes, 11 NoImage replies; {len(unbuilt)} classes could not be instantiated: {unbuilt}). The table needs "
        f"OSError and curl_cffi ahead of ValueError: classes that are both go to retry ({', '.join(sorted(set(dual)))}). "
        f"Confirmed facts: empty timeout gives 'timed out: ' (the 'no answer' fallback is dead), QueueStop('') gives "
        f"an empty stop reason, ImageGenerationError 401 retries, status 401.0 stops, status '401' retries. Not in "
        f"scope: an exception whose __str__ raises makes classify raise (see Q02 e)")


# ================================================================ Q07
def _read_back_client(c, text="a kite"):
    async def be(reqs):
        return RpcResp(rpc_text("hNvQHb", [[None, [text + gemweb.AI_TAG]]]))
    c._batch_execute = be
    return c


@check("Q07")
async def q07():
    os_classes = sorted({v for v in vars(builtins).values() if isinstance(v, type) and issubclass(v, OSError)},
                        key=lambda c: c.__name__)
    regen = collections.defaultdict(list)   # injection point -> classes that caused a second generation
    quiet = collections.defaultdict(list)
    cases = 0
    msg_enospc = None
    for cls in os_classes:
        for point in ("store", "sidecar", "print"):
            cases += 1
            c = _read_back_client(Client())
            exc = cls(28, "No space left on device")
            if point == "store":
                def boom(folder, stem, data, exc=exc):
                    raise exc
                gemweb.store = boom
            elif point == "sidecar":
                def aw(path, data, exc=exc):
                    if str(path).endswith(".prompt.txt"):
                        raise exc
                    return ORIG["atomic_write"](path, data)
                gemweb.atomic_write = aw
            else:
                def pr(*a, exc=exc, **k):
                    raise exc
                gemweb.print = pr
            try:
                saved, failed, notes = await rq(c, ["a kite"], 1, newdir("q07"), temporary=False,
                                                verify=(point == "sidecar"), echo=(point == "print"))
            finally:
                restore()
            (regen if c.total > 1 else quiet)[point].append(cls.__name__)
            if cls is OSError and point == "store":
                msg_enospc = (c.total, failed[0][2] if failed else None)
    # programming errors and a fully real local failure
    extra = {}
    c = Client(lambda p, k: Out([Img(None)]))
    await rq(c, ["x"], 1, newdir("q07"))
    extra["img.url is None (TypeError at 849)"] = c.total

    class NoUrl:
        pass
    c = Client(lambda p, k: Out([NoUrl()]))
    await rq(c, ["x"], 1, newdir("q07"), image_type=NoUrl)
    extra["image without a url attribute (AttributeError)"] = c.total
    gone = newdir("q07gone")

    def vanish(p, k):
        shutil.rmtree(gone, ignore_errors=True)  # the user (or a cleaner) removes the output folder mid run
        return "ok"
    c = Client(vanish)
    s_g, f_g, _ = await rq(c, ["x"], 1, gone)
    extra["output folder deleted while generating (real FileNotFoundError in store, nothing patched)"] = c.total
    cases += 3
    n_regen = sum(len(v) for v in regen.values())
    if n_regen or any(v > 1 for v in extra.values()):
        return "COUNTEREXAMPLE", (
            f"local failures trigger a second paid generation; input=store raises OSError(28, 'No space left on "
            f"device'): generate_content called {msg_enospc[0]} times, reported as {msg_enospc[1]!r}; of {cases} "
            f"cases ({len(os_classes)} builtin OSError classes x store, sidecar write, print, plus 3 others) "
            f"{n_regen} regenerated: store {len(regen['store'])}/{len(os_classes)}, sidecar "
            f"{len(regen['sidecar'])}/{len(os_classes)}, print {len(regen['print'])}/{len(os_classes)}; "
            f"generate calls for the others: {extra}; f_gone={short(f_g[0][2] if f_g else None, 90)}")
    return "HELD", f"no local failure caused a second generation (property, {cases} cases)"


# ================================================================ Q08
@check("Q08")
async def q08():
    # (1) the reader of stdout went away
    def pr(*a, **k):
        raise BrokenPipeError(32, "Broken pipe")
    gemweb.print = pr
    c = Client()
    d1 = newdir("q08")
    s1, f1, _ = await rq(c, ["x"], 1, d1, echo=True)
    restore()
    r1 = (c.total, len(s1), len(f1), len(listing(d1)))
    # (2) real print, stdout redirected with a strict cp1252 encoder, output folder with CJK characters
    d2 = RUN / "q08_\u51fa\u529b"
    sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    c2 = Client()
    try:
        s2, f2, _ = await rq(c2, ["x"], 1, d2, echo=True)
    finally:
        sys.stdout = ORIG_STD[0]
    r2 = (c2.total, len(s2), len(f2), len(listing(d2)), f2[0][2][:60] if f2 else None)
    # (3) control: echo off
    c3 = Client()
    s3, f3, _ = await rq(c3, ["x"], 1, newdir("q08"), echo=False)
    both1 = bool(s1) and bool(f1)
    both2 = bool(s2) and bool(f2)
    if both1 or both2 or r1[0] != 1 or r2[0] != 1:
        return "COUNTEREXAMPLE", (
            f"a failing stdout changes the job outcome; input=echo=True, 1 job, print raises BrokenPipeError: "
            f"generate calls={r1[0]}, saved={r1[1]} paths, failed={r1[2]} (the same job is in both lists), files on "
            f"disk={r1[3]}; with the real print, a strict cp1252 stdout and output folder 'q08_\\u51fa\\u529b': "
            f"generate calls={r2[0]}, saved={r2[1]}, failed={r2[2]} with {r2[4]!r}, files on disk={r2[3]}; control "
            f"with echo=False: saved={len(s3)}, failed={len(f3)}. gen() would exit 2 and report the job as failed")
    return "HELD", "stdout failures do not change the outcome (model, 3 cases)"


# ================================================================ Q09
def _stray(folder, saved):
    names = set(listing(folder))
    ok = {Path(p).name for p in saved}
    ok |= {n + ".prompt.txt" for n in ok}
    return sorted(names - ok)


@check("Q09")
async def q09():
    rnd = random.Random(909)
    base_bad, base_cases = [], 0
    outcomes = ["ok", "ok2", "refuse", "empty", "dlfail", "hiccup", lambda: GemTimeout("t"), lambda: ValueError("v")]
    for case in range(250):
        base_cases += 1
        d = newdir("q09")
        jobs = [f"k{case}p{i}" for i in range(rnd.randint(1, 4))]
        c = _read_back_client(Client(scripted({p: [rnd.choice(outcomes) for _ in range(2)] for p in jobs})))
        saved, failed, _ = await rq(c, jobs, rnd.randint(1, 4), d, temporary=False, verify=rnd.random() < 0.5)
        st = _stray(d, saved)
        missing = [p for p in saved if not os.path.isfile(p)]
        if st or missing:
            base_bad.append((jobs, st, missing))
        shutil.rmtree(d, ignore_errors=True)
    # seeded local faults: fail the Nth os.fsync / os.replace / store call
    leaks = collections.Counter()
    runs = collections.Counter()
    examples = {}
    for case in range(240):
        kind = ["fsync", "replace_perm_once", "replace_perm_always", "replace_oserror", "store"][case % 5]
        nth = rnd.randint(1, 4)
        d = newdir("q09f")
        jobs = [f"k{case}p{i}" for i in range(rnd.randint(1, 3))]
        c = Client(lambda p, k: rnd.choice(["ok", "ok2"]))
        count = {"n": 0}

        def trip():
            count["n"] += 1
            return count["n"] == nth
        if kind == "fsync":
            def fs(fd):
                if trip():
                    raise OSError(28, "No space left on device")
            os.fsync = fs
        elif kind.startswith("replace"):
            real_replace = ORIG_OS["replace"]
            state = {"hit": False}

            def rp(a, b, kind=kind, state=state):
                if kind == "replace_perm_always":
                    if state["hit"] or trip():
                        state["hit"] = True
                        if str(a) == state.setdefault("tmp", str(a)):
                            raise PermissionError(13, "Access is denied")
                elif trip():
                    raise (PermissionError(13, "Access is denied") if kind == "replace_perm_once"
                           else OSError(5, "Input/output error"))
                return real_replace(a, b)
            os.replace = rp
        else:
            def st_(folder, stem, data):
                if trip():
                    raise OSError(28, "No space left on device")
                return ORIG["store"](folder, stem, data)
            gemweb.store = st_
        try:
            saved, failed, _ = await rq(c, jobs, 2, d)
        finally:
            restore()
        runs[kind] += 1
        st = _stray(d, saved)
        if st:
            leaks[kind] += 1
            examples.setdefault(kind, st[:2])
        shutil.rmtree(d, ignore_errors=True)
    # smallest cases, deterministic
    d = newdir("q09a")
    os.fsync = lambda fd: (_ for _ in ()).throw(OSError(28, "No space left on device"))
    gemweb.GEN_ATTEMPTS = 1
    s_a, f_a, _ = await rq(Client(), ["x"], 1, d)
    restore()
    a_left = listing(d)
    d = newdir("q09b")
    n = {"n": 0}

    def st2(folder, stem, data):
        n["n"] += 1
        if n["n"] == 2:
            raise OSError(28, "No space left on device")
        return ORIG["store"](folder, stem, data)
    gemweb.store = st2
    s_b, f_b, _ = await rq(Client(lambda p, k: "ok2"), ["x"], 1, d)
    restore()
    b_all, b_stray = listing(d), _stray(d, s_b)
    d = newdir("q09c")

    def aw(path, data):
        if str(path).endswith(".prompt.txt"):
            raise PermissionError(13, "Access is denied")
        return ORIG["atomic_write"](path, data)
    gemweb.atomic_write = aw
    gemweb.GEN_ATTEMPTS = 1
    s_c, f_c, _ = await rq(_read_back_client(Client()), ["x"], 1, d, temporary=False, verify=True)
    restore()
    c_stray = _stray(d, s_c)
    # blocking cost of the replace retry loop (time.sleep on the event loop)
    CLOCK.tsleeps.clear()
    os.replace = lambda a, b: (_ for _ in ()).throw(PermissionError(13, "Access is denied"))
    try:
        gemweb.atomic_write(RUN / "q09_blocked.bin", b"x")
    except PermissionError:
        pass
    restore()
    blocked = sum(CLOCK.tsleeps)
    # a killed process between the exclusive create and the replace (outside "run_queue returns": recorded only)
    kd = RUN / "q09_kill"
    kd.mkdir()
    code = ("import os, sys; os.environ['GEMWEB_PRIVATE'] = sys.argv[1]; sys.path.insert(0, " + repr(GEMWEB_DIR) + ");"
            "import gemweb; from pathlib import Path; os.replace = lambda a, b: os._exit(9);"
            "gemweb.store(Path(sys.argv[2]), 'img', b'\\xff\\xd8\\xff\\xe0' + b'0' * 900)")
    subprocess.run([sys.executable, "-I", "-c", code, str(PRIV), str(kd)], timeout=60,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    k_left = [(p.name if not p.name.startswith(".") else ".<name>.<pid>.<hex>.tmp", p.stat().st_size)
              for p in sorted(kd.iterdir())]
    if base_bad:
        return "COUNTEREXAMPLE", f"stray files with no fault injected; input={short(base_bad[0], 240)}"
    if leaks or a_left or b_stray or c_stray:
        return "COUNTEREXAMPLE", (
            f"local write faults leave files that are in no list; input=os.fsync raises OSError(28) once, 1 job: "
            f"saved={len(s_a)}, failed={len(f_a)}, left in the folder={[re.sub(r'[0-9a-f]{6}[.]tmp$', '<hex>.tmp', re.sub(r'[.][0-9]+[.]', '.<pid>.', x)) for x in a_left]}; "
            f"store fails on the 2nd image of a 2 image job: folder={b_all}, saved={[Path(x).name for x in s_b]}, "
            f"orphan={b_stray} (the retry stored its first image as '-1'); sidecar write fails: saved={len(s_c)}, "
            f"failed={len(f_c)}, orphan images={len(c_stray)}; seeded faults, runs with stray files per kind: "
            f"{ {k: f'{leaks[k]}/{runs[k]}' for k in runs} }; with no fault {base_cases}/{base_cases} seeded runs "
            f"were clean; a persistent PermissionError in os.replace blocks the event loop for {blocked:.1f} s of "
            f"time.sleep; a process killed inside store leaves {k_left} (name, bytes)")
    return "HELD", f"the folder holds only saved files and sidecars (property, {base_cases + sum(runs.values())} cases)"


# ================================================================ Q10
def _hash(b):
    import hashlib
    return hashlib.sha1(b).hexdigest()


@check("Q10")
async def q10():
    rnd = random.Random(1010)
    d = newdir("q10")
    seen = {}       # path -> content hash at the time it was saved
    bad, cases, files = [], 0, 0
    magics = [b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"RIFFxxxxWEBP"] * 4 + [
        b"GIF89a", b"<html>", b"", b"\x89PNG", b"RIFF", b"%PDF-1.7", b"BM"]

    def body():
        m = rnd.choice(magics)
        n = rnd.choice([0, 100, 480, 481, 800, 800, 3000, 3000])
        return m + bytes(rnd.getrandbits(8) for _ in range(20 - len(m))) + b"\0" * n

    for case in range(500):
        cases += 1
        table = {}

        def route(u):
            if u not in table:
                table[u] = Resp(rnd.choice([200] * 8 + [204, 302, 403, 404, 500]),
                                rnd.choice([body()] * 6 + [None]))
            return table[u]
        size = rnd.choice(["native", "2k", "1k"])
        jobs = [rnd.choice(["same prompt", "con", "nul.txt", "a/b\\c", "..", f"u{case}"])
                for _ in range(rnd.randint(1, 3))]
        c = Client(lambda p, k: rnd.choice(["ok", "ok2"]), route)
        saved, failed, _ = await rq(c, jobs, rnd.randint(1, 4), d, size=size)
        ok_bodies = {_hash(r.content) for r in table.values()
                     if r.status_code == 200 and r.content and gemweb.sniff(r.content)
                     and gemweb.sniff(r.content) != ".gif" and len(r.content) > 500}
        for p in saved:
            files += 1
            why = None
            if p in seen:
                why = "path returned twice"
            elif not os.path.isfile(p):
                why = "missing file"
            else:
                data = Path(p).read_bytes()
                kind = gemweb.sniff(data)
                if kind is None or Path(p).suffix != kind or Path(p).suffix == ".bin":
                    why = f"extension {Path(p).suffix} vs sniff {kind}"
                elif _hash(data) not in ok_bodies:
                    why = "saved bytes were not an accepted response"
                seen[p] = _hash(data)
            if why:
                bad.append((case, p, why))
    changed = [p for p, h in seen.items() if _hash(Path(p).read_bytes()) != h]
    # store() directly: exclusive names, never an overwrite, even for the same stem
    sd = newdir("q10s")
    sd.mkdir()
    stored = {}
    for k in range(300):
        stem = rnd.choice(["same", "same-1", "x", "con"])
        data = rnd.choice([JPG, PNG, GIF, WEBP]) + bytes([k % 256, k // 256])
        path = gemweb.store(sd, stem, data)
        if str(path) in stored or path.read_bytes() != data:
            bad.append(("store", str(path), "reused or wrong bytes"))
        stored[str(path)] = data
    changed += [p for p, data in stored.items() if Path(p).read_bytes() != data]
    # recorded weak spot (the invariant as stated still holds): the original path has no size or GIF check
    weak = {}
    for name, blob in (("8 byte PNG magic only", PNG_MAGIC), ("GIF body for a still image", GIF)):
        s_w, _, _ = await _orig_run(OrigClient(orig=blob), RawImg(n=None))
        weak[name] = [(Path(x).suffix, os.path.getsize(x)) for x in s_w]
    shutil.rmtree(d, ignore_errors=True)
    shutil.rmtree(sd, ignore_errors=True)
    if bad or changed:
        return "COUNTEREXAMPLE", f"a saved file is not a real, uniquely named image; input={short((bad + changed)[0], 240)}"
    return "HELD", (
        f"every saved path exists, sniffs as an image, has the matching extension, is unique and is never "
        f"overwritten (property, {cases} cases with random bodies, status codes and colliding prompts in one folder, "
        f"{files} saved files, plus 300 direct store calls on 4 stems). Recorded weak spot on the original path when "
        f"the entry lists no byte count: saved as (extension, bytes) {weak}; sniff reads magic bytes only")


# ---- helpers shared by the original-download checks (Q10, Q14, Q15, Q18)
ORIG_BODY = b"\xff\xd8\xff\xe0" + b"Q" * 5000


class RawImg:
    def __init__(s, n=len(ORIG_BODY), url=GOOD):
        s.url = url
        s.cid, s.rid, s.rcid = "c_1", "r_1", "rc_1"
        entry = [None, 1, "f.jpg", url, None, "$TOKEN", None, None, None, None, None, "image/jpeg", None, None, None]
        if n is not None:
            entry.append([2720, 1530, n])
        s.raw = [[None, None, None, entry], ["http://googleusercontent.com/image_generation_content/0_1"],
                 None, [24], None, None, None, None, "im_1"]


class OrigClient(Client):
    """A client whose images carry raw entries; the RPC hands out a link, hops lead to `orig`."""

    def __init__(s, orig=ORIG_BODY, rpc_reply=("https://lh3.googleusercontent.com/gg/ORIG",), hop=b"https://lh3.google.com/rd-gg/abc",
                 route=None, img=None, **kw):
        def default(u):
            if "=d-I" in u:
                return Resp(200, hop)
            if "rd-gg" in u:
                return Resp(200, orig)
            return Resp(200, JPG)
        super().__init__(lambda p, k: Out([img or RawImg()]), route or default, **kw)
        s.rpc_reply, s.payloads = rpc_reply, []

    async def _batch_execute(s, reqs):
        s.payloads.append((reqs[0].rpcid, json.loads(reqs[0].payload)))
        reply = s.rpc_reply
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, RpcResp):
            return reply
        return RpcResp(rpc_text("c8o8Fe", list(reply) if isinstance(reply, tuple) else reply))


async def _orig_run(c, img, **kw):
    c.behave = lambda p, k: Out([img])
    return await rq(c, ["w"], 1, newdir("orig"), image_type=type(img), **kw)


# ================================================================ Q11
def _body(kind, size):
    magic = {"png": PNG_MAGIC, "jpg": b"\xff\xd8\xff\xe0", "webp": b"RIFF\0\0\0\0WEBP", "gif": b"GIF89a",
             "html": b"<html>", "empty": b""}[kind]
    return (magic + b"\0" * size)[:size]


@check("Q11")
async def q11():
    rnd = random.Random(1111)
    all_suf = ["=d", "=s0", "=s2048-rj", "=s1024-rj", ""]
    excs = [OSError, RuntimeError, KeyError, GemTimeout, AuthError, ConnectionResetError, ValueError, TypeError,
            AttributeError, MemoryError, asyncio.TimeoutError, gemweb.DownloadError, gemweb.QueueStop]
    bad, cases, gets, held_cases = [], 0, 0, 0
    for case in range(3000):
        cases += 1
        gemweb.DL_ATTEMPTS = da = rnd.randint(1, 4)
        sufs = rnd.sample(all_suf, rnd.randint(1, 3))
        want_gif = rnd.random() < 0.3
        base = "https://lh3.googleusercontent.com/gg/" + "".join(rnd.choice("abcXYZ019_-") for _ in range(rnd.randint(1, 20)))
        url = base + rnd.choice(["", "=s1024-rj", "=d", "=w400-h300", "="])
        plan = []
        for _ in range(da * len(sufs)):
            if rnd.random() < 0.15:
                plan.append(rnd.choice(excs)("boom"))
            else:
                status = rnd.choice([200, 200, 200, 200, 204, 302, 404, 500])
                content = None if rnd.random() < 0.05 else _body(
                    rnd.choice(["png", "jpg", "webp", "gif", "gif", "html", "empty"]),
                    rnd.choice([0, 3, 100, 500, 501, 501, 2000, 2000]))
                plan.append(Resp(status, content))

        def acceptable(r):
            return (isinstance(r, Resp) and r.status_code == 200 and r.content and gemweb.sniff(r.content)
                    and (gemweb.sniff(r.content) == ".gif") == want_gif and len(r.content) > 500)
        def for_now(r):
            # a failure that may pass on the next try: an exception, a 5xx, 408, 425 or 429
            return isinstance(r, BaseException) or r.status_code >= 500 or r.status_code in (408, 425, 429)

        def spec():
            """Reference rule (Q12 fix kept Q11's contract otherwise): the suffixes are tried in list order
            on every attempt and the first acceptable answer wins, unless a better suffix before it in the
            same attempt failed only for now. That lower copy is then held, and the next attempts try only
            those better suffixes again; the hold is returned once none of them is left or the attempts
            run out. A backoff (QueueStop) ends the download at once. -> (kind, value, suffix order, sleeps)"""
            j, held, todo, sleeps, order = 0, None, list(sufs), 0, []
            for attempt in range(da):
                if attempt:
                    sleeps += 1
                again = []
                for suf in todo:
                    r = plan[j]
                    j += 1
                    order.append(suf)
                    if isinstance(r, gemweb.QueueStop):
                        return "stop", None, order, sleeps
                    if acceptable(r):
                        if not again:
                            return "ok", (r.content, suf), order, sleeps
                        held = (r.content, suf)
                        break
                    if for_now(r):
                        again.append(suf)
                if held is not None:
                    if not again:
                        return "ok", held, order, sleeps
                    todo = again
            return ("ok", held, order, sleeps) if held is not None else ("fail", None, order, sleeps)
        kind, value, order, sleeps = spec()
        hit = next((j for j, r in enumerate(plan) if acceptable(r)), None)
        if kind == "ok" and hit is not None and value[1] != sufs[hit % len(sufs)]:
            held_cases += 1  # the rule kept a better copy than the first acceptable answer
        live = Live()
        live.route = lambda u, live=live, plan=plan: plan[len(live.urls) - 1]
        cl = types.SimpleNamespace(_live_client=live, _running=True)
        n0 = len(CLOCK.sleeps)
        why = None
        try:
            got = await gemweb.download(cl, url, sufs, want_gif)
            if kind == "stop":
                why = "returned although a backoff (QueueStop) came first"
            elif kind == "fail":
                why = "returned although no response was acceptable"
            elif got != value or len(live.urls) != len(order):
                why = (f"returned suffix {got[1]!r} after {len(live.urls)} GETs, expected {value[1]!r} after "
                       f"{len(order)}")
            elif len(CLOCK.sleeps) - n0 != sleeps:
                why = f"{len(CLOCK.sleeps) - n0} sleeps before the success, expected {sleeps}"
            elif not any(acceptable(r) for r in plan[:len(order)]):
                why = "returned bytes no acceptable response carried"
        except gemweb.QueueStop:
            if kind != "stop":
                why = "raised QueueStop without one in the plan before an acceptable answer"
            elif len(live.urls) != len(order):
                why = f"a backoff must end the download at once: {len(live.urls)} GETs, expected {len(order)}"
        except gemweb.DownloadError:
            if kind == "ok":
                why = "DownloadError although an acceptable response existed"
            elif kind == "stop":
                why = "DownloadError although a backoff (QueueStop) must propagate"
            elif len(live.urls) != da * len(sufs):
                why = f"{len(live.urls)} GETs, expected {da * len(sufs)}"
        except Exception as e:
            why = f"raised {type(e).__name__}"
        if len(live.urls) > da * len(sufs) or live.urls != [base + x for x in order][:len(live.urls)]:
            why = f"wrong GET order or count: {live.urls[:4]}"
        gets += len(live.urls)
        if why:
            bad.append((url, sufs, da, want_gif, why))
    gemweb.DL_ATTEMPTS = ORIG["DL_ATTEMPTS"]
    edge = {}
    for name, args in (("empty suffix list", (GOOD, [])), ("url None", (None, ["=d"])),
                       ("url bytes", (b"https://x/y", ["=d"]))):
        try:
            await gemweb.download(types.SimpleNamespace(_live_client=Live(), _running=True), *args)
            edge[name] = "returned"
        except Exception as e:
            edge[name] = type(e).__name__
    c = Client()
    c._running = False
    await gemweb.download(c, GOOD, ["=d"])
    if bad:
        return "COUNTEREXAMPLE", f"download contract broken in {len(bad)} of {cases}; input={short(bad[0], 240)}"
    return "HELD", (
        f"download returns an accepted (bytes, suffix) or raises DownloadError (a backoff QueueStop propagates at "
        f"once, never swallowed), tries suffixes in list order, uses "
        f"at most DL_ATTEMPTS x len(suffixes) GETs and picks the first acceptable response, except that a lower copy "
        f"found after a better suffix failed only for now is held while those better suffixes are tried again "
        f"(Q12; {held_cases} cases kept a better copy) (property, "
        f"{cases} cases, {gets} GETs, 13 exception types, DL_ATTEMPTS 1 to 4). Edges: {edge} (a non str url is an "
        f"unchecked precondition); a closed client was initialised again before the GET: inits={c.inits}")


# ================================================================ Q12
@check("Q12")
async def q12():
    native = ["=d", "=s0", "=s2048-rj"]
    gemweb.DL_ATTEMPTS = 4
    live = Live(lambda u: Resp(500, b""))
    cl = types.SimpleNamespace(_live_client=live, _running=True)
    CLOCK.sleeps.clear()
    try:
        await gemweb.download(cl, GOOD, native)
    except gemweb.DownloadError:
        pass
    fail_sleeps = [round(x, 1) for x in CLOCK.sleeps]
    CLOCK.sleeps.clear()
    await gemweb.download(types.SimpleNamespace(_live_client=Live(), _running=True), GOOD, native)
    ok_sleeps = list(CLOCK.sleeps)
    seen = collections.Counter()

    def flaky(u):
        suf = u[u.rindex("="):]
        seen[suf] += 1
        return Resp(503, b"") if suf in ("=d", "=s0") and seen[suf] == 1 else Resp(200, jpg(suf.encode()))
    live2 = Live(flaky)
    CLOCK.sleeps.clear()
    data, used = await gemweb.download(types.SimpleNamespace(_live_client=live2, _running=True), GOOD, native)

    class TokenlessImg:
        url, raw = GOOD, []
    CLOCK.sleeps.clear()
    c = Client(lambda p, k: Out([TokenlessImg()]))
    s3, f3, n3 = await rq(c, ["x"], 1, newdir("q12"), image_type=TokenlessImg)
    orig_sleeps = list(CLOCK.sleeps)
    parts = []
    if len(fail_sleeps) == gemweb.DL_ATTEMPTS:
        parts.append(f"total failure with DL_ATTEMPTS=4 slept {len(fail_sleeps)} times {fail_sleeps} "
                     f"(the last {fail_sleeps[-1]} s comes after the final failed attempt), {len(live.urls)} GETs")
    if used == "=s2048-rj":
        parts.append(f"one transient 503 on '=d' and on '=s0' made attempt 1 return the {used} copy after "
                     f"{len(live2.urls)} GETs {[u[u.rindex('='):] for u in live2.urls]}, with no retry of '=d'")
    if orig_sleeps[:2] == [1, 2]:
        parts.append(f"an image with no original token (a deterministic failure) cost sleeps {orig_sleeps} = "
                     f"{sum(orig_sleeps)} s before the fallback download (saved={len(s3)})")
    gemweb.DL_ATTEMPTS = ORIG["DL_ATTEMPTS"]
    if parts:
        return "COUNTEREXAMPLE", ("sleep after the last failure and early 2048 fallback; input=every GET returns "
                                  "HTTP 500, native suffixes: " + "; ".join(parts)
                                  + f"; after a success: {len(ok_sleeps)} sleeps (that part holds)")
    return "HELD", "no trailing sleeps and the 2048 copy only after all retries (model, 4 cases)"


# ================================================================ Q13
@check("Q13")
async def q13():
    src = inspect.getsource(gemweb.download)
    m = re.search(r're\.sub\(r"([^"]+)", "", url\)', src)
    if not m:
        return "UNVERIFIED", "could not find the suffix stripping regex in download()"
    pat = m.group(1)

    def strip(u):
        return re.sub(pat, "", u)
    rnd = random.Random(1313)
    b64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
    bad, cases = [], 0
    for case in range(6000):
        cases += 1
        B = "https://lh3.googleusercontent.com/" + "/".join(
            "".join(rnd.choice(b64) for _ in range(rnd.randint(1, 30))) for _ in range(rnd.randint(1, 3)))
        S = "".join(rnd.choice(b64 + ".?&:,;+~ \né") for _ in range(rnd.randint(0, 14)))
        u = B + "=" + S
        if strip(u) != B or strip(B) != B or strip(strip(u)) != strip(u):
            bad.append(u)
        if case < 300:  # through the real download(): the GET goes to B + suffix
            live = Live()
            await gemweb.download(types.SimpleNamespace(_live_client=live, _running=True), u, ["=d"])
            if live.urls != [B + "=d"]:
                bad.append((u, live.urls))
    # wider alphabet: '=' padding and query strings in the last segment
    wide = collections.Counter()
    for case in range(6000):
        seg = "".join(rnd.choice("abc019=?&") for _ in range(rnd.randint(1, 8)))
        u = "https://h/" + seg
        if strip(strip(u)) != strip(u):
            wide["not idempotent"] += 1
        if "?" in seg and strip(u).split("?")[0] == u.split("?")[0] and strip(u) != u:
            wide["path kept, query string cut"] += 1

    async def fetched(u):
        live = Live()
        await gemweb.download(types.SimpleNamespace(_live_client=live, _running=True), u, ["=d"])
        return live.urls[0]
    u1 = "https://lh3.googleusercontent.com/gg/abc=="
    u2 = "https://lh3.googleusercontent.com/gg/abc=s1024?authuser=3"
    u3 = "https://lh3.googleusercontent.com/gg/QUJD="
    f1, f2, f3 = await fetched(u1), await fetched(u2), await fetched(u3)
    if bad:
        return "COUNTEREXAMPLE", f"suffix strip broken on plain links; input={short(bad[0], 200)}"
    # Known limit, accepted: links with '=' padding or a query string were never seen from Google at this point.
    # The plain-link part above is still a hard check.
    return "KNOWN-LIMIT", (
        f"the strip is not idempotent and mangles query strings; input={u1!r}: one pass gives {strip(u1)!r}, a "
        f"second pass gives {strip(strip(u1))!r}, download() fetched {f1!r}; input={u2!r}: strip gives {strip(u2)!r} "
        f"and download() fetched {f2!r} (size suffix kept, query value replaced); input={u3!r} (base64 padding, no "
        f"size suffix): fetched {f3!r}; random last segments over [abc019=?&]: {dict(wide)} of 6000. Holds for "
        f"links whose base has no '=' or '?' after the last '/': {cases}/{cases} seeded cases (strip(B+'='+S)==B, "
        f"B unchanged, idempotent), 300 of them through the real download(). Regex read from the source: {pat!r}")


# ================================================================ Q14
def _google_host(h):
    h = (h or "").lower()
    return h == "google.com" or h.endswith(".google.com") or h.endswith(".googleusercontent.com")


@check("Q14")
async def q14():
    rnd = random.Random(1414)
    hosts = ["lh3.google.com", "evil.com", "google.com", "x.googleusercontent.com", "googleusercontent.com",
             "evilgoogle.com", "google.com.evil.com", "GOOGLE.com", "lh3.google.com.", "a.google.comx", "evil.example",
             "lh3.google.com.evil.com", "xn--ggle-0nda.com", "127.0.0.1", "a-b.google.com", ".google.com"]
    glue = ["@", "#", "?", "\\", ":443", "%2e", "/", "/.google.com/", "。", " ", "\n", "\t", "//", "..", ":", "%40",
            "/@", "\\@", "?x=", "#@", ";", "&"]
    schemes = ["https://"] * 8 + ["http://", "HTTPS://", "https:/", " https://", "https:///", "//", "ftp://", ""]
    cases = accepted = 0
    bad = []
    for case in range(4000):
        cases += 1
        parts = []
        for _ in range(rnd.randint(1, 4)):
            parts.append(rnd.choice(hosts))
            parts.append(rnd.choice(glue + [""] * 12))
        text = rnd.choice(schemes) + "".join(parts) + rnd.choice(["/", "/x", "", "/rd-gg/abc?alr=yes"])
        c = OrigClient(hop=text.encode("utf-8"))
        try:
            await gemweb.fetch_original(c, RawImg())
        except Exception:
            pass
        urls = c._live_client.urls
        if len(urls) >= 2:  # the hop text was accepted and fetched
            accepted += 1
            nxt = urls[1]
            host = urllib.parse.urlsplit(nxt).hostname
            authority = re.match(r"https://([^/]*)", nxt)
            if not _google_host(host) or not authority or re.search(r"[@:\\?#\s]", authority.group(1)) \
                    or not _google_host(authority.group(1)):
                bad.append((text, nxt))
    # paths with no host check at all (executed against the real functions)
    seen = {}
    c = Client(lambda p, k: Out([Img("https://evil.example/img=s1024")]), lambda u: Resp(200, JPG))
    await rq(c, ["x"], 1, newdir("q14"))
    seen["img.url"] = c._live_client.urls[:1]
    c = Client(lambda p, k: Out([], "", cid="c_g"), lambda u: Resp(200, GIF))

    async def be(reqs):
        return RpcResp(rpc_text("hNvQHb", [[None, None, None, "https://evil.example/gif", None, None, None, None,
                                            None, None, None, "image/gif"]]))
    c._batch_execute = be
    await rq(c, ["x"], 1, newdir("q14"), temporary=False, image_tool={"aspect": None, "format": "gif"})
    seen["GIF link from turn data"] = c._live_client.urls[:1]
    c = OrigClient(rpc_reply=("https://evil.example/o",), route=lambda u: Resp(200, ORIG_BODY))
    await _orig_run(c, RawImg())
    seen["first hop from the c8o8Fe reply"] = c._live_client.urls[:1]
    c = OrigClient(rpc_reply="https://lh3.googleusercontent.com/gg/x", route=lambda u: Resp(200, JPG))
    await _orig_run(c, RawImg())
    seen["c8o8Fe reply that is a str, not a list"] = c._live_client.urls[:1]
    os.environ["GEMINI_ACCOUNT_INDEX"] = "3"
    au = GC.with_authuser("https://evilgoogleusercontent.com/x")
    os.environ.pop("GEMINI_ACCOUNT_INDEX", None)
    foreign = {k: v for k, v in seen.items() if v and not _google_host(urllib.parse.urlsplit(v[0]).hostname)}
    hop_txt = (f"the text hop check at 910 held: {accepted} accepted of {cases} adversarial hop texts, all on "
               f"google.com or googleusercontent.com hosts" if not bad else f"HOP CHECK BROKEN {short(bad[0])}")
    if foreign or bad:
        others = {k: v for k, v in seen.items() if k != "img.url"}
        return "COUNTEREXAMPLE", (
            f"three fetch paths have no host check; input=img.url='https://evil.example/img=s1024': the session "
            f"client fetched {seen['img.url']}; other unchecked sources fetched: {others}; "
            f"with_authuser('https://evilgoogleusercontent.com/x') at account 3 gives {au!r}; {hop_txt}. "
            f"Not modelled: HTTP 30x redirects followed inside curl")
    return "HELD", f"{hop_txt} (property, {cases} cases)"


# ================================================================ Q15
def _rand_json(rnd, depth=0):
    r = rnd.random()
    if depth > 3 or r < 0.35:
        return rnd.choice([None, 0, 1, -1, "", "x", "$TOKEN", True, 5000, 2.5])
    if r < 0.85:
        return [_rand_json(rnd, depth + 1) for _ in range(rnd.randint(0, 10))]
    return {rnd.choice("abc"): _rand_json(rnd, depth + 1) for _ in range(rnd.randint(0, 3))}


def _mutated_raw(rnd, n):
    raw = RawImg(n).raw
    for _ in range(rnd.randint(0, 3)):
        node = raw
        for _ in range(rnd.randint(0, 3)):
            kids = [x for x in (node if isinstance(node, list) else []) if isinstance(x, list)]
            if not kids:
                break
            node = rnd.choice(kids)
        if isinstance(node, list) and node:
            k = rnd.randrange(len(node))
            if rnd.random() < 0.3:
                del node[k:]
            else:
                node[k] = _rand_json(rnd, 2)
    return raw


class AnyImg:
    url = GOOD


def _token_ok(img):
    """Independent restatement of lines 883-889: 'yes', 'no' (DownloadError) or 'escape' (other exception)."""
    raw = getattr(img, "raw", None)
    try:
        token, image_id, _, _ = raw[0][3][5], raw[1][0], raw[3], raw[8]
    except (TypeError, IndexError):
        return "no"
    except Exception:
        return "escape"
    try:
        return "yes" if (token and image_id and img.cid and img.rid and img.rcid) else "no"
    except AttributeError:
        return "escape"


@check("Q15")
async def q15():
    rnd = random.Random(1515)
    bad, cases, returned, raised = [], 0, 0, collections.Counter()
    valid_link = b"https://lh3.google.com/rd-gg/abc"
    for case in range(3000):
        cases += 1
        img = AnyImg()
        n_listed = rnd.choice([len(ORIG_BODY), len(ORIG_BODY), 999, 0, None])
        r = rnd.random()
        img.raw = (_mutated_raw(rnd, n_listed) if r < 0.6 else RawImg(n_listed).raw if r < 0.8 else _rand_json(rnd))
        for name in ("cid", "rid", "rcid"):
            if rnd.random() < 0.95:
                setattr(img, name, rnd.choice([name + "_1"] * 12 + ["", None]))
        reply = rnd.choice([("https://lh3.googleusercontent.com/gg/O",)] * 8 + [
            None, "https://x.google.com/y", {"a": 1}, (5,), (None,), ((),), ("",), RpcResp("garbage"),
            RpcResp(None), RpcResp("[]"), RuntimeError("rpc down"), GemTimeout("t")])
        hops = [rnd.choice([Resp(200, ORIG_BODY)] * 4 + [Resp(200, valid_link)] * 5 + [
            Resp(200, b"https://evil.example/x"), Resp(403, b""), Resp(200, None), Resp(200, b""), Resp(200, "text"),
            Resp(200, ORIG_BODY[:4]), Resp(200, GIF), Resp(200, b"https://lh3.google.com/" + b"a" * 5000),
            OSError("net"), Resp(302, valid_link)]) for _ in range(8)]
        c = OrigClient(rpc_reply=reply)
        c._live_client.route = lambda u, c=c, hops=hops: hops[min(len(c._live_client.urls) - 1, 7)]
        tok = _token_ok(img)
        why = None
        try:
            data = await gemweb.fetch_original(c, img)
            returned += 1
            try:
                info = gemweb.original_info(img)
            except Exception:
                info = "raised"
            if not isinstance(data, bytes) or not gemweb.sniff(data):
                why = "returned something that is not image bytes"
            elif info not in (None, "raised") and len(data) != info[2]:
                why = f"returned {len(data)} bytes, listed {info[2]}"
            elif tok != "yes":
                why = "returned without a token"
        except Exception as e:
            raised[type(e).__name__] += 1
        rpcs, gets = len(c.payloads), len(c._live_client.urls)
        if rpcs > 1 or gets > 5 or (rpcs == 1) != (tok == "yes") or (rpcs == 0 and gets):
            why = f"{rpcs} RPCs, {gets} GETs, token={tok}"
        if rpcs == 1:
            rpcid, pl = c.payloads[0]
            raw = img.raw
            try:
                shape_ok = (rpcid == "c8o8Fe" and pl[0][0][3][5] == raw[0][3][5] and pl[0][1] == [raw[1][0], 0]
                            and pl[0][3] == raw[3] and pl[0][8] == raw[8] and pl[0][9] == pl[1][4]
                            and re.fullmatch(r"[a-z0-9]{16}", pl[0][9]) and pl[1][:3] == [img.rid, img.rcid, img.cid]
                            and pl[2:] == [1, 0, 1])
            except Exception:
                shape_ok = False
            if not shape_ok:
                why = "payload does not carry token, image id, info, im id, ids and one key"
        if why:
            bad.append((short(img.raw, 80), short(reply, 40), why))
    # through run_queue: an original that cannot be fetched never fails the job
    q_cases = 0
    for case in range(300):
        q_cases += 1
        img = AnyImg()
        img.raw = _mutated_raw(rnd, rnd.choice([len(ORIG_BODY), 999, None])) if rnd.random() < 0.7 else _rand_json(rnd)
        for name in ("cid", "rid", "rcid"):
            if rnd.random() < 0.9:
                setattr(img, name, name + "_1")
        hops = [rnd.choice([Resp(200, ORIG_BODY), Resp(200, valid_link), Resp(403, b""), OSError("net"),
                            Resp(200, b"junk")]) for _ in range(12)]
        state = {"n": 0}

        def route(u, state=state, hops=hops):
            if "=d-I" in u or "rd-gg" in u:
                state["n"] += 1
                return hops[min(state["n"] - 1, 11)]
            return Resp(200, JPG)
        c = OrigClient(rpc_reply=rnd.choice([("https://lh3.googleusercontent.com/gg/O",), None, RuntimeError("x")]),
                       route=route)
        saved, failed, _ = await _orig_run(c, img)
        if len(saved) != 1 or failed or len(c.payloads) > 2 or state["n"] > 10:
            bad.append((short(img.raw, 80), f"queue: saved={len(saved)} failed={short(failed, 60)} "
                                            f"rpcs={len(c.payloads)} hop GETs={state['n']}"))
    zero = RawImg(0)
    try:
        await gemweb.fetch_original(OrigClient(), zero)
        zero_txt = "accepted"
    except Exception as e:
        zero_txt = f"rejected ({e})"
    if bad:
        return "COUNTEREXAMPLE", f"fetch_original contract broken in {len(bad)} cases; input={short(bad[0], 260)}"
    return "HELD", (
        f"fetch_original sends one c8o8Fe RPC exactly when the token and ids are present (else none), at most 5 "
        f"GETs, and returns image bytes of the listed length or raises (property, {cases} cases: {returned} "
        f"returned, raised {dict(raised)}); the payload shape matched in every RPC; through run_queue {q_cases}/"
        f"{q_cases} random raw entries still saved one file with at most 2 RPCs and 10 hop GETs. A listing of 0 "
        f"bytes is {zero_txt}")


# ================================================================ Q16
@check("Q16")
async def q16():
    bad, cases = [], 0
    gif_turn = [[None, None, None, "https://lh3.googleusercontent.com/gg/anim", None, None, None, None, None, None,
                 None, "image/gif"]]
    metas = [[], [""], [None]]
    for temporary, size, is_gif in itertools.product((True, False), ("native", "2k", "1k"), (True, False)):
        cleanup = temporary and size == "native" and not is_gif
        tool = {"aspect": None, "format": "gif" if is_gif else "image"}
        for scen in ("ok", "finish raises", "empty then ok", "no cid", "delete raises"):
            cases += 1
            d = newdir("q16")
            at_delete = []
            meta = metas[cases % 3]

            def behave(p, k, scen=scen, is_gif=is_gif, meta=meta):
                cid = f"chat{k}"
                if scen == "no cid":
                    return Out([] if is_gif else [Img()], metadata=meta)
                if scen == "empty then ok" and k == 0 and not is_gif:
                    return Out([], "", cid=cid)
                if scen == "finish raises":
                    return Out([] if is_gif else [Img(BAD)], cid=cid)
                return Out([] if is_gif else [Img()], cid=cid)
            c = Client(behave, lambda u, scen=scen: Resp(404, b"") if (scen == "finish raises" or "/BAD" in u)
                       else Resp(200, GIF if "anim" in u else JPG))

            async def be(reqs):
                return RpcResp(rpc_text("hNvQHb", gif_turn))
            c._batch_execute = be

            async def dc(cid, c=c, d=d, scen=scen, at_delete=at_delete):
                at_delete.append(listing(d))
                c.deleted.append(cid)
                if scen == "delete raises":
                    raise RuntimeError("cannot delete")
            c.delete_chat = dc
            saved, failed, notes = await rq(c, ["x"], 1, d, temporary=temporary, size=size, image_tool=tool)
            why = None
            if any(t != temporary for t in c.temps):
                why = f"temporary flag sent {c.temps}, asked {temporary}"
            if c.deleted:
                why = f"deleted {c.deleted}; new runs never delete"
            if any("could not remove" in n for n in notes):
                why = f"a removal note for a run that deletes nothing: {notes}"
            if scen == "empty then ok" and not is_gif and c.total != 2:
                why = f"expected a retry, saw {c.total} calls"
            if why:
                bad.append((temporary, size, is_gif, scen, why))
    # a pool of 2 clients, 6 jobs: nothing is deleted on any client
    clients = [Client(), Client()]
    await rq(started_pool(clients), [f"j{i}" for i in range(6)], 4, newdir("q16p"))
    pool_ok = all(not c.deleted and c.total for c in clients) and sum(c.total for c in clients) == 6
    if bad or not pool_ok:
        return "COUNTEREXAMPLE", f"cleanup table broken; input={short(bad[:2], 240)} pool_ok={pool_ok}"
    return "PROVED", (f"the temporary flag sent is exactly the one asked for (native stills too: their original "
                      f"comes through =d-I); no chat is ever deleted and no removal note is written, also when finish "
                      f"raises and on every retry (exhaustive, {cases} cases: 12 flag rows x 5 scenarios, plus a 2 "
                      f"client pool run)")


# ================================================================ Q17
@check("Q17")
async def q17():
    """Model: the fake records a chat on 'the server' when a saved-chat generation starts."""
    results = {}

    async def scenario(name, behave, cancel_after=None, delete_fails=False):
        server, order = set(), itertools.count(1)
        c = Client()

        async def gen(prompt, files=None, model=None, temporary=False, **kw):
            c.total += 1
            cid = f"chat{next(order)}"
            if not temporary:
                server.add(cid)
            return await behave(cid, c.total)

        async def dc(cid):
            if delete_fails:
                raise ConnectionResetError("delete failed")
            server.discard(cid)
        c.generate_content, c.delete_chat = gen, dc
        notes = []
        task = asyncio.ensure_future(rq(c, ["x"], 1, newdir("q17"), temporary=True, size="native"))
        if cancel_after is not None:
            await REAL_SLEEP(cancel_after)
            task.cancel()
        try:
            _, _, notes = await task
        except asyncio.CancelledError:
            pass
        results[name] = (c.total, len(server), sum("could not remove" in n for n in notes))

    async def ok(cid, k):
        return Out([Img()], cid=cid)

    async def hang(cid, k):
        await REAL_SLEEP(30)

    async def igen(cid, k):
        raise ImageGenerationError("parse failed")

    async def nocid(cid, k):
        return Out([Img()], metadata=[])

    async def dlfail(cid, k):
        return Out([Img(BAD)], cid=cid)
    await scenario("ok", ok)
    await scenario("download fails after the chat id is known", dlfail)
    await scenario("delete fails (id known)", ok, delete_fails=True)
    gemweb.JOB_TIMEOUT = 0.05
    await scenario("JOB_TIMEOUT fires on both tries", hang)
    gemweb.JOB_TIMEOUT = ORIG["JOB_TIMEOUT"]
    await scenario("ImageGenerationError after the chat exists, both tries", igen)
    await scenario("reply without a chat id", nocid)
    await scenario("call cancelled mid generation (MCP notifications/cancelled)", hang, cancel_after=0.05)

    async def pooled(name, delete_fails):
        """The MCP path: generate_jobs on a pool that lives on, whose janitor deletes in the background."""
        import gemini_webapi.types.image as image_mod
        server, order, total = set(), itertools.count(1), [0]

        def connect(cookies=None):  # the pool's connection and the janitor's talk to the same fake server
            c = Client()

            async def gen(prompt, files=None, model=None, temporary=False, **kw):
                total[0] += 1
                cid = f"chat{next(order)}"
                if not temporary:
                    server.add(cid)
                return Out([Img()], cid=cid)

            async def dc(cid):
                if delete_fails:
                    raise ConnectionResetError("delete failed")
                server.discard(cid)
            c.generate_content, c.delete_chat = gen, dc
            return c
        pool = gemweb.Pool(1)
        pool.clients, pool.free = [connect()], asyncio.Queue()
        pool.free.put_nowait(pool.clients[0])
        pool.started_psid, pool.cookies, pool.client_type = "A", {"__Secure-1PSID": "A"}, connect
        pool.janitor = gemweb.Janitor(pool)
        keep, image_mod.GeneratedImage = image_mod.GeneratedImage, Img
        try:
            _, _, notes = await gemweb.generate_jobs(["x"], newdir("q17"), parallel=1, echo=False, pool=pool)
            await pool.janitor.drain(10)
        finally:
            image_mod.GeneratedImage = keep
            await pool.close()
        results[name] = (total[0], len(server), sum("working chat(s) are still being removed" in n for n in notes))
    await pooled("pool that lives on, delete goes through later", False)
    await pooled("pool that lives on, delete fails (id known)", True)
    leaks = {k: v for k, v in results.items() if v[1] > v[2]}
    # Known limit, accepted: when generate_content times out, raises or is cancelled before it returns, or the
    # reply carries no chat id, the library does not expose the id, so gemweb cannot delete or name the chat.
    id_unknown = {"JOB_TIMEOUT fires on both tries", "ImageGenerationError after the chat exists, both tries",
                  "reply without a chat id", "call cancelled mid generation (MCP notifications/cancelled)"}
    hard = {k: v for k, v in leaks.items() if k not in id_unknown}
    if hard:
        return "COUNTEREXAMPLE", (
            f"a working chat whose id was known stays in the history with no note; input={sorted(hard)[0]}: "
            f"(generate calls, chats left, removal notes) per scenario = {results}")
    if leaks:
        return "KNOWN-LIMIT", (
            f"working chats stay in the history with no note only where the chat id is never known "
            f"({sorted(leaks)}); every chat whose id came back was deleted or noted (model: the server creates the "
            f"chat when a non temporary generation starts; not checked against Google); (generate calls, chats "
            f"left, removal notes) per scenario = {results}")
    return "HELD", f"every working chat was deleted or noted (model, {len(results)} cases)"


# ================================================================ Q18
@check("Q18")
async def q18():
    order = ["=d", "=s0", "=s2048-rj"]
    viol, cases, table = [], 0, {}
    for orig in ("ok", "fail", "none"):
        for works in ("=d", "=s0", "=s2048-rj", None):
            cases += 1

            def route(u, works=works):
                if "=d-I" in u:
                    return Resp(200, b"https://lh3.google.com/rd-gg/abc")
                if "rd-gg" in u:
                    return Resp(200, ORIG_BODY)
                suf = u[u.rindex("="):]
                good = works is not None and order.index(suf) >= order.index(works)
                return Resp(200, jpg(suf.encode())) if good else Resp(404, b"")
            c = OrigClient(rpc_reply=("https://lh3.googleusercontent.com/gg/O",) if orig == "ok" else None, route=route)
            img = Img() if orig == "none" else RawImg()
            saved, failed, notes = await _orig_run(c, img)
            used = None
            if saved:
                data = Path(saved[0]).read_bytes()
                used = "original" if data == ORIG_BODY else next(s for s in order if data == jpg(s.encode()))
            n_d = sum("saved the =d copy" in n for n in notes)
            n_2k = sum("saved Google's 2048px copy" in n for n in notes)
            problems = []
            if not saved and (n_d or n_2k):
                problems.append("a note says a copy was saved, but the job failed")
            if n_d and saved and used != "=d":
                problems.append(f"note says '=d', the saved copy is {used}")
            if n_d + n_2k > 1:
                problems.append("two fallback notes for one image")
            table[f"{orig}/{works}"] = (used, n_d, n_2k)
            if problems:
                viol.append((f"original {orig}, first working suffix {works}", problems, notes))
    # (d) a note from a first attempt survives a successful retry
    cases += 1
    state = {"rpc": 0, "store": 0}
    c = OrigClient()
    real_be = c._batch_execute

    async def be(reqs):
        state["rpc"] += 1
        c.rpc_reply = None if state["rpc"] <= 2 else ("https://lh3.googleusercontent.com/gg/O",)
        return await real_be(reqs)
    c._batch_execute = be

    def st(folder, stem, data):
        state["store"] += 1
        if state["store"] == 1:
            raise OSError(5, "Input/output error")
        return ORIG["store"](folder, stem, data)
    gemweb.store = st
    saved, failed, notes = await _orig_run(c, RawImg())
    restore()
    stale = bool(saved) and Path(saved[0]).read_bytes() == ORIG_BODY and any("saved the =d copy" in n for n in notes)
    if viol or stale:
        return "COUNTEREXAMPLE", (
            f"notes disagree with what was saved in {len(viol)} of 12 combinations; input={viol[0][0]}: "
            f"{viol[0][1]}, notes={short(viol[0][2], 200)}; all violations: "
            f"{[(v[0], v[1]) for v in viol]}; retry case: attempt 1 noted the =d copy then failed on a local "
            f"error, attempt 2 saved the original, stale note kept={stale}; (saved copy, =d notes, 2048 notes) per "
            f"original/first working suffix: {table}")
    return "HELD", f"notes match the saved copies (model, {cases} cases)"


# ================================================================ Q19
@check("Q19")
async def q19():
    assert gemweb.image_dims(jpg_dims(2720, 1530)) == (2720, 1530) and gemweb.image_dims(png_dims(7, 9)) == (7, 9)
    missing, spurious, cases = [], [], 0
    for aspect, row in gemweb.RESOLUTIONS.items():
        for size in gemweb.SIZES:
            w, h = row[size]
            for fmt_name, fmt in (("jpeg", jpg_dims), ("png", png_dims)):
                for right in (True, False):
                    cases += 1
                    body = fmt(w, h) if right else fmt(w + 16, h)
                    c = Client(route=lambda u, body=body: Resp(200, body))
                    saved, failed, notes = await rq(c, ["x"], 1, newdir("q19"), size=size,
                                                    image_tool={"aspect": aspect, "format": "image"})
                    noted = any("expected" in n for n in notes)
                    if len(saved) != 1:
                        missing.append((aspect, size, fmt_name, "not saved"))
                    elif not right and not noted:
                        missing.append((aspect, size, fmt_name))
                    elif right and noted:
                        spurious.append((aspect, size, fmt_name))
    # the allowed exception: native fell back to the 2048 copy
    allowed = 0
    for aspect in gemweb.RESOLUTIONS:
        cases += 1
        c = Client(route=lambda u: Resp(200, jpg_dims(100, 100)) if u.endswith("=s2048-rj") else Resp(404, b""))
        _, _, notes = await rq(c, ["x"], 1, newdir("q19"), size="native",
                               image_tool={"aspect": aspect, "format": "image"})
        allowed += not any("expected" in n for n in notes)
    c = Client(route=lambda u: Resp(200, WEBP))
    _, _, n_webp = await rq(c, ["x"], 1, newdir("q19"), size="1k", image_tool={"aspect": "1:1", "format": "image"})
    by_size = collections.Counter(m[1] for m in missing)
    if missing or spurious:
        return "COUNTEREXAMPLE", (
            f"wrong sized 2k images are never reported; input=size='2k', aspect='1:1', a 2064x2048 JPEG: no note; "
            f"missing notes in {len(missing)} of {cases} cases, by size {dict(by_size)}: {missing}; spurious notes: "
            f"{spurious}; native and 1k rows all behaved; the native 2048 fallback skipped the check in {allowed}/5 "
            f"cases (allowed); a WEBP body gets no size check at all (notes={len(n_webp)})")
    return "PROVED", f"wrong sizes are always noted (exhaustive, {cases} cases)"



# ================================================================ Q20
class C20(Client):
    """Counts running generations per queue (first letter of the prompt) and overall."""
    act = collections.Counter()
    peak = collections.Counter()

    async def generate_content(s, prompt, **kw):
        for q in (prompt[0], "*"):
            C20.act[q] += 1
            C20.peak[q] = max(C20.peak[q], C20.act[q])
        try:
            return await super().generate_content(prompt, **kw)
        finally:
            for q in (prompt[0], "*"):
                C20.act[q] -= 1


def _instrument(pool, k):
    """Wrap pool.acquire so every lease is counted: free + outstanding must always equal k."""
    lease = {"out": 0, "bad": None}
    real = pool.acquire

    def chk(where):
        if pool.free.qsize() + lease["out"] != k:
            lease["bad"] = f"{where}: free={pool.free.qsize()} leased={lease['out']} clients={k}"

    def acquire():
        inner = real()

        class L:
            async def __aenter__(s):
                cl = await inner.__aenter__()
                lease["out"] += 1
                chk("after acquire")
                return cl

            async def __aexit__(s, *exc):
                r = await inner.__aexit__(*exc)
                lease["out"] -= 1
                chk("after release")
                return r
        return L()
    pool.acquire = acquire
    return lease


@check("Q20")
async def q20():
    rnd = random.Random(2020)
    bad, cases = [], 0
    outcomes = ["ok", "ok", "ok", "refuse", "dlfail", lambda: GemTimeout("t"), lambda: ValueError("v")]
    gemweb.run_log = lambda entry: None  # speed: not under test here
    for k in (1, 2, 3, 4):
        for p1 in (1, 2, 3, 4):
            for p2 in (1, 2, 3, 4):
                for variant in range(3):
                    cases += 1
                    C20.act.clear()
                    C20.peak.clear()
                    clients = [C20(lambda p, kk: rnd.choice(outcomes) if variant else "ok", yields=rnd.randint(1, 3))
                               for _ in range(k)]
                    pool = started_pool(clients)
                    lease = _instrument(pool, k)
                    ja = [f"A{cases}_{i}" for i in range(5)]
                    jb = [f"B{cases}_{i}" for i in range(5)]
                    d = RUN / "q20"
                    try:
                        (sa, fa, _), (sb, fb, _) = await asyncio.wait_for(asyncio.gather(
                            rq(pool, ja, p1, d), rq(pool, jb, p2, d)), 30)
                    except Exception as e:
                        bad.append((k, p1, p2, f"{type(e).__name__}: {e} (deadlock or escape)"))
                        continue
                    why = None
                    if any(c.max_active > 1 for c in clients):
                        why = "a client served two jobs at once"
                    if C20.peak["A"] > min(p1, k, 4) or C20.peak["B"] > min(p2, k, 4) or C20.peak["*"] > min(k, 4):
                        why = f"peaks {dict(C20.peak)}"
                    if lease["bad"] or lease["out"] or pool.free.qsize() != k:
                        why = lease["bad"] or f"leases left {lease['out']}, free {pool.free.qsize()}"
                    back = [pool.free.get_nowait() for _ in range(pool.free.qsize())]
                    if sorted(map(id, back)) != sorted(map(id, clients)):
                        why = "the free queue does not hold each client exactly once"
                    if len({jobidx(x) for x in sa}) + len(fa) != 5 or len({jobidx(x) for x in sb}) + len(fb) != 5:
                        why = "a job has no terminal state"
                    if gemweb.busy_slots():
                        why = f"{gemweb.busy_slots()} account slots still held"
                    if why:
                        bad.append((k, p1, p2, variant, why))
    shutil.rmtree(RUN / "q20", ignore_errors=True)
    # cancellation at a random point: every lease and slot comes back
    cancels = 0
    for case in range(60):
        cancels += 1
        k = rnd.randint(1, 4)
        clients = [Client(yields=rnd.randint(1, 4)) for _ in range(k)]
        pool = started_pool(clients)
        lease = _instrument(pool, k)
        task = asyncio.ensure_future(rq(pool, [f"x{case}_{i}" for i in range(6)], rnd.randint(1, 4), RUN / "q20c"))
        for _ in range(rnd.randint(0, 40)):
            await REAL_SLEEP(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        if lease["bad"] or lease["out"] or pool.free.qsize() != k or gemweb.busy_slots() or any(c.active for c in clients):
            bad.append(("cancel", case, lease, pool.free.qsize(), gemweb.busy_slots()))
    shutil.rmtree(RUN / "q20c", ignore_errors=True)
    # shared clients: the account slots cap the whole process at MAX_PARALLEL
    C20.act.clear()
    C20.peak.clear()
    c1, c2, c3 = C20(yields=3), C20(yields=3), C20(yields=3)
    await asyncio.gather(rq(c1, [f"A{i}" for i in range(8)], 4, RUN / "q20s"),
                         rq(c2, [f"B{i}" for i in range(8)], 4, RUN / "q20s"),
                         rq(c3, [f"C{i}" for i in range(8)], 9, RUN / "q20s"))
    shared_peak = (C20.peak["*"], c1.max_active, c3.max_active)
    if C20.peak["*"] > gemweb.MAX_PARALLEL:
        bad.append(("shared clients", dict(C20.peak)))
    # a holder process that dies leaves lock files behind, but not the locks
    code = ("import os, sys, time; os.environ['GEMWEB_PRIVATE'] = sys.argv[1];"
            "sys.path.insert(0, " + repr(GEMWEB_DIR) + "); import gemweb;"
            "locks = [gemweb.FileLock(gemweb.SLOT_DIR / f'slot{i}.lock') for i in range(4)];"
            "assert all(l.try_acquire() for l in locks); print('held', flush=True); time.sleep(60)")
    holder = subprocess.Popen([sys.executable, "-I", "-c", code, str(PRIV)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True)
    try:
        line = holder.stdout.readline().strip()
        held_busy = gemweb.busy_slots()
    finally:
        holder.kill()
        holder.wait()
    for _ in range(100):
        if gemweb.busy_slots() == 0:
            break
        _time.sleep(0.02)
    after_kill = gemweb.busy_slots()
    files_left = len(list(gemweb.SLOT_DIR.glob("slot*.lock")))
    s_k, f_k, _ = await rq(Client(), ["after kill"], 1, newdir("q20k"))
    if line != "held" or held_busy != 4 or after_kill != 0 or len(s_k) != 1:
        bad.append(("killed holder", line, held_busy, after_kill))
    a, b = gemweb.FileLock(gemweb.SLOT_DIR / "slot0.lock"), gemweb.FileLock(gemweb.SLOT_DIR / "slot0.lock")
    same_proc = (a.try_acquire(), b.try_acquire())
    a.release()
    b.release()
    try:
        await rq(gemweb.Pool(1), ["x"], 1, newdir("q20n"))
        unstarted = "accepted"
    except Exception as e:
        unstarted = type(e).__name__
    await _reap(_pending_one_tasks())
    if bad:
        return "COUNTEREXAMPLE", f"pool or slot accounting broken in {len(bad)} schedules; input={short(bad[0], 260)}"
    return "HELD", (
        f"with a Pool each client serves one job at a time and always returns; free + leased == clients at every "
        f"acquire and release; running generations <= min(parallel, clients, 4) per queue and <= 4 overall; no "
        f"deadlock (model, {cases + cancels + 2} cases: {cases} schedules of two concurrent run_queue calls over "
        f"1 to 4 clients x parallel 1 to 4 x 1 to 4 with failures, {cancels} cancellations at seeded points, three "
        f"concurrent shared client queues with peak (overall, per client) {shared_peak[0]}, {shared_peak[1]}, a "
        f"killed holder process: busy slots 4 then {after_kill} with {files_left} stale lock files left). A second "
        f"handle in the same process is refused: {same_proc}. Lock order gate, slot, client is fixed by the nesting "
        f"at 1032, 1038, 1039 (reasoning). Unchecked precondition: a Pool that was never started raises {unstarted} "
        f"out of run_queue; SharedPool lets one client serve up to `parallel` jobs by design")


# ================================================================ Q21
class St:
    def __init__(s, name):
        s.name = name


class Ck:
    def __init__(s, n, v):
        s.name, s.value = n, v


class FakeGC:
    plan, made = [], []

    def __init__(s, cookies=None, **kw):
        s.i = len(FakeGC.made)
        FakeGC.made.append(s)
        s.outcome = FakeGC.plan[s.i]
        s.closed, s._running = 0, False
        s.account_status = St("AVAILABLE")
        s.cookies = types.SimpleNamespace(jar=[])

    async def init(s, **kw):
        await REAL_SLEEP(0)
        if s.outcome == "err":
            raise RuntimeError(f"init{s.i}")
        s._running = True
        if s.outcome == "dead":
            s.account_status = St("UNAUTHENTICATED")

    async def close(s):
        s.closed += 1
        s._running = False


@check("Q21")
async def q21():
    gemweb.COOKIES.write_text(json.dumps({"cookies": {"__Secure-1PSID": "fake-psid", "__Secure-1PSIDTS": "fake-ts"}}),
                              encoding="utf-8")
    gemini_webapi.GeminiClient = FakeGC
    bad, unclosed_dead, unclosed_err, cases = [], [], 0, 0
    for n in (1, 2, 3, 4):
        for v in itertools.product(("ok", "dead", "err"), repeat=n):
            cases += 1
            FakeGC.plan, FakeGC.made = list(v), []
            REFRESH_CALLS.clear()
            exc = pool = None
            try:
                pool = await gemweb.Pool(n).start()
            except Exception as e:
                exc = e
            made = FakeGC.made
            connected = [i for i, o in enumerate(v) if o != "err"]
            live = [i for i, o in enumerate(v) if o == "ok"]
            why = None
            if len(made) != n:
                why = f"{len(made)} clients built for size {n}"
            elif isinstance(exc, IndexError):
                why = "IndexError"
            elif connected and not live:
                if not isinstance(exc, AuthError):
                    why = f"expected AuthError, got {type(exc).__name__}"
                elif any(made[i].closed != 1 for i in connected):
                    why = "all dead: a connected client was not closed once"
            elif not connected:
                first = min(i for i, o in enumerate(v) if o == "err")
                if not (isinstance(exc, RuntimeError) and str(exc) == f"init{first}"):
                    why = f"expected the first init error init{first}, got {exc!r}"
            else:
                if exc is not None:
                    why = f"unexpected {type(exc).__name__}"
                else:
                    kept = [made[i] for i in live]
                    free = [pool.free.get_nowait() for _ in range(pool.free.qsize())]
                    if pool.clients != kept or sorted(map(id, free)) != sorted(map(id, kept)):
                        why = "pool does not hold exactly the live clients once each"
                    elif any(c.closed for c in kept) or REFRESH_CALLS != [len(kept)]:
                        why = "a kept client was closed, or refresh_session was not called once"
                    dropped = [i for i, o in enumerate(v) if o == "dead"]
                    if any(made[i].closed == 0 for i in dropped):
                        unclosed_dead.append(v)
            unclosed_err += sum(1 for i, o in enumerate(v) if o == "err" and made[i].closed == 0)
            if why:
                bad.append((v, why))
    clamp = {}
    for size in (0, -3, 9):
        FakeGC.plan, FakeGC.made = ["ok"] * 4, []
        await gemweb.Pool(size).start()
        clamp[size] = len(FakeGC.made)
    # close(): every kept client closed once; and the cookies.json shape hole
    FakeGC.plan, FakeGC.made = ["ok", "ok"], []
    pool = await gemweb.Pool(2).start()
    await pool.close()
    close_ok = [c.closed for c in FakeGC.made] == [1, 1] and pool.clients == []
    FakeGC.plan, FakeGC.made = ["ok", "ok"], []
    pool = await gemweb.Pool(2).start()
    for c in FakeGC.made:
        c.cookies.jar = [Ck("__Secure-1PSIDTS", "rotated")]
    gemweb.COOKIES.write_text("[]", encoding="utf-8")
    try:
        await pool.close()
        hole = "closed normally"
    except Exception as e:
        hole = f"{type(e).__name__} escaped Pool.close, clients closed={[c.closed for c in FakeGC.made]}"
    gemini_webapi.GeminiClient = ORIG_GC
    if bad or not close_ok:
        return "COUNTEREXAMPLE", f"Pool.start table broken; input={short(bad[:2], 240)} close_ok={close_ok}"
    if unclosed_dead:
        return "COUNTEREXAMPLE", (
            f"signed out clients are dropped without close() in mixed results; input=size 2, outcomes "
            f"{min(unclosed_dead, key=len)}: the signed out client has closed=0 after start; affected "
            f"{len(unclosed_dead)} of {cases} outcome vectors (every vector with at least one live and one signed "
            f"out client). Everything else held for all {cases} vectors: no IndexError, AuthError iff all connected "
            f"are signed out (and those are closed), the first init error iff none connected, otherwise exactly "
            f"the live clients once each in `free`. Not closed by gemweb either: {unclosed_err} clients whose init "
            f"raised (the library's own init cleanup was not checked). Size clamps {clamp}. Extra: with a "
            f"cookies.json that is valid JSON but not an object: {hole}")
    return "PROVED", f"Pool.start outcome table holds (exhaustive, {cases} cases)"


# ================================================================ Q22
class RecPool:
    made = []

    def __init__(s, size=4):
        s.size, s.started, s.closed = size, 0, 0
        RecPool.made.append(s)

    async def start(s, eager=False):
        s.started += 1
        return s

    def acquire(s):
        raise AssertionError("not used: run_queue is stubbed")

    async def close(s):
        s.closed += 1


def _valid(jobs, parallel, refs, size, resolution, gif, chat, aspect, exists):
    """Declarative restatement of the argument rules (gemweb.py 1083-1106)."""
    if not jobs or not 1 <= parallel <= 4:
        return False
    if refs and (len(refs) > 10 or not all(r in exists for r in refs)):
        return False
    sz = (size or "native").lower()
    if sz == "4k":
        return False
    if resolution:
        if gif:
            return False
        table = {f"{row[s][0]}x{row[s][1]}": (a, s) for a, row in gemweb.RESOLUTIONS.items()
                 for s in ("1k", "2k", "native")}
        if resolution not in table:
            return False
        a, s2 = table[resolution]
        if aspect and aspect != a:
            return False
        if sz != "native" and sz != s2 and gemweb.RESOLUTIONS[a].get(sz) != gemweb.RESOLUTIONS[a][s2]:
            return False
        aspect, sz = a, s2
    if sz not in gemweb.SIZES or (gif and sz != "native"):
        return False
    if aspect and aspect not in GC.IMAGE_ASPECTS:
        return False
    return not (chat and (aspect or gif))


@check("Q22")
async def q22():
    ref_ok = RUN / "q22_ref.png"
    ref_ok.write_bytes(PNG)
    missing = str(RUN / "q22_missing.png")
    exists = {str(ref_ok)}
    rq_calls = []

    async def fake_rq(pool, jobs, parallel, out, *a, **k):
        rq_calls.append((pool, parallel))
        return [], [], []
    gemweb.Pool, gemweb.run_queue = RecPool, fake_rq
    out = str(RUN / "q22_out")
    bad, other_exc, cases, n_valid = [], collections.Counter(), 0, 0
    first_other = {}
    grid = itertools.product(
        ([], ["x"]), range(0, 6), (None, [str(ref_ok)], [str(ref_ok)] * 11, [missing]),
        ("native", "2k", "1k", "4k", "8k", None, "NATIVE", "2K"),
        (None, "2336x1752", "3840x2160", "2048x2048", "1024x576"),
        (False, True), (False, True), (None, "1:1", "16:9", "2:1", ""), ((False, False), (True, True)))
    for jobs, parallel, refs, size, resolution, gif, chat, aspect, (keep, verify) in grid:
        cases += 1
        if cases % 5000 == 0:
            LOGS.clear()
        own = cases % 7 != 0
        given = None if own else RecPool()
        RecPool.made.clear()
        rq_calls.clear()
        exc = None
        try:
            await gemweb.generate_jobs(list(jobs), out, None, keep, refs, False, aspect, gif, chat, False, verify,
                                       parallel, echo=False, size=size, pool=given, resolution=resolution)
        except Exception as e:
            exc = e
        ok = _valid(jobs, parallel, refs, size, resolution, gif, chat, aspect, exists)
        n_valid += ok
        why = None
        if ok:
            if exc is not None:
                why = f"valid arguments raised {type(exc).__name__}: {exc}"
            elif own and not (len(RecPool.made) == 1 and (RecPool.made[0].started, RecPool.made[0].closed) == (1, 1)):
                why = "own pool not started and closed exactly once"
            elif not own and (RecPool.made or given.closed or given.started):
                why = "a pool that was passed in was started, closed or replaced"
            elif len(rq_calls) != 1:
                why = "run_queue not called once"
        else:
            if RecPool.made or rq_calls or (given is not None and (given.started or given.closed)):
                why = "invalid arguments touched a pool or reached run_queue"
            elif not isinstance(exc, ValueError):
                other_exc[type(exc).__name__] += 1
                first_other.setdefault(type(exc).__name__, dict(size=size, resolution=resolution, aspect=aspect,
                                                                gif=gif, chat=chat, parallel=parallel))
        if why:
            bad.append((dict(jobs=jobs, parallel=parallel, refs=bool(refs), size=size, resolution=resolution, gif=gif,
                             chat=chat, aspect=aspect), why))
    # exit paths of a pool that generate_jobs made itself
    paths = {}

    async def rq_boom(*a, **k):
        raise RuntimeError("queue blew up")

    async def rq_hang(*a, **k):
        await REAL_SLEEP(30)
    for name, stub in (("run_queue raises", rq_boom), ("cancelled", rq_hang)):
        gemweb.run_queue = stub
        RecPool.made.clear()
        task = asyncio.ensure_future(gemweb.generate_jobs(["x"], out, echo=False))
        if name == "cancelled":
            await REAL_SLEEP(0.02)
            task.cancel()
        try:
            await task
            got = "returned"
        except BaseException as e:
            got = type(e).__name__
        paths[name] = (got, [(p.started, p.closed) for p in RecPool.made])
    gemweb.run_queue = fake_rq
    for name, err in (("start raises AuthError", AuthError("x")), ("start raises RuntimeError", RuntimeError("down"))):
        class BadPool(RecPool):
            async def start(s, eager=False, err=err):
                raise err
        gemweb.Pool = BadPool
        RecPool.made.clear()
        try:
            await gemweb.generate_jobs(["x"], out, echo=False)
            got = "returned"
        except Exception as e:
            got = f"{type(e).__name__}: {str(e)[:60]}"
        paths[name] = (got, [(p.started, p.closed) for p in RecPool.made])
    gemweb.Pool = RecPool
    paths_ok = (paths["run_queue raises"] == ("RuntimeError", [(1, 1)]) and paths["cancelled"] == ("CancelledError", [(1, 1)])
                and paths["start raises AuthError"][0].startswith("QueueStop")
                and paths["start raises RuntimeError"][0].startswith("QueueStop: could not connect"))
    # the MCP caller: Service.call opens the warm pool before generate_jobs validates anything

    class FakeService:
        def __init__(s):
            s.users = s.got = s.dropped = 0
            s.pool = RecPool()

        async def _get_pool(s):
            s.got += 1
            s.users += 1
            return s.pool

        async def _drop_pool(s):
            s.dropped += 1
    mcp = {}
    seen_jobs = []

    async def rq_jobs(pool, jobs, *a, **k):
        seen_jobs.append(list(jobs))
        return [], [], []
    gemweb.run_queue = rq_jobs
    for name, args in (
            ("prompts=[]", {"prompts": []}),
            ("size='8k'", {"prompts": ["x"], "size": "8k"}),
            ("resolution='3840x2160'", {"prompts": ["x"], "resolution": "3840x2160"}),
            ("missing input image", {"prompts": ["x"], "input_images": [missing]}),
            ("gif with resolution", {"prompts": ["x"], "format": "gif", "resolution": "2048x2048"}),
            ("size='hd' with resolution", {"prompts": ["x"], "size": "hd", "resolution": "2336x1752"}),
            ("size=5", {"prompts": ["x"], "size": 5}),
            ("one prompt over the cap", {"prompts": ["x"] * (gemweb.MCP_MAX_JOBS + 1)}),
            ("format='png'", {"prompts": ["x"], "format": "png"}),
            ("prompts='abc' (a str, not a list)", {"prompts": "abc"})):
        fs = FakeService()
        seen_jobs.clear()
        try:
            await gemweb.Service.call(fs, args)
            got = "returned" + (f", jobs sent {seen_jobs[0]}" if seen_jobs else "")
        except Exception as e:
            got = type(e).__name__
        mcp[name] = f"{got}, pool opened {fs.got}x, users left {fs.users}"
    restore()
    pool_first = [k for k, v in mcp.items() if "pool opened 1x" in v and not v.startswith("returned")]
    if bad or not paths_ok:
        return "COUNTEREXAMPLE", f"generate_jobs contract broken; input={short(bad[:1], 260)} exit paths={paths}"
    if other_exc or pool_first:
        return "COUNTEREXAMPLE", (
            f"two gaps; (1) input=generate_jobs(['x'], size='8k', resolution='2336x1752') raises KeyError, not "
            f"ValueError (resolve_resolution indexes RESOLUTIONS[a][size] at 760 before the size check at 1099): "
            f"non ValueError rejections {dict(other_exc)} of {cases - n_valid} invalid combinations, first "
            f"{first_other}; (2) the MCP path opens the warm pool before validating: {mcp}. Held for all {cases} "
            f"grid combinations ({n_valid} valid): invalid arguments never touch a pool or run_queue, valid ones "
            f"start and close an own pool exactly once and never close a pool passed in; exit paths: {paths}")
    return "PROVED", f"validation precedes any connection and pool ownership is exact (exhaustive, {cases} cases)"


# ================================================================ Q23
@check("Q23")
async def q23():
    R, S = gemweb.RESOLUTIONS, gemweb.SIZES
    checks = {}
    checks["IMAGE_ASPECTS == ASPECT_CHOICES == RESOLUTIONS keys (same order)"] = (
        tuple(GC.IMAGE_ASPECTS) == tuple(gemweb.ASPECT_CHOICES) == tuple(R))
    checks["every row has exactly the SIZES keys"] = all(set(row) == set(S) for row in R.values())
    src_q = inspect.getsource(gemweb.run_queue)
    checks["SIZES['2k'] is the literal used 3 times in run_queue"] = (
        S["2k"] == "=s2048-rj" and src_q.count('"=s2048-rj"') == 3)
    owners = collections.defaultdict(set)
    for a, row in R.items():
        for s in S:
            owners[gemweb.res_str(row[s])].add(a)
    checks["each resolution string belongs to one aspect"] = all(len(v) == 1 for v in owners.values())
    cells = 0
    round_trip = True
    for a, row in R.items():
        for s in S:
            cells += 1
            a2, s2 = gemweb.resolve_resolution(gemweb.res_str(row[s]))
            round_trip &= (a2 == a and R[a2][s2] == row[s])
            round_trip &= gemweb.resolve_resolution(gemweb.res_str(row[s]), a, s) == (a2, s2)
            for other in R:
                if other != a:
                    try:
                        gemweb.resolve_resolution(gemweb.res_str(row[s]), other)
                        round_trip = False
                    except ValueError:
                        pass
            for other_s in S:
                same = R[a][other_s] == row[s] or other_s == "native"
                try:
                    gemweb.resolve_resolution(gemweb.res_str(row[s]), None, other_s)
                    round_trip &= same
                except ValueError:
                    round_trip &= not same
    checks["resolve_resolution round trips every cell and rejects every disagreeing aspect or size"] = round_trip
    checks["14 distinct resolutions over 15 cells"] = (cells == 15 and len(owners) == 14)
    shape = True
    for a, row in R.items():
        aw, ah = map(int, a.split(":"))
        for s in S:
            w, h = row[s]
            shape &= abs(w / h - aw / ah) < 0.01
        shape &= max(row["2k"]) == 2048 and max(row["1k"]) == 1024
    checks["every cell matches its aspect within 1 percent; long edge 2048 (2k) and 1024 (1k)"] = shape
    props = gemweb.TOOLS[0]["inputSchema"]["properties"]
    checks["MCP enums match the tables"] = (
        props["size"]["enum"] == list(S) and props["aspect_ratio"]["enum"] == list(gemweb.ASPECT_CHOICES)
        and set(props["resolution"]["enum"]) == set(gemweb.resolution_options()))
    checks["CLI size choices are SIZES plus the rejected 4k"] = (
        '["native", "2k", "1k", "4k"]' in inspect.getsource(gemweb.gen) and set(S) == {"native", "2k", "1k"})
    checks["Service tests the same 'queue stopped:' prefix run_queue writes"] = (
        'n.startswith("queue stopped:")' in inspect.getsource(gemweb.Service._generate)
        and 'notes.append(f"queue stopped: {stop[\'reason\']}")' in src_q)
    # stop reason set  <=>  exactly one, last, 'queue stopped:' note; every other note starts with 'job i/n:'
    stops = {"auth": lambda: AuthError("a"), "limit": lambda: UsageLimitExceededError("l"),
             "block": lambda: TemporarilyBlockedError("b"), "401": lambda: APIError("x", status_code=401),
             "403": lambda: APIError("x", status_code=403), "429": lambda: APIError("x", status_code=429)}
    plain = {"ok": "ok", "refuse": "refuse", "timeout": lambda: GemTimeout("t"), "dlfail": "dlfail"}
    runs, note_ok = 0, True
    gemweb.run_log = lambda entry: None
    for first in list(stops) + list(plain):
        for second in list(stops) + list(plain):
            for par in (1, 2):
                runs += 1
                m = {"p1": [{**stops, **plain}[first]], "p2": [{**stops, **plain}[second]]}
                c = Client(scripted(m))
                G.events = []
                _, failed, notes = await rq(c, ["p1", "p2"], par, RUN / "q23", verify=False)
                stopped = any(e[0] == "stopraise" for e in G.events)
                marks = [n for n in notes if n.startswith("queue stopped:")]
                note_ok &= (len(marks) == (1 if stopped else 0)) and (not stopped or notes[-1] == marks[0])
                note_ok &= all(re.match(r"job \d+/\d+: ", n) for n in notes if n not in marks)
    shutil.rmtree(RUN / "q23", ignore_errors=True)
    checks[f"stop set <=> one final 'queue stopped:' note ({runs} runs)"] = note_ok
    # facts for the regression guard
    GC.IMAGE_ASPECTS = tuple(GC.IMAGE_ASPECTS) + ("21:9",)
    try:
        await gemweb.generate_jobs(["x"], str(RUN / "q23o"), aspect="21:9", pool=RecPool(), echo=False)
        new_aspect = "accepted"
    except Exception as e:
        new_aspect = type(e).__name__
    GC.IMAGE_ASPECTS = ORIG_ASPECTS
    c = Client(lambda p, k: gemweb.QueueStop(""))
    _, f_e, n_e = await rq(c, ["a", "b"], 1, newdir("q23e"))
    empty_stop = (c.total, [f[2] for f in f_e], n_e)
    failed_checks = [k for k, v in checks.items() if not v]
    if failed_checks:
        return "COUNTEREXAMPLE", f"tables disagree; input={failed_checks}"
    return "PROVED", (
        f"all table agreements hold (exhaustive, {len(checks)} checks over 5 aspects x 3 sizes = 15 cells, 14 "
        f"resolutions, 75 aspect and 45 size cross checks, {runs} stop note runs): {'; '.join(checks)}. Regression "
        f"facts: an aspect added to the library's IMAGE_ASPECTS but not to RESOLUTIONS makes generate_jobs raise "
        f"{new_aspect} at 1115; a QueueStop('') inside a job does not stop the queue (calls, messages, notes) = "
        f"{empty_stop}")


# ================================================================ Q24
def _spec_gifs(node):
    out, stack = [], [node]
    while stack:
        n = stack.pop()
        if isinstance(n, list):
            if len(n) > 11 and n[11] == "image/gif" and isinstance(n[3], str) and n[3].startswith("https://"):
                out.append(n[3])
            stack.extend(reversed(n))
    return out


def _spec_prompts(node):
    out, stack = [], [node]
    tag = gemweb.AI_TAG
    while stack:
        n = stack.pop()
        if isinstance(n, list):
            stack.extend(reversed(n))
        elif isinstance(n, str) and n.endswith(tag) and len(n) > len(tag) + 3:
            out.append(n[:len(n) - len(tag)])
    return out


def _rand_turn(rnd, depth=0):
    tag = gemweb.AI_TAG
    r = rnd.random()
    if depth > 4 or r < 0.3:
        return rnd.choice([None, 1, "", "x", tag, "abc" + tag, "abcd" + tag, "A photo of eggs" + tag,
                           "eggs" + tag + " and more", tag + tag, "ends" + tag + "\n", "https://lh3.x/y", True, 2.5])
    if r < 0.42:
        link = rnd.choice(["https://lh3.googleusercontent.com/gg/g1", "https://lh3.googleusercontent.com/gg/g2",
                           "http://plain/g3", "", None, 5, ["https://nested"], "HTTPS://upper/g4"])
        mime = rnd.choice(["image/gif"] * 5 + ["image/png", None, ["image/gif"], "IMAGE/GIF"])
        node = [None, _rand_turn(rnd, depth + 1), None, link] + [None] * 7 + [mime]
        if rnd.random() < 0.2:
            node = node[:rnd.choice([4, 11])]
        if rnd.random() < 0.3:
            node += [_rand_turn(rnd, depth + 1)]
        return node
    if r < 0.5:
        return {"k": _rand_turn(rnd, depth + 1), "g": [None] * 3 + ["https://in.dict/g"] + [None] * 7 + ["image/gif"]}
    return [_rand_turn(rnd, depth + 1) for _ in range(rnd.randint(0, 5))]


@check("Q24")
async def q24():
    rnd = random.Random(2424)
    bad, cases = [], 0
    for case in range(4000):
        cases += 1
        t = _rand_turn(rnd)
        if list(gemweb._gif_urls(t)) != _spec_gifs(t):
            bad.append(("_gif_urls", short(t)))
        if list(gemweb._rendered_prompts(t)) != _spec_prompts(t):
            bad.append(("_rendered_prompts", short(t)))
    # read_turns and rendered_prompt over random parts
    rt = 0
    for case in range(600):
        rt += 1
        parts, want, escapes = [], [], False
        for _ in range(rnd.randint(0, 5)):
            kind = rnd.choice(["good", "good", "good", "short", "none", "int", "notjson", "nonstr", "dict", "str"])
            if kind == "good":
                turn = _rand_turn(rnd)
                parts.append(["wrb.fr", "hNvQHb", json.dumps(turn)])
                if not escapes:
                    want.append(turn)
            elif kind == "short":
                parts.append(["wrb.fr"])
            elif kind == "none":
                parts.append(None)
            elif kind == "int":
                parts.append(7)
            elif kind == "notjson":
                parts.append(["wrb.fr", "x", "{not json"])
            elif kind == "nonstr":
                parts.append(["wrb.fr", "x", None])
            elif kind == "str":
                parts.append("ab")
            else:
                parts.append({"a": 1})
                escapes = True
        if not parts:
            continue
        c = Client()

        async def be(reqs, parts=parts):
            return RpcResp(json.dumps(parts))
        c._batch_execute = be
        try:
            got = await gemweb.read_turns(c, "c_1")
            if escapes or got != want:
                bad.append(("read_turns", short(parts)))
        except KeyError:
            if not escapes:
                bad.append(("read_turns raised KeyError", short(parts)))
        except Exception as e:
            bad.append((f"read_turns raised {type(e).__name__}", short(parts)))
        if not escapes:
            first = next((x for t in want for x in _spec_prompts(t)), None)
            if await gemweb.rendered_prompt(c, "c_1") != first:
                bad.append(("rendered_prompt", short(parts)))
    # fetch_gifs: never raises, bounded by wait plus one poll, distinct links in first seen order
    fg = 0
    for case in range(600):
        fg += 1
        wait = rnd.choice([0.5, 5, 25, 55])
        polls = []
        for _ in range(9):
            r = rnd.random()
            if r < 0.3:
                polls.append(rnd.choice([KeyError("k"), RecursionError("deep"), OSError("net"), GemTimeout("t"),
                                         ValueError("v"), MemoryError("m"), AuthError("a")]))
            elif r < 0.8:
                polls.append([])
            else:
                polls.append([rnd.choice(["https://l/a", "https://l/b", "https://l/c"]) for _ in range(rnd.randint(1, 5))])
        n = {"n": 0}
        c = Client()

        async def be(reqs, polls=polls, n=n):
            p = polls[min(n["n"], 8)]
            n["n"] += 1
            if isinstance(p, BaseException):
                raise p
            return RpcResp(json.dumps([["wrb.fr", "x", json.dumps(
                [[None, None, None, u] + [None] * 7 + ["image/gif"] for u in p])]]))
        c._batch_execute = be
        last = int(wait // 10) + 1          # the poll index after which the deadline has passed
        hit = next((j for j, p in enumerate(polls[:last + 1]) if isinstance(p, list) and p), None)
        want = list(dict.fromkeys(polls[hit])) if hit is not None else []
        v0 = CLOCK.offset
        try:
            got = await gemweb.fetch_gifs(c, "c_1", wait)
        except Exception as e:
            bad.append(("fetch_gifs raised", type(e).__name__))
            continue
        took = CLOCK.offset - v0
        if got != want or took > wait + 10 + 1e-6 or n["n"] != (hit if hit is not None else last) + 1:
            bad.append(("fetch_gifs", wait, short(polls, 80), got, round(took, 1), n["n"]))
    # deep nesting: RecursionError is absorbed by fetch_gifs and reported as a note by the read back
    deep = "[" * 100000 + "]" * 100000
    c = Client()

    async def be_deep(reqs):
        return RpcResp(json.dumps([["wrb.fr", "x", deep]]))
    c._batch_execute = be_deep
    try:
        deep_gif = await gemweb.fetch_gifs(c, "c_1", 5)
    except Exception as e:
        deep_gif = type(e).__name__
        bad.append(("fetch_gifs deep nesting", deep_gif))
    s_d, f_d, n_d = await rq(c, ["x"], 1, newdir("q24"), temporary=False, verify=True)
    deep_note = [n.split(": ", 1)[1] for n in n_d]
    # model only: the first tagged string wins, so an echoed user prompt ending with the tag would be returned
    echo_turn = [["user wrote this, AI generated"], [["what the model rendered, AI generated"]]]
    c = Client()

    async def be_echo(reqs):
        return RpcResp(json.dumps([["wrb.fr", "x", json.dumps(echo_turn)]]))
    c._batch_execute = be_echo
    echoed = await gemweb.rendered_prompt(c, "c_1")
    if bad:
        return "COUNTEREXAMPLE", f"turn helpers broken in {len(bad)} cases; input={short(bad[0], 260)}"
    return "HELD", (
        f"_gif_urls and _rendered_prompts equal an independent iterative spec on {cases} random nested turns; "
        f"read_turns skips unparsable parts and rendered_prompt returns the first tagged leaf on {rt} random part "
        f"lists; fetch_gifs never raised, stopped within wait + one poll and returned distinct links in first seen "
        f"order on {fg} seeded poll scripts with 7 exception types (property, {cases + rt + fg} cases). A dict part "
        f"makes read_turns raise KeyError (absorbed by both callers). 100000 deep nesting: fetch_gifs returned "
        f"{deep_gif}, the read back became the note {deep_note}. Model only, not checked on real turn data: when a "
        f"user prompt that ends with the tag is listed first, rendered_prompt returns {echoed!r}")


# ================================================================ Q25
@check("Q25")
async def q25():
    # ensure_running: init exactly when the attribute exists and is falsy (exhaustive over 9 values)
    ens_bad = []
    for label, val in (("missing", None), ("True", True), ("False", False), ("None", None), ("0", 0), ("1", 1),
                       ("''", ""), ("'x'", "x"), ("[]", [])):
        class Cl:
            inits = 0

            async def init(s, **kw):
                s.inits += 1
                s._running = True
        cl = Cl()
        if label != "missing":
            cl._running = val
        await gemweb.ensure_running(cl)
        first = cl.inits
        await gemweb.ensure_running(cl)
        want = 0 if label == "missing" else int(not val)
        if first != want or cl.inits != want:
            ens_bad.append((label, first, cl.inits))
    # the generation ceiling works: timeout, exactly one close, one init before the next request
    gemweb.JOB_TIMEOUT = 0.05

    async def hang_then_ok(p, k):
        if k == 0:
            await REAL_SLEEP(30)
        return "ok"
    c = Client(hang_then_ok)
    s0, f0, _ = await asyncio.wait_for(rq(c, ["x"], 1, newdir("q25")), 10)
    ceiling = (len(s0), c.total, c.closed, c.inits)
    ceiling_ok = ceiling == (1, 2, 1, 1)

    async def never(*a, **k):
        await REAL_SLEEP(30)

    def stage_client(stage):
        if stage == "download GET":
            return Client(route=lambda u: never()), {}
        if stage == "original RPC (c8o8Fe)":
            c = OrigClient()
            c._batch_execute = never
            return c, {"image_type": RawImg}
        if stage == "original hop GET":
            return OrigClient(route=lambda u: never() if ("=d-I" in u or "rd-gg" in u) else Resp(200, JPG)), \
                {"image_type": RawImg}
        if stage == "delete_chat":
            c = Client()
            c.delete_chat = never
            return c, {}
        if stage == "rendered prompt read back":
            c = Client()
            c._batch_execute = never
            return c, {"verify": True, "temporary": False}
        if stage == "client.init in ensure_running":
            c = Client()
            c._running = False
            c.init = never
            return c, {}
        c = Client(lambda p, k: Out([], "", cid="c_g"))
        c._batch_execute = never
        return c, {"temporary": False, "image_tool": {"aspect": None, "format": "gif"}}
    hung = {}
    for stage in ("download GET", "original RPC (c8o8Fe)", "original hop GET", "delete_chat",
                  "rendered prompt read back", "client.init in ensure_running", "GIF poll RPC"):
        c, kw = stage_client(stage)
        t0 = _time.monotonic()
        try:
            await asyncio.wait_for(rq(c, ["x"], 1, newdir("q25"), **kw), 0.3)
            hung[stage] = False
        except asyncio.TimeoutError:
            hung[stage] = True
        await _reap(_pending_one_tasks())
        if gemweb.busy_slots():
            hung[stage] = "slot leaked after cancel"
    gemweb.JOB_TIMEOUT = ORIG["JOB_TIMEOUT"]
    defaults = ('getattr(client, "_running", True)' in inspect.getsource(gemweb.ensure_running),
                'getattr(c, "_running", False)' in inspect.getsource(REAL_REFRESH))
    stuck = [k for k, v in hung.items() if v]
    if ens_bad or not ceiling_ok:
        return "COUNTEREXAMPLE", f"ensure_running or the generation ceiling is broken; input={ens_bad} ceiling={ceiling_ok}"
    if stuck:
        return "COUNTEREXAMPLE", (
            f"only generate_content is under JOB_TIMEOUT; input=a download GET that never answers, JOB_TIMEOUT="
            f"0.05 s: run_queue was still waiting after 0.3 s (6x the ceiling) and only ended when cancelled; "
            f"stages with no gemweb timeout: {stuck} ({len(stuck)} of {len(hung)}). The part that holds: a hung "
            f"generate_content timed out, the client was closed once and initialised once before the retry "
            f"(saved, calls, closes, inits)={ceiling}; ensure_running calls init "
            f"exactly when _running exists and is falsy (exhaustive, 9 values, twice each). ensure_running treats "
            f"a missing _running as running, refresh_session as not running: {defaults}. In production these "
            f"stages lean on the library session timeout, which was not exercised here")
    return "HELD", f"every stage ended within the ceiling (model, {len(hung) + 10} cases)"


# ================================================================ Q26
def _spec_stem(prompt):
    cur = ""
    for ch in prompt.lower():
        if ch in "abcdefghijklmnopqrstuvwxyz0123456789":
            cur += ch
        elif not cur.endswith("_"):
            cur += "_"
    return cur.strip("_")[:40] or "image"


RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


@check("Q26")
async def q26():
    dims_bad = []

    def probe(data):
        try:
            r = gemweb.image_dims(data)
        except Exception as e:
            dims_bad.append((data[:40], type(e).__name__))
            return
        if r is not None and not (isinstance(r, tuple) and len(r) == 2 and all(isinstance(x, int) for x in r)):
            dims_bad.append((data[:40], r))
    exhaustive = 0
    for prefix in (b"", b"\xff\xd8\xff", PNG_MAGIC, PNG_MAGIC + b"\0" * 8, b"\xff\xd8\xff\xc0\0\0\0", b"\xff\xd8"):
        probe(prefix)
        exhaustive += 1
        for a in range(256):
            probe(prefix + bytes([a]))
            exhaustive += 1
        if prefix in (b"", b"\xff\xd8\xff", PNG_MAGIC + b"\0" * 8, b"\xff\xd8\xff\xc0\0\0\0"):
            for a in range(256):
                for b in range(256):
                    probe(prefix + bytes([a, b]))
            exhaustive += 65536
    rnd = random.Random(2626)
    hot = [0xFF, 0xFF, 0xFF, 0xC0, 0xC1, 0xC2, 0xD8, 0xD9, 0x00, 0x00, 0xE0, 0xFE]
    randoms = 0
    for case in range(60000):
        randoms += 1
        body = bytes(rnd.choice(hot) if rnd.random() < 0.6 else rnd.getrandbits(8) for _ in range(rnd.randint(0, 60)))
        probe(rnd.choice([b"\xff\xd8\xff", b"\xff\xd8\xff", PNG_MAGIC, b""]) + body)
    # file names: random prompts through the real queue (run_log stubbed so lone surrogates get that far)
    gemweb.run_log = lambda entry: None
    pieces = ["a", "Z", "9", " ", "\n", "\t", "\0", "/", "\\", "..", ".", ":", "*", "?", "<", ">", "|", '"', "con", "NUL",
              "com1", "LPT9", "aux.txt", "prn", "\u00e9", "\u00df", "\u0130", "\u212a", "\u01c5", "\u0663", "\uff21\uff22",
              "\u65e5\u672c", "\u202e", "\ufeff", "\U0001f600", "\ud800", "\udfff", "_", "__", "-", "%20", "x" * 70,
              "C:\\Windows\\System32", "../../etc/passwd", "image", "j1", "=d"]
    name_re = re.compile(r"^([a-z0-9_]{1,40})_(\d{8}-\d{6})_j(\d+)_(\d+)(-\d+)?\.jpg$")
    name_bad, names, n_prompts = [], set(), 0
    fixed = ["con", "nul", "CON.txt", "", "   ", "!!!", "\ud800", "a" * 5000, "..\\..\\x", "com1", "\u65e5\u672c\u8a9e", "_", "a_" * 30]
    d = newdir("q26")
    for batch in range(20):
        jobs = (fixed if batch == 0 else []) + [
            "".join(rnd.choice(pieces) for _ in range(rnd.randint(0, 8))) for _ in range(100)]
        n_prompts += len(jobs)
        saved, failed, _ = await rq(Client(), jobs, 4, d)
        if failed or len(saved) != len(jobs):
            name_bad.append(("not all saved", short(failed[:1])))
        for pth in saved:
            name = Path(pth).name
            m = name_re.match(name)
            if not m:
                name_bad.append(("name shape", name))
                continue
            prompt = jobs[int(m.group(3)) - 1]
            if m.group(1) != _spec_stem(prompt):
                name_bad.append(("stem", prompt[:40], m.group(1)))
            if (not name.isascii() or name.split(".")[0].upper() in RESERVED or name[-1] in ". "
                    or name in names or Path(pth).parent != d):
                name_bad.append(("unsafe or repeated name, or outside the folder", name))
            names.add(name)
    longest = max(map(len, names))
    shutil.rmtree(d, ignore_errors=True)
    if dims_bad or name_bad:
        return "COUNTEREXAMPLE", f"save path helper broken; input={short((dims_bad + name_bad)[0], 260)}"
    return "HELD", (
        f"image_dims never raised and returned None or two ints on {exhaustive} exhaustive short inputs (every 0, "
        f"1 and 2 byte tail after 4 prefixes, every 1 byte tail after 2 more) plus {randoms} seeded marker heavy "
        f"inputs; {n_prompts} hostile prompts (reserved device names, separators, traversal, control characters, "
        f"lone surrogates, 5000 characters, empty) all produced names matching "
        f"[a-z0-9_]{{1,40}}_<stamp>_j<idx>_<n>[-k].jpg with the stem equal to an independent spec, ASCII, never a "
        f"reserved device name, never ending in a dot or space, all distinct and inside the output folder; longest "
        f"name {longest} characters (property, {exhaustive + randoms + n_prompts} cases). Not checked: total path "
        f"length against the 260 character limit (LongPathsEnabled is on for this machine)")


# ================================================================ runner
async def main():
    t_all = _time.monotonic()
    results = []
    only = set(sys.argv[1:])
    for qid, fn in CHECKS:
        if only and qid not in only:
            continue
        t0 = _time.monotonic()
        try:
            verdict, text = await asyncio.wait_for(fn(), 120)
        except BaseException as e:
            traceback.print_exc()
            verdict, text = "UNVERIFIED", f"harness error {type(e).__name__}: {e}"
        try:
            restore()
            await _reap(_pending_one_tasks())
        except Exception:
            traceback.print_exc()
        results.append((qid, verdict))
        print(f"{verdict} {qid} {text} [{_time.monotonic() - t0:.1f}s]", flush=True)
    count = collections.Counter(v for _, v in results)
    print(f"SUMMARY {len(results)} invariants: {count['PROVED']} proved, {count['HELD']} held, "
          f"{count['COUNTEREXAMPLE']} counterexample(s), {count['KNOWN-LIMIT']} known limit(s), "
          f"{count['UNVERIFIED']} unverified, {_time.monotonic() - t_all:.1f}s", flush=True)
    return 1 if count["COUNTEREXAMPLE"] else 0


if __name__ == "__main__":
    try:
        code = asyncio.run(main())
    finally:
        try:
            restore()
        except Exception:
            pass
        shutil.rmtree(RUN, ignore_errors=True)
    sys.exit(code)
