"""Speed guard for gemweb: pure overhead bounds plus a scaled timing model of a native job.

No network, fake clients only. Run with the vetted venv python and -I:
    python -I test_speed.py
Every assertion is an UPPER bound, so the file keeps passing when gemweb gets faster and fails
only when a change makes it slower than the sequential flow measured live on 2026-12-09:
    sync RPC 0.14 s, stream 34.3 s (image entry at 33.0 s), usage RPC 0.20 s, original download
    0.79 s (RPC 0.42 + three hops 0.37), store 0.005 s, delete of the working chat 1.35 s.
The model replays those phases at 1/10 of their real length.

Private folder: a fresh unique folder under GEMWEB_TEST_SCRATCH (or the system temp folder).
"""
import asyncio
import json
import os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(os.environ.get("GEMWEB_TEST_SCRATCH") or tempfile.gettempdir()) / f"gemweb_speed_{uuid.uuid4().hex[:10]}"
PRIV, OUT = ROOT / "private", ROOT / "out"
PRIV.mkdir(parents=True)
OUT.mkdir()
os.environ["GEMWEB_PRIVATE"] = str(PRIV)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gemweb  # noqa: E402

assert Path(gemweb.PRIVATE) == PRIV, "the speed test must never touch the real private folder"
gemweb.log = lambda msg: None

SCALE = 0.1
T_GEN = (0.14 + 34.27 + 0.20) * SCALE      # sync RPC + stream + usage RPC, all inside generate_content
T_RPC = 0.42 * SCALE                       # c8o8Fe
T_HOPS = (0.15 * SCALE, 0.11 * SCALE, 0.11 * SCALE)
T_DELETE = 1.35 * SCALE
T_DL = 0.37 * SCALE                        # one =d-I GET of the original (about the three hops' time)
SEQUENTIAL = T_GEN + T_RPC + sum(T_HOPS) + T_DELETE   # one native job, today's order of phases

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def median_time(fn, n=15):
    xs = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        xs.append(time.perf_counter() - t)
    return statistics.median(xs)


def jpeg(n, w=2720, h=1530):
    head = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffc0001108") + h.to_bytes(2, "big") \
        + w.to_bytes(2, "big") + b"\x03" + b"\0" * 9
    return head + os.urandom(max(0, n - len(head)))


SMALL, BIG = jpeg(2000), jpeg(7_000_000)


# ---------------------------------------------------------------- A. pure overhead
class Resp:
    def __init__(s, code, body):
        s.status_code, s.content = code, body


class Img:
    def __init__(s):
        s.url = "https://lh3.googleusercontent.com/gg/x=s1024-rj"


class Out:
    def __init__(s, imgs, cid="c_t"):
        s.images, s.text, s.metadata = imgs, "", [cid]


class InstantClient:
    def __init__(s, body):
        s._running, s.body, s.deleted = True, body, []
        s._live_client = s

    async def get(s, url, headers=None):
        return Resp(200, s.body)

    async def init(s, **kw):
        pass

    async def close(s):
        pass

    async def delete_chat(s, cid):
        s.deleted.append(cid)

    async def generate_content(s, prompt, **kw):
        return Out([Img()])


async def queue_overhead(n, body):
    c = InstantClient(body)
    t = time.perf_counter()
    saved, failed, _ = await gemweb.run_queue(c, ["a bowl of fruit on a table"] * n, 4, OUT / f"a{n}_{len(body)}",
                                              None, True, Img, echo=False)
    dt = time.perf_counter() - t
    assert len(saved) == n and not failed and not c.deleted  # temporary chats: nothing to delete
    return dt


dt = asyncio.run(queue_overhead(100, SMALL))
check("queue overhead per job under 50 ms (100 instant jobs)", dt / 100 < 0.05, f"{dt / 100 * 1000:.2f} ms/job")
dt = asyncio.run(queue_overhead(8, BIG))
check("queue overhead per job under 150 ms with 7 MB images", dt / 8 < 0.15, f"{dt / 8 * 1000:.2f} ms/job")

