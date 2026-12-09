"""The delete list for working chats, the janitor that works it off, and the eager pool start.
Fake clients only: no network, and the private folder is a fresh temp folder."""
import asyncio
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="gemweb_trash_"))
os.environ["GEMWEB_PRIVATE"] = str(ROOT / "private")  # before the import: never the real folder
os.environ.pop("GEMINI_ACCOUNT_INDEX", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gemweb  # noqa: E402
import gemini_webapi as GW  # noqa: E402
import gemini_webapi.types.image as GWI  # noqa: E402
from gemini_webapi.exceptions import AuthError  # noqa: E402

PSID, TS = "__Secure-1PSID", "__Secure-1PSIDTS"
PNG = bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10]) + b"x" * 1000
GIF = b"GIF89a" + b"x" * 1000
OUT = ROOT / "out"

PLAN = {"dead": set(), "init_hold": None, "init_delay": 0, "delete": "ok", "hold": None,
        "init_fail": set(), "get_hang": 0, "gen_delay": {}, "gen_hold": None}
EVENTS = []        # ("init", n) when connection n starts its sign-in, ("generated", n) when a generation ends
MADE = []          # every fake connection, in the order it was built
DELETES = []       # (connection number, chat id) for every delete_chat call, finished or not
DONE = []          # chat ids whose delete went through
STATE = {"now": 0, "peak": 0, "cid": 0}
REFRESH = []       # the client lists handed to refresh_session
LISTED = set()     # every chat id that was ever put on the delete list
GETS = []          # per image GET: was the chat already on the delete list?
CIDS = []          # the chat ids the fake generations handed out
CHECKS = []


def check(name, good, detail=""):
    CHECKS.append(bool(good))
    print(("PASS " if good else "FAIL ") + name + (f" ({detail})" if detail and not good else ""), flush=True)


class Ck:
    def __init__(s, n, v):
        s.name, s.value = n, v


class Jar:
    def __init__(s, items):
        s.jar = items


class St:
    def __init__(s, n):
        s.name = n


class Img:
    url = "https://lh3.googleusercontent.com/gg/pic=s1024-rj"


class Out:
    def __init__(s, cid, images=None, text=""):
        s.images, s.text, s.metadata = [Img()] if images is None else images, text, [cid]


class Resp:
    def __init__(s, body):
        s.status_code, s.content = 200, body


class Live:
    def __init__(s, owner):
        s.owner = owner

    async def get(s, url, headers=None):
        await asyncio.sleep(0.01)
        if PLAN["get_hang"]:  # this many downloads never answer
            PLAN["get_hang"] -= 1
            await asyncio.sleep(3600)
        GETS.append(gemweb.trash_path(s.owner.last_cid).exists())
        return Resp(GIF if "anim" in url else PNG)


class FakeGC:
    """Stands in for the library's GeminiClient: the pool and the janitor both build these."""

    def __init__(s, cookies=None):
        s.idx = len(MADE)
        MADE.append(s)
        s.given = cookies
        s.account_status = St("UNAUTHENTICATED" if s.idx in PLAN["dead"] else "AVAILABLE")
        s.cookies = Jar([Ck(PSID, "A"), Ck(f"X-CONN{s.idx}", "1")])
        s._running, s.closed, s.inits, s.last_cid, s.sent = False, 0, 0, None, []
        s.init_tries = 0
        s._live_client = Live(s)

    async def init(s, timeout=None, auto_refresh=True, **kw):
        assert auto_refresh is False, "auto_refresh must stay off"
        s.init_tries += 1
        EVENTS.append(("init", s.idx))
        if s.idx in PLAN["init_fail"]:
            raise ConnectionResetError("no route")
        if s.idx and PLAN["init_hold"] is not None:
            await PLAN["init_hold"].wait()
        if PLAN["init_delay"] and s.idx:
            await asyncio.sleep(PLAN["init_delay"])
        s._running = True
        s.inits += 1

    async def close(s):
        s.closed += 1
        s._running = False

    async def generate_content(s, prompt, files=None, model=None, temporary=False, **kw):
        EVENTS.append(("sent", s.idx))
        s.sent.append((prompt, temporary))
        await asyncio.sleep(PLAN["gen_delay"].get(prompt, 0.02))
        if PLAN["gen_hold"] is not None:
            await PLAN["gen_hold"].wait()
        STATE["cid"] += 1
        s.last_cid = f"c_{STATE['cid']}"
        CIDS.append(s.last_cid)
        EVENTS.append(("generated", s.idx))
        return Out(s.last_cid)

    async def delete_chat(s, cid):
        DELETES.append((s.idx, cid))
        STATE["now"] += 1
        STATE["peak"] = max(STATE["peak"], STATE["now"])
        try:
            await asyncio.sleep(0.02)
            if PLAN["delete"] == "hold":
                await PLAN["hold"].wait()
            if PLAN["delete"] == "fail":
                raise ConnectionResetError("delete failed")
            DONE.append(cid)
        finally:
            STATE["now"] -= 1


async def fake_refresh(clients, base_psid, force=False):
    REFRESH.append(list(clients))
    return False


REAL_ADD = gemweb.trash_add


def spy_add(cid, who=None):
    LISTED.add(cid)
    REAL_ADD(cid, who)


