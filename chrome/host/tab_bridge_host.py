"""Tab bridge for gemweb tab mode: a router between gemweb (local TCP, JSON lines) and the browser
extension (native messaging frames on stdin/stdout).

The native host starts run() when the extension's first frame is "bridge_hello". From then on this
process lives exactly as long as the extension's port: EOF on stdin removes the bridge file, closes
every socket and ends the process.

It only routes. A job, probe or fetch from a gemweb program goes down to the extension; progress,
result, chunk and error frames come back and are handed to the program that owns the id, whole:
fields this file does not know (tab, timing, source, why and whatever comes later) pass untouched
in both directions. The one thing it adds is attachment bytes: a job names files by path, the
extension gets them as base64 "file" frames instead (it cannot read the disk). Only pictures are
attached, and never a file from the private sign-in folder.

No sign-in data of any kind passes through here: the page in the browser does all of that itself.
The secret in the bridge file is a local pairing value made fresh at every start; it is never
logged, printed or sent: both ends prove that they hold it (a challenge and two HMAC answers).
The bridge file is a credential: it is written for the owner only, in a folder only the owner may
open. Standard library only; this file never loads the gemweb program."""
import base64
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import socket
import stat
import struct
import threading
import time
from pathlib import Path

BRIDGE_V = 1
TABS_MAX = 4
CHUNK_BYTES = 262144  # raw bytes per "file" frame (about 350 KB as base64)
NATIVE_MAX = 1048576  # bytes per native frame down to the extension (the browser's own limit)
UP_MAX = 8 * 1048576  # bytes per native frame up from the extension (the browser sets no limit there)
UP_SKIP_MAX = 128 * 1048576  # a larger frame than UP_MAX is read and dropped, up to this size
LINE_MAX = 1048576  # bytes per JSON line on the socket
FILES_MAX = 10
FILE_BYTES_MAX = 20 * 1024 * 1024
JOB_BYTES_MAX = 60 * 1024 * 1024
FETCH_MAX = 64 * 1024 * 1024
CLIENTS_MAX = 16  # gemweb programs that showed the secret
GREETING_MAX = 8  # connections that have not shown it yet (more are closed at once)
HELLO_TIMEOUT = 5.0
REFUSE_DRAIN = 0.5  # seconds a refused connection is read on, so that it sees its error
OUT_BYTES_MAX = 96 * 1048576  # answers waiting for one program that reads too slowly
OUT_COUNT_MAX = 4096
PING_EVERY = 20.0
PONG_FRESH = 45.0  # "ext" in a pong: the extension answered a ping this recently
SEND_TIMEOUT = 30.0  # a gemweb program that stops reading for this long is dropped
BUSY_TRIES = 20  # a move or removal of the bridge file is tried this often while another program has it open
BUSY_PAUSE = 0.05  # seconds between two such tries
HEAD_BYTES = 32  # what is looked at of an attachment to see that it is a picture

PRIVATE = Path(os.environ.get("GEMWEB_PRIVATE") or Path.home() / ".gemini_webapi_private")
BRIDGE_FILE = PRIVATE / "bridge" / "bridge.json"
LOG_FILE = PRIVATE / "logs" / "tab_bridge.jsonl"

NAME = re.compile(r"[A-Za-z0-9_.:-]{1,64}")  # ids and leases: short plain tokens (they reach the log)
NONCE = re.compile(r"[0-9a-f]{32}")
PROOF_CLIENT = "gemweb-tab-client:"  # what the program signs: this, the host's nonce, its own nonce
PROOF_HOST = "gemweb-tab-host:"  # what the host signs back: this, the program's nonce, the host's nonce
SKIPPED = object()  # read_frame: a frame over the limit was read and dropped
CODE = re.compile(r"[a-z_]{1,40}")
UP = ("progress", "result", "chunk", "error")  # what the extension may send for a request
HEIF_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1",
               b"avif", b"avis")
BMP_HEADERS = (12, 40, 52, 56, 64, 108, 124)  # the sizes a BMP's second header may have
LOG_WORDS = ("reply_kind", "redo_skipped", "build")  # timing values that are short plain words, kept in the log
WORD = re.compile(r"[A-Za-z0-9_-]{1,40}")  # such a word: no dot, colon, slash or space, so never a host or a path


def ping_every():
    """PING_EVERY, or the test override GEMWEB_TAB_PING (seconds)."""
    try:
        v = float(os.environ.get("GEMWEB_TAB_PING") or 0)
    except ValueError:
        v = 0
    return v if v > 0 else PING_EVERY


