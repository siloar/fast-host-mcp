"""Unified Project Control Plane tool: registry, repo map, structured git, todos, and verify."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

import core.runtime as _runtime
from core.codeintel import build_repo_map
from core.git_ops import run_git
from core.memory import canonical_project_slug
from core.projects import (
    archive_project,
    clear_active_project,
    create_project,
    discover_project_instructions,
    get_active_project,
    get_project,
    get_project_todos_summary,
    link_project,
    list_projects,
    pin_project,
    resolve_registered_project,
    scan_projects,
    set_active_project,
    todo_op,
    touch_project,
    unlink_project,
)
from core.telemetry import instrument
from core.verify import run_verify
from core.workspace import _build_first_call_project_context, _resolve_project_dir


def _caller_source() -> str:
    ch = _runtime._CHANNEL_CTX.get()
    if ch.startswith("overlay"):
        return "overlay"
    return "dashboard" if ch.startswith("dashboard") else "mcp"


def _resolve_target_project(slug: str) -> tuple[str | None, Path | None, dict[str, Any] | None]:
    raw = (slug or "").strip().strip("/")
    if not raw:
        active = get_active_project()
        if active is not None:
            rp = Path(str(active["root_path"]))
            if rp.is_dir():
                return str(active["slug"]), rp.resolve(), None
        candidates: list[str] = []
        try:
            listed = list_projects(include_archived=False)
            candidates = [str(p["slug"]) for p in listed.get("projects", [])[:8]]
        except Exception:
            pass
        return (
            None,
            None,
            {
                "ok": False,
                "code": "project_required",
                "active_project": None,
                "candidates": candidates,
                "hint": "Pass slug='<project>' or call project(action='select', slug='...') first.",
                "error": "No project slug provided and no active project is selected.",
            },
        )

    if ".." in Path(raw).parts:
        return None, None, {"ok": False, "code": "invalid_slug", "error": f"Invalid project slug: {slug!r}"}

    rec = get_project(raw)
    if rec is not None:
        rp = Path(str(rec["root_path"]))
        if rp.is_dir():
            return str(rec["slug"]), rp.resolve(), None
        return (
            None,
            None,
            {
                "ok": False,
                "code": "project_path_missing",
                "slug": str(rec["slug"]),
                "error": f"Registered project directory does not exist: {rp}",
            },
        )

    matched_info = resolve_registered_project(raw, allow_lazy_scan=True, fuzzy_threshold=0.80)
    matched = matched_info.get("project")
    if matched_info.get("ok") and matched is not None:
        rp = Path(str(matched["root_path"]))
        if rp.is_dir():
            return str(matched["slug"]), rp.resolve(), None
        return (
            None,
            None,
            {
                "ok": False,
                "code": "project_path_missing",
                "slug": str(matched["slug"]),
                "error": f"Registered project directory does not exist: {rp}",
            },
        )

    if matched_info.get("ambiguous"):
        return (
            None,
            None,
            {
                "ok": False,
                "code": "project_not_found",
                "ambiguous": True,
                "candidates": matched_info.get("candidates", []),
                "suggestions": matched_info.get("suggestions", []),
                "error": f"Ambiguous project '{raw}'. Specify an exact slug.",
            },
        )

    try:
        cand = _resolve_project_dir(raw, auto_create=False)
    except Exception as exc:
        return None, None, {"ok": False, "code": "invalid_slug", "error": str(exc)}
    if cand is not None and cand.is_dir():
        rp = cand.resolve()
        canon = canonical_project_slug(raw, rp, _runtime.WORKSPACES_ROOT)
        return canon, rp, None

    err: dict[str, Any] = {
        "ok": False,
        "code": "project_not_found",
        "error": f"Project '{raw}' not found.",
    }
    suggestions = matched_info.get("suggestions", [])[:5]
    if suggestions:
        err["suggestions"] = suggestions
        err["hint"] = f"Did you mean: {', '.join(suggestions)}?"
    return None, None, err


def _resolve_registry_slug(slug: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    raw = (slug or "").strip().strip("/")
    if not raw:
        active = get_active_project()
        if active is not None:
            return active, None
        return None, {
            "ok": False,
            "code": "project_required",
            "error": "Pass slug='<project>' or select an active project first.",
        }
    rec = get_project(raw)
    if rec is not None:
        return rec, None
    err: dict[str, Any] = {
        "ok": False,
        "code": "project_not_found",
        "error": f"Registered project not found: {raw}",
    }
    matched_info = resolve_registered_project(raw, allow_lazy_scan=False, fuzzy_threshold=0.75)
    suggestions = matched_info.get("suggestions", [])[:5]
    if suggestions:
        err["suggestions"] = suggestions
        err["hint"] = f"Did you mean: {', '.join(suggestions)}?"
    return None, err


@instrument
def project(
    action: Annotated[
        Literal[
            "list",
            "current",
            "select",
            "create",
            "link",
            "unlink",
            "scan",
            "pin",
            "archive",
            "map",
            "git",
            "todo",
            "verify",
        ],
        Field(description="Project action."),
    ] = "list",
    slug: Annotated[str, Field(description="Slug or fuzzy name (default: active).")] = "",
    path: Annotated[str, Field(description="Dir (link/scan), subdir (map), or git path.")] = "",
    query: Annotated[
        str,
        Field(
            description=(
                "git(status|diff_stat|diff|log|branches|worktrees), "
                "todo(list|set|add|start|done|block|remove|clear), verify(auto|test|lint|typecheck|build), or filter."
            )
        ),
    ] = "",
    content: Annotated[str, Field(description="Todo text/JSON, verify cmd, or description.")] = "",
    target: Annotated[
        str,
        Field(description="Todo id(s), git ref/count, or unpin|unarchive|include_archived|clear."),
    ] = "",
    max_chars: int = 4000,
) -> dict[str, Any]:
    """Manage projects, inspect repo map & git, track todos, and run compact verify."""
    act = (action or "list").strip().lower()
    tgt_low = (target or "").strip().lower()

    if act == "list":
        include_archived = tgt_low in ("include_archived", "all", "archived", "true", "1")
        return list_projects(query=query, include_archived=include_archived)

    if act == "current":
        raw_slug = (slug or "").strip().strip("/")
        if raw_slug:
            resolved_slug, proj_dir, err = _resolve_target_project(raw_slug)
            if err is not None or proj_dir is None or not resolved_slug:
                return err or {"ok": False, "code": "project_not_found", "error": f"Project '{raw_slug}' not found."}
            rec = get_project(resolved_slug)
            active = get_active_project()
            active_slug = str(active["slug"]) if active is not None else None
            instr_file, instr_excerpt = discover_project_instructions(proj_dir)
            todos_summary = get_project_todos_summary(resolved_slug, max_open=10)
            proj_info = (
                {k: v for k, v in rec.items() if k != "meta"}
                if rec is not None
                else {"slug": resolved_slug, "root_path": str(proj_dir)}
            )
            return {
                "ok": True,
                "active_project": active_slug,
                "project_slug": resolved_slug,
                "project_dir": str(proj_dir),
                "project": proj_info,
                "stack": (rec or {}).get("stack", ""),
                "git_branch": (rec or {}).get("git_branch", ""),
                "worktree_of": (rec or {}).get("worktree_of", ""),
                "instructions_file": instr_file,
                "instructions_excerpt": instr_excerpt,
                "last_verify": (rec or {}).get("last_verify"),
                "recent_files": (rec or {}).get("recent_files", []),
                "todos": todos_summary,
            }
        active = get_active_project()
        if active is None:
            return {
                "ok": True,
                "active_project": None,
                "project": None,
                "todos": {"open": [], "open_count": 0, "done_count": 0},
                "hint": "No active project set. Call project(action='list') and project(action='select', slug='...').",
            }
        act_slug = str(active["slug"])
        proj_dir = Path(str(active["root_path"])).resolve()
        instr_file, instr_excerpt = discover_project_instructions(proj_dir)
        todos_summary = get_project_todos_summary(act_slug, max_open=10)
        proj_info = {k: v for k, v in active.items() if k != "meta"}
        return {
            "ok": True,
            "active_project": act_slug,
            "project_dir": str(proj_dir),
            "project": proj_info,
            "stack": active.get("stack", ""),
            "git_branch": active.get("git_branch", ""),
            "worktree_of": active.get("worktree_of", ""),
            "instructions_file": instr_file,
            "instructions_excerpt": instr_excerpt,
            "last_verify": active.get("last_verify"),
            "recent_files": active.get("recent_files", []),
            "todos": todos_summary,
        }

    if act == "select":
        src = _caller_source()
        if tgt_low in ("clear", "none", "unset"):
            return clear_active_project(source=src)
        res = set_active_project(slug, source=src)
        if res.get("ok"):
            cur_ch = _runtime._CHANNEL_CTX.get()
            if not cur_ch.startswith(("dashboard", "overlay")) and not cur_ch.endswith((":py_host", ":batch")):
                try:
                    pdir = Path(str(res["project_dir"]))
                    ctx = _build_first_call_project_context(
                        str(res["active_project"]),
                        pdir,
                        cur_ch.split(":", 1)[0],
                    )
                    if ctx:
                        res = {**res, "_project_context": ctx}
                except Exception:
                    pass
        return res

    if act == "create":
        return create_project(slug, description=content)

    if act == "link":
        return link_project(path, slug=slug)

    if act == "unlink":
        if not (slug or "").strip():
            return {"ok": False, "code": "invalid_slug", "error": "slug is required for unlink."}
        return unlink_project(slug)

    if act == "scan":
        return scan_projects(extra_root=path or None)

    if act == "pin":
        rec, err = _resolve_registry_slug(slug)
        if err is not None or rec is None:
            return err or {"ok": False, "code": "project_not_found", "error": "Project not found."}
        if tgt_low in ("unpin", "false", "0", "off", "no"):
            want_pinned = False
        elif tgt_low in ("pin", "true", "1", "on", "yes"):
            want_pinned = True
        else:
            want_pinned = not bool(rec.get("pinned", False))
        return pin_project(str(rec["slug"]), pinned=want_pinned)

    if act == "archive":
        rec, err = _resolve_registry_slug(slug)
        if err is not None or rec is None:
            return err or {"ok": False, "code": "project_not_found", "error": "Project not found."}
        want_archived = tgt_low not in ("unarchive", "restore", "false", "0", "off", "no")
        return archive_project(str(rec["slug"]), archived=want_archived)

    if act == "map":
        resolved_slug, proj_dir, err = _resolve_target_project(slug)
        if err is not None or proj_dir is None or not resolved_slug:
            return err or {"ok": False, "code": "project_not_found", "error": "Project not found."}
        eff_max = max(1, min(int(max_chars), 20_000))
        res = build_repo_map(proj_dir, subdir=path, max_chars=eff_max)
        if isinstance(res, dict) and "project" not in res:
            res = {"project": resolved_slug, **res}
        touch_project(resolved_slug, min_interval_sec=120.0)
        return res

    if act == "git":
        resolved_slug, proj_dir, err = _resolve_target_project(slug)
        if err is not None or proj_dir is None or not resolved_slug:
            return err or {"ok": False, "code": "project_not_found", "error": "Project not found."}
        eff_max = max(256, min(int(max_chars), 20_000))
        res = run_git(proj_dir, sub=query or "status", path=path, target=target, max_chars=eff_max)
        if isinstance(res, dict) and "project" not in res:
            res = {"project": resolved_slug, **res}
        touch_project(resolved_slug, min_interval_sec=120.0)
        return res

    if act == "todo":
        resolved_slug, _, err = _resolve_target_project(slug)
        if err is not None or not resolved_slug:
            return err or {"ok": False, "code": "project_not_found", "error": "Project not found."}
        sub_q = (query or "list").strip().lower()
        res = todo_op(resolved_slug, sub=query or "list", content=content, target=target)
        touch_project(resolved_slug, min_interval_sec=120.0 if sub_q in ("list", "") else 0.0)
        return res

    if act == "verify":
        resolved_slug, proj_dir, err = _resolve_target_project(slug)
        if err is not None or proj_dir is None or not resolved_slug:
            return err or {"ok": False, "code": "project_not_found", "error": "Project not found."}
        eff_max = max(256, min(int(max_chars), 20_000))
        res = run_verify(proj_dir, kind=query or "auto", custom_cmd=content, max_chars=eff_max)
        if isinstance(res, dict):
            if "project" not in res:
                res = {"project": resolved_slug, **res}
            if "exit_code" in res:
                lv = {
                    "ok": bool(res.get("ok")),
                    "kind": str(res.get("kind") or query or "auto"),
                    "summary": str(res.get("summary") or res.get("error") or ("PASS" if res.get("ok") else "FAIL"))[
                        :200
                    ],
                }
                touch_project(resolved_slug, last_verify=lv)
            else:
                touch_project(resolved_slug)
        return res

    return {"ok": False, "code": "invalid_action", "error": f"Unknown project action: {action!r}"}
