"""Smarty Pants as OpenWorker's sandbox: run the agent's shell and file tools in a sealed
Smarty Pants workspace (a Linux VM on your own Macs or your Group's Macs) instead of on
your machine or in an OpenShell sandbox.

OpenWorker (https://github.com/andrewyng/openworker, MIT) already runs its risky tools
through a small "tool runner" that lives in a sandbox and talks JSON lines over a pipe
(`coworker/sandbox`). A provider only has to make a sandbox, start the runner in it and
hand back a pipe. This module is that provider, so every tool (shell, files, grep, git,
background tasks) behaves exactly as it does in OpenShell.

The one thing that is different: a Smarty Pants workspace has no live byte stream yet, only
"run a command" and "read or write a file". So the pipe is a mailbox: each frame the
client sends is dropped into the workspace by one command, and one long command is
always waiting for the next frame the runner writes. That costs about 0.3 to 0.6 seconds
per tool call, which is fine for an agent that thinks for seconds between calls.

Standard library only. Nothing here needs OpenWorker's code to be imported until you call
`install()` or `SmartyPantsProvider.open_runner()` is used by OpenWorker itself.

    export SMARTYPANTS_API_KEY=...          # never in code or chat
    export OPENWORKER_SANDBOX_PROVIDER=smartypants
    python -c "import smartypants_sandbox as s; s.install()"   # or apply openworker-provider.patch

Not for secrets: the workspace is another computer. The project's folders are COPIED in,
and (by default) files the agent changed are copied back when the session ends.
"""

from __future__ import annotations

import base64
import io
import json
import os
import queue
import shlex
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional, Sequence

PROVIDER_NAME = "smartypants"
DEFAULT_BASE_URL = "https://smartypants.network"
GUEST_ROOT = "/work"  # the workspace folder: file calls are relative to it
GUEST_DIR = f"{GUEST_ROOT}/.owr"  # the bridge, the runner file and the mailbox live here, inside the workspace
GUEST_RUN = "/tmp/owr"  # the runner's own folder (socket, pid, log), outside the project folder
GUEST_SOCKET = f"{GUEST_RUN}/r.sock"
SEED_LIMIT_BYTES = 15 * 1024 * 1024  # a workspace takes one file of up to 16 MiB
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".next", "dist", "build", "target", ".tox"}
KEEP_GIT_ENV = "OPENWORKER_SMARTYPANTS_SEED_GIT"  # "1" copies .git too (bigger, but the agent can use git history)
INLINE_FRAME_BYTES = 4 * 1024  # a frame up to this size travels inside the command (a command is limited to 8 KiB of text)
PULL_INLINE_LIMIT = 256 * 1024  # a longer answer is read back as a file


_DEBUG = os.environ.get("OPENWORKER_SMARTYPANTS_DEBUG") == "1"
_T0 = time.time()


def _dbg(*parts: Any) -> None:
    if _DEBUG:
        print(f"[smartypants-sandbox {time.time() - _T0:7.2f}s]", *parts, flush=True)


def _rel(path: str) -> str:
    return path[len(GUEST_ROOT) + 1 :] if path.startswith(GUEST_ROOT + "/") else path


class SmartyPantsError(RuntimeError):
    def __init__(self, message: str, status: int = 0, body: Any = None) -> None:
        super().__init__(message)
        self.status, self.body = status, body


