"""Command execution, output limits, spill files and job promotion."""

from __future__ import annotations

import codecs
import os
import re
import secrets
import subprocess
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from core.jobs import (
    _BG_REG_LOCK,
    _bg_is_running,
    _kill_proc_group,
    _save_bg_registry,
    _send_macos_banner,
    read_log_tail,
)
from core.memory import index_spill_output
from core.runtime import (
    _BG,
    BG_LOG_DIR,
    CLOUD_FG_DEADLINE_SEC,
    MAX_COMBINED_OUT,
    MAX_OUT,
    SPILL_HEAD_CHARS,
    SPILL_TAIL_CHARS,
)
from core.telemetry import _attach_live_stream
from core.workspace import _proj_event_key, _push_project_event


def _parse_pos_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


_ETAG_LOCK = threading.Lock()
_ETAG_MAX_ENTRIES = 8192
_READ_ETAGS: OrderedDict[tuple[str, str, str], str] = OrderedDict()

_SPILL_PRUNE_LOCK = threading.Lock()
_SPILL_MAX_FILES = 250

MAX_ACTIVE_BG_PER_PROJECT = _parse_pos_int_env("FAST_HOST_MAX_BG_PER_PROJECT", 24)


def _bg_project_key(proj_dir: Path | str | None, project: str = "") -> str:
    if proj_dir is not None and str(proj_dir).strip():
        try:
            return str(Path(proj_dir).expanduser().resolve())
        except OSError:
            return str(proj_dir)
    p = (project or "").strip()
    return f"proj:{p}" if p else "__global__"


def _count_active_promoted_bg_unlocked(project_key: str) -> int:
    count = 0
    for entry in _BG.values():
        if entry.get("internal") or not entry.get("promoted"):
            continue
        if not _bg_is_running(entry):
            continue
        if _bg_project_key(entry.get("proj_dir"), str(entry.get("project") or "")) == project_key:
            count += 1
    return count


def _bulkhead_busy_payload(project: str, active_bg: int, limit: int) -> dict[str, Any]:
    return {
        "ok": False,
        "code": "bulkhead_busy",
        "project": project,
        "active_bg": active_bg,
        "limit": limit,
        "error": (
            f"Project '{project or 'global'}' already has {active_bg}/{limit} active promoted background jobs. "
            "Wait for existing jobs with bg(action='result') or stop them with bg(action='stop') before spawning more."
        ),
    }


def _canon_etag_path(path: str | Path) -> str:
    if not path:
        return ""
    try:
        return str(Path(path).expanduser().resolve())
    except OSError:
        return str(path)


def check_read_etag(
    caller: str,
    path: str,
    sha256: str,
    *,
    force: bool = False,
    extra_key: str = "",
) -> bool:
    """Bounded LRU per-caller ETag dedup. Returns True iff unchanged and not forced."""
    if not sha256:
        return False
    rp = _canon_etag_path(path)
    key = (str(caller or "local"), rp, str(extra_key or ""))
    with _ETAG_LOCK:
        prev = _READ_ETAGS.get(key)
        matched = (not force) and (prev == sha256)
        _READ_ETAGS[key] = sha256
        _READ_ETAGS.move_to_end(key)
        while len(_READ_ETAGS) > _ETAG_MAX_ENTRIES:
            _READ_ETAGS.popitem(last=False)
        return matched


def invalidate_read_etag(path: str) -> None:
    """Drop all cached read ETag entries for the canonical resolved path."""
    rp = _canon_etag_path(path)
    if not rp:
        return
    with _ETAG_LOCK:
        stale = [k for k in _READ_ETAGS if k[1] == rp]
        for k in stale:
            _READ_ETAGS.pop(k, None)


def format_truncation_marker(orig_lines: int, orig_bytes: int, path: str) -> str:
    return f"[TRUNCATED: 原始 {orig_lines} 行 / {orig_bytes} bytes, 完整路径 {path}]"


def _trim_incomplete_utf8_tail(raw: bytes) -> bytes:
    """Drop an incomplete trailing UTF-8 multibyte sequence (at most 3 bytes) without altering valid bytes."""
    n = len(raw)
    if n == 0:
        return raw
    # Scan back up to 3 continuation bytes to find a potential leading byte.
    i = n - 1
    while i >= max(0, n - 4) and (raw[i] & 0xC0) == 0x80:
        i -= 1
    if i < 0:
        return raw
    lead = raw[i]
    if lead < 0x80:
        return raw
    if (lead & 0xE0) == 0xC0:
        expected = 2
    elif (lead & 0xF0) == 0xE0:
        expected = 3
    elif (lead & 0xF8) == 0xF0:
        expected = 4
    else:
        return raw
    if n - i < expected:
        return raw[:i]
    return raw


