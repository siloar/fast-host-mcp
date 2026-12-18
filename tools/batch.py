"""Batch dispatch and list of tools available inside a batch."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any

from mcp.types import TextContent
from pydantic import Field, ValidationError, validate_call

from core.execution import _spill_output
from core.operations import run_once
from core.runtime import _CHANNEL_CTX
from core.telemetry import instrument
from core.workspace import _resolve_project_dir
from tools.browser import ego
from tools.desktop import cua, gui, sys_info
from tools.filesystem import fs
from tools.python_repl import py
from tools.shell import bg, pty_term, sh

_TOOLS = {
    fn.__name__: validate_call(fn, config={"strict": True})
    for fn in (sh, py, fs, cua, ego, gui, bg, sys_info, pty_term)
}


def _invoke(item: dict[str, Any]) -> dict[str, Any]:
    name, arguments = item.get("tool"), item.get("args", {})
    if not isinstance(name, str) or name not in _TOOLS:
        return {"ok": False, "code": "unknown_tool", "error": f"Unknown tool: {name}"}
    if not isinstance(arguments, dict):
        return {"ok": False, "code": "invalid_arguments", "error": "args must be an object"}
    token = _CHANNEL_CTX.set(_CHANNEL_CTX.get().split(":", 1)[0] + ":batch")
    try:
        result = _TOOLS[name](**arguments)
        if isinstance(result, list):
            meta = next(x.text for x in result if isinstance(x, TextContent))
            result = json.loads(meta)
            result.update(image_attached=False, note="Call directly for inline ImageContent")
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            return {"ok": False, "code": "invalid_result", "error": "Tool returned no status"}
        return result
    except ValidationError as exc:
        return {"ok": False, "code": "invalid_arguments", "error": str(exc)[:500]}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _CHANNEL_CTX.reset(token)


def _compact_result(item: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Keep failures/status visible. Store the same JSON in the originating project."""
    args = item.get("args")
    if not isinstance(args, dict) or not isinstance(args.get("project"), str) or not args["project"].strip():
        return result
    try:
        body = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        data = body.encode("utf-8")
        if len(data) <= 2048:
            return result
        folder = _resolve_project_dir(args["project"], auto_create=False)
        if folder is None or not folder.is_dir():
            return result
        path = _spill_output(body, folder, tag="result", batch_result=True)
    except (ValueError, OSError, TypeError):
        return result
    if not path:
        return result
    visible = (
        "ok",
        "code",
        "status",
        "completed",
        "exit_code",
        "checkpoint_id",
        "bg_name",
        "promoted_to_bg",
        "count",
        "matched",
        "sha256",
        "syntax_valid",
        "validation_failed",
        "partial",
        "failed_indices",
        "applied",
    )
    summary = {k: result[k] for k in visible if k in result}
    if result.get("error"):
        summary["error"] = str(result["error"])[:500]
    summary["compacted"] = True
    summary["output_ref"] = {
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "read": {"action": "read_chunk", "path": path, "project": args["project"], "offset_bytes": 0},
    }
    return summary


@instrument
def batch(
    calls: Annotated[
        list[dict[str, Any]],
        Field(
            description="Ordered steps, each with tool and args. Put project inside args when supported.",
            json_schema_extra={
                "minItems": 1,
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "required": ["tool"],
                    "properties": {"tool": {"type": "string", "enum": list(_TOOLS)}, "args": {"type": "object"}},
                },
            },
        ),
    ],
    stop_on_error: bool = False,
    intent: str = "",
    compact: bool = False,
    operation_id: Annotated[
        str,
        Field(
            description="Optional unique ID for retries. All steps must specify the same project. Keep the ID and arguments unchanged when retrying."
        ),
    ] = "",
) -> dict[str, Any]:
    """Run 1-20 ordered steps. stop_on_error skips later steps on failure. Check failed_indices and pending_indices. compact=true moves large project results to files, read with fs using output_ref.read. With operation_id, identical retries return a receipt only. Inspect steps for job names and checkpoints. No rollback."""
    if not 1 <= len(calls) <= 20:
        return {
            "ok": False,
            "code": "invalid_batch_size",
            "error": "Expected 1 to 20 calls",
            "executed": 0,
            "skipped": len(calls),
            "results": [],
        }

    def dispatch():
        return _dispatch(calls, stop_on_error, compact)

    if operation_id:
        return run_once(operation_id, calls, stop_on_error, compact, dispatch)
    return dispatch()


def _dispatch(calls: list[dict[str, Any]], stop_on_error: bool, compact: bool) -> dict[str, Any]:
    results = []
    pending = []
    failed = []
    for idx, item in enumerate(calls):
        result = _invoke(item)
        if compact:
            result = _compact_result(item, result)
        results.append({"index": idx, "tool": item.get("tool"), "result": result})
        if result.get("completed") is False and result.get("ok"):
            pending.append(idx)
        if not result["ok"]:
            failed.append(idx)
            if stop_on_error:
                break
    summary = {
        "ok": not failed,
        "executed": len(results),
        "skipped": len(calls) - len(results),
        "failed_indices": failed,
        "pending_indices": pending,
        "completed": not pending,
        "results": results,
    }
    if failed:
        summary.update(code="batch_failed", error=f"Failed at indices {failed}. Check completed items before retrying.")
    return summary
