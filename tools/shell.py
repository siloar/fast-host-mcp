"""Shell, background job and interactive PTY tools (Cross-platform macOS & Windows)."""

from __future__ import annotations

import atexit
import base64
import codecs
import os
import re
import secrets
import signal
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

if os.name != "nt":
    import fcntl
    import pty as _pty
    import select
    import termios

from core.audit import _audit
from core.execution import _exec_adaptive, _trunc
from core.jobs import (
    _BG_REG_LOCK,
    _bg_exit_code,
    _bg_is_running,
    _bg_pid,
    _bg_storage_key,
    _interrupt_py_thread,
    _kill_proc_group,
    _lookup_bg_entry,
    _save_bg_registry,
    _terminate_recovered_group,
    find_running_instance,
    prune_bg_registry,
    read_log_tail,
)
from core.permissions import (
    _build_project_seatbelt,
    _check_project_fence,
    _enforce_action_guard,
    _require_project_or_outside,
)
from core.runtime import (
    _BG,
    _CHANNEL_CTX,
    _PTY,
    BG_LOG_DIR,
    CLOUD_FG_DEADLINE_SEC,
    MAX_OUT,
)
from core.telemetry import instrument
from core.workspace import _proj_event_key, _push_project_event, _resolve_scoped_path
from tools.job_output import job_result

def _parse_pos_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


_NAMED_JOB_START = threading.Lock()
_PTY_LOCK = threading.RLock()
MAX_PTY_SESSIONS = _parse_pos_int_env("FAST_HOST_MAX_PTY_SESSIONS", 64)
PTY_IDLE_TTL_SEC = 1800.0
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:"
    r"\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|[PX^_](?:[^\x1b]|\x1b(?!\\))*(?:\x1b\\)?"
    r"|\[[0-9;?]*[ -/]*[@-~]"
    r"|[()#][A-Za-z0-9]"
    r"|[@-Z\\-_]"
    r")"
)
_PTY_MAX_TAIL_CHARS = 16_000


def _strip_ansi(text: str) -> str:
    if not text:
        return text
    return _ANSI_ESCAPE_RE.sub("", text).replace("\r\n", "\n").replace("\r", "")


def _clean_wsl_stderr(raw_err: str) -> str:
    if not raw_err:
        return raw_err
    kept = [
        ln
        for ln in raw_err.splitlines()
        if not (ln.lstrip().startswith("wsl:") and ("localhost" in ln or "NAT" in ln))
    ]
    return "\n".join(kept)


def _build_shell_argv(
    command: str, proj_dir: Path | None, allow_outside: bool, eff_cwd: str | None = None
) -> list[str]:
    if os.name == "nt":
        import shutil as _shutil

        stripped = command.lstrip()
        force_ps = stripped.lower().startswith(("pwsh:", "powershell:"))
        if force_ps:
            command = stripped.split(":", 1)[1].lstrip()
        use_wsl = (
            (not force_ps)
            and os.environ.get("FAST_HOST_WIN_SHELL", "wsl").lower() != "powershell"
            and bool(_shutil.which("wsl.exe"))
        )
        if use_wsl:
            distro = os.environ.get("FAST_HOST_WSL_DISTRO", "").strip()
            argv = ["wsl.exe"]
            if distro:
                argv.extend(["-d", distro])
            if eff_cwd:
                argv.extend(["--cd", eff_cwd])
            argv.extend(["--", "bash", "-lc", command])
            return argv
        wrapped = (
            "[Console]::InputEncoding=[System.Text.Encoding]::UTF8; "
            "$ProgressPreference='SilentlyContinue'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "$OutputEncoding=[System.Text.Encoding]::UTF8; " + command
        )
        b64 = base64.b64encode(wrapped.encode("utf-16le")).decode("ascii")
        return [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            b64,
        ]
    cmd_argv = ["/bin/zsh", "-fc", command]
    if proj_dir is not None and not allow_outside:
        sb_profile = _build_project_seatbelt(proj_dir)
        cmd_argv = ["/usr/bin/sandbox-exec", "-p", sb_profile, "/bin/zsh", "-fc", command]
    return cmd_argv


def _popen_session_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env = dict(os.environ)
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        return {"creationflags": flags, "env": env}
    return {"start_new_session": True}


