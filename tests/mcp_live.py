"""Live MCP check: concurrent calls, ping while busy, warm-pool reuse. Makes real images on your account.
Usage: python -I mcp_live.py [output folder]"""
import json
import sys
import tempfile
from pathlib import Path
import subprocess
import threading
import time

OUT = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="gemweb_mcp_live_")
p = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent.parent / "gemweb.py"), "mcp"], stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
replies, t0 = {}, time.monotonic()


def reader():
    for line in p.stdout:
        m = json.loads(line)  # any non-JSON line on stdout would crash here: that is the test
        replies[m.get("id")] = (round(time.monotonic() - t0, 1), m)


threading.Thread(target=reader, daemon=True).start()


def send(obj):
    p.stdin.write(json.dumps(obj) + "\n")
    p.stdin.flush()


def call(i, prompt, aspect):
    send({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "generate_image", "arguments": {
        "prompts": [prompt], "aspect_ratio": aspect, "output": OUT}}})


def wait(i, limit=400):
    end = time.monotonic() + limit
    while i not in replies and time.monotonic() < end:
        time.sleep(0.1)
    return replies.get(i)


send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}})
send({"jsonrpc": "2.0", "method": "notifications/initialized"})
wait(1)
call(3, "A wooden sailboat on a calm turquoise sea, wide shot, bright midday sun.", "16:9")
call(4, "A pair of worn leather boots by a fireplace, warm evening light.", "1:1")
time.sleep(2)
ping_sent = time.monotonic() - t0
send({"jsonrpc": "2.0", "id": 5, "method": "ping"})
r5 = wait(5, 10)
print(f"ping while 2 calls run: answered in {r5[0] - ping_sent:.1f}s" if r5 else "ping NOT answered")
for i in (3, 4):
    r = wait(i)
    print(f"call {i} at {r[0]}s:", r[1]["result"]["content"][0]["text"].replace("\n", " | ") if r else "no reply")
t1 = time.monotonic() - t0
call(6, "A single sunflower in a blue glass vase on a kitchen table.", "3:4")
r = wait(6)
print(f"warm call 6 took {r[0] - t1:.1f}s:", r[1]["result"]["content"][0]["text"].replace("\n", " | ") if r else "no reply")
p.stdin.close()
p.wait(60)
print("server exited cleanly, code", p.returncode)
