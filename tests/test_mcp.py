"""The MCP server: the 100 job cap, strict arguments, progress notifications, request ids, bad input,
and a clean exit. Drives the real server (gemweb.mcp_serve) as a subprocess with the pool and the
Gemini clients stubbed: no network, and the private folder is a fresh temp folder."""
import asyncio
import json
import os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="gemweb_mcp_"))
os.environ["GEMWEB_PRIVATE"] = str(ROOT / "private")  # before the import: never the real folder
os.environ.pop("GEMINI_ACCOUNT_INDEX", None)
BIN = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, BIN)
import gemweb  # noqa: E402
# These fakes answer every message with one image, so the MCP mechanics below (background jobs,
# check_job, cancel, progress) run one image per message; batching has its own tests
# (test_integration.py).
gemweb.BATCH_DEFAULT = 1

CAP = gemweb.MCP_MAX_JOBS
OUT = ROOT / "out"
CHECKS = []

# The fakes shared by the server subprocess and the in-process checks: an instant "Gemini" whose
# every image is a small 1024x576 JPEG; a prompt holding the word "refuse" gets a text-only reply.
FAKES = r'''
import asyncio, sys, time
MODE = set()
JPG = (bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffc0001108") + (576).to_bytes(2, "big")
       + (1024).to_bytes(2, "big") + b"\x03" + b"\0" * 900)
class Img:
    url = "https://lh3.googleusercontent.com/gg/pic=s1024-rj"
class Out:
    def __init__(s, ok):
        s.images, s.text, s.metadata = ([Img()] if ok else []), ("" if ok else "I can't create that."), ["c_t"]
class Resp:
    status_code, content = 200, JPG
class Live:
    async def get(s, url, headers=None):
        return Resp()
class Client:
    _running = True
    def __init__(s):
        s._live_client = Live()
    async def init(s, **kw):
        pass
    async def close(s):
        pass
    async def delete_chat(s, cid):
        pass
    async def generate_content(s, prompt, **kw):
        print("GENERATE-RAN", file=sys.stderr, flush=True)
        if "slow" in MODE:
            await asyncio.sleep(1.0)
        if "hang" in MODE:
            await asyncio.sleep(3600)
        if "selfcancel" in MODE:
            raise asyncio.CancelledError()
        return Out("refuse" not in prompt)
'''

DRIVER = FAKES + r'''
sys.path.insert(0, sys.argv[2])
import gemweb
gemweb.BATCH_DEFAULT = 1  # one image per message: these fakes answer every message with one image
import gemini_webapi.types.image as image_mod
MODE.update(sys.argv[1].split(","))
class FakePool:
    def __init__(s, size=4):
        s.clients = [Client() for _ in range(4)]
        s.free, s.started_psid, s.last_used, s.janitor = None, "A", time.monotonic(), None
    async def start(s, eager=False):
        print("POOL-START", file=sys.stderr, flush=True)
        if "down" in MODE:
            raise RuntimeError("stub pool: no network in tests")
        s.free = asyncio.Queue()
        for c in s.clients:
            s.free.put_nowait(c)
        return s
    acquire = gemweb.Pool.acquire
    async def close(s):
        pass
gemweb.Pool = FakePool
image_mod.GeneratedImage = Img
if "shortwait" in MODE:
    gemweb.MCP_EXIT_WAIT = 2
sys.exit(gemweb.mcp_serve())
'''


def check(name, good, detail=""):
    CHECKS.append(bool(good))
    print(("PASS " if good else "FAIL ") + name + (f" ({detail})" if detail and not good else ""), flush=True)


def J(obj):
    return json.dumps(obj).encode("ascii") + b"\n"


def ping(mid):
    return J({"jsonrpc": "2.0", "id": mid, "method": "ping"})


def gen(mid, args, token=None):
    params = {"name": "generate_image", "arguments": args}
    if token is not None:
        params["_meta"] = {"progressToken": token}
    return J({"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": params})


def cancel(rid):
    return J({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid}})


def _no_constant(name):
    raise ValueError("non-standard JSON constant " + name)