t_store = median_time(lambda: gemweb.store(OUT, "s", BIG))
check("store() of 7 MB under 0.5 s", t_store < 0.5, f"{t_store * 1000:.1f} ms")
t_dims = median_time(lambda: gemweb.image_dims(BIG), 200)
check("image_dims() on a 7 MB JPEG under 5 ms", t_dims < 0.005 and gemweb.image_dims(BIG) == (2720, 1530),
      f"{t_dims * 1e6:.1f} us")
t_log = median_time(lambda: gemweb.run_log({"prompt": "x" * 120, "job": 1, "ok": True}), 100)
check("run_log() under 20 ms", t_log < 0.02, f"{t_log * 1000:.2f} ms")
a = ("A bowl of fresh fruit on a wooden table, soft daylight. " * 80)[:4000]
t_sim = median_time(lambda: gemweb.similarity(a, a[:2000] + " changed " + a[2000:]), 5)
check("similarity() on 4000-char prompts under 0.2 s", t_sim < 0.2, f"{t_sim * 1000:.1f} ms")


async def slot_cost(n=100):
    t = time.perf_counter()
    for _ in range(n):
        async with gemweb.account_slot():
            pass
    return (time.perf_counter() - t) / n
t_slot = asyncio.run(slot_cost())
check("account slot enter+exit under 20 ms when free", t_slot < 0.02, f"{t_slot * 1000:.2f} ms")


async def loop_stall():
    worst, stop = 0.0, False

    async def ticker():
        nonlocal worst
        last = time.perf_counter()
        while not stop:
            await asyncio.sleep(0.001)
            now = time.perf_counter()
            worst, last = max(worst, now - last), now
    tk = asyncio.create_task(ticker())
    await gemweb.run_queue(InstantClient(BIG), ["x"] * 4, 4, OUT / "stall", None, True, Img, echo=False)
    stop = True
    await tk
    return worst
stall = asyncio.run(loop_stall())
check("saving 7 MB images never stalls the event loop for 0.5 s", stall < 0.5, f"{stall * 1000:.1f} ms")


# ---------------------------------------------------------------- B. scaled timing model of native jobs
ORIG = jpeg(200_000)


class RawImg:
    def __init__(s, k):
        s.url = "https://lh3.googleusercontent.com/gg/x=s1024-rj"
        s.cid, s.rid, s.rcid = f"c_{k}", f"r_{k}", f"rc_{k}"
        s.raw = [[None, None, None, [None, 1, "f.jpg", s.url, None, "$TOKEN", None, None, None, None, None,
                                     "image/jpeg", None, None, None, [2720, 1530, len(ORIG)]]],
                 ["http://googleusercontent.com/image_generation_content/0_1"], None, [24], None, None, None,
                 None, "im_1"]


class RpcResp:
    def __init__(s, t):
        s.text = t


