"""Workspace fences, Seatbelt profiles and native action confirmation."""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from core.audit import _audit
from core.memory import canonical_project_slug
from core.projects import (
    ProjectFuzzyMatchError,
    ensure_scratch_git_excluded,
    get_active_project,
    get_scan_roots,
    list_projects,
    resolve_git_worktree_dirs,
    resolve_registered_project,
    touch_project,
)
from core.runtime import BG_LOG_DIR, WORKSPACES_ROOT
from core.workspace import _is_trusted_project_venv_symlink, _resolve_project_dir


def _require_project_or_outside(
    project: str,
    allow_outside: bool = False,
    *,
    auto_create: bool = True,
    allow_standalone: bool = False,
) -> tuple[Path | None, dict[str, Any] | None]:
    if project and project.strip():
        try:
            resolved = _resolve_project_dir(project, auto_create=auto_create)
            if not auto_create and (not resolved or not resolved.is_dir()):
                match_info = resolve_registered_project(project, allow_lazy_scan=False)
                suggestions = match_info.get("suggestions", [])[:5]
                err: dict[str, Any] = {
                    "ok": False,
                    "code": "project_not_found",
                    "error": f"Project '{project.strip()}' not found. Check the project slug.",
                }
                if suggestions:
                    err["suggestions"] = suggestions
                    err["hint"] = f"Did you mean: {', '.join(suggestions)}?"
                return None, err
            if resolved is not None and resolved.is_dir():
                try:
                    canon = canonical_project_slug(project, resolved, WORKSPACES_ROOT)
                    touch_project(canon)
                except Exception:
                    pass
            return resolved, None
        except ProjectFuzzyMatchError as e:
            return None, {
                "ok": False,
                "code": "project_not_found",
                "error": str(e),
                "suggestions": e.suggestions,
                "hint": f"Did you mean: {', '.join(e.suggestions)}? Pass the exact slug or call project(action='create', slug='...').",
            }
        except Exception as e:
            return None, {"ok": False, "code": "invalid_project", "error": str(e)}
    if allow_outside:
        return None, None

    active = get_active_project()
    if active is not None:
        act_p = Path(str(active["root_path"]))
        if act_p.is_dir():
            rp = act_p.resolve()
            ensure_scratch_git_excluded(rp)
            touch_project(str(active["slug"]))
            return rp, None

    if allow_standalone:
        return None, None

    candidates: list[str] = []
    try:
        listed = list_projects(include_archived=False)
        candidates = [str(p["slug"]) for p in listed.get("projects", [])[:8]]
    except Exception:
        pass
    return None, {
        "ok": False,
        "code": "project_required",
        "active_project": None,
        "candidates": candidates,
        "hint": "Pass project='<slug>' or call project(action='select', slug='...')",
        "error": (
            "No active project selected. Pass project='<slug>', call project(action='select', slug='...'), "
            "or pass allow_outside=True when working outside a registered project."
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
            "error": "No active project selected. Pass project='<slug>' or allow_outside=True.",
        }
    pd = proj_dir.resolve()
    tp = target_path.resolve()
    if tp == pd or pd in tp.parents:
        return None
    if _is_trusted_project_venv_symlink(target_path, pd):
        return None
    return {
        "ok": False,
        "code": "project_scope_fence",
        "active_project": project,
        "project_dir": str(pd),
        "attempted_path": str(tp),
        "error": (
            f"Path '{tp}' is outside active project '{project}' ({pd}). "
            f"Use a path inside '{pd}', switch projects with project(action='select'), "
            "or pass allow_outside=True to access external paths."
        ),
    }


def _build_project_seatbelt(proj_dir: Path) -> str:
    home_p = Path.home().resolve()
    h = str(home_p)
    pd_path = proj_dir.resolve()
    pd = str(pd_path)
    shared_venv = str((Path(__file__).resolve().parents[1] / ".venv").resolve())

    protected: list[str] = []
    seen_prot: set[str] = set()

    def _add_protected(raw_p: Path | str) -> None:
        try:
            rp = Path(raw_p).expanduser().resolve()
        except OSError:
            return
        if rp == rp.parent or rp == home_p:
            return
        s = str(rp)
        if s not in seen_prot:
            seen_prot.add(s)
            protected.append(s)

    for base in (
        f"{h}/Workspaces",
        f"{h}/Projects",
        f"{h}/Desktop",
        f"{h}/Documents",
        f"{h}/Downloads",
        f"{h}/.ssh",
        f"{h}/.aws",
        f"{h}/.gnupg",
        f"{h}/Library/Keychains",
        f"{h}/.gemini/antigravity/scratch",
        str(Path(__file__).resolve().parents[1]),
    ):
        _add_protected(base)

    try:
        for sr in get_scan_roots():
            _add_protected(sr)
    except Exception:
        pass

    exemptions: list[str] = []
    seen_ex: set[str] = set()

    def _add_exempt(raw_p: Path | str) -> None:
        try:
            rp = Path(raw_p).expanduser().resolve()
        except OSError:
            return
        s = str(rp)
        if s not in seen_ex:
            seen_ex.add(s)
            exemptions.append(s)

    _add_exempt(pd_path)
    _add_exempt(shared_venv)

    # Exempt git worktree commondir (and gitdir) so git works inside worktrees under Seatbelt
    if (pd_path / ".git").is_file():
        git_dir, common_dir = resolve_git_worktree_dirs(pd_path)
        if common_dir is not None:
            _add_exempt(common_dir)
        if git_dir is not None:
            try:
                if common_dir is None or not git_dir.is_relative_to(common_dir):
                    _add_exempt(git_dir)
            except OSError:
                _add_exempt(git_dir)

    ancestor_literals: list[str] = []
    seen_anc: set[str] = set()
    for ex in exemptions:
        cur_p = Path(ex).parent
        while cur_p != cur_p.parent and cur_p != home_p:
            s_anc = str(cur_p)
            if s_anc not in seen_anc and s_anc not in seen_ex:
                seen_anc.add(s_anc)
                ancestor_literals.append(s_anc)
            cur_p = cur_p.parent

    write_protected_files: list[str] = []
    seen_wpf: set[str] = set()
    for cfg in (".zshrc", ".bashrc", ".zprofile", ".bash_profile", ".gitconfig"):
        raw_cfg = home_p / cfg
        cands = [raw_cfg]
        try:
            cands.append(raw_cfg.resolve())
        except OSError:
            pass
        for cand in cands:
            s_cfg = str(cand)
            if s_cfg not in seen_wpf:
                seen_wpf.add(s_cfg)
                write_protected_files.append(s_cfg)

    subpaths = "\n            ".join(f"(subpath {json.dumps(p)})" for p in protected)
    exempt_clauses = "\n        ".join(f"(require-not (subpath {json.dumps(p)}))" for p in exemptions)
    anc_read_clauses = "\n        ".join(
        [f"(require-not (subpath {json.dumps(p)}))" for p in exemptions]
        + [f"(require-not (literal {json.dumps(a)}))" for a in ancestor_literals]
    )
    wpf_clauses = "\n        ".join(f"(literal {json.dumps(p)})" for p in write_protected_files)
    worker_script = json.dumps(str((Path(__file__).resolve().parents[1] / "tools" / "python_repl.py").resolve()))
    swift_cache = json.dumps(f"{h}/Library/Caches/org.swift.swiftpm")
    dev_dir = json.dumps(f"{h}/Library/Developer")
    return f"""(version 1)
(allow default)
(deny file-read-data
    (require-all
        (require-any
            {subpaths})
        {anc_read_clauses}))
(deny file-write*
    (require-all
        (require-any
            {subpaths})
        {exempt_clauses}))
(deny file-write*
    (require-any
        {wpf_clauses}))
(allow process-info-pidinfo)
(allow file-read-data
    (literal {worker_script}))
(allow file-read* file-write*
    (subpath "/var/folders")
    (subpath "/private/var/folders")
    (subpath {swift_cache})
    (subpath {dev_dir}))
"""


_GUARD_APPROVAL_CACHE: dict[str, float] = {}
_GUARD_LOCK = threading.Lock()

_SAFE_SCRATCH_RM_RE = re.compile(r"^\s*rm\s+(?:-[rRfFiIv]+\s+)+(.+)$")


def _is_safe_temp_rm_target(raw_target: str) -> bool:
    """Allow removing fast-host temporary artifacts inside BG_LOG_DIR or tempdir/fast-host-*."""
    try:
        tp_raw = Path(raw_target)
        if not tp_raw.is_absolute():
            return False
        tp = tp_raw.resolve()
    except OSError:
        return False

    try:
        bg_root = BG_LOG_DIR.resolve()
        if tp == bg_root or bg_root in tp.parents:
            return True
    except OSError:
        pass

    temp_roots: list[Path] = []
    for cand in (Path(tempfile.gettempdir()), BG_LOG_DIR.parent):
        try:
            rc = cand.resolve()
            if rc not in temp_roots:
                temp_roots.append(rc)
        except OSError:
            continue
    for root in temp_roots:
        try:
            rel = tp.relative_to(root)
        except ValueError:
            continue
        if rel.parts and rel.parts[0].startswith("fast-host-"):
            return True
    return False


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
        norm = t.replace("\\", "/").removeprefix("./")
        if not (norm == ".scratch" or norm.startswith(".scratch/") or _is_safe_temp_rm_target(t)):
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
            f"Confirmation declined on macOS dialog ({desc}). "
            "The command was not executed; await explicit user direction before retrying."
        ),
    }