# ---------------------------------------------------------------------------------------
# What runs INSIDE the workspace (Python 3 standard library, shipped as text).
# ---------------------------------------------------------------------------------------
BRIDGE_PY = r'''
import os, socket, sys, threading, time

def serve(d, sock_path):
    os.makedirs(d + "/in", exist_ok=True)
    out = open(d + "/out.log", "ab", buffering=0)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(sock_path)
    closed = threading.Event()
    def down():
        try:
            while True:
                data = s.recv(65536)
                if not data:
                    break
                out.write(data)
        except OSError:
            pass
        open(d + "/closed", "w").close()
        closed.set()
    threading.Thread(target=down, daemon=True).start()
    n = 1
    last = time.time()
    while not closed.is_set():
        p = "%s/in/%d" % (d, n)
        if os.path.exists(p):
            with open(p, "rb") as f:
                data = f.read()
            os.unlink(p)
            try:
                s.sendall(data)
            except OSError:
                break
            n += 1
            last = time.time()
            continue
        try:
            last = max(last, os.path.getmtime(d + "/alive"))
        except OSError:
            pass
        if time.time() - last > 300:   # nobody has asked for anything for five minutes
            break
        time.sleep(0.01)
    try:
        s.close()
    except OSError:
        pass

def pull(d, offset, wait, limit):
    end = time.time() + wait
    try:
        os.utime(d + "/alive", None)
    except OSError:
        open(d + "/alive", "w").close()
    size = 0
    while True:
        try:
            size = os.path.getsize(d + "/out.log")
        except OSError:
            size = 0
        closed = os.path.exists(d + "/closed")
        if size > offset or closed or time.time() >= end:
            break
        time.sleep(0.01)
    data = b""
    if size > offset and size - offset <= limit:
        with open(d + "/out.log", "rb") as f:
            f.seek(offset)
            data = f.read(size - offset)
    sys.stdout.write("%d %d %d\n" % (size, 1 if closed else 0, len(data)))
    sys.stdout.write(data.decode("ascii", "replace"))
    sys.stdout.flush()

if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "serve":
        serve(sys.argv[2], sys.argv[3])
    else:
        pull(sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), int(sys.argv[5]))
'''


