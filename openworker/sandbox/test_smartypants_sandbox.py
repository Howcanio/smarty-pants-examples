"""Offline tests: no Smarty Pants account needed. The workspace is stood in for by a local
folder and `sh`, so the bridge, the mailbox and (when OpenWorker is installed) the REAL tool
runner are exercised end to end.

    pip install aisuite pytest pyyaml
    PYTHONPATH=/path/to/openworker pytest openworker/sandbox
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import smartypants_sandbox as sb  # noqa: E402


class LocalWorkspace:
    """What `Workspace` does, on this machine: `exec` runs sh, files are plain files."""

    def __init__(self, root: Path, **_: object) -> None:
        self.root = root
        self.id = "local"
        self.closed = False

    def exec(self, script: str, timeout: float = 60) -> dict:
        done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, cwd=self.root, timeout=timeout)
        return {"exitCode": done.returncode, "timedOut": False, "stdout": done.stdout, "stderr": done.stderr}

    def put_file(self, path: str, data: bytes) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def get_file(self, path: str) -> bytes:
        return (self.root / path).read_bytes()

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def guest(monkeypatch):
    """A fake workspace folder with the module's guest paths pointed at it."""
    base = Path(tempfile.mkdtemp(prefix="owt-"))  # short: a Unix socket path is limited to about 100 bytes
    monkeypatch.setattr(sb, "GUEST_ROOT", str(base))
    monkeypatch.setattr(sb, "GUEST_DIR", f"{base}/.owr")
    monkeypatch.setattr(sb, "GUEST_RUN", f"{base}/run")
    monkeypatch.setattr(sb, "GUEST_SOCKET", f"{base}/run/r.sock")
    yield base


def _tar(entries: list[tuple[str, bytes | None, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(data or b"")
                tar.addfile(info, io.BytesIO(data or b""))
            elif kind == "symlink":
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tar.addfile(info)
            else:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
    return buf.getvalue()


def test_copy_back_only_plain_files_inside_the_writable_folder(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()
    rel = str(root).lstrip("/")
    archive = _tar(
        [
            (f"{rel}/a.txt", b"hello", "file"),
            (f"{rel}/sub/b.txt", b"deep", "file"),
            (f"{rel}/link", None, "symlink"),
            (f"{rel}/../other/evil.txt", b"x", "file"),
            (str(outside).lstrip("/") + "/c.txt", b"x", "file"),
        ]
    )
    assert sb._safe_extract(archive, [root]) == 2
    assert (root / "a.txt").read_text() == "hello" and (root / "sub" / "b.txt").read_text() == "deep"
    assert not (root / "link").exists() and not any(outside.iterdir())


def test_seed_skips_heavy_folders_and_links(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print(1)")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "big.js").write_text("x")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    (tmp_path / "ln").symlink_to("/etc/passwd")
    names = tarfile.open(fileobj=io.BytesIO(sb._tar_roots([{"path": str(tmp_path)}], keep_git=False))).getnames()
    assert any(n.endswith("src/app.py") for n in names)
    assert not any("node_modules" in n or ".git" in n or n.endswith("/ln") for n in names)


def test_seed_refuses_a_folder_too_big_to_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "SEED_LIMIT_BYTES", 10)
    (tmp_path / "f.bin").write_bytes(os.urandom(5000))
    with pytest.raises(sb.SmartyPantsError, match="too big"):
        sb._tar_roots([{"path": str(tmp_path)}], keep_git=False)


def test_ping_is_not_sent_and_requests_are_counted(guest):
    ws = LocalWorkspace(guest)
    t = sb.MailboxTransport.__new__(sb.MailboxTransport)
    import queue, threading
    t._closed, t._send_q, t._lock, t._outstanding = threading.Event(), queue.Queue(), threading.Lock(), 0
    t.send(b'{"jsonrpc":"2.0","method":"$/ping","params":{}}\n')
    assert t._send_q.empty() and t._outstanding == 0
    t.send(b'{"jsonrpc":"2.0","id":"r-1","method":"shell.run","params":{}}\n')
    assert t._outstanding == 1 and not t._send_q.empty()


def test_real_runner_through_the_mailbox(guest, tmp_path):
    """The real tool runner and the real client, over our bridge: a command, a file, a big file, copy-back."""
    pytest.importorskip("coworker.sandbox.workspace", reason="OpenWorker is not on PYTHONPATH")
    from coworker.sandbox.workspace import RunnerWorkspace

    project = tmp_path / "project"
    project.mkdir()
    (project / "hello.py").write_text("print('hi from the workspace')\n")
    provider = sb.SmartyPantsProvider(
        roots=[{"path": str(project), "writable": True}], cwd=str(project), workspace_factory=lambda **kw: LocalWorkspace(guest)
    )
    # The stand-in "guest" shares this machine's folders, so "copied in" is the same folder:
    provider.seed = False
    ws = RunnerWorkspace(provider, cwd=str(project))
    try:
        out = ws.executor.run("python3 hello.py && echo done > made.txt", timeout=60)
        assert out["exit_code"] == 0 and "hi from the workspace" in out["output"], out
        assert (project / "made.txt").read_text().strip() == "done"
        big = ("y" * 99 + "\n") * 15_000  # bigger than one command can carry, and bigger than one inline answer
        wrote = ws.client.call("fs.write", {"path": str(project / "big.txt"), "text": big}, timeout=60)
        assert wrote["bytes_written"] == len(big)
        back = ws.client.call("fs.read", {"path": str(project / "big.txt"), "limit_bytes": 1_000_000}, timeout=60)
        import base64
        assert len(base64.b64decode(back["data_b64"])) == 1_000_000 or len(back.get("text", "")) >= 900_000, list(back)
    finally:
        ws.close()
    assert provider.ws is None