@instrument
def sh(
    command: Annotated[str, Field(description="Shell command to execute.")],
    cwd: str = "",
    timeout_sec: int = 30,
    bg_name: Annotated[str, Field(description="Optional job name to run detached in background.")] = "",
    project: Annotated[str, Field(description="Project slug scoping sandbox and cwd.")] = "",
    allow_outside: bool = False,
) -> dict[str, Any]:
    """Run a project shell command. Long commands promote to bg; poll bg(action='result', name=bg_name)."""
    if not command.strip():
        return {"ok": False, "code": "empty_command", "error": "command is empty"}
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
        if scope_err.get("code") == "project_required":
            return {
                **scope_err,
                "hint": "Pass project='<slug>' (see fs(action='memory_index') or fs(action='workspaces')) or allow_outside=True when requested.",
            }
        return scope_err
    guard_err = _enforce_action_guard(command, project)
    if guard_err is not None:
        return guard_err

    eff_cwd_path: Path | None = None
    if cwd:
        eff_cwd_path = _resolve_scoped_path(cwd, proj_dir)
        fence_err = _check_project_fence(eff_cwd_path, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
    elif proj_dir is not None:
        eff_cwd_path = proj_dir
    eff_cwd = str(eff_cwd_path) if eff_cwd_path is not None else None

    cmd_argv = _build_shell_argv(command, proj_dir, allow_outside, eff_cwd=eff_cwd)

    if bg_name:
        bg_name = bg_name.strip()
        if not bg_name:
            return {"ok": False, "code": "invalid_job_name", "error": "A job name cannot be blank."}
        # A second client must not spawn between checking for a name and recording its process.
        with _NAMED_JOB_START:
            bkey = _bg_storage_key(bg_name, proj_dir)
            with _BG_REG_LOCK:
                existing_bg = _BG.get(bkey)
                existing_running = bool(existing_bg is not None and _bg_is_running(existing_bg))
                existing_pid = _bg_pid(existing_bg) if existing_running and existing_bg is not None else 0
            if existing_running:
                return {
                    "ok": False,
                    "code": "job_already_running",
                    "error": f"bg process '{bg_name}' already running (pid={existing_pid})",
                }
            safe_bg = re.sub(r"[^a-zA-Z0-9._-]+", "_", bg_name).strip("_") or "bg"
            log_dir = proj_dir / ".scratch" if proj_dir is not None else BG_LOG_DIR
            log_path = log_dir / f"{safe_bg[:100]}-{secrets.token_hex(6)}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            lf = open(log_path, "xb")
            try:
                proc = subprocess.Popen(
                    cmd_argv,
                    cwd=eff_cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    **_popen_session_kwargs(),
                )
            finally:
                lf.close()
            started_ts = time.time()
            with _BG_REG_LOCK:
                _BG[bkey] = {
                    "proc": proc,
                    "display_name": bg_name,
                    "log": str(log_path),
                    "cmd": command,
                    "file": None,
                    "project": project,
                    "proj_dir": str(proj_dir) if proj_dir is not None else None,
                    "started_at": started_ts,
                }
        _save_bg_registry()

        def _watch_named_bg() -> None:
            rc_bg = proc.wait()
            _save_bg_registry()
            with _BG_REG_LOCK:
                cur_info = _BG.get(bkey)
                if not cur_info or cur_info.get("proc") is not proc or cur_info.get("internal"):
                    return
                if cur_info.get("stopped_by_agent") or cur_info.get("stopped_by_dashboard"):
                    return
            el_bg = round(time.time() - started_ts, 1)
            _push_project_event(
                _proj_event_key(proj_dir),
                "bg_service_exited",
                f"后台任务 '{bg_name}' 已退出 (exit={rc_bg}, {el_bg}s)",
                bg_name=bg_name,
                ok=(rc_bg == 0),
                exit_code=rc_bg,
                elapsed_sec=el_bg,
                log_path=str(log_path),
            )

        threading.Thread(target=_watch_named_bg, daemon=True).start()
        return {
            "ok": True,
            "bg_name": bg_name,
            "completed": False,
            "status": "running_in_background",
            "pid": proc.pid,
            "cwd": eff_cwd,
            "log_path": str(log_path),
        }
    _audit("sh", f"[proj={project} outside={allow_outside}] {command}")
    res = _exec_adaptive(
        cmd_argv,
        cwd=eff_cwd,
        timeout_sec=timeout_sec,
        fg_deadline_sec=CLOUD_FG_DEADLINE_SEC,
        proj_dir=proj_dir,
        project=project,
        label=f"sh:{command.strip()[:48]}",
    )
    if os.name == "nt" and isinstance(res.get("stderr"), str):
        res["stderr"] = _clean_wsl_stderr(res["stderr"])
    if res.get("promoted_to_bg"):
        res.setdefault("code", "timeout_promoted_bg")
    elif not res.get("ok") and not res.get("code"):
        err_low = str(res.get("stderr") or "").lower()
        if res.get("timeout"):
            res["code"] = "command_timeout"
        elif res.get("exit_code") == 126 or "permission denied" in err_low or "operation not permitted" in err_low:
            res["code"] = "permission_denied"
        else:
            res["code"] = "command_failed"
    if proj_dir is not None:
        res["project_dir"] = str(proj_dir)
    return res


@instrument
def bg(
    action: Annotated[
        Literal["list", "status", "logs", "result", "stop", "stop_instance"],
        Field(description="Background job action."),
    ] = "list",
    name: Annotated[str, Field(description="Job name (bg_name) for status/logs/result/stop.")] = "",
    tail_lines: int = 60,
    project: Annotated[str, Field(description="Project slug scoping jobs.")] = "",
    allow_outside: bool = False,
    wait_ms: Annotated[int, Field(description="Wait up to 0-10000 ms for result completion.")] = 0,
) -> dict[str, Any]:
    """Manage background jobs. Poll result with name and wait_ms; check completed and ok."""
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
        return scope_err
    if action == "list":
        prune_bg_registry()
        active_rows: list[tuple[float, dict[str, Any]]] = []
        finished_rows: list[tuple[float, dict[str, Any]]] = []
        with _BG_REG_LOCK:
            bg_items = list(_BG.items())
        for k, v in bg_items:
            if not allow_outside:
                if v.get("internal") or v.get("proj_dir") != str(proj_dir):
                    continue
            running = _bg_is_running(v)
            rc = _bg_exit_code(v)
            pid = _bg_pid(v)
            started = float(v.get("started_at") or 0.0)
            row = {
                "name": v.get("display_name") or k,
                "pid": pid,
                "running": running,
                "exit_code": rc,
                "promoted": bool(v.get("promoted", False)),
                "project": v.get("project", ""),
                "log": v.get("log", ""),
                "cmd": str(v.get("cmd", ""))[:120],
            }
            if running:
                active_rows.append((started, row))
            else:
                finished_rows.append((started, row))
        active_rows.sort(key=lambda x: x[0], reverse=True)
        finished_rows.sort(key=lambda x: x[0], reverse=True)
        capped_finished = finished_rows[:15]
        rows = [r for _, r in active_rows] + [r for _, r in capped_finished]
        out_list: dict[str, Any] = {"ok": True, "count": len(rows), "active_count": len(active_rows), "processes": rows}
        if len(finished_rows) > 15:
            out_list["finished_truncated"] = True
            out_list["total_finished"] = len(finished_rows)
        return out_list

    if action == "stop_instance" and _CHANNEL_CTX.get() == "dashboard":
        bkey, info = find_running_instance(name)
        if info is None:
            return {"ok": False, "code": "stale_job", "error": "任务已结束或已更换，请刷新后重试。"}
        action = "stop"
    else:
        bkey, info, lerr = _lookup_bg_entry(name, proj_dir, allow_outside)
        if lerr is not None or info is None or bkey is None:
            return lerr or {"ok": False, "error": f"Unknown bg process: {name}"}

    disp = info.get("display_name") or name
    if action == "result":
        return job_result(info, disp, wait_ms)
    running = _bg_is_running(info)
    rc = _bg_exit_code(info)

    if action in ("logs", "status"):
        p = Path(info["log"])
        tail_txt = ""
        if p.is_file():
            lines = read_log_tail(p, max(65536, min(4096, tail_lines) * 2048)).splitlines()
            tail_txt = _trunc("\n".join(lines[-max(1, tail_lines) :]), MAX_OUT, proj_dir=proj_dir, tag=f"bg_{disp}")
        err_tail = ""
        ep_str = info.get("err_log")
        if ep_str and Path(ep_str).is_file():
            elines = read_log_tail(Path(ep_str), max(65536, min(4096, tail_lines) * 2048)).splitlines()
            if elines:
                err_tail = _trunc(
                    "\n".join(elines[-max(1, tail_lines) :]), 8000, proj_dir=proj_dir, tag=f"bg_{disp}_err"
                )
        res: dict[str, Any] = {
            "ok": True,
            "name": disp,
            "running": running,
            "exit_code": rc,
            "tail": tail_txt,
            "log_path": str(p),
            "tail_window_bytes": max(65536, min(4096, tail_lines) * 2048),
        }
        if err_tail:
            res["stderr_tail"] = err_tail
        if info.get("started_at"):
            res["elapsed_sec"] = round(time.time() - float(info["started_at"]), 1)
        return res

    if action == "stop":
        dashboard = _CHANNEL_CTX.get().startswith("dashboard")
        flag = "stopped_by_dashboard" if dashboard else "stopped_by_agent"
        with _BG_REG_LOCK:
            info[flag] = True
        result = _stop_job(info, disp)
        if not result.get("stopped"):
            with _BG_REG_LOCK:
                info.pop(flag, None)
            result.setdefault("error", "任务仍在运行，未能确认停止。")
        elif dashboard and running:
            _push_project_event(
                str(info.get("proj_dir") or "__global__"),
                "user_stopped_bg_job",
                f"用户在 Dashboard 手动终止了后台任务 '{disp}'",
                bg_name=disp,
            )
        return result
    return {"ok": False, "error": f"Unknown bg action: {action} (valid: list | status | logs | result | stop)"}


def _pty_reader_loop(sess: dict[str, Any]) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    if os.name == "nt":
        stream = sess.get("stdout_pipe")
        try:
            while not sess.get("closed") and stream is not None:
                try:
                    chunk = os.read(stream.fileno(), 4096)
                    if not chunk:
                        break
                    text = decoder.decode(chunk, final=False)
                    if text:
                        with sess["lock"]:
                            sess["buf"] = (sess["buf"] + text)[-65536:]
                            sess["delta"] = (sess["delta"] + text)[-65536:]
                            sess["last_activity"] = time.monotonic()
                except (OSError, ValueError):
                    break
        finally:
            tail = decoder.decode(b"", final=True)
            with sess["lock"]:
                if tail:
                    sess["buf"] = (sess["buf"] + tail)[-65536:]
                    sess["delta"] = (sess["delta"] + tail)[-65536:]
                    sess["last_activity"] = time.monotonic()
                sess["closed"] = True
                out_pipe = sess.get("stdout_pipe")
                sess["stdout_pipe"] = None
            if out_pipe is not None:
                try:
                    out_pipe.close()
                except Exception:
                    pass
            proc = sess.get("proc")
            if proc is not None:
                try:
                    if proc.poll() is None:
                        try:
                            proc.wait(timeout=0.05)
                        except subprocess.TimeoutExpired:
                            pass
                except Exception:
                    pass
        return

    fd = sess.get("master_fd")
    try:
        while not sess.get("closed") and fd is not None:
            try:
                r, _, _ = select.select([fd], [], [], 0.15)
                if not r:
                    if sess["proc"].poll() is not None:
                        break
                    continue
                chunk = os.read(fd, 8192)
                if not chunk:
                    break
                text = decoder.decode(chunk, final=False)
                if text:
                    with sess["lock"]:
                        sess["buf"] = (sess["buf"] + text)[-65536:]
                        sess["delta"] = (sess["delta"] + text)[-65536:]
                        sess["last_activity"] = time.monotonic()
            except (OSError, ValueError):
                break
    finally:
        tail = decoder.decode(b"", final=True)
        close_fd: int | None = None
        with sess["lock"]:
            if tail:
                sess["buf"] = (sess["buf"] + tail)[-65536:]
                sess["delta"] = (sess["delta"] + tail)[-65536:]
                sess["last_activity"] = time.monotonic()
            sess["closed"] = True
            close_fd = sess.get("master_fd")
            sess["master_fd"] = None
        if close_fd is not None:
            try:
                os.close(close_fd)
            except OSError:
                pass
        proc = sess.get("proc")
        if proc is not None:
            try:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=0.05)
                    except subprocess.TimeoutExpired:
                        pass
            except Exception:
                pass


