#!/usr/bin/env python3
"""fhm — 100% OFFLINE local file-mailbox bridge for Windows Gemini.exe.

Uses ONLY local file I/O inside Workspaces\\fhm_ipc (NO sockets, NO ports, NO network).
ALWAYS invoke with requires_network_access=false so zero approval popups are triggered.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def resolve_ipc_dir() -> Path:
    env_dir = os.environ.get("FAST_HOST_IPC_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    here = Path(__file__).resolve().parent / "fhm_ipc"
    if here.is_dir() or (Path(__file__).resolve().parent.name.lower() == "workspaces"):
        return here
    ws = Path.home() / "Workspaces" / "fhm_ipc"
    if ws.parent.is_dir():
        return ws
    return here


def _safe_unlink(path: Path) -> None:
    for _ in range(4):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.02)
        except OSError:
            return


def _read_text_retry(path: Path) -> str:
    last_err: Exception | None = None
    for _ in range(5):
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.02)
    if last_err is not None:
        raise last_err
    return ""


def call_ipc(
    tool: str,
    args: dict,
    *,
    ipc_dir: Path | None = None,
    ack_timeout: float = 3.5,
    exec_timeout: float | None = None,
) -> dict | None:
    """Send a tool call through local file-mailbox IPC. Returns None if server did not claim it."""
    mailbox = (ipc_dir or resolve_ipc_dir()).resolve()
    mailbox.mkdir(parents=True, exist_ok=True)

    req_id = f"{int(time.time() * 1000)}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    tmp_path = mailbox / f"req_{req_id}.tmp"
    req_path = mailbox / f"req_{req_id}.json"
    res_path = mailbox / f"res_{req_id}.json"
    done_path = mailbox / f"done_{req_id}.flag"

    # Pre-create response and done files from client side so sandbox ownership/readability is guaranteed.
    res_path.write_bytes(b"")
    done_path.write_bytes(b"")

    payload = json.dumps(
        {"id": req_id, "tool": tool, "args": args, "ts": time.time()},
        ensure_ascii=False,
    ).encode("utf-8")
    tmp_path.write_bytes(payload)
    os.replace(tmp_path, req_path)

    if exec_timeout is None:
        raw_t = args.get("timeout_sec") or args.get("timeout") or 0
        try:
            extra_t = float(raw_t)
        except (TypeError, ValueError):
            extra_t = 0.0
        exec_timeout = max(120.0, extra_t + 30.0)

    t0 = time.monotonic()
    claimed = False
    try:
        while True:
            try:
                if done_path.is_file() and done_path.stat().st_size > 0:
                    raw_res = _read_text_retry(res_path).strip()
                    if raw_res:
                        return json.loads(raw_res)
                    return {"ok": False, "code": "empty_ipc_response", "error": "Host IPC returned empty response."}
            except OSError:
                pass

            elapsed = time.monotonic() - t0
            if not claimed:
                if not req_path.exists():
                    claimed = True
                elif elapsed >= ack_timeout:
                    return None
            if elapsed >= exec_timeout:
                return {
                    "ok": False,
                    "code": "ipc_timeout",
                    "error": f"Host file-IPC timed out after {int(exec_timeout)}s waiting for tool '{tool}'.",
                }
            time.sleep(0.015 if elapsed < 2.0 else 0.035)
    finally:
        _safe_unlink(tmp_path)
        _safe_unlink(req_path)
        _safe_unlink(res_path)
        _safe_unlink(done_path)


def parse_kv_tokens(tokens: list[str]) -> dict:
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


def _strip_cmd_quotes(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'" and s[1:-1].lstrip().startswith("{"):
        return s[1:-1]
    return s


def parse_cli_args(argv: list[str]) -> tuple[str, dict]:
    tool = argv[0]
    if len(argv) == 1:
        args: dict = {}
    elif len(argv) == 2 and argv[1] == "-":
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        args = json.loads(sys.stdin.read())
    elif len(argv) == 2 and argv[1].startswith("@"):
        args = json.loads(Path(argv[1][1:]).read_text(encoding="utf-8-sig"))
    elif len(argv) == 2 and _strip_cmd_quotes(argv[1]).lstrip().startswith("{"):
        args = json.loads(_strip_cmd_quotes(argv[1]))
    elif any("=" in tok for tok in argv[1:]) and tool not in ("sh", "py"):
        args = parse_kv_tokens(argv[1:])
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
            args["params_json"] = _strip_cmd_quotes(argv[3])
    elif tool == "bg" and len(argv) >= 2:
        args = {"action": argv[1]}
        if len(argv) >= 3:
            args["name"] = argv[2]
    else:
        args = parse_kv_tokens(argv[1:])
    return tool, args


def _print_help() -> None:
    print(
        "fhm — 100% OFFLINE local file-mailbox bridge (Workspaces\\fhm_ipc; NO network needed).\n"
        "Always run with requires_network_access=false.\n\n"
        "Usage:\n"
        "  fhm --status\n"
        "  fhm <tool> '<json_args>'\n"
        "  fhm <tool> @<json_file_path>\n"
        "  fhm <tool> -                  (reads UTF-8 JSON from stdin)\n"
        "  fhm <tool> key=value ...\n"
        "  fhm sys_info [ports|procs|hw|telemetry]\n"
        "  fhm sh <project> <command>    (default WSL2; prefix 'pwsh: ' for PowerShell)\n"
        "  fhm py <project> <code>       (host Python REPL with `host` SDK)\n"
        "  fhm fs <project> <action> [path]\n"
        "  fhm ego <project> <action> [url_or_script]\n"
        "  fhm gui <action> [value] [extra]  (apps|open|ocr_window|ocr_screen|capture_screen|clipboard_get|clipboard_set|finder_selection|notify)\n"
        "  fhm cua <action> [tool] [params_json]  (e.g. cua call list_windows '{}')\n"
        "  fhm batch -                   (pipe {\"calls\":[...]} to run multiple steps in 1 call)"
    )


def main() -> int:
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        _print_help()
        return 0
    if argv[0] == "--status":
        st_file = resolve_ipc_dir() / "ipc_status.json"
        if st_file.is_file():
            print(st_file.read_text(encoding="utf-8", errors="replace").strip())
            return 0
        print(json.dumps({"ok": False, "error": f"IPC status file not found at {st_file}"}, ensure_ascii=False))
        return 1

    tool, args = parse_cli_args(argv)
    res = call_ipc(tool, args)
    if res is None:
        mailbox = resolve_ipc_dir()
        res = {
            "ok": False,
            "code": "ipc_server_offline",
            "error": (
                f"Fast Host local file-IPC server did not claim request in {mailbox}. "
                "Ensure FastHostMCP-Server is running on the host (Start-ScheduledTask FastHostMCP-Server "
                "or pythonw start_fast_host_win.pyw)."
            ),
        }
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
