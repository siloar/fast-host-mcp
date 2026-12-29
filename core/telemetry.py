"""Tool instrumentation, live events, and dashboard state."""

from __future__ import annotations

import functools
import inspect
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from mcp.types import ImageContent, TextContent

from core import runtime as _core_runtime
from core.audit import _REDACT_RE, _redact_text, _write_audit_jsonl
from core.checkpoints import _list_checkpoints
from core.jobs import (
    _BG_REG_LOCK,
    _bg_exit_code,
    _bg_is_running,
    _bg_pid,
    job_instance,
    read_log_tail,
)
from core.runtime import (
    _ACTIVE_CALL_ID,
    _BG,
    _CHANNEL_CTX,
    _IN_FLIGHT,
    _IN_FLIGHT_LOCK,
    _PTY,
    _PY_ACTIVE_JOBS,
    _PY_LOCK,
    _PY_SPACES,
    _THOUGHT_TRACE,
    AUDIT_BACKUPS,
    AUDIT_MAX_BYTES,
)
from core.workspace import (
    _EVENT_LOCK,
    _LAST_PROJ_SCAN_NS,
    _build_first_call_project_context,
    _drain_project_events,
    _proj_event_key,
    _resolve_project_dir,
    _scan_external_file_changes,
    refresh_project_snapshot,
)


def _attach_live_stream(buf: Any = None, log_path: str = "") -> None:
    cid = _ACTIVE_CALL_ID.get()
    if not cid:
        return
    with _IN_FLIGHT_LOCK:
        ent = _IN_FLIGHT.get(cid)
        if ent is not None:
            if buf is not None:
                ent["live_buf"] = buf
            if log_path:
                ent["live_log_path"] = log_path


def _read_in_flight_live_tail(ent: dict[str, Any], max_lines: int = 8) -> str:
    buf = ent.get("live_buf")
    raw = ""
    if buf is not None:
        try:
            raw = buf.getvalue()
        except Exception:
            raw = ""
    if not raw and ent.get("live_log_path"):
        lp = Path(ent["live_log_path"])
        if lp.is_file():
            try:
                raw = read_log_tail(lp)
            except Exception:
                raw = ""
    if not raw:
        return ""
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    return "\n".join(lines[-max_lines:])[-900:]


def _scrub_home_display(s: str, max_len: int = 96) -> str:
    if not s:
        return ""
    home_s = str(Path.home())
    cleaned = s.replace(home_s + "/", "~/").replace(home_s, "~")
    cleaned = _REDACT_RE.sub("[REDACTED]", cleaned)
    return cleaned[:max_len] + ("..." if len(cleaned) > max_len else "")


def _classify_cognitive_state(
    tool_name: str, action_val: str, bound: dict[str, Any], ok_flag: bool = True, is_bg: bool = False
) -> tuple[str, str]:
    if not ok_flag:
        return "error", "⚠️ 异常拦截"
    if is_bg or tool_name == "bg":
        return "waiting", "⏳ 后台守候"
    if tool_name == "ego":
        return "reading", "🌐 网页深潜"
    if tool_name == "fs":
        if action_val in {"write", "patch", "apply_edits", "trash", "rewind", "memory_write"}:
            return "coding", "🛠️ 手术编码"
        if action_val in {
            "read",
            "read_slices",
            "read_chunk",
            "outline",
            "list",
            "find",
            "grep",
            "read_image",
            "read_image_crop",
            "ocr",
            "workspaces",
            "checkpoints",
            "diff_checkpoint",
            "memory_read",
            "memory_search",
            "memory_index",
            "output_search",
        }:
            return "reading", "🔍 探索感知"
        return "coding", "📦 资产同步"
    if tool_name == "py":
        code_s = str(bound.get("code") or "")
        if any(k in code_s for k in ("write", "patch", "apply_edits", "shutil.copy", "subprocess.run")):
            return "coding", "⚡ 深度执行"
        return "thinking", "🧪 假设验证"
    if tool_name in {"sh", "pty_term"}:
        cmd_s = str(bound.get("command") or bound.get("input") or "")
        if any(k in cmd_s for k in ("swiftc", "cargo", "build", "pytest", "test", "ops_verify")):
            return "coding", "🔨 编译自检"
        return "coding", "⚡ 终端执行"
    if tool_name == "batch":
        return "coding", "🚀 并行批处理"
    if tool_name == "project":
        if action_val == "verify":
            return "coding", "🔨 验证检查"
        if action_val in {"select", "create", "link", "unlink", "pin", "archive", "todo"}:
            return "thinking", "🧭 项目控制"
        return "reading", "🗺️ 项目感知"
    return "reading", "🔭 宿主感知"


def _extract_target_badge(tool_name: str, action_val: str, bound: dict[str, Any]) -> str:
    if tool_name == "fs":
        raw_p = str(bound.get("path") or "").strip()
        short_p = Path(raw_p).name if raw_p else ""
        if not short_p and raw_p:
            short_p = _scrub_home_display(raw_p, 36)
        if action_val == "read" and short_p:
            sl = int(bound.get("start_line") or 1)
            el = int(bound.get("end_line") or 400)
            if sl > 1 or el != 400:
                return f"{short_p}:{sl}-{el}"
            return short_p
        if action_val == "read_slices" and short_p:
            return f"{short_p} [slices]"
        if action_val in {"grep", "find"}:
            pat = _scrub_home_display(str(bound.get("pattern") or "").strip(), 32)
            return f"{action_val}: {pat}" + (f" @ {short_p}" if short_p else "")
        if short_p:
            return short_p
        return f"fs.{action_val}"
    if tool_name == "sh":
        cmd_1 = " ".join(str(bound.get("command") or "").strip().split())
        return _scrub_home_display(cmd_1, 54) or "sh"
    if tool_name == "py":
        code_lns = [
            ln.strip()
            for ln in str(bound.get("code") or "").splitlines()
            if ln.strip() and not ln.strip().startswith(("#", "import ", "from "))
        ]
        hint = code_lns[0][:44] if code_lns else "python"
        return _scrub_home_display(f"py · {hint}", 52)
    if tool_name == "ego":
        act = action_val or "open_read"
        url_s = str(bound.get("url") or "").strip()
        if url_s:
            return _scrub_home_display(f"ego.{act} · {url_s}", 52)
        return f"ego.{act}"
    if tool_name == "batch":
        calls = bound.get("calls")
        n_c = len(calls) if isinstance(calls, list) else 0
        return f"batch ({n_c} calls)"
    if tool_name in {"bg", "pty_term"}:
        nm = str(bound.get("name") or "").strip()
        return f"{tool_name}.{action_val}" + (f" ({nm})" if nm else "")
    if tool_name == "project":
        sl = str(bound.get("slug") or "").strip()
        q = str(bound.get("query") or "").strip()
        extra = " ".join(x for x in (sl, q) if x)
        return _scrub_home_display(f"project.{action_val or 'list'}" + (f" ({extra})" if extra else ""), 52)
    return f"{tool_name}.{action_val}" if action_val else tool_name


