"""Multi-language symbol extraction and budgeted repository maps (100% stdlib + optional rg/git)."""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from core.execution import _subproc_platform_kwargs

_MAX_PARSE_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap per file
_MAX_REGEX_LINE_LEN = 4096  # Skip minified/bundled lines before regex extraction (ReDoS guard)
_MAX_SIG_CHARS = 80
_MAX_NAME_CHARS = 120

_IGNORE_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        ".scratch",
        "target",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".next",
        ".nuxt",
        ".turbo",
        ".cache",
        ".Trash",
        "checkpoints",
        ".tox",
        ".eggs",
        ".idea",
        ".vscode",
        "DerivedData",
        "Pods",
    }
)

_LOCKFILES = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lockb",
        "bun.lock",
        "uv.lock",
        "poetry.lock",
        "pdm.lock",
        "pipfile.lock",
        "cargo.lock",
        "go.sum",
        "gemfile.lock",
        "composer.lock",
        "packages.lock.json",
        "flake.lock",
        "podfile.lock",
    }
)

_BINARY_OR_ASSET_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".icns",
        ".tiff",
        ".psd",
        ".svg",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".dmg",
        ".pkg",
        ".wasm",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".eot",
        ".mp3",
        ".wav",
        ".ogg",
        ".flac",
        ".m4a",
        ".mp4",
        ".mov",
        ".webm",
        ".avi",
        ".mkv",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".a",
        ".o",
        ".obj",
        ".lib",
        ".pyc",
        ".pyo",
        ".class",
        ".jar",
        ".sqlite",
        ".sqlite3",
        ".db",
        ".bin",
        ".dat",
        ".map",
        ".ds_store",
    }
)

_ENTRYPOINT_NAMES = frozenset(
    {
        "readme.md",
        "agents.md",
        "claude.md",
        "project.md",
        ".fast-host.json",
        "pyproject.toml",
        "package.json",
        "cargo.toml",
        "go.mod",
        "package.swift",
        "makefile",
        "dockerfile",
        "server.py",
        "main.py",
        "app.py",
        "cli.py",
        "index.ts",
        "index.tsx",
        "index.js",
        "index.jsx",
        "main.ts",
        "main.tsx",
        "main.js",
        "app.ts",
        "app.tsx",
        "main.go",
        "main.rs",
        "lib.rs",
        "program.cs",
    }
)

_CODE_EXTS = frozenset(
    {
        ".py",
        ".pyw",
        ".pyi",
        ".ts",
        ".tsx",
        ".mts",
        ".cts",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".swift",
        ".cs",
        ".java",
        ".kt",
        ".kts",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".hpp",
        ".hh",
        ".hxx",
        ".m",
        ".mm",
        ".sh",
        ".bash",
        ".zsh",
        ".ksh",
        ".ps1",
        ".psm1",
        ".html",
        ".htm",
        ".vue",
        ".svelte",
    }
)

_CORE_TOP_DIRS = frozenset(
    {
        "src",
        "core",
        "lib",
        "tools",
        "gateway",
        "pkg",
        "cmd",
        "app",
        "internal",
        "server",
        "api",
        "client",
        "web",
        "packages",
    }
)

_TEST_DIR_PARTS = frozenset({"tests", "test", "__tests__", "spec", "specs", "fixtures", "mocks", "e2e"})

_CONTROL_KEYWORDS = frozenset(
    {
        "if",
        "else",
        "for",
        "while",
        "do",
        "switch",
        "case",
        "catch",
        "try",
        "finally",
        "return",
        "throw",
        "new",
        "delete",
        "typeof",
        "instanceof",
        "await",
        "yield",
        "super",
        "this",
        "with",
        "using",
        "lock",
        "synchronized",
        "sizeof",
        "alignof",
        "decltype",
        "static_assert",
        "assert",
        "print",
        "require",
        "import",
        "export",
        "from",
        "default",
        "break",
        "continue",
        "goto",
        "guard",
        "defer",
        "select",
        "go",
        "match",
        "where",
        "when",
        "foreach",
    }
)


def _compact_sig(sig: str, limit: int = _MAX_SIG_CHARS) -> str:
    if not sig:
        return ""
    cleaned = re.sub(r"\s+", " ", sig).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _sym(kind: str, name: str, line: int, end_line: int | None = None, sig: str = "") -> dict[str, Any]:
    clean_name = re.sub(r"\s+", " ", name).strip()
    if len(clean_name) > _MAX_NAME_CHARS:
        clean_name = clean_name[: _MAX_NAME_CHARS - 1].rstrip() + "…"
    return {
        "kind": kind,
        "name": clean_name,
        "line": int(line),
        "end_line": int(end_line) if end_line is not None else None,
        "sig": _compact_sig(sig),
    }


def _read_text_safe(p: Path) -> str | None:
    try:
        st = p.stat()
        if st.st_size == 0:
            return ""
        with open(p, "rb") as fh:
            raw = fh.read(_MAX_PARSE_BYTES)
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None
    return raw.decode("utf-8", errors="replace")


