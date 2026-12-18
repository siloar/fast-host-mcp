"""Shell, background job and interactive PTY tools."""

from __future__ import annotations

import fcntl
import os
import pty as _pty
import re
import secrets
import select
import signal
import struct
import subprocess
import termios
import threading
import time
from pathlib import Path
from typing import Any

from core.audit import _audit
from core.execution import _exec_adaptive, _trunc
from core.jobs import (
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

_NAMED_JOB_START = threading.Lock()


@instrument
def sh(
    command: str,
    cwd: str = "",
    timeout_sec: int = 30,
    bg_name: str = "",
    project: str = "",
    allow_outside: bool = False,
    intent: str = "",
) -> dict[str, Any]:
    """Run a project command. Use bg_name for background execution. Long calls may be promoted automatically. Poll bg result with the returned bg_name. Destructive operations may prompt for confirmation."""
    if not command.strip():
        return {"ok": False, "error": "command is empty"}
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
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

    cmd_argv = ["/bin/zsh", "-fc", command]
    if proj_dir is not None and not allow_outside:
        sb_profile = _build_project_seatbelt(proj_dir)
        cmd_argv = ["/usr/bin/sandbox-exec", "-p", sb_profile, "/bin/zsh", "-fc", command]

    if bg_name:
        bg_name = bg_name.strip()
        if not bg_name:
            return {"ok": False, "code": "invalid_job_name", "error": "A job name cannot be blank."}
        # A second client must not spawn between checking for a name and recording its process.
        with _NAMED_JOB_START:
            bkey = _bg_storage_key(bg_name, proj_dir)
            if bkey in _BG and _bg_is_running(_BG[bkey]):
                pid = _bg_pid(_BG[bkey])
                return {
                    "ok": False,
                    "code": "job_already_running",
                    "error": f"bg process '{bg_name}' already running (pid={pid})",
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
                    start_new_session=True,
                )
            finally:
                lf.close()
            started_ts = time.time()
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
    if proj_dir is not None:
        res["project_dir"] = str(proj_dir)
    return res


@instrument
def bg(
    action: str = "list",
    name: str = "",
    tail_lines: int = 60,
    project: str = "",
    allow_outside: bool = False,
    intent: str = "",
    wait_ms: int = 0,
) -> dict[str, Any]:
    """Manage project jobs. Actions: list, status, logs, result, stop. For result, pass name and wait_ms (0-10000). Check completed and ok before relying on output."""
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
        return scope_err
    if action == "list":
        rows = []
        for k, v in list(_BG.items()):
            if not allow_outside:
                if v.get("internal") or v.get("proj_dir") != str(proj_dir):
                    continue
            running = _bg_is_running(v)
            rc = _bg_exit_code(v)
            pid = _bg_pid(v)
            rows.append(
                {
                    "name": v.get("display_name") or k,
                    "pid": pid,
                    "running": running,
                    "exit_code": rc,
                    "promoted": bool(v.get("promoted", False)),
                    "project": v.get("project", ""),
                    "log": v["log"],
                    "cmd": v["cmd"],
                }
            )
        return {"ok": True, "count": len(rows), "processes": rows}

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
        info[flag] = True
        result = _stop_job(info, disp)
        if not result.get("stopped"):
            info.pop(flag, None)
            result.setdefault("error", "任务仍在运行，未能确认停止。")
        elif dashboard and running:
            _push_project_event(
                str(info.get("proj_dir") or "__global__"),
                "user_stopped_bg_job",
                f"用户在 Dashboard/HUD 手动终止了后台任务 '{disp}'",
                bg_name=disp,
            )
        return result
    return {"ok": False, "error": f"Unknown bg action: {action} (valid: list | status | logs | result | stop)"}


def _pty_reader_loop(sess: dict[str, Any]) -> None:
    fd = sess["master_fd"]
    while not sess["closed"]:
        try:
            r, _, _ = select.select([fd], [], [], 0.15)
            if not r:
                if sess["proc"].poll() is not None:
                    break
                continue
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            text = chunk.decode("utf-8", errors="replace")
            with sess["lock"]:
                sess["buf"] = (sess["buf"] + text)[-65536:]
                sess["delta"] = (sess["delta"] + text)[-65536:]
        except OSError:
            break
    sess["closed"] = True


def _pty_storage_key(name: str, proj_dir: Path | None) -> str:
    return f"{proj_dir}::{name}" if proj_dir is not None else name


@instrument
def pty_term(
    action: str = "list",
    name: str = "main",
    command: str = "/bin/zsh -i",
    text: str = "",
    cwd: str = "",
    wait_ms: int = 250,
    sig: str = "SIGINT",
    tail_chars: int = 8000,
    project: str = "",
    allow_outside: bool = False,
    intent: str = "",
) -> dict[str, Any]:
    """Persistent interactive PTY terminal sessions scoped strictly to project='<slug>' via Seatbelt sandbox (pass allow_outside=True ONLY when explicitly requested by user): action = open | send | read | signal | list | close."""
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
        return scope_err

    if action == "list":
        rows = []
        for k, s in _PTY.items():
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
    if action != "open" and skey not in _PTY and allow_outside and name in _PTY:
        skey = name

    if action == "open":
        guard_err = _enforce_action_guard(command, project)
        if guard_err is not None:
            return guard_err
        if skey in _PTY and _PTY[skey]["proc"].poll() is None:
            return {"ok": True, "name": name, "pid": _PTY[skey]["proc"].pid, "already_running": True}
        if skey in _PTY:
            try:
                os.close(_PTY[skey]["master_fd"])
            except OSError:
                pass
            _PTY.pop(skey, None)

        if cwd:
            eff_cwd_path = _resolve_scoped_path(cwd, proj_dir)
            fence_err = _check_project_fence(eff_cwd_path, project, proj_dir, allow_outside)
            if fence_err:
                return fence_err
        elif proj_dir is not None:
            eff_cwd_path = proj_dir
        else:
            eff_cwd_path = Path.home()

        cmd_argv = ["/bin/zsh", "-fc", command]
        if proj_dir is not None and not allow_outside:
            sb_profile = _build_project_seatbelt(proj_dir)
            cmd_argv = ["/usr/bin/sandbox-exec", "-p", sb_profile, "/bin/zsh", "-fc", command]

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
        _audit("pty_term.open", f"[proj={project} outside={allow_outside}] {command}")
        sess: dict[str, Any] = {
            "proc": proc,
            "master_fd": master_fd,
            "display_name": name,
            "project": project,
            "proj_dir": str(proj_dir) if proj_dir is not None else None,
            "cwd": str(eff_cwd_path),
            "cmd": command,
            "buf": "",
            "delta": "",
            "lock": threading.Lock(),
            "closed": False,
        }
        t = threading.Thread(target=_pty_reader_loop, args=(sess,), daemon=True)
        t.start()
        _PTY[skey] = sess
        time.sleep(max(0.05, min(wait_ms / 1000.0, 5.0)))
        with sess["lock"]:
            out = sess["delta"]
            sess["delta"] = ""
        return {
            "ok": True,
            "name": name,
            "pid": proc.pid,
            "cwd": str(eff_cwd_path),
            "output": _trunc(out, tail_chars, proj_dir=proj_dir, tag=f"pty_{name}"),
        }

    if skey not in _PTY:
        return {"ok": False, "error": f"Unknown PTY session: {name}"}
    sess = _PTY[skey]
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
        os.write(sess["master_fd"], text.encode("utf-8"))
        time.sleep(max(0.05, min(wait_ms / 1000.0, 10.0)))
        with sess["lock"]:
            out = sess["delta"]
            sess["delta"] = ""
        return {
            "ok": True,
            "name": name,
            "running": sess["proc"].poll() is None,
            "output": _trunc(out, tail_chars, proj_dir=proj_dir, tag=f"pty_{name}"),
        }

    if action == "read":
        with sess["lock"]:
            out = sess["buf"][-tail_chars:]
        return {"ok": True, "name": name, "running": sess["proc"].poll() is None, "output": out}

    if action == "signal":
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
        return {
            "ok": True,
            "name": name,
            "signal": sig.upper(),
            "output": _trunc(out, tail_chars, proj_dir=proj_dir, tag=f"pty_{name}"),
        }

    if action == "close":
        sess["closed"] = True
        if _CHANNEL_CTX.get().startswith("dashboard"):
            _push_project_event(
                str(sess.get("proj_dir") or "__global__"),
                "user_closed_pty",
                f"用户在 Dashboard 手动关闭了交互终端会话 '{name}'",
                pty_name=name,
            )
        _kill_proc_group(sess["proc"], wait_sec=2.0)
        try:
            os.close(sess["master_fd"])
        except OSError:
            pass
        _PTY.pop(skey, None)
        return {"ok": True, "name": name, "closed": True}

    return {"ok": False, "error": f"Unknown pty_term action: {action}"}


def _stop_job(info: dict[str, Any], disp: str) -> dict[str, Any]:
    proc = info.get("proc")
    thr = info.get("thread")
    rpid = info.get("recovered_pid")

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
        killed = _interrupt_py_thread(thr, wait_sec=2.0)
        if killed:
            info["exit_code"] = -15
        return {
            "ok": killed,
            "name": disp,
            "stopped": killed,
            "running": thr.is_alive(),
            "exit_code": info.get("exit_code"),
            "note": "Terminated background Python thread."
            if killed
            else "Thread blocked in uninterruptible native syscall.",
        }

    if rpid:
        stopped = _terminate_recovered_group(int(rpid), info.get("process_start", ""), wait_sec=2.5)
        if not stopped:
            return {"ok": False, "stopped": False, "error": "未能确认恢复进程的身份或停止状态，请刷新后核对。"}
        _save_bg_registry()
        return {"ok": True, "name": disp, "stopped": True, "pid": int(rpid), "exit_code": None}

    return {"ok": True, "name": disp, "stopped": True, "running": False, "note": "Already finished."}
