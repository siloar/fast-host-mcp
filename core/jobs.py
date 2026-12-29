"""Background process lifecycle, persistence and cancellation."""

from __future__ import annotations

import ctypes as _ctypes
import json
import os
import secrets
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from core.runtime import _BG, BG_LOG_DIR, BG_MAX_FINISHED


def read_log_tail(path: Path, limit: int = 65536) -> str:
    """Bound polling cost even for a large, actively growing log without splitting UTF-8 chars."""
    try:
        if not path.is_file():
            return ""
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            start = max(0, size - limit)
            handle.seek(start)
            raw = handle.read(limit)
            if start > 0 and raw:
                skip = 0
                while skip < min(3, len(raw)) and (raw[skip] & 0xC0) == 0x80:
                    skip += 1
                if skip:
                    raw = raw[skip:]
            if start + len(raw) < size and raw:
                n = len(raw)
                i = n - 1
                while i >= max(0, n - 4) and (raw[i] & 0xC0) == 0x80:
                    i -= 1
                if i >= 0:
                    lead = raw[i]
                    if (lead & 0xE0) == 0xC0 and n - i < 2:
                        raw = raw[:i]
                    elif (lead & 0xF0) == 0xE0 and n - i < 3:
                        raw = raw[:i]
                    elif (lead & 0xF8) == 0xF0 and n - i < 4:
                        raw = raw[:i]
            return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _interrupt_py_thread(
    thr: threading.Thread,
    wait_sec: float = 1.5,
    *,
    stop_fn: Any = None,
) -> bool:
    if not thr.is_alive():
        return True
    if callable(stop_fn):
        try:
            stop_fn()
        except Exception:
            pass
        thr.join(timeout=max(0.2, wait_sec))
        if not thr.is_alive():
            return True
    tid = thr.ident
    if not tid:
        return False
    try:
        fn = getattr(_ctypes.pythonapi, "PyThreadState_SetAsyncExc")
        fn.argtypes = [_ctypes.c_ulong, _ctypes.py_object]
        fn.restype = _ctypes.c_int
        cnt = fn(_ctypes.c_ulong(tid), _ctypes.py_object(SystemExit))
        if cnt > 1:
            fn(_ctypes.c_ulong(tid), None)
            return False
    except Exception:
        return False
    thr.join(timeout=max(0.2, wait_sec))
    return not thr.is_alive()


_BG_REGISTRY_FILE = BG_LOG_DIR / "bg_registry.json"
_BG_REG_LOCK = threading.RLock()


def _prune_bg_registry_unlocked(max_finished: int = BG_MAX_FINISHED) -> int:
    limit = max(0, int(max_finished))
    finished: list[tuple[float, int, str]] = []
    for idx, (k, v) in enumerate(list(_BG.items())):
        if _bg_is_running(v):
            continue
        started = float(v.get("started_at") or 0.0)
        dur_sec = float(v.get("duration_ms") or 0.0) / 1000.0
        fin_ts = float(v.get("finished_at") or (started + dur_sec))
        finished.append((fin_ts, idx, k))
    if len(finished) <= limit:
        return 0
    finished.sort(key=lambda item: (item[0], item[1]))
    to_remove = finished[: len(finished) - limit]
    evicted = 0
    for _, _, k in to_remove:
        if _BG.pop(k, None) is not None:
            evicted += 1
    return evicted


def prune_bg_registry(max_finished: int = BG_MAX_FINISHED) -> int:
    """Keep all running jobs and at most the newest max_finished finished entries in _BG."""
    with _BG_REG_LOCK:
        return _prune_bg_registry_unlocked(max_finished)


def _win_proc_times_and_alive(pid: int) -> tuple[bool, str]:
    if pid <= 4:
        return False, ""
    try:
        k32 = _ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False, ""
        try:
            exit_code = _ctypes.c_ulong(0)
            alive = bool(k32.GetExitCodeProcess(h, _ctypes.byref(exit_code)) and exit_code.value == 259)
            ct = _ctypes.c_uint64(0)
            et = _ctypes.c_uint64(0)
            kt = _ctypes.c_uint64(0)
            ut = _ctypes.c_uint64(0)
            ok_t = bool(
                k32.GetProcessTimes(h, _ctypes.byref(ct), _ctypes.byref(et), _ctypes.byref(kt), _ctypes.byref(ut))
            )
            return alive, (str(ct.value) if ok_t and ct.value else "")
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False, ""