class ModelClient:
    """One connection: phases take 1/10 of the times measured live."""
    counter = 0

    def __init__(s):
        s._running, s._live_client = True, s
        s.active = s.peak = 0
        s.deleted, s.generated, s.rpcs = [], [], 0

    async def init(s, **kw):
        s._running = True

    async def close(s):
        s._running = False

    async def generate_content(s, prompt, **kw):
        s.active += 1
        s.peak = max(s.peak, s.active)
        try:
            await asyncio.sleep(T_GEN)
        finally:
            s.active -= 1
        ModelClient.counter += 1
        k = ModelClient.counter
        s.generated.append(f"c_{k}")
        return Out([RawImg(k)], cid=f"c_{k}")

    async def _batch_execute(s, reqs):
        s.rpcs += 1
        await asyncio.sleep(T_RPC)
        body = json.dumps([["wrb.fr", "c8o8Fe", json.dumps(["https://lh3.googleusercontent.com/gg/ORIG"])]])
        return RpcResp(")]}'\n\n" + str(len(body) + 2) + "\n" + body + "\n")  # length counts both newlines

    async def get(s, url, headers=None):
        if url.endswith("/gg/x" + gemweb.ORIGINAL_SUFFIX):  # the image's own link: the original in one GET
            await asyncio.sleep(T_DL)
            return Resp(200, ORIG)
        if "d-I" in url:
            await asyncio.sleep(T_HOPS[0])
            return Resp(200, b"https://lh3.google.com/rd-gg/abc?alr=yes")
        if "lh3.google.com/rd-gg" in url:
            await asyncio.sleep(T_HOPS[1])
            return Resp(200, b"https://lh3.googleusercontent.com/rd-gg/abc?alr=yes")
        await asyncio.sleep(T_HOPS[2])
        return Resp(200, ORIG)

    async def delete_chat(s, cid):
        await asyncio.sleep(T_DELETE)
        s.deleted.append(cid)


async def model_run(n_jobs, n_clients):
    pool = gemweb.Pool(n_clients)
    pool.clients = [ModelClient() for _ in range(n_clients)]
    pool.free = asyncio.Queue()
    for c in pool.clients:
        pool.free.put_nowait(c)
    t = time.perf_counter()
    saved, failed, notes = await gemweb.run_queue(pool, [f"model job {i}" for i in range(n_jobs)], 4,
                                                  OUT / f"model{n_jobs}", None, True, RawImg, echo=False)
    return time.perf_counter() - t, saved, failed, notes, pool.clients


wall1, saved, failed, notes, clients = asyncio.run(model_run(1, 1))
extra1 = wall1 - T_GEN
check("1 native job: no slower than today's sequential flow", wall1 <= SEQUENTIAL * 1.08 + 0.1,
      f"{wall1:.2f} s scaled; beyond generation {extra1:.2f} s = {extra1 / SCALE:.1f} s real-equivalent "
      f"(sequential model {(SEQUENTIAL - T_GEN) / SCALE:.1f} s)")
check("1 native job: original saved in one GET (=d-I), no RPC, nothing deleted, no notes",
      len(saved) == 1 and not failed and not notes and open(saved[0], "rb").read() == ORIG
      and clients[0].deleted == [] and clients[0].rpcs == 0)

wall5, saved, failed, notes, clients = asyncio.run(model_run(5, 4))
check("5 native jobs on 4 connections: no slower than two sequential cycles", wall5 <= 2 * SEQUENTIAL * 1.08 + 0.2,
      f"{wall5:.2f} s scaled = {wall5 / SCALE:.0f} s real-equivalent (two cycles {2 * SEQUENTIAL / SCALE:.0f} s)")
check("5 native jobs: all saved, nothing deleted, one job per connection at a time",
      len(saved) == 5 and not failed and all(c.peak <= 1 for c in clients)
      and not any(c.deleted for c in clients) and sum(len(c.generated) for c in clients) == 5)


# ---------------------------------------------------------------- C. pool start model
import gemini_webapi  # noqa: E402

T_INIT = 2.03 * SCALE  # one client.init measured live: page 0.31 s + ten RPCs 1.72 s


class FakeGemini:
    def __init__(s, cookies=None):
        s._running = False
        s.cookies = type("Jar", (), {"jar": []})()

    async def init(s, **kw):
        await asyncio.sleep(T_INIT)
        s._running = True

    async def close(s):
        s._running = False


gemweb.atomic_write(gemweb.COOKIES, json.dumps({"cookies": {"__Secure-1PSID": "FAKE", "__Secure-1PSIDTS": "F"}}))
real_client = gemini_webapi.GeminiClient
gemini_webapi.GeminiClient = FakeGemini


async def pool_start(n):
    t = time.perf_counter()
    p = await gemweb.Pool(n).start()
    dt = time.perf_counter() - t
    made = len(p.clients)
    await p.close()
    return dt, made