def _close_pty_session(sess: dict[str, Any], *, wait_sec: float = 2.0) -> None:
    """Cleanly terminate a PTY session's process group, close FDs/pipes once, and join reader thread."""
    lock = sess.get("lock")
    if lock is not None:
        with lock:
            sess["closed"] = True
            fd = sess.get("master_fd")
            sess["master_fd"] = None
            in_pipe = sess.get("stdin_pipe")
            out_pipe = sess.get("stdout_pipe")
            sess["stdin_pipe"] = None
            sess["stdout_pipe"] = None
    else:
        sess["closed"] = True
        fd = sess.pop("master_fd", None)
        in_pipe = sess.pop("stdin_pipe", None)
        out_pipe = sess.pop("stdout_pipe", None)

    proc = sess.get("proc")
    if proc is not None:
        try:
            _kill_proc_group(proc, wait_sec=wait_sec)
        except Exception:
            pass
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    for pipe in (in_pipe, out_pipe):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass
    thr = sess.get("reader_thread")
    if isinstance(thr, threading.Thread) and thr is not threading.current_thread() and thr.is_alive():
        try:
            thr.join(timeout=1.0)
        except Exception:
            pass


def _reap_idle_pty_sessions(*, now: float | None = None, ttl_sec: float | None = None) -> list[str]:
    """Reap PTY sessions idle for >= PTY_IDLE_TTL_SEC, closing FDs and terminating process groups."""
    cur = time.monotonic() if now is None else now
    eff_ttl = PTY_IDLE_TTL_SEC if ttl_sec is None else ttl_sec
    to_close: list[tuple[str, dict[str, Any]]] = []
    with _PTY_LOCK:
        for k, s in list(_PTY.items()):
            last_act = float(s.get("last_activity", s.get("created_at", cur)))
            if (cur - last_act) >= eff_ttl:
                popped = _PTY.pop(k, None)
                if popped is not None:
                    to_close.append((k, popped))
    for _, sess in to_close:
        _close_pty_session(sess, wait_sec=1.0)
    return [k for k, _ in to_close]


