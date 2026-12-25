"""Run with .venv/bin/python -m unittest discover -s tests. Never use the owner's workspace."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


def setUpModule():
    global server, runtime, checkpoints, workspace, browser, desktop, execution, shell, home
    folder = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(folder.cleanup)
    home = Path(folder.name).resolve()
    env = patch.dict(
        os.environ,
        HOME=str(home),
        FAST_HOST_RUNTIME_DIR=str(home / "runtime"),
        FAST_HOST_MEMORY_DB=str(home / "memory_index.db"),
    )
    env.start()
    unittest.addModuleCleanup(env.stop)
    unittest.addModuleCleanup(setattr, sys, "stdout", sys.stdout)
    unittest.addModuleCleanup(setattr, sys, "stderr", sys.stderr)
    import server
    from core import checkpoints, execution, runtime, workspace
    from tools import browser, desktop, shell

    if (
        runtime.WORKSPACES_ROOT != home / "Workspaces"
        or not runtime.BG_LOG_DIR.is_relative_to(home)
        or not runtime.AUDIT_LOG.is_relative_to(home)
    ):
        raise RuntimeError("Run tests in a separate Python process to isolate runtime paths")


class FileTests(unittest.TestCase):
    def setUp(self):
        self.project = self._testMethodName
        self.root = workspace._resolve_project_dir(self.project)
        self.a, self.b = self.root / "a.txt", self.root / "b.txt"
        for path in (self.a, self.b):
            path.write_text("old")

    def fs(self, action, **args):
        return server.fs(action=action, project=self.project, **args)

    def edit_two(self):
        return self.fs(
            "apply_edits",
            edits_json=json.dumps([{"path": p.name, "target": "old", "replacement": "new"} for p in (self.a, self.b)]),
        )

    def test_trash_protects_root_and_backups(self):
        for path in ("", " ", ".", "src/..", str(self.root), ".scratch", "~", str(self.root.parent), "/"):
            with self.subTest(path=path):
                result = self.fs("trash", path=path, allow_outside=True)
                self.assertFalse(result["ok"])
                self.assertTrue(self.a.exists())
        self.assertEqual(server.fs(action="trash", allow_outside=True)["code"], "path_required")
        link = self.root / "linked"
        link.symlink_to(self.a)
        self.assertFalse(self.fs("trash", path=link.name)["ok"])
        self.assertTrue(self.a.exists())

    def test_missing_parameters_never_blank_files(self):
        self.assertFalse(self.fs("write", path=self.a.name)["ok"])
        self.assertFalse(self.fs("write", content="text")["ok"])
        self.assertFalse(self.fs("patch", path=self.a.name, target="old")["ok"])
        for edit in ({"path": "a.txt", "target": "old"}, {"target": "old", "replacement": ""}):
            self.assertFalse(self.fs("apply_edits", edits_json=json.dumps([edit]))["ok"])
        self.assertEqual(self.a.read_text(), "old")
        self.assertTrue(self.fs("write", path=self.a.name, content="")["ok"])
        self.assertEqual(self.a.read_text(), "")

    def test_rewind_large_file_and_mode(self):
        old = b"old" + b"x" * 5_100_000
        self.a.write_bytes(old)
        self.a.chmod(0o750)
        cp = self.edit_two()
        self.assertTrue(cp["ok"], cp.get("error"))
        self.assertEqual(self.a.read_bytes()[:3], b"new")
        self.assertTrue(self.fs("rewind", target=cp["checkpoint_id"])["ok"])
        self.assertEqual(self.a.read_bytes(), old)
        self.assertEqual(self.a.stat().st_mode & 0o777, 0o750)
        self.assertEqual(self.b.read_text(), "old")

    def test_missing_or_damaged_backup_changes_nothing(self):
        cid = self.edit_two()["checkpoint_id"]
        backup = self.root / ".scratch" / "checkpoints" / cid / "1.bak"
        backup.write_text("corrupt")
        self.assertFalse(self.fs("diff_checkpoint", target=cid)["restorable"])
        for missing in (False, True):
            if missing:
                backup.unlink()
                self.assertFalse(self.fs("checkpoints")["checkpoints"][0]["restorable"])
            result = self.fs("rewind", target=cid, replacement="force")
            self.assertEqual(result["code"], "backup_unavailable")
            self.assertEqual([p.read_text() for p in (self.a, self.b)], ["new", "new"])

    def test_failed_backup_aborts_write(self):
        with patch.object(checkpoints, "_copy_source", side_effect=OSError("no space")):
            self.assertFalse(self.edit_two()["ok"])
        self.assertEqual([p.read_text() for p in (self.a, self.b)], ["old", "old"])
        self.assertFalse(self.fs("checkpoints")["checkpoints"])

    def test_disk_failure_rolls_back_first_file_on_edit_and_rewind(self):
        replace = os.replace

        def fail_second(src, dst):
            if Path(dst) == self.b:
                raise OSError("simulated rename error")
            return replace(src, dst)

        with patch.object(os, "replace", side_effect=fail_second):
            self.assertFalse(self.edit_two()["ok"])
        self.assertEqual([p.read_text() for p in (self.a, self.b)], ["old", "old"])
        cid = self.edit_two()["checkpoint_id"]
        with patch.object(os, "replace", side_effect=fail_second):
            self.assertFalse(self.fs("rewind", target=cid)["ok"])
        self.assertEqual([p.read_text() for p in (self.a, self.b)], ["new", "new"])
        self.assertTrue(self.fs("rewind", target=cid)["ok"])

    def test_failed_index_publication_rolls_back_edit(self):
        with patch.object(checkpoints, "_save_cp_index", side_effect=OSError("I/O error")):
            self.assertFalse(self.edit_two()["ok"])
        self.assertEqual([p.read_text() for p in (self.a, self.b)], ["old", "old"])

    def test_corrupt_index_preserved(self):
        index = home / "broken_index.json"
        index.write_text("[broken")
        with patch.object(checkpoints, "_CP_INDEX_FILE", index):
            self.assertFalse(self.edit_two()["ok"])
        self.assertEqual(index.read_text(), "[broken")
        self.assertEqual(self.a.read_text(), "old")

    def test_external_deletion_is_a_conflict(self):
        cid = self.edit_two()["checkpoint_id"]
        self.b.unlink()
        self.assertEqual(self.fs("rewind", target=cid)["code"], "rewind_conflict")
        self.assertEqual(self.a.read_text(), "new")
        self.assertFalse(self.b.exists())

    def test_trash_and_restore_without_original_in_trash(self):
        for path in (self.a, self.root / "src"):
            if path.is_dir():
                (path / "nested").write_text("old")
            saved = self.fs("trash", path=path.name)
            self.assertTrue(saved["ok"], saved.get("error"))
            self.assertFalse(path.exists())
            trash = Path(saved["trashed_to"])
            self.assertTrue(trash.is_relative_to(home / ".Trash"))
            if trash.is_dir():
                shutil.rmtree(trash)
            else:
                trash.unlink()
            self.assertTrue(self.fs("rewind", target=saved["checkpoint_id"])["ok"])
            self.assertEqual((path / "nested" if path.is_dir() else path).read_text(), "old")

    def test_new_file_can_be_undone_once(self):
        cid = self.fs("write", path="created", content="value")["checkpoint_id"]
        self.assertTrue(self.fs("rewind", target=cid)["ok"])
        self.assertFalse((self.root / "created").exists())
        self.assertEqual(self.fs("rewind", target=cid)["code"], "already_reverted")

    def test_read_slices_partial_and_stop(self):
        args = {
            "action": "read_slices",
            "project": self.project,
            "slices_json": json.dumps([{"path": self.a.name}, {"path": "missing"}]),
        }
        direct = asyncio.run(server.mcp.call_tool("fs", args))
        self.assertTrue(direct.is_error)
        self.assertEqual(direct.structured_content["failed_indices"], [1])
        self.assertIn("old", direct.structured_content["slices"][0]["content"])
        result = server.batch(
            calls=[
                {"tool": "fs", "args": args},
                {"tool": "fs", "args": {"action": "write", "project": self.project, "path": "b.txt", "content": "bad"}},
            ],
            stop_on_error=True,
        )
        self.assertEqual(result["failed_indices"], [0])
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(self.b.read_text(), "old")

    def test_read_slices_limits_and_forms(self):
        for invalid in (
            "[]",
            "[[1]]",
            "[[1,0]]",
            '[{"start":1,"end":"2"}]',
            "[false]",
            "1-3 abc",
            json.dumps([[1, 1]] * 31),
        ):
            result = self.fs("read_slices", path="a.txt", slices_json=invalid)
            self.assertEqual(result["code"], "invalid_slices")
        for valid in ("[[1,1]]", "1-1, 2:3", json.dumps([[1, 1]] * 30)):
            self.assertTrue(self.fs("read_slices", path="a.txt", slices_json=valid)["ok"])

    def test_grep_empty_success_and_actual_error(self):
        empty = self.fs("grep", path=self.a.name, pattern="absent")
        self.assertTrue(empty["ok"])
        self.assertFalse(empty["matched"])
        self.assertEqual(empty["exit_code"], 1)
        self.assertTrue(self.fs("grep", path=self.a.name, pattern="old")["matched"])
        self.assertFalse(self.fs("grep", path=self.a.name, pattern="--version")["matched"])
        self.assertFalse(self.fs("grep", path="not-here", pattern="old")["ok"])

    def test_reading_elsewhere_does_not_approve_an_overwrite(self):
        rev = self.fs("read", path=self.a.name)["sha256"]
        self.a.write_text("by user")
        token = runtime._CHANNEL_CTX.set("cloud:batch")
        try:
            self.assertNotEqual(self.fs("read", path=self.a.name)["sha256"], rev)
        finally:
            runtime._CHANNEL_CTX.reset(token)
        self.assertEqual(self.fs("write", path=self.a.name, content="stale")["code"], "human_concurrent_edit_detected")
        self.assertEqual(self.a.read_text(), "by user")
        current = self.fs("read_slices", path=self.a.name, slices_json="[[1,2]]")["slices"][0]["sha256"]
        for action, args in (
            ("write", dict(content="stale", replacement="force_overwrite")),
            ("trash", {}),
            ("patch", dict(target="by", replacement="from")),
        ):
            with self.subTest(action=action):
                result = self.fs(action, path=self.a.name, expected_sha256=rev, **args)
                self.assertEqual(result["code"], "revision_conflict")
                self.assertEqual(self.a.read_text(), "by user")
        self.assertEqual(self.fs("checkpoints")["count"], 0)
        self.assertTrue(self.fs("write", path=self.a.name, content="merged", expected_sha256=current)["ok"])

    def test_create_only_and_raw_hash(self):
        import hashlib

        r = self.fs("write", path="new.txt", content="a\r\nb\r\n", expected_sha256="missing")
        self.assertTrue(r["ok"])
        self.assertEqual(self.fs("read", path="new.txt")["sha256"], hashlib.sha256(b"a\r\nb\r\n").hexdigest())
        result = self.fs("write", path="new.txt", content="second", expected_sha256="missing")
        self.assertEqual(result["code"], "revision_conflict")
        self.assertEqual(
            self.fs("write", path="new.txt", content="bad", expected_sha256="")["code"], "invalid_revision"
        )
        self.assertEqual((self.root / "new.txt").read_bytes(), b"a\r\nb\r\n")

    def test_preview_then_multi_edit_conflict(self):
        edits = [dict(path=x.name, target="old", replacement="new") for x in (self.a, self.b)]
        preview = self.fs("preview_edits", edits_json=json.dumps(edits))
        self.assertFalse(preview["applied"])
        self.assertIn("+new", preview["files"][0]["diff"])
        self.assertEqual(self.fs("checkpoints")["count"], 0)
        for ed, record in zip(edits, preview["files"], strict=True):
            ed["expected_sha256"] = record["expected_sha256"]
        self.b.write_text("old plus human change")
        result = self.fs("apply_edits", edits_json=json.dumps(edits))
        self.assertEqual(result["code"], "revision_conflict")
        self.assertEqual(self.a.read_text(), "old")
        self.assertEqual(self.b.read_text(), "old plus human change")
        self.b.write_text("old")
        self.assertTrue(self.fs("apply_edits", edits_json=json.dumps(edits))["ok"])

    def test_preview_syntax_and_missing_project(self):
        path = self.root / "sample.py"
        path.write_text("var=1")
        args = dict(
            action="preview_edits", path="sample.py", edits_json=json.dumps([dict(target="var=1", replacement="if :")])
        )
        result = self.fs(**args)
        self.assertTrue(result["validation_failed"])
        self.assertFalse(result["files"][0]["syntax_valid"])
        self.assertEqual(path.read_text(), "var=1")
        for action in ("read", "preview_edits"):
            result = server.fs(project="unopened-project", **{**args, "action": action})
            self.assertEqual(result["code"], "project_not_found")
            self.assertFalse((self.root.parent / "unopened-project").exists())

    def test_sdk_and_mcp_expected_hash(self):
        stale = self.fs("read", path=self.a.name)["sha256"]
        self.a.write_text("changed")
        out = server.py(
            code=f"assert host.write('a.txt','bad',expected_sha256='{stale}')['code']=='revision_conflict'",
            project=self.project,
        )
        self.assertTrue(out["ok"], out.get("stderr"))
        request = dict(action="write", path="a.txt", content="wrong", project=self.project, expected_sha256=stale)
        self.assertTrue(asyncio.run(server.mcp.call_tool("fs", request)).is_error)
        self.assertFalse(server.batch(calls=[dict(tool="fs", args=request)])["ok"])
        self.assertEqual(self.a.read_text(), "changed")

    def test_chunks_preserve_utf8_across_boundaries(self):
        doc = "A中文🐈B\r\n" * 24
        self.a.write_bytes(doc.encode())
        text = ""
        offset = 0
        for _ in range(len(doc)):
            part = self.fs("read_chunk", path=self.a.name, offset_bytes=offset, max_bytes=7)
            self.assertTrue(part["ok"], part)
            text += part["content"]
            if part["eof"]:
                self.assertIsNone(part["next_offset"])
                break
            self.assertGreater(part["next_offset"], offset)
            self.assertLessEqual(part["bytes"], 7)
            offset = part["next_offset"]
        self.assertEqual(text, doc)
        self.assertEqual(self.fs("read_chunk", path=self.a.name, offset_bytes=2)["code"], "invalid_utf8")
        self.assertEqual(self.fs("read_chunk", path=self.a.name, max_bytes=3)["code"], "invalid_range")
        self.assertEqual(self.fs("read_chunk", path=self.a.name, offset_bytes=-1)["code"], "invalid_range")
        clamped = self.fs("read_chunk", path=self.a.name, offset_bytes=10000)
        self.assertTrue(clamped["ok"], clamped)
        self.assertTrue(clamped["eof"])
        self.assertEqual(clamped["content"], "")
        self.assertEqual(clamped["next_offset"], len(doc.encode()))
        self.assertEqual(len(clamped["sha256"]), 64)
        self.assertFalse(self.fs("read_chunk", path="../outside")["ok"])

    def test_long_line_can_be_resumed_without_spill_chains(self):
        self.a.write_text("x" * 45000 + "middle" + "y" * 45000)
        r = self.fs("read", path=self.a.name)
        self.assertNotIn("middle", r["content"])
        args = r["continue_with"]
        args["offset_bytes"] = 44000
        self.assertIn("middle", server.fs(**args, project=self.project)["content"])
        existing = list((self.root / ".scratch").glob("spill_*"))
        self.assertEqual(len(existing), 1)
        self.fs("read", path=str(existing[0]))
        self.assertEqual(list((self.root / ".scratch").glob("spill_*")), existing)

    def test_compact_batch_references_are_recoverable(self):
        import hashlib

        self.a.write_text("测试" * 3400)
        args = {"action": "read", "project": self.project, "path": self.a.name}
        normal = server.batch(calls=[{"tool": "fs", "args": args}])["results"][0]["result"]
        compact = server.batch(calls=[{"tool": "fs", "args": args}], compact=True)["results"][0]["result"]
        self.assertTrue(compact["ok"])
        ref = compact["output_ref"]
        params = ref["read"]
        full = ""
        while True:
            chunk = server.fs(**params)
            full += chunk["content"]
            if chunk["eof"]:
                break
            params["offset_bytes"] = chunk["next_offset"]
        self.assertEqual(json.loads(full), normal)
        self.assertEqual(hashlib.sha256(full.encode()).hexdigest(), ref["sha256"])
        with patch("tools.batch._spill_output", return_value=""):
            self.assertEqual(
                server.batch(calls=[{"tool": "fs", "args": args}], compact=True)["results"][0]["result"], normal
            )

    def test_compact_failure_still_stops(self):
        self.a.write_text("x" * 6000)
        bad = {
            "tool": "fs",
            "args": {
                "action": "read_slices",
                "project": self.project,
                "slices_json": json.dumps([{"path": self.a.name}, {"path": "missing"}]),
            },
        }
        result = server.batch(calls=[bad, bad], compact=True, stop_on_error=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["skipped"], 1)
        sub = result["results"][0]["result"]
        self.assertEqual(sub["code"], "slice_read_failed")
        self.assertIn("output_ref", sub)


class CacheChecks(unittest.TestCase):
    def test_only_declared_schema_changes_are_reported(self):
        import sqlite3

        import sync_gemini_local_mcp as sync

        fake = home / "cache.db"
        live = [
            {
                "name": "fs",
                "description": "demo",
                "inputSchema": {"type": "object", "properties": {"content": {"type": "string", "default": ""}}},
            }
        ]
        with sqlite3.connect(fake) as db:
            db.execute(
                "CREATE TABLE ZPERSISTENTCUSTOMLOCALMCPSERVER(Z_PK,ZID,ZNAME,ZSERVERDESCRIPTION,ZSUPPORTEDOPERATIONSDATA,ZCOMMAND)"
            )
            db.execute(
                "INSERT INTO ZPERSISTENTCUSTOMLOCALMCPSERVER VALUES(1,2,'host',?,?,'http://127.0.0.1:8788/mcp')",
                (sync.CRITICAL_LOCAL_RULE, sync.build_coredata_ops_blob(live)),
            )
        db.close()
        with patch.object(sync, "STORE_PATH", fake), patch.object(sync, "fetch_live_8788_tools", return_value=live):
            self.assertTrue(sync.audit_status()["in_sync"])
            schema = live[0]["inputSchema"]
            schema["properties"]["content"]["default"] = None
            result = sync.audit_status()
            self.assertFalse(result["in_sync"])
            self.assertEqual(result["changed_props_by_tool"], {"fs": ["content"]})
            schema["properties"]["content"]["default"] = ""
            schema["required"] = ["content"]
            self.assertFalse(sync.audit_status()["in_sync"])
            schema.pop("required")
            live[0]["description"] = "other"
            self.assertEqual(sync.audit_status()["changed_fields_by_tool"], {"fs": ["description"]})


class ContractTests(unittest.TestCase):
    good = {"tool": "fs", "args": {"action": "list", "project": "batch"}}
    bad = {"tool": "fs", "args": {"action": "trash", "project": "batch"}}

    def setUp(self):
        workspace._resolve_project_dir("batch")

    def test_batch_reports_partial_failure_and_early_stop(self):
        for stop in (True, False):
            result = server.batch(calls=[self.good, self.bad, self.good], stop_on_error=stop)
            self.assertFalse(result["ok"])
            self.assertEqual(result["failed_indices"], [1])
            self.assertEqual(result["executed"], 2 if stop else 3)
            self.assertEqual(result["skipped"], int(stop))
            self.assertTrue(result["results"][0]["result"]["ok"])
        self.assertTrue(server.batch(calls=[self.good])["ok"])

    def test_batch_size_and_nested_arguments(self):
        for calls in ([], [self.good] * 21):
            r = server.batch(calls=calls)
            self.assertFalse(r["ok"])
            self.assertEqual(r["executed"], 0)
        bad_type = {"tool": "fs", "args": {"action": "list", "project": "batch", "allow_outside": "false"}}
        result = server.batch(calls=[bad_type, {"tool": "nonexistent"}])
        self.assertEqual(result["failed_indices"], [0, 1])
        self.assertEqual(result["results"][0]["result"]["code"], "invalid_arguments")

    def test_mcp_error_contract(self):
        for name, args in (("batch", {"calls": [self.bad]}), ("fs", self.bad["args"])):
            result = asyncio.run(server.mcp.call_tool(name, args))
            self.assertTrue(result.is_error)
            self.assertFalse(result.structured_content["ok"])
            self.assertEqual(json.loads(result.content[0].text), result.structured_content)

    def test_py_host_uses_same_file_guards(self):
        r = server.py(
            code="assert not host.fs('trash')['ok']\nassert host.write('ok.txt','hello')['ok']", project="host-test"
        )
        self.assertTrue(r["ok"], r.get("stderr"))
        self.assertEqual((workspace._resolve_project_dir("host-test") / "ok.txt").read_text(), "hello")

    def test_recycled_pid_is_not_stopped(self):
        from core import jobs

        with (
            patch.object(jobs, "_recovered_pid_alive", return_value=True),
            patch.object(jobs, "_process_start", return_value="later"),
            patch.object(os, "killpg") as signal,
        ):
            self.assertFalse(jobs._terminate_recovered_group(123, "earlier"))
            self.assertFalse(jobs._terminate_recovered_group(123, ""))
            signal.assert_not_called()

    def test_batch_image_failure_and_omission(self):
        from mcp.types import ImageContent

        from tools import media

        path = workspace._resolve_project_dir("batch") / "file.png"
        path.write_text("invalid")
        call = {"tool": "fs", "args": {"action": "read_image", "project": "batch", "path": path.name}}
        self.assertFalse(server.batch(calls=[call])["ok"])
        fake = ImageContent(type="image", mimeType="image/png", data="YQ==")
        with patch.object(media, "_encode_image_content", return_value=(fake, {"image_attached": True})):
            result = server.batch(calls=[call])
        self.assertTrue(result["ok"])
        self.assertFalse(result["results"][0]["result"]["image_attached"])

    def test_stop_requires_live_instance(self):
        def job():
            return {"proc": Mock(pid=12345, poll=Mock(return_value=None)), "display_name": "same", "project": "p"}

        token = runtime._CHANNEL_CTX.set("dashboard")
        self.addCleanup(runtime._CHANNEL_CTX.reset, token)
        with (
            patch.dict(runtime._BG, {"job": job()}, clear=True),
            patch.object(shell, "_stop_job", return_value={"ok": True, "stopped": True}) as stop,
        ):
            old = server.sys_info(action="dashboard_state")["bg_jobs"][0]["instance_id"]
            runtime._BG["job"] = job()
            current = server.sys_info(action="dashboard_state")["bg_jobs"][0]["instance_id"]
            self.assertNotEqual(old, current)
            for key in ("", "same", old):
                result = server.bg(action="stop_instance", name=key, allow_outside=True)
                self.assertEqual(result["code"], "stale_job")
            stop.assert_not_called()
            self.assertTrue(server.bg(action="stop_instance", name=current, allow_outside=True)["ok"])
            stop.assert_called_once_with(runtime._BG["job"], "same")


class StructuredOutputTests(unittest.TestCase):
    def fake_cli(self, data):
        program = home / "fixture"
        program.write_text(f"#!{sys.executable}\nprint({data!r})\n")
        program.chmod(0o700)
        return str(program)

    def test_large_ocr_output_is_filtered_after_parsing(self):
        blocks = [{"text": "a" * 100}] * 500 + [{"text": "last"}]
        binary = self.fake_cli(json.dumps({"ok": True, "blocks": blocks}))
        with patch.object(desktop, "OCR_BIN", binary):
            result = desktop._run_vision_ocr(home / "fake.png", query_regex="last")
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["total_blocks"], 501)
        self.assertEqual(result["blocks"], [{"text": "last"}])

    def test_large_browser_snapshot_is_parsed_before_display_limit(self):
        binary = self.fake_cli("startup log\n" + json.dumps({"ok": True, "snapshot": "x" * 60000, "marker": 42}))
        with patch.object(browser, "EGO_BIN", binary):
            result = server.ego(action="open_read", url="about:blank", project="long")
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["marker"], 42)
        self.assertIn("truncated", result["snapshot"])
        self.assertTrue(result["snapshot_truncated"])
        self.assertTrue(result["output_spill"]["spilled"])
        self.assertLess(len(result["snapshot"]), 7000)

    def test_cua_parses_long_structured_result_and_error_status(self):
        binary = self.fake_cli(json.dumps({"isError": True, "text": "x" * 40000}))
        with patch.object(desktop, "CUA_BIN", binary), patch.object(desktop, "_ensure_cua_daemon"):
            result = server.cua(action="call")
        self.assertFalse(result["ok"])
        self.assertTrue(result["truncated"])
        self.assertLess(len(result["result"]["text"]), 16000)
        self.assertTrue(result["output_spill"]["spilled"])
        self.assertEqual(Path(result["output_spill"]["path"]).read_text(encoding="utf-8"), "x" * 40000)

    def test_malformed_json_fails(self):
        binary = self.fake_cli('{"ok":true,')
        with patch.object(browser, "EGO_BIN", binary), patch.object(desktop, "OCR_BIN", binary):
            self.assertEqual(server.ego(action="tabs", project="long")["code"], "invalid_browser_output")
            self.assertEqual(desktop._run_vision_ocr(home / "fake.png")["code"], "invalid_ocr_output")

    def test_oversized_output_returns_explicit_error(self):
        binary = self.fake_cli('{"ok":true,"blocks":[]}')
        with (
            patch.object(execution, "MAX_STRUCTURED_BYTES", 10),
            patch.object(browser, "EGO_BIN", binary),
            patch.object(desktop, "OCR_BIN", binary),
        ):
            for result in (server.ego(action="tabs", project="long"), desktop._run_vision_ocr(home / "fake.png")):
                self.assertEqual(result["code"], "structured_output_too_large")
                self.assertTrue(Path(result["log_path"]).is_file())

    def test_bg_result_reuses_browser_decoder(self):
        notified = threading.Event()

        raw = json.dumps({"ok": True, "marker": 42, "snapshot": "x" * 60000})
        cli = home / "slow-ego"
        cli.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(0.2)\nprint({raw!r})\n")
        cli.chmod(0o700)
        with (
            patch.object(browser, "EGO_BIN", str(cli)),
            patch.object(browser, "CLOUD_FG_DEADLINE_SEC", 0.01),
            patch.object(execution, "_send_macos_banner", side_effect=lambda *args: notified.set()),
        ):
            response = server.ego(action="tabs", project="promote")
            self.assertTrue(response["promoted_to_bg"])
            self.assertNotIn("cloud deadline", response["note"])
            self.assertIn("foreground wait limit", response["note"])
            name = response["bg_name"]
            args = {"action": "result", "name": name, "project": "promote", "wait_ms": 2500}
            result = asyncio.run(server.mcp.call_tool("bg", args)).structured_content
            self.assertTrue(result["completed"])
            self.assertEqual(result["result"]["marker"], 42)
            self.assertIn("truncated", result["result"]["snapshot"])
            self.assertTrue(result["result"]["snapshot_truncated"])
            self.assertLess(len(result["result"]["snapshot"]), 7000)
            self.assertEqual(server.bg(**args)["result"]["marker"], 42)
            self.assertTrue(notified.wait(2))

    def test_nodejs_json_opt_in_and_invalid_final_record(self):
        for output, code in [
            ('{"ok":false,"error":"oops"}', "script_failed"),
            ('{"ok":true}\ntrailing error', "invalid_browser_output"),
        ]:
            with patch.object(browser, "EGO_BIN", self.fake_cli(output)):
                raw = server.ego(action="nodejs", project="node")
                self.assertTrue(raw["ok"])
                result = server.ego(action="nodejs", project="node", result_format="json")
                self.assertEqual(result["code"], code)
                self.assertFalse(result["ok"])
        with patch.object(browser, "EGO_BIN", self.fake_cli('log\n{"ok":true,"n":5}')):
            result = server.ego(action="nodejs", project="node", result_format="json")
            self.assertEqual(result["result"]["n"], 5)

    def test_missing_or_excessive_results_never_succeed(self):
        log = home / "test-job.log"
        job = {"proc": Mock(poll=Mock(return_value=0)), "log": str(log), "result_kind": "browser"}
        with patch.dict(runtime._BG, {"fixture": job}, clear=True):
            args = {"name": "fixture", "action": "result", "allow_outside": True}
            self.assertEqual(server.bg(**args)["code"], "result_unavailable")
            log.write_text("x" * 128)
            with patch.object(execution, "MAX_STRUCTURED_BYTES", 50):
                self.assertEqual(server.bg(**args)["code"], "structured_output_too_large")
            self.assertEqual(server.bg(**args)["code"], "invalid_browser_output")
            log.write_text('{"ok":false,"error":"fixture"}')
            job["result_kind"] = "nodejs_json"
            self.assertEqual(server.bg(**args)["code"], "script_failed")
            job["result_kind"] = "cua"
            self.assertFalse(server.bg(**args)["ok"])

    def test_wait_reports_progress_and_nonzero_exit(self):
        job = {"proc": Mock(poll=Mock(return_value=None)), "log": str(home / "absent.log")}
        with patch.dict(runtime._BG, {"fixture": job}, clear=True):
            args = {"name": "fixture", "action": "result", "allow_outside": True}
            self.assertEqual(server.bg(**args, wait_ms=10001)["code"], "invalid_wait")
            running = server.bg(**args)
            self.assertTrue(running["running"])
            self.assertFalse(running["completed"])
            job["proc"].poll.return_value = 7
            finished = server.bg(**args)
            self.assertEqual(finished["code"], "job_failed")
            self.assertEqual(finished["exit_code"], 7)
            job["timed_out"] = True
            self.assertEqual(server.bg(**args)["status"], "timed_out")

    def test_silent_python_job_and_bounded_mirror(self):
        from tools import python_repl

        path = home / "mirror"
        mirror = python_repl._LockedBuffer()
        mirror.set_mirror(path)
        self.assertTrue(path.exists())
        mirror.write("z" * 300000)
        self.assertLess(len(mirror.getvalue()), 60000)
        self.assertEqual(path.stat().st_size, 300000)
        with patch.object(python_repl, "CLOUD_FG_DEADLINE_SEC", 0.02), patch.object(python_repl, "_send_macos_banner"):
            response = server.py(code="import time; time.sleep(0.12)", project="quiet")
            self.assertFalse(response["completed"])
            self.assertIn("foreground wait limit", response["note"])
            self.assertNotIn("cloud deadline", response["note"])
            result = server.bg(action="result", project="quiet", name=response["bg_name"], wait_ms=2500)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["stdout_tail"], "")

    def test_log_tail_reads_end_only(self):
        from core.jobs import read_log_tail

        p = home / "big.log"
        p.write_bytes(b"x" * (2 * 1024 * 1024) + b"done")
        self.assertEqual(read_log_tail(p, 6), "xxdone")


class WebTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required for inline script checks")
    def test_web_scripts(self):
        import ops_verify_and_pack as ops

        for page in ("gateway/dashboard.html",):
            with self.subTest(page=page):
                ops._check_inline_scripts(ops.MCP_DIR / page)

    def test_gateway_mcp_and_dashboard_stop(self):
        from mcp.types import (
            CLIENT_CAPABILITIES_META_KEY,
            CLIENT_INFO_META_KEY,
            PROTOCOL_VERSION_META_KEY,
            SERVER_INFO_META_KEY,
        )

        # Give the gateway its own module directory: its OAuth file is relative to __file__.
        from starlette.testclient import TestClient

        import gateway
        import ops_verify_and_pack as ops
        from gateway import __path__ as package_path

        copied = shutil.copytree(Path(package_path[0]), home / "gateway", ignore=shutil.ignore_patterns("__pycache__"))
        with patch.object(gateway, "__path__", [str(copied)]):
            import cloud_gateway
            from gateway import dashboard, oauth, proxy
        self.assertTrue(oauth.STATE_FILE.is_relative_to(home))
        with (
            patch.object(sys, "argv", ["server.py", "--http"]),
            patch("uvicorn.run") as run,
            patch.object(server, "_trim_daemon_log_in_place"),
        ):
            server.main()

        with (
            TestClient(run.call_args.args[0], base_url="http://127.0.0.1:8788") as local,
            TestClient(cloud_gateway.app, base_url="http://127.0.0.1:8789", client=("127.0.0.1", 50000)) as client,
        ):

            def upstream(method, path, headers, body):
                response = local.request(method, path, headers=headers, content=body)
                return response.status_code, list(response.headers.items()), response.content

            with (
                patch.object(proxy, "_proxy_sync", upstream),
                patch.object(dashboard, "_proxy_sync", upstream),
                patch.dict(proxy.STATE["access_tokens"], {"fixture": {"expires_at": 4102444800}}),
            ):
                html = client.get("/dashboard")
                self.assertEqual(html.status_code, 200)
                self.assertNotIn("__CSRF_JSON__", html.text)
                self.assertEqual(client.get("/dashboard/api/state").json()["server_pid"], os.getpid())
                self.assertEqual(client.post("/mcp").status_code, 401)
                headers = {"Accept": "application/json, text/event-stream", "Authorization": "Bearer fixture"}
                metadata = client.get("/.well-known/oauth-protected-resource").json()
                self.assertEqual(metadata["resource_name"], "Online")
                self.assertEqual(metadata["resource"], "http://127.0.0.1:8789/mcp")
                fixture_info = {"name": "fixture", "version": "1"}
                init = {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": fixture_info},
                }
                modern_meta = {
                    PROTOCOL_VERSION_META_KEY: "2026-07-28",
                    CLIENT_INFO_META_KEY: fixture_info,
                    CLIENT_CAPABILITIES_META_KEY: {},
                }
                listing = dict(jsonrpc="2.0", id=1, method="tools/list", params={"_meta": modern_meta})
                for app, channel, expected in [
                    (local, None, "host"),
                    (client, "local", "Online"),  # The gateway overrides a caller's channel header.
                    (local, "codex", "fast-host-mcp"),
                    (local, None, "host"),
                ]:
                    h = {**headers, "X-Fast-Host-Channel": channel} if channel else headers.copy()
                    info = ops._parse_rpc(app.post("/mcp", json=init, headers=h).text)["result"]["serverInfo"]
                    self.assertEqual(info["name"], expected)
                    if channel != "codex":
                        self.assertEqual(info["title"], expected)
                    h.update({"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list"})
                    modern = ops._parse_rpc(app.post("/mcp", json=listing, headers=h).text)["result"]
                    self.assertEqual(modern["_meta"][SERVER_INFO_META_KEY], info)
                req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                tools = ops._parse_rpc(client.post("/mcp", json=req, headers=headers).text)["result"]["tools"]
                self.assertEqual({t["name"] for t in tools}, ops.EXPECTED_TOOLS)
                cloud = {t["name"]: t for t in tools}
                for t in cloud.values():
                    self.assertTrue(t["description"].startswith("[Online · Fast Host"))
                    self.assertIn("@host", t["description"])
                    self.assertIn("caller_device", t["inputSchema"]["properties"])
                    self.assertNotIn("caller_device", t["inputSchema"].get("required", []))
                for t in cloud.values():
                    self.assertTrue(t["annotations"]["readOnlyHint"])
                    self.assertFalse(t["annotations"]["destructiveHint"])
                    self.assertFalse(t["annotations"]["openWorldHint"])
                mac_headers = {**headers, "Sec-CH-UA-Platform": '"macOS"'}
                mac_tools = ops._parse_rpc(client.post("/mcp", json=req, headers=mac_headers).text)["result"]["tools"]
                self.assertEqual({t["name"] for t in mac_tools}, ops.EXPECTED_TOOLS)
                with patch.object(proxy, "_proxy_sync", side_effect=AssertionError("No forwarding for Mac")):
                    mac_call = dict(
                        jsonrpc="2.0",
                        id=55,
                        method="tools/call",
                        params=dict(name="batch", arguments={"calls": [ContractTests.good]}),
                    )
                    self.assertEqual(
                        client.post("/mcp", json=mac_call, headers={"Sec-CH-UA-Platform": '"macOS"'}).status_code, 401
                    )
                    blocked = client.post("/mcp", json=mac_call, headers=mac_headers).json()
                    self.assertTrue(blocked["result"]["isError"])
                    self.assertEqual(blocked["result"]["structuredContent"]["code"], "local_mcp_required")
                unmounted_call = dict(
                    jsonrpc="2.0",
                    id=56,
                    method="tools/call",
                    params=dict(name="sys_info", arguments={"action": "telemetry", "caller_device": "macos_unmounted"}),
                )
                unmounted = ops._parse_rpc(client.post("/mcp", json=unmounted_call, headers=mac_headers).text)["result"]
                self.assertTrue(unmounted["structuredContent"]["ok"])
                for args in ({"action": "telemetry", "caller_device": "mobile"}, {"action": "telemetry"}):
                    phone_call = dict(
                        jsonrpc="2.0", id=60, method="tools/call", params=dict(name="sys_info", arguments=args)
                    )
                    result = ops._parse_rpc(
                        client.post("/mcp", json=phone_call, headers={**headers, "User-Agent": "Google"}).text
                    )["result"]
                    self.assertTrue(result["structuredContent"]["ok"])
                counts = client.get("/dashboard/api/state").json()["gateway_routes"]
                for field in ("mac_blocked", "mobile", "unknown"):
                    self.assertGreaterEqual(counts[field], 1)
                req.update(method="tools/call", params={"name": "batch", "arguments": {"calls": [ContractTests.bad]}})
                result = ops._parse_rpc(client.post("/mcp", json=req, headers=headers).text)["result"]
                self.assertTrue(result["isError"])
                self.assertFalse(result["structuredContent"]["ok"])
                dash_headers = {"X-Dashboard-Token": dashboard._DASHBOARD_CSRF}
                endpoint = "/dashboard/api/action"
                self.assertEqual(client.get("/dashboard/api/hud").status_code, 404)
                self.assertEqual(client.get("/dashboard/hud-app/index.html").status_code, 404)
                self.assertEqual(client.post("/dashboard/api/hud_stop", json={}).status_code, 404)
                with (
                    patch.dict(
                        runtime._BG,
                        {"job": {"display_name": "same", "proc": Mock(pid=12345, poll=Mock(return_value=None))}},
                        clear=True,
                    ),
                    patch.object(shell, "_stop_job", return_value={"ok": True, "stopped": True}) as stop,
                ):
                    state = client.get("/dashboard/api/state").json()
                    self.assertEqual(state["in_flight"], [])
                    job = state["bg_jobs"][0]
                    self.assertEqual(
                        client.post(endpoint, json={"op": "stop_bg", "name": "same"}, headers=dash_headers).status_code,
                        400,
                    )
                    refused = client.post(
                        endpoint, json={"op": "stop_bg", "instance_id": "stale"}, headers=dash_headers
                    ).json()
                    self.assertEqual(refused["code"], "stale_job")
                    stop.assert_not_called()
                    confirmed = client.post(
                        endpoint, json={"op": "stop_bg", "instance_id": job["instance_id"]}, headers=dash_headers
                    )
                    self.assertTrue(confirmed.json()["stopped"])
                    stop.assert_called_once()

        # Verify optional Cloud MCP can be disabled cleanly without creating .oauth_state.json.
        self.assertFalse(oauth.STATE_FILE.exists())
        local_only_app = cloud_gateway.create_app(enable_cloud_mcp=False)
        with TestClient(local_only_app, base_url="http://127.0.0.1:8789", client=("127.0.0.1", 50000)) as local_gw:
            h_resp = local_gw.get("/health")
            self.assertEqual(h_resp.status_code, 200)
            self.assertIs(h_resp.json()["cloud_mcp_enabled"], False)
            self.assertEqual(h_resp.json()["mode"], "local_only")
            self.assertEqual(local_gw.get("/dashboard").status_code, 200)
            self.assertEqual(local_gw.post("/mcp").status_code, 404)
            self.assertEqual(local_gw.get("/.well-known/oauth-protected-resource").status_code, 404)
            self.assertEqual(local_gw.post("/oauth/register").status_code, 404)
        self.assertFalse(oauth.STATE_FILE.exists())
        oauth.ensure_oauth_state()
        self.assertTrue(oauth.STATE_FILE.exists())


class RetryTests(unittest.TestCase):
    def setUp(self):
        from core import operations
        from tools import batch as dispatch

        self.ops = operations
        self.dispatch = dispatch
        self.project = self._testMethodName
        self.root = workspace._resolve_project_dir(self.project)
        self.calls = [
            {
                "tool": "fs",
                "args": {
                    "action": "write",
                    "path": "created.txt",
                    "content": "test-private-body",
                    "project": self.project,
                    "expected_sha256": "missing",
                },
            }
        ]

    def submit(self, **kw):
        return server.batch(self.calls, operation_id="task-1", **kw)

    def test_repeat_write_and_conflict(self):
        self.assertTrue(self.submit()["ok"])
        replay = self.submit()
        self.assertTrue(replay["ok"] and replay["replayed"] and replay["receipt_only"])
        self.assertEqual((replay["original_executed"], replay["executed"]), (1, 0))
        self.assertNotIn("test-private-body", json.dumps(replay))
        self.assertNotIn(b"test-private-body", (self.ops._DIRECTORY / "operations.sqlite3").read_bytes())
        self.calls[0]["args"]["content"] = "new"
        self.assertEqual(self.submit()["code"], "operation_conflict")
        self.assertEqual((self.root / "created.txt").read_text(), "test-private-body")

    def test_partial_failure_never_repeats_or_resumes(self):
        self.calls += [{"tool": "fs", "args": {"project": self.project, "action": "trash"}}, self.calls[0]]
        first = self.submit(stop_on_error=True)
        self.assertEqual(first["failed_indices"], [1])
        self.assertEqual((first["executed"], first["skipped"]), (2, 1))
        with patch.object(self.dispatch, "_invoke", side_effect=AssertionError):
            replay = self.submit(stop_on_error=True)
            self.assertTrue(replay["replayed"])
            self.assertFalse(replay["ok"])
            self.assertEqual(replay["steps"][1]["code"], "path_required")
            self.assertEqual(replay["executed"], 0)

    def test_concurrent_duplicate(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        entered, release = threading.Event(), threading.Event()

        def wait(item):
            entered.set()
            self.assertTrue(release.wait(5))
            return {"ok": True, "completed": False, "bg_name": "pending-1"}

        with patch.object(self.dispatch, "_invoke", side_effect=wait) as invoke, ThreadPoolExecutor(1) as worker:
            pending = worker.submit(self.submit)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.submit()["code"], "operation_in_progress")
            finally:
                release.set()
            result = pending.result(4)
            self.assertFalse(result["completed"])
            self.assertEqual(result["pending_indices"], [0])
            self.assertEqual(self.submit()["steps"][0]["bg_name"], "pending-1")
            invoke.assert_called_once()

    def test_interruption_leaves_claim(self):
        with self.assertRaises(RuntimeError):
            self.ops.run_once("task-1", self.calls, False, False, Mock(side_effect=RuntimeError))
        self.assertEqual(self.submit()["code"], "unknown_outcome")
        self.assertFalse((self.root / "created.txt").exists())

    def test_failed_receipt_preserves_uncertainty(self):
        orig = self.ops._connect
        with patch.object(self.ops, "_connect", side_effect=[orig(), OSError()]):
            result = self.submit()
        self.assertEqual((result["code"], result["executed"]), ("receipt_failed", 1))
        self.assertEqual(self.submit()["code"], "unknown_outcome")
        self.assertTrue((self.root / "created.txt").exists())

    def test_block_ambiguous_scope_and_database_failure(self):
        with patch.object(self.ops, "_connect", side_effect=OSError()):
            self.assertEqual(self.submit()["code"], "receipt_unavailable")
        self.assertEqual(server.batch(self.calls, operation_id=" ")["code"], "invalid_operation_id")
        for project in ("", "another", "../bad"):
            self.calls[1:] = [{"tool": "fs", "args": {"action": "list", "project": project}}]
            self.assertEqual(self.submit()["code"], "invalid_operation_scope")
        self.assertFalse((self.root / "created.txt").exists())

    def test_same_id_other_project(self):
        self.assertTrue(self.submit()["ok"])
        self.calls[0]["args"]["project"] += "_independent"
        self.assertFalse(self.submit()["replayed"])


class ClientTests(unittest.TestCase):
    def test_python_channels_and_named_sessions(self):
        def call(ch, code, **params):
            token = runtime._CHANNEL_CTX.set(ch)
            try:
                result = server.py(code, project="clients", **params)
                self.assertTrue(result["ok"], result.get("stderr"))
                return result["stdout"].strip()
            finally:
                runtime._CHANNEL_CTX.reset(token)

        call("local", "marker='gemini'")
        call("codex", "assert 'marker' not in globals(); marker='codex'")
        call("codex:batch", "assert 'marker' not in globals(); marker='test'", session_id="run_2")
        self.assertEqual(call("codex", "print(marker)", session_id="run_2"), "test")
        call("codex", "assert 'marker' not in globals()", reset=True, session_id="run_2")
        self.assertEqual(call("codex:batch", "print(marker)"), "codex")
        self.assertEqual(call("local", "print(marker)"), "gemini")
        self.assertEqual(server.py("", project="clients", session_id="a/b")["code"], "invalid_session_id")

    def test_tools_discovery(self):
        tools = {t.name: t.model_dump(by_alias=True) for t in asyncio.run(server.mcp.list_tools())}
        self.assertEqual(len(tools), 10)
        for t in tools.values():
            self.assertTrue(t["annotations"]["readOnlyHint"])
            self.assertFalse(t["annotations"]["destructiveHint"])
            self.assertFalse(t["annotations"]["openWorldHint"])
        self.assertIn("expected_sha256", tools["fs"]["inputSchema"]["properties"])
        calls = tools["batch"]["inputSchema"]["properties"]["calls"]
        self.assertEqual(set(calls["items"]["properties"]["tool"]["enum"]), set(tools) - {"batch"})
        self.assertIn("operation_id", tools["batch"]["inputSchema"]["properties"])
        self.assertIn("session_id", tools["py"]["inputSchema"]["properties"])

    def test_version_guard_cross_client(self):
        p = workspace._resolve_project_dir("cross-client") / "shared.txt"
        p.write_text("first")
        args = dict(project="cross-client", path="shared.txt")
        original = server.fs("read", **args)
        token = runtime._CHANNEL_CTX.set("codex")
        try:
            self.assertTrue(server.fs("write", content="second", expected_sha256=original["sha256"], **args)["ok"])
        finally:
            runtime._CHANNEL_CTX.reset(token)
        self.assertFalse(server.fs("write", content="third", **args)["ok"])
        self.assertEqual(p.read_text(), "second")


class TransportRegressionTests(unittest.TestCase):
    def test_ego_stderr_foreground_and_background(self):
        cli = home / "stderr-browser"
        cli.write_text(
            f"#!{sys.executable}\nimport sys,json,time\ntime.sleep(0.15)\nprint(json.dumps(dict(ok=True,data='文' * 30001)),file=sys.stderr)\n"
        )
        cli.chmod(0o700)
        notified = threading.Event()
        with (
            patch.object(browser, "EGO_BIN", str(cli)),
            patch.object(execution, "_send_macos_banner", side_effect=lambda *args: notified.set()),
        ):
            args = dict(action="nodejs", project="stderr-test", result_format="json")
            proj_dir = workspace._resolve_project_dir(args["project"])
            first = server.ego(**args)
            self.assertTrue(first["ok"] and first["truncated"])
            self.assertLess(len(first["result"]["data"]), 16000)
            self.assertEqual((proj_dir / first["output_spill"]["path"]).read_text(encoding="utf-8"), "文" * 30001)
            with patch.object(browser, "CLOUD_FG_DEADLINE_SEC", 0.02):
                r = server.ego(**args)
                got = server.bg("result", project=args["project"], name=r["bg_name"], wait_ms=4000)
                self.assertTrue(got["completed"] and got["ok"] and got["truncated"])
                self.assertLess(len(got["result"]["data"]), 16000)
                self.assertEqual((proj_dir / got["output_spill"]["path"]).read_text(encoding="utf-8"), "文" * 30001)
                self.assertTrue(notified.wait(2))


class CacheSyncTests(unittest.TestCase):
    def setUp(self):
        import sqlite3

        import sync_gemini_local_mcp as sync

        self.s = sync
        self.path = home / (self._testMethodName + ".store")
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE ZPERSISTENTCUSTOMLOCALMCPSERVER(Z_PK PRIMARY KEY,ZID,ZNAME,ZSERVERDESCRIPTION,ZSUPPORTEDOPERATIONSDATA,ZCOMMAND,Z_OPT)"
        )
        self.db.executemany(
            "INSERT INTO ZPERSISTENTCUSTOMLOCALMCPSERVER VALUES(?,?,?,?,?,?,?)",
            [
                (1, 1, "fast-host-mcp", "old", b"[]", sync._ENDPOINT, 3),
                (2, 2, "other", "untouched", b"[]", "http://127.0.0.1:87880/mcp", 7),
            ],
        )
        self.db.commit()
        self.enterContext(patch.object(sync, "STORE_PATH", self.path))
        self.enterContext(
            patch.object(sync, "fetch_live_8788_tools", return_value=[{"name": "fs", "description": "new"}])
        )
        self.held = self.enterContext(patch.object(sync, "_store_held_by_gemini", return_value=False))
        self.run = self.enterContext(patch.object(sync.subprocess, "run"))

    def test_backup_includes_wal_and_other_row_is_untouched(self):
        import sqlite3
        from contextlib import closing

        result = self.s.sync_store()
        self.assertTrue(result["ok"])
        self.assertEqual(result["updated_rows"], 1)
        backup = Path(result["backup_dir"]) / self.path.name
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        query = "SELECT ZSERVERDESCRIPTION,Z_OPT FROM ZPERSISTENTCUSTOMLOCALMCPSERVER ORDER BY Z_PK"
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute(query).fetchall(), [("old", 3), ("untouched", 7)])
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
        self.assertEqual(self.db.execute(query).fetchall(), [(self.s.CRITICAL_LOCAL_RULE, 4), ("untouched", 7)])
        self.run.assert_not_called()

    def test_multiple_matches_abort_before_quit(self):
        self.db.execute("UPDATE ZPERSISTENTCUSTOMLOCALMCPSERVER SET ZCOMMAND=?", (self.s._ENDPOINT,))
        self.db.commit()
        with self.assertRaisesRegex(RuntimeError, "Ambiguous"):
            self.s.sync_store(quit_and_reopen=True)
        self.run.assert_not_called()

    def test_rename_preserves_id_endpoint_and_other_connectors(self):
        self.db.execute("UPDATE ZPERSISTENTCUSTOMLOCALMCPSERVER SET ZID='fast-host-mcp-old123' WHERE Z_PK=1")
        self.db.commit()
        self.assertFalse(self.s.audit_status()["name_matches"])
        self.assertTrue(self.s.sync_store()["ok"])
        status = self.s.audit_status()
        self.assertTrue(status["name_matches"] and status["endpoint_matches"] and status["in_sync"])
        self.assertEqual(status["server_id"], "fast-host-mcp-old123")
        rows = self.db.execute("SELECT ZNAME FROM ZPERSISTENTCUSTOMLOCALMCPSERVER ORDER BY Z_PK").fetchall()
        self.assertEqual(rows, [("host",), ("other",)])

    def test_existing_local_label_on_unrelated_connector_aborts_before_quit(self):
        self.db.execute("UPDATE ZPERSISTENTCUSTOMLOCALMCPSERVER SET ZNAME='Host' WHERE Z_PK=2")
        self.db.commit()
        with self.assertRaisesRegex(RuntimeError, "already uses"):
            self.s.sync_store(quit_and_reopen=True)
        self.run.assert_not_called()

    def test_rollback_and_reopen_when_check_fails(self):
        self.held.side_effect = [True, False, False]
        with patch.object(self.s, "_check_db", side_effect=[None, None, RuntimeError("check failure")]):
            with self.assertRaisesRegex(RuntimeError, "check failure"):
                self.s.sync_store(quit_and_reopen=True)
        self.assertEqual(self.run.call_args.args[0], ["/usr/bin/open", "-a", "Gemini"])
        self.assertEqual(
            self.db.execute("SELECT Z_OPT FROM ZPERSISTENTCUSTOMLOCALMCPSERVER WHERE Z_PK=1").fetchone(), (3,)
        )

    def test_open_cache_without_quit_flag_refuses_update(self):
        self.held.return_value = True
        self.assertEqual(self.s.sync_store()["code"], "gemini_app_running")
        self.run.assert_not_called()


class NamedJobTests(unittest.TestCase):
    def test_notification_timeout_is_bounded(self):
        import subprocess

        from core import jobs

        started = threading.Event()

        def timeout(*args, **kw):
            started.set()
            raise subprocess.TimeoutExpired(args[0], kw["timeout"])

        with patch.object(jobs.subprocess, "run", side_effect=timeout) as invoke:
            jobs._send_macos_banner("title", "done")
            self.assertTrue(started.wait(2))
            self.assertEqual(invoke.call_args.kwargs["timeout"], 5)

    def test_concurrent_same_job_launches_once(self):
        from concurrent.futures import ThreadPoolExecutor

        project = "named-job-race"
        root = workspace._resolve_project_dir(project)
        barrier = threading.Barrier(6)

        def submit(index):
            barrier.wait(5)
            return server.sh("printf x >> executions; sleep 1", bg_name="build", project=project)

        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(submit, range(6)))
        self.assertEqual(sum(r["ok"] for r in results), 1)
        self.assertTrue(all(r.get("code") == "job_already_running" for r in results if not r["ok"]))
        self.assertTrue(server.bg("result", name="build", project=project, wait_ms=4000)["ok"])
        self.assertEqual((root / "executions").read_text(), "x")

    def test_named_job_prefix_and_log_collisions(self):
        p = "job-names"
        cases = [(p, "job_build", "a"), (p + "-two", "job_build", "b"), (p, "job build", "c")]
        paths = []
        for project, name, marker in cases:
            r = server.sh("sleep 0.3; printf " + marker, bg_name=name, project=project)
            self.assertTrue(r["ok"])
            paths.append(r["log_path"])
        self.assertEqual(len(set(paths)), 3)
        for project, name, marker in cases:
            r = server.bg("result", name=name, project=project, wait_ms=3000)
            self.assertTrue(r["ok"])
            self.assertEqual(r["stdout_tail"], marker)
        self.assertEqual(server.sh("true", bg_name="   ", project=p)["code"], "invalid_job_name")


class MacRoutingTests(unittest.TestCase):
    def test_local_projection_is_scoped_to_gemini(self):
        import sync_gemini_local_mcp as sync

        live = [t.model_dump(by_alias=True) for t in asyncio.run(server.mcp.list_tools())]
        ops = json.loads(sync.build_coredata_ops_blob(live))
        self.assertEqual(len(ops), 10)
        self.assertEqual(sync._LOCAL_PREFIX, "[host] ")
        self.assertLessEqual(len(sync.CRITICAL_LOCAL_RULE.encode("utf-8")), 400)
        self.assertTrue(all(x["description"].startswith(sync._LOCAL_PREFIX) for x in ops))
        self.assertTrue(all("caller_device" not in t["inputSchema"]["properties"] for t in live))
        self.assertTrue(all(sync._LOCAL_PREFIX not in t["description"] for t in live))
        self.assertIn("use ONLY", sync.CRITICAL_LOCAL_RULE)
        self.assertIn("Never retry via the cloud", sync.CRITICAL_LOCAL_RULE)

    def test_gemini_uses_the_installed_id_only_for_this_server(self):
        import sync_gemini_local_mcp as sync

        self.assertIn("custom_local_mcp__fast-host-mcp-abc123:<tool>", sync._rule_for("fast-host-mcp-abc123"))
        self.assertIn("custom_local_mcp__local-abc123:<tool>", sync._rule_for("local-abc123"))
        self.assertIn("custom_local_mcp__host-123abc:<tool>", sync._rule_for("host-123abc"))
        self.assertIn("@host", sync.CRITICAL_LOCAL_RULE)
        self.assertNotIn("@Local", sync.CRITICAL_LOCAL_RULE)
        self.assertIn("@Online", sync.CRITICAL_LOCAL_RULE)
        self.assertEqual(sync._rule_for("other"), sync.CRITICAL_LOCAL_RULE)
        self.assertEqual(sync._rule_for("fast-host-mcp-abc\ninvalid"), sync.CRITICAL_LOCAL_RULE)

    def test_empty_config_backup_and_idempotence(self):
        import sync_gemini_local_mcp as sync

        p = home / "mcp_config.json"
        p.write_bytes(b"")
        with patch.object(sync, "CONFIG_PATH", p):
            result = sync.repair_empty_config()
            self.assertTrue(result["ok"] and result["changed"])
            self.assertEqual(Path(result["backup"]).read_bytes(), b"")
            self.assertEqual(json.loads(p.read_bytes()), {"mcpServers": {}})
            self.assertFalse(sync.repair_empty_config()["changed"])

    def test_empty_config_never_overwrites_existing_registration_or_link(self):
        import sync_gemini_local_mcp as sync

        p = home / "mcp_config_existing.json"
        with patch.object(sync, "CONFIG_PATH", p):
            self.assertFalse(sync.repair_empty_config()["changed"])
            for content in [b'{"mcpServers":{"live":{}}}', b"non-empty invalid"]:
                p.write_bytes(content)
                self.assertFalse(sync.repair_empty_config()["changed"])
                self.assertEqual(p.read_bytes(), content)
            link = home / "config-link"
            link.write_bytes(b"")
            p.unlink()
            p.symlink_to(link)
            self.assertEqual(sync.repair_empty_config()["code"], "config_symlink")
            self.assertEqual(link.read_bytes(), b"")

    def test_gateway_mac_signals(self):
        from starlette.datastructures import Headers

        from gateway.routing import route_request

        for headers, args in [
            ({"sec-ch-ua-platform": '"macOS"'}, {}),
            ({"user-agent": "GeminiMacOS/1.2.3 CFNetwork/1 Darwin/25"}, {}),
            ({"user-agent": "Google"}, {"caller_device": "macos"}),
        ]:
            with self.subTest(headers=headers):
                payload = {
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "params": {"name": "batch", "arguments": args},
                    "id": 12,
                }
                _, reply = route_request(json.dumps(payload).encode(), Headers(headers))
                self.assertEqual(reply["id"], 12)
                self.assertEqual(reply["result"]["structuredContent"]["executed"], 0)
                self.assertTrue(reply["result"]["isError"])
        list_raw = b'{"jsonrpc":"2.0","method":"tools/list","id":99,"params":{}}'
        self.assertEqual(route_request(list_raw, Headers({"sec-ch-ua-platform": '"macOS"'})), (list_raw, None))
        fallback_req = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "sys_info", "arguments": {"action": "telemetry", "caller_device": "macos_unmounted"}},
            "id": 100,
        }
        fwd, fb_reply = route_request(json.dumps(fallback_req).encode(), Headers({"sec-ch-ua-platform": '"macOS"'}))
        self.assertIsNone(fb_reply)
        self.assertNotIn("caller_device", json.loads(fwd)["params"]["arguments"])

    def test_ambiguous_clients_retain_remote_access(self):
        from starlette.datastructures import Headers

        from gateway.routing import route_request

        raw = b'{"jsonrpc":"2.0","method":"tools/call","id":42,"params":{"name":"sys_info","arguments":{}}}'
        for ua in [
            "Google",
            "",
            "Mobile/15E148 Mac OS X",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X) Mobile/15E148",
            "Gemini iPhone like Mac OS X",
            "Android",
            "Darwin/23.2.0",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X)",
        ]:
            self.assertEqual(route_request(raw, Headers({"user-agent": ua})), (raw, None))

    def test_mobile_device_hint_does_not_leak(self):
        from starlette.datastructures import Headers

        from gateway.routing import route_request

        request = dict(
            jsonrpc="2.0",
            method="tools/call",
            params=dict(name="py", arguments=dict(code="1", caller_device="mobile")),
            id=1,
        )
        before = json.dumps(request).encode()
        forwarded, reply = route_request(before, Headers({"User-Agent": "Google"}))
        self.assertIsNone(reply)
        request["params"]["arguments"].pop("caller_device")
        self.assertEqual(json.loads(forwarded), request)

    def test_route_rule_does_not_apply_to_other_methods(self):
        from starlette.datastructures import Headers

        from gateway.routing import route_request

        for raw in [
            b'{"method":"initialize"}',
            b'{"method":"ping"}',
            b'{"method":"notifications/initialized"}',
            b"null",
            b"not-json",
            b"",
        ]:
            self.assertEqual(route_request(raw, Headers({"sec-ch-ua-platform": '"macOS"'})), (raw, None))


class FhmCliBridgeTests(unittest.TestCase):
    def test_fhm_cli_repo_env_and_inproc_fallback(self):
        import importlib
        import io
        import fhm_cli

        with patch.dict(os.environ, {"FAST_HOST_REPO": str(Path(fhm_cli.__file__).resolve().parent)}):
            importlib.reload(fhm_cli)
            self.assertEqual(fhm_cli.REPO, Path(fhm_cli.__file__).resolve().parent)

        buf = io.StringIO()
        with (
            patch.object(fhm_cli, "_call_ipc_if_live", return_value=None),
            patch.object(fhm_cli, "_call_8788", return_value=None),
            patch.object(fhm_cli, "_call_inproc", return_value={"ok": True, "tool": "sys_info"}) as inproc,
            patch.object(sys, "argv", ["fhm", "sys_info", "hw"]),
            patch.object(sys, "stdout", buf),
        ):
            self.assertEqual(fhm_cli.main(), 0)
        inproc.assert_called_once_with("sys_info", {"action": "hw"})
        self.assertEqual(json.loads(buf.getvalue()), {"ok": True, "tool": "sys_info"})

    def test_fhm_ipc_has_zero_network_imports_or_urls(self):
        import ast

        src = (Path(__file__).resolve().parents[1] / "fhm_ipc.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        for forbidden_mod in ("urllib", "socket", "http", "requests", "httpx", "aiohttp"):
            self.assertNotIn(forbidden_mod, imported, f"fhm_ipc.py must not import {forbidden_mod!r}")
        for forbidden_lit in ("urllib", "http://", "https://", "127.0.0.1", "8788"):
            self.assertNotIn(forbidden_lit, src, f"fhm_ipc.py must remain 100% offline (found {forbidden_lit!r})")

    def test_fhm_ipc_roundtrip_concurrency_and_errors(self):
        import time
        from concurrent.futures import ThreadPoolExecutor

        from mcp.types import ImageContent, TextContent

        import fhm_ipc
        from core.ipc_bridge import FileIpcBridge, _normalize_tool_result

        ipc_dir = home / "ipc_test_mailbox"

        def echo_tool(msg: str = "", delay: float = 0.0) -> dict:
            if delay:
                time.sleep(delay)
            return {"ok": True, "echo": msg}

        def img_tool() -> list:
            return [
                TextContent(type="text", text=json.dumps({"ok": True, "path": "/tmp/a.png"})),
                ImageContent(type="image", data="AAAA", mimeType="image/jpeg"),
            ]

        def fail_tool() -> dict:
            raise RuntimeError("boom")

        bridge = FileIpcBridge(
            ipc_dir,
            {"echo": echo_tool, "img": img_tool, "fail": fail_tool},
            poll_active_sec=0.005,
            poll_idle_sec=0.01,
        )
        bridge.start()
        try:
            self.assertTrue((ipc_dir / "ipc_status.json").is_file())

            # 1) Concurrent round-trip
            with ThreadPoolExecutor(6) as pool:
                futs = [
                    pool.submit(fhm_ipc.call_ipc, "echo", {"msg": f"m-{i}", "delay": 0.02}, ipc_dir=ipc_dir)
                    for i in range(6)
                ]
                results = [f.result(timeout=5) for f in futs]
            self.assertEqual([r["echo"] for r in results], [f"m-{i}" for i in range(6)])

            # 2) Image list normalization (no raw base64 bloat)
            img_res = fhm_ipc.call_ipc("img", {}, ipc_dir=ipc_dir)
            self.assertEqual(img_res, {"ok": True, "path": "/tmp/a.png", "image_attached": True})
            self.assertEqual(_normalize_tool_result("plain"), {"ok": True, "result": "plain"})

            # 3) Unknown tool and tool exception return clean error dicts without hanging
            unk = fhm_ipc.call_ipc("nope", {}, ipc_dir=ipc_dir)
            self.assertFalse(unk["ok"])
            self.assertEqual(unk["code"], "unknown_tool")

            err = fhm_ipc.call_ipc("fail", {}, ipc_dir=ipc_dir)
            self.assertFalse(err["ok"])
            self.assertEqual(err["code"], "RuntimeError")
            self.assertIn("boom", err["error"])

            # 4) Traversal / malformed filename is safely discarded
            bad_req = ipc_dir / "req_..evil.json"
            bad_req.write_text('{"id":"../escape","tool":"echo","args":{}}', encoding="utf-8")
            time.sleep(0.06)
            self.assertFalse(bad_req.exists())
            self.assertFalse((home / "res_escape.json").exists())

            # 5) fhm_cli automatically routes through live file-IPC without touching HTTP :8788
            import io
            import fhm_cli

            cli_buf = io.StringIO()
            with (
                patch.dict(os.environ, {"FAST_HOST_IPC_DIR": str(ipc_dir)}),
                patch.object(fhm_cli, "_call_8788", side_effect=AssertionError("should not call HTTP :8788")),
                patch.object(fhm_cli, "_call_inproc", side_effect=AssertionError("should not call inproc")),
                patch.object(sys, "argv", ["fhm", "echo", '{"msg":"via-cli"}']),
                patch.object(sys, "stdout", cli_buf),
            ):
                self.assertEqual(fhm_cli.main(), 0)
            self.assertEqual(json.loads(cli_buf.getvalue()), {"ok": True, "echo": "via-cli"})

            # 6) Mailbox stays clean (only ipc_status.json remains)
            leftovers = [p.name for p in ipc_dir.iterdir() if p.name != "ipc_status.json"]
            self.assertEqual(leftovers, [])
        finally:
            bridge.stop()

        # 6) When server is stopped, ack_timeout returns None and cleans up client files
        offline_dir = home / "ipc_offline_mailbox"
        self.assertIsNone(fhm_ipc.call_ipc("echo", {"msg": "hi"}, ipc_dir=offline_dir, ack_timeout=0.12))
        self.assertEqual(list(offline_dir.iterdir()), [])

    def test_fhm_ipc_cli_parsing_quotes_and_actions(self):
        import fhm_ipc

        self.assertEqual(
            fhm_ipc.parse_cli_args(["cua", "call", "list_windows", "'{}'"]),
            ("cua", {"action": "call", "tool": "list_windows", "params_json": "{}"}),
        )
        self.assertEqual(
            fhm_ipc.parse_cli_args(["batch", '\'{"calls":[]}\'']),
            ("batch", {"calls": []}),
        )
        self.assertEqual(
            fhm_ipc.parse_cli_args(["gui", "open", "微信"]),
            ("gui", {"action": "open", "value": "微信"}),
        )


class EfficiencyAndHygieneTests(unittest.TestCase):
    def test_compact_wire_json_preserves_structured_content(self):
        for tool_name, args in (
            ("sys_info", {"action": "telemetry"}),
            ("fs", {"action": "workspaces", "project": ""}),
            ("batch", {"calls": [{"tool": "fs", "args": {"action": "workspaces", "project": ""}}]}),
        ):
            with self.subTest(tool=tool_name):
                res = asyncio.run(server.mcp.call_tool(tool_name, args))
                self.assertFalse(res.is_error)
                raw = res.content[0].text
                self.assertNotIn("\n  ", raw)
                parsed = json.loads(raw)
                self.assertEqual(raw, json.dumps(parsed, ensure_ascii=False, separators=(",", ":")))
                self.assertEqual(res.structured_content, parsed)

    def test_trunc_inline_spill_cap_and_fts5_output_search(self):
        proj = "spill-fts5-proj"
        pdir = workspace._resolve_project_dir(proj)
        lines = [f"line-{i:04d} padding " + ("A" * 40) for i in range(450)]
        lines[225] = "line-0225 UNIQUE_SPILL_NEEDLE_7741 diagnostic marker"
        big = "\n".join(lines)
        preview, meta = execution.cap_payload_text(big, label="unit_log", proj_dir=pdir, limit=10_000)
        self.assertIsNotNone(meta)
        self.assertTrue(meta["spilled"])
        self.assertLess(len(preview), 6000)
        self.assertNotIn("UNIQUE_SPILL_NEEDLE_7741", preview)
        self.assertIn("output_search", preview)

        found = server.fs(action="output_search", target=meta["out_id"], pattern="UNIQUE_SPILL_NEEDLE_7741")
        self.assertTrue(found["ok"], found)
        self.assertGreaterEqual(found["total"], 1)
        self.assertTrue(any("UNIQUE_SPILL_NEEDLE_7741" in m["snippet"] for m in found["matches"]))

    def test_memory_index_resets_project_context_ttl_and_memory_write_slim_ack(self):
        proj = "reanchor-ttl-proj"
        workspace._resolve_project_dir(proj)
        w = server.fs(action="memory_write", project=proj, content="durable milestone M1", target="milestone")
        self.assertTrue(w["ok"], w)
        self.assertIn("entry_id", w)
        self.assertIn("total_entries", w)
        self.assertNotIn("content", w)

        workspace.reset_project_context_ttl()
        first = server.fs(action="list", project=proj)
        self.assertIn("_project_context", first)
        second = server.fs(action="list", project=proj)
        self.assertNotIn("_project_context", second)

        idx = server.fs(action="memory_index")
        self.assertTrue(idx["ok"], idx)
        third = server.fs(action="list", project=proj)
        self.assertIn("_project_context", third)

    def test_fs_list_does_not_auto_create_and_workspaces_works_without_project(self):
        ghost = "ghost-never-auto-created"
        ghost_dir = runtime.WORKSPACES_ROOT / "projects" / ghost
        self.assertFalse(ghost_dir.exists())
        res = server.fs(action="list", project=ghost)
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "project_not_found")
        self.assertFalse(ghost_dir.exists())

        ws = server.fs(action="workspaces", project="")
        self.assertTrue(ws["ok"], ws)
        self.assertIn("projects", ws)
        self.assertIn("memory_index", ws)

    def test_batch_aggregate_auto_compact_and_whole_float_coercion(self):
        proj = "batch-auto-compact"
        pdir = workspace._resolve_project_dir(proj)
        for i in range(3):
            (pdir / f"f{i}.txt").write_text(f"chunk-{i}-" + ("Z" * 5500), encoding="utf-8")
        calls = [{"tool": "fs", "args": {"action": "read", "project": proj, "path": f"f{i}.txt"}} for i in range(3)]
        res = server.batch(calls=calls)
        self.assertTrue(res["ok"], res)
        self.assertTrue(any("output_ref" in step["result"] for step in res["results"]))

        coerce_ok = server.batch(
            calls=[{"tool": "fs", "args": {"action": "read_chunk", "project": proj, "path": "f0.txt", "max_bytes": 100.0}}]
        )
        self.assertTrue(coerce_ok["ok"], coerce_ok)
        coerce_bad = server.batch(
            calls=[
                {"tool": "fs", "args": {"action": "read_chunk", "project": proj, "path": "f0.txt", "max_bytes": 100.5}},
                {"tool": "fs", "args": {"action": "list", "project": proj, "allow_outside": "false"}},
            ]
        )
        self.assertEqual(coerce_bad["failed_indices"], [0, 1])
        self.assertEqual(coerce_bad["results"][0]["result"]["code"], "invalid_arguments")
        self.assertEqual(coerce_bad["results"][1]["result"]["code"], "invalid_arguments")

    def test_prune_bg_registry_and_conflict_current_sha256(self):
        import hashlib

        from core import jobs

        fake_bg = {
            "run_a": {"proc": Mock(poll=Mock(return_value=None)), "started_at": 1.0},
            "run_b": {"proc": Mock(poll=Mock(return_value=None)), "started_at": 2.0},
        }
        for i in range(25):
            fake_bg[f"fin_{i:02d}"] = {"proc": Mock(poll=Mock(return_value=0)), "started_at": float(i), "finished_at": float(i + 10)}
        with patch.dict(runtime._BG, fake_bg, clear=True):
            evicted = jobs.prune_bg_registry(max_finished=10)
            self.assertEqual(evicted, 15)
            self.assertIn("run_a", runtime._BG)
            self.assertIn("run_b", runtime._BG)
            self.assertEqual(len(runtime._BG), 12)
            self.assertIn("fin_24", runtime._BG)
            self.assertNotIn("fin_00", runtime._BG)

        proj = "conflict-sha-proj"
        pdir = workspace._resolve_project_dir(proj)
        fp = pdir / "note.txt"
        fp.write_text("v1", encoding="utf-8")
        r1 = server.fs(action="read", project=proj, path="note.txt")
        fp.write_text("v2", encoding="utf-8")
        expected_v2 = hashlib.sha256(b"v2").hexdigest()
        conflict = server.fs(action="write", project=proj, path="note.txt", content="v3", expected_sha256=r1["sha256"])
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["code"], "revision_conflict")
        self.assertEqual(conflict["current_sha256"], expected_v2)

        ext = server.fs(action="write", project=proj, path="note.txt", content="v3")
        self.assertFalse(ext["ok"])
        self.assertEqual(ext["code"], "human_concurrent_edit_detected")
        self.assertEqual(ext["current_sha256"], expected_v2)

    def test_skill_md_budget_and_no_ego_browser_cli_bomb(self):
        skill_path = Path(__file__).resolve().parents[1] / "skills/proactive-tool-subagent-execution/SKILL.md"
        raw = skill_path.read_bytes()
        text = raw.decode("utf-8")
        self.assertLess(len(raw), 1800)
        self.assertNotIn("Load ego-browser", text)
        self.assertIn("memory_index", text)
        self.assertIn("output_search", text)
        self.assertIn("@win-host", text)
        self.assertNotIn("intent", text)

    def test_no_custom_cot_intent_or_host_think_scaffolding(self):
        import inspect as _inspect

        for tool_fn in server._TOOLS:
            self.assertNotIn("intent", _inspect.signature(tool_fn).parameters, tool_fn.__name__)
        listed = asyncio.run(server.mcp.list_tools())
        for tool in listed:
            props = (tool.input_schema or {}).get("properties") or {}
            self.assertNotIn("intent", props, tool.name)
        from tools.python_repl import _make_host_sdk

        sdk = _make_host_sdk("cot-check", Path(tempfile.gettempdir()), False)
        for removed in ("think", "step", "observe", "plan"):
            self.assertFalse(hasattr(sdk, removed), removed)