def _extract_result_observation(
    tool_name: str,
    action_val: str,
    bound: dict[str, Any],
    res: Any,
    ok_flag: bool,
    err_code: str,
    diff_plus: int = 0,
    diff_minus: int = 0,
) -> tuple[str, str]:
    meta: dict[str, Any] = {}
    if isinstance(res, dict):
        meta = res
    elif isinstance(res, list) and res and isinstance(res[0], TextContent):
        try:
            parsed = json.loads(res[0].text)
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            pass

    stdout_s = str(meta.get("stdout") or "")
    stderr_s = str(meta.get("stderr") or "")
    sig_lines = [
        ln.strip()
        for ln in (stdout_s + "\n" + stderr_s).splitlines()
        if ln.strip() and not ln.strip().startswith("...")
    ]
    signal_tail = _scrub_home_display(" | ".join(sig_lines[-2:]), 130) if sig_lines else ""

    if not ok_flag:
        raw_err = str(meta.get("error") or "").strip()
        if not raw_err and sig_lines:
            raw_err = sig_lines[-1]
        elif raw_err:
            err_lns = [ln.strip() for ln in raw_err.splitlines() if ln.strip()]
            raw_err = err_lns[-1] if err_lns else raw_err
        else:
            raw_err = err_code or "调用异常"
        code_lbl = err_code if (err_code and err_code not in {"tool_error", "error"}) else "异常"
        return _scrub_home_display(f"✕ {code_lbl}: {raw_err}", 124), signal_tail

    if meta.get("promoted_to_bg") or str(meta.get("status", "")).endswith("_in_background"):
        bgn = str(meta.get("bg_name") or "bg")
        return f"⏳ 耗时超18s自动转后台 ({bgn})", signal_tail

    if tool_name == "fs":
        p_name = Path(str(meta.get("path") or bound.get("path") or "")).name
        if action_val == "read":
            tot_l = meta.get("total_lines")
            return f"读入 {p_name or '文件'}" + (f" (共 {tot_l} 行)" if tot_l else ""), signal_tail
        if action_val == "read_slices":
            cnt = len(meta.get("slices") or [])
            return f"切片读取 {p_name or '文件'} ({cnt} 段)", signal_tail
        if action_val == "outline":
            return f"提取 {p_name} 符号大纲 ({meta.get('count', 0)} 项)", signal_tail
        if action_val == "list":
            return f"列出目录 {p_name or '/'} ({meta.get('count', 0)} 项)", signal_tail
        if action_val == "find":
            return f"检索命中 {meta.get('count', 0)} 个路径", signal_tail
        if action_val == "grep":
            hits = [ln for ln in stdout_s.splitlines() if ln.strip()]
            return f"代码检索命中 {len(hits)} 处匹配", _scrub_home_display(hits[0] if hits else "", 110)
        if action_val in {"write", "patch", "apply_edits"}:
            syn_ok = meta.get("syntax_valid")
            syn_tag = " · 语法通过" if syn_ok is True else (" · 语法告警" if syn_ok is False else "")
            diff_tag = f" (+{diff_plus} / -{diff_minus} 行)" if (diff_plus or diff_minus) else ""
            return f"更新 {p_name or '多文件'}{diff_tag}{syn_tag}", signal_tail
        if action_val in {"read_image", "read_image_crop"}:
            return f"已载入视觉图像 {p_name} 进行多模态审阅", signal_tail

    if tool_name in {"sh", "py", "ego"}:
        if diff_plus or diff_minus:
            return f"脚本完成 (+{diff_plus} / -{diff_minus} 行变更)" + (
                f" · {signal_tail[:52]}" if signal_tail else ""
            ), signal_tail
        if signal_tail:
            return f"输出信号: {signal_tail[:88]}", signal_tail
        return f"{tool_name} 执行完毕 (exit=0)", ""

    if tool_name == "batch":
        results_arr = meta.get("results") or []
        return f"顺序执行了 {len(results_arr)} 项子调用", signal_tail

    if tool_name == "project":
        if action_val == "verify":
            summ = str(meta.get("summary") or "").strip()
            return _scrub_home_display(summ or "project.verify 完成", 110), signal_tail
        if action_val == "select":
            act_p = str(meta.get("active_project") or "").strip()
            return f"切换活动项目 → {act_p or '(cleared)'}", signal_tail
        if action_val == "scan":
            return (
                f"扫描项目 (+{meta.get('added', 0)} / ~{meta.get('updated', 0)} / 共 {meta.get('total', 0)})",
                signal_tail,
            )
        if action_val == "todo":
            return (
                f"待办 {meta.get('action', bound.get('query', 'list'))} (未完成 {meta.get('open_count', 0)})",
                signal_tail,
            )

    return f"{tool_name}.{action_val or 'ok'} 完成", signal_tail