def snapshot_pty_sessions() -> list[tuple[str, dict[str, Any]]]:
    """Thread-safe shallow snapshot of _PTY for telemetry/dashboard polling."""
    with _PTY_LOCK:
        return [(k, dict(s)) for k, s in _PTY.items()]


def _shutdown_all_pty_sessions() -> int:
    """atexit cleanup closing all open PTY FDs, process groups, and reader threads."""
    with _PTY_LOCK:
        items = list(_PTY.values())
        _PTY.clear()
    for sess in items:
        _close_pty_session(sess, wait_sec=1.0)
    return len(items)


atexit.register(_shutdown_all_pty_sessions)


def _pty_storage_key(name: str, proj_dir: Path | None) -> str:
    return f"{proj_dir}::{name}" if proj_dir is not None else name


@instrument
def pty_term(
    action: Annotated[
        Literal["open", "send", "read", "signal", "list", "close"],
        Field(description="Interactive PTY action."),
    ] = "list",
    name: Annotated[str, Field(description="PTY session name.")] = "main",
    command: str = "/bin/zsh -i",
    text: Annotated[str, Field(description="Input text to send (include \\n for enter).")] = "",
    cwd: str = "",
    wait_ms: int = 250,
    sig: str = "SIGINT",
    tail_chars: Annotated[int, Field(description="Max output chars to return (capped at 16000).")] = 8000,
    project: Annotated[str, Field(description="Project slug scoping PTY sandbox.")] = "",
    allow_outside: bool = False,
) -> dict[str, Any]:
    """Persistent project-scoped interactive PTY terminal sessions (ANSI escapes stripped)."""
    eff_tail = max(1, min(int(tail_chars), _PTY_MAX_TAIL_CHARS))
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
        return scope_err

    _reap_idle_pty_sessions()

    if action == "list":
        rows = []
        for k, s in snapshot_pty_sessions():
            if not allow_outside and s.get("proj_dir") != str(proj_dir):
                continue
            rc = s["proc"].poll()
            rows.append(
                {
                    "name": s.get("display_name") or k,
                    "pid": s["proc"].pid,
                    "running": rc is None,
                    "exit_code": rc,
                    "project": s.get("project", ""),
                    "cwd": s.get("cwd", ""),
                    "cmd": s["cmd"],
                }
            )
        return {"ok": True, "count": len(rows), "sessions": rows}

    skey = _pty_storage_key(name, proj_dir)
    with _PTY_LOCK:
        if action != "open" and skey not in _PTY and allow_outside and name in _PTY:
            skey = name

    if action == "open":
        eff_command = command
        _use_wsl_pty = False
        if os.name == "nt" and eff_command.strip() in ("", "/bin/zsh -i", "/bin/bash -i", "zsh", "bash"):
            import shutil as _shutil

            if os.environ.get("FAST_HOST_WIN_SHELL", "wsl").lower() != "powershell" and _shutil.which("wsl.exe"):
                _use_wsl_pty = True
            else:
                eff_command = "powershell.exe -NoLogo -NoProfile"
        guard_err = _enforce_action_guard(eff_command, project)
        if guard_err is not None:
            return guard_err

        old_to_close: list[dict[str, Any]] = []
        with _PTY_LOCK:
            existing = _PTY.get(skey)
            if existing is not None and existing["proc"].poll() is None:
                existing["last_activity"] = time.monotonic()
                return {"ok": True, "name": name, "pid": existing["proc"].pid, "already_running": True}
            if existing is not None:
                popped = _PTY.pop(skey, None)
                if popped is not None:
                    old_to_close.append(popped)
            if len(_PTY) >= MAX_PTY_SESSIONS:
                for k_ex, s_ex in list(_PTY.items()):
                    if s_ex["proc"].poll() is not None:
                        popped_ex = _PTY.pop(k_ex, None)
                        if popped_ex is not None:
                            old_to_close.append(popped_ex)
                            if len(_PTY) < MAX_PTY_SESSIONS:
                                break
            at_capacity = len(_PTY) >= MAX_PTY_SESSIONS
        for stale_s in old_to_close:
            _close_pty_session(stale_s, wait_sec=1.0)
        if at_capacity:
            return {
                "ok": False,
                "code": "pty_limit_reached",
                "max_sessions": MAX_PTY_SESSIONS,
                "error": f"Maximum {MAX_PTY_SESSIONS} active PTY sessions reached. Close an existing session before opening another.",
            }

        if cwd:
            eff_cwd_path = _resolve_scoped_path(cwd, proj_dir)
            fence_err = _check_project_fence(eff_cwd_path, project, proj_dir, allow_outside)
            if fence_err:
                return fence_err
        elif proj_dir is not None:
            eff_cwd_path = proj_dir
        else:
            eff_cwd_path = Path.home()

        now_mono = time.monotonic()
        if os.name == "nt":
            if _use_wsl_pty:
                distro = os.environ.get("FAST_HOST_WSL_DISTRO", "").strip()
                d_flag = f"-d {distro} " if distro else ""
                eff_command = f'wsl.exe {d_flag}--cd "{eff_cwd_path}" -- bash -li'
            env = dict(os.environ)
            env.setdefault("PYTHONUTF8", "1")
            env.setdefault("PYTHONIOENCODING", "utf-8")
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(
                eff_command,
                shell=True,
                cwd=str(eff_cwd_path),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=flags,
            )
            if proc.stdin is not None:
                try:
                    init_utf8 = "[Console]::InputEncoding=[System.Text.Encoding]::UTF8;[Console]::OutputEncoding=[System.Text.Encoding]::UTF8\r\n"
                    if "powershell" in eff_command.lower():
                        proc.stdin.write(init_utf8.encode("utf-8"))
                        proc.stdin.flush()
                except Exception:
                    pass
            sess: dict[str, Any] = {
                "proc": proc,
                "master_fd": None,
                "stdin_pipe": proc.stdin,
                "stdout_pipe": proc.stdout,
                "display_name": name,
                "project": project,
                "proj_dir": str(proj_dir) if proj_dir is not None else None,
                "cwd": str(eff_cwd_path),
                "cmd": eff_command,
                "buf": "",
                "delta": "",
                "lock": threading.Lock(),
                "closed": False,
                "created_at": now_mono,
                "last_activity": now_mono,
            }
        else:
            cmd_argv = _build_shell_argv(eff_command, proj_dir, allow_outside)
            master_fd, slave_fd = _pty.openpty()
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 160, 0, 0))
            env = dict(os.environ)
            env["TERM"] = "xterm-256color"
            try:
                proc = subprocess.Popen(
                    cmd_argv,
                    cwd=str(eff_cwd_path),
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    env=env,
                    start_new_session=True,
                    close_fds=True,
                )
            except Exception:
                os.close(master_fd)
                os.close(slave_fd)
                raise
            os.close(slave_fd)
            sess = {
                "proc": proc,
                "master_fd": master_fd,
                "display_name": name,
                "project": project,
                "proj_dir": str(proj_dir) if proj_dir is not None else None,
                "cwd": str(eff_cwd_path),
                "cmd": eff_command,
                "buf": "",
                "delta": "",
                "lock": threading.Lock(),
                "closed": False,
                "created_at": now_mono,
                "last_activity": now_mono,
            }
        _audit("pty_term.open", f"[proj={project} outside={allow_outside}] {eff_command}")
        t = threading.Thread(target=_pty_reader_loop, args=(sess,), daemon=True)
        sess["reader_thread"] = t
        with _PTY_LOCK:
            if len(_PTY) >= MAX_PTY_SESSIONS:
                over_cap = True
            else:
                over_cap = False
                _PTY[skey] = sess
        if over_cap:
            _close_pty_session(sess, wait_sec=1.0)
            return {
                "ok": False,
                "code": "pty_limit_reached",
                "max_sessions": MAX_PTY_SESSIONS,
                "error": f"Maximum {MAX_PTY_SESSIONS} active PTY sessions reached. Close an existing session before opening another.",
            }
        t.start()
        time.sleep(max(0.05, min(wait_ms / 1000.0, 5.0)))
        with sess["lock"]:
            out = sess["delta"]
            sess["delta"] = ""
            sess["last_activity"] = time.monotonic()
        return {
            "ok": True,
            "name": name,
            "pid": proc.pid,
            "cwd": str(eff_cwd_path),
            "output": _trunc(_strip_ansi(out), eff_tail, proj_dir=proj_dir, tag=f"pty_{name}"),
        }

    with _PTY_LOCK:
        sess_opt = _PTY.get(skey)
    if sess_opt is None:
        return {"ok": False, "error": f"Unknown PTY session: {name}"}
    sess = sess_opt
    if not allow_outside and sess.get("proj_dir") != str(proj_dir):
        return {
            "ok": False,
            "code": "project_scope_fence",
            "error": f"PTY session '{name}' is outside project '{project}'.",
        }

    if action == "send":
        guard_err = _enforce_action_guard(text, project)
        if guard_err is not None:
            return guard_err
        if sess["proc"].poll() is not None:
            return {"ok": False, "error": f"PTY '{name}' already exited (rc={sess['proc'].poll()})"}
        with sess["lock"]:
            sess["delta"] = ""
            sess["last_activity"] = time.monotonic()
            master_fd = sess.get("master_fd")
            stdin_pipe = sess.get("stdin_pipe")
        if os.name == "nt":
            if stdin_pipe is None:
                return {"ok": False, "error": "stdin pipe closed"}
            stdin_pipe.write(text.encode("utf-8"))
            stdin_pipe.flush()
        else:
            if master_fd is None:
                return {"ok": False, "error": "PTY master fd closed"}
            os.write(master_fd, text.encode("utf-8"))
        time.sleep(max(0.05, min(wait_ms / 1000.0, 10.0)))
        with sess["lock"]:
            out = sess["delta"]
            sess["delta"] = ""
            sess["last_activity"] = time.monotonic()
        return {
            "ok": True,
            "name": name,
            "running": sess["proc"].poll() is None,
            "output": _trunc(_strip_ansi(out), eff_tail, proj_dir=proj_dir, tag=f"pty_{name}"),
        }

    if action == "read":
        with sess["lock"]:
            raw_buf = sess["buf"]
            sess["last_activity"] = time.monotonic()
        cleaned = _strip_ansi(raw_buf)
        out = cleaned[-eff_tail:]
        res_rd: dict[str, Any] = {
            "ok": True,
            "name": name,
            "running": sess["proc"].poll() is None,
            "output": out,
        }
        if len(cleaned) > eff_tail:
            res_rd["truncated"] = True
        return res_rd

    if action == "signal":
        with sess["lock"]:
            sess["last_activity"] = time.monotonic()
        if os.name == "nt":
            try:
                sess["proc"].send_signal(getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM))
            except Exception:
                pass
        else:
            sig_map = {"SIGINT": signal.SIGINT, "SIGTERM": signal.SIGTERM, "SIGKILL": signal.SIGKILL}
            s_val = sig_map.get(sig.upper(), signal.SIGINT)
            try:
                os.killpg(sess["proc"].pid, s_val)
            except ProcessLookupError:
                pass
        time.sleep(0.15)
        with sess["lock"]:
            out = sess["delta"]
            sess["delta"] = ""
            sess["last_activity"] = time.monotonic()
        return {
            "ok": True,
            "name": name,
            "signal": sig.upper(),
            "output": _trunc(_strip_ansi(out), eff_tail, proj_dir=proj_dir, tag=f"pty_{name}"),
        }

    if action == "close":
        with _PTY_LOCK:
            popped_s = _PTY.pop(skey, None) or sess
        if _CHANNEL_CTX.get().startswith("dashboard"):
            _push_project_event(
                str(popped_s.get("proj_dir") or "__global__"),
                "user_closed_pty",
                f"用户在 Dashboard 手动关闭了交互终端会话 '{name}'",
                pty_name=name,
            )
        _close_pty_session(popped_s, wait_sec=2.0)
        return {"ok": True, "name": name, "closed": True}

    return {"ok": False, "error": f"Unknown pty_term action: {action}"}


