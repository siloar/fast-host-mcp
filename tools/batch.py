"""Batch dispatch and list of tools available inside a batch."""

from __future__ import annotations

import hashlib
import inspect
import json
import types
from pathlib import Path
from typing import Annotated, Any, Union, get_args, get_origin, get_type_hints

from mcp.types import TextContent
from pydantic import Field, ValidationError, validate_call

from core.execution import _spill_output, cap_payload_text
from core.operations import run_once
from core.runtime import _CHANNEL_CTX
from core.telemetry import instrument
from core.workspace import _resolve_project_dir
from tools.browser import ego
from tools.desktop import cua, gui, sys_info
from tools.filesystem import fs
from tools.project import project
from tools.python_repl import py
from tools.shell import bg, pty_term, sh

BATCH_AUTO_COMPACT_CHARS = 12_000

_RAW_TOOLS = (sh, py, fs, cua, ego, gui, bg, sys_info, pty_term, project)
_TOOLS = {fn.__name__: validate_call(fn, config={"strict": True}) for fn in _RAW_TOOLS}


def _extract_int_params(fn: Any) -> frozenset[str]:
    try:
        hints = get_type_hints(inspect.unwrap(fn), include_extras=False)
    except Exception:
        return frozenset()
    out: set[str] = set()
    for pname, ann in hints.items():
        if pname == "return":
            continue
        if ann is int:
            out.add(pname)
        elif get_origin(ann) in (types.UnionType, Union):
            u_args = get_args(ann)
            if int in u_args and float not in u_args:
                out.add(pname)
    return frozenset(out)


_INT_PARAMS: dict[str, frozenset[str]] = {fn.__name__: _extract_int_params(fn) for fn in _RAW_TOOLS}


