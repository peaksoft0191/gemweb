"""Invariant checks for gemweb.py. Lens: files, locks, slots, cookies, session.

Run with the vetted venv python and -I:
    <the library's venv python> -I inv_files.py

One line per invariant:
    PROVED <id> ...          exhaustive enumeration, bounded model, or a code argument backed by AST checks
    HELD <id> ...            seeded property test found no violation
    COUNTEREXAMPLE <id> ...  a run of the real gemweb functions broke the statement (a finding, kept on purpose)
    UNVERIFIED <id> ...      could not be executed here
Exit code 1 when at least one counterexample exists.

No network, no real private folder: GEMWEB_PRIVATE, GEMINI_COOKIE_PATH, TEMP and TMP all point into a
fresh scratch folder that is removed at the end. gemweb.py and the library are never edited.
"""
import ast
import asyncio
import contextlib
import ctypes
import errno
import importlib
import importlib.util
import inspect
import io
import itertools
import json
import os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
import random
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
import types
import uuid
from pathlib import Path

GEMWEB_DIR = str(Path(__file__).resolve().parent.parent)  # the gemweb folder this test belongs to
T_START = time.perf_counter()
_BASE = (Path(os.environ["GEMWEB_INV_SCRATCH"]) / "inv_files" if os.environ.get("GEMWEB_INV_SCRATCH")
         else Path(os.environ.get("TEMP") or os.environ.get("TMP") or ".") / "gemweb_inv_files")
ROOT = _BASE / ("run_" + uuid.uuid4().hex[:10])
PRIV = ROOT / "priv"
(ROOT / "tmp").mkdir(parents=True)
PRIV.mkdir()
os.environ["GEMWEB_PRIVATE"] = str(PRIV)
os.environ["GEMINI_COOKIE_PATH"] = str(PRIV / "cache")
os.environ["TEMP"] = os.environ["TMP"] = str(ROOT / "tmp")  # the library's fallback cache dir is %TEMP%
for _k in ("GEMWEB_ACCOUNT", "GEMINI_ACCOUNT_INDEX"):
    os.environ.pop(_k, None)
sys.path.insert(0, GEMWEB_DIR)
import gemweb  # noqa: E402

assert Path(gemweb.PRIVATE) == PRIV and ".gemini_webapi_private" not in str(gemweb.PRIVATE)
import gemini_webapi  # noqa: E402
from gemini_webapi.exceptions import AuthError, TimeoutError as GemTimeout  # noqa: E402

RMOD = importlib.import_module("gemini_webapi.utils.rotate_1psidts")
RMOD = sys.modules["gemini_webapi.utils.rotate_1psidts"]  # the package re-exports a function of the same name
SRC = Path(gemweb.__file__).read_text(encoding="utf-8")
TREE = ast.parse(SRC)

LOGS = []
gemweb.log = lambda msg: LOGS.append(str(msg))  # keep stderr quiet
_RS = asyncio.sleep
REAL_TIME_SLEEP, REAL_MONO, REAL_TIME = time.sleep, time.monotonic, time.time
REAL_FSYNC, REAL_REPLACE = os.fsync, os.replace


async def _fast_sleep(t, *a, **k):
    await _RS(min(t, 0.01), *a, **k)


asyncio.sleep = _fast_sleep  # gemweb.asyncio is this module: retry and slot waits become 10 ms

P, T = "__Secure-1PSID", "__Secure-1PSIDTS"
BASE = {P: "A", T: "t0", "SID": "s"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 2000
JPG = b"\xff\xd8\xff\xe0" + b"\0" * 2000
_seq = itertools.count(1)
_rot = itertools.count(1)


def say(line):
    print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)


def short(x, n=160):
    s = ascii(x) if not isinstance(x, str) else x
    return s if len(s) <= n else s[:n] + "..."


def reset():
    """Empty the scratch private folder."""
    PRIV.mkdir(parents=True, exist_ok=True)
    for p in list(PRIV.iterdir()):
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, onerror=_force_rm)
        else:
            _force_rm(None, p, None)


def _force_rm(func, path, exc):
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    with contextlib.suppress(OSError):
        (os.rmdir if os.path.isdir(path) else os.unlink)(path)


def newdir(tag, make=False):
    d = ROOT / "out" / f"{tag}_{next(_seq)}"
    if make:
        d.mkdir(parents=True)
    return d


@contextlib.contextmanager
def patched(obj, name, value):
    missing = object()
    old = vars(obj).get(name, missing) if isinstance(obj, (types.ModuleType, type)) else getattr(obj, name, missing)
    setattr(obj, name, value)
    try:
        yield
    finally:
        if old is missing:
            delattr(obj, name)
        else:
            setattr(obj, name, old)


@contextlib.contextmanager
def fake_clock():
    """time.sleep and time.monotonic on a simulated clock (no real waiting)."""
    c = {"t": 5000.0, "slept": []}

    def fsleep(s):
        c["slept"].append(s)
        c["t"] += s
    with patched(time, "sleep", fsleep), patched(time, "monotonic", lambda: c["t"]):
        yield c


def outcome(fn, *a, **k):
    """('ok', value) or ('raise', ExceptionTypeName, exception)."""
    try:
        return ("ok", fn(*a, **k))
    except BaseException as e:  # noqa: BLE001
        if isinstance(e, KeyboardInterrupt) and not getattr(e, "injected", False) and not str(e) == "injected":
            raise
        return ("raise", type(e).__name__, e)


def tmp_files(folder):
    return sorted(p.name for p in Path(folder).iterdir() if p.name.startswith(".") and p.name.endswith(".tmp"))


def listing(folder):
    return sorted((p.name, p.stat().st_size) for p in Path(folder).iterdir())


def setf(d, path=None):
    path = path or gemweb.COOKIES
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"cookies": d}), encoding="utf-8")


def getf():
    return json.loads(gemweb.COOKIES.read_text(encoding="utf-8"))["cookies"]


# ---------------------------------------------------------------- fakes (no network)

class Ck:
    def __init__(s, n, v, domain=".google.com"):
        s.name, s.value, s.domain, s.path, s.expires = n, v, domain, "/", None

    def is_expired(s):
        return False


class Jar:
    def __init__(s, d):
        s.jar = [Ck(k, v) for k, v in d.items()]

    def set(s, k, v):
        for c in s.jar:
            if c.name == k:
                c.value = v
                return
        s.jar.append(Ck(k, v))

    def get(s, k):
        return next((c.value for c in s.jar if c.name == k), None)


class Resp:
    def __init__(s, code, body=b""):
        s.status_code, s.content, s.http_version = code, body, 2

    def raise_for_status(s):
        if s.status_code >= 400:
            raise RuntimeError(f"HTTP {s.status_code}")


class Http:
    """Stands in for the curl session: image GETs and the RotateCookies POST."""

    def __init__(s, jar, mode="ok", body=JPG):
        s.cookies, s.mode, s.body, s.posts, s.hang = jar, mode, body, 0, False

    async def get(s, url, headers=None):
        if s.hang:
            await _RS(30)
        return Resp(200, s.body)

    async def post(s, url=None, headers=None, data=None):
        s.posts += 1
        if s.mode in ("401", "500"):
            if s.mode == "401":
                s.cookies.set("SIDCC", "set-during-signout")
            return Resp(int(s.mode))
        s.cookies.set(T, f"rot{next(_rot):05d}")
        return Resp(200)


class Img:
    def __init__(s, url):
        s.url = url


class Out:
    def __init__(s, imgs, text="", cid="c_t"):
        s.images, s.text, s.metadata = imgs, text, [cid]


class St:
    def __init__(s, n):
        s.name = n


class FC:
    """Fake client: scripted generate_content plus a cookie jar for rotation and persistence."""

    def __init__(s, cookies=None, script=(), nimg=1, delay=0.003, hook=None, mode="ok", running=True, body=JPG):
        s._jar = Jar(dict(BASE if cookies is None else cookies))
        s._live_client = Http(s._jar, mode, body)
        s.script, s.nimg, s.delay, s.hook, s._running = list(script), nimg, delay, hook, running
        s.calls = s.active = s.max_active = s.closed = s.sets = 0
        s.setter_raises = False

    @property
    def cookies(s):
        return s._jar

    @cookies.setter
    def cookies(s, value):
        if s.setter_raises:
            raise RuntimeError("setter refused")
        s.sets += 1
        for k, v in value.items():
            s._jar.set(k, v)

    async def init(s, **kw):
        s._running = True

    async def close(s):
        s.closed += 1
        s._running = False

    async def delete_chat(s, cid):
        pass

    async def generate_content(s, prompt, files=None, model=None, temporary=False, **kw):
        s.calls += 1
        s.active += 1
        s.max_active = max(s.max_active, s.active)
        try:
            await _RS(s.delay)
            if s.hook:
                r = s.hook(s)
                if inspect.isawaitable(r):
                    await r
            b = s.script.pop(0) if s.script else "ok"
            if b == "hang":
                await _RS(30)
            if isinstance(b, BaseException):
                raise b
            if b == "refuse":
                return Out([], "I can't make that image.")
            return Out([Img(f"https://lh3.googleusercontent.com/gg/x{i}=s1024-rj") for i in range(s.nimg)])
        finally:
            s.active -= 1


class FCG(FC):
    """FC whose images are real library GeneratedImage objects, as generate_jobs and the MCP path require."""

    async def generate_content(s, prompt, **kw):
        out = await FC.generate_content(s, prompt, **kw)
        from gemini_webapi.types.image import GeneratedImage
        out.images = [GeneratedImage.model_construct(url=i.url) for i in out.images]
        return out


class FakeGem(FC):
    """Replaces gemini_webapi.GeminiClient inside Pool.start (constructed from the cookie dict)."""
    instances = []
    make_script = staticmethod(lambda: ())
    hook_all = None

    def __init__(s, cookies=None, **kw):
        super().__init__(cookies=dict(cookies or {}), script=FakeGem.make_script(), running=False, hook=FakeGem.hook_all)
        s.account_status = St("AVAILABLE")
        FakeGem.instances.append(s)


async def rq(client, jobs, out, parallel=4, **kw):
    kw.setdefault("echo", False)
    kw.setdefault("size", "1k")
    return await gemweb.run_queue(client, jobs, parallel, out, None, True, Img, **kw)


def mkpool(clients):
    p = gemweb.Pool(len(clients))
    p.clients = list(clients)
    p.free = asyncio.Queue()
    for c in clients:
        p.free.put_nowait(c)
    p.started_psid = "A"
    return p


PRELUDE = ('import os, sys, time, json, asyncio\nfrom pathlib import Path\n'
           'sys.path.insert(0, r"@GEMWEB_DIR@")\nimport gemweb\n'
           'assert ".gemini_webapi_private" not in str(gemweb.PRIVATE)\n').replace("@GEMWEB_DIR@", GEMWEB_DIR)


def spawn(code, env=None, cwd=None, prelude=PRELUDE):
    e = dict(os.environ)
    e.update(env or {})
    for k in [k for k, v in e.items() if v is None]:
        del e[k]
    return subprocess.Popen([sys.executable, "-I", "-c", prelude + code], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, env=e, cwd=cwd)


def reap(p):
    with contextlib.suppress(Exception):
        p.kill()
    with contextlib.suppress(Exception):
        p.communicate(timeout=10)


def free_after(lock, secs=3.0):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < secs:
        if lock.try_acquire():
            lock.release()
            return True
        REAL_TIME_SLEEP(0.02)
    return False


def readonly_file(p):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    os.chmod(p, stat.S_IREAD)


def writable(p):
    with contextlib.suppress(OSError):
        os.chmod(p, stat.S_IWRITE | stat.S_IREAD)