def decode_utf8_safe_slice(raw: bytes, *, final: bool = False) -> tuple[str, int]:
    """Decode UTF-8 bytes without splitting multibyte characters mid-codepoint."""
    if not raw:
        return "", 0
    if final:
        return raw.decode("utf-8", errors="replace"), len(raw)
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        text = decoder.decode(raw, final=False)
        consumed = len(raw) - len(decoder.getstate()[0])
        return text, consumed
    except UnicodeDecodeError:
        trimmed = _trim_incomplete_utf8_tail(raw)
        return trimmed.decode("utf-8", errors="replace"), len(trimmed)


def read_chunk(path: str | Path, offset_bytes: int = 0, max_bytes: int = 16384) -> dict[str, Any]:
    """Read a UTF-8 byte-bounded file chunk without splitting multibyte codepoints."""
    p = Path(path)
    if offset_bytes < 0 or max_bytes < 1:
        return {"ok": False, "code": "invalid_range", "error": "offset_bytes must be >= 0 and max_bytes >= 1"}
    if not p.is_file():
        return {"ok": False, "code": "not_a_file", "error": f"Not a file: {p}"}
    try:
        with p.open("rb") as handle:
            st = os.fstat(handle.fileno())
            size = st.st_size
            if offset_bytes >= size:
                return {
                    "ok": True,
                    "path": str(p),
                    "content": "",
                    "offset_bytes": offset_bytes,
                    "bytes": 0,
                    "size_bytes": size,
                    "next_offset": None,
                    "eof": True,
                }
            eff_offset = offset_bytes
            if eff_offset > 0:
                probe_start = max(0, eff_offset - 3)
                handle.seek(probe_start)
                probe = handle.read(eff_offset - probe_start + 1)
                rel = eff_offset - probe_start
                while rel > 0 and rel < len(probe) and (probe[rel] & 0xC0) == 0x80:
                    rel -= 1
                eff_offset = probe_start + rel
            handle.seek(eff_offset)
            want = min(max_bytes, size - eff_offset)
            raw = handle.read(want)
            eof = eff_offset + len(raw) >= size
            text, consumed = decode_utf8_safe_slice(raw, final=eof)
            if consumed == 0 and not eof:
                # max_bytes was smaller than a single multibyte codepoint (2-4 bytes): read one full codepoint.
                extra = handle.read(min(4 - len(raw), size - eff_offset - len(raw)))
                combined = raw + extra
                eof = eff_offset + len(combined) >= size
                text, consumed = decode_utf8_safe_slice(combined, final=eof)
                if consumed == 0:
                    text = combined.decode("utf-8", errors="replace")
                    consumed = len(combined)
            reached_eof = eff_offset + consumed >= size
            res: dict[str, Any] = {
                "ok": True,
                "path": str(p),
                "content": text,
                "offset_bytes": eff_offset,
                "bytes": consumed,
                "size_bytes": size,
                "next_offset": None if reached_eof else eff_offset + consumed,
                "eof": reached_eof,
            }
            if eff_offset != offset_bytes:
                res["aligned_from"] = offset_bytes
            return res
    except OSError as exc:
        return {"ok": False, "code": "read_failed", "error": str(exc)}