def _indent_len(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


# ---------------------------------------------------------------------------
# Python extractor (AST primary + indentation-aware regex fallback)
# ---------------------------------------------------------------------------


def _format_py_arg(arg: ast.arg, default: ast.expr | None = None) -> str:
    part = arg.arg
    if arg.annotation is not None:
        try:
            ann = ast.unparse(arg.annotation)
            if len(ann) <= 24:
                part += f": {ann}"
        except Exception:
            pass
    if default is not None:
        try:
            dv = ast.unparse(default)
            part += f"={dv}" if len(dv) <= 14 else "=…"
        except Exception:
            part += "=…"
    return part


def _format_py_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    a = node.args
    parts: list[str] = []

    pos_and_reg = list(a.posonlyargs) + list(a.args)
    defaults = list(a.defaults)
    pad = len(pos_and_reg) - len(defaults)
    padded_defaults: list[ast.expr | None] = [None] * max(0, pad) + defaults

    for idx, arg in enumerate(pos_and_reg):
        parts.append(_format_py_arg(arg, padded_defaults[idx] if idx < len(padded_defaults) else None))
        if a.posonlyargs and idx == len(a.posonlyargs) - 1:
            parts.append("/")

    if a.vararg is not None:
        parts.append("*" + _format_py_arg(a.vararg))
    elif a.kwonlyargs:
        parts.append("*")

    for idx, kw in enumerate(a.kwonlyargs):
        kw_def = a.kw_defaults[idx] if idx < len(a.kw_defaults) else None
        parts.append(_format_py_arg(kw, kw_def))

    if a.kwarg is not None:
        parts.append("**" + _format_py_arg(a.kwarg))

    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    sig = f"{prefix}({', '.join(parts)})"
    if node.returns is not None:
        try:
            ret = ast.unparse(node.returns)
            cand = f"{sig} -> {ret}"
            if len(cand) <= _MAX_SIG_CHARS:
                sig = cand
        except Exception:
            pass
    return _compact_sig(sig, _MAX_SIG_CHARS)


def _extract_python_ast(text: str, filename: str, max_symbols: int) -> list[dict[str, Any]]:
    tree = ast.parse(text, filename=filename)
    out: list[dict[str, Any]] = []

    def _visit_block(stmts: list[ast.stmt], class_prefix: str) -> None:
        for stmt in stmts:
            if len(out) >= max_symbols:
                return
            if isinstance(stmt, ast.ClassDef):
                full_name = f"{class_prefix}.{stmt.name}" if class_prefix else stmt.name
                bases_sig = ""
                if stmt.bases:
                    try:
                        bases_sig = f"({', '.join(ast.unparse(b) for b in stmt.bases)})"
                    except Exception:
                        bases_sig = ""
                out.append(
                    _sym(
                        "class",
                        full_name,
                        stmt.lineno,
                        getattr(stmt, "end_lineno", stmt.lineno),
                        bases_sig,
                    )
                )
                _visit_block(stmt.body, full_name)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                full_name = f"{class_prefix}.{stmt.name}" if class_prefix else stmt.name
                kind = "method" if class_prefix else "func"
                out.append(
                    _sym(
                        kind,
                        full_name,
                        stmt.lineno,
                        getattr(stmt, "end_lineno", stmt.lineno),
                        _format_py_func_sig(stmt),
                    )
                )
            elif isinstance(stmt, ast.If):
                _visit_block(stmt.body, class_prefix)
                _visit_block(stmt.orelse, class_prefix)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                _visit_block(stmt.body, class_prefix)
            elif isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
                _visit_block(stmt.body, class_prefix)
                for h in stmt.handlers:
                    _visit_block(h.body, class_prefix)
                _visit_block(stmt.orelse, class_prefix)
                _visit_block(stmt.finalbody, class_prefix)
            elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    _visit_block(case.body, class_prefix)

    _visit_block(tree.body, "")
    return out


_PY_CLASS_RE = re.compile(r"^([ \t]*)class\s+([A-Za-z_]\w*)\s*(\([^)]*\))?\s*:")
_PY_DEF_RE = re.compile(
    r"^([ \t]*)(async\s+)?def\s+([A-Za-z_]\w*)\s*(\([^)]*\))?(?:\s*->\s*([^:#\n]+))?\s*:"
)


def _extract_python_regex(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    class_stack: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        ind = _indent_len(line)
        while class_stack and ind <= class_stack[-1][0]:
            class_stack.pop()
        m_cls = _PY_CLASS_RE.match(line)
        if m_cls:
            cname = m_cls.group(2)
            full_name = f"{class_stack[-1][1]}.{cname}" if class_stack else cname
            out.append(_sym("class", full_name, lineno, None, m_cls.group(3) or ""))
            class_stack.append((ind, full_name))
            continue
        m_def = _PY_DEF_RE.match(line)
        if m_def:
            is_async = bool(m_def.group(2))
            fname = m_def.group(3)
            args = m_def.group(4) or "()"
            ret = f" -> {m_def.group(5).strip()}" if m_def.group(5) else ""
            sig = f"{'async ' if is_async else ''}{args}{ret}"
            if class_stack and ind > class_stack[-1][0]:
                out.append(_sym("method", f"{class_stack[-1][1]}.{fname}", lineno, None, sig))
            elif ind == 0:
                out.append(_sym("func", fname, lineno, None, sig))
    return out


# ---------------------------------------------------------------------------
# Multi-language regex extractors
# ---------------------------------------------------------------------------

_TS_CLASS_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"
    r"(?:<[^>]*>)?(?:\s+(?:extends|implements)\s+([^{]+))?"
)
_TS_IFACE_RE = re.compile(
    r"^\s*(?:export\s+)?(?:declare\s+)?interface\s+([A-Za-z_$][\w$]*)(?:<[^>]*>)?(?:\s+extends\s+([^{]+))?"
)
_TS_TYPE_RE = re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?type\s+([A-Za-z_$][\w$]*)(?:<[^>]*>)?\s*=")
_TS_ENUM_RE = re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)")
_TS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"
    r"(?:<[^>]*>)?\s*(\([^)]*\))(?:\s*:\s*([^{;]+))?"
)
_TS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)(?:\s*:\s*[^=]+)?\s*=\s*"
    r"(async\s+)?(?:function\s*\*?\s*(?:[A-Za-z_$][\w$]*)?\s*(\([^)]*\))|(\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::\s*[^=>{]+)?=>)"
)
_TS_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|readonly|override|abstract|declare|async|get|set)\s+)*"
    r"(?:\*\s*)?([A-Za-z_$#][\w$]*)\s*(?:<[^>]*>)?\s*(\([^)]*\))(?:\s*:\s*([^{;]+))?\s*\{"
)


