"""Redaction and rotating local audit log."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from core.runtime import (
    _AUDIT_LOCK,
    _CHANNEL_CTX,
    AUDIT_BACKUPS,
    AUDIT_LOG,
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
        line = json.dumps(record, ensure_ascii=False) + "\n"
        raw = line.encode("utf-8", errors="replace")
        with _AUDIT_LOCK:
            if AUDIT_LOG.is_file() and AUDIT_LOG.stat().st_size + len(raw) > AUDIT_MAX_BYTES:
                for idx in range(AUDIT_BACKUPS - 1, 0, -1):
                    src_rot = Path(f"{AUDIT_LOG}.{idx}")
                    dst_rot = Path(f"{AUDIT_LOG}.{idx + 1}")
                    if src_rot.is_file():
                        os.replace(src_rot, dst_rot)
                os.replace(AUDIT_LOG, Path(f"{AUDIT_LOG}.1"))
            is_new = not AUDIT_LOG.exists()
            with open(AUDIT_LOG, "ab") as f:
                f.write(raw)
            if is_new:
                try:
                    os.chmod(AUDIT_LOG, 0o600)
                except Exception:
                    pass
    except Exception:
        pass


def _audit(op: str, detail: str, **extra: Any) -> None:
    now = time.time()
    rec: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
        "epoch_ms": int(now * 1000),
        "kind": "op",
        "channel": _CHANNEL_CTX.get(),
        "op": op,
        "detail": _redact_text(detail, 300),
    }
    if extra:
        rec.update(extra)
    _write_audit_jsonl(rec)