def _snapshot_in_flight() -> list[dict[str, Any]]:
    now = time.time()
    out: list[dict[str, Any]] = []
    with _IN_FLIGHT_LOCK:
        items = list(_IN_FLIGHT.values())
        prev_tr = _THOUGHT_TRACE[-1] if _THOUGHT_TRACE else None
    causal_prev = None
    if prev_tr is not None:
        causal_prev = {
            "ts": prev_tr.get("ts", ""),
            "step_title": prev_tr.get("step_title", ""),
            "observation": prev_tr.get("observation", ""),
            "target_badge": prev_tr.get("target_badge", ""),
            "diff_plus": prev_tr.get("diff_plus", 0),
            "diff_minus": prev_tr.get("diff_minus", 0),
            "ok": prev_tr.get("ok", True),
            "ms": prev_tr.get("ms", 0),
        }
    for ent in items:
        out.append(
            {
                "call_id": ent["call_id"],
                "channel": ent["channel"],
                "tool": ent["tool"],
                "action": ent["action"],
                "sub_action": ent.get("sub_action", ""),
                "project": ent["project"] or "global",
                "step_title": ent["step_title"],
                "detail": ent["detail"],
                "mood": ent.get("mood", "thinking"),
                "phase_tag": ent.get("phase_tag", "🧪 假设验证"),
                "target_badge": ent.get("target_badge", ""),
                "diff_plus": int(ent.get("diff_plus", 0)),
                "diff_minus": int(ent.get("diff_minus", 0)),
                "causal_prev": causal_prev,
                "elapsed_sec": round(now - float(ent["started_at"]), 1),
                "live_tail": _read_in_flight_live_tail(ent),
            }
        )
    out.sort(key=lambda x: -x["elapsed_sec"])
    return out


def _summarize_tool_args(bound: dict[str, Any]) -> str:
    parts: list[str] = []
    for k in ("action", "path", "command", "tool", "url", "name", "pattern", "value"):
        v = bound.get(k)
        if isinstance(v, str) and v.strip():
            one_line = " ".join(v.strip().split())
            parts.append(f"{k}={_redact_text(one_line, 80)}")
        elif k == "calls" and isinstance(v, list):
            parts.append(f"calls={len(v)}")
    if "code" in bound and isinstance(bound["code"], str) and bound["code"].strip():
        first_ln = bound["code"].strip().splitlines()[0][:70]
        parts.append(f"code={_redact_text(first_ln, 70)} ({len(bound['code'])}c)")
    return ", ".join(parts)[:260]


def _inspect_tool_result(res: Any) -> tuple[bool, str, int, bool, bool]:
    meta_dict: dict[str, Any] | None = None
    resp_chars = 0
    text_blob = ""
    if isinstance(res, dict):
        meta_dict = res
        try:
            text_blob = json.dumps(res, ensure_ascii=False, separators=(",", ":"))
            resp_chars = len(text_blob)
        except Exception:
            text_blob = str(res)
            resp_chars = len(text_blob)
    elif isinstance(res, list):
        for item in res:
            if isinstance(item, TextContent):
                text_blob += item.text
                resp_chars += len(item.text)
                if meta_dict is None:
                    try:
                        parsed = json.loads(item.text)
                        if isinstance(parsed, dict):
                            meta_dict = parsed
                    except Exception:
                        pass
            elif isinstance(item, ImageContent):
                resp_chars += len(item.data or "")
    else:
        text_blob = str(res)
        resp_chars = len(text_blob)

    ok = bool(meta_dict.get("ok", True)) if isinstance(meta_dict, dict) else True
    err_code = str(meta_dict.get("code") or "") if isinstance(meta_dict, dict) else ""
    if not ok and not err_code:
        is_to = isinstance(meta_dict, dict) and bool(meta_dict.get("timeout") or meta_dict.get("timed_out"))
        err_code = "timeout" if is_to else "tool_error"
    spilled = (
        ("full output saved to '" in text_blob)
        or ("; spilled to " in text_blob)
        or bool(isinstance(meta_dict, dict) and meta_dict.get("spilled"))
    )
    promoted_bg = bool(
        isinstance(meta_dict, dict)
        and (meta_dict.get("promoted_to_bg") or str(meta_dict.get("status", "")).endswith("_in_background"))
    )
    return ok, err_code, resp_chars, spilled, promoted_bg


def _attach_piggyback_payload(
    res: Any,
    proj_ctx: dict[str, Any] | None,
    events: list[dict[str, Any]],
) -> Any:
    if not proj_ctx and not events:
        return res
    if isinstance(res, dict):
        out = dict(res)
        if proj_ctx:
            out["_project_context"] = proj_ctx
        if events:
            out["_events"] = events
        return out
    if isinstance(res, list) and res and isinstance(res[0], TextContent):
        try:
            meta = json.loads(res[0].text)
            if isinstance(meta, dict):
                if proj_ctx:
                    meta["_project_context"] = proj_ctx
                if events:
                    meta["_events"] = events
                new_list = list(res)
                new_list[0] = TextContent(type="text", text=json.dumps(meta, ensure_ascii=False, separators=(",", ":")))
                return new_list
        except Exception:
            pass
    return res


_PROJECT_SCOPED_TOOLS = frozenset({"fs", "sh", "py", "bg", "pty_term", "ego"})
_FS_NON_SCOPED_ACTIONS = frozenset({"workspaces", "memory_index", "output_search"})
_FS_EDIT_ACTIONS = frozenset({"write", "edit", "patch", "apply_edits"})
_PROJECT_TOOL_ACTIVE_ACTIONS = frozenset({"current", "map", "git", "todo", "verify"})


def _get_active_project_slug_safe() -> str:
    try:
        from core.projects import get_active_project_slug

        slug = get_active_project_slug()
        return str(slug or "").strip()
    except Exception:
        return ""


