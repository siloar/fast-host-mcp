"""Project-scoped Python sessions (persistent subprocess workers) and the host helper SDK."""

from __future__ import annotations

import collections
import contextvars
import io
import json
import os
import signal
import struct
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Lightweight framed-JSON IPC + persistent worker entrypoint (stdlib-only!).
# Must stay above heavy third-party imports so spawning a worker stays ~25ms.
# ---------------------------------------------------------------------------
_PY_IPC_MAX_FRAME_BYTES = 64 * 1024 * 1024


class PyIPCFrameTooLargeError(Exception):
    """Raised when an IPC frame exceeds _PY_IPC_MAX_FRAME_BYTES (64 MiB)."""

    code = "py_ipc_frame_too_large"

    def __init__(self, size: int, limit: int = _PY_IPC_MAX_FRAME_BYTES) -> None:
        self.size = size
        self.limit = limit
        super().__init__(f"py_ipc_frame_too_large: IPC frame size {size} bytes exceeds limit {limit} bytes")
_WORKER_ALLOWED_SDK_METHODS = frozenset(
    {
        "project",
        "fs",
        "read",
        "read_chunk",
        "write",
        "patch",
        "preview_edits",
        "apply_edits",
        "read_slices",
        "list",
        "find",
        "grep",
        "outline",
        "read_image",
        "read_image_crop",
        "sh",
        "ocr",
        "ego",
        "bg",
        "gui",
        "cua",
        "batch",
        "sys_info",
        "pty_term",
        "checkpoints",
        "rewind",
        "memory",
        "memory_search",
        "memory_index",
        "import_clipboard",
        "import_finder_selection",
    }
)