def _extract_js_ts(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    class_stack: list[tuple[int, str]] = []
    in_block_comment = False
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        line = raw_line
        stripped = line.strip()
        if in_block_comment:
            if "*/" in stripped:
                in_block_comment = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped[2:]:
                in_block_comment = True
            continue
        if not stripped or stripped.startswith("//"):
            continue

        ind = _indent_len(line)
        if stripped.startswith("}"):
            while class_stack and ind <= class_stack[-1][0]:
                class_stack.pop()
            continue
        while class_stack and ind <= class_stack[-1][0]:
            class_stack.pop()

        if m := _TS_CLASS_RE.match(line):
            cname = m.group(1)
            sig = m.group(2).strip() if m.group(2) else ""
            out.append(_sym("class", cname, lineno, None, sig))
            if "{" in line or not stripped.endswith(";"):
                class_stack.append((ind, cname))
        elif m := _TS_IFACE_RE.match(line):
            out.append(_sym("interface", m.group(1), lineno, None, m.group(2) or ""))
        elif m := _TS_TYPE_RE.match(line):
            out.append(_sym("type", m.group(1), lineno))
        elif m := _TS_ENUM_RE.match(line):
            out.append(_sym("enum", m.group(1), lineno))
        elif m := _TS_FUNC_RE.match(line):
            prefix = "async " if m.group(1) else ""
            ret = f": {m.group(4).strip()}" if m.group(4) else ""
            out.append(_sym("func", m.group(2), lineno, None, f"{prefix}{m.group(3)}{ret}"))
        elif m := _TS_ARROW_RE.match(line):
            if class_stack and ind > class_stack[-1][0]:
                continue
            prefix = "async " if m.group(2) else ""
            args = m.group(3) or m.group(4) or "()"
            if not args.startswith("("):
                args = f"({args})"
            out.append(_sym("func", m.group(1), lineno, None, f"{prefix}{args}"))
        elif class_stack and ind > class_stack[-1][0]:
            if m := _TS_METHOD_RE.match(line):
                mname = m.group(1)
                if mname.lstrip("#") not in _CONTROL_KEYWORDS:
                    ret = f": {m.group(3).strip()}" if m.group(3) else ""
                    out.append(_sym("method", f"{class_stack[-1][1]}.{mname}", lineno, None, f"{m.group(2)}{ret}"))
    return out


_GO_METHOD_RE = re.compile(
    r"^\s*func\s*\(\s*(?:[A-Za-z_]\w*\s+)?\*?([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)\s*"
    r"([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*(\([^)]*\))([^{]*)"
)
_GO_FUNC_RE = re.compile(r"^\s*func\s+([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*(\([^)]*\))([^{]*)")
_GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_]\w*)(?:\[[^\]]*\])?\s+(struct|interface|\S+)")


