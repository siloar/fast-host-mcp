"""Redaction and rotating local audit log."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from core import runtime as _core_runtime
from core.runtime import (
    _AUDIT_LOCK,
    _CHANNEL_CTX,
    AUDIT_BACKUPS,
    AUDIT_MAX_BYTES,
)

_REDACT_RE = re.compile(r"(Bearer\s+[A-Za-z0-9._~+/=-]+|fh_(?:at|rt)_[A-Za-z0-9_-]+)", re.IGNORECASE)


def _redact_text(s: str, max_len: int = 240) -> str:
    if not s:
        return ""
    cleaned = _REDACT_RE.sub("[REDACTED]", s)
    return cleaned[:max_len] + ("..." if len(cleaned) > max_len else "")


def _write_audit_jsonl(record: dict[str, Any]) -> None:
    try:
        payload = dict(record)
        if not payload.get("agent_id"):
            _, parsed_agent_id = _core_runtime.parse_channel(payload.get("channel"))
            if parsed_agent_id:
                payload["agent_id"] = parsed_agent_id
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        raw = line.encode("utf-8", errors="replace")
        audit_log = _core_runtime.get_audit_log_path()
        with _AUDIT_LOCK:
            audit_log.parent.mkdir(parents=True, exist_ok=True)
            if audit_log.is_file() and audit_log.stat().st_size + len(raw) > AUDIT_MAX_BYTES:
                for idx in range(AUDIT_BACKUPS - 1, 0, -1):
                    src_rot = Path(f"{audit_log}.{idx}")
                    dst_rot = Path(f"{audit_log}.{idx + 1}")
                    if src_rot.is_file():
                        os.replace(src_rot, dst_rot)
                os.replace(audit_log, Path(f"{audit_log}.1"))
            is_new = not audit_log.exists()
            with open(audit_log, "ab") as f:
                f.write(raw)
            if is_new:
                try:
                    os.chmod(audit_log, 0o600)
                except Exception:
                    pass
    except Exception:
        pass


def _audit(op: str, detail: str, **extra: Any) -> None:
    now = time.time()
    ch = _CHANNEL_CTX.get()
    rec: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
        "epoch_ms": int(now * 1000),
        "kind": "op",
        "channel": ch,
        "op": op,
        "detail": _redact_text(detail, 300),
    }
    _, parsed_agent_id = _core_runtime.parse_channel(ch)
    if parsed_agent_id:
        rec["agent_id"] = parsed_agent_id
    if extra:
        rec.update(extra)
    _write_audit_jsonl(rec)