def reset(**plan):
    PLAN.update(dead=set(), init_hold=None, init_delay=0, delete="ok", hold=None, init_fail=set(), get_hang=0,
                gen_delay={}, gen_hold=None)
    PLAN.update(plan)
    for box in (MADE, DELETES, DONE, REFRESH, GETS, CIDS, EVENTS):
        del box[:]
    STATE.update(now=0, peak=0)
    shutil.rmtree(gemweb.TRASH_DIR, ignore_errors=True)
    gemweb.COOKIES.parent.mkdir(parents=True, exist_ok=True)
    gemweb.COOKIES.write_text(json.dumps({"cookies": {PSID: "A", TS: "t"}}), encoding="utf-8")


WHO = gemweb.session_who("A")  # the sign-in every fake connection of this file works under


def seed(cid, age=0, account=None, tries=0, who=WHO, last=0):
    """Put a chat on the delete list as an earlier run would have left it."""
    spy_add(cid, who)
    path = gemweb.trash_path(cid)
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry.update(at=time.time() - age, tries=tries, last=last)
    if account is not None:
        entry["account"] = account
    path.write_text(json.dumps(entry), encoding="utf-8")


def listed():
    return sorted(e["cid"] for e in gemweb.trash_list())


def tries(cid):
    return json.loads(gemweb.trash_path(cid).read_text(encoding="utf-8"))["tries"]


def files():
    return sorted(p.name for p in gemweb.TRASH_DIR.glob("*")) if gemweb.TRASH_DIR.exists() else []


# The fake images here carry no entry for the original, so every native still gets the "no entry"
# note (test_properties B05 checks that note). The checks below are about deletes: leave it out.
REAL_QUEUE = gemweb.run_queue


async def queue_without_entry_notes(*a, **k):
    saved, failed, notes = await REAL_QUEUE(*a, **k)
    return saved, failed, [n for n in notes if "carried no entry to ask for it" not in n]


gemweb.run_queue = queue_without_entry_notes


async def rq(pool, jobs, parallel=1, temporary=True, **kw):
    return await gemweb.run_queue(pool, jobs, parallel, OUT, None, temporary, Img, echo=False, **kw)


