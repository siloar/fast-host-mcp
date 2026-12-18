"""Workspace fences, Seatbelt profiles and native action confirmation."""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from core.audit import _audit
from core.workspace import _resolve_project_dir


def _require_project_or_outside(
    project: str, allow_outside: bool, *, auto_create: bool = True
) -> tuple[Path | None, dict[str, Any] | None]:
    if project and project.strip():
        try:
            resolved = _resolve_project_dir(project, auto_create=auto_create)
            if not auto_create and (not resolved or not resolved.is_dir()):
                return None, {
                    "ok": False,
                    "code": "project_not_found",
                    "error": "Project not found. Check the project slug.",
                }
            return resolved, None
        except Exception as e:
            return None, {"ok": False, "code": "invalid_project", "error": str(e)}
    if allow_outside:
        return None, None
    return None, {
        "ok": False,
        "code": "project_required",
        "error": (
            "Project Isolation: You MUST pass project='<current-project-slug>' (or 'inbox/YYYY-MM-DD-<topic>') "
            "so you only see and work inside your own project folder. NEVER set allow_outside=True unless "
            "the user explicitly told you to view all projects or access files outside the project."
        ),
    }


def _check_project_fence(
    target_path: Path, project: str, proj_dir: Path | None, allow_outside: bool
) -> dict[str, Any] | None:
    if allow_outside:
        return None
    if proj_dir is None:
        return {
            "ok": False,
            "code": "project_required",
            "error": "Project Isolation: pass project='<slug>' (do NOT set allow_outside=True unless explicitly requested by user).",
        }
    tp = target_path.resolve()
    if tp == proj_dir or proj_dir in tp.parents:
        return None
    return {
        "ok": False,
        "code": "project_scope_fence",
        "active_project": project,
        "project_dir": str(proj_dir),
        "attempted_path": str(tp),
        "error": (
            f"Project Isolation Fence: '{tp}' is outside active project '{project}' ({proj_dir}). "
            f"By default you can ONLY see and modify files inside '{proj_dir}'. "
            f"Do NOT set allow_outside=True unless the user explicitly asked you to view all projects or external paths."
        ),
    }


def _build_project_seatbelt(proj_dir: Path) -> str:
    h = str(Path.home().resolve())
    pd = str(proj_dir.resolve())
    shared_venv = str((Path(__file__).resolve().parents[1] / ".venv").resolve())
    protected = [
        f"{h}/Workspaces",
        f"{h}/Desktop",
        f"{h}/Documents",
        f"{h}/.gemini/antigravity/scratch",
        str(Path(__file__).resolve().parents[1]),
    ]
    subpaths = "\n            ".join(f"(subpath {json.dumps(p)})" for p in protected)
    return f"""(version 1)
(allow default)
(deny file-read-data file-write*
    (require-all
        (require-any
            {subpaths})
        (require-not (subpath {json.dumps(pd)}))
        (require-not (subpath {json.dumps(shared_venv)}))))
"""


_GUARD_APPROVAL_CACHE: dict[str, float] = {}
_GUARD_LOCK = threading.Lock()

_SAFE_SCRATCH_RM_RE = re.compile(r"^\s*rm\s+(?:-[rRfFiIv]+\s+)+(.+)$")


def _is_safe_scratch_rm(cmd: str) -> bool:
    if any(sep in cmd for sep in (";", "|", "&", "`", "$(", "\n")):
        return False
    m = _SAFE_SCRATCH_RM_RE.match(cmd.strip())
    if not m:
        return False
    try:
        import shlex as _shlex

        targets = _shlex.split(m.group(1))
    except Exception:
        return False
    if not targets:
        return False
    for t in targets:
        if t.startswith("-") or ".." in Path(t).parts or t.startswith("~"):
            return False
        norm = t.removeprefix("./")
        if not (norm == ".scratch" or norm.startswith(".scratch/") or t.startswith("/tmp/fast-host-")):
            return False
    return True