def _win_taskkill_tree(pid: int) -> None:
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            timeout=4,
            check=False,
        )
    except Exception:
        pass


def _process_start(pid: int) -> str:
    """Stable across exec and service restarts. Never adopt an unverifiable PID."""
    if os.name == "nt":
        return _win_proc_times_and_alive(pid)[1]
    if pid <= 1:
        return ""
    try:
        result = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=1,
            env={"LC_ALL": "C", "TZ": "UTC"},
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _recovered_pid_alive(pid: int) -> bool:
    if os.name == "nt":
        return _win_proc_times_and_alive(pid)[0]
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return os.getpgid(pid) == pid
    except OSError:
        return False


def _bg_pid(info: dict[str, Any]) -> int:
    proc = info.get("proc")
    if proc is not None:
        return int(proc.pid)
    rpid = info.get("recovered_pid")
    if rpid:
        return int(rpid)
    return os.getpid()


def _bg_is_running(info: dict[str, Any]) -> bool:
    proc = info.get("proc")
    if proc is not None:
        return proc.poll() is None
    thr = info.get("thread")
    if thr is not None:
        return thr.is_alive()
    rpid = info.get("recovered_pid")
    if rpid:
        return _recovered_pid_alive(int(rpid))
    return False


def _bg_exit_code(info: dict[str, Any]) -> int | None:
    proc = info.get("proc")
    if proc is not None:
        return proc.poll()
    return info.get("exit_code")


