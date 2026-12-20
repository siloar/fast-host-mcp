"""Tool instrumentation, live events, HUD and dashboard state."""

from __future__ import annotations

import functools
import inspect
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

from mcp.types import ImageContent, TextContent

from core.audit import _REDACT_RE, _redact_text, _write_audit_jsonl
from core.checkpoints import _list_checkpoints
from core.jobs import (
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
    _PY_SPACES,
    _THOUGHT_TRACE,
    AUDIT_BACKUPS,
    AUDIT_LOG,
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
)

_STEP_PREFIX_RE = re.compile(r"^\s*\[?(?:step|阶段|步骤)?\s*(\d+)\s*/\s*(\d+)\]?\s*[:：\-·]?\s*(.*)$", re.IGNORECASE)


def _parse_step_prefix(intent_str: str) -> tuple[int, int, str]:
    if not intent_str:
        return 0, 0, ""
    m = _STEP_PREFIX_RE.match(intent_str.strip())
    if m:
        return int(m.group(1)), int(m.group(2)), m.group(3).strip()
    return 0, 0, intent_str.strip()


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
            "outline",
            "list",
            "find",
            "grep",
            "read_image",
            "ocr",
            "workspaces",
            "checkpoints",
            "diff_checkpoint",
            "memory_read",
            "memory_search",
            "memory_index",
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
            if ln.strip() and not ln.strip().startswith(("#", "import ", "from ", "host.step"))
        ]
        hint = code_lns[0][:44] if code_lns else "python"
        return _scrub_home_display(f"py · {hint}", 52)
    if tool_name == "ego":
        return f"ego.{action_val or 'nodejs'}"
    if tool_name == "batch":
        calls = bound.get("calls")
        n_c = len(calls) if isinstance(calls, list) else 0
        return f"batch ({n_c} calls)"
    if tool_name in {"bg", "pty_term"}:
        nm = str(bound.get("name") or "").strip()
        return f"{tool_name}.{action_val}" + (f" ({nm})" if nm else "")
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
        if action_val == "read_image":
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
                "intent": ent["intent"],
                "step_curr": ent["step_curr"],
                "step_total": ent["step_total"],
                "step_title": ent["step_title"],
                "detail": ent["detail"],
                "mood": ent.get("mood", "thinking"),
                "phase_tag": ent.get("phase_tag", "🧪 假设验证"),
                "target_badge": ent.get("target_badge", ""),
                "diff_plus": int(ent.get("diff_plus", 0)),
                "diff_minus": int(ent.get("diff_minus", 0)),
                "last_observation": ent.get("last_observation", ""),
                "causal_prev": causal_prev,
                "thoughts": list(ent.get("thoughts", []))[-10:],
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
            text_blob = json.dumps(res, ensure_ascii=False)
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
        err_code = "timeout" if (isinstance(meta_dict, dict) and meta_dict.get("timeout")) else "tool_error"
    spilled = "full output saved to '" in text_blob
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
                new_list[0] = TextContent(type="text", text=json.dumps(meta, ensure_ascii=False))
                return new_list
        except Exception:
            pass
    return res


