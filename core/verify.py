"""Auto-detected stack verification runner with anti-bloat compact summaries & FTS5 spill."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

from core.execution import _subproc_platform_kwargs, cap_payload_text
from core.jobs import _kill_proc_group

_VERIFY_KINDS = ("test", "typecheck", "lint", "build")
_ANSI_RE = re.compile(
    r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-9;?]*[ -/]*[@-~]|[()#][A-Za-z0-9]|[@-Z\\-_])"
)
_SHELL_META_RE = re.compile(r"[;&|<>`$()\n\r]")
_MAKE_TARGET_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(?!=)")


def _strip_ansi(text: str) -> str:
    if not text:
        return ""
    return _ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def _quote_arg(s: str) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline([s])
    return shlex.quote(s)


def _stringify_cmd(cmd: Any) -> str:
    if isinstance(cmd, str):
        return cmd.strip()
    if isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
        if os.name == "nt":
            return subprocess.list2cmdline(cmd)
        return shlex.join(cmd)
    return ""


def _read_fast_host_verify(proj_dir: Path) -> dict[str, str]:
    cfg_path = proj_dir / ".fast-host.json"
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    raw_verify = data.get("verify")
    if not isinstance(raw_verify, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw_verify.items():
        if not isinstance(k, str):
            continue
        k_norm = k.strip().lower()
        cmd_s = _stringify_cmd(v)
        if k_norm and cmd_s:
            out[k_norm] = cmd_s
    return out


def _detect_python(proj_dir: Path) -> tuple[str, dict[str, str]]:
    pyproject = proj_dir / "pyproject.toml"
    has_py = (
        pyproject.is_file()
        or (proj_dir / "setup.py").is_file()
        or (proj_dir / "setup.cfg").is_file()
        or (proj_dir / "requirements.txt").is_file()
        or ((proj_dir / "tests").is_dir() and any((proj_dir / "tests").glob("test_*.py")))
    )
    if not has_py:
        return "", {}

    py_data: dict[str, Any] = {}
    if pyproject.is_file():
        try:
            py_data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            py_data = {}

    uv_bin = shutil.which("uv")
    use_uv = bool(uv_bin) and ((proj_dir / "uv.lock").is_file() or pyproject.is_file())

    venv_py = proj_dir / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if use_uv:
        py_runner = "uv run python"
        tool_prefix = "uv run "
        stack = "python-uv"
    elif venv_py.is_file():
        py_runner = _quote_arg(str(venv_py))
        tool_prefix = ""
        stack = "python"
    else:
        py_runner = _quote_arg(sys.executable) if sys.executable else "python3"
        tool_prefix = ""
        stack = "python"

    # Determine pytest vs unittest cleanly
    tool_cfg = py_data.get("tool") if isinstance(py_data.get("tool"), dict) else {}
    all_deps_blob = json.dumps(
        [
            py_data.get("project", {}).get("dependencies", []) if isinstance(py_data.get("project"), dict) else [],
            py_data.get("project", {}).get("optional-dependencies", {}) if isinstance(py_data.get("project"), dict) else {},
            py_data.get("dependency-groups", {}),
            tool_cfg.get("poetry", {}).get("dependencies", {}) if isinstance(tool_cfg.get("poetry"), dict) else {},
            tool_cfg.get("poetry", {}).get("group", {}) if isinstance(tool_cfg.get("poetry"), dict) else {},
        ],
        default=str,
    ).lower()

    uses_pytest = (
        "pytest" in tool_cfg
        or (proj_dir / "pytest.ini").is_file()
        or (proj_dir / "conftest.py").is_file()
        or (proj_dir / "tests" / "conftest.py").is_file()
        or '"pytest' in all_deps_blob
        or "'pytest" in all_deps_blob
    )
    if not uses_pytest and (proj_dir / "tests").is_dir():
        for tf in sorted((proj_dir / "tests").glob("test_*.py"))[:5]:
            try:
                head = tf.read_text(encoding="utf-8", errors="replace")[:2048]
                if re.search(r"^\s*(?:import|from)\s+pytest\b", head, re.MULTILINE):
                    uses_pytest = True
                    break
            except OSError:
                pass

    cmds: dict[str, str] = {}
    has_tests_dir = (proj_dir / "tests").is_dir()
    if uses_pytest:
        if use_uv:
            cmds["test"] = "uv run pytest -q"
        elif (proj_dir / ".venv" / ("Scripts/pytest.exe" if os.name == "nt" else "bin/pytest")).is_file():
            cmds["test"] = f"{py_runner} -m pytest -q"
        elif shutil.which("pytest"):
            cmds["test"] = "pytest -q"
        else:
            cmds["test"] = f"{py_runner} -m pytest -q"
    elif has_tests_dir:
        cmds["test"] = f"{py_runner} -m unittest discover -s tests -q"
    elif any(proj_dir.glob("test_*.py")):
        cmds["test"] = f"{py_runner} -m unittest discover -q"

    ruff_configured = (
        "ruff" in tool_cfg
        or (proj_dir / "ruff.toml").is_file()
        or (proj_dir / ".ruff.toml").is_file()
        or '"ruff' in all_deps_blob
    )
    if ruff_configured and (use_uv or shutil.which("ruff")):
        cmds["lint"] = f"{tool_prefix}ruff check ." if use_uv else "ruff check ."

    if ("mypy" in tool_cfg or (proj_dir / "mypy.ini").is_file()) and (use_uv or shutil.which("mypy")):
        cmds["typecheck"] = f"{tool_prefix}mypy ." if use_uv else "mypy ."
    elif ("pyright" in tool_cfg or (proj_dir / "pyrightconfig.json").is_file()) and (use_uv or shutil.which("pyright")):
        cmds["typecheck"] = f"{tool_prefix}pyright" if use_uv else "pyright"

    return stack, cmds


def _detect_node(proj_dir: Path) -> tuple[str, dict[str, str]]:
    pkg_path = proj_dir / "package.json"
    if not pkg_path.is_file():
        return "", {}
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        pkg = {}
    if not isinstance(pkg, dict):
        pkg = {}

    pm = "npm"
    if (proj_dir / "pnpm-lock.yaml").is_file():
        pm = "pnpm"
    elif (proj_dir / "yarn.lock").is_file():
        pm = "yarn"
    elif (proj_dir / "bun.lockb").is_file() or (proj_dir / "bun.lock").is_file():
        pm = "bun"
    else:
        pm_field = str(pkg.get("packageManager") or "").lower()
        for cand in ("pnpm", "yarn", "bun", "npm"):
            if pm_field.startswith(cand):
                pm = cand
                break

    if pm != "npm" and not shutil.which(pm) and shutil.which("npm"):
        pm = "npm"

    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}

    def _run_script(name: str) -> str:
        if name == "test" and pm in ("npm", "pnpm", "yarn", "bun"):
            return f"{pm} test"
        return f"{pm} run {name}"

    cmds: dict[str, str] = {}
    test_script = str(scripts.get("test") or "").strip()
    if test_script and "no test specified" not in test_script.lower():
        cmds["test"] = _run_script("test")

    for lint_k in ("lint", "check"):
        if str(scripts.get(lint_k) or "").strip():
            cmds["lint"] = _run_script(lint_k)
            break

    for tc_k in ("typecheck", "type-check", "tsc"):
        if str(scripts.get(tc_k) or "").strip():
            cmds["typecheck"] = _run_script(tc_k)
            break
    else:
        if (proj_dir / "tsconfig.json").is_file():
            if pm == "pnpm":
                cmds["typecheck"] = "pnpm exec tsc --noEmit"
            elif pm == "bun":
                cmds["typecheck"] = "bunx tsc --noEmit"
            elif pm == "yarn":
                cmds["typecheck"] = "yarn tsc --noEmit"
            else:
                cmds["typecheck"] = "npx tsc --noEmit"

    if str(scripts.get("build") or "").strip():
        cmds["build"] = _run_script("build")

    return f"node-{pm}", cmds


def _detect_rust(proj_dir: Path) -> tuple[str, dict[str, str]]:
    if not (proj_dir / "Cargo.toml").is_file():
        return "", {}
    return "rust", {
        "test": "cargo test",
        "lint": "cargo clippy",
        "typecheck": "cargo check",
        "build": "cargo build",
    }


def _detect_go(proj_dir: Path) -> tuple[str, dict[str, str]]:
    if not (proj_dir / "go.mod").is_file():
        return "", {}
    return "go", {
        "test": "go test ./...",
        "lint": "go vet ./...",
        "build": "go build ./...",
    }


def _detect_swift(proj_dir: Path) -> tuple[str, dict[str, str]]:
    if not (proj_dir / "Package.swift").is_file():
        return "", {}
    return "swift", {
        "test": "swift test",
        "build": "swift build",
    }


def _detect_makefile(proj_dir: Path) -> tuple[str, dict[str, str]]:
    mk = next((proj_dir / n for n in ("Makefile", "makefile", "GNUmakefile") if (proj_dir / n).is_file()), None)
    if mk is None:
        return "", {}
    targets: set[str] = set()
    try:
        for ln in mk.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith((" ", "\t", "#", ".")):
                continue
            m = _MAKE_TARGET_RE.match(ln)
            if m:
                targets.add(m.group(1))
    except OSError:
        return "", {}

    cmds: dict[str, str] = {}
    if "test" in targets:
        cmds["test"] = "make test"
    elif "check" in targets:
        cmds["test"] = "make check"
    if "lint" in targets:
        cmds["lint"] = "make lint"
    elif "check" in targets and "test" in targets:
        cmds["lint"] = "make check"
    if "typecheck" in targets:
        cmds["typecheck"] = "make typecheck"
    if "build" in targets:
        cmds["build"] = "make build"
    return ("make", cmds) if cmds else ("", {})


def detect_verify_commands(proj_dir: Path) -> dict[str, Any]:
    """Detect verification commands (.fast-host.json first, then stack auto-detection)."""
    root = Path(proj_dir).expanduser().resolve()
    if not root.is_dir():
        return {"ok": False, "code": "not_found", "error": f"Project directory not found: {root}"}

    commands: dict[str, str] = {}
    stack = ""
    source = ""

    # 1. Explicit project config (.fast-host.json) always takes precedence
    custom_cfg = _read_fast_host_verify(root)
    if custom_cfg:
        commands.update(custom_cfg)
        source = ".fast-host.json"

    # 2. Stack auto-detection fills any missing slots
    detectors = (
        ("pyproject.toml", _detect_python),
        ("package.json", _detect_node),
        ("Cargo.toml", _detect_rust),
        ("go.mod", _detect_go),
        ("Package.swift", _detect_swift),
        ("Makefile", _detect_makefile),
    )
    for src_label, fn in detectors:
        st, detected = fn(root)
        if st and not stack:
            stack = st
        if detected:
            if not source:
                source = src_label
            for k, v in detected.items():
                commands.setdefault(k, v)

    default_kind = ""
    for k in _VERIFY_KINDS:
        if k in commands:
            default_kind = k
            break
    if not default_kind and commands:
        default_kind = next(iter(commands))

    return {
        "ok": True,
        "project_dir": str(root),
        "stack": stack or ("custom" if custom_cfg else ""),
        "source": source,
        "commands": commands,
        "default_kind": default_kind,
    }


def _summarize_verify_output(output: str, exit_code: int, kind: str) -> str:
    clean = _strip_ansi(output).strip()
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]

    # Python unittest
    m_ut = re.search(r"Ran (\d+) tests? in ([\d.]+s)", clean)
    if m_ut:
        status_m = re.findall(r"^(OK(?:\s*\([^)]*\))?|FAILED(?:\s*\([^)]*\))?)$", clean, re.MULTILINE)
        status = status_m[-1] if status_m else ("OK" if exit_code == 0 else f"exit={exit_code}")
        noun = "test" if m_ut.group(1) == "1" else "tests"
        return f"Ran {m_ut.group(1)} {noun} in {m_ut.group(2)} | {status}"

    # Python pytest
    for ln in reversed(lines[-15:]):
        if re.search(r"\b\d+\s+(?:passed|failed|error|errors|skipped|xfailed)\b", ln):
            cleaned_ln = ln.strip("= ").strip()
            if len(cleaned_ln) <= 140:
                return cleaned_ln

    # Rust cargo test (aggregate across test binaries)
    cargo_res = re.findall(
        r"test result:\s*(\w+)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;\s*(\d+)\s+ignored",
        clean,
    )
    if cargo_res:
        tot_p = sum(int(x[1]) for x in cargo_res)
        tot_f = sum(int(x[2]) for x in cargo_res)
        tot_i = sum(int(x[3]) for x in cargo_res)
        tag = "OK" if exit_code == 0 and tot_f == 0 else "FAILED"
        extra = f", {tot_i} ignored" if tot_i else ""
        return f"cargo test: {tot_p} passed, {tot_f} failed{extra} | {tag}"

    # Go test
    go_ok = re.findall(r"^ok\s+\S+", clean, re.MULTILINE)
    go_fail = re.findall(r"^FAIL\s+(\S+)", clean, re.MULTILINE)
    if go_ok or go_fail:
        if go_fail:
            return f"go test: {len(go_fail)} failed ({go_fail[0]}), {len(go_ok)} ok"
        return f"go test: {len(go_ok)} package(s) ok"

    # Swift test
    m_sw = re.search(r"Executed (\d+) tests?, with (\d+) failures?.*", clean)
    if m_sw:
        return m_sw.group(0).strip()[:140]

    # Ruff / linter explicit pass/fail
    for ln in reversed(lines[-10:]):
        if "All checks passed" in ln or re.match(r"^Found \d+ errors?", ln):
            return ln[:140]

    # Node / Vitest / Jest / Mocha / Build
    for ln in reversed(lines[-15:]):
        if re.search(r"^(?:Tests:|Test Files|Suites:)\s+", ln) or re.search(
            r"\b\d+\s+(?:passing|failing)\b|built in [\d.]+m?s|Build complete!", ln
        ):
            return ln[:140]

    if lines:
        tail_line = lines[-1]
        if len(tail_line) > 140:
            tail_line = tail_line[:139] + "…"
        prefix = "PASS" if exit_code == 0 else f"FAIL (exit={exit_code})"
        return f"{prefix} | {tail_line}"

    return f"PASS ({kind})" if exit_code == 0 else f"FAIL ({kind}, exit={exit_code})"


def _build_verify_argv(cmd_str: str) -> list[str]:
    stripped = cmd_str.strip()
    if not _SHELL_META_RE.search(stripped):
        try:
            parts = shlex.split(stripped, posix=(os.name != "nt"))
            if os.name == "nt":
                parts = [
                    p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ('"', "'") else p
                    for p in parts
                ]
            if parts:
                resolved = shutil.which(parts[0])
                if resolved:
                    return [resolved, *parts[1:]]
                if Path(parts[0]).is_file():
                    return parts
        except ValueError:
            pass
    if os.name == "nt":
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return [comspec, "/d", "/s", "/c", stripped]
    sh_bin = "/bin/zsh" if Path("/bin/zsh").is_file() else "/bin/sh"
    return [sh_bin, "-c", stripped]


def _bound_failure_tail(clean_out: str, max_chars: int, out_id: str = "") -> str:
    if len(clean_out) <= max_chars:
        return clean_out
    header = ""
    if out_id:
        header = (
            f"... [truncated {len(clean_out)} chars; full output spilled (out_id={out_id}); "
            f"search with fs(action='output_search', target='{out_id}', pattern='<query>')] ...\n"
        )
    else:
        header = f"... [truncated {len(clean_out)} chars; showing failure tail] ...\n"

    if len(header) >= max_chars:
        return clean_out[-max_chars:]
    avail = max_chars - len(header)
    tail = clean_out[-avail:]
    # Trim leading partial line if a clean newline exists near the start
    nl = tail.find("\n")
    if 0 <= nl < min(120, avail // 4):
        tail = tail[nl + 1 :]
    return header + tail


def run_verify(
    proj_dir: Path,
    kind: str = "auto",
    custom_cmd: str = "",
    max_chars: int = 4000,
    timeout_sec: int = 90,
) -> dict[str, Any]:
    """Run project verification and return an anti-bloat pass summary or failure tail + spill."""
    root = Path(proj_dir).expanduser().resolve()
    if not root.is_dir():
        return {"ok": False, "code": "not_found", "error": f"Project directory not found: {root}"}

    eff_max_chars = max(256, int(max_chars))
    eff_timeout = max(1, min(int(timeout_sec), 600))
    kind_norm = (kind or "auto").strip().lower()
    custom_clean = (custom_cmd or "").strip()

    if custom_clean:
        eff_kind = "custom" if kind_norm == "auto" else kind_norm
        cmd_str = custom_clean
    else:
        detected = detect_verify_commands(root)
        if not detected.get("ok"):
            return detected
        commands: dict[str, str] = detected.get("commands") or {}
        eff_kind = detected.get("default_kind", "") if kind_norm == "auto" else kind_norm
        cmd_str = commands.get(eff_kind, "")
        if not cmd_str:
            avail = list(commands.keys())
            return {
                "ok": False,
                "code": "verify_command_not_found",
                "kind": kind_norm,
                "available": avail,
                "detected": commands,
                "error": (
                    f"No '{kind_norm}' verification command detected for '{root.name}'. "
                    f"Available: {', '.join(avail) or 'none'}. "
                    "Add a 'verify' section to .fast-host.json or pass custom_cmd."
                ),
            }

    argv = _build_verify_argv(cmd_str)
    kw = _subproc_platform_kwargs()
    env = dict(kw.get("env") or os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["NO_COLOR"] = "1"
    env["FORCE_COLOR"] = "0"
    env.setdefault("CI", "true")
    kw["env"] = env

    t0 = time.perf_counter()
    timed_out = False
    raw_out = ""
    rc = -1

    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **kw,
        )
        try:
            out_bytes, _ = proc.communicate(timeout=eff_timeout)
            rc = int(proc.returncode if proc.returncode is not None else -1)
            raw_out = (out_bytes or b"").decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            _kill_proc_group(proc)
            partial = exc.output
            try:
                rem, _ = proc.communicate(timeout=2)
            except Exception:
                rem = b""
            buf = b""
            if isinstance(partial, bytes):
                buf += partial
            elif isinstance(partial, str):
                buf += partial.encode("utf-8", errors="replace")
            if isinstance(rem, bytes):
                buf += rem
            raw_out = buf.decode("utf-8", errors="replace")
    except Exception as e:
        return {
            "ok": False,
            "code": "verify_exec_error",
            "kind": eff_kind,
            "command": cmd_str,
            "exit_code": -1,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "error": f"{type(e).__name__}: {e}",
        }

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    clean_out = _strip_ansi(raw_out).strip()

    if not timed_out and rc == 0:
        return {
            "ok": True,
            "kind": eff_kind,
            "command": cmd_str,
            "exit_code": 0,
            "ms": elapsed_ms,
            "summary": _summarize_verify_output(clean_out, 0, eff_kind),
        }

    # Failure or timeout path: bounded failure tail + FTS5 spill via cap_payload_text
    _, spill_meta = cap_payload_text(
        clean_out,
        label=f"verify_{eff_kind}",
        proj_dir=root,
        limit=eff_max_chars,
    )
    out_id = spill_meta["out_id"] if spill_meta else ""
    summary = (
        f"TIMEOUT after {eff_timeout}s ({eff_kind})"
        if timed_out
        else _summarize_verify_output(clean_out, rc, eff_kind)
    )
    res: dict[str, Any] = {
        "ok": False,
        "kind": eff_kind,
        "command": cmd_str,
        "exit_code": -1 if timed_out else rc,
        "ms": elapsed_ms,
        "summary": summary,
        "tail": _bound_failure_tail(clean_out, eff_max_chars, out_id=out_id),
    }
    if timed_out:
        res["code"] = "verify_timeout"
        res["timeout"] = True
    if spill_meta:
        res["truncated"] = True
        res["out_id"] = spill_meta["out_id"]
        res["spill_path"] = spill_meta["path"]
        res["total_chars"] = spill_meta["total_chars"]
    return res
