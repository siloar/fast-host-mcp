---
name: ego-browser
description: Background Chromium automation via the local MCP ego tool (fetch, open_read, snapshot, tabs, click, type, fill, eval, nodejs, screenshot, handoff, finish) without stealing user browser focus.
---
# Background Browser Automation (`ego` MCP)

1. **Call MCP `ego` Directly**: On `@host` main chat or `@Online` subagents, invoke the MCP `ego` tool directly instead of shelling out to CLI commands. It operates in a dedicated background Chromium space and never steals foreground browser focus.
2. **Fast Read-Only Flow**: Prefer `ego(action="fetch", url="...")` for static pages/APIs, or `ego(action="open_read", url="...")` / `ego(action="snapshot")` for JS-rendered pages. Pass `project="<slug>"` to scope browser state per project.
3. **Interactive & Multi-Step Tasks**: Use `tabs`, `click`, `type`, `fill`, `eval`, `screenshot`, and `nodejs` (`result_format="json"` with the final stdout line as JSON `{"ok": true, ...}` for multi-step scripts).
4. **Concurrent Subagent Isolation**: Parallel `@Online` subagents must pass a unique `agent_id` (or distinct `space`/`page_label`) so concurrent browser sessions do not overwrite each other's tabs or state.
5. **Interactive Sign-In Handoff**: When manual login or CAPTCHA is required, call `ego(action="handoff")` so the user can authenticate, then continue or call `ego(action="finish")` to close out cleanly.