def _record_recent_edited_files(
    eff_proj_slug: str,
    post_pdir: Path | None,
    res: Any,
    bound: dict[str, Any],
) -> None:
    if not eff_proj_slug or post_pdir is None:
        return
    try:
        meta: dict[str, Any] | None = None
        if isinstance(res, dict):
            meta = res
        elif isinstance(res, list) and res and isinstance(res[0], TextContent):
            parsed = json.loads(res[0].text)
            if isinstance(parsed, dict):
                meta = parsed
        raw_paths: list[str] = []
        if isinstance(meta, dict):
            fu = meta.get("files_updated")
            if isinstance(fu, list):
                raw_paths.extend(str(x) for x in fu if isinstance(x, str) and x.strip())
            elif isinstance(meta.get("path"), str) and meta["path"].strip():
                raw_paths.append(meta["path"].strip())
        if not raw_paths:
            bp = str(bound.get("path") or "").strip()
            if bp:
                raw_paths.append(bp)
        if not raw_paths:
            return

        rp_root = post_pdir.resolve()
        rel_paths: list[str] = []
        seen: set[str] = set()
        for raw_p in raw_paths[:10]:
            p = Path(raw_p)
            if p.is_absolute():
                try:
                    rel = p.resolve().relative_to(rp_root).as_posix()
                except (OSError, ValueError):
                    continue
            else:
                rel = p.as_posix().lstrip("./")
            if not rel or rel == "." or rel.startswith(".scratch/checkpoints/"):
                continue
            if rel not in seen:
                seen.add(rel)
                rel_paths.append(rel)
        if not rel_paths:
            return

        from core.memory import canonical_project_slug
        from core.projects import touch_project
        from core.runtime import WORKSPACES_ROOT

        canon = canonical_project_slug(eff_proj_slug, rp_root, WORKSPACES_ROOT) or eff_proj_slug
        for rel in reversed(rel_paths):
            touch_project(canon, recent_file=rel)
    except Exception:
        pass


def _extract_effective_project_from_bound(tool_name: str, bound: dict[str, Any]) -> tuple[str, bool]:
    p_val = str(bound.get("project") or "").strip()
    o_val = bool(bound.get("allow_outside", False))
    if not p_val and tool_name == "batch":
        has_scoped_subcall = False
        for item in (bound.get("calls") or [])[:20]:
            if not isinstance(item, dict) or not isinstance(item.get("args"), dict):
                continue
            sub_args = item["args"]
            cand_p = str(sub_args.get("project") or "").strip()
            sub_out = bool(sub_args.get("allow_outside", False))
            if cand_p:
                p_val = cand_p
                o_val = o_val or sub_out
                break
            sub_tool = str(item.get("tool") or "").strip()
            sub_act = str(sub_args.get("action") or "").strip()
            if (
                not sub_out
                and sub_tool in _PROJECT_SCOPED_TOOLS
                and not (sub_tool == "fs" and sub_act in _FS_NON_SCOPED_ACTIONS)
            ):
                has_scoped_subcall = True
        if not p_val and not o_val and has_scoped_subcall:
            p_val = _get_active_project_slug_safe()
        return p_val, o_val

    if not p_val and not o_val and tool_name in _PROJECT_SCOPED_TOOLS:
        if tool_name == "fs" and str(bound.get("action") or "").strip() in _FS_NON_SCOPED_ACTIONS:
            return "", False
        p_val = _get_active_project_slug_safe()
    return p_val, o_val


