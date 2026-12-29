"""Unit tests for Wave A Core Concurrency, Storage Safety, ETag Dedup, and Solo Fast-Path.

IMPORTANT: Never import core.*, tools.*, gateway.*, or server at module level so
`unittest discover -s tests` stays strictly isolated from host paths and sibling test modules.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_REPO_MODULE_PREFIXES = ("core.", "tools.", "gateway.")
_REPO_MODULE_EXACT = {"server", "cloud_gateway", "core", "tools", "gateway"}

checkpoints: Any = None
execution: Any = None
jobs: Any = None
operations: Any = None
runtime: Any = None
workspace: Any = None
audit: Any = None
permissions: Any = None
git_ops: Any = None
codeintel: Any = None
memory: Any = None
projects: Any = None


def _is_repo_module(name: str) -> bool:
    return name in _REPO_MODULE_EXACT or name.startswith(_REPO_MODULE_PREFIXES)


def _evict_repo_modules(keep: set[str]) -> None:
    for mod_name in list(sys.modules):
        if _is_repo_module(mod_name) and mod_name not in keep:
            sys.modules.pop(mod_name, None)
            if "." in mod_name:
                parent_name, attr = mod_name.rsplit(".", 1)
                parent = sys.modules.get(parent_name)
                if parent is not None and hasattr(parent, attr):
                    try:
                        delattr(parent, attr)
                    except AttributeError:
                        pass
    # Also scrub any dangling submodule attributes left on retained packages by earlier test modules.
    for pkg_name in ("core", "tools", "gateway"):
        pkg = sys.modules.get(pkg_name)
        if pkg is None:
            continue
        for attr in list(vars(pkg)):
            full = f"{pkg_name}.{attr}"
            if full not in sys.modules and isinstance(getattr(pkg, attr, None), type(sys)):
                try:
                    delattr(pkg, attr)
                except AttributeError:
                    pass


def setUpModule() -> None:
    global checkpoints, execution, jobs, operations, runtime, workspace, audit, permissions, git_ops
    global codeintel, memory, projects

    pre_loaded = set(sys.modules)
    keep_on_teardown = {m for m in pre_loaded if _is_repo_module(m) and m in {"core", "core.memory"}}
    _evict_repo_modules(keep_on_teardown)

    folder = tempfile.TemporaryDirectory(prefix="fhm_wave_a_conc_")
    unittest.addModuleCleanup(folder.cleanup)
    home = Path(folder.name).resolve()
    rt_dir = home / "runtime"
    rt_dir.mkdir(parents=True, exist_ok=True)
    env_patch = patch.dict(
        os.environ,
        {
            "HOME": str(home),
            "FAST_HOST_RUNTIME_DIR": str(rt_dir),
            "FAST_HOST_MEMORY_DB": str(home / "memory_index.db"),
            "FAST_HOST_SPILL_DB": str(rt_dir / "fast-host-mcp-logs" / "spill_index.db"),
            "FAST_HOST_AUDIT_LOG": str(rt_dir / "fast-host-mcp-audit.jsonl"),
        },
        clear=False,
    )
    env_patch.start()
    unittest.addModuleCleanup(env_patch.stop)
    unittest.addModuleCleanup(_evict_repo_modules, keep_on_teardown)

    runtime = importlib.import_module("core.runtime")
    audit = importlib.import_module("core.audit")
    jobs = importlib.import_module("core.jobs")
    workspace = importlib.import_module("core.workspace")
    permissions = importlib.import_module("core.permissions")
    operations = importlib.import_module("core.operations")
    execution = importlib.import_module("core.execution")
    git_ops = importlib.import_module("core.git_ops")
    codeintel = importlib.import_module("core.codeintel")
    memory = importlib.import_module("core.memory")
    projects = importlib.import_module("core.projects")
    checkpoints = importlib.import_module("core.checkpoints")


class TestRuntimeChannelAndPresence(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_ts = runtime._LAST_MULTI_AGENT_TS
        self._orig_agents = dict(runtime._ACTIVE_AGENTS)
        self._orig_presence = dict(runtime._FILE_PRESENCE)
        runtime._LAST_MULTI_AGENT_TS = 0.0
        runtime._ACTIVE_AGENTS.clear()
        runtime._FILE_PRESENCE.clear()

    def tearDown(self) -> None:
        runtime._LAST_MULTI_AGENT_TS = self._orig_ts
        runtime._ACTIVE_AGENTS.clear()
        runtime._ACTIVE_AGENTS.update(self._orig_agents)
        runtime._FILE_PRESENCE.clear()
        runtime._FILE_PRESENCE.update(self._orig_presence)

    def test_parse_channel_and_current_caller_id(self) -> None:
        cases = [
            ("cloud:worker-1", ("cloud", "worker-1")),
            ("cloud:worker-1:batch", ("cloud", "worker-1")),
            ("cloud:worker-1:py_host", ("cloud", "worker-1")),
            ("local", ("local", "")),
            ("local:batch", ("local", "")),
            ("local:py_host", ("local", "")),
            ("cloud", ("cloud", "")),
            ("cloud:batch", ("cloud", "")),
            ("dashboard", ("dashboard", "")),
            ("overlay", ("overlay", "")),
            ("codex:sub_2.a-b", ("codex", "sub_2.a-b")),
            (None, ("local", "")),
            ("", ("local", "")),
            ("   ", ("local", "")),
            ("invalid:worker-1", ("local", "")),
            ("cloud:bad/agent", ("cloud", "")),
            ("cloud:bad space", ("cloud", "")),
            ("cloud:" + "a" * 49, ("cloud", "")),
            ("cloud:" + "a" * 48, ("cloud", "a" * 48)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(runtime.parse_channel(raw), expected)

        for ch, expected_id in [
            ("local", "local"),
            ("local:batch", "local"),
            ("cloud", "cloud"),
            ("cloud:w1", "cloud:w1"),
            ("cloud:w1:batch", "cloud:w1"),
        ]:
            tok = runtime._CHANNEL_CTX.set(ch)
            try:
                self.assertEqual(runtime.current_caller_id(), expected_id)
            finally:
                runtime._CHANNEL_CTX.reset(tok)

    def test_multi_agent_solo_fast_path_and_expiry(self) -> None:
        self.assertFalse(runtime.is_multi_agent_active())

        # Solo channels must NOT flip multi-agent state.
        for solo_ch in ("local", "local:batch", "cloud", "cloud:batch", "dashboard", None):
            runtime.mark_multi_agent_activity(solo_ch)
            self.assertFalse(runtime.is_multi_agent_active())
            self.assertEqual(runtime._LAST_MULTI_AGENT_TS, 0.0)

        # Agent-qualified channel activates multi-agent window.
        runtime.mark_multi_agent_activity("cloud:w1")
        self.assertTrue(runtime.is_multi_agent_active())
        self.assertIn("cloud:w1", runtime._ACTIVE_AGENTS)

        # Stale entries (>90s) are pruned lazily and window expiry returns False.
        stale_ts = time.monotonic() - 120.0
        runtime._ACTIVE_AGENTS["cloud:old"] = stale_ts
        runtime._LAST_MULTI_AGENT_TS = stale_ts
        self.assertFalse(runtime.is_multi_agent_active(window_sec=90.0))

        runtime.mark_multi_agent_activity("cloud:w2")
        self.assertTrue(runtime.is_multi_agent_active(window_sec=90.0))
        self.assertNotIn("cloud:old", runtime._ACTIVE_AGENTS)
        self.assertIn("cloud:w2", runtime._ACTIVE_AGENTS)

    def test_file_presence_solo_zero_cost_and_compact_peers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fp = str(Path(td) / "demo.py")

            # Solo mode: record_file_presence is a no-op and get_file_peers returns "".
            tok = runtime._CHANNEL_CTX.set("local")
            try:
                runtime.record_file_presence(fp, "read")
                self.assertEqual(len(runtime._FILE_PRESENCE), 0)
                self.assertEqual(runtime.get_file_peers(fp), "")
            finally:
                runtime._CHANNEL_CTX.reset(tok)

            # Multi-agent mode: peer presence reported cleanly and bounded to <40 chars.
            runtime.record_file_presence(fp, "edit", caller="cloud:w2")
            self.assertTrue(runtime.is_multi_agent_active())
            self.assertEqual(runtime.get_file_peers(fp, caller="cloud:w2"), "")
            hint = runtime.get_file_peers(fp, caller="cloud:w1")
            self.assertTrue(hint.startswith("w2(edit "), hint)
            self.assertLess(len(hint), 40)

            # Multiple long-named peers still strictly respect <40-char budget.
            for i in range(6):
                runtime.record_file_presence(fp, "write", caller=f"cloud:very_long_agent_name_{i:02d}_extra")
            multi_hint = runtime.get_file_peers(fp, caller="cloud:observer")
            self.assertTrue(multi_hint)
            self.assertLess(len(multi_hint), 40)

            # Expired entries outside ttl_sec are omitted.
            rp = str(Path(fp).resolve())
            old_ts = time.monotonic() - 120.0
            for k in list(runtime._FILE_PRESENCE.keys()):
                if k[0] == rp:
                    act, _ = runtime._FILE_PRESENCE[k]
                    runtime._FILE_PRESENCE[k] = (act, old_ts)
            self.assertEqual(runtime.get_file_peers(fp, caller="cloud:observer", ttl_sec=60.0), "")


class TestCheckpointsConcurrencyAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_ts = runtime._LAST_MULTI_AGENT_TS
        self._orig_seen = dict(checkpoints._SEEN_VERSIONS)
        self._orig_hashes = dict(runtime._AGENT_FILE_HASHES)
        self._orig_mtimes = dict(runtime._AGENT_FILE_MTIMES)
        self._orig_etags = dict(execution._READ_ETAGS)
        runtime._LAST_MULTI_AGENT_TS = 0.0
        checkpoints._SEEN_VERSIONS.clear()
        runtime._AGENT_FILE_HASHES.clear()
        runtime._AGENT_FILE_MTIMES.clear()
        execution._READ_ETAGS.clear()

    def tearDown(self) -> None:
        runtime._LAST_MULTI_AGENT_TS = self._orig_ts
        checkpoints._SEEN_VERSIONS.clear()
        checkpoints._SEEN_VERSIONS.update(self._orig_seen)
        runtime._AGENT_FILE_HASHES.clear()
        runtime._AGENT_FILE_HASHES.update(self._orig_hashes)
        runtime._AGENT_FILE_MTIMES.clear()
        runtime._AGENT_FILE_MTIMES.update(self._orig_mtimes)
        execution._READ_ETAGS.clear()
        execution._READ_ETAGS.update(self._orig_etags)

    def test_cloud_isolated_reader_key_and_no_global_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "shared.txt"
            fp.write_text("v1", encoding="utf-8")
            sha1 = hashlib.sha256(b"v1").hexdigest()

            tok_a = runtime._CHANNEL_CTX.set("cloud:a")
            try:
                key_a = checkpoints._reader_key(str(fp.resolve()))
                checkpoints._record_agent_seen(fp)
            finally:
                runtime._CHANNEL_CTX.reset(tok_a)

            tok_b = runtime._CHANNEL_CTX.set("cloud:b")
            try:
                key_b = checkpoints._reader_key(str(fp.resolve()))
                checkpoints._record_agent_seen(fp)
                # cloud:b updates file on disk and records its own version.
                fp.write_text("v2", encoding="utf-8")
                sha2 = checkpoints._record_agent_seen(fp)
            finally:
                runtime._CHANNEL_CTX.reset(tok_b)

            self.assertNotEqual(key_a, key_b)
            self.assertEqual(key_a[0], "cloud:a")
            self.assertEqual(key_b[0], "cloud:b")

            # cloud:a still saw sha1, so writing against sha2 must raise RevisionError.
            tok_a2 = runtime._CHANNEL_CTX.set("cloud:a")
            try:
                with self.assertRaises(checkpoints.RevisionError) as ctx:
                    checkpoints.check_revision(fp, sha2, None, guard=True)
                self.assertEqual(ctx.exception.code, "human_concurrent_edit_detected")
            finally:
                runtime._CHANNEL_CTX.reset(tok_a2)

            # Verify no fallback to global _AGENT_FILE_HASHES for cloud:* callers vs local fallback.
            checkpoints._SEEN_VERSIONS.clear()
            runtime._AGENT_FILE_HASHES[str(fp.resolve())] = sha1

            tok_c = runtime._CHANNEL_CTX.set("cloud:c")
            try:
                checkpoints.check_revision(fp, sha2, None, guard=True)
            finally:
                runtime._CHANNEL_CTX.reset(tok_c)

            tok_loc = runtime._CHANNEL_CTX.set("local")
            try:
                with self.assertRaises(checkpoints.RevisionError) as ctx_loc:
                    checkpoints.check_revision(fp, sha2, None, guard=True)
                self.assertEqual(ctx_loc.exception.code, "human_concurrent_edit_detected")
            finally:
                runtime._CHANNEL_CTX.reset(tok_loc)

    def test_keyed_rlock_parallel_disjoint_and_deadlock_free_reverse_order(self) -> None:
        klock = checkpoints.KeyedRLock()
        with tempfile.TemporaryDirectory() as td:
            pa = Path(td) / "a.txt"
            pb = Path(td) / "b.txt"

            # Disjoint paths MUST be able to execute simultaneously (Barrier(2) would timeout if serialized).
            barrier = threading.Barrier(2, timeout=2.0)

            def _hold_disjoint(path: Path) -> bool:
                with klock.acquire_paths([path]):
                    barrier.wait()
                    return True

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_hold_disjoint, pa)
                f2 = pool.submit(_hold_disjoint, pb)
                self.assertTrue(f1.result(timeout=3.0))
                self.assertTrue(f2.result(timeout=3.0))

            # Reverse-order multi-path acquisition must never deadlock and must support reentrancy.
            counter = 0

            def _reverse_worker(idx: int) -> None:
                nonlocal counter
                order = [pa, pb] if idx % 2 == 0 else [pb, pa]
                for _ in range(40):
                    with klock.acquire_paths(order):
                        with klock.acquire_paths([order[0]]):
                            counter += 1

            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(_reverse_worker, i) for i in range(4)]
                for f in futs:
                    f.result(timeout=5.0)
            self.assertEqual(counter, 160)
            self.assertEqual(len(klock._locks), 0)
            self.assertEqual(len(klock._refcounts), 0)

    def test_preview_edits_unlocked_and_parallel_commit_invalidates_etag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            idx_file = root / "checkpoints_index.json"
            pa = root / "a.txt"
            pb = root / "b.txt"
            pa.write_text("init-a", encoding="utf-8")
            pb.write_text("init-b", encoding="utf-8")

            # Seed ETag cache for both files.
            sha_a = hashlib.sha256(b"init-a").hexdigest()
            sha_b = hashlib.sha256(b"init-b").hexdigest()
            execution.check_read_etag("cloud:w1", str(pa), sha_a)
            execution.check_read_etag("cloud:w2", str(pb), sha_b)
            self.assertTrue(execution.check_read_etag("cloud:w1", str(pa), sha_a))
            self.assertTrue(execution.check_read_etag("cloud:w2", str(pb), sha_b))

            # preview_edits must run WITHOUT holding mutation lock on pa, while still catching RevisionError.
            @checkpoints.serialize_edits
            def _fake_fs(action: str, path: str = "", project: str = "", allow_outside: bool = True) -> dict:
                if action == "preview_edits" and path == "raise":
                    raise checkpoints.RevisionError("revision_conflict", pa, "stale")
                return {"ok": True, "action": action, "path": path}

            holder_ready = threading.Event()
            release_holder = threading.Event()

            def _hold_write_lock() -> None:
                with checkpoints._MUTATION_LOCK.acquire_paths([pa]):
                    holder_ready.set()
                    release_holder.wait(timeout=3.0)

            t = threading.Thread(target=_hold_write_lock)
            t.start()
            try:
                self.assertTrue(holder_ready.wait(timeout=2.0))
                res = _fake_fs("preview_edits", path=str(pa), allow_outside=True)
                self.assertTrue(res["ok"])
                err_res = _fake_fs("preview_edits", path="raise", allow_outside=True)
                self.assertFalse(err_res["ok"])
                self.assertEqual(err_res["code"], "revision_conflict")
            finally:
                release_holder.set()
                t.join(timeout=2.0)

            # Concurrent commits to disjoint files keep both index entries and invalidate read ETags.
            with patch.object(checkpoints, "_CP_INDEX_FILE", idx_file):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fa = pool.submit(
                        checkpoints.commit_edit,
                        "write",
                        "demo",
                        root,
                        {pa: b"init-a"},
                        {pa: b"next-a"},
                    )
                    fb = pool.submit(
                        checkpoints.commit_edit,
                        "write",
                        "demo",
                        root,
                        {pb: b"init-b"},
                        {pb: b"next-b"},
                    )
                    cp_a = fa.result(timeout=5.0)
                    cp_b = fb.result(timeout=5.0)

                entries = json.loads(idx_file.read_text(encoding="utf-8"))
                cp_ids = {e["cp_id"] for e in entries}
                self.assertIn(cp_a, cp_ids)
                self.assertIn(cp_b, cp_ids)

            # ETag entries for both modified paths must have been invalidated.
            self.assertFalse(execution.check_read_etag("cloud:w1", str(pa), sha_a))
            self.assertFalse(execution.check_read_etag("cloud:w2", str(pb), sha_b))

    def test_multi_agent_snapshot_retention_keeps_10min_window(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            idx_file = root / "checkpoints_index.json"
            cp_root = root / ".scratch" / "checkpoints"
            cp_root.mkdir(parents=True)
            fp = root / "f.txt"
            fp.write_text("base", encoding="utf-8")

            now = time.time()
            # Create 38 recent snapshots (within 10 min) + 2 expired snapshots (> 15 min old).
            for i in range(40):
                d = cp_root / f"cp_{1000 + i}_{i:06x}"
                d.mkdir()
                (d / "meta.json").write_text(json.dumps({"cp_id": d.name}), encoding="utf-8")
                ts = (now - 900.0 - (2 - i)) if i < 2 else (now - 120.0 + i)
                os.utime(d, (ts, ts))

            with patch.object(checkpoints, "_CP_INDEX_FILE", idx_file):
                runtime.mark_multi_agent_activity("cloud:w1")
                checkpoints.commit_edit("write", "demo", root, {fp: b"base"}, {fp: b"v1"})
                remaining = sorted(d.name for d in cp_root.glob("cp_*") if d.is_dir())
                # All 38 recent + 1 new = 39 kept; the 2 expired (>10 min) beyond 35 evicted.
                self.assertEqual(len(remaining), 39)
                self.assertNotIn("cp_1000_000000", remaining)
                self.assertNotIn("cp_1001_000001", remaining)

                # Solo mode returns to existing 35-snapshot retention policy.
                runtime._LAST_MULTI_AGENT_TS = 0.0
                checkpoints.commit_edit("write", "demo", root, {fp: b"v1"}, {fp: b"v2"})
                remaining_solo = [d for d in cp_root.glob("cp_*") if d.is_dir()]
                self.assertEqual(len(remaining_solo), 35)


class TestOperationsWalAndConcurrency(unittest.TestCase):
    def test_wal_busy_timeout_migration_and_concurrent_updates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            receipt_dir = root / "receipts"
            proj_dir = root / "proj"
            proj_dir.mkdir()
            receipt_dir.mkdir()

            # Pre-create a legacy 4-column table WITHOUT agent_id to verify idempotent ALTER TABLE.
            legacy_db = receipt_dir / "operations.sqlite3"
            with sqlite3.connect(legacy_db) as conn:
                conn.execute(
                    "CREATE TABLE receipts (id TEXT PRIMARY KEY, signature TEXT NOT NULL, started INTEGER NOT NULL, result TEXT)"
                )
                conn.commit()

            with (
                patch.object(operations, "_DIRECTORY", receipt_dir),
                patch.object(operations, "_resolve_project_dir", return_value=proj_dir),
            ):
                conn = operations._connect()
                try:
                    jmode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
                    btimeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
                    self.assertEqual(jmode, "wal")
                    self.assertEqual(btimeout, 10000)
                finally:
                    conn.close()

                # Two distinct cloud agents using the same operation_id must stay isolated.
                def _run_as(ch: str, op_id: str, idx: int) -> dict:
                    tok = runtime._CHANNEL_CTX.set(ch)
                    try:
                        calls = [{"tool": "fs", "args": {"action": "list", "project": "p", "path": f"p{idx}"}}]

                        def _dispatch() -> dict:
                            time.sleep(0.01)
                            return {
                                "ok": True,
                                "executed": 1,
                                "skipped": 0,
                                "results": [{"index": 0, "tool": "fs", "result": {"ok": True}}],
                            }

                        return operations.run_once(op_id, calls, False, False, _dispatch)
                    finally:
                        runtime._CHANNEL_CTX.reset(tok)

                r_w1 = _run_as("cloud:w1", "shared-op", 1)
                r_w2 = _run_as("cloud:w2", "shared-op", 2)
                self.assertTrue(r_w1["ok"] and not r_w1["replayed"], r_w1)
                self.assertTrue(r_w2["ok"] and not r_w2["replayed"], r_w2)
                r_w1_replay = _run_as("cloud:w1", "shared-op", 1)
                self.assertTrue(r_w1_replay["ok"] and r_w1_replay["replayed"], r_w1_replay)

                # Verify agent_id column exists and stores caller agent IDs.
                with sqlite3.connect(legacy_db) as check_conn:
                    cols = {r[1] for r in check_conn.execute("PRAGMA table_info(receipts)").fetchall()}
                    self.assertIn("agent_id", cols)
                    stored_agents = {r[0] for r in check_conn.execute("SELECT agent_id FROM receipts").fetchall()}
                    self.assertIn("w1", stored_agents)
                    self.assertIn("w2", stored_agents)

                # Concurrent receipt writes across 12 threads must all persist without database-locked errors.
                with ThreadPoolExecutor(max_workers=12) as pool:
                    futs = [pool.submit(_run_as, f"cloud:worker-{i}", f"conc-op-{i}", i) for i in range(12)]
                    for f in futs:
                        res = f.result(timeout=5.0)
                        self.assertTrue(res["ok"], res)
                        self.assertNotEqual(res.get("code"), "receipt_failed")


class TestExecutionEtagSpillAndUtf8(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_etags = dict(execution._READ_ETAGS)
        execution._READ_ETAGS.clear()

    def tearDown(self) -> None:
        execution._READ_ETAGS.clear()
        execution._READ_ETAGS.update(self._orig_etags)

    def test_etag_dedup_force_invalidation_and_lru_bound(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fp = str(Path(td) / "file.py")
            sha1 = "a" * 64
            sha2 = "b" * 64

            self.assertFalse(execution.check_read_etag("cloud:w1", fp, sha1))
            self.assertTrue(execution.check_read_etag("cloud:w1", fp, sha1))
            self.assertFalse(execution.check_read_etag("cloud:w1", fp, sha1, force=True))
            self.assertTrue(execution.check_read_etag("cloud:w1", fp, sha1))

            # Caller isolation & extra_key isolation.
            self.assertFalse(execution.check_read_etag("cloud:w2", fp, sha1))
            self.assertTrue(execution.check_read_etag("cloud:w2", fp, sha1))
            self.assertFalse(execution.check_read_etag("cloud:w1", fp, sha1, extra_key="1:100"))
            self.assertTrue(execution.check_read_etag("cloud:w1", fp, sha1, extra_key="1:100"))

            # Hash update misses once, then hits.
            self.assertFalse(execution.check_read_etag("cloud:w1", fp, sha2))
            self.assertTrue(execution.check_read_etag("cloud:w1", fp, sha2))

            # Invalidation clears all callers and extra_keys for that path.
            execution.invalidate_read_etag(fp)
            self.assertFalse(execution.check_read_etag("cloud:w1", fp, sha2))
            self.assertFalse(execution.check_read_etag("cloud:w2", fp, sha1))
            self.assertFalse(execution.check_read_etag("cloud:w1", fp, sha1, extra_key="1:100"))

            # LRU cap (default >= 8192; monkeypatch small cap for deterministic eviction test).
            self.assertGreaterEqual(execution._ETAG_MAX_ENTRIES, 8192)
            execution._READ_ETAGS.clear()
            with patch.object(execution, "_ETAG_MAX_ENTRIES", 32):
                for i in range(45):
                    execution.check_read_etag("cloud:w1", f"{td}/f_{i}.txt", sha1)
                self.assertEqual(len(execution._READ_ETAGS), 32)
                self.assertFalse(execution.check_read_etag("cloud:w1", f"{td}/f_0.txt", sha1))
                self.assertTrue(execution.check_read_etag("cloud:w1", f"{td}/f_44.txt", sha1))

    def test_format_truncation_marker(self) -> None:
        self.assertEqual(
            execution.format_truncation_marker(1500, 98765, "/tmp/demo.py"),
            "[TRUNCATED: 原始 1500 行 / 98765 bytes, 完整路径 /tmp/demo.py]",
        )

    def test_utf8_multibyte_read_chunk_and_log_tail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "utf8.txt"
            doc = "Aé中文🐈🚀测试\n" * 20
            fp.write_bytes(doc.encode("utf-8"))

            for step in (1, 2, 3, 5, 7, 11):
                with self.subTest(max_bytes=step):
                    out_parts: list[str] = []
                    off = 0
                    for _ in range(len(doc) + 5):
                        res = execution.read_chunk(fp, offset_bytes=off, max_bytes=step)
                        self.assertTrue(res["ok"], res)
                        self.assertNotIn("\ufffd", res["content"])
                        out_parts.append(res["content"])
                        if res["eof"]:
                            self.assertIsNone(res["next_offset"])
                            break
                        self.assertGreater(res["next_offset"], off)
                        off = res["next_offset"]
                    self.assertEqual("".join(out_parts), doc)

            # Mid-codepoint offset aligns cleanly without U+FFFD.
            mid = execution.read_chunk(fp, offset_bytes=4, max_bytes=16)
            self.assertTrue(mid["ok"])
            self.assertNotIn("\ufffd", mid["content"])

            # read_log_tail never emits U+FFFD when byte limit lands inside multibyte UTF-8.
            for limit in (5, 6, 7, 8, 9, 10, 17, 23):
                tail = jobs.read_log_tail(fp, limit=limit)
                self.assertNotIn("\ufffd", tail)
                self.assertTrue(doc.endswith(tail), f"limit={limit}, tail={tail!r}")

    def test_concurrent_spill_output_cap_250_no_filenotfound(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td).resolve()
            scratch = proj / ".scratch"
            scratch.mkdir(parents=True)
            base_ts = time.time() - 300.0
            for i in range(245):
                f = scratch / f"spill_{1000 + i}_old.log"
                f.write_text(f"old-{i}", encoding="utf-8")
                os.utime(f, (base_ts + i, base_ts + i))

            def _writer(tid: int) -> list[str]:
                return [execution._spill_output(f"payload-{tid}-{j}", proj, tag=f"t{tid}") for j in range(5)]

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = [p for batch in pool.map(_writer, range(8)) for p in batch]

            self.assertEqual(len(results), 40)
            self.assertTrue(all(r.startswith(".scratch/spill_") for r in results), results)
            remaining = list(scratch.glob("spill_*.log"))
            self.assertEqual(len(remaining), 250)


class TestJobsRegistryConcurrency(unittest.TestCase):
    def test_concurrent_registry_saves_use_unique_tmp_and_remain_valid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg_file = Path(td) / "bg_registry.json"
            orig_bg = dict(runtime._BG)
            runtime._BG.clear()
            try:
                with (
                    patch.object(jobs, "_BG_REGISTRY_FILE", reg_file),
                    patch.object(jobs, "_bg_is_running", return_value=True),
                    patch.object(jobs, "_process_start", return_value="Mon Jan  1 00:00:00 2026"),
                ):
                    def _worker(tid: int) -> None:
                        for i in range(8):
                            k = f"job_{tid}_{i}"
                            with jobs._BG_REG_LOCK:
                                runtime._BG[k] = {
                                    "proc": None,
                                    "recovered_pid": 10000 + tid * 100 + i,
                                    "process_start": "Mon Jan  1 00:00:00 2026",
                                    "display_name": k,
                                    "cmd": "echo ok",
                                    "project": "demo",
                                    "proj_dir": td,
                                    "started_at": time.time(),
                                }
                            inst = jobs.job_instance(runtime._BG[k])
                            found_k, _ = jobs.find_running_instance(inst)
                            self.assertEqual(found_k, k)
                            lk_k, _, err = jobs._lookup_bg_entry(k, Path(td), allow_outside=False)
                            self.assertIsNone(err)
                            self.assertEqual(lk_k, k)
                            jobs._save_bg_registry()

                    with ThreadPoolExecutor(max_workers=6) as pool:
                        futs = [pool.submit(_worker, t) for t in range(6)]
                        for f in futs:
                            f.result(timeout=5.0)

                    data = json.loads(reg_file.read_text(encoding="utf-8"))
                    self.assertEqual(len(data), 48)
                    leftover_tmps = list(Path(td).glob("*.tmp"))
                    self.assertEqual(leftover_tmps, [])
            finally:
                runtime._BG.clear()
                runtime._BG.update(orig_bg)


class TestWorkspaceNonDestructiveEvents(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_events = {k: list(v) for k, v in workspace._PROJECT_EVENTS.items()}
        self._orig_cursors = dict(workspace._EVENT_CURSORS)
        workspace._PROJECT_EVENTS.clear()
        workspace._EVENT_CURSORS.clear()

    def tearDown(self) -> None:
        workspace._PROJECT_EVENTS.clear()
        workspace._PROJECT_EVENTS.update(self._orig_events)
        workspace._EVENT_CURSORS.clear()
        workspace._EVENT_CURSORS.update(self._orig_cursors)

    def test_per_caller_cursors_and_ring_buffer_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td).resolve()
            pkey = workspace._proj_event_key(pdir)

            workspace._push_project_event(pkey, "bg_job_finished", "job-1 done")
            workspace._push_project_event(pkey, "bg_job_finished", "job-2 done")

            ev_w1 = workspace._drain_project_events(pdir, False, caller="cloud:w1")
            self.assertEqual([e["summary"] for e in ev_w1], ["job-1 done", "job-2 done"])
            self.assertGreater(ev_w1[1]["id"], ev_w1[0]["id"])
            # Second drain for w1 yields nothing.
            self.assertEqual(workspace._drain_project_events(pdir, False, caller="cloud:w1"), [])

            # w2 still receives both events (non-destructive).
            ev_w2 = workspace._drain_project_events(pdir, False, caller="cloud:w2")
            self.assertEqual([e["summary"] for e in ev_w2], ["job-1 done", "job-2 done"])
            self.assertEqual(workspace._drain_project_events(pdir, False, caller="cloud:w2"), [])

            # Pushing a third event delivers ONLY event 3 to both w1 and w2, while solo local sees all 3.
            workspace._push_project_event(pkey, "bg_job_finished", "job-3 done")
            self.assertEqual(
                [e["summary"] for e in workspace._drain_project_events(pdir, False, caller="cloud:w1")],
                ["job-3 done"],
            )
            self.assertEqual(
                [e["summary"] for e in workspace._drain_project_events(pdir, False, caller="cloud:w2")],
                ["job-3 done"],
            )

            tok_loc = runtime._CHANNEL_CTX.set("local")
            try:
                ev_loc = workspace._drain_project_events(pdir, False)
                self.assertEqual([e["summary"] for e in ev_loc], ["job-1 done", "job-2 done", "job-3 done"])
                self.assertEqual(workspace._drain_project_events(pdir, False), [])
            finally:
                runtime._CHANNEL_CTX.reset(tok_loc)

            # Ring buffer caps stored events at _EVENT_RING_CAP (monkeypatched small cap for deterministic test).
            self.assertGreaterEqual(workspace._EVENT_RING_CAP, 256)
            with patch.object(workspace, "_EVENT_RING_CAP", 12):
                for i in range(20):
                    workspace._push_project_event(pkey, "tick", f"tick-{i}")
                self.assertEqual(len(workspace._PROJECT_EVENTS[pkey]), 12)
                self.assertEqual(workspace._PROJECT_EVENTS[pkey][0]["summary"], "tick-8")
                self.assertEqual(workspace._PROJECT_EVENTS[pkey][-1]["summary"], "tick-19")

            # Concurrent producers + consumers never fail or lose monotonicity.
            def _drain_loop(cid: str) -> list[int]:
                seen: list[int] = []
                for _ in range(15):
                    for ev in workspace._drain_project_events(pdir, False, caller=cid):
                        seen.append(int(ev["id"]))
                    time.sleep(0.002)
                return seen

            def _push_loop() -> None:
                for i in range(20):
                    workspace._push_project_event(pkey, "conc", f"c-{i}")
                    time.sleep(0.001)

            with ThreadPoolExecutor(max_workers=4) as pool:
                pf = pool.submit(_push_loop)
                c1 = pool.submit(_drain_loop, "cloud:c1")
                c2 = pool.submit(_drain_loop, "cloud:c2")
                pf.result(timeout=5.0)
                s1 = c1.result(timeout=5.0)
                s2 = c2.result(timeout=5.0)
            self.assertEqual(s1, sorted(s1))
            self.assertEqual(s2, sorted(s2))
            self.assertEqual(len(s1), len(set(s1)))
            self.assertEqual(len(s2), len(set(s2)))


class TestAuditLogTestIsolation(unittest.TestCase):
    def test_unittest_redirects_audit_away_from_prod_and_honors_overrides(self) -> None:
        import subprocess

        prod_path = (Path(tempfile.gettempdir() if os.name == "nt" else "/tmp") / "fast-host-mcp-audit.jsonl").resolve()
        expected_test_path = (
            Path(tempfile.gettempdir()) / f"fast-host-mcp-test-{os.getpid()}" / "audit.jsonl"
        ).resolve()

        # Under unittest with no FAST_HOST_RUNTIME_DIR / FAST_HOST_AUDIT_LOG, must redirect to PID-scoped test path.
        with patch.dict(os.environ, {"FAST_HOST_RUNTIME_DIR": "", "FAST_HOST_AUDIT_LOG": ""}, clear=False):
            resolved = runtime.get_audit_log_path().resolve()
            self.assertEqual(resolved, expected_test_path)
            self.assertNotEqual(resolved, prod_path)
            audit._audit("test.isolation_probe", "should not touch prod")
            self.assertTrue(resolved.is_file())
            self.assertIn("isolation_probe", resolved.read_text(encoding="utf-8"))

        # Explicit FAST_HOST_AUDIT_LOG env override wins even in test mode.
        with tempfile.TemporaryDirectory() as td:
            custom_env = Path(td) / "explicit_audit.jsonl"
            with patch.dict(
                os.environ,
                {"FAST_HOST_RUNTIME_DIR": "", "FAST_HOST_AUDIT_LOG": str(custom_env)},
                clear=False,
            ):
                self.assertEqual(runtime.get_audit_log_path().resolve(), custom_env.resolve())
                audit._audit("test.explicit_env", "ok")
                self.assertTrue(custom_env.is_file())

            # Explicit runtime.AUDIT_LOG monkeypatch override wins too.
            custom_patch = Path(td) / "patched_audit.jsonl"
            with (
                patch.dict(os.environ, {"FAST_HOST_RUNTIME_DIR": "", "FAST_HOST_AUDIT_LOG": ""}, clear=False),
                patch.object(runtime, "AUDIT_LOG", custom_patch),
            ):
                self.assertEqual(runtime.get_audit_log_path().resolve(), custom_patch.resolve())
                audit._audit("test.patched_var", "ok")
                self.assertTrue(custom_patch.is_file())

        # Clean subprocess checks: production mode vs PYTEST_CURRENT_TEST / FAST_HOST_TEST_MODE=1.
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"FAST_HOST_RUNTIME_DIR", "FAST_HOST_AUDIT_LOG", "PYTEST_CURRENT_TEST", "FAST_HOST_TEST_MODE"}
        }
        code = "import core.runtime as r; print(r.get_audit_log_path())"
        p_prod = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(_REPO_ROOT),
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(Path(p_prod.stdout.strip()).resolve(), prod_path)

        for flag_env in ({"FAST_HOST_TEST_MODE": "1"}, {"PYTEST_CURRENT_TEST": "tests/test_x.py::test_y"}):
            p_tst = subprocess.run(
                [sys.executable, "-c", code],
                cwd=str(_REPO_ROOT),
                env={**base_env, **flag_env},
                capture_output=True,
                text=True,
                check=True,
            )
            tst_path = Path(p_tst.stdout.strip()).resolve()
            self.assertNotEqual(tst_path, prod_path)
            self.assertIn("fast-host-mcp-test-", str(tst_path))


class TestProjectFenceVenvSymlinksAndSeatbelt(unittest.TestCase):
    def test_trusted_venv_and_node_bin_symlinks_allowed_but_escapes_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            proj = base / "demo-proj"
            other = base / "other-proj"
            (proj / ".venv" / "bin").mkdir(parents=True)
            (proj / ".work" / "venv" / "bin").mkdir(parents=True)
            (proj / "venv" / "bin").mkdir(parents=True)
            (proj / "node_modules" / ".bin").mkdir(parents=True)
            (proj / "src").mkdir(parents=True)
            other.mkdir(parents=True)
            secret = other / "secret.txt"
            secret.write_text("top-secret", encoding="utf-8")

            # Fake uv runtime under patched Path.home()/.local/share/uv
            uv_py = Path.home() / ".local" / "share" / "uv" / "python" / "cpython-3.12" / "bin" / "python3.12"
            uv_py.parent.mkdir(parents=True, exist_ok=True)
            uv_py.write_text("#!/bin/sh\n", encoding="utf-8")

            sys_target = Path("/usr/bin/env") if Path("/usr/bin/env").exists() else uv_py

            s_dotvenv = proj / ".venv" / "bin" / "python"
            s_workvenv = proj / ".work" / "venv" / "bin" / "python3"
            s_venv = proj / "venv" / "bin" / "python"
            s_nodebin = proj / "node_modules" / ".bin" / "tool"
            s_bad_venv = proj / ".venv" / "bin" / "escape"
            s_bad_src = proj / "src" / "sneaky"

            s_dotvenv.symlink_to(uv_py)
            s_workvenv.symlink_to(sys_target)
            s_venv.symlink_to(sys_target)
            s_nodebin.symlink_to(sys_target)
            s_bad_venv.symlink_to(secret)
            s_bad_src.symlink_to(sys_target)

            # All 4 trusted runtime symlinks pass BOTH _resolve_scoped_path + _check_project_fence and direct fence check.
            for rel, direct in (
                (".venv/bin/python", s_dotvenv),
                (".work/venv/bin/python3", s_workvenv),
                ("venv/bin/python", s_venv),
                ("node_modules/.bin/tool", s_nodebin),
            ):
                with self.subTest(rel=rel):
                    scoped = workspace._resolve_scoped_path(rel, proj)
                    self.assertIsNone(permissions._check_project_fence(scoped, "demo-proj", proj, False))
                    self.assertIsNone(permissions._check_project_fence(direct, "demo-proj", proj, False))

            # Untrusted symlink inside .venv -> external project MUST still be blocked.
            bad_scoped = workspace._resolve_scoped_path(".venv/bin/escape", proj)
            err1 = permissions._check_project_fence(bad_scoped, "demo-proj", proj, False)
            self.assertIsNotNone(err1)
            self.assertEqual(err1["code"], "project_scope_fence")
            err1_direct = permissions._check_project_fence(s_bad_venv, "demo-proj", proj, False)
            self.assertIsNotNone(err1_direct)
            self.assertEqual(err1_direct["code"], "project_scope_fence")

            # Symlink outside .venv/venv/node_modules/.bin pointing to /usr/bin MUST still be blocked.
            bad_src_scoped = workspace._resolve_scoped_path("src/sneaky", proj)
            err2 = permissions._check_project_fence(bad_src_scoped, "demo-proj", proj, False)
            self.assertIsNotNone(err2)
            self.assertEqual(err2["code"], "project_scope_fence")

    def test_seatbelt_allows_pidinfo_and_compiler_caches_and_standalone_flag(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            proj = Path(td).resolve() / "sb-proj"
            proj.mkdir()
            profile = permissions._build_project_seatbelt(proj)
            self.assertIn("(allow process-info-pidinfo)", profile)
            self.assertIn('(subpath "/var/folders")', profile)
            self.assertIn('(subpath "/private/var/folders")', profile)
            self.assertIn("Library/Caches/org.swift.swiftpm", profile)
            self.assertIn("Library/Developer", profile)

            if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
                r = subprocess.run(
                    ["/usr/bin/sandbox-exec", "-p", profile, "/bin/echo", "sandbox-ok"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.strip(), "sandbox-ok")

                # Wave B2: sensitive directories (~/.ssh, ~/Downloads, ~/.aws, ~/.gnupg, Keychains)
                # and startup files (~/.zshrc, ~/.gitconfig) are protected inside project Seatbelt.
                # Use a fake HOME outside /var/folders (matching real /Users/* HOME vs /var/folders cache allow-rule).
                with tempfile.TemporaryDirectory(dir="/tmp", prefix="fhm-sb-home-") as sb_td:
                    fake_home = Path(sb_td).resolve()
                    sb_proj = fake_home / "sb-proj"
                    sb_proj.mkdir()
                    with patch.dict(os.environ, {"HOME": str(fake_home)}, clear=False):
                        sb_profile = permissions._build_project_seatbelt(sb_proj)
                    for rel_dir in (".ssh", "Downloads", ".aws", ".gnupg", "Library/Keychains"):
                        self.assertIn(str((fake_home / rel_dir).resolve()), sb_profile)
                    for rel_rc in (".zshrc", ".gitconfig"):
                        self.assertIn(str((fake_home / rel_rc).resolve()), sb_profile)

                    ssh_dir = fake_home / ".ssh"
                    ssh_dir.mkdir(parents=True, exist_ok=True)
                    ssh_key = ssh_dir / "id_ed25519_test"
                    ssh_key.write_text("PRIVATE_KEY_MATERIAL", encoding="utf-8")
                    dl_dir = fake_home / "Downloads"
                    dl_dir.mkdir(parents=True, exist_ok=True)
                    dl_file = dl_dir / "private_dl.txt"
                    dl_file.write_text("DOWNLOAD_SECRET", encoding="utf-8")
                    zshrc = fake_home / ".zshrc"
                    zshrc.write_text("# orig\n", encoding="utf-8")

                    # Reading ~/.ssh and ~/Downloads MUST be denied by sandbox-exec
                    r_ssh = subprocess.run(
                        ["/usr/bin/sandbox-exec", "-p", sb_profile, "/bin/cat", str(ssh_key)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertNotEqual(r_ssh.returncode, 0)
                    self.assertNotIn("PRIVATE_KEY_MATERIAL", r_ssh.stdout)

                    r_dl = subprocess.run(
                        ["/usr/bin/sandbox-exec", "-p", sb_profile, "/bin/cat", str(dl_file)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertNotEqual(r_dl.returncode, 0)
                    self.assertNotIn("DOWNLOAD_SECRET", r_dl.stdout)

                    # Writing ~/.zshrc MUST be denied by sandbox-exec, while project dir R/W works
                    r_rc = subprocess.run(
                        ["/usr/bin/sandbox-exec", "-p", sb_profile, "/bin/sh", "-c", f'echo pwn >> "{zshrc}"'],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertNotEqual(r_rc.returncode, 0)
                    self.assertEqual(zshrc.read_text(encoding="utf-8"), "# orig\n")

                    r_proj = subprocess.run(
                        ["/usr/bin/sandbox-exec", "-p", sb_profile, "/bin/sh", "-c", f'echo ok > "{sb_proj}/ok.txt" && cat "{sb_proj}/ok.txt"'],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(r_proj.returncode, 0, r_proj.stderr)
                    self.assertEqual(r_proj.stdout.strip(), "ok")

        # allow_standalone=True permits empty project without active project; default remains project_required.
        with patch.object(permissions, "get_active_project", return_value=None):
            pdir_s, err_s = permissions._require_project_or_outside("", allow_outside=False, allow_standalone=True)
            self.assertIsNone(pdir_s)
            self.assertIsNone(err_s)
            _, err_def = permissions._require_project_or_outside("", allow_outside=False)
            self.assertIsNotNone(err_def)
            self.assertEqual(err_def["code"], "project_required")


class TestGracefulNonGitOps(unittest.TestCase):
    def test_non_git_directory_returns_friendly_ok_payload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plain = Path(td).resolve() / "not-a-repo"
            plain.mkdir()
            (plain / "hello.txt").write_text("hi\n", encoding="utf-8")

            for sub in ("status", "diff_stat", "diff", "log", "branches", "worktrees"):
                with self.subTest(sub=sub):
                    res = git_ops.run_git(plain, sub)
                    self.assertTrue(res["ok"], res)
                    self.assertFalse(res["is_git_repo"])
                    self.assertEqual(res["note"], "Not a git repository")
                    self.assertEqual(res["sub"], sub)

            # Security/validation guards still fail cleanly on non-git dirs.
            self.assertEqual(git_ops.run_git(plain, "push")["code"], "invalid_git_subcommand")
            self.assertEqual(git_ops.run_git(plain, "diff", target="--output=/tmp/x")["code"], "invalid_git_target")
            self.assertEqual(git_ops.run_git(plain, "diff", path="../../etc/passwd")["code"], "path_outside_project")


class TestCodeintelRedosAndCache(unittest.TestCase):
    def setUp(self) -> None:
        with codeintel._DISCOVER_CACHE_LOCK:
            codeintel._DISCOVER_CACHE.clear()
            codeintel._DISCOVER_INFLIGHT.clear()

    def test_regex_extractors_skip_overlong_lines_fast(self) -> None:
        huge_swift = ("public static " * 400) + "func huge() {}\npublic func realSwift(x: Int) -> Bool {\n}\n"
        huge_java = (
            "public class Demo {\n"
            + ("    " + "public static " * 400 + "void huge() {}\n")
            + "    public static int realJava(int a) {\n    }\n}\n"
        )
        huge_cpp = ("const unsigned " * 400) + "int huge() {\nint realCpp(int x) {\n}\n"

        t0 = time.perf_counter()
        s_syms = codeintel._extract_swift(huge_swift, 50)
        j_syms = codeintel._extract_cs_java_kt(huge_java, 50)
        c_syms = codeintel._extract_c_cpp(huge_cpp, 50)
        elapsed = time.perf_counter() - t0

        self.assertLess(elapsed, 0.5)
        self.assertEqual([s["name"] for s in s_syms], ["realSwift"])
        self.assertEqual([s["name"] for s in j_syms], ["Demo", "Demo.realJava"])
        self.assertEqual([s["name"] for s in c_syms], ["realCpp"])

    def test_discover_files_5s_singleflight_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            calls = 0
            calls_lock = threading.Lock()

            def _slow_uncached(proj_dir: Path, scan_root: Path) -> list[str]:
                nonlocal calls
                with calls_lock:
                    calls += 1
                time.sleep(0.04)
                return ["a.py"]

            with patch.object(codeintel, "_discover_files_uncached", side_effect=_slow_uncached):
                with ThreadPoolExecutor(max_workers=10) as pool:
                    results = list(pool.map(lambda _: codeintel._discover_files(root, root), range(10)))
                self.assertEqual(calls, 1)
                self.assertTrue(all(r == ["a.py"] for r in results))

                # Immediate follow-up within 5s TTL hits cache (still 1 scan).
                self.assertEqual(codeintel._discover_files(root, root), ["a.py"])
                self.assertEqual(calls, 1)

                # Expire TTL -> triggers fresh scan.
                key = codeintel._discover_cache_key(root, root)
                with codeintel._DISCOVER_CACHE_LOCK:
                    codeintel._DISCOVER_CACHE[key] = (time.monotonic() - 10.0, ["a.py"])
                self.assertEqual(codeintel._discover_files(root, root), ["a.py"])
                self.assertEqual(calls, 2)


class TestMemorySpillSplitAndCompaction(unittest.TestCase):
    def test_spill_uses_dedicated_db_and_compact_preserves_permanent_tables(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            mem_db = base / "memory_index.db"
            rt_dir = base / "rt"
            with patch.dict(
                os.environ,
                {"FAST_HOST_MEMORY_DB": str(mem_db), "FAST_HOST_RUNTIME_DIR": str(rt_dir)},
                clear=False,
            ):
                os.environ.pop("FAST_HOST_SPILL_DB", None)
                spill_db = memory.get_spill_db_path().resolve()
                self.assertEqual(spill_db, (rt_dir / "fast-host-mcp-logs" / "spill_index.db").resolve())

                # Spill indexing & search go strictly to spill_index.db, NOT memory_index.db.
                cnt = memory.index_spill_output(
                    "spill_test_1",
                    "/tmp/spill_test_1.log",
                    "line1 alpha\nline2 UNIQUE_SPILL_TOKEN_42\nline3 omega\n",
                    project="demo-proj",
                )
                self.assertGreaterEqual(cnt, 1)
                self.assertTrue(spill_db.is_file())
                hit = memory.search_spill_output("UNIQUE_SPILL_TOKEN_42", out_id="spill_test_1", project="demo-proj")
                self.assertTrue(hit["ok"])
                self.assertEqual(hit["total"], 1)
                self.assertIn("UNIQUE_SPILL_TOKEN_42", hit["matches"][0]["snippet"])

                # Seed permanent tables + legacy spill_chunks bloat inside memory_index.db.
                memory.record_memory("demo-proj", "permanent note alpha", tags="core")
                with memory._MEM_LOCK:
                    conn = memory._connect()
                    try:
                        projects._ensure_conv_projects_table(conn)
                        now = time.time()
                        conn.execute(
                            "INSERT INTO projects_registry(slug, root_path, source, created_epoch) VALUES (?, ?, 'workspace', ?)",
                            ("demo-proj", str(base / "demo-proj"), now),
                        )
                        conn.execute(
                            "INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, is_deleted) VALUES ('c_1', 'demo-proj', ?, 0)",
                            (now,),
                        )
                        conn.execute(
                            "INSERT INTO conv_catalog(conv_id, title, updated_epoch, is_deleted) VALUES ('c_1', 'Demo', ?, 0)",
                            (now,),
                        )
                        conn.execute(
                            "INSERT INTO project_todos(project, title, created_epoch, updated_epoch) VALUES ('demo-proj', 't1', ?, ?)",
                            (now, now),
                        )
                        conn.execute(
                            "INSERT OR REPLACE INTO workspace_state(key, value, updated_epoch) VALUES ('active_project', 'demo-proj', ?)",
                            (now,),
                        )
                        # Inject legacy spill_chunks + spill_chunks_fts bloat (~400KB).
                        conn.executescript(
                            """
                            CREATE TABLE IF NOT EXISTS spill_chunks (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                out_id TEXT, body TEXT
                            );
                            CREATE VIRTUAL TABLE IF NOT EXISTS spill_chunks_fts USING fts5(search_body);
                            """
                        )
                        blob = "legacy_spill_payload " * 200
                        for i in range(60):
                            conn.execute("INSERT INTO spill_chunks(out_id, body) VALUES (?, ?)", (f"old_{i}", blob))
                            conn.execute("INSERT INTO spill_chunks_fts(search_body) VALUES (?)", (blob,))
                        conn.commit()
                    finally:
                        conn.close()

                comp = memory.compact_memory_db(mem_db)
                self.assertTrue(comp["ok"], comp)
                self.assertLess(comp["after_bytes"], comp["before_bytes"])
                self.assertEqual(comp["auto_vacuum"], 2)
                self.assertEqual(comp["table_counts"]["memory_entries"], 1)
                self.assertEqual(comp["table_counts"]["projects_registry"], 1)
                self.assertEqual(comp["table_counts"]["conv_projects"], 1)
                self.assertEqual(comp["table_counts"]["conv_catalog"], 1)
                self.assertEqual(comp["table_counts"]["project_todos"], 1)
                self.assertEqual(comp["table_counts"]["workspace_state"], 1)

                with sqlite3.connect(str(mem_db)) as verify_conn:
                    tbls = {r[0] for r in verify_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    self.assertNotIn("spill_chunks", tbls)
                    self.assertNotIn("spill_chunks_fts", tbls)


class TestArchiveStaleWorkspaceProjects(unittest.TestCase):
    def test_archives_only_stale_unpinned_unbound_workspace_rows_db_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            mem_db = base / "archive_test.db"
            stale_dir = base / "stale-zero"
            stale_dir.mkdir()
            (stale_dir / "keep_me.txt").write_text("never delete disk files", encoding="utf-8")

            with patch.dict(os.environ, {"FAST_HOST_MEMORY_DB": str(mem_db)}, clear=False):
                now = time.time()
                old = now - 10 * 86400.0
                recent = now - 1 * 86400.0
                with memory._MEM_LOCK:
                    conn = memory._connect()
                    try:
                        projects._ensure_conv_projects_table(conn)
                        seed = [
                            ("stale-zero", str(stale_dir), "workspace", 0, 0, 0.0),
                            ("stale-old", str(base / "stale-old"), "workspace", 0, 0, old),
                            ("stale-deleted-conv", str(base / "stale-del"), "workspace", 0, 0, old),
                            ("stale-bound", str(base / "stale-bound"), "workspace", 0, 0, 0.0),
                            ("stale-pinned", str(base / "stale-pinned"), "workspace", 1, 0, 0.0),
                            ("recent-ws", str(base / "recent-ws"), "workspace", 0, 0, recent),
                            ("stale-ext", str(base / "stale-ext"), "external", 0, 0, 0.0),
                            ("active-ws", str(base / "active-ws"), "workspace", 0, 0, 0.0),
                        ]
                        for slug, rp, src, pinned, archived, last_ep in seed:
                            conn.execute(
                                """
                                INSERT INTO projects_registry(
                                    slug, root_path, source, pinned, archived, last_used_epoch, created_epoch
                                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                """,
                                (slug, rp, src, pinned, archived, last_ep, now),
                            )
                        conn.execute(
                            "INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, is_deleted) VALUES ('c_live', 'stale-bound', ?, 0)",
                            (now,),
                        )
                        conn.execute(
                            "INSERT INTO conv_projects(conv_id, project_slug, updated_epoch, is_deleted) VALUES ('c_dead', 'stale-deleted-conv', ?, 1)",
                            (now,),
                        )
                        conn.execute(
                            "INSERT OR REPLACE INTO workspace_state(key, value, updated_epoch) VALUES ('active_project', 'active-ws', ?)",
                            (now,),
                        )
                        conn.commit()
                    finally:
                        conn.close()

                res1 = projects.archive_stale_workspace_projects(max_age_days=7)
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["archived_count"], 3)
                self.assertEqual(sorted(res1["archived_slugs"]), ["stale-deleted-conv", "stale-old", "stale-zero"])
                # Disk files MUST remain untouched.
                self.assertTrue((stale_dir / "keep_me.txt").is_file())

                # Verify protected rows remain archived=0.
                with sqlite3.connect(str(mem_db)) as conn:
                    states = {
                        r[0]: int(r[1])
                        for r in conn.execute("SELECT slug, archived FROM projects_registry").fetchall()
                    }
                for slug in ("stale-zero", "stale-old", "stale-deleted-conv"):
                    self.assertEqual(states[slug], 1, slug)
                for slug in ("stale-bound", "stale-pinned", "recent-ws", "stale-ext", "active-ws"):
                    self.assertEqual(states[slug], 0, slug)

                # Idempotent second run.
                res2 = projects.archive_stale_workspace_projects(max_age_days=7)
                self.assertEqual(res2["archived_count"], 0)


class TestWaveBCoreRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_events = {k: list(v) for k, v in workspace._PROJECT_EVENTS.items()}
        self._orig_cursors = workspace.OrderedDict(workspace._EVENT_CURSORS)
        self._orig_audit_ts = workspace.OrderedDict(workspace._EVENT_AUDIT_LAST_TS)
        workspace._PROJECT_EVENTS.clear()
        workspace._EVENT_CURSORS.clear()
        workspace._EVENT_AUDIT_LAST_TS.clear()

    def tearDown(self) -> None:
        workspace._PROJECT_EVENTS.clear()
        workspace._PROJECT_EVENTS.update(self._orig_events)
        workspace._EVENT_CURSORS.clear()
        workspace._EVENT_CURSORS.update(self._orig_cursors)
        workspace._EVENT_AUDIT_LAST_TS.clear()
        workspace._EVENT_AUDIT_LAST_TS.update(self._orig_audit_ts)

    def test_push_project_event_default_non_audit_and_throttle_window(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audit_file = Path(td) / "ev_audit.jsonl"
            pdir = Path(td).resolve() / "proj"
            pdir.mkdir()
            pkey = workspace._proj_event_key(pdir)
            with patch.dict(os.environ, {"FAST_HOST_AUDIT_LOG": str(audit_file)}, clear=False):
                # Default audit=False MUST NOT write to audit.jsonl
                workspace._push_project_event(pkey, "routine_ping", "silent event")
                self.assertFalse(audit_file.exists())

                # Opt-in audit=True writes once, then throttles repeats within window
                with patch.object(workspace, "_EVENT_AUDIT_THROTTLE_SEC", 60.0):
                    workspace._push_project_event(pkey, "active_project_changed", "first", audit=True)
                    workspace._push_project_event(pkey, "active_project_changed", "second-throttled", audit=True)
                    workspace._push_project_event(pkey, "bg_job_finished", "other-kind-allowed", audit=True)

                lines = [json.loads(ln) for ln in audit_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual([r["op"] for r in lines], ["event.active_project_changed", "event.bg_job_finished"])
                self.assertIn("first", lines[0]["detail"])

    def test_audit_records_emit_top_level_agent_id_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audit_file = Path(td) / "agent_audit.jsonl"
            with patch.dict(os.environ, {"FAST_HOST_AUDIT_LOG": str(audit_file)}, clear=False):
                tok_c = runtime._CHANNEL_CTX.set("cloud:agent-alpha")
                try:
                    audit._audit("test.agent", "hello agent")
                finally:
                    runtime._CHANNEL_CTX.reset(tok_c)

                tok_l = runtime._CHANNEL_CTX.set("local")
                try:
                    audit._audit("test.local", "hello local")
                finally:
                    runtime._CHANNEL_CTX.reset(tok_l)

            recs = [json.loads(ln) for ln in audit_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(recs), 2)
            self.assertEqual(recs[0].get("agent_id"), "agent-alpha")
            self.assertEqual(recs[0].get("channel"), "cloud:agent-alpha")
            self.assertNotIn("agent_id", recs[1])

    def test_sqlite_synchronous_normal_on_second_connection_both_dbs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            mem_db = base / "mem_sync.db"
            spill_db = base / "spill_sync.db"
            with patch.dict(
                os.environ,
                {"FAST_HOST_MEMORY_DB": str(mem_db), "FAST_HOST_SPILL_DB": str(spill_db)},
                clear=False,
            ):
                # Open 1st (initializes schema & caches in _INITIALIZED_DBS) and 2nd (cached fast-path)
                for _conn_fn in (memory._connect, memory._connect_spill):
                    c1 = _conn_fn()
                    try:
                        sync1 = int(c1.execute("PRAGMA synchronous;").fetchone()[0])
                    finally:
                        c1.close()
                    c2 = _conn_fn()
                    try:
                        sync2 = int(c2.execute("PRAGMA synchronous;").fetchone()[0])
                    finally:
                        c2.close()
                    # SQLite PRAGMA synchronous: 0=OFF, 1=NORMAL, 2=FULL
                    self.assertEqual(sync1, 1)
                    self.assertEqual(sync2, 1)

    def test_register_workspace_dir_rejects_temp_by_default_and_clean_conv_title(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            mem_db = base / "reg_temp.db"
            tmp_proj = base / "fake-temp-proj"
            tmp_proj.mkdir()
            with patch.dict(os.environ, {"FAST_HOST_MEMORY_DB": str(mem_db)}, clear=False):
                # Default allow_temp=False MUST reject temp directory
                projects.register_workspace_dir(tmp_proj, "fake-temp-proj")
                with memory._MEM_LOCK:
                    c = memory._connect()
                    try:
                        projects._ensure_conv_projects_table(c)
                        rows_before = c.execute(
                            "SELECT slug FROM projects_registry WHERE slug = 'fake-temp-proj'"
                        ).fetchall()
                    finally:
                        c.close()
                self.assertEqual(rows_before, [])

                # Explicit allow_temp=True registers cleanly
                projects.register_workspace_dir(tmp_proj, "fake-temp-proj", allow_temp=True)
                with memory._MEM_LOCK:
                    c = memory._connect()
                    try:
                        rows_after = c.execute(
                            "SELECT slug FROM projects_registry WHERE slug = 'fake-temp-proj'"
                        ).fetchall()
                    finally:
                        c.close()
                self.assertEqual([r[0] for r in rows_after], ["fake-temp-proj"])

        # _clean_conv_title strips @host/@Online/@win-host and [Project: ...] / [Swarm: ...] prefixes
        self.assertEqual(
            projects._clean_conv_title("@host [Project: fast-host-mcp | dir: /tmp/x] Fix SQLite sync"),
            "Fix SQLite sync",
        )
        self.assertEqual(
            projects._clean_conv_title("@Online [Project: demo] [Swarm: worker-1] Audit gateway"),
            "Audit gateway",
        )
        self.assertEqual(
            projects._clean_conv_title("@win-host check ports"),
            "check ports",
        )

    def test_event_cursors_lru_and_events_truncated_marker_and_checkpoints_lru(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td).resolve() / "evproj"
            pdir.mkdir()
            pkey = workspace._proj_event_key(pdir)

            # 1. _EVENT_CURSORS LRU move_to_end keeps active agent, evicts oldest idle agent
            self.assertGreaterEqual(workspace._EVENT_CURSOR_MAX, 2048)
            with patch.object(workspace, "_EVENT_CURSOR_MAX", 3):
                workspace._push_project_event(pkey, "ping", "e1")
                workspace._drain_project_events(pdir, False, caller="cloud:a1")
                workspace._drain_project_events(pdir, False, caller="cloud:a2")
                workspace._drain_project_events(pdir, False, caller="cloud:a3")
                # Touch a1 again -> moves a1 to MRU; a2 becomes LRU
                workspace._drain_project_events(pdir, False, caller="cloud:a1")
                # Adding a4 evicts a2, keeping a1, a3, a4
                workspace._drain_project_events(pdir, False, caller="cloud:a4")
                remaining_callers = [ck[0] for ck in workspace._EVENT_CURSORS.keys()]
                self.assertEqual(remaining_callers, ["cloud:a3", "cloud:a1", "cloud:a4"])

            # 2. Slow consumer falling behind ring cap receives events_truncated marker first
            with patch.object(workspace, "_EVENT_RING_CAP", 4):
                workspace._PROJECT_EVENTS.clear()
                workspace._EVENT_CURSORS.clear()
                workspace._push_project_event(pkey, "tick", "t0")
                first_batch = workspace._drain_project_events(pdir, False, caller="cloud:slow")
                self.assertEqual(len(first_batch), 1)
                last_seen = first_batch[0]["id"]
                for i in range(1, 8):
                    workspace._push_project_event(pkey, "tick", f"t{i}")
                drained = workspace._drain_project_events(pdir, False, caller="cloud:slow")
                self.assertGreaterEqual(len(drained), 5)
                self.assertEqual(drained[0]["kind"], "events_truncated")
                self.assertEqual(drained[0]["last_seen_id"], last_seen)
                self.assertGreater(drained[0]["dropped_count"], 0)
                self.assertEqual([e["summary"] for e in drained[1:]], ["t4", "t5", "t6", "t7"])

            # 3. core/checkpoints.py _SEEN_VERSIONS bounded OrderedDict LRU cap
            self.assertGreaterEqual(checkpoints._SEEN_VERSIONS_MAX, 8192)
            orig_seen = checkpoints.OrderedDict(checkpoints._SEEN_VERSIONS)
            try:
                checkpoints._SEEN_VERSIONS.clear()
                fpaths = [pdir / f"cp_{i}.txt" for i in range(4)]
                for i, fp in enumerate(fpaths):
                    fp.write_text(f"body-{i}", encoding="utf-8")
                with patch.object(checkpoints, "_SEEN_VERSIONS_MAX", 3):
                    tok = runtime._CHANNEL_CTX.set("cloud:cp-agent")
                    try:
                        checkpoints._record_agent_seen(fpaths[0])
                        checkpoints._record_agent_seen(fpaths[1])
                        checkpoints._record_agent_seen(fpaths[2])
                        # Refresh fpaths[0] -> fpaths[1] becomes LRU
                        checkpoints._record_agent_seen(fpaths[0])
                        checkpoints._record_agent_seen(fpaths[3])
                    finally:
                        runtime._CHANNEL_CTX.reset(tok)
                    self.assertEqual(
                        [k[1] for k in checkpoints._SEEN_VERSIONS.keys()],
                        [str(fpaths[2].resolve()), str(fpaths[0].resolve()), str(fpaths[3].resolve())],
                    )
            finally:
                checkpoints._SEEN_VERSIONS.clear()
                checkpoints._SEEN_VERSIONS.update(orig_seen)

    def test_wave_b2_per_project_bg_bulkhead_cap_returns_bulkhead_busy(self) -> None:
        self.assertGreaterEqual(execution.MAX_ACTIVE_BG_PER_PROJECT, 24)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            p_a = base / "proj-a"
            p_b = base / "proj-b"
            p_a.mkdir()
            p_b.mkdir()
            spawned_jobs: list[str] = []
            try:
                with (
                    patch.object(execution, "MAX_ACTIVE_BG_PER_PROJECT", 2),
                    patch.object(execution, "_send_macos_banner"),
                ):
                    cmd = [sys.executable, "-c", "import time; time.sleep(15)"]
                    r1 = execution._exec_adaptive(cmd, timeout_sec=15, label="bh1", proj_dir=p_a, project="proj-a", fg_deadline_sec=0.08)
                    r2 = execution._exec_adaptive(cmd, timeout_sec=15, label="bh2", proj_dir=p_a, project="proj-a", fg_deadline_sec=0.08)
                    self.assertTrue(r1["ok"] and r1.get("promoted_to_bg"), r1)
                    self.assertTrue(r2["ok"] and r2.get("promoted_to_bg"), r2)
                    spawned_jobs.extend([r1["bg_name"], r2["bg_name"]])

                    # 3rd promoted bg in same project hits bulkhead_busy!
                    r3 = execution._exec_adaptive(cmd, timeout_sec=15, label="bh3", proj_dir=p_a, project="proj-a", fg_deadline_sec=0.08)
                    self.assertFalse(r3["ok"])
                    self.assertEqual(r3.get("code"), "bulkhead_busy")
                    self.assertEqual(r3.get("active_bg"), 2)
                    self.assertEqual(r3.get("limit"), 2)

                    # Distinct project is NOT blocked by proj-a's bulkhead!
                    rb = execution._exec_adaptive(cmd, timeout_sec=15, label="bhb", proj_dir=p_b, project="proj-b", fg_deadline_sec=0.08)
                    self.assertTrue(rb["ok"] and rb.get("promoted_to_bg"), rb)
                    spawned_jobs.append(rb["bg_name"])
            finally:
                for jname in spawned_jobs:
                    with jobs._BG_REG_LOCK:
                        entry = runtime._BG.pop(jname, None)
                    if entry and entry.get("proc") is not None:
                        jobs._kill_proc_group(entry["proc"])


if __name__ == "__main__":
    unittest.main()
