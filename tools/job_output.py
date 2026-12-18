"""Shared decoding for inline results and outputs retrieved after promotion."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from core import execution
from core.jobs import _bg_exit_code, _bg_is_running, read_log_tail


def decode_output(raw: str, kind: str, proj_dir: Path | None, ms: float | None, *, label: str = "") -> dict[str, Any]:
    if kind == "cua":
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            return {"ok": False, "code": "invalid_cua_output", "error": str(exc)}
        ok = not (isinstance(payload, dict) and (payload.get("ok") is False or payload.get("isError") is True))
        return {"ok": ok, "tool": label.removeprefix("cua:"), "ms": ms, "result": payload}
    # Custom scripts opt in to one final JSON object. Never treat a previous
    # success line as proof that a later, invalid return succeeded.
    lines = [ln for ln in raw.rstrip().split("\n") if ln.strip()]
    if kind == "nodejs_json":
        while lines and re.match(r'^\[\d+\s+"', lines[-1].strip()) and lines[-1].strip().endswith("]"):
            lines.pop()
        lines = lines[-1:]
    for line in reversed(lines):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value.get("ok"), bool):
            continue
        if kind == "nodejs_json":
            out = {"ok": value["ok"], "result": value, "ms": ms}
            if not value["ok"]:
                out.update(code="script_failed", error=str(value.get("error") or "Script returned ok=false")[:1024])
            return out
        if "snapshot" in value:
            value["snapshot"] = execution._trunc(str(value["snapshot"]), 18000, proj_dir=proj_dir, tag="ego_snap")
        value["ms"] = ms
        return value
    return {
        "ok": False,
        "code": "invalid_browser_output",
        "error": "Expected a complete JSON object with boolean ok",
        "output": execution._trunc(raw, 2000, proj_dir=proj_dir, tag="ego_invalid"),
    }


def job_result(info: dict[str, Any], name: str, wait_ms: int) -> dict[str, Any]:
    """A bounded wait for completion. Never restart the command."""
    if not 0 <= wait_ms <= 10000:
        return {"ok": False, "code": "invalid_wait", "error": "wait_ms must be between 0 and 10000"}
    deadline = time.monotonic() + wait_ms / 1000
    while _bg_is_running(info):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"ok": True, "name": name, "status": "running", "completed": False, "running": True}
        time.sleep(min(remaining, 0.05))

    rc = _bg_exit_code(info)
    path = Path(info.get("log") or "")
    err_path = Path(info.get("err_log") or "")
    result = {
        "name": name,
        "exit_code": rc,
        "completed": True,
        "running": False,
        "log_path": str(path),
        "err_log_path": info.get("err_log") or "",
    }
    if rc != 0 or info.get("timed_out"):
        status = "failed"
        if info.get("timed_out"):
            status = "timed_out"
        elif info.get("stopped_by_agent") or info.get("stopped_by_dashboard"):
            status = "stopped"
        elif rc is None:
            status = "unknown"
        return {
            **result,
            "ok": False,
            "code": f"job_{status}",
            "status": status,
            "error": f"Job {status}, exit={rc}",
            "stderr": read_log_tail(err_path, 8192),
            "stdout": read_log_tail(path, 8192),
        }
    kind = info.get("result_kind") or "text"
    if not path.is_file():
        return {
            **result,
            "ok": False,
            "code": "result_unavailable",
            "status": "unavailable",
            "error": "Output file missing",
        }
    if kind == "text":
        return {
            **result,
            "ok": True,
            "status": "succeeded",
            "stdout_tail": read_log_tail(path, 16384),
            "stderr_tail": read_log_tail(err_path, 8192),
        }
    if kind not in {"browser", "nodejs_json", "cua"}:
        return {
            **result,
            "ok": False,
            "status": "unavailable",
            "code": "unknown_result_kind",
            "error": "Unrecognized output type",
        }
    try:
        with path.open("rb") as handle:
            raw = handle.read(execution.MAX_STRUCTURED_BYTES + 1)
    except OSError as exc:
        return {**result, "ok": False, "code": "result_unavailable", "status": "unavailable", "error": str(exc)}
    if len(raw) > execution.MAX_STRUCTURED_BYTES:
        return {**result, **execution._oversized(str(path)), "status": "unavailable"}
    root = Path(info["proj_dir"]) if info.get("proj_dir") else None
    elapsed = info.get("duration_ms")
    parsed = decode_output(raw.decode("utf-8", errors="replace"), kind, root, elapsed, label=info.get("cmd", ""))
    value = {**result, "ok": parsed["ok"], "status": "succeeded" if parsed["ok"] else "failed", "result": parsed}
    if kind in {"nodejs_json", "cua"} and "result" in parsed:
        value["result"] = parsed["result"]
    if not parsed["ok"]:
        value.update(
            code=parsed.get("code") or "job_result_error", error=parsed.get("error") or "Tool returned an error"
        )
    return value
