"""Gemweb's isolated Windows browser. No session export, user profile reuse or DevTools listener.

The page engine runs in one on-demand local worker shared across CLI calls. Each connection has
its own leases. A Windows named pipe carries only the normal page protocol and validated pictures.
The first command that needs a page starts the worker. A status check never launches a browser.
"""
import asyncio
import base64
import contextlib
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import tabmode as tm


HERE = Path(__file__).resolve().parent
DRIVER = HERE / "headless" / "worker.js"
ROOT = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Gemweb" / "Headless"
PROFILE = ROOT / "Browser"
ENDPOINT = ROOT / "worker.json"
MARK = ROOT / "ready.json"
PROTOCOL = 1
SETUP = "Run gemweb.py headless-setup, sign in to the pinned Gemini account in the separate window, then close that window."
VERIFY = "Run gemweb.py headless-setup --verify-only to recheck the same browser without opening a window."
CHUNK = 256 * 1024


def browser_path():
    for base in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if os.environ.get(base):
            p = Path(os.environ[base]) / "BraveSoftware/Brave-Browser/Application/brave.exe"
            if p.is_file():
                return p
    return None


def check_install():
    if sys.platform != "win32" or browser_path() is None:
        raise RuntimeError("Headless gemweb needs Brave on Windows.")
    if not shutil.which("node") or not (DRIVER.parent / "node_modules/playwright-core/package.json").is_file():
        raise RuntimeError("The headless worker needs Node.js 20+ and its local playwright-core installation.")
    if PROFILE.is_symlink() or getattr(PROFILE, "is_junction", lambda: False)():
        raise RuntimeError("Headless setup requires a dedicated profile directory, not a link.")


def account_hash(gw):
    # The browser's login order is local to this profile. The email pin, never a numeric slot
    # inherited from the user's daily browser, is the authority. Only a digest crosses the pipe.
    address = gw.saved_pin()
    override = gw.ACCOUNT_ADDRESS or gw.address_arg(os.environ.get("GEMWEB_ADDRESS"))
    if not address or (override and override.casefold() != address.casefold()):
        raise RuntimeError("Headless gemweb needs the same account as the existing email pin. Check the account selection.")
    if gw.ACCOUNT_OVERRIDE is not None and gw.ACCOUNT_OVERRIDE != gw.saved_account():
        raise RuntimeError("Headless gemweb only uses the pinned account. A different numeric slot cannot be selected.")
    return hashlib.sha256(address.strip().lower().encode("utf-8")).hexdigest()


def configured(gw):
    try:
        obj = json.loads(MARK.read_text(encoding="utf-8"))
        return obj.get("v") == PROTOCOL and obj.get("pin") == account_hash(gw)
    except (OSError, ValueError, AttributeError, RuntimeError):
        return False


def _pipe_pid(transport):
    """Match the local pipe's server to the process recorded under the user's own profile."""
    from ctypes import wintypes as w
    fn = ctypes.WinDLL("kernel32", use_last_error=True).GetNamedPipeServerProcessId
    fn.argtypes = (w.HANDLE, ctypes.POINTER(w.DWORD))
    fn.restype = w.BOOL
    pid = w.DWORD()
    if not fn(transport.get_extra_info("pipe").fileno(), ctypes.byref(pid)):
        raise ctypes.WinError(ctypes.get_last_error())
    return pid.value