def instrument(fn: Any) -> Any:
    sig = inspect.signature(fn)
    tool_name = fn.__name__

    @functools.wraps(fn)
    def _instrumented(*args: Any, **kwargs: Any) -> Any:
        if _CHANNEL_CTX.get().startswith("dashboard"):
            return fn(*args, **kwargs)
        t0 = time.perf_counter()
        try:
            ba = sig.bind_partial(*args, **kwargs)
            ba.apply_defaults()
            bound = dict(ba.arguments)
        except Exception:
            bound = dict(kwargs)
        action_val = str(bound.get("action") or "")
        proj_val = str(bound.get("project") or "")
        outside_val = bool(bound.get("allow_outside", False))
        eff_proj_slug, eff_outside = _extract_effective_project_from_bound(tool_name, bound)
        display_proj = eff_proj_slug or proj_val
        if not display_proj and tool_name == "project":
            display_proj = str(bound.get("slug") or "").strip()
            if not display_proj and action_val in _PROJECT_TOOL_ACTIVE_ACTIONS:
                display_proj = _get_active_project_slug_safe()
        detail_str = _summarize_tool_args(bound)
        cur_ch = _CHANNEL_CTX.get()
        _, cur_agent_id = _core_runtime.parse_channel(cur_ch)
        outer_cid = _ACTIVE_CALL_ID.get()
        call_id = f"c_{int(time.time() * 1000)}_{secrets.token_hex(2)}"
        cid_tok = None

        init_mood, init_phase = _classify_cognitive_state(tool_name, action_val, bound, ok_flag=True)
        init_badge = _extract_target_badge(tool_name, action_val, bound)

        if outer_cid and cur_ch.endswith(":py_host"):
            with _IN_FLIGHT_LOCK:
                parent_ent = _IN_FLIGHT.get(outer_cid)
                if parent_ent is not None:
                    parent_ent["sub_action"] = f"host.{tool_name}({init_badge or action_val or detail_str[:36]})"
                    if init_badge:
                        parent_ent["target_badge"] = init_badge
        else:
            fallback_title = f"{tool_name}.{action_val}" if action_val else tool_name
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT[call_id] = {
                    "call_id": call_id,
                    "channel": cur_ch,
                    "tool": tool_name,
                    "action": action_val,
                    "sub_action": "",
                    "project": display_proj,
                    "step_title": detail_str[:90] or fallback_title,
                    "detail": detail_str,
                    "mood": init_mood,
                    "phase_tag": init_phase,
                    "target_badge": init_badge,
                    "diff_plus": 0,
                    "diff_minus": 0,
                    "started_at": time.time(),
                    "live_buf": None,
                    "live_log_path": "",
                }
            cid_tok = _ACTIVE_CALL_ID.set(call_id)

        def _finish_in_flight(
            ok_flag: bool,
            code_str: str,
            elapsed_ms: float,
            res_obj: Any = None,
            proj_label: str = "",
            promoted_bg_flag: bool = False,
        ) -> None:
            if cid_tok is None:
                return
            _ACTIVE_CALL_ID.reset(cid_tok)
            with _IN_FLIGHT_LOCK:
                popped = _IN_FLIGHT.pop(call_id, None)
            if popped is not None and tool_name != "sys_info":
                d_plus = int(popped.get("diff_plus", 0))
                d_minus = int(popped.get("diff_minus", 0))
                obs_txt, sig_tail = _extract_result_observation(
                    tool_name, action_val, bound, res_obj, ok_flag, code_str, d_plus, d_minus
                )
                fin_mood, fin_phase = _classify_cognitive_state(
                    tool_name,
                    action_val,
                    bound,
                    ok_flag=ok_flag,
                    is_bg=bool(promoted_bg_flag),
                )
                trace_rec = {
                    "call_id": call_id,
                    "ts": time.strftime("%H:%M:%S"),
                    "epoch_ms": int(time.time() * 1000),
                    "channel": cur_ch,
                    "tool": tool_name,
                    "action": action_val,
                    "project": proj_label or display_proj or "global",
                    "step_title": popped.get("step_title", ""),
                    "detail": _scrub_home_display(popped.get("detail", ""), 120),
                    "mood": fin_mood,
                    "phase_tag": fin_phase,
                    "target_badge": popped.get("target_badge", init_badge),
                    "diff_plus": d_plus,
                    "diff_minus": d_minus,
                    "observation": obs_txt,
                    "signal_tail": sig_tail,
                    "ok": ok_flag,
                    "code": code_str,
                    "ms": elapsed_ms,
                }
                with _IN_FLIGHT_LOCK:
                    _THOUGHT_TRACE.append(trace_rec)
                    if len(_THOUGHT_TRACE) > 60:
                        del _THOUGHT_TRACE[:-60]

        is_top_agent_call = (not cur_ch.startswith("dashboard")) and (not cur_ch.endswith((":py_host", ":batch")))
        if is_top_agent_call and eff_proj_slug:
            try:
                pre_pdir = _resolve_project_dir(eff_proj_slug, auto_create=False)
            except Exception:
                pre_pdir = None
            if pre_pdir is not None and pre_pdir.is_dir():
                try:
                    _scan_external_file_changes(pre_pdir)
                except OSError:
                    pass  # A file can disappear while checking optional change notifications.

        try:
            res = fn(*args, **kwargs)
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            _finish_in_flight(False, type(exc).__name__, ms)
            now = time.time()
            err_rec: dict[str, Any] = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
                "epoch_ms": int(now * 1000),
                "kind": "tool_call",
                "channel": cur_ch,
                "tool": tool_name,
                "action": action_val,
                "project": display_proj,
                "allow_outside": outside_val,
                "ok": False,
                "code": type(exc).__name__,
                "ms": ms,
                "resp_chars": 0,
                "spilled": False,
                "promoted_bg": False,
                "detail": detail_str,
            }
            if cur_agent_id:
                err_rec["agent_id"] = cur_agent_id
            _write_audit_jsonl(err_rec)
            raise
        ms = round((time.perf_counter() - t0) * 1000, 1)
        ok, err_code, resp_chars, spilled, promoted_bg = _inspect_tool_result(res)
        final_display_proj = display_proj
        if tool_name == "project" and ok and isinstance(res, dict):
            if action_val == "select" and isinstance(res.get("active_project"), str):
                final_display_proj = res["active_project"]
            elif not final_display_proj and isinstance(res.get("slug"), str):
                final_display_proj = res["slug"]
        post_pdir: Path | None = None
        if eff_proj_slug:
            try:
                post_pdir = _resolve_project_dir(eff_proj_slug, auto_create=False)
            except Exception:
                post_pdir = None
        if ok and tool_name == "fs" and action_val in _FS_EDIT_ACTIONS and post_pdir is not None and post_pdir.is_dir():
            _record_recent_edited_files(eff_proj_slug, post_pdir, res, bound)
        if tool_name in {"sh", "py"} and post_pdir is not None and post_pdir.is_dir():
            try:
                refresh_project_snapshot(post_pdir)
            except OSError:
                pass
        if is_top_agent_call:
            caller_key = _core_runtime.current_caller_id()
            proj_ctx = (
                _build_first_call_project_context(eff_proj_slug, post_pdir, caller_key)
                if (ok and post_pdir is not None)
                else None
            )
            if post_pdir is not None and post_pdir.is_dir():
                pkey = _proj_event_key(post_pdir)
                with _EVENT_LOCK:
                    _LAST_PROJ_SCAN_NS[pkey] = max(time.time_ns(), _LAST_PROJ_SCAN_NS.get(pkey, 0))
            piggy_events = _drain_project_events(post_pdir, eff_outside, caller=caller_key)
            if proj_ctx or piggy_events:
                res = _attach_piggyback_payload(res, proj_ctx, piggy_events)
                ok, err_code, resp_chars, spilled, promoted_bg = _inspect_tool_result(res)
        _finish_in_flight(ok, err_code, ms, res, proj_label=final_display_proj, promoted_bg_flag=promoted_bg)
        now = time.time()
        ok_rec: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
            "epoch_ms": int(now * 1000),
            "kind": "tool_call",
            "channel": cur_ch,
            "tool": tool_name,
            "action": action_val,
            "project": final_display_proj,
            "allow_outside": outside_val,
            "ok": ok,
            "code": err_code,
            "ms": ms,
            "resp_chars": resp_chars,
            "spilled": spilled,
            "promoted_bg": promoted_bg,
            "detail": detail_str,
        }
        if cur_agent_id:
            ok_rec["agent_id"] = cur_agent_id
        _write_audit_jsonl(ok_rec)
        return res

    return _instrumented