# ---------------------------------------------------------------------------------------
# A small client for the Smarty Pants workspace API (the same routes as the Python kit).
# ---------------------------------------------------------------------------------------
class Workspace:
    """One sealed Linux VM. `exec()` runs a shell script; files go in and out in pieces."""

    PIECE = 256 * 1024

    def __init__(self, *, api_key: Optional[str] = None, base_url: Optional[str] = None, minutes: int = 60, where: Any = None,
                 internet: Optional[str] = None, wait_seconds: float = 180, poll_seconds: float = 0.15) -> None:
        self.api_key = api_key or os.environ.get("SMARTYPANTS_API_KEY", "")
        if not self.api_key:
            raise SmartyPantsError("set SMARTYPANTS_API_KEY (a Smarty Pants API key) to use Smarty Pants workspaces")
        self.base = (base_url or os.environ.get("SMARTYPANTS_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.poll = poll_seconds
        body: dict[str, Any] = {"seconds": int(minutes * 60)}
        if where is not None:
            body["where"] = where
        if internet:
            body["internet"] = internet
        session = self._request("POST", "/v1/cpu/sessions", body)
        self.id = session["id"]
        self._path = "/v1/cpu/sessions/" + urllib.parse.quote(self.id, safe="")
        deadline = time.time() + wait_seconds
        try:
            while session["status"] == "queued":
                if time.time() > deadline:
                    raise SmartyPantsError(f"workspace {self.id} still waiting for a Mac after {wait_seconds:g} s")
                time.sleep(max(self.poll, 0.5))
                session = self._request("GET", self._path)
            if session["status"] != "ready":
                raise SmartyPantsError(f"workspace {self.id} ended: {session.get('reason')}")
        except BaseException:
            self.close()
            raise

    # -- http -------------------------------------------------------------------------
    def _request(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.api_key)
        req.add_header("User-Agent", "smartypants-openworker-sandbox/0.1")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            try:
                parsed: Any = json.loads(text)
            except ValueError:
                parsed = text
            raise SmartyPantsError(f"{method} {path} answered {exc.code}: {text[:300]}", exc.code, parsed) from None
        except (urllib.error.URLError, OSError) as exc:
            raise SmartyPantsError(f"cannot reach {self.base}: {exc}") from None
        return json.loads(text) if text.strip() else {}

    def _use(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        for _ in range(120):  # a workspace that is resuming says so; ask again
            try:
                return self._request(method, path, body)
            except SmartyPantsError as exc:
                waiting = isinstance(exc.body, dict) and exc.body.get("error") in ("WORKSPACE_RESUMING", "WORKSPACE_PAUSING")
                if exc.status != 409 or not waiting:
                    raise
                time.sleep(float(exc.body.get("retryAfterSeconds") or 3))
        raise SmartyPantsError("the workspace did not wake up")

    def _wait(self, request_id: int, wait_seconds: float) -> tuple[dict[str, Any], str, str]:
        offsets = {"stdout": 0, "stderr": 0}
        out = {"stdout": [], "stderr": []}
        deadline = time.time() + wait_seconds
        while True:
            r = self._request("GET", "%s/requests/%d?stdoutOffset=%d&stderrOffset=%d" % (self._path, request_id, offsets["stdout"], offsets["stderr"]))
            for stream in ("stdout", "stderr"):
                part = r.get(stream)
                if part:
                    if part.get("text"):
                        out[stream].append(part["text"])
                    offsets[stream] = part["nextOffset"]
            if r["done"]:
                if r.get("error"):
                    raise SmartyPantsError(f"workspace request failed: {r['error']}")
                return r, "".join(out["stdout"]), "".join(out["stderr"])
            if time.time() > deadline:
                raise SmartyPantsError(f"workspace request {request_id} still running after {wait_seconds:g} s")
            time.sleep(self.poll)

    # -- use --------------------------------------------------------------------------
    def exec(self, script: str, timeout: float = 60) -> dict[str, Any]:
        body = {"language": "sh", "sourceB64": base64.b64encode(script.encode()).decode("ascii"), "timeoutSeconds": int(timeout)}
        rid = self._use("POST", self._path + "/exec", body)["requestId"]
        r, stdout, stderr = self._wait(rid, timeout + 30)
        return {"exitCode": r.get("exitCode"), "timedOut": r.get("timedOut"), "stdout": stdout, "stderr": stderr}

    def put_file(self, path: str, data: bytes) -> None:
        if len(data) <= 8 * 1024:
            rid = self._use("POST", self._path + "/files", {"path": path, "contentBase64": base64.b64encode(data).decode("ascii")})["requestId"]
            self._wait(rid, 60)
            return
        for offset in range(0, len(data), self.PIECE):
            piece = base64.b64encode(data[offset : offset + self.PIECE]).decode("ascii")
            rid = self._use("POST", self._path + "/files", {"path": path, "offset": offset, "contentBase64": piece})["requestId"]
            self._wait(rid, 120)

    def get_file(self, path: str) -> bytes:
        quoted = urllib.parse.quote(path, safe="/")
        rid = self._use("GET", self._path + "/files?path=" + quoted)["requestId"]
        try:
            return base64.b64decode(self._wait(rid, 60)[0].get("contentBase64", ""))
        except SmartyPantsError as exc:
            if "TOO_LARGE" not in str(exc):
                raise
        first_rid = self._use("GET", f"{self._path}/files?path={quoted}&offset=0")["requestId"]
        first = self._wait(first_rid, 120)[0]
        parts = [base64.b64decode(first.get("contentBase64", ""))]
        for offset in range(self.PIECE, int(first["size"]), self.PIECE):
            rid = self._use("GET", f"{self._path}/files?path={quoted}&offset={offset}")["requestId"]
            parts.append(base64.b64decode(self._wait(rid, 120)[0].get("contentBase64", "")))
        return b"".join(parts)

    def close(self) -> None:
        try:
            self._request("DELETE", self._path)
        except SmartyPantsError:
            pass


# ---------------------------------------------------------------------------------------
# The pipe: OpenWorker's `Transport` (send, recv_line, close) over a mailbox in the workspace.
# ---------------------------------------------------------------------------------------
class MailboxTransport:
    """One worker thread, one command at a time: a workspace runs a single command at once,
    so a long "wait for the runner" command would hold up everything we want to send. Each
    round therefore hands over what is queued AND waits briefly for the answer, in one command."""

    LISTEN_SECONDS = 1.5  # how long one round waits for the runner while a request is unanswered
    IDLE_LISTEN_EVERY = 10.0  # with nothing asked, look in once in a while (the runner may say something unasked)

    def __init__(self, ws: Workspace, directory: str) -> None:
        self.ws, self.dir = ws, directory
        self._out: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self._send_q: "queue.Queue[bytes]" = queue.Queue()
        self._closed = threading.Event()
        self._buf = b""
        self._seq = 0
        self._offset = 0
        self._outstanding = 0  # requests sent whose answer has not come back
        self._lock = threading.Lock()
        threading.Thread(target=self._worker, daemon=True, name="smartypants-pipe").start()

    # the three calls OpenWorker's client uses
    def send(self, frame: bytes) -> None:
        if self._closed.is_set():
            raise OSError("pipe is closed")
        if frame.startswith(b'{"jsonrpc":"2.0","method":"$/ping"'):
            return  # the keep-alive: our own rounds keep the bridge awake
        if b'"id"' in frame and b'"method"' in frame:
            with self._lock:
                self._outstanding += 1
        self._send_q.put(frame)

    def recv_line(self) -> Optional[bytes]:
        item = self._out.get()
        if item is None:
            self._out.put(None)  # stay closed for any other reader
        return item

    def close(self) -> None:
        self._shut()

    # internals
    def _shut(self) -> None:
        if not self._closed.is_set():
            self._closed.set()
            self._out.put(None)

    def _drain(self) -> list[bytes]:
        frames: list[bytes] = []
        size = 0
        while size < INLINE_FRAME_BYTES:
            try:
                frame = self._send_q.get_nowait()
            except queue.Empty:
                break
            frames.append(frame)
            size += len(frame)
        return frames

    def _drop_in_script(self, frame: bytes) -> str:
        self._seq += 1
        part, final = f"{self.dir}/in/{self._seq}.part", f"{self.dir}/in/{self._seq}"
        return f"printf %s {shlex.quote(base64.b64encode(frame).decode('ascii'))} | base64 -d > {part} && mv {part} {final}"

    def _push_big(self, frame: bytes) -> None:
        """A frame too big for a command's text is written as a file (the worker is the only
        one talking to the workspace, so nothing is waiting behind a running command), then
        moved into place so the bridge never sees half of it."""
        self._seq += 1
        part, final = f"{self.dir}/in/{self._seq}.part", f"{self.dir}/in/{self._seq}"
        self.ws.put_file(_rel(part), frame)
        done = self.ws.exec(f"mv {part} {final}", timeout=30)
        if done["exitCode"] != 0:
            raise OSError(f"could not hand a frame to the workspace: {done['stderr'][-200:]}")

    def _worker(self) -> None:
        while not self._closed.is_set():
            try:
                if self._outstanding <= 0 and self._send_q.empty():
                    try:  # nothing asked and nothing to send: no commands at all, until there is
                        self._send_q.put(self._send_q.get(timeout=self.IDLE_LISTEN_EVERY))
                    except queue.Empty:
                        pass
                frames = self._drain()
                wait = self.LISTEN_SECONDS if (self._outstanding > 0 or frames) else 1.0
                big = [f for f in frames if len(f) > INLINE_FRAME_BYTES]
                small = [f for f in frames if len(f) <= INLINE_FRAME_BYTES]
                for frame in big:
                    self._push_big(frame)
                lines = [self._drop_in_script(f) for f in small]
                lines.append(f"python3 -S {GUEST_DIR}/bridge.py pull {self.dir} {self._offset} {wait:g} {PULL_INLINE_LIMIT}")
                _dbg("round: sending", len(frames), "frame(s), listening", wait, "s from", self._offset)
                got = self.ws.exec("\n".join(lines), timeout=wait + 30)
                if got["exitCode"] != 0:
                    raise OSError(got["stderr"][-200:] or "the workspace command failed")
                header, _, body = got["stdout"].partition("\n")
                size, closed, inline = (int(x) for x in header.split())
                if size > self._offset:
                    if inline and len(body.encode("ascii", "replace")) == inline:
                        chunk = body.encode("ascii", "replace")
                    else:
                        chunk = self.ws.get_file(_rel(self.dir) + "/out.log")[self._offset : size]
                    self._offset = size
                    self._buf += chunk
                    while b"\n" in self._buf:
                        line, self._buf = self._buf.split(b"\n", 1)
                        self._out.put(line + b"\n")
                        if b'"id"' in line and (b'"result"' in line or b'"error"' in line):
                            with self._lock:
                                self._outstanding = max(0, self._outstanding - 1)
                if closed and size <= self._offset:
                    break
            except Exception as exc:  # noqa: BLE001 - the client sees a closed pipe and reconnects
                _dbg("pipe failed:", exc)
                break
        self._shut()


# ---------------------------------------------------------------------------------------
# The provider: what OpenWorker's RunnerWorkspace drives (create, open_runner, destroy).
# ---------------------------------------------------------------------------------------
def _tar_roots(roots: Sequence[dict[str, Any]], keep_git: bool) -> bytes:
    buf = io.BytesIO()
    raw = 0
    too_big = lambda path, size: SmartyPantsError(  # noqa: E731
        f"{path} is too big to copy into a workspace (about {size // 1024 // 1024} MiB; the limit is {SEED_LIMIT_BYTES // 1024 // 1024} MiB packed). "
        "Pick a smaller folder, or let the agent clone it inside the workspace."
    )
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for root in roots:
            base = Path(root["path"])
            tar.add(str(base), arcname=str(base).lstrip("/"), recursive=False)
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS or (d == ".git" and keep_git)]
                for name in [*dirnames, *filenames]:
                    full = Path(dirpath, name)
                    if full.is_symlink() or not (full.is_dir() or full.is_file()):
                        continue
                    if full.is_file():
                        raw += full.stat().st_size
                        if raw > SEED_LIMIT_BYTES * 8:  # stop early: no point packing what cannot fit
                            raise too_big(root["path"], raw)
                    tar.add(str(full), arcname=str(full).lstrip("/"), recursive=False)
    if buf.tell() > SEED_LIMIT_BYTES:
        raise too_big(", ".join(r["path"] for r in roots), buf.tell())
    return buf.getvalue()


def _safe_extract(archive: bytes, roots: Sequence[Path]) -> int:
    """Write back files from a workspace's tar, but only regular files and folders that sit
    inside one of the writable roots. Links, devices and paths that climb out are dropped."""
    written = 0
    resolved = [r.resolve() for r in roots]
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar:
            if not (member.isfile() or member.isdir()):
                continue
            target = (Path("/") / member.name).resolve()
            if not any(target == r or r in target.parents for r in resolved):
                continue
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            src = tar.extractfile(member)
            if src is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".owr-tmp")
            with open(tmp, "wb") as fh:
                fh.write(src.read())
            os.chmod(tmp, member.mode & 0o777)
            os.replace(tmp, target)
            written += 1
    return written


class SmartyPantsProvider:
    name = PROVIDER_NAME
    reports_stages = False

    def __init__(self, *, roots: Sequence[dict[str, Any]], cwd: Optional[str] = None, profile: str = "allowlist", minutes: int = 120,
                 where: Any = None, sync_back: Optional[bool] = None, seed: bool = True, api_key: Optional[str] = None, base_url: Optional[str] = None,
                 extra_hosts: Sequence[str] = (), workspace_factory: Any = None) -> None:
        if not roots:
            raise ValueError("a Smarty Pants workspace needs at least one folder")
        self.roots = [{"path": str(Path(r["path"]).expanduser().resolve()), "writable": bool(r.get("writable"))} for r in roots]
        self.cwd = str(Path(cwd).expanduser().resolve()) if cwd else self.roots[0]["path"]
        self.profile = profile
        self.extra_hosts = list(extra_hosts)
        self.minutes, self.where, self.seed = minutes, where, seed
        self.sync_back = (os.environ.get("OPENWORKER_SMARTYPANTS_SYNC_BACK", "1") != "0") if sync_back is None else sync_back
        self.api_key, self.base_url = api_key, base_url
        self._factory = workspace_factory  # tests hand in a stand-in for the Smarty Pants API
        self.ws: Optional[Workspace] = None
        self._sandbox_name = f"smartypants-{uuid.uuid4().hex[:10]}"
        self._generation = 0
        self.copied = None  # OpenWorker reads this to tell the agent what credentials were copied in: none
        self.notes = ["This is a Smarty Pants workspace (a sealed Linux VM on another computer). Your project folders were copied in; changes are copied back when the session ends."]
        self.reports_blocked = False

    def describe(self) -> dict[str, Any]:
        net = "no internet" if self.profile == "none" else "internet limited to Smarty Pants's reviewed sites (GitHub, PyPI, npm and similar)"
        return {
            "provider": self.name,
            "enforcement": "full",
            "reason": f"Smarty Pants workspace: a separate Linux VM, {net}, no keys or logins copied in",
            "sandbox": self._sandbox_name,
            "workspace": getattr(self.ws, "id", None),
            "credentials": [],
        }

    # -- lifecycle --------------------------------------------------------------------
    def create(self) -> None:
        internet = None if self.profile == "none" else "listed"
        make = self._factory or Workspace
        self.ws = make(api_key=self.api_key, base_url=self.base_url, minutes=self.minutes, where=self.where, internet=internet)
        try:
            self._install_runner()
            if self.seed:
                self._seed()
            self._start_daemon()
        except BaseException:
            self.destroy()
            raise

    def _install_runner(self) -> None:
        assert self.ws is not None
        from coworker.sandbox.bundle import build_runner_zipapp  # OpenWorker's own packer: the runner always matches the client

        self._runner = build_runner_zipapp()
        self.ws.exec(f"mkdir -p {GUEST_DIR} {GUEST_RUN}", timeout=20)
        self.ws.put_file(_rel(GUEST_DIR) + "/bridge.py", BRIDGE_PY.encode())
        self.ws.put_file(_rel(GUEST_DIR) + "/runner.pyz", self._runner.read_bytes())

    def _seed(self) -> None:
        assert self.ws is not None
        archive = _tar_roots(self.roots, keep_git=os.environ.get(KEEP_GIT_ENV) == "1")
        self.ws.put_file(_rel(GUEST_DIR) + "/seed.tgz", archive)
        done = self.ws.exec(f"tar xzf {GUEST_DIR}/seed.tgz --no-same-owner -C / && rm -f {GUEST_DIR}/seed.tgz", timeout=120)
        if done["exitCode"] != 0:
            raise SmartyPantsError(f"could not unpack the project in the workspace: {done['stderr'][-300:]}")

    def _start_daemon(self) -> None:
        assert self.ws is not None
        cwd = shlex.quote(self.cwd)
        script = (
            f"mkdir -p {cwd}; cd {GUEST_RUN}; "
            f"nohup python3 -S {GUEST_DIR}/runner.pyz serve --socket {GUEST_SOCKET} --dir {GUEST_RUN} --cwd {cwd} >{GUEST_RUN}/daemon.log 2>&1 & "
            f"for i in $(seq 1 100); do [ -S {GUEST_SOCKET} ] && exit 0; sleep 0.1; done; cat {GUEST_RUN}/daemon.log; exit 1"
        )
        done = self.ws.exec(script, timeout=40)
        if done["exitCode"] != 0:
            raise SmartyPantsError(f"the tool runner did not start in the workspace: {(done['stdout'] + done['stderr'])[-300:]}")

    def open_runner(self) -> MailboxTransport:
        if self.ws is None:
            raise RuntimeError("the workspace has not been created")
        self._generation += 1
        directory = f"{GUEST_DIR}/pipe{self._generation}"
        script = (
            f"[ -f {GUEST_RUN}/bridge.pid ] && kill $(cat {GUEST_RUN}/bridge.pid) 2>/dev/null; "
            f"mkdir -p {directory}/in && : > {directory}/out.log && : > {directory}/alive; "
            f"nohup python3 -S {GUEST_DIR}/bridge.py serve {directory} {GUEST_SOCKET} >{directory}/bridge.log 2>&1 & echo $! > {GUEST_RUN}/bridge.pid; sleep 0.2; "
            f"kill -0 $(cat {GUEST_RUN}/bridge.pid) || (cat {directory}/bridge.log; exit 1)"
        )
        done = self.ws.exec(script, timeout=30)
        if done["exitCode"] != 0:
            raise OSError(f"the pipe bridge did not start in the workspace: {(done['stdout'] + done['stderr'])[-300:]}")
        return MailboxTransport(self.ws, directory)

    def add_hosts(self, hosts: Sequence[str]) -> None:
        raise NotImplementedError("a Smarty Pants workspace's site list is fixed when it opens")

    def remove_hosts(self, hosts: Sequence[str]) -> None:
        raise NotImplementedError("a Smarty Pants workspace's site list is fixed when it opens")

    def pull_changes(self) -> int:
        """Copy files the agent changed in writable folders back to this machine. Only plain
        files and folders inside those folders come back; nothing is deleted."""
        writable = [Path(r["path"]) for r in self.roots if r["writable"]]
        if self.ws is None or not writable:
            return 0
        paths = " ".join(shlex.quote(str(p).lstrip("/")) for p in writable)
        done = self.ws.exec(f"tar czf {GUEST_DIR}/back.tgz -C / {paths} 2>/dev/null; echo $?", timeout=120)
        if done["exitCode"] != 0:
            return 0
        return _safe_extract(self.ws.get_file(_rel(GUEST_DIR) + "/back.tgz"), writable)

    def destroy(self) -> None:
        ws, self.ws = self.ws, None
        if ws is None:
            return
        try:
            if self.sync_back:
                self.ws = ws
                try:
                    self.pull_changes()
                finally:
                    self.ws = None
        except Exception:  # noqa: BLE001 - a failed copy-back must not leave the workspace running
            pass
        ws.close()


# ---------------------------------------------------------------------------------------
# Wiring without a fork: teach an installed OpenWorker the name `smartypants`.
# ---------------------------------------------------------------------------------------
def install() -> None:
    """Make `OPENWORKER_SANDBOX_PROVIDER=smartypants` (or `sandbox_provider = "smartypants"`
    in config.toml) work in an unmodified OpenWorker. Call it once, before OpenWorker opens a
    session (for example from a `sitecustomize.py` or your launcher). The upstream-style
    change is `openworker-provider.patch`."""
    from coworker.sandbox import selection, workspace

    if PROVIDER_NAME not in selection.KNOWN:
        selection.KNOWN = (*selection.KNOWN, PROVIDER_NAME)
    original = workspace.open_workspace
    if getattr(original, "_smartypants", False):
        return

    def open_workspace(*, cwd, provider=None, roots=None, session_id="", agent="", network_profile=None, start=True, **rest):
        if workspace.provider_name(provider) != PROVIDER_NAME:
            return original(cwd=cwd, provider=provider, roots=roots, session_id=session_id, agent=agent, network_profile=network_profile, start=start, **rest)
        from coworker.sandbox.network_profiles import check, default_profile
        from coworker.sandbox.registry import SandboxRegistry

        listed = [{"path": str(r.path), "writable": bool(r.writable)} for r in (roots or [])] or [{"path": str(cwd), "writable": True}]
        profile = check((network_profile or "").strip().lower() or default_profile())
        where = os.environ.get("OPENWORKER_SMARTYPANTS_WHERE")  # "mine", or a Group id
        provider_obj = SmartyPantsProvider(
            roots=listed, cwd=str(cwd), profile=profile, where=({"group": where} if where and where != "mine" else where) or None
        )
        return workspace.RunnerWorkspace(
            provider_obj, cwd=cwd, registry=SandboxRegistry(), session_id=session_id, agent=agent, live_roots=roots, start=start
        )

    open_workspace._smartypants = True  # type: ignore[attr-defined]
    workspace.open_workspace = open_workspace