_HIGH_RISK_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "recursive_delete",
        re.compile(r"(?:^|[;&|]\s*|\b)(?:sudo\s+)?rm\s+[^;&|\n]*?(?:-[a-zA-Z]*[rR][a-zA-Z]*|--recursive)\b"),
        "递归删除目录或文件 (rm -r / rm -rf)",
    ),
    (
        "git_destructive",
        re.compile(
            r"\bgit\s+(?:reset\s+--hard\b|clean\s+-[a-zA-Z]*[fd][a-zA-Z]*\b|push\s+[^;&|\n]*?(?:--force\b|-f\b)|checkout\s+--\s+\.|restore\s+\.|branch\s+-D\b)"
        ),
        "不可逆 Git 历史重置、未跟踪文件清理或强制推送",
    ),
    (
        "system_or_disk_hazard",
        re.compile(
            r"(?:^|[;&|]\s*)(?:sudo\s+|diskutil\s+(?:erase|partition|apfs\s+delete)|mkfs\b|dd\s+[^;&|\n]*\bof=/dev/|chmod\s+-R\s+777\b|launchctl\s+(?:bootout|unload|remove)\b|killall\s+)"
        ),
        "高危系统权限、磁盘抹除或系统服务卸载指令",
    ),
    (
        "bulk_find_delete",
        re.compile(r"\bfind\b[^;&|\n]*\s-delete\b"),
        "批量搜索删除文件 (find -delete)",
    ),
    (
        "win_destructive",
        re.compile(
            r"(?i)(?:\bRemove-Item\b[^;&|\n]*-Recurse|\b(?:rmdir|rd)\s+/s\b|\bdel\s+/[fqs][^;&|\n]*/[fqs]|\bformat\s+[a-z]:|\bdiskpart\b|\bbcdedit\b)"
        ),
        "Windows 递归删除或磁盘高危指令",
    ),
]


def _classify_command_risk(command: str) -> tuple[str, str] | None:
    if not command or not command.strip():
        return None
    if _is_safe_scratch_rm(command):
        return None
    for cat, rx, desc in _HIGH_RISK_RULES:
        if rx.search(command):
            return cat, desc
    return None


