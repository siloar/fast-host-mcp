"""Unit and isolated integration tests for project-scoped SQLite FTS5 memory ledger.

IMPORTANT: Never import core.runtime or tools.filesystem at module level here,
so `unittest discover -s tests` can run alongside test_regressions.py without
binding WORKSPACES_ROOT to the host user's real ~/Workspaces.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import memory as mem_mod


class TestScopedFts5Memory(unittest.TestCase):
    def test_project_isolation_cjk_fts5_and_no_project_slug_pollution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "memory_index.db"
            with mock.patch.dict(
                os.environ,
                {"FAST_HOST_MEMORY_DB": str(db_path), "FAST_HOST_RUNTIME_DIR": str(Path(td) / "runtime")},
            ):
                r1 = mem_mod.record_memory(
                    project="inbox/2026-12-20-anime",
                    body="用户点名吐槽《死亡笔记》《芙莉莲》《钢之炼金术师》，嫌无聊的续作包括《进击的巨人最终季》和《鬼灭柱训练篇》。",
                    tags="watchlist,sequels",
                )
                self.assertTrue(r1["ok"])
                self.assertFalse(r1["deduplicated"])

                r2 = mem_mod.record_memory(
                    project="projects/japan-travel",
                    body="去年六月去了宇治、羽村、池袋，这次主要看京都和镰仓。",
                    tags="travel,japan",
                )
                self.assertTrue(r2["ok"])
                # Canonical slug strips leading "projects/"
                self.assertEqual(r2["project"], "japan-travel")

                # Strict single-project search: anime project finds 芙莉莲 & 续作, never leaks japan-travel
                s_anime = mem_mod.search_memory("芙莉莲 续作", project="inbox/2026-12-20-anime")
                self.assertTrue(s_anime["ok"])
                self.assertEqual(s_anime["count"], 1)
                self.assertEqual(s_anime["scope"], "inbox/2026-12-20-anime")
                self.assertIn("鬼灭柱训练篇", s_anime["matches"][0]["body"])

                # Searching a word that ONLY appears in the project slug ('anime' or '2026') must NOT false-match
                s_slug_only = mem_mod.search_memory("anime", project="inbox/2026-12-20-anime")
                self.assertTrue(s_slug_only["ok"])
                self.assertEqual(s_slug_only["count"], 0)

                s_cross_blocked = mem_mod.search_memory("宇治", project="inbox/2026-12-20-anime")
                self.assertTrue(s_cross_blocked["ok"])
                self.assertEqual(s_cross_blocked["count"], 0)

                # Without project and without allow_outside -> rejected
                s_no_proj = mem_mod.search_memory("芙莉莲", project="", allow_outside=False)
                self.assertFalse(s_no_proj["ok"])
                self.assertEqual(s_no_proj["code"], "project_required")

                # With allow_outside=True -> cross-project search works AND scope honestly reports all_projects
                s_all = mem_mod.search_memory("宇治", project="inbox/2026-12-20-anime", allow_outside=True)
                self.assertTrue(s_all["ok"])
                self.assertEqual(s_all["scope"], "all_projects")
                self.assertEqual(s_all["count"], 1)
                self.assertEqual(s_all["matches"][0]["project"], "japan-travel")

                # Canonical project query: "japan-travel" and "projects/japan-travel" hit the same ledger
                self.assertEqual(mem_mod.search_memory("宇治", project="japan-travel")["count"], 1)
                self.assertEqual(mem_mod.search_memory("宇治", project="projects/japan-travel")["count"], 1)

                # Thin index rediscovery after compaction (including wildcard "*" default!)
                idx_all = mem_mod.list_memory_index(pattern="*")
                self.assertTrue(idx_all["ok"])
                self.assertEqual(idx_all["count"], 2)

                idx = mem_mod.list_memory_index(pattern="芙莉莲")
                self.assertTrue(idx["ok"])
                self.assertEqual(idx["count"], 1)
                self.assertEqual(idx["projects"][0]["project"], "inbox/2026-12-20-anime")

                # Deduplication merges new tags instead of silently dropping them
                r1_dup = mem_mod.record_memory(
                    project="inbox/2026-12-20-anime",
                    body="用户点名吐槽《死亡笔记》《芙莉莲》《钢之炼金术师》，嫌无聊的续作包括《进击的巨人最终季》和《鬼灭柱训练篇》。",
                    tags="sequels,classic",
                )
                self.assertTrue(r1_dup["ok"])
                self.assertTrue(r1_dup["deduplicated"])
                self.assertTrue(r1_dup["tags_merged"])
                self.assertEqual(r1_dup["total_entries"], 1)
                s_new_tag = mem_mod.search_memory("classic", project="inbox/2026-12-20-anime")
                self.assertEqual(s_new_tag["count"], 1)
                self.assertIn("classic", s_new_tag["matches"][0]["tags"])

                # Clear only clears the targeted project
                clr = mem_mod.record_memory(project="inbox/2026-12-20-anime", body="", mode="clear")
                self.assertTrue(clr["ok"])
                self.assertEqual(clr["total_entries"], 0)
                self.assertEqual(mem_mod.search_memory("宇治", project="japan-travel")["count"], 1)

    def test_v1_fts_schema_migration_and_like_escape_and_output_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy_v1.db"
            # Construct a v1 database where memory_fts indexed `project`
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE memory_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    created_epoch REAL NOT NULL,
                    tags TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    body_sha256 TEXT NOT NULL
                );
                CREATE TABLE memory_projects (
                    project TEXT PRIMARY KEY,
                    entry_count INTEGER NOT NULL DEFAULT 0,
                    last_updated TEXT NOT NULL,
                    last_epoch REAL NOT NULL,
                    recent_preview TEXT NOT NULL DEFAULT ''
                );
                CREATE VIRTUAL TABLE memory_fts USING fts5(
                    entry_id UNINDEXED,
                    project,
                    tags,
                    search_body,
                    tokenize = 'unicode61 remove_diacritics 2',
                    prefix = '1 2 3'
                );
                INSERT INTO memory_entries(id, project, ts, created_epoch, tags, body, body_sha256)
                    VALUES (7, 'secret-slug', '2026-12-21 01:00:00', 1700000000.0, 't1', 'payload a_b 100% done', 'sha7');
                INSERT INTO memory_fts(entry_id, project, tags, search_body)
                    VALUES (7, 'secret-slug', 't1', 'payload a_b 100% done');
                """
            )
            conn.commit()
            conn.close()

            with mock.patch.dict(
                os.environ,
                {"FAST_HOST_MEMORY_DB": str(db_path), "FAST_HOST_RUNTIME_DIR": str(Path(td) / "runtime")},
            ):
                # Migration drops slug pollution while keeping existing row 7 searchable by body
                self.assertEqual(mem_mod.search_memory("secret", project="secret-slug")["count"], 0)
                hit = mem_mod.search_memory("payload", project="secret-slug")
                self.assertEqual(hit["count"], 1)
                self.assertEqual(hit["matches"][0]["id"], 7)

                # LIKE fallback escapes % and _ cleanly and supports multi-term AND
                mem_mod.record_memory("escape-proj", "metric rate_ok = 100% on node#1")
                mem_mod.record_memory("escape-proj", "metric rateXok = 1000 on node#2")
                s_esc = mem_mod.search_memory("100% #1", project="escape-proj")
                self.assertEqual(s_esc["count"], 1)
                self.assertIn("node#1", s_esc["matches"][0]["body"])
                s_under = mem_mod.search_memory("rate_ok 100%", project="escape-proj")
                self.assertEqual(s_under["count"], 1)
                self.assertIn("rate_ok", s_under["matches"][0]["body"])

                # Output budget caps total returned characters cleanly
                for i in range(6):
                    mem_mod.record_memory("cap-proj", f"item-{i} " + ("X" * 600))
                capped = mem_mod.search_memory("", project="cap-proj", limit=20, max_chars=1300)
                self.assertTrue(capped["ok"])
                self.assertTrue(capped["truncated"])
                self.assertLess(capped["count"], 6)
                self.assertGreaterEqual(capped["count"], 1)

    def test_fs_and_py_memory_integration_isolated_process(self) -> None:
        """Run full fs + HostSDK py memory integration in an isolated child process."""
        with tempfile.TemporaryDirectory() as td:
            script = r"""
import json, os, sys
from pathlib import Path

from core import runtime as rt_mod
from tools.filesystem import fs
from tools.python_repl import py

rt_dir = Path(os.environ["FAST_HOST_RUNTIME_DIR"]).resolve()
assert rt_mod.AUDIT_LOG.resolve().is_relative_to(rt_dir), rt_mod.AUDIT_LOG
ws_root = Path(os.environ["HOME"]) / "Workspaces"

# 1) Legacy pre-existing .scratch/MEMORY.md is lazily backfilled on memory_index & memory_search
legacy_mem = ws_root / "projects" / "legacy-proj" / ".scratch" / "MEMORY.md"
legacy_mem.parent.mkdir(parents=True, exist_ok=True)
legacy_mem.write_text("# Project Memory (legacy-proj)\n\n- [2026-12-10 10:00] 老项目关键坑：必须开 UTF-8。\n", encoding="utf-8")

idx0 = fs(action="memory_index")
assert idx0["ok"] and idx0["count"] == 1 and idx0["projects"][0]["project"] == "legacy-proj", idx0

s_leg = fs(action="memory_search", project="legacy-proj", target="UTF-8")
assert s_leg["ok"] and s_leg["count"] == 1 and "老项目关键坑" in s_leg["matches"][0]["body"], s_leg

# 2) Write >18KB so MEMORY.md truncates past 16KB, while SQLite ledger preserves earliest entry
proj = "inbox/2026-12-20-long-chat"
first = fs(
    action="memory_write",
    project=proj,
    target="anchor,sequels",
    content="最早的锚点原话：最无聊的三部续作是《续作甲》《续作乙》《续作丙》。",
)
assert first["ok"] and first["total_entries"] == 1, first

for i in range(130):
    res = fs(action="memory_write", project=proj, content=f"长对话第 {i} 轮记录：" + ("补充讨论细节 " * 25))
    assert res["ok"], res

mem_md = fs(action="memory_read", project=proj)
assert mem_md["ok"] and "续作甲" not in mem_md["content"]

hit = fs(action="memory_search", project=proj, pattern="续作甲")
assert hit["ok"] and hit["count"] == 1 and "《续作甲》《续作乙》《续作丙》" in hit["matches"][0]["body"], hit

# 3) Default pattern="*" on memory_search returns recent entries (never searches literal "*")
recent = fs(action="memory_search", project=proj)
assert recent["ok"] and recent["count"] >= 1, recent

# 4) Canonical project slug: writing via projects/alias-demo and searching via alias-demo match!
w_alias = fs(action="memory_write", project="projects/alias-demo", content="别名一致性校验标记 ALPHA99")
assert w_alias["ok"] and w_alias["project"] == "alias-demo", w_alias
s_alias = fs(action="memory_search", project="alias-demo", pattern="ALPHA99")
assert s_alias["ok"] and s_alias["count"] == 1, s_alias

# 5) HostSDK inside py exposes memory(tags=...), memory_search(), memory_index()
py_res = py(
    project="alias-demo",
    code=(
        "r1 = host.memory('来自 HostSDK 的笔记 BETA77', tags='sdk');\n"
        "r2 = host.memory_search('BETA77');\n"
        "r3 = host.memory_index('alias');\n"
        "print('SDK_OK', r1['ok'], r2['count'], r3['count'])"
    ),
)
assert py_res["ok"] and "SDK_OK True 1 1" in py_res.get("stdout", ""), py_res
print("ALL_INTEGRATION_OK")
"""
            env = dict(os.environ)
            env["HOME"] = td
            env["USERPROFILE"] = td
            env["FAST_HOST_RUNTIME_DIR"] = str(Path(td) / "runtime")
            env["FAST_HOST_MEMORY_DB"] = str(Path(td) / "memory_index.db")
            env["PYTHONPATH"] = str(ROOT)
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Isolated integration failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("ALL_INTEGRATION_OK", proc.stdout)
            isolated_audit = Path(td) / "runtime" / "fast-host-mcp-audit.jsonl"
            self.assertTrue(isolated_audit.is_file())
            self.assertGreater(isolated_audit.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