def _ipc_read_exact(fh: Any, n: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < n:
        part = fh.read(n - len(chunks))
        if not part:
            return None
        chunks.extend(part)
    return bytes(chunks)


def _ipc_read_frame(fh: Any) -> dict[str, Any] | None:
    hdr = _ipc_read_exact(fh, 4)
    if hdr is None:
        return None
    (length,) = struct.unpack(">I", hdr)
    if length == 0:
        return None
    if length > _PY_IPC_MAX_FRAME_BYTES:
        raise PyIPCFrameTooLargeError(length, _PY_IPC_MAX_FRAME_BYTES)
    payload = _ipc_read_exact(fh, length)
    if payload is None:
        return None
    obj = json.loads(payload.decode("utf-8"))
    return obj if isinstance(obj, dict) else None


def _ipc_write_frame(fh: Any, obj: dict[str, Any], lock: threading.Lock | None = None) -> None:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > _PY_IPC_MAX_FRAME_BYTES:
        raise PyIPCFrameTooLargeError(len(raw), _PY_IPC_MAX_FRAME_BYTES)
    frame = struct.pack(">I", len(raw)) + raw
    if lock is not None:
        with lock:
            if getattr(fh, "closed", False):
                raise ValueError("I/O operation on closed file.")
            fh.write(frame)
            fh.flush()
    else:
        if getattr(fh, "closed", False):
            raise ValueError("I/O operation on closed file.")
        fh.write(frame)
        fh.flush()


def _ipc_json_safe(
    val: Any,
    *,
    seen: set[int] | None = None,
    max_depth: int = 32,
    _depth: int = 0,
) -> Any:
    if isinstance(val, Path):
        return str(val)
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    if _depth >= max_depth:
        return f"<max_depth({max_depth}) exceeded: {type(val).__name__}>"
    if isinstance(val, (dict, list, tuple)):
        oid = id(val)
        active_seen = set() if seen is None else seen
        if oid in active_seen:
            return f"<circular {type(val).__name__}>"
        active_seen.add(oid)
        try:
            if isinstance(val, dict):
                return {
                    str(k): _ipc_json_safe(v, seen=active_seen, max_depth=max_depth, _depth=_depth + 1)
                    for k, v in val.items()
                }
            return [
                _ipc_json_safe(v, seen=active_seen, max_depth=max_depth, _depth=_depth + 1)
                for v in val
            ]
        finally:
            active_seen.discard(oid)
    return str(val)


def _worker_main() -> None:
    """Persistent child process running user Python code off the parent server GIL."""
    raw_in_fd = os.dup(0)
    raw_out_fd = os.dup(1)
    try:
        devnull_r = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull_r, 0)
        os.close(devnull_r)
    except OSError:
        pass
    try:
        # Route C-level writes on fd 1 to stderr so binary IPC frames on raw_out_fd stay pristine.
        os.dup2(2, 1)
    except OSError:
        pass

    ipc_in = os.fdopen(raw_in_fd, "rb", buffering=0)
    ipc_out = os.fdopen(raw_out_fd, "wb", buffering=0)
    write_lock = threading.Lock()
    rpc_lock = threading.Lock()
    state_lock = threading.Lock()

    # Remove this module's directory from sys.path so user project modules are never shadowed.
    self_dir = str(Path(__file__).resolve().parent)
    sys.path[:] = [p for p in sys.path if os.path.abspath(p) != self_dir]

    state: dict[str, Any] = {
        "req_id": "",
        "project_slug": "",
        "project_dir": None,
        "allow_outside": False,
        "rpc_seq": 0,
    }
    main_thread = threading.current_thread()

    def _current_req_id() -> str:
        cur = threading.current_thread()
        tid_req = getattr(cur, "_fast_host_req_id", None)
        if tid_req is not None:
            return str(tid_req)
        with state_lock:
            return str(state["req_id"])

    _orig_thread_start = threading.Thread.start

    def _tagged_thread_start(self_t: threading.Thread, *a: Any, **kw: Any) -> Any:
        if not hasattr(self_t, "_fast_host_req_id"):
            setattr(self_t, "_fast_host_req_id", _current_req_id())
        return _orig_thread_start(self_t, *a, **kw)

    threading.Thread.start = _tagged_thread_start  # type: ignore[method-assign]

    class _WorkerStream(io.TextIOBase):
        def __init__(self, stream_name: str) -> None:
            self._name = stream_name

        def writable(self) -> bool:
            return True

        def write(self, s: str) -> int:
            if not s:
                return 0
            text = s if isinstance(s, str) else str(s)
            try:
                _ipc_write_frame(
                    ipc_out,
                    {"type": "stream", "req_id": _current_req_id(), "stream": self._name, "data": text},
                    lock=write_lock,
                )
            except OSError:
                pass
            return len(text)

        def flush(self) -> None:
            pass

    def _call_parent_rpc(method: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        caller_req_id = _current_req_id()
        with state_lock:
            active_req_id = str(state["req_id"])
        if not caller_req_id or caller_req_id != active_req_id:
            raise RuntimeError(
                f"Background thread from finished py request '{caller_req_id}' cannot invoke host.{method} RPC"
            )
        with rpc_lock:
            state["rpc_seq"] += 1
            call_id = f"rpc_{state['rpc_seq']}"
            _ipc_write_frame(
                ipc_out,
                {
                    "type": "rpc_call",
                    "req_id": caller_req_id,
                    "call_id": call_id,
                    "method": method,
                    "args": [_ipc_json_safe(a) for a in args],
                    "kwargs": {str(k): _ipc_json_safe(v) for k, v in kwargs.items()},
                },
                lock=write_lock,
            )
            while True:
                reply = _ipc_read_frame(ipc_in)
                if reply is None:
                    raise RuntimeError("Parent host RPC channel closed unexpectedly")
                if reply.get("type") == "shutdown":
                    raise SystemExit(0)
                if reply.get("type") == "rpc_result" and reply.get("call_id") == call_id:
                    if not reply.get("ok", False):
                        if reply.get("code") == "py_ipc_frame_too_large":
                            raise PyIPCFrameTooLargeError(
                                int(reply.get("size") or (_PY_IPC_MAX_FRAME_BYTES + 1)),
                                int(reply.get("limit") or _PY_IPC_MAX_FRAME_BYTES),
                            )
                        raise RuntimeError(str(reply.get("error") or f"host.{method} RPC failed"))
                    return reply.get("result")

    def _make_rpc_proxy(method_name: str):
        def _proxy(self: Any, *args: Any, **kwargs: Any) -> Any:
            return _call_parent_rpc(method_name, args, kwargs)

        _proxy.__name__ = method_name
        return _proxy

    class _WorkerHostSDK:
        """Reverse-RPC proxy matching _HostSDK surface inside the isolated Python worker."""

        __slots__ = ()

        @property
        def project_slug(self) -> str:
            return str(state["project_slug"])

        @property
        def project_dir(self) -> Path | None:
            pd = state["project_dir"]
            return Path(pd) if pd else None

        @property
        def allow_outside(self) -> bool:
            return bool(state["allow_outside"])

        def help(self) -> str:
            return (
                f"HostSDK(project={self.project_slug!r}, allow_outside={self.allow_outside})\n"
                "  host.project(action='list'|'select'|'link'|'map'|'git'|'todo'|'verify', slug='', path='', query='', content='', target='')\n"
                "  host.memory(note='', overwrite=False, tags='') | host.memory_search(query='', allow_outside=False) | host.memory_index(pattern='')\n"
                "  host.import_clipboard(path='assets') | host.import_finder_selection(path='assets/imports')\n"
                "  host.read(path, start_line=1, end_line=400) | host.read_chunk(path, offset_bytes=0) | host.write(path, content, expected_sha256=...) | host.patch(path, target, replacement, expected_sha256=...)\n"
                "  host.read_image(path, max_dim=1280) | host.read_image_crop(path, box=[x,y,w,h])\n"
                "  host.checkpoints() | host.rewind(cp_id, force=False) | host.preview_edits(edits_list) | host.apply_edits(edits_list) | host.outline(path)\n"
                "  host.list(path='') | host.find(pattern='*', path='') | host.grep(pattern, path='') | host.fs(action, ...)\n"
                "  host.sh(command, cwd='', timeout_sec=15, bg_name='') | host.bg(action='list'|'status'|'logs'|'result'|'stop', name='', wait_ms=0)\n"
                "  host.batch(calls, stop_on_error=True, parallel=False) | host.sys_info(action='ports') | host.pty_term(action='list')\n"
                "  host.ocr(path='', window='', screen=False, regex='') | host.ego(action='open_read'|'nodejs'|..., **kw)\n"
                "  host.gui(action, value='', extra='') | host.cua(action='call', tool='...', params={...})"
            )

        def __repr__(self) -> str:
            return (
                f"<HostSDK project={self.project_slug!r} dir={str(self.project_dir)!r} "
                f"allow_outside={self.allow_outside}>"
            )

    for _m in _WORKER_ALLOWED_SDK_METHODS:
        setattr(_WorkerHostSDK, _m, _make_rpc_proxy(_m))

    host_proxy = _WorkerHostSDK()
    sys.stdout = _WorkerStream("stdout")
    sys.stderr = _WorkerStream("stderr")

    ns: dict[str, Any] = {"__name__": "__fast_host_repl__", "host": host_proxy}
    _ipc_write_frame(ipc_out, {"type": "ready", "pid": os.getpid()}, lock=write_lock)

    while True:
        try:
            msg = _ipc_read_frame(ipc_in)
        except Exception:
            break
        if msg is None or msg.get("type") == "shutdown":
            break
        if msg.get("type") != "exec":
            continue

        req_id = str(msg.get("req_id") or "")
        code = str(msg.get("code") or "")
        cwd = msg.get("cwd")
        with state_lock:
            state["req_id"] = req_id
            state["project_slug"] = str(msg.get("project") or "")
            state["project_dir"] = str(cwd) if cwd else None
            state["allow_outside"] = bool(msg.get("allow_outside", False))
        setattr(main_thread, "_fast_host_req_id", req_id)
        ns["host"] = host_proxy
        if cwd:
            try:
                os.chdir(str(cwd))
            except OSError:
                pass
            if not sys.path or sys.path[0] != str(cwd):
                sys.path[:] = [str(cwd)] + [p for p in sys.path if p != str(cwd)]
            ns["__project_dir__"] = str(cwd)
            ns["PROJECT_DIR"] = Path(str(cwd))
        else:
            ns.pop("__project_dir__", None)
            ns.pop("PROJECT_DIR", None)

        ok = True
        err_code = ""
        tb = ""
        try:
            if code.strip():
                exec(compile(code, "<fast-host-py>", "exec"), ns)
        except (KeyboardInterrupt, SystemExit):
            ok = False
            err_code = "py_stopped"
            sys.stderr.write("\n[Python execution terminated]\n")
        except PyIPCFrameTooLargeError as exc:
            ok = False
            err_code = "py_ipc_frame_too_large"
            tb = str(exc)
            sys.stderr.write(tb + "\n")
        except SyntaxError:
            ok = False
            err_code = "py_syntax_error"
            tb = traceback.format_exc()
            sys.stderr.write(tb)
        except Exception:
            ok = False
            err_code = "py_runtime_error"
            tb = traceback.format_exc()
            sys.stderr.write(tb)
        finally:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            setattr(main_thread, "_fast_host_req_id", "")
            with state_lock:
                if state["req_id"] == req_id:
                    state["req_id"] = ""
            try:
                _ipc_write_frame(
                    ipc_out,
                    {"type": "done", "req_id": req_id, "ok": ok, "code": err_code, "tb": tb},
                    lock=write_lock,
                )
            except (OSError, ValueError, PyIPCFrameTooLargeError):
                break


if __name__ == "__main__" and "--worker" in sys.argv:
    _worker_main()
    raise SystemExit(0)

# ---------------------------------------------------------------------------
# Parent-process imports and persistent subprocess worker pool
# ---------------------------------------------------------------------------
import atexit
import re
import secrets
import subprocess
import time
from typing import Annotated

from mcp.types import TextContent
from pydantic import Field

from core import runtime as _core_runtime
from core.audit import _audit
from core.execution import _trunc
from core.jobs import _BG_REG_LOCK, _send_macos_banner
from core.memory import canonical_project_slug
from core.permissions import _build_project_seatbelt, _check_project_fence, _require_project_or_outside
from core.runtime import (
    _ACTIVE_CALL_ID,
    _BG,
    _CHANNEL_CTX,
    _PY_ACTIVE_JOBS,
    _PY_LOCK,
    _PY_SPACE_LOCKS,
    _PY_SPACES,
    BG_LOG_DIR,
    CLOUD_FG_DEADLINE_SEC,
    MAX_OUT,
    WORKSPACES_ROOT,
)
from core.telemetry import _attach_live_stream, instrument
from core.workspace import _proj_event_key, _push_project_event, _resolve_scoped_path
from tools.browser import ego
from tools.desktop import cua, gui
from tools.filesystem import fs
from tools.project import project as project_tool
from tools.shell import bg, sh

def _parse_pos_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


_PY_WORKER_IDLE_TTL_SEC = 600.0
_PY_MAX_WORKERS = _parse_pos_int_env("FAST_HOST_MAX_PY_WORKERS", 48)
_PY_DEFAULT_BG_TIMEOUT_SEC = 300.0
_PY_WORKER_SCRIPT = str(Path(__file__).resolve())
_ACTIVE_PY_NS_KEYS: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "_ACTIVE_PY_NS_KEYS", default=frozenset()
)


class _LockedBuffer:
    def __init__(self, mirror_file: Path | None = None) -> None:
        self._buf = io.StringIO()
        self._lock = threading.Lock()
        self._mirror = mirror_file

    def set_mirror(self, mirror_file: Path | None) -> None:
        with self._lock:
            self._mirror = mirror_file
            if mirror_file is not None:
                try:
                    mirror_file.parent.mkdir(parents=True, exist_ok=True)
                    with mirror_file.open("a", encoding="utf-8") as handle:
                        handle.write(self._buf.getvalue())
                    self._bound_mirror_buffer()
                except OSError:
                    self._mirror = None

    def _bound_mirror_buffer(self) -> None:
        if self._buf.tell() > 2 * MAX_OUT:
            tail = self._buf.getvalue()[-MAX_OUT:]
            self._buf = io.StringIO()
            self._buf.write(tail)

    def write(self, s: str) -> int:
        if not s:
            return 0
        with self._lock:
            n = self._buf.write(s)
            if self._mirror is not None:
                try:
                    with self._mirror.open("a", encoding="utf-8") as handle:
                        handle.write(s)
                    self._bound_mirror_buffer()
                except OSError:
                    self._mirror = None
            return n

    def flush(self) -> None:
        pass

    def getvalue(self) -> str:
        with self._lock:
            return self._buf.getvalue()


