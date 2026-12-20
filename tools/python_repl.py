"""Project-scoped Python sessions and the host helper SDK."""

from __future__ import annotations

import ctypes as _ctypes
import io
import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from mcp.types import TextContent

from core.audit import _audit, _redact_text
from core.execution import _trunc
from core.jobs import _send_macos_banner
from core.permissions import _check_project_fence, _require_project_or_outside
from core.runtime import (
    _ACTIVE_CALL_ID,
    _BG,
    _CHANNEL_CTX,
    _IN_FLIGHT,
    _IN_FLIGHT_LOCK,
    _PY_ACTIVE_JOBS,
    _PY_LOCK,
    _PY_SPACE_LOCKS,
    _PY_SPACES,
    BG_LOG_DIR,
    CLOUD_FG_DEADLINE_SEC,
    MAX_OUT,
)
from core.telemetry import _attach_live_stream, instrument
from core.workspace import _proj_event_key, _push_project_event, _resolve_scoped_path
from tools.browser import ego
from tools.desktop import cua, gui
from tools.filesystem import fs
from tools.shell import bg, sh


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


class _ThreadLocalStream(io.TextIOBase):
    _is_fast_host_router = True

    def __init__(self, fallback: Any) -> None:
        self._fallback = fallback
        self._local = threading.local()

    def bind(self, buf: _LockedBuffer) -> None:
        self._local.buf = buf

    def unbind(self) -> None:
        self._local.buf = None

    def write(self, s: str) -> int:
        buf = getattr(self._local, "buf", None)
        if buf is not None:
            return buf.write(s)
        return self._fallback.write(s) if self._fallback is not None else len(s)

    def flush(self) -> None:
        buf = getattr(self._local, "buf", None)
        if buf is not None:
            buf.flush()
            return
        if self._fallback is not None:
            self._fallback.flush()


_PY_STDOUT_ROUTER = _ThreadLocalStream(sys.__stdout__)
_PY_STDERR_ROUTER = _ThreadLocalStream(sys.__stderr__)
if not getattr(sys.stdout, "_is_fast_host_router", False):
    sys.stdout = _PY_STDOUT_ROUTER
if not getattr(sys.stderr, "_is_fast_host_router", False):
    sys.stderr = _PY_STDERR_ROUTER


_LIBC = _ctypes.CDLL(None) if os.name != "nt" else None
_HAS_PTHREAD_CHDIR = bool(_LIBC is not None and hasattr(_LIBC, "__pthread_chdir"))
if _HAS_PTHREAD_CHDIR and _LIBC is not None:
    _LIBC.__pthread_chdir.argtypes = [_ctypes.c_char_p]
    _LIBC.__pthread_chdir.restype = _ctypes.c_int
_BOOT_CWD_STR = os.getcwd()
_BOOT_CWD_BYTES = _BOOT_CWD_STR.encode("utf-8")


def _set_thread_cwd(target_dir: Path | None) -> None:
    if os.name == "nt":
        try:
            os.chdir(str(target_dir) if target_dir is not None else _BOOT_CWD_STR)
        except Exception:
            pass
        return
    if not _HAS_PTHREAD_CHDIR or _LIBC is None:
        return
    try:
        raw = str(target_dir).encode("utf-8") if target_dir is not None else _BOOT_CWD_BYTES
        _LIBC.__pthread_chdir(raw)
    except Exception:
        pass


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


