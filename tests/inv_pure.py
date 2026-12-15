"""Invariant checks for gemweb.py: pure functions, resolution math, parsing, MCP and CLI contracts.

Run with the vetted venv python and -I:
    <venv>/Scripts/python.exe -I inv_pure.py

Prints one line per invariant:
    PROVED <id> ... (exhaustive, N cases)      the whole finite domain was enumerated
    HELD <id> ... (property, N cases)          random cases with fixed seeds, none broke it
    COUNTEREXAMPLE <id> ... input=...          a finding about gemweb.py (kept on purpose)
    KNOWN-LIMIT <id> ...                       a documented limit that is kept (not a failure)
    UNVERIFIED <id> ...                        could not be executed here
then indented detail lines, then one SUMMARY line. Exit code 1 when any counterexample exists.

No network and no real private folder: GEMWEB_PRIVATE points at a fresh temp folder that is
removed at the end. Stdlib only, fixed seeds, no pools. Set INV_PURE_SCRATCH to choose where
the temp folder is made (default: the system temp folder).
"""
import asyncio
import base64
import contextlib
import difflib
import hashlib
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
import time
import traceback
import tracemalloc
import zlib
from collections import Counter
from pathlib import Path

GEMWEB_DIR = str(Path(__file__).resolve().parent.parent)  # the gemweb folder this test belongs to
T0 = time.monotonic()
_BASE = os.environ.get("INV_PURE_SCRATCH") or tempfile.gettempdir()
Path(_BASE).mkdir(parents=True, exist_ok=True)
TMP = Path(tempfile.mkdtemp(prefix="inv_pure_", dir=_BASE))
PRIV = TMP / "private"
PRIV.mkdir()
os.environ["GEMWEB_PRIVATE"] = str(PRIV)
BIN = GEMWEB_DIR
sys.path.insert(0, BIN)
import gemweb  # noqa: E402

assert Path(gemweb.PRIVATE) == PRIV and TMP in Path(gemweb.COOKIES).parents, "private folder not isolated"
try:  # the library logs DEBUG lines to stderr through loguru: keep this run quiet
    from loguru import logger as _loguru
    _loguru.remove()
except Exception:
    pass
from gemini_webapi.exceptions import AuthError, TimeoutError as GemTimeout  # noqa: E402

OUT = TMP / "out"
CHILD_ENV = {**os.environ, "GEMWEB_PRIVATE": str(PRIV)}
_REAL_SLEEP = asyncio.sleep
_REAL_RUN = asyncio.run


async def _fast_sleep(t, *a, **k):
    await _REAL_SLEEP(0 if t <= 0 else min(t, 0.001), *a, **k)


asyncio.sleep = _fast_sleep          # gemweb calls asyncio.sleep through the module
gemweb.DL_ATTEMPTS = 2
gemweb.log = lambda msg: None        # stderr chatter off

STATUS = {}


def say(text=""):
    sys.stdout.write(text.encode("ascii", "backslashreplace").decode("ascii") + "\n")
    sys.stdout.flush()


def short(x, n=150):
    s = ascii(x)
    return s if len(s) <= n else s[:n] + "...(%d chars)" % len(s)


def verdict(status, inv, text, notes=()):
    STATUS[inv] = status
    say(f"{status} {inv} {text}")
    for note in notes:
        say("    " + note)


class Tally:
    def __init__(self):
        self.n, self.bad = 0, []

    def ck(self, cond, what):
        self.n += 1
        if not cond and len(self.bad) < 40:
            self.bad.append(what() if callable(what) else what)
        return bool(cond)


@contextlib.contextmanager
def patched(obj, **attrs):
    old = {k: getattr(obj, k) for k in attrs}
    for k, v in attrs.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


def run(coro):
    return _REAL_RUN(coro)


# ------------------------------------------------------------------ image builders and fakes

def png_bytes(w, h, tail=600):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"Comment\x00" + b"p" * tail) + chunk(b"IDAT", zlib.compress(b"\0" * 64))
            + chunk(b"IEND", b""))


def seg(marker, payload, fill=0):
    return b"\xff" * fill + bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def jpeg_bytes(w, h, sof=0xC0, fill=None, app1=None, tail=600):
    """A structurally valid JPEG marker stream: SOI, APP0, [APP1], DQT, SOFn, DHT, SOS, data, EOI.
    `fill` maps a segment name to the number of 0xFF fill bytes put before its marker (legal,
    ITU T.81 B.1.1.2). Only the headers are meaningful, there is no real pixel data."""
    fill = fill or {}
    out = b"\xff\xd8" + seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00", fill.get("APP0", 0))
    if app1 is not None:
        out += seg(0xE1, app1, fill.get("APP1", 0))
    out += seg(0xDB, b"\x00" + bytes(range(1, 65)), fill.get("DQT", 0))
    out += seg(sof, b"\x08" + struct.pack(">HH", h, w) + b"\x01\x01\x11\x00", fill.get("SOF", 0))
    out += seg(0xC4, b"\x00" + bytes(16), fill.get("DHT", 0))
    out += seg(0xDA, b"\x01\x01\x00\x00\x3f\x00", fill.get("SOS", 0))
    return out + b"\x00" * tail + b"\xff\xd9"


GIF_1x1 = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b")
WEBP_1x1 = base64.b64decode("UklGRhoAAABXRUJQVlA4TA0AAAAvAAAAEAcQERGIiP4HAA==")
JPG = jpeg_bytes(64, 64)


class Img:
    def __init__(s, url="https://lh3.googleusercontent.com/gg/x=s1024-rj"):
        s.url = url


class Out:
    def __init__(s, imgs, text="", cid="c_t"):
        s.images, s.text, s.metadata = imgs, text, [cid]


class Resp:
    def __init__(s, code, body):
        s.status_code, s.content = code, body


class RpcResp:
    def __init__(s, text):
        s.text = text


def rpc_text(payload):
    body = json.dumps([["wrb.fr", "x", json.dumps(payload)]])
    return ")]}'\n\n" + str(len(body)) + "\n" + body + "\n"


class Live:
    def __init__(s, route):
        s.route, s.urls = route, []

    async def get(s, url, headers=None):
        s.urls.append(url)
        return s.route(url)


class Client:
    """script: behaviours consumed per generate call; by_prompt: the same, keyed by prompt."""

    def __init__(s, script=(), route=None, by_prompt=None):
        s.script, s.by_prompt, s.calls, s._running = list(script), by_prompt or {}, 0, True
        s._live_client = Live(route or (lambda u: Resp(200, JPG)))

    async def init(s, **kw):
        s._running = True

    async def close(s):
        s._running = False

    async def delete_chat(s, cid):
        pass

    async def generate_content(s, prompt, files=None, model=None, temporary=False, **kw):
        s.calls += 1
        await _REAL_SLEEP(0)
        script = s.by_prompt.get(prompt, s.script)
        b = script.pop(0) if script else "ok"
        if isinstance(b, Exception):
            raise b
        if b == "refuse":
            return Out([], "I can't make that image.")
        return Out([Img()])


class RawImg:
    def __init__(s, with_info=True, n=0):
        s.url = "https://lh3.googleusercontent.com/gg/x=s1024-rj"
        s.cid, s.rid, s.rcid = "c_1", "r_1", "rc_1"
        inner = [None, 1, "f.jpg", s.url, None, "$TOKEN", None, None, None, None, None, "image/jpeg"]
        if with_info:
            inner += [None, None, None, [2720, 1530, n]]
        s.raw = [[None, None, None, inner], ["http://googleusercontent.com/image_generation_content/0_1"],
                 None, [24], None, None, None, None, "im_1"]


def rq(client, jobs, **kw):
    kw.setdefault("echo", False)
    itype = kw.pop("image_type", Img)
    return run(gemweb.run_queue(client, jobs, kw.pop("parallel", 4), kw.pop("out", OUT), None, True, itype, **kw))


class PoolSpy:
    made = started = closed = 0
    last_size = None

    def __init__(self, size=4):
        PoolSpy.made += 1
        PoolSpy.last_size = size
        self.clients, self.started_psid, self.last_used = [], None, 0.0

    async def start(self, eager=False):
        PoolSpy.started += 1
        return self

    async def close(self):
        PoolSpy.closed += 1


RQ_CALLS = []


async def rq_spy(pool, jobs, parallel, out_dir, model, temporary, image_type, files=None, thinking=False,
                 image_tool=None, direct=False, verify=False, echo=True, size="native"):
    RQ_CALLS.append({"jobs": list(jobs), "parallel": parallel, "temporary": temporary, "files": files,
                     "image_tool": image_tool, "direct": direct, "verify": verify, "size": size})
    return [], [], []


def make_service():
    """A Service without its background thread: the test drives call() on its own loop."""
    svc = gemweb.Service.__new__(gemweb.Service)
    svc.pool, svc.lock, svc.users = None, asyncio.Lock(), 0
    svc.closing, svc.jobs = set(), {}  # fixture: both are made in __init__ now
    return svc


REFS = []
for _i in range(11):
    _p = TMP / "refs" / f"ref{_i}.png"
    _p.parent.mkdir(exist_ok=True)
    _p.write_bytes(png_bytes(4, 4, 8))
    REFS.append(str(_p))

ASPECTS = tuple(gemweb.RESOLUTIONS)
OPTS = gemweb.resolution_options()


def norm_res(s):
    return s.lower().replace("\u00d7", "x").replace(" ", "")


def gen_help_text():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            run(gemweb.gen(["-h"]))
        except SystemExit:
            pass
    return " ".join(buf.getvalue().split())


# ------------------------------------------------------------------ 1 RES-TABLE-SHAPE

def inv_res_table_shape(inv):
    from gemini_webapi import constants as C
    G, t = gemweb, Tally()
    t.ck(tuple(G.RESOLUTIONS) == tuple(G.ASPECT_CHOICES) == tuple(C.IMAGE_ASPECTS) and len(G.RESOLUTIONS) == 5,
         "RESOLUTIONS, ASPECT_CHOICES and IMAGE_ASPECTS are not the same 5 aspects")
    t.ck(set(G.SIZES) == {"native", "2k", "1k"}, "SIZES keys")
    for aspect, row in G.RESOLUTIONS.items():
        t.ck(set(row) == set(G.SIZES), f"row {aspect} keys {sorted(row)}")
        for size, wh in row.items():
            t.ck(isinstance(wh, tuple) and len(wh) == 2 and all(type(v) is int and v > 0 for v in wh),
                 f"{aspect} {size} = {wh!r}")
    n169, n11 = G.RESOLUTIONS["16:9"]["native"], G.RESOLUTIONS["1:1"]["native"]
    props = G.TOOLS[0]["inputSchema"]["properties"]
    size_desc, help_text = props["size"]["description"], gen_help_text()
    t.ck(G.res_str(n169) in G.SIZE_4K_HELP, "SIZE_4K_HELP lacks the 16:9 native size")
    t.ck(f"{G.res_str(n11)} at 1:1" in size_desc, "tool size description lacks '<1:1 native> at 1:1'")
    t.ck(f"{max(n11)} at 1:1" in help_text, "gen -s help lacks '<1:1 long edge> at 1:1'")
    k = f"{max(n169) / 1000:.1f}K"
    t.ck(k == "2.7K" and f"{k} at 16:9" in size_desc and f"{k} at 16:9" in help_text and k in G.SIZE_4K_HELP,
         "the '2.7K at 16:9' wording disagrees with the table")
    prose = {"__doc__": G.__doc__, "SIZE_4K_HELP": G.SIZE_4K_HELP, "gen help": help_text,
             "tool descriptions": json.dumps(G.TOOLS)}
    literals = 0
    for name, text in prose.items():
        for w, h in re.findall(r"(?<![\dx])(\d{3,4})x(\d{3,4})(?![\dx])", text):
            literals += 1
            # 1920x1080: the documented per-item size example (about 1080p, the website's floor, USER_DECISIONS 13)
            t.ck(f"{w}x{h}" in OPTS or f"{w}x{h}" == "1920x1080", f"{name} mentions {w}x{h}, not in the table")
    table = G.resolution_table()
    lines = table.split("\n")
    t.ck(len(lines) == 2 + len(G.RESOLUTIONS) + 1, f"table has {len(lines)} lines")
    t.ck(table.isascii() and G.__doc__.isascii(), "table or __doc__ is not ASCII")
    for key in OPTS:
        t.ck(key in table, f"table lacks {key}")
    for line, (aspect, row) in zip(lines[2:], G.RESOLUTIONS.items()):
        t.ck(line.split()[:4] == [aspect] + [G.res_str(row[s]) for s in ("native", "2k", "1k")],
             f"table row for {aspect} is {line!r}")
    # hypothetical: the library gains an aspect that RESOLUTIONS lacks
    with patched(C, IMAGE_ASPECTS=tuple(C.IMAGE_ASPECTS) + ("21:9",)), patched(G, Pool=PoolSpy, run_queue=rq_spy):
        try:
            run(G.generate_jobs(["x"], OUT, aspect="21:9", echo=False))
            hyp = "no error"
        except Exception as e:
            hyp = f"{type(e).__name__}: {e}"
    notes = [f"{literals} WxH literals in __doc__, SIZE_4K_HELP, gen help and the tool schema all name table entries",
             f"wording: the tool description says '{G.res_str(n11)} at 1:1', the gen -s help says '{max(n11)} at 1:1' "
             "(long edge only); both agree with the table",
             f"hypothetical only (library adds aspect 21:9, table not updated): generate_jobs raises {hyp} "
             "at line 1115 after validation passed; not reachable today"]
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    else:
        verdict("PROVED", inv, f"tables, prose and resolution_table() agree (exhaustive, {t.n} cases)", notes)


# ------------------------------------------------------------------ 2 RES-GEOMETRY

def inv_res_geometry(inv):
    G, t = gemweb, Tally()
    edge = {"2k": 2048, "1k": 1024}
    for aspect, row in G.RESOLUTIONS.items():
        a, b = map(int, aspect.split(":"))
        for size, (w, h) in row.items():
            t.ck(w * b == h * a, f"{aspect} {size} {w}x{h}: w*b={w * b} h*a={h * a}")
            if size in edge:
                t.ck(max(w, h) == edge[size], f"{aspect} {size} long edge {max(w, h)}")
                t.ck(str(edge[size]) in G.SIZES[size], f"SIZES[{size}] suffix {G.SIZES[size]}")
            t.ck(G.RESOLUTIONS[f"{b}:{a}"][size] == (h, w), f"{aspect} {size} is not the transpose of {b}:{a}")
        t.ck(row["2k"] == (row["1k"][0] * 2, row["1k"][1] * 2), f"{aspect}: 1k is not 2k halved")
        t.ck(max(row["native"]) >= max(row["2k"]), f"{aspect}: native smaller than 2k")
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6])
    else:
        verdict("PROVED", inv, "exact ratios, long edges, halving, transpose for all 15 table entries "
                               f"(exhaustive, {t.n} cases)")


# ------------------------------------------------------------------ 3 RES-BIJECTION

def inv_res_bijection(inv):
    G, t = gemweb, Tally()
    rr = G.resolve_resolution
    pairs = [(a, s) for a in G.RESOLUTIONS for s in G.SIZES]
    by_str = {}
    for a, s in pairs:
        by_str.setdefault(G.res_str(G.RESOLUTIONS[a][s]), []).append((a, s))
    t.ck(len(pairs) == 15 and len(OPTS) == 14 and set(OPTS) == set(by_str), "15 pairs do not give 14 strings")
    t.ck(all(len({a for a, _ in v}) == 1 for v in by_str.values()), "a string belongs to two aspects")
    collisions = {k: v for k, v in by_str.items() if len(v) > 1}
    t.ck(list(collisions) == ["2048x2048"] and sorted(collisions["2048x2048"]) == [("1:1", "2k"), ("1:1", "native")]
         and OPTS["2048x2048"] == ("1:1", "native"), f"collisions {collisions}")
    for a, s in pairs:
        a2, s2 = rr(G.res_str(G.RESOLUTIONS[a][s]))
        t.ck(a2 == a and G.RESOLUTIONS[a2][s2] == G.RESOLUTIONS[a][s], f"round trip {(a, s)} -> {(a2, s2)}")
        t.ck(((a2, s2) == (a, s)) == ((a, s) != ("1:1", "2k")), f"round trip identity {(a, s)} -> {(a2, s2)}")
    for key, (a, sz) in OPTS.items():           # acceptance model: 14 x 6 x 4
        for aspect in (None,) + ASPECTS:
            for size in (None, "native", "2k", "1k"):
                want = (aspect is None or aspect == a) and (
                    size is None or size == "native" or size == sz or G.RESOLUTIONS[a][size] == G.RESOLUTIONS[a][sz])
                try:
                    got = rr(key, aspect, size)
                except ValueError:
                    got = None
                t.ck((got is not None) == want and got in (None, (a, sz)),
                     f"resolve_resolution({key!r}, {aspect!r}, {size!r}) -> {got}, model accept={want}")
    for key in OPTS:                            # tolerated spellings
        w, h = key.split("x")
        for variant in (key.upper(), f"{w}\u00d7{h}", f" {w} x {h} ", f"{w}  X{h}", " ".join(key), key + "   "):
            try:
                t.ck(rr(variant) == OPTS[key], f"{variant!r} resolved differently")
            except ValueError:
                t.ck(False, f"{variant!r} rejected")
    sep_ok, app_ok, other = [], [], []          # every code point as separator and as trailing character
    for cp in range(0x110000):
        c = chr(cp)
        for text, bucket in (("1024" + c + "576", sep_ok), ("1024x576" + c, app_ok)):
            t.n += 1
            try:
                if rr(text) == ("16:9", "1k"):
                    bucket.append(c)
                else:
                    other.append(text)
            except ValueError:
                pass
            except Exception as e:
                other.append((text, type(e).__name__))
    t.ck(sorted(sep_ok) == ["X", "x", "\u00d7"], f"separators accepted: {sep_ok!r}")
    t.ck(app_ok == [" "], f"trailing characters accepted: {app_ok!r}")
    t.ck(not other, f"unexpected results: {other[:3]!r}")
    notes = ["normalisation: all 1,114,112 code points tried as the separator (accepted: x, X, U+00D7) and as a "
             "trailing character (accepted: U+0020 only); tab, NBSP, '*', Cyrillic kha, fullwidth digits rejected",
             f"side effect (consistent with the model): resolve_resolution('1024x1024', size='native') -> "
             f"{rr('1024x1024', size='native')}, an explicit native request is silently overridden by the resolution"]
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    else:
        verdict("PROVED", inv, f"14 distinct strings, one collision (1:1 2k = native), 336-case acceptance model "
                               f"(exhaustive, {t.n} cases)", notes)


# ------------------------------------------------------------------ 4 RES-TOTAL