def _save_bg_registry() -> None:
    with _BG_REG_LOCK:
        _prune_bg_registry_unlocked(BG_MAX_FINISHED)
        serializable: dict[str, dict[str, Any]] = {}
        for k, v in list(_BG.items()):
            if v.get("internal") or v.get("thread") is not None:
                continue
            if not _bg_is_running(v):
                continue
            pid = _bg_pid(v)
            if not v.get("process_start") and v.get("proc") is not None:
                v["process_start"] = _process_start(pid)
            if not v.get("process_start"):
                continue
            serializable[k] = {
                "pid": pid,
                "process_start": v["process_start"],
                "display_name": v.get("display_name") or k,
                "log": v.get("log", ""),
                "err_log": v.get("err_log", ""),
                "cmd": v.get("cmd", ""),
                "project": v.get("project", ""),
                "proj_dir": v.get("proj_dir"),
                "started_at": v.get("started_at", time.time()),
                "promoted": bool(v.get("promoted", False)),
                "result_kind": v.get("result_kind", "text"),
            }
        tmp_path: str | None = None
        try:
            _BG_REGISTRY_FILE.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(serializable, ensure_ascii=False, indent=2)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=_BG_REGISTRY_FILE.parent,
                prefix=f".{_BG_REGISTRY_FILE.name}.",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = tf.name
                tf.write(payload)
                tf.flush()
            os.replace(tmp_path, _BG_REGISTRY_FILE)
            tmp_path = None
        except Exception:
            pass
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def _load_bg_registry() -> int:
    with _BG_REG_LOCK:
        if not _BG_REGISTRY_FILE.is_file():
            return 0
        adopted = 0
        try:
            data = json.loads(_BG_REGISTRY_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return 0
            for k, rec in data.items():
                if not isinstance(rec, dict) or k in _BG:
                    continue
                pid = int(rec.get("pid") or 0)
                if (
                    not rec.get("process_start")
                    or not _recovered_pid_alive(pid)
                    or _process_start(pid) != rec["process_start"]
                ):
                    continue
                _BG[k] = {
                    "proc": None,
                    "recovered_pid": pid,
                    "process_start": rec["process_start"],
                    "display_name": rec.get("display_name") or k,
                    "log": rec.get("log", ""),
                    "err_log": rec.get("err_log", ""),
                    "cmd": rec.get("cmd", ""),
                    "file": None,
                    "project": rec.get("project", ""),
                    "proj_dir": rec.get("proj_dir"),
                    "started_at": float(rec.get("started_at") or time.time()),
                    "promoted": bool(rec.get("promoted", False)),
                    "result_kind": rec.get("result_kind", "text"),
                    "exit_code": None,
                }
                adopted += 1
        except Exception:
            return 0
        if adopted:
            _save_bg_registry()
        return adopted


def _terminate_recovered_group(pid: int, process_start: str, wait_sec: float = 1.5) -> bool:
    if not process_start or not _recovered_pid_alive(pid) or _process_start(pid) != process_start:
        return False
    if os.name == "nt":
        _win_taskkill_tree(pid)
        time.sleep(0.15)
        return not _recovered_pid_alive(pid)
    try:
        os.killpg(pid, signal.SIGTERM)
    except Exception:
        pass
    deadline = time.time() + max(0.2, wait_sec)
    while time.time() < deadline and _recovered_pid_alive(pid):
        time.sleep(0.1)
    if _recovered_pid_alive(pid):
        if _process_start(pid) != process_start:
            return False
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        time.sleep(0.05)
    return not _recovered_pid_alive(pid)


def _kill_proc_group(proc: subprocess.Popen[Any], wait_sec: float = 0.6) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        _win_taskkill_tree(proc.pid)
        try:
            proc.wait(timeout=wait_sec)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=wait_sec)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=0.5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _send_macos_banner(title: str, message: str, subtitle: str = "") -> None:
    if os.name == "nt":
        return
    try:
        t_js = json.dumps(title[:80], ensure_ascii=False)
        m_js = json.dumps(" ".join(message.split())[:140], ensure_ascii=False)
        if subtitle:
            s_js = json.dumps(subtitle[:80], ensure_ascii=False)
            sc = f"display notification {m_js} with title {t_js} subtitle {s_js}"
        else:
            sc = f"display notification {m_js} with title {t_js}"

        def deliver() -> None:
            try:
                # Wait off the task thread and reap osascript even if notification delivery stalls.
                subprocess.run(
                    ["/usr/bin/osascript", "-e", sc],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass

        threading.Thread(target=deliver, name="fast-host-banner", daemon=True).start()
    except Exception:
        pass


def _bg_storage_key(bg_name: str, proj_dir: Path | None) -> str:
    # Named jobs are project scoped even when their names start with job_.
    # Lookups fall back to the raw key for promoted jobs and old registry entries.
    if proj_dir is None:
        return bg_name
    return f"{proj_dir}::{bg_name}"


def _lookup_bg_entry(
    name: str, proj_dir: Path | None, allow_outside: bool
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    if not name or not name.strip():
        return None, None, {"ok": False, "error": "'name' (background job name or job_id) is required"}
    nm = name.strip()
    cand_keys = []
    if proj_dir is not None:
        cand_keys.append(_bg_storage_key(nm, proj_dir))
    if nm not in cand_keys:
        cand_keys.append(nm)
    with _BG_REG_LOCK:
        for ck in cand_keys:
            if ck in _BG:
                info = _BG[ck]
                if not allow_outside:
                    if info.get("internal"):
                        return (
                            None,
                            None,
                            {
                                "ok": False,
                                "code": "project_scope_fence",
                                "error": f"System daemon '{nm}' is outside project scope.",
                            },
                        )
                    owner_pd = info.get("proj_dir")
                    if owner_pd != (str(proj_dir) if proj_dir is not None else None):
                        return (
                            None,
                            None,
                            {
                                "ok": False,
                                "code": "project_scope_fence",
                                "error": f"Background job '{nm}' belongs to another project scope and cannot be accessed with allow_outside=False.",
                            },
                        )
                return ck, info, None
    return None, None, {"ok": False, "error": f"Unknown bg process: {nm}"}


def job_instance(info: dict[str, Any]) -> str:
    """A reused job name or a restarted server must invalidate an old stop button."""
    with _BG_REG_LOCK:
        return info.get("instance_id") or info.setdefault("instance_id", secrets.token_hex(16))


def find_running_instance(instance: str):
    if instance:
        with _BG_REG_LOCK:
            for key, job in list(_BG.items()):
                if (
                    not job.get("internal")
                    and job.get("instance_id") == instance
                    and _bg_is_running(job)
                    and _BG.get(key) is job
                ):
                    return key, job
    return None, None