def _make_host_sdk(project: str, proj_dir: Path | None, allow_outside: bool) -> Any:
    locked_project = project
    locked_proj_dir = proj_dir
    locked_outside = bool(allow_outside)

    def _run_in_host_ctx(fn: Any, *a: Any, **kw: Any) -> dict[str, Any]:
        parent_ch = _CHANNEL_CTX.get()
        base_ch = parent_ch.split(":", 1)[0]
        tok = _CHANNEL_CTX.set(f"{base_ch}:py_host")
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
        """Project-fenced programmatic SDK ('Code Mode') for orchestrating fs/sh/ocr/ego/bg/gui/cua inside py."""

        __slots__ = ()

        @property
        def project(self) -> str:
            return locked_project

        @property
        def project_dir(self) -> Path | None:
            return locked_proj_dir

        @property
        def allow_outside(self) -> bool:
            return locked_outside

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

        def think(self, note: str) -> dict[str, Any]:
            clean = _redact_text(str(note or "").strip(), 240)
            if not clean:
                return {"ok": True}
            cid = _ACTIVE_CALL_ID.get()
            with _IN_FLIGHT_LOCK:
                if cid and cid in _IN_FLIGHT:
                    _IN_FLIGHT[cid].setdefault("thoughts", []).append(clean)
                    if not _IN_FLIGHT[cid].get("intent"):
                        _IN_FLIGHT[cid]["step_title"] = clean
            _audit("agent.think", f"[proj={locked_project or 'global'}] {clean}", project=locked_project)
            return {"ok": True, "thought": clean}

        def step(self, current: int, total: int, title: str, detail: str = "") -> dict[str, Any]:
            c_i, t_i = max(0, int(current)), max(0, int(total))
            t_clean = _redact_text(str(title or "").strip(), 160)
            d_clean = _redact_text(str(detail or "").strip(), 220)
            cid = _ACTIVE_CALL_ID.get()
            with _IN_FLIGHT_LOCK:
                if cid and cid in _IN_FLIGHT:
                    ent = _IN_FLIGHT[cid]
                    ent["step_curr"] = c_i
                    ent["step_total"] = t_i
                    ent["step_title"] = t_clean
                    ent["intent"] = f"[{c_i}/{t_i}] {t_clean}"
                    ent.setdefault("thoughts", []).append(
                        f"[{c_i}/{t_i}] {t_clean}" + (f" — {d_clean}" if d_clean else "")
                    )
            _audit(
                "agent.step",
                f"[proj={locked_project or 'global'}] [{c_i}/{t_i}] {t_clean}" + (f" — {d_clean}" if d_clean else ""),
                project=locked_project,
                step_curr=c_i,
                step_total=t_i,
            )
            return {"ok": True, "step": f"{c_i}/{t_i}", "title": t_clean}

        def observe(self, finding: str) -> dict[str, Any]:
            clean = _redact_text(str(finding or "").strip(), 220)
            if not clean:
                return {"ok": True}
            cid = _ACTIVE_CALL_ID.get()
            with _IN_FLIGHT_LOCK:
                if cid and cid in _IN_FLIGHT:
                    _IN_FLIGHT[cid]["last_observation"] = clean
                    _IN_FLIGHT[cid].setdefault("thoughts", []).append(f"🔎 观察: {clean}")
            _audit("agent.observe", f"[proj={locked_project or 'global'}] {clean}", project=locked_project)
            return {"ok": True, "observation": clean}

        def plan(self, hypothesis: str, phase: str = "") -> dict[str, Any]:
            h_clean = _redact_text(str(hypothesis or "").strip(), 180)
            p_clean = _redact_text(str(phase or "").strip(), 28)
            if not h_clean:
                return {"ok": True}
            cid = _ACTIVE_CALL_ID.get()
            with _IN_FLIGHT_LOCK:
                if cid and cid in _IN_FLIGHT:
                    ent = _IN_FLIGHT[cid]
                    ent["step_title"] = h_clean
                    if p_clean:
                        ent["phase_tag"] = p_clean
                        ent["custom_phase"] = p_clean
                    ent.setdefault("thoughts", []).append(f"🧭 决策: {h_clean}")
            _audit("agent.plan", f"[proj={locked_project or 'global'}] {h_clean}", project=locked_project)
            return {"ok": True, "hypothesis": h_clean, "phase": p_clean}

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
                "  host.step(curr, total, title, detail='') | host.think(note) | host.observe(finding) | host.plan(hypothesis, phase='')\n"
                "  host.memory(note='', overwrite=False, tags='') | host.memory_search(query='', allow_outside=False) | host.memory_index(pattern='')\n"
                "  host.import_clipboard(path='assets') | host.import_finder_selection(path='assets/imports')\n"
                "  host.read(path, start_line=1, end_line=400) | host.read_chunk(path, offset_bytes=0) | host.write(path, content, expected_sha256=...) | host.patch(path, target, replacement, expected_sha256=...)\n"
                "  host.checkpoints() | host.rewind(cp_id, force=False) | host.preview_edits(edits_list) | host.apply_edits(edits_list) | host.outline(path)\n"
                "  host.list(path='') | host.find(pattern='*', path='') | host.grep(pattern, path='') | host.fs(action, ...)\n"
                "  host.sh(command, cwd='', timeout_sec=15, bg_name='') | host.bg(action='list'|'status'|'logs'|'result'|'stop', name='',wait_ms=0)\n"
                "  host.ocr(path='', window='', screen=False, regex='') | host.ego(action='open_read'|'nodejs'|..., **kw)\n"
                "  host.gui(action, value='', extra='') | host.cua(action='call', tool='...', params={...})"
            )

        def __repr__(self) -> str:
            return f"<HostSDK project={locked_project!r} dir={str(locked_proj_dir)!r} allow_outside={locked_outside}>"

    return _HostSDK()