def _spill_output(s: str, proj_dir: Path | None, tag: str = "out", *, batch_result: bool = False) -> str:
    prefix = "batch_result" if batch_result else "spill"
    spill_dir = (proj_dir / ".scratch") if proj_dir is not None else (BG_LOG_DIR / "spill")
    try:
        spill_dir.mkdir(parents=True, exist_ok=True)
        safe_tag = re.sub(r"[^a-zA-Z0-9_-]+", "_", tag or "out").strip("_")[:24] or "out"
        fname = f"{prefix}_{int(time.time() * 1000)}_{secrets.token_hex(8)}_{safe_tag}.log"
        fpath = spill_dir / fname
        fpath.write_text(s, encoding="utf-8", errors="replace")
        with _SPILL_PRUNE_LOCK:
            stamped: list[tuple[int, str, Path]] = []
            for p in spill_dir.glob(f"{prefix}_*.log"):
                try:
                    st = p.stat()
                except (FileNotFoundError, OSError):
                    continue
                stamped.append((st.st_mtime_ns, p.name, p))
            if len(stamped) > _SPILL_MAX_FILES:
                stamped.sort(key=lambda item: (item[0], item[1]))
                excess = len(stamped) - _SPILL_MAX_FILES
                removed = 0
                for _, _, old in stamped:
                    if removed >= excess:
                        break
                    if old == fpath:
                        continue
                    try:
                        old.unlink(missing_ok=True)
                        removed += 1
                    except (FileNotFoundError, OSError):
                        pass
        if proj_dir is not None:
            return f".scratch/{fname}"
        return str(fpath)
    except Exception:
        return ""


def _trunc_with_meta(
    s: str,
    limit: int | None = MAX_OUT,
    proj_dir: Path | None = None,
    tag: str = "out",
    spill: bool = True,
) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(s, str):
        s = "" if s is None else str(s)
    eff_limit = MAX_OUT if limit is None else max(1, int(limit))
    if len(s) <= eff_limit:
        return s, None
    if spill and eff_limit >= SPILL_HEAD_CHARS + SPILL_TAIL_CHARS:
        head_n = SPILL_HEAD_CHARS
        tail_n = SPILL_TAIL_CHARS
    elif spill:
        head_n = min(SPILL_HEAD_CHARS, max(1, int(eff_limit * 0.55)))
        tail_n = min(SPILL_TAIL_CHARS, max(1, int(eff_limit * 0.35)))
    else:
        head_n = max(1, int(eff_limit * 0.60))
        tail_n = max(1, int(eff_limit * 0.30))
    if head_n + tail_n >= len(s):
        return s, None
    omitted = len(s) - head_n - tail_n
    total_lines = s.count("\n") + 1
    spill_path = _spill_output(s, proj_dir, tag) if spill else ""
    if spill_path:
        out_id = Path(spill_path).stem
        indexed_chunks = index_spill_output(
            out_id,
            spill_path,
            s,
            project=proj_dir.name if proj_dir else "",
            label=tag,
        )
        preview = (
            f"{s[:head_n]}\n"
            f"... [truncated {omitted} chars; spilled to {spill_path} (out_id={out_id}); "
            f"search with fs(action='output_search', target='{out_id}', pattern='<query>')] ...\n"
            f"{s[-tail_n:]}"
        )
        meta: dict[str, Any] = {
            "spilled": True,
            "out_id": out_id,
            "path": spill_path,
            "total_chars": len(s),
            "omitted_chars": omitted,
            "total_lines": total_lines,
            "indexed_chunks": indexed_chunks,
        }
        return preview, meta
    preview = (
        f"{s[:head_n]}\n"
        f"... [truncated {omitted} of {len(s)} chars ({total_lines} lines total); "
        f"narrow query or filter output to view middle lines] ...\n"
        f"{s[-tail_n:]}"
    )
    return preview, None


def _trunc(
    s: str,
    limit: int | None = MAX_OUT,
    proj_dir: Path | None = None,
    tag: str = "out",
    spill: bool = True,
    *,
    label: str | None = None,
) -> str:
    preview, _ = _trunc_with_meta(s, limit=limit, proj_dir=proj_dir, tag=label or tag, spill=spill)
    return preview


def cap_payload_text(
    text: str,
    label: str = "out",
    proj_dir: Path | None = None,
    limit: int = 16_000,
) -> tuple[str, dict[str, Any] | None]:
    """Cap oversized tool payloads, spilling + FTS5-indexing when above limit."""
    return _trunc_with_meta(text, limit=limit, proj_dir=proj_dir, tag=label, spill=True)