class Run:
    """One server run: everything it wrote, split into replies and notifications."""

    def __init__(s, stdin, mode="ok", timeout=180):
        t = time.monotonic()
        p = subprocess.run([sys.executable, "-I", "-c", DRIVER, mode, BIN], input=stdin, capture_output=True,
                           timeout=timeout, env=dict(os.environ))
        s.secs, s.rc, s.err = time.monotonic() - t, p.returncode, p.stderr.decode("utf-8", "replace")
        s.lines, s.problems = [], []
        if b"\r" in p.stdout or (p.stdout and not p.stdout.endswith(b"\n")):
            s.problems.append("stdout is not made of LF terminated lines")
        for raw in p.stdout.split(b"\n")[:-1]:
            try:
                obj = json.loads(raw.decode("ascii"), parse_constant=_no_constant)
                assert isinstance(obj, dict) and obj.get("jsonrpc") == "2.0"
                s.lines.append(obj)
            except Exception as e:
                s.problems.append(f"not a strict JSON-RPC line ({type(e).__name__}): {raw[:80]!r}")
        s.replies = [o for o in s.lines if "method" not in o]
        s.notes = [o for o in s.lines if "method" in o]
        s.pool_starts, s.generations = s.err.count("POOL-START"), s.err.count("GENERATE-RAN")

    def reply(s, mid):
        got = [o for o in s.replies if o.get("id") == mid and type(o.get("id")) is type(mid)]
        return got[0] if len(got) == 1 else None

    def text(s, mid):
        r = s.reply(mid) or {}
        return (r.get("result") or {}).get("content", [{}])[0].get("text", "")

    def is_error(s, mid):
        r = s.reply(mid) or {}
        return (r.get("result") or {}).get("isError")

    def progress(s, token):
        return [o["params"] for o in s.notes if o.get("method") == "notifications/progress"
                and o["params"].get("progressToken") == token and type(o["params"].get("progressToken")) is type(token)]

    def clean(s):
        """Exit code 0, pure stdout, and nothing alarming on stderr."""
        return s.rc == 0 and not s.problems and "Task was destroyed" not in s.err and "Traceback" not in s.err


def files_exist(text, n):
    paths = [ln for ln in text.splitlines() if ln.lower().endswith(".jpg")]
    return len(paths) == n and len(set(paths)) == n and all(Path(p).is_file() for p in paths)


# ---------------------------------------------------------------- the checks

def schema_checks():
    tool = gemweb.TOOLS[0]
    props = tool["inputSchema"]["properties"]
    check("the cap is 100 jobs and the server waits 1800 s for running calls after stdin closes",
          CAP == 100 and gemweb.MCP_EXIT_WAIT == 1800, f"{CAP} {gemweb.MCP_EXIT_WAIT}")
    check("schema: prompts maxItems 100, count maximum 100",
          props["prompts"]["maxItems"] == 100 and props["count"]["maximum"] == 100 and props["count"]["minimum"] == 1
          and "100" in props["count"]["description"], str(props["count"]))
    d = tool["description"]
    # the agent text of the batching phase (MCP_AND_CLI.md 1.1): one call per request, word for word, edit_of
    check("tool description: up to 100 images per call, all in ONE call, word for word, edit_of, paths in item order",
          all(x in d for x in ("100 images per call", "ONE call", "word for word", "edit_of",
                               "Paths come back in item order", "Nothing is ever upscaled")), d)
    check("schema: background is an optional switch, and the description says more than 8 jobs answer with a job id "
          "for check_job; check_job takes job_id, wait_seconds (0 to 50) and all; cancel_job needs job_id",
          props["background"]["type"] == "boolean" and "more than 8 answers at once with a job id" in d
          and "check_job" in d
          and gemweb.MCP_BACKGROUND_OVER == 8
          and [t["name"] for t in gemweb.TOOLS] == ["generate_image", "list_resolutions", "check_job", "cancel_job", "check_usage"]
          and gemweb.TOOLS[2]["inputSchema"]["properties"]["wait_seconds"]["maximum"] == 50
          and set(gemweb.TOOLS[2]["inputSchema"]["properties"]) == {"job_id", "wait_seconds", "all"}
          and gemweb.TOOLS[3]["inputSchema"]["required"] == ["job_id"], d)