class _PyWorkerProc:
    """Manages one persistent Python subprocess worker with framed JSON IPC + hard kill."""

    def __init__(
        self,
        ns_key: str,
        *,
        proj_dir: Path | None = None,
        allow_outside: bool = True,
    ) -> None:
        self.ns_key = ns_key
        self.last_used = time.monotonic()
        self._closed = False
        self._close_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=32)

        sandbox_dir: Path | None = None
        if (
            os.name != "nt"
            and not allow_outside
            and proj_dir is not None
            and proj_dir.is_dir()
            and Path("/usr/bin/sandbox-exec").is_file()
        ):
            sandbox_dir = proj_dir.resolve()
        self.sandbox_proj_dir: str | None = str(sandbox_dir) if sandbox_dir is not None else None
        self.sandboxed: bool = sandbox_dir is not None

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        popen_kw: dict[str, Any] = {}
        if os.name == "nt":
            popen_kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
        else:
            popen_kw["start_new_session"] = True

        worker_argv = [sys.executable, "-u", _PY_WORKER_SCRIPT, "--worker"]
        if sandbox_dir is not None:
            sb_profile = _build_project_seatbelt(sandbox_dir)
            worker_argv = ["/usr/bin/sandbox-exec", "-p", sb_profile, *worker_argv]

        self.proc = subprocess.Popen(
            worker_argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=0,
            **popen_kw,
        )
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name=f"py-worker-err-{self.proc.pid}", daemon=True
        )
        self._stderr_thread.start()
        self._await_ready(timeout_sec=5.0)

    def _drain_stderr(self) -> None:
        err = self.proc.stderr
        if err is None:
            return
        try:
            while True:
                line = err.readline()
                if not line:
                    break
                self._stderr_tail.append(line.decode("utf-8", errors="replace").rstrip("\r\n"))
        except Exception:
            pass

    def _await_ready(self, timeout_sec: float = 5.0) -> None:
        ready_err: list[str] = []

        def _killer() -> None:
            ready_err.append("Worker startup timed out")
            self.close(force=True)

        timer = threading.Timer(timeout_sec, _killer)
        timer.daemon = True
        timer.start()
        try:
            msg = _ipc_read_frame(self.proc.stdout)
            if not msg or msg.get("type") != "ready":
                tail = " | ".join(self._stderr_tail)
                raise RuntimeError(ready_err[0] if ready_err else f"Python worker failed to initialize: {tail}")
        except Exception:
            self.close(force=True)
            raise
        finally:
            timer.cancel()

    def is_alive(self) -> bool:
        return (not self._closed) and (self.proc.poll() is None)

    def close(self, *, force: bool = False) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        if not force and self.proc.poll() is None:
            try:
                if self.proc.stdin is not None:
                    _ipc_write_frame(self.proc.stdin, {"type": "shutdown"}, lock=self._write_lock)
                self.proc.wait(timeout=0.35)
            except Exception:
                pass
        if self.proc.poll() is None:
            if os.name == "nt":
                try:
                    self.proc.kill()
                except Exception:
                    pass
            else:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        self.proc.kill()
                    except OSError:
                        pass
            try:
                self.proc.wait(timeout=1.5)
            except Exception:
                pass
        with self._write_lock:
            if self.proc.stdin is not None:
                try:
                    self.proc.stdin.close()
                except Exception:
                    pass
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def execute(
        self,
        *,
        req_id: str,
        code: str,
        cwd: str | None,
        project: str,
        allow_outside: bool,
        host_sdk: Any,
        out_buf: _LockedBuffer,
        err_buf: _LockedBuffer,
        timeout_sec: float | None = None,
        timed_out_evt: threading.Event | None = None,
        stop_evt: threading.Event | None = None,
    ) -> dict[str, Any]:
        self.last_used = time.monotonic()
        t_evt = timed_out_evt if timed_out_evt is not None else threading.Event()
        timer: threading.Timer | None = None

        def _timeout_result() -> dict[str, Any]:
            dur = float(timeout_sec) if timeout_sec is not None else 0.0
            err_buf.write(f"\n[Python execution killed after {dur:.2f}s timeout]\n")
            return {"ok": False, "code": "py_timeout", "timed_out": True, "stopped": False, "tb": ""}

        def _stopped_result() -> dict[str, Any]:
            err_buf.write("\n[Python execution terminated via bg(stop)]\n")
            return {"ok": False, "code": "py_stopped", "timed_out": False, "stopped": True, "tb": ""}

        def _exited_result() -> dict[str, Any]:
            if t_evt.is_set():
                return _timeout_result()
            if stop_evt is not None and stop_evt.is_set():
                return _stopped_result()
            tail = "\n".join(self._stderr_tail).strip()
            if tail:
                err_buf.write(tail + "\n")
            return {"ok": False, "code": "py_worker_exited", "timed_out": False, "stopped": False, "tb": tail}

        if timeout_sec is not None and timeout_sec > 0:

            def _on_timeout() -> None:
                t_evt.set()
                self.close(force=True)

            timer = threading.Timer(float(timeout_sec), _on_timeout)
            timer.daemon = True
            timer.start()

        try:
            try:
                _ipc_write_frame(
                    self.proc.stdin,
                    {
                        "type": "exec",
                        "req_id": req_id,
                        "code": code,
                        "cwd": cwd,
                        "project": project,
                        "allow_outside": bool(allow_outside),
                    },
                    lock=self._write_lock,
                )
            except PyIPCFrameTooLargeError as exc:
                if t_evt.is_set():
                    return _timeout_result()
                err_buf.write(f"{exc}\n")
                return {
                    "ok": False,
                    "code": "py_ipc_frame_too_large",
                    "error": str(exc),
                    "timed_out": False,
                    "stopped": False,
                    "tb": str(exc),
                }
            except (OSError, ValueError):
                return _exited_result()

            while True:
                try:
                    msg = _ipc_read_frame(self.proc.stdout)
                except PyIPCFrameTooLargeError as exc:
                    if t_evt.is_set():
                        return _timeout_result()
                    self.close(force=True)
                    err_buf.write(f"{exc}\n")
                    return {
                        "ok": False,
                        "code": "py_ipc_frame_too_large",
                        "error": str(exc),
                        "timed_out": False,
                        "stopped": False,
                        "tb": str(exc),
                    }
                except (OSError, ValueError):
                    return _exited_result()

                if msg is None:
                    return _exited_result()

                mtype = msg.get("type")
                if mtype == "stream":
                    if msg.get("req_id") != req_id:
                        continue
                    data = str(msg.get("data") or "")
                    if msg.get("stream") == "stderr":
                        err_buf.write(data)
                    else:
                        out_buf.write(data)
                elif mtype == "rpc_call":
                    call_id = str(msg.get("call_id") or "")
                    method = str(msg.get("method") or "")
                    args = msg.get("args") if isinstance(msg.get("args"), list) else []
                    kwargs = msg.get("kwargs") if isinstance(msg.get("kwargs"), dict) else {}
                    if msg.get("req_id") != req_id:
                        reply = {
                            "type": "rpc_result",
                            "call_id": call_id,
                            "ok": False,
                            "error": f"Stale background RPC for req_id={msg.get('req_id')!r} ignored.",
                        }
                    elif method not in _WORKER_ALLOWED_SDK_METHODS:
                        reply = {
                            "type": "rpc_result",
                            "call_id": call_id,
                            "ok": False,
                            "error": f"Unknown host SDK method: {method}",
                        }
                    else:
                        try:
                            fn = getattr(host_sdk, method)
                            res = fn(*args, **kwargs)
                            reply = {
                                "type": "rpc_result",
                                "call_id": call_id,
                                "ok": True,
                                "result": _ipc_json_safe(res),
                            }
                        except Exception as exc:
                            reply = {
                                "type": "rpc_result",
                                "call_id": call_id,
                                "ok": False,
                                "error": f"{type(exc).__name__}: {exc}",
                            }
                    if t_evt.is_set():
                        return _timeout_result()
                    if stop_evt is not None and stop_evt.is_set():
                        return _stopped_result()
                    try:
                        _ipc_write_frame(self.proc.stdin, reply, lock=self._write_lock)
                    except PyIPCFrameTooLargeError as exc:
                        if t_evt.is_set():
                            return _timeout_result()
                        fallback_reply = {
                            "type": "rpc_result",
                            "call_id": call_id,
                            "ok": False,
                            "code": "py_ipc_frame_too_large",
                            "size": exc.size,
                            "limit": exc.limit,
                            "error": str(exc),
                        }
                        try:
                            _ipc_write_frame(self.proc.stdin, fallback_reply, lock=self._write_lock)
                        except (OSError, ValueError):
                            return _exited_result()
                    except (OSError, ValueError):
                        return _exited_result()
                elif mtype == "done" and msg.get("req_id") == req_id:
                    if t_evt.is_set():
                        return _timeout_result()
                    self.last_used = time.monotonic()
                    done_code = str(msg.get("code") or "")
                    out_done: dict[str, Any] = {
                        "ok": bool(msg.get("ok")),
                        "code": done_code,
                        "tb": str(msg.get("tb") or ""),
                        "timed_out": False,
                        "stopped": done_code == "py_stopped",
                    }
                    if done_code == "py_ipc_frame_too_large" and out_done["tb"]:
                        out_done["error"] = out_done["tb"]
                    return out_done
        finally:
            if timer is not None:
                timer.cancel()
            self.last_used = time.monotonic()