class HeadlessBridge(tm.BridgeClient):
    """Use the same paced TabClient, image checks and retry decisions with no extension."""

    avoids_failed_tabs = True

    def __init__(self, gw, *, setup=False):
        super().__init__(gw)
        self.setup = setup
        self._gate = asyncio.Lock()

    def error_for(self, msg):
        code = msg.get("code")
        # The shared transport watchdog emits these codes even with no extension.
        # Keep the stop and its metadata, but never point a headless caller to Brave tabs.
        if code in ("not_connected", "bridge_silent"):
            return self.stop("The hidden worker stopped responding. Delivery is uncertain. "
                             "Check existing results before resending. Run gemweb.py status.",
                             "not_connected", msg.get("timing"))
        errors = {
            "not_owner": "The hidden worker could not verify its local owner. Run gemweb.py status.",
            "signed_out": "The isolated browser is signed out. " + SETUP,
            "wrong_account": "The active Google account does not uniquely match the pinned account. " + SETUP,
            "account_unavailable": "Gemini did not show a verifiable account control in time. " + VERIFY,
            "editor_unavailable": "Gemini did not finish loading the prompt editor in time. " + VERIFY,
            "robot_check": "Google requested a manual check. Generation stopped. Wait for the pause, then use headless-setup.",
            "worker_busy": "The hidden browser is still working. It was left running.",
            "browser_failed": "The isolated browser could not start or is open elsewhere. Close only its separate setup window.",
            "worker_changed": "The headless worker changed. Run headless-stop, then start the request again.",
            "work_lost": "The page stopped answering after dispatch. Delivery is uncertain. The prompt was not repeated.",
            "paused": "Gemini asked to pause. No additional messages were sent.",
        }
        if code in errors:
            return self.stop(errors[code], code, msg.get("timing"))
        return super().error_for(msg)

    async def _join(self):
        try:
            obj = json.loads(ENDPOINT.read_text(encoding="utf-8"))
            name = obj.get("name", "")
            if not re.fullmatch(r"gemweb-[0-9a-f]{32}", name) or type(obj.get("pid")) is not int:
                return False
        except (OSError, ValueError, AttributeError, TypeError):
            return False
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=tm.LINE_MAX)
        protocol = asyncio.StreamReaderProtocol(reader)
        try:
            tr, _ = await asyncio.wait_for(loop.create_pipe_connection(lambda: protocol, "\\\\.\\pipe\\" + name), 2)
        except (OSError, asyncio.TimeoutError):
            return False
        writer = asyncio.StreamWriter(tr, protocol, reader, loop)
        try:
            if _pipe_pid(tr) != obj["pid"]:
                raise RuntimeError("The local worker's process changed. No command was sent.")
            greeting = json.loads(await asyncio.wait_for(reader.readline(), 3))
            challenge = greeting.get("ready")
            if greeting.get("v") != PROTOCOL or not isinstance(challenge, str) or not re.fullmatch("[a-f0-9]{32}", challenge):
                raise RuntimeError("The local headless worker is incompatible.")
            # Only a process that can create files in this user's runtime folder can join.
            proof = ROOT / ("client-" + challenge)
            proof.touch(exist_ok=False)
            try:
                writer.write(b'{"type":"join"}\n')
                await writer.drain()
                reply = json.loads(await asyncio.wait_for(reader.readline(), 3))
                if reply.get("type") != "hello" or reply.get("v") != PROTOCOL:
                    raise RuntimeError("The local worker rejected this connection.")
            finally:
                proof.unlink(missing_ok=True)
        except BaseException:
            writer.close()
            raise
        self.reader, self.writer = reader, writer
        self.info = reply
        self.pump = asyncio.create_task(self._pump(reader, writer))
        return True

    async def connect(self, *, start=True):
        async with self._gate:
            if self.connected:
                return self
            if not start:
                return self if await self._join() else None
            try:
                check_install()
                if not self.setup and not configured(self.gw):
                    raise RuntimeError("Headless mode is not set up for the pinned account. " + SETUP)
                if await self._join():
                    return self
                lock = self.gw.FileLock(ROOT / "launch.lock")
                until = time.monotonic() + 12
                while not lock.try_acquire():
                    if lock.error or time.monotonic() > until:
                        raise RuntimeError("The isolated browser is being configured or started. Try again after setup.")
                    await asyncio.sleep(0.1)
                try:
                    if await self._join():
                        return self
                    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                    proc = subprocess.Popen([shutil.which("node"), str(DRIVER), str(ROOT), str(browser_path())],
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, cwd=DRIVER.parent, creationflags=flags)
                    while time.monotonic() < until and proc.poll() is None:
                        if await self._join():
                            return self
                        await asyncio.sleep(0.1)
                    raise RuntimeError("The local headless worker did not start. Run headless-status.")
                finally:
                    lock.release()
            except (OSError, RuntimeError, ValueError) as exc:
                raise self.stop(str(exc), "browser_failed") from None

    async def _files(self, msg):
        # The worker and page never get file paths. Stage bounded, independently encoded chunks.
        specs = []
        total = 0
        for i, spec in enumerate(msg.get("files", [])):
            path = Path(spec["path"]).resolve(strict=True)
            if i >= tm.FILES_MAX or path.is_relative_to(ROOT.resolve()) or tm.in_private(path, self.gw):
                raise ValueError("This attachment is outside the allowed input locations or count.")
            with path.open("rb") as src:
                size = os.fstat(src.fileno()).st_size
                total += size
                if not 0 < size <= tm.FILE_MAX_BYTES or total > tm.JOB_MAX_BYTES:
                    raise ValueError("Attachment exceeds the browser upload size limits.")
                left, seq = size, 0
                while left:
                    block = await asyncio.to_thread(src.read, min(CHUNK, left))
                    if not block or (seq == 0 and tm.picture_kind(block[:tm.HEAD_BYTES]) is None):
                        raise ValueError("An attachment changed before upload.")
                    left -= len(block)
                    frame = dict(type="file", id=msg["id"], index=i, seq=seq, last=not left,
                                 data=base64.b64encode(block).decode("ascii"))
                    self.writer.write(self._line(frame))
                    await self.writer.drain()
                    seq += 1
                if src.read(1):
                    raise ValueError("An attachment changed during upload.")
            specs.append({"name": path.name, "mime": spec["mime"], "size": size})
        return specs

    async def request(self, msg, on_progress=None, on_chunk=None):
        kind = msg.get("type")
        if kind not in ("job", "check", "fetch"):
            return await super().request(msg, on_progress, on_chunk)
        if kind != "fetch":
            self.gw.backoff_check()
            self.gw.robot_pause_check()
        if not self.connected:
            await self.connect()
        msg = dict(msg)
        if kind in ("job", "check"):
            msg["pin"] = account_hash(self.gw)
            msg.pop("account", None)
        if kind == "job":
            try:
                msg["files"] = await self._files(msg)
                self.gw.backoff_check()
                self.gw.robot_pause_check()
            except BaseException:
                self._post({"type": "cancel", "id": msg["id"]})
                raise
        elif kind == "fetch":
            msg["local_only"] = bool(self.gw.backoff_state())
        try:
            return await super().request(msg, on_progress, on_chunk)
        except tm.TabError as e:
            if kind == "job" and str(e) == tm.BRIDGE_CLOSED:
                # A disconnected worker cannot prove which side of the click it died on.
                raise self.stop("Headless worker disconnected. Delivery is uncertain, so nothing was replayed.",
                                "work_lost") from None
            raise


