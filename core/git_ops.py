"""Strictly read-only structured Git operations (cross-platform, injection-safe)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from core.execution import _subproc_platform_kwargs, cap_payload_text

ALLOWED_GIT_SUBCOMMANDS = ("status", "diff_stat", "diff", "log", "branches", "worktrees")
_MAX_STATUS_ITEMS = 200
_MAX_BRANCHES = 200
_GIT_TIMEOUT_SEC = 20


def _git_env() -> dict[str, str]:
    kw = _subproc_platform_kwargs()
    env = dict(kw.get("env") or os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.setdefault("PYTHONUTF8", "1")
    return env


def _exec_git(git_bin: str, args: list[str], cwd: Path, timeout_sec: int = _GIT_TIMEOUT_SEC) -> dict[str, Any]:
    kw = _subproc_platform_kwargs()
    kw["env"] = _git_env()
    cmd = [git_bin, "-c", "core.quotepath=false", *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout_sec,
            **kw,
        )
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit_code": -1, "timeout": True, "stdout": "", "stderr": f"git timed out after {timeout_sec}s"}
    except Exception as e:
        return {"ok": False, "exit_code": -1, "stdout": "", "stderr": f"{type(e).__name__}: {e}"}


def _validate_target(target: str) -> tuple[str, dict[str, Any] | None]:
    t = (target or "").strip()
    if not t:
        return "", None
    if t.startswith("-") or "\x00" in t or any(ch.isspace() or ord(ch) < 32 for ch in t):
        return "", {
            "ok": False,
            "code": "invalid_git_target",
            "error": "Invalid git target/ref: must not start with '-' or contain whitespace/control characters.",
        }
    return t, None


def _validate_path(proj_dir: Path, path: str) -> tuple[str, dict[str, Any] | None]:
    raw = (path or "").strip()
    if not raw:
        return "", None
    if "\x00" in raw:
        return "", {"ok": False, "code": "invalid_git_path", "error": "Invalid path containing null byte."}
    p_obj = Path(raw)
    cand = p_obj.resolve() if p_obj.is_absolute() else (proj_dir / p_obj).resolve()
    if cand != proj_dir and proj_dir not in cand.parents:
        return "", {
            "ok": False,
            "code": "path_outside_project",
            "error": f"Path '{raw}' resolves outside project root '{proj_dir}'.",
        }
    rel = "." if cand == proj_dir else cand.relative_to(proj_dir).as_posix()
    return rel, None


def _not_a_git_repo_payload(sub: str) -> dict[str, Any]:
    return {
        "ok": True,
        "is_git_repo": False,
        "code": "not_a_git_repo",
        "sub": sub,
        "note": "Not a git repository",
    }


def _is_git_repo_dir(git_bin: str, root: Path) -> bool:
    if (root / ".git").exists():
        return True
    probe = _exec_git(git_bin, ["rev-parse", "--is-inside-work-tree"], root, timeout_sec=5)
    return bool(probe["ok"] and probe["stdout"].strip().lower() == "true")


def _git_error(sub: str, res: dict[str, Any]) -> dict[str, Any]:
    err = (res.get("stderr") or res.get("stdout") or "git command failed").strip()
    if res.get("timeout"):
        return {"ok": False, "code": "git_timeout", "sub": sub, "error": err}
    if "not a git repository" in err.lower():
        return _not_a_git_repo_payload(sub)
    return {"ok": False, "code": "git_error", "sub": sub, "exit_code": res.get("exit_code", -1), "error": err}


def _parse_status_v2(stdout: str) -> dict[str, Any]:
    branch = ""
    upstream = ""
    ahead = 0
    behind = 0
    staged: list[str] = []
    modified: list[str] = []
    untracked: list[str] = []
    conflicts: list[str] = []
    truncated = False

    def _append_capped(bucket: list[str], item: str) -> None:
        nonlocal truncated
        if len(bucket) < _MAX_STATUS_ITEMS:
            bucket.append(item)
        else:
            truncated = True

    for line in stdout.splitlines():
        if not line:
            continue
        if line.startswith("# branch.head "):
            branch = line[len("# branch.head ") :].strip()
        elif line.startswith("# branch.upstream "):
            upstream = line[len("# branch.upstream ") :].strip()
        elif line.startswith("# branch.ab "):
            parts = line[len("# branch.ab ") :].split()
            for pt in parts:
                if pt.startswith("+") and pt[1:].isdigit():
                    ahead = int(pt[1:])
                elif pt.startswith("-") and pt[1:].isdigit():
                    behind = int(pt[1:])
        elif line.startswith("1 "):
            fields = line.split(" ", 8)
            if len(fields) == 9:
                xy, fpath = fields[1], fields[8]
                if len(xy) >= 2:
                    if xy[0] != ".":
                        _append_capped(staged, fpath)
                    if xy[1] != ".":
                        _append_capped(modified, fpath)
        elif line.startswith("2 "):
            fields = line.split(" ", 9)
            if len(fields) == 10:
                xy, path_pair = fields[1], fields[9]
                if "\t" in path_pair:
                    new_p, old_p = path_pair.split("\t", 1)
                    label = f"{old_p} -> {new_p}"
                else:
                    label = path_pair
                if len(xy) >= 2:
                    if xy[0] != ".":
                        _append_capped(staged, label)
                    if xy[1] != ".":
                        _append_capped(modified, label)
        elif line.startswith("u "):
            fields = line.split(" ", 10)
            if len(fields) == 11:
                _append_capped(conflicts, fields[10])
                _append_capped(modified, fields[10])
        elif line.startswith("? "):
            _append_capped(untracked, line[2:])

    dirty = bool(staged or modified or untracked or conflicts)
    out: dict[str, Any] = {
        "ok": True,
        "sub": "status",
        "branch": branch,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "dirty": dirty,
        "staged": staged,
        "modified": modified,
        "untracked": untracked,
    }
    if conflicts:
        out["conflicts"] = conflicts
    if truncated:
        out["truncated"] = True
    return out


def _parse_worktrees(stdout: str) -> list[dict[str, Any]]:
    worktrees: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None:
            worktrees.append(cur)
            cur = None

    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            _flush()
            continue
        if line.startswith("worktree "):
            _flush()
            cur = {"path": line[len("worktree ") :], "head": "", "branch": "", "bare": False}
        elif cur is not None:
            if line.startswith("HEAD "):
                cur["head"] = line[len("HEAD ") :].strip()
            elif line.startswith("branch "):
                ref = line[len("branch ") :].strip()
                cur["branch"] = ref.removeprefix("refs/heads/")
            elif line == "bare":
                cur["bare"] = True
            elif line == "detached":
                cur["branch"] = "(detached)"
    _flush()
    return worktrees


def run_git(
    proj_dir: Path,
    sub: str = "status",
    path: str = "",
    target: str = "",
    max_chars: int = 8000,
) -> dict[str, Any]:
    """Execute a strictly read-only git inspection subcommand inside proj_dir."""
    sub_norm = (sub or "status").strip().lower()
    if sub_norm not in ALLOWED_GIT_SUBCOMMANDS:
        return {
            "ok": False,
            "code": "invalid_git_subcommand",
            "error": (
                f"Unsupported git subcommand '{sub}'. "
                f"Allowed read-only subcommands: {', '.join(ALLOWED_GIT_SUBCOMMANDS)}."
            ),
        }

    root = Path(proj_dir).expanduser().resolve()
    if not root.is_dir():
        return {"ok": False, "code": "not_found", "error": f"Project directory not found: {root}"}

    git_bin = shutil.which("git")
    if not git_bin:
        return {"ok": False, "code": "git_not_found", "error": "git executable not found in PATH."}

    target_clean, target_err = _validate_target(target)
    if target_err:
        return target_err

    rel_path, path_err = _validate_path(root, path)
    if path_err:
        return path_err

    if not _is_git_repo_dir(git_bin, root):
        return _not_a_git_repo_payload(sub_norm)

    eff_max_chars = max(256, int(max_chars))

    if sub_norm == "status":
        args = ["status", "--porcelain=v2", "--branch"]
        if rel_path:
            args.extend(["--", rel_path])
        res = _exec_git(git_bin, args, root)
        if not res["ok"]:
            return _git_error(sub_norm, res)
        return _parse_status_v2(res["stdout"])

    if sub_norm == "diff_stat":
        args = ["diff", "--stat"]
        if target_clean in ("staged", "cached"):
            args.append("--cached")
        elif target_clean:
            args.append(target_clean)
        if rel_path:
            args.extend(["--", rel_path])
        res = _exec_git(git_bin, args, root)
        if not res["ok"]:
            return _git_error(sub_norm, res)
        raw = res["stdout"]
        capped, meta = cap_payload_text(raw, label="git_diff_stat", proj_dir=root, limit=eff_max_chars)
        out: dict[str, Any] = {
            "ok": True,
            "sub": "diff_stat",
            "target": target_clean,
            "stat": capped,
            "empty": not bool(raw.strip()),
        }
        if meta:
            out["truncated"] = True
            out["out_id"] = meta["out_id"]
            out["spill_path"] = meta["path"]
        return out

    if sub_norm == "diff":
        args = ["diff"]
        if target_clean in ("staged", "cached"):
            args.append("--cached")
        elif target_clean:
            args.append(target_clean)
        if rel_path:
            args.extend(["--", rel_path])
        res = _exec_git(git_bin, args, root)
        if not res["ok"]:
            return _git_error(sub_norm, res)
        raw = res["stdout"]
        capped, meta = cap_payload_text(raw, label="git_diff", proj_dir=root, limit=eff_max_chars)
        out = {
            "ok": True,
            "sub": "diff",
            "target": target_clean,
            "diff": capped,
            "empty": not bool(raw.strip()),
            "total_chars": len(raw),
        }
        if meta:
            out["truncated"] = True
            out["out_id"] = meta["out_id"]
            out["spill_path"] = meta["path"]
        return out

    if sub_norm == "log":
        count = 15
        rev = ""
        if target_clean:
            if target_clean.isdigit():
                count = max(1, min(int(target_clean), 50))
            else:
                rev = target_clean
        args = ["log", f"-n{count}", "--date=short", "--pretty=format:%h%x1f%ad%x1f%s"]
        if rev:
            args.append(rev)
        if rel_path:
            args.extend(["--", rel_path])
        res = _exec_git(git_bin, args, root)
        if not res["ok"]:
            err_low = (res.get("stderr") or "").lower()
            if "does not have any commits yet" in err_low:
                return {"ok": True, "sub": "log", "count": 0, "commits": []}
            return _git_error(sub_norm, res)
        commits: list[dict[str, str]] = []
        for ln in res["stdout"].splitlines():
            if not ln:
                continue
            parts = ln.split("\x1f", 2)
            if len(parts) == 3:
                commits.append({"hash": parts[0], "date": parts[1], "subject": parts[2]})
        return {"ok": True, "sub": "log", "count": len(commits), "commits": commits}

    if sub_norm == "branches":
        args = ["branch", "--format=%(HEAD)%09%(refname:short)"]
        if target_clean == "all":
            args.insert(1, "-a")
        elif target_clean in ("remote", "remotes"):
            args.insert(1, "-r")
        res = _exec_git(git_bin, args, root)
        if not res["ok"]:
            return _git_error(sub_norm, res)
        current = ""
        branches: list[str] = []
        truncated = False
        for ln in res["stdout"].splitlines():
            if not ln:
                continue
            parts = ln.split("\t", 1)
            head_mark = parts[0].strip() if len(parts) == 2 else ""
            bname = parts[1].strip() if len(parts) == 2 else ln.strip()
            if not bname:
                continue
            if head_mark == "*":
                current = "(detached)" if bname.startswith("(HEAD detached") else bname
            if bname.startswith("(HEAD detached"):
                continue
            if len(branches) < _MAX_BRANCHES:
                branches.append(bname)
            else:
                truncated = True
        out = {"ok": True, "sub": "branches", "current": current, "branches": branches}
        if truncated:
            out["truncated"] = True
        return out

    # worktrees
    res = _exec_git(git_bin, ["worktree", "list", "--porcelain"], root)
    if not res["ok"]:
        return _git_error(sub_norm, res)
    wts = _parse_worktrees(res["stdout"])
    return {"ok": True, "sub": "worktrees", "count": len(wts), "worktrees": wts}