_PY_WORKERS: dict[str, _PyWorkerProc] = {}
_PY_ACTIVE_THREADS: dict[str, tuple[str, threading.Thread]] = {}


def _evict_py_worker(ns_key: str, *, force: bool = False) -> None:
    with _PY_LOCK:
        worker = _PY_WORKERS.pop(ns_key, None)
    if worker is not None:
        worker.close(force=force)


def _prune_idle_workers() -> None:
    now = time.monotonic()
    to_close: list[_PyWorkerProc] = []
    with _PY_LOCK:
        for k, w in list(_PY_WORKERS.items()):
            if k in _PY_ACTIVE_JOBS:
                continue
            if not w.is_alive() or (now - w.last_used) > _PY_WORKER_IDLE_TTL_SEC:
                _PY_WORKERS.pop(k, None)
                to_close.append(w)
        if len(_PY_WORKERS) >= _PY_MAX_WORKERS:
            idle = [(w.last_used, k, w) for k, w in _PY_WORKERS.items() if k not in _PY_ACTIVE_JOBS]
            idle.sort(key=lambda item: item[0])
            need = len(_PY_WORKERS) - _PY_MAX_WORKERS + 1
            for _, k, w in idle[:need]:
                _PY_WORKERS.pop(k, None)
                to_close.append(w)
    for w in to_close:
        w.close(force=False)


def _get_or_spawn_py_worker(
    ns_key: str,
    *,
    reset: bool = False,
    proj_dir: Path | None = None,
    allow_outside: bool = True,
) -> _PyWorkerProc:
    want_sandbox_dir: str | None = (
        str(proj_dir.resolve())
        if (
            os.name != "nt"
            and not allow_outside
            and proj_dir is not None
            and proj_dir.is_dir()
            and Path("/usr/bin/sandbox-exec").is_file()
        )
        else None
    )
    old: _PyWorkerProc | None = None
    with _PY_LOCK:
        existing = _PY_WORKERS.get(ns_key)
        if existing is not None:
            if not reset and existing.is_alive() and existing.sandbox_proj_dir == want_sandbox_dir:
                existing.last_used = time.monotonic()
                return existing
            old = _PY_WORKERS.pop(ns_key, None)
    if old is not None:
        old.close(force=reset or (old.sandbox_proj_dir != want_sandbox_dir))
    _prune_idle_workers()
    worker = _PyWorkerProc(ns_key, proj_dir=proj_dir, allow_outside=allow_outside)
    with _PY_LOCK:
        prev = _PY_WORKERS.get(ns_key)
        if prev is not None and prev is not worker:
            prev.close(force=True)
        _PY_WORKERS[ns_key] = worker
    return worker


def _shutdown_all_py_workers() -> None:
    with _PY_LOCK:
        workers = list(_PY_WORKERS.values())
        _PY_WORKERS.clear()
    for w in workers:
        try:
            w.close(force=True)
        except Exception:
            pass


atexit.register(_shutdown_all_py_workers)


def _sanitize_py_caller_id(caller_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (caller_id or "").strip()).strip("_")
    return cleaned[:48] or "caller"


def _resolve_py_session_id(session_id: str | None) -> tuple[str, bool, str]:
    """Scope default/omitted session_id per caller when multi-agent activity is active."""
    raw = "" if session_id is None else str(session_id).strip()
    if raw in ("", "default") and _core_runtime.is_multi_agent_active():
        caller_tag = _sanitize_py_caller_id(_core_runtime.current_caller_id())
        return f"default__{caller_tag}", True, raw
    return raw, False, raw


def _get_py_space_lock(ns_key: str) -> threading.Lock:
    with _PY_LOCK:
        lk = _PY_SPACE_LOCKS.get(ns_key)
        if lk is None:
            lk = threading.Lock()
            _PY_SPACE_LOCKS[ns_key] = lk
        return lk


def _unwrap_mcp_result(raw_res: Any) -> dict[str, Any]:
    if isinstance(raw_res, dict):
        return raw_res
    if isinstance(raw_res, list):
        meta_txt = next((x.text for x in raw_res if isinstance(x, TextContent)), "{}")
        try:
            parsed = json.loads(meta_txt)
            if isinstance(parsed, dict):
                parsed.update(image_attached=False, inline_image_omitted_in_py=True)
                return parsed
        except Exception:
            return {"ok": True, "text": meta_txt}
    return {"ok": True, "result": raw_res}


def _compute_py_ns_key(proj_dir: Path | None, eff_session_id: str) -> str:
    ns_key = str(proj_dir) if proj_dir is not None else "__global__"
    base_chan, _ = _core_runtime.parse_channel(_CHANNEL_CTX.get())
    client = "codex" if base_chan == "codex" else "gemini"
    if eff_session_id or client == "codex":
        ns_key = f"{client}[{eff_session_id}] {ns_key}"
    return ns_key