def exclusive_open(path):
    """Open with share mode 0, as a virus scanner or backup tool may. Returns a closer."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.CreateFileW(str(path), 0x80000000, 0, None, 4, 0x80, None)  # GENERIC_READ, no sharing, OPEN_ALWAYS
    if h is None or h == ctypes.c_void_p(-1).value:
        raise OSError("CreateFileW failed")
    return lambda: k32.CloseHandle(h)


CHECKS = []


def inv(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


# ================================================================ FL-MUTEX

MUTEX_LEN = 6


@inv("FL-MUTEX")
def fl_mutex():
    reset()
    path = PRIV / "m.lock"
    locks = [gemweb.FileLock(path) for _ in range(3)]
    ops = [(i, o) for i in range(3) for o in "tr"]
    n = 0
    for length in range(1, MUTEX_LEN + 1):
        for seq in itertools.product(ops, repeat=length):
            holder = None
            for step, (i, o) in enumerate(seq):
                if o == "t":
                    got, want = locks[i].try_acquire(), holder is None
                    if want:
                        holder = i
                else:
                    locks[i].release()
                    got = want = None
                    if holder == i:
                        holder = None
                held = [k for k in range(3) if locks[k].fh is not None]
                if got is not want or held != ([] if holder is None else [holder]):
                    for lk in locks:
                        lk.release()
                    return "COUNTEREXAMPLE", f"input=sequence {seq[:step + 1]} returned {got}, model says {want}, holders {held}"
            for lk in locks:
                lk.release()
            n += 1
    facts = {"size_after_model": path.stat().st_size}
    # byte 0 is the locked byte, byte 1 is free
    import msvcrt
    a = gemweb.FileLock(path)
    a.try_acquire()
    with open(path, "a+b") as fh:
        def probe(pos):
            fh.seek(pos)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return "locked"
            fh.seek(pos)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            return "free"
        facts["byte0_while_held"], facts["byte1_while_held"] = probe(0), probe(1)
    a.release()
    facts["byte0_after_release"] = "free" if free_after(gemweb.FileLock(path), 0.2) else "locked"
    # other processes: refused while we hold; a killed holder never blocks; leftover content is harmless
    p2 = PRIV / "x.lock"
    mine = gemweb.FileLock(p2)
    mine.try_acquire()
    ch = spawn(f'print(gemweb.FileLock(r"{p2}").try_acquire(), flush=True)')
    facts["other_process_while_we_hold"] = ch.communicate(timeout=60)[0].strip()
    mine.release()
    holder = spawn(f'l = gemweb.FileLock(r"{p2}"); print(l.try_acquire(), flush=True); time.sleep(120)')
    facts["child_acquired"] = holder.stdout.readline().strip()
    b = gemweb.FileLock(p2)
    facts["we_while_child_holds"] = b.try_acquire()
    b.release()
    reap(holder)
    facts["we_after_child_killed"] = free_after(gemweb.FileLock(p2))
    facts["file_left_by_dead_process_exists"] = p2.exists()
    p3 = PRIV / "junk.lock"
    p3.write_bytes(b"left over by something else")
    c = gemweb.FileLock(p3)
    facts["leftover_nonempty_file_lockable"] = c.try_acquire()
    c.release()
    facts["leftover_content_untouched"] = p3.read_bytes() == b"left over by something else"
    never = gemweb.FileLock(PRIV / "never.lock")
    never.release()
    never.release()
    facts["release_without_acquire_creates_no_file"] = not (PRIV / "never.lock").exists()
    want = {"size_after_model": 0, "byte0_while_held": "locked", "byte1_while_held": "free",
            "byte0_after_release": "free", "other_process_while_we_hold": "False", "child_acquired": "True",
            "we_while_child_holds": False, "we_after_child_killed": True, "file_left_by_dead_process_exists": True,
            "leftover_nonempty_file_lockable": True, "leftover_content_untouched": True,
            "release_without_acquire_creates_no_file": True}
    bad = {k: v for k, v in facts.items() if want[k] != v}
    if bad:
        return "COUNTEREXAMPLE", f"input=lock probes; unexpected {bad}"
    return "PROVED", (f"model: every sequence of try_acquire/release over 3 handles on one path up to length {MUTEX_LEN} "
                      f"matched the single-holder reference (model, {n} sequences); plus 12 probes: only byte 0 is locked, "
                      "file stays 0 bytes, another process is refused, a killed holder process frees the lock, "
                      "leftover file content is ignored, release is idempotent")


# ================================================================ FL-TOTAL

@inv("FL-TOTAL")
def fl_total():
    reset()
    base = PRIV / "fl"
    base.mkdir()
    res, cleanups = {}, []

    def run(name, p):
        r = outcome(gemweb.FileLock(p).try_acquire)
        res[name] = r[1] if r[0] == "ok" else f"raises {r[1]}"

    run("missing file", base / "a.lock")
    run("missing parent folders", base / "x" / "y" / "a.lock")
    (base / "b.lock").touch()
    run("empty file", base / "b.lock")
    (base / "c.lock").write_bytes(b"data")
    run("non-empty file", base / "c.lock")
    held = gemweb.FileLock(base / "d.lock")
    held.try_acquire()
    run("held by another handle", base / "d.lock")
    held.release()
    readonly_file(base / "e.lock")
    run("read-only file", base / "e.lock")
    writable(base / "e.lock")
    (base / "f.lock").mkdir()
    run("path is a directory", base / "f.lock")
    (base / "g").write_bytes(b"")
    run("parent is a file", base / "g" / "a.lock")
    try:
        closer = exclusive_open(base / "h.lock")
        run("opened without sharing by another program", base / "h.lock")
        closer()
    except Exception as e:  # noqa: BLE001
        res["opened without sharing by another program"] = f"not tested ({type(e).__name__})"
    raising = {k: v for k, v in res.items() if str(v).startswith("raises")}
    if not raising:
        return "PROVED", f"try_acquire returned a bool in all {len(res)} filesystem states (exhaustive over the listed states)"
    # consequences, with the slot / rotate lock files made read-only
    cons = {}
    reset()
    readonly_file(gemweb.SLOT_DIR / "slot0.lock")
    r = outcome(gemweb.busy_slots)
    cons["busy_slots (slot0 read-only)"] = r[1] if r[0] == "ok" else f"raises {r[1]}"
    writable(gemweb.SLOT_DIR / "slot0.lock")
    reset()
    readonly_file(gemweb.SLOT_DIR / "slot1.lock")
    out = newdir("fltotal")

    async def queue_case():
        c = FC(delay=0.05)
        try:
            await rq(c, ["first", "second"], out)
            got = "returned"
        except BaseException as e:  # noqa: BLE001
            got = f"raises {type(e).__name__}"
        await _RS(0.3)  # let the abandoned sibling finish
        return got, c.calls
    got, calls = asyncio.run(queue_case())
    files = [p for p in out.iterdir() if not p.name.startswith(".")] if out.exists() else []
    cons["run_queue, 2 jobs (slot1 read-only)"] = f"{got}; generate calls {calls}; {len(files)} image(s) on disk, 0 returned"
    writable(gemweb.SLOT_DIR / "slot1.lock")
    reset()
    readonly_file(gemweb.ROTATE_LOCK)
    r = outcome(lambda: asyncio.run(gemweb.refresh_session([FC()], "A")))
    cons["refresh_session (rotate.lock read-only)"] = r[1] if r[0] == "ok" else f"raises {r[1]}"
    svc = object.__new__(gemweb.Service)
    svc.pool, svc.users, svc.lock = (types.SimpleNamespace(clients=[FC()], started_psid="A", last_used=REAL_MONO()), 1,
                                     asyncio.Lock())  # fixture: the Service lock is made in __init__ now
    r = outcome(lambda: asyncio.run(asyncio.wait_for(svc._reaper(), 0.4)))
    cons["Service._reaper"] = ("keeps looping" if r[0] == "raise" and r[1] == "TimeoutError" else f"dies with {r[1]}")
    setf(BASE)
    FakeGem.instances = []
    with patched(gemini_webapi, "GeminiClient", FakeGem):
        r = outcome(lambda: asyncio.run(gemweb.generate_jobs(["a", "b"], newdir("fltotal"), parallel=2, size="1k", echo=False)))
    cons["generate_jobs via Pool.start"] = (f"raises {r[1]}: {short(str(r[2]), 70)}; clients created {len(FakeGem.instances)}, "
                                           f"closed {sum(c.closed for c in FakeGem.instances)}") if r[0] == "raise" else "returned"
    writable(gemweb.ROTATE_LOCK)
    return "COUNTEREXAMPLE", (f"input=lock file that cannot be opened: {raising} (bool in the other {len(res) - len(raising)} states: "
                              f"{ {k: v for k, v in res.items() if k not in raising} }). Consequences run: {cons}")


# ================================================================ SLOT-CAP

@inv("SLOT-CAP")
def slot_cap():
    reset()
    N = gemweb.MAX_PARALLEL
    bad, n = [], 0

    async def enter():
        s = gemweb.account_slot()
        try:
            await asyncio.wait_for(s.__aenter__(), 0.08)
        except asyncio.TimeoutError:
            return None
        name = s.lock.path.name
        await s.__aexit__(None, None, None)
        return name

    async def subsets():
        nonlocal n
        for mask in range(1 << N):
            pre = [gemweb.FileLock(gemweb.SLOT_DIR / f"slot{i}.lock") for i in range(N) if mask >> i & 1]
            assert all(lk.try_acquire() for lk in pre)
            free = [i for i in range(N) if not mask >> i & 1]
            busy, got = gemweb.busy_slots(), await enter()
            want = f"slot{free[0]}.lock" if free else None
            if busy != len(pre) or got != want or gemweb.busy_slots() != len(pre):
                bad.append(("pre-held mask", mask, busy, got, want))
            for lk in pre:
                lk.release()
            n += 1
    asyncio.run(subsets())

    async def queues():
        nonlocal n
        for k in range(N):
            pre = [gemweb.FileLock(gemweb.SLOT_DIR / f"slot{i}.lock") for i in range(k)]
            assert all(lk.try_acquire() for lk in pre)
            for jobs in (1, 5, 9):
                for par in (-3, 0, 1, 2, 3, 4, 5, 99):
                    seen = []

                    def hook(c, seen=seen):
                        seen.append((c.active, gemweb.busy_slots()))
                    c = FC(hook=hook)
                    saved, failed, _ = await rq(c, ["p"] * jobs, newdir("cap"), parallel=par)
                    cap = min(max(1, min(par, N)), N - k)
                    ok = (len(saved) == jobs and c.max_active <= cap
                          and all(0 <= b <= N and b - k >= a for a, b in seen) and gemweb.busy_slots() == k)
                    if not ok:
                        bad.append(("queue", k, jobs, par, c.max_active, seen[:4]))
                    n += 1
            for lk in pre:
                lk.release()
    asyncio.run(queues())
    # another process holds two slots: this process may use only the other two
    hold = spawn('ls = [gemweb.FileLock(gemweb.SLOT_DIR / f"slot{i}.lock") for i in (0, 1)]\n'
                 'print(all(l.try_acquire() for l in ls), flush=True); time.sleep(120)')
    hold.stdout.readline()
    c = FC()
    busy_before = gemweb.busy_slots()
    saved, _, _ = asyncio.run(rq(c, ["p"] * 6, newdir("cap")))
    cross = (busy_before, c.max_active, len(saved))
    reap(hold)
    freed = free_after(gemweb.FileLock(gemweb.SLOT_DIR / "slot0.lock"))
    if cross != (2, 2, 6) or not freed or gemweb.busy_slots() != 0:
        bad.append(("cross-process", cross, freed))
    n += 1
    # unstated precondition: every process must resolve the same PRIVATE folder
    d1, d2 = newdir("cwd", True), newdir("cwd", True)
    code = ('ls = [gemweb.FileLock(gemweb.SLOT_DIR / f"slot{i}.lock") for i in range(4)]\n'
            'print(sum(l.try_acquire() for l in ls), flush=True); time.sleep(120)')
    c1 = spawn(code, env={"GEMWEB_PRIVATE": "relpriv"}, cwd=str(d1))
    a1 = c1.stdout.readline().strip()
    c2 = spawn(code, env={"GEMWEB_PRIVATE": "relpriv"}, cwd=str(d2))
    a2 = c2.stdout.readline().strip()
    reap(c1)
    reap(c2)
    if bad:
        return "COUNTEREXAMPLE", f"input={short(bad[0], 300)} ({len(bad)} failing of {n})"
    return "PROVED", (f"all 16 pre-held slot subsets give busy_slots()==held and account_slot takes the lowest free slot "
                      f"(waits when none); 96 queue runs (pre-held 0..3 x jobs 1/5/9 x parallel -3..99) never ran more "
                      f"generate calls than free slots and every call saw busy-prehold >= active; a second process holding "
                      f"2 slots limited this one to 2 at a time (model, {n} cases). Precondition seen by run, not a cap "
                      f"violation of one folder: a RELATIVE GEMWEB_PRIVATE with two working folders gave {a1}+{a2} slots "
                      f"held at once (two different folders). Only image jobs take slots (logins, rotation and cli.py "
                      f"passthrough do not): by reading lines 624-630, 583, 1535-1537")


# ================================================================ SLOT-RELEASE

class Boom(BaseException):
    pass


@inv("SLOT-RELEASE")
def slot_release():
    reset()
    N = gemweb.MAX_PARALLEL
    bad, n, notes = [], 0, {}

    async def finish_all():
        rest = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if rest:
            await asyncio.wait(rest, timeout=5)

    async def scenario(kind, jobs, par):
        out = newdir("rel")
        pre = []
        script, live_hang, pool, cancel_at, patches = [], False, None, None, contextlib.ExitStack()
        if kind == "fail":
            script = [ValueError("bad")] * 20
        elif kind == "retry-twice":
            script = [GemTimeout("slow")] * 40
        elif kind == "stop":
            script = [AuthError("expired")]
        elif kind == "base-exception":
            script = [Boom("x")]
        elif kind == "store-error":
            def bad_store(*a):
                raise OSError(errno.ENOSPC, "No space left on device")
            patches.enter_context(patched(gemweb, "store", bad_store))
        elif kind == "job-timeout":
            script = ["hang"] * 40
            patches.enter_context(patched(gemweb, "JOB_TIMEOUT", 0.03))
        elif kind == "cancel-generating":
            script, cancel_at = ["hang"] * 40, 0.04
        elif kind == "cancel-waiting-slot":
            pre = [gemweb.FileLock(gemweb.SLOT_DIR / f"slot{i}.lock") for i in range(N)]
            assert all(lk.try_acquire() for lk in pre)
            cancel_at = 0.04
        elif kind == "cancel-waiting-client":
            pool, cancel_at = mkpool([FC(script=["hang"] * 9)]), 0.04
        elif kind == "cancel-in-backoff":
            script, cancel_at = [GemTimeout("slow")] * 40, 0.06
            patches.enter_context(patched(asyncio, "sleep", _RS))  # real 8 s backoff, cancelled inside it
        elif kind == "cancel-downloading":
            live_hang, cancel_at = True, 0.04
        c = FC(script=script)
        c._live_client.hang = live_hang
        raised = None
        with patches:
            task = asyncio.ensure_future(rq(pool or c, [f"p{i}" for i in range(jobs)], out, parallel=par))
            if cancel_at:
                await _RS(cancel_at)
                during = gemweb.busy_slots()
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                raised = "CancelledError"
            except BaseException as e:  # noqa: BLE001
                raised = type(e).__name__
            right_after = gemweb.busy_slots() - len(pre)
            await finish_all()
        for lk in pre:
            lk.release()
        return kind, raised, right_after, gemweb.busy_slots()

    kinds = ["ok", "fail", "retry-twice", "stop", "base-exception", "store-error", "job-timeout", "cancel-generating",
             "cancel-waiting-slot", "cancel-waiting-client", "cancel-in-backoff", "cancel-downloading"]

    async def all_scenarios():
        nonlocal n
        for kind in kinds:
            for jobs in (1, 3, 6):
                for par in (1, 4):
                    k, raised, right_after, after = await scenario(kind, jobs, par)
                    n += 1
                    if after != 0:
                        bad.append((kind, jobs, par, "slots still held after everything finished", after))
                    elif right_after != 0:
                        if kind == "base-exception":
                            notes[(jobs, par)] = right_after
                        else:
                            bad.append((kind, jobs, par, "slots held right after run_queue ended", right_after))
    asyncio.run(all_scenarios())
    left_after_loop = gemweb.busy_slots()
    # busy_slots is a pure probe, and failed probes leak no handle
    pre = [gemweb.FileLock(gemweb.SLOT_DIR / f"slot{i}.lock") for i in (0, 2)]
    assert all(lk.try_acquire() for lk in pre)
    vals = {gemweb.busy_slots() for _ in range(200)}
    probes = [gemweb.FileLock(gemweb.SLOT_DIR / "slot0.lock") for _ in range(100)]
    failed_probe_handles = [p.try_acquire() or p.fh is not None for p in probes]

    async def take():
        async with gemweb.account_slot() as s:
            return s.lock.path.name
    took = asyncio.run(take())
    for lk in pre:
        lk.release()
    unlinkable = outcome((gemweb.SLOT_DIR / "slot0.lock").unlink)[0] == "ok"  # Windows refuses if a handle leaked
    n += 4
    if vals != {2} or any(failed_probe_handles) or took != "slot1.lock" or not unlinkable or left_after_loop:
        bad.append(("probe purity", vals, any(failed_probe_handles), took, unlinkable, left_after_loop))
    if bad:
        return "COUNTEREXAMPLE", f"input={short(bad[0], 300)} ({len(bad)} failing of {n})"
    return "PROVED", (f"12 exit kinds (ok, fail, retry, stop, BaseException, store error, timeout, 5 cancellation points) x "
                      f"jobs 1/3/6 x parallel 1/4: busy_slots()==0 once the queue's tasks ended; 200 busy_slots() calls "
                      f"changed nothing and 100 failed probes leaked no handle (model, {n} cases). Observation: when one "
                      f"job raises a BaseException run_queue raises at once while sibling jobs still run and still hold "
                      f"their slots (seen {sorted(set(notes.values()))} slot(s) held at that instant); they are freed "
                      f"when those tasks end")


# ================================================================ SLOT-EFFICIENCY

@inv("SLOT-EFFICIENCY")
def slot_efficiency():
    reset()
    rows, bad = [], []

    async def run():
        for k in range(1, 5):
            for par in range(1, 5):
                for jobs in (2, 4):
                    seen = []

                    async def hook(c, seen=seen):
                        await _RS(0.02)
                        seen.append((gemweb.busy_slots(), sum(x.active for x in clients)))
                    clients = [FC(hook=hook) for _ in range(k)]
                    await gemweb.run_queue(mkpool(clients), ["p"] * jobs, par, newdir("eff"), None, True, Img,
                                           echo=False, size="1k")
                    worst = max(b for b, _ in seen)
                    rows.append((k, par, jobs, worst))
                    if worst > k:
                        bad.append((k, par, jobs, worst, max(a for _, a in seen)))
    asyncio.run(run())
    if not bad:
        return "PROVED", f"held slots never exceeded usable clients (exhaustive, {len(rows)} pool/parallel/job combinations)"
    k, par, jobs, worst, act = min(bad, key=lambda r: (r[2], r[1], r[0]))
    return "COUNTEREXAMPLE", (f"input=Pool with {k} client(s), parallel={par}, {jobs} jobs: busy_slots()=={worst} while at most "
                              f"{act} generate call(s) ran; {len(bad)} of {len(rows)} combinations (clients 1..4 x parallel "
                              f"1..4 x jobs 2/4) hold more slots than clients, exactly those with clients < min(parallel, "
                              f"jobs): {sorted({(r[0], r[1]) for r in bad})} as (clients, parallel). Cap of 4 never exceeded")


# ================================================================ AW-ATOMIC

def _payload(rnd, lo=0, hi=60000):
    k = rnd.randrange(lo, hi)
    return b"%08d" % k + bytes([rnd.randrange(256)]) * k


def _payload_ok(d):
    return len(d) >= 8 and d[:8].isdigit() and int(d[:8]) == len(d) - 8 and d[8:] == d[8:9] * (len(d) - 8)


@inv("AW-ATOMIC")
def aw_atomic():
    reset()
    rnd = random.Random(20261209)
    base = newdir("aw", True)
    bad, n = [], 0
    for i in range(500):
        sub = base / "/".join(rnd.choice("abc") for _ in range(rnd.randrange(0, 3))) if rnd.random() < 0.2 else base
        path = sub / rnd.choice(["t.bin", "cookies.json", "x.png", "UPPER.TXT", "name with space.json"])
        if rnd.random() < 0.5:
            data = bytes(rnd.getrandbits(8) for _ in range(rnd.choice([0, 1, 2, 100, 5000])))
            want = data
        else:
            data = "".join(chr(c if not 0xD800 <= c <= 0xDFFF else 65)
                           for c in (rnd.randrange(0x110000) for _ in range(rnd.randrange(0, 60))))
            want = data.encode("utf-8")
        got = gemweb.atomic_write(str(path) if rnd.random() < 0.5 else path, data)
        n += 1
        if got != Path(path) or not isinstance(got, Path) or path.read_bytes() != want or tmp_files(path.parent):
            bad.append(("sequential", str(path), short(data, 40)))
    # hostile: a str that cannot be UTF-8 encoded fails before anything is created or changed
    tgt = base / "keep.bin"
    gemweb.atomic_write(tgt, b"old")
    r = outcome(gemweb.atomic_write, tgt, "bad \ud800")
    n += 1
    if not (r[0] == "raise" and r[1] == "UnicodeEncodeError" and tgt.read_bytes() == b"old" and not tmp_files(base)):
        bad.append(("surrogate str", r[:2]))
    # concurrency: a writer thread and a writer process replace the file while this thread reads it
    race = base / "race.bin"
    gemweb.atomic_write(race, _payload(rnd))
    stop = threading.Event()
    stats = {"writes": 0, "writer_errors": 0}

    def writer():
        r2 = random.Random(1)
        while not stop.is_set():
            try:
                gemweb.atomic_write(race, _payload(r2))
                stats["writes"] += 1
            except PermissionError:
                stats["writer_errors"] += 1
    child = spawn(f'import random\nrnd = random.Random(7); t0 = time.time(); n = e = 0\n'
                  f'while time.time() - t0 < 1.3:\n'
                  f'    k = rnd.randrange(0, 60000)\n'
                  f'    try: gemweb.atomic_write(r"{race}", b"%08d" % k + bytes([rnd.randrange(256)]) * k); n += 1\n'
                  f'    except PermissionError: e += 1\n'
                  f'print(n, e)')
    th = threading.Thread(target=writer)
    th.start()
    reads = denied = 0
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < 1.5:
        try:
            d = race.read_bytes()
        except PermissionError:
            denied += 1
            continue
        reads += 1
        if not _payload_ok(d):
            bad.append(("torn read", len(d), d[:12]))
            break
    stop.set()
    th.join()
    cout = child.communicate(timeout=60)[0].split()
    n += reads
    leftovers = tmp_files(base)
    if bad:
        return "COUNTEREXAMPLE", f"input={short(bad[0], 200)} ({len(bad)} failing of {n})"
    return "HELD", (f"500 seeded sequential writes (bytes and str, nested new folders, str and Path targets) read back "
                    f"exactly; {reads} successful reads during {stats['writes']} thread replaces plus {cout[0] if cout else '?'} "
                    f"replaces by a second process were each one complete payload, never empty, a prefix or a mix "
                    f"(property, {n} cases). Reader open refused {denied} time(s) (see AW-READER-RACE), temp files left "
                    f"after the race: {len(leftovers)}. Not verified: durability after power loss; temp-name collision "
                    f"inside one process is 2^-24 per concurrent pair (by reading line 331)")


# ================================================================ AW-READER-RACE

@inv("AW-READER-RACE")
def aw_reader_race():
    reset()
    gemweb.atomic_write(gemweb.SETTINGS, json.dumps({"account": 1}))
    stop = threading.Event()
    w = {"n": 0}

    def writer(path, make):
        while not stop.is_set():
            try:
                gemweb.atomic_write(path, make(w["n"]))
                w["n"] += 1
            except PermissionError:
                pass
    # reader 1: saved_account() (line 279), used by every command through child_env
    th = threading.Thread(target=writer, args=(gemweb.SETTINGS, lambda i: json.dumps({"account": 1 + i % 3})))
    th.start()
    errs1, ok1, wrong1 = {}, 0, 0
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < 2.0:
        try:
            v = gemweb.saved_account()
            ok1 += 1
            wrong1 += v not in (1, 2, 3)
        except Exception as e:  # noqa: BLE001
            errs1[type(e).__name__] = errs1.get(type(e).__name__, 0) + 1
    stop.set()
    th.join()
    writes1 = w["n"]
    # reader 2: Pool.start (line 621) with a fake client class, so no login happens
    stop.clear()
    w["n"] = 0
    setf(BASE)
    gemweb.ROTATE_MARK.touch()  # fresh mark: Pool.start will not try to rotate
    th = threading.Thread(target=writer, args=(gemweb.COOKIES, lambda i: json.dumps({"cookies": {**BASE, "n": str(i)}})))
    th.start()
    errs2, ok2 = {}, 0

    async def starts():
        nonlocal ok2
        t1 = time.perf_counter()
        while time.perf_counter() - t1 < 1.5:
            try:
                await gemweb.Pool(1).start()
                ok2 += 1
            except Exception as e:  # noqa: BLE001
                errs2[type(e).__name__] = errs2.get(type(e).__name__, 0) + 1
    with patched(gemini_webapi, "GeminiClient", FakeGem):
        asyncio.run(starts())
    stop.set()
    th.join()
    FakeGem.instances = []
    msg = gemweb.classify(PermissionError(13, "Permission denied"))
    if not errs1 and not errs2:
        return "HELD", (f"no failed read in {ok1} saved_account() calls over {writes1} replaces and {ok2} Pool.start calls "
                        f"over {w['n']} replaces (property, {ok1 + ok2} cases); the race is timing dependent and did not "
                        f"show in this run")
    return "COUNTEREXAMPLE", (f"input=unlocked read during a concurrent atomic_write (one writer thread, hot reader): "
                              f"saved_account() raised {errs1} in {ok1 + sum(errs1.values())} calls over {writes1} replaces "
                              f"(wrong values: {wrong1}); Pool.start raised {errs2} in {ok2 + sum(errs2.values())} calls over "
                              f"{w['n']} replaces. Successful reads were always complete. classify(PermissionError) = {msg}, "
                              f"so generate_jobs would report 'could not connect to Gemini: {msg[1][:40]}...'")


# ================================================================ fault injection shared by AW-CLEANUP and STORE-PLACEHOLDER

STEPS = ["open", "write", "flush", "fsync", "replace", "retry-sleep"]


def _exc(kind):
    if kind == "OSError":
        return OSError(errno.ENOSPC, "No space left on device")
    if kind == "PermissionError":
        return PermissionError(errno.EACCES, "Permission denied")
    if kind == "KeyboardInterrupt":
        return KeyboardInterrupt("injected")
    return MemoryError("injected")


class _FaultFile:
    def __init__(s, f, step, exc):
        s.f, s.step, s.exc = f, step, exc

    def write(s, d):
        if s.step == "write":
            raise s.exc
        return s.f.write(d)

    def flush(s):
        if s.step == "flush":
            raise s.exc
        return s.f.flush()

    def fileno(s):
        return s.f.fileno()

    def __enter__(s):
        return s

    def __exit__(s, *a):
        s.f.close()


@contextlib.contextmanager
def inject(step, exc):
    """Make exactly one step of atomic_write raise `exc` (tmp files only; lock files open normally)."""
    real_open = open

    def fake_open(path, mode="r", *a, **k):
        if str(path).endswith(".tmp") and "w" in mode:
            if step == "open":
                raise exc
            return _FaultFile(real_open(path, mode, *a, **k), step, exc)
        return real_open(path, mode, *a, **k)

    def fsync(fd):
        if step == "fsync":
            raise exc
        return REAL_FSYNC(fd)

    def replace(a, b):
        if step == "replace":
            raise exc
        if step == "retry-sleep":
            raise PermissionError(errno.EACCES, "target busy")
        return REAL_REPLACE(a, b)

    def sleep(s):
        if step == "retry-sleep":
            raise exc
    with patched(gemweb, "open", fake_open), patched(os, "fsync", fsync), patched(os, "replace", replace), \
            patched(time, "sleep", sleep):
        yield


@inv("AW-CLEANUP")
def aw_cleanup():
    reset()
    rows, leaks = [], []
    for step in STEPS:
        for kind in ("OSError", "PermissionError", "KeyboardInterrupt", "MemoryError"):
            d = newdir("clean", True)
            tgt = d / "img.png"
            tgt.write_bytes(b"old")
            with inject(step, _exc(kind)):
                r = outcome(gemweb.atomic_write, tgt, b"new content")
            left = tmp_files(d)
            rows.append((step, kind, r[0], len(left)))
            if left:
                leaks.append((step, kind))
            assert r[0] == "raise" and tgt.read_bytes() == b"old", (step, kind, r)
    d = newdir("clean", True)
    for label, data in (("data=None", None), ("data=5", 5), ("data=list", [1])):
        r = outcome(gemweb.atomic_write, d / "n.bin", data)
        rows.append((label, r[1] if r[0] == "raise" else "ok", r[0], len(tmp_files(d))))
        if tmp_files(d):
            leaks.append((label, r[1] if r[0] == "raise" else "ok"))
        for p in d.iterdir():
            p.unlink()
    sweeps = [m.start() for m in re.finditer(r"\.tmp", SRC)]
    sweep_code = len(sweeps) > 1 or "*.tmp" in SRC
    if not leaks:
        return "PROVED", f"no temp file survived any injected failure (model, {len(rows)} failure points)"
    by_step = {}
    for step, kind in leaks:
        by_step.setdefault(step, []).append(kind)
    return "COUNTEREXAMPLE", (f"input=atomic_write(path, b'new content') with os.fsync raising OSError(28, disk full): the file "
                              f".img.png.<pid>.<hex>.tmp stays next to the target. {len(leaks)} of {len(rows)} injected "
                              f"failures leave a temp file: {by_step}. Clean cases: open failing, and replace refused 25 "
                              f"times with PermissionError. gemweb has no code that removes old temp files (only mention of "
                              f"'.tmp' in the source is the name at line 331: {not sweep_code})")


# ================================================================ AW-BLOCKING

@inv("AW-BLOCKING")
def aw_blocking():
    reset()
    facts = {}
    d = newdir("block", True)
    tgt = d / "held.bin"
    tgt.write_bytes(b"old")
    fh = open(tgt, "rb")  # any program holding the target open: viewer, thumbnailer, antivirus, sync tool
    try:
        with fake_clock() as c:
            r = outcome(gemweb.atomic_write, tgt, b"new")
        facts["atomic_write"] = (r[1] if r[0] == "raise" else "returned", len(c["slept"]), round(sum(c["slept"]), 6))
        schedule = [round(x, 6) for x in c["slept"]] == [round(0.04 * (i + 1), 6) for i in range(25)]
    finally:
        fh.close()
    facts["temp_left_after_25_refusals"] = len(tmp_files(d))
    lockp = PRIV / "busy.lock"
    other = gemweb.FileLock(lockp)
    other.try_acquire()
    with fake_clock() as c:
        r = outcome(gemweb.FileLock(lockp).acquire)
    facts["FileLock.acquire default"] = (r[1] if r[0] == "raise" else "returned", round(sum(c["slept"]), 1))
    with fake_clock() as c:
        r = outcome(lambda: gemweb.FileLock(lockp).__enter__())
    facts["nested with on a held path"] = (r[1] if r[0] == "raise" else "returned", round(sum(c["slept"]), 1))
    other.release()
    # cookie lock held by another gemweb process (here: another handle)
    setf(BASE)
    holder = gemweb.FileLock(gemweb.COOKIE_LOCK)
    holder.try_acquire()
    with fake_clock() as c:
        r = outcome(gemweb.save_cookies_file, {P: "B", T: "x"})
    facts["save_cookies_file, lock busy"] = (r[1] if r[0] == "raise" else "returned", round(sum(c["slept"]), 1))
    with fake_clock() as c:
        r = outcome(gemweb.persist_cookies, "A", [[Ck(T, "t1")]])
    facts["persist_cookies, lock busy"] = (r[1] if r[0] == "ok" else f"raises {r[1]}", round(sum(c["slept"]), 1))
    holder.release()
    # the event loop is frozen meanwhile: Pool.close -> persist_cookies -> atomic_write while cookies.json is open elsewhere
    ticks = {"n": 0}
    sim = []

    def scaled_sleep(s):
        sim.append(s)
        REAL_TIME_SLEEP(s / 20)

    async def ticker():
        while True:
            await _RS(0.002)
            ticks["n"] += 1

    async def loop_case():
        t = asyncio.ensure_future(ticker())
        await _RS(0.3)
        base_ticks = ticks["n"]
        # Pool.close no longer writes a PSIDTS (PERSIST-FRESHNESS), so the jar carries another changed cookie
        pool = mkpool([FC(cookies={**BASE, "SIDCC": "changed"})])
        fh2 = open(gemweb.COOKIES, "rb")
        t0 = time.perf_counter()
        try:
            with patched(time, "sleep", scaled_sleep):
                await pool.close()
        finally:
            fh2.close()
        wall = time.perf_counter() - t0
        during = ticks["n"] - base_ticks
        t.cancel()
        return base_ticks, during, wall
    base_ticks, during, wall = asyncio.run(loop_case())
    facts["event loop during Pool.close"] = (f"{during} ticks of a 2 ms ticker in {wall:.2f}s wall (it made {base_ticks} in the "
                                             f"0.30s before), simulated blocking {sum(sim):.1f}s")
    # a job's end while another gemweb process holds the run log's lock: run_log polls for about 1 s, and
    # the loop has to keep ticking meanwhile (it runs in a worker thread, not in the coroutine)
    async def log_case():
        t = asyncio.ensure_future(ticker())
        await _RS(0.05)
        holder = gemweb.FileLock(gemweb.RUN_LOG.with_name(gemweb.RUN_LOG.name + ".lock"))
        held = holder.try_acquire()
        n0, t0 = ticks["n"], time.perf_counter()
        try:
            got = await rq(FC(), ["p"], newdir("blocklog"), 1)
        finally:
            holder.release()
        t.cancel()
        return held, len(got[0]), ticks["n"] - n0, time.perf_counter() - t0
    held, saved_n, log_ticks, log_wall = asyncio.run(log_case())
    facts["event loop while run_log waits for its lock"] = (f"{log_ticks} ticks in {log_wall:.2f}s wall, lock held "
                                                            f"elsewhere: {held}, job saved: {saved_n == 1}")
    # the calls that can wait on a file sit in a worker thread, never directly in coroutine code. Every
    # coroutine of gemweb.py is looked at, with the plain functions nested in it (they run on the loop too).
    watched = ("run_log", "store", "atomic_write", "persist_cookies", "save_cookies_file", "trash_add", "trash_done",
               "trash_bump")
    sync_calls, coroutines = [], []

    def scan(node, coro):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, ast.AsyncFunctionDef):
                coroutines.append(ch.name)
                scan(ch, ch.name)
                continue
            if isinstance(ch, ast.ClassDef):
                scan(ch, None)
                continue
            if coro and isinstance(ch, ast.Call) and isinstance(ch.func, ast.Name) and ch.func.id in watched:
                sync_calls.append(f"{coro}:{ch.func.id}@{ch.lineno}")
            # not file locks: pool.acquire (async context), inner.acquire (an asyncio.Lock, awaited through
            # wait_for in chat_lock_async), sticky.acquire (the in-memory sticky chat table: no I/O, no wait)
            if coro and isinstance(ch, ast.Call) and isinstance(ch.func, ast.Attribute) and ch.func.attr == "acquire" \
                    and ast.unparse(ch.func.value) not in ("pool", "inner", "sticky"):
                sync_calls.append(f"{coro}:{ast.unparse(ch.func)}@{ch.lineno}")
            if coro and _is_filelock_with(ch):
                sync_calls.append(f"{coro}:with FileLock@{ch.lineno}")
            scan(ch, coro)
    scan(TREE, None)
    worst = facts["atomic_write"][2]
    # Contract after the speed pass: the waits are bounded (replace retries about 2 s, lock waits 5 s) and none
    # of them runs on the event loop: coroutines hand store / atomic_write / persist_cookies to a worker thread,
    # and the loop keeps ticking while Pool.close waits for a held cookies.json.
    lock_waits = [facts[k][1] for k in ("FileLock.acquire default", "nested with on a held path",
                                        "save_cookies_file, lock busy", "persist_cookies, lock busy")]
    if worst <= 2.5 and max(lock_waits) <= 5.5 and sim and during >= 2 and not sync_calls and len(coroutines) > 30 \
            and held and saved_n == 1 and log_ticks >= 20:
        return "PROVED", (f"waits are bounded (replace retries {worst} s, lock waits {max(lock_waits)} s on a simulated "
                          f"clock, exhaustive over the 25-step retry schedule) and stay off the event loop (AST: no direct "
                          f"call of {', '.join(watched)}, no `with FileLock` and no lock.acquire in any of the "
                          f"{len(coroutines)} coroutines of gemweb.py or in a plain function nested in one): {facts}")
    return "COUNTEREXAMPLE", (f"input=atomic_write to a target another program holds open: {facts['atomic_write'][1]} sleeps, "
                              f"sum {worst} s (old schedule 0.04*(i+1): {schedule}), then PermissionError; lock waits "
                              f"{lock_waits} s. Runs on a simulated clock: {facts}. Called synchronously inside coroutines "
                              f"at {sorted(sync_calls)}")


# ================================================================ STORE-FRESH

def _model_ext(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:4] == b"GIF8":
        return ".gif"
    return ".bin"


def _model_name(existing_lower, stem, ext):
    i = 0
    while True:
        name = f"{stem}{ext}" if i == 0 else f"{stem}-{i}{ext}"
        if name.lower() not in existing_lower:
            return name
        i += 1


HEADS = [b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"RIFF\x10\x00\x00\x00WEBP", b"GIF89a", b"GIF87a", b"",
         b"\x89PNG\r\n\x1a", b"\xff\xd8", b"RIFF\x10\x00\x00\x00WEBX", b"GIF", b"<html>", b"\x00"]


@inv("STORE-FRESH")
def store_fresh():
    reset()
    rnd = random.Random(4242)
    bad, n = [], 0
    folder, content = None, {}
    for step in range(1500):
        if step % 150 == 0:
            folder, content = newdir("store", True), {}
        stem = "".join(rnd.choice("abAB1_") for _ in range(rnd.randrange(1, 3)))
        data = rnd.choice(HEADS) + bytes(rnd.getrandbits(8) for _ in range(rnd.choice([0, 0, 1, 7, 40])))
        op = rnd.random()
        if op < 0.12 and content:
            victim = rnd.choice(sorted(content))
            (folder / victim).unlink()
            del content[victim]
            continue
        if op < 0.3:  # something else already sits on a name of the sequence
            name = f"{stem}{rnd.choice(['', '-1', '-2'])}{rnd.choice(['.png', '.JPG', '.bin', '.Bin'])}"
            if name.lower() not in {k.lower() for k in content}:
                (folder / name).write_bytes(b"pre-existing")
                content[name] = b"pre-existing"
            continue
        before = {k.lower() for k in content}
        ext = _model_ext(data)
        want = _model_name(before, stem, ext)
        path = gemweb.store(folder, stem, data)
        n += 1
        on_disk = {p.name for p in folder.iterdir()}
        ok = (path.name == want and path.parent == folder and path.name.lower() not in before
              and path.read_bytes() == data and on_disk == set(content) | {path.name} and gemweb.sniff(data) in (ext, None))
        if ok and step % 10 == 0:
            ok = all((folder / k).read_bytes() == v for k, v in content.items())
        if not ok:
            bad.append((stem, data[:12], path.name, want))
        content[path.name] = data
    # equal arguments from 6 threads and 2 other processes at once: pairwise distinct files
    shared = newdir("store", True)
    names = []

    def many():
        for _ in range(8):
            names.append(gemweb.store(shared, "same", JPG).name)
    kids = [spawn(f'for _ in range(15): print(gemweb.store(Path(r"{shared}"), "same", {JPG[:4]!r} + bytes(2000)).name, flush=True)')
            for _ in range(2)]
    threads = [threading.Thread(target=many) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for k in kids:
        names += k.communicate(timeout=60)[0].split()
    n += len(names)
    sizes = {p.stat().st_size for p in shared.iterdir()}
    if len(names) != 78 or len(set(names)) != 78 or sizes != {len(JPG)} or tmp_files(shared):
        bad.append(("concurrent", len(names), len(set(names)), sizes))
    # edge states outside what run_queue can produce
    edge = newdir("store", True)
    (edge / "s.png").mkdir()
    r1 = outcome(gemweb.store, edge, "s", PNG)
    r2 = outcome(gemweb.store, edge / "missing", "s", PNG)
    edges = {"a DIRECTORY already has the first name": r1[1] if r1[0] == "raise" else r1[1].name,
             "folder does not exist": r2[1] if r2[0] == "raise" else r2[1].name}
    if bad:
        return "COUNTEREXAMPLE", f"input={short(bad[0], 240)} ({len(bad)} failing of {n})"
    return "HELD", (f"1500 seeded steps over 10 folders (stores mixed with deletions and pre-existing names in other letter "
                    f"case) matched a case-insensitive first-free-name model, kept every other file byte-identical and "
                    f"stored the exact bytes with the sniffed extension; 78 simultaneous equal-argument stores from 6 "
                    f"threads and 2 processes gave 78 distinct files (property, {n} cases). Edge states, by run: {edges} "
                    f"(run_queue creates the folder at line 937; a directory named like a fresh stamped image is not "
                    f"reachable in practice). Freshness is against the folder now: a deleted name is handed out again")


# ================================================================ STORE-PLACEHOLDER

@inv("STORE-PLACEHOLDER")
def store_placeholder():
    reset()
    findings = {}
    # 1. what an observer sees between the placeholder (line 450) and the swap (line 338)
    d = newdir("ph", True)
    seen = []

    def spy(fd):
        REAL_FSYNC(fd)
        seen.append(sorted((p.name if not p.name.startswith(".") else "<temp>", p.stat().st_size) for p in d.iterdir()))
    with patched(os, "fsync", spy):
        gemweb.store(d, "pic", PNG)
    findings["observer mid-store"] = seen[0]
    zero_visible = ("pic.png", 0) in seen[0]
    # 2. hard kill in that window (real process death)
    d2 = newdir("ph", True)
    for point in ("fsync", "replace"):
        ch = spawn(f'os.{point} = lambda *a: os._exit(9)\ngemweb.store(Path(r"{d2}"), "kill_{point}", {PNG[:8]!r} + bytes(2000))')
        ch.communicate(timeout=60)
    after_kill = sorted((p.name if not p.name.startswith(".") else "<temp>", p.stat().st_size) for p in d2.iterdir())
    findings["after a kill at fsync and at replace"] = after_kill
    # 3. failure inside the process at each step: is the folder exactly as before?
    dirty = {}
    cases = 0
    for step in STEPS:
        for kind in ("OSError", "PermissionError", "KeyboardInterrupt", "MemoryError"):
            d3 = newdir("ph", True)
            (d3 / "other.png").write_bytes(PNG)
            before = listing(d3)
            with inject(step, _exc(kind)):
                r = outcome(gemweb.store, d3, "pic", PNG)
            cases += 1
            assert r[0] == "raise"
            if listing(d3) != before:
                extra = [("<temp>" if nm.startswith(".") else nm, sz) for nm, sz in listing(d3) if (nm, sz) not in before]
                dirty[(step, kind)] = extra
    findings["in-process failures leaving the folder changed"] = f"{len(dirty)} of {cases}"
    # 4. a reader (thumbnailer, sync tool) opens the 0-byte placeholder and keeps it open
    d4 = newdir("ph", True)
    handles = []

    def reader_opens(fd):
        REAL_FSYNC(fd)
        if not handles:
            handles.append(open(d4 / "pic.png", "rb"))
    with patched(os, "fsync", reader_opens), fake_clock() as c:
        r = outcome(gemweb.store, d4, "pic", PNG)
    left = sorted((p.name if not p.name.startswith(".") else "<temp>", p.stat().st_size) for p in d4.iterdir())
    for h in handles:
        h.close()
    findings["reader holds the placeholder"] = (f"store raises {r[1]}: {short(str(r[2]), 60)}" if r[0] == "raise" else "stored",
                                                f"simulated wait {sum(c['slept']):.1f}s", f"folder after: {left}")
    if not zero_visible and not dirty and all(sz for _, sz in after_kill) and not left:
        return "PROVED", f"no zero-length or partial image name was ever visible (model, {cases + 4} cases)"
    sample = sorted(dirty.items())[0] if dirty else None
    return "COUNTEREXAMPLE", (f"input=store(folder, 'pic', PNG) observed at the fsync step: folder holds {seen[0]}, a 0-byte "
                              f"pic.png under its final name. After a real process kill at fsync and at replace: {after_kill}. "
                              f"In-process failures that leave the folder changed: {len(dirty)} of {cases} injected "
                              f"(step x exception) cases, each leaves only the temp file, e.g. {sample}; the placeholder itself "
                              f"is removed in all of them. Reader keeping the placeholder open: {findings['reader holds the placeholder']}")


# ================================================================ JOB-FILES-REPORTED

def _fsync_failing(which, exc_kind):
    n = {"i": 0}

    def f(fd):
        n["i"] += 1
        if which == "all" or n["i"] == which:
            raise _exc(exc_kind)
        return REAL_FSYNC(fd)
    return f


def _images(folder):
    return sorted(str(p) for p in Path(folder).iterdir() if not p.name.startswith(".") and not p.name.endswith(".txt"))


@inv("JOB-FILES-REPORTED")
def job_files_reported():
    reset()
    rows, bad = [], []

    async def case(nimg, which, kind):
        out = newdir("rep")
        c = FC(nimg=nimg)
        with patched(os, "fsync", _fsync_failing(which, kind)):
            saved, failed, _ = await rq(c, ["two words"], out)
        disk = _images(out)
        return {"images": nimg, "failing_write": which, "error": kind, "generate_calls": c.calls, "saved": len(saved),
                "on_disk": len(disk), "failed": len(failed), "temps": len(tmp_files(out)),
                "reported_equals_disk": sorted(saved) == disk, "failed_iff_nothing_saved": bool(failed) == (not saved)}

    async def all_cases():
        for nimg in (1, 2, 3):
            for which in list(range(1, nimg + 1)) + ["all"]:
                for kind in ("OSError", "PermissionError"):
                    r = await case(nimg, which, kind)
                    rows.append(r)
                    if not r["reported_equals_disk"] or not r["failed_iff_nothing_saved"] or r["generate_calls"] > 1:
                        bad.append(r)
    asyncio.run(all_cases())
    control = asyncio.run(_control_job())
    # echo=True with a console encoding that cannot print the output folder (python -I with a piped stdout is cp1252)
    out = ROOT / "out" / f"rep_\u4e2d_{next(_seq)}"
    real = sys.stdout
    sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    try:
        c = FC(nimg=2)
        saved, failed, _ = asyncio.run(rq(c, ["g"], out, echo=True))
    finally:
        sys.stdout = real
    echo = {"saved": len(saved), "failed": [short(m, 60) for _, _, m in failed], "on_disk": len(_images(out)),
            "generate_calls": c.calls}
    # --verify sidecar: its write happens after the images are stored and outside any try
    out2 = newdir("rep")

    async def fake_rendered(client, cid):
        return "the rendered prompt"

    async def sidecar():
        c = FC()
        with patched(gemweb, "rendered_prompt", fake_rendered), patched(os, "fsync", _fsync_failing(2, "OSError")):
            saved, failed, _ = await rq(c, ["v"], out2, verify=True)
        return {"saved": len(saved), "failed": len(failed), "on_disk": len(_images(out2)), "generate_calls": c.calls}
    side = asyncio.run(sidecar())
    if not bad and not (echo["saved"] and echo["failed"]) and side["on_disk"] == side["saved"]:
        return "PROVED", f"reported files equal files on disk in all {len(rows) + 2} failure cases (model)"
    first = min(bad, key=lambda r: (r["images"], str(r["failing_write"]))) if bad else None
    two = next((r for r in bad if r["images"] == 2 and r["failing_write"] == 2), None)
    regen = sum(r["generate_calls"] > 1 for r in rows)
    mism = sum(not r["reported_equals_disk"] for r in rows)
    return "COUNTEREXAMPLE", (f"input=1 job, os.fsync raising OSError(28, disk full) on the first image write: {first}. With 2 "
                              f"images and the 2nd write failing: {two}. Over {len(rows)} cases (images 1..3 x failing write "
                              f"1..n or all x OSError/PermissionError): {regen} trigger a second paid generate call, {mism} end "
                              f"with files on disk that were never reported (control without fault: {control}). echo=True on a "
                              f"cp1252 stdout with a non-cp1252 output folder: {echo} (paths in saved AND job in failed). "
                              f"--verify sidecar write failing: {side}")


async def _control_job():
    out = newdir("rep")
    c = FC(nimg=2)
    saved, failed, _ = await rq(c, ["ctl"], out)
    return {"generate_calls": c.calls, "saved": len(saved), "on_disk": len(_images(out)), "failed": len(failed)}


# ================================================================ STEM-SAFE

SPECIAL = ["", " ", "\t\n", "CON", "con", "nul", "NUL.txt", "COM1", "LPT9", "aux", "prn", "..", ".", "../../etc/passwd",
           "..\\..\\x", "C:\\Windows\\system32", "a/b", "a\\b", "a:b", "a*b?", '<>:"|', "\x00", "\x1f", "\U0001F600",
           "\U0001F469\u200d\U0001F469\u200d\U0001F467", "\u0645\u0631\u062d\u0628\u0627", "\u05e9\u05dc\u05d5\u05dd",
           "\u65e5\u672c\u8a9e", "\u0130stanbul", "\u01c5", "\u00df", "\u212a", "a" * 500, "_" * 100, "-" * 50,
           "a" + "_" * 60 + "b", "x" * 39 + " y", "\u00b2\u00b3", "\u0663", "\u2028", "\u0085", "\ufeff", "\u202e",
           "e\u0301", "CON.", "con ", "  nul  ", "%TEMP%", "$(rm -rf)", "a" * 39 + "\u00e9" + "b"]
RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}


def rand_text(rnd, surrogates=False, maxlen=200):
    if rnd.random() < 0.12:
        return rnd.choice(SPECIAL)
    out = []
    for _ in range(rnd.randrange(0, maxlen)):
        r = rnd.random()
        c = (rnd.randrange(32, 127) if r < 0.5 else rnd.randrange(0, 32) if r < 0.6
             else rnd.randrange(0x80, 0x3000) if r < 0.9 else rnd.randrange(0x3000, 0x110000))
        if 0xD800 <= c <= 0xDFFF:
            c = 0x41
        out.append(chr(c))
    if surrogates and rnd.random() < 0.3:
        out.insert(rnd.randrange(0, len(out) + 1), chr(rnd.randrange(0xD800, 0xE000)))
    return "".join(out)


@inv("STEM-SAFE")
def stem_safe():
    reset()
    m = re.search(r'^\s*stem = (f".*")\s*$', inspect.getsource(gemweb.run_queue), re.M)
    if not m:
        return "UNVERIFIED", "the stem expression at line 983 was not found in run_queue's source"
    code = compile(m.group(1), "<stem line 983>", "eval")
    rx = re.compile(r"[a-z0-9_]{1,40}_\d{8}-\d{6}_j\d+", re.ASCII)
    rnd = random.Random(983)
    stamp = gemweb.dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    bad, n = [], 0
    prompts = SPECIAL + [rand_text(rnd, surrogates=True) for _ in range(30000)]
    trailing = 0
    for p in prompts:
        idx = rnd.choice([1, 2, 8, 10, 999999])
        stem = eval(code, {"re": re, "prompt": p, "stamp": stamp, "idx": idx})  # noqa: S307  (gemweb's own line)
        n += 1
        slug = stem[: -len(f"_{stamp}_j{idx}")]
        trailing += slug.endswith("_")
        for name in (f"{stem}_1.png", f"{stem}_12.jpg.prompt.txt"):
            if (not rx.fullmatch(stem) or Path(name).name != name or set(name) & set('<>:"/\\|?*')
                    or name.split(".")[0].lower() in RESERVED or name[-1] in " ." or len(slug) > 40):
                bad.append((p, stem))
    # the same through the real queue: every hostile prompt must end as a stored file with a conforming name
    out = newdir("stem")
    e2e = list(SPECIAL)
    saved, failed, _ = asyncio.run(rq(FC(), e2e, out, parallel=4))
    n += len(e2e)
    rx_file = re.compile(r"[a-z0-9_]{1,40}_\d{8}-\d{6}_j\d+_1\.jpg", re.ASCII)
    bad_files = [Path(s).name for s in saved if not rx_file.fullmatch(Path(s).name) or Path(s).parent != out]
    if len(saved) != len(e2e) or failed or bad_files:
        bad.append(("end to end", len(saved), len(failed), bad_files[:3]))
    # path length: the temp name is longer than the final name
    final = f"{'x' * 40}_{stamp}_j1_1.jpg"
    deep = newdir("deep", True)
    pad = 258 - len(str(deep)) - 1 - len(final) - 1
    longdir = deep / ("d" * max(1, pad))
    probe = "not run"
    if 1 <= pad <= 200:
        longdir.mkdir()
        tmp_len = len(str(longdir)) + 1 + len(final) + 2 + len(str(os.getpid())) + 12
        r = outcome(gemweb.store, longdir, f"{'x' * 40}_{stamp}_j1_1", JPG)
        probe = (f"final path {len(str(longdir / final))} chars, temp path {tmp_len} chars: "
                 + ("stored fine (long paths work for this python on this machine)" if r[0] == "ok"
                    else f"store raises {r[1]}, classify gives {gemweb.classify(r[2])[0]}"))
    if bad:
        return "COUNTEREXAMPLE", f"input=prompt {short(bad[0][0], 80)} gives stem {short(bad[0][1], 80)} ({len(bad)} failing of {n})"
    return "HELD", (f"the stem expression taken from run_queue's source matched ^[a-z0-9_]{{1,40}}_<stamp>_j<n>$ and gave a "
                    f"single-component, non-reserved file name for {len(SPECIAL)} hostile prompts (CON, nul, separators, "
                    f"control characters, emoji, RTL, 500 chars, lone surrogates) and 30000 seeded random Unicode prompts; "
                    f"the same {len(e2e)} hostile prompts ran through the real run_queue and all were stored under "
                    f"conforming names (property, {n} cases). Cosmetic: {trailing} slugs end with '_' (slice after strip). "
                    f"MAX_PATH probe: {probe}")


# ================================================================ LOG-TOTAL

@inv("LOG-TOTAL")
def log_total():
    reset()
    rnd = random.Random(466)
    fails, n, clean_fail = [], 0, 0
    for i in range(4000):
        p = rand_text(rnd, surrogates=True)
        entry = {"prompt": p[:120], "job": i, "ok": False, "error": p[:300], "kind": "fail", "tries": 2, "secs": 0.1,
                 "at": "2026-12-09T00:00:00"}
        r = outcome(gemweb.run_log, entry)
        n += 1
        has_sur = any(0xD800 <= ord(ch) <= 0xDFFF for ch in p[:300])
        if r[0] == "raise":
            fails.append((p, r[1]))
            clean_fail += not has_sur
    # filesystem states of the log path never raise (OSError is caught)
    fs = {}
    reset()
    (PRIV / "logs").write_bytes(b"")  # "logs" is a file
    fs["logs is a file"] = outcome(gemweb.run_log, {"job": 1})[0]
    reset()
    gemweb.RUN_LOG.mkdir(parents=True)  # the log path is a folder
    fs["log path is a folder"] = outcome(gemweb.run_log, {"job": 1})[0]
    reset()
    readonly_file(gemweb.RUN_LOG)
    fs["log is read-only"] = outcome(gemweb.run_log, {"job": 1})[0]
    writable(gemweb.RUN_LOG)
    reset()
    if not fails:
        return "HELD", f"run_log never raised (property, {n} cases; file states {fs})"
    smallest = "\ud800"  # minimal: one lone surrogate
    r = outcome(gemweb.run_log, {"prompt": smallest, "job": 1})
    assert r[0] == "raise" and r[1] == "UnicodeEncodeError", r
    # end to end: the queue itself, then the MCP entry point
    out = newdir("log")
    c = FC()

    async def e2e():
        try:
            await rq(c, ["ok one", "bad \ud800 two"], out)
            return "returned"
        except BaseException as e:  # noqa: BLE001
            tb = traceback.extract_tb(e.__traceback__)
            return f"raises {type(e).__name__} at " + " > ".join(f"{f.name}:{f.lineno}" for f in tb[-3:])
    got = asyncio.run(e2e())
    on_disk = len(_images(out))
    mcp_out = newdir("log")
    args = json.loads('{"prompts": ["a cat", "bad \\ud800 dog"], "size": "1k", "output": ' + json.dumps(str(mcp_out)) + "}")
    svc = object.__new__(gemweb.Service)
    svc.pool, svc.users, svc.lock = None, 0, asyncio.Lock()  # fixture: the Service lock is made in __init__ now

    async def mcp():
        svc.pool = mkpool([FCG(), FCG()])
        try:
            r = await svc.call(args)
            return "returned " + short(r["content"][0]["text"], 80)
        except BaseException as e:  # noqa: BLE001
            # mcp_serve's finish() turns a ValueError into the tool error text "Error: <message>"
            return (f"raises {type(e).__name__} (a ValueError: {isinstance(e, ValueError)}, so the MCP reply is only "
                    f"'Error: {short(str(e), 50)}')")
    mcp_got = asyncio.run(mcp()) + f"; {len(_images(mcp_out)) if mcp_out.exists() else 0} image(s) on disk, no path returned"
    return "COUNTEREXAMPLE", (f"input=prompt {ascii(smallest)} (one lone surrogate): run_log raises UnicodeEncodeError, which is "
                              f"not an OSError. {len(fails)} of {n} seeded random entries raise, all of them contain a lone "
                              f"surrogate ({clean_fail} failures without one); filesystem faults are swallowed: {fs}. End to "
                              f"end: run_queue(['ok one', 'bad \\ud800 two']) {got}; {on_disk} image(s) already on disk, "
                              f"nothing returned. MCP path: Service.call with JSON arguments containing \"\\ud800\" {mcp_got}")


# ================================================================ LOG-FORMAT

def doctor_parse():
    lines = gemweb.RUN_LOG.read_text(encoding="utf-8").splitlines()[-200:]
    return [json.loads(x) for x in lines if x.strip()]


@inv("LOG-FORMAT")
def log_format():
    reset()
    breakers, n = [], 0
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        n += 1
        line = json.dumps({"prompt": "a" + chr(cp) + "b"}, ensure_ascii=False) + "\n"
        if len(line.splitlines()) != 1:
            breakers.append(cp)
    # real writer and the doctor's reader, on a seeded sample of code points (round trip through the file)
    rnd = random.Random(1252)
    sample = [{"prompt": "a" + chr(cp) + "b", "job": i} for i, cp in enumerate(
        c for c in (rnd.randrange(0x110000) for _ in range(2500)) if not 0xD800 <= c <= 0xDFFF and c not in breakers)]
    for e in sample:
        gemweb.run_log(e)
    back = gemweb.RUN_LOG.read_text(encoding="utf-8").splitlines()
    round_trip = [json.loads(x) for x in back] == sample
    # the code points that split a raw line, through the real writer: one entry must stay one line
    reset()
    hard = [{"prompt": "a" + chr(cp) + "b", "job": i} for i, cp in enumerate(breakers)]
    for e in hard:
        gemweb.run_log(e)
    hard_ok = bool(hard) and [json.loads(x) for x in gemweb.RUN_LOG.read_text(encoding="utf-8").splitlines()] == hard
    # three processes appending at once
    reset()
    # entries shaped like run_queue's: prompt cut at 120 chars, one file path, about 330 bytes a line
    shape = '{{"prompt": "{tag}" * 120, "job": i, "ok": True, "files": ["C:/out/" + "x" * 110 + ".png"], "tries": 1, "secs": 31.4, "at": "2026-12-09T08:00:00"}}'
    kids = [spawn(f'for i in range(1500): gemweb.run_log({shape.format(tag=tag)})') for tag in "bc"]
    for i in range(1500):
        gemweb.run_log({"prompt": "a" * 120, "job": i, "ok": True, "files": ["C:/out/" + "x" * 110 + ".png"], "tries": 1,
                        "secs": 31.4, "at": "2026-12-09T08:00:00"})
    for k in kids:
        k.communicate(timeout=120)
    torn = 0
    lines = gemweb.RUN_LOG.read_text(encoding="utf-8").splitlines()
    for x in lines:
        try:
            json.loads(x)
        except ValueError:
            torn += 1
    multi = f"{len(lines)} lines from 3 processes appending 1500 each (4500 expected), {torn} unparsable"
    torn_or_lost = torn or len(lines) != 4500
    # the breakers through the real functions
    reset()
    setf({**{k: "v" for k in gemweb.IMPORTANT}, **BASE})
    gemweb.ROTATE_MARK.touch()
    buf = io.StringIO()

    def run_doctor():
        FakeGem.instances = []
        with patched(gemini_webapi, "GeminiClient", FakeGem), contextlib.redirect_stdout(buf):
            return outcome(lambda: asyncio.run(gemweb.doctor([])))
    asyncio.run(rq(FC(), ["a plain prompt"], newdir("fmt")))
    control = run_doctor()
    asyncio.run(rq(FC(), ["line\u2028sep"], newdir("fmt")))
    frag = len(gemweb.RUN_LOG.read_text(encoding="utf-8").splitlines())
    parse = outcome(doctor_parse)
    broken = run_doctor()
    with open(gemweb.RUN_LOG, "ab") as f:  # a torn line, bytes that are not UTF-8, JSON that is not an entry
        f.write(b'{"prompt": "cut off\n\xff\xfe not json\n[1, 2]\n')
    damaged = run_doctor()
    FakeGem.instances = []
    if hard_ok and not torn_or_lost and round_trip and frag == 2 and broken[0] == "ok" and damaged[0] == "ok":
        return "PROVED", (f"the real writer keeps one entry on one line for the {len(breakers)} code points that split a "
                          f"raw line ({[hex(c) for c in breakers]}, found exhaustively over {n} code points; it escapes "
                          f"everything outside ASCII) and for a seeded sample of {len(sample)} others; {multi}; doctor "
                          f"returns {broken[1]} after such a prompt and {damaged[1]} with a torn line, non-UTF-8 bytes and "
                          f"a non-entry line in the log")
    return "COUNTEREXAMPLE", (f"input=prompt 'line\\u2028sep': the log then has {frag} lines for 2 entries, the doctor's parse "
                              f"expression raises {parse[1] if parse[0] == 'raise' else 'nothing'}, and the real doctor() "
                              f"(fake client class, no network) {'raises ' + broken[1] if broken[0] == 'raise' else 'returns'} "
                              f"(control with a clean log: {'returns ' + str(control[1]) if control[0] == 'ok' else 'raises ' + control[1]}). "
                              f"Exhaustive over {n} non-surrogate code points: exactly {[hex(c) for c in breakers]} are written "
                              f"raw by json.dumps(ensure_ascii=False) and split a line under str.splitlines. All other "
                              f"code points round-trip (seeded sample of {len(sample)} through the real file: {round_trip}). "
                              f"Through the real writer those code points stay on one line: {hard_ok}. Doctor with a "
                              f"damaged log: {'returns' if damaged[0] == 'ok' else 'raises ' + damaged[1]}. "
                              f"Concurrent appends: {multi}. Not verified: a partial last line after a kill")


# ================================================================ COOKIE-WRITERS

def _enclosing(tree):
    """Yield (node, [ancestors]) for every node."""
    stack = []

    def walk(node):
        yield node, list(stack)
        stack.append(node)
        for child in ast.iter_child_nodes(node):
            yield from walk(child)
        stack.pop()
    yield from walk(tree)


def _is_filelock_with(node, lock_name=None):
    if not isinstance(node, (ast.With, ast.AsyncWith)):
        return False
    for item in node.items:
        ce = item.context_expr
        if isinstance(ce, ast.Call) and isinstance(ce.func, ast.Name) and ce.func.id == "FileLock":
            if lock_name is None or (ce.args and ast.unparse(ce.args[0]) == lock_name):
                return True
    return False


@inv("COOKIE-WRITERS")
def cookie_writers():
    reset()
    # (1) gemweb's own writers of COOKIES: every atomic_write(COOKIES, ...) sits inside `with FileLock(COOKIE_LOCK)`
    own = []
    for node, anc in _enclosing(TREE):
        if isinstance(node, ast.Call) and node.args and ast.unparse(node.args[0]) == "COOKIES":
            fname = ast.unparse(node.func)
            if fname in ("atomic_write", "open") or fname.endswith(("write_text", "write_bytes")):
                fn = next((a.name for a in reversed(anc) if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef))), "?")
                own.append((fn, fname, node.lineno, any(_is_filelock_with(a, "COOKIE_LOCK") for a in anc)))
    other_writes = [ln for ln in re.findall(r"COOKIES\.(?:write_text|write_bytes|open)\(", SRC)]
    own_ok = (sorted(o[0] for o in own) == ["persist_cookies", "save_cookies_file"]
              and all(o[1] == "atomic_write" and o[3] for o in own) and not other_writes)
    # (2) the passthrough hands the real file to cli.py without --no-persist
    setf(BASE)
    calls = []

    def fake_call(cmd, env=None, **k):
        calls.append(([str(x) for x in cmd], env))
        return 0
    old_argv, env_snapshot = sys.argv, dict(os.environ)
    try:
        with patched(subprocess, "call", fake_call):
            for cmdline in (["models"], ["ask", "hello"], ["list"], ["read", "c_1"], ["download", "http://x", "-o", "x.png"]):
                sys.argv = ["gemweb.py"] + cmdline
                gemweb.main()
    finally:
        sys.argv = old_argv
        os.environ.clear()
        os.environ.update(env_snapshot)
    passthrough = [c for c, _ in calls if str(gemweb.CLI) in c]
    hands_file = all("--cookies-json" in c and str(gemweb.COOKIES) in c and "--no-persist" not in c for c in passthrough)
    # (3) the real cli.py writer, called on the scratch file with a fake jar
    spec = importlib.util.spec_from_file_location("gemweb_vetted_cli", gemweb.CLI)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    cli_src = inspect.getsource(cli._persist_cookies)
    has_flag = "--no-persist" in Path(gemweb.CLI).read_text(encoding="utf-8")
    facts = {}
    # (b) no lock: it writes while COOKIE_LOCK is held
    setf(BASE)
    snapshot = dict(BASE)
    held = gemweb.FileLock(gemweb.COOKIE_LOCK)
    held.try_acquire()
    ino0 = os.stat(gemweb.COOKIES).st_ino
    cli._persist_cookies(str(gemweb.COOKIES), snapshot, Jar({**BASE, T: "cli-rot"}))
    facts["writes while COOKIE_LOCK is held"] = getf().get(T) == "cli-rot"
    facts["same file record after its write (rewritten in place)"] = os.stat(gemweb.COOKIES).st_ino == ino0
    held.release()
    gemweb.atomic_write(gemweb.COOKIES, json.dumps({"cookies": BASE}))
    facts["gemweb.atomic_write swaps in a new file record"] = os.stat(gemweb.COOKIES).st_ino != ino0
    facts["cli source uses write_text, no os.replace"] = "write_text" in cli_src and "replace(" not in cli_src.replace('.replace("+00:00"', "")
    # (c) no PSID re-check: a different sign-in saved meanwhile is overwritten with the old session
    setf(BASE)
    gemweb.save_cookies_file({P: "B", T: "user-new", "SID": "sB"})
    cli._persist_cookies(str(gemweb.COOKIES), snapshot, Jar({**BASE, T: "cli-rot"}))
    after = json.loads(gemweb.COOKIES.read_text(encoding="utf-8"))
    facts["new sign-in B replaced by old session A"] = after["cookies"].get(P) == "A"
    facts["adds key updated_at"] = "updated_at" in after
    # a rotation persisted by a gen/MCP process meanwhile is rolled back too
    setf(BASE)
    gemweb.persist_cookies("A", [[Ck(T, "gemweb-rot")]])
    cli._persist_cookies(str(gemweb.COOKIES), snapshot, Jar({**BASE, "SIDCC": "x"}))
    facts["rotation by gemweb rolled back to snapshot value"] = getf().get(T) == "t0"
    violating = facts["writes while COOKIE_LOCK is held"] or facts["new sign-in B replaced by old session A"]
    if own_ok and not (hands_file and violating):
        return "PROVED", f"all writers conform: {own}"
    return "COUNTEREXAMPLE", (f"input=cli.py _persist_cookies(real function of the library) on a scratch cookies.json: "
                              f"{facts}. gemweb passes the file to it for {len(passthrough)} of {len(calls)} passthrough "
                              f"commands tried (models, ask, list, read, download) with --cookies-json and without "
                              f"--no-persist: {hands_file} (cli.py has that flag: {has_flag}). gemweb's own two writers "
                              f"conform (AST: atomic_write(COOKIES) only in {sorted(o[0] for o in own)}, both under "
                              f"FileLock(COOKIE_LOCK): {own_ok}). Not run: a full cli.py command against Google")


# ================================================================ PERSIST-GUARD

class RaisingJar:
    def __init__(s, items, k):
        s.items, s.k = items, k

    def __iter__(s):
        for i, c in enumerate(s.items):
            if i == s.k:
                raise RuntimeError("jar broke")
            yield c


class NoAttr:
    pass


def _flatten_model(jars, started):
    """Reference for persist_cookies called without a rotation stamp. A jar that breaks midway (it may hide
    another sign-in) or that carries a __Secure-1PSID other than `started` adds nothing (PERSIST-NO-MIX), and
    names ending in PSIDTS are never written (PERSIST-FRESHNESS)."""
    r = {}
    for jar in jars:
        if jar is None:
            continue
        if isinstance(jar, RaisingJar):
            if jar.k < len(jar.items):
                continue
            jar = jar.items
        if any(isinstance(c, NoAttr) for c in jar) or any(c.name == P and c.value != started for c in jar):
            continue
        for c in jar:
            if isinstance(c.name, str) and isinstance(c.value, str) and c.value and not c.name.endswith("PSIDTS"):
                r[c.name] = c.value
    return r


@inv("PERSIST-GUARD")
def persist_guard():
    reset()
    rnd = random.Random(471)
    names, values = [P, T, "SID", "x", ""], ["", "a", "b", None, 5]
    bad, n, writes = [], 0, 0
    for i in range(2500):
        missing = rnd.random() < 0.05
        F = {k: rnd.choice(values) for k in rnd.sample(names, rnd.randrange(0, len(names) + 1))}
        s = rnd.choice([None, "a", "b", "", 5])
        if rnd.random() < 0.5 and P in F:
            s = F[P]
        jars = []
        for _ in range(rnd.randrange(0, 4)):
            items = [Ck(rnd.choice(names + [5, None]), rnd.choice(values)) if rnd.random() < 0.93 else NoAttr()
                     for _ in range(rnd.randrange(0, 5))]
            kind = rnd.random()
            jars.append(RaisingJar(items, rnd.randrange(0, len(items) + 1)) if kind < 0.15 else None if kind < 0.2 else items)
        if missing:
            gemweb.COOKIES.unlink(missing_ok=True)
        else:
            setf(F)
        text0 = None if missing else gemweb.COOKIES.read_bytes()
        R = _flatten_model(jars, s)
        want_write = (not missing and bool(R) and F.get(P) == s and {**F, **R} != F)
        r = outcome(gemweb.persist_cookies, s, jars)
        n += 1
        if r[0] == "raise":
            bad.append(("raises " + r[1], F, s))
            continue
        exists = gemweb.COOKIES.exists()
        wrote = exists and gemweb.COOKIES.read_bytes() != text0
        now = getf() if exists else None
        ok = (r[1] is want_write and wrote == want_write and (missing == (not exists))
              and (now == ({**F, **R} if want_write else F) if exists else True)
              and (not exists or (now.get(P) == F.get(P) and set(F) <= set(now))))
        if ok and exists:
            again = gemweb.persist_cookies(s, jars)
            ok = again is False and getf() == now
        if not ok:
            bad.append((F, s, [[(c.name, c.value) for c in j if isinstance(c, Ck)] if isinstance(j, list) else type(j).__name__
                               for j in jars], r[1], want_write, now))
        writes += want_write
    left = tmp_files(PRIV)
    if bad or left:
        return "COUNTEREXAMPLE", f"input={short(bad[0] if bad else left, 300)} ({len(bad)} failing of {n})"
    return "HELD", (f"2500 seeded cases (file dicts over 5 names x values '', 'a', 'b', null, 5; started PSID from 5 values; "
                    f"0..3 jars including jars that raise midway, None jars, cookies without attributes and non-str names) "
                    f"matched the reference: R = cookies of the jars that iterate cleanly and carry no PSID other than "
                    f"started, minus the PSIDTS names; writes iff R non-empty, file PSID == started and "
                    f"the merge changes something; result exactly {{**F, **R}}; PSID unchanged; no key removed; a missing "
                    f"file never created; return value == write happened; second identical call False "
                    f"(property, {n} cases, {writes} of them writing). Edge kept by design of the statement: "
                    f"started_psid None passes when the file also has no PSID")


# ================================================================ PERSIST-NO-MIX

@inv("PERSIST-NO-MIX")
def persist_no_mix():
    reset()
    kinds = ("own", "foreign", "none")
    viol, n = [], 0
    for length in (1, 2, 3):
        for combo in itertools.product(kinds, repeat=length):
            setf({P: "A", T: "t"})
            jars = []
            for i, k in enumerate(combo):
                jar = [Ck(f"marker{i}", k)]
                if k == "own":
                    jar.insert(0, Ck(P, "A"))
                elif k == "foreign":
                    jar.insert(0, Ck(P, "B", domain=".youtube.com"))
                jars.append(jar)
            r = gemweb.persist_cookies("A", jars)
            now = getf()
            n += 1
            leaked = [i for i, k in enumerate(combo) if k == "foreign" and now.get(f"marker{i}") == "foreign"]
            if leaked or now.get(P) != "A":
                viol.append((combo, r, {k: v for k, v in now.items() if k.startswith("marker")}))
    if not viol:
        return "PROVED", f"no cookie from a jar with a foreign PSID reached the file (exhaustive, {n} ordered jar lists of length 1..3)"
    smallest = min(viol, key=lambda v: len(v[0]))
    rejected = n - len(viol)
    return "COUNTEREXAMPLE", (f"input=started PSID A, jars in order {smallest[0]} (foreign jar = PSID B plus a marker cookie): "
                              f"persist_cookies returned {smallest[1]} and cookies.json now holds {smallest[2]}. "
                              f"{len(viol)} of {n} ordered jar lists (length 1..3 over own/foreign/no PSID) leak a foreign "
                              f"jar's cookie: exactly those where an own-PSID jar comes after the last foreign one, so the "
                              f"single check at line 489 sees only the last PSID: {sorted(v[0] for v in viol)}. The file's own "
                              f"PSID stayed A in all {n}")


# ================================================================ PERSIST-FRESHNESS

def _ts_num(v):
    m = re.fullmatch(r"rot(\d+)", v or "")
    return int(m.group(1)) if m else 0


@inv("PERSIST-FRESHNESS")
def persist_freshness():
    reset()
    old = REAL_TIME() - 5000

    def interleavings(a, b):
        if not a:
            yield list(b)
        elif not b:
            yield list(a)
        else:
            for rest in interleavings(a[1:], b):
                yield [a[0]] + rest
            for rest in interleavings(a, b[1:]):
                yield [b[0]] + rest

    viol, n = [], 0

    async def run_schedule(sched):
        setf(BASE)
        gemweb.ROTATE_MARK.unlink(missing_ok=True)
        pools, high, trace = {}, 0, []
        for who, ev in sched:
            if ev == "start":  # what Pool.start does with the file, minus the login
                pools[who] = mkpool([FC(cookies=getf())])
            elif ev == "rotate":  # a rotation at least 10 minutes after the previous one
                if gemweb.ROTATE_MARK.exists():
                    os.utime(gemweb.ROTATE_MARK, (old, old))
                for f in gemweb.CACHE.glob(".cached_cookies_*"):
                    os.utime(f, (old, old))
                await gemweb.refresh_session(pools[who].clients, "A")
            else:
                await pools[who].close()
            now = _ts_num(getf().get(T))
            trace.append((who, ev, now))
            if now < high:
                return trace
            high = now
        return None

    async def model():
        nonlocal n
        A = [("P1", e) for e in ("start", "rotate", "close")]
        for B in ([("P2", e) for e in ("start", "close")], [("P2", e) for e in ("start", "rotate", "close")]):
            for sched in interleavings(A, B):
                n += 1
                t = await run_schedule(sched)
                if t:
                    viol.append(t)
    asyncio.run(model())
    # one process: a client closed after a timeout (line 967) is skipped by refresh_session, then Pool.close saves its jar
    single, n2 = [], 0

    async def one_process():
        nonlocal n2
        for states in itertools.product(("running", "closed", "setter-raises"), repeat=3):
            setf(BASE)
            gemweb.ROTATE_MARK.unlink(missing_ok=True)
            for f in gemweb.CACHE.glob(".cached_cookies_*"):
                os.utime(f, (old, old))
            clients = [FC(cookies=dict(BASE), running=(s != "closed")) for s in states]
            for c, s in zip(clients, states):
                c.setter_raises = s == "setter-raises"
            pool = mkpool(clients)
            ok = await gemweb.refresh_session(pool.clients, "A")
            n2 += 1
            if not ok:
                continue
            fresh = getf()[T]
            stale = [i for i, c in enumerate(clients) if c._jar.get(T) != fresh]
            await pool.close()
            final = getf()[T]
            if stale or final != fresh:
                single.append((states, stale, fresh, final))
    asyncio.run(one_process())
    # same PSID re-saved by the user while a pool is open: overwritten at close
    setf(BASE)
    pool_c = FC(cookies=dict(BASE))
    pool_c._jar.set("SIDCC", "pool-side")
    gemweb.save_cookies_file({**BASE, T: "user-resave-newer"})
    asyncio.run(mkpool([pool_c]).close())
    resave = getf()[T]
    if not viol and not single and resave == "user-resave-newer":
        return "PROVED", f"cookies.json never went back to an older PSIDTS (model, {n} two-process schedules, {n2} pool states)"
    smallest = min(viol, key=len) if viol else None
    regress = [s for s in single if s[2] != s[3]]
    return "COUNTEREXAMPLE", (f"input=two processes on one cookies.json, schedule (process, event, file PSIDTS serial after it): "
                              f"{smallest}: the older value is written back over the newer rotation. {len(viol)} of {n} "
                              f"interleavings of P1=[start, rotate, close] with P2=[start, close] or [start, rotate, close] "
                              f"regress (rotations spaced past the 10 min window, real refresh_session, rotate_1psidts and "
                              f"Pool.close, fake HTTP). One process, 3 clients each running/closed/setter-raises: "
                              f"{len(single)} of {n2} states leave a client without the fresh cookie after a successful "
                              f"refresh_session, {len(regress)} of them then write the stale value back at Pool.close, "
                              f"smallest {min(single, key=lambda s: sum(x != 'running' for x in s[0])) if single else None}. "
                              f"User re-save of the same sign-in while a pool is open: file PSIDTS after Pool.close is "
                              f"{resave!r}. Not known: whether Google still accepts the older PSIDTS")


# ================================================================ PERSIST-TOTAL

@inv("PERSIST-TOTAL")
def persist_total():
    reset()
    shapes = [None, True, 0, 3, 1.5, "s", [], [1], {}, {P: "A"}]
    texts = [json.dumps(v) for v in shapes] + [json.dumps({"cookies": v}) for v in shapes] + ['{"other": 1}', "NaN"]
    raw = [t.encode() for t in texts] + [b"", b"{", b"\xff\xfe", b"\xef\xbb\xbf" + b'{"cookies": {}}', b"\x00" * 10,
                                         b"[" * 100000, b'{"cookies": {"' + P.encode() + b'": "A"}} trailing']
    valid = json.dumps({"cookies": {P: "A", T: "t"}}, indent=2).encode()
    prefixes = [valid[:i] for i in range(len(valid))]
    res, n = {}, 0
    for data in raw + prefixes:
        gemweb.COOKIES.parent.mkdir(parents=True, exist_ok=True)
        gemweb.COOKIES.write_bytes(data)
        r = outcome(gemweb.persist_cookies, "A", [[Ck(T, "z")]])
        n += 1
        if r[0] == "raise" or not isinstance(r[1], bool):
            res[short(data.decode("latin1"), 28)] = r[1] if r[0] == "raise" else repr(r[1])
    gemweb.COOKIES.unlink()
    for label, prep in (("missing file", lambda: None), ("path is a folder", gemweb.COOKIES.mkdir)):
        prep()
        r = outcome(gemweb.persist_cookies, "A", [[Ck(T, "z")]])
        n += 1
        if r[0] == "raise":
            res[label] = r[1]
    reset()
    if not res:
        return "PROVED", f"persist_cookies returned a bool for every file content tried (exhaustive, {n} contents)"
    # consequences: Pool.close and generate_jobs
    setf(BASE)
    clients = [FC(cookies={**BASE, T: "t1"}), FC(cookies={**BASE, T: "t1"})]
    pool = mkpool(clients)
    gemweb.COOKIES.write_text("[]", encoding="utf-8")
    r = outcome(lambda: asyncio.run(pool.close()))
    close_res = (r[1] if r[0] == "raise" else "returned", sum(c.closed for c in clients))
    setf(BASE)
    gemweb.ROTATE_MARK.touch()
    FakeGem.instances = []

    def wreck(c):
        gemweb.COOKIES.write_text("[]", encoding="utf-8")  # the file changes shape while the job runs
    from gemini_webapi.types.image import GeneratedImage

    class GenImg(GeneratedImage):
        pass
    orig_gen = FC.generate_content

    async def gen(s, prompt, **kw):
        await orig_gen(s, prompt, **kw)
        return Out([GenImg.model_construct(url="https://lh3.googleusercontent.com/gg/x=s1024-rj")])
    out = newdir("ptotal")
    with patched(gemini_webapi, "GeminiClient", FakeGem), patched(FakeGem, "hook_all", staticmethod(wreck)), \
            patched(FakeGem, "generate_content", gen):
        r = outcome(lambda: asyncio.run(gemweb.generate_jobs(["a"], out, parallel=1, size="1k", echo=False)))
    gj = (f"raises {r[1]}" if r[0] == "raise" else f"returned {len(r[1][0])} saved", f"{len(_images(out)) if out.exists() else 0} image(s) on disk",
          f"clients closed {sum(c.closed for c in FakeGem.instances)} of {len(FakeGem.instances)}")
    FakeGem.instances = []
    torn_ok = not any(k for k in res if k in {short(p.decode('latin1'), 28) for p in prefixes})
    return "COUNTEREXAMPLE", (f"input=cookies.json containing [] (any JSON root that is not an object, or 'cookies' not an "
                              f"object): persist_cookies raises instead of returning False. Raising contents, {len(res)} of "
                              f"{n} tried: {res}. All {len(prefixes)} byte prefixes of a valid file (torn writes) return "
                              f"False: {torn_ok}. Consequences run: Pool.close {close_res[0]} with {close_res[1]} of 2 clients "
                              f"closed; generate_jobs whose file turns into [] mid-run: {gj}")


# ================================================================ SESSION-DEAD

@inv("SESSION-DEAD")
def session_dead():
    reset()
    from gemini_webapi.constants import AccountStatus
    members = list(AccountStatus)
    dead = [m.name for m in members if gemweb.session_dead(types.SimpleNamespace(account_status=m))]
    hostile = [None, object(), 5, "UNAUTHENTICATED", types.SimpleNamespace(), types.SimpleNamespace(account_status=None),
               types.SimpleNamespace(account_status="UNAUTHENTICATED"), types.SimpleNamespace(account_status=1016),
               types.SimpleNamespace(account_status=St(None)), types.SimpleNamespace(account_status=St(b"UNAUTHENTICATED")),
               types.SimpleNamespace(account_status=St("unauthenticated")), types.SimpleNamespace(account_status=St("UNAUTHENTICATED"))]
    total = [outcome(gemweb.session_dead, h) for h in hostile]
    totals_ok = all(t[0] == "ok" and isinstance(t[1], bool) for t in total) and [t[1] for t in total].count(True) == 1
    enum_ok = dead == ["UNAUTHENTICATED"]
    # where the library assigns account_status (static)
    lib = Path(gemini_webapi.__file__).resolve().parent
    sites = []
    for f in sorted(lib.rglob("*.py")):
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\.account_status\b[^=\n]*=(?!=)", line) and "==" not in line.split("account_status")[1][:4]:
                sites.append(f"{f.name}:{i}")
    # a session that Google signs out after init: the RotateCookies request answers 401
    from gemini_webapi import GeminiClient
    from curl_cffi.requests import Cookies

    class Session:
        def __init__(s, cookies, mode):
            s.cookies, s.mode, s.posts = cookies, mode, 0

        async def post(s, url=None, headers=None, data=None):
            s.posts += 1
            s.cookies.set("SIDCC", "set-by-the-401-reply", domain=".google.com")
            return Resp(401)

        async def close(s):
            pass
    setf(BASE)
    spy = []
    real_persist = gemweb.persist_cookies

    def spy_persist(psid, jars):
        spy.append([sorted(c.name for c in j) for j in jars])
        return real_persist(psid, jars)

    async def signout():
        c = GeminiClient(cookies=dict(BASE))
        jar = Cookies()
        for k, v in BASE.items():
            jar.set(k, v, domain=".google.com")
        c.client = Session(jar, "401")
        c._running = True
        pool = mkpool([c])
        LOGS.clear()
        r = await gemweb.refresh_session(pool.clients, "A")
        logged = [m for m in LOGS if "refresh" in m]
        dead_after = gemweb.session_dead(c)
        status = c.account_status.name
        with patched(gemweb, "persist_cookies", spy_persist):
            await pool.close()
        return r, logged, dead_after, status, c.client is None
    try:
        r, logged, dead_after, status, closed = asyncio.run(signout())
        run = {"refresh_session returned": r, "log": logged, "account_status after the 401": status,
               "session_dead": dead_after, "jars handed to persist_cookies at Pool.close": len(spy[0]) if spy else 0,
               "cookie set by the 401 reply now in cookies.json": getf().get("SIDCC")}
        broke = (not dead_after) and bool(spy and spy[0]) and getf().get("SIDCC") == "set-by-the-401-reply"
    except Exception as e:  # noqa: BLE001
        run, broke = {"real-client run failed": f"{type(e).__name__}: {e}"}, False
    for f in gemweb.CACHE.glob("*") if gemweb.CACHE.exists() else []:
        f.unlink()
    if not (enum_ok and totals_ok):
        return "COUNTEREXAMPLE", f"input=AccountStatus members {dead} count as dead; hostile shapes total: {totals_ok}"
    if not broke:
        return "PROVED", (f"exactly one of the {len(members)} AccountStatus members (UNAUTHENTICATED) is dead and session_dead "
                          f"is total over {len(hostile)} hostile shapes (exhaustive); sign-out run: {run}")
    return "COUNTEREXAMPLE", (f"input=real GeminiClient (auto_refresh off, as gemweb inits it) whose RotateCookies request is "
                              f"answered with HTTP 401 by a fake session: {run}. So a session Google has signed out after "
                              f"init still counts as alive and its jar is persisted. Parts that hold: exactly 1 of "
                              f"{len(members)} AccountStatus members is dead and its name is UNAUTHENTICATED (exhaustive); "
                              f"total over {len(hostile)} hostile client shapes, fail-open (unknown or missing status counts "
                              f"as alive). Library lines that assign account_status: {sites} (client.py:576 is in "
                              f"_parse_rpc_results for RPC reject code 7, so some post-init sign-outs ARE detected). "
                              f"Not verified against real sign-out traffic")


# ================================================================ ROTATE-WINDOW

@inv("ROTATE-WINDOW")
def rotate_window():
    reset()
    EVERY = gemweb.ROTATE_EVERY
    st = {"now": 1.7e9, "inside": 0, "max_inside": 0, "attempts": []}

    class Mark(type(Path())):
        def touch(self, *a, **k):
            super().touch(*a, **k)
            os.utime(self, (st["now"], st["now"]))

    async def fake_rotate(client, base_psid=None, verbose=False):
        st["inside"] += 1
        st["max_inside"] = max(st["max_inside"], st["inside"])
        try:
            await _RS(0)
            await _RS(0)
            st["attempts"].append((st["now"], client.plan))
            if client.plan == "raise":
                raise RuntimeError("rotate failed")
            if client.plan == "none":
                return None
            if client.plan == "hang":
                await _RS(30)
            if client.plan == "base":
                raise Boom("x")
            client.cookies.set(T, f"rot{next(_rot):05d}")
            return "new"
        finally:
            st["inside"] -= 1

    bad, n = [], 0
    probe = gemweb.FileLock(gemweb.ROTATE_LOCK)

    async def run(times, plans):
        gemweb.ROTATE_MARK.unlink(missing_ok=True)
        RMOD.get_cookies_cache_path(None, base_psid="A").unlink(missing_ok=True)  # no library cache: every call sends
        st["attempts"], st["max_inside"] = [], 0
        last, want, got = None, [], []
        i = 0
        while i < len(times):
            j = i
            while j < len(times) and times[j] == times[i]:
                j += 1
            st["now"] = 1.7e9 + times[i]
            group = []
            for k in range(i, j):
                c = FC()
                c._live_client.plan = plans[k]  # rotate_1psidts receives the HTTP session
                group.append(c)
            res = await asyncio.gather(*(gemweb.refresh_session([c], "A") for c in group))
            got += res
            for k in range(i, j):  # reference: only the first caller of a group can be inside the section
                # a mark from the future (the clock was set back) counts as stale (ROTATE-MARK-TRUTH)
                attempt = k == i and (last is None or not 0 <= times[i] - last < EVERY)
                want.append(attempt and plans[k] == "ok")
                if attempt:  # a request that went out counts, whatever the answer (no new value, an error)
                    last = times[i]
            i = j
        ok_times = [t - 1.7e9 for t, plan in st["attempts"]]
        gaps_ok = all(not 0 <= b - a < EVERY for a, b in zip(ok_times, ok_times[1:]))
        lock_free = probe.try_acquire()
        probe.release()
        return (got == want and all(type(x) is bool for x in got) and gaps_ok and st["max_inside"] <= 1 and lock_free,
                (times, plans, got, want, ok_times, st["max_inside"], lock_free))

    async def model():
        nonlocal n
        for times in itertools.product((0, 1, 599, 600, 601, 1200, 1201), repeat=2):
            for plans in itertools.product(("ok", "none", "raise"), repeat=2):
                n += 1
                ok, info = await run(times, plans)
                if not ok:
                    bad.append(info)
        for times in itertools.product((0, 599, 600, 1199, 1200), repeat=3):
            for plans in itertools.product(("ok", "none", "raise"), repeat=3):
                n += 1
                ok, info = await run(times, plans)
                if not ok:
                    bad.append(info)
        # cancellation and BaseException inside the rotate section: lock released, mark untouched
        extra = {}
        for plan in ("hang", "base"):
            gemweb.ROTATE_MARK.unlink(missing_ok=True)
            c = FC()
            c._live_client.plan = plan
            t = asyncio.ensure_future(gemweb.refresh_session([c], "A"))
            await _RS(0.03)
            other = FC()
            other._live_client.plan = "ok"
            concurrent = await gemweb.refresh_session([other], "A") if plan == "hang" else None
            t.cancel()
            try:
                await t
                raised = "returned"
            except BaseException as e:  # noqa: BLE001
                raised = type(e).__name__
            free = probe.try_acquire()
            probe.release()
            extra[plan] = (raised, concurrent, free, gemweb.ROTATE_MARK.exists())
        return extra
    with patched(RMOD, "rotate_1psidts", fake_rotate), patched(time, "time", lambda: st["now"]), \
            patched(gemweb, "ROTATE_MARK", Mark(str(gemweb.ROTATE_MARK))):
        extra = asyncio.run(model())
        # another process is inside the section
        hold = spawn('l = gemweb.FileLock(gemweb.ROTATE_LOCK); print(l.try_acquire(), flush=True); time.sleep(120)')
        hold.stdout.readline()
        c = FC()
        c._live_client.plan = "ok"
        gemweb.ROTATE_MARK.unlink(missing_ok=True)
        st["attempts"] = []
        cross = (asyncio.run(gemweb.refresh_session([c], "A")), len(st["attempts"]))
        reap(hold)
        no_live = asyncio.run(gemweb.refresh_session([FC(running=False)], "A"))
    n += 4
    extra_ok = (extra["hang"] == ("CancelledError", False, True, False) and extra["base"][0] == "Boom"
                and extra["base"][2:] == (True, False) and cross == (False, 0) and no_live is False)
    if bad or not extra_ok:
        return "COUNTEREXAMPLE", f"input={short(bad[0] if bad else (extra, cross, no_live), 300)} ({len(bad)} failing of {n})"
    return "PROVED", (f"fake clock and fake rotate around the real refresh_session: 441 two-caller schedules (times 0, 1, 599, "
                      f"600, 601, 1200, 1201 s in every order, so the clock also steps backwards) and 3375 three-caller "
                      f"schedules (0, 599, 600, 1199, 1200 s), each caller's rotate returning new/None/raising, callers "
                      f"with equal times running concurrently: results equal the reference, rotation requests "
                      f"(answered with a new value, with none, or with an error) are "
                      f">= {EVERY} s apart (or the clock stepped back behind the mark, which then counts as stale), "
                      f"at most one caller is inside the section, every result is a bool, the lock is "
                      f"free afterwards; cancellation and a BaseException inside the section release the lock and leave "
                      f"the mark alone; a second process holding rotate.lock gives False with no request (model, {n} "
                      f"schedules). Assumes nobody else touches last_rotate and that the lock file can be opened (FL-TOTAL)")


# ================================================================ ROTATE-MARK-TRUTH

@inv("ROTATE-MARK-TRUTH")
def rotate_mark_truth():
    reset()
    rows = []
    cache_path = RMOD.get_cookies_cache_path(None, base_psid="A")
    assert str(cache_path).startswith(str(PRIV)), cache_path

    def prepare(mark, cache):
        reset()
        setf(BASE)
        now = REAL_TIME()
        if mark != "missing":
            gemweb.ROTATE_MARK.touch()
            t = {"fresh": now - 10, "stale": now - 1000, "future": now + 10 ** 6}[mark]
            os.utime(gemweb.ROTATE_MARK, (t, t))
        if cache != "missing":
            RMOD.save_cookies(Jar(dict(BASE)), base_psid="A")
            if cache == "stale":
                os.utime(cache_path, (now - 1000, now - 1000))

    def mark_mtime():
        return gemweb.ROTATE_MARK.stat().st_mtime if gemweb.ROTATE_MARK.exists() else None
    for mark in ("missing", "fresh", "stale", "future"):
        for cache in ("missing", "fresh", "stale"):
            for reply in ("ok", "401", "500"):
                prepare(mark, cache)
                c = FC(mode=reply)
                m0 = mark_mtime()
                r1 = asyncio.run(gemweb.refresh_session([c], "A"))
                posts1, touched = c._live_client.posts, mark_mtime() != m0
                asyncio.run(gemweb.refresh_session([c], "A"))
                rows.append({"mark": mark, "cache": cache, "reply": reply, "returned": r1, "posts": posts1,
                             "mark_touched": touched, "posts_two_calls": c._live_client.posts})
    v1 = [r for r in rows if r["mark_touched"] and r["posts"] == 0]
    v2 = [r for r in rows if r["mark"] in ("missing", "stale") and r["posts"] == 0]
    v3 = [r for r in rows if r["posts_two_calls"] > 1]
    v4 = [r for r in rows if r["mark"] == "future" and r["posts"] == 0]
    reset()
    if not (v1 or v2 or v3):
        return "PROVED", f"mark touched only after a real request and requests limited to one per window (model, {len(rows)} states)"

    def keyset(v):
        return sorted({(r["mark"], r["cache"], r["reply"]) for r in v})
    ex = next(r for r in rows if r["mark"] == "stale" and r["cache"] == "fresh" and r["reply"] == "ok")
    return "COUNTEREXAMPLE", (f"input=last_rotate 1000 s old, library cache file younger than 60 s: {ex} (returned True, 0 "
                              f"requests, mark reset, real rotation postponed another 600 s). Real refresh_session and real "
                              f"rotate_1psidts with a fake HTTP session over mark {{missing, fresh, stale, future}} x cache "
                              f"file {{missing, fresh, stale}} x reply {{ok, 401, 500}} = {len(rows)} states, each called "
                              f"twice back to back. Mark touched with no request: {len(v1)} states {keyset(v1)[:4]}... Mark "
                              f"missing or stale yet no request: {len(v2)} states. Two back-to-back calls sending 2 requests "
                              f"(failures are not rate limited by gemweb): {len(v3)} states {keyset(v3)}. Mark in the future "
                              f"(clock stepped back) suppresses rotation: {len(v4)} of 9 states, no upper bound, and no "
                              f"call site in gemweb.py passes force=True ({'force=True' not in SRC})")


# ================================================================ LOCK-ORDER

class TLock(gemweb.FileLock):
    # Held locks are tracked per thread: persist_cookies now runs in a worker thread, and the proof's premise
    # is about what the holder of cookies.lock itself does while it holds it.
    local, lists, under_cookie, blocking, pairs = threading.local(), [], [], [], set()

    @staticmethod
    def mine():
        if not hasattr(TLock.local, "held"):
            TLock.local.held = []
            TLock.lists.append(TLock.local.held)
        return TLock.local.held

    def try_acquire(s):
        held = TLock.mine()
        if "cookies.lock" in held:
            TLock.under_cookie.append(s.path.name)
        ok = super().try_acquire()
        if ok:
            for h in held:
                TLock.pairs.add((re.sub(r"\d", "N", h), re.sub(r"\d", "N", s.path.name)))
            held.append(s.path.name)
        return ok

    def acquire(s, timeout=5):
        TLock.blocking.append((s.path.name, tuple(TLock.mine()), timeout))
        return super().acquire(timeout)

    def release(s):
        held = TLock.mine()
        if s.fh and s.path.name in held:
            held.remove(s.path.name)
        super().release()


@inv("LOCK-ORDER")
def lock_order():
    reset()
    funcs = {}
    for node, anc in _enclosing(TREE):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = next((a.name for a in reversed(anc) if isinstance(a, ast.ClassDef)), None)
            funcs[f"{owner}.{node.name}" if owner and isinstance(anc[-1], ast.ClassDef) else node.name] = node
    withs, tries, blocking, builds = [], [], [], []
    for node, anc in _enclosing(TREE):
        fn = next((a for a in reversed(anc) if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
        fname = fn.name if fn else "<module>"
        if _is_filelock_with(node):
            body_nodes = [x for stmt in node.body for x in ast.walk(stmt)]
            withs.append((fname, ast.unparse(node.items[0].context_expr.args[0]), isinstance(fn, ast.AsyncFunctionDef),
                          any(isinstance(x, (ast.Await, ast.AsyncWith, ast.AsyncFor, ast.Yield)) for x in body_nodes),
                          sorted({x.func.id for x in body_nodes if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)})))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "try_acquire":
                tries.append(fname)
            if node.func.attr == "acquire" and ast.unparse(node.func.value) != "pool":
                blocking.append((fname, ast.unparse(node.func)))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "FileLock":
            builds.append((fname, ast.unparse(node.args[0])))
    takers = {"persist_cookies", "save_cookies_file", "refresh_session", "busy_slots", "account_slot", "FileLock"}
    static = {
        "with FileLock blocks": sorted((w[0], w[1]) for w in withs),
        "their bodies are sync and take no lock": all(not w[2] and not w[3] and not (set(w[4]) & takers) for w in withs),
        "try_acquire call sites": sorted(tries),
        "blocking acquire call sites": sorted(blocking),
        "FileLock constructions": sorted(builds),
        "acquire default timeout": funcs["FileLock.acquire"].args.defaults[0].value,
        "atomic_write takes no lock": not any(isinstance(x, ast.Name) and x.id in takers for x in ast.walk(funcs["atomic_write"])),
    }
    expect = {
        # Core phase: BACKOFF_LOCK (backoff_trip) and SESSION_LOCK (save_session, drop_session) are leaf
        # locks in sync `with` blocks like COOKIE_LOCK
        "with FileLock blocks": [("backoff_trip", "BACKOFF_LOCK"), ("drop_session", "SESSION_LOCK"),
                                 ("persist_cookies", "COOKIE_LOCK"), ("save_cookies_file", "COOKIE_LOCK"),
                                 ("save_session", "SESSION_LOCK")],
        "their bodies are sync and take no lock": True,
        # signin_turn polls SIGNIN_LOCK (try_acquire) and gives up after SIGNIN_WAIT
        # Integration phase: the per-chat edit lock ChatLock (its own class, one file per chat id) polls
        # try_acquire in ChatLock.acquire / acquire_async, and the record pruner only try_acquires (a busy
        # chat is skipped). It is always the OUTERMOST lock of an edit job (taken before the pool and the
        # account slot) and nothing takes it while holding another lock, so it adds no cycle.
        "try_acquire call sites": ["__aenter__", "acquire", "acquire", "acquire_async", "busy_slots", "prune",
                                   "refresh_session", "remove", "run_log", "signin_turn"],
        # LOG_TURN is a threading.Lock, not a file lock: run_log takes it so that two worker threads of
        # one process never poll the log's file lock against each other. pace_reserve takes PACE_LOCK with a
        # 10 s timeout, holds nothing else and its holder only rewrites pace.json
        # chat_lock: ChatLock.acquire with EDIT_WAIT (outermost, see above); chat_lock_async: an asyncio.Lock
        # per chat id inside one process (awaited under wait_for); sticky.acquire: the in-memory sticky
        # chat table, no file and no wait
        "blocking acquire call sites": [("__enter__", "self.acquire"), ("__enter__", "self.acquire"),
                                        ("chat_lock", "lock.acquire"), ("chat_lock_async", "inner.acquire"),
                                        ("one", "sticky.acquire"), ("pace_reserve", "lock.acquire"),
                                        ("run_log", "LOG_TURN.acquire")],
        "FileLock constructions": [("__aenter__", "SLOT_DIR / f'slot{i}.lock'"), ("backoff_trip", "BACKOFF_LOCK"),
                                   ("busy_slots", "SLOT_DIR / f'slot{i}.lock'"), ("drop_session", "SESSION_LOCK"),
                                   ("pace_reserve", "PACE_LOCK"),
                                   ("persist_cookies", "COOKIE_LOCK"), ("refresh_session", "ROTATE_LOCK"),
                                   ("remove", "trash_path(cid).with_suffix('.lock')"),
                                   ("run_log", "RUN_LOG.with_name(RUN_LOG.name + '.lock')"),
                                   ("save_cookies_file", "COOKIE_LOCK"), ("save_session", "SESSION_LOCK"),
                                   ("signin_turn", "SIGNIN_LOCK")],
        "acquire default timeout": 5,
        "atomic_write takes no lock": True,
    }
    diff = {k: static[k] for k in expect if static[k] != expect[k]}
    # dynamic: trace every acquisition during a mixed run
    TLock.local, TLock.lists, TLock.under_cookie, TLock.blocking, TLock.pairs = threading.local(), [], [], [], set()
    setf(BASE)

    async def mixed():
        clients = [FC(cookies=dict(BASE), delay=0.02), FC(cookies=dict(BASE), delay=0.02)]
        pool = mkpool(clients)
        job = asyncio.ensure_future(gemweb.run_queue(pool, ["p"] * 5, 4, newdir("order"), None, True, Img, echo=False, size="1k"))
        await _RS(0.03)
        await gemweb.refresh_session(pool.clients, "A")  # what the MCP reaper does while jobs hold slots
        gemweb.busy_slots()
        gemweb.save_cookies_file(getf())
        await job
        await pool.close()
    with patched(gemweb, "FileLock", TLock):
        asyncio.run(mixed())
    dyn_ok = (not TLock.under_cookie and TLock.blocking and all(b[0] == "cookies.lock" and b[2] == 5 for b in TLock.blocking)
              and not any(TLock.lists))
    order_pairs = sorted(p for p in TLock.pairs if p[0] != p[1])
    back_edges = [p for p in order_pairs if p[0] == "cookies.lock"]  # only a blocking wait can deadlock
    if diff or not dyn_ok or back_edges:
        return "UNVERIFIED" if diff and dyn_ok else "COUNTEREXAMPLE", (
            f"lock structure differs from the proof's premises: {diff}; dynamic: under_cookie={TLock.under_cookie}, "
            f"back edges={back_edges}")
    return "PROVED", (f"by reasoning, premises checked on the AST of gemweb.py and by a traced run. Premises: the only "
                      f"`with FileLock` blocks are COOKIE_LOCK in save_cookies_file and persist_cookies, both in sync "
                      f"functions whose bodies contain no await and call no lock-taking function (atomic_write takes "
                      f"none); every other acquisition is try_acquire (slots, ROTATE_LOCK, the janitor's per-chat marker "
                      f"lock in Janitor.remove, which is given up at once when busy and whose holder waits for no other "
                      f"lock, and run_log's own lock, which "
                      f"it polls for at most about 1 s while holding nothing but LOG_TURN and then writes anyway); "
                      f"LOG_TURN is an in-process thread lock that only run_log takes, first, and whose holder "
                      f"waits for nothing longer than that 1 s poll; the single "
                      f"blocking file lock acquire is FileLock.__enter__ with the default 5 s timeout. Argument: a wait-for edge "
                      f"can only point at COOKIE_LOCK or the log lock, and a holder of either never waits for a lock, so "
                      f"the wait-for graph has no cycle (Core phase: BACKOFF_LOCK, SESSION_LOCK and PACE_LOCK are leaf locks "
                      f"whose holders wait for nothing; SIGNIN_LOCK is only polled, and its holder, a page-load "
                      f"sign-in, waits only for those leaf locks); the only nesting is ROTATE_LOCK then COOKIE_LOCK (refresh_session "
                      f"waits for persist_cookies, which runs in a worker thread). Held locks traced per thread. "
                      f"Traced run (5 jobs + refresh_session + busy_slots + save_cookies_file + Pool.close): "
                      f"{len(TLock.blocking)} blocking acquires, all on cookies.lock; 0 acquisitions attempted while "
                      f"cookies.lock was held by the same thread; held-before pairs seen {order_pairs}. Assumes "
                      f"atomic_write under the lock ends within its 2 s retry bound (AW-BLOCKING)")


# ================================================================ ACCOUNT-SAVED

@inv("ACCOUNT-SAVED")
def account_saved():
    reset()
    table = ["null", "[]", "3", '"x"', "true", "{}", '{"account": null}', '{"account": "7"}', '{"account": "x"}',
             '{"account": -2}', '{"account": 2.9}', '{"account": true}', '{"account": Infinity}', '{"account": -Infinity}',
             '{"account": NaN}', '{"account": 1e400}', '{"account": [1]}', '{"account": {}}', '{"account": "\u00b2"}',
             '{"account": "' + "9" * 5000 + '"}', '{"account": ' + "9" * 5000 + "}", "", "{", "\ufeff{}", '{"Account": 4}',
             '{"account": 0}', '{"account": 12}', '{"account": " 3 "}', "[" * 100000]
    res = {}
    gemweb.SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    for txt in table:
        gemweb.SETTINGS.write_text(txt, encoding="utf-8")
        r = outcome(gemweb.saved_account)
        res[short(txt, 26)] = r[1] if r[0] == "ok" else f"raises {r[1]}"
    gemweb.SETTINGS.write_bytes(b"\xff\xfe\x00")
    r = outcome(gemweb.saved_account)
    res["invalid UTF-8 bytes"] = r[1] if r[0] == "ok" else f"raises {r[1]}"
    gemweb.SETTINGS.unlink()
    r = outcome(gemweb.saved_account)
    res["missing file"] = r[1] if r[0] == "ok" else f"raises {r[1]}"
    gemweb.SETTINGS.mkdir()
    r = outcome(gemweb.saved_account)
    res["path is a folder"] = r[1] if r[0] == "ok" else f"raises {r[1]}"
    gemweb.SETTINGS.rmdir()
    viol = {k: v for k, v in res.items() if not (isinstance(v, int) and not isinstance(v, bool) and v >= 0)}
    # round trip for accepted strings
    rt = {}
    buf = io.StringIO()
    accepted = []
    for s in ["0", "7", "007", "999", "\u0663", "1000", "12345678901234567890", "9" * 4000, 3]:
        before = gemweb.saved_account()
        with contextlib.redirect_stdout(buf):
            r = outcome(gemweb.set_account, s)
        # accepted (1 to 3 ASCII digits): the saved value is int(s). Anything else: usage exit, nothing changed
        if r[0] == "ok":
            accepted.append(s)
            rt[short(str(s), 12)] = gemweb.saved_account() == int(s)
        else:
            rt[short(str(s), 12)] = r[1] == "SystemExit" and gemweb.saved_account() == before
    rt["accepted exactly the 1 to 3 ASCII digit inputs"] = accepted == ["0", "7", "007", "999", 3]
    env_effect = None
    gemweb.SETTINGS.write_text("[]", encoding="utf-8")
    r = outcome(gemweb.child_env)
    env_effect = f"child_env() raises {r[1]}" if r[0] == "raise" else "child_env() works"
    reset()
    if not viol and all(rt.values()):
        return "PROVED", (f"saved_account returned an int >= 0 for all {len(res)} file contents (exhaustive); round trip "
                          f"for accepted inputs, usage exit and no change for the others: {rt}; {env_effect}")
    return "COUNTEREXAMPLE", (f"input=settings.json containing []: saved_account() raises AttributeError, and with it "
                              f"{env_effect}, which every command calls. {len(viol)} of {len(res)} file contents break the "
                              f"statement (raise, or a negative result): {viol}. Fine: {len(res) - len(viol)} contents. "
                              f"Round trip set_account(s) then saved_account()==int(s) holds for {rt}")


# ================================================================ ACCOUNT-DIGITS

@inv("ACCOUNT-DIGITS")
def account_digits():
    reset()
    digit, failing = 0, []
    for cp in range(0x110000):
        ch = chr(cp)
        if ch.isdigit():
            digit += 1
            try:
                int(ch)
            except ValueError:
                failing.append(cp)
    limit = sys.get_int_max_str_digits()
    long_ok = outcome(int, "9" * (limit + 1))[0]
    buf = io.StringIO()
    runs = {}
    for s in ["\u00b2", "\u2460", "1\u00b2", "9" * (limit + 1), "", "-1", " 3", "3"]:
        with contextlib.redirect_stdout(buf):
            r = outcome(gemweb.set_account, s)
        runs[short(s, 8) if s else "''"] = ("stored" if r[0] == "ok" else "usage exit" if r[1] == "SystemExit" else f"raises {r[1]}")
    settings_after_bad = gemweb.SETTINGS.exists() and gemweb.SETTINGS.read_text(encoding="utf-8")
    # every character str.isdigit() accepts: stored only for the ten ASCII digits, the usage exit for the rest
    wrong = []
    for cp in range(0x110000):
        ch = chr(cp)
        if ch.isdigit():
            with contextlib.redirect_stdout(buf):
                r = outcome(gemweb.set_account, ch)
            good = (r[0] == "ok" and gemweb.saved_account() == int(ch)) if ch in "0123456789" else \
                (r[0] == "raise" and r[1] == "SystemExit")
            if not good:
                wrong.append((hex(cp), r[0], r[1] if r[0] == "raise" else None))
    # --account through the real main()
    old_argv = sys.argv
    main_runs = {}
    try:
        for s in ["\u00b2", "\u0663", "x"]:
            sys.argv = ["gemweb.py", "--account", s, "sizes"]
            with contextlib.redirect_stdout(buf):
                r = outcome(gemweb.main)
            main_runs[s] = ("ran" if r[0] == "ok" else "usage exit" if r[1] == "SystemExit" else f"raises {r[1]}")
    finally:
        sys.argv = old_argv
        gemweb.ACCOUNT_OVERRIDE = None
    # an inherited GEMWEB_ACCOUNT is not validated and reaches the library's int()
    from gemini_webapi import constants as C
    env_snapshot = dict(os.environ)
    try:
        os.environ["GEMWEB_ACCOUNT"] = "\u00b2"
        env = gemweb.child_env()
        os.environ["GEMINI_ACCOUNT_INDEX"] = env["GEMINI_ACCOUNT_INDEX"]
        r = outcome(C.account_url, "https://gemini.google.com/app")
        lib = f"child_env passes GEMINI_ACCOUNT_INDEX={env['GEMINI_ACCOUNT_INDEX']!r}; library account_url() " + (
            f"raises {r[1]}" if r[0] == "raise" else f"returns {r[1]}")
    finally:
        os.environ.clear()
        os.environ.update(env_snapshot)
    reset()
    # str.isdigit() accepting characters that int() rejects is a fact of the language ({len(failing)} code points):
    # the claim checked here is that gemweb never turns one into a traceback or a stored account.
    want_runs = {"\u00b2": "usage exit", "\u2460": "usage exit", "1\u00b2": "usage exit", "99999999...": "usage exit",
                 "''": "usage exit", "-1": "usage exit", " 3": "usage exit", "3": "stored"}
    want_main = {"\u00b2": "usage exit", "\u0663": "usage exit", "x": "usage exit"}
    if (not wrong and runs == want_runs and main_runs == want_main and settings_after_bad == '{"account": 3}'
            and "returns" in lib):
        return "PROVED", (f"set_account stores exactly the ten ASCII digits and gives the usage exit for the other "
                          f"{digit - 10} characters str.isdigit() accepts (exhaustive, {digit} digit characters, {len(failing)} "
                          f"of which int() rejects); runs {runs}; main() with --account {main_runs}; {lib}")
    return "COUNTEREXAMPLE", (f"input=set_account('\\u00b2') (superscript two): str.isdigit() is True but int() raises "
                              f"ValueError. Exhaustive over all 1114112 code points: {digit} satisfy isdigit(), {len(failing)} "
                              f"of them make int() raise (first {[hex(c) for c in failing[:5]]}); a string of only digits "
                              f"fails iff it contains one of those or is longer than {limit} digits. Runs: set_account "
                              f"{runs}; main() with --account {main_runs}; settings.json after the failed calls holds "
                              f"{settings_after_bad!r}. {lib}")


# ================================================================ CHILD-ENV

@inv("CHILD-ENV")
def child_env_check():
    reset()
    env_snapshot = dict(os.environ)
    bad, n = [], 0
    try:
        for override in (None, 0, 5):
            for inherited in (None, "", "0", "7"):
                for saved in (None, 0, 3):
                    for cookie_path in (None, r"Z:\elsewhere"):
                        for idx in (None, "9"):
                            os.environ.clear()
                            os.environ.update(env_snapshot)
                            for k, v in (("GEMWEB_ACCOUNT", inherited), ("GEMINI_COOKIE_PATH", cookie_path),
                                         ("GEMINI_ACCOUNT_INDEX", idx)):
                                if v is None:
                                    os.environ.pop(k, None)
                                else:
                                    os.environ[k] = v
                            gemweb.SETTINGS.unlink(missing_ok=True)
                            if saved is not None:
                                gemweb.atomic_write(gemweb.SETTINGS, json.dumps({"account": saved}))
                            gemweb.ACCOUNT_OVERRIDE = override
                            before = dict(os.environ)
                            env = gemweb.child_env()
                            want = str(override if override is not None else (inherited if inherited else (saved or 0)))
                            keys = ("GEMWEB_ACCOUNT", "GEMINI_ACCOUNT_INDEX", "GEMINI_COOKIE_PATH")
                            rest_same = ({k: v for k, v in env.items() if k not in keys}
                                         == {k: v for k, v in before.items() if k not in keys})
                            ok = (env["GEMWEB_ACCOUNT"] == want and env["GEMINI_ACCOUNT_INDEX"] == want
                                  and env["GEMINI_COOKIE_PATH"] == str(gemweb.CACHE) and rest_same
                                  and dict(os.environ) == before and env is not os.environ and type(env) is dict)
                            os.environ.update(env)
                            ok = ok and gemweb.child_env() == env
                            n += 1
                            if not ok:
                                bad.append((override, inherited, saved, cookie_path, idx, env.get("GEMWEB_ACCOUNT")))
    finally:
        gemweb.ACCOUNT_OVERRIDE = None
        os.environ.clear()
        os.environ.update(env_snapshot)
    reset()
    if bad:
        return "COUNTEREXAMPLE", f"input=(override, inherited GEMWEB_ACCOUNT, saved, inherited cookie path, inherited index)={bad[0]} ({len(bad)} of {n})"
    return "PROVED", (f"override {{None, 0, 5}} x inherited GEMWEB_ACCOUNT {{unset, '', '0', '7'}} x saved {{missing, 0, 3}} x "
                      f"inherited GEMINI_COOKIE_PATH {{unset, other}} x inherited GEMINI_ACCOUNT_INDEX {{unset, '9'}}: the "
                      f"result is a new dict with both account variables equal to override, else non-empty inherited, else "
                      f"saved; cookie path always the private cache; other variables untouched; os.environ not mutated; "
                      f"fixed point after os.environ.update (exhaustive, {n} combinations). Consequence: an exported "
                      f"GEMWEB_ACCOUNT beats set-account, and it is passed on unvalidated (see ACCOUNT-DIGITS)")


# ================================================================ ENV-PRECONDITION

@inv("ENV-PRECONDITION")
def env_precondition():
    reset()
    fake_src = "\n\n".join(inspect.getsource(x) for x in (Ck, Jar, Resp, Http, FC))
    child_tmp = ROOT / "tmp_child"
    child_tmp.mkdir(exist_ok=True)
    code = f'''
import itertools, inspect, tempfile
assert os.environ.get("GEMINI_COOKIE_PATH") in (None, str(gemweb.CACHE))  # never inherited: the parent removed it
tmp = Path(tempfile.gettempdir())
if not str(tmp).startswith(r"{ROOT}"):
    print(json.dumps({{"skipped": str(tmp)}})); sys.exit(0)
_RS = asyncio.sleep
_rot = itertools.count(1)
P, T = "__Secure-1PSID", "__Secure-1PSIDTS"
BASE = {{P: "A", T: "t0", "SID": "s"}}
JPG = b""
{fake_src}
gemweb.log = lambda m: None
gemweb.COOKIES.parent.mkdir(parents=True, exist_ok=True)
gemweb.COOKIES.write_text(json.dumps({{"cookies": BASE}}), encoding="utf-8")
c = FC()
r = asyncio.run(gemweb.refresh_session([c], "A"))
lib = tmp / "gemini_webapi"
print(json.dumps({{"returned": r, "posts": c._live_client.posts, "env_set_by_import": "GEMINI_COOKIE_PATH" in os.environ,
                  "under_temp": sorted(p.name[:16] for p in lib.iterdir()) if lib.exists() else [],
                  "under_private_cache": sorted(p.name[:16] for p in gemweb.CACHE.iterdir()) if gemweb.CACHE.exists() else [],
                  "temp_is": str(tmp)}}))
'''
    ch = spawn(code, env={"GEMINI_COOKIE_PATH": None, "TEMP": str(child_tmp), "TMP": str(child_tmp),
                          "GEMWEB_PRIVATE": str(ROOT / "priv_child")})
    out, err = ch.communicate(timeout=120)
    try:
        neg = json.loads(out.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return "UNVERIFIED", f"the module-import child did not report: {short(err, 200)}"
    if "skipped" in neg:
        return "UNVERIFIED", f"child temp folder was not redirected into scratch ({neg['skipped']}), negative case not run"
    # positive side: main() sets it before gen / mcp / doctor, and passes it to child processes
    setf(BASE)
    seen, calls = {}, []
    env_snapshot, old_argv = dict(os.environ), sys.argv

    async def stub(argv):
        seen[stub.cmd] = os.environ.get("GEMINI_COOKIE_PATH")
        return 0

    def stub_mcp():
        seen["mcp"] = os.environ.get("GEMINI_COOKIE_PATH")
        return 0

    def fake_call(cmd, env=None, **k):
        calls.append((env or {}).get("GEMINI_COOKIE_PATH"))
        return 0
    try:
        with patched(gemweb, "gen", stub), patched(gemweb, "doctor", stub), patched(gemweb, "mcp_serve", stub_mcp), \
                patched(subprocess, "call", fake_call):
            for cmd in ("gen", "doctor", "mcp", "models"):
                os.environ.clear()
                os.environ.update(env_snapshot)
                os.environ["GEMINI_COOKIE_PATH"] = r"Z:\wrong"
                stub.cmd = cmd
                sys.argv = ["gemweb.py", cmd, "x"]
                gemweb.main()
            # launched by another python: main() relaunches itself (line 1526) and must hand the path to the child
            with patched(gemweb, "VENV_PY", Path(gemweb.__file__)):
                for cmd in ("gen", "doctor", "mcp"):
                    os.environ.clear()
                    os.environ.update(env_snapshot)
                    os.environ["GEMINI_COOKIE_PATH"] = r"Z:\wrong"
                    sys.argv = ["gemweb.py", cmd, "x"]
                    gemweb.main()
    finally:
        sys.argv = old_argv
        os.environ.clear()
        os.environ.update(env_snapshot)
    want = str(gemweb.CACHE)
    pos_ok = all(v == want for v in seen.values()) and all(v == want for v in calls) and len(seen) == 3 and len(calls) == 4
    reset()
    violated = neg["returned"] and neg["under_temp"] and not neg["under_private_cache"]
    if not violated and pos_ok:
        return "PROVED", f"cookie cache stayed in the private folder: {neg}"
    return "COUNTEREXAMPLE", (f"input=a process that imports gemweb and calls refresh_session without going through main() "
                              f"(GEMINI_COOKIE_PATH unset, TEMP redirected into scratch for safety): {neg}. The rotated "
                              f"cookie cache was written under %TEMP%\\gemini_webapi, not under the private cache. Importing "
                              f"gemweb does not set the variable; only main() does. Positive side holds: main() for "
                              f"gen/doctor/mcp sets it in-process and passes it to child processes even over a wrong "
                              f"inherited value: {pos_ok} (in-process for {sorted(seen)}, env of {len(calls)} child launches: 1 "
                              f"passthrough and 3 self-relaunches). The gemweb "
                              f"CLI and MCP server always go through main(), so only module-level users are affected")


# ================================================================ runner

def restore_globals():
    asyncio.sleep = _fast_sleep
    time.sleep, time.monotonic, time.time = REAL_TIME_SLEEP, REAL_MONO, REAL_TIME
    os.fsync, os.replace = REAL_FSYNC, REAL_REPLACE
    gemweb.ACCOUNT_OVERRIDE = None
    for name in ("open",):
        if name in vars(gemweb):
            delattr(gemweb, name)


def main():
    only = set(sys.argv[1:])
    counts = {"PROVED": 0, "HELD": 0, "COUNTEREXAMPLE": 0, "UNVERIFIED": 0}
    for name, fn in CHECKS:
        if only and name not in only:
            continue
        t0 = time.perf_counter()
        try:
            kind, text = fn()
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            tb = traceback.extract_tb(e.__traceback__)
            here = [f for f in tb if f.filename == __file__]
            kind, text = "UNVERIFIED", (f"the check itself crashed: {type(e).__name__}: {short(str(e), 200)} "
                                        f"(inv_files.py line {here[-1].lineno if here else '?'})")
            traceback.print_exc()
        restore_globals()
        counts[kind] += 1
        say(f"{kind} {name} {text} [{time.perf_counter() - t0:.1f}s]")
    total = sum(counts.values())
    say(f"SUMMARY {total} invariants: {counts['PROVED']} proved, {counts['HELD']} held, "
        f"{counts['COUNTEREXAMPLE']} counterexample(s), {counts['UNVERIFIED']} unverified, "
        f"{time.perf_counter() - T_START:.1f}s")
    return 1 if counts["COUNTEREXAMPLE"] else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        restore_globals()
        shutil.rmtree(ROOT, onerror=_force_rm)
        with contextlib.suppress(OSError):
            _BASE.rmdir()
    sys.exit(code)