def _stop_job(info: dict[str, Any], disp: str) -> dict[str, Any]:
    proc = info.get("proc")
    thr = info.get("thread")
    rpid = info.get("recovered_pid")
    stop_fn = info.get("stop_fn")

    if proc is not None:
        _kill_proc_group(proc, wait_sec=2.5)
        fh = info.get("file")
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        _save_bg_registry()
        stopped = proc.poll() is not None
        return {"ok": stopped, "name": disp, "stopped": stopped, "exit_code": proc.poll()}

    if thr is not None:
        stopped_via_fn = False
        if callable(stop_fn):
            try:
                stop_fn()
                stopped_via_fn = True
            except Exception:
                pass
            thr.join(timeout=2.0)
        killed = (not thr.is_alive()) or _interrupt_py_thread(thr, wait_sec=2.0)
        if killed:
            with _BG_REG_LOCK:
                info["exit_code"] = -15
        return {
            "ok": killed,
            "name": disp,
            "stopped": killed,
            "running": thr.is_alive(),
            "exit_code": info.get("exit_code"),
            "note": (
                "Terminated background Python subprocess worker."
                if (killed and stopped_via_fn)
                else "Terminated background Python thread."
                if killed
                else "Thread blocked in uninterruptible native syscall."
            ),
        }

    if callable(stop_fn):
        try:
            stop_fn()
            with _BG_REG_LOCK:
                info["exit_code"] = -15
            return {
                "ok": True,
                "name": disp,
                "stopped": True,
                "running": False,
                "exit_code": -15,
                "note": "Terminated background job via stop_fn.",
            }
        except Exception as exc:
            return {"ok": False, "name": disp, "stopped": False, "error": f"{type(exc).__name__}: {exc}"}

    if rpid:
        stopped = _terminate_recovered_group(int(rpid), info.get("process_start", ""), wait_sec=2.5)
        if not stopped:
            return {"ok": False, "stopped": False, "error": "未能确认恢复进程的身份或停止状态，请刷新后核对。"}
        _save_bg_registry()
        return {"ok": True, "name": disp, "stopped": True, "pid": int(rpid), "exit_code": None}

    return {"ok": True, "name": disp, "stopped": True, "running": False, "note": "Already finished."}
