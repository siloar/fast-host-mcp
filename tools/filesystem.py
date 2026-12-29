"""Project file queries, edits, memory and import dispatch."""

from __future__ import annotations

import ast
import codecs
import difflib
import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
from collections import OrderedDict
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

import core.execution as _execution
import core.runtime as _runtime
from core.audit import _audit
from core.checkpoints import (
    _compute_unified_diff,
    _list_checkpoints,
    _locate_cp_meta,
    _record_agent_seen,
    _rewind_checkpoint,
    backups_present,
    check_revision,
    commit_edit,
    serialize_edits,
)
from core.execution import _exec, _trunc
from core.memory import (
    canonical_project_slug,
    list_memory_index,
    record_memory,
    search_memory,
    search_spill_output,
    sync_project_markdown,
    sync_workspaces_markdown,
)
from core.permissions import _check_project_fence, _require_project_or_outside
from core.runtime import (
    _CHANNEL_CTX,
    BG_LOG_DIR,
    MAX_OUT,
    WORKSPACES_ROOT,
)
from core.telemetry import instrument
from core.workspace import _resolve_scoped_path, reset_project_context_ttl
from tools import media as _media
from tools.desktop import _run_vision_ocr
from tools.media import (
    _run_gen_project_image,
    _run_import_clipboard,
    _run_import_finder_selection,
    _run_sync_chat_images,
    _with_image_result,
)

_MAX_DEFAULT_READ_LINES = 1500
_SLIM_DIFF_MAX_CHARS = 2048
_FALLBACK_ETAG_LOCK = threading.Lock()
_FALLBACK_ETAG_MAX_ENTRIES = 8192
_FALLBACK_ETAG_CACHE: OrderedDict[tuple[str, str, str], str] = OrderedDict()


def _current_caller_id() -> str:
    fn = getattr(_runtime, "current_caller_id", None)
    if callable(fn):
        return fn()
    raw = _CHANNEL_CTX.get()
    parts = [p.strip() for p in (raw or "local").strip().split(":")]
    base = parts[0].lower() if parts and parts[0] else "local"
    if len(parts) >= 2 and parts[1] and parts[1].lower() != "batch":
        return f"{base}:{parts[1]}"
    return base


def _record_file_presence(path: str, action: str = "read") -> None:
    fn = getattr(_runtime, "record_file_presence", None)
    if callable(fn):
        fn(path, action=action)


def _get_file_peers(path: str) -> str:
    fn = getattr(_runtime, "get_file_peers", None)
    if callable(fn):
        return str(fn(path) or "")
    return ""


def _attach_peers(res: dict[str, Any], p: Path) -> dict[str, Any]:
    try:
        resolved = str(p.resolve())
    except OSError:
        resolved = str(p)
    peers = _get_file_peers(resolved)
    if peers:
        res["_peers"] = peers[:39]
    return res


def _check_read_etag(caller: str, path: str, sha256: str, *, force: bool = False, extra_key: str = "") -> bool:
    fn = getattr(_execution, "check_read_etag", None)
    if callable(fn):
        return bool(fn(caller, path, sha256, force=force, extra_key=extra_key))
    if not sha256:
        return False
    key = (caller, path, extra_key)
    with _FALLBACK_ETAG_LOCK:
        prev = _FALLBACK_ETAG_CACHE.get(key)
        matched = (not force) and (prev == sha256)
        _FALLBACK_ETAG_CACHE[key] = sha256
        _FALLBACK_ETAG_CACHE.move_to_end(key)
        limit = max(1, int(_FALLBACK_ETAG_MAX_ENTRIES))
        while len(_FALLBACK_ETAG_CACHE) > limit:
            _FALLBACK_ETAG_CACHE.popitem(last=False)
        return matched


def _invalidate_read_etag(path: str) -> None:
    fn = getattr(_execution, "invalidate_read_etag", None)
    if callable(fn):
        fn(path)
        return
    with _FALLBACK_ETAG_LOCK:
        for k in [k for k in _FALLBACK_ETAG_CACHE if k[1] == path]:
            _FALLBACK_ETAG_CACHE.pop(k, None)


def _format_truncation_marker(orig_lines: int, orig_bytes: int, path: str) -> str:
    fn = getattr(_execution, "format_truncation_marker", None)
    if callable(fn):
        return str(fn(orig_lines, orig_bytes, path))
    return f"[TRUNCATED: 原始 {orig_lines} 行 / {orig_bytes} bytes, 完整路径 {path}]"


def _symbol_outline(p: Path) -> list[dict[str, Any]]:
    text = p.read_text(encoding="utf-8", errors="replace")
    ext = p.suffix.lower()
    symbols: list[dict[str, Any]] = []
    if ext == ".py":
        try:
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    kind = "class" if isinstance(node, ast.ClassDef) else "func"
                    symbols.append(
                        {
                            "kind": kind,
                            "name": node.name,
                            "line": node.lineno,
                            "end_line": getattr(node, "end_lineno", node.lineno),
                        }
                    )
            symbols.sort(key=lambda x: x["line"])
            return symbols
        except SyntaxError:
            pass
    patterns = [
        (r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z0-9_$]+)", "class"),
        (r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z0-9_$]+)", "func"),
        (r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z0-9_]+)", "func"),
        (r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z0-9_]+)", "func"),
        (r"^\s*(?:const|let|var)\s+([A-Za-z0-9_$]+)\s*=\s*(?:async\s*)?\(", "func"),
        (r"^(#{1,4})\s+(.+)$", "heading"),
    ]
    for idx, line in enumerate(text.splitlines(), 1):
        for pat, kind in patterns:
            m = re.match(pat, line)
            if m:
                name = m.group(2).strip() if kind == "heading" else m.group(1)
                symbols.append({"kind": kind, "name": name, "line": idx})
                break
    return symbols


_FIND_IGNORE_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    "dist",
    "build",
    ".Trash",
    "checkpoints",
}


def _run_syntax_cmd(cmd: list[str], tmp_name: str, display_name: str) -> dict[str, Any]:
    pr = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=3)
    if pr.returncode == 0:
        return {"syntax_valid": True}
    raw_err = (pr.stderr or pr.stdout or "syntax check failed").strip()
    cleaned_lines = [ln.replace(tmp_name, display_name) for ln in raw_err.splitlines() if ln.strip()]
    return {"syntax_valid": False, "syntax_warning": " | ".join(cleaned_lines[:3])[:300]}


def _check_file_syntax(p: Path, text: str) -> dict[str, Any]:
    ext = p.suffix.lower()
    if ext in (".py", ".pyi"):
        try:
            ast.parse(text, filename=str(p))
            return {"syntax_valid": True}
        except SyntaxError as e:
            return {
                "syntax_valid": False,
                "syntax_warning": f"Python SyntaxError at line {e.lineno}, col {e.offset}: {e.msg}",
            }
    if ext == ".json":
        try:
            json.loads(text)
            return {"syntax_valid": True}
        except json.JSONDecodeError as e:
            return {
                "syntax_valid": False,
                "syntax_warning": f"JSONDecodeError at line {e.lineno}, col {e.colno}: {e.msg}",
            }
    if ext == ".toml":
        try:
            tomllib.loads(text)
            return {"syntax_valid": True}
        except Exception as e:
            return {"syntax_valid": False, "syntax_warning": f"TOML syntax error: {e}"}
    if ext == ".plist" and p.is_file():
        try:
            pr = subprocess.run(["/usr/bin/plutil", "-lint", "-s", str(p)], capture_output=True, text=True, timeout=3)
            if pr.returncode == 0:
                return {"syntax_valid": True}
            return {"syntax_valid": False, "syntax_warning": (pr.stdout or pr.stderr or "plist lint failed").strip()}
        except Exception:
            return {}
    if ext in (".js", ".mjs"):
        node_bin = shutil.which("node")
        if not node_bin:
            return {}
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=ext, delete=False) as tf:
                tf.write(text)
                tmp_path = Path(tf.name)
            res = _run_syntax_cmd([node_bin, "--check", str(tmp_path)], str(tmp_path), p.name)
            if (
                ext == ".js"
                and res.get("syntax_valid") is False
                and (
                    "Cannot use import statement outside a module" in res.get("syntax_warning", "")
                    or "Unexpected token 'export'" in res.get("syntax_warning", "")
                )
            ):
                mjs_path = tmp_path.with_suffix(".mjs")
                try:
                    tmp_path.rename(mjs_path)
                    tmp_path = mjs_path
                    res = _run_syntax_cmd([node_bin, "--check", str(tmp_path)], str(tmp_path), p.name)
                except OSError:
                    pass
            return res
        except Exception:
            return {}
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
    if ext in (".sh", ".zsh"):
        first_line = text.splitlines()[0].lower() if text else ""
        if ext == ".zsh" or "zsh" in first_line:
            shell_bin = shutil.which("zsh") or (shutil.which("sh") if ext == ".sh" else None)
        elif "bash" in first_line:
            shell_bin = shutil.which("bash") or shutil.which("sh") or shutil.which("zsh")
        else:
            shell_bin = shutil.which("sh") or shutil.which("zsh")
        if not shell_bin:
            return {}
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=ext, delete=False) as tf:
                tf.write(text)
                tmp_path = Path(tf.name)
            return _run_syntax_cmd([shell_bin, "-n", str(tmp_path)], str(tmp_path), p.name)
        except Exception:
            return {}
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
    return {}