def _make_host_sdk(
    project: str,
    proj_dir: Path | None,
    allow_outside: bool,
    *,
    active_ns_key: str = "",
) -> Any:
    locked_project = project
    locked_proj_dir = proj_dir
    locked_outside = bool(allow_outside)

    def _run_in_host_ctx(fn: Any, *a: Any, **kw: Any) -> dict[str, Any]:
        base_ch, agent_id = _core_runtime.parse_channel(_CHANNEL_CTX.get())
        sub_ch = f"{base_ch}:{agent_id}:py_host" if agent_id else f"{base_ch}:py_host"
        tok = _CHANNEL_CTX.set(sub_ch)
        try:
            return _unwrap_mcp_result(fn(*a, **kw))
        finally:
            _CHANNEL_CTX.reset(tok)

    def _resolve_scope_args(kw: dict[str, Any]) -> tuple[str, bool, dict[str, Any] | None]:
        req_out = kw.pop("allow_outside", None)
        req_proj = kw.pop("project", None)
        if not locked_outside:
            if req_out is True:
                return (
                    "",
                    False,
                    {
                        "ok": False,
                        "code": "privilege_escalation_blocked",
                        "error": "host SDK is locked to single-project scope (allow_outside=False) and cannot escalate permissions.",
                    },
                )
            if req_proj is not None and str(req_proj).strip() and str(req_proj).strip("/") != locked_project.strip("/"):
                return (
                    "",
                    False,
                    {
                        "ok": False,
                        "code": "project_scope_fence",
                        "error": f"host SDK is locked to project '{locked_project}' and cannot target '{req_proj}'.",
                    },
                )
            return locked_project, False, None
        eff_proj = locked_project if req_proj is None else str(req_proj)
        eff_out = locked_outside if req_out is None else bool(req_out)
        return eff_proj, eff_out, None

    class _HostSDK:
        """Project-fenced programmatic SDK ('Code Mode') for orchestrating project/fs/sh/ocr/ego/bg/gui/cua inside py."""

        __slots__ = ()

        @property
        def project_slug(self) -> str:
            return locked_project

        @property
        def project_dir(self) -> Path | None:
            return locked_proj_dir

        @property
        def allow_outside(self) -> bool:
            return locked_outside

        def project(
            self,
            action: str = "list",
            slug: str = "",
            path: str = "",
            query: str = "",
            content: str = "",
            target: str = "",
            max_chars: int = 4000,
        ) -> dict[str, Any]:
            act = str(action or "list").strip().lower()
            req_slug = str(slug or "").strip()
            eff_slug = req_slug
            if act in ("map", "git", "todo", "verify"):
                norm_locked = locked_project.strip().strip("/").removeprefix("projects/").lower()
                norm_req = req_slug.strip("/").removeprefix("projects/").lower()
                if not locked_outside and norm_locked:
                    if norm_req and norm_req != norm_locked:
                        return {
                            "ok": False,
                            "code": "project_scope_fence",
                            "error": f"host SDK is locked to project '{locked_project}' and cannot target '{req_slug}'.",
                        }
                    eff_slug = locked_project
                elif not eff_slug and locked_project.strip():
                    eff_slug = locked_project
            return _run_in_host_ctx(
                project_tool,
                action=action,
                slug=eff_slug,
                path=path,
                query=query,
                content=content,
                target=target,
                max_chars=max_chars,
            )

        def fs(self, action: str, path: str = "", **kwargs: Any) -> dict[str, Any]:
            eff_p, eff_o, err = _resolve_scope_args(kwargs)
            if err is not None:
                return err
            return _run_in_host_ctx(fs, action=action, path=path, project=eff_p, allow_outside=eff_o, **kwargs)

        def read(self, path: str, start_line: int = 1, end_line: int = 400) -> dict[str, Any]:
            return self.fs("read", path=path, start_line=start_line, end_line=end_line)

        def read_chunk(self, path: str, offset_bytes: int = 0, max_bytes: int = 16384) -> dict[str, Any]:
            return self.fs("read_chunk", path=path, offset_bytes=offset_bytes, max_bytes=max_bytes)

        def write(self, path: str, content: str, *, expected_sha256: str | None = None) -> dict[str, Any]:
            return self.fs("write", path=path, content=content, expected_sha256=expected_sha256)

        def patch(
            self, path: str, target: str, replacement: str, *, expected_sha256: str | None = None
        ) -> dict[str, Any]:
            return self.fs("patch", path=path, target=target, replacement=replacement, expected_sha256=expected_sha256)

        def preview_edits(self, edits: list[dict[str, str]], path: str = "") -> dict[str, Any]:
            return self.fs("preview_edits", path=path, edits_json=json.dumps(edits, ensure_ascii=False))

        def apply_edits(self, edits: list[dict[str, str]], path: str = "") -> dict[str, Any]:
            return self.fs("apply_edits", path=path, edits_json=json.dumps(edits, ensure_ascii=False))

        def read_slices(self, slices: list[Any], path: str = "") -> dict[str, Any]:
            return self.fs("read_slices", path=path, slices_json=json.dumps(slices, ensure_ascii=False))

        def list(self, path: str = "") -> dict[str, Any]:
            return self.fs("list", path=path)

        def find(self, pattern: str = "*", path: str = "") -> dict[str, Any]:
            return self.fs("find", path=path, pattern=pattern)

        def grep(self, pattern: str, path: str = "") -> dict[str, Any]:
            return self.fs("grep", path=path, pattern=pattern)

        def outline(self, path: str) -> dict[str, Any]:
            return self.fs("outline", path=path)

        def read_image(
            self,
            path: str,
            *,
            max_dim: int = 1280,
            max_bytes: int = 250_000,
            force: bool = False,
        ) -> dict[str, Any]:
            from tools.media import read_image as _media_read_image

            sp = _resolve_scoped_path(path, locked_proj_dir)
            ferr = _check_project_fence(sp, locked_project, locked_proj_dir, locked_outside)
            if ferr is not None:
                return ferr
            return _run_in_host_ctx(_media_read_image, sp, max_dim=max_dim, max_bytes=max_bytes, force=force)

        def read_image_crop(
            self,
            path: str,
            box: Any,
            *,
            max_dim: int = 1280,
            max_bytes: int = 250_000,
            force: bool = False,
        ) -> dict[str, Any]:
            from tools.media import read_image_crop as _media_read_image_crop

            sp = _resolve_scoped_path(path, locked_proj_dir)
            ferr = _check_project_fence(sp, locked_project, locked_proj_dir, locked_outside)
            if ferr is not None:
                return ferr
            return _run_in_host_ctx(_media_read_image_crop, sp, box, max_dim=max_dim, max_bytes=max_bytes, force=force)

        def sh(
            self, command: str, cwd: str = "", timeout_sec: int = 15, bg_name: str = "", **kwargs: Any
        ) -> dict[str, Any]:
            eff_p, eff_o, err = _resolve_scope_args(kwargs)
            if err is not None:
                return err
            return _run_in_host_ctx(
                sh,
                command=command,
                cwd=cwd,
                timeout_sec=timeout_sec,
                bg_name=bg_name,
                project=eff_p,
                allow_outside=eff_o,
            )

        def ocr(self, path: str = "", *, window: str = "", screen: bool = False, regex: str = "") -> dict[str, Any]:
            if window:
                if "gemini" in window.lower():
                    return {"ok": False, "error": "Controlling or inspecting Gemini.app window is forbidden."}
                return _run_in_host_ctx(gui, action="ocr_window", value=window, extra=regex)
            if screen:
                out_val = path
                if not locked_outside and locked_proj_dir is not None:
                    sp = _resolve_scoped_path(path or ".scratch/ocr_screen.png", locked_proj_dir)
                    ferr = _check_project_fence(sp, locked_project, locked_proj_dir, False)
                    if ferr is not None:
                        return ferr
                    out_val = str(sp)
                return _run_in_host_ctx(gui, action="ocr_screen", value=out_val, extra=regex)
            return self.fs("ocr", path=path, pattern=regex)

        def ego(self, action: str = "open_read", **kwargs: Any) -> dict[str, Any]:
            eff_p, eff_o, err = _resolve_scope_args(kwargs)
            if err is not None:
                return err
            return _run_in_host_ctx(ego, action=action, project=eff_p, allow_outside=eff_o, **kwargs)

        def bg(self, action: str = "list", name: str = "", tail_lines: int = 60, **kwargs: Any) -> dict[str, Any]:
            eff_p, eff_o, err = _resolve_scope_args(kwargs)
            if err is not None:
                return err
            return _run_in_host_ctx(
                bg, action=action, name=name, tail_lines=tail_lines, project=eff_p, allow_outside=eff_o, **kwargs
            )

        def gui(self, action: str, value: str = "", extra: str = "") -> dict[str, Any]:
            if "gemini" in value.lower() or "gemini" in extra.lower():
                if action in ("ocr_window", "applescript", "open"):
                    return {"ok": False, "error": "Controlling Gemini.app via gui is forbidden."}
            if not locked_outside and action in ("open", "capture_screen") and value.strip():
                vp = _resolve_scoped_path(value, locked_proj_dir)
                ferr = _check_project_fence(vp, locked_project, locked_proj_dir, False)
                if ferr is not None:
                    return ferr
                value = str(vp)
            return _run_in_host_ctx(gui, action=action, value=value, extra=extra)

        def cua(
            self,
            action: str = "call",
            tool: str = "list_windows",
            params: dict[str, Any] | str | None = None,
            timeout_sec: int = 15,
        ) -> dict[str, Any]:
            p_str = params if isinstance(params, str) else json.dumps(params or {}, ensure_ascii=False)
            if "com.google.geminimacos" in p_str.lower() or '"gemini"' in p_str.lower():
                return {"ok": False, "error": "Controlling Gemini.app via cua is forbidden."}
            return _run_in_host_ctx(cua, action=action, tool=tool, params_json=p_str, timeout_sec=timeout_sec)

        def batch(
            self,
            calls: list[dict[str, Any]],
            *,
            stop_on_error: bool = True,
            compact: bool = False,
            parallel: bool = False,
            operation_id: str | None = None,
        ) -> dict[str, Any]:
            from tools.batch import batch as batch_tool

            safe_calls: list[dict[str, Any]] = []
            for item in calls or []:
                if not isinstance(item, dict):
                    safe_calls.append(item)
                    continue
                sub = dict(item)
                sub_args = dict(sub.get("args") or {}) if isinstance(sub.get("args"), dict) else {}
                if not locked_outside:
                    if sub_args.get("allow_outside") is True:
                        return {
                            "ok": False,
                            "code": "privilege_escalation_blocked",
                            "error": "host.batch is locked to single-project scope (allow_outside=False).",
                        }
                    req_p = sub_args.get("project")
                    if req_p is not None and str(req_p).strip() and str(req_p).strip("/") != locked_project.strip("/"):
                        return {
                            "ok": False,
                            "code": "project_scope_fence",
                            "error": f"host.batch is locked to project '{locked_project}' and cannot target '{req_p}'.",
                        }
                    if locked_project and "project" not in sub_args and sub.get("tool") in (
                        "fs",
                        "sh",
                        "py",
                        "ego",
                        "bg",
                        "pty_term",
                    ):
                        sub_args["project"] = locked_project
                if sub.get("tool") == "py" and active_ns_key:
                    sub_raw_sid = "" if sub_args.get("session_id") is None else str(sub_args.get("session_id")).strip()
                    sub_eff_sid, _, _ = _resolve_py_session_id(sub_raw_sid)
                    sub_proj_arg = str(sub_args.get("project") or "").strip()
                    sub_out_arg = bool(sub_args.get("allow_outside", False))
                    if not locked_outside or (
                        sub_proj_arg.strip("/") == locked_project.strip("/") and sub_out_arg == locked_outside
                    ):
                        sub_proj_dir = locked_proj_dir
                    else:
                        sub_proj_dir, _ = _require_project_or_outside(sub_proj_arg, sub_out_arg, auto_create=False)
                    if _compute_py_ns_key(sub_proj_dir, sub_eff_sid) == active_ns_key:
                        return {
                            "ok": False,
                            "code": "py_reentrant_session",
                            "session_id": sub_eff_sid,
                            "error": (
                                "Re-entrant host.batch py call targeting the same active py session is not allowed "
                                "(the current worker is already waiting on this RPC). "
                                "Pass a distinct session_id (e.g. session_id='subtask') or execute the Python code inline."
                            ),
                        }
                sub["args"] = sub_args
                safe_calls.append(sub)
            return _run_in_host_ctx(
                batch_tool,
                calls=safe_calls,
                stop_on_error=stop_on_error,
                compact=compact,
                parallel=parallel,
                operation_id=operation_id,
            )

        def sys_info(self, action: str = "ports") -> dict[str, Any]:
            from tools.desktop import sys_info as sys_info_tool

            return _run_in_host_ctx(sys_info_tool, action=action)

        def pty_term(self, action: str = "list", **kwargs: Any) -> dict[str, Any]:
            from tools.shell import pty_term as pty_term_tool

            eff_p, eff_o, err = _resolve_scope_args(kwargs)
            if err is not None:
                return err
            return _run_in_host_ctx(pty_term_tool, action=action, project=eff_p, allow_outside=eff_o, **kwargs)

        def checkpoints(self) -> dict[str, Any]:
            return self.fs("checkpoints")

        def rewind(self, cp_id: str, force: bool = False) -> dict[str, Any]:
            return self.fs("rewind", target=cp_id, replacement="force" if force else "")

        def memory(self, note: str = "", overwrite: bool = False, tags: str = "") -> dict[str, Any]:
            if not note.strip() and not overwrite:
                return self.fs("memory_read")
            return self.fs("memory_write", content=note, target=tags, replacement="overwrite" if overwrite else "append")

        def memory_search(self, query: str = "", allow_outside: bool = False) -> dict[str, Any]:
            return self.fs("memory_search", pattern=query or "*", allow_outside=allow_outside)

        def memory_index(self, pattern: str = "") -> dict[str, Any]:
            return self.fs("memory_index", pattern=pattern or "*")

        def import_clipboard(self, path: str = "assets", overwrite: bool = False) -> dict[str, Any]:
            return self.fs("import_clipboard", path=path, replacement="overwrite" if overwrite else "")

        def import_finder_selection(self, path: str = "assets/imports", overwrite: bool = False) -> dict[str, Any]:
            return self.fs("import_finder_selection", path=path, replacement="overwrite" if overwrite else "")

        def help(self) -> str:
            return (
                f"HostSDK(project={locked_project!r}, allow_outside={locked_outside})\n"
                "  host.project(action='list'|'select'|'link'|'map'|'git'|'todo'|'verify', slug='', path='', query='', content='', target='')\n"
                "  host.memory(note='', overwrite=False, tags='') | host.memory_search(query='', allow_outside=False) | host.memory_index(pattern='')\n"
                "  host.import_clipboard(path='assets') | host.import_finder_selection(path='assets/imports')\n"
                "  host.read(path, start_line=1, end_line=400) | host.read_chunk(path, offset_bytes=0) | host.write(path, content, expected_sha256=...) | host.patch(path, target, replacement, expected_sha256=...)\n"
                "  host.read_image(path, max_dim=1280) | host.read_image_crop(path, box=[x,y,w,h])\n"
                "  host.checkpoints() | host.rewind(cp_id, force=False) | host.preview_edits(edits_list) | host.apply_edits(edits_list) | host.outline(path)\n"
                "  host.list(path='') | host.find(pattern='*', path='') | host.grep(pattern, path='') | host.fs(action, ...)\n"
                "  host.sh(command, cwd='', timeout_sec=15, bg_name='') | host.bg(action='list'|'status'|'logs'|'result'|'stop', name='', wait_ms=0)\n"
                "  host.batch(calls, stop_on_error=True, parallel=False) | host.sys_info(action='ports') | host.pty_term(action='list')\n"
                "  host.ocr(path='', window='', screen=False, regex='') | host.ego(action='open_read'|'nodejs'|..., **kw)\n"
                "  host.gui(action, value='', extra='') | host.cua(action='call', tool='...', params={...})"
            )

        def __repr__(self) -> str:
            return f"<HostSDK project={locked_project!r} dir={str(locked_proj_dir)!r} allow_outside={locked_outside}>"

    return _HostSDK()