def inv_res_total(inv):
    G = gemweb
    res_vals = list(OPTS) + ["", "junk", "0x0", "1024x1024x1", None, 0, 1024, 10.5, True, [], ["1024x576"], {},
                             (1024, 576), b"1024x576", "\uff11\uff10\uff12\uff14x\uff15\uff17\uff16"]
    asp_vals = [None] + list(ASPECTS) + ["", "junk", "1:1 ", 0, 1, 1.5, True, [], ["1:1"], {}, ("1:1",)]
    size_vals = [None, "native", "2k", "1k", "4k", "bogus", "", "NATIVE", "2K", 0, 1, 2, 1.0, True, False, [],
                 ["2k"], {}, {"2k": 1}, ("2k",), b"2k"]
    n, bad = 0, {}
    for res in res_vals:
        for asp in asp_vals:
            for size in size_vals:
                n += 1
                try:
                    got = G.resolve_resolution(res, asp, size)
                    ok = isinstance(got, tuple) and len(got) == 2 and got[0] in G.RESOLUTIONS and got[1] in G.SIZES
                    if not ok:
                        bad.setdefault("bad return value", []).append((res, asp, size, got))
                except ValueError as e:
                    if not str(e).strip():
                        bad.setdefault("ValueError with empty message", []).append((res, asp, size))
                except Exception as e:
                    bad.setdefault(type(e).__name__, []).append((res, asp, size, str(e)))
    notes = []
    # the same defect through the two real entry points
    with patched(G, Pool=PoolSpy, run_queue=rq_spy):
        try:
            run(G.generate_jobs(["x"], OUT, size="8k", resolution="1024x576", echo=False))
            via_jobs = "no error"
        except Exception as e:
            via_jobs = f"{type(e).__name__}: {e}"
            mcp_text = "Error: " + G.classify(e)[1]
        try:
            run(G.generate_jobs(["x"], OUT, size="8k", echo=False))
            plain = "no error"
        except Exception as e:
            plain = f"{type(e).__name__}: {e}"
        try:
            run(G.generate_jobs(["x"], OUT, size=2, resolution="1024x576", echo=False))
            int_size = "no error"
        except Exception as e:
            int_size = f"{type(e).__name__}: {e}"
    if bad:
        for kind, cases in bad.items():
            notes.append(f"{kind}: {len(cases)} of {n} cases, first input={short(cases[0][:3])} ({short(cases[0][-1], 60)})")
        notes.append(f"through generate_jobs(['x'], out, size='8k', resolution='1024x576'): {via_jobs} "
                     f"(without the resolution: {plain})")
        notes.append(f"an MCP client would read: {mcp_text!r}; on the CLI argparse choices block junk sizes")
        notes.append(f"non-string size from MCP JSON (size=2) fails earlier at line 1092: {int_size}")
        first = next(iter(bad.values()))[0]
        verdict("COUNTEREXAMPLE", inv, f"resolve_resolution raises {next(iter(bad))} instead of ValueError; "
                                       f"input=resolve_resolution('1024x576', size='bogus'); first in sweep={short(first[:3])}",
                notes)
    else:
        verdict("PROVED", inv, f"only pairs or ValueError over the type-mixed domain (exhaustive, {n} cases)")


# ------------------------------------------------------------------ 5 GENJOBS-VALIDATE-FIRST

def genjobs_model(aspect, size, resolution, gif, chat, parallel, jobs, nrefs):
    """The documented contract, restated independently. ('err',) or ('ok', aspect, size)."""
    G = gemweb
    if not jobs or not 1 <= parallel <= G.MAX_PARALLEL or nrefs > G.MAX_REFS:
        return ("err",)
    size = (size or "native").lower()
    if size == "4k":
        return ("err",)
    if resolution:
        key = norm_res(resolution)
        if gif or key not in OPTS:
            return ("err",)
        a, sz = OPTS[key]
        if aspect and aspect != a:
            return ("err",)
        if size != "native":
            if size not in G.SIZES or (size != sz and G.RESOLUTIONS[a][size] != G.RESOLUTIONS[a][sz]):
                return ("err",)
        aspect, size = a, sz
    if size not in G.SIZES or (gif and size != "native") or (aspect and aspect not in ASPECTS) \
            or (chat and (aspect or gif)):
        return ("err",)
    return ("ok", aspect, size)


def inv_genjobs(inv):
    G = gemweb
    aspects = [None] + list(ASPECTS) + ["2:1"]
    sizes = [None, "native", "2k", "1k", "4k", "junk"]
    resolutions = [None] + list(OPTS) + ["junk"]
    bad, stats = {}, Counter()

    def flag(kind, case, extra=""):
        bad.setdefault(kind, []).append((case, extra))

    async def one(aspect, size, resolution, gif, chat, parallel, jobs, nrefs, verify=False, keep=False):
        case = dict(aspect=aspect, size=size, resolution=resolution, gif=gif, chat_mode=chat, parallel=parallel,
                    jobs=len(jobs), refs=nrefs, verify=verify, keep_chat=keep)
        made, started, calls = PoolSpy.made, PoolSpy.started, len(RQ_CALLS)
        want = genjobs_model(aspect, size, resolution, gif, chat, parallel, jobs, nrefs)
        try:
            await G.generate_jobs(jobs, OUT, None, keep, REFS[:nrefs], False, aspect, gif, chat, False, verify,
                                  parallel, echo=False, size=size, resolution=resolution)
            got = "ok"
        except ValueError as e:
            got = "ValueError"
            if not str(e).strip():
                flag("ValueError with empty message", case)
        except Exception as e:
            got = type(e).__name__
            flag(f"{got} instead of ValueError", case, str(e))
        stats[got] += 1
        if got != "ok":
            if (PoolSpy.made, PoolSpy.started, len(RQ_CALLS)) != (made, started, calls):
                flag("error raised after Pool() or run_queue", case)
            if want[0] == "ok":
                flag("model accepts, gemweb rejects", case, got)
            return
        if want[0] != "ok":
            flag("model rejects, gemweb accepts", case)
            return
        if (PoolSpy.made, PoolSpy.started, len(RQ_CALLS)) != (made + 1, started + 1, calls + 1):
            flag("not exactly one Pool and one run_queue call", case)
            return
        call = RQ_CALLS.pop()
        tool = call["image_tool"]
        ok = (call["size"] in G.SIZES and (tool is None) == bool(chat)
              and (tool is None or (tool["aspect"] in (None,) + ASPECTS and tool["format"] == ("gif" if gif else "image")))
              and ((tool or {}).get("aspect"), call["size"]) == (want[1] if not chat else None, want[2])
              and (not resolution or (tool["aspect"], call["size"]) == OPTS[norm_res(resolution)])
              and (not gif or call["size"] == "native")
              and call["temporary"] == (not (keep or gif or verify))
              and PoolSpy.last_size == min(parallel, len(jobs)) and call["jobs"] == list(jobs))
        if not ok:
            flag("run_queue arguments wrong", case, short(call))

    async def sweep():
        for aspect, size, resolution in itertools.product(aspects, sizes, resolutions):
            for gif, chat in itertools.product((False, True), repeat=2):
                for parallel in range(6):
                    for jobs in ([], ["p", "q"]):
                        for nrefs in (0, 1, 10, 11):
                            await one(aspect, size, resolution, gif, chat, parallel, jobs, nrefs)
                for verify, keep in itertools.product((False, True), repeat=2):
                    await one(aspect, size, resolution, gif, chat, 4, ["p"], 0, verify, keep)
        for nrefs in range(12):                 # every refs count, on a small grid
            for resolution in (None, "2336x1752", " 2720 X 1530 ", "576\u00d71024", "2048X2048"):
                for size in (None, "2K", "Native", "1k"):
                    await one(None, size, resolution, False, False, 3, ["p"], nrefs)

    with patched(G, Pool=PoolSpy, run_queue=rq_spy):
        run(sweep())
        try:
            run(G.generate_jobs(["x"], OUT, refs=[str(TMP / "missing.png")], echo=False))
            missing = "accepted"
        except ValueError as e:
            missing = f"ValueError: {e}"
    total = sum(stats.values())
    notes = [f"outcomes over {total} cases: " + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())),
             f"missing reference file: {short(missing, 90)}"]
    if bad:
        for kind, cases in bad.items():
            notes.append(f"{kind}: {len(cases)} cases, first={short(cases[0][0], 230)} {short(cases[0][1], 60)}")
        only_key = set(bad) == {"KeyError instead of ValueError"}
        notes.append("every other property held on all cases: errors come before Pool() and run_queue, success means "
                     "one Pool, one run_queue, size in SIZES, tool None iff chat, gif forces native and keep_chat, "
                     "verify forces keep_chat" if only_key else "see the kinds above")
        verdict("COUNTEREXAMPLE", inv, "a junk size plus a valid resolution escapes as KeyError, not ValueError; "
                                       "input=generate_jobs(['p'], out, size='junk', resolution='1024x1024')", notes)
    else:
        verdict("PROVED", inv, f"validate first, then exactly one run_queue with consistent arguments "
                               f"(exhaustive, {total} cases)", notes)


# ------------------------------------------------------------------ 6 SERVICE-VALIDATE-BEFORE-CONNECT

def inv_service_validate(inv):
    G = gemweb
    invalid = [
        ("empty prompts list", {"prompts": []}),
        ("prompts missing", {}),
        ("only blank prompts", {"prompts": ["  ", ""]}),
        ("size not offered", {"prompts": ["x"], "size": "8k"}),
        ("size 4k", {"prompts": ["x"], "size": "4k"}),
        ("bad aspect", {"prompts": ["x"], "aspect_ratio": "2:1"}),
        ("bad resolution", {"prompts": ["x"], "resolution": "3840x2160"}),
        ("resolution contradicts aspect", {"prompts": ["x"], "resolution": "1024x576", "aspect_ratio": "1:1"}),
        ("11 reference images", {"prompts": ["x"], "input_images": REFS[:11]}),
        ("missing reference image", {"prompts": ["x"], "input_images": [str(TMP / "nope.png")]}),
        ("gif with size", {"prompts": ["x"], "format": "gif", "size": "1k"}),
        ("gif with resolution", {"prompts": ["x"], "format": "gif", "resolution": "1024x576"}),
        ("one job over the cap", {"prompts": ["x"] * (G.MCP_MAX_JOBS + 1)}),
        ("bad format", {"prompts": ["x"], "format": "webp"}),
    ]
    rows, n = [], 0
    for label, args in invalid:
        seen = {}
        for outcome in ("ok", "down", "signed_out"):
            counter = {"start": 0}

            class P:
                def __init__(self, size=4):
                    self.clients, self.started_psid, self.last_used = [], None, 0.0

                async def start(self, eager=False):
                    counter["start"] += 1
                    if outcome == "down":
                        raise RuntimeError("stub: no network in tests")
                    if outcome == "signed_out":
                        raise AuthError("stub: signed out")
                    return self

                async def close(self):
                    pass

            svc = make_service()
            with patched(G, Pool=P, run_queue=rq_spy):
                try:
                    run(svc.call(dict(args)))
                    res = "accepted"
                except Exception as e:
                    res = f"{type(e).__name__}: {e}"
            n += 1
            seen[outcome] = (counter["start"], res, svc.users)
        rows.append((label, args, seen))
    connect_first = [r for r in rows if any(v[0] for v in r[2].values())]
    clean = [r[0] for r in rows if not any(v[0] for v in r[2].values())]
    leaks = [r[0] for r in rows if any(v[2] != 0 for v in r[2].values())]
    notes = [f"validated before connecting: {', '.join(clean)}",
             f"connect first, validate after ({len(connect_first)} of {len(rows)} invalid calls): "
             + ", ".join(r[0] for r in connect_first)]
    if connect_first:
        label, args, seen = connect_first[0]
        notes.append(f"{label}: pool reachable -> {short(seen['ok'][1], 70)}; pool down -> {short(seen['down'][1], 90)}; "
                     f"signed out -> {short(seen['signed_out'][1], 90)}")
        notes.append("so an invalid call costs a 4 client login, and while signed out or offline the validation "
                     "message is masked by a connection error")
    notes.append(f"Service.users back to 0 after every case: {not leaks}")
    if connect_first:
        verdict("COUNTEREXAMPLE", inv, f"Pool.start runs before argument validation; input=arguments {short(connect_first[0][1])}",
                notes)
    else:
        verdict("PROVED", inv, f"all invalid calls rejected without a pool (model, {n} cases)", notes)


# ------------------------------------------------------------------ 7 SERVICE-ARG-SHAPES

