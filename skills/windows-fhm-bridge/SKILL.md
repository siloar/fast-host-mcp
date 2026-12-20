---
name: windows-fhm-bridge
description: Use on Windows 10/11 when running inside Windows Gemini.exe (which cannot mount local MCP servers). Routes all host desktop control (cua/gui WinRT OCR), background browser automation (ego), WSL2/PowerShell shell execution (sh), persistent Python REPL (py), project files (fs), and GPU hardware telemetry (sys_info) through .\fhm.cmd inside the Connected Folder (~/Workspaces) to the local 127.0.0.1:8788 fast-host-mcp server.
---
# Windows Fast Host Bridge (`fhm.cmd` — No Local MCP Mounting Needed)

Windows `Gemini.exe` cannot mount local MCP servers (`http://127.0.0.1:8788/mcp` or `stdio`). Instead, the host runs `fast-host-mcp` in the user's desktop session (`127.0.0.1:8788`) and exposes a pure-local CLI bridge `fhm.cmd` + `fhm.py` directly inside the Connected Folder (`C:\Users\<user>\Workspaces`).

## Core Rules

1. **Always call `.\fhm.cmd` inside `Workspaces`** instead of looking for a mounted local MCP tool or running raw restricted commands:
   - `.\fhm.cmd` forwards JSON-RPC requests to `http://127.0.0.1:8788/mcp` (Session 1, full access to background browser, desktop windows, WinRT OCR, WSL2, PowerShell, and NVIDIA GPU), and falls back in-process if loopback is unreachable.
2. **Prefer JSON via stdin (`-`) or a temp JSON file (`@args.json`)** for complex arguments, multi-line code, or Chinese text so `cmd.exe` quoting never breaks:
   ```powershell
   '{"project":"demo","command":"pwsh: Get-Date"}' | .\fhm.cmd sh -
   ```
3. **Never touch Chrome/Edge foreground windows for web tasks** — always use `.\fhm.cmd ego ...` so browsing stays in the isolated background `ego-browser.exe` Space without stealing focus.
4. **Never interact with the `Gemini.exe` window itself** via `cua` or `gui`.

## Quick Command Reference

| Capability | Example via `.\fhm.cmd` |
| :--- | :--- |
| **Background Browser (`ego`)** | `.\fhm.cmd ego demo open_read https://news.ycombinator.com` |
| **Browser Screenshot (`ego`)** | `.\fhm.cmd ego demo screenshot /tmp/page.png` |
| **Background Desktop (`cua`)** | `.\fhm.cmd cua call list_windows "{}"` |
| **Occluded Window OCR (`gui`)** | `.\fhm.cmd gui ocr_window WeChat` (or Chinese window title via stdin JSON) |
| **Screen OCR / Clipboard (`gui`)** | `.\fhm.cmd gui ocr_screen` / `.\fhm.cmd gui clipboard_get` / `.\fhm.cmd gui finder_selection` |
| **WSL2 Shell (`sh` default)** | `.\fhm.cmd sh demo "uname -a && ls -la"` |
| **PowerShell (`sh` prefix)** | `.\fhm.cmd sh demo "pwsh: Get-Process | Select-Object -First 10 Name,CPU"` |
| **Persistent Python (`py`)** | `.\fhm.cmd py demo "print(host.sys_info('hw'))"` |
| **Project Files (`fs`)** | `.\fhm.cmd fs demo list` / `.\fhm.cmd fs demo import_clipboard assets` |
| **GPU & System Telemetry (`sys_info`)** | `.\fhm.cmd sys_info hw` / `.\fhm.cmd sys_info ports` |
| **Multi-step Batch (`batch`)** | Pipe `{"calls":[...]}` into `.\fhm.cmd batch -` |