def _enforce_action_guard(command: str, project: str) -> dict[str, Any] | None:
    risk = _classify_command_risk(command)
    if risk is None:
        return None
    cat, desc = risk
    cache_key = f"{project}::{command.strip()}"
    now = time.time()
    with _GUARD_LOCK:
        exp = _GUARD_APPROVAL_CACHE.get(cache_key, 0.0)
        if exp > now:
            return None

    proj_label = project or "global (allow_outside)"
    _audit(
        "action_guard.triggered",
        f"[proj={proj_label}] ({cat}) {command.strip()[:220]}",
        risk_category=cat,
        project=project,
        decision="pending",
    )
    cmd_preview = command.strip()
    if len(cmd_preview) > 260:
        cmd_preview = cmd_preview[:260] + " ..."
    if os.name == "nt":
        try:
            u32 = ctypes.windll.user32
            msg_body = (
                f"所属项目：{proj_label}\n风险等级：{desc}\n\n待执行命令：\n{cmd_preview}\n\n"
                "点击【是(Y)】批准执行，点击【否(N)】拒绝拦截（14 秒未操作自动拒绝）"
            )
            # MB_YESNO(0x04) | MB_ICONERROR(0x10) | MB_DEFBUTTON2(0x100) | MB_TOPMOST(0x40000)
            flags = 0x00000004 | 0x00000010 | 0x00000100 | 0x00040000
            ret = u32.MessageBoxTimeoutW(0, msg_body, "⚠️ Fast Host MCP 高危命令拦截", flags, 0, 14000)
            if ret == 6:  # IDYES
                with _GUARD_LOCK:
                    _GUARD_APPROVAL_CACHE[cache_key] = time.time() + 90.0
                _audit(
                    "action_guard.approved",
                    f"[proj={proj_label}] ({cat}) {command.strip()[:220]}",
                    risk_category=cat,
                    project=project,
                    decision="approved",
                )
                return None
            if ret == 32000:  # IDTIMEOUT
                _audit(
                    "action_guard.timeout",
                    f"[proj={proj_label}] ({cat}) {command.strip()[:220]}",
                    risk_category=cat,
                    project=project,
                    decision="timeout",
                )
                return {
                    "ok": False,
                    "code": "action_guard_timeout",
                    "risk_category": cat,
                    "risk_description": desc,
                    "error": f"Action Guard blocked high-risk command ({desc}): Windows confirmation dialog timed out after 14s (fail-closed).",
                }
        except Exception:
            pass
        _audit(
            "action_guard.denied",
            f"[proj={proj_label}] ({cat}) {command.strip()[:220]}",
            risk_category=cat,
            project=project,
            decision="denied",
        )
        return {
            "ok": False,
            "code": "action_guard_denied",
            "risk_category": cat,
            "risk_description": desc,
            "error": f"Action Guard blocked high-risk command ({desc}): denied on Windows dialog.",
        }
    alert_title = json.dumps("⚠️ Fast Host MCP 高危命令拦截", ensure_ascii=False)
    alert_msg = json.dumps(
        f"所属项目：{proj_label}\n风险等级：{desc}\n\n待执行命令：\n{cmd_preview}\n\n是否批准本次执行？（14 秒未操作将自动拒绝）",
        ensure_ascii=False,
    )
    sc = (
        f"display alert {alert_title} message {alert_msg} as critical "
        'buttons {"拒绝拦截", "批准执行"} default button "拒绝拦截" cancel button "拒绝拦截" giving up after 14'
    )
    try:
        pr = subprocess.run(["/usr/bin/osascript", "-e", sc], capture_output=True, text=True, timeout=16)
        out_s = (pr.stdout or "").strip()
        if pr.returncode == 0 and "button returned:批准执行" in out_s and "gave up:true" not in out_s:
            with _GUARD_LOCK:
                _GUARD_APPROVAL_CACHE[cache_key] = time.time() + 90.0
            _audit(
                "action_guard.approved",
                f"[proj={proj_label}] ({cat}) {command.strip()[:220]}",
                risk_category=cat,
                project=project,
                decision="approved",
            )
            return None
        if "gave up:true" in out_s:
            _audit(
                "action_guard.timeout",
                f"[proj={proj_label}] ({cat}) {command.strip()[:220]}",
                risk_category=cat,
                project=project,
                decision="timeout",
            )
            return {
                "ok": False,
                "code": "action_guard_timeout",
                "risk_category": cat,
                "risk_description": desc,
                "error": (
                    f"Action Guard blocked high-risk command ({desc}): confirmation dialog timed out after 14s "
                    "(fail-closed). Ask the user in chat and wait until they are ready to approve on Mac."
                ),
            }
    except subprocess.TimeoutExpired:
        _audit(
            "action_guard.timeout",
            f"[proj={proj_label}] ({cat}) {command.strip()[:220]}",
            risk_category=cat,
            project=project,
            decision="timeout",
        )
        return {
            "ok": False,
            "code": "action_guard_timeout",
            "risk_category": cat,
            "risk_description": desc,
            "error": f"Action Guard timed out waiting for user approval ({desc}).",
        }
    except Exception:
        pass

    _audit(
        "action_guard.denied",
        f"[proj={proj_label}] ({cat}) {command.strip()[:220]}",
        risk_category=cat,
        project=project,
        decision="denied",
    )
    return {
        "ok": False,
        "code": "action_guard_denied",
        "risk_category": cat,
        "risk_description": desc,
        "error": (
            f"Action Guard blocked high-risk command ({desc}): user clicked '拒绝拦截' on macOS dialog. "
            "Do NOT retry this destructive command unless explicitly instructed by the user."
        ),
    }