def _coerce_whole_floats(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    int_params = _INT_PARAMS.get(tool_name)
    if not int_params:
        return arguments
    coerced: dict[str, Any] | None = None
    for k in int_params:
        if k in arguments:
            v = arguments[k]
            if isinstance(v, float) and not isinstance(v, bool) and v.is_integer():
                if coerced is None:
                    coerced = dict(arguments)
                coerced[k] = int(v)
    return coerced if coerced is not None else arguments


def _invoke(item: dict[str, Any]) -> dict[str, Any]:
    name, arguments = item.get("tool"), item.get("args", {})
    if not isinstance(name, str) or name not in _TOOLS:
        return {"ok": False, "code": "unknown_tool", "error": f"Unknown tool: {name}"}
    if not isinstance(arguments, dict):
        return {"ok": False, "code": "invalid_arguments", "error": "args must be an object"}
    coerced_args = _coerce_whole_floats(name, arguments)
    token = _CHANNEL_CTX.set(_CHANNEL_CTX.get().split(":", 1)[0] + ":batch")
    try:
        result = _TOOLS[name](**coerced_args)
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
    proj_slug = ""
    if isinstance(args, dict):
        if isinstance(args.get("project"), str) and args["project"].strip():
            proj_slug = args["project"].strip()
        elif item.get("tool") == "project":
            cand = args.get("slug") or result.get("project")
            if isinstance(cand, str) and cand.strip():
                proj_slug = cand.strip()
    if not proj_slug:
        return result
    try:
        body = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        data = body.encode("utf-8")
        if len(data) <= 2048:
            return result
        folder = _resolve_project_dir(proj_slug, auto_create=False)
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
        "read": {"action": "read_chunk", "path": path, "project": proj_slug, "offset_bytes": 0},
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


def _serialized_len(obj: Any) -> int:
    try:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    except (TypeError, ValueError):
        return 0


def _step_proj_dir(item: dict[str, Any]) -> Path | None:
    args = item.get("args")
    proj_slug = ""
    if isinstance(args, dict):
        if isinstance(args.get("project"), str) and args["project"].strip():
            proj_slug = args["project"].strip()
        elif item.get("tool") == "project" and isinstance(args.get("slug"), str) and args["slug"].strip():
            proj_slug = args["slug"].strip()
    if proj_slug:
        try:
            folder = _resolve_project_dir(proj_slug, auto_create=False)
            if folder is not None and folder.is_dir():
                return folder
        except Exception:
            pass
    return None


def _cap_step_result(item: dict[str, Any], result: dict[str, Any], idx: int, limit: int) -> dict[str, Any]:
    """Bound oversized step payloads via cap_payload_text when batch aggregate exceeds budget."""
    if _serialized_len(result) <= limit:
        return result
    proj_dir = _step_proj_dir(item)
    out = dict(result)
    field_cap = max(400, limit - 900)
    spills: dict[str, Any] = {}
    text_keys = (
        "stdout",
        "stderr",
        "content",
        "output",
        "snapshot",
        "tail",
        "stdout_tail",
        "stderr_tail",
        "diff",
        "map",
        "text",
        "partial_stdout",
        "partial_stderr",
    )
    for k in list(text_keys) + [k for k in out if k not in text_keys and isinstance(out.get(k), str)]:
        val = out.get(k)
        if isinstance(val, str) and len(val) > field_cap:
            capped, spill = cap_payload_text(val, label=f"batch_{idx}_{k}", proj_dir=proj_dir, limit=field_cap)
            out[k] = capped
            if spill:
                spills[k] = spill
    if isinstance(out.get("slices"), list) and _serialized_len(out) > limit:
        per_slice = max(400, field_cap // max(1, len(out["slices"])))
        new_slices = []
        for s_i, sl in enumerate(out["slices"]):
            if isinstance(sl, dict) and isinstance(sl.get("content"), str) and len(sl["content"]) > per_slice:
                sl_copy = dict(sl)
                capped, spill = cap_payload_text(
                    sl["content"], label=f"batch_{idx}_s{s_i}", proj_dir=proj_dir, limit=per_slice
                )
                sl_copy["content"] = capped
                sl_copy["truncated"] = True
                if spill:
                    spills[f"slice_{s_i}"] = spill
                new_slices.append(sl_copy)
            else:
                new_slices.append(sl)
        out["slices"] = new_slices
    if spills:
        out["compacted"] = True
        out["output_spills"] = spills
    if _serialized_len(out) <= limit:
        return out
    body = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    preview, spill = cap_payload_text(body, label=f"batch_{idx}_json", proj_dir=proj_dir, limit=limit)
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
    compact_out: dict[str, Any] = {k: result[k] for k in visible if k in result}
    if result.get("error"):
        compact_out["error"] = str(result["error"])[:500]
    compact_out["compacted"] = True
    compact_out["preview"] = preview
    if spill:
        compact_out["output_spill"] = spill
    return compact_out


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
    if _serialized_len(summary) > BATCH_AUTO_COMPACT_CHARS:
        auto_compacted = False
        sized = sorted(
            ((_serialized_len(entry["result"]), i) for i, entry in enumerate(results)),
            reverse=True,
        )
        for _, pos in sized:
            entry = results[pos]
            if not entry["result"].get("compacted"):
                compacted = _compact_result(calls[entry["index"]], entry["result"])
                if compacted is not entry["result"]:
                    entry["result"] = compacted
                    auto_compacted = True
            if _serialized_len(summary) <= BATCH_AUTO_COMPACT_CHARS:
                break
        if _serialized_len(summary) > BATCH_AUTO_COMPACT_CHARS:
            per_step = max(1200, (BATCH_AUTO_COMPACT_CHARS - 1000) // max(1, len(results)))
            for _, pos in sized:
                entry = results[pos]
                capped = _cap_step_result(calls[entry["index"]], entry["result"], entry["index"], per_step)
                if capped is not entry["result"]:
                    entry["result"] = capped
                    auto_compacted = True
                if _serialized_len(summary) <= BATCH_AUTO_COMPACT_CHARS:
                    break
        if auto_compacted:
            summary["auto_compacted"] = True
    return summary