def _leading_ws(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _common_indent(lines: list[str]) -> str:
    ws_list = [_leading_ws(ln) for ln in lines if ln.strip()]
    if not ws_list:
        return ""
    prefix = ws_list[0]
    for ws in ws_list[1:]:
        n = min(len(prefix), len(ws))
        j = 0
        while j < n and prefix[j] == ws[j]:
            j += 1
        prefix = prefix[:j]
        if not prefix:
            break
    return prefix


def _reindent_replacement(replacement: str, tgt_base: str, file_base: str) -> str:
    if not replacement:
        return ""
    rep_lines = replacement.splitlines(keepends=True)
    non_empty = [ln for ln in rep_lines if ln.strip()]
    if not non_empty:
        return replacement
    if file_base.startswith(tgt_base):
        add = file_base[len(tgt_base) :]
        out: list[str] = []
        for ln in rep_lines:
            if not ln.strip():
                nl = "\r\n" if ln.endswith("\r\n") else ("\n" if ln.endswith("\n") else "")
                out.append(nl)
            else:
                out.append(add + ln)
        return "".join(out)
    if tgt_base.startswith(file_base):
        rm = tgt_base[len(file_base) :]
        out = []
        for ln in rep_lines:
            if not ln.strip():
                nl = "\r\n" if ln.endswith("\r\n") else ("\n" if ln.endswith("\n") else "")
                out.append(nl)
            elif ln.startswith(rm):
                out.append(ln[len(rm) :])
            else:
                drop = min(len(_leading_ws(ln)), len(rm))
                out.append(ln[drop:])
        return "".join(out)
    base = tgt_base if all(ln.startswith(tgt_base) for ln in non_empty) else _common_indent(rep_lines)
    out = []
    for ln in rep_lines:
        if not ln.strip():
            nl = "\r\n" if ln.endswith("\r\n") else ("\n" if ln.endswith("\n") else "")
            out.append(nl)
        else:
            out.append(file_base + ln[len(base) :])
    return "".join(out)


def _smart_apply_patch(
    src: str, target: str, replacement: str, label: str = "patch"
) -> tuple[str | None, str, dict[str, Any] | None]:
    if not target:
        return None, "", {"ok": False, "code": "empty_target", "error": f"{label}: 'target' cannot be empty"}
    cnt = src.count(target)
    if cnt == 1:
        return src.replace(target, replacement, 1), "exact", None
    if cnt > 1:
        hit_lines: list[int] = []
        pos = 0
        while len(hit_lines) < 20:
            idx = src.find(target, pos)
            if idx == -1:
                break
            hit_lines.append(src.count("\n", 0, idx) + 1)
            pos = idx + max(1, len(target))
        return (
            None,
            "",
            {
                "ok": False,
                "code": "ambiguous_target",
                "matches": cnt,
                "match_lines": hit_lines,
                "error": (
                    f"{label}: expected 1 match, found {cnt} matches at lines {hit_lines}. "
                    "Include 2-3 surrounding context lines in 'target' to disambiguate."
                ),
            },
        )

    # Fallback 1: trailing-whitespace + CRLF normalized unique line-block match
    src_keep = src.splitlines(keepends=True)
    tgt_lines = target.splitlines()
    norm_src = [ln.rstrip("\r\n \t") for ln in src_keep]
    norm_tgt = [ln.rstrip("\r\n \t") for ln in tgt_lines]
    m = len(norm_tgt)
    if m >= 1 and any(x.strip() for x in norm_tgt) and len(norm_src) >= m:
        span_hits = [i for i in range(len(norm_src) - m + 1) if norm_src[i : i + m] == norm_tgt]
        if len(span_hits) == 1:
            i0 = span_hits[0]
            last_ln = src_keep[i0 + m - 1]
            end_nl = "\r\n" if last_ln.endswith("\r\n") else ("\n" if last_ln.endswith("\n") else "")
            if target.endswith(("\r\n", "\n")):
                rep_piece = replacement
            else:
                rep_piece = replacement + ("" if replacement.endswith(("\r\n", "\n")) else end_nl)
            new_src = "".join(src_keep[:i0]) + rep_piece + "".join(src_keep[i0 + m :])
            return new_src, "whitespace_normalized", None
        if len(span_hits) > 1:
            ws_lines = [idx + 1 for idx in span_hits[:20]]
            return (
                None,
                "",
                {
                    "ok": False,
                    "code": "ambiguous_whitespace_target",
                    "matches": len(span_hits),
                    "match_lines": ws_lines,
                    "error": (
                        f"{label}: 0 exact matches, but found {len(span_hits)} whitespace-normalized matches at lines {ws_lines}. "
                        "Include 2-3 unique surrounding lines in 'target'."
                    ),
                },
            )

        # Fallback 1.5: uniform indent-shifted unique line-block match
        tgt_base = _common_indent(norm_tgt)
        tgt_rel = [ln[len(tgt_base) :] if ln else "" for ln in norm_tgt]
        first_k = next(k for k, ln in enumerate(norm_tgt) if ln)
        first_content = norm_tgt[first_k].lstrip(" \t")
        indent_hits: list[tuple[int, str]] = []
        for i in range(len(norm_src) - m + 1):
            if norm_src[i + first_k].lstrip(" \t") != first_content:
                continue
            span = norm_src[i : i + m]
            if any((span[k] == "") != (norm_tgt[k] == "") for k in range(m)):
                continue
            file_base = _common_indent(span)
            if all(span[k][len(file_base) :] == tgt_rel[k] for k in range(m) if norm_tgt[k]):
                indent_hits.append((i, file_base))
        if len(indent_hits) == 1:
            i0, file_base = indent_hits[0]
            last_ln = src_keep[i0 + m - 1]
            end_nl = "\r\n" if last_ln.endswith("\r\n") else ("\n" if last_ln.endswith("\n") else "")
            rep_shifted = _reindent_replacement(replacement, tgt_base, file_base)
            if target.endswith(("\r\n", "\n")):
                rep_piece = rep_shifted
            else:
                rep_piece = rep_shifted + ("" if rep_shifted.endswith(("\r\n", "\n")) else end_nl)
            new_src = "".join(src_keep[:i0]) + rep_piece + "".join(src_keep[i0 + m :])
            return new_src, "indent_shifted", None
        if len(indent_hits) > 1:
            ind_lines = [idx + 1 for idx, _ in indent_hits[:20]]
            return (
                None,
                "",
                {
                    "ok": False,
                    "code": "ambiguous_indent_target",
                    "matches": len(indent_hits),
                    "match_lines": ind_lines,
                    "error": (
                        f"{label}: 0 exact matches, but found {len(indent_hits)} indent-shifted matches at lines {ind_lines}. "
                        "Include 2-3 unique surrounding lines in 'target'."
                    ),
                },
            )

    # Fallback 2: locate closest block via SequenceMatcher so the agent self-recovers in 1 turn
    src_plain = [ln.rstrip("\r\n") for ln in src_keep]
    if not src_plain:
        return None, "", {"ok": False, "code": "target_not_found", "error": f"{label}: file is empty"}

    win = max(1, min(len(tgt_lines) or 1, len(src_plain)))
    tgt_stripped = "\n".join(ln.strip() for ln in tgt_lines)
    first_anchor = next((ln.strip() for ln in tgt_lines if ln.strip()), "")
    n_lines = len(src_plain)

    cand_indices: list[int]
    if n_lines <= 600:
        cand_indices = list(range(0, n_lines - win + 1))
    else:
        anchor_toks = [tok for tok in re.split(r"\W+", first_anchor) if len(tok) >= 3][:4]
        seeded: set[int] = set()
        for idx, sln in enumerate(src_plain):
            if (first_anchor and first_anchor[:24] in sln) or any(tok in sln for tok in anchor_toks):
                lo = max(0, idx - win)
                hi = min(n_lines - win, idx + 2)
                for k in range(lo, hi + 1):
                    seeded.add(k)
        if not seeded:
            step = max(1, win // 2)
            seeded.update(range(0, n_lines - win + 1, step))
        cand_indices = sorted(seeded)[:600]

    best_ratio = 0.0
    best_idx = 0
    sm = difflib.SequenceMatcher(autojunk=False)
    sm.set_seq2(tgt_stripped)
    for i in cand_indices:
        blk = "\n".join(ln.strip() for ln in src_plain[i : i + win])
        sm.set_seq1(blk)
        if sm.quick_ratio() <= best_ratio:
            continue
        r = sm.ratio()
        if r > best_ratio:
            best_ratio = r
            best_idx = i

    if best_ratio >= 0.35:
        ctx_s = max(0, best_idx - 2)
        ctx_e = min(n_lines, best_idx + win + 2)
        snippet = "\n".join(f"{ln_no}: {src_plain[ln_no - 1]}" for ln_no in range(ctx_s + 1, ctx_e + 1))
        snippet = _trunc(snippet, 2500, spill=False)
        return (
            None,
            "",
            {
                "ok": False,
                "code": "target_not_found",
                "nearest_similarity": round(best_ratio, 3),
                "nearest_lines": [ctx_s + 1, ctx_e],
                "nearest_snippet": snippet,
                "error": (
                    f"{label}: expected 1 match, found 0. Closest block at lines {ctx_s + 1}-{ctx_e} "
                    f"(similarity {best_ratio:.0%}) is in nearest_snippet; copy exact lines (without line numbers) into 'target' and retry."
                ),
            },
        )

    return (
        None,
        "",
        {
            "ok": False,
            "code": "target_not_found",
            "total_lines": n_lines,
            "error": f"{label}: expected 1 match, found 0 (no similar block found across {n_lines} lines). Use fs(action='grep'|'read') first.",
        },
    )


def _smart_find(root: Path, pattern: str, max_results: int = 200) -> dict[str, Any]:
    if not root.exists():
        return {"ok": False, "error": f"Path not found: {root}"}
    if root.is_file():
        return {"ok": True, "count": 1, "total_matched": 1, "truncated": False, "files": [str(root)]}
    pat = (pattern or "*").strip() or "*"
    pat_parts = set(Path(pat).parts)
    active_ignores = [d for d in sorted(_FIND_IGNORE_DIRS) if d not in pat_parts and d not in pat]

    rg = shutil.which("rg") or "/opt/homebrew/bin/rg"
    if Path(rg).is_file():
        cmd = [rg, "--files", "--hidden"]
        for ig in active_ignores:
            cmd.extend(["-g", f"!{ig}", "-g", f"!**/{ig}/**"])
        if pat != "*":
            glob_pat = pat if ("/" in pat or pat.startswith("**")) else f"**/{pat}"
            cmd.extend(["-g", glob_pat])
        cmd.append(str(root))
        try:
            pr = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=10)
            if pr.returncode in (0, 1):
                all_hits = sorted(ln.strip() for ln in pr.stdout.splitlines() if ln.strip())
                return {
                    "ok": True,
                    "count": min(len(all_hits), max_results),
                    "total_matched": len(all_hits),
                    "truncated": len(all_hits) > max_results,
                    "ignored_dirs": active_ignores,
                    "files": all_hits[:max_results],
                }
        except Exception:
            pass

    ignore_set = set(active_ignores)
    matched: list[str] = []
    for cur_root, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in ignore_set)
        rel_dir = os.path.relpath(cur_root, root)
        for fn in sorted(files):
            if fn == ".DS_Store":
                continue
            rel_p = fn if rel_dir == "." else f"{rel_dir}/{fn}"
            if pat == "*" or fnmatch.fnmatch(fn, pat) or fnmatch.fnmatch(rel_p, pat):
                matched.append(str(Path(cur_root) / fn))
    return {
        "ok": True,
        "count": min(len(matched), max_results),
        "total_matched": len(matched),
        "truncated": len(matched) > max_results,
        "ignored_dirs": active_ignores,
        "files": matched[:max_results],
    }