def _cap_streams(
    raw_out: str,
    raw_err: str,
    proj_dir: Path | None,
    tag: str,
    *,
    structured_stdout: bool = False,
    rc: int = 0,
) -> tuple[str, str]:
    """Enforce both per-stream MAX_OUT and combined MAX_COMBINED_OUT inline budgets."""
    if structured_stdout and rc == 0:
        return raw_out, _trunc(raw_err, MAX_OUT, proj_dir=proj_dir, tag=f"{tag}_err")
    out_lim = MAX_OUT
    err_lim = MAX_OUT
    est_spilled = SPILL_HEAD_CHARS + SPILL_TAIL_CHARS + 260
    est_out = est_spilled if len(raw_out) > out_lim else len(raw_out)
    est_err = est_spilled if len(raw_err) > err_lim else len(raw_err)
    if est_out + est_err > MAX_COMBINED_OUT:
        half = MAX_COMBINED_OUT // 2
        if len(raw_out) > half and len(raw_err) > half:
            out_lim = min(out_lim, half)
            err_lim = min(err_lim, half)
        elif len(raw_out) >= len(raw_err):
            out_lim = min(out_lim, max(2_000, MAX_COMBINED_OUT - min(len(raw_err), half)))
        else:
            err_lim = min(err_lim, max(2_000, MAX_COMBINED_OUT - min(len(raw_out), half)))
    out_s = _trunc(raw_out, out_lim, proj_dir=proj_dir, tag=f"{tag}_out")
    err_s = _trunc(raw_err, err_lim, proj_dir=proj_dir, tag=f"{tag}_err")
    if len(out_s) + len(err_s) > MAX_COMBINED_OUT:
        over = len(out_s) + len(err_s) - MAX_COMBINED_OUT
        if len(out_s) >= len(err_s):
            out_s = _trunc(out_s, max(1_000, len(out_s) - over), proj_dir=proj_dir, tag=f"{tag}_out", spill=False)
        else:
            err_s = _trunc(err_s, max(1_000, len(err_s) - over), proj_dir=proj_dir, tag=f"{tag}_err", spill=False)
    return out_s, err_s


# Structured stdout is transport data. Only trim text after parsing it.
MAX_STRUCTURED_BYTES = 16 * 1024 * 1024


def _subproc_platform_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env = dict(os.environ)
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        return {"creationflags": flags, "env": env}
    return {"start_new_session": True}


def _oversized(path: str) -> dict[str, Any]:
    return {
        "ok": False,
        "code": "structured_output_too_large",
        "error": "Structured output exceeds 16 MiB. Narrow the request.",
        "log_path": path,
    }


def _exec(
    cmd: list[str],
    cwd: str | None = None,
    timeout_sec: int = 30,
    input_text: str | None = None,
    proj_dir: Path | None = None,
    tag: str = "exec",
    structured_stdout: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    kw: dict[str, Any] = {"input": input_text} if input_text is not None else {"stdin": subprocess.DEVNULL}
    try:
        p = subprocess.run(
            cmd,
            cwd=str(Path(cwd).expanduser().resolve()) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1, min(timeout_sec, 600)),
            **_subproc_platform_kwargs(),
            **kw,
        )
        if structured_stdout and p.returncode == 0 and len(p.stdout.encode("utf-8")) > MAX_STRUCTURED_BYTES:
            return _oversized(_spill_output(p.stdout, proj_dir, tag))
        out_s, err_s = _cap_streams(
            p.stdout,
            p.stderr,
            proj_dir,
            tag,
            structured_stdout=structured_stdout,
            rc=p.returncode,
        )
        return {
            "ok": p.returncode == 0,
            "exit_code": p.returncode,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "stdout": out_s,
            "stderr": err_s,
        }
    except subprocess.TimeoutExpired as e:
        raw_out = e.stdout if isinstance(e.stdout, str) else ""
        raw_err = e.stderr if isinstance(e.stderr, str) else f"Timed out after {timeout_sec}s"
        out_s, err_s = _cap_streams(raw_out, raw_err, proj_dir, tag, rc=-1)
        return {
            "ok": False,
            "exit_code": -1,
            "timeout": True,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "stdout": out_s,
            "stderr": err_s,
        }
    except Exception as e:
        return {"ok": False, "exit_code": -1, "error": f"{type(e).__name__}: {e}"}