@instrument
def py(
    code: str,
    reset: bool = False,
    project: str = "",
    allow_outside: bool = False,
    intent: str = "",
    session_id: str = "",
) -> dict[str, Any]:
    """Run Python with the host SDK. Variables persist by client and project. Use session_id (letters, digits, dot, dash or underscore, up to 64) for separate tasks and reset=true to clear only this namespace. Processes, files and imported modules can still be shared."""
    t0 = time.perf_counter()
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
        return scope_err
    ns_key = str(proj_dir) if proj_dir is not None else "__global__"
    if session_id and not re.fullmatch(r"[\w.-]{1,64}", session_id):
        return {
            "ok": False,
            "code": "invalid_session_id",
            "error": "Use 1-64 letters, digits, dots, underscores or dashes.",
        }
    client = "codex" if _CHANNEL_CTX.get().partition(":")[0] == "codex" else "gemini"
    if session_id or client == "codex":
        ns_key = f"{client}[{session_id}] {ns_key}"
    space_lock = _get_py_space_lock(ns_key)
    ephemeral_global = False
    if not space_lock.acquire(timeout=0.15):
        if ns_key == "__global__":
            ephemeral_global = True
            space_lock = threading.Lock()
            space_lock.acquire()
        else:
            active_job = _PY_ACTIVE_JOBS.get(ns_key, "")
            proj_arg = f", project={project!r}" if project else ", allow_outside=True"
            return {
                "ok": False,
                "code": "py_namespace_busy",
                "active_bg_job": active_job,
                "error": (
                    f"A background py execution ('{active_job}') is still running in this project namespace. "
                    f"Check progress with bg(action='logs', name='{active_job}'{proj_arg}) or stop it with bg(action='stop', name='{active_job}'{proj_arg})."
                ),
            }

    host_sdk = _make_host_sdk(project, proj_dir, allow_outside)
    if ephemeral_global:
        ns = {"__name__": "__fast_host_ops__", "host": host_sdk}
    else:
        with _PY_LOCK:
            ns = _PY_SPACES.setdefault(ns_key, {"__name__": "__fast_host_repl__"})
            if reset:
                ns.clear()
                ns["__name__"] = "__fast_host_repl__"
            ns["host"] = host_sdk
            if proj_dir is not None:
                ns["__project_dir__"] = str(proj_dir)
                ns["PROJECT_DIR"] = proj_dir

    out_buf = _LockedBuffer()
    err_buf = _LockedBuffer()
    _attach_live_stream(buf=out_buf)
    done_evt = threading.Event()
    outcome: dict[str, Any] = {"ok": True, "tb": "", "stopped": False}
    job_id = f"job_{int(time.time())}_{secrets.token_hex(3)}"
    scratch_dir = (proj_dir / ".scratch") if proj_dir is not None else BG_LOG_DIR
    log_file = scratch_dir / f"{job_id}.out.log"
    legacy_py_log = scratch_dir / f"{job_id}.py.log"
    err_file = scratch_dir / f"{job_id}.err.log"

    parent_cid = _ACTIVE_CALL_ID.get()
    parent_ch = _CHANNEL_CTX.get()

    def _py_worker() -> None:
        cid_t = _ACTIVE_CALL_ID.set(parent_cid)
        ch_t = _CHANNEL_CTX.set(parent_ch)
        _PY_STDOUT_ROUTER.bind(out_buf)
        _PY_STDERR_ROUTER.bind(err_buf)
        _set_thread_cwd(proj_dir)
        try:
            if code.strip():
                exec(compile(code, "<fast-host-py>", "exec"), ns)
        except (KeyboardInterrupt, SystemExit):
            outcome["ok"] = False
            outcome["stopped"] = True
            err_buf.write("\n[Python execution terminated via bg(stop)]\n")
        except Exception:
            outcome["ok"] = False
            tb = traceback.format_exc()
            outcome["tb"] = tb
            err_buf.write(tb)
        finally:
            _set_thread_cwd(None)
            _PY_STDOUT_ROUTER.unbind()
            _PY_STDERR_ROUTER.unbind()
            _ACTIVE_CALL_ID.reset(cid_t)
            _CHANNEL_CTX.reset(ch_t)
            outcome["finished"] = True
            if job_id in _BG:
                _BG[job_id]["exit_code"] = 0 if outcome["ok"] else 1
                el = round(time.time() - float(_BG[job_id].get("started_at", time.time())), 1)
                p_tag = project or "global"
                if outcome["ok"]:
                    _send_macos_banner(
                        "✅ Fast Host MCP Python 后台完成", _BG[job_id].get("cmd", "py"), f"[{p_tag}] {job_id} ({el}s)"
                    )
                else:
                    _send_macos_banner(
                        "⚠️ Fast Host MCP Python 后台报错", _BG[job_id].get("cmd", "py"), f"[{p_tag}] {job_id} ({el}s)"
                    )
                _push_project_event(
                    _proj_event_key(proj_dir),
                    "bg_py_finished",
                    f"后台 Python 任务 '{job_id}' 已{'完成' if outcome['ok'] else '报错'} ({el}s)",
                    bg_name=job_id,
                    ok=bool(outcome["ok"]),
                    elapsed_sec=el,
                    log_path=str(log_file),
                )
            if not ephemeral_global:
                _PY_ACTIVE_JOBS.pop(ns_key, None)
            space_lock.release()
            done_evt.set()

    if not ephemeral_global:
        _PY_ACTIVE_JOBS[ns_key] = job_id
    worker = threading.Thread(target=_py_worker, name=f"fast-py-{job_id}", daemon=True)
    worker.start()

    if done_evt.wait(timeout=CLOUD_FG_DEADLINE_SEC):
        res: dict[str, Any] = {
            "ok": bool(outcome["ok"]),
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "stdout": _trunc(out_buf.getvalue(), MAX_OUT, proj_dir=proj_dir, tag="py_out"),
            "stderr": _trunc(err_buf.getvalue(), MAX_OUT, proj_dir=proj_dir, tag="py_err"),
        }
        if proj_dir is not None:
            res["project_dir"] = str(proj_dir)
        return res

    scratch_dir.mkdir(parents=True, exist_ok=True)
    out_buf.set_mirror(log_file)
    err_buf.set_mirror(err_file)
    try:
        if not legacy_py_log.exists():
            os.symlink(log_file.name, legacy_py_log)
    except Exception:
        pass
    _BG[job_id] = {
        "proc": None,
        "thread": worker,
        "display_name": job_id,
        "log": str(log_file),
        "err_log": str(err_file),
        "cmd": f"py: {code.strip().splitlines()[0][:60] if code.strip() else ''}",
        "file": None,
        "project": project,
        "proj_dir": str(proj_dir) if proj_dir is not None else None,
        "started_at": time.time() - (time.perf_counter() - t0),
        "exit_code": None,
        "promoted": True,
    }
    if outcome.get("finished"):
        _BG[job_id]["exit_code"] = 0 if outcome["ok"] else 1
    proj_arg = f", project={project!r}" if project else ", allow_outside=True"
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
    return res
