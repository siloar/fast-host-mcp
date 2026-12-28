---
name: scoped-memory
description: Project-scoped SQLite FTS5 memory ledger and large-output spill retrieval via fs (memory_index, memory_search, memory_write, output_search).
---
# Project-Scoped Memory & Output Spills

1. **Strict Project Isolation**: Always pass `project="<slug>"` to `fs(action="memory_write")` and `fs(action="memory_search")`. Only pass `allow_outside=True` when the user explicitly asks to search across multiple projects.
2. **Post-Compaction Recovery**: After context compaction or when resuming a thread without a bound header, call `fs(action="memory_index")` (optionally with `pattern="<keyword>"`) first to rediscover active project slugs and timestamps before running `memory_search`.
3. **High-Signal Notes Only**: Save durable decisions, verified root causes, architecture invariants, and open blockers via `fs(action="memory_write", project="<slug>", content="...", target="<tags>")`. Never store secrets, tokens, cookies, or raw user prompt transcripts.
4. **Targeted Spill Queries**: When a tool output spills to an `<out_id>`, query relevant matches via `fs(action="output_search", target="<out_id>", pattern="<query>")` instead of reading the entire spill file into context.
