---
name: windows-fhm-bridge
description: Use on Windows 10/11 whenever the user asks about local system or hardware/GPU info, files, shell/PowerShell/WSL/Python execution, opening or controlling desktop apps/windows (cua/gui), OCR/screenshots/clipboard, or background web browsing (ego). Routes all host tasks through .\fhm.cmd inside the Connected Folder (~/Workspaces) using local file IPC (Workspaces\fhm_ipc), which requires no network access.
---
# Windows Fast Host Bridge (`fhm.cmd` — Local File IPC)

On Windows `Gemini.exe`, the local Fast Host daemon runs on the host and exposes a local AppContainer-safe CLI bridge `.\fhm.cmd` (`Workspaces\fhm_ipc.ps1`, pure built-in PowerShell with zero Python dependency) directly inside the Connected Folder (`C:\Users\<user>\Workspaces`).

## Core Usage Rules

1. **Use `.\fhm.cmd` directly in local/offline mode (no network access needed)**:
   - `.\fhm.cmd` communicates with the local Fast Host service strictly via local JSON files in `Workspaces\fhm_ipc\` (local file I/O only, no sockets or HTTP requests).
   - Therefore, run `.\fhm.cmd` with standard local execution (`requires_network_access=false`). Do not connect to `127.0.0.1:8788` with custom HTTP/PowerShell/Python scripts.
2. **Use `.\fhm.cmd` for all Windows host tasks**:
   - Hardware/GPU/system info (`sys_info`), WSL2 or PowerShell commands (`sh`), persistent Python REPL (`py`), project files (`fs`), desktop apps & WinRT OCR (`gui`), background desktop automation (`cua`), and background browser tasks (`ego`).
3. **Batch multi-step workflows** with `.\fhm.cmd py` or `.\fhm.cmd batch -` for lower latency.
4. **Prefer UTF-8 JSON via stdin (`-`) or `@args.json`** for Chinese text, multi-line code, or nested quotes:
   ```powershell
   '{"project":"demo","command":"pwsh: Get-Date"}' | .\fhm.cmd sh -
   ```
5. **Background browser only**: Always use `.\fhm.cmd ego ...` for web browsing so foreground Chrome/Edge windows are not disturbed.
6. **Do not automate the `Gemini.exe` window itself** via `cua` or `gui`.

## Quick Command Reference

| Capability | Example via `.\fhm.cmd` |
| :--- | :--- |
| **Bridge Health Check** | `.\fhm.cmd --status` |
| **Hardware & GPU Telemetry (`sys_info`)** | `.\fhm.cmd sys_info hw` / `.\fhm.cmd sys_info ports` |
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
| **Project Memory (`fs` FTS5)** | `'{"action":"memory_write","project":"demo","target":"tag1","content":"..."}' \| .\fhm.cmd fs -` / `.\fhm.cmd fs demo memory_search pattern=关键词` / `.\fhm.cmd fs memory_index` |
| **Multi-step Batch (`batch`)** | Pipe `{"calls":[{"tool":"gui","args":{"action":"open","value":"微信"}},{"tool":"gui","args":{"action":"apps"}}]}` into `.\fhm.cmd batch -` |

> Valid `gui` actions on Windows: `apps`, `open`, `ocr_window`, `ocr_screen`, `capture_screen`, `clipboard_get`, `clipboard_set`, `finder_selection`, `notify`. (To list windows with coordinates/handles, use `cua call list_windows "{}"`, NOT `gui windows`.)