def _parse_slices(raw: str, path: str) -> list[tuple[str, int, int]]:
    """Accept legacy pairs, named ranges, or a comma-separated range list without dropping any."""
    if raw.startswith("["):
        items = json.loads(raw)
    elif re.fullmatch(r"\d+\s*[-:]\s*\d+(?:[\s,;]+\d+\s*[-:]\s*\d+)*", raw):
        items = [[int(a), int(b)] for a, b in re.findall(r"(\d+)\s*[-:]\s*(\d+)", raw)]
    else:
        raise ValueError("Provide slices_json such as [[1,80],[120,180]] or pattern='1-80,120-180'")
    if not 1 <= len(items) <= 30:
        raise ValueError(f"Expected 1 to 30 slices, received {len(items)}. Split the request.")
    ranges = []
    for i, item in enumerate(items):
        if isinstance(item, list) and len(item) == 2:
            item = {"start": item[0], "end": item[1]}
        if not isinstance(item, dict) or set(item) - {"start", "end", "path"}:
            raise ValueError(f"Invalid slice #{i}. Use [start,end] or an object with path, start, end.")
        name = item.get("path") or path
        start = item.get("start", 1)
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Slice #{i} needs a path.")
        if type(start) is not int or start < 1:
            raise ValueError(f"Slice #{i} needs a positive integer start.")
        end = item.get("end", start + 60)
        if type(end) is not int or end < start:
            raise ValueError(f"Slice #{i} needs an integer end >= start.")
        ranges.append((name, start, end))
    return ranges


def _expand_glob_patterns(glob_expr: str) -> list[str]:
    """Expand simple brace globs like '*.{ts,tsx}' into fnmatch patterns."""
    m = re.search(r"\{([^{}]+)\}", glob_expr)
    if not m:
        return [glob_expr]
    prefix, body, suffix = glob_expr[: m.start()], m.group(1), glob_expr[m.end() :]
    out: list[str] = []
    for part in body.split(","):
        out.extend(_expand_glob_patterns(prefix + part.strip() + suffix))
    return out


def _matches_grep_glob(rel_path: str, filename: str, glob_filter: str) -> bool:
    if not glob_filter:
        return True
    neg = glob_filter.startswith("!")
    raw = glob_filter[1:] if neg else glob_filter
    pats = _expand_glob_patterns(raw)
    matched = any(fnmatch.fnmatch(filename, pat) or fnmatch.fnmatch(rel_path, pat) for pat in pats if pat)
    return not matched if neg else matched


def _python_grep(p: Path, pattern: str, glob_filter: str, proj_dir: Path | None) -> dict[str, Any]:
    t0 = time.perf_counter()
    if not p.exists():
        return {"ok": False, "code": "grep_failed", "exit_code": 2, "error": f"Path not found: {p}"}
    literal_fallback = False
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))
        literal_fallback = True
    files: list[tuple[Path, str]] = []
    if p.is_file():
        files.append((p, p.name))
    else:
        ignore_set = {".git", "node_modules", ".venv", "__pycache__"}
        for cur_root, dirs, fnames in os.walk(p):
            dirs[:] = sorted(d for d in dirs if d not in ignore_set)
            rel_dir = os.path.relpath(cur_root, p)
            for fn in sorted(fnames):
                rel_p = fn if rel_dir == "." else f"{rel_dir}/{fn}"
                if _matches_grep_glob(rel_p, fn, glob_filter):
                    files.append((Path(cur_root) / fn, rel_p))
    hits: list[str] = []
    single_file = p.is_file()
    for fp, _ in files:
        try:
            raw = fp.read_bytes()
            if b"\x00" in raw[:8192]:
                continue
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            continue
        file_hits = 0
        for lineno, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits.append(f"{lineno}:{line}" if single_file else f"{fp}:{lineno}:{line}")
                file_hits += 1
                if file_hits >= 80:
                    break
    stdout = _trunc("\n".join(hits), MAX_OUT, proj_dir=proj_dir, tag="grep") if hits else ""
    res: dict[str, Any] = {
        "ok": True,
        "matched": bool(hits),
        "exit_code": 0 if hits else 1,
        "stdout": stdout,
        "stderr": "",
        "ms": round((time.perf_counter() - t0) * 1000, 1),
    }
    if literal_fallback:
        res["literal_fallback"] = True
    return res


def _load_projects_registry_summary() -> tuple[str | None, list[dict[str, Any]]]:
    active_proj: str | None = None
    reg_projects: list[dict[str, Any]] = []
    try:
        from core import projects as _projects_mod

        if hasattr(_projects_mod, "get_active_project"):
            ap = _projects_mod.get_active_project()
            if isinstance(ap, dict):
                val = ap.get("slug") or ap.get("active_project")
                if isinstance(val, str) and val.strip():
                    active_proj = val.strip()
            elif isinstance(ap, str) and ap.strip():
                active_proj = ap.strip()
        if hasattr(_projects_mod, "list_projects"):
            lp = _projects_mod.list_projects()
            if isinstance(lp, dict):
                if active_proj is None and isinstance(lp.get("active_project"), str) and lp["active_project"].strip():
                    active_proj = lp["active_project"].strip()
                raw_list = lp.get("projects")
                if isinstance(raw_list, list):
                    reg_projects = [x for x in raw_list if isinstance(x, dict)]
            elif isinstance(lp, list):
                reg_projects = [x for x in lp if isinstance(x, dict)]
    except Exception:
        pass
    return active_proj, reg_projects


def _is_registered_project_root(p: Path) -> bool:
    try:
        from core.projects import is_registered_project_root

        return bool(is_registered_project_root(p))
    except Exception:
        return False


def _grep_result(result: dict[str, Any]) -> dict[str, Any]:
    # Both grep and rg use exit 1 for a valid search with no matches.
    status = result.get("exit_code")
    if status in (0, 1):
        result.update(ok=True, matched=status == 0)
    else:
        result.setdefault("code", "grep_timeout" if result.get("timeout") else "grep_failed")
        result.setdefault("error", result.get("stderr") or "Search failed")
    return result


def _file_sha256(path: Path, max_size: int = 5 * 1024 * 1024) -> str | None:
    try:
        st = path.stat()
        if st.st_size > max_size:
            return None
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _is_missing_relative_project_subdir(raw_path: str, resolved_p: Path, proj_dir: Path | None) -> bool:
    """Return True iff raw_path is a safe relative non-existent subdir strictly inside a valid project."""
    if proj_dir is None or not proj_dir.is_dir():
        return False
    raw = (raw_path or "").strip()
    if not raw or raw.startswith("~"):
        return False
    raw_p = Path(raw)
    if raw_p.is_absolute() or ".." in raw_p.parts:
        return False
    try:
        proj_root = proj_dir.resolve()
        target_p = resolved_p.resolve()
    except OSError:
        return False
    if target_p == proj_root or proj_root not in target_p.parents:
        return False
    return not target_p.exists()


