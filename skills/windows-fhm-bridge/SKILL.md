---
name: windows-fhm-bridge
description: Use on Windows 10/11 when running inside Windows Gemini.exe (which cannot mount local MCP servers). Routes all host desktop control (cua/gui WinRT OCR), background browser automation (ego), WSL2/PowerShell shell execution (sh), persistent Python REPL (py), project files (fs), and GPU hardware telemetry (sys_info) through .\fhm.cmd inside the Connected Folder (~/Workspaces) via 100% OFFLINE local file-mailbox IPC (Workspaces\fhm_ipc) with ZERO network access and ZERO approval popups.
---
# Windows Fast Host Bridge (`fhm.cmd` — 100% Offline Local File-IPC, Zero Approvals)

Windows `Gemini.exe` cannot mount local MCP servers, and any `run_command` that requests network access forces a per-call approval popup.
Instead, `.\fhm.cmd` (`Workspaces\fhm.py`) communicates with the host Session-1 `FastHostMCP-Server` **exclusively through local files inside `Workspaces\fhm_ipc\`** — **zero sockets, zero HTTP, zero ports, zero network**.

## Critical Rules (MUST FOLLOW)

1. **ALWAYS run `.\fhm.cmd` with `requires_network_access=false` (default offline mode) — NEVER request network access!**
   - `.\fhm.cmd` ONLY reads/writes local JSON files inside `Workspaces\fhm_ipc\`.
   - Even when asking the host daemon to browse the web (`ego`) or run `curl`/`ssh`/`git` (`sh`), the host daemon runs outside the sandbox in Session 1 — **your `run_command` call to `.\fhm.cmd` NEVER needs network access!**
   - Never write custom PowerShell/Python scripts using `Invoke-WebRequest`, `curl`, `urllib`, or `socket` to reach the host daemon; always invoke `.\fhm.cmd`.
2. **Batch multi-step operations into ONE call** using `.\fhm.cmd py` (host Python REPL with `host` SDK) or `.\fhm.cmd batch -` for lowest latency.
3. **Prefer UTF-8 JSON via stdin (`-`) or a temp JSON file (`@args.json`)** for Chinese text, multi-line code, or nested quotes so shell quoting never breaks:
   ```powershell
   '{"project":"demo","command":"pwsh: Get-Date"}' | .\fhm.cmd sh -
   ```
4. **Never touch Chrome/Edge foreground windows for web tasks** — always use `.\fhm.cmd ego ...` so browsing stays in the isolated background `ego-browser.exe` Space without stealing focus.
5. **Never interact with the `Gemini.exe` window itself** via `cua` or `gui`.

## Quick Command Reference (All Run Offline with `requires_network_access=false`)

| Capability | Example via `.\fhm.cmd` |
| :--- | :--- |
| **Bridge Health Check** | `.\fhm.cmd --status` |
| **Background Browser (`ego`)** | `.\fhm.cmd ego demo open_read https://news.ycombinator.com` |
| **Browser Screenshot (`ego`)** | `.\fhm.cmd ego demo screenshot C:\Users\<user>\Workspaces\projects\demo\page.png` |
| **List Desktop Windows (`cua`)** | `.\fhm.cmd cua call list_windows "{}"` |
| **Background Desktop Click (`cua`)** | `'{"action":"call","tool":"click","params_json":"{\"window_id\":123,\"x\":220,\"y\":440}"}' \| .\fhm.cmd cua -` |
| **Open Desktop App (`gui`)** | `.\fhm.cmd gui open 微信` (supports app name, Start Menu shortcut, or full `.exe` path) |
| **List Open GUI Apps (`gui`)** | `.\fhm.cmd gui apps` |
| **Occluded Window OCR (`gui`)** | `'{"action":"ocr_window","value":"微信"}' \| .\fhm.cmd gui -` |
| **Screen OCR / Clipboard (`gui`)** | `.\fhm.cmd gui ocr_screen` / `.\fhm.cmd gui clipboard_get` / `.\fhm.cmd gui finder_selection` |
| **WSL2 Shell (`sh` default)** | `.\fhm.cmd sh demo "uname -a && ls -la"` |
| **PowerShell (`sh` prefix)** | `.\fhm.cmd sh demo "pwsh: Get-Process | Select-Object -First 10 Name,CPU"` |
| **Persistent Python (`py`)** | `.\fhm.cmd py demo "print(host.sys_info('hw'))"` |
| **Project Files (`fs`)** | `.\fhm.cmd fs demo list` / `.\fhm.cmd fs demo import_clipboard assets` |
| **GPU & System Telemetry (`sys_info`)** | `.\fhm.cmd sys_info hw` / `.\fhm.cmd sys_info ports` |
| **Multi-step Batch (`batch`)** | Pipe `{"calls":[{"tool":"gui","args":{"action":"open","value":"微信"}},{"tool":"gui","args":{"action":"apps"}}]}` into `.\fhm.cmd batch -` |

> Valid `gui` actions on Windows: `apps`, `open`, `ocr_window`, `ocr_screen`, `capture_screen`, `clipboard_get`, `clipboard_set`, `finder_selection`, `notify`. (To list windows with coordinates/handles, use `cua call list_windows "{}"`, NOT `gui windows`.)