def _exec_adaptive(
    cmd: list[str],
    cwd: str | None = None,
    timeout_sec: int = 30,
    input_text: str | None = None,
    fg_deadline_sec: float = CLOUD_FG_DEADLINE_SEC,
    proj_dir: Path | None = None,
    project: str = "",
    label: str = "cmd",
    merge_stderr: bool = False,
    structured_stdout: bool = False,
    result_kind: str = "text",
) -> dict[str, Any]:
    t0 = time.perf_counter()
    eff_timeout = max(1, min(int(timeout_sec), 600))
    project_key = _bg_project_key(proj_dir, project)
    bg_cap = max(1, int(MAX_ACTIVE_BG_PER_PROJECT))
    with _BG_REG_LOCK:
        active_bg = _count_active_promoted_bg_unlocked(project_key)
    if active_bg >= bg_cap:
        return _bulkhead_busy_payload(project, active_bg, bg_cap)
    scratch_dir = (proj_dir / ".scratch") if proj_dir is not None else BG_LOG_DIR
    scratch_dir.mkdir(parents=True, exist_ok=True)
    job_id = f"job_{int(time.time())}_{secrets.token_hex(3)}"
    out_file = scratch_dir / f"{job_id}.out.log"
    err_file = scratch_dir / f"{job_id}.err.log"
    eff_cwd = str(Path(cwd).expanduser().resolve()) if cwd else None

    try:
        out_fh = open(out_file, "wb")
        err_fh = None if merge_stderr else open(err_file, "wb")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=eff_cwd,
                stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                stdout=out_fh,
                stderr=out_fh if merge_stderr else err_fh,
                **_subproc_platform_kwargs(),
            )
        finally:
            out_fh.close()
            if err_fh is not None:
                err_fh.close()
        _attach_live_stream(log_path=str(out_file))

        if input_text is not None and proc.stdin is not None:
            stdin_pipe = proc.stdin
            payload_bytes = input_text.encode("utf-8", errors="replace")

            def _feed_stdin() -> None:
                try:
                    stdin_pipe.write(payload_bytes)
                except Exception:
                    pass
                finally:
                    try:
                        stdin_pipe.close()
                    except Exception:
                        pass

            threading.Thread(target=_feed_stdin, daemon=True).start()

        wait_cap = min(float(eff_timeout), float(fg_deadline_sec))
        try:
            rc = proc.wait(timeout=wait_cap)
            if structured_stdout and rc == 0 and out_file.stat().st_size > MAX_STRUCTURED_BYTES:
                try:
                    err_file.unlink(missing_ok=True)
                except OSError:
                    pass
                return _oversized(str(out_file))
            raw_out = out_file.read_text(encoding="utf-8", errors="replace") if out_file.is_file() else ""
            raw_err = err_file.read_text(encoding="utf-8", errors="replace") if err_file.is_file() else ""
            for _f in (out_file, err_file):
                try:
                    _f.unlink(missing_ok=True)
                except OSError:
                    pass
            out_s, err_s = _cap_streams(
                raw_out,
                raw_err,
                proj_dir,
                label,
                structured_stdout=structured_stdout,
                rc=rc,
            )
            return {
                "ok": rc == 0,
                "exit_code": rc,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "stdout": out_s,
                "stderr": err_s,
            }
        except subprocess.TimeoutExpired:
            if eff_timeout <= fg_deadline_sec:
                _kill_proc_group(proc)
                raw_out = out_file.read_text(encoding="utf-8", errors="replace") if out_file.is_file() else ""
                raw_err = err_file.read_text(encoding="utf-8", errors="replace") if err_file.is_file() else ""
                for _f in (out_file, err_file):
                    try:
                        _f.unlink(missing_ok=True)
                    except OSError:
                        pass
                out_s, err_s = _cap_streams(
                    raw_out,
                    raw_err or f"Timed out after {eff_timeout}s",
                    proj_dir,
                    label,
                    rc=-1,
                )
                return {
                    "ok": False,
                    "exit_code": -1,
                    "timeout": True,
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "stdout": out_s,
                    "stderr": err_s,
                }

            promoted_rejected: dict[str, Any] | None = None
            with _BG_REG_LOCK:
                cur_active_bg = _count_active_promoted_bg_unlocked(project_key)
                if cur_active_bg >= bg_cap:
                    promoted_rejected = _bulkhead_busy_payload(project, cur_active_bg, bg_cap)
                else:
                    _BG[job_id] = {
                        "proc": proc,
                        "display_name": job_id,
                        "log": str(out_file),
                        "err_log": "" if merge_stderr else str(err_file),
                        "cmd": label,
                        "file": None,
                        "project": project,
                        "proj_dir": str(proj_dir) if proj_dir is not None else None,
                        "result_kind": result_kind,
                        "started_at": time.time() - (time.perf_counter() - t0),
                        "promoted": True,
                    }
            if promoted_rejected is not None:
                _kill_proc_group(proc)
                for _f in (out_file, err_file):
                    try:
                        _f.unlink(missing_ok=True)
                    except OSError:
                        pass
                return promoted_rejected
            _save_bg_registry()

            def _watchdog() -> None:
                rem = max(1.0, float(eff_timeout) - (time.perf_counter() - t0))
                timed_out = False
                try:
                    proc.wait(timeout=rem)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    with _BG_REG_LOCK:
                        ent = _BG.get(job_id)
                        if ent is not None:
                            ent["timed_out"] = True
                    _kill_proc_group(proc)
                    try:
                        with open(err_file, "a", encoding="utf-8") as ef:
                            ef.write(f"\n[Timed out after {eff_timeout}s]\n")
                    except Exception:
                        pass
                with _BG_REG_LOCK:
                    ent = _BG.get(job_id)
                    if ent is not None:
                        ent["duration_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    started_at = float(ent.get("started_at", time.time())) if ent is not None else time.time()
                _save_bg_registry()
                el = round(time.time() - started_at, 1)
                rc_final = proc.poll()
                p_tag = project or "global"
                ok_bg = bool(not timed_out and rc_final == 0)
                if ok_bg and result_kind != "text":
                    # A successful process exit does not assert that its JSON reports success.
                    _send_macos_banner("Fast Host MCP 后台进程已退出", label, f"[{p_tag}] {job_id} · 请读取结果")
                    _push_project_event(
                        _proj_event_key(proj_dir),
                        "bg_result_ready",
                        f"后台进程 '{job_id}' 已退出，请用 bg(action='result', name='{job_id}') 查看结果。",
                        bg_name=job_id,
                        exit_code=0,
                        elapsed_sec=el,
                        log_path=str(out_file),
                    )
                elif ok_bg:
                    _send_macos_banner("✅ Fast Host MCP 后台任务完成", label, f"[{p_tag}] {job_id} ({el}s)")
                    _push_project_event(
                        _proj_event_key(proj_dir),
                        "bg_job_finished",
                        f"后台任务 '{job_id}' ({label}) 已完成 (exit=0, {el}s)",
                        bg_name=job_id,
                        ok=True,
                        exit_code=0,
                        elapsed_sec=el,
                        log_path=str(out_file),
                    )
                else:
                    reason = f"超时 {eff_timeout}s" if timed_out else f"exit={rc_final}"
                    _send_macos_banner("⚠️ Fast Host MCP 后台任务结束", label, f"[{p_tag}] {reason} ({el}s)")
                    _push_project_event(
                        _proj_event_key(proj_dir),
                        "bg_job_finished",
                        f"后台任务 '{job_id}' ({label}) 已结束 ({reason}, {el}s)",
                        bg_name=job_id,
                        ok=False,
                        exit_code=rc_final,
                        elapsed_sec=el,
                        log_path=str(out_file),
                    )

            threading.Thread(target=_watchdog, daemon=True).start()
            part_out = read_log_tail(out_file)
            part_err = read_log_tail(err_file)
            proj_arg = f", project={project!r}" if project else ", allow_outside=True"
            return {
                "ok": True,
                "status": "running_in_background",
                "promoted_to_bg": True,
                "completed": False,
                "result_kind": result_kind,
                "bg_name": job_id,
                "pid": proc.pid,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "partial_stdout": _trunc(part_out, 8000, proj_dir=proj_dir, tag=f"{job_id}_part", spill=False),
                "partial_stderr": _trunc(part_err, 4000, proj_dir=proj_dir, tag=f"{job_id}_err", spill=False),
                "log_path": str(out_file),
                "err_log_path": str(err_file),
                "note": (
                    f"Command exceeded {fg_deadline_sec:.0f}s foreground wait limit and continues in background as '{job_id}' "
                    f"(timeout cap {eff_timeout}s). Use bg(action='result', wait_ms=3000, name='{job_id}'{proj_arg}) "
                    f"or stop with bg(action='stop', name='{job_id}'{proj_arg})."
                ),
            }
    except Exception as e:
        out_file.unlink(missing_ok=True)
        err_file.unlink(missing_ok=True)
        return {"ok": False, "exit_code": -1, "error": f"{type(e).__name__}: {e}"}
