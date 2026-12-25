"""Idempotent windowless launcher for Fast Host MCP (8788) & Dashboard/Gateway (8789) on Windows."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
if not PYW.exists():
    PYW = ROOT / ".venv" / "Scripts" / "python.exe"


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> None:
    restart = "--restart" in sys.argv
    enable_cloud = "--enable-cloud-mcp" in sys.argv
    enable_rpc_bridge = "--no-rpc-bridge" not in sys.argv
    flags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
    )
    if restart:
        ps = (
            "Get-CimInstance Win32_Process | Where-Object { "
            r"$_.Name -match '^pythonw?\.exe$' -and ($_.CommandLine -match 'fast-host-mcp.*(server|cloud_gateway|win_grpc_bridge)\.py') "
            "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=8,
            check=False,
        )
        time.sleep(0.6)

    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["FAST_HOST_ENABLE_CLOUD_MCP"] = "1" if enable_cloud else "0"
    gw_flag = "--enable-cloud-mcp" if enable_cloud else "--local-only"

    (Path.home() / "Workspaces" / "fhm_ipc").mkdir(parents=True, exist_ok=True)
    if not _port_open(8788):
        subprocess.Popen(
            [str(PYW), str(ROOT / "server.py"), "--http", "--host", "127.0.0.1", "--port", "8788"],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=flags,
        )
    if not _port_open(8789):
        subprocess.Popen(
            [str(PYW), str(ROOT / "cloud_gateway.py"), gw_flag, "--host", "127.0.0.1", "--port", "8789"],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=flags,
        )
    if enable_rpc_bridge and not _port_open(8899):
        subprocess.Popen(
            [str(PYW), str(ROOT / "gateway" / "win_grpc_bridge.py"), "--host", "127.0.0.1", "--port", "8899"],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=flags,
        )


if __name__ == "__main__":
    main()
