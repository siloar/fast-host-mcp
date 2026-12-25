---
name: proactive-tool-subagent-execution
description: Direct execution guide for @host (custom_local_mcp__*): route local Mac ops to @host, work directly in the main turn, re-anchor via memory_index, query spills via output_search, and browse via MCP ego.
---
# Local-First Direct Execution (`@host`)

1. **Use `@host`**: Expand and call `custom_local_mcp__*` (`@host`) for files, shell, Python, background jobs, Mac GUI/OCR, and web automation.
2. **Work Directly**: Use parallel calls, `batch`, `py`, or `sh(bg_name=...)` in the main turn instead of `invoke_subagent`.
3. **Scope, Re-Anchor & Spills**: Stay in one `project` slug (`allow_outside=False`) and save only durable notes with `memory_write`. After compaction, re-anchor with `fs(action="memory_index")`; search spilled outputs with `fs(action="output_search", target="<out_id>", pattern="<query>")`.
4. **Media, GUI & Verification**: Import chat/desktop items via `fs` (`sync_chat_images`, `import_clipboard`, `import_finder_selection`), read Mac apps with `gui(action="ocr_window")`, and verify outputs before replying.
5. **Browser via `@host` `ego`** (call MCP `ego` directly; never run `ego-browser skill`):
   - Open / snapshot: `ego(action="open_read", url="...")` (omit `url` to snapshot)
   - Tabs: `ego(action="tabs")`
   - Click / fill: `ego(action="click", ref=12)` · `ego(action="type", ref=15, text="...")`
   - JS / script: `ego(action="eval", expression="...")` · `ego(action="nodejs", script="...")`
   - Screenshot: `ego(action="screenshot", output_path="...")`
   - End: `ego(action="handoff")` or `ego(action="finish")`