async def main():
    # ---- the helpers themselves
    reset()
    odd = ["plain", "a/b", "a_b", "..", "x" * 500, "c:\\nul", "", None, 5, "\ud800"]
    raised = []
    for cid in odd:
        for fn in (gemweb.trash_add, gemweb.trash_bump, gemweb.trash_done, gemweb.trash_bump, gemweb.trash_done):
            try:
                fn(cid)
            except Exception as e:
                raised.append((fn.__name__, cid, type(e).__name__))
    check("trash helpers never raise, whatever the chat id", not raised, str(raised[:2]))
    names = {gemweb.trash_path(c) for c in ("a/b", "a_b", "a?b", "A_b")}
    inside = all(gemweb.trash_path(c).parent == gemweb.TRASH_DIR for c in odd)
    check("every chat id gets its own file, directly inside the delete list folder", len(names) == 4 and inside)
    check("TRASH_DIR is PRIVATE/working_chats", gemweb.TRASH_DIR == gemweb.PRIVATE / "working_chats")
    reset()
    seed("mine")
    seed("theirs", account="7")
    gemweb.TRASH_DIR.joinpath("chat-junk.json").write_text("{not json", encoding="utf-8")
    gemweb.TRASH_DIR.joinpath("chat-list.json").write_text("[1, 2]", encoding="utf-8")
    gemweb.TRASH_DIR.joinpath("notes.txt").write_text("hello", encoding="utf-8")
    got = gemweb.trash_list()
    entry = json.loads(gemweb.trash_path("mine").read_text(encoding="utf-8"))
    check("a marker is one JSON file with cid, account (as text), who (the sign-in), at, tries and last",
          set(entry) == {"cid", "account", "who", "at", "tries", "last"} and entry["cid"] == "mine"
          and entry["account"] == "0" and entry["who"] == WHO and len(WHO) == 8 and entry["tries"] == 0
          and entry["last"] == 0 and abs(entry["at"] - time.time()) < 5)
    check("trash_list gives the current account's chats only and skips junk",
          [e["cid"] for e in got] == ["mine"], str(got))
    gemweb.trash_bump("mine")
    gemweb.trash_bump("mine")
    bumped = json.loads(gemweb.trash_path("mine").read_text(encoding="utf-8"))
    check("trash_bump counts the failed tries and notes when the last one was",
          tries("mine") == 2 and abs(bumped["last"] - time.time()) < 5 and bumped["who"] == WHO, str(bumped))
    gemweb.trash_done("mine")
    check("trash_done removes the marker", not gemweb.trash_path("mine").exists())

    # ---- the janitor: deletes on a connection of its own
    reset()
    pool = await gemweb.Pool(1).start()
    check("Pool.start creates the janitor; it opens no connection until there is a chat to delete",
          isinstance(pool.janitor, gemweb.Janitor) and pool.janitor.client is None and len(MADE) == 1)
    saved, failed, notes = await rq(pool, ["a", "b"])
    left = await pool.janitor.drain(10)
    made = list(CIDS)
    check("the chat is on the delete list before the download step", len(GETS) == 2 and all(GETS), str(GETS))
    check("the marker is removed after a successful delete",
          left == [] and listed() == [] and files() == [] and len(saved) == 2 and not failed and not notes,
          str((left, files(), notes)))
    check("exactly the chats this run made were deleted, each once",
          sorted(c for _, c in DELETES) == sorted(DONE) == sorted(made) and len(made) == 2, str(DELETES))
    jan = pool.janitor.client
    check("deletes run on the janitor's own connection, never on a job's",
          jan is not None and jan not in pool.clients and {i for i, _ in DELETES} == {jan.idx}
          and jan.given == {PSID: "A", TS: "t", "X-CONN0": "1"}, str(getattr(jan, "given", None)))
    check("the janitor's connection takes part in the session refresh",
          pool.all_clients() == pool.clients + [jan])
    clients = list(pool.clients)
    await pool.close()
    stored = json.loads(gemweb.COOKIES.read_text(encoding="utf-8"))["cookies"]
    check("Pool.close closes the pool's connections and the janitor's, once each",
          all(c.closed == 1 for c in clients + [jan]) and pool.janitor.client is None)
    check("the janitor's cookie jar is never saved (a pool connection's is)",
          f"X-CONN{jan.idx}" not in stored and "X-CONN0" in stored, str(sorted(stored)))

    # ---- a failed delete: the marker stays and counts the try
    reset(delete="fail")
    pool = await gemweb.Pool(1).start()
    saved, failed, notes = await rq(pool, ["a"])
    left = await pool.janitor.drain(10)
    cid = MADE[0].last_cid
    check("a failed delete keeps the marker and bumps its tries; the job itself is saved",
          left == [cid] and listed() == [cid] and tries(cid) == 1 and len(saved) == 1 and not failed,
          str((left, files())))
    await pool.close()
    reset(delete="fail")
    with patched(GWI, "GeneratedImage", Img):
        saved, failed, notes = await gemweb.generate_jobs(["a", "b"], OUT, parallel=1, echo=False)
    want = "2 working chat(s) could not be removed yet; gemweb retries on its next run"
    check("generate_jobs waits for its deletes and says how many are left", notes == [want] and len(saved) == 2,
          str(notes))
    reset()
    with patched(GWI, "GeneratedImage", Img):
        saved, failed, notes = await gemweb.generate_jobs(["a", "b"], OUT, parallel=2, echo=False)
    check("generate_jobs with working deletes leaves nothing behind and adds no note",
          notes == [] and files() == [] and len(DONE) == 2 and all(c.closed == 1 for c in MADE), str(notes))

    # ---- a job never waits for its delete
    reset(delete="hold", hold=asyncio.Event())
    pool = await gemweb.Pool(1).start()
    saved, failed, notes = await rq(pool, ["a", "b", "c"])
    await asyncio.sleep(0.1)
    cids = listed()
    check("a job's connection is free again before its delete finishes",
          len(saved) == 3 and pool.free.qsize() == 1 and not DONE and len(cids) == 3, str((len(saved), DONE)))
    check("one delete runs at a time (a failed request closes the connection under any other)",
          STATE["peak"] == 1 and len(DELETES) == 1, str(STATE))
    before = dict(pool.janitor.tasks)
    for c in cids:
        pool.janitor.schedule(c)
    pool.janitor.sweep()
    check("a chat is never scheduled twice at the same time",
          pool.janitor.tasks == before and len(before) == 3)
    left = await pool.janitor.drain(0.3)
    check("drain returns the chats still not deleted", left == cids, str(left))
    PLAN["hold"].set()
    left = await pool.janitor.drain(10)
    check("once the deletes get through, drain returns nothing and the list is empty",
          left == [] and files() == [] and sorted(DONE) == cids and STATE["peak"] == 1
          and sorted(c for _, c in DELETES) == cids, str((left, DELETES)))
    await pool.close()

    # ---- a run that was killed between the generation and the delete
    reset(delete="hold", hold=asyncio.Event())
    pool = await gemweb.Pool(1).start()
    await rq(pool, ["a"])
    await asyncio.sleep(0.1)
    cid = MADE[0].last_cid
    for t in list(pool.janitor.tasks.values()):  # the process dies here: nothing gets to finish
        t.cancel()
    await asyncio.sleep(0.05)
    check("a killed run leaves the chat on the delete list", listed() == [cid] and not DONE and tries(cid) == 0)
    reset_keep = gemweb.trash_path(cid).read_text(encoding="utf-8")
    reset()
    gemweb.TRASH_DIR.mkdir(parents=True, exist_ok=True)
    gemweb.trash_path(cid).write_text(reset_keep, encoding="utf-8")
    pool = await gemweb.Pool(1).start()
    await pool.janitor.drain(10)
    check("the next pool leaves a chat younger than TRASH_SWEEP_AGE alone (a job may still use it)",
          not DELETES and listed() == [cid])
    await pool.close()
    seed(cid, age=gemweb.TRASH_SWEEP_AGE + 100)
    pool = await gemweb.Pool(1).start()
    started = len(pool.janitor.tasks)
    left = await pool.janitor.drain(10)
    check("the next pool deletes it once it is old enough, without start() waiting for that",
          started == 1 and left == [] and DONE == [cid] and files() == [], str((started, left, DONE)))
    await pool.close()

    # ---- what a sweep takes and what it leaves
    reset()
    old = gemweb.TRASH_SWEEP_AGE + 100
    seed("old1", age=old)
    seed("old2", age=old, tries=gemweb.TRASH_MAX_TRIES - 1)
    seed("young", age=5)
    seed("other", age=old, account="7")
    seed("stuck", age=old, tries=gemweb.TRASH_MAX_TRIES, last=time.time() - 3600)
    gemweb.TRASH_DIR.joinpath("chat-junk.json").write_text("{not json", encoding="utf-8")
    moved = {"cid": "elsewhere", "account": "0", "at": time.time() - old, "tries": 0}
    gemweb.TRASH_DIR.joinpath("chat-renamed.json").write_text(json.dumps(moved), encoding="utf-8")
    kept = ["chat-junk.json", "chat-other.json", "chat-renamed.json", "chat-stuck.json", "chat-young.json"]
    pool = await gemweb.Pool(2).start()
    left = await pool.janitor.drain(10)
    check("sweep deletes the old chats of this account", sorted(DONE) == ["old1", "old2"] and left == [], str(DONE))
    check("sweep ignores young markers, other accounts, markers tried within the last day and files it did not write",
          sorted(c for _, c in DELETES) == ["old1", "old2"] and files() == kept, str(files()))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        await gemweb.doctor([])
    line = [x for x in out.getvalue().splitlines() if "working chats" in x]
    check("doctor adds one line: chats waiting, and how many are stuck",
          line == [f"  [..] working chats waiting to be deleted: 2 (1 stuck after {gemweb.TRASH_MAX_TRIES} "
                   "failed tries)"], str(line))
    await pool.close()

    # ---- runs that make no working chat never touch the list
    reset()
    pool = await gemweb.Pool(1).start()
    await rq(pool, ["keep"], temporary=False)
    await rq(pool, ["one k"], size="1k")
    await rq(pool, ["two k"], size="2k")

    async def gif_links(client, cid, wait=None):
        return ["https://lh3.googleusercontent.com/gg/anim"]
    with patched(gemweb, "fetch_gifs", gif_links):
        gif_saved, _, _ = await rq(pool, ["a gif"], image_tool={"aspect": None, "format": "gif"})
    await pool.janitor.drain(5)
    check("--keep-chat, 1k, 2k and GIF runs create no marker and delete nothing",
          files() == [] and not DELETES and len(gif_saved) == 1 and len(MADE) == 1, str((files(), DELETES)))
    await pool.close()

    # ---- without a janitor (a bare client): the old inline delete, now with the list around it
    reset()
    c = FakeGC()
    saved, failed, notes = await rq(c, ["a", "b"])
    check("inline path: the job's own client deletes its chats and the markers are gone",
          [i for i, _ in DELETES] == [c.idx, c.idx] and len(DONE) == 2 and files() == [] and not notes
          and all(GETS) and len(MADE) == 1, str((DELETES, files(), notes)))
    reset(delete="fail")
    c = FakeGC()
    saved, failed, notes = await rq(c, ["a"])
    check("inline path: a failed delete is a note, and the chat stays on the list for a later run",
          notes == [f"job 1/1: could not remove the working chat {c.last_cid} (ConnectionResetError)"]
          and listed() == [c.last_cid] and tries(c.last_cid) == 1 and len(saved) == 1, str(notes))

    # ---- nothing outside the list is ever deleted (over every scenario above)
    every = {cid for _, cid in ALL_DELETES} | {cid for _, cid in DELETES}
    check("no chat was ever deleted that was not on the delete list first",
          every and every <= LISTED, str(sorted(every - LISTED)))

    # ---- eager start
    reset(init_hold=asyncio.Event())
    t0 = time.monotonic()
    pool = await gemweb.Pool(4).start(eager=True)
    check("eager start returns as soon as the first connection is ready",
          [c.idx for c in pool.clients] == [0] and pool.free.qsize() == 1 and not pool.starting.done()
          and not REFRESH and pool.janitor is not None and time.monotonic() - t0 < 1.0,
          str(([c.idx for c in pool.clients], time.monotonic() - t0)))
    PLAN["init_hold"].set()
    await pool.starting
    check("eager start still ends with every live connection in the pool, in slot order, one refresh",
          [c.idx for c in pool.clients] == [0, 1, 2, 3] and pool.free.qsize() == 4
          and REFRESH == [pool.clients], str(([c.idx for c in pool.clients], len(REFRESH))))
    await pool.close()
    check("closing it closes every connection once", [c.closed for c in MADE] == [1, 1, 1, 1])

    reset(dead={2})
    pool = await gemweb.Pool(4).start(eager=True)
    await pool.starting
    check("eager start: a signed-out connection is closed and never joins the pool",
          [c.idx for c in pool.clients] == [0, 1, 3] and pool.free.qsize() == 3 and MADE[2].closed == 1
          and len(REFRESH) == 1)
    await pool.close()

    reset(dead={0, 1, 2})
    err = None
    try:
        await gemweb.Pool(3).start(eager=True)
    except Exception as e:
        err = e
    check("eager start with every connection signed out raises AuthError and closes them all",
          isinstance(err, AuthError) and str(err) == "session signed out" and [c.closed for c in MADE] == [1, 1, 1]
          and not REFRESH, repr(err))
    reset(dead={0, 1, 2})
    plain = None
    try:
        await gemweb.Pool(3).start()
    except Exception as e:
        plain = e
    check("the default start raises exactly the same", type(plain) is type(err) and str(plain) == str(err))

    reset(init_delay=0.3)
    pool = await gemweb.Pool(3).start()
    check("the default start still returns only when every connection is up, refreshed once",
          [c.idx for c in pool.clients] == [0, 1, 2] and pool.free.qsize() == 3 and len(REFRESH) == 1
          and pool.starting is None)
    await pool.close()

    reset(init_hold=asyncio.Event())
    pool = await gemweb.Pool(3).start(eager=True)
    await asyncio.sleep(1.0)  # by now the two others are built and wait in their login
    with patched(gemweb, "START_GRACE", 0.2):
        await pool.close()
    check("closing a pool whose eager start never finishes stops the logins and closes every connection",
          len(MADE) == 3 and [c.closed for c in MADE] == [1, 1, 1] and pool.starting.done(),
          str([c.closed for c in MADE]))

    reset(init_delay=0.5)
    pool = await gemweb.Pool(2).start(eager=True)
    saved, failed, notes = await rq(pool, ["a"])
    await pool.close()
    check("closing a pool shortly after an eager start waits for the logins, so the refresh still runs once",
          len(saved) == 1 and len(REFRESH) == 1 and len(REFRESH[0]) >= 2 and all(c.closed == 1 for c in MADE),
          str((len(REFRESH), [c.closed for c in MADE])))
    await review_checks()


