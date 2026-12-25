---
name: proactive-tool-subagent-execution
description: Direct guide for @win-host (custom_local_mcp__win-host:*): route local Windows ops to @win-host, work directly, re-anchor via memory_index, query spills via output_search, browse via MCP ego.
---
# Local-First Direct Execution (`@win-host`)

1. **Use `@win-host`**: Call `custom_local_mcp__win-host:*` (`sys_info`, `sh` WSL2/`pwsh:`, `py`, `fs`, `bg`, `pty_term`, `ego`, `cua`, `gui`, `batch`) directly for Windows files, shell, Python, jobs, WinRT OCR/GUI, and web.
2. **Work Directly**: Use parallel calls, `batch`, `py`, or `sh(bg_name=...)` in the main turn instead of `invoke_subagent`.
3. **Scope, Re-Anchor & Spills**: Stay in one `project` slug (`allow_outside=False`) and save durable notes with `memory_write`. After compaction, re-anchor with `fs(action="memory_index")`; search spills with `fs(action="output_search", target="<out_id>", pattern="<query>")`.
4. **Media, GUI & Verification**: Import items via `fs` (`import_clipboard`, `import_finder_selection`), read Windows apps via `gui(action="ocr_window")` / `cua(action="call", tool="list_windows")`, and verify before replying.
5. **Browser via `@win-host` `ego`** (call MCP `ego` directly; never run `ego-browser skill`):
   - Open / snapshot: `ego(action="open_read", url="...")` (omit `url` to snapshot)
   - Tabs: `ego(action="tabs")`
   - Click / fill: `ego(action="click", ref=12)` · `ego(action="type", ref=15, text="...")`
   - JS / script: `ego(action="eval", expression="...")` · `ego(action="nodejs", script="...")`
   - Screenshot: `ego(action="screenshot", output_path="...")`
   - End: `ego(action="handoff")` or `ego(action="finish")`