class JobError(Exception):
    """A request refused by the host itself: answered to the program, never sent to the extension."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class LineTooLong(Exception):
    pass


def proof(secret, label, first, second):
    """What one end shows instead of the secret: HMAC-SHA256 over a label and both nonces."""
    return hmac.new(secret.encode("ascii"), (label + first + second).encode("ascii"), hashlib.sha256).hexdigest()


def pid_alive(pid):
    """Whether a process with this id runs now. (Never os.kill on Windows: that ends the process.)"""
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k.OpenProcess(0x1000 | 0x00100000, False, pid)  # query limited information, synchronize
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it is there, and it is not ours
        try:
            return k.WaitForSingleObject(handle, 0) == 0x102  # timeout: it has not ended
        finally:
            k.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def owner_only(folder):
    """Make the folder the owner's alone. POSIX: mode 0700. Windows: an ACL entry for this user that
    its files inherit, and no inherited entries. Raises when that fails and the folder lies outside
    the user's profile (inside it, the profile's own protection stands)."""
    folder = Path(folder)
    if os.name != "nt":
        os.chmod(folder, 0o700)
        return
    import subprocess
    user = os.environ.get("USERNAME") or ""
    domain = os.environ.get("USERDOMAIN") or ""
    names = ([f"{domain}\\{user}"] if domain and user else []) + ([user] if user else [])
    quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # never the pipes to the extension
    done = False
    for name in names:
        try:  # the grant first: the inherited entries go only once the owner's own entry is there
            if subprocess.run(["icacls", str(folder), "/grant:r", f"{name}:(OI)(CI)F"], **quiet).returncode == 0:
                done = subprocess.run(["icacls", str(folder), "/inheritance:r"], **quiet).returncode == 0
                break
        except (OSError, subprocess.SubprocessError):
            break
    if done:
        return
    try:
        inside = folder.resolve().is_relative_to(Path.home().resolve())
    except (OSError, ValueError, RuntimeError):
        inside = False
    if not inside:
        raise PermissionError("the bridge folder could not be made private")


def read_frame(stream, limit=NATIVE_MAX):
    """One native frame as an object; None at EOF; SKIPPED for a frame over the limit that was read
    and dropped. Raises on a frame too large even for that, or an unreadable one."""
    head = stream.read(4)
    if len(head) < 4:
        return None
    size = struct.unpack("<I", head)[0]
    if size > limit:
        if size > UP_SKIP_MAX:
            raise ValueError("frame too large")
        while size > 0:
            piece = stream.read(min(size, 1048576))
            if not piece:
                return None
            size -= len(piece)
        return SKIPPED
    body = stream.read(size)
    if len(body) < size:
        return None
    return json.loads(body.decode("utf-8"))


def encode(obj):
    """UTF-8 JSON without raw newlines (plain ASCII escapes when the text holds a lone surrogate)."""
    try:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def frame(obj):
    data = encode(obj)
    if len(data) > NATIVE_MAX:
        raise JobError("too_large", "the message is larger than the browser accepts in one piece (1 MiB)")
    return struct.pack("<I", len(data)) + data


def valid(name):
    return isinstance(name, str) and NAME.fullmatch(name) is not None


def word(text):
    return isinstance(text, str) and WORD.fullmatch(text) is not None


def busy_retry(step):
    """Run step(). On Windows a file that another program has open just now cannot be replaced or
    removed (PermissionError): a gemweb program that waits for the bridge reads the bridge file twice
    a second. So it is tried again a few times before the error is passed on."""
    for left in range(BUSY_TRIES - 1, -1, -1):
        try:
            return step()
        except PermissionError:
            if not left:
                raise
            time.sleep(BUSY_PAUSE)


def picture_kind(head):
    """The picture type the first bytes of a file show (png, jpeg, webp, gif, heif, avif, bmp), or
    None when they show no picture."""
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[4:8] == b"ftyp" and head[8:12] in HEIF_BRANDS:
        return "avif" if head[8:12] in (b"avif", b"avis") else "heif"
    if head[:2] == b"BM" and len(head) >= 18 and struct.unpack("<I", head[14:18])[0] in BMP_HEADERS:
        return "bmp"
    return None


def plain_path(path):
    """A path as text that can be compared: absolute, one spelling of case and separators, without
    the long-path prefix of Windows and without a separator at its end."""
    text = os.path.normcase(os.path.abspath(path))
    for prefix, start in (("\\\\?\\unc\\", "\\\\"), ("\\\\?\\", "")):
        if text.startswith(prefix):
            text = start + text[len(prefix):]
            break
    return text.rstrip("\\/") or text


def in_private(path):
    """Whether a path lies in the private sign-in folder (or is that folder), as it is written or
    once every link in it is followed. Only names are compared: the folder is neither listed nor
    read, and the file is not opened."""
    homes = {plain_path(PRIVATE), plain_path(os.path.realpath(PRIVATE))}
    for name in (plain_path(path), plain_path(os.path.realpath(path))):
        for home in homes:
            if name == home or name.startswith(home + os.sep):
                return True
    return False


class Request:
    def __init__(self, client, rid, kind, lease, files=0):
        self.client, self.id, self.kind, self.lease, self.files = client, rid, kind, lease, files
        self.started = time.monotonic()
        self.bytes = 0  # fetched so far


class Client:
    """One connected gemweb program."""

    def __init__(self, bridge, sock):
        self.bridge, self.sock = bridge, sock
        self.lock = threading.Lock()  # around writes to this socket
        self.open = True
        self.ids = set()
        self.buf = bytearray()
        self.seen = 0  # bytes of buf already searched for a newline
        self.nonce = secrets.token_hex(16)  # this connection's challenge
        self.out = None  # the queue of the writer thread (None until the hello is done)
        self.writer = None
        self.waiting = 0  # bytes in self.out

    def send(self, obj):
        """Hand one message to this program. Before the hello is done it is written here (the
        connection's own thread); afterwards it is only queued for the writer thread, so a program
        that stops reading never holds up anybody else. A full queue ends the connection."""
        data = encode(obj) + b"\n"
        if len(data) > LINE_MAX:
            if obj.get("type") not in UP:
                return False
            data = encode({"type": "error", "id": obj.get("id"), "code": "internal",
                           "message": "the answer was larger than one line may be"}) + b"\n"
        with self.lock:
            if not self.open:
                return False
            if self.out is None:
                try:
                    self.sock.sendall(data)
                    return True
                except OSError:
                    self.open = False
            elif self.waiting + len(data) <= OUT_BYTES_MAX and self.out.qsize() < OUT_COUNT_MAX:
                self.waiting += len(data)
                self.out.put(data)
                return True
        self.close()  # the reader thread then ends and cleans up
        return False

    def start_writer(self):
        self.out = queue.Queue()
        self.writer = threading.Thread(target=self.write_loop, daemon=True)
        self.writer.start()

    def write_loop(self):
        while True:
            data = self.out.get()
            if data is None:
                return
            try:
                self.sock.sendall(data)  # at most SEND_TIMEOUT s (the socket's timeout)
            except OSError:
                self.close()
                return
            with self.lock:
                self.waiting -= len(data)

    def close(self):
        self.open = False
        if self.out is not None:
            self.out.put(None)
        for step in (lambda: self.sock.shutdown(socket.SHUT_RDWR), self.sock.close):
            try:
                step()
            except OSError:
                pass

    def refuse(self, code, message):
        """An error for the whole connection, then a close that lets the program read it: closing
        with unread input would reset the connection and lose the error on its way."""
        self.error(None, code, message)
        if self.out is not None:  # what is queued goes out first
            self.out.put(None)
            self.writer.join(2)
        try:
            self.sock.shutdown(socket.SHUT_WR)
            self.sock.settimeout(0.25)
            end = time.monotonic() + REFUSE_DRAIN
            while time.monotonic() < end and self.sock.recv(65536):
                pass
        except OSError:
            pass
        self.close()

    def read_line(self, deadline=None):
        """The next line without its newline; None when the program left. With a deadline the whole
        line has to arrive before it (socket.timeout otherwise)."""
        while True:
            i = self.buf.find(b"\n", self.seen)
            if i >= 0:
                line = bytes(self.buf[:i])
                del self.buf[:i + 1]
                self.seen = 0
                if len(line) + 1 > LINE_MAX:
                    raise LineTooLong()
                return line
            self.seen = len(self.buf)
            if len(self.buf) >= LINE_MAX:
                raise LineTooLong()
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise socket.timeout()
                self.sock.settimeout(left)
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                if deadline is not None:
                    raise
                if not self.open:
                    return None
                continue  # idle: the timeout only limits how long a write may block
            if not data:
                return None
            self.buf += data

    def error(self, rid, code, message):
        return self.send({"type": "error", "id": rid, "code": code, "message": message[:200]})

    def handshake(self):
        """Both ends show that they hold the secret of the bridge file, and neither sends it: the
        host's challenge goes out first, the program answers with its own nonce and its proof, and
        the host's hello carries the host's proof."""
        refusal = "the first line must be hello with a proof of the bridge file's secret"
        mine = self.bridge.secret
        try:
            self.sock.settimeout(HELLO_TIMEOUT)
            if not self.send({"type": "challenge", "v": BRIDGE_V, "nonce": self.nonce}):
                return False
            msg = json.loads(self.read_line(time.monotonic() + HELLO_TIMEOUT) or b"null")
        except Exception:  # too slow, too long, not JSON
            msg = None
        theirs, shown = (msg.get("nonce"), msg.get("proof")) if isinstance(msg, dict) else (None, None)
        good = (isinstance(msg, dict) and msg.get("type") == "hello" and msg.get("v") == BRIDGE_V
                and isinstance(theirs, str) and NONCE.fullmatch(theirs) is not None and theirs != self.nonce
                and isinstance(shown, str)
                and hmac.compare_digest(shown.encode("utf-8", "replace"),
                                        proof(mine, PROOF_CLIENT, self.nonce, theirs).encode("ascii")))
        if not good:
            self.refuse("bad_secret", refusal)
            return False
        if not self.bridge.admit(self):
            self.refuse("busy", "too many gemweb programs are connected to the tab bridge")
            return False
        self.sock.settimeout(SEND_TIMEOUT)
        if not self.send({"type": "hello", "ok": True, "v": BRIDGE_V, "host_pid": os.getpid(),
                          "ext_version": self.bridge.ext_version, "tabs_max": self.bridge.tabs_max,
                          "proof": proof(mine, PROOF_HOST, theirs, self.nonce)}):
            return False
        self.start_writer()
        return True

    def run(self):
        try:
            try:
                greeted = self.handshake()
            finally:
                self.bridge.greeted()
            if greeted:
                while self.open:
                    try:
                        line = self.read_line()
                    except LineTooLong:
                        self.refuse("bad_message", "a line was longer than 1 MiB")
                        break
                    if line is None:
                        break
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        self.error(None, "bad_message", "a line was not JSON")
                        continue
                    if not isinstance(msg, dict):
                        self.error(None, "bad_message", "a line was not a JSON object")
                        continue
                    self.bridge.from_client(self, msg)
        except Exception:
            pass
        finally:
            self.bridge.drop(self)


class Bridge:
    def __init__(self, hello, stdin, stdout):
        self.stdin, self.stdout = stdin, stdout
        version = hello.get("version")
        self.ext_version = version[:20] if isinstance(version, str) else ""
        tabs = hello.get("tabs_max")
        self.tabs_max = min(tabs, TABS_MAX) if isinstance(tabs, int) and not isinstance(tabs, bool) and tabs > 0 \
            else TABS_MAX
        self.secret = secrets.token_hex(32)
        self.native_lock = threading.Lock()  # around writes to the extension
        self.state = threading.Lock()  # clients, active, leases
        self.clients = set()  # the programs that showed the secret
        self.greeting = 0  # connections still in their hello
        self.active = {}  # request id -> Request
        self.leases = {}  # lease -> the Client that used it last
        self.last_pong = time.monotonic()  # the hello itself counts as a sign of life
        self.ending = threading.Lock()
        self.listener = None
        self.started = time.time()

    # ---- start and end ----

    def start(self):
        self.clear_stale()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: nobody else may bind this port beside us
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(CLIENTS_MAX)
        self.listener = s
        # The file first, "bridge_ready" after it: the extension hears "ready" only from a helper that
        # truly started. (An extension that saw "ready" starts a helper that ends again every 2 s.)
        # No program is answered before the accept thread runs, so "ready" still reaches the extension
        # before any job does.
        self.write_file(s.getsockname()[1])
        self.to_extension([frame({"type": "bridge_ready", "v": BRIDGE_V, "host_pid": os.getpid()})])
        threading.Thread(target=self.accept_loop, daemon=True).start()
        threading.Thread(target=self.ping_loop, daemon=True).start()

    def clear_stale(self):
        """A bridge file left by a host that was killed: nobody listens for it any more."""
        try:
            with open(BRIDGE_FILE, encoding="utf-8") as f:
                pid = json.load(f).get("pid")
        except FileNotFoundError:
            return
        except Exception:
            pid = None  # not readable as a bridge file: nobody can use it
        if not pid_alive(pid):
            try:
                BRIDGE_FILE.unlink()
            except OSError:
                pass

    def write_file(self, port):
        """The bridge file is a credential (port and pairing secret): its folder is the owner's
        alone and the file is made with owner-only rights."""
        BRIDGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        owner_only(BRIDGE_FILE.parent)
        tmp = BRIDGE_FILE.with_name(f"bridge.{os.getpid()}.tmp")
        data = {"v": BRIDGE_V, "port": port, "secret": self.secret, "pid": os.getpid(),
                "started": self.started, "ext_version": self.ext_version}
        try:
            try:
                tmp.unlink()  # a leftover of an earlier process with this id
            except OSError:
                pass
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data))
                f.flush()
                os.fsync(f.fileno())
            busy_retry(lambda: os.replace(tmp, BRIDGE_FILE))  # a reader may have the old file open just now
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def remove_file(self):
        """Only our own: a newer host may have written its file already."""
        try:
            with open(BRIDGE_FILE, encoding="utf-8") as f:
                mine = json.load(f).get("pid") == os.getpid()
            if mine:
                busy_retry(BRIDGE_FILE.unlink)
        except Exception:
            pass

    def shutdown(self):
        """The port to the extension is gone (or broke): leave nothing behind. Never returns."""
        if not self.ending.acquire(blocking=False):
            threading.Event().wait()  # another thread is already ending the process
        try:
            self.remove_file()
            try:
                self.listener.close()
            except Exception:
                pass
            for c in list(self.clients):
                c.close()
        finally:
            os._exit(0)

    def serve(self):
        """The main thread: frames from the extension until EOF."""
        try:
            while True:
                msg = read_frame(self.stdin, UP_MAX)
                if msg is None:
                    break
                if msg is SKIPPED:
                    continue  # one oversized frame is dropped; its request ends by its own timeout
                try:
                    self.from_extension(msg)
                except Exception:
                    pass  # one odd frame never ends the bridge
        except Exception:
            pass  # an unreadable frame: the stream cannot be trusted any more
        self.shutdown()

    # ---- the extension side ----

    def to_extension(self, frames):
        """Write these frames in one piece (a job and its file frames stay together)."""
        try:
            with self.native_lock:
                for data in frames:
                    self.stdout.write(data)
                    self.stdout.flush()
        except JobError:
            raise
        except Exception:
            self.shutdown()

    def ping_loop(self):
        n, every = 0, ping_every()
        while True:
            n += 1
            self.to_extension([frame({"type": "ping", "n": n})])
            time.sleep(every)

    def from_extension(self, msg):
        if not isinstance(msg, dict):
            return
        kind = msg.get("type")
        if kind == "pong":
            self.last_pong = time.monotonic()
            return
        rid = msg.get("id")
        if kind not in UP or not isinstance(rid, str):
            return  # unknown types are ignored
        final = kind in ("result", "error")
        too_big = False
        with self.state:
            req = self.active.get(rid)
            if req is None:
                return  # its program left, or it ended already
            if kind == "chunk":
                data = msg.get("data")
                req.bytes += len(data) * 3 // 4 if isinstance(data, str) else 0
                too_big = req.bytes > FETCH_MAX
            if final or too_big:
                self.forget(req)
        if too_big:
            self.job_log(req, "too_large")
            req.client.error(rid, "too_large", "the image is larger than 64 MiB")
            return
        if final:
            self.job_log(req, msg)
        req.client.send(msg)

    # ---- the gemweb side ----

    def accept_loop(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            with self.state:
                full = self.greeting >= GREETING_MAX
                if not full:
                    self.greeting += 1
            if full:  # too many connections that have not shown the secret: closed at once, no thread
                try:
                    sock.close()
                except OSError:
                    pass
                continue
            threading.Thread(target=Client(self, sock).run, daemon=True).start()

    def admit(self, client):
        """A connection showed the secret: it becomes a client unless CLIENTS_MAX are connected."""
        with self.state:
            if len(self.clients) >= CLIENTS_MAX:
                return False
            self.clients.add(client)
            return True

    def greeted(self):
        """A connection's hello is over (accepted, refused or gone)."""
        with self.state:
            self.greeting -= 1

    def forget(self, req):
        """Under self.state."""
        self.active.pop(req.id, None)
        req.client.ids.discard(req.id)

    def drop(self, client):
        """The program left: stop what it was running and free its tabs."""
        client.close()
        with self.state:
            self.clients.discard(client)
            reqs = [self.active[i] for i in list(client.ids) if i in self.active]
            for req in reqs:
                self.forget(req)
            leases = [k for k, c in self.leases.items() if c is client]
            for k in leases:
                del self.leases[k]
        for req in reqs:
            self.job_log(req, "client_gone")
        frames = [frame({"type": "cancel", "id": r.id}) for r in reqs] \
            + [frame({"type": "release", "lease": k}) for k in leases]
        if frames:
            self.to_extension(frames)

    def from_client(self, client, msg):
        kind, rid = msg.get("type"), msg.get("id")
        if not isinstance(rid, str):
            rid = None
        if kind == "ping":
            client.send({"type": "pong", "id": rid,
                         "ext": time.monotonic() - self.last_pong < PONG_FRESH * ping_every() / PING_EVERY})
        elif kind == "release":
            lease = msg.get("lease")
            with self.state:
                mine = valid(lease) and self.leases.get(lease) is client
                if mine:
                    del self.leases[lease]
            if mine:
                self.to_extension([frame({"type": "release", "lease": lease})])
        elif kind == "cancel":
            with self.state:
                req = self.active.get(rid)
                mine = req is not None and req.client is client
            if mine:
                self.to_extension([frame({"type": "cancel", "id": rid})])
        elif kind in ("job", "probe", "fetch"):
            self.request(client, kind, rid, msg)
        else:
            client.error(rid, "bad_message", "unknown message type")

    def request(self, client, kind, rid, msg):
        lease = msg.get("lease")
        problem = None
        if not valid(rid):
            rid, problem = (rid if valid(rid) else None), "the id must be a short plain token"
        elif not valid(lease) and not (kind == "probe" and lease is None):
            problem = "the lease must be a short plain token"
        elif kind == "fetch" and not isinstance(msg.get("url"), str):
            problem = "fetch needs a url"
        elif kind == "job" and not isinstance(msg.get("prompt"), str):
            problem = "job needs a prompt"
        elif kind == "job" and not isinstance(msg.get("files", []), list):
            problem = "files must be a list"
        if problem:
            client.error(rid, "bad_message", problem)
            return
        files = msg.get("files") or [] if kind == "job" else []
        req = Request(client, rid, kind, lease, len(files))
        with self.state:
            duplicate = rid in self.active
            if not duplicate:
                self.active[rid] = req
                client.ids.add(rid)
        if duplicate:
            client.error(rid, "duplicate_id", "that id is already running")
            return
        try:
            frames = self.job_frames(msg, files) if kind == "job" else [frame(msg)]
            with self.state:
                if lease is not None:
                    self.leases[lease] = client
            self.to_extension(frames)
        except JobError as e:
            with self.state:
                self.forget(req)
            self.job_log(req, e.code)
            client.error(rid, e.code, e.message)

    def job_frames(self, msg, files):
        """The job frame (files as index, name, type and size, no paths), then every file's bytes."""
        if len(files) > FILES_MAX:
            raise JobError("too_large", f"at most {FILES_MAX} files go into one message")
        blobs, listed, total = [], [], 0
        for i, f in enumerate(files):
            path = f.get("path") if isinstance(f, dict) else None
            if not isinstance(path, str) or not path:
                raise JobError("bad_message", f"file {i + 1} has no path")
            try:
                if in_private(path):  # before anything of it is opened
                    raise JobError("file_unreadable", f"file {i + 1} lies in gemweb's private sign-in folder: "
                                                      "nothing from that folder is ever attached")
                st = os.stat(path)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError("not a regular file")
                if st.st_size <= FILE_BYTES_MAX and total + st.st_size <= JOB_BYTES_MAX:
                    with open(path, "rb") as fh:
                        head = fh.read(HEAD_BYTES)
                        if picture_kind(head) is None:  # the page would upload it to the chat as it is
                            raise JobError("file_unreadable", f"file {i + 1} is not a picture (PNG, JPEG, WebP, "
                                                              "GIF, HEIC, AVIF or BMP): only pictures are attached")
                        data = head + fh.read(FILE_BYTES_MAX + 1 - len(head))
                else:
                    data = None
            except (OSError, ValueError):
                raise JobError("file_unreadable", f"file {i + 1} could not be read") from None
            if data is None or len(data) > FILE_BYTES_MAX:
                if data is None and st.st_size <= FILE_BYTES_MAX:
                    raise JobError("too_large", "the files of one message are larger than 60 MiB together")
                raise JobError("too_large", f"file {i + 1} is larger than 20 MiB")
            total += len(data)
            if total > JOB_BYTES_MAX:
                raise JobError("too_large", "the files of one message are larger than 60 MiB together")
            name, mime = f.get("name"), f.get("mime")
            name = name if isinstance(name, str) and name else os.path.basename(path)
            mime = mime if isinstance(mime, str) and mime else "application/octet-stream"
            listed.append({"index": i, "name": name[:255], "mime": mime[:100], "size": len(data)})
            blobs.append(data)
        head = frame({**msg, "files": listed})  # too_large here: nothing was sent yet
        rid = msg["id"]

        def frames():
            yield head
            for i, data in enumerate(blobs):
                count = max(1, -(-len(data) // CHUNK_BYTES))
                for seq in range(count):
                    part = data[seq * CHUNK_BYTES:(seq + 1) * CHUNK_BYTES]
                    yield frame({"type": "file", "id": rid, "index": i, "seq": seq, "last": seq == count - 1,
                                 "data": base64.b64encode(part).decode("ascii")})
        return frames()

    # ---- the log ----

    def job_log(self, req, end):
        """One line per ended request: id, kind, how it ended, counts and durations, and the short
        plain words an answer carries (which tab, how the reply was judged, original or copy). Never a
        prompt, a file name, an address, free text or the secret."""
        entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "id": req.id, "kind": req.kind,
                 "secs": round(time.monotonic() - req.started, 2)}
        if req.files:
            entry["files"] = req.files
        if isinstance(end, str):
            entry["code"] = end
        else:
            result = end.get("type") == "result"
            if result:
                entry["ok"] = True
                images = end.get("images")
                if isinstance(images, list):
                    entry["images"] = len(images)
                if isinstance(end.get("bytes"), int):
                    entry["bytes"] = end["bytes"]
            else:
                code = end.get("code")
                entry["code"] = code if isinstance(code, str) and CODE.fullmatch(code) else "unknown"
            timing = end.get("timing")
            if isinstance(timing, dict):
                kept = {k: v for k, v in timing.items() if valid(k)
                        and (isinstance(v, (int, float)) and not isinstance(v, bool) or k in LOG_WORDS and word(v))}
                if kept or result:
                    entry["timing"] = kept
            for key in ("tab", "source", "why"):
                if word(end.get(key)):
                    entry[key] = end[key]
        self.log_line(entry)

    def log_line(self, entry):
        try:
            if not LOG_FILE.parent.is_dir():
                LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
                if os.name != "nt":
                    os.chmod(LOG_FILE.parent, 0o700)
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=True) + "\n")
        except Exception:
            pass