def _extract_go(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        if m := _GO_METHOD_RE.match(line):
            recv, name, args, ret = m.group(1), m.group(2), m.group(3), m.group(4).strip()
            out.append(_sym("method", f"{recv}.{name}", lineno, None, f"{args} {ret}".strip()))
        elif m := _GO_FUNC_RE.match(line):
            out.append(_sym("func", m.group(1), lineno, None, f"{m.group(2)} {m.group(3).strip()}".strip()))
        elif m := _GO_TYPE_RE.match(line):
            t = m.group(2)
            kind = t if t in ("struct", "interface") else "type"
            out.append(_sym(kind, m.group(1), lineno, None, "" if kind != "type" else t))
    return out


_RS_STRUCT_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+([A-Za-z_]\w*)")
_RS_ENUM_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+([A-Za-z_]\w*)")
_RS_TRAIT_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?trait\s+([A-Za-z_]\w*)")
_RS_IMPL_RE = re.compile(
    r"^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+(?:([A-Za-z_][\w:<>]*)\s+for\s+)?([A-Za-z_][\w:]*)"
)
_RS_FN_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(async\s+)?(?:unsafe\s+)?(?:extern\s+(?:\"[^\"]*\"\s+)?)?"
    r"fn\s+([A-Za-z_]\w*)(?:<[^>]*>)?\s*(\([^)]*\))(?:\s*->\s*([^{;]+))?"
)


def _extract_rust(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    scope_stack: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        ind = _indent_len(line)
        if stripped.startswith("}"):
            while scope_stack and ind <= scope_stack[-1][0]:
                scope_stack.pop()
            continue
        while scope_stack and ind <= scope_stack[-1][0]:
            scope_stack.pop()

        if m := _RS_STRUCT_RE.match(line):
            out.append(_sym("struct", m.group(1), lineno))
        elif m := _RS_ENUM_RE.match(line):
            out.append(_sym("enum", m.group(1), lineno))
        elif m := _RS_TRAIT_RE.match(line):
            tname = m.group(1)
            out.append(_sym("trait", tname, lineno))
            scope_stack.append((ind, tname))
        elif m := _RS_IMPL_RE.match(line):
            trait_n, target_n = m.group(1), m.group(2)
            label = f"{trait_n} for {target_n}" if trait_n else target_n
            out.append(_sym("impl", label, lineno))
            scope_stack.append((ind, target_n.split("::")[-1]))
        elif m := _RS_FN_RE.match(line):
            prefix = "async " if m.group(1) else ""
            ret = f" -> {m.group(4).strip()}" if m.group(4) else ""
            sig = f"{prefix}{m.group(3)}{ret}"
            if scope_stack and ind > scope_stack[-1][0]:
                out.append(_sym("method", f"{scope_stack[-1][1]}.{m.group(2)}", lineno, None, sig))
            else:
                out.append(_sym("func", m.group(2), lineno, None, sig))
    return out


_SWIFT_TYPE_RE = re.compile(
    r"^\s*(?:(?:public|private|fileprivate|internal|open|final|indirect|nonisolated|@\w+(?:\([^)]*\))?)\s+)*"
    r"(class|struct|enum|protocol|actor|extension)\s+([A-Za-z_][\w.]*)"
)
_SWIFT_FUNC_RE = re.compile(
    r"^\s*(?:(?:public|private|fileprivate|internal|open|static|class|final|override|mutating|nonmutating|nonisolated|@\w+(?:\([^)]*\))?)\s+)*"
    r"func\s+([A-Za-z_]\w*)(?:<[^>]*>)?\s*(\([^)]*\))(?:\s*(?:async|throws|rethrows))*\s*(?:->\s*([^{]+))?"
)


def _extract_swift(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    scope_stack: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        if len(line) > _MAX_REGEX_LINE_LEN:
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        ind = _indent_len(line)
        if stripped.startswith("}"):
            while scope_stack and ind <= scope_stack[-1][0]:
                scope_stack.pop()
            continue
        while scope_stack and ind <= scope_stack[-1][0]:
            scope_stack.pop()

        if m := _SWIFT_TYPE_RE.match(line):
            kind, tname = m.group(1), m.group(2)
            out.append(_sym(kind, tname, lineno))
            scope_stack.append((ind, tname))
        elif m := _SWIFT_FUNC_RE.match(line):
            ret = f" -> {m.group(3).strip()}" if m.group(3) else ""
            sig = f"{m.group(2)}{ret}"
            if scope_stack and ind > scope_stack[-1][0]:
                out.append(_sym("method", f"{scope_stack[-1][1]}.{m.group(1)}", lineno, None, sig))
            else:
                out.append(_sym("func", m.group(1), lineno, None, sig))
    return out


_CS_JAVA_TYPE_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|final|sealed|abstract|partial|readonly|unsafe|ref|data|open|enum)\s+)*"
    r"(class|interface|struct|record|enum)\s+([A-Za-z_]\w*)"
)
_CS_JAVA_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|final|virtual|override|abstract|sealed|async|extern|unsafe|synchronized|native|inline|suspend|new)\s+)+"
    r"(?:(?:[A-Za-z_][\w.<>,?\[\]\s]*?)\s+)?([A-Za-z_]\w*)(?:<[^>]*>)?\s*(\([^)]*\))\s*(?:where\b[^{]*)?(?:\{|=>|;)"
)
_KT_FUN_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|override|suspend|inline|tailrec|operator|infix|external)\s+)*"
    r"fun\s+(?:<[^>]*>\s+)?(?:[A-Za-z_][\w.]*\.)?([A-Za-z_]\w*)\s*(\([^)]*\))(?:\s*:\s*([^{=]+))?"
)


def _extract_cs_java_kt(text: str, max_symbols: int, *, is_kotlin: bool = False) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    scope_stack: list[tuple[int, str]] = []
    in_block_comment = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        if len(line) > _MAX_REGEX_LINE_LEN:
            if in_block_comment and "*/" in line:
                in_block_comment = False
            continue
        stripped = line.strip()
        if in_block_comment:
            if "*/" in stripped:
                in_block_comment = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped[2:]:
                in_block_comment = True
            continue
        if not stripped or stripped.startswith("//") or stripped.startswith("[") or stripped.startswith("@"):
            continue
        ind = _indent_len(line)
        if stripped.startswith("}"):
            while scope_stack and ind <= scope_stack[-1][0]:
                scope_stack.pop()
            continue
        while scope_stack and ind <= scope_stack[-1][0]:
            scope_stack.pop()

        if m := _CS_JAVA_TYPE_RE.match(line):
            kind, tname = m.group(1), m.group(2)
            full_name = f"{scope_stack[-1][1]}.{tname}" if scope_stack else tname
            out.append(_sym(kind, full_name, lineno))
            if not stripped.endswith(";"):
                scope_stack.append((ind, full_name))
            continue

        if is_kotlin:
            if m := _KT_FUN_RE.match(line):
                ret = f": {m.group(3).strip()}" if m.group(3) else ""
                sig = f"{m.group(2)}{ret}"
                if scope_stack and ind > scope_stack[-1][0]:
                    out.append(_sym("method", f"{scope_stack[-1][1]}.{m.group(1)}", lineno, None, sig))
                else:
                    out.append(_sym("func", m.group(1), lineno, None, sig))
            continue

        if scope_stack and ind > scope_stack[-1][0]:
            if m := _CS_JAVA_METHOD_RE.match(line):
                mname = m.group(1)
                if mname not in _CONTROL_KEYWORDS:
                    out.append(_sym("method", f"{scope_stack[-1][1]}.{mname}", lineno, None, m.group(2)))
    return out


