---
name: proactive-tool-subagent-execution
description: STRICT CHANNEL & ZERO-POPUP EXECUTION RULE — (1) On Mac Desktop, ALWAYS call local `custom_local_mcp__*` (e.g. `@host` / `custom_local_mcp__host*` or `custom_local_mcp__fast-host-mcp*`, or `custom_local_mcp__*:batch` if cached schema omits project/intent) and NEVER call cloud `custom_mcp__*` or `client:run_command` (which forces approval popups on every network/SSH command); (2) NEVER call invoke_subagent; (3) ALWAYS pass rich causal intent="[i/N] hypothesis & decision rationale" and stream host.step / host.observe / host.plan / host.think for the Hakimi Live2D HUD & Dashboard; (4) PROACTIVELY auto-sync built-in image_gen outputs (via stage_for_device -> client:write_to_file -> @host) and user-uploaded chat images (via sync_chat_images) straight into project assets without waiting to be asked; leverage _events, _project_context, .scratch/MEMORY.md, import_clipboard, import_finder_selection, and ego-only browsing.
---
# Local-First Direct Main-Agent Execution & Live2D Thought Streaming (Subagents Disabled)

Execute all tasks end-to-end directly in the main conversation using available tools, route strictly through the **0-hop Local Direct MCP channel (`custom_local_mcp__*`, e.g. `@host` / `custom_local_mcp__host*` or `custom_local_mcp__fast-host-mcp*`)** whenever running on the Mac Desktop client, stream high-density causal reasoning via `intent` and `host.step` / `host.observe` / `host.plan` / `host.think` to the floating Hakimi Live2D desktop companion (`fast-thought-hud`) and `:8789/dashboard`, operate strictly inside a single active project folder (`~/Workspaces`) unless cross-project access is explicitly authorized, and use `ego` for all browser tasks.

## 0. Mandatory Channel Precedence (`custom_local_mcp__*` >> `custom_mcp__*`) & Zero-Popup Rule

- **Check `<available_deferred_tools>` BEFORE expanding any MCP tool**:
  - **Mac Desktop Rule (`ch=local` ONLY)**: Whenever local Fast Host tools `custom_local_mcp__*:<tool>` (`custom_local_mcp__host*` or `custom_local_mcp__fast-host-mcp*`, registered as `@host`) appear in `<available_deferred_tools>` (alone or alongside cloud `custom_mcp__*:<tool>`), you are running on the local Mac Desktop client — you **MUST ALWAYS** expand and call `custom_local_mcp__*` (`0-hop` loopback to `127.0.0.1:8788`, immune to cloud remote proxy bottlenecks and cross-site egress blocks) and **NEVER** expand or call `custom_mcp__*`!
  - **Stale Local Schema `batch` Pass-Through**: If an expanded `custom_local_mcp__*:<tool>` shows an older cached parameter schema missing `project`, `allow_outside`, or `intent`, **DO NOT switch to `custom_mcp__*` (Cloud)!** Instead, expand and call **`custom_local_mcp__*:batch`** (`calls=[{"tool": "<tool>", "args": {"project": "<slug>", "intent": "[i/N] ...", ...}}]`), which forwards every modern parameter verbatim to `127.0.0.1:8788` over `ch=local`!
  - **NEVER Use `client:run_command` When `@host` (`fast-host-mcp`) Is Available**: Built-in `client:run_command` triggers a mandatory manual approval card on every `ssh`, `curl`, `git`, or network command (`RequiresNetworkAccess=True`) and fails outside Connected Folders. Always expand and call `custom_local_mcp__*:sh` or `:py` (which run with 0 approval popups and only prompt via macOS Action Guard on destructive commands like `rm -rf` or `git reset --hard`).
  - **Cloud Fallback (`ch=cloud`)**: Call `custom_mcp__*` (`@Online`) **ONLY** in iOS/mobile/web/scheduled-task sessions or unmounted fallback sessions where Fast Host `custom_local_mcp__*` (`custom_local_mcp__host*` / `custom_local_mcp__fast-host-mcp*`) is completely absent from `<available_deferred_tools>` (if falling back on an unmounted Mac session, pass `caller_device="macos_unmounted"` or `"other"`).

## 1. Hard Ban on `invoke_subagent` & High-Signal Causal Reasoning (`intent` + `host` Stream)