def _read_chunk(path: Path, offset: int, limit: int) -> dict[str, Any]:
    """A UTF-8 cursor for large logs, including single-line JSON. No new spill files."""
    if offset < 0 or limit < 4:
        return {"ok": False, "code": "invalid_range", "error": "Use offset_bytes >= 0 and max_bytes >= 4 (clamped at 24000)."}
    if limit > 24000:
        limit = 24000
    if not path.is_file():
        return {"ok": False, "code": "not_a_file", "error": f"Not a file: {path}"}
    orig_offset = offset
    if offset < 0:
        offset = 0
    try:
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            sha = _file_sha256(path) if stat.st_size <= 5 * 1024 * 1024 else None
            if offset >= stat.st_size:
                res_eof: dict[str, Any] = {
                    "ok": True,
                    "path": str(path),
                    "content": "",
                    "offset_bytes": offset,
                    "bytes": 0,
                    "size_bytes": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                    "next_offset": stat.st_size,
                    "eof": True,
                }
                if sha is not None:
                    res_eof["sha256"] = sha
                if offset > stat.st_size:
                    res_eof["clamped"] = True
                return res_eof
            aligned_offset = offset
            if offset > 0:
                probe_start = max(0, offset - 3)
                handle.seek(probe_start)
                probe = handle.read(offset - probe_start + 1)
                rel_idx = offset - probe_start
                while rel_idx > 0 and rel_idx < len(probe) and (probe[rel_idx] & 0xC0) == 0x80:
                    rel_idx -= 1
                aligned_offset = probe_start + rel_idx
                if aligned_offset != offset and _CHANNEL_CTX.get().partition(":")[0] == "cloud":
                    offset = aligned_offset
            handle.seek(offset)
            want_len = min(limit, stat.st_size - offset)
            buf = handle.read(want_len)
            if len(buf) != want_len:
                return {
                    "ok": False,
                    "code": "file_changed",
                    "error": "The file changed during this read. Restart at byte 0.",
                }
        eof = offset + len(buf) == stat.st_size
        decoder = codecs.getincrementaldecoder("utf-8")()
        text = decoder.decode(buf, final=eof)
        consumed = len(buf) - len(decoder.getstate()[0])
    except UnicodeDecodeError:
        return {
            "ok": False,
            "code": "invalid_utf8",
            "suggested_offset": aligned_offset,
            "error": f"Read UTF-8 text from byte 0, suggested_offset={aligned_offset}, or a returned next_offset.",
        }
    except OSError as exc:
        return {"ok": False, "code": "read_failed", "error": str(exc)}
    out_chunk: dict[str, Any] = {
        "ok": True,
        "path": str(path),
        "content": text,
        "offset_bytes": offset,
        "bytes": consumed,
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "next_offset": None if eof else offset + consumed,
        "eof": eof,
    }
    if orig_offset != offset:
        out_chunk["aligned_from"] = orig_offset
    if sha is not None:
        out_chunk["sha256"] = sha
    return out_chunk