async def _stop(gw):
    bridge = HeadlessBridge(gw)
    try:
        if await bridge.connect(start=False):
            await asyncio.wait_for(bridge.request({"type": "shutdown"}), 12)
    finally:
        await bridge.close()


def pause_notice(gw):
    """Report the shared pause without starting a worker or changing the deadline."""
    smart = gw.smart_module()
    left = smart.robot_pause_left(gw.smart_dir()) if smart else 0
    if left <= 0:
        return ""
    # Round up so following the printed time never sends someone back a second early.
    end = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(time.time() + left) + 1))
    return ("3gen paused all runs until " + end + " local time after a Google verification request. "
            "Set up hidden browser.cmd can open the manual window now. "
            "Close the separate window when the Gemini prompt box is ready.")


async def wait_for_manual_pause(gw):
    """Keep the original launcher alive. Only the local pause clock is polled."""
    smart = gw.smart_module()
    announced = False
    while smart:
        left = smart.robot_pause_left(gw.smart_dir())
        if left <= 0:
            break
        if not announced:
            print("Window closed. Leave this terminal open. 3gen will check the account once "
                  "after the pause. Press Ctrl+C to cancel.", flush=True)
            announced = True
        seconds = int(left) + 1
        print(f"\rWaiting offline   {seconds // 60:02d}:{seconds % 60:02d} remaining   ", end="", flush=True)
        await asyncio.sleep(min(1.0, max(0.05, left)))
    if announced:
        print("\rPause ended. Checking your saved sign-in.           ", flush=True)


@contextlib.contextmanager
def setup_lock(gw, filename):
    lock = gw.FileLock(ROOT / filename)
    if not lock.try_acquire():
        if lock.error:
            raise lock.error
        raise RuntimeError("Setup is already running. Keep the existing window open until you finish.")
    try:
        yield
    finally:
        lock.release()