_AUDIT_TAIL_BYTES = 65536
_AUDIT_CACHE_LOCK = threading.Lock()
_AUDIT_TAIL_CACHE: tuple[tuple[tuple[str, int, int], ...], list[dict[str, Any]], list[dict[str, Any]]] | None = None


def _active_audit_log() -> Path:
    return _core_runtime.get_audit_log_path()


def _read_file_tail_lines(fp: Path, max_bytes: int = _AUDIT_TAIL_BYTES) -> list[str]:
    try:
        with fp.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start, os.SEEK_SET)
            raw = fh.read()
    except OSError:
        return []
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    return lines


def _load_audit_tail_cached(audit_log: Path, max_bytes: int = _AUDIT_TAIL_BYTES) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    global _AUDIT_TAIL_CACHE
    candidates = (Path(f"{audit_log}.1"), audit_log)
    sig_parts: list[tuple[str, int, int]] = []
    active_files: list[Path] = []
    for fp in candidates:
        try:
            st = fp.stat()
        except OSError:
            continue
        if not fp.is_file():
            continue
        sig_parts.append((str(fp), int(st.st_mtime_ns), int(st.st_size)))
        active_files.append(fp)
    sig = (*sig_parts, ("budget", max_bytes, 0))

    with _AUDIT_CACHE_LOCK:
        if _AUDIT_TAIL_CACHE is not None and _AUDIT_TAIL_CACHE[0] == sig:
            return _AUDIT_TAIL_CACHE[1], _AUDIT_TAIL_CACHE[2]

    tool_records: list[dict[str, Any]] = []
    op_records: list[dict[str, Any]] = []
    remaining = max_bytes
    file_chunks: list[list[str]] = []
    for fp in reversed(active_files):
        if remaining <= 0:
            break
        try:
            fsize = fp.stat().st_size
        except OSError:
            continue
        take = min(remaining, fsize)
        if take <= 0:
            continue
        file_chunks.append(_read_file_tail_lines(fp, max_bytes=take))
        remaining -= take

    for lines in reversed(file_chunks):
        for ln in lines:
            s = ln.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            kind = obj.get("kind")
            if kind == "tool_call":
                tool_records.append(obj)
            elif kind == "op":
                op_records.append(obj)

    with _AUDIT_CACHE_LOCK:
        _AUDIT_TAIL_CACHE = (sig, tool_records, op_records)
    return tool_records, op_records