try:
    d1, _ = asyncio.run(pool_start(1))
    check("Pool(1).start: one login plus under 0.15 s", d1 <= T_INIT + 0.15, f"{d1:.2f} s with a {T_INIT:.2f} s login")
    d4, _ = asyncio.run(pool_start(4))
    check("Pool(4).start: no slower than the 0.4 s stagger plus one login", d4 <= 1.2 + T_INIT + 0.25,
          f"{d4:.2f} s with a {T_INIT:.2f} s login (pure stagger today: 1.2 s)")
finally:
    gemini_webapi.GeminiClient = real_client

# the patched library: one page load + one batch for the lead, clones for the others, the saved
# session reused by the next run (no request at all)
T_LEAN = (0.31 + 0.14) * SCALE  # page load + ONE setup batch


class FakeStateful(FakeGemini):
    logins = 0

    def __init__(s, cookies=None):
        super().__init__(cookies)
        s.access_token = s.account_address = None
        s.default_setup = "full"

    async def init(s, setup=None, state=None, **kw):
        if state:
            s.access_token = state.get("access_token")
        if (setup or s.default_setup) == "none" and s.access_token:
            s._running = True  # a reused session: no request
            return
        FakeStateful.logins += 1
        await asyncio.sleep(T_LEAN)
        s.access_token, s._running = "tok", True

    def export_state(s):
        return {"access_token": s.access_token, "account_address": None}

    def clone(s):
        twin = FakeStateful()
        twin.access_token, twin.default_setup = s.access_token, "none"
        return twin


gemini_webapi.GeminiClient = FakeStateful
try:
    d4c, n4 = asyncio.run(pool_start(4))
    check("Pool(4).start with clones: one lean login plus under 0.25 s, no stagger",
          d4c <= T_LEAN + 0.25 and n4 == 4 and FakeStateful.logins == 1,
          f"{d4c:.2f} s, {FakeStateful.logins} login(s) with a {T_LEAN:.2f} s login")
    d4r, n4 = asyncio.run(pool_start(4))
    check("the next run reuses the saved session: Pool(4).start under 0.15 s and no login",
          d4r <= 0.15 and n4 == 4 and FakeStateful.logins == 1, f"{d4r:.2f} s, {FakeStateful.logins} login(s)")
finally:
    gemini_webapi.GeminiClient = real_client


# ---------------------------------------------------------------- D. MCP warm path overhead
class FakePool:
    def __init__(s, size=4):
        s.clients = [InstantClient(SMALL) for _ in range(size)]
        s.free, s.started_psid, s.last_used = None, "FAKE", time.monotonic()

    async def start(s, eager=False):
        s.free = asyncio.Queue()
        for c in s.clients:
            s.free.put_nowait(c)
        return s

    acquire = gemweb.Pool.acquire

    async def close(s):
        pass


import gemini_webapi.types.image as gimage  # noqa: E402

real_pool, real_image = gemweb.Pool, gimage.GeneratedImage
gemweb.Pool, gimage.GeneratedImage = FakePool, Img
svc = gemweb.Service()
try:
    times = []
    for _ in range(8):
        t = time.perf_counter()
        res = svc.submit(svc.call({"prompts": ["a bowl of fruit"], "aspect_ratio": "16:9", "size": "1k",
                                   "output": str(OUT / "mcp")})).result(30)
        times.append(time.perf_counter() - t)
        assert not res["isError"], res
    warm = statistics.median(times[1:])
    check("MCP generate_image: under 0.2 s of gemweb overhead per warm call", warm < 0.2, f"{warm * 1000:.1f} ms")
finally:
    svc.shutdown(5)
    gemweb.Pool, gimage.GeneratedImage = real_pool, real_image

print(f"{sum(ok for _, ok in results)}/{len(results)} passed")
sys.exit(0 if all(ok for _, ok in results) else 1)