def pending():
    """Tasks still running next to the caller: after a close or a cancel there must be none."""
    return [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]


def stored():
    return json.loads(gemweb.COOKIES.read_text(encoding="utf-8"))


async def review_checks():
    """One check per defect the review of the speed pass found in the janitor, the delete list and Pool."""
    old = gemweb.TRASH_SWEEP_AGE + 100

    # ---- sign-in storms: a failed sign-in is remembered, and only a delete that was sent counts as a try
    reset(dead={1})
    for i in range(10):
        seed(f"s{i}", age=old)
    pool = await gemweb.Pool(1).start()
    left = await pool.janitor.drain(10)
    pool.janitor.sweep()
    await pool.janitor.drain(10)
    check("signed out: 10 waiting chats cost one janitor sign-in, no delete request, and count no failed try",
          len(MADE) == 2 and MADE[1].init_tries == 1 and MADE[1].closed == 1 and not DELETES and len(left) == 10
          and len(listed()) == 10 and all(tries(f"s{i}") == 0 for i in range(10)), str((len(MADE), DELETES, len(left))))
    await pool.close()

    reset(init_fail={1})
    for i in range(6):
        seed(f"n{i}", age=old)
    pool = await gemweb.Pool(1).start()
    await pool.janitor.drain(10)
    for _ in range(8):  # the MCP server sweeps once a minute: eight more rounds with the network down
        pool.janitor.sweep()
        await pool.janitor.drain(10)
    check("network down: 9 sweeps cost one sign-in try, send no delete and count no failed try",
          len(MADE) == 2 and MADE[1].init_tries == 1 and not DELETES and len(listed()) == 6
          and all(tries(f"n{i}") == 0 for i in range(6)), str((len(MADE), [c.init_tries for c in MADE])))
    PLAN["init_fail"] = set()
    pool.janitor.rest_until = 0  # the minute of rest is over and the network is back
    pool.janitor.sweep()
    left = await pool.janitor.drain(10)
    check("once the connection is back those chats are deleted: an outage never writes a chat off",
          left == [] and sorted(DONE) == [f"n{i}" for i in range(6)] and files() == [], str((left, DONE, files())))
    await pool.close()

    reset(delete="fail")
    for i in range(10):
        seed(f"r{i}", age=old)
    pool = await gemweb.Pool(1).start()
    left = await pool.janitor.drain(10)
    counted = sorted(tries(c) for c in listed())
    check("refused deletes: after two in a row the janitor rests, and only those two count a try",
          len(DELETES) == 2 and counted == [0] * 8 + [1, 1] and len(MADE) == 2 and len(left) == 10
          and STATE["peak"] == 1, str((len(DELETES), counted, len(MADE))))
    await pool.close()

    # ---- a refused chat is tried again later and later, never given up on
    reset()
    now = time.time()
    seed("wait1", age=old, tries=1, last=now - 100)      # refused 100 s ago: the next try is 1200 s after that
    seed("due1", age=old, tries=1, last=now - 1300)
    seed("wait5", age=old, tries=5, last=now - 3600)     # after five refusals: 600 * 32 s
    seed("day", age=old, tries=gemweb.TRASH_MAX_TRIES + 20, last=now - 90000)  # far past 8 tries: once a day
    seed("clock", age=old, tries=3, last=now + 5000)     # last try dated in the future: the clock was set back
    pool = await gemweb.Pool(1).start()
    await pool.janitor.drain(10)
    check("a refused chat waits twice as long after each try, a day at most, and is never given up on",
          sorted(DONE) == ["clock", "day", "due1"] and listed() == ["wait1", "wait5"], str((sorted(DONE), listed())))
    await pool.close()

    # ---- a marker belongs to the sign-in that made the chat
    reset()
    seed("ours", age=old)
    seed("theirs", age=old, who=gemweb.session_who("B"))
    seed("unknown", age=old, who=None)
    pool = await gemweb.Pool(1).start()
    await pool.janitor.drain(10)
    check("a chat made under another sign-in, or an unknown one, is never deleted with these cookies and stays listed",
          DONE == ["ours"] and [c for _, c in DELETES] == ["ours"] and listed() == ["theirs", "unknown"],
          str((DELETES, listed())))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        await gemweb.doctor([])
    lines = [x for x in out.getvalue().splitlines() if "working chats" in x]
    check("doctor counts the chats of another sign-in on a line of their own",
          lines == [f"  [..] working chats waiting to be deleted: 0 (0 stuck after {gemweb.TRASH_MAX_TRIES} failed tries)",
                    "  [..] working chats that belong to another sign-in, left alone: 2"], str(lines))
    await pool.close()
    reset(delete="hold", hold=asyncio.Event())
    pool = await gemweb.Pool(1).start()
    await rq(pool, ["a"])
    entry = json.loads(gemweb.trash_path(CIDS[0]).read_text(encoding="utf-8"))
    bare = FakeGC()
    PLAN["delete"] = "fail"
    await rq(bare, ["b"])
    entry2 = json.loads(gemweb.trash_path(bare.last_cid).read_text(encoding="utf-8"))
    check("a run writes its own sign-in into the marker, with a pool and with a bare client",
          entry["who"] == WHO and entry2["who"] == WHO and gemweb.session_who(None) is None
          and gemweb.session_who("B") not in (None, WHO), str((entry, entry2)))
    PLAN["hold"].set()
    await pool.close()

    # ---- two gemweb processes and one marker
    reset()
    seed("gone", age=old)
    gemweb.trash_done("gone")
    gemweb.trash_bump("gone")
    check("trash_bump never puts back a marker that was crossed off", not gemweb.trash_path("gone").exists())
    seed("race", age=old)
    real_loads, box = json.loads, {}

    def loads_then_cross_off(text, *a, **k):  # the other process's cross-off lands in the middle of the bump
        if "t" not in box:
            box["t"] = threading.Thread(target=gemweb.trash_done, args=("race",))
            box["t"].start()
            time.sleep(0.05)
        return real_loads(text, *a, **k)
    with patched(json, "loads", loads_then_cross_off):
        gemweb.trash_bump("race")
    box["t"].join()
    check("a cross-off that lands in the middle of trash_bump still wins: the marker is gone afterwards",
          not gemweb.trash_path("race").exists() and files() == [], str(files()))
    reset()
    seed("busy", age=old)
    other = gemweb.FileLock(gemweb.trash_path("busy").with_suffix(".lock"))
    other.try_acquire()  # another gemweb process is deleting this very chat
    pool = await gemweb.Pool(1).start()
    left = await pool.janitor.drain(10)
    check("a chat another gemweb process is deleting is left to it: no second delete, no failed try, not reported",
          not DELETES and left == [] and tries("busy") == 0 and listed() == ["busy"], str((DELETES, left)))
    other.release()
    pool.janitor.sweep()
    left = await pool.janitor.drain(10)
    check("once that process is done with it the chat is deleted here, and no lock file stays in the folder",
          DONE == ["busy"] and left == [] and files() == [], str((DONE, files())))
    await pool.close()
    reset(delete="hold", hold=asyncio.Event())
    seed("x1", age=old)
    seed("x2", age=old)
    pool = await gemweb.Pool(1).start()
    await asyncio.sleep(0.15)
    gemweb.trash_done("x2")  # deleted and crossed off elsewhere while x1's delete was still running here
    PLAN["hold"].set()
    left = await pool.janitor.drain(10)
    check("a chat crossed off since the sweep read the list is not deleted a second time",
          [c for _, c in DELETES] == ["x1"] and left == [] and files() == [], str((DELETES, left)))
    await pool.close()

    # ---- the janitor signs in next to the first generation
    reset(gen_delay={"a": 0.3})
    pool = await gemweb.Pool(1).start()
    saved, failed, notes = await rq(pool, ["a"])
    await pool.janitor.drain(10)
    check("the janitor signs in while the first job generates, not after it (a one-job run ends a login sooner)",
          len(saved) == 1 and ("init", 1) in EVENTS and EVENTS.index(("init", 1)) < EVENTS.index(("generated", 0))
          and DONE == CIDS, str(EVENTS))
    await pool.close()

    # ---- one bounded wait for hanging deletes, and none after a cancel
    marks = {}

    def stamp(msg):
        if msg.startswith("finished:"):
            marks["finished"] = time.monotonic()
    reset(delete="hold", hold=asyncio.Event())
    with patched(GWI, "GeneratedImage", Img), patched(gemweb, "TRASH_WAIT", 0.5), patched(gemweb, "log", stamp):
        saved, failed, notes = await gemweb.generate_jobs(["a", "b", "c"], OUT, parallel=1, echo=False)
    took = time.monotonic() - marks["finished"]
    check("a run whose deletes hang waits for them once (TRASH_WAIT, not twice), says how many are left, starts no "
          "further delete after the wait, and closes every connection",
          0.4 < took < 0.95 and notes == ["3 working chat(s) could not be removed yet; gemweb retries on its next run"]
          and len(DELETES) == 1 and len(listed()) == 3 and all(c.closed == 1 for c in MADE) and not pending(),
          str((round(took, 2), notes, len(DELETES), [c.closed for c in MADE])))

    reset(delete="hold", hold=asyncio.Event())
    marks.clear()
    with patched(GWI, "GeneratedImage", Img), patched(gemweb, "log", stamp):  # TRASH_WAIT is the real 60 s here
        run = asyncio.ensure_future(gemweb.generate_jobs(["a"], OUT, parallel=1, echo=False))
        while "finished" not in marks:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)  # by now the close waits for the hanging delete
        t0 = time.monotonic()
        run.cancel()  # Ctrl+C: asyncio cancels the main task, then every task that is left
        await asyncio.gather(run, return_exceptions=True)
        rest = pending()
        for t in rest:
            t.cancel()
        await asyncio.gather(*rest, return_exceptions=True)
    check("Ctrl+C while the close waits for a hanging delete ends at once; every connection is closed, the chat stays listed",
          run.cancelled() and time.monotonic() - t0 < 1.0 and len(MADE) == 2 and all(c.closed == 1 for c in MADE)
          and listed() == CIDS and not pending(), str((round(time.monotonic() - t0, 2), [c.closed for c in MADE])))

    reset(gen_hold=asyncio.Event(), delete="hold", hold=asyncio.Event())
    with patched(GWI, "GeneratedImage", Img):
        run = asyncio.ensure_future(gemweb.generate_jobs(["a", "b"], OUT, parallel=2, echo=False))
        while ("sent", 0) not in EVENTS:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        run.cancel()  # Ctrl+C in the middle of a generation
        await asyncio.gather(run, return_exceptions=True)
    check("Ctrl+C in the middle of a run closes the pool at once (no wait for logins or deletes) before it returns",
          run.cancelled() and time.monotonic() - t0 < 1.0 and MADE and all(c.closed == 1 for c in MADE) and not pending(),
          str((round(time.monotonic() - t0, 2), [c.closed for c in MADE], len(pending()))))

    # ---- Pool.close and Pool.start under a cancel
    reset(init_hold=asyncio.Event(), delete="hold", hold=asyncio.Event())
    pool = await gemweb.Pool(3).start(eager=True)  # two of the three logins never answer
    await rq(pool, ["a"])                           # and the working chat's delete never gets through
    await asyncio.sleep(0.9)
    closing = asyncio.ensure_future(pool.close())   # START_GRACE is the real 30 s: it waits for the logins
    await asyncio.sleep(0.3)
    early = "X-CONN0" in stored()["cookies"]
    closing.cancel()
    await asyncio.gather(closing, return_exceptions=True)
    check("Pool.close saves the cookies before it waits for unfinished logins", early, str(sorted(stored()["cookies"])))
    check("a cancelled Pool.close still closes every connection (the pool's, the half-open logins', the janitor's) "
          "and leaves no task behind",
          closing.cancelled() and len(MADE) == 4 and [c.closed for c in MADE] == [1, 1, 1, 1]
          and pool.janitor.client is None and not pending(), str(([c.closed for c in MADE], len(pending()))))

    reset(init_hold=asyncio.Event())
    starting = asyncio.ensure_future(gemweb.Pool(3).start())
    await asyncio.sleep(1.2)  # the first login has answered, the two others never do
    starting.cancel()
    await asyncio.gather(starting, return_exceptions=True)
    check("a cancelled Pool.start closes every connection it opened, the one that had answered too",
          starting.cancelled() and [c.closed for c in MADE] == [1, 1, 1] and not pending(), str([c.closed for c in MADE]))
    reset(init_hold=asyncio.Event())
    starting = asyncio.ensure_future(gemweb.Pool(2).start(eager=True))
    while not (MADE and MADE[0]._running):
        await asyncio.sleep(0)
    starting.cancel()  # in the few loop turns between the first login's answer and start() returning
    await asyncio.gather(starting, return_exceptions=True)
    check("the same when the cancel lands right after the first login answered (eager start)",
          starting.cancelled() and MADE and all(c.closed == 1 for c in MADE) and not pending(),
          str([c.closed for c in MADE]))

    # ---- a pool that lives on (the MCP server): the reply says what is still being removed
    reset(delete="hold", hold=asyncio.Event())
    pool = await gemweb.Pool(1).start()
    with patched(GWI, "GeneratedImage", Img):
        t0 = time.monotonic()
        saved, failed, notes = await gemweb.generate_jobs(["a", "b"], OUT, parallel=1, echo=False, pool=pool)
        took = time.monotonic() - t0
        check("a call on a pool that lives on does not wait for its deletes, and its notes say they are pending",
              len(saved) == 2 and took < 2 and notes == ["2 working chat(s) are still being removed; gemweb "
                                                          "retries in the background"], str((round(took, 2), notes)))
        PLAN["hold"].set()
        await pool.janitor.drain(10)
        saved, failed, notes = await gemweb.generate_jobs(["c"], OUT, parallel=1, echo=False, pool=pool, size="1k")
        check("a call that made no working chat says nothing about deletes", len(saved) == 1 and notes == [], str(notes))
        PLAN["delete"] = "fail"
        saved, failed, notes = await gemweb.generate_jobs(["d"], OUT, parallel=1, echo=False, pool=pool)
        await pool.janitor.drain(10)
        check("a delete that fails on a pool that lives on is reported in the call's notes (not only on stderr)",
              len(saved) == 1 and notes == ["1 working chat(s) are still being removed; gemweb retries in the "
                                            "background"] and listed() == [CIDS[-1]], str(notes))
    await pool.close()

    # ---- cookies at Pool.close
    def start_file():
        gemweb.COOKIES.write_text(json.dumps({"cookies": {PSID: "A", TS: "t", "SIDCC": "old", "NID": "old"}}),
                                  encoding="utf-8")
    reset()
    start_file()
    pool = await gemweb.Pool(2).start()
    a, b = pool.clients
    a.cookies = Jar([Ck(PSID, "A"), Ck(TS, "t-rotated"), Ck("SIDCC", "old")])
    a.gemweb_rotated_at = time.time()  # this connection rotated, and the save right after it was refused
    b.cookies = Jar([Ck(PSID, "A"), Ck(TS, "t"), Ck("SIDCC", "old")])  # the hand-over missed this one
    await pool.close()
    got = stored()
    check("Pool.close saves the PSIDTS of a rotation this process made when the rotation's own save was refused",
          got["cookies"][TS] == "t-rotated" and got.get("rotated_at") == a.gemweb_rotated_at, str(got))
    reset()
    start_file()
    pool = await gemweb.Pool(1).start()
    pool.clients[0].cookies = Jar([Ck(PSID, "A"), Ck(TS, "t-run"), Ck("SIDCC", "old")])
    await pool.close()
    check("without a rotation of its own Pool.close never writes a PSIDTS", stored()["cookies"][TS] == "t", str(stored()))
    reset()
    start_file()
    pool = await gemweb.Pool(1).start()
    c = pool.clients[0]
    c.cookies = Jar([Ck(PSID, "A"), Ck(TS, "t-rotated"), Ck("SIDCC", "old"), Ck("NID", "run")])
    c.gemweb_rotated_at = time.time() - 100
    gemweb.save_cookies_file({PSID: "A", TS: "t9-user", "SIDCC": "new-user", "NID": "new-user"})  # same sign-in, re-copied
    await pool.close()
    got = stored()["cookies"]
    check("a fresh save of the same sign-in made during the run keeps every cookie the run never changed, and its "
          "newer PSIDTS; only what the run itself changed is folded in",
          got == {PSID: "A", TS: "t9-user", "SIDCC": "new-user", "NID": "run"}, str(got))

    # ---- a save timeout and a shared client
    reset(get_hang=1, gen_delay={"slow": 1.0})
    c = FakeGC()
    with patched(gemweb, "SAVE_TIMEOUT", 0.3):
        saved, failed, notes = await rq(c, ["quick", "slow"], parallel=2, size="1k")
    check("a save timeout never closes a client another job is still using (one bare client, two jobs)",
          c.closed == 0 and len(saved) == 1 and [f[2] for f in failed] == ["saving the result timed out"]
          and [p for p, _ in c.sent] == ["quick", "slow"], str((c.closed, failed, c.sent)))
    reset(get_hang=1)
    pool = await gemweb.Pool(1).start()
    with patched(gemweb, "SAVE_TIMEOUT", 0.3):
        saved, failed, notes = await rq(pool, ["quick"], size="1k")
    check("a job that has its connection to itself still closes it after a save timeout (fresh session next time)",
          MADE[0].closed == 1 and len(failed) == 1, str((MADE[0].closed, failed)))
    await pool.close()

    # ---- an output folder that cannot be one
    reset()
    blocker = ROOT / "a_file"
    blocker.write_text("x", encoding="utf-8")
    said = []
    for bad in (blocker, blocker / "below"):
        try:
            await gemweb.generate_jobs(["a"], bad, parallel=1, echo=False)
            said.append("returned")
        except Exception as e:
            said.append(f"{type(e).__name__}: {e}")
    check("an output path that is a file, or lies below one, is refused in plain words before any connection is opened",
          all(s.startswith("ValueError: cannot use the output folder") and "a_file is a file, not a folder" in s
              for s in said) and not MADE and not (ROOT / "a_file" / "below").exists(), str(said))
    try:
        await gemweb.run_queue(FakeGC(), ["a"], 1, blocker, None, True, Img, echo=False)
        direct = "returned"
    except Exception as e:
        direct = f"{type(e).__name__}: {e}"
    check("run_queue itself answers such a folder with a LocalError, not a raw OSError",
          direct.startswith("LocalError: cannot use the output folder"), direct)


@contextlib.contextmanager
def patched(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


ALL_DELETES = []
_reset = reset


def reset(**plan):  # keeps every delete of the whole run for the last check
    ALL_DELETES.extend(DELETES)
    _reset(**plan)


if __name__ == "__main__":
    try:
        with patched(GW, "GeminiClient", FakeGC), patched(gemweb, "refresh_session", fake_refresh), \
                patched(gemweb, "trash_add", spy_add):
            asyncio.run(main())
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    print(f"{sum(CHECKS)}/{len(CHECKS)} passed")
    sys.exit(0 if CHECKS and all(CHECKS) else 1)