async def command(gw, name, args):
    """No visible browser outside the explicitly invoked, manual setup command."""
    setup = name == "headless-setup"
    verify_only = setup and list(args) == ["--verify-only"]
    if args and not verify_only:
        print("Usage: gemweb.py " + name + (" [--verify-only]" if setup else ""))
        return 2
    try:
        guard = setup_lock(gw, "setup.lock") if setup or name in ("headless-stop", "headless-off") else contextlib.nullcontext()
        with guard:
            return await _command(gw, name, setup, verify_only)
    except (Exception, KeyboardInterrupt) as e:
        if getattr(e, "code", None) == "robot_check":
            gw.note_robot_check()
            print("Headless: " + (pause_notice(gw) or str(e)))
            return 1
        if getattr(e, "code", None) == "rate_limited":
            facts = getattr(e, "timing", None) or {}
            gw.tab_rate_limit(facts.get("retry_after_s"), source=facts.get("rate_source"))
        print("Headless: " + (str(e) or type(e).__name__))
        return 1


async def _command(gw, name, setup, verify_only):
    if name in ("headless-stop", "headless-off"):
        await _stop(gw)
        if name == "headless-off" and gw.setting("via") == "headless":
            gw.update_settings({"via": "tab"})
        print("Headless worker stopped." + (" Tab mode restored." if name == "headless-off" else ""))
        return 0
    check_install()
    if name in ("headless-status", "status"):
        bridge = HeadlessBridge(gw)
        try:
            running = bool(await bridge.connect(start=False))
            info = (await asyncio.wait_for(bridge.ping(), 3)) if running else {}
            selected = gw.via_mode()
            ready = PROFILE.is_dir() and configured(gw)
            print("Headless dependencies installed. Default route: " + selected)
            if selected == "headless":
                print("3gen uses a hidden browser, no extension required. Regular Brave can stay closed.")
            print("Worker: " + (f"running ({info.get('pages', 0)} warm pages)" if running else
                                "stopped (starts on demand)" if ready else "stopped"))
            pause = pause_notice(gw)
            if pause:
                print(pause)
                print("Setup: " + ("previously verified" if ready else "activation pending"))
            elif ready:
                print("Setup: previously verified. Use doctor --via headless for a live account check.")
            else:
                print("Setup: required. " + SETUP)
            # headless-status is informational, including on machines using other routes.
            # status and its legacy alias are preflight checks. Never start a worker here.
            if name == "status":
                if pause or not ready:
                    return 1
                gw.backoff_check()
            return 0
        finally:
            await bridge.close()
    pin = account_hash(gw)
    gw.backoff_check()
    if verify_only and not PROFILE.is_dir():
        raise RuntimeError("No dedicated browser profile exists yet. " + SETUP)
    if setup and not verify_only:
        with setup_lock(gw, "launch.lock"):
            await _stop(gw)
            gw.backoff_check()
            print("In the separate Brave window, complete any Google verification. "
                  "If signed out, sign in to the pinned Gemini account. "
                  "Close only that window once the prompt box appears.", flush=True)
            # Normal interactive Brave. No extension from the owner's regular browser is loaded.
            proc = await asyncio.create_subprocess_exec(
                str(browser_path()), "--user-data-dir=" + str(PROFILE), "--no-first-run",
                "--no-default-browser-check", "--disable-sync", "--disable-background-mode",
                "--app=https://gemini.google.com/app")
            if await proc.wait() != 0:
                raise RuntimeError("The setup window did not exit cleanly. Close it and run setup again.")
        await wait_for_manual_pause(gw)
    notice = pause_notice(gw)
    if notice:
        raise RuntimeError(notice)
    gw.robot_pause_check()
    gw.backoff_check()
    if account_hash(gw) != pin:
        raise RuntimeError("The pinned account changed during setup. " + VERIFY)
    bridge = HeadlessBridge(gw, setup=setup)
    try:
        await bridge.connect()
        result = await asyncio.wait_for(bridge.request({"type": "check"}), 65)
        if result.get("ok") is not True:
            raise RuntimeError("Headless verification was incomplete. " + VERIFY)
    finally:
        await bridge.close()
    if setup:
        gw.robot_pause_check()
        gw.backoff_check()
        if account_hash(gw) != pin:
            raise RuntimeError("The pinned account changed during setup. " + VERIFY)
        gw.atomic_write(MARK, json.dumps({"v": PROTOCOL, "pin": pin}))
        gw.update_settings({"via": "headless"})
    print("Headless Gemini is ready. The pinned account and prompt editor were verified. No prompt was sent.")
    if setup:
        print("New generation commands now use the hidden browser. Use headless-off to restore tab mode.")
    return 0