def big_batch_checks():
    out = str(OUT / "big")
    args = {"size": "1k", "output": out}
    stdin = (J({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
             + J({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
             + gen("c100", {**args, "prompts": [f"picture {i}" for i in range(CAP)], "background": False},
                   token="tok-100")
             + gen("c25x4", {**args, "prompts": [f"scene {i}" for i in range(CAP // 4)], "count": 4,
                             "background": False}, token=77)
             + gen("one", {**args, "prompts": "a single string prompt"})
             + gen("mixed", {**args, "prompts": ["first", "refuse this one", "third"]}, token="tok-mixed")
             + gen("quiet", {**args, "prompts": ["no token here", "nor here"]})
             + ping("p-end"))
    r = Run(stdin)
    check("big batch run: exit 0, stdout holds only strict JSON-RPC lines, no pending task warning",
          r.clean(), f"rc {r.rc} {r.problems[:2]} {r.err[-300:]}")
    check("initialize, tools/list and ping are answered next to the running batches",
          r.reply(1) and r.reply(2) and r.reply("p-end")
          and [t["name"] for t in r.reply(2)["result"]["tools"]]
          == ["generate_image", "list_resolutions", "check_job", "cancel_job", "check_usage"])
    t100 = r.text("c100")
    check("100 jobs (100 prompts) are accepted and all 100 files are saved",
          t100.startswith(f"Saved {CAP} file(s):") and r.is_error("c100") is False and files_exist(t100, CAP), t100[:200])
    t25 = r.text("c25x4")
    check("100 jobs (25 prompts x count 4) are accepted and all 100 files are saved",
          t25.startswith(f"Saved {CAP} file(s):") and r.is_error("c25x4") is False and files_exist(t25, CAP), t25[:200])
    check("one string for prompts is one job, not one job per letter",
          r.text("one").startswith("Saved 1 file(s):") and files_exist(r.text("one"), 1), r.text("one")[:200])
    for token, mid, n in (("tok-100", "c100", CAP), (77, "c25x4", CAP)):
        pr = r.progress(token)
        named = [p.get("message", "").partition("; saved ")[2] for p in pr]
        check(f"progress for token {token!r}: one notification per job, counting 1 to {n}, total {n}, each "
              "naming the file that job just saved (all of them distinct, all on disk, the same set as the reply)",
              [p.get("progress") for p in pr] == list(range(1, n + 1)) and all(p.get("total") == n for p in pr)
              and [p.get("message", "").partition(";")[0] for p in pr] == [f"{i}/{n} done" for i in range(1, n + 1)]
              and len(set(named)) == n and all(Path(x).is_file() for x in named)
              and set(named) == {ln for ln in r.text(mid).splitlines() if ln.lower().endswith(".jpg")},
              f"{len(pr)} notifications, first {pr[:1]}, last {pr[-1:]}")
        last = max((i for i, o in enumerate(r.lines) if o.get("method") and o["params"].get("progressToken") == token),
                   default=-1)
        answer = next((i for i, o in enumerate(r.lines) if "method" not in o and o.get("id") == mid), -1)
        check(f"progress for token {token!r}: every notification comes before the call's reply", -1 < last < answer,
              f"last notification at line {last}, reply at line {answer}")
    pm = r.progress("tok-mixed")
    check("progress counts failed jobs too and says how many failed",
          [p.get("progress") for p in pm] == [1, 2, 3] and all(p.get("total") == 3 for p in pm)
          and pm[-1].get("message", "").partition(";")[0] == "3/3 done, 1 failed"
          and sum("; saved " in p.get("message", "") for p in pm) == 2
          and sum("; job 2 failed: " in p.get("message", "") for p in pm) == 1 and "Saved 2 file(s):" in r.text("mixed")
          and "Job 2 failed" in r.text("mixed"), f"{pm} {r.text('mixed')[:200]}")
    tokens = [o["params"].get("progressToken") for o in r.notes]
    check("no notification without a progress token: only the three tokens that were sent ever appear",
          all(o.get("method") == "notifications/progress" for o in r.notes) and len(r.notes) == 2 * CAP + 3
          and set(map(repr, tokens)) == {repr("tok-100"), repr(77), repr("tok-mixed")}
          and r.text("quiet").startswith("Saved 2 file(s):"), f"{len(r.notes)} notifications, tokens {set(map(repr, tokens))}")
    check("every request got exactly one reply",
          sorted(map(repr, (o.get("id") for o in r.replies)))
          == sorted(map(repr, [1, 2, "c100", "c25x4", "one", "mixed", "quiet", "p-end"])), str([o.get("id") for o in r.replies]))


def reject_checks():
    out = str(OUT / "reject")
    ok = {"prompts": ["a"], "size": "1k", "output": out}
    blocker = ROOT / "a_file"
    blocker.write_text("x", encoding="utf-8")
    cases = [
        ("output is a file", {**ok, "output": str(blocker)}, "cannot use the output folder"),
        ("output below a file", {**ok, "output": str(blocker / "sub")}, "is a file, not a folder"),
        ("101 prompts", {**ok, "prompts": ["x"] * (CAP + 1)}, "at most 100 jobs"),
        ("26 prompts x count 4", {**ok, "prompts": ["x"] * (CAP // 4 + 1), "count": 4}, "at most 100 jobs"),
        ("51 prompts x count 2", {**ok, "prompts": ["x"] * (CAP // 2 + 1), "count": 2}, "at most 100 jobs"),
        ("prompts a number", {**ok, "prompts": 5}, "prompts"),
        ("prompts an object", {**ok, "prompts": {"a cat": 1}}, "prompts"),
        ("prompts with a blank entry", {**ok, "prompts": ["a", "  "]}, "prompts"),
        ("prompts with a number inside", {**ok, "prompts": ["a", 3]}, "prompts"),
        ("prompts a blank string", {**ok, "prompts": "   "}, "prompts"),
        ("prompts missing", {"size": "1k"}, "prompts"),
        ("prompts empty", {**ok, "prompts": []}, "prompt"),
        ("count 0", {**ok, "count": 0}, "count"),
        ("count true", {**ok, "count": True}, "count"),
        ("count 2.5", {**ok, "count": 2.5}, "count"),
        ("count as text", {**ok, "count": "3"}, "count"),
        ("count 101", {**ok, "count": CAP + 1}, "count"),
        ("direct as text", {**ok, "direct": "false"}, "direct"),
        ("direct 0", {**ok, "direct": 0}, "direct"),
        ("verify 1", {**ok, "verify": 1}, "verify"),
        ("verify as text", {**ok, "verify": "yes"}, "verify"),
        ("input_images a string", {**ok, "input_images": "a.png"}, "input_images"),
        ("input_images with a number", {**ok, "input_images": [1]}, "input_images"),
        ("output a number", {**ok, "output": 5}, "output"),
        ("model a list", {**ok, "model": ["m"]}, "model"),
        ("size a number", {**ok, "size": 2}, "size"),
        ("resolution a number", {**ok, "resolution": 1024}, "resolution"),
        ("aspect_ratio a number", {**ok, "aspect_ratio": 169}, "aspect_ratio"),
        ("format a list", {**ok, "format": ["gif"]}, "format"),
        ("format webp", {**ok, "format": "webp"}, "format"),
        ("size 8k", {**ok, "size": "8k"}, "size must be one of"),
        ("size 4k", {**ok, "size": "4k"}, "no 4K"),
        ("size 8k with a resolution", {**ok, "size": "8k", "resolution": "1024x576"}, "size must be one of"),
        ("aspect 2:1", {**ok, "aspect_ratio": "2:1"}, "aspect"),
        ("resolution 3840x2160", {**ok, "resolution": "3840x2160"}, "resolution"),
        ("gif with a size", {**ok, "format": "gif"}, "size"),
        ("missing reference image", {**ok, "input_images": [str(ROOT / "nope.png")]}, "reference image not found"),
        ("arguments a string", "x", "arguments"),
        ("arguments a list", [1], "arguments"),
    ]
    stdin = b"".join(gen(f"r{i}", args) for i, (_, args, _) in enumerate(cases)) + ping("p-end")
    r = Run(stdin)
    wrong = [f"{label}: {r.text(f'r{i}')[:90]!r}" for i, (label, _, word) in enumerate(cases)
             if not (r.is_error(f"r{i}") is True and r.text(f"r{i}").startswith("Error: ") and word in r.text(f"r{i}"))]
    check(f"{len(cases)} invalid calls (101 jobs, wrong types, bad values) each get an error that names the field",
          not wrong, "; ".join(wrong[:4]))
    check("none of them opened a connection or started a generation, and the server went on to answer a ping",
          r.pool_starts == 0 and r.generations == 0 and r.reply("p-end") is not None and r.clean(),
          f"{r.pool_starts} pool starts, {r.generations} generations, rc {r.rc} {r.problems[:2]}")


def id_checks():
    args = {"prompts": ["a"], "size": "1k", "output": str(OUT / "ids")}
    call = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "generate_image", "arguments": args}}
    bad = [json.dumps({**call, "id": mid}).encode() for mid in (1.5, True, False, [1], {"a": 1}, [])]
    bad += [b'{"jsonrpc":"2.0","id":NaN,"method":"tools/call","params":{"name":"generate_image","arguments":{"prompts":["a"]}}}',
            b'{"jsonrpc":"2.0","id":-Infinity,"method":"ping"}', b'{"jsonrpc":"2.0","id":2.5,"method":"tools/list"}',
            b'{"jsonrpc":"2.0","id":true,"method":"ping"}', b'{"jsonrpc":"2.0","id":[7],"method":"nope"}']
    r = Run(b"".join(line + b"\n" for line in bad) + ping("p-end"))
    nulls = [o for o in r.replies if o.get("id") is None]
    check(f"{len(bad)} requests whose id is not a string or an integer each get one -32600 reply with id null",
          len(nulls) == len(bad) and all(o.get("error", {}).get("code") == -32600 for o in nulls)
          and len(r.replies) == len(bad) + 1, f"{len(nulls)} null replies of {len(r.replies)}: {r.replies[:3]}")
    check("a bad id starts no work (no connection, no generation), and the server stays up",
          r.pool_starts == 0 and r.generations == 0 and r.reply("p-end") is not None and r.clean(),
          f"{r.pool_starts} pool starts, {r.generations} generations, rc {r.rc} {r.problems[:2]} {r.err[-200:]}")


def survive_checks():
    bad = [
        ("undecodable bytes", b"\xff\xfe\x80"),
        ("undecodable bytes inside a request", b'{"jsonrpc":"2.0","id":"u\xff","method":"ping"}'),
        ("100000 opening brackets", b"[" * 100000),
        ("40000 nested objects", b'{"a":' * 40000),
        ("cancel with list params", J({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": [1]}).strip()),
        ("cancel with text params", J({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": "x"}).strip()),
        ("cancel with a list as requestId", cancel([1]).strip()),
        ("cancel with an object as requestId", cancel({"a": 1}).strip()),
        ("cancel with true as requestId", cancel(True).strip()),
        ("cancel of an unknown id", cancel("never-used").strip()),
        ("NaN as id", b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}'),
        ("Infinity echoed by initialize", b'{"jsonrpc":"2.0","id":"inf","method":"initialize","params":{"protocolVersion":Infinity}}'),
        ("text params on tools/call", J({"jsonrpc": "2.0", "id": "tp", "method": "tools/call", "params": "x"}).strip()),
        ("a batch of junk", b'[1, null, "x", {"jsonrpc":"2.0","method":"notifications/cancelled","params":7}]'),
        ("plain garbage", b"{nope"),
        ("NUL byte", b"\x00"),
    ]
    stdin = b"".join(line + b"\n" + ping(f"after-{i}") for i, (_, line) in enumerate(bad))
    r = Run(stdin)
    dead = [label for i, (label, _) in enumerate(bad) if r.reply(f"after-{i}") is None]
    check(f"the server answers a ping after each of {len(bad)} bad inputs (bad bytes, deep nesting, malformed cancels)",
          not dead, f"no ping after: {dead}")
    check("that run exits 0 and never writes NaN, Infinity or a broken line to stdout", r.clean(),
          f"rc {r.rc} {r.problems[:3]} {r.err[-300:]}")
    inf = [o for o in r.replies if o.get("id") is None and o.get("error", {}).get("code") == -32603]
    check("a reply that would carry Infinity becomes one -32603 error with id null", len(inf) == 1, str(inf))


def cancel_and_exit_checks():
    args = {"prompts": ["a"], "size": "1k", "output": str(OUT / "cancel")}
    r = Run(gen("c1", args, token="tok-c1") + cancel("c1") + gen("s1", args) + ping("p1"), "slow")
    check("a call the client cancels gets no reply, and no progress line either",
          r.reply("c1") is None and not r.progress("tok-c1") and r.reply("p1") is not None,
          str([o.get("id") for o in r.replies]))
    check("a call still running when stdin closes is finished and answered before the server exits",
          r.text("s1").startswith("Saved 1 file(s):") and r.clean(), f"{r.text('s1')[:120]!r} rc {r.rc} {r.err[-200:]}")
    r = Run(gen("g1", args) + ping("p2"), "selfcancel")
    check("a call that ends cancelled without a cancel from the client is answered with an error",
          r.is_error("g1") is True and "cancelled" in r.text("g1") and r.reply("p2") is not None and r.clean(),
          f"{r.reply('g1')} rc {r.rc} {r.err[-200:]}")
    r = Run(gen("d1", args) + gen("d2", args) + ping("p3"), "down")
    check("with the pool down a valid call is answered 'could not connect' and the server stays up",
          all(r.is_error(m) is True and "could not connect to Gemini" in r.text(m) for m in ("d1", "d2"))
          and r.reply("p3") is not None and r.generations == 0 and r.clean(), f"{r.text('d1')[:120]!r} rc {r.rc}")
    r = Run(gen("h1", args), "hang,shortwait")
    check("the wait for running calls after stdin closes is bounded by MCP_EXIT_WAIT (2 s here), then exit 0",
          r.rc == 0 and r.reply("h1") is None and 1.5 < r.secs < 60 and not r.problems, f"rc {r.rc} after {r.secs:.1f}s")
    r = Run(ping("only"))
    check("an idle server exits 0 at once with no 'Task was destroyed but it is pending' on stderr",
          r.clean() and r.reply("only") is not None and r.secs < 30, f"rc {r.rc} after {r.secs:.1f}s {r.err[-300:]}")


def callback_checks():
    """The progress callback inside the queue, without the server."""
    ns = {}
    exec(FAKES, ns)
    Client, Img = ns["Client"], ns["Img"]
    seen = []

    def boom(done, total, bad):
        seen.append((done, total, bad))
        raise RuntimeError("listener broke")

    saved, failed, _ = asyncio.run(gemweb.run_queue(
        Client(), ["a", "refuse b", "c"], 4, OUT / "cb", None, True, Img, size="1k", echo=False, progress=boom))
    check("a progress listener that raises breaks no job and is still called once per job",
          len(saved) == 2 and len(failed) == 1 and [x[:2] for x in seen] == [(1, 3), (2, 3), (3, 3)] and seen[-1][2] == 1,
          f"saved {len(saved)} failed {len(failed)} calls {seen}")
    seen.clear()
    import gemini_webapi.types.image as image_mod
    real, image_mod.GeneratedImage = image_mod.GeneratedImage, Img
    try:
        saved, failed, _ = asyncio.run(gemweb.generate_jobs(
            ["x", "y"], OUT / "cb2", size="1k", echo=False, pool=gemweb.SharedPool(Client()),
            progress=lambda *a: seen.append(a)))
    finally:
        image_mod.GeneratedImage = real
    check("generate_jobs hands the listener through to the queue",
          len(saved) == 2 and not failed and seen == [(1, 2, 0), (2, 2, 0)], f"{seen}")


def shutdown_checks():
    """What the exit warning is about, checked directly: nothing is left pending on the service loop."""
    svc = gemweb.Service()
    time.sleep(0.2)  # let the reaper start
    started = svc.upkeep is not None and not svc.upkeep.done()
    svc.shutdown(5)
    svc.thread.join(10)
    left = [t for t in asyncio.all_tasks(svc.loop) if not t.done()]
    check("Service.shutdown ends the reaper task before it stops the loop: no task is left pending",
          started and not left and svc.upkeep.cancelled() and not svc.thread.is_alive(), f"started {started}, left {left}")
    for t in left:
        t.cancel()
    if left:
        svc.loop.run_until_complete(asyncio.gather(*left, return_exceptions=True))
    svc.loop.close()


class SlowPool:
    """A pool whose close takes SlowPool.wait seconds, for the checks of how the service drops a pool."""
    made, wait = [], 1.5

    def __init__(s, size=4):
        s.clients, s.janitor, s.started_psid, s.last_used = [], None, "A", time.monotonic()
        s.closing = s.closed = False
        SlowPool.made.append(s)

    async def start(s, eager=False):
        return s

    async def close(s):
        s.closing = True
        try:
            await asyncio.sleep(SlowPool.wait)
        finally:
            s.closed = True


def drop_checks():
    """A pool the service drops is closed in a task of its own: the reply and the next call do not
    wait for it, and shutdown bounds it."""
    async def fake_jobs(jobs, *a, **k):
        return [str(OUT / "x.png")], [], (["queue stopped: test"] if jobs[0] == "stop" else [])
    keep = gemweb.Pool, gemweb.generate_jobs
    gemweb.Pool, gemweb.generate_jobs = SlowPool, fake_jobs
    svc = gemweb.Service()
    try:
        args = {"size": "1k", "output": str(OUT / "drop")}
        t0 = time.monotonic()
        first = svc.submit(svc.call({**args, "prompts": ["stop"]})).result(20)
        took = time.monotonic() - t0
        time.sleep(0.1)
        old = SlowPool.made[0]
        check("a call that ended with 'queue stopped' is answered without waiting for its pool to close",
              took < 0.8 and "queue stopped: test" in first["content"][0]["text"] and old.closing and not old.closed
              and svc.pool is None, f"{took:.2f} s, closing {old.closing}, closed {old.closed}")
        t0 = time.monotonic()
        svc.submit(svc.call({**args, "prompts": ["fine"]})).result(20)
        took = time.monotonic() - t0
        check("the next call connects at once, on a new pool, while the old one is still closing",
              took < 0.8 and len(SlowPool.made) == 2 and svc.pool is SlowPool.made[1] and not old.closed,
              f"{took:.2f} s, {len(SlowPool.made)} pools, old closed {old.closed}")
        time.sleep(2.0)
        check("the old pool's close runs to its end in the background and is forgotten then",
              old.closed and not svc.closing and not SlowPool.made[1].closing, f"closed {old.closed}, {svc.closing}")
        SlowPool.wait = 3600  # from here on a close never ends by itself
        svc.submit(svc.call({**args, "prompts": ["stop"]})).result(20)
        svc.submit(svc.call({**args, "prompts": ["fine"]})).result(20)
        t0 = time.monotonic()
        svc.shutdown(0.5)
        took = time.monotonic() - t0
        svc.thread.join(10)
        left = [t for t in asyncio.all_tasks(svc.loop) if not t.done()]
        check("shutdown gives closes that hang its wait once (0.5 s here), then cuts them short: every pool is "
              "closed, no task is left pending",
              0.4 < took < 3 and len(SlowPool.made) == 3 and all(p.closed for p in SlowPool.made) and not left
              and not svc.thread.is_alive(), f"{took:.2f} s, closed {[p.closed for p in SlowPool.made]}, left {left}")
        for t in left:
            t.cancel()
        if left:
            svc.loop.run_until_complete(asyncio.gather(*left, return_exceptions=True))
        svc.loop.close()
    finally:
        gemweb.Pool, gemweb.generate_jobs = keep


def job_checks():
    """Background jobs: generate_image answers at once with a job id, check_job hands out every
    finished file exactly once while the rest keep generating, cancel_job stops a job."""
    import re
    import threading
    import gemini_webapi.types.image as image_mod
    ns = {}
    exec(FAKES, ns)
    Client, Img, Out = ns["Client"], ns["Img"], ns["Out"]
    gate, ran = threading.Semaphore(0), []  # one release lets one generation finish

    class Gated(Client):
        async def generate_content(s, prompt, **kw):
            while not gate.acquire(blocking=False):
                await asyncio.sleep(0.01)
            ran.append(prompt)
            return Out("refuse" not in prompt)

    class JobPool:
        made = []

        def __init__(s, size=4):
            s.clients = [Gated() for _ in range(4)]
            s.free, s.started_psid, s.last_used, s.janitor, s.closed = None, "A", time.monotonic(), None, False
            JobPool.made.append(s)

        async def start(s, eager=False):
            s.free = asyncio.Queue()
            for c in s.clients:
                s.free.put_nowait(c)
            return s
        acquire = gemweb.Pool.acquire

        async def close(s):
            s.closed = True

    def let(n):
        for _ in range(n):
            gate.release()

    def text(res):
        return res["content"][0]["text"]

    def paths(res):
        return [ln for ln in text(res).splitlines() if ln.lower().endswith(".jpg")]

    keep = gemweb.Pool, image_mod.GeneratedImage
    gemweb.Pool, image_mod.GeneratedImage = JobPool, Img
    svc = gemweb.Service()
    try:
        out = OUT / "jobs"
        args = {"size": "1k", "output": str(out)}
        prompts = [f"picture {i}" for i in range(12)]
        prompts[5] = "refuse this one"
        t0 = time.monotonic()
        first = svc.submit(svc.call({**args, "prompts": prompts})).result(10)
        took = time.monotonic() - t0
        m = re.match(r"Started job ([0-9a-f]{6}): 12 image job\(s\)", text(first))
        jid = m.group(1) if m else ""
        check("a call with more than 8 jobs answers at once with a job id, before any image exists",
              bool(m) and took < 1 and first["isError"] is False and not list(out.glob("*.jpg")) and svc.running() == 1,
              f"{took:.2f} s: {text(first)[:160]}")
        res = svc.submit(svc.check_job({"job_id": jid})).result(10)
        check("check_job on a job that has nothing yet: running, 0 of 12, no path, not an error",
              text(res).startswith(f"Job {jid}: running, 0 of 12 done") and not paths(res) and res["isError"] is False
              and "Still running" in text(res), text(res)[:200])
        let(3)
        got, t0 = [], time.monotonic()
        while len(got) < 3 and time.monotonic() - t0 < 10:
            got += paths(svc.submit(svc.check_job({"job_id": jid, "wait_seconds": 5})).result(10))
        took = time.monotonic() - t0
        check("check_job hands out the first 3 files while the other 9 jobs are still waiting: each is on disk "
              "already, and wait_seconds returns as soon as there is news, not after the full wait",
              len(got) == 3 and len(set(got)) == 3 and all(Path(x).is_file() for x in got) and took < 3
              and svc.running() == 1 and len(ran) == 3, f"{len(got)} paths in {took:.2f} s, ran {len(ran)}")
        t0 = time.monotonic()
        res = svc.submit(svc.check_job({"job_id": jid, "wait_seconds": 0.3})).result(10)
        took = time.monotonic() - t0
        check("a check with nothing new waits its wait_seconds, then repeats no path",
              0.25 < took < 2 and not paths(res) and "3 of 12 done" in text(res), f"{took:.2f} s: {text(res)[:200]}")
        let(9)
        texts, t0 = [], time.monotonic()
        while svc.running() and time.monotonic() - t0 < 20:
            res = svc.submit(svc.check_job({"job_id": jid, "wait_seconds": 5})).result(10)
            got += paths(res)
            texts.append(text(res))
        res = svc.submit(svc.check_job({"job_id": jid})).result(10)
        got += paths(res)
        texts.append(text(res))
        fails = sum(t.count("Job 6 failed:") for t in texts)
        check("until the job ends every saved file is handed out exactly once (11 files) and the refused job "
              "is reported exactly once; the last check says finished, 12 of 12",
              len(got) == 11 and len(set(got)) == 11 and all(Path(x).is_file() for x in got) and fails == 1
              and f"Job {jid}: finished, 12 of 12 done (11 file(s) saved, 1 failed)" in texts[-1]
              and res["isError"] is False, f"{len(got)} paths, {fails} failure lines, last: {texts[-1][:200]}")
        res = svc.submit(svc.check_job({"job_id": jid, "all": True})).result(10)
        listing = svc.submit(svc.check_job({})).result(10)
        check("all=true lists all 11 files again; check_job without an id lists the job",
              sorted(paths(res)) == sorted(got) and text(listing).startswith(f"Job {jid}: finished"), text(listing)[:200])
        bad = []
        for wrong in ({"job_id": "nope00"}, {"job_id": jid, "wait_seconds": 51}, {"job_id": jid, "wait_seconds": True},
                      {"job_id": 5}, {"job_id": jid, "all": "yes"}):
            try:
                svc.submit(svc.check_job(wrong)).result(10)
                bad.append(wrong)
            except ValueError:
                pass
            except Exception as e:
                bad.append((wrong, repr(e)))
        try:
            svc.submit(svc.cancel_job({})).result(10)
            bad.append("cancel_job without an id")
        except ValueError:
            pass
        check("check_job and cancel_job refuse an unknown id, a wait over 50 s and wrongly typed arguments", not bad, str(bad))
        let(12)
        res = svc.submit(svc.call({**args, "prompts": [f"wait {i}" for i in range(12)], "background": False})).result(20)
        small = svc.submit(svc.call({**args, "prompts": ["one in the background"], "background": True})).result(10)
        let(1)
        t0 = time.monotonic()
        while svc.running() and time.monotonic() - t0 < 10:
            time.sleep(0.02)
        check("background=false waits for all 12 files in one reply; background=true turns even one job into a job id",
              text(res).startswith("Saved 12 file(s):") and len(paths(res)) == 12 and text(small).startswith("Started job ")
              and svc.running() == 0, f"{text(res)[:80]} / {text(small)[:80]}")
        # cancel_job
        before = len(ran)
        first = svc.submit(svc.call({**args, "prompts": [f"stop me {i}" for i in range(12)]})).result(10)
        jid2 = re.match(r"Started job ([0-9a-f]{6})", text(first)).group(1)
        let(2)
        got2, t0 = [], time.monotonic()
        while len(got2) < 2 and time.monotonic() - t0 < 10:
            got2 += paths(svc.submit(svc.check_job({"job_id": jid2, "wait_seconds": 5})).result(10))
        res = svc.submit(svc.cancel_job({"job_id": jid2})).result(20)
        let(6)  # nobody may take these
        time.sleep(0.4)
        after = svc.submit(svc.check_job({"job_id": jid2})).result(10)
        check("cancel_job stops a running job: the 2 saved files stay, no further generation finishes, the job "
              "reads stopped, and the one warm pool is still in service with no call on it",
              text(res).startswith(f"Job {jid2}: stopped, 2 of 12 done (2 file(s) saved") and len(ran) == before + 2
              and all(Path(x).is_file() for x in got2) and text(after).startswith(f"Job {jid2}: stopped")
              and svc.running() == 0 and svc.users == 0 and len(JobPool.made) == 1 and svc.pool is JobPool.made[0],
              f"{text(res)[:120]}; ran {len(ran) - before}; pools {len(JobPool.made)}; users {svc.users}")
        while gate.acquire(blocking=False):
            pass
        # a job still running when the server closes
        first = svc.submit(svc.call({**args, "prompts": [f"closing {i}" for i in range(12)]})).result(10)
        jid3 = re.match(r"Started job ([0-9a-f]{6})", text(first)).group(1)
        time.sleep(0.2)
        t0 = time.monotonic()
        svc.shutdown(1)
        took = time.monotonic() - t0
        svc.thread.join(10)
        left = [t for t in asyncio.all_tasks(svc.loop) if not t.done()]
        check("shutdown stops a job that is still running, closes the pool and leaves no task pending",
              took < 8 and svc.jobs[jid3]["state"] == "cancelled" and JobPool.made[0].closed and not left
              and not svc.thread.is_alive(), f"{took:.2f} s, state {svc.jobs[jid3]['state']}, left {left}")
        for t in left:
            t.cancel()
        if left:
            svc.loop.run_until_complete(asyncio.gather(*left, return_exceptions=True))
        svc.loop.close()
    finally:
        gemweb.Pool, image_mod.GeneratedImage = keep
    # the per-job listener of the queue itself
    seen = []
    saved, failed, _ = asyncio.run(gemweb.run_queue(
        Client(), ["a", "refuse b", "c"], 4, OUT / "cb3", None, True, Img, size="1k", echo=False, on_job=seen.append))
    by_job = {i["job"]: i for i in seen}
    check("run_queue's on_job listener gets one report per job: its number, the files it saved (on disk) or its "
          "error, and the running counts",
          sorted(by_job) == [1, 2, 3] and [i["done"] for i in seen] == [1, 2, 3] and all(i["total"] == 3 for i in seen)
          and by_job[2]["files"] == [] and "no image" in (by_job[2]["error"] or "") and seen[-1]["failed"] == 1
          and all(len(by_job[n]["files"]) == 1 and Path(by_job[n]["files"][0]).is_file() and by_job[n]["error"] is None
                  for n in (1, 3)) and sorted(by_job[1]["files"] + by_job[3]["files"]) == sorted(saved), str(seen)[:400])
    # the real server: a big call is a job, and the server finishes it after stdin has closed
    out = OUT / "jobs_server"
    stdin = (J({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
             + gen("bg", {"size": "1k", "output": str(out), "prompts": [f"late {i}" for i in range(12)]}, token="tok-bg")
             + J({"jsonrpc": "2.0", "id": "chk", "method": "tools/call", "params": {"name": "check_job", "arguments": {}}})
             + ping("p-end"))
    r = Run(stdin, mode="slow")
    check("real server: 12 jobs answer with a job id and no progress line, check_job lists the job, and after "
          "stdin closes the server finishes all 12 files before it exits cleanly",
          r.clean() and r.text("bg").startswith("Started job ") and r.is_error("bg") is False and not r.progress("tok-bg")
          and r.text("chk").startswith("Job ") and len(list(out.glob("*.jpg"))) == 12 and r.generations == 12
          and r.secs > 2.5, f"rc {r.rc}, {r.secs:.1f} s, {len(list(out.glob('*.jpg')))} files, {r.text('bg')[:100]} "
                            f"/ {r.text('chk')[:100]} {r.err[-300:]}")


if __name__ == "__main__":
    gemweb.log = lambda msg: None  # the in-process checks only: the server's own stderr is kept
    try:
        schema_checks()
        big_batch_checks()
        reject_checks()
        id_checks()
        survive_checks()
        cancel_and_exit_checks()
        callback_checks()
        shutdown_checks()
        drop_checks()
        job_checks()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    print(f"{sum(CHECKS)}/{len(CHECKS)} passed")
    sys.exit(0 if CHECKS and all(CHECKS) else 1)