_C_TYPE_RE = re.compile(
    r"^\s*(?:typedef\s+)?(class|struct|enum(?:\s+class)?|namespace|union)\s+([A-Za-z_]\w*)"
)
_C_FUNC_RE = re.compile(
    r"^(?:[ \t]*)(?:(?:static|inline|extern|virtual|constexpr|consteval|explicit|friend|unsigned|signed|const|struct)\s+)*"
    r"[A-Za-z_][\w:*&<>,\s]*?\s+([A-Za-z_~][\w:~]*)\s*(\([^;{}]*\))\s*(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?\{"
)


def _extract_c_cpp(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    in_block_comment = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        if len(line) > _MAX_REGEX_LINE_LEN:
            if in_block_comment and "*/" in line:
                in_block_comment = False
            continue
        stripped = line.strip()
        if in_block_comment:
            if "*/" in stripped:
                in_block_comment = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped[2:]:
                in_block_comment = True
            continue
        if not stripped or stripped.startswith("//") or stripped.startswith("#"):
            continue
        if m := _C_TYPE_RE.match(line):
            if stripped.endswith(";") and "{" not in stripped and not stripped.startswith("typedef"):
                continue
            kind = m.group(1).split()[0]
            out.append(_sym(kind, m.group(2), lineno))
        elif m := _C_FUNC_RE.match(line):
            fname = m.group(1)
            base_name = fname.split("::")[-1].lstrip("~")
            if base_name not in _CONTROL_KEYWORDS:
                kind = "method" if "::" in fname else "func"
                out.append(_sym(kind, fname, lineno, None, m.group(2)))
    return out


_SH_FUNC_RE = re.compile(
    r"^\s*(?:function\s+([A-Za-z_][\w-]*)(?:\s*\(\s*\))?|([A-Za-z_][\w-]*)\s*\(\s*\))\s*\{?"
)


def _extract_shell(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if m := _SH_FUNC_RE.match(line):
            name = m.group(1) or m.group(2)
            if name and name not in _CONTROL_KEYWORDS:
                out.append(_sym("func", name, lineno))
    return out


_PS1_FUNC_RE = re.compile(r"^\s*(?:function|filter)\s+([A-Za-z_][\w:-]*)\s*(\([^)]*\))?", re.IGNORECASE)


def _extract_powershell(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if m := _PS1_FUNC_RE.match(line):
            out.append(_sym("func", m.group(1), lineno, None, m.group(2) or ""))
    return out


_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*$")


def _extract_markdown(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    in_fence = False
    fence_char = ""
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            ch = stripped[0]
            if not in_fence:
                in_fence = True
                fence_char = ch
            elif ch == fence_char:
                in_fence = False
            continue
        if in_fence:
            continue
        if m := _MD_HEADING_RE.match(line):
            out.append(_sym("heading", m.group(2).strip(), lineno, None, m.group(1)))
    return out


_JSON_KEY_RE = re.compile(r'^\s*"([^"\\]+)"\s*:\s*(.*)$')


def _extract_json(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    depth = 0
    in_str = False
    esc = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        if depth == 1:
            if m := _JSON_KEY_RE.match(line):
                val = m.group(2).strip().rstrip(",")
                if val.startswith("{"):
                    sig = "{...}"
                elif val.startswith("["):
                    sig = "[...]"
                else:
                    sig = val
                out.append(_sym("key", m.group(1), lineno, None, sig))
        for ch in line:
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
    return out


_YAML_KEY_RE = re.compile(r"""^([A-Za-z0-9_.-]+|"[^"]+"|'[^']+')\s*:(.*)$""")


def _extract_yaml(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        if not line or line[0] in (" ", "\t", "#", "-") or line.startswith("---"):
            continue
        if m := _YAML_KEY_RE.match(line):
            key = m.group(1).strip("'\"")
            val = m.group(2).strip()
            out.append(_sym("key", key, lineno, None, val))
    return out


_TOML_SEC_RE = re.compile(r"^\s*(\[{1,2}\s*[^\]]+?\s*\]{1,2})\s*(?:#.*)?$")
_TOML_KEY_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*=\s*(.+?)\s*(?:#.*)?$")


def _extract_toml(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    in_section = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if m := _TOML_SEC_RE.match(line):
            sec = m.group(1).strip("[] \t")
            out.append(_sym("section", sec, lineno, None, m.group(1).strip()))
            in_section = True
        elif not in_section:
            if m := _TOML_KEY_RE.match(line):
                out.append(_sym("key", m.group(1), lineno, None, m.group(2)))
    return out


_HTML_SECTION_RE = re.compile(r"<section\b([^>]*)>", re.IGNORECASE)
_HTML_SCRIPT_OPEN_RE = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
_HTML_SCRIPT_CLOSE_RE = re.compile(r"</script\s*>", re.IGNORECASE)
_HTML_ID_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9:-]*)\b[^>]*\bid\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_HTML_SRC_ATTR_RE = re.compile(r"""\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_HTML_ID_ATTR_RE = re.compile(r"""\bid\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def _extract_html(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    in_script = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        if in_script:
            if _HTML_SCRIPT_CLOSE_RE.search(line):
                in_script = False
                continue
            if m := _TS_FUNC_RE.match(line):
                prefix = "async " if m.group(1) else ""
                out.append(_sym("func", m.group(2), lineno, None, f"{prefix}{m.group(3)}"))
            elif m := _TS_CLASS_RE.match(line):
                out.append(_sym("class", m.group(1), lineno))
            elif m := _TS_ARROW_RE.match(line):
                prefix = "async " if m.group(2) else ""
                raw_args = m.group(3) or m.group(4) or "()"
                args = raw_args if raw_args.startswith("(") else f"({raw_args})"
                out.append(_sym("func", m.group(1), lineno, None, f"{prefix}{args}"))
            continue

        if m := _HTML_SCRIPT_OPEN_RE.search(line):
            attrs = m.group(1)
            src_m = _HTML_SRC_ATTR_RE.search(attrs)
            name = f"script:{src_m.group(1)}" if src_m else "script"
            out.append(_sym("script", name, lineno))
            if not _HTML_SCRIPT_CLOSE_RE.search(line[m.end() :]):
                in_script = True
            continue

        if m := _HTML_SECTION_RE.search(line):
            id_m = _HTML_ID_ATTR_RE.search(m.group(1))
            name = f"section#{id_m.group(1)}" if id_m else "section"
            out.append(_sym("section", name, lineno))
            continue

        for m in _HTML_ID_TAG_RE.finditer(line):
            if len(out) >= max_symbols:
                break
            out.append(_sym("element", f"{m.group(1).lower()}#{m.group(2)}", lineno))
    return out


_CSS_RULE_RE = re.compile(r"^(@(?:media|keyframes|layer|supports)\s+[^{]+|[.#:\w][^{;@]{0,70})\s*\{")


def _extract_css(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        if not line or line[0] in (" ", "\t", "}", "/"):
            continue
        if m := _CSS_RULE_RE.match(line):
            out.append(_sym("rule", m.group(1).strip(), lineno))
    return out


_GENERIC_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_]\w*)"), "class"),
    (re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)"), "func"),
    (re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"), "func"),
    (re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"), "func"),
    (re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"), "func"),
    (re.compile(r"^(#{1,3})\s+(.+)$"), "heading"),
]


def _extract_generic(text: str, max_symbols: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(out) >= max_symbols:
            break
        for rx, kind in _GENERIC_PATTERNS:
            m = rx.match(line)
            if m:
                name = m.group(2).strip() if kind == "heading" else m.group(1)
                sig = m.group(1) if kind == "heading" else ""
                out.append(_sym(kind, name, lineno, None, sig))
                break
    return out


def extract_symbols(path: Path, max_symbols: int = 80) -> list[dict[str, Any]]:
    """Extract compact structured symbols for a source, markup, or config file."""
    p = Path(path)
    limit = int(max_symbols)
    if limit <= 0 or not p.is_file():
        return []
    text = _read_text_safe(p)
    if text is None or not text:
        return []

    ext = p.suffix.lower()
    if ext in (".py", ".pyw", ".pyi"):
        try:
            return _extract_python_ast(text, str(p), limit)
        except (SyntaxError, ValueError, TypeError):
            return _extract_python_regex(text, limit)
    if ext in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
        return _extract_js_ts(text, limit)
    if ext == ".go":
        return _extract_go(text, limit)
    if ext == ".rs":
        return _extract_rust(text, limit)
    if ext == ".swift":
        return _extract_swift(text, limit)
    if ext in (".cs", ".java"):
        return _extract_cs_java_kt(text, limit, is_kotlin=False)
    if ext in (".kt", ".kts"):
        return _extract_cs_java_kt(text, limit, is_kotlin=True)
    if ext in (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".m", ".mm"):
        return _extract_c_cpp(text, limit)
    if ext in (".sh", ".bash", ".zsh", ".ksh"):
        return _extract_shell(text, limit)
    if ext in (".ps1", ".psm1"):
        return _extract_powershell(text, limit)
    if ext in (".md", ".markdown", ".mdx"):
        return _extract_markdown(text, limit)
    if ext in (".json", ".jsonc"):
        return _extract_json(text, limit)
    if ext in (".yaml", ".yml"):
        return _extract_yaml(text, limit)
    if ext == ".toml":
        return _extract_toml(text, limit)
    if ext in (".html", ".htm", ".vue", ".svelte"):
        return _extract_html(text, limit)
    if ext in (".css", ".scss", ".less"):
        return _extract_css(text, limit)
    return _extract_generic(text, limit)


# ---------------------------------------------------------------------------
# Repository file discovery & budgeted repo map
# ---------------------------------------------------------------------------


def _is_ignored_rel(rel_posix: str) -> bool:
    parts = [pt for pt in rel_posix.split("/") if pt]
    if not parts:
        return True
    for pt in parts[:-1]:
        if pt in _IGNORE_DIRS:
            return True
    if parts[-1] in _IGNORE_DIRS or parts[-1] == ".DS_Store":
        return True
    return False


_DISCOVER_CACHE_LOCK = threading.Lock()
_DISCOVER_CACHE_TTL_SEC = 5.0
_DISCOVER_CACHE_MAX = 64
_DISCOVER_CACHE: dict[tuple[str, str], tuple[float, list[str]]] = {}
_DISCOVER_INFLIGHT: dict[tuple[str, str], threading.Event] = {}


def _discover_cache_key(proj_dir: Path, scan_root: Path) -> tuple[str, str]:
    try:
        p_key = str(proj_dir.resolve())
    except OSError:
        p_key = str(proj_dir)
    try:
        s_key = str(scan_root.resolve())
    except OSError:
        s_key = str(scan_root)
    return (p_key, s_key)


def _discover_files(proj_dir: Path, scan_root: Path) -> list[str]:
    """Return relative POSIX paths (relative to scan_root) respecting .gitignore, with 5s singleflight cache."""
    cache_key = _discover_cache_key(proj_dir, scan_root)
    wait_evt: threading.Event | None = None
    with _DISCOVER_CACHE_LOCK:
        now = time.monotonic()
        hit = _DISCOVER_CACHE.get(cache_key)
        if hit is not None and (now - hit[0]) <= _DISCOVER_CACHE_TTL_SEC:
            return list(hit[1])
        wait_evt = _DISCOVER_INFLIGHT.get(cache_key)
        if wait_evt is None:
            owner_evt = threading.Event()
            _DISCOVER_INFLIGHT[cache_key] = owner_evt
        else:
            owner_evt = None

    if wait_evt is not None:
        wait_evt.wait(timeout=15.0)
        with _DISCOVER_CACHE_LOCK:
            hit = _DISCOVER_CACHE.get(cache_key)
            if hit is not None and (time.monotonic() - hit[0]) <= _DISCOVER_CACHE_TTL_SEC:
                return list(hit[1])
        return _discover_files_uncached(proj_dir, scan_root)

    try:
        result = _discover_files_uncached(proj_dir, scan_root)
        with _DISCOVER_CACHE_LOCK:
            now_done = time.monotonic()
            _DISCOVER_CACHE[cache_key] = (now_done, list(result))
            if len(_DISCOVER_CACHE) > _DISCOVER_CACHE_MAX:
                stale = [k for k, (ts, _) in _DISCOVER_CACHE.items() if (now_done - ts) > _DISCOVER_CACHE_TTL_SEC]
                for k in stale:
                    _DISCOVER_CACHE.pop(k, None)
                if len(_DISCOVER_CACHE) > _DISCOVER_CACHE_MAX:
                    overflow = len(_DISCOVER_CACHE) - _DISCOVER_CACHE_MAX
                    for k, _ in sorted(_DISCOVER_CACHE.items(), key=lambda kv: kv[1][0])[:overflow]:
                        _DISCOVER_CACHE.pop(k, None)
        return result
    finally:
        with _DISCOVER_CACHE_LOCK:
            _DISCOVER_INFLIGHT.pop(cache_key, None)
        if owner_evt is not None:
            owner_evt.set()


def _discover_files_uncached(proj_dir: Path, scan_root: Path) -> list[str]:
    """Uncached file discovery respecting .gitignore."""
    rg_bin = shutil.which("rg")
    found: list[str] | None = None

    if rg_bin:
        cmd = [rg_bin, "--files", "--no-messages"]
        for d in (
            ".git",
            ".scratch",
            "node_modules",
            ".venv",
            "venv",
            "__pycache__",
            "dist",
            "build",
            "target",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",
            ".next",
            ".nuxt",
            "checkpoints",
        ):
            cmd.extend(["-g", f"!{d}", "-g", f"!{d}/**"])
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(scan_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=15,
                **_subproc_platform_kwargs(),
            )
            if proc.returncode in (0, 1):
                found = [
                    ln.strip().replace("\\", "/").removeprefix("./")
                    for ln in proc.stdout.splitlines()
                    if ln.strip()
                ]
        except Exception:
            found = None

    if found is None and (proj_dir / ".git").exists():
        git_bin = shutil.which("git")
        if git_bin:
            try:
                proc = subprocess.run(
                    [git_bin, "-c", "core.quotepath=false", "ls-files", "--cached", "--others", "--exclude-standard"],
                    cwd=str(scan_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    stdin=subprocess.DEVNULL,
                    timeout=15,
                    **_subproc_platform_kwargs(),
                )
                if proc.returncode == 0:
                    found = [
                        ln.strip().replace("\\", "/")
                        for ln in proc.stdout.splitlines()
                        if ln.strip() and (scan_root / ln.strip()).is_file()
                    ]
            except Exception:
                found = None

    if found is None:
        found = []
        for root, dirs, files in os.walk(scan_root):
            dirs[:] = sorted(d for d in dirs if d not in _IGNORE_DIRS and not d.startswith("."))
            root_p = Path(root)
            for fname in sorted(files):
                if fname == ".DS_Store":
                    continue
                if fname.startswith(".") and fname != ".fast-host.json":
                    continue
                rel = (root_p / fname).relative_to(scan_root).as_posix()
                found.append(rel)

    # Ensure top-level .fast-host.json is visible even when rg skips dotfiles.
    fh_cfg = scan_root / ".fast-host.json"
    if fh_cfg.is_file() and ".fast-host.json" not in found:
        found.append(".fast-host.json")

    dedup: list[str] = []
    seen: set[str] = set()
    for rel in found:
        norm = rel.lstrip("/")
        if not norm or norm in seen or _is_ignored_rel(norm):
            continue
        seen.add(norm)
        dedup.append(norm)
    return dedup


def _file_priority(rel_posix: str) -> tuple[int, int, int, str]:
    parts = rel_posix.split("/")
    depth = len(parts) - 1
    fname = parts[-1]
    fname_low = fname.lower()
    ext = Path(fname).suffix.lower()
    lower_parts = {pt.lower() for pt in parts[:-1]}

    # Tier 3: lockfiles, minified bundles, binary/media/font assets
    if (
        fname_low in _LOCKFILES
        or ext in _BINARY_OR_ASSET_EXTS
        or fname_low.endswith((".min.js", ".min.css", ".bundle.js"))
    ):
        return (3, 1, depth, rel_posix)

    # Tier 0: root entrypoints, manifests, primary agent/project docs
    if depth <= 1 and fname_low in _ENTRYPOINT_NAMES:
        sub = 0 if depth == 0 else 1
        return (0, sub, depth, rel_posix)

    is_test = bool(lower_parts & _TEST_DIR_PARTS) or (
        fname_low.startswith("test_")
        or fname_low.endswith(("_test.py", "_test.go", "_test.rs"))
        or ".test." in fname_low
        or ".spec." in fname_low
    )

    # Tier 1: core source code files (non-test)
    if ext in _CODE_EXTS and not is_test:
        sub = 0 if (depth == 0 or parts[0].lower() in _CORE_TOP_DIRS) else 1
        return (1, sub, depth, rel_posix)

    # Tier 2: tests, docs, configs, stylesheets
    sub = 0 if is_test else 1
    return (2, sub, depth, rel_posix)


def _format_file_entry(abs_path: Path, display_path: str, tier: int) -> str:
    depth = display_path.count("/")
    indent = "  " * min(depth, 2)

    if tier >= 3:
        fname_low = abs_path.name.lower()
        tag = "lockfile" if fname_low in _LOCKFILES else "asset"
        return f"{indent}{display_path} ({tag})"

    text = _read_text_safe(abs_path)
    if text is None:
        return f"{indent}{display_path} (binary)"
    line_count = 0 if not text else (text.count("\n") + (0 if text.endswith("\n") else 1))

    syms = extract_symbols(abs_path, max_symbols=24)
    if not syms:
        return f"{indent}{display_path} ({line_count} lines)"

    parts: list[str] = []
    sym_chars = 0
    shown_syms = 0
    max_sym_budget = 160
    max_syms_per_file = 10
    for s in syms:
        sname = s["name"]
        if len(sname) > 42:
            sname = sname[:41].rstrip() + "…"
        token = f"{sname}:{s['line']}"
        add_len = len(token) + (2 if parts else 0)
        if shown_syms >= max_syms_per_file or (parts and sym_chars + add_len > max_sym_budget):
            break
        parts.append(token)
        sym_chars += add_len
        shown_syms += 1

    extra = len(syms) - shown_syms
    sym_str = ", ".join(parts) + (f", +{extra}" if extra > 0 else "")
    return f"{indent}{display_path} ({line_count} lines): {sym_str}"


def build_repo_map(
    proj_dir: Path,
    subdir: str = "",
    max_chars: int = 4000,
    max_files: int = 120,
) -> dict[str, Any]:
    """Build a prioritized, compact, budgeted file+symbol map of a project or subdirectory."""
    root = Path(proj_dir).expanduser().resolve()
    if not root.is_dir():
        return {"ok": False, "code": "not_found", "error": f"Project directory not found: {root}"}

    subdir_clean = (subdir or "").strip().replace("\\", "/").strip("/")
    scan_root = root
    if subdir_clean:
        cand = (root / subdir_clean).resolve()
        if cand != root and root not in cand.parents:
            return {
                "ok": False,
                "code": "invalid_subdir",
                "error": f"Subdirectory '{subdir}' escapes project root '{root}'.",
            }
        if not cand.is_dir():
            return {"ok": False, "code": "not_found", "error": f"Subdirectory not found: {subdir_clean}"}
        scan_root = cand

    eff_max_chars = max(1, int(max_chars))
    eff_max_files = max(1, int(max_files))

    discovered = _discover_files(root, scan_root)
    total_files = len(discovered)
    ranked = sorted(
        ((_file_priority(rel), rel) for rel in discovered),
        key=lambda item: item[0],
    )

    lines_out: list[str] = []
    used_chars = 0
    shown_files = 0
    truncated = False

    # Reserve room for footer when there may be omitted files.
    footer_reserve = 36

    for idx, (prio, rel) in enumerate(ranked):
        if idx >= eff_max_files:
            truncated = True
            break
        display_path = f"{subdir_clean}/{rel}" if subdir_clean else rel
        entry = _format_file_entry(scan_root / rel, display_path, prio[0])
        sep_len = 1 if lines_out else 0
        remaining_after = total_files - (shown_files + 1)
        reserve = footer_reserve if remaining_after > 0 else 0

        if used_chars + sep_len + len(entry) + reserve > eff_max_chars:
            if shown_files == 0:
                lines_out.append(entry[:eff_max_chars])
                used_chars = len(lines_out[0])
                shown_files = 1
            truncated = True
            break

        lines_out.append(entry)
        used_chars += sep_len + len(entry)
        shown_files += 1

    if shown_files < total_files:
        truncated = True
        footer = f"... (+{total_files - shown_files} more files)"
        sep = "\n" if lines_out else ""
        if used_chars + len(sep) + len(footer) <= eff_max_chars:
            lines_out.append(footer)

    map_text = "\n".join(lines_out)
    if len(map_text) > eff_max_chars:
        map_text = map_text[:eff_max_chars]

    return {
        "ok": True,
        "subdir": subdir_clean,
        "total_files": total_files,
        "shown_files": shown_files,
        "truncated": truncated,
        "map": map_text,
    }