def _read_telemetry_summary(max_records: int = 500, *, _tool_records: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    audit_log = _active_audit_log()
    if _tool_records is not None:
        records = _tool_records
    else:
        budget = max(_AUDIT_TAIL_BYTES, max_records * 512)
        records, _ = _load_audit_tail_cached(audit_log, max_bytes=budget)

    sampled = records[-max_records:]
    by_channel: dict[str, int] = {}
    by_agent: dict[str, int] = {}
    tool_buckets: dict[str, dict[str, Any]] = {}
    for r in sampled:
        ch = str(r.get("channel") or "local")
        by_channel[ch] = by_channel.get(ch, 0) + 1
        aid = str(r.get("agent_id") or "").strip() or _core_runtime.parse_channel(ch)[1]
        if aid:
            by_agent[aid] = by_agent.get(aid, 0) + 1
        tn = str(r.get("tool") or "unknown")
        b = tool_buckets.setdefault(
            tn,
            {"calls": 0, "ok": 0, "errors": 0, "latencies": [], "spilled": 0, "promoted_bg": 0, "resp_chars": 0},
        )
        b["calls"] += 1
        if r.get("ok", True):
            b["ok"] += 1
        else:
            b["errors"] += 1
        b["latencies"].append(float(r.get("ms") or 0.0))
        if r.get("spilled"):
            b["spilled"] += 1
        if r.get("promoted_bg"):
            b["promoted_bg"] += 1
        b["resp_chars"] += int(r.get("resp_chars") or 0)

    by_tool: dict[str, dict[str, Any]] = {}
    for tn, b in sorted(tool_buckets.items()):
        lats = sorted(b["latencies"])
        n = len(lats)
        p95_idx = min(n - 1, max(0, -(-int(n * 95) // 100) - 1)) if n else 0
        by_tool[tn] = {
            "calls": b["calls"],
            "ok": b["ok"],
            "errors": b["errors"],
            "avg_ms": round(sum(lats) / n, 1) if n else 0.0,
            "p95_ms": round(lats[p95_idx], 1) if n else 0.0,
            "max_ms": round(lats[-1], 1) if n else 0.0,
            "spilled": b["spilled"],
            "promoted_bg": b["promoted_bg"],
            "total_resp_chars": b["resp_chars"],
        }

    recent = [
        {
            "ts": r.get("ts"),
            "channel": r.get("channel"),
            **({"agent_id": r["agent_id"]} if r.get("agent_id") else {}),
            "tool": r.get("tool"),
            "action": r.get("action"),
            "project": r.get("project"),
            "ok": r.get("ok"),
            "code": r.get("code"),
            "ms": r.get("ms"),
            "resp_chars": r.get("resp_chars"),
            "spilled": r.get("spilled"),
            "promoted_bg": r.get("promoted_bg"),
        }
        for r in sampled[-15:]
    ]
    return {
        "ok": True,
        "audit_log": str(audit_log),
        "audit_bytes": audit_log.stat().st_size if audit_log.is_file() else 0,
        "max_bytes_per_segment": AUDIT_MAX_BYTES,
        "backup_segments": AUDIT_BACKUPS,
        "sampled_tool_calls": len(sampled),
        "by_channel": by_channel,
        "by_agent": by_agent,
        "by_tool": by_tool,
        "recent_calls": recent,
    }


_DASHBOARD_CACHE_TTL_SEC = 1.0
_DASHBOARD_CACHE_LOCK = threading.Lock()
_DASHBOARD_CACHE_TS = 0.0
_DASHBOARD_CACHE_SIG: Any = None
_DASHBOARD_CACHE_DATA: dict[str, Any] | None = None
_FINISHED_BG_TAIL_CACHE: dict[tuple[str, str, int, int], str] = {}
_FINISHED_BG_TAIL_CACHE_MAX = 128


def _invalidate_dashboard_cache() -> None:
    global _DASHBOARD_CACHE_TS, _DASHBOARD_CACHE_SIG, _DASHBOARD_CACHE_DATA
    with _DASHBOARD_CACHE_LOCK:
        _DASHBOARD_CACHE_TS = 0.0
        _DASHBOARD_CACHE_SIG = None
        _DASHBOARD_CACHE_DATA = None


def _read_bg_tail_preview(log_str: str, err_log_str: str, *, is_running: bool) -> str:
    lp = Path(log_str) if log_str else None
    ep = Path(err_log_str) if err_log_str else None
    cache_key: tuple[str, str, int, int] | None = None
    if not is_running:
        try:
            lp_st = lp.stat() if (lp and lp.is_file()) else None
            ep_st = ep.stat() if (ep and ep.is_file()) else None
            mtime_ns = (lp_st.st_mtime_ns if lp_st else 0) ^ (ep_st.st_mtime_ns if ep_st else 0)
            size_sum = (lp_st.st_size if lp_st else 0) + (ep_st.st_size if ep_st else 0)
            cache_key = (log_str, err_log_str, mtime_ns, size_sum)
            with _DASHBOARD_CACHE_LOCK:
                cached = _FINISHED_BG_TAIL_CACHE.get(cache_key)
                if cached is not None:
                    return cached
        except OSError:
            cache_key = None

    tail_preview = ""
    if lp and lp.is_file():
        try:
            lns = read_log_tail(lp).splitlines()
            tail_preview = "\n".join(lns[-18:])[-2000:]
        except Exception:
            pass
    if ep and ep.is_file():
        try:
            elns = read_log_tail(ep).splitlines()
            if elns:
                tail_preview = (tail_preview + "\n[stderr]\n" + "\n".join(elns[-10:]))[-2400:].strip()
        except Exception:
            pass

    if cache_key is not None:
        with _DASHBOARD_CACHE_LOCK:
            if len(_FINISHED_BG_TAIL_CACHE) >= _FINISHED_BG_TAIL_CACHE_MAX:
                _FINISHED_BG_TAIL_CACHE.pop(next(iter(_FINISHED_BG_TAIL_CACHE)), None)
            _FINISHED_BG_TAIL_CACHE[cache_key] = tail_preview
    return tail_preview


def _snapshot_pty_rows() -> tuple[list[dict[str, Any]], tuple[Any, ...]]:
    try:
        from tools import shell as _shell_mod

        snap_fn = getattr(_shell_mod, "snapshot_pty_sessions", None)
        if callable(snap_fn):
            raw_items = list(snap_fn())
            rows: list[dict[str, Any]] = []
            sig_parts: list[Any] = []
            for item in raw_items:
                if isinstance(item, dict):
                    rows.append(item)
                    sig_parts.append((item.get("key"), item.get("pid"), item.get("running"), item.get("exit_code")))
            return rows, tuple(sig_parts)
    except Exception:
        pass

    pty_rows: list[dict[str, Any]] = []
    sig_parts = []
    try:
        pty_items = list(_PTY.items())
    except RuntimeError:
        pty_items = []
    for k, s in pty_items:
        try:
            proc = s["proc"]
            rc = proc.poll()
            with s["lock"]:
                buf_tail = s["buf"][-1200:]
            row = {
                "key": k,
                "name": s.get("display_name") or k,
                "project": s.get("project") or "global",
                "pid": proc.pid,
                "running": rc is None,
                "exit_code": rc,
                "cwd": s.get("cwd", ""),
                "cmd": str(s.get("cmd", ""))[:140],
                "tail_preview": buf_tail,
            }
            pty_rows.append(row)
            sig_parts.append((k, proc.pid, rc))
        except Exception:
            continue
    return pty_rows, tuple(sig_parts)


def _snapshot_py_spaces() -> tuple[list[dict[str, Any]], tuple[Any, ...]]:
    worker_map: dict[str, Any] = {}
    try:
        import sys as _sys

        repl_mod = _sys.modules.get("tools.python_repl")
        if repl_mod is not None:
            worker_map = getattr(repl_mod, "_PY_WORKERS", {}) or {}
    except Exception:
        worker_map = {}

    py_spaces: list[dict[str, Any]] = []
    sig_parts: list[Any] = []
    with _PY_LOCK:
        active_jobs_snap = dict(_PY_ACTIVE_JOBS)
        workers_snap = list(worker_map.items())
        legacy_snap = [(k, tuple(v.keys())) for k, v in list(_PY_SPACES.items()) if isinstance(v, dict)]

    seen_ns: set[str] = set()
    for k, w in workers_snap:
        seen_ns.add(k)
        alive = False
        wpid = 0
        try:
            alive = bool(w.is_alive())
            wpid = int(getattr(getattr(w, "proc", None), "pid", 0) or 0)
        except Exception:
            pass
        aj = active_jobs_snap.get(k, "")
        py_spaces.append({"namespace": k, "vars_count": 0, "worker_pid": wpid, "alive": alive, "active_job": aj})
        sig_parts.append((k, wpid, alive, aj))

    for k, keys_tuple in legacy_snap:
        if k in seen_ns:
            continue
        vc = len([vk for vk in keys_tuple if not str(vk).startswith("__")])
        aj = active_jobs_snap.get(k, "")
        py_spaces.append({"namespace": k, "vars_count": vc, "active_job": aj})
        sig_parts.append((k, vc, aj))
    return py_spaces, tuple(sig_parts)


def _build_dashboard_state() -> dict[str, Any]:
    global _DASHBOARD_CACHE_TS, _DASHBOARD_CACHE_SIG, _DASHBOARD_CACHE_DATA
    audit_log = _active_audit_log()
    try:
        astat = audit_log.stat() if audit_log.is_file() else None
        audit_sig = (str(audit_log), astat.st_mtime_ns if astat else 0, astat.st_size if astat else 0)
    except OSError:
        audit_sig = (str(audit_log), 0, 0)

    # Lock-protected shallow snapshots of mutable process registries (never mutate _BG during read-only poll).
    with _BG_REG_LOCK:
        bg_items: list[tuple[str, dict[str, Any], dict[str, Any]]] = [(k, dict(v), v) for k, v in list(_BG.items())]
    bg_sig = tuple(
        (k, id(orig), _bg_is_running(snap), _bg_exit_code(snap), snap.get("instance_id", ""))
        for k, snap, orig in bg_items
    )
    pty_rows, pty_sig = _snapshot_pty_rows()
    py_spaces, py_sig = _snapshot_py_spaces()
    in_flight_now = _snapshot_in_flight()
    with _IN_FLIGHT_LOCK:
        traces_copy = list(reversed(_THOUGHT_TRACE[-35:]))
        trace_sig = (len(_THOUGHT_TRACE), _THOUGHT_TRACE[-1].get("call_id") if _THOUGHT_TRACE else "")

    active_slug_sig = _get_active_project_slug_safe()
    full_sig = (
        audit_sig,
        bg_sig,
        pty_sig,
        py_sig,
        len(in_flight_now),
        trace_sig,
        active_slug_sig,
    )
    now_mono = time.monotonic()
    with _DASHBOARD_CACHE_LOCK:
        if (
            _DASHBOARD_CACHE_DATA is not None
            and _DASHBOARD_CACHE_SIG == full_sig
            and (now_mono - _DASHBOARD_CACHE_TS) < _DASHBOARD_CACHE_TTL_SEC
        ):
            return dict(_DASHBOARD_CACHE_DATA)

    tool_records, op_records = _load_audit_tail_cached(audit_log, max_bytes=max(_AUDIT_TAIL_BYTES, 262144))
    telem = _read_telemetry_summary(max_records=500, _tool_records=tool_records)
    now = time.time()

    recent_ops = op_records[-35:]
    guard_events = [r for r in op_records if str(r.get("op", "")).startswith("action_guard.")][-20:]

    bg_rows: list[dict[str, Any]] = []
    for k, v_snap, v_orig in bg_items:
        running = _bg_is_running(v_snap)
        rc = _bg_exit_code(v_snap)
        pid = _bg_pid(v_snap)
        inst_id = str(v_snap.get("instance_id") or "")
        if not inst_id and running:
            inst_id = job_instance(v_orig)
        tail_preview = _read_bg_tail_preview(
            str(v_snap.get("log") or ""),
            str(v_snap.get("err_log") or ""),
            is_running=running,
        )
        bg_rows.append(
            {
                "key": k,
                "instance_id": inst_id,
                "name": v_snap.get("display_name") or k,
                "project": v_snap.get("project") or ("system" if v_snap.get("internal") else "global"),
                "internal": bool(v_snap.get("internal", False)),
                "promoted": bool(v_snap.get("promoted", False)),
                "pid": pid,
                "running": running,
                "exit_code": rc,
                "elapsed_sec": round(now - float(v_snap["started_at"]), 1) if v_snap.get("started_at") else None,
                "cmd": str(v_snap.get("cmd", ""))[:180],
                "tail_preview": tail_preview,
            }
        )
    bg_rows.sort(key=lambda r: (not r["running"], r["internal"], -(r["elapsed_sec"] or 0)))

    cps = _list_checkpoints(None, True, limit=25)

    active_project: dict[str, Any] | None = None
    projects_compact: list[dict[str, Any]] = []
    active_todos: list[dict[str, Any]] = []
    try:
        from core.projects import get_active_project, list_projects, todo_op

        active_project = get_active_project()
        listed = list_projects(include_archived=True)
        raw_projects = list(listed.get("projects") or []) if isinstance(listed, dict) else []
        raw_projects.sort(key=lambda item: bool(item.get("archived", False)))
        for p in raw_projects[:60]:
            projects_compact.append(
                {
                    "slug": str(p.get("slug") or ""),
                    "root_path": str(p.get("root_path") or ""),
                    "source": str(p.get("source") or ""),
                    "stack": str(p.get("stack") or ""),
                    "git_branch": str(p.get("git_branch") or ""),
                    "pinned": bool(p.get("pinned", False)),
                    "archived": bool(p.get("archived", False)),
                    "active": bool(p.get("active", False)),
                    "last_verify": p.get("last_verify"),
                    "open_todos": int(p.get("open_todos", 0)),
                    "is_empty_skeleton": bool(p.get("is_empty_skeleton", False)),
                }
            )
        if isinstance(active_project, dict) and active_project.get("slug"):
            t_res = todo_op(str(active_project["slug"]), "list")
            if isinstance(t_res, dict) and t_res.get("ok"):
                active_todos = list(t_res.get("todos") or [])
    except Exception:
        active_project = None
        projects_compact = []
        active_todos = []

    result_state = {
        "ok": True,
        "server_pid": os.getpid(),
        "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "active_project": active_project,
        "projects": projects_compact,
        "active_todos": active_todos,
        "in_flight": in_flight_now,
        "thought_trace": traces_copy,
        "checkpoints": cps,
        "bg_jobs": bg_rows,
        "pty_sessions": pty_rows,
        "py_spaces": py_spaces,
        "recent_ops": list(reversed(recent_ops)),
        "guard_events": list(reversed(guard_events)),
        "telemetry": telem,
    }
    with _DASHBOARD_CACHE_LOCK:
        _DASHBOARD_CACHE_TS = time.monotonic()
        _DASHBOARD_CACHE_SIG = full_sig
        _DASHBOARD_CACHE_DATA = result_state
    return dict(result_state)