def _extract_effective_project_from_bound(tool_name: str, bound: dict[str, Any]) -> tuple[str, bool]:
    p_val = str(bound.get("project") or "").strip()
    o_val = bool(bound.get("allow_outside", False))
    if not p_val and tool_name == "batch":
        for item in (bound.get("calls") or [])[:20]:
            if isinstance(item, dict) and isinstance(item.get("args"), dict):
                cand_p = str(item["args"].get("project") or "").strip()
                if cand_p:
                    p_val = cand_p
                    o_val = o_val or bool(item["args"].get("allow_outside", False))
                    break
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
        intent_val = _redact_text(str(bound.get("intent") or "").strip(), 220)
        s_curr, s_tot, s_clean = _parse_step_prefix(intent_val)
        detail_str = _summarize_tool_args(bound)
        cur_ch = _CHANNEL_CTX.get()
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
                    if intent_val:
                        parent_ent.setdefault("thoughts", []).append(intent_val)
        else:
            fallback_title = f"{tool_name}.{action_val}" if action_val else tool_name
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT[call_id] = {
                    "call_id": call_id,
                    "channel": cur_ch,
                    "tool": tool_name,
                    "action": action_val,
                    "sub_action": "",
                    "project": proj_val,
                    "intent": intent_val,
                    "step_curr": s_curr,
                    "step_total": s_tot,
                    "step_title": s_clean or intent_val or detail_str[:90] or fallback_title,
                    "detail": detail_str,
                    "mood": init_mood,
                    "phase_tag": init_phase,
                    "target_badge": init_badge,
                    "diff_plus": 0,
                    "diff_minus": 0,
                    "last_observation": "",
                    "thoughts": [],
                    "started_at": time.time(),
                    "live_buf": None,
                    "live_log_path": "",
                }
            cid_tok = _ACTIVE_CALL_ID.set(call_id)

        def _finish_in_flight(ok_flag: bool, code_str: str, elapsed_ms: float, res_obj: Any = None) -> None:
            if cid_tok is None:
                return
            _ACTIVE_CALL_ID.reset(cid_tok)
            with _IN_FLIGHT_LOCK:
                popped = _IN_FLIGHT.pop(call_id, None)
            if popped is not None and (intent_val or popped.get("thoughts") or tool_name != "sys_info"):
                d_plus = int(popped.get("diff_plus", 0))
                d_minus = int(popped.get("diff_minus", 0))
                obs_txt, sig_tail = _extract_result_observation(
                    tool_name, action_val, bound, res_obj, ok_flag, code_str, d_plus, d_minus
                )
                if popped.get("last_observation") and ok_flag:
                    obs_txt = f"{popped['last_observation']} · {obs_txt}"[:140]
                fin_mood, fin_phase = _classify_cognitive_state(
                    tool_name,
                    action_val,
                    bound,
                    ok_flag=ok_flag,
                    is_bg=("转后台" in obs_txt),
                )
                if popped.get("custom_phase") and ok_flag:
                    fin_phase = str(popped["custom_phase"])
                trace_rec = {
                    "call_id": call_id,
                    "ts": time.strftime("%H:%M:%S"),
                    "epoch_ms": int(time.time() * 1000),
                    "channel": cur_ch,
                    "tool": tool_name,
                    "action": action_val,
                    "project": proj_val or "global",
                    "intent": popped.get("intent", ""),
                    "step_curr": popped.get("step_curr", 0),
                    "step_total": popped.get("step_total", 0),
                    "step_title": popped.get("step_title", ""),
                    "detail": _scrub_home_display(popped.get("detail", ""), 120),
                    "mood": fin_mood,
                    "phase_tag": fin_phase,
                    "target_badge": popped.get("target_badge", init_badge),
                    "diff_plus": d_plus,
                    "diff_minus": d_minus,
                    "observation": obs_txt,
                    "signal_tail": sig_tail,
                    "thoughts": list(popped.get("thoughts", []))[-10:],
                    "ok": ok_flag,
                    "code": code_str,
                    "ms": elapsed_ms,
                }
                with _IN_FLIGHT_LOCK:
                    _THOUGHT_TRACE.append(trace_rec)
                    if len(_THOUGHT_TRACE) > 60:
                        del _THOUGHT_TRACE[:-60]

        is_top_agent_call = (not cur_ch.startswith("dashboard")) and (not cur_ch.endswith((":py_host", ":batch")))
        eff_proj_slug, eff_outside = _extract_effective_project_from_bound(tool_name, bound)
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
            _write_audit_jsonl(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
                    "epoch_ms": int(now * 1000),
                    "kind": "tool_call",
                    "channel": cur_ch,
                    "tool": tool_name,
                    "action": action_val,
                    "project": proj_val,
                    "allow_outside": outside_val,
                    "intent": intent_val,
                    "ok": False,
                    "code": type(exc).__name__,
                    "ms": ms,
                    "resp_chars": 0,
                    "spilled": False,
                    "promoted_bg": False,
                    "detail": detail_str,
                }
            )
            raise
        ms = round((time.perf_counter() - t0) * 1000, 1)
        ok, err_code, resp_chars, spilled, promoted_bg = _inspect_tool_result(res)
        if is_top_agent_call:
            post_pdir: Path | None = None
            if eff_proj_slug:
                try:
                    post_pdir = _resolve_project_dir(eff_proj_slug, auto_create=False)
                except Exception:
                    post_pdir = None
            proj_ctx = (
                _build_first_call_project_context(eff_proj_slug, post_pdir, cur_ch.split(":", 1)[0])
                if (ok and post_pdir is not None)
                else None
            )
            if post_pdir is not None and post_pdir.is_dir():
                with _EVENT_LOCK:
                    _LAST_PROJ_SCAN_NS[_proj_event_key(post_pdir)] = time.time_ns()
            piggy_events = _drain_project_events(post_pdir, eff_outside)
            res = _attach_piggyback_payload(res, proj_ctx, piggy_events)
        _finish_in_flight(ok, err_code, ms, res)
        now = time.time()
        _write_audit_jsonl(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
                "epoch_ms": int(now * 1000),
                "kind": "tool_call",
                "channel": cur_ch,
                "tool": tool_name,
                "action": action_val,
                "project": proj_val,
                "allow_outside": outside_val,
                "intent": intent_val,
                "ok": ok,
                "code": err_code,
                "ms": ms,
                "resp_chars": resp_chars,
                "spilled": spilled,
                "promoted_bg": promoted_bg,
                "detail": detail_str,
            }
        )
        return res

    return _instrumented