def run(hello, stdin, stdout):
    """Bridge mode of the native host. hello is the extension's first frame (already checked for the
    feed owner by the caller); stdin and stdout are the binary pipes to the extension."""
    if not isinstance(hello, dict) or hello.get("v") != BRIDGE_V:
        stdout.write(frame({"type": "bridge_refused", "code": "bad_message",
                            "error": "this gemweb helper speaks tab bridge version 1 only"}))
        stdout.flush()
        return 0
    bridge = Bridge(hello, stdin, stdout)
    try:
        bridge.start()
    except Exception as e:
        # Not "bridge_refused": an extension reads that as "another profile owns the feed" and does not
        # start the helper again for 10 minutes. A helper that could not start says "bridge_failed" (an
        # extension that does not know the word ignores it) and ends: the closed port alone makes the
        # extension start a helper again, after 2 s and then every 30 s.
        try:
            stdout.write(frame({"type": "bridge_failed", "code": "start_failed",
                                "error": f"the tab bridge could not start ({type(e).__name__})"}))
            stdout.flush()
        except Exception:
            pass
        bridge.log_line({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": "start", "code": "start_failed",
                         "error": type(e).__name__})
        bridge.remove_file()
        try:
            bridge.listener.close()
        except Exception:
            pass
        return 1
    bridge.serve()  # ends the process itself
    return 0
