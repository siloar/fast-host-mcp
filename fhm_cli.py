#!/usr/bin/env python3
"""fhm — Pure-local Fast Host MCP CLI bridge (loopback :8788 with sandbox-safe in-process fallback)."""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

_REPO_ENV = os.environ.get("FAST_HOST_REPO", "").strip()
REPO = Path(_REPO_ENV).expanduser().resolve() if _REPO_ENV else Path(__file__).resolve().parent
LOCAL_MCP_ENDPOINT = os.environ.get("FAST_HOST_MCP_URL", "http://127.0.0.1:8788/mcp")


def _call_8788(tool: str, args: dict) -> dict | None:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        LOCAL_MCP_ENDPOINT,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Host": "127.0.0.1:8788",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=65) as resp:
            raw = resp.read().decode("utf-8", "replace")
        rpc = (
            json.loads(raw)
            if raw.startswith("{")
            else json.loads([ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")][0])
        )
        return rpc.get("result", rpc)
    except Exception:
        return None


def _call_inproc(tool: str, args: dict) -> dict:
    import site

    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    win_sp = REPO / ".venv" / "Lib" / "site-packages"
    if win_sp.is_dir():
        site.addsitedir(str(win_sp))
    from tools.batch import batch
    from tools.browser import ego
    from tools.desktop import cua, gui, sys_info
    from tools.filesystem import fs
    from tools.python_repl import py
    from tools.shell import bg, pty_term, sh

    dispatch = {
        "sh": sh,
        "py": py,
        "fs": fs,
        "batch": batch,
        "bg": bg,
        "pty_term": pty_term,
        "sys_info": sys_info,
        "gui": gui,
        "cua": cua,
        "ego": ego,
    }
    fn = dispatch.get(tool)
    if not fn:
        return {"ok": False, "error": f"Unknown tool: {tool}"}
    res = fn(**args)
    return res if isinstance(res, dict) else {"ok": True, "result": str(res)}


def _parse_kv_tokens(tokens: list[str]) -> dict:
    args: dict = {}
    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
            if v in ("true", "True"):
                args[k] = True
            elif v in ("false", "False"):
                args[k] = False
            elif v.isdigit():
                args[k] = int(v)
            else:
                args[k] = v
    return args


def main() -> int:
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "Usage:\n"
            "  fhm <tool> '<json_args>'\n"
            "  fhm <tool> @<json_file_path>\n"
            "  fhm <tool> -                  (reads UTF-8 JSON from stdin)\n"
            "  fhm <tool> key=value ...\n"
            "  fhm sys_info [ports|procs|hw|telemetry]\n"
            "  fhm sh <project> <command>\n"
            "  fhm py <project> <code>\n"
            "  fhm fs <project> <action> [path]\n"
            "  fhm ego <project> <action> [url_or_script]\n"
            "  fhm gui <action> [value] [extra]\n"
            "  fhm cua <action> [tool] [params_json]"
        )
        return 0

    tool = argv[0]
    if len(argv) == 1:
        args = {}
    elif len(argv) == 2 and argv[1] == "-":
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        args = json.loads(sys.stdin.read())
    elif len(argv) == 2 and argv[1].startswith("@"):
        args = json.loads(Path(argv[1][1:]).read_text(encoding="utf-8-sig"))
    elif len(argv) == 2 and argv[1].lstrip().startswith("{"):
        args = json.loads(argv[1])
    elif any("=" in tok for tok in argv[1:]) and tool not in ("sh", "py"):
        args = _parse_kv_tokens(argv[1:])
    elif tool == "sys_info":
        args = {"action": argv[1]}
    elif tool == "sh" and len(argv) >= 3:
        args = {"project": argv[1], "command": " ".join(argv[2:])}
    elif tool == "py" and len(argv) >= 3:
        args = {"project": argv[1], "code": " ".join(argv[2:])}
    elif tool == "fs" and len(argv) >= 3:
        args = {"project": argv[1], "action": argv[2]}
        if len(argv) >= 4:
            args["path"] = argv[3]
    elif tool == "ego" and len(argv) >= 3:
        args = {"project": argv[1], "action": argv[2]}
        if len(argv) >= 4:
            if argv[2] == "nodejs":
                args["script"] = " ".join(argv[3:])
            elif argv[2] == "screenshot":
                args["output_path"] = argv[3]
            else:
                args["url"] = argv[3]
    elif tool == "gui" and len(argv) >= 2:
        args = {"action": argv[1]}
        if len(argv) >= 3:
            args["value"] = argv[2]
        if len(argv) >= 4:
            args["extra"] = argv[3]
    elif tool == "cua" and len(argv) >= 2:
        args = {"action": argv[1]}
        if len(argv) >= 3:
            args["tool"] = argv[2]
        if len(argv) >= 4:
            args["params_json"] = argv[3]
    else:
        args = _parse_kv_tokens(argv[1:])

    res = _call_8788(tool, args)
    if res is None:
        res = _call_inproc(tool, args)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