def inv_service_shapes(inv):
    G, r = gemweb, random.Random(20261209)
    rec = {}

    async def fake_jobs(jobs, out, model=None, keep_chat=False, refs=None, thinking=False, aspect=None,
                        gif=False, chat_mode=False, direct=False, verify=False, parallel=4, echo=True,
                        size="native", pool=None, resolution=None):
        rec.update(jobs=list(jobs), refs=refs, direct=direct, verify=verify, size=size)
        return ["f.png"], [], []

    async def call(args):
        rec.clear()
        svc = make_service()
        opened = [0]

        async def get_pool():
            opened[0] += 1
            svc.users += 1
            return object()

        svc._get_pool = get_pool
        if isinstance(args, dict) and "background" not in args:
            args = {**args, "background": False}  # the waiting path; job ids are checked in test_mcp
        try:
            await svc.call(args)
            return "ok", dict(rec), opened[0]
        except Exception as e:
            return f"{type(e).__name__}: {e}", dict(rec), opened[0]

    strings = ["", " ", "\t\n", "cat", " a red kite ", "x", "\u65e5\u672c", "two words", "#", "a"]

    def rand_json(depth=0):
        k = r.randrange(9 if depth < 2 else 6)
        if k == 0:
            return None
        if k == 1:
            return r.choice([True, False])
        if k == 2:
            return r.choice([0, 1, 5, -2, 3.5])
        if k in (3, 4, 5):
            return r.choice(strings)
        if k == 6:
            return {r.choice(strings): rand_json(depth + 1) for _ in range(r.randrange(3))}
        return [rand_json(depth + 1) for _ in range(r.randrange(5))]

    def ref(prompts, count):
        """The strict contract, restated independently: ('ok', jobs) or ('err', word the message must hold)."""
        if isinstance(prompts, str):
            prompts = [prompts]                     # one string is one prompt
        if not isinstance(prompts, list) or any(not isinstance(p, str) or not p.strip() for p in prompts):
            return "err", "prompts"
        if count is None:
            count = 1
        if type(count) is not int or not 1 <= count <= G.MCP_MAX_JOBS:
            return "err", "count"
        if not prompts:
            return "err", "prompt"
        if len(prompts) * count > G.MCP_MAX_JOBS:
            return "err", "at most"
        return "ok", [p.strip() for p in prompts for _ in range(count)]

    cap = G.MCP_MAX_JOBS
    fixed = ["cat", "a", {"k": 1}, {"draw a cat": True}, 5, True, 2.5, None, "", [], ["cat"], [["cat"]], [" x ", 3, None, "y"]]
    cases = [(p, None) for p in fixed] + [(rand_json() if r.random() < .5 else [r.choice(strings + [3, None, ["z"]])
                                                                                  for _ in range(r.randrange(6))],
                                          r.choice([None, 1, 2, 3, 4])) for _ in range(6000)]
    cases += [(["a"] * cap, None), (["a"] * (cap + 1), None), (["a"] * (cap // 2), 2), (["a"] * (cap // 2 + 1), 2),
              ("cat", cap), ("cat", cap + 1), (["a", "b"], cap), ("cat", 0), ("cat", -1), ("cat", True), ("cat", 2.0),
              ("cat", "2"), (" cat ", 3), ("   ", None), (["a", ""], None), (["a", 5], None)]
    implicit, crashes, mism, connected, held = [], [], [], [], 0

    async def sweep():
        nonlocal held
        for prompts, count in cases:
            args = {"prompts": prompts}
            if count is not None:
                args["count"] = count
            kind, want = ref(prompts, count)
            res, got, opened = await call(args)
            if kind == "ok":
                ok = res == "ok" and got.get("jobs") == want
            else:
                ok = res.startswith("ValueError: ") and want in res and not got
                if opened:
                    connected.append((prompts, count, res))
            if ok:
                held += 1
            elif res == "ok" and not isinstance(prompts, (list, str)) and got.get("jobs"):
                implicit.append((prompts, got["jobs"]))
            elif res != "ok" and not res.startswith("ValueError: "):
                crashes.append((prompts, res))
            else:
                mism.append((prompts, count, res, got.get("jobs"), want))

    probes, strict_bad = {}, []

    async def shape_probes():
        # (field, value) -> True: accepted, False: must be a ValueError that names the field
        table = (("count", [("x", False), (2.9, False), (-3, False), (0, False), ("3", False), (True, False), ([2], False),
                            ({"a": 1}, False), (float("inf"), False), (float("nan"), False), (1, True), (cap, True),
                            (None, True)]),
                 ("direct", [(True, True), (False, True), (None, True), (0, False), ("false", False), ("", False), ([], False),
                             (1, False)]),
                 ("verify", [(True, True), (False, True), (None, True), ("false", False), (0, False), (1, False), ("0", False)]),
                 ("input_images", [("abc", False), (5, False), ([5], False), ({"a": "b"}, False), ([], True), (None, True)]),
                 ("output", [(5, False), (["x"], False), (True, False), (str(OUT), True), (None, True)]),
                 ("model", [(5, False), ({"a": 1}, False), ("some-model", True), (None, True)]),
                 ("size", [(2, False), (["1k"], False), (True, False), ("1k", True), (None, True)]),
                 ("resolution", [(1024, False), (["1024x576"], False), ("1024x576", True), (None, True)]),
                 ("aspect_ratio", [(1, False), (["1:1"], False), ("1:1", True), (None, True)]),
                 ("format", [(1, False), (["gif"], False), (True, False), ("gif", True), ("image", True), (None, True)]))
        for name, values in table:
            for v, accept in values:
                res, got, opened = await call({"prompts": ["a"], name: v})
                seen = (len(got["jobs"]) if name == "count" else got.get({"input_images": "refs"}.get(name, name), "ok")) \
                    if res == "ok" else res
                probes.setdefault(name, []).append(f"{v!r} -> {short(seen, 70)}")
                good = res == "ok" if accept else (res.startswith("ValueError: ") and name in res and not opened)
                if not good:
                    strict_bad.append(f"{name}={v!r} -> {short(res, 90)} (pool asked for {opened}x)")
        res, got, _ = await call({"prompts": ["a"]})            # the defaults when a switch is left out
        if (got.get("direct"), got.get("verify")) != (True, False):
            strict_bad.append(f"defaults: direct={got.get('direct')!r} verify={got.get('verify')!r}")
        for bad_args in (None, [1], "x", 5):                     # arguments that are no object at all
            res, got, opened = await call(bad_args)
            if not (res.startswith("ValueError: ") and "arguments" in res and not opened):
                strict_bad.append(f"arguments={bad_args!r} -> {short(res, 90)}")
        tracemalloc.start()
        t = time.perf_counter()
        res, _, _ = await call({"prompts": ["a"], "count": 3_000_000})
        probes["big"] = (res, tracemalloc.get_traced_memory()[1], time.perf_counter() - t)
        tracemalloc.stop()

    with patched(G, generate_jobs=fake_jobs):
        run(sweep())
        run(shape_probes())
    notes = [f"strict reference model agreed on {held} of {len(cases)} cases (a list of non-blank strings or one string; "
             f"count a real integer from 1 to {cap}; at most {cap} jobs)"]
    if implicit:
        small = min((x for x in implicit if isinstance(x[1], list)), key=lambda x: (len(json.dumps(x[0])), json.dumps(x[0])))
        notes.append(f"non-list prompts turned into jobs: {len(implicit)} cases; smallest prompts={short(small[0])} "
                     f"-> jobs {short(small[1])}")
    if crashes:
        notes.append(f"errors that are not a ValueError: {len(crashes)} cases, for example prompts={short(crashes[0][0])} "
                     f"-> {short(crashes[0][1], 80)}")
    if mism:
        notes.append(f"other mismatches: {len(mism)}, first={short(mism[0], 200)}")
    if connected:
        notes.append(f"rejected only after asking for the pool: {len(connected)}, first={short(connected[0], 160)}")
    if strict_bad:
        notes.append(f"argument shapes not enforced: {len(strict_bad)}, first: " + "; ".join(strict_bad[:4]))
    for name in ("count", "direct", "verify", "input_images"):
        notes.append(f"{name}: " + "; ".join(probes[name]))
    res, peak, secs = probes["big"]
    big_ok = res.startswith("ValueError: ") and peak < 5e6
    notes.append(f"count is bounded before any job list is built: count=3000000 with one prompt -> {short(res, 70)} "
                 f"after allocating {peak / 1e6:.1f} MB in {secs:.2f}s")
    if implicit or mism or crashes or connected or strict_bad or not big_ok:
        first = (implicit or mism or crashes or connected or strict_bad or [res])[0]
        verdict("COUNTEREXAMPLE", inv, f"MCP argument shapes are not strict; input={short(first, 160)}", notes)
    else:
        verdict("HELD", inv, f"jobs derive only from whole prompt strings and every other shape is a ValueError naming "
                             f"its field, before any connection (property, {len(cases)} cases plus {sum(len(v) for v in probes.values() if isinstance(v, list))} shape probes)",
                notes)


# ------------------------------------------------------------------ 8 TOOLS-SCHEMA-AGREEMENT

def inv_tools_schema(inv):
    G, t = gemweb, Tally()
    try:
        json.loads(json.dumps(G.TOOLS))
        t.ck(True, "")
    except Exception as e:
        t.ck(False, f"TOOLS not JSON serialisable: {e}")
    names = [tool["name"] for tool in G.TOOLS]
    src_serve = inspect.getsource(G.mcp_serve)
    dispatched = set(re.findall(r'params\.get\("name"\)\s*[!=]=\s*"([a-z_]+)"', src_serve))
    for group in re.findall(r'params\.get\("name"\)\s+in\s+\(([^)]*)\)', src_serve):  # the tools run off-thread
        dispatched |= set(re.findall(r'"([a-z_]+)"', group))
    t.ck(len(names) == len(set(names))
         and set(names) == dispatched == {"generate_image", "list_resolutions", "check_job", "cancel_job", "check_usage"},
         f"tool names {names} vs dispatched {sorted(dispatched)}")
    schema = G.TOOLS[0]["inputSchema"]
    props = schema["properties"]
    read = set(re.findall(r'args\.get\("([a-z_]+)"', inspect.getsource(G.Service.settle)))
    t.ck(set(props) == read, f"schema properties vs args.get keys differ: {sorted(set(props) ^ read)}")
    t.ck(props["aspect_ratio"]["enum"] == list(G.ASPECT_CHOICES), "aspect enum")
    t.ck(props["size"]["enum"] == list(G.SIZES) and "4k" not in props["size"]["enum"], "size enum")
    t.ck(sorted(props["resolution"]["enum"]) == sorted(OPTS) and len(set(props["resolution"]["enum"])) == 14,
         "resolution enum")
    t.ck(set(props["format"]["enum"]) == {"image", "gif"}, "format enum")
    t.ck(props["prompts"]["maxItems"] == G.MCP_MAX_JOBS and props["input_images"]["maxItems"] == G.MAX_REFS, "maxItems")
    t.ck(set(schema.get("required", [])) <= set(props), "required not a subset")
    # MCP_AND_CLI.md: items OR prompts, so no top-level required / anyOf / oneOf (clients reject those)
    t.ck(not {"required", "anyOf", "oneOf", "allOf"} & set(schema), "generate_image has a top-level combinator")
    for tool in G.TOOLS:
        t.ck(tool["inputSchema"].get("type") == "object" and isinstance(tool.get("description"), str), tool["name"])

    async def call(args):
        svc = make_service()
        try:
            await svc.call(args)
            return "ok"
        except ValueError as e:
            return "ValueError"
        except Exception as e:
            return f"{type(e).__name__}: {e}"

    combos = Counter()

    async def sweep():
        for key in ("aspect_ratio", "size", "resolution", "format"):
            for value in props[key]["enum"]:
                res = await call({"prompts": ["one prompt"], key: value})
                t.ck(res == "ok", f"schema value {key}={value!r} alone is rejected: {res}")
        for fmt in ("image", "gif"):                # format: the server accepts exactly the enum
            t.ck(await call({"prompts": ["p"], "format": fmt}) == "ok", f"format {fmt}")
        t.ck(await call({"prompts": ["p"], "format": "webp"}) == "ValueError", "format webp accepted")
        opt = lambda key: [None] + props[key]["enum"]
        for a, s, res_, f in itertools.product(opt("aspect_ratio"), opt("size"), opt("resolution"), opt("format")):
            args = {k: v for k, v in (("aspect_ratio", a), ("size", s), ("resolution", res_), ("format", f)) if v}
            res = await call({"prompts": ["p"], **args})
            combos[res] += 1
            t.ck(res in ("ok", "ValueError"), f"schema-valid combination {args} -> {res}")
        over = G.MCP_MAX_JOBS // 4 + 1
        res = await call({"prompts": ["p"] * over, "count": 4})
        t.ck(res == "ValueError", f"{over} prompts x count 4 -> {res}")

    with patched(G, Pool=PoolSpy, run_queue=rq_spy):
        run(sweep())
    notes = [f"all 1080 combinations of schema enum values (each optional): " + ", ".join(f"{k}={v}" for k, v in combos.items())
             + " (rejections are conflicting pairs such as gif plus size, all clean ValueErrors)",
             f"schema versus runtime: {G.MCP_MAX_JOBS // 4 + 1} prompts with count 4 is schema valid and rejected by the "
             f"cap of {G.MCP_MAX_JOBS} jobs (prompts x count); argument types are enforced at runtime (see SERVICE-ARG-SHAPES)"]
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    else:
        verdict("PROVED", inv, f"schema, dispatch and validation agree (exhaustive, {t.n} cases)", notes)


# ------------------------------------------------------------------ 9 DIMS-TOTAL

class CountingBytes(bytes):
    reads = 0

    def __getitem__(self, key):
        CountingBytes.reads += 1
        return bytes.__getitem__(self, key)


def inv_dims_total(inv):
    G, r, t = gemweb, random.Random(91), Tally()

    def check(data, label):
        try:
            got = G.image_dims(data)
        except Exception as e:
            return t.ck(False, f"{label}: {type(e).__name__}: {e} on {short(bytes(data[:40]))}")
        ok = got is None or (isinstance(got, tuple) and len(got) == 2 and all(type(v) is int and v >= 0 for v in got))
        t.ck(ok, f"{label}: returned {got!r}")
        if got is not None:
            t.ck(G.sniff(data) in (".png", ".jpg", ".gif", ".webp"), f"{label}: dims {got} but sniff {G.sniff(data)}")
        return got

    alphabet = [0x00, 0x08, 0xC0, 0xD8, 0xFF]
    exhaustive = 0
    for k in range(8):                              # every string over a hostile alphabet after the JPEG magic
        for tail in itertools.product(alphabet, repeat=k):
            body = b"\xff\xd8\xff" + bytes(tail)
            check(body, "jpeg-alphabet")
            check(body + bytes(12), "jpeg-alphabet+pad")
            exhaustive += 2
    for n in range(40):                             # every truncation of real headers
        for base in (png_bytes(640, 480), jpeg_bytes(640, 480)):
            check(base[:n], "truncated")
            exhaustive += 1
    seeds = [png_bytes(640, 480, 8), jpeg_bytes(640, 480, tail=8), jpeg_bytes(9, 9, sof=0xC2, fill={"SOF": 3}, tail=8),
             GIF_1x1, WEBP_1x1, b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"]
    prop = 0
    for _ in range(30000):
        kind = r.randrange(5)
        if kind == 0:
            data = bytes(r.randrange(256) for _ in range(r.randrange(0, 48)))
        elif kind == 1:
            data = b"\x89PNG\r\n\x1a\n" + bytes(r.randrange(256) for _ in range(r.randrange(0, 30)))
        elif kind == 2:
            data = b"\xff\xd8\xff" + bytes(r.choice([0xFF, 0xC0, 0xC1, 0xC2, 0x00, 0x01, r.randrange(256)])
                                           for _ in range(r.randrange(0, 60)))
        else:
            data = bytearray(r.choice(seeds))
            for _ in range(r.randrange(1, 6)):
                if data:
                    data[r.randrange(len(data))] = r.choice([0xFF, 0x00, 0xC0, r.randrange(256)])
            data = bytes(data[:r.randrange(len(data) + 1)]) if r.random() < .5 else bytes(data)
        wrap = r.choice([bytes, bytearray, memoryview])
        check(wrap(data), wrap.__name__)
        prop += 1
    worst = 0.0
    for label, data in (("all 0xFF", b"\xff\xd8\xff" + b"\xff" * 300000),
                        ("zero length segments", b"\xff\xd8" + b"\xff\x00\x00\x00" * 75000),
                        ("no markers", b"\xff\xd8\xff" + b"\x01" * 300000),
                        ("length 2 segments", b"\xff\xd8" + b"\xff\xe0\x00\x02" * 75000),
                        ("random", b"\xff\xd8\xff" + bytes(r.randrange(256) for _ in range(200000)))):
        CountingBytes.reads = 0
        check(CountingBytes(data), label)
        ratio = CountingBytes.reads / len(data)
        worst = max(worst, ratio)
        t.ck(CountingBytes.reads <= 4 * len(data) + 8, f"{label}: {CountingBytes.reads} reads for {len(data)} bytes")
    import array
    for odd in (memoryview(array.array("B", jpeg_bytes(8, 8))), memoryview(array.array("H", [0xD8FF, 0xC0FF] * 20)),
                memoryview(b""), bytearray(), "\x89PNG\r\n\x1a\n" + "x" * 30, "", array.array("B", png_bytes(8, 8))):
        check(odd, type(odd).__name__)
    outside = []
    for v in (None, 5):
        try:
            G.image_dims(v)
            outside.append(f"{v!r} -> ok")
        except Exception as e:
            outside.append(f"{v!r} -> {type(e).__name__}")
    notes = [f"exhaustive part: {exhaustive} inputs (every string of length <= 7 over {{00,08,C0,D8,FF}} after the JPEG "
             "magic, with and without padding, plus every truncation of a PNG and a JPEG header)",
             f"linear time: at most {worst:.2f} reads per input byte on 5 adversarial inputs of 200 to 300 KB "
             "(loop index grows by at least 1 per step, lines 771 to 778)",
             "outside the domain (not bytes-like), callers never pass these: " + ", ".join(outside)]
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    else:
        verdict("HELD", inv, f"never raises, None or 2 non-negative ints, implies a sniffed png/jpg/gif/webp "
                             f"(property, {prop} random cases plus {exhaustive} exhaustive)", notes)


# ------------------------------------------------------------------ 10 DIMS-AGREE-WITH-HEADERS

def inv_dims_agree(inv):
    G, r = gemweb, random.Random(10)
    held = Counter()
    fails = []                                      # (label, expected, got, size)
    for _ in range(1500):
        w, h = r.randrange(1, 9000), r.randrange(1, 9000)
        if G.image_dims(png_bytes(w, h, 8)) == (w, h):
            held["png"] += 1
        else:
            fails.append((f"PNG {w}x{h}", (w, h), G.image_dims(png_bytes(w, h, 8))))
        thumb = b"Exif\x00\x00" + bytes(r.randrange(0, 200)) + jpeg_bytes(160, 120, tail=4) if r.random() < .5 else None
        for sof in (0xC0, 0xC1, 0xC2):
            got = G.image_dims(jpeg_bytes(w, h, sof=sof, app1=thumb, tail=r.randrange(4, 40)))
            if got == (w, h):
                held["jpeg SOF0/1/2" + (" with APP1 thumbnail" if thumb else "")] += 1
            else:
                fails.append((f"JPEG SOF{sof - 0xC0} {w}x{h}", (w, h), got))
    cex = []
    for label, data, want in (("GIF 1x1 (43 bytes)", GIF_1x1, (1, 1)), ("WebP 1x1 lossless (34 bytes)", WEBP_1x1, (1, 1))):
        got = G.image_dims(data)
        if got != want:
            cex.append(f"{label}: sniff={G.sniff(data)} image_dims={got}, header says {want}")
    missed = []
    for sof in (0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
        if G.image_dims(jpeg_bytes(640, 480, sof=sof)) != (640, 480):
            missed.append(f"SOF{sof - 0xC0}")
    if missed:
        cex.append(f"JPEG 640x480 with frame marker {', '.join(missed)} (lossless, differential, arithmetic): image_dims=None")
    fill_none = []
    for where in ("APP0", "DQT", "SOF"):
        got = G.image_dims(jpeg_bytes(640, 480, fill={where: 1}))
        if got != (640, 480):
            fill_none.append(f"before {where} -> {got}")
    if fill_none:
        cex.append("JPEG 640x480 with one legal 0xFF fill byte before a marker: " + "; ".join(fill_none))
    # a legal file that yields WRONG dimensions: fill byte before a full size APP1 whose embedded
    # thumbnail has its SOF0 exactly where the derailed walk lands (2 + 0xE1FF bytes after the fill byte)
    thumb_sof = seg(0xC0, b"\x08" + struct.pack(">HH", 120, 160) + b"\x01\x01\x11\x00")
    head = b"\xff\xd8"                               # index 2 = fill byte, 3..4 = FF E1, 5..6 = length
    land = 2 + 2 + 0xE1FF                            # index the walk jumps to
    payload = bytearray(0xFFFF - 2)                  # APP1 payload starts at index 7
    tjpg = b"\xff\xd8" + seg(0xDB, b"\x00" + bytes(range(1, 65)))
    start = land - 7 - len(tjpg)
    payload[0:6] = b"Exif\x00\x00"
    payload[start:start + len(tjpg)] = tjpg
    payload[land - 7:land - 7 + len(thumb_sof)] = thumb_sof
    payload[land - 7 + len(thumb_sof):land - 7 + len(thumb_sof) + 2] = b"\xff\xd9"
    rest = jpeg_bytes(2720, 1530)[2 + 18:]           # the real DQT, SOF0 2720x1530, DHT, SOS, EOI
    good = head + seg(0xE1, bytes(payload)) + rest
    evil = head + seg(0xE1, bytes(payload), fill=1) + rest
    g_good, g_evil = G.image_dims(good), G.image_dims(evil)
    if g_good == (2720, 1530) and g_evil not in (None, (2720, 1530)):
        cex.append(f"wrong answer, not just None: a {len(evil)} byte JPEG 2720x1530 with one fill byte before a 64 KB "
                   f"APP1 holding a 160x120 thumbnail gives image_dims={g_evil} (without the fill byte: {g_good})")
    # consequence in run_queue: the size check is skipped silently
    c = Client(["ok"], lambda u: Resp(200, jpeg_bytes(100, 100, sof=0xC3)))
    _, _, notes_q = rq(c, ["dims"], image_tool={"aspect": "16:9", "format": "image"}, size="1k")
    trunc = jpeg_bytes(640, 480)
    i = trunc.index(b"\xff\xc0")
    edge = [G.image_dims(trunc[:i + 9]), G.image_dims(trunc[:i + 10])]
    cgbi = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 4) + b"CgBI" + b"\x50\x00\x20\x02" + bytes(4) + png_bytes(64, 48)[8:]
    notes = [f"held: " + ", ".join(f"{k}={v}" for k, v in held.items()) + f"; failures among these: {len(fails)}"] + cex[1:]
    notes += [f"effect in run_queue: a 100x100 SOF3 JPEG for a 16:9 1k job (expected 1024x576) produced notes={notes_q} "
              "(the size check is skipped silently)",
              f"off by one at line 771, truncated data only: SOF segment ending exactly at end of data -> {edge[0]}, "
              f"one more byte -> {edge[1]}; a complete JPEG always has more data after SOF",
              f"PNG branch does not check the first chunk is IHDR: an Apple CgBI PNG 64x48 gives {G.image_dims(cgbi)}",
              "reach: Google serves PNG or baseline/progressive JPEG for images (the -rj suffix forces JPEG) and GIFs "
              "take a path with no size check, so in practice the gap means a silent skip, not a wrong file"]
    if cex or fails:
        first = cex[0] if cex else short(fails[0])
        verdict("COUNTEREXAMPLE", inv, f"well formed images whose size is not read; input={first}", notes)
    else:
        verdict("HELD", inv, f"header sizes read correctly (property, {sum(held.values())} cases)", notes)


# ------------------------------------------------------------------ 11 SNIFF-PREFIX

def sniff_ref(d):
    if d[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if d[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if len(d) >= 12 and d[:4] == b"RIFF" and d[8:12] == b"WEBP":
        return ".webp"
    if d[:4] == b"GIF8":
        return ".gif"
    return None


def inv_sniff(inv):
    G, r, t = gemweb, random.Random(11), Tally()
    allowed = {None, ".png", ".jpg", ".webp", ".gif"}

    def check(d):
        try:
            got = G.sniff(d)
        except Exception as e:
            return t.ck(False, f"{type(e).__name__} on {short(d[:20])}")
        t.ck(got in allowed and got == sniff_ref(d) and got == G.sniff(d[:12]), lambda: f"sniff({short(d[:16])}) = {got}")
        return got

    exhaustive = 0
    check(b"")
    for a in range(256):                            # every 1 and 2 byte input
        check(bytes([a]))
        for b in range(256):
            t.ck(G.sniff(bytes([a, b])) is None, f"2 bytes {a:02x}{b:02x} accepted")
        exhaustive += 257
    magics = [b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"RIFF\x00\x00\x00\x00WEBP", b"GIF8"]
    for m in magics:                                # every single byte substitution and every truncation
        for pos in range(len(m)):
            for v in range(256):
                check(m[:pos] + bytes([v]) + m[pos + 1:] + b"tail")
                exhaustive += 1
        for cut in range(len(m) + 1):
            check(m[:cut])
            exhaustive += 1
    alnum = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    for first in b"GR":                             # every 4 character alphanumeric start beginning with G or R
        for rest in itertools.product(alnum, repeat=3):
            d = bytes((first,) + rest) + b"....WEBP"
            got = G.sniff(d)
            t.ck((got is not None) == (d[:4] in (b"GIF8", b"RIFF")), lambda: f"{d[:4]!r} -> {got}")
            exhaustive += 1
    texts = [b"<", b"<html>", b"<!DOCTYPE html>", b"{", b'{"error":1}', b" ", b"\n", b"\t", b"\r\n", b"\xef\xbb\xbf",
             b"\xff\xfe", b"\xfe\xff", b"\xef\xbb\xbf<html>", b"\xff\xfe<\x00", b"Error", b"https://lh3.google.com/rd-gg/x"]
    for d in texts:
        t.ck(G.sniff(d + b"x" * 600) is None, f"text start {d!r} accepted")
        exhaustive += 1
    prop = 0
    for _ in range(40000):
        base = r.choice(magics + [b""]) if r.random() < .7 else b""
        d = bytearray(base + bytes(r.randrange(256) for _ in range(r.randrange(0, 20))))
        if d and r.random() < .5:
            d[r.randrange(min(len(d), 12))] = r.randrange(256)
        d = bytes(d)
        got = check(d)
        t.ck(G.sniff(d[:12] + bytes(r.randrange(256) for _ in range(5))) == got, lambda: f"tail changed result for {d[:12]!r}")
        t.ck(G.sniff(bytearray(d)) == got and G.sniff(memoryview(d)) == got, "bytearray or memoryview differs")
        prop += 1
    for s in ("", "GIF8", "\x89PNG\r\n\x1a\n", "RIFF....WEBP", "<html>", "\u65e5\u672c"):
        try:
            t.ck(G.sniff(s) is None, f"str {s!r} accepted")
        except Exception as e:
            t.ck(False, f"str {s!r} raised {type(e).__name__}")
    # the exemption written into the invariant (GIF8, RIFF) is a real hole: text that starts so is accepted
    body = b"GIF89a is not an image, sorry. " * 30
    c = Client([], lambda u: Resp(200, body))
    try:
        data, _ = run(G.download(c, "https://lh3.googleusercontent.com/gg/x", ["=d", ""], want_gif=True))
        dl = f"download(want_gif=True) accepted a {len(data)} byte text body starting 'GIF89a is not an image'"
    except Exception as e:
        dl = f"download rejected it: {e}"

    class OC(Client):
        async def _batch_execute(s, reqs):
            return RpcResp(rpc_text(["https://lh3.googleusercontent.com/gg/ORIG"]))

        async def generate_content(s, prompt, **kw):
            return Out([RawImg(with_info=False)])

    c = OC([], lambda u: Resp(200, b"GIF8: service unavailable"))
    saved, failed, _ = rq(c, ["sniffdemo"], image_type=RawImg)
    fo = (f"fetch_original saved a {Path(saved[0]).stat().st_size} byte text reply as {Path(saved[0]).suffix} for a native job "
          "(no minimum size, and no byte count check when the entry lacks size info)") if saved else f"fetch_original refused: {failed}"
    try:
        G.sniff(None)
        none = "ok"
    except Exception as e:
        none = type(e).__name__
    notes = [f"exhaustive part: {exhaustive} inputs (all 1 and 2 byte inputs, every single byte substitution and truncation "
             "of the 4 magics, every alphanumeric 4 byte start beginning with G or R, 16 text and BOM starts)",
             "the stated exemption is a real acceptance: " + dl, fo,
             "reach: needs Google to answer with a body that starts GIF8 or RIFF....WEBP; no such reply is known",
             f"outside the domain: sniff(None) -> {none}; callers pass r.content or b''"]
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    else:
        verdict("HELD", inv, f"result depends only on the first 12 bytes and equals the 4 magic prefixes "
                             f"(property, {prop} random cases plus {exhaustive} exhaustive)", notes)


# ------------------------------------------------------------------ 12 SIZE-WARN-COVERS-ALL-SIZES

def inv_size_warn(inv):
    G = gemweb
    wrong = jpeg_bytes(100, 100)
    missing, spurious, n = [], [], 0
    for aspect, row in G.RESOLUTIONS.items():
        for size in G.SIZES:
            want = G.res_str(row[size])
            for body, label in ((wrong, "jpeg"), (png_bytes(100, 100), "png")):
                c = Client(["ok"], lambda u, body=body: Resp(200, body))
                saved, failed, notes = rq(c, ["warn"], image_tool={"aspect": aspect, "format": "image"}, size=size)
                n += 1
                if not saved:
                    spurious.append((aspect, size, f"{label} not saved: {failed}"))
                elif not any(f"got 100x100, expected {want}" in x for x in notes):
                    missing.append((aspect, size, label, notes))
            right = jpeg_bytes(*row[size])
            c = Client(["ok"], lambda u, right=right: Resp(200, right))
            saved, failed, notes = rq(c, ["fine"], image_tool={"aspect": aspect, "format": "image"}, size=size)
            n += 1
            # the fake image carries no original entry, so a native run adds that one note (B05): no size warning
            if [x for x in notes if "carried no entry to ask for it" not in x] or not saved:
                spurious.append((aspect, size, notes))
        c = Client(["ok"], lambda u: Resp(200, wrong) if u.endswith("=s2048-rj") else Resp(500, b""))
        saved, failed, notes = rq(c, ["fallback"], image_tool={"aspect": aspect, "format": "image"}, size="native")
        n += 1
        if not (saved and any("2048px copy" in x for x in notes) and not any("expected" in x for x in notes)):
            spurious.append((aspect, "native fallback", notes))
    notes = [f"no warning for: {sorted({(a, s) for a, s, _, _ in missing})}",
             "cause: for a 2k job the only suffix is =s2048-rj, and line 1010 skips the check whenever used == "
             "'=s2048-rj', so a change in Google's 2k sizes is never reported",
             f"no spurious warning with correct sizes, and the native fallback skip behaves as stated: {not spurious}"]
    if missing:
        a, s, label, got = missing[0]
        verdict("COUNTEREXAMPLE", inv, f"every 2k job skips the size check; input=aspect {a}, size {s}, a 100x100 {label} "
                                       f"(expected {G.res_str(G.RESOLUTIONS[a][s])}) was saved with notes={got}", notes)
    elif spurious:
        verdict("COUNTEREXAMPLE", inv, f"input={short(spurious[0])}", notes)
    else:
        verdict("PROVED", inv, f"wrong sizes are reported for every aspect and size (exhaustive, {n} cases)", notes)


# ------------------------------------------------------------------ 13 COOKIE-HEADER-SHAPE

def inv_cookie_header(inv):
    G, r, t = gemweb, random.Random(13), Tally()
    P = G.parse_cookie_header
    tokens = ["a", "b", "c", "SID", "=", "=", ";", ";", "; ", " ", "\t", "\n", "\r", "cookie:", "Cookie: ", "COOKIE:",
              "\x1f", "\x00", "\u00a0", "\u2003", "\ufeff", "\"", "'", ",", "\u00e9", "==", ";;", "K", "\u212a"]
    fix_fail, ctl = [], None
    N = 40000
    for _ in range(N):
        raw = "".join(r.choice(tokens) for _ in range(r.randrange(0, 14)))
        try:
            d = P(raw)
        except Exception as e:
            t.ck(False, f"{type(e).__name__} on {raw!r}")
            continue
        ok = isinstance(d, dict) and all(
            isinstance(k, str) and isinstance(v, str) and k and v and k == k.strip() and v == v.strip()
            and "=" not in k and ";" not in k and ";" not in v for k, v in d.items())
        t.ck(ok, lambda: f"shape broken: {raw!r} -> {d!r}")
        again = P("; ".join(k + "=" + v for k, v in d.items()))
        if again != d:
            fix_fail.append((raw, d, again))
        if ctl is None and any(ch in k + v for k, v in d.items() for ch in "\r\n\x00"):
            ctl = (raw, d)
    for _ in range(3000):                           # prefix removed once, last duplicate wins
        pairs = [(r.choice(["a", "b", "SID", "x-y"]), r.choice(["1", "v=w", "z z", "q"])) for _ in range(r.randrange(1, 6))]
        body = "; ".join(k + "=" + v for k, v in pairs)
        t.ck(P(body) == dict(pairs), lambda: f"last wins broken for {body!r}")
        for prefix in ("cookie:", "Cookie: ", "COOKIE:\t", "  cOoKiE:   "):
            t.ck(P(prefix + body) == dict(pairs), lambda: f"prefix {prefix!r} not removed for {body!r}")
    t.ck(P("cookie: cookie: a=b") == {"a": "b"} and P("cookie:cookie:a=b") == {"a": "b"},
         "a repeated 'cookie:' label is not removed completely")
    only_prefix = all(next(iter(d)).lower().startswith("cookie:") for _, d, _ in fix_fail)
    try:
        P(None)
        none = "ok"
    except Exception as e:
        none = type(e).__name__
    notes = [f"shape (keys non-empty, stripped, no '=' or ';'; values non-empty, stripped, no ';'), prefix removal and "
             f"last-duplicate-wins held on {t.n} checks",
             f"fixpoint failures: {len(fix_fail)} of {N}; all have a first name starting with 'cookie:': {only_prefix}"]
    if ctl:
        notes.append(f"not guaranteed: control characters survive into names and values, for example {short(ctl[0], 40)} -> "
                     f"{short(ctl[1], 60)} (then saved to cookies.json)")
    notes.append(f"outside the domain: parse_cookie_header(None) -> {none}")
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    elif fix_fail:
        small = min(fix_fail, key=lambda x: len(x[0]))
        notes.append("reach: harmless in practice, ':' is not legal in a cookie name (RFC 6265 token), so it needs a "
                     "header pasted with the 'cookie:' label twice")
        verdict("COUNTEREXAMPLE", inv, "the fixpoint sub-claim fails when the first name itself starts with 'cookie:'; "
                                       f"input=parse_cookie_header('cookie:cookie:a=b') -> {P('cookie:cookie:a=b')}, re-parsed "
                                       f"-> {P('cookie:a=b')}; smallest random hit {short(small[0], 50)}", notes)
    else:
        verdict("HELD", inv, f"shape and fixpoint (property, {N} cases)", notes)


# ------------------------------------------------------------------ 14 COOKIE-NO-EMPTY-NAMES

def inv_cookie_names(inv):
    G, r = gemweb, random.Random(14)
    names = ["", " ", "\t", "a", "SID", " b ", "__Secure-1PSID"]
    values = ["v", "", " ", "w w"]
    fdir = TMP / "cookiefiles"
    fdir.mkdir(exist_ok=True)
    hits, n = {}, 0

    def bad_names(d):
        return [k for k in d if not (isinstance(k, str) and k.strip())]

    def make(kind):
        items = [(r.choice(names), r.choice(values)) for _ in range(r.randrange(1, 4))]
        if kind == "flat dict":
            return json.dumps(dict(items))
        if kind == "cookies dict":
            return json.dumps({"cookies": dict(items)})
        if kind in ("export list", "cookies list"):
            lst = [{"name": k, "value": v, "domain": ".google.com"} for k, v in items]
            return json.dumps(lst if kind == "export list" else {"cookies": lst})
        if kind == "raw header":
            return "; ".join(f"{k}={v}" for k, v in items)
        if kind == "powershell":
            return "\n".join(f'$session.Cookies.Add((New-Object System.Net.Cookie("{k}", "{v}", "/", ".google.com")))'
                             for k, v in items)
        return "curl 'https://gemini.google.com/app' -H 'cookie: " + "; ".join(f"{k}={v}" for k, v in items) + "'"

    kinds = ["flat dict", "cookies dict", "export list", "cookies list", "raw header", "powershell", "curl"]
    for i in range(7000):
        kind = kinds[i % len(kinds)]
        text = make(kind)
        outs = [("parse_cookie_text", G.parse_cookie_text(text)), ("parse_copied_request", G.parse_copied_request(text))]
        if i < 350:
            path = fdir / f"c{i}.txt"
            path.write_text(text, encoding="utf-8")
            outs.append(("parse_cookie_file", G.parse_cookie_file(path)))
        for fn, d in outs:
            n += 1
            if bad_names(d):
                key = (fn, kind)
                if key not in hits or len(text) < len(hits[key][0]):
                    hits[key] = (text, d)
    fixed = ['{"": "v", "a": "b"}', '[{"name": "", "value": "v", "domain": ".google.com"}]', 'System.Net.Cookie(" ", "v"']
    fixed_out = [f"{short(x, 70)} -> {G.parse_cookie_text(x)!r}" for x in fixed]
    # such an entry passes the REQUIRED check and is written to cookies.json
    cookies = G.parse_cookie_text('{"": "v", "__Secure-1PSID": "p", "__Secure-1PSIDTS": "t"}')
    saved_ok = not [k for k in G.REQUIRED if k not in cookies]
    G.save_cookies_file(cookies)
    on_disk = json.loads(G.COOKIES.read_text(encoding="utf-8"))["cookies"]
    G.COOKIES.unlink()
    clean = sorted({k for k in kinds} - {kind for _, kind in hits})
    notes = [f"branches that let an empty or blank name through: {sorted({kind for _, kind in hits})}; clean branches: {clean}"]
    notes += fixed_out
    notes.append(f"passes the REQUIRED check ({saved_ok}) and is written: cookies.json then holds names {sorted(on_disk)!r}")
    notes.append("reach: a browser export that lists a nameless cookie (they exist, '=value' cookies) or a hand edited "
                 "file; what the library sends for an empty name was not checked")
    if hits:
        fn, kind = min(hits, key=lambda k: len(hits[k][0]))
        text, d = hits[(fn, kind)]
        verdict("COUNTEREXAMPLE", inv, f"empty cookie name accepted by {fn} ({kind}); input={short(text, 80)} -> {short(d, 60)}",
                notes)
    else:
        verdict("HELD", inv, f"no empty names (property, {n} cases)", notes)


# ------------------------------------------------------------------ 15 COOKIE-TEXT-TOTAL

def inv_cookie_text_total(inv):
    G, r = gemweb, random.Random(15)
    P = G.parse_cookie_text
    pieces = ['{', '}', '[', ']', '"', ':', ',', 'cookies', 'name', 'value', 'domain', '.google.com', 'null', 'true', '1',
              'a=b', '; ', 'cookie: ', 'curl ', "-H '", '-b "', 'System.Net.Cookie("', '", "', '")', '^', '`', '\\', '\n',
              ' ', '\ufeff', '\x00', '\u00e9', '\\ud800', '1e999', '-', 'NaN', "'", '$', 'curl.exe ', 'SID']
    structured = [lambda: json.dumps(r.choice([None, 1, "x", [], {}, [1, "a", None], {"cookies": None}, {"cookies": 5},
                                               {"cookies": [None, 1, {"name": 1, "value": "v"}, {"name": "a"}]},
                                               {"a": 1, "b": None, "c": "v"}, [{"name": "a", "value": "b", "domain": 5}],
                                               [{"name": "a", "value": "b", "host": ["x"]}]])),
                  lambda: "".join(r.choice(pieces) for _ in range(r.randrange(0, 25)))]
    bad, n = [], 0
    for i in range(25000):
        text = r.choice(structured)()
        n += 1
        try:
            d = P(text)
        except BaseException as e:
            bad.append((text, f"{type(e).__name__}: {e}"))
            continue
        if not (isinstance(d, dict) and all(isinstance(k, str) and isinstance(v, str) and v for k, v in d.items())):
            bad.append((text, f"returned {d!r}"))
    hostile = {"NUL": "\x00", "6000 digit integer": "9" * 6000, "lone surrogate escape": '{"a": "\\ud800"}',
               "1 MB of 'a='": "a=" * 500000, "200 KB of '{\"a\":'": '{"a":' * 40000, "100000 x '['": "[" * 100000}
    hostile_out = {}
    for label, text in hostile.items():
        n += 1
        try:
            hostile_out[label] = f"ok ({len(P(text))} cookies)"
        except BaseException as e:
            hostile_out[label] = type(e).__name__
    lo, hi = 1, 100000                              # smallest run of '[' that raises
    try:
        P("[" * hi)
        hi = None
    except RecursionError:
        while lo < hi:
            mid = (lo + hi) // 2
            try:
                P("[" * mid)
                lo = mid + 1
            except RecursionError:
                hi = mid
    timing = []
    for N in (2000, 4000, 8000):                    # '\s*(.*?)' at line 110 overlaps on whitespace
        t = time.perf_counter()
        G.parse_copied_request("curl -H 'cookie:" + " " * N)
        timing.append(time.perf_counter() - t)
    est = timing[-1] * (190000 / 8000) ** 2
    notes = [f"random texts: {len(bad)} failures in 25000",
             "hostile inputs: " + "; ".join(f"{k} -> {v}" for k, v in hostile_out.items())]
    if hi:
        notes.append(f"smallest failing input found: '[' * {hi} ({hi} bytes) raises RecursionError from json.loads, which is not "
                     "a ValueError, so the except at line 123 misses it")
        notes.append("reach: set-cookie --file or --clipboard ends in a traceback; in cookie-ui (body up to 200000 bytes, "
                     "token needed) the handler dies without a JSON reply, by reading lines 235 to 253, not run here "
                     "(no sockets in this pass)")
    notes.append(f"slow path, not an exception: \"curl -H 'cookie:\" + N spaces takes {timing[0]:.3f}s, {timing[1]:.3f}s, "
                 f"{timing[2]:.3f}s for N = 2000, 4000, 8000 (quadratic, the '\\s*(.*?)' pair at line 110); extrapolated to "
                 f"the 200000 byte cookie-ui limit: about {est:.0f}s of CPU")
    if bad or hi:
        first = bad[0] if bad else ("[" * 12 + "...", "RecursionError")
        verdict("COUNTEREXAMPLE", inv, f"parse_cookie_text raises RecursionError on deeply nested JSON; "
                                       f"input='[' * {hi if hi else '?'}" + (f"; random failure {short(first, 120)}" if bad else ""),
                notes)
    else:
        verdict("HELD", inv, f"never raises, dict[str,str] with non-empty values (property, {n} cases)", notes)


# ------------------------------------------------------------------ 16 COOKIE-DOMAIN-FILTER

def inv_cookie_domain(inv):
    G, r = gemweb, random.Random(16)
    domains = ["google.com", ".google.com", "gemini.google.com", ".accounts.google.com", "GOOGLE.COM", "notgoogle.com",
               "evilgoogle.com", "xgoogle.com", "my-google.com", "google.com.evil.example", "google.co.uk", "youtube.com",
               "", None, "MISSING", "google.com.", " .google.com", "googleXcom", "com", ".com", 0, "a.b.google.com"]

    def is_google(d):
        if d == "MISSING" or not d:                 # no usable domain (missing, null, empty, 0): accepted
            return True
        if not isinstance(d, str):
            return False
        d = d.lower()
        d = d[1:] if d.startswith(".") else d
        return d == "google.com" or d.endswith(".google.com")

    wrong, n = {}, 0
    for _ in range(4000):
        items, expect = [], {}
        for i in range(r.randrange(1, 5)):
            dom = r.choice(domains)
            item = {"name": f"n{i}", "value": f"v{i}"}
            if dom != "MISSING":
                item[r.choice(["domain", "domain", "host"])] = dom
            items.append(item)
            if is_google(dom):
                expect[item["name"]] = item["value"]
        got = G.parse_cookie_text(json.dumps(r.choice([items, {"cookies": items}])))
        n += 1
        for item in items:
            dom = item.get("domain", item.get("host", "MISSING"))
            if (item["name"] in got) != (item["name"] in expect):
                wrong.setdefault(repr(dom), "kept" if item["name"] in got else "dropped")
    kept_bad = {k: v for k, v in wrong.items() if v == "kept"}
    dropped = {k: v for k, v in wrong.items() if v == "dropped"}
    # the same rule with both fields present: an unusable domain falls back to the host field, a usable one wins
    both = []
    for dom, host, keep in ((None, ".google.com", True), ("", ".google.com", True), (None, None, True), ("", "", True),
                            (None, "evil.example", False), ("", "notgoogle.com", False), (".google.com", "evil.example", True),
                            ("evil.example", ".google.com", False), (0, "gemini.google.com", True), ([], None, True),
                            (5, ".google.com", False), (["x"], ".google.com", False)):
        text = json.dumps([{"name": "a", "value": "b", "domain": dom, "host": host}])
        n += 1
        if ("a" in G.parse_cookie_text(text)) != keep:
            both.append(f"domain={dom!r} host={host!r}: {'dropped' if keep else 'kept'}")
    export = json.dumps([{"name": "__Secure-1PSID", "value": "p", "domain": None, "host": ".google.com"},
                         {"name": "__Secure-1PSIDTS", "value": "t", "domain": "", "host": ".google.com"},
                         {"name": "SID", "value": "s", "domain": None}])
    if G.parse_cookie_text(export) != {"__Secure-1PSID": "p", "__Secure-1PSIDTS": "t", "SID": "s"}:
        both.append(f"an export with null or empty domain fields lost cookies: {G.parse_cookie_text(export)}")
    small = '[{"name":"a","value":"b","domain":"xgoogle.com"}]'
    clash = json.dumps([{"name": "__Secure-1PSID", "value": "REAL", "domain": ".google.com"},
                        {"name": "__Secure-1PSID", "value": "OTHER", "domain": "notgoogle.com"}])
    nofilter = [G.parse_cookie_text('{"a": "b"}'), G.parse_cookie_text("a=b"),
                G.parse_cookie_text('curl "https://evil.example/" -H "cookie: a=b"')]
    notes = [f"kept although not google.com or a subdomain: {sorted(kept_bad)}",
             f"dropped although a google.com name by the model: {sorted(dropped)} (trailing dot or stray space, harmless)",
             f"a look-alike domain overwrites the real cookie: {short(clash, 150)} -> {G.parse_cookie_text(clash)}",
             f"no domain filter at all in the dict, header and cURL branches (they carry no domain): {nofilter}",
             "reach: a whole-browser JSON export that includes a site whose domain merely ends in 'google.com', or items "
             "with no domain field; a single-site export from gemini.google.com is unaffected"]
    notes.append(f"domain and host both given, or a null / empty domain: {both or 'follows the one rule'}")
    if kept_bad:
        verdict("COUNTEREXAMPLE", inv, f"suffix test without a dot boundary (line 135); input={small} -> "
                                       f"{G.parse_cookie_text(small)}", notes)
    elif dropped or both:
        verdict("COUNTEREXAMPLE", inv, f"a google.com item is dropped: an item with no usable domain (missing, null "
                                       f"or empty) must fall back to its host field, else count as Google's; "
                                       f"input={short((sorted(dropped), both), 300)}", notes)
    else:
        verdict("HELD", inv, f"only google.com items kept, and every one of them: an item with no usable domain "
                             f"(missing, null or empty) falls back to its host field, else counts as Google's "
                             f"(property, {n} cases)", notes)


# ------------------------------------------------------------------ 17 FINGERPRINT-TOTAL

def inv_fingerprint(inv):
    G, r, t = gemweb, random.Random(17), Tally()
    t.ck(G.fingerprint({}) == "e3b0c442", "fingerprint({}) changed")
    chars = "abcXYZ019-_./\u00e9\u65e5 \t"
    for _ in range(5000):
        psid = "".join(r.choice(chars) for _ in range(r.randrange(1, 30)))
        text = r.choice([
            lambda: json.dumps({"__Secure-1PSID": psid, "x": "y"}),
            lambda: f"a=b; __Secure-1PSID={psid}; c=d",
            lambda: json.dumps([{"name": "__Secure-1PSID", "value": psid, "domain": ".google.com"}]),
            lambda: f'System.Net.Cookie("__Secure-1PSID", "{psid}", "/", ".google.com")',
            lambda: "other=1"])()
        d = G.parse_cookie_text(text)
        try:
            fp = G.fingerprint(d)
        except Exception as e:
            t.ck(False, f"{type(e).__name__} for parser output of {text!r}")
            continue
        want = hashlib.sha256(d.get("__Secure-1PSID", "").encode()).hexdigest()[:8]
        t.ck(re.fullmatch(r"[0-9a-f]{8}", fp) and fp == want == G.fingerprint(dict(d, extra="zzz"))
             == G.fingerprint({"__Secure-1PSID": d.get("__Secure-1PSID", "")}), f"fingerprint {fp} for {text!r}")
    text = '{"__Secure-1PSID":"\\ud800"}'
    d = G.parse_cookie_text(text)
    try:
        G.fingerprint(d)
        sur = None
    except Exception as e:
        sur = f"{type(e).__name__}: {e}"
    # the same through set-cookie --file: the file is saved first, then the fingerprint line crashes
    src = TMP / "surrogate_export.json"
    src.write_text('{"__Secure-1PSID":"\\ud800","__Secure-1PSIDTS":"t"}', encoding="utf-8")
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            G.set_cookie(from_file=str(src))
        flow = "returned normally"
    except BaseException as e:
        flow = f"{type(e).__name__} after printing {short(buf.getvalue().strip().splitlines()[-1:], 60)}"
    wrote = G.COOKIES.exists()
    G.COOKIES.unlink(missing_ok=True)
    try:
        G.fingerprint({"__Secure-1PSID": 5})
        nonstr = "ok"
    except Exception as e:
        nonstr = type(e).__name__
    notes = [f"8 lowercase hex, deterministic, depends only on __Secure-1PSID: held on {t.n} checks over parser outputs",
             f"set_cookie(from_file=...) with that value: {flow}; cookies.json was already written: {wrote}",
             "reach: needs a JSON export whose session cookie holds the escape \\ud800 (a corrupt export); real cookie values "
             "are ASCII. The header, cURL and PowerShell inputs cannot carry a lone surrogate when read from a UTF-8 file",
             f"non-str value from a hand edited cookies.json -> {nonstr} (doctor catches it at line 1229)"]
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    elif sur:
        verdict("COUNTEREXAMPLE", inv, f"fingerprint raises on a parser output holding a lone surrogate; input="
                                       f"fingerprint(parse_cookie_text({text!r})) -> {short(sur, 90)}", notes)
    else:
        verdict("HELD", inv, f"total on parser outputs (property, {t.n} cases)", notes)


# ------------------------------------------------------------------ 18 COPIED-REQUEST-ROUNDTRIP

def render_bash(d, flag="-H"):
    cookie = "; ".join(f"{k}={v}" for k, v in d.items())
    part = f"  -H 'cookie: {cookie}' \\\n" if flag == "-H" else f"  -b '{cookie}' \\\n"
    return ("curl 'https://gemini.google.com/app' \\\n  -H 'accept: text/html,*/*;q=0.8' \\\n"
            "  -H 'accept-language: en-US,en;q=0.9' \\\n" + part
            + "  -H 'user-agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)'")


def cmd_escape(s):
    """DevTools 'Copy as cURL (cmd)' escaping, as remembered from the Chrome source (not checked live)."""
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    s = re.sub(r"[^a-zA-Z0-9\s_\-:=+~'/.,?;()*`]", lambda m: "^" + m.group(0), s)
    s = re.sub(r"%(?=[a-zA-Z0-9_])", "%^", s)
    return '^"' + s + '^"'


def render_cmd(d):
    cookie = "; ".join(f"{k}={v}" for k, v in d.items())
    return ("curl " + cmd_escape("https://gemini.google.com/app") + " ^\n  -H " + cmd_escape("accept: text/html,*/*;q=0.8")
            + " ^\n  -H " + cmd_escape("cookie: " + cookie) + " ^\n  -H "
            + cmd_escape("user-agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)"))


def ps_escape(s):
    return '"' + re.sub(r'[`$"]', lambda m: "`" + m.group(0), s) + '"'


def render_ps(d):
    lines = ["$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession",
             '$session.UserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"']
    lines += [f'$session.Cookies.Add((New-Object System.Net.Cookie({ps_escape(k)}, {ps_escape(v)}, "/", ".google.com")))'
              for k, v in d.items()]
    lines += ['Invoke-WebRequest -UseBasicParsing -Uri "https://gemini.google.com/app" `', "-WebSession $session `",
              '-Headers @{', '"accept"="text/html,*/*;q=0.8"', "}"]
    return "\n".join(lines)


def inv_copied_request(inv):
    G, r = gemweb, random.Random(18)
    name_chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
    octets = [chr(c) for c in range(0x21, 0x7F) if chr(c) not in " \",;\\'`^"]   # cookie-octet minus quotes, backtick, caret
    renderers = {"bash -H": render_bash, "bash -b": lambda d: render_bash(d, "-b"), "cmd": render_cmd, "powershell": render_ps}
    fails, n = {}, 0
    for _ in range(3000):
        d = {}
        for _ in range(r.randrange(1, 8)):
            d["".join(r.choice(name_chars) for _ in range(r.randrange(1, 12)))] = \
                "".join(r.choice(octets) for _ in range(r.randrange(1, 40)))
        for label, render in renderers.items():
            text = render(d)
            n += 1
            got, got2 = G.parse_copied_request(text), G.parse_cookie_text(text)
            if got != d or got2 != d:
                fails.setdefault(label, (d, got))
    neither = 0
    families = [lambda: json.dumps({"a": "b", "c": "d"}), lambda: "a=b; c=d", lambda: "cookie: a=b",
                lambda: "xcurl 'https://x' -H 'cookie: a=b'", lambda: "CURL -b 'a=b'", lambda: "curl",
                lambda: "curlish -b 'a=b'", lambda: "", lambda: "System.Net.Cookie(a, b)",
                lambda: "".join(r.choice("ab=; -Hcurl\"'") for _ in range(r.randrange(20)))]
    bad_neither = []
    for _ in range(4000):
        text = r.choice(families)()
        if re.search(r'System\.Net\.Cookie\("[^"]+",\s*"', text) or re.match(r"\s*curl(\.exe)?\s", text):
            continue
        neither += 1
        if G.parse_copied_request(text) != {}:
            bad_neither.append(text)
    prec = [G.parse_cookie_text('["System.Net.Cookie(",",","x"]') == {",": ","},                 # copied request before JSON
            G.parse_cookie_text('curl -H "cookie: a=1" ; b=2') == {"a": "1"},                    # copied request before raw header
            G.parse_cookie_text('{"k": "v"}') == {"k": "v"} and G.parse_cookie_text("k=v") == {"k": "v"}]
    # outside the stated character set: what the notes asked to probe (rendering per the same DevTools model)
    probes = []
    base = {"A": "1", "__Secure-1PSID": "p", "__Secure-1PSIDTS": "t"}
    for ch, label in (('"', "double quote"), ("`", "backtick"), ("$", "dollar"), ("^", "caret"), ("%", "percent")):
        d = dict(base, Q=f"x{ch}y", Z="last")
        res = []
        for fmt, render in renderers.items():
            got = G.parse_copied_request(render(d))
            res.append(f"{fmt}: " + ("ok" if got == d else f"Q={got.get('Q')!r}, {len(got)} of {len(d)} cookies"))
        probes.append(f"value with a {label}: " + "; ".join(res))
    ansi = ("curl 'https://gemini.google.com/app' \\\n  -H $'cookie: A=1; __Secure-1PSID=p; __Secure-1PSIDTS=t; Z=a\\041b' \\\n"
            "  -H 'user-agent: x'")
    got = G.parse_cookie_text(ansi)
    probes.append("bash cURL in $'...' form (what DevTools emits when a header holds ! or a single quote, from memory): "
                  f"parse_copied_request -> {G.parse_copied_request(ansi)}, so parse_cookie_text falls through to the raw header "
                  f"parser and returns {len(got)} entries, REQUIRED present: {all(k in got for k in G.REQUIRED)}, first name "
                  f"{short(next(iter(got)), 60)}")
    url_b = "curl 'https://gemini.google.com/app?q=--cookie \"a=b\"' -b 'real=1'"
    probes.append(f"'--cookie \"..\"' inside the URL wins over the real -b: {short(url_b, 80)} -> {G.parse_copied_request(url_b)}")
    notes = [f"round trip exact for {n} rendered requests (bash -H, bash -b, cmd, PowerShell; {n // 4} random cookie sets)",
             f"neither PowerShell nor curl -> {{}}: {neither} texts, failures {len(bad_neither)}",
             f"precedence copied request, then JSON, then raw header: {all(prec)}",
             "the cmd and PowerShell renderers follow DevTools escaping as I remember it; they were not compared with a live Chrome"]
    notes += ["outside the stated charset, " + p for p in probes]
    if fails or bad_neither or not all(prec):
        label = next(iter(fails), None)
        first = f"{label}: {short(fails[label], 200)}" if label else short(bad_neither[:1] or prec)
        verdict("COUNTEREXAMPLE", inv, f"input={first}", notes)
    else:
        verdict("HELD", inv, f"all three DevTools formats round trip within the stated charset (property, {n + neither} cases)",
                notes)


# ------------------------------------------------------------------ 19 SIMILARITY-METRIC

def inv_similarity(inv):
    G, r, t = gemweb, random.Random(19), Tally()
    S = G.similarity
    for _ in range(5000):
        a = "".join(r.choice("ab c\n,.") for _ in range(r.randrange(0, 40)))
        b = "".join(r.choice("ab c\n,.") for _ in range(r.randrange(0, 40)))
        s = S(a, b)
        t.ck(isinstance(s, float) and 0.0 <= s <= 1.0 and S(a, a) == 1.0, f"range or identity: {a!r} {b!r} {s}")
    strs = [""] + ["".join(p) for k in range(1, 5) for p in itertools.product("abc", repeat=k)]
    asym, pairs = None, 0
    for a in strs:                                  # symmetry: every pair of strings over {a,b,c}, length <= 4
        for b in strs:
            if a < b:
                pairs += 1
                x, y = S(a, b), S(b, a)
                if x != y and (asym is None or (len(a) + len(b), a, b) < asym[0]):
                    asym = ((len(a) + len(b), a, b), x, y)
    words = ("a quiet harbor at dawn with wooden fishing boats tied along the pier and gulls circling over still water "
             "while mist lifts from the far hills and a single lantern glows near the nets and ropes stacked beside "
             "weathered crates under a pale orange sky with long reflections and soft film grain in muted natural colors "
             "shot on a wide lens from a low angle near the wet stones of the quay").split()
    low, worst, shortest = 0, None, None
    for _ in range(600):
        k = r.randrange(35, 180)
        w = [r.choice(words) for _ in range(k)]
        a = " ".join(w)
        w2 = list(w)
        w2[r.randrange(k)] = "bird"
        b = " ".join(w2)
        s, ref = S(a, b), difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
        if s < 0.9:
            low += 1
            if shortest is None or len(a) < len(shortest[2]):
                shortest = (s, ref, a, b)
        if worst is None or s < worst[0]:
            worst = (s, ref, len(a))
    base = "red blue " * 30                        # 270 characters, every character is 'popular'
    changed = "green" + base[3:]                   # first word replaced
    s500, ref500 = S(base, changed), difflib.SequenceMatcher(None, base, changed, autojunk=False).ratio()
    short_score = S(base[:198], changed[:200])
    notes = [f"range 0..1 and similarity(a,a) == 1.0 held on {t.n} random pairs",
             f"symmetry: {pairs} pairs over {{a,b,c}} with length <= 4 checked exhaustively"]
    if asym:
        (_, a, b), x, y = asym
        notes.append(f"not symmetric: similarity({a!r}, {b!r}) = {x:.3f} but similarity({b!r}, {a!r}) = {y:.3f} "
                     "(difflib matching is order dependent)")
    notes.append(f"smallest synthetic case: similarity('red blue ' * 30, the same with the first word 'green') = {s500:.3f} "
                 f"for two strings of about 270 characters that differ in one word (autojunk=False gives {ref500:.3f}); cut to "
                 f"198 characters the same pair scores {short_score:.3f}: the collapse starts at 200 characters, and everything "
                 "after the first difference is lost unless a rare character anchors it")
    notes.append(f"natural prompts: one word replaced in 600 random English prompts of 180 to 1100 characters: {low} score "
                 f"below 0.90, worst {worst[0]:.3f} at {worst[2]} characters (autojunk=False gives {worst[1]:.3f})")
    if shortest:
        notes.append(f"shortest natural failure: {len(shortest[2])} characters, score {shortest[0]:.3f} (autojunk=False "
                     f"{shortest[1]:.3f}), prompt starts {short(shortest[2][:70])}")
    notes.append("cause: difflib's autojunk heuristic (on by default) drops characters that make up more than 1% of a "
                 "string of 200+ characters, which is every common letter. Reach: --verify and the MCP verify text report "
                 "'rendered prompt N% identical to yours' far too low for exactly the long --direct prompts it is meant for")
    notes.append(f"similarity('  ', None) = {S('  ', None)} (both empty after strip); line 1023 never passes None")
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    elif s500 < 0.95 or low:
        verdict("COUNTEREXAMPLE", inv, f"the score collapses for prompts of 200+ characters; "
                                       f"input=similarity('red blue ' * 30, 'green' + ('red blue ' * 30)[3:]) -> {s500:.3f} "
                                       f"(autojunk=False: {ref500:.3f})", notes)
    elif asym:
        verdict("KNOWN-LIMIT", inv, "range, identity and long prompts hold; symmetry is not promised (difflib matches "
                                    f"in order): similarity({asym[0][1]!r}, {asym[0][2]!r}) = {asym[1]:.3f}, swapped {asym[2]:.3f}",
                notes)
    else:
        verdict("HELD", inv, f"metric properties (property, {t.n + pairs + 600} cases)", notes)


# ------------------------------------------------------------------ 20 TURN-WALKERS

def ref_gif(node):
    out, stack = [], [node]
    while stack:
        n = stack.pop()
        if isinstance(n, list):
            if len(n) > 11 and n[11] == "image/gif" and isinstance(n[3], str) and n[3].startswith("https://"):
                out.append(n[3])
            stack.extend(reversed(n))
    return out


def ref_rendered(node):
    tag, out, stack = ", AI generated", [], [node]
    while stack:
        n = stack.pop()
        if isinstance(n, list):
            stack.extend(reversed(n))
        elif isinstance(n, str) and n.endswith(tag) and len(n) - len(tag) > 3:
            out.append(n[:len(n) - len(tag)])
    return out


def inv_turn_walkers(inv):
    G, r, t = gemweb, random.Random(20), Tally()
    leaves = [None, 0, 1.5, True, "", "abc", "abc, AI generated", "abcd, AI generated", "a long prompt here, AI generated",
              ", AI generated", "x, AI generated, AI generated", "abcd, AI generated ", "ABCD, ai generated", "image/gif",
              "https://lh3.googleusercontent.com/gg/leaf"]

    def gif_entry():
        n = r.choice([4, 11, 12, 12, 13, 14])
        e = [r.choice([None, 1, "x", "image/gif", [r.choice(leaves)]]) for _ in range(n)]
        e[3] = r.choice(["https://lh3.googleusercontent.com/gg/a", "https://evil.example/x", "http://plain/x",
                         "HTTPS://UP/x", None, 5, ["https://nested/x"], "https://b/dup", "https://b/dup"])
        if n > 11:
            e[11] = r.choice(["image/gif", "image/gif", "image/gif", "image/png", "IMAGE/GIF", None, ["image/gif"]])
        return e

    def tree(depth=0):
        x = r.random()
        if depth > 6 or x < 0.3:
            return r.choice(leaves)
        if x < 0.4:
            return {"k": tree(depth + 1), "gif": gif_entry(), "p": "inside a dict, AI generated"}
        if x < 0.6:
            return gif_entry()
        return [tree(depth + 1) for _ in range(r.randrange(0, 5))]

    found_gif = found_txt = in_dict = 0
    for _ in range(6000):
        node = json.loads(json.dumps(tree()))
        try:
            g, p = list(G._gif_urls(node)), list(G._rendered_prompts(node))
        except Exception as e:
            t.ck(False, f"{type(e).__name__} on {short(node)}")
            continue
        t.ck(g == ref_gif(node) and all(type(x) is str for x in g), lambda: f"_gif_urls differs on {short(node)}")
        t.ck(p == ref_rendered(node) and all(type(x) is str for x in p), lambda: f"_rendered_prompts differs on {short(node)}")
        found_gif += len(g)
        found_txt += len(p)
    for scalar in (None, 5, "abcd, AI generated", "x", {}, {"a": [1]}, []):
        t.ck(list(G._gif_urls(scalar)) == ref_gif(scalar) and list(G._rendered_prompts(scalar)) == ref_rendered(scalar),
             f"scalar {scalar!r}")
    hidden = {"x": [None] * 3 + ["https://in.dict/x"] + [None] * 7 + ["image/gif"]}
    t.ck(list(G._gif_urls([hidden])) == [], "dicts are descended")

    def deep(n):
        return json.loads("[" * n + "]" * n)

    def breaks(n):
        node = deep(n)
        try:
            list(G._gif_urls(node))
            list(G._rendered_prompts(node))
            return False
        except RecursionError:
            return True

    def json_breaks(n):
        try:
            deep(n)
            return False
        except RecursionError:
            return True

    def first_true(pred, lo, hi):
        if not pred(hi):
            return None
        while lo < hi:
            mid = (lo + hi) // 2
            if pred(mid):
                hi = mid
            else:
                lo = mid + 1
        return hi

    json_limit = first_true(json_breaks, 10, 200000)
    limit = first_true(breaks, 10, (json_limit or 200001) - 1)
    # no host allowlist on the GIF path: a tagged entry with any https host is fetched through the signed-in client
    turn = [[None, None, None, "https://evil.example/x", None, None, None, None, None, None, None, "image/gif"]]

    class GC(Client):
        async def generate_content(s, prompt, **kw):
            return Out([], "", "c_gif")

        async def _batch_execute(s, reqs):
            return RpcResp(rpc_text(turn))

    c = GC([], lambda u: Resp(200, b"GIF89a" + bytes(700)))
    saved, failed, _ = rq(c, ["gifhost"], image_tool={"aspect": None, "format": "gif"})
    notes = [f"both walkers equal an independent iterative reference on 6000 random nested values "
             f"({found_gif} GIF links and {found_txt} tagged prompts found; dicts are not descended, duplicates kept)",
             f"depth bound: the walkers raise RecursionError from nesting depth {limit} on (one generator frame per level) "
             f"while json.loads parses up to depth {(json_limit or 0) - 1}, so the bound is real; both callers catch the error "
             "(line 831 retries until the GIF deadline, line 1020 adds a note)" if limit else
             "depth bound: no RecursionError below the depth json.loads itself accepts",
             f"observed, GIF path has no host allowlist: turn data naming https://evil.example/x made the client request "
             f"{[u for u in c._live_client.urls if 'evil' in u][:1]} and save {len(saved)} file (fetch_original restricts hosts at "
             "line 910, the GIF path does not). Whether the HTTP client would attach Google cookies to that host was not checked; "
             "the entry must come from Google's own turn data, a prompt string cannot create it",
             "not verified (needs live turn data): rendered_prompt takes the FIRST tagged string, so a user prompt that itself "
             "ends with ', AI generated' could match its own echo"]
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    else:
        verdict("HELD", inv, f"walkers match the reference and never raise below the depth bound (property, {t.n} cases)", notes)


# ------------------------------------------------------------------ MCP subprocess harness

MCP_DRIVER = r'''
import asyncio, sys
sys.path.insert(0, r"@GEMWEB_DIR@")
import gemweb
mode = set(sys.argv[1].split(","))
class StubPool:
    def __init__(self, size=4):
        self.clients, self.started_psid, self.last_used = [], None, 0.0
    async def start(self, eager=False):
        print("POOL-START", file=sys.stderr, flush=True)
        print("NOISE-PRINTED-WITH-PRINT", flush=True)
        if "slow" in mode:
            await asyncio.sleep(0.6)
        if "poolok" in mode:
            return self
        raise RuntimeError("stub pool: no network in tests")
    async def close(self):
        pass
gemweb.Pool = StubPool
if "genok" in mode or "gencancel" in mode:
    async def fake_generate_jobs(jobs, out, *a, **k):
        print("GENERATE-RAN jobs=%d" % len(jobs), file=sys.stderr, flush=True)
        if "gencancel" in mode:
            raise asyncio.CancelledError()
        return (["x.png"], [], [])
    gemweb.generate_jobs = fake_generate_jobs
gemweb.JOB_TIMEOUT = gemweb.MCP_EXIT_WAIT = 8
sys.exit(gemweb.mcp_serve())
'''
MCP_DRIVER = MCP_DRIVER.replace("@GEMWEB_DIR@", GEMWEB_DIR)


def mcp_run(stdin_bytes, mode="plain", timeout=90):
    try:
        p = subprocess.run([sys.executable, "-I", "-c", MCP_DRIVER, mode], input=stdin_bytes, capture_output=True,
                           timeout=timeout, env=CHILD_ENV)
    except subprocess.TimeoutExpired:
        return None, b"", "TIMEOUT"
    return p.returncode, p.stdout, p.stderr.decode("utf-8", "replace")


def _reject_constant(name):
    raise ValueError("non-standard JSON constant " + name)


def strict_lines(raw):
    """(objects, problems): every stdout line must be one strict JSON object, ASCII, LF terminated."""
    objs, problems = [], []
    if b"\r" in raw:
        problems.append("carriage return in output")
    if raw and not raw.endswith(b"\n"):
        problems.append("last line not LF terminated")
    for ln in raw.split(b"\n")[:-1]:
        if not ln.isascii():
            problems.append(("non-ASCII line", ln[:100]))
            continue
        try:
            obj = json.loads(ln.decode("ascii"), parse_constant=_reject_constant)
        except ValueError as e:
            problems.append(("not strict JSON", ln[:100].decode("ascii"), str(e)))
            continue
        if not (isinstance(obj, dict) and obj.get("jsonrpc") == "2.0" and ("result" in obj) != ("error" in obj)):
            problems.append(("not a JSON-RPC 2.0 response object", ln[:100].decode("ascii")))
            continue
        objs.append(obj)
    return objs, problems


def canon(x):
    return json.dumps(x, sort_keys=True)


def mcp_stream(r, n_lines, start):
    counter = itertools.count(start)
    expected, optional, gen_ids, parse_errors, chunks = Counter(), set(), [], 0, []
    bad_ids = [0]

    def new_id(hashable=False):
        k = next(counter)
        forms = [k, "req-%d" % k, k + 0.5, "\u65e5\u672c-%d" % k]
        return r.choice(forms if hashable else forms + [[k], {"k": k}])

    def gen_args():
        a = {"prompts": r.choice([["a"], [], "cat", ["a", "b"], 5, None, ["x"] * 9, ["\u00e9t\u00e9"]])}
        for key, vals in (("count", [1, 2, "x", -1, 5, 2.9]), ("format", ["image", "gif", "webp"]),
                          ("size", ["native", "1k", "8k", 2]), ("resolution", ["1024x576", "junk"]),
                          ("aspect_ratio", ["1:1", "2:1"]), ("input_images", [[], ["nope.png"], "abc"])):
            if r.random() < .3:
                a[key] = r.choice(vals)
        return a

    def message():
        kind = r.randrange(14)
        m = {"jsonrpc": "2.0"} if r.random() < .9 else {}
        if kind == 10:                                  # notification
            m["method"] = r.choice(["notifications/initialized", "ping", "tools/list", "whatever"])
            return m
        if kind == 11:                                  # explicit null id
            m.update(id=None, method=r.choice(["ping", "tools/list", "initialize"]))
            return m
        if kind == 12:                                  # cancellation
            m["method"] = "notifications/cancelled"
            choice = r.randrange(4)
            if choice == 0:
                m["params"] = r.choice([{}, None])
            elif choice == 1 or not gen_ids:
                m["params"] = {"requestId": "never-used", "reason": "x"}
            else:
                target = r.choice(gen_ids)
                optional.add(canon(target))
                m["params"] = {"requestId": target}
            if r.random() < .2:
                m["id"] = next(counter)                 # an id on a cancellation is ignored: no reply
            return m
        mid = new_id(hashable=kind in (6, 7) and r.random() < .8)
        m["id"] = mid
        if type(mid) in (str, int):
            expected[canon(mid)] += 1
        else:                                           # one -32600 with id null, and no work
            bad_ids[0] += 1
        if kind == 0:
            m["method"] = "initialize"
            m["params"] = r.choice([{}, None, {"protocolVersion": r.choice(["2025-06-18", 5, None, [1], {"a": "\u00e9"}, True])},
                                    "str", 5, [1]])
        elif kind == 1:
            m["method"] = "ping"
            if r.random() < .3:
                m["params"] = r.choice([[1], "x", {"a": 1}])
        elif kind == 2:
            m["method"] = "tools/list"
        elif kind == 3:
            m.update(method="tools/call", params={"name": "list_resolutions"})
        elif kind == 4:
            m.update(method="tools/call", params={"name": r.choice(["nope", 5, None, "\u65e5\u672c"])})
        elif kind == 5:
            m.update(method="tools/call", params=r.choice([[1], "x", 7]))
        elif kind in (6, 7):
            m.update(method="tools/call", params={"name": "generate_image", "arguments": r.choice([gen_args(), None, [1], "x"])})
            if type(mid) in (str, int):
                gen_ids.append(mid)
        elif kind == 8:
            m["method"] = r.choice(["foo/bar", "resources/list", "", "INITIALIZE"])
        elif kind == 9:
            pass                                        # an id but no method
        else:
            m["method"] = r.choice([5, [1], {"a": 1}, True])
        return m

    garbage = ["{", "nope", "{'a': 1}", "[1,", '"unterminated', "}{", '{"a":}', "\u00e9\u00e9 not json", "<html>", "\x00"]
    for _ in range(n_lines):
        x = r.random()
        if x < .70:
            line = json.dumps(message(), ensure_ascii=r.random() < .5)
        elif x < .78:
            line = json.dumps([message() for _ in range(r.randrange(1, 5))], ensure_ascii=r.random() < .5)
        elif x < .86:
            line = r.choice(garbage)
            parse_errors += 1
        elif x < .91:
            line = r.choice(["", "   ", "\t"])
        elif x < .96:
            line = r.choice(["5", '"text"', "null", "true", "[1, 2]", '["a", null]', "[]", "[[]]"])
        else:
            mid = next(counter)
            expected[canon(mid)] += 1
            line = json.dumps({"jsonrpc": "2.0", "id": mid, "method": "ping", "params": {"pad": "x" * 60000}})
        chunks.append(line.encode("utf-8") + r.choice([b"\n", b"\n", b"\r\n"]))
    return b"".join(chunks), expected, optional, parse_errors, bad_ids[0]


MCP = {}


def mcp_property_runs():
    """Shared by MCP-STDOUT-PURE and MCP-EXACTLY-ONCE: random streams against the real server loop."""
    if MCP:
        return MCP
    r = random.Random(2126)
    MCP.update(streams=0, lines=0, requests=0, purity=[], once=[], noise_ok=True, rc=[])
    for i in range(6):
        data, expected, optional, parse_errors, bad_ids = mcp_stream(r, 130, 1000 * (i + 1))
        data += J({"jsonrpc": "2.0", "id": f"noise-{i}", "method": "tools/call",
                   "params": {"name": "generate_image", "arguments": {"prompts": ["x"]}}})
        expected[canon(f"noise-{i}")] += 1
        rc, out, err = mcp_run(data)
        objs, problems = strict_lines(out)
        MCP["streams"] += 1
        MCP["lines"] += len(objs)
        MCP["requests"] += sum(expected.values())
        MCP["rc"].append(rc)
        MCP["purity"] += [(i, p) for p in problems]
        if b"NOISE" in out or "NOISE-PRINTED-WITH-PRINT" not in err:
            MCP["noise_ok"] = False
        got = Counter(canon(o.get("id")) for o in objs)
        nulls = got.pop("null", 0)
        codes = Counter(o["error"].get("code") for o in objs if o.get("id") is None and "error" in o)
        if nulls != parse_errors + bad_ids or codes[-32700] != parse_errors or codes[-32600] != bad_ids:
            MCP["once"].append((i, f"{nulls} id-null replies {dict(codes)} for {parse_errors} unparseable lines "
                                   f"and {bad_ids} requests with an id that is not a string or an integer"))
        for mid, want in expected.items():
            have = got.pop(mid, 0)
            if not (have == want or (mid in optional and have <= want)):
                MCP["once"].append((i, f"id {mid}: {have} replies, expected {want}"))
        for mid, have in got.items():
            MCP["once"].append((i, f"unexpected reply id {mid} x{have}"))
        if rc != 0:
            MCP["once"].append((i, f"exit code {rc}: {err[-200:]}"))
    return MCP


def J(obj):
    return json.dumps(obj).encode("ascii") + b"\n"


PING = lambda mid: J({"jsonrpc": "2.0", "id": mid, "method": "ping"})  # noqa: E731


# ------------------------------------------------------------------ 21 MCP-STDOUT-PURE

def inv_mcp_stdout(inv):
    m = mcp_property_runs()
    probes = []
    for label, line in (("id NaN", b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}\n'),
                        ("id -Infinity", b'{"jsonrpc":"2.0","id":-Infinity,"method":"tools/list"}\n'),
                        ("protocolVersion Infinity", b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":Infinity}}\n')):
        rc, out, err = mcp_run(line + PING("after"))
        objs, problems = strict_lines(out)
        probes.append((label, line, out.split(b"\n")[0][:110].decode("ascii", "replace"), problems, rc))
    broken = [p for p in probes if p[3]]
    notes = [f"random streams: {m['streams']} server runs, {m['lines']} stdout lines, every line one strict ASCII JSON-RPC "
             f"object ending in LF with no CR: {not m['purity']}; exit codes {m['rc']}",
             f"print() from inside a tool call (stub pool prints a marker) reached stderr, never stdout: {m['noise_ok']}",
             "streams mixed valid calls, batches, CRLF, blank lines, unparseable text, non-ASCII ids and prompts, 60 KB lines, "
             "concurrent generate_image calls answered from the service thread"]
    for label, line, first, problems, rc in broken:
        notes.append(f"{label}: reply line {first!r} is not strict JSON")
    notes += ["reach: only a client that itself sends the non-standard tokens NaN or Infinity (Python's json emits them, "
              "JavaScript's JSON.stringify never does); json.dumps at line 1408 would need allow_nan=False",
              "not verified: writes to file descriptor 1 by native code or child processes would bypass the sys.stdout swap "
              "(none seen on this path)"]
    if m["purity"]:
        verdict("COUNTEREXAMPLE", inv, f"input=random stream {m['purity'][0][0]}: {short(m['purity'][0][1])}", notes)
    elif broken:
        verdict("COUNTEREXAMPLE", inv, f"a NaN id is echoed as the bare token NaN; input={broken[0][1].strip().decode()} "
                                       f"-> {broken[0][2]}", notes)
    else:
        verdict("HELD", inv, f"stdout carries only strict JSON-RPC lines (property, {m['lines']} lines in {m['streams']} runs)", notes)


# ------------------------------------------------------------------ 22 MCP-SURVIVES-BAD-INPUT

def inv_mcp_survives(inv):
    crashers = [
        ("a line of invalid UTF-8", b"\xff\xfe\n"),
        ("notifications/cancelled with list params", J({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": [1]})),
        ("notifications/cancelled with requestId [1]",
         J({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": [1]}})),
        ("notifications/cancelled with string params", J({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": "x"})),
        ("a line of 100000 '['", b"[" * 100000 + b"\n"),
    ]
    dead = []
    for label, line in crashers:
        rc, out, err = mcp_run(PING("before") + line + PING("after"))
        ids = [o.get("id") for o in strict_lines(out)[0]]
        last = next((ln.strip() for ln in err.splitlines() if re.match(r"[A-Za-z_.]*(Error|Exception)\b", ln.strip())),
                    (err.strip().splitlines() or [""])[-1])
        if "after" not in ids or rc != 0:
            dead.append((label, line, rc, ids, last))
    benign = [
        ("unparseable JSON", b"{nope\n"), ("JSON scalar", b"5\n"), ("empty batch", b"[]\n"), ("batch of scalars", b"[1, null]\n"),
        ("string params on initialize", J({"jsonrpc": "2.0", "id": "s1", "method": "initialize", "params": "x"})),
        ("unknown method", J({"jsonrpc": "2.0", "id": "s2", "method": "nope"})),
        ("id without method", J({"jsonrpc": "2.0", "id": "s3", "result": {}})),
        ("method of wrong type", J({"jsonrpc": "2.0", "id": "s4", "method": [1]})),
        ("list params on tools/call", J({"jsonrpc": "2.0", "id": "s5", "method": "tools/call", "params": [1]})),
        ("cancel of an unknown id", J({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}})),
        ("cancel with empty params", J({"jsonrpc": "2.0", "method": "notifications/cancelled"})),
        ("NUL byte", b"\x00\n"), ("control character 0x1A inside a string", b'{"jsonrpc":"2.0","id":"s6","method":"pi\x1ang"}\n'),
        ("UTF-8 BOM before a message", b'\xef\xbb\xbf{"jsonrpc":"2.0","id":"s7","method":"ping"}\n'),
        ("1 MB line", J({"jsonrpc": "2.0", "id": "s8", "method": "ping", "params": {"pad": "x" * 1000000}})),
        ("raw U+2028 in a string", '{"jsonrpc":"2.0","id":"s9","method":"ping","params":{"a":"\u2028"}}\n'.encode("utf-8")),
        ("lone CR as line end", b'{"jsonrpc":"2.0","id":"s10","method":"ping"}\r'),
        ("unhashable id on generate_image", J({"jsonrpc": "2.0", "id": [1], "method": "tools/call",
                                               "params": {"name": "generate_image", "arguments": {"prompts": ["x"]}}})),
    ]
    data = b"".join(line + PING(f"after-{i}") for i, (_, line) in enumerate(benign))
    rc, out, err = mcp_run(data)
    objs, problems = strict_lines(out)
    ids = [o.get("id") for o in objs]
    not_survived = [benign[i][0] for i in range(len(benign)) if f"after-{i}" not in ids]
    by_id = {canon(o.get("id")): o for o in objs}
    empty_batch_replies = sum(1 for o in objs if o.get("id") is None)
    bom = by_id.get('"s7"')
    notes = [f"{label}: exit code {rc_}, replies {ids_}, the following ping was never answered; uncaught: {short(last, 110)}"
             for label, line, rc_, ids_, last in dead]
    notes.append(f"survived ({len(benign) - len(not_survived)} of {len(benign)} kinds, each followed by an answered ping, "
                 f"exit code {rc}): " + ", ".join(b[0] for b in benign if b[0] not in not_survived))
    if not_survived:
        notes.append(f"did NOT survive in the combined run: {not_survived}")
    notes.append(f"observed details: a message with an id and no method is answered {by_id.get(chr(34) + 's3' + chr(34), {}).get('error')}; "
                 f"a BOM before the first message gives a parse error instead of a reply (s7 answered: {bom is not None}); the empty "
                 f"batch and the batch of scalars are ignored silently (JSON-RPC asks for -32600)")
    notes.append("cause: the read loop at 1468 to 1485 catches only KeyboardInterrupt; decoding errors, RecursionError from "
                 "json.loads (only ValueError is caught at 1475) and the cancel branch (1431 to 1435, outside the try at 1438) "
                 "all end the process. Reach: a conforming MCP client sends none of these; one corrupt byte on stdin or one "
                 "malformed cancellation from a buggy client kills the server and its warm pool")
    if dead or not_survived:
        label, line, rc_, ids_, last = dead[0] if dead else (not_survived[0], b"", rc, ids, "")
        verdict("COUNTEREXAMPLE", inv, f"one bad line ends the server ({len(dead)} of {len(crashers)} probes); "
                                       f"input={label}: {short(line[:60])} then a ping -> exit code {rc_}, no reply", notes)
    else:
        verdict("HELD", inv, f"server answered a ping after every malformed line (property, {len(crashers) + len(benign)} kinds)",
                notes)


# ------------------------------------------------------------------ 23 MCP-EXACTLY-ONCE

def service_users_model():
    """Every assignment of 6 outcomes to 3 concurrent Service.call runs x 27 delay schedules x pool up/down."""
    G = gemweb
    outcomes = ["ok", "valueerror", "queuestop", "stopped_note", "cancelled", "runtimeerror"]
    problems, stale, n = [], 0, 0

    async def scenario(pool_up, combo, delays):
        svc = make_service()
        state = {"closed_with_users": 0, "neg": 0, "starts": 0}

        class P:
            def __init__(self, size=4):
                self.clients, self.started_psid, self.last_used = [], None, 0.0
                self.busy, self.closes = 0, 0  # calls running on this very pool; times it was closed

            async def start(self, eager=False):
                state["starts"] += 1
                await _REAL_SLEEP(0)
                if not pool_up:
                    raise RuntimeError("down")
                return self

            async def close(self):
                self.closes += 1
                if self.busy or self.closes > 1:
                    state["closed_with_users"] += 1

        async def fake_jobs(jobs, out, *a, pool=None, **k):
            i = int(jobs[0])
            pool.busy += 1
            try:
                for _ in range(delays[i]):
                    await _REAL_SLEEP(0)
                if svc.users < 1:
                    state["neg"] += 1
                o = combo[i]
                if o == "ok":
                    return ["f"], [], []
                if o == "valueerror":
                    raise ValueError("bad")
                if o == "queuestop":
                    raise G.QueueStop("stop")
                if o == "stopped_note":
                    state["stopped"].append(pool)
                    return [], [(1, "p", "e")], ["queue stopped: x"]
                if o == "cancelled":
                    raise asyncio.CancelledError()
                raise RuntimeError("boom")
            finally:
                pool.busy -= 1

        state["stopped"] = []
        with patched(G, Pool=P, generate_jobs=fake_jobs):
            await asyncio.gather(*(svc.call({"prompts": [str(i)]}) for i in range(3)), return_exceptions=True)
            for _ in range(5):  # the closes run as tasks of their own
                await _REAL_SLEEP(0)
        kept = any(svc.pool is p for p in state["stopped"])  # a stopped pool still in service
        unclosed = any(p.closes != 1 for p in state["stopped"])
        if svc.users != 0 or state["neg"] or state["closed_with_users"] or kept or unclosed:
            problems.append((pool_up, combo, delays, svc.users, {**state, "stopped": len(state["stopped"]),
                                                                  "kept": kept, "unclosed": unclosed}))
        return kept

    async def sweep():
        nonlocal n, stale
        for pool_up in (True, False):
            for combo in itertools.product(outcomes, repeat=3):
                for delays in itertools.product(range(3), repeat=3):
                    n += 1
                    stale += bool(await scenario(pool_up, combo, delays))

    run(sweep())
    return n, problems, stale


def inv_mcp_once(inv):
    m = mcp_property_runs()
    gen = lambda mid, args=None: J({"jsonrpc": "2.0", "id": mid, "method": "tools/call",   # noqa: E731
                                    "params": {"name": "generate_image", "arguments": args or {"prompts": ["x"]}}})
    cancel = lambda mid: J({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": mid}})  # noqa: E731
    findings, notes = [], []
    # 1 a cancelled call gets no reply, the server keeps going
    rc, out, err = mcp_run(gen("c1") + cancel("c1") + PING("p1"), "slow")
    ids = [o.get("id") for o in strict_lines(out)[0]]
    cancel_ok = ids == ["p1"] and rc == 0
    notes.append(f"client cancellation: generate_image 'c1' then cancel then ping -> replies {ids} (zero for the cancelled call): {cancel_ok}")
    # 2 unhashable id: answered with an error, yet the call runs
    rc, out, err = mcp_run(gen([1]) + PING("p2"), "genok,poolok")
    objs = strict_lines(out)[0]
    reply = next((o for o in objs if o.get("id") == [1]), None)
    ran = "GENERATE-RAN" in err
    if reply and "error" in reply and ran:
        findings.append(f"id [1] on generate_image: the client is told {reply['error']} while the generation ran anyway "
                        f"(stub marker GENERATE-RAN seen, {sum(1 for o in objs if o.get('id') == [1])} reply for that id, its result is dropped)")
    notes.append(f"unhashable id: replies {[(o.get('id'), 'error' if 'error' in o else 'result') for o in objs]}, generation ran: {ran}")
    # 3 a CancelledError raised inside the call (not by the client) is never answered
    rc, out, err = mcp_run(gen("g1") + PING("p3"), "gencancel,poolok")
    ids = [o.get("id") for o in strict_lines(out)[0]]
    if "g1" not in ids and "GENERATE-RAN" in err:
        findings.append("a CancelledError raised inside the call (stubbed; for example a cancelled inner task) makes "
                        f"fut.cancelled() true at line 1416: request 'g1' got no reply at all, replies were {ids}")
    # 4 ids that compare equal share one pending slot
    rc, out, err = mcp_run(gen(7) + gen(7.0) + cancel(7) + PING("p4"), "slow")
    objs = strict_lines(out)[0]
    ids4 = [o.get("id") for o in objs]
    notes.append(f"ids 7 and 7.0 (equal in Python) share a pending slot: after 'cancel 7' the replies were {ids4}; "
                 "the second call was cancelled and the first one answered. Needs a client that reuses or mixes ids")
    n, problems, stale = service_users_model()
    notes.insert(0, f"random streams: {m['requests']} requests with unique ids in {m['streams']} server runs, each answered exactly "
                    f"once, notifications never, one -32700 per unparseable line: {not m['once']}")
    notes.append(f"Service.users model: {n} schedules (6 outcomes for each of 3 concurrent calls x 27 delay orders x pool up or "
                 f"down): users never negative, back to 0, a pool is closed only when no call runs on it, and a pool "
                 f"that reported 'queue stopped' is taken out of service at once and closed exactly once: {not problems}")
    notes.append(f"schedules in which a stopped pool was still in service after the calls: {stale}")
    notes.append("observed in MCP-SURVIVES-BAD-INPUT: an id with no method is answered -32601; empty batches get no reply")
    notes.append("not checked: cancellation during Pool.start leaving half-started real clients open (the pool is stubbed here)")
    if m["once"] or problems:
        first = m["once"][0] if m["once"] else problems[0]
        verdict("COUNTEREXAMPLE", inv, f"input={short(first)}", findings + notes)
    elif findings:
        verdict("COUNTEREXAMPLE", inv, "work continues for a request already answered with an error; input="
                                       + gen([1]).decode().strip(), findings + notes)
    else:
        verdict("HELD", inv, f"exactly one reply per request (property, {m['requests']} requests; model, {n} schedules)", notes)


# ------------------------------------------------------------------ 24 GEN-PROMPTS-FILE

def inv_gen_prompts_file(inv):
    G, r = gemweb, random.Random(24)
    fdir = TMP / "prompts"
    fdir.mkdir(exist_ok=True)
    plain = ["a cat", "  spaced out  ", "", "   ", "# comment", "   # indented comment", "#", "#tight", "prompt with # inside",
             "tab\tinside", "\u00fcn\u00ef \u65e5\u672c", "x", "two  words", "- dash", "\t"]
    exotic = ["first half\u2028second half", "form\x0cfeed", "next\x85line", "sep\x1ctext", "vertical\x0btab", "para\u2029graph"]
    rec = {}

    async def fake_jobs(jobs, *a, **k):
        rec["jobs"] = list(jobs)
        return [], [], []

    def expected(text, positional, count):
        if text is not None:
            text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
            lines = [ln.strip() for ln in text.split("\n")]
            positional = positional + [ln for ln in lines if ln and not ln.startswith("#")]
        return [p for p in positional for _ in range(max(1, count))]

    results = {"plain": [0, None], "bom": [0, None], "exotic": [0, None]}
    totals = Counter()

    async def sweep():
        for i in range(1800):
            family = ("plain", "bom", "exotic")[i % 3] if i >= 600 else "plain"
            lines = [r.choice(plain) for _ in range(r.randrange(0, 7))]
            if family == "exotic":
                lines.insert(r.randrange(len(lines) + 1), r.choice(exotic))
            nl = r.choice(["\n", "\r\n"])
            text = nl.join(lines) + (nl if r.random() < .7 else "")
            if family == "bom":
                text = "\ufeff" + text
            path = fdir / f"p{i}.txt"
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            positional = [r.choice(["a dog", "one", "second prompt"]) for _ in range(r.randrange(0, 3))]
            count = r.choice([1, 1, 2, 3, 0, -2])
            want = expected(text, positional, count)
            argv = positional + ["--prompts-file", str(path), "-n", str(count), "-o", str(OUT)]
            rec.clear()
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    rc = await G.gen(argv)
            except SystemExit as e:
                rc = ("exit", e.code)
            got = rec.get("jobs")
            ok = (got == want and rc == 0) if want else (rc == ("exit", 2) and got is None)
            totals[family] += 1
            if not ok:
                results[family][0] += 1
                best = results[family][1]
                if best is None or len(text) < len(best[0]):
                    results[family][1] = (text, positional, count, got, want)

    with patched(G, generate_jobs=fake_jobs):
        run(sweep())
        demos = {}
        for label, text in (("BOM then a comment", "\ufeff# my prompts\na cat\n"), ("BOM then a prompt", "\ufeffa cat\n"),
                            ("BOM then an empty line", "\ufeff\na cat\n"), ("U+2028 inside one line", "a red\u2028kite\n")):
            path = fdir / "demo.txt"
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            rec.clear()
            run(G.gen(["--prompts-file", str(path), "-o", str(OUT)]))
            demos[label] = list(rec.get("jobs") or [])
        rec.clear()
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                run(G.gen(["", "-o", str(OUT)]))
            blank_positional = list(rec.get("jobs") or [])
        except SystemExit as e:
            blank_positional = f"no job, exit {e.code}"
        unreadable = {}
        legacy = fdir / "cp1252.txt"
        legacy.write_bytes("café at night\n".encode("cp1252"))
        for label, path in (("missing file", fdir / "does_not_exist.txt"), ("file saved as cp1252 with an accent", legacy)):
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    unreadable[label] = f"returned {run(G.gen(['--prompts-file', str(path), '-o', str(OUT)]))}"
            except SystemExit as e:
                unreadable[label] = f"clean exit {e.code}"
            except Exception as e:
                unreadable[label] = f"uncaught {type(e).__name__}"
    notes = [f"plain UTF-8 files (LF or CRLF, comments, blank lines, counts 1, 2, 3, 0, -2, positional prompts first): "
             f"{totals['plain'] - results['plain'][0]} of {totals['plain']} agree with the model",
             f"files starting with a UTF-8 BOM: {results['bom'][0]} of {totals['bom']} wrong; "
             f"files with a Unicode line separator inside a line: {results['exotic'][0]} of {totals['exotic']} wrong"]
    for label, jobs in demos.items():
        notes.append(f"{label}: jobs sent = {short(jobs, 90)}")
    notes += ["cause: line 1180 reads with encoding='utf-8' (cookies use utf-8-sig at line 96) and U+FEFF is not whitespace, so a "
              "leading '# comment' or an empty first line becomes a paid generation and a first real prompt carries an invisible "
              "prefix; str.splitlines also splits on U+2028, U+2029, U+0085, FF, VT, FS, GS, RS, so one pasted line can become two jobs",
              "reach: Notepad 'UTF-8 with BOM' and PowerShell 5 'Out-File -Encoding utf8' write a BOM; U+2028 arrives with text "
              "copied from web pages and some editors",
              f"also observed: a blank positional prompt is ignored (gen '' -> {blank_positional!r}); -n 0 and negative counts "
              "mean 1; there is no upper bound on -n",
              "unreadable prompts files are not reported through p.error (line 1180 is outside the try at 1186): "
              + "; ".join(f"{k} -> {v}" for k, v in unreadable.items())]
    if results["plain"][0]:
        verdict("COUNTEREXAMPLE", inv, f"input={short(results['plain'][1], 220)}", notes)
    elif results["bom"][0] or results["exotic"][0]:
        verdict("COUNTEREXAMPLE", inv, "a UTF-8 BOM turns a leading comment into a paid job; input=file bytes EF BB BF + "
                                       f"'# my prompts\\na cat\\n' -> jobs {short(demos['BOM then a comment'], 60)}", notes)
    else:
        verdict("HELD", inv, f"jobs equal the model (property, {sum(totals.values())} files)", notes)


# ------------------------------------------------------------------ 25 GEN-STDOUT-AND-EXIT

GEN_DRIVER = r'''
import asyncio, json, os, sys
sys.path.insert(0, r"@GEMWEB_DIR@")
import gemweb
import gemini_webapi.types.image as image_mod
JPG = b"\xff\xd8\xff\xe0" + b"\0" * 2000
class Img:
    url = "https://lh3.googleusercontent.com/gg/x=s1024-rj"
class Out:
    def __init__(s): s.images, s.text, s.metadata = [Img()], "", ["c_t"]
class Resp:
    status_code, content = 200, JPG
class Live:
    async def get(s, url, headers=None): return Resp()
class Client:
    _running = True
    def __init__(s): s._live_client = Live(); s.calls = 0
    async def init(s, **kw): pass
    async def close(s): pass
    async def delete_chat(s, cid): pass
    async def generate_content(s, prompt, **kw):
        s.calls += 1
        return Out()
CLIENT = Client()
class FakePool:
    def __init__(s, size=4): pass
    async def start(s, eager=False): return s
    def acquire(s): return gemweb.SharedPool(CLIENT).acquire()
    async def close(s): pass
gemweb.Pool = FakePool
image_mod.GeneratedImage = Img
out_dir = sys.argv[1]
rc = asyncio.run(gemweb.gen(["a cat", "-o", out_dir, "-s", "1k"]))
files = os.listdir(out_dir) if os.path.isdir(out_dir) else []
sys.stderr.write("RESULT " + json.dumps({"rc": rc, "files": len(files), "calls": CLIENT.calls,
                                          "enc": sys.stdout.encoding, "errors": sys.stdout.errors}) + "\n")
sys.exit(rc)
'''
GEN_DRIVER = GEN_DRIVER.replace("@GEMWEB_DIR@", GEMWEB_DIR)


def gen_subprocess(out_dir):
    p = subprocess.run([sys.executable, "-I", "-c", GEN_DRIVER, str(out_dir)], capture_output=True, timeout=90, env=CHILD_ENV)
    err = p.stderr.decode("utf-8", "replace")
    m = re.search(r"RESULT (\{.*\})", err)
    info = json.loads(m.group(1)) if m else {}
    failed = [ln for ln in err.splitlines() if "FAILED" in ln or "job 1:" in ln]
    return p.returncode, p.stdout, info, failed


def inv_gen_stdout_exit(inv):
    G, r, t = gemweb, random.Random(25), Tally()
    # 1 file name stems, through the real run_queue
    prompts = ["CON", "NUL.txt", "aux", "com1", "../../etc/passwd", "C:\\Windows\\System32\\x", "a/b\\c:d*e?f\"g<h>i|j",
               "!!!", "", "   ", "\u65e5\u672c\u8a9e\u306e\u30d7\u30ed\u30f3\u30d7\u30c8", "\u0130stanbul B\u00dc\u00c7", "x" * 300,
               "line one\nline two", "tab\tand\x00nul", "trailing dots...", "_lead_ and _trail_", "\U0001f600 emoji only",
               "A.B.C", "1 2 3", "~$temp", ".hidden"]
    alphabet = "abcXYZ019 _-./\\:*?\"<>|\n\t\u00e9\u65e5\U0001f600"
    prompts += ["".join(r.choice(alphabet) for _ in range(r.randrange(0, 60))) for _ in range(280)]
    name_re = re.compile(r"^(?P<slug>[a-z0-9][a-z0-9_]{0,39}|image)_\d{8}-\d{6}_j(?P<idx>\d+)_\d+(-\d+)?\.jpg$")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        saved, failed, _ = rq(Client(), prompts, echo=True, size="1k", out=TMP / "stems")
    printed = buf.getvalue().splitlines()
    t.ck(not failed and len(saved) == len(prompts), f"{len(failed)} jobs failed in the stem run")
    t.ck(sorted(printed) == sorted(saved) and len(set(printed)) == len(printed), "stdout paths differ from the saved list")
    for path in saved:
        name = Path(path).name
        m = name_re.match(name)
        if t.ck(bool(m) and name.isascii(), f"unsafe file name {name!r}"):
            prompt = prompts[int(m.group("idx")) - 1]
            want = re.sub(r"[^a-z0-9]+", "_", prompt.lower()).strip("_")[:40] or "image"
            t.ck(m.group("slug") == want, f"slug {m.group('slug')!r} for prompt {prompt!r}")
    # 2 outcome model: every assignment of 4 outcomes to 3 jobs, sequential and parallel
    model_n = 0
    for combo in itertools.product(("ok", "refuse", "retry_ok", "stop"), repeat=3):
        for parallel in (1, 4):
            script = {"ok": ["ok"], "refuse": ["refuse"], "retry_ok": [GemTimeout("slow"), "ok"], "stop": [AuthError("out")]}
            c = Client(by_prompt={f"job{i}": list(script[o]) for i, o in enumerate(combo)})
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                saved, failed, notes_q = rq(c, [f"job{i}" for i in range(3)], echo=True, size="1k", parallel=parallel,
                                            out=TMP / "model")
            model_n += 1
            printed = buf.getvalue().splitlines()
            saved_idx = Counter(int(re.search(r"_j(\d+)_\d+(?:-\d+)?\.\w+$", p).group(1)) for p in saved)
            failed_idx = Counter(f[0] for f in failed)
            t.ck(printed == saved and len(set(saved)) == len(saved), f"{combo} p={parallel}: stdout {printed} vs saved {saved}")
            t.ck(all((i in saved_idx) != (i in failed_idx) for i in (1, 2, 3)) and all(v == 1 for v in failed_idx.values()),
                 f"{combo} p={parallel}: saved {dict(saved_idx)} failed {dict(failed_idx)}")
            t.ck((not saved) == (len(failed) == 3), f"{combo} p={parallel}: saved empty vs all failed")
            if parallel == 1:
                want_saved, stopped = [], False
                for i, o in enumerate(combo, 1):
                    if not stopped and o in ("ok", "retry_ok"):
                        want_saved.append(i)
                    stopped = stopped or o == "stop"
                t.ck(sorted(saved_idx) == want_saved, f"{combo}: saved jobs {sorted(saved_idx)}, model {want_saved}")
    # 3 exit codes of gen(), every result shape
    codes = {}

    def gen_rc(result, argv=("p",)):
        async def fake(jobs, *a, **k):
            if isinstance(result, Exception):
                raise result
            return result
        with patched(G, generate_jobs=fake), contextlib.redirect_stderr(io.StringIO()):
            try:
                return run(G.gen(list(argv) + ["-o", str(OUT)]))
            except SystemExit as e:
                return f"SystemExit({e.code})"

    codes["all saved"] = gen_rc((["a"], [], []))
    codes["some saved, some failed"] = gen_rc((["a"], [(2, "p", "e")], []))
    codes["nothing saved"] = gen_rc(([], [(1, "p", "e")], []))
    codes["QueueStop"] = gen_rc(G.QueueStop("signed out"))
    codes["ValueError from validation"] = gen_rc(ValueError("size applies to images"))
    codes["no prompt given"] = gen_rc((["a"], [], []), argv=())
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            codes["real conflict: --gif -s 1k"] = run(G.gen(["p", "--gif", "-s", "1k", "-o", str(OUT)]))
        except SystemExit as e:
            codes["real conflict: --gif -s 1k"] = f"SystemExit({e.code})"
    t.ck(codes["all saved"] == 0 and codes["some saved, some failed"] == 2 and codes["nothing saved"] == 1
         and codes["QueueStop"] == 1, f"exit codes {codes}")
    ambiguous = [k for k, v in codes.items() if v == "SystemExit(2)"]
    # 4 stdout encoding: the real gen() in a child with a piped stdout and an output folder outside the ANSI code page
    plain_dir, wide_dir = TMP / "enc_plain", TMP / "enc_\u30c6\u30b9\u30c8"
    rc_p, out_p, info_p, _ = gen_subprocess(plain_dir)
    rc_w, out_w, info_w, failed_w = gen_subprocess(wide_dir)
    enc_broken = bool(info_w) and info_w.get("files", 0) >= 1 and (rc_w != 0 or not out_w.strip())
    notes = [f"file names: {len(prompts)} prompts (device names, path separators, control characters, non-ASCII, 300 characters) "
             "all gave ASCII names matching ^[a-z0-9][a-z0-9_]{0,39}|image, then _<stamp>_j<n>_<k>.jpg; each path printed once",
             f"outcome model: {model_n} runs (4 outcomes x 3 jobs, parallel 1 and 4): a job is saved or failed, never both, "
             "saved is empty iff every job failed, stdout equals the saved list",
             f"exit codes: {codes}"]
    if ambiguous:
        notes.append(f"exit code 2 is ambiguous: argparse p.error (lines 1184, 1191) exits 2 for {ambiguous}, the same code as "
                     "'some jobs failed, some saved'; a script cannot tell a rejected command line from a partial success")
    notes.append(f"control (ASCII folder, piped stdout, {info_p.get('enc')}): exit {rc_p}, stdout has the path: {bool(out_p.strip())}, "
                 f"files on disk {info_p.get('files')}")
    if enc_broken:
        notes.append(f"output folder named with U+30C6 U+30B9 U+30C8, stdout piped ({info_w.get('enc')}, -I ignores PYTHONUTF8 and "
                     f"PYTHONIOENCODING): the image was generated once ({info_w.get('calls')} call) and saved ({info_w.get('files')} file on disk), "
                     f"but stdout is {out_w!r}, the exit code is {rc_w} and stderr says {short(failed_w[-1] if failed_w else '', 150)}")
        notes.append("cause: emit() at 947 to 950 appends the path, then print() raises UnicodeEncodeError inside the job's try at "
                     "1043; it is a ValueError, so classify() files it as 'fail' (no retry, quota spent once). Reach: any caller that "
                     "captures stdout (agents, scripts) with an output path outside the ANSI code page, for example a Cyrillic or CJK "
                     "user folder; console output and the MCP path (echo=False) are not affected")
    else:
        notes.append(f"encoding probe did not reproduce here: exit {rc_w}, stdout {out_w[:80]!r}, info {info_w}")
    if t.bad:
        verdict("COUNTEREXAMPLE", inv, f"input={short(t.bad[0])}", t.bad[1:6] + notes)
    elif enc_broken:
        verdict("COUNTEREXAMPLE", inv, "a saved job is reported as failed when its path cannot be printed; input=gen 'a cat' -o "
                                       "<folder named with CJK characters> -s 1k with stdout piped -> exit "
                                       f"{rc_w}, empty stdout, {info_w.get('files')} file saved", notes)
    elif ambiguous:
        verdict("KNOWN-LIMIT", inv, "stdout and saved jobs hold; exit code 2 means both a rejected command line and a "
                                    "partial success (documented behavior, kept); input=gen p --gif -s 1k -> exit 2", notes)
    else:
        verdict("HELD", inv, f"stdout and exit codes (model, {t.n} checks)", notes)


# ------------------------------------------------------------------ 26 MAIN-DISPATCH

MAIN_DRIVER = r'''
import contextlib, io, json, subprocess, sys
sys.path.insert(0, r"@GEMWEB_DIR@")
import gemweb
calls = []
subprocess.call = lambda *a, **k: calls.append("call") or 0
subprocess.run = lambda *a, **k: calls.append("run") or 0
subprocess.Popen = lambda *a, **k: calls.append("Popen") or 0
res = {}
for argv in (["sizes"], ["help"], [], ["-h"], ["--help"], ["set-account", "3"], ["set-account", "x"], ["--account", "2", "sizes"]):
    sys.argv = ["gemweb.py"] + argv
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            rc = gemweb.main()
        except SystemExit as e:
            rc = "exit"
    res[" ".join(argv) or "(none)"] = [rc, "gemini_webapi" in sys.modules, len(calls)]
print(json.dumps(res))
'''
MAIN_DRIVER = MAIN_DRIVER.replace("@GEMWEB_DIR@", GEMWEB_DIR)


def inv_main_dispatch(inv):
    G = gemweb
    events = []
    keep = dict(argv=sys.argv, exe=sys.executable, env=dict(os.environ), call=subprocess.call, srun=subprocess.run,
                popen=subprocess.Popen, arun=asyncio.run, mcp=G.mcp_serve, ui=G.cookie_ui, sc=G.set_cookie)

    def fake_arun(coro):
        events.append(("arun", coro.cr_code.co_name, list(coro.cr_frame.f_locals.get("argv", [])),
                       os.environ.get("GEMINI_ACCOUNT_INDEX")))
        coro.close()
        return 5

    def run_main(argv, cookies, venv):
        events.clear()
        os.environ.pop("GEMWEB_ACCOUNT", None)
        os.environ.pop("GEMINI_ACCOUNT_INDEX", None)
        G.SETTINGS.unlink(missing_ok=True)
        G.ACCOUNT_OVERRIDE = None
        if cookies:
            G.COOKIES.write_text("{}", encoding="utf-8")
        else:
            G.COOKIES.unlink(missing_ok=True)
        sys.argv = ["gemweb.py"] + list(argv)
        sys.executable = keep["exe"] if venv else r"C:\NotTheVenv\python.exe"
        subprocess.call = lambda cmd, **k: events.append(("call", [str(x) for x in cmd], (k.get("env") or {}).get("GEMWEB_ACCOUNT"))) or 7
        subprocess.run = lambda *a, **k: events.append(("subprocess.run",)) or None
        subprocess.Popen = lambda *a, **k: events.append(("subprocess.Popen",)) or None
        asyncio.run = fake_arun
        G.mcp_serve = lambda: events.append(("mcp", os.environ.get("GEMINI_ACCOUNT_INDEX"))) or 6
        G.cookie_ui = lambda open_browser=True, **k: events.append(("cookie_ui", open_browser)) or 3
        G.set_cookie = lambda from_clipboard=False, from_file=None: events.append(("set_cookie", from_clipboard, from_file)) or 4
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                try:
                    res = ("return", G.main())
                except SystemExit as e:
                    res = ("exit", e.code)
                except Exception as e:
                    res = ("raise", f"{type(e).__name__}: {e}")
            settings = G.SETTINGS.read_text(encoding="utf-8") if G.SETTINGS.exists() else None
        finally:
            sys.argv, sys.executable = keep["argv"], keep["exe"]
            subprocess.call, subprocess.run, subprocess.Popen = keep["call"], keep["srun"], keep["popen"]
            asyncio.run, G.mcp_serve, G.cookie_ui, G.set_cookie = keep["arun"], keep["mcp"], keep["ui"], keep["sc"]
            os.environ.clear()
            os.environ.update(keep["env"])
        return res, buf.getvalue(), list(events), settings

    def is_number(s):
        return len(s) <= 3 and s.isascii() and s.isdigit()   # the contract now: 1 to 3 ASCII digits

    def model(argv, cookies, venv):
        """The stated contract. ('usage', text) | ('return', rc, stdout or None, events, settings or None)."""
        args, override = list(argv), None
        if "--account" in args:
            i = args.index("--account")
            if i + 1 >= len(args) or not is_number(args[i + 1]):
                return ("usage", "--account needs a number")
            override = int(args[i + 1])
            del args[i:i + 2]
        acct = str(override if override is not None else 0)
        if args[:1] == ["sizes"]:
            return ("return", 0, G.resolution_table() + "\n", [], None)
        if args[:1] == ["set-account"]:
            v = args[1] if len(args) > 1 else ""
            if not is_number(v):
                return ("usage", "usage: gemweb.py set-account")
            return ("return", 0, None, [], json.dumps({"account": int(v)}))
        if not args or args[0] in ("-h", "--help", "help"):
            return ("return", 0, G.__doc__ + "\n", [], None)
        if args[0] == "cookie-ui":
            return ("return", 3, None, [("cookie_ui", "--no-open" not in args)], None)
        if args[0] == "set-cookie":
            src = args[args.index("--file") + 1] if "--file" in args and args.index("--file") + 1 < len(args) else None
            if "--file" in args and not src:
                return ("usage", "usage: gemweb.py set-cookie --file")
            return ("return", 4, None, [("set_cookie", "--clipboard" in args, src)], None)
        if not any(x in ("-h", "--help") for x in args) and not cookies:
            return ("usage", "no cookies yet")
        exe = [str(G.VENV_PY), "-I"]
        if args[0] in ("gen", "mcp", "doctor"):
            if not venv:
                extra = ["--account", str(override)] if override is not None else []
                return ("return", 7, None, [("call", exe + [str(Path(G.__file__).resolve())] + args + extra, acct)], None)
            if args[0] == "mcp":
                return ("return", 6, None, [("mcp", acct)], None)
            return ("return", 5, None, [("arun", args[0], args[1:], acct)], None)
        pre = ["--cookies-json", str(G.COOKIES)] if "--cookies-json" not in args and cookies else []
        named = [a[len("--cookies-json="):] for a in args if a.startswith("--cookies-json=")]
        named += [args[i + 1] if i + 1 < len(args) else "" for i, a in enumerate(args) if a == "--cookies-json"]
        theirs = [p for p in named if os.path.normcase(os.path.abspath(p)) != os.path.normcase(os.path.abspath(G.COOKIES))]
        if "--no-persist" not in args and not theirs:
            # cli.py must not rewrite gemweb's cookies.json outside the lock (COOKIE-WRITERS); a cookie file the
            # user names is theirs, and cli.py goes on updating it as before the speed pass
            pre.append("--no-persist")
        return ("return", 7, None, [("call", exe + [str(G.CLI)] + pre + args, acct)], None)

    templates = [[], ["sizes"], ["sizes", "extra"], ["set-account"], ["set-account", "3"], ["set-account", "x"],
                 ["set-account", "-1"], ["help"], ["-h"], ["--help"], ["cookie-ui"], ["cookie-ui", "--no-open"],
                 ["set-cookie"], ["set-cookie", "--clipboard"], ["set-cookie", "--file", "f.json"], ["set-cookie", "--file"],
                 ["set-cookie", "--file", "--clipboard"], ["gen", "a cat"], ["gen", "a cat", "-n", "2"], ["gen", "--help"],
                 ["mcp"], ["mcp", "--help"], ["doctor"], ["doctor", "--live"], ["models"], ["ask", "hi"], ["list"],
                 ["download", "u", "-o", "x.png"], ["models", "--cookies-json", "c.json"], ["--weird"],
                 ["models", "--cookies-json", str(G.COOKIES)], ["ask", "hi", "--cookies-json=mine.json"],
                 ["list", "--cookies-json=" + str(G.COOKIES)], ["models", "--cookies-json", "c.json", "--no-persist"]]
    numbers = ["3", "0", "12", "x", "", "-1", "3.0", "\uff13", None]
    bad, n = {}, 0

    def compare(argv, cookies, venv):
        nonlocal n
        n += 1
        want = model(argv, cookies, venv)
        res, out, ev, settings = run_main(argv, cookies, venv)
        if want[0] == "usage":
            ok = res[0] == "exit" and isinstance(res[1], str) and want[1] in res[1] and not ev
        else:
            ok = (res == ("return", want[1]) and ev == want[3] and (want[2] is None or out == want[2])
                  and (want[4] is None or settings == want[4]))
        if not ok:
            kind = res[1].split(":")[0] if res[0] == "raise" else "dispatch differs from the contract"
            bad.setdefault(kind, []).append((argv, cookies, venv, res, ev[:2]))

    for tpl in templates:
        for cookies in (True, False):
            for venv in (True, False):
                compare(tpl, cookies, venv)
                for pos in range(len(tpl) + 1):
                    for num in numbers:
                        compare(tpl[:pos] + ["--account"] + ([num] if num is not None else []) + tpl[pos:], cookies, venv)
    grid = n
    odd = [chr(cp) for cp in range(0x110000) if chr(cp).isdigit() and not chr(cp).isdecimal()]
    crash = Counter()
    for ch in odd:                                  # every code point that isdigit() accepts and int() rejects
        for argv in (["--account", ch, "sizes"], ["set-account", ch]):
            n += 1
            res, out, ev, settings = run_main(argv, True, True)
            crash[res[0]] += 1
            if res[0] == "raise":
                bad.setdefault(res[1].split(":")[0], []).append((argv, True, True, res, ev[:2]))
    try:
        p = subprocess.run([sys.executable, "-I", "-c", MAIN_DRIVER], capture_output=True, timeout=60, env=CHILD_ENV)
        early = json.loads(p.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        early_ok = all(not imported and not calls for _, imported, calls in early.values())
    except Exception as e:
        early, early_ok = {"error": str(e)}, None
    mcp_help = run_main(["mcp", "--help"], False, True)
    notes = [f"dispatch grid: {grid} argv x cookies present or not x venv or other interpreter, compared with the stated contract "
             "(sizes, set-account, help, cookie-ui, set-cookie handled first; gen, mcp, doctor in process or one re-exec with -I "
             "and --account re-appended; everything else forwarded once to cli.py with --cookies-json, and with --no-persist "
             "unless the user names a cookie file of their own; "
             "an account number is 1 to 3 ASCII digits)",
             f"fresh process: sizes, help, set-account and '--account 2 sizes' never import gemini_webapi and start no subprocess: "
             f"{early_ok} ({short(early, 160)})",
             f"{len(odd)} code points pass str.isdigit() but int() rejects them (superscripts, circled digits, and so on): "
             f"outcomes over both commands = {dict(crash)}"]
    for kind, cases in bad.items():
        notes.append(f"{kind}: {len(cases)} cases, first argv={short(cases[0][0])} -> {short(cases[0][3], 110)}")
    notes += [f"'mcp --help' with no cookies skips the cookies check and starts the server: {mcp_help[0]} events {mcp_help[2]}",
              "by reading: '--account' is stripped even when it is meant as the value of another option; "
              "'set-cookie --file --clipboard' takes '--clipboard' as the file name (seen in the grid, matches the contract as written)",
              "reach of the ValueError: the user must type a non-ASCII digit such as a superscript two after --account or "
              "set-account; the result is a traceback instead of the usage line, nothing is written"]
    other = {k: v for k, v in bad.items() if k != "ValueError"}
    if other:
        kind = next(iter(other))
        verdict("COUNTEREXAMPLE", inv, f"{kind}; input=argv {short(other[kind][0][0])} -> {short(other[kind][0][3], 100)}", notes)
    elif bad:
        c = bad["ValueError"][0]
        verdict("COUNTEREXAMPLE", inv, f"isdigit() guard, int() conversion: uncaught ValueError instead of the usage message; "
                                       f"input=argv {short(c[0])} -> {short(c[3], 100)}", notes)
    else:
        verdict("PROVED", inv, f"dispatch matches the contract (exhaustive, {n} cases)", notes)


# ------------------------------------------------------------------ run

CHECKS = [
    ("RES-TABLE-SHAPE", inv_res_table_shape), ("RES-GEOMETRY", inv_res_geometry), ("RES-BIJECTION", inv_res_bijection),
    ("RES-TOTAL", inv_res_total), ("GENJOBS-VALIDATE-FIRST", inv_genjobs),
    ("SERVICE-VALIDATE-BEFORE-CONNECT", inv_service_validate), ("SERVICE-ARG-SHAPES", inv_service_shapes),
    ("TOOLS-SCHEMA-AGREEMENT", inv_tools_schema), ("DIMS-TOTAL", inv_dims_total),
    ("DIMS-AGREE-WITH-HEADERS", inv_dims_agree), ("SNIFF-PREFIX", inv_sniff),
    ("SIZE-WARN-COVERS-ALL-SIZES", inv_size_warn), ("COOKIE-HEADER-SHAPE", inv_cookie_header),
    ("COOKIE-NO-EMPTY-NAMES", inv_cookie_names), ("COOKIE-TEXT-TOTAL", inv_cookie_text_total),
    ("COOKIE-DOMAIN-FILTER", inv_cookie_domain), ("FINGERPRINT-TOTAL", inv_fingerprint),
    ("COPIED-REQUEST-ROUNDTRIP", inv_copied_request), ("SIMILARITY-METRIC", inv_similarity),
    ("TURN-WALKERS", inv_turn_walkers), ("MCP-STDOUT-PURE", inv_mcp_stdout),
    ("MCP-SURVIVES-BAD-INPUT", inv_mcp_survives), ("MCP-EXACTLY-ONCE", inv_mcp_once),
    ("GEN-PROMPTS-FILE", inv_gen_prompts_file), ("GEN-STDOUT-AND-EXIT", inv_gen_stdout_exit),
    ("MAIN-DISPATCH", inv_main_dispatch),
]


def main():
    only = set(sys.argv[1:])
    timings = []
    try:
        for inv, fn in CHECKS:
            if only and inv not in only:
                continue
            t = time.monotonic()
            try:
                fn(inv)
            except Exception as e:
                tail = [ln for ln in traceback.format_exc().splitlines() if ln.strip()][-5:]
                verdict("UNVERIFIED", inv, f"the check itself crashed: {type(e).__name__}: {short(str(e), 200)}", tail)
            timings.append((inv, time.monotonic() - t))
    finally:
        asyncio.sleep = _REAL_SLEEP
        shutil.rmtree(TMP, ignore_errors=True)
    c = Counter(STATUS.values())
    slow = ", ".join(f"{k} {v:.0f}s" for k, v in sorted(timings, key=lambda x: -x[1])[:3])
    say(f"SUMMARY {len(STATUS)} invariants: proved={c['PROVED']} held={c['HELD']} counterexample={c['COUNTEREXAMPLE']} "
        f"known-limit={c['KNOWN-LIMIT']} unverified={c['UNVERIFIED']} in {time.monotonic() - T0:.0f}s (slowest: {slow}); temp folder removed: {not TMP.exists()}")
    return 1 if c["COUNTEREXAMPLE"] else 0


if __name__ == "__main__":
    sys.exit(main())
