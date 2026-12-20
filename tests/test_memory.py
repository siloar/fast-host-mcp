"""Unit and integration tests for project-scoped SQLite FTS5 memory ledger."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import memory as mem_mod
from tools.filesystem import fs


class TestScopedFts5Memory(unittest.TestCase):
    def test_project_isolation_and_cjk_fts5(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "memory_index.db"
            with mock.patch.dict(os.environ, {"FAST_HOST_MEMORY_DB": str(db_path)}):
                r1 = mem_mod.record_memory(
                    project="inbox/2026-12-20-anime",
                    body="用户点名吐槽《死亡笔记》《芙莉莲》《钢之炼金术师》，嫌无聊的续作包括《进击的巨人最终季》和《鬼灭柱训练篇》。",
                    tags="anime,sequels",
                )
                self.assertTrue(r1["ok"])
                self.assertFalse(r1["deduplicated"])

                r2 = mem_mod.record_memory(
                    project="japan-travel",
                    body="去年六月去了宇治、羽村、池袋，这次主要看京都和镰仓。",
                    tags="travel,japan",
                )
                self.assertTrue(r2["ok"])

                # Strict single-project search: anime project finds 芙莉莲 & 续作, never leaks japan-travel
                s_anime = mem_mod.search_memory("芙莉莲 续作", project="inbox/2026-12-20-anime")
                self.assertTrue(s_anime["ok"])
                self.assertEqual(s_anime["count"], 1)
                self.assertIn("鬼灭柱训练篇", s_anime["matches"][0]["body"])

                s_cross_blocked = mem_mod.search_memory("宇治", project="inbox/2026-12-20-anime")
                self.assertTrue(s_cross_blocked["ok"])
                self.assertEqual(s_cross_blocked["count"], 0)

                # Without project and without allow_outside -> rejected
                s_no_proj = mem_mod.search_memory("芙莉莲", project="", allow_outside=False)
                self.assertFalse(s_no_proj["ok"])
                self.assertEqual(s_no_proj["code"], "project_required")

                # With allow_outside=True -> cross-project search works when explicitly requested
                s_all = mem_mod.search_memory("宇治", project="", allow_outside=True)
                self.assertTrue(s_all["ok"])
                self.assertEqual(s_all["count"], 1)
                self.assertEqual(s_all["matches"][0]["project"], "japan-travel")

                # Thin index rediscovery after compaction
                idx = mem_mod.list_memory_index(pattern="芙莉莲")
                self.assertTrue(idx["ok"])
                self.assertEqual(idx["count"], 1)
                self.assertEqual(idx["projects"][0]["project"], "inbox/2026-12-20-anime")

                # Deduplication within same project
                r1_dup = mem_mod.record_memory(
                    project="inbox/2026-12-20-anime",
                    body="用户点名吐槽《死亡笔记》《芙莉莲》《钢之炼金术师》，嫌无聊的续作包括《进击的巨人最终季》和《鬼灭柱训练篇》。",
                )
                self.assertTrue(r1_dup["ok"])
                self.assertTrue(r1_dup["deduplicated"])
                self.assertEqual(r1_dup["total_entries"], 1)

                # Clear only clears the targeted project
                clr = mem_mod.record_memory(project="inbox/2026-12-20-anime", body="", mode="clear")
                self.assertTrue(clr["ok"])
                self.assertEqual(clr["total_entries"], 0)
                self.assertEqual(mem_mod.search_memory("宇治", project="japan-travel")["count"], 1)

    def test_fs_memory_survives_16kb_markdown_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "memory_index.db"
            ws_root = Path(td) / "Workspaces"
            with (
                mock.patch.dict(os.environ, {"FAST_HOST_MEMORY_DB": str(db_path)}),
                mock.patch("core.runtime.WORKSPACES_ROOT", ws_root),
                mock.patch("core.workspace.WORKSPACES_ROOT", ws_root),
                mock.patch("tools.filesystem.WORKSPACES_ROOT", ws_root),
            ):
                proj = "inbox/2026-12-20-long-chat"
                first = fs(
                    action="memory_write",
                    project=proj,
                    target="anchor,sequels",
                    content="最早的锚点原话：最无聊的三部续作是《续作甲》《续作乙》《续作丙》。",
                )
                self.assertTrue(first["ok"])
                self.assertEqual(first["total_entries"], 1)

                # Write >18KB of filler notes so MEMORY.md trims past 16KB
                for i in range(130):
                    res = fs(
                        action="memory_write",
                        project=proj,
                        content=f"长对话第 {i} 轮记录：" + ("补充讨论细节 " * 25),
                    )
                    self.assertTrue(res["ok"])

                # MEMORY.md itself has been trimmed, but memory_search STILL retrieves the very first verbatim entry!
                mem_md = fs(action="memory_read", project=proj)
                self.assertTrue(mem_md["ok"])
                self.assertNotIn("续作甲", mem_md["content"])

                hit = fs(action="memory_search", project=proj, pattern="续作甲")
                self.assertTrue(hit["ok"])
                self.assertEqual(hit["count"], 1)
                self.assertIn("《续作甲》《续作乙》《续作丙》", hit["matches"][0]["body"])

                # memory_index works without project argument
                idx = fs(action="memory_index", pattern="long-chat")
                self.assertTrue(idx["ok"])
                self.assertEqual(idx["count"], 1)
                self.assertEqual(idx["projects"][0]["project"], proj)
                self.assertEqual(idx["projects"][0]["entry_count"], 131)


if __name__ == "__main__":
    unittest.main()