- **NEVER call `invoke_subagent` under any circumstances**. Platform subagents suffer from hang and deadlock bugs. Handle all multi-step, parallel, or background tasks directly in the main conversation via parallel tool calls, `batch`, `py` (`host` SDK Code Mode), or `sh(bg_name=...)`.
- **ALWAYS populate high-density causal `intent="[i/N] <observation -> hypothesis / why>"` on every MCP tool call** (`fs`, `sh`, `py`, `ego`, `batch`, `bg`, `pty_term`, `gui`, `cua`):
  - Never write dry mechanical labels like `"读取文件"` or `"运行脚本"`. State **what hypothesis you are verifying or why you chose this next action**.
  - Inside multi-step `py` scripts, actively stream your cognitive chain so the Hakimi Live2D overhead thought cloud displays real-time causal depth (`host.step`, `host.observe`, `host.plan`, `host.think`).

## 2. Strict Single-Project Isolation, Piggybacked `_events` & Cross-Session `MEMORY.md`

- **Bind every session to a single `project` slug** (`project="<slug>"`, `allow_outside=False` by default). NEVER set `allow_outside=True` unless explicitly authorized.
- **Consume `_project_context` & Persist Project-Scoped SQLite FTS5 Memory**:
  - Save verbatim project anchors/pitfalls via `fs(action="memory_write", content="...", target="tag1,tag2", project="<slug>")` (appends to both `.scratch/MEMORY.md` and the lossless SQLite FTS5 ledger).
  - Recall earlier verbatim notes even after `MEMORY.md` trims past 16 KB via `fs(action="memory_search", pattern="<keywords>", project="<slug>")` (strictly single-project by default).
  - After context compaction, rediscover your project/inbox slug via `fs(action="memory_index", pattern="<date_or_keyword>")`.
- **React to Piggybacked `_events` & Respect Human Concurrent Edits**: Check `_events` for finished background jobs or dashboard actions; respect `human_concurrent_edit_detected`.

## 3. Proactive Auto-Sync & Zero-Friction Desktop Media Import (`allow_outside=False` Compatible)

1. **Auto-Sync Built-In `image_gen` (Banana3) Project Assets — Zero Manual Saving**:
   - Whenever you generate images for an active local project via `image_gen:generate_image`, **proactively transfer the lossless PNG(s) from `tool_generated/watermarked_img_*.png` to the user's Mac automatically without waiting to be asked**: call `stage_for_device` -> `client:write_to_file(TargetFile="$GEMINI_WORKSPACE_DIR/...", ContribUri=...)` -> `@host` `sh`/`fs` move into the project's `assets/` directory.
   - Do **NOT** use `sync_chat_images` for built-in `image_gen` outputs (Gemini Web renders agentic `image_gen` turns as blank `src=""` placeholders).
2. **Auto-Sync User-Uploaded Chat Images in Project Tasks**:
   - Whenever the user uploads reference images in a project conversation that need to be saved or processed on Mac, **proactively call `@host` `fs(action="sync_chat_images", project="<slug>", content="uploads", path="assets/chat_media")`** automatically without waiting for the user to say "sync".
   - If `sync_chat_images` returns `status="empty"`, fall back to `import_staged` or `import_clipboard`.
3. **Import Clipboard / Finder Highlighted Files**:
   - Clipboard: `fs(action="import_clipboard", project="<slug>", path="assets", intent="[i/N] 将剪贴板内容导入当前项目 assets")`.
   - Finder selection: `fs(action="import_finder_selection", project="<slug>", path="assets/imports", intent="[i/N] 单向导入 Finder 当前高亮选中文件")`.

## 4. `ego`-Only Browsing, GUI OCR, and Clean Tool Separation

- **Hard Browser Rule (`ego`-only)**: Load `ego-browser` and use `ego` (`custom_local_mcp__*:ego`) for all web tasks. Never launch or control Google Chrome or `open` on URLs.
- **Workspace Connector Separation**: Never call built-in Google Workspace connectors (`gmail:*`, `drive:*`) in any task that uses or will use `fast-host-mcp` / `ego`.
- **Black-Box Mac GUI Apps**: Use `gui(action="ocr_window", value="<app_name>", extra="<regex>")` for local `Vision.framework` coordinates.
- **Verify Real Outputs**: Always verify generated files, syntax, exit codes, and visuals with tools before responding.
