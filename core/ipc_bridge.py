"""Local file-mailbox IPC bridge for sandboxed offline clients (e.g. Windows Gemini.exe).

Allows an offline client inside a Connected Folder (e.g. ~/Workspaces/fhm_ipc) to
dispatch tool calls to the host Session-1 server using pure local file I/O — zero
TCP sockets, zero HTTP, zero network permission prompts.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from core.runtime import _CHANNEL_CTX, WORKSPACES_ROOT

_SAFE_REQ_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_MAX_REQ_BYTES = 16 * 1024 * 1024
_STALE_PREFIXES = ("req_", "run_", "res_", "done_")


def default_ipc_dir() -> Path:
    env_dir = os.environ.get("FAST_HOST_IPC_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (WORKSPACES_ROOT / "fhm_ipc").resolve()


def _normalize_tool_result(res: Any) -> dict[str, Any]:
    """Convert any MCP tool return value into a clean JSON-serializable dict."""
    if isinstance(res, dict):
        return res
    # CallToolResult from mcp.types
    structured = getattr(res, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    # List of TextContent / ImageContent (e.g. _with_image_result)
    if isinstance(res, list):
        parsed_meta: dict[str, Any] = {}
        texts: list[str] = []
        images = 0
        for item in res:
            itype = getattr(item, "type", None)
            if itype == "text":
                txt = str(getattr(item, "text", ""))
                if not parsed_meta:
                    try:
                        obj = json.loads(txt)
                        if isinstance(obj, dict):
                            parsed_meta = obj
                            continue
                    except ValueError:
                        pass
                texts.append(txt)
            elif itype == "image":
                images += 1
        if parsed_meta:
            if images and "image_attached" not in parsed_meta:
                parsed_meta["image_attached"] = True
            return parsed_meta
        return {"ok": True, "text": "\n".join(texts), "images": images}
    return {"ok": True, "result": str(res)}


def _write_bytes_inplace(path: Path, data: bytes) -> None:
    """Write bytes in-place when file already exists (preserving sandbox-created NTFS ACL)."""
    last_err: Exception | None = None
    for _ in range(5):
        try:
            if path.is_file():
                with open(path, "r+b") as fh:
                    fh.seek(0)
                    fh.write(data)
                    fh.truncate()
                    fh.flush()
                return
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.02)
    if last_err is not None:
        raise last_err


def _safe_unlink(path: Path) -> None:
    for _ in range(4):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.02)
        except OSError:
            return


class FileIpcBridge:
    """Watches an IPC directory for req_<id>.json files and writes res_<id>.json + done_<id>.flag."""

    def __init__(
        self,
        ipc_dir: Path,
        dispatch: dict[str, Callable[..., Any]],
        *,
        max_workers: int = 16,
        poll_active_sec: float = 0.015,
        poll_idle_sec: float = 0.035,
        stale_sec: float = 300.0,
    ) -> None:
        self.ipc_dir = Path(ipc_dir).expanduser().resolve()
        self.dispatch = dict(dispatch)
        self.max_workers = max(1, int(max_workers))
        self.poll_active_sec = poll_active_sec
        self.poll_idle_sec = poll_idle_sec
        self.stale_sec = stale_sec
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._last_activity = 0.0
        self._last_heartbeat = 0.0
        self._last_gc = 0.0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.ipc_dir.mkdir(parents=True, exist_ok=True)
        self._stop.clear()
        self._sweep_abandoned_runs()
        self._write_heartbeat()
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="fhm-ipc")
        self._thread = threading.Thread(target=self._loop, name="fhm-ipc-watcher", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=False)
            self._pool = None

    def _sweep_abandoned_runs(self) -> None:
        try:
            for entry in os.scandir(self.ipc_dir):
                if entry.name.startswith("run_") and entry.name.endswith(".json"):
                    _safe_unlink(Path(entry.path))
        except OSError:
            pass

    def _write_heartbeat(self) -> None:
        now = time.time()
        self._last_heartbeat = now
        payload = json.dumps(
            {
                "ok": True,
                "mode": "file_ipc",
                "pid": os.getpid(),
                "ts": round(now, 3),
                "tools": sorted(self.dispatch.keys()),
            },
            ensure_ascii=False,
        ).encode("utf-8") + b"\n"
        try:
            self.ipc_dir.mkdir(parents=True, exist_ok=True)
            _write_bytes_inplace(self.ipc_dir / "ipc_status.json", payload)
        except OSError:
            pass

    def _cleanup_stale(self) -> None:
        now = time.time()
        self._last_gc = now
        cutoff = now - self.stale_sec
        try:
            for entry in os.scandir(self.ipc_dir):
                name = entry.name
                if not (name.startswith(_STALE_PREFIXES) or name.endswith(".tmp")):
                    continue
                try:
                    if entry.stat().st_mtime < cutoff:
                        _safe_unlink(Path(entry.path))
                except OSError:
                    pass
        except OSError:
            pass

    def _handle_request(self, run_path: Path, fallback_id: str) -> None:
        req_id = fallback_id
        try:
            st = run_path.stat()
            if st.st_size > _MAX_REQ_BYTES:
                result: dict[str, Any] = {
                    "ok": False,
                    "code": "ipc_request_too_large",
                    "error": f"IPC request exceeds {_MAX_REQ_BYTES} bytes.",
                }
            else:
                raw = run_path.read_text(encoding="utf-8-sig")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("IPC request payload must be a JSON object")
                cand_id = str(payload.get("id") or fallback_id).strip()
                if not _SAFE_REQ_ID_RE.fullmatch(cand_id):
                    raise ValueError(f"Invalid IPC request id: {cand_id!r}")
                req_id = cand_id
                tool = str(payload.get("tool") or "").strip()
                args = payload.get("args")
                if args is None:
                    args = {}
                if not isinstance(args, dict):
                    raise ValueError("IPC request 'args' must be a JSON object")
                fn = self.dispatch.get(tool)
                if fn is None:
                    result = {
                        "ok": False,
                        "code": "unknown_tool",
                        "error": f"Unknown tool: {tool!r}. Available: {', '.join(sorted(self.dispatch))}",
                    }
                else:
                    tok = _CHANNEL_CTX.set("local")
                    try:
                        result = _normalize_tool_result(fn(**args))
                    finally:
                        _CHANNEL_CTX.reset(tok)
        except Exception as exc:
            result = {"ok": False, "code": type(exc).__name__, "error": str(exc)}
        finally:
            _safe_unlink(run_path)

        if not _SAFE_REQ_ID_RE.fullmatch(req_id):
            return
        res_path = self.ipc_dir / f"res_{req_id}.json"
        done_path = self.ipc_dir / f"done_{req_id}.flag"
        try:
            body = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
            _write_bytes_inplace(res_path, body)
            _write_bytes_inplace(done_path, b"OK\n")
        except OSError:
            pass

    def _poll_once(self) -> int:
        dispatched = 0
        try:
            entries = list(os.scandir(self.ipc_dir))
        except FileNotFoundError:
            try:
                self.ipc_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            return 0
        except OSError:
            return 0

        for entry in entries:
            name = entry.name
            if not (name.startswith("req_") and name.endswith(".json")):
                continue
            stem_id = name[4:-5]
            if not _SAFE_REQ_ID_RE.fullmatch(stem_id):
                _safe_unlink(Path(entry.path))
                continue
            req_path = Path(entry.path)
            run_path = self.ipc_dir / f"run_{stem_id}.json"
            try:
                os.replace(req_path, run_path)
            except OSError:
                continue
            dispatched += 1
            if self._pool is not None:
                self._pool.submit(self._handle_request, run_path, stem_id)
            else:
                self._handle_request(run_path, stem_id)
        return dispatched

    def _loop(self) -> None:
        while not self._stop.is_set():
            n = self._poll_once()
            now = time.time()
            if n > 0:
                self._last_activity = now
            if now - self._last_heartbeat >= 30.0:
                self._write_heartbeat()
            if now - self._last_gc >= 60.0:
                self._cleanup_stale()
            delay = self.poll_active_sec if (now - self._last_activity) < 10.0 else self.poll_idle_sec
            self._stop.wait(delay)