@instrument
def py(
    code: Annotated[str, Field(description="Python code to execute (has `host` SDK and `PROJECT_DIR`).")],
    reset: bool = False,
    project: Annotated[str, Field(description="Project slug scoping namespace and cwd.")] = "",
    allow_outside: bool = False,
    session_id: Annotated[str, Field(description="Optional isolated session ID (1-64 chars: [\\w.-]).")] = "",
    timeout_sec: Annotated[
        int | float | None, Field(description="Optional hard execution timeout in seconds (kills runaway loops).")
    ] = None,
) -> dict[str, Any]:
    """Run persistent Python in an isolated subprocess worker with the host SDK. Use session_id for separate tasks and reset=true to respawn."""
    t0 = time.perf_counter()
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
        return scope_err
    eff_project = (
        canonical_project_slug(project, proj_dir, WORKSPACES_ROOT)
        if proj_dir is not None and not project.strip()
        else project
    )
    ns_key = str(proj_dir) if proj_dir is not None else "__global__"
    raw_session_id = "" if session_id is None else str(session_id).strip()
    if raw_session_id and not re.fullmatch(r"[\w.-]{1,64}", raw_session_id):
        return {
            "ok": False,
            "code": "invalid_session_id",
            "error": "Use 1-64 letters, digits, dots, underscores or dashes.",
        }
    is_batch_call = _CHANNEL_CTX.get().endswith(":batch")
    eff_timeout: float | None = None
    if timeout_sec is not None:
        try:
            eff_timeout = float(timeout_sec)
        except (TypeError, ValueError):
            return {"ok": False, "code": "invalid_arguments", "error": "timeout_sec must be a positive number."}
        if eff_timeout <= 0:
            return {"ok": False, "code": "invalid_arguments", "error": "timeout_sec must be > 0."}
    elif is_batch_call:
        # Enforce bounded foreground timeout inside batch so a hung/runaway loop never stalls the batch.
        eff_timeout = max(0.05, float(CLOUD_FG_DEADLINE_SEC))

    eff_session_id, auto_scoped_session, _ = _resolve_py_session_id(raw_session_id)
    base_chan, _ = _core_runtime.parse_channel(_CHANNEL_CTX.get())
    ns_key = _compute_py_ns_key(proj_dir, eff_session_id)
    if ns_key in _ACTIVE_PY_NS_KEYS.get():
        return {
            "ok": False,
            "code": "py_reentrant_session",
            "session_id": eff_session_id,
            "error": (
                "Re-entrant py call targeting the same active py session is not allowed "
                "(would deadlock waiting on its own session lock). "
                "Pass a distinct session_id or run the Python logic inline."
            ),
        }
    space_lock = _get_py_space_lock(ns_key)
    ephemeral_global = False
    wait_sec = 3.5 if raw_session_id else 0.35
    if not space_lock.acquire(timeout=wait_sec):
        if ns_key == "__global__" or (base_chan == "cloud" and not raw_session_id and not reset):
            # Parallel @Online Swarm subagents omitting session_id get isolated ephemeral worker processes
            # instead of colliding with py_namespace_busy or corrupting shared REPL globals.
            ephemeral_global = True
            space_lock = threading.Lock()
            space_lock.acquire()
        else:
            with _PY_LOCK:
                active_job = _PY_ACTIVE_JOBS.get(ns_key, "")
                active_rec = _PY_ACTIVE_THREADS.get(ns_key)
            active_thr = active_rec[1] if active_rec is not None else None
            if active_thr is None and active_job:
                with _BG_REG_LOCK:
                    ent = _BG.get(active_job)
                    if ent is not None:
                        active_thr = ent.get("thread")
            if active_thr is threading.current_thread():
                return {
                    "ok": False,
                    "code": "py_reentrant_session",
                    "session_id": eff_session_id,
                    "error": (
                        "Re-entrant py call on the same active session thread is not allowed. "
                        "Pass a distinct session_id or run the Python logic inline."
                    ),
                }
            still_alive = bool(active_thr is not None and active_thr.is_alive())

            if not still_alive:
                if not space_lock.acquire(timeout=0.1):
                    with _PY_LOCK:
                        fresh_lock = threading.Lock()
                        fresh_lock.acquire()
                        _PY_SPACE_LOCKS[ns_key] = fresh_lock
                        _PY_ACTIVE_JOBS.pop(ns_key, None)
                        _PY_ACTIVE_THREADS.pop(ns_key, None)
                        space_lock = fresh_lock
            elif reset:
                _evict_py_worker(ns_key, force=True)
                if not space_lock.acquire(timeout=0.5):
                    with _PY_LOCK:
                        fresh_lock = threading.Lock()
                        fresh_lock.acquire()
                        _PY_SPACE_LOCKS[ns_key] = fresh_lock
                        _PY_ACTIVE_JOBS.pop(ns_key, None)
                        _PY_ACTIVE_THREADS.pop(ns_key, None)
                        space_lock = fresh_lock
            else:
                proj_arg = f", project={eff_project!r}" if eff_project else ", allow_outside=True"
                return {
                    "ok": False,
                    "code": "py_namespace_busy",
                    "job_name": active_job,
                    "active_bg_job": active_job,
                    "error": (
                        f"A background py job ('{active_job}') is still running in this namespace. "
                        f"Poll bg(action='result', name='{active_job}'{proj_arg}), stop with "
                        f"bg(action='stop', name='{active_job}'{proj_arg}), use another session_id, or pass reset=True."
                    ),
                }

    my_lock = space_lock
    worker_started = False
    job_id = f"job_{int(time.time())}_{secrets.token_hex(3)}"
    try:
        host_sdk = _make_host_sdk(
            eff_project,
            proj_dir,
            allow_outside,
            active_ns_key="" if ephemeral_global else ns_key,
        )
        out_buf = _LockedBuffer()
        err_buf = _LockedBuffer()
        _attach_live_stream(buf=out_buf)
        done_evt = threading.Event()
        timeout_evt = threading.Event()
        stop_evt = threading.Event()
        worker_ref_lock = threading.Lock()
        worker_ref: dict[str, _PyWorkerProc | None] = {"worker": None}

        def _stop_py_worker() -> None:
            stop_evt.set()
            with worker_ref_lock:
                w = worker_ref["worker"]
            if w is not None:
                w.close(force=True)

        outcome: dict[str, Any] = {"ok": True, "tb": "", "stopped": False, "timed_out": False, "code": ""}
        scratch_dir = (proj_dir / ".scratch") if proj_dir is not None else BG_LOG_DIR
        log_file = scratch_dir / f"{job_id}.out.log"
        legacy_py_log = scratch_dir / f"{job_id}.py.log"
        err_file = scratch_dir / f"{job_id}.err.log"

        parent_cid = _ACTIVE_CALL_ID.get()
        parent_ch = _CHANNEL_CTX.get()
        parent_ns_keys = _ACTIVE_PY_NS_KEYS.get()
        exec_timeout = eff_timeout if eff_timeout is not None else _PY_DEFAULT_BG_TIMEOUT_SEC

        def _py_relay() -> None:
            cid_t = _ACTIVE_CALL_ID.set(parent_cid)
            ch_t = _CHANNEL_CTX.set(parent_ch)
            ns_t = _ACTIVE_PY_NS_KEYS.set(parent_ns_keys if ephemeral_global else (parent_ns_keys | {ns_key}))
            proc_worker: _PyWorkerProc | None = None
            try:
                if stop_evt.is_set():
                    raise SystemExit(0)
                if ephemeral_global:
                    proc_worker = _PyWorkerProc(
                        f"ephemeral:{job_id}",
                        proj_dir=proj_dir,
                        allow_outside=allow_outside,
                    )
                else:
                    proc_worker = _get_or_spawn_py_worker(
                        ns_key,
                        reset=reset,
                        proj_dir=proj_dir,
                        allow_outside=allow_outside,
                    )
                with worker_ref_lock:
                    worker_ref["worker"] = proc_worker
                if stop_evt.is_set():
                    proc_worker.close(force=True)
                    raise SystemExit(0)
                res_exec = proc_worker.execute(
                    req_id=job_id,
                    code=code,
                    cwd=str(proj_dir) if proj_dir is not None else None,
                    project=eff_project,
                    allow_outside=allow_outside,
                    host_sdk=host_sdk,
                    out_buf=out_buf,
                    err_buf=err_buf,
                    timeout_sec=exec_timeout,
                    timed_out_evt=timeout_evt,
                    stop_evt=stop_evt,
                )
                outcome.update(res_exec)
                if not ephemeral_global and (
                    res_exec.get("timed_out") or res_exec.get("stopped") or not proc_worker.is_alive()
                ):
                    _evict_py_worker(ns_key, force=True)
            except (KeyboardInterrupt, SystemExit):
                if timeout_evt.is_set():
                    outcome["ok"] = False
                    outcome["timed_out"] = True
                    outcome["code"] = "py_timeout"
                    err_buf.write(f"\n[Python execution killed after {exec_timeout:.2f}s timeout]\n")
                else:
                    outcome["ok"] = False
                    outcome["stopped"] = True
                    outcome["code"] = "py_stopped"
                    err_buf.write("\n[Python execution terminated via bg(stop)]\n")
                if proc_worker is not None:
                    proc_worker.close(force=True)
                if not ephemeral_global:
                    _evict_py_worker(ns_key, force=True)
            except Exception:
                if timeout_evt.is_set():
                    outcome["ok"] = False
                    outcome["timed_out"] = True
                    outcome["code"] = "py_timeout"
                    err_buf.write(f"\n[Python execution killed after {exec_timeout:.2f}s timeout]\n")
                elif stop_evt.is_set():
                    outcome["ok"] = False
                    outcome["stopped"] = True
                    outcome["code"] = "py_stopped"
                    err_buf.write("\n[Python execution terminated via bg(stop)]\n")
                else:
                    outcome["ok"] = False
                    outcome["code"] = "py_runtime_error"
                    tb = traceback.format_exc()
                    outcome["tb"] = tb
                    err_buf.write(tb)
                if not ephemeral_global:
                    _evict_py_worker(ns_key, force=True)
            finally:
                try:
                    if ephemeral_global and proc_worker is not None:
                        proc_worker.close(force=True)
                    _ACTIVE_PY_NS_KEYS.reset(ns_t)
                    _ACTIVE_CALL_ID.reset(cid_t)
                    _CHANNEL_CTX.reset(ch_t)
                    outcome["finished"] = True
                    bg_started: float | None = None
                    bg_cmd = "py"
                    with _BG_REG_LOCK:
                        ent = _BG.get(job_id)
                        if ent is not None:
                            ent["exit_code"] = (
                                0 if outcome["ok"] else (-15 if outcome.get("stopped") else 1)
                            )
                            if outcome.get("timed_out"):
                                ent["timed_out"] = True
                            bg_started = float(ent.get("started_at", time.time()))
                            bg_cmd = str(ent.get("cmd", "py"))
                    if bg_started is not None:
                        el = round(time.time() - bg_started, 1)
                        p_tag = eff_project or "global"
                        try:
                            if outcome["ok"]:
                                _send_macos_banner(
                                    "✅ Fast Host MCP Python 后台完成",
                                    bg_cmd,
                                    f"[{p_tag}] {job_id} ({el}s)",
                                )
                            else:
                                _send_macos_banner(
                                    "⚠️ Fast Host MCP Python 后台报错",
                                    bg_cmd,
                                    f"[{p_tag}] {job_id} ({el}s)",
                                )
                        except Exception:
                            pass
                        try:
                            _push_project_event(
                                _proj_event_key(proj_dir),
                                "bg_py_finished",
                                f"后台 Python 任务 '{job_id}' 已{'完成' if outcome['ok'] else '报错'} ({el}s)",
                                bg_name=job_id,
                                ok=bool(outcome["ok"]),
                                elapsed_sec=el,
                                log_path=str(log_file),
                            )
                        except Exception:
                            pass
                finally:
                    if not ephemeral_global:
                        with _PY_LOCK:
                            if _PY_ACTIVE_JOBS.get(ns_key) == job_id:
                                _PY_ACTIVE_JOBS.pop(ns_key, None)
                            cur_rec = _PY_ACTIVE_THREADS.get(ns_key)
                            if cur_rec is not None and cur_rec[0] == job_id:
                                _PY_ACTIVE_THREADS.pop(ns_key, None)
                    try:
                        my_lock.release()
                    except RuntimeError:
                        pass
                    done_evt.set()

        relay = threading.Thread(target=_py_relay, name=f"fast-py-{job_id}", daemon=True)
        if not ephemeral_global:
            with _PY_LOCK:
                _PY_ACTIVE_JOBS[ns_key] = job_id
                _PY_ACTIVE_THREADS[ns_key] = (job_id, relay)
        relay.start()
        worker_started = True
    finally:
        if not worker_started:
            if not ephemeral_global:
                with _PY_LOCK:
                    if _PY_ACTIVE_JOBS.get(ns_key) == job_id:
                        _PY_ACTIVE_JOBS.pop(ns_key, None)
                    cur_rec = _PY_ACTIVE_THREADS.get(ns_key)
                    if cur_rec is not None and cur_rec[0] == job_id:
                        _PY_ACTIVE_THREADS.pop(ns_key, None)
            try:
                my_lock.release()
            except RuntimeError:
                pass

    fg_wait = (
        eff_timeout + 1.0
        if (eff_timeout is not None and (is_batch_call or eff_timeout <= CLOUD_FG_DEADLINE_SEC))
        else CLOUD_FG_DEADLINE_SEC
    )
    if done_evt.wait(timeout=fg_wait):
        res: dict[str, Any] = {
            "ok": bool(outcome["ok"]),
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "stdout": _trunc(out_buf.getvalue(), MAX_OUT, proj_dir=proj_dir, tag="py_out"),
            "stderr": _trunc(err_buf.getvalue(), MAX_OUT, proj_dir=proj_dir, tag="py_err"),
        }
        if not outcome["ok"] and outcome.get("code"):
            res["code"] = outcome["code"]
        if outcome.get("error"):
            res["error"] = outcome["error"]
        if outcome.get("timed_out"):
            res["timed_out"] = True
            res["error"] = f"Python execution timed out after {exec_timeout:.2f}s and worker was hard-killed."
        if proj_dir is not None:
            res["project_dir"] = str(proj_dir)
        if auto_scoped_session:
            res["session_id"] = eff_session_id
        return res

    scratch_dir.mkdir(parents=True, exist_ok=True)
    out_buf.set_mirror(log_file)
    err_buf.set_mirror(err_file)
    try:
        if not legacy_py_log.exists():
            os.symlink(log_file.name, legacy_py_log)
    except Exception:
        pass
    with _BG_REG_LOCK:
        _BG[job_id] = {
            "proc": None,
            "thread": relay,
            "stop_fn": _stop_py_worker,
            "display_name": job_id,
            "log": str(log_file),
            "err_log": str(err_file),
            "cmd": f"py: {code.strip().splitlines()[0][:60] if code.strip() else ''}",
            "file": None,
            "project": eff_project,
            "proj_dir": str(proj_dir) if proj_dir is not None else None,
            "started_at": time.time() - (time.perf_counter() - t0),
            "exit_code": None,
            "promoted": True,
        }
        if outcome.get("finished"):
            _BG[job_id]["exit_code"] = 0 if outcome["ok"] else (-15 if outcome.get("stopped") else 1)
            if outcome.get("timed_out"):
                _BG[job_id]["timed_out"] = True
    proj_arg = f", project={eff_project!r}" if eff_project else ", allow_outside=True"
    res = {
        "ok": True,
        "status": "running_in_background",
        "promoted_to_bg": True,
        "completed": False,
        "bg_name": job_id,
        "ms": round((time.perf_counter() - t0) * 1000, 1),
        "partial_stdout": _trunc(out_buf.getvalue(), 8000, proj_dir=proj_dir, tag=f"{job_id}_part", spill=False),
        "partial_stderr": _trunc(err_buf.getvalue(), 4000, proj_dir=proj_dir, tag=f"{job_id}_err", spill=False),
        "log_path": str(log_file),
        "err_log_path": str(err_file),
        "note": (
            f"Python execution exceeded {CLOUD_FG_DEADLINE_SEC:.0f}s foreground wait limit and continues in background as '{job_id}'. "
            f"Use bg(action='result', wait_ms=3000, name='{job_id}'{proj_arg})."
        ),
    }
    if proj_dir is not None:
        res["project_dir"] = str(proj_dir)
    if auto_scoped_session:
        res["session_id"] = eff_session_id
    return res