def _run_batch_edits(
    mode: str,
    path: str,
    edits_json: str,
    project: str,
    proj_dir: Path | None,
    allow_outside: bool,
    *,
    verbose: bool = False,
) -> dict[str, Any]:
    try:
        edits = json.loads(edits_json)
    except Exception as e:
        return {"ok": False, "error": f"Invalid edits_json: {e}"}
    if not isinstance(edits, list) or not edits:
        return {
            "ok": False,
            "error": "edits_json must be a non-empty JSON array of {path, target, replacement} or {path, create: true, content}",
        }
    staged: dict[Path, str] = {}
    before_bytes_map: dict[Path, bytes | Path | None] = {}
    versions: dict[Path, str] = {}
    match_modes: list[str] = []
    for i, ed in enumerate(edits):
        if not isinstance(ed, dict):
            return {
                "ok": False,
                "code": "invalid_edit",
                "error": f"Edit #{i}: must be a JSON object",
            }
        create_flag = ed.get("create", False)
        if not isinstance(create_flag, bool):
            return {
                "ok": False,
                "code": "invalid_edit",
                "error": f"Edit #{i}: 'create' must be a boolean",
            }
        if create_flag:
            new_content = ed.get("content")
            if not isinstance(new_content, str):
                return {
                    "ok": False,
                    "code": "invalid_edit",
                    "error": f"Edit #{i}: create edit requires explicit string 'content'",
                }
            overwrite = ed.get("overwrite", False)
            if not isinstance(overwrite, bool):
                return {
                    "ok": False,
                    "code": "invalid_edit",
                    "error": f"Edit #{i}: 'overwrite' must be a boolean",
                }
            edit_path = ed.get("path", path)
            if not isinstance(edit_path, str) or not edit_path.strip():
                return {"ok": False, "code": "path_required", "error": f"Edit #{i}: missing path"}
            ep = _resolve_scoped_path(edit_path, proj_dir)
            fence_err = _check_project_fence(ep, project, proj_dir, allow_outside)
            if fence_err:
                return fence_err
            if ep.is_symlink() or (ep.exists() and not ep.is_file()):
                return {
                    "ok": False,
                    "code": "not_a_file",
                    "path": str(ep),
                    "error": f"Edit #{i}: path exists and is not a regular file: {ep}",
                }
            if ep not in staged:
                if ep.is_file():
                    if not overwrite:
                        return {
                            "ok": False,
                            "code": "file_exists",
                            "path": str(ep),
                            "error": f"Edit #{i}: file already exists: {ep}. Set 'overwrite': true to replace it.",
                        }
                    raw_b = ep.read_bytes()
                    before_bytes_map[ep] = raw_b
                    versions[ep] = hashlib.sha256(raw_b).hexdigest()
                    check_revision(ep, versions[ep], ed.get("expected_sha256"), guard=True)
                else:
                    before_bytes_map[ep] = None
                    versions[ep] = ""
                    check_revision(ep, versions[ep], ed.get("expected_sha256"))
            else:
                if not overwrite:
                    return {
                        "ok": False,
                        "code": "file_exists",
                        "path": str(ep),
                        "error": f"Edit #{i}: file already staged/exists: {ep}. Set 'overwrite': true to replace it.",
                    }
                check_revision(ep, versions[ep], ed.get("expected_sha256"))
            staged[ep] = new_content
            match_modes.append("create" if before_bytes_map[ep] is None else "overwrite")
            continue

        if not isinstance(ed.get("replacement"), str) or not isinstance(ed.get("target"), str):
            return {
                "ok": False,
                "code": "invalid_edit",
                "error": f"Edit #{i}: target and replacement must be explicit strings",
            }
        edit_path = ed.get("path", path)
        if not isinstance(edit_path, str) or not edit_path.strip():
            return {"ok": False, "code": "path_required", "error": f"Edit #{i}: missing path"}
        ep = _resolve_scoped_path(edit_path, proj_dir)
        fence_err = _check_project_fence(ep, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        if ep not in staged:
            if not ep.is_file():
                return {"ok": False, "error": f"Edit #{i}: file not found: {ep}"}
            raw_b = ep.read_bytes()
            before_bytes_map[ep] = raw_b
            staged[ep] = raw_b.decode("utf-8")
            versions[ep] = hashlib.sha256(raw_b).hexdigest()
        check_revision(ep, versions[ep], ed.get("expected_sha256"))
        t = ed.get("target", "")
        r = ed.get("replacement", "")
        patched_src, mmode, patch_err = _smart_apply_patch(staged[ep], t, r, f"Edit #{i} ({ep.name})")
        if patch_err is not None or patched_src is None:
            return patch_err
        staged[ep] = patched_src
        match_modes.append(mmode)
    after_bytes_map: dict[Path, bytes | None] = {ep: txt.encode("utf-8") for ep, txt in staged.items()}
    if mode == "preview_edits":
        previews = []
        budget = 24000 if verbose else 8192
        per_file_cap = 24000 if verbose else _SLIM_DIFF_MAX_CHARS
        for ep, new_text in staged.items():
            before_b = before_bytes_map[ep]
            diff, plus, minus = _compute_unified_diff(
                str(ep), before_b if isinstance(before_b, bytes) else None, after_bytes_map[ep]
            )
            eff_cap = min(budget, per_file_cap)
            preview_item: dict[str, Any] = {
                "path": str(ep),
                "expected_sha256": versions[ep] or "missing",
                "added_lines": plus,
                "removed_lines": minus,
                "diff": diff[:eff_cap],
                "diff_truncated": len(diff) > eff_cap
                or len(diff) >= 18000
                or "more diff lines omitted]" in diff
                or diff.startswith("[Binary"),
                **_check_file_syntax(ep, new_text),
            }
            if before_b is None:
                preview_item["created"] = True
            previews.append(preview_item)
            budget = max(0, budget - min(len(diff), eff_cap))
        return {
            "ok": True,
            "applied": False,
            "files": previews,
            "match_modes": match_modes,
            "validation_failed": any(f.get("syntax_valid") is False for f in previews),
        }
    cp_id = commit_edit("apply_edits", project, proj_dir, before_bytes_map, after_bytes_map)
    syntax_checks: dict[str, dict[str, Any]] = {}
    syntax_warnings: list[str] = []
    peer_hints: list[str] = []
    verbose_diffs: list[dict[str, Any]] = []
    for ep, new_text in staged.items():
        resolved_ep = str(ep.resolve())
        _invalidate_read_etag(resolved_ep)
        _record_file_presence(resolved_ep, action="edit")
        peer = _get_file_peers(resolved_ep)
        if peer and peer not in peer_hints:
            peer_hints.append(peer)
        _audit("fs.apply_edits", f"[proj={project}] {ep} (cp={cp_id})" if project else f"{ep} (cp={cp_id})")
        sc = _check_file_syntax(ep, new_text)
        if sc:
            syntax_checks[str(ep)] = sc
            if not sc.get("syntax_valid", True) and sc.get("syntax_warning"):
                syntax_warnings.append(f"{ep.name}: {sc['syntax_warning']}")
        if verbose:
            before_b = before_bytes_map[ep]
            d_txt, plus, minus = _compute_unified_diff(
                str(ep), before_b if isinstance(before_b, bytes) else None, after_bytes_map[ep]
            )
            verbose_diffs.append({"path": str(ep), "added_lines": plus, "removed_lines": minus, "diff": d_txt})
    sha256_by_path = {str(ep): hashlib.sha256(b).hexdigest() for ep, b in after_bytes_map.items() if b is not None}
    files_created = [str(ep) for ep in staged if before_bytes_map[ep] is None]
    out_res: dict[str, Any] = {
        "ok": True,
        "checkpoint_id": cp_id,
        "files_updated": [str(k) for k in staged],
        "edits_applied": len(edits),
        "match_modes": match_modes,
        "sha256_by_path": sha256_by_path,
    }
    if files_created:
        out_res["files_created"] = files_created
    if len(sha256_by_path) == 1:
        out_res["sha256"] = next(iter(sha256_by_path.values()))
    if syntax_checks:
        out_res["syntax_valid"] = len(syntax_warnings) == 0
        if syntax_warnings:
            out_res["syntax_warnings"] = syntax_warnings
    if verbose and verbose_diffs:
        out_res["diffs"] = verbose_diffs
    if peer_hints:
        out_res["_peers"] = ";".join(peer_hints)[:39]
    return out_res


@instrument
@serialize_edits
def fs(
    action: Annotated[
        Literal[
            "workspaces",
            "list",
            "find",
            "grep",
            "spotlight",
            "outline",
            "read",
            "read_slices",
            "read_chunk",
            "read_image",
            "read_image_crop",
            "ocr",
            "write",
            "patch",
            "preview_edits",
            "apply_edits",
            "trash",
            "checkpoints",
            "diff_checkpoint",
            "rewind",
            "memory_read",
            "memory_write",
            "memory_search",
            "memory_index",
            "output_search",
            "import_clipboard",
            "import_finder_selection",
            "import_staged",
            "sync_chat_images",
            "gen_image",
        ],
        Field(description="File, edit, checkpoint, memory, output_search, or media action."),
    ],
    path: str = "",
    content: Annotated[
        str | None, Field(description="Text for write, memory_write note, or gen_image prompt.")
    ] = None,
    target: Annotated[
        str, Field(description="Patch old snippet, checkpoint ID, output_search out_id, or memory tags.")
    ] = "",
    replacement: Annotated[
        str | None, Field(description="Patch new text ('' to delete), or mode flag (overwrite/clear/force).")
    ] = None,
    start_line: int = 1,
    end_line: int = 200,
    pattern: Annotated[
        str, Field(description="Glob/regex/query for find, grep, spotlight, memory_search, or output_search.")
    ] = "*",
    edits_json: Annotated[
        str,
        Field(
            description="JSON array of {path, target, replacement, expected_sha256?} for preview_edits/apply_edits."
        ),
    ] = "",
    slices_json: Annotated[
        str, Field(description="JSON array of 1-30 {path, start, end} or [start, end] pairs for read_slices.")
    ] = "",
    max_dim: int = 1280,
    project: Annotated[str, Field(description="Project slug scoping files/memory (optional for memory_index/output_search/workspaces).")] = "",
    allow_outside: bool = False,
    expected_sha256: Annotated[
        str | None,
        Field(
            description="Expected sha256 from read for write/patch/trash ('missing' for create-only)."
        ),
    ] = None,
    offset_bytes: Annotated[
        int, Field(description="UTF-8 byte cursor for read_chunk (start at 0, follow next_offset).")
    ] = 0,
    max_bytes: int = 16384,
    full: Annotated[
        bool, Field(description="Return full file content on read without default line/byte truncation.")
    ] = False,
    force: Annotated[
        bool, Field(description="Bypass SHA256 ETag unchanged-dedup cache on read/read_image.")
    ] = False,
    verbose: Annotated[
        bool, Field(description="Include full diff details in write/patch/apply_edits/preview_edits receipts.")
    ] = False,
    box: Annotated[
        list[float] | str | None,
        Field(description="Crop box [x, y, w, h] (normalized 0..1 or pixel coords) for read_image_crop."),
    ] = None,
) -> Any:
    """Project file, edit, checkpoint, memory, output_search, and media tool. Read before editing and pass expected_sha256. Use read_chunk with next_offset for long files."""
    patch_list = action == "patch" and not target and edits_json.strip()
    if expected_sha256 is not None and (action not in {"write", "trash", "patch"} or patch_list):
        return {
            "ok": False,
            "code": "invalid_revision",
            "error": "Use expected_sha256 on write, patch or trash. For a list set it on each edit.",
        }
    if action == "write" and not path.strip() and target.strip():
        path = target.strip()
    if action in ("write", "trash", "patch") and not patch_list and not path.strip():
        return {"ok": False, "code": "path_required", "error": f"{action} requires an explicit path"}
    if action == "write" and content is None:
        return {"ok": False, "code": "content_required", "error": "write requires content, including for an empty file"}
    if action == "patch" and not patch_list and replacement is None:
        return {
            "ok": False,
            "code": "replacement_required",
            "error": "patch requires replacement. Use an explicit empty string to delete text",
        }
    content = content or ""
    replacement = replacement or ""
    if action == "workspaces":
        if not allow_outside:
            if not project.strip():
                projects_root = WORKSPACES_ROOT / "projects"
                project_dirs = (
                    sorted(c.name for c in projects_root.iterdir() if c.is_dir() and not c.name.startswith("."))[:100]
                    if projects_root.is_dir()
                    else []
                )
                inbox_root = WORKSPACES_ROOT / "inbox"
                inbox_dirs = (
                    sorted(
                        f"inbox/{c.name}" for c in inbox_root.iterdir() if c.is_dir() and not c.name.startswith(".")
                    )[:50]
                    if inbox_root.is_dir()
                    else []
                )
                active_proj, reg_projects = _load_projects_registry_summary()
                merged_projects: list[str] = []
                merged_inbox: list[str] = []
                seen_proj: set[str] = set()
                seen_inbox: set[str] = set()
                for entry in reg_projects:
                    slug = str(entry.get("slug") or "").strip()
                    if not slug:
                        continue
                    if slug.startswith("inbox/") or entry.get("source") == "inbox":
                        if slug not in seen_inbox:
                            seen_inbox.add(slug)
                            merged_inbox.append(slug)
                    elif slug not in seen_proj:
                        seen_proj.add(slug)
                        merged_projects.append(slug)
                for slug in project_dirs:
                    if slug not in seen_proj:
                        seen_proj.add(slug)
                        merged_projects.append(slug)
                for slug in inbox_dirs:
                    if slug not in seen_inbox:
                        seen_inbox.add(slug)
                        merged_inbox.append(slug)
                mem_idx = list_memory_index()
                ws_out: dict[str, Any] = {
                    "ok": True,
                    "workspaces_root": str(WORKSPACES_ROOT),
                    "active_project": active_proj,
                    "projects": merged_projects[:100],
                    "inbox": merged_inbox[:50],
                    "memory_index": mem_idx.get("projects", []) if mem_idx.get("ok") else [],
                    "hint": "Pass project='<slug>' to inspect one project, or allow_outside=True for full registry.",
                }
                if reg_projects:
                    ws_out["registry"] = reg_projects[:100]
                return ws_out
            proj_dir, scope_err = _require_project_or_outside(project, False, auto_create=False)
            if scope_err:
                return scope_err
            assert proj_dir is not None
            items = sorted(
                [{"name": c.name, "dir": c.is_dir()} for c in proj_dir.iterdir()],
                key=lambda x: (not x["dir"], x["name"]),
            )
            pmd = proj_dir / "PROJECT.md"
            return {
                "ok": True,
                "isolation": "single_project_only",
                "active_project": project,
                "project_dir": str(proj_dir),
                "items": items[:100],
                "project_md": _trunc(pmd.read_text(encoding="utf-8"), 4000) if pmd.is_file() else "",
                "note": "Other projects are hidden by default. Pass allow_outside=True ONLY if the user explicitly asked to see all projects.",
            }
        active_proj, reg_projects = _load_projects_registry_summary()
        zones: dict[str, list[dict[str, str]]] = {}
        for z in ("projects", "ops", "links", "inbox"):
            zd = WORKSPACES_ROOT / z
            items_z = []
            if zd.is_dir():
                for c in sorted(zd.iterdir(), key=lambda x: x.name):
                    if c.name.startswith("."):
                        continue
                    items_z.append(
                        {
                            "slug": c.name if z != "inbox" else f"inbox/{c.name}",
                            "entry": str(c),
                            "real_path": str(c.resolve()),
                        }
                    )
            zones[z] = items_z
        reg_p = WORKSPACES_ROOT / "REGISTRY.md"
        ws_all: dict[str, Any] = {
            "ok": True,
            "isolation": "all_projects_unlocked_by_user",
            "workspaces_root": str(WORKSPACES_ROOT),
            "active_project": active_proj,
            "registry_path": str(reg_p),
            "zones": zones,
            "registry_markdown": _trunc(reg_p.read_text(encoding="utf-8"), 12000) if reg_p.is_file() else "",
        }
        if reg_projects:
            ws_all["registry"] = reg_projects[:150]
        return ws_all

    if action == "memory_index":
        reset_project_context_ttl()
        sync_workspaces_markdown(WORKSPACES_ROOT)
        raw_pat = "" if (pattern or "").strip() == "*" else (pattern or "").strip()
        q_idx = raw_pat or target.strip() or content.strip()
        return list_memory_index(pattern=q_idx)

    if action == "output_search":
        raw_pat = "" if (pattern or "").strip() == "*" else (pattern or "").strip()
        raw_tgt = target.strip()
        q_out = raw_pat or raw_tgt or content.strip()
        out_id = raw_tgt if raw_pat else ""
        return search_spill_output(pattern=q_out, out_id=out_id, project=project.strip(), limit=8)

    existing_only = action in {
        "list",
        "spotlight",
        "memory_read",
        "read_chunk",
        "memory_search",
        "read",
        "read_slices",
        "read_image",
        "read_image_crop",
        "outline",
        "preview_edits",
        "grep",
        "find",
        "diff_checkpoint",
        "checkpoints",
        "rewind",
        "ocr",
        "trash",
        "patch",
        "apply_edits",
    }
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside, auto_create=not existing_only)
    if scope_err:
        return scope_err

    if action == "sync_chat_images":
        assert proj_dir is not None or allow_outside
        eff_proj = proj_dir or (WORKSPACES_ROOT / "inbox" / time.strftime("%Y-%m-%d-media"))
        eff_proj.mkdir(parents=True, exist_ok=True)
        dest = _resolve_scoped_path(path.strip() or "assets/chat_media", eff_proj)
        fence_err = _check_project_fence(dest, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        _audit("fs.sync_chat_images", f"[proj={project}] -> {dest} (pattern={pattern!r} target={target!r})")
        return _run_sync_chat_images(eff_proj, dest, pattern, target, replacement)

    if action == "gen_image":
        assert proj_dir is not None or allow_outside
        eff_proj = proj_dir or (WORKSPACES_ROOT / "inbox" / time.strftime("%Y-%m-%d-media"))
        eff_proj.mkdir(parents=True, exist_ok=True)
        dest = _resolve_scoped_path(path.strip() or f"assets/gen_{int(time.time())}.png", eff_proj)
        fence_err = _check_project_fence(dest, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        ref_paths: list[Path] = []
        if target.strip():
            for raw_ref in target.split(","):
                if not raw_ref.strip():
                    continue
                rp = _resolve_scoped_path(raw_ref.strip(), eff_proj)
                rf_err = _check_project_fence(rp, project, proj_dir, allow_outside)
                if rf_err:
                    return rf_err
                if not rp.is_file():
                    return {"ok": False, "error": f"Reference image not found inside project: {rp}"}
                ref_paths.append(rp)
        _audit("fs.gen_image", f"[proj={project}] -> {dest}")
        return _run_gen_project_image(eff_proj, dest, content, ref_paths)

    if action == "memory_read":
        if proj_dir is None:
            return {"ok": False, "error": "project='<slug>' is required for memory_read"}
        mem_p = proj_dir / ".scratch" / "MEMORY.md"
        txt_m = mem_p.read_text(encoding="utf-8", errors="replace") if mem_p.is_file() else ""
        if mem_p.is_file():
            _record_agent_seen(mem_p)
        return {
            "ok": True,
            "project": project,
            "exists": mem_p.is_file(),
            "path": str(mem_p),
            "content": _trunc(txt_m, 16_000, proj_dir=proj_dir, tag="memory_md", spill=False),
        }

    if action == "memory_write":
        if proj_dir is None:
            return {"ok": False, "error": "project='<slug>' is required for memory_write"}
        canon_proj = canonical_project_slug(project, proj_dir, WORKSPACES_ROOT)
        mem_p = proj_dir / ".scratch" / "MEMORY.md"
        mem_p.parent.mkdir(parents=True, exist_ok=True)
        mode = replacement.strip().lower()
        if mode == "clear":
            mem_p.write_text("", encoding="utf-8")
            _record_agent_seen(mem_p)
            clr_res = record_memory(canon_proj, "", mode="clear")
            if not clr_res.get("ok"):
                return {
                    "ok": False,
                    "mode": "clear",
                    "path": str(mem_p),
                    "error": clr_res.get("error", "Failed to clear FTS5 memory ledger"),
                }
            _audit("fs.memory_write", f"[proj={canon_proj}] cleared MEMORY.md & FTS5 ledger")
            return {"ok": True, "mode": "clear", "project": canon_proj, "path": str(mem_p), "bytes": 0, "total_entries": 0}
        note = content.strip()
        if not note:
            return {"ok": False, "error": "content is required for memory_write (or pass replacement='clear')"}
        if mode != "overwrite" and mem_p.is_file():
            sync_project_markdown(canon_proj, mem_p)
        idx_res = record_memory(canon_proj, note, tags=target.strip(), mode=mode or "append")
        if not idx_res.get("ok"):
            return {
                "ok": False,
                "mode": mode or "append",
                "project": canon_proj,
                "path": str(mem_p),
                "error": idx_res.get("error", "Failed to record entry in FTS5 memory ledger"),
            }
        if mode == "overwrite":
            body = note if note.startswith("#") else f"# Project Memory ({canon_proj})\n\n{note}"
            final_m = body.rstrip() + "\n"
        else:
            existing = mem_p.read_text(encoding="utf-8", errors="replace") if mem_p.is_file() else ""
            if not existing.strip():
                existing = f"# Project Memory ({canon_proj})\n\n"
            stamp = time.strftime("%Y-%m-%d %H:%M")
            bullet = note if note.startswith("- ") else f"- [{stamp}] {note}"
            if idx_res.get("deduplicated") and note in existing:
                final_m = existing if existing.endswith("\n") else (existing + "\n")
            else:
                sep = "" if existing.endswith("\n") else "\n"
                final_m = f"{existing}{sep}{bullet}\n"
            if len(final_m) > 16_000:
                lines_m = final_m.splitlines()
                hdr = lines_m[:2] if lines_m and lines_m[0].startswith("#") else [f"# Project Memory ({canon_proj})", ""]
                tail_b = lines_m[-120:]
                final_m = "\n".join(hdr + tail_b).rstrip() + "\n"
        mem_p.write_text(final_m, encoding="utf-8")
        _record_agent_seen(mem_p)
        _audit("fs.memory_write", f"[proj={canon_proj}] ({mode or 'append'}) -> {mem_p}")
        return {
            "ok": True,
            "mode": mode or "append",
            "project": canon_proj,
            "path": str(mem_p),
            "bytes": len(final_m.encode("utf-8")),
            "entry_id": idx_res.get("entry_id"),
            "deduplicated": idx_res.get("deduplicated", False),
            "tags_merged": idx_res.get("tags_merged", False),
            "total_entries": idx_res.get("total_entries", 0),
        }

    if action == "memory_search":
        canon_proj = canonical_project_slug(project, proj_dir, WORKSPACES_ROOT) if proj_dir is not None else project
        if allow_outside:
            sync_workspaces_markdown(WORKSPACES_ROOT)
        elif proj_dir is not None:
            sync_project_markdown(canon_proj, proj_dir / ".scratch" / "MEMORY.md")
        raw_pat = "" if (pattern or "").strip() == "*" else (pattern or "").strip()
        q = raw_pat or target.strip() or content.strip()
        return search_memory(
            query=q,
            project=canon_proj,
            allow_outside=allow_outside,
            max_chars=max_bytes,
        )

    if action == "import_clipboard":
        dest = _resolve_scoped_path(path.strip() or "assets", proj_dir)
        fence_err = _check_project_fence(dest, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        ow = replacement.strip().lower() in ("overwrite", "force", "force_overwrite")
        pb_spec = target.strip() if target.strip().startswith("pb:") else ""
        res_clip = _run_import_clipboard(proj_dir, dest, path, pb_spec, ow)
        if res_clip.get("ok"):
            _audit("fs.import_clipboard", f"[proj={project}] ({res_clip.get('kind')}) -> {res_clip.get('path')}")
        return res_clip

    if action == "import_finder_selection":
        dest = _resolve_scoped_path(path.strip() or "assets/imports", proj_dir)
        fence_err = _check_project_fence(dest, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        ow = replacement.strip().lower() in ("overwrite", "force", "force_overwrite")
        res_fnd = _run_import_finder_selection(dest, path, None, ow)
        if res_fnd.get("ok"):
            _audit(
                "fs.import_finder_selection",
                f"[proj={project}] ({res_fnd.get('count')} items) -> {res_fnd.get('destination')}",
            )
        return res_fnd

    if action == "import_staged":
        if not target.strip():
            return {
                "ok": False,
                "error": "target (staged attachment path under ~/.gemini/tasks or ~/.gemini/users) is required",
            }
        src_staged = Path(target.strip()).expanduser().resolve()
        allowed_staging = (
            (Path.home() / ".gemini/tasks").resolve(),
            (Path.home() / ".gemini/users").resolve(),
        )
        if not allow_outside and not any(src_staged == r or r in src_staged.parents for r in allowed_staging):
            return {
                "ok": False,
                "code": "staging_fence",
                "error": f"import_staged only allows importing Gemini staged chat attachments from ~/.gemini/tasks or ~/.gemini/users (got {src_staged}). For chat window images, use action='sync_chat_images'.",
            }
        if not src_staged.is_file():
            return {"ok": False, "error": f"Staged file not found: {src_staged}"}
        dest = _resolve_scoped_path(path.strip() or f"assets/{src_staged.name}", proj_dir)
        fence_err = _check_project_fence(dest, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_staged, dest)
        _record_agent_seen(dest)
        _audit("fs.import_staged", f"{src_staged} -> {dest}")
        return {"ok": True, "source": str(src_staged), "path": str(dest), "bytes": dest.stat().st_size}

    if action == "ocr":
        p = _resolve_scoped_path(path, proj_dir)
        fence_err = _check_project_fence(p, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        if not p.is_file():
            return {"ok": False, "error": f"File not found: {p}"}
        return _run_vision_ocr(p, query_regex=pattern)

    if action == "read_image":
        p = _resolve_scoped_path(path, proj_dir)
        fence_err = _check_project_fence(p, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        if not p.is_file():
            return {"ok": False, "error": f"File not found: {p}"}
        _record_file_presence(str(p.resolve()), action="read")
        meta = {"ok": True, "path": str(p), "orig_bytes": p.stat().st_size}
        _attach_peers(meta, p)
        try:
            return _with_image_result(meta, p, max_dim=max_dim, force=force)
        except TypeError:
            return _with_image_result(meta, p, max_dim=max_dim)

    if action == "read_image_crop":
        p = _resolve_scoped_path(path, proj_dir)
        fence_err = _check_project_fence(p, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        if not p.is_file():
            return {"ok": False, "error": f"File not found: {p}"}
        crop_box: Any = box if box is not None else (target.strip() or None)
        if crop_box is None:
            return {"ok": False, "code": "box_required", "error": "read_image_crop requires box=[x, y, w, h]"}
        crop_fn = getattr(_media, "read_image_crop", None)
        if not callable(crop_fn):
            return {"ok": False, "code": "crop_unavailable", "error": "read_image_crop is not available in tools.media"}
        _record_file_presence(str(p.resolve()), action="read")
        meta = {"ok": True, "path": str(p), "orig_bytes": p.stat().st_size}
        _attach_peers(meta, p)
        return crop_fn(p, crop_box, max_dim=max_dim, force=force, meta=meta)

    if action == "checkpoints":
        cps = _list_checkpoints(proj_dir, allow_outside, limit=30)
        return {"ok": True, "count": len(cps), "checkpoints": cps}

    if action == "diff_checkpoint":
        cp_dir, meta, err = _locate_cp_meta(target, proj_dir, allow_outside)
        if err is not None or meta is None or cp_dir is None:
            return err or {"ok": False, "error": "Checkpoint not found"}
        return {
            "ok": True,
            "cp_id": meta["cp_id"],
            "ts": meta["ts"],
            "op": meta["op"],
            "project": meta["project"],
            "reverted": bool(meta.get("reverted", False)),
            "restorable": backups_present(cp_dir, meta, verify=True),
            "added_lines": meta.get("added_lines", 0),
            "removed_lines": meta.get("removed_lines", 0),
            "files": meta.get("files", []),
            "diff": meta.get("diff", ""),
        }

    if action == "rewind":
        return _rewind_checkpoint(target, proj_dir, allow_outside, force=(replacement.strip().lower() == "force"))

    if action in ("apply_edits", "preview_edits"):
        return _run_batch_edits(action, path, edits_json, project, proj_dir, allow_outside, verbose=verbose)

    if action == "read_slices":
        raw_sl = (
            slices_json.strip()
            or content.strip()
            or (pattern.strip() if pattern.strip() != "*" else "")
            or target.strip()
        )
        try:
            requested = _parse_slices(raw_sl, path)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "code": "invalid_slices", "error": str(exc)}
        out = []
        cache: dict[Path, tuple[str, list[str]]] = {}
        budget = 24_000
        truncated_any = False
        for name, start, end in requested:
            sp = _resolve_scoped_path(name, proj_dir)
            fence_err = _check_project_fence(sp, project, proj_dir, allow_outside)
            if fence_err:
                return fence_err
            try:
                if sp not in cache:
                    if not sp.is_file():
                        out.append({"path": str(sp), "ok": False, "code": "not_a_file", "error": "Not a file"})
                        continue
                    raw = sp.read_bytes()
                    _record_file_presence(str(sp.resolve()), action="read")
                    cache[sp] = (
                        _record_agent_seen(sp, content=raw),
                        raw.decode("utf-8", errors="replace").splitlines(),
                    )
                sha, lines = cache[sp]
            except OSError as exc:
                out.append({"path": str(sp), "ok": False, "code": "read_failed", "error": str(exc)})
                continue
            end = min(len(lines), end)
            body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))
            per_slice_cap = min(8000, budget)
            if per_slice_cap <= 0:
                truncated_any = True
                out.append(
                    {
                        "path": str(sp),
                        "ok": True,
                        "sha256": sha,
                        "start": start,
                        "end": end,
                        "content": "",
                        "truncated": True,
                    }
                )
                continue
            slice_content = _trunc(body, per_slice_cap, proj_dir=proj_dir, tag=f"slice_{sp.name}")
            slice_trunc = len(body) > per_slice_cap
            if len(slice_content) > budget:
                cap_note = "\n... [read_slices 24k cap]"
                slice_content = (
                    slice_content[: budget - len(cap_note)] + cap_note if budget > len(cap_note) else slice_content[:budget]
                )
                slice_trunc = True
            budget = max(0, budget - len(slice_content))
            if slice_trunc:
                truncated_any = True
            item_out: dict[str, Any] = {
                "path": str(sp),
                "ok": True,
                "sha256": sha,
                "start": start,
                "end": end,
                "content": slice_content,
            }
            if slice_trunc:
                item_out["truncated"] = True
            out.append(item_out)
        failed = [i for i, item in enumerate(out) if not item["ok"]]
        result: dict[str, Any] = {"ok": not failed, "count": len(out), "slices": out, "failed_indices": failed}
        if truncated_any:
            result["truncated"] = True
        if failed:
            result.update(
                code="slice_read_failed",
                error=f"Cannot read slices at indices {failed}",
                partial=len(failed) < len(out),
            )
        return result

    if action == "spotlight" and os.name == "nt":
        if not pattern.strip():
            return {"ok": False, "error": "pattern is required"}
        sp_dir = _resolve_scoped_path(path, proj_dir) if (path or proj_dir is not None) else Path.home()
        fence_err = _check_project_fence(sp_dir, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        t0_sp = time.perf_counter()
        q_low = pattern.strip().lower()
        hits_w: list[str] = []
        for root_w, dirs_w, files_w in os.walk(sp_dir):
            dirs_w[:] = [d for d in dirs_w if d not in {".git", ".venv", "node_modules", "__pycache__"}]
            for fn in files_w:
                if q_low in fn.lower():
                    hits_w.append(str(Path(root_w) / fn))
                    if len(hits_w) >= 150:
                        break
            if len(hits_w) >= 150:
                break
        return {
            "ok": True,
            "ms": round((time.perf_counter() - t0_sp) * 1000, 1),
            "count": len(hits_w),
            "files": hits_w,
        }

    if action == "spotlight":
        if not pattern.strip():
            return {"ok": False, "error": "pattern (Spotlight query) is required"}
        sp_dir = _resolve_scoped_path(path, proj_dir) if (path or proj_dir is not None) else None
        if sp_dir is not None:
            fence_err = _check_project_fence(sp_dir, project, proj_dir, allow_outside)
            if fence_err:
                return fence_err
        cmd = ["mdfind"]
        if sp_dir is not None:
            cmd.extend(["-onlyin", str(sp_dir)])
        cmd.append(pattern)
        r = _exec(cmd, timeout_sec=10, proj_dir=proj_dir, tag="spotlight")
        if r.get("ok"):
            hits = [ln for ln in r["stdout"].splitlines() if ln.strip()][:150]
            return {"ok": True, "ms": r["ms"], "count": len(hits), "files": hits}
        return r

    p = _resolve_scoped_path(path, proj_dir)
    fence_err = _check_project_fence(p, project, proj_dir, allow_outside)
    if fence_err:
        return fence_err
    if action == "read_chunk":
        chunk_res = _read_chunk(p, offset_bytes, max_bytes)
        if chunk_res.get("ok"):
            _record_file_presence(str(p.resolve()), action="read")
            _attach_peers(chunk_res, p)
        return chunk_res
    if action == "outline":
        if p.is_dir():
            from core.codeintel import build_repo_map

            eff_chars = 4000 if max_bytes == 16384 else max(500, min(int(max_bytes), 16000))
            if proj_dir is not None and proj_dir.is_dir():
                proj_root = proj_dir.resolve()
                rp = p.resolve()
                if rp == proj_root or proj_root in rp.parents:
                    rel_sub = "" if rp == proj_root else str(rp.relative_to(proj_root))
                    dir_map = build_repo_map(proj_root, subdir=rel_sub, max_chars=eff_chars)
                else:
                    dir_map = build_repo_map(rp, subdir="", max_chars=eff_chars)
            else:
                dir_map = build_repo_map(p, subdir="", max_chars=eff_chars)
            if dir_map.get("ok"):
                dir_map.setdefault("path", str(p))
                dir_map["is_directory"] = True
            return dir_map
        if not p.is_file():
            return {"ok": False, "error": f"Not a file: {p}"}
        try:
            from core.codeintel import extract_symbols

            syms_all = extract_symbols(p, max_symbols=251)
        except Exception:
            syms_all = _symbol_outline(p)
        total_syms = len(syms_all)
        syms = syms_all[:250]
        out_o: dict[str, Any] = {
            "ok": True,
            "path": str(p),
            "count": len(syms),
            "total_symbols": total_syms,
            "symbols": syms,
        }
        if total_syms > 250:
            out_o["truncated"] = True
        return out_o
    if action == "read":
        resolved_note = ""
        if p.name.startswith("job_") and (not p.is_file() or p.stat().st_size == 0):
            m_jb = re.match(r"^(job_\d+_[0-9a-fA-F]+)\.", p.name)
            if m_jb:
                jb_stem = m_jb.group(1)
                for cand_suf in (".out.log", ".py.log", ".err.log", ".py.err.log"):
                    alt_p = p.parent / f"{jb_stem}{cand_suf}"
                    if alt_p.is_file() and alt_p.stat().st_size > 0:
                        resolved_note = f"Auto-resolved '{p.name}' -> '{alt_p.name}'"
                        p = alt_p
                        break
        if not p.is_file():
            return {"ok": False, "error": f"Not a file: {p}"}
        raw = p.read_bytes()
        sha = _record_agent_seen(p, content=raw)
        resolved_p = str(p.resolve())
        _record_file_presence(resolved_p, action="read")
        lines = raw.decode("utf-8", errors="replace").splitlines()
        total_lines = len(lines)
        s = max(1, start_line)
        if full:
            e = total_lines if (start_line == 1 and end_line == 200) else min(total_lines, end_line)
            line_truncated = False
        else:
            e = min(total_lines, end_line, s + _MAX_DEFAULT_READ_LINES - 1)
            hit_line_cap = end_line > s + _MAX_DEFAULT_READ_LINES - 1 and e < total_lines
            default_win_trunc = start_line == 1 and end_line == 200 and total_lines > e
            line_truncated = hit_line_cap or default_win_trunc
        slice_key = f"{s}:{e}:{'full' if full else 'win'}"
        if sha and _check_read_etag(_current_caller_id(), resolved_p, sha, force=force, extra_key=slice_key):
            unchanged_res: dict[str, Any] = {
                "ok": True,
                "unchanged": True,
                "path": str(p),
                "sha256": sha,
            }
            return _attach_peers(unchanged_res, p)
        body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
        if full:
            char_truncated = False
            content_out = body
        else:
            char_truncated = len(body) > MAX_OUT
            content_out = (
                _trunc(
                    body,
                    MAX_OUT,
                    proj_dir=proj_dir,
                    tag=f"read_{p.name}",
                    spill=not p.name.startswith(("spill_", "batch_result_")),
                )
                if char_truncated
                else body
            )
            if line_truncated or char_truncated:
                marker = _format_truncation_marker(total_lines, len(raw), str(p))
                content_out = f"{content_out}\n{marker}" if content_out else marker
        out_r: dict[str, Any] = {
            "ok": True,
            "path": str(p),
            "total_lines": total_lines,
            "sha256": sha,
            "content": content_out,
        }
        if char_truncated:
            out_r.update(truncated=True, continue_with={"action": "read_chunk", "path": str(p), "offset_bytes": 0})
        if line_truncated:
            out_r["truncated"] = True
            out_r["next_offset"] = e + 1
            syms = _symbol_outline(p)[:50]
            if syms:
                out_r["outline"] = syms
        elif not full and e < total_lines:
            out_r["next_offset"] = e + 1
        if resolved_note:
            out_r["note"] = resolved_note
        return _attach_peers(out_r, p)
    if action == "write":
        if p.exists() and not p.is_file():
            return {"ok": False, "code": "not_a_file", "error": f"Not a file: {p}"}
        force_ow = replacement.strip().lower() == "force_overwrite"
        before_b = p.read_bytes() if p.is_file() else None
        after_b = content.encode("utf-8")
        cp_id = commit_edit(
            "write",
            project,
            proj_dir,
            {p: before_b},
            {p: after_b},
            expected_sha256=expected_sha256,
            force_overwrite=force_ow,
        )
        resolved_p = str(p.resolve())
        _invalidate_read_etag(resolved_p)
        _record_file_presence(resolved_p, action="edit")
        _audit("fs.write", f"[proj={project}] {p} (cp={cp_id})" if project else f"{p} (cp={cp_id})")
        w_res: dict[str, Any] = {
            "ok": True,
            "path": str(p),
            "checkpoint_id": cp_id,
            "bytes": len(after_b),
            "sha256": hashlib.sha256(after_b).hexdigest(),
        }
        if verbose:
            w_res["project_dir"] = str(proj_dir) if proj_dir else None
            d_txt, plus, minus = _compute_unified_diff(str(p), before_b, after_b)
            w_res.update(diff=d_txt, added_lines=plus, removed_lines=minus)
        w_res.update(_check_file_syntax(p, content))
        return _attach_peers(w_res, p)
    if action == "patch":
        if not target and edits_json.strip():
            return _run_batch_edits("apply_edits", path, edits_json, project, proj_dir, allow_outside, verbose=verbose)
        if not target and content.strip() and not replacement:
            return {
                "ok": False,
                "code": "empty_target",
                "error": "action='patch' requires target='<exact old snippet>' and replacement='<new snippet>'. You passed 'content' with an empty 'target' — use action='write' to replace the whole file, or specify 'target' and 'replacement'.",
            }
        if not p.is_file():
            return {"ok": False, "error": f"Not a file: {p}"}
        before_b = p.read_bytes()
        check_revision(p, hashlib.sha256(before_b).hexdigest(), expected_sha256)
        src = before_b.decode("utf-8")
        patched_src, mmode, patch_err = _smart_apply_patch(src, target, replacement, f"patch ({p.name})")
        if patch_err is not None or patched_src is None:
            return patch_err
        after_b = patched_src.encode("utf-8")
        cp_id = commit_edit("patch", project, proj_dir, {p: before_b}, {p: after_b})
        resolved_p = str(p.resolve())
        _invalidate_read_etag(resolved_p)
        _record_file_presence(resolved_p, action="edit")
        _audit("fs.patch", f"[proj={project}] {p} ({mmode}, cp={cp_id})" if project else f"{p} ({mmode}, cp={cp_id})")
        p_res: dict[str, Any] = {
            "ok": True,
            "path": str(p),
            "checkpoint_id": cp_id,
            "match_mode": mmode,
            "sha256": hashlib.sha256(after_b).hexdigest(),
        }
        if verbose:
            p_res["project_dir"] = str(proj_dir) if proj_dir else None
            d_txt, plus, minus = _compute_unified_diff(str(p), before_b, after_b)
            p_res.update(diff=d_txt, added_lines=plus, removed_lines=minus)
        p_res.update(_check_file_syntax(p, patched_src))
        return _attach_peers(p_res, p)
    if action == "trash":
        if not p.exists():
            return {"ok": False, "error": f"Path not found: {p}"}
        home = Path.home().resolve()
        trash_dir = home / ".Trash"
        zones = {WORKSPACES_ROOT / d for d in ("projects", "inbox", "ops", "links")}
        roots = {home, home / "Projects", WORKSPACES_ROOT, *zones, trash_dir, Path("/")}
        if proj_dir:
            roots.update({proj_dir, proj_dir / ".scratch"})
        if (
            p in roots
            or p in home.parents
            or p.parent in zones
            or (proj_dir and p in proj_dir.parents)
            or _is_registered_project_root(p)
        ):
            return {"ok": False, "code": "protected_root", "error": "Cannot trash a project, workspace or home root"}
        raw = Path(path.strip()).expanduser()
        if not raw.is_absolute():
            raw = (proj_dir or home) / raw
        cp_root = (proj_dir / ".scratch" if proj_dir else BG_LOG_DIR) / "checkpoints"
        if raw.is_symlink() or cp_root.is_relative_to(p) or p.is_relative_to(cp_root):
            return {"ok": False, "code": "protected_path", "error": "Cannot trash a link or checkpoint storage"}
        dest = trash_dir / p.name
        if os.path.lexists(dest):
            dest = trash_dir / f"{p.stem}_{secrets.token_hex(6)}{p.suffix}"
        source = p.read_bytes() if p.is_file() and p.stat().st_size <= 500_000 else p
        cp_id = commit_edit(
            "trash",
            project,
            proj_dir,
            {p: source},
            {p: None},
            moved_to={p: dest},
            expected_sha256=expected_sha256,
            force_overwrite=replacement == "force_overwrite",
        )
        _invalidate_read_etag(str(p.resolve()))
        _record_file_presence(str(p.resolve()), action="edit")
        _audit("fs.trash", f"{p} -> {dest} (cp={cp_id})")
        return {"ok": True, "trashed_from": str(p), "trashed_to": str(dest), "checkpoint_id": cp_id}
    if action == "list":
        if not p.is_dir():
            if _is_missing_relative_project_subdir(path, p, proj_dir):
                return {"ok": True, "exists": False, "path": str(p), "count": 0, "items": [], "entries": []}
            return {"ok": False, "error": f"Not a directory: {p}"}
        items = sorted(
            [{"name": c.name, "dir": c.is_dir(), "bytes": 0 if c.is_dir() else c.stat().st_size} for c in p.iterdir()],
            key=lambda x: (not x["dir"], x["name"]),
        )
        return {"ok": True, "path": str(p), "count": len(items), "items": items[:200]}
    if action == "find":
        if not p.exists() and _is_missing_relative_project_subdir(path, p, proj_dir):
            return {
                "ok": True,
                "exists": False,
                "path": str(p),
                "count": 0,
                "total_matched": 0,
                "truncated": False,
                "files": [],
                "entries": [],
            }
        return _smart_find(p, pattern)
    if action == "grep":
        glob_filter = target.strip()
        rg = shutil.which("rg") or "/opt/homebrew/bin/rg"
        if Path(rg).is_file():
            base_rg = [
                rg,
                "-n",
                "--max-count",
                "80",
                "-g",
                "!.git",
                "-g",
                "!node_modules",
                "-g",
                "!.venv",
                "-g",
                "!__pycache__",
            ]
            if glob_filter:
                base_rg.append(f"--glob={glob_filter}")
            r_rg = _exec(base_rg + ["--", pattern, str(p)], timeout_sec=15, proj_dir=proj_dir, tag="grep")
            if r_rg.get("exit_code") == 2 and "regex parse error" in str(r_rg.get("stderr", "")).lower():
                r_lit = _exec(
                    base_rg + ["-F", "--", pattern, str(p)], timeout_sec=15, proj_dir=proj_dir, tag="grep_lit"
                )
                r_lit["literal_fallback"] = True
                return _grep_result(r_lit)
            return _grep_result(r_rg)
        if glob_filter or not shutil.which("grep"):
            return _python_grep(p, pattern, glob_filter, proj_dir)
        return _grep_result(
            _exec(["grep", "-rn", "--", pattern, str(p)], timeout_sec=15, proj_dir=proj_dir, tag="grep")
        )
    return {"ok": False, "error": f"Unknown action: {action}"}
