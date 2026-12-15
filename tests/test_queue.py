import asyncio, sys, shutil, os
os.environ.setdefault("GEMWEB_RETRY_WAITS", "0")  # no wait before a retry in this suite
os.environ["GEMWEB_PRIVATE"] = str(__import__("pathlib").Path(__file__).resolve().parent / "q_private")
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gemweb

PNG = bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10])


class Img:
    def __init__(s, tag): s.tag = tag; s.url = "https://lh3.googleusercontent.com/gg/" + tag.replace(" ", "_") + "=s1024-rj"


class Resp:
    def __init__(s, body): s.status_code, s.content = 200, body


class Live:
    def __init__(s): s.urls = []
    async def get(s, url, headers=None):
        await asyncio.sleep(0.01); s.urls.append(url); return Resp(PNG + url.encode() + b"x" * 1000)


class Out:
    def __init__(s, imgs, text="", cid="c_test"): s.images, s.text, s.metadata = imgs, text, [cid]


class Client:
    def __init__(s): s.now = s.peak = 0; s.seen = []; s._live_client = Live()
    async def delete_chat(s, cid):
        s.deleted = getattr(s, "deleted", []) + [cid]
    async def generate_content(s, prompt, files=None, model=None, temporary=False, **kw):
        s.now += 1; s.peak = max(s.peak, s.now); s.seen.append((prompt, files, temporary, kw))
        await asyncio.sleep(0.2); s.now -= 1
        if "FAIL" in prompt: raise RuntimeError("429 quota")
        if "TEXT" in prompt: return Out([], "I can't")
        return Out([Img(prompt)])


out = Path(__file__).resolve().parent / "q_out"; shutil.rmtree(out, ignore_errors=True)


async def main():
    c = Client()
    jobs = ["carrot"] * 7 + ["FAIL one", "TEXT only", "apple"]
    saved, failed, notes = await gemweb.run_queue(c, jobs, 4, out, None, True, Img, ["ref.png"], echo=False)
    files = sorted(out.glob("*.png"))
    ok = [("peak concurrency is 4", c.peak == 4), ("8 images saved", len(saved) == 8 == len(files)),
          ("unique names for same prompt", len({f.name for f in files}) == 8),
          ("2 failures isolated", len(failed) == 2),
          ("files passed; native uses a temporary chat and deletes nothing", all(x[1:3] == (["ref.png"], True) for x in c.seen) and not getattr(c, "deleted", [])),
          ("no image_tool unless asked", all("image_tool" not in x[3] for x in c.seen))]
    c2 = Client(); await gemweb.run_queue(c2, ["a"] * 5, 2, out, None, True, Img, echo=False); ok.append(("parallel=2 respected", c2.peak == 2))
    c3 = Client(); await gemweb.run_queue(c3, ["a"] * 6, 9, out, None, True, Img, echo=False); ok.append(("cap at 4 even if asked 9", c3.peak == 4))
    # direct mode wraps the prompt; image_tool passes through; file slug uses the user's prompt
    c4 = Client(); tool = {"aspect": "16:9", "format": "image"}
    s4, _, _ = await gemweb.run_queue(c4, ["a red kite"], 1, out, None, True, Img, image_tool=tool, direct=True, echo=False)
    # word for word = the no-think template with one numbered line (USER_DECISIONS 14, 15)
    ok.append(("direct sends the no-think template word for word",
               c4.seen[0][0] == gemweb.build_batch_message([{"prompt": "a red kite", "aspect": "16:9"}])
               and c4.seen[0][0].startswith(gemweb.BATCH_PREFIX.format(n=1)) and '1 "a red kite' in c4.seen[0][0]))
    ok.append(("image_tool forwarded", c4.seen[0][3].get("image_tool") == tool))
    ok.append(("slug from user prompt, not wrapper", Path(s4[0]).name.startswith("a_red_kite_")))
    # rendered-prompt finder and GIF finder on synthetic turn data
    turn = [[None, ["x", None, "Overhead photo of eggs, AI generated"]],
            [None, None, None, "https://lh3.example/gg/abc", None, None, None, None, None, None, None, "image/gif"]]
    ok.append(("rendered prompt strips AI tag", list(gemweb._rendered_prompts(turn)) == ["Overhead photo of eggs"]))
    ok.append(("gif url found", list(gemweb._gif_urls(turn)) == ["https://lh3.example/gg/abc"]))
    ok.append(("similarity identical = 1", gemweb.similarity("abc def", "abc def") == 1.0))
    # sizes: native = =d on the bare link (old =s1024 suffix stripped); 1k/2k = Google resize
    for size, suf in (("native", "=d"), ("1k", "=s1024-rj"), ("2k", "=s2048-rj")):
        c5 = Client(); await gemweb.run_queue(c5, ["pear"], 1, out, None, True, Img, size=size, echo=False)
        u = c5._live_client.urls[0]
        ok.append((f"size {size} -> {suf}", u.startswith("https://lh3.googleusercontent.com/gg/pear" + suf)))
    for bad, msg in (("4k", "no 4K"), ("8k", "size must be")):
        try:
            await gemweb.generate_jobs(["x"], out, size=bad); ok.append((f"{bad} rejected", False))
        except ValueError as e:
            ok.append((f"{bad} rejected with clear message", msg in str(e)))
    try:
        await gemweb.generate_jobs(["x"], out, gif=True, size="1k"); ok.append(("gif+1k rejected", False))
    except ValueError:
        ok.append(("gif+1k rejected", True))
    for n, v in ok: print(("PASS " if v else "FAIL ") + n)
    print(f"{sum(v for _, v in ok)}/{len(ok)} passed")
    return all(v for _, v in ok)
sys.exit(0 if asyncio.run(main()) else 1)