def _read_telemetry_summary(max_records: int = 500) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    candidates = [Path(f"{AUDIT_LOG}.1"), AUDIT_LOG]
    for fp in candidates:
        if not fp.is_file():
            continue
        try:
            for ln in fp.read_text(encoding="utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s.startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict) and obj.get("kind") == "tool_call":
                        records.append(obj)
                except Exception:
                    continue
        except Exception:
            continue

    sampled = records[-max_records:]
    by_channel: dict[str, int] = {}
    tool_buckets: dict[str, dict[str, Any]] = {}
    for r in sampled:
        ch = str(r.get("channel") or "local")
        by_channel[ch] = by_channel.get(ch, 0) + 1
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
        "audit_log": str(AUDIT_LOG),
        "audit_bytes": AUDIT_LOG.stat().st_size if AUDIT_LOG.is_file() else 0,
        "max_bytes_per_segment": AUDIT_MAX_BYTES,
        "backup_segments": AUDIT_BACKUPS,
        "sampled_tool_calls": len(sampled),
        "by_channel": by_channel,
        "by_tool": by_tool,
        "recent_calls": recent,
    }


def _build_dashboard_state() -> dict[str, Any]:
    telem = _read_telemetry_summary(max_records=500)
    now = time.time()

    op_records: list[dict[str, Any]] = []
    for fp in (Path(f"{AUDIT_LOG}.1"), AUDIT_LOG):
        if not fp.is_file():
            continue
        try:
            for ln in fp.read_text(encoding="utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s.startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict) and obj.get("kind") == "op":
                        op_records.append(obj)
                except Exception:
                    continue
        except Exception:
            continue

    recent_ops = op_records[-35:]
    guard_events = [r for r in op_records if str(r.get("op", "")).startswith("action_guard.")][-20:]

    bg_rows: list[dict[str, Any]] = []
    for k, v in list(_BG.items()):
        running = _bg_is_running(v)
        rc = _bg_exit_code(v)
        pid = _bg_pid(v)
        tail_preview = ""
        lp = Path(v.get("log", ""))
        if lp.is_file():
            try:
                lns = read_log_tail(lp).splitlines()
                tail_preview = "\n".join(lns[-18:])[-2000:]
            except Exception:
                pass
        ep = Path(v["err_log"]) if v.get("err_log") else None
        if ep and ep.is_file():
            try:
                elns = read_log_tail(ep).splitlines()
                if elns:
                    tail_preview = (tail_preview + "\n[stderr]\n" + "\n".join(elns[-10:]))[-2400:].strip()
            except Exception:
                pass
        bg_rows.append(
            {
                "key": k,
                "instance_id": job_instance(v),
                "name": v.get("display_name") or k,
                "project": v.get("project") or ("system" if v.get("internal") else "global"),
                "internal": bool(v.get("internal", False)),
                "promoted": bool(v.get("promoted", False)),
                "pid": pid,
                "running": running,
                "exit_code": rc,
                "elapsed_sec": round(now - float(v["started_at"]), 1) if v.get("started_at") else None,
                "cmd": str(v.get("cmd", ""))[:180],
                "tail_preview": tail_preview,
            }
        )
    bg_rows.sort(key=lambda r: (not r["running"], r["internal"], -(r["elapsed_sec"] or 0)))

    pty_rows: list[dict[str, Any]] = []
    for k, s in list(_PTY.items()):
        rc = s["proc"].poll()
        with s["lock"]:
            buf_tail = s["buf"][-1200:]
        pty_rows.append(
            {
                "key": k,
                "name": s.get("display_name") or k,
                "project": s.get("project") or "global",
                "pid": s["proc"].pid,
                "running": rc is None,
                "exit_code": rc,
                "cwd": s.get("cwd", ""),
                "cmd": str(s.get("cmd", ""))[:140],
                "tail_preview": buf_tail,
            }
        )

    py_spaces = [
        {
            "namespace": k,
            "vars_count": len([vk for vk in v.keys() if not vk.startswith("__")]),
            "active_job": _PY_ACTIVE_JOBS.get(k, ""),
        }
        for k, v in list(_PY_SPACES.items())
    ]

    in_flight_now = _snapshot_in_flight()
    with _IN_FLIGHT_LOCK:
        traces_copy = list(reversed(_THOUGHT_TRACE[-35:]))
    cps = _list_checkpoints(None, True, limit=25)

    return {
        "ok": True,
        "server_pid": os.getpid(),
        "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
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


def _build_hud_state() -> dict[str, Any]:
    now = time.time()
    now_ms = int(now * 1000)
    in_flight_now = _snapshot_in_flight()
    running_bg = []
    for k, v in list(_BG.items()):
        if v.get("internal") or not _bg_is_running(v):
            continue
        lp = Path(v.get("log", ""))
        tail_ln = ""
        if lp.is_file():
            try:
                lns = [x for x in read_log_tail(lp).splitlines() if x.strip()]
                tail_ln = "\n".join(lns[-4:])[-400:]
            except Exception:
                pass
        running_bg.append(
            {
                "key": k,
                "instance_id": job_instance(v),
                "name": v.get("display_name") or k,
                "project": v.get("project") or "global",
                "elapsed_sec": round(now - float(v.get("started_at", now)), 1),
                "cmd": _scrub_home_display(str(v.get("cmd", "")), 120),
                "tail": _scrub_home_display(tail_ln, 380),
            }
        )
    running_bg.sort(key=lambda x: float(x.get("elapsed_sec") or 0))
    with _IN_FLIGHT_LOCK:
        recent_tr = list(reversed(_THOUGHT_TRACE[-14:]))

    fresh_bgs = [
        b for b in running_bg if float(b.get("elapsed_sec") or 0) < 35.0 or str(b.get("name") or "").startswith("job_")
    ]

    latest = recent_tr[0] if recent_tr else None
    latest_age_ms = max(0, now_ms - int(latest.get("epoch_ms") or 0)) if latest else 999999

    mood = "idle"
    focus_mode = "idle"
    if in_flight_now:
        mood = str(in_flight_now[0].get("mood") or "thinking")
        focus_mode = "in_flight"
    elif latest and latest.get("ok") is False and latest_age_ms <= 6800:
        mood = "error"
        focus_mode = "recent_trace"
    elif fresh_bgs:
        mood = "waiting"
        focus_mode = "running_bg"
    elif latest and latest.get("ok") is True and latest_age_ms <= 5500:
        mood = "celebrate"
        focus_mode = "recent_trace"
    elif running_bg:
        mood = "idle"
        focus_mode = "steady_bg"

    tot_plus = sum(int(t.get("diff_plus") or 0) for t in recent_tr)
    tot_minus = sum(int(t.get("diff_minus") or 0) for t in recent_tr)
    last_epoch = int(recent_tr[0].get("epoch_ms") or 0) if recent_tr else 0

    return {
        "ok": True,
        "active": bool(in_flight_now or fresh_bgs),
        "has_steady_bg": bool(running_bg and not fresh_bgs),
        "in_flight": in_flight_now,
        "running_bg": running_bg,
        "recent_traces": recent_tr,
        "companion": {
            "mood": mood,
            "focus_mode": focus_mode,
            "steps_cached": len(recent_tr),
            "recent_diff_plus": tot_plus,
            "recent_diff_minus": tot_minus,
            "last_epoch_ms": last_epoch,
            "server_epoch_ms": now_ms,
        },
    }
