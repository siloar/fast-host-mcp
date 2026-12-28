"""Comprehensive isolated unit & integration tests for the project control plane,
code intelligence, read-only git, verify runner, fs/ego ergonomics, and dashboard ops.

IMPORTANT: Never import core.runtime, core.workspace, server, tools.*, or gateway.*
at module level so `unittest discover -s tests` stays strictly isolated from the host
user's real ~/Projects, ~/Workspaces, and memory_index.db.
"""

from __future__ import annotations

import asyncio
import gzip
import http.server
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_REPO_MODULE_PREFIXES = (
    "core.",
    "tools.",
    "gateway.",
)
_REPO_MODULE_EXACT = {
    "server",
    "cloud_gateway",
    "core",
    "tools",
    "gateway",
    "ops_verify_and_pack",
    "sync_gemini_local_mcp",
}


def _is_repo_module(name: str) -> bool:
    return name in _REPO_MODULE_EXACT or name.startswith(_REPO_MODULE_PREFIXES)


def _evict_repo_modules(keep: set[str]) -> None:
    proxy_mod = sys.modules.get("gateway.proxy")
    pool = getattr(proxy_mod, "_PROXY_POOL", None) if proxy_mod is not None else None
    if pool is not None:
        try:
            pool.shutdown(wait=False)
        except Exception:
            pass
    for mod_name in list(sys.modules):
        if _is_repo_module(mod_name) and mod_name not in keep:
            sys.modules.pop(mod_name, None)


def _run_git_cmd(cwd: Path, *args: str) -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        raise unittest.SkipTest("git executable is required")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }
    proc = subprocess.run(
        [git_bin, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout


def _init_git_repo(repo_dir: Path, initial_files: dict[str, str] | None = None) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git_cmd(repo_dir, "init", "-b", "main")
    _run_git_cmd(repo_dir, "config", "user.name", "Test Author")
    _run_git_cmd(repo_dir, "config", "user.email", "test@example.com")
    files = initial_files if initial_files is not None else {"README.md": "# demo\n"}
    for rel, body in files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(body, encoding="utf-8")
    _run_git_cmd(repo_dir, "add", ".")
    _run_git_cmd(repo_dir, "commit", "-m", "initial commit")
    return repo_dir


def setUpModule() -> None:
    global home, server, runtime, workspace, permissions, projects, codeintel, git_ops, verify_mod
    global checkpoints, telemetry, browser, filesystem, project_tool

    # Preserve modules already loaded prior to this module (e.g. core.memory from test_memory.py)
    # unless core.runtime was already loaded from an earlier module whose tempdir was torn down.
    pre_loaded = set(sys.modules)
    keep_on_teardown = {m for m in pre_loaded if _is_repo_module(m) and m in {"core", "core.memory"}}
    if "core.runtime" in sys.modules:
        _evict_repo_modules(keep_on_teardown)

    folder = tempfile.TemporaryDirectory(prefix="fhm_projects_test_")
    unittest.addModuleCleanup(folder.cleanup)
    home = Path(folder.name).resolve()

    env_updates = {
        "HOME": str(home),
        "FAST_HOST_RUNTIME_DIR": str(home / "runtime"),
        "FAST_HOST_MEMORY_DB": str(home / "memory_index.db"),
    }
    env_patch = patch.dict(os.environ, env_updates, clear=False)
    env_patch.start()
    prev_scan_roots = os.environ.pop("FAST_HOST_SCAN_ROOTS", None)

    def _restore_env() -> None:
        if prev_scan_roots is not None:
            os.environ["FAST_HOST_SCAN_ROOTS"] = prev_scan_roots
        else:
            os.environ.pop("FAST_HOST_SCAN_ROOTS", None)
        env_patch.stop()

    unittest.addModuleCleanup(_restore_env)
    unittest.addModuleCleanup(setattr, sys, "stdout", sys.stdout)
    unittest.addModuleCleanup(setattr, sys, "stderr", sys.stderr)
    # Evict repo modules loaded by this module BEFORE restoring env/cleaning tempdir,
    # so subsequent test modules (e.g. test_regressions.py) get a completely clean import.
    unittest.addModuleCleanup(_evict_repo_modules, keep_on_teardown)

    import server as _server
    from core import (
        checkpoints as _checkpoints,
        codeintel as _codeintel,
        git_ops as _git_ops,
        permissions as _permissions,
        projects as _projects,
        runtime as _runtime,
        telemetry as _telemetry,
        verify as _verify,
        workspace as _workspace,
    )
    from tools import browser as _browser, filesystem as _filesystem, project as _project_tool

    server = _server
    runtime = _runtime
    workspace = _workspace
    permissions = _permissions
    projects = _projects
    codeintel = _codeintel
    git_ops = _git_ops
    verify_mod = _verify
    checkpoints = _checkpoints
    telemetry = _telemetry
    browser = _browser
    filesystem = _filesystem
    project_tool = _project_tool

    if (
        runtime.WORKSPACES_ROOT != home / "Workspaces"
        or not runtime.BG_LOG_DIR.is_relative_to(home)
        or not runtime.AUDIT_LOG.is_relative_to(home)
    ):
        raise RuntimeError("Isolated runtime paths were not bound to temporary HOME")


class _IsolatedCase(unittest.TestCase):
    """Per-test database, workspace directories, and in-memory state isolation."""

    def setUp(self) -> None:
        for sub in ("Projects", "Workspaces", ".Trash"):
            target = home / sub
            if target.exists():
                shutil.rmtree(target)
            target.mkdir(parents=True, exist_ok=True)
        for zone in ("projects", "ops", "inbox", "links"):
            (home / "Workspaces" / zone).mkdir(parents=True, exist_ok=True)

        self.db_path = home / f"mem_{self._testMethodName}.sqlite3"
        if self.db_path.exists():
            self.db_path.unlink()
        self.enterContext(patch.dict(os.environ, {"FAST_HOST_MEMORY_DB": str(self.db_path)}))
        os.environ.pop("FAST_HOST_SCAN_ROOTS", None)

        workspace._BOOTSTRAPPED_PROJECTS.clear()
        workspace._PROJECT_EVENTS.clear()
        workspace._LAST_PROJ_SCAN_NS.clear()
        runtime._AGENT_FILE_HASHES.clear()
        runtime._AGENT_FILE_MTIMES.clear()
        runtime._NOTIFIED_EXT_MTIMES.clear()
        with telemetry._IN_FLIGHT_LOCK:
            telemetry._IN_FLIGHT.clear()
            telemetry._THOUGHT_TRACE.clear()


class ProjectRegistryTests(_IsolatedCase):
    def test_dynamic_scan_roots_env_and_workspace_state(self) -> None:
        default_roots = [r.resolve() for r in projects.get_scan_roots()]
        self.assertIn((home / "Projects").resolve(), default_roots)
        self.assertIn((home / "Workspaces" / "projects").resolve(), default_roots)
        self.assertIn((home / "Workspaces" / "links").resolve(), default_roots)

        # Persisted scan_roots in workspace_state merges dynamically
        extra_dir = home / "ExtraRepos"
        extra_dir.mkdir()
        from core.memory import _connect

        conn = _connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO workspace_state(key, value, updated_epoch) VALUES ('scan_roots', ?, 1.0)",
                (json.dumps([str(extra_dir), str(extra_dir)]),),
            )
            conn.commit()
        finally:
            conn.close()
        merged_roots = [r.resolve() for r in projects.get_scan_roots()]
        self.assertEqual(merged_roots.count(extra_dir.resolve()), 1)

        # FAST_HOST_SCAN_ROOTS overrides dynamically (both os.pathsep and comma)
        custom_a = home / "ScanA"
        custom_b = home / "ScanB"
        custom_a.mkdir()
        custom_b.mkdir()
        with patch.dict(os.environ, {"FAST_HOST_SCAN_ROOTS": f"{custom_a}{os.pathsep}{custom_b}"}):
            env_roots = [r.resolve() for r in projects.get_scan_roots()]
            self.assertEqual(env_roots, [custom_a.resolve(), custom_b.resolve()])
        with patch.dict(os.environ, {"FAST_HOST_SCAN_ROOTS": f"{custom_a},{custom_b}"}):
            comma_roots = [r.resolve() for r in projects.get_scan_roots()]
            self.assertEqual(comma_roots, [custom_a.resolve(), custom_b.resolve()])

    def test_scan_projects_git_markers_symlink_dedup_and_skeletons(self) -> None:
        # 1. External git repo with Python + uv
        py_repo = _init_git_repo(
            home / "Projects" / "alpha-py",
            {"pyproject.toml": "[project]\nname='alpha'\n", "uv.lock": "version = 1\n"},
        )
        # 2. Marker-based projects across stacks
        node_dir = home / "Projects" / "beta-node"
        node_dir.mkdir()
        (node_dir / "package.json").write_text('{"name":"beta"}', encoding="utf-8")
        (node_dir / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n", encoding="utf-8")

        rust_dir = home / "Projects" / "gamma-rs"
        rust_dir.mkdir()
        (rust_dir / "Cargo.toml").write_text('[package]\nname="gamma"\n', encoding="utf-8")

        go_dir = home / "Projects" / "delta-go"
        go_dir.mkdir()
        (go_dir / "go.mod").write_text("module example.com/delta\n", encoding="utf-8")

        # 3. Unmarked folder should be skipped
        unmarked = home / "Projects" / "random-notes"
        unmarked.mkdir()
        (unmarked / "hello.txt").write_text("just a note", encoding="utf-8")

        # 4. Symlink duplicate in Workspaces/links pointing to Projects/alpha-py
        (home / "Workspaces" / "links" / "alpha-alias").symlink_to(py_repo)

        # 5. Workspace project with real user file + lowercase duplicate symlink
        ws_real = home / "Workspaces" / "projects" / "MixedCaseApp"
        (ws_real / "src").mkdir(parents=True)
        (ws_real / "PROJECT.md").write_text("# MixedCaseApp\n", encoding="utf-8")
        (ws_real / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
        (home / "Workspaces" / "links" / "mixedcaseapp").symlink_to(ws_real)

        # 6. Scaffold-only empty skeleton
        ws_skel = home / "Workspaces" / "projects" / "empty-ghost"
        for sub in ("src", "assets", "outputs", ".scratch"):
            (ws_skel / sub).mkdir(parents=True)
        (ws_skel / "PROJECT.md").write_text("# empty-ghost\n", encoding="utf-8")

        scan = projects.scan_projects()
        self.assertTrue(scan["ok"])
        self.assertEqual(scan["added"], 6)
        self.assertEqual(scan["updated"], 0)
        self.assertEqual(scan["total"], 6)
        self.assertEqual(scan["empty_skeletons"], ["empty-ghost"])

        listed = projects.list_projects()
        by_slug = {p["slug"]: p for p in listed["projects"]}
        self.assertEqual(
            set(by_slug),
            {"alpha-py", "beta-node", "gamma-rs", "delta-go", "MixedCaseApp", "empty-ghost"},
        )
        self.assertNotIn("alpha-alias", by_slug)
        self.assertNotIn("mixedcaseapp", by_slug)
        self.assertNotIn("random-notes", by_slug)
        self.assertEqual(by_slug["alpha-py"]["stack"], "python-uv")
        self.assertEqual(by_slug["alpha-py"]["git_branch"], "main")
        self.assertEqual(by_slug["beta-node"]["stack"], "node-pnpm")
        self.assertEqual(by_slug["gamma-rs"]["stack"], "rust")
        self.assertEqual(by_slug["delta-go"]["stack"], "go")
        self.assertFalse(by_slug["MixedCaseApp"]["is_empty_skeleton"])
        self.assertTrue(by_slug["empty-ghost"]["is_empty_skeleton"])

        # Re-scan updates in-place with zero duplicates
        rescan = projects.scan_projects()
        self.assertEqual(rescan["added"], 0)
        self.assertEqual(rescan["updated"], 6)
        self.assertEqual(rescan["total"], 6)

    def test_registry_crud_link_unlink_create_pin_archive(self) -> None:
        # Reject broad roots and non-existent paths
        for bad_path, expected_code in (
            ("/", "invalid_project_path"),
            (str(home), "invalid_project_path"),
            (str(home / "Workspaces"), "invalid_project_path"),
            (str(home / "does-not-exist"), "path_not_found"),
        ):
            r = projects.link_project(bad_path)
            self.assertFalse(r["ok"])
            self.assertEqual(r["code"], expected_code)

        # Link external project & detect slug conflict
        ext_a = home / "CustomLocation" / "tool-a"
        ext_b = home / "CustomLocation" / "tool-b"
        ext_a.mkdir(parents=True)
        ext_b.mkdir(parents=True)
        (ext_a / "Makefile").write_text("test:\n\t@true\n", encoding="utf-8")
        (ext_a / "keep.txt").write_text("do not delete", encoding="utf-8")

        linked = projects.link_project(ext_a, slug="tool-a")
        self.assertTrue(linked["ok"])
        self.assertEqual(linked["slug"], "tool-a")
        self.assertEqual(linked["stack"], "make")

        conflict = projects.link_project(ext_b, slug="tool-a")
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["code"], "slug_conflict")

        # Create regular & inbox workspace projects
        created = projects.create_project("fresh-proj", description="My fresh workspace")
        self.assertTrue(created["ok"] and created["created"])
        self.assertTrue((Path(created["root_path"]) / "PROJECT.md").is_file())
        self.assertIn("My fresh workspace", (Path(created["root_path"]) / "PROJECT.md").read_text(encoding="utf-8"))

        created_inbox = projects.create_project("inbox/2026-12-26-note")
        self.assertTrue(created_inbox["ok"])
        self.assertEqual(created_inbox["source"], "inbox")

        # Pin sorting: pinned project sorts above unpinned when neither is active
        self.assertTrue(projects.pin_project("fresh-proj", pinned=True)["pinned"])
        listed = projects.list_projects()
        self.assertEqual(listed["projects"][0]["slug"], "fresh-proj")
        self.assertFalse(projects.pin_project("fresh-proj", pinned=False)["pinned"])

        # Archive active project clears active pointer and hides from default list
        self.assertTrue(projects.set_active_project("fresh-proj")["ok"])
        self.assertEqual(projects.get_active_project_slug(), "fresh-proj")
        arch = projects.archive_project("fresh-proj", archived=True)
        self.assertTrue(arch["ok"] and arch["archived"] and arch["cleared_active"])
        self.assertIsNone(projects.get_active_project())
        self.assertNotIn("fresh-proj", [p["slug"] for p in projects.list_projects()["projects"]])
        self.assertIn("fresh-proj", [p["slug"] for p in projects.list_projects(include_archived=True)["projects"]])
        self.assertTrue(projects.archive_project("fresh-proj", archived=False)["ok"])

        # Unlink clears active project if active, without deleting files on disk
        self.assertTrue(projects.set_active_project("tool-a")["ok"])
        unlinked = projects.unlink_project("tool-a")
        self.assertTrue(unlinked["ok"] and unlinked["cleared_active"])
        self.assertIsNone(projects.get_active_project())
        self.assertIsNone(projects.get_project("tool-a"))
        self.assertEqual((ext_a / "keep.txt").read_text(encoding="utf-8"), "do not delete")

    def test_active_project_fuzzy_match_and_ghost_creation_prevention(self) -> None:
        repo = _init_git_repo(home / "Projects" / "fast-host-demo")
        svc_a = _init_git_repo(home / "Projects" / "service-alpha")
        svc_b = _init_git_repo(home / "Projects" / "service-beta")
        self.assertTrue(projects.link_project(repo)["ok"])
        self.assertTrue(projects.link_project(svc_a)["ok"])
        self.assertTrue(projects.link_project(svc_b)["ok"])

        # Exact, case-insensitive, normalized separator, prefix, and fuzzy select
        for query, expected_mode in (
            ("fast-host-demo", "exact"),
            ("FAST-HOST-DEMO", "case_insensitive"),
            ("fast_host_demo", "normalized"),
            ("fast-ho", "prefix"),
            ("fast-host-demx", "fuzzy"),
        ):
            with self.subTest(query=query):
                res = projects.set_active_project(query)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["active_project"], "fast-host-demo")
                self.assertEqual(res["match_type"], expected_mode)
                self.assertEqual(projects.get_active_project()["slug"], "fast-host-demo")

        # Ambiguous query refused with suggestions
        amb = projects.set_active_project("service")
        self.assertFalse(amb["ok"])
        self.assertEqual(amb["code"], "project_not_found")
        self.assertTrue(amb["suggestions"])

        # Clear active project
        clr1 = projects.clear_active_project()
        self.assertTrue(clr1["ok"] and clr1["cleared"] and clr1["active_project"] is None)
        self.assertIsNone(projects.get_active_project())
        self.assertFalse(projects.clear_active_project()["cleared"])

        # Ghost-creation guard blocks typo auto-create on both bare slug and projects/<slug>
        for typo in ("fast-host-demx", "fast_host_demo", "projects/fast-host-demx"):
            with self.assertRaises(projects.ProjectFuzzyMatchError) as ctx:
                workspace._resolve_project_dir(typo, auto_create=True)
            self.assertIn("fast-host-demo", ctx.exception.suggestions)
            self.assertFalse((home / "Workspaces" / "projects" / typo.removeprefix("projects/")).exists())

        # Distinct delimiter-suffixed project & inbox/ are allowed
        v2_dir = workspace._resolve_project_dir("fast-host-demo-v2", auto_create=True)
        self.assertTrue(v2_dir is not None and v2_dir.is_dir())
        inbox_dir = workspace._resolve_project_dir("inbox/fast-host-demx", auto_create=True)
        self.assertTrue(inbox_dir is not None and inbox_dir.is_dir())

    def test_external_git_scratch_exclude_normal_and_worktree(self) -> None:
        ext_repo = _init_git_repo(home / "Projects" / "ext-repo", {"app.py": "x = 1\n"})
        exclude_file = ext_repo / ".git" / "info" / "exclude"

        # Normal external git repo
        self.assertTrue(projects.ensure_scratch_git_excluded(ext_repo))
        self.assertFalse(projects.ensure_scratch_git_excluded(ext_repo))  # idempotent
        txt = exclude_file.read_text(encoding="utf-8")
        self.assertEqual(txt.splitlines().count(".scratch/"), 1)

        (ext_repo / ".scratch").mkdir()
        (ext_repo / ".scratch" / "temp.json").write_text("{}", encoding="utf-8")
        self.assertEqual(_run_git_cmd(ext_repo, "status", "--porcelain").strip(), "")

        # External git worktree (.git is a file pointing to commondir)
        wt_dir = home / "Projects" / "ext-repo-wt"
        _run_git_cmd(ext_repo, "worktree", "add", str(wt_dir), "-b", "feat-wt")
        self.assertTrue((wt_dir / ".git").is_file())

        # Wipe common exclude file to prove worktree call writes to commondir/info/exclude
        exclude_file.write_text("# clean\n", encoding="utf-8")
        self.assertTrue(projects.ensure_scratch_git_excluded(wt_dir))
        self.assertFalse(projects.ensure_scratch_git_excluded(wt_dir))
        self.assertIn(".scratch/", exclude_file.read_text(encoding="utf-8"))

        (wt_dir / ".scratch").mkdir()
        (wt_dir / ".scratch" / "cp.json").write_text("{}", encoding="utf-8")
        self.assertEqual(_run_git_cmd(wt_dir, "status", "--porcelain").strip(), "")

        git_info = projects.detect_git_info(wt_dir)
        self.assertTrue(git_info["is_git"])
        self.assertEqual(git_info["branch"], "feat-wt")
        self.assertEqual(git_info["worktree_of"], str(ext_repo.resolve()))

        # Internal workspace git repo is NOT touched by external exclude helper
        ws_repo = _init_git_repo(home / "Workspaces" / "projects" / "ws-git")
        self.assertFalse(projects.ensure_scratch_git_excluded(ws_repo))

    def test_todo_crud_full_lifecycle(self) -> None:
        slug = "todo-demo"
        self.assertEqual(projects.todo_op(slug, "list")["total"], 0)

        # set replaces list from JSON array (strings + dicts)
        r_set = projects.todo_op(
            slug,
            "set",
            content=json.dumps(
                [
                    "Low task",
                    {"title": "Urgent task", "priority": "high", "status": "pending", "notes": "first"},
                    {"title": "Blocked task", "status": "blocked", "priority": 1},
                ]
            ),
        )
        self.assertTrue(r_set["ok"])
        self.assertEqual((r_set["total"], r_set["open_count"], r_set["done_count"]), (3, 3, 0))
        # Priority 0 sorts before priority 1 among pending items
        self.assertEqual(r_set["todos"][0]["title"], "Urgent task")

        # add with priority vs add with notes
        r_add1 = projects.todo_op(slug, "add", content="Write docs", target="p0")
        self.assertTrue(r_add1["ok"] and r_add1["todo"]["priority"] == 0)
        r_add2 = projects.todo_op(slug, "add", content="Refactor", target="keep small")
        self.assertTrue(r_add2["ok"] and r_add2["todo"]["notes"] == "keep small")

        id_a, id_b = r_add1["id"], r_add2["id"]

        # start, block, done (including comma-separated multi-id & note update)
        r_start = projects.todo_op(slug, "start", target=str(id_a))
        self.assertTrue(r_start["ok"] and r_start["status"] == "in_progress")
        self.assertEqual(projects.todo_op(slug, "list")["todos"][0]["id"], id_a)

        r_block = projects.todo_op(slug, "block", target=str(id_b), content="waiting on review")
        self.assertTrue(r_block["ok"] and r_block["status"] == "blocked")

        r_done = projects.todo_op(slug, "done", target=f"{id_a},{id_b}")
        self.assertTrue(r_done["ok"] and r_done["updated_count"] == 2 and r_done["done_count"] == 2)

        # clear done keeps open items
        r_clr_done = projects.todo_op(slug, "clear", target="done")
        self.assertTrue(r_clr_done["ok"] and r_clr_done["cleared_count"] == 2 and r_clr_done["open_count"] == 3)

        # remove one item
        remaining_id = projects.todo_op(slug, "list")["todos"][0]["id"]
        r_rm = projects.todo_op(slug, "remove", target=str(remaining_id))
        self.assertTrue(r_rm["ok"] and r_rm["removed_ids"] == [remaining_id])

        # clear all empties project
        r_clr_all = projects.todo_op(slug, "clear", target="all")
        self.assertTrue(r_clr_all["ok"] and r_clr_all["total"] == 0)

        # Validation error codes
        self.assertEqual(projects.todo_op(slug, "set", content="not-json")["code"], "invalid_todos")
        self.assertEqual(projects.todo_op(slug, "add", content="")["code"], "invalid_todo")
        self.assertEqual(projects.todo_op(slug, "done", target="abc")["code"], "invalid_todo_id")
        self.assertEqual(projects.todo_op(slug, "done", target="99999")["code"], "todo_not_found")
        self.assertEqual(projects.todo_op(slug, "clear", target="bogus")["code"], "invalid_clear_mode")
        self.assertEqual(projects.todo_op(slug, "nope")["code"], "invalid_todo_action")

    def test_discover_project_instructions_priority(self) -> None:
        d = home / "Projects" / "instr-proj"
        d.mkdir()
        self.assertEqual(projects.discover_project_instructions(d), ("", ""))

        (d / "PROJECT.md").write_text("# Project fallback\nDetails here.\n", encoding="utf-8")
        self.assertEqual(projects.discover_project_instructions(d)[0], "PROJECT.md")

        (d / "CLAUDE.md").write_text("# Claude rules\nUse strict types.\n", encoding="utf-8")
        self.assertEqual(projects.discover_project_instructions(d)[0], "CLAUDE.md")

        (d / "AGENTS.md").write_text("# Agent guide\nRun tests before commit.\n", encoding="utf-8")
        self.assertEqual(projects.discover_project_instructions(d)[0], "AGENTS.md")

        (d / ".fast-host.json").write_text(
            json.dumps({"description": "Primary config", "instructions": "Keep concise", "verify": {"test": "pytest"}}),
            encoding="utf-8",
        )
        fname, excerpt = projects.discover_project_instructions(d, max_excerpt=80)
        self.assertEqual(fname, ".fast-host.json")
        self.assertIn("Primary config", excerpt)
        self.assertLessEqual(len(excerpt), 80)

    def test_conv_projects_bind_unbind_get_list_and_pending(self) -> None:
        repo_a = _init_git_repo(home / "Projects" / "conv-alpha", {"app.py": "print('a')\n"})
        repo_b = _init_git_repo(home / "Projects" / "conv-beta", {"app.py": "print('b')\n"})
        self.assertTrue(projects.link_project(repo_a)["ok"])
        self.assertTrue(projects.link_project(repo_b)["ok"])

        # Initially empty
        self.assertIsNone(projects.get_conversation_project("c_100"))
        self.assertEqual(projects.list_conversation_projects(), {})

        # Bind exact without syncing global active
        b1 = projects.bind_conversation_project("c_100", "conv-alpha", sync_active=False)
        self.assertTrue(b1["ok"], b1)
        self.assertEqual(b1["slug"], "conv-alpha")
        self.assertEqual(b1["conv_id"], "c_100")
        self.assertIsNone(projects.get_active_project())

        rec = projects.get_conversation_project("c_100")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["slug"], "conv-alpha")
        self.assertEqual(rec["root_path"], str(repo_a.resolve()))

        # Bind special __pending_new_chat__ with fuzzy match and sync_active=True
        b_pend = projects.bind_conversation_project(
            "__pending_new_chat__", "conv_beta", sync_active=True
        )
        self.assertTrue(b_pend["ok"], b_pend)
        self.assertEqual(b_pend["slug"], "conv-beta")
        self.assertEqual(projects.get_active_project_slug(), "conv-beta")

        bindings = projects.list_conversation_projects()
        self.assertEqual(bindings.get("c_100"), "conv-alpha")
        self.assertEqual(bindings.get("__pending_new_chat__"), "conv-beta")

        # Unbind removes only target conv_id
        u1 = projects.unbind_conversation_project("__pending_new_chat__")
        self.assertTrue(u1["ok"] and u1["unbound"] is True)
        u2 = projects.unbind_conversation_project("__pending_new_chat__")
        self.assertTrue(u2["ok"] and u2["unbound"] is False)
        self.assertIsNone(projects.get_conversation_project("__pending_new_chat__"))
        self.assertEqual(projects.list_conversation_projects(), {"c_100": "conv-alpha"})

        # Missing directory on disk -> get_conversation_project returns None
        shutil.rmtree(repo_a)
        self.assertIsNone(projects.get_conversation_project("c_100"))

        # Unlink cleans up conv_projects rows
        self.assertTrue(projects.unlink_project("conv-alpha")["ok"])
        self.assertEqual(projects.list_conversation_projects(), {})

    def test_build_project_bridge_brief_and_summary_cap(self) -> None:
        long_summary = "A" * 160
        repo = _init_git_repo(
            home / "Projects" / "brief-repo",
            {
                "pyproject.toml": "[project]\nname='brief-repo'\n",
                ".fast-host.json": json.dumps({"summary": f"  {long_summary}  ", "description": "ignored"}),
                "AGENTS.md": "# fallback\n",
            },
        )
        self.assertTrue(projects.link_project(repo)["ok"])
        projects.todo_op("brief-repo", "add", content="Open item 1")
        t2 = projects.todo_op("brief-repo", "add", content="Done item")
        projects.todo_op("brief-repo", "done", target=str(t2["id"]))

        brief = projects.build_project_bridge_brief("brief-repo")
        self.assertIsNotNone(brief)
        self.assertEqual(
            set(brief.keys()),
            {"slug", "root_path", "stack", "git_branch", "instructions_file", "open_todos", "summary"},
        )
        self.assertEqual(brief["slug"], "brief-repo")
        self.assertEqual(brief["root_path"], str(repo.resolve()))
        self.assertIn("python", brief["stack"])
        self.assertEqual(brief["git_branch"], "main")
        self.assertEqual(brief["instructions_file"], ".fast-host.json")
        self.assertEqual(brief["open_todos"], 1)
        self.assertEqual(len(brief["summary"]), 120)
        self.assertEqual(brief["summary"], "A" * 120)

        # Removing .fast-host.json falls back to AGENTS.md and empty summary
        (repo / ".fast-host.json").unlink()
        brief2 = projects.build_project_bridge_brief("brief-repo")
        self.assertEqual(brief2["instructions_file"], "AGENTS.md")
        self.assertEqual(brief2["summary"], "")

        # Missing project -> None
        self.assertIsNone(projects.build_project_bridge_brief("does-not-exist"))

    def test_conv_catalog_migration_upsert_sidebar_selected_and_chat_lists(self) -> None:
        from core.memory import _connect

        repo_a = _init_git_repo(home / "Projects" / "sb-alpha", {"app.py": "print('a')\n"})
        repo_b = _init_git_repo(home / "Projects" / "sb-beta", {"app.py": "print('b')\n"})
        self.assertTrue(projects.link_project(repo_a)["ok"])
        self.assertTrue(projects.link_project(repo_b)["ok"])

        # Simulate legacy 3-column conv_projects table without 'title' column and verify idempotent migration
        conn = _connect()
        try:
            conn.execute("DROP TABLE IF EXISTS conv_projects")
            conn.execute("DROP TABLE IF EXISTS conv_catalog")
            conn.execute(
                """
                CREATE TABLE conv_projects (
                    conv_id TEXT PRIMARY KEY,
                    project_slug TEXT NOT NULL,
                    updated_epoch REAL NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO conv_projects(conv_id, project_slug, updated_epoch) VALUES ('c_legacy', 'sb-alpha', 50.0)"
            )
            conn.commit()
            projects._ensure_conv_projects_table(conn)
            projects._ensure_conv_projects_table(conn)  # idempotent second call
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_projects)").fetchall()}
            self.assertIn("title", cols)
            self.assertIn("title_source", cols)
            self.assertIn("is_deleted", cols)
            cat_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_catalog)").fetchall()}
            self.assertEqual(
                cat_cols,
                {"conv_id", "title", "is_agent_chat", "updated_epoch", "title_source", "is_deleted"},
            )
            conn.commit()
        finally:
            conn.close()

        # upsert_conv_catalog validation, capping, and conflict merge rules
        long_title = "T" * 260
        cnt = projects.upsert_conv_catalog(
            [
                {"conv_id": "invalid_no_prefix", "title": "Skip me", "updated_epoch": 100.0},
                {"conv_id": "", "title": "Empty id"},
                {"conv_id": "c_" + ("x" * 130), "title": "Too long id"},
                {"conv_id": "c_1\nbad", "title": "Newline id"},
                {"conv_id": "c_one", "title": "First Title", "is_agent_chat": True, "updated_epoch": 200.0},
                {"conv_id": "c_two", "title": "", "is_agent_chat": False, "updated_epoch": 300.0},
                {"conv_id": "c_three", "title": f"  {long_title}\nline2 ", "is_agent_chat": 1, "updated_epoch": 150.0},
                {"conv_id": "c_legacy", "title": "Catalog Legacy Title", "is_agent_chat": True, "updated_epoch": 250.0},
            ]
        )
        self.assertEqual(cnt, 4)

        # Conflict merge:
        # - c_one: empty incoming title with newer epoch keeps "First Title"; stale older title does NOT overwrite;
        #   newer non-empty title DOES overwrite; omitted is_agent_chat keeps True.
        # - c_two: existing empty title gets filled even with older epoch.
        projects.upsert_conv_catalog(
            [
                {"conv_id": "c_one", "title": "", "updated_epoch": 500.0},
                {"conv_id": "c_two", "title": "Filled Late", "updated_epoch": 100.0},
            ]
        )
        projects.upsert_conv_catalog(
            [
                {"conv_id": "c_one", "title": "Stale Title", "updated_epoch": 100.0},
            ]
        )
        by_cid = {c["conv_id"]: c for c in projects.list_catalog_conversations()}
        self.assertEqual(by_cid["c_one"]["title"], "First Title")
        self.assertIs(by_cid["c_one"]["is_agent_chat"], True)
        self.assertEqual(by_cid["c_one"]["updated_epoch"], 500.0)
        self.assertEqual(by_cid["c_two"]["title"], "Filled Late")
        self.assertIs(by_cid["c_two"]["is_agent_chat"], False)
        self.assertEqual(by_cid["c_two"]["updated_epoch"], 300.0)
        self.assertEqual(len(by_cid["c_three"]["title"]), 200)
        self.assertNotIn("\n", by_cid["c_three"]["title"])

        # Newer title overwrites existing title
        projects.upsert_conv_catalog(
            [{"conv_id": "c_one", "title": "Newer Title", "updated_epoch": 600.0}]
        )
        by_cid2 = {c["conv_id"]: c for c in projects.list_catalog_conversations()}
        self.assertEqual(by_cid2["c_one"]["title"], "Newer Title")

        # sidebar_selected_project persistence (fuzzy match, __pending_new_chat__ binding, sync_active, clear)
        self.assertIsNone(projects.get_sidebar_selected_project())
        bad_sel = projects.set_sidebar_selected_project("does-not-exist")
        self.assertFalse(bad_sel["ok"])
        self.assertEqual(bad_sel["code"], "project_not_found")

        sel_a = projects.set_sidebar_selected_project("sb_alpha", sync_active=True)
        self.assertTrue(sel_a["ok"], sel_a)
        self.assertEqual(sel_a["slug"], "sb-alpha")
        self.assertEqual(projects.get_sidebar_selected_project(), "sb-alpha")
        self.assertEqual(projects.get_active_project_slug(), "sb-alpha")
        self.assertEqual(projects.get_conversation_project("__pending_new_chat__")["slug"], "sb-alpha")

        sel_b = projects.set_sidebar_selected_project("sb-beta", sync_active=False)
        self.assertTrue(sel_b["ok"], sel_b)
        self.assertEqual(projects.get_sidebar_selected_project(), "sb-beta")
        self.assertEqual(projects.get_active_project_slug(), "sb-alpha")
        self.assertEqual(projects.get_conversation_project("__pending_new_chat__")["slug"], "sb-beta")

        clr = projects.set_sidebar_selected_project(None)
        self.assertTrue(clr["ok"] and clr["cleared"] is True and clr["selected_project"] is None)
        self.assertIsNone(projects.get_sidebar_selected_project())
        self.assertIsNone(projects.get_conversation_project("__pending_new_chat__"))
        self.assertFalse(projects.set_sidebar_selected_project("")["cleared"])

        # bind_conversation_project with title, list_project_conversations title join & ordering, rename_conversation_title
        b_titled = projects.bind_conversation_project("c_titled", "sb-alpha", title="Custom Bound Title")
        self.assertTrue(b_titled["ok"] and b_titled["title"] == "Custom Bound Title")
        # Re-binding without title preserves existing conv_projects.title
        b_keep = projects.bind_conversation_project("c_titled", "sb-alpha", title="")
        self.assertTrue(b_keep["ok"] and b_keep["title"] == "Custom Bound Title")
        # Bind c_no_title without catalog entry -> falls back to conv_id
        self.assertTrue(projects.bind_conversation_project("c_no_title", "sb-alpha")["ok"])
        # Bind __pending_new_chat__ to sb-alpha -> must be excluded from list_project_conversations
        self.assertTrue(projects.bind_conversation_project("__pending_new_chat__", "sb-alpha")["ok"])

        # Set explicit epochs to deterministically verify MAX(cp.updated_epoch, COALESCE(cc.updated_epoch, 0)) DESC
        conn = _connect()
        try:
            conn.execute("UPDATE conv_projects SET updated_epoch = 100.0 WHERE conv_id = 'c_legacy'")
            conn.execute("UPDATE conv_catalog SET updated_epoch = 900.0 WHERE conv_id = 'c_legacy'")
            conn.execute("UPDATE conv_projects SET updated_epoch = 400.0 WHERE conv_id = 'c_titled'")
            conn.execute("UPDATE conv_catalog SET updated_epoch = 400.0 WHERE conv_id = 'c_titled'")
            conn.execute("UPDATE conv_projects SET updated_epoch = 700.0 WHERE conv_id = 'c_no_title'")
            conn.commit()
        finally:
            conn.close()

        proj_chats = projects.list_project_conversations("sb-alpha")
        self.assertEqual([c["conv_id"] for c in proj_chats], ["c_legacy", "c_no_title", "c_titled"])
        self.assertEqual(proj_chats[0]["title"], "Catalog Legacy Title")
        self.assertIs(proj_chats[0]["is_agent_chat"], True)
        self.assertEqual(proj_chats[0]["updated_epoch"], 900.0)
        self.assertEqual(proj_chats[1]["title"], "")
        self.assertIs(proj_chats[1]["is_agent_chat"], False)
        self.assertEqual(proj_chats[2]["title"], "Custom Bound Title")
        self.assertEqual(proj_chats[2]["project_slug"], "sb-alpha")

        # list_catalog_conversations returns bound_project and orders by conv_catalog.updated_epoch DESC
        cat_list = projects.list_catalog_conversations()
        self.assertEqual(cat_list[0]["conv_id"], "c_legacy")
        self.assertEqual(cat_list[0]["bound_project"], "sb-alpha")
        cat_by_id = {c["conv_id"]: c for c in cat_list}
        self.assertIsNone(cat_by_id["c_one"]["bound_project"])
        self.assertEqual(cat_by_id["c_titled"]["bound_project"], "sb-alpha")
        self.assertEqual(cat_by_id["c_titled"]["title"], "Custom Bound Title")

        # rename_conversation_title updates both conv_projects and conv_catalog
        ren_err = projects.rename_conversation_title("c_legacy", "   ")
        self.assertFalse(ren_err["ok"] and ren_err["code"] != "invalid_title")
        self.assertEqual(ren_err["code"], "invalid_title")
        ren = projects.rename_conversation_title("c_legacy", "Renamed Project Chat")
        self.assertTrue(ren["ok"] and ren["updated_binding"] and ren["updated_catalog"])
        proj_after = {c["conv_id"]: c for c in projects.list_project_conversations("sb-alpha")}
        cat_after = {c["conv_id"]: c for c in projects.list_catalog_conversations()}
        self.assertEqual(proj_after["c_legacy"]["title"], "Renamed Project Chat")
        self.assertEqual(cat_after["c_legacy"]["title"], "Renamed Project Chat")

        # Unlinking a sidebar-selected project clears sidebar_selected_project cleanly
        self.assertTrue(projects.set_sidebar_selected_project("sb-beta")["ok"])
        self.assertTrue(projects.unlink_project("sb-beta")["ok"])
        self.assertIsNone(projects.get_sidebar_selected_project())


class WorkspaceAndPermissionsTests(_IsolatedCase):
    def test_require_project_or_outside_active_fallback_and_candidates(self) -> None:
        for idx in range(10):
            p = home / "Projects" / f"cand-{idx:02d}"
            p.mkdir()
            (p / "pyproject.toml").write_text(f"[project]\nname='cand-{idx:02d}'\n", encoding="utf-8")
        projects.scan_projects()

        # When active project is unset: returns project_required + <=8 candidates
        pdir, err = permissions._require_project_or_outside("", allow_outside=False)
        self.assertIsNone(pdir)
        self.assertIsNotNone(err)
        self.assertEqual(err["code"], "project_required")
        self.assertIsNone(err["active_project"])
        self.assertGreater(len(err["candidates"]), 0)
        self.assertLessEqual(len(err["candidates"]), 8)
        self.assertIn("select", err["hint"])

        # When active project is set: resolves active project & piggybacks _project_context on fs(list)
        self.assertTrue(projects.set_active_project("cand-03")["ok"])
        pdir2, err2 = permissions._require_project_or_outside("", allow_outside=False)
        self.assertIsNone(err2)
        self.assertEqual(pdir2, (home / "Projects" / "cand-03").resolve())

        workspace.reset_project_context_ttl()
        listed = server.fs(action="list", project="")
        self.assertTrue(listed["ok"], listed)
        self.assertIn("_project_context", listed)
        self.assertEqual(listed["_project_context"]["project"], "cand-03")

    def test_project_not_found_fuzzy_suggestions_read_and_auto_create(self) -> None:
        repo = _init_git_repo(home / "Projects" / "quantum-engine")
        self.assertTrue(projects.link_project(repo)["ok"])

        # Missing project on read (auto_create=False)
        read_miss = server.fs(action="list", project="quantum-engne")
        self.assertFalse(read_miss["ok"])
        self.assertEqual(read_miss["code"], "project_not_found")
        self.assertIn("quantum-engine", read_miss.get("suggestions", []))

        # Ghost guard on auto_create=True (e.g. sh)
        sh_miss = server.sh(command="pwd", project="quantum-engne")
        self.assertFalse(sh_miss["ok"])
        self.assertEqual(sh_miss["code"], "project_not_found")
        self.assertIn("quantum-engine", sh_miss.get("suggestions", []))
        self.assertFalse((home / "Workspaces" / "projects" / "quantum-engne").exists())

    def test_enriched_project_context_budget_and_fields(self) -> None:
        repo = _init_git_repo(
            home / "Projects" / "ctx-rich",
            {
                "AGENTS.md": "# Agent Rules\n" + ("Keep code modular and tested. " * 20) + "\n",
                "app.py": "print('hi')\n",
            },
        )
        self.assertTrue(projects.link_project(repo)["ok"])
        self.assertTrue(projects.set_active_project("ctx-rich")["ok"])

        # Populate todos, recent_files via fs edit, last_verify, and MEMORY.md
        for i in range(6):
            projects.todo_op("ctx-rich", "add", content=f"Implement feature step #{i} with thorough validation")
        done_add = projects.todo_op("ctx-rich", "add", content="Done step")
        projects.todo_op("ctx-rich", "done", target=str(done_add["id"]))

        w = server.fs(action="write", project="ctx-rich", path="notes.txt", content="hello\n")
        self.assertTrue(w["ok"])
        projects.touch_project("ctx-rich", last_verify={"ok": True, "kind": "test", "summary": "Ran 12 tests | OK"})
        (repo / ".scratch" / "MEMORY.md").write_text("# Memory\n- " + ("M" * 400), encoding="utf-8")

        ctx = workspace._build_first_call_project_context("ctx-rich", repo, "local", force=True)
        self.assertIsNotNone(ctx)
        raw_json = json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(len(raw_json), 1350)
        self.assertEqual(ctx["project"], "ctx-rich")
        self.assertEqual(ctx["git_branch"], "main")
        self.assertEqual(ctx["instructions_file"], "AGENTS.md")
        self.assertEqual(ctx["done_count"], 1)
        self.assertGreaterEqual(len(ctx["open_todos"]), 1)
        self.assertIn("notes.txt", ctx.get("recent_files", []))
        self.assertIn("PASS", ctx.get("last_verify", ""))

        # Stress test with huge directory contents & long strings: STILL <= 1,350 chars
        for i in range(15):
            (repo / f"very_long_source_module_name_{i:02d}.py").write_text("x = 1\n", encoding="utf-8")
            projects.touch_project("ctx-rich", recent_file=f"very_long_source_module_name_{i:02d}.py")
        ctx_big = workspace._build_first_call_project_context("ctx-rich", repo, "local", force=True)
        self.assertLessEqual(len(json.dumps(ctx_big, ensure_ascii=False, separators=(",", ":"))), 1350)

    def test_cloud_channel_project_context_15s_ttl(self) -> None:
        self.assertEqual(workspace._PROJECT_CONTEXT_TTL_SEC, 1800.0)
        self.assertEqual(workspace._CLOUD_PROJECT_CONTEXT_TTL_SEC, 15.0)
        repo = _init_git_repo(home / "Projects" / "cloud-ttl-repo", {"main.py": "print(1)\n"})
        self.assertTrue(projects.link_project(repo)["ok"])

        t0 = 1_700_000_000.0
        with patch.object(workspace.time, "time", return_value=t0):
            c1 = workspace._build_first_call_project_context("cloud-ttl-repo", repo, "cloud")
            l1 = workspace._build_first_call_project_context("cloud-ttl-repo", repo, "local")
        self.assertIsNotNone(c1)
        self.assertIsNotNone(l1)

        # Within 15s burst: both cloud and local suppress repeat context
        with patch.object(workspace.time, "time", return_value=t0 + 5.0):
            self.assertIsNone(workspace._build_first_call_project_context("cloud-ttl-repo", repo, "cloud"))
            self.assertIsNone(workspace._build_first_call_project_context("cloud-ttl-repo", repo, "local"))

        # After 16s: cloud refreshes for new subagent, local remains suppressed until 1800s
        with patch.object(workspace.time, "time", return_value=t0 + 16.0):
            c2 = workspace._build_first_call_project_context("cloud-ttl-repo", repo, "cloud")
            l2 = workspace._build_first_call_project_context("cloud-ttl-repo", repo, "local")
        self.assertIsNotNone(c2)
        self.assertEqual(c2["project"], "cloud-ttl-repo")
        self.assertIsNone(l2)

        # After 1801s: local refreshes too
        with patch.object(workspace.time, "time", return_value=t0 + 1801.0):
            l3 = workspace._build_first_call_project_context("cloud-ttl-repo", repo, "local")
        self.assertIsNotNone(l3)

    def test_seatbelt_protects_scan_roots_and_exempts_worktree_commondir(self) -> None:
        ext_repo = _init_git_repo(home / "Projects" / "sb-repo", {"a.txt": "1\n"})
        wt_dir = home / "Projects" / "sb-repo-wt"
        _run_git_cmd(ext_repo, "worktree", "add", str(wt_dir), "-b", "sb-wt")

        extra_scan = home / "ExtraCode"
        extra_scan.mkdir()
        with patch.dict(os.environ, {"FAST_HOST_SCAN_ROOTS": str(extra_scan)}):
            profile = permissions._build_project_seatbelt(wt_dir)

        self.assertIn(str((home / "Projects").resolve()), profile)
        self.assertIn(str(extra_scan.resolve()), profile)
        self.assertIn(f"(require-not (subpath {json.dumps(str(wt_dir.resolve()))}))", profile)
        self.assertIn(f"(require-not (subpath {json.dumps(str((ext_repo / '.git').resolve()))}))", profile)


class CodeintelGitVerifyTests(_IsolatedCase):
    def test_extract_symbols_multilang_and_broken_python_fallback(self) -> None:
        d = home / "Projects" / "sym-lab"
        d.mkdir()

        py_file = d / "sample.py"
        py_file.write_text(
            "class Engine(Base):\n"
            "    async def run(self, x: int = 1) -> bool:\n"
            "        return True\n\n"
            "def helper(a, b='ok'):\n"
            "    return a\n",
            encoding="utf-8",
        )
        py_syms = codeintel.extract_symbols(py_file)
        names = [s["name"] for s in py_syms]
        self.assertEqual(names, ["Engine", "Engine.run", "helper"])
        self.assertEqual(py_syms[1]["kind"], "method")
        self.assertIsNotNone(py_syms[1]["end_line"])
        self.assertTrue(all(len(s["sig"]) <= 80 for s in py_syms))

        # Broken Python triggers regex fallback
        broken_py = d / "broken.py"
        broken_py.write_text("class Broken:\n    def ok_method(self):\n        if :\n", encoding="utf-8")
        br_syms = codeintel.extract_symbols(broken_py)
        self.assertEqual([s["name"] for s in br_syms], ["Broken", "Broken.ok_method"])

        # TypeScript
        ts_file = d / "app.ts"
        ts_file.write_text(
            "export interface Config { port: number; }\n"
            "export type ID = string;\n"
            "export enum Mode { Fast, Safe }\n"
            "export class Runner {\n"
            "  async start(id: ID): Promise<void> {\n"
            "  }\n"
            "}\n"
            "export const boot = async (cfg: Config) => cfg.port;\n",
            encoding="utf-8",
        )
        ts_names = [s["name"] for s in codeintel.extract_symbols(ts_file)]
        self.assertEqual(ts_names, ["Config", "ID", "Mode", "Runner", "Runner.start", "boot"])

        # Go
        go_file = d / "main.go"
        go_file.write_text(
            "package main\n"
            "type Server struct{}\n"
            "func (s *Server) Serve(port int) error { return nil }\n"
            "func main() {}\n",
            encoding="utf-8",
        )
        self.assertEqual([s["name"] for s in codeintel.extract_symbols(go_file)], ["Server", "Server.Serve", "main"])

        # Rust
        rs_file = d / "lib.rs"
        rs_file.write_text(
            "pub struct Worker {}\n"
            "impl Worker {\n"
            "    pub async fn tick(&self) -> bool { true }\n"
            "}\n"
            "pub fn init() {}\n",
            encoding="utf-8",
        )
        self.assertEqual(
            [s["name"] for s in codeintel.extract_symbols(rs_file)],
            ["Worker", "Worker", "Worker.tick", "init"],
        )

        # Markdown (ignores headings inside fenced code blocks)
        md_file = d / "README.md"
        md_file.write_text("# Real Title\n```bash\n# Fake Comment Heading\n```\n## Section Two\n", encoding="utf-8")
        self.assertEqual([s["name"] for s in codeintel.extract_symbols(md_file)], ["Real Title", "Section Two"])

        # JSON / YAML / TOML / HTML / CSS / Shell
        (d / "cfg.json").write_text('{\n  "name": "demo",\n  "scripts": {\n    "test": "ok"\n  }\n}\n', encoding="utf-8")
        self.assertEqual([s["name"] for s in codeintel.extract_symbols(d / "cfg.json")], ["name", "scripts"])

        (d / "cfg.yaml").write_text("service: api\nports:\n  - 8080\n", encoding="utf-8")
        self.assertEqual([s["name"] for s in codeintel.extract_symbols(d / "cfg.yaml")], ["service", "ports"])

        (d / "cfg.toml").write_text("title = 'demo'\n[project]\nname = 'x'\n", encoding="utf-8")
        self.assertEqual([s["name"] for s in codeintel.extract_symbols(d / "cfg.toml")], ["title", "project"])

        (d / "index.html").write_text(
            "<section id='hero'></section>\n<script>\nfunction renderApp() {}\n</script>\n", encoding="utf-8"
        )
        html_names = [s["name"] for s in codeintel.extract_symbols(d / "index.html")]
        self.assertIn("section#hero", html_names)
        self.assertIn("renderApp", html_names)

        (d / "run.sh").write_text("#!/bin/sh\ndeploy_app() {\n  echo ok\n}\n", encoding="utf-8")
        self.assertEqual([s["name"] for s in codeintel.extract_symbols(d / "run.sh")], ["deploy_app"])

    def test_build_repo_map_budget_priority_and_escape_guard(self) -> None:
        proj = _init_git_repo(
            home / "Projects" / "map-demo",
            {
                ".gitignore": "ignored_secret.py\n",
                "pyproject.toml": "[project]\nname='map-demo'\n",
                "server.py": "def serve():\n    return 1\n",
                "core/engine.py": "class CoreEngine:\n    def step(self):\n        pass\n",
                "tests/test_engine.py": "def test_step():\n    assert True\n",
                "uv.lock": "version = 1\n",
            },
        )
        (proj / "ignored_secret.py").write_text("def hidden(): pass\n", encoding="utf-8")
        (proj / ".scratch").mkdir()
        (proj / ".scratch" / "junk.py").write_text("def junk(): pass\n", encoding="utf-8")

        full = codeintel.build_repo_map(proj, max_chars=4000)
        self.assertTrue(full["ok"])
        self.assertIn("server.py", full["map"])
        self.assertIn("CoreEngine", full["map"])
        self.assertNotIn("ignored_secret.py", full["map"])
        self.assertNotIn("junk.py", full["map"])
        # Entrypoint & core appear ahead of tests and lockfiles
        self.assertLess(full["map"].index("server.py"), full["map"].index("test_engine.py"))
        self.assertLess(full["map"].index("core/engine.py"), full["map"].index("uv.lock"))

        # Strict character budget
        tiny = codeintel.build_repo_map(proj, max_chars=140)
        self.assertTrue(tiny["ok"] and tiny["truncated"])
        self.assertLessEqual(len(tiny["map"]), 140)

        # Subdir scoping
        sub = codeintel.build_repo_map(proj, subdir="core", max_chars=2000)
        self.assertTrue(sub["ok"])
        self.assertIn("core/engine.py", sub["map"])
        self.assertNotIn("server.py", sub["map"])

        # Traversal escape guard
        esc = codeintel.build_repo_map(proj, subdir="../..")
        self.assertFalse(esc["ok"])
        self.assertEqual(esc["code"], "invalid_subdir")

    def test_run_git_readonly_subcommands_spill_and_injection_guards(self) -> None:
        repo = _init_git_repo(
            home / "Projects" / "git-lab",
            {"main.py": "line1\nline2\n", "staged.txt": "before\n"},
        )
        # Create second branch & worktree
        _run_git_cmd(repo, "branch", "feature-x")
        wt_dir = home / "Projects" / "git-lab-wt"
        _run_git_cmd(repo, "worktree", "add", str(wt_dir), "feature-x")

        # Staged change, unstaged large change, untracked file
        (repo / "staged.txt").write_text("after-staged\n", encoding="utf-8")
        _run_git_cmd(repo, "add", "staged.txt")
        big_lines = [f"changed_line_{i:04d} " + ("D" * 40) for i in range(180)]
        big_lines[90] = "changed_line_0090 GIT_SPILL_MARKER_8891"
        (repo / "main.py").write_text("\n".join(big_lines) + "\n", encoding="utf-8")
        (repo / "untracked.txt").write_text("new\n", encoding="utf-8")

        st = git_ops.run_git(repo, "status")
        self.assertTrue(st["ok"] and st["dirty"])
        self.assertEqual(st["branch"], "main")
        self.assertIn("staged.txt", st["staged"])
        self.assertIn("main.py", st["modified"])
        self.assertIn("untracked.txt", st["untracked"])

        ds = git_ops.run_git(repo, "diff_stat", target="staged")
        self.assertTrue(ds["ok"] and not ds["empty"] and "staged.txt" in ds["stat"])

        # Oversized diff triggers FTS5 spill
        df = git_ops.run_git(repo, "diff", max_chars=500)
        self.assertTrue(df["ok"] and df.get("truncated") and df.get("out_id"))
        found = server.fs(action="output_search", target=df["out_id"], pattern="GIT_SPILL_MARKER_8891")
        self.assertTrue(found["ok"] and found["total"] >= 1)

        lg = git_ops.run_git(repo, "log", target="5")
        self.assertTrue(lg["ok"] and lg["count"] == 1 and lg["commits"][0]["subject"] == "initial commit")

        br = git_ops.run_git(repo, "branches")
        self.assertTrue(br["ok"] and br["current"] == "main")
        self.assertIn("feature-x", br["branches"])

        wts = git_ops.run_git(repo, "worktrees")
        self.assertTrue(wts["ok"] and wts["count"] == 2)

        # Injection & write-subcommand rejections
        for bad_sub in ("push", "commit", "reset", "clean", "checkout", "rebase"):
            r = git_ops.run_git(repo, bad_sub)
            self.assertFalse(r["ok"])
            self.assertEqual(r["code"], "invalid_git_subcommand")

        for bad_target in ("--output=/tmp/pwn", "-n5", "HEAD --stat", "HEAD\nfoo"):
            r = git_ops.run_git(repo, "diff", target=bad_target)
            self.assertFalse(r["ok"])
            self.assertEqual(r["code"], "invalid_git_target")

        esc = git_ops.run_git(repo, "diff", path="../../etc/passwd")
        self.assertFalse(esc["ok"])
        self.assertEqual(esc["code"], "path_outside_project")

        non_git = home / "Projects" / "plain-dir"
        non_git.mkdir()
        ng = git_ops.run_git(non_git, "status")
        self.assertTrue(ng["ok"])
        self.assertFalse(ng["is_git_repo"])
        self.assertEqual(ng["code"], "not_a_git_repo")

    def test_detect_verify_commands_all_stacks_and_override(self) -> None:
        # 1. Python unittest + .fast-host.json override
        py_d = home / "Projects" / "v-py"
        (py_d / "tests").mkdir(parents=True)
        (py_d / "pyproject.toml").write_text("[project]\nname='vpy'\n[tool.ruff]\nline-length=100\n", encoding="utf-8")
        (py_d / "tests" / "test_ok.py").write_text("import unittest\n", encoding="utf-8")
        d_py = verify_mod.detect_verify_commands(py_d)
        self.assertTrue(d_py["ok"])
        self.assertIn("unittest", d_py["commands"]["test"])

        # Add pytest marker
        (py_d / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        self.assertIn("pytest", verify_mod.detect_verify_commands(py_d)["commands"]["test"])

        # .fast-host.json overrides test
        (py_d / ".fast-host.json").write_text(
            json.dumps({"verify": {"test": "echo custom-test", "lint": "echo custom-lint"}}),
            encoding="utf-8",
        )
        d_override = verify_mod.detect_verify_commands(py_d)
        self.assertEqual(d_override["source"], ".fast-host.json")
        self.assertEqual(d_override["commands"]["test"], "echo custom-test")
        self.assertEqual(d_override["commands"]["lint"], "echo custom-lint")

        # 2. Node + tsconfig
        nd = home / "Projects" / "v-node"
        nd.mkdir()
        (nd / "package.json").write_text(
            json.dumps({"scripts": {"test": "vitest run", "lint": "eslint .", "build": "vite build"}}),
            encoding="utf-8",
        )
        (nd / "tsconfig.json").write_text("{}", encoding="utf-8")
        d_nd = verify_mod.detect_verify_commands(nd)
        self.assertTrue({"test", "lint", "typecheck", "build"} <= set(d_nd["commands"]))

        # 3. Rust, Go, Swift, Makefile
        for name, fname, body, expected_cmd in (
            ("v-rs", "Cargo.toml", "[package]\nname='x'\n", "cargo test"),
            ("v-go", "go.mod", "module x\n", "go test ./..."),
            ("v-sw", "Package.swift", "// swift-tools-version:5.9\n", "swift test"),
            ("v-mk", "Makefile", "test:\n\t@true\nbuild:\n\t@true\n", "make test"),
        ):
            sd = home / "Projects" / name
            sd.mkdir()
            (sd / fname).write_text(body, encoding="utf-8")
            det = verify_mod.detect_verify_commands(sd)
            self.assertEqual(det["commands"]["test"], expected_cmd)

    def test_run_verify_pass_1line_fail_tail_spill_and_timeout(self) -> None:
        proj = home / "Projects" / "verify-runner"
        (proj / "tests").mkdir(parents=True)
        (proj / "tests" / "test_demo.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_one(self): self.assertEqual(1 + 1, 2)\n"
            "    def test_two(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        # PASS: compact 1-line summary, no tail wall
        ok_res = verify_mod.run_verify(
            proj,
            custom_cmd=f'"{sys.executable}" -m unittest discover -s tests -q',
        )
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertEqual(ok_res["exit_code"], 0)
        self.assertNotIn("tail", ok_res)
        self.assertNotIn("\n", ok_res["summary"])
        self.assertIn("Ran 2 tests", ok_res["summary"])
        self.assertIn("OK", ok_res["summary"])

        # FAIL with big stdout -> bounded tail + FTS5 spill searchable via output_search
        fail_script = proj / "noisy_fail.py"
        fail_script.write_text(
            "import sys\n"
            "for i in range(150):\n"
            "    print(f'noise-row-{i:04d} ' + 'Z' * 40)\n"
            "print('VERIFY_UNIQUE_FAIL_MARKER_3309')\n"
            "for i in range(150):\n"
            "    print(f'after-row-{i:04d} ' + 'Y' * 40)\n"
            "print('FINAL_ASSERTION_FAILURE')\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        fail_res = verify_mod.run_verify(
            proj,
            kind="test",
            custom_cmd=f'"{sys.executable}" noisy_fail.py',
            max_chars=600,
        )
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["exit_code"], 2)
        self.assertLessEqual(len(fail_res["tail"]), 600)
        self.assertIn("FINAL_ASSERTION_FAILURE", fail_res["tail"])
        self.assertTrue(fail_res.get("truncated"))
        self.assertTrue(fail_res.get("out_id"))
        hit = server.fs(action="output_search", target=fail_res["out_id"], pattern="VERIFY_UNIQUE_FAIL_MARKER_3309")
        self.assertTrue(hit["ok"] and hit["total"] >= 1)

        # Timeout terminates cleanly
        to_res = verify_mod.run_verify(
            proj,
            custom_cmd=f'"{sys.executable}" -c "import time; time.sleep(5)"',
            timeout_sec=1,
        )
        self.assertFalse(to_res["ok"])
        self.assertEqual(to_res["code"], "verify_timeout")
        self.assertTrue(to_res["timeout"])


class FsCheckpointsBrowserErgonomicsTests(_IsolatedCase):
    def test_indent_shifted_patch_unique_and_ambiguous_refusal(self) -> None:
        proj = "indent-patch-proj"
        pdir = workspace._resolve_project_dir(proj)
        fp = pdir / "mod.py"
        fp.write_text(
            "def outer():\n"
            "    if True:\n"
            "        x = 1\n"
            "\n"
            "        y = x + 2\n"
            "        return y\n",
            encoding="utf-8",
        )

        # Positive indent shift (target unindented, file indented 8 spaces, blank line preserved)
        r1 = server.fs(
            action="patch",
            project=proj,
            path="mod.py",
            target="x = 1\n\ny = x + 2",
            replacement="x = 10\n\ny = x + 20",
        )
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["match_mode"], "indent_shifted")
        self.assertIn("        x = 10\n\n        y = x + 20\n", fp.read_text(encoding="utf-8"))

        # Negative indent shift (target over-indented relative to file)
        fp2 = pdir / "dedent.py"
        fp2.write_text("  a = 1\n  b = 2\n", encoding="utf-8")
        r2 = server.fs(
            action="patch",
            project=proj,
            path="dedent.py",
            target="        a = 1\n        b = 2",
            replacement="        a = 99\n        b = 100",
        )
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["match_mode"], "indent_shifted")
        self.assertEqual(fp2.read_text(encoding="utf-8"), "  a = 99\n  b = 100\n")

        # Ambiguous indent-shifted blocks must refuse and leave file unchanged
        amb_fp = pdir / "amb.py"
        orig = "def f1():\n    val = compute()\n    return val\n\ndef f2():\n        val = compute()\n        return val\n"
        amb_fp.write_text(orig, encoding="utf-8")
        r3 = server.fs(
            action="patch",
            project=proj,
            path="amb.py",
            target="val = compute()\nreturn val",
            replacement="val = 0\nreturn val",
        )
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["code"], "ambiguous_indent_target")
        self.assertEqual(amb_fp.read_text(encoding="utf-8"), orig)

    def test_apply_edits_atomic_create_overwrite_and_rewind_deletion(self) -> None:
        proj = "atomic-create-proj"
        pdir = workspace._resolve_project_dir(proj)
        existing = pdir / "existing.py"
        existing.write_text("VALUE = 1\n", encoding="utf-8")

        edits = [
            {"path": "existing.py", "target": "VALUE = 1", "replacement": "VALUE = 2"},
            {"path": "nested/new_mod.py", "create": True, "content": "def greet():\n    return 'hi'\n"},
        ]
        prev = server.fs(action="preview_edits", project=proj, edits_json=json.dumps(edits))
        self.assertTrue(prev["ok"] and not prev["applied"])
        self.assertFalse((pdir / "nested" / "new_mod.py").exists())
        self.assertTrue(any(f.get("created") for f in prev["files"]))

        applied = server.fs(action="apply_edits", project=proj, edits_json=json.dumps(edits))
        self.assertTrue(applied["ok"], applied)
        self.assertTrue(applied["syntax_valid"])
        self.assertEqual(existing.read_text(encoding="utf-8"), "VALUE = 2\n")
        created_fp = pdir / "nested" / "new_mod.py"
        self.assertEqual(created_fp.read_text(encoding="utf-8"), "def greet():\n    return 'hi'\n")
        self.assertIn(str(created_fp.resolve()), applied.get("files_created", []))

        # Dead `intent` field removed from checkpoints & diff_checkpoint
        cps = server.fs(action="checkpoints", project=proj)
        self.assertNotIn("intent", cps["checkpoints"][0])
        diff_cp = server.fs(action="diff_checkpoint", project=proj, target=applied["checkpoint_id"])
        self.assertNotIn("intent", diff_cp)

        # create: true on existing file without overwrite: true -> atomic refusal
        bad_create = server.fs(
            action="apply_edits",
            project=proj,
            edits_json=json.dumps(
                [
                    {"path": "existing.py", "target": "VALUE = 2", "replacement": "VALUE = 3"},
                    {"path": "nested/new_mod.py", "create": True, "content": "clash\n"},
                ]
            ),
        )
        self.assertFalse(bad_create["ok"])
        self.assertEqual(bad_create["code"], "file_exists")
        self.assertEqual(existing.read_text(encoding="utf-8"), "VALUE = 2\n")

        # create: true + overwrite: true respects expected_sha256 conflict check
        stale_ow = server.fs(
            action="apply_edits",
            project=proj,
            edits_json=json.dumps(
                [{"path": "nested/new_mod.py", "create": True, "overwrite": True, "content": "x", "expected_sha256": "0" * 64}]
            ),
        )
        self.assertFalse(stale_ow["ok"])
        self.assertEqual(stale_ow["code"], "revision_conflict")

        # Rewind deletes newly created file and restores existing file atomically
        rew = server.fs(action="rewind", project=proj, target=applied["checkpoint_id"])
        self.assertTrue(rew["ok"], rew)
        self.assertEqual(existing.read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertFalse(created_fp.exists())

    def test_grep_glob_filter_rg_and_python_fallback(self) -> None:
        proj = "grep-glob-proj"
        pdir = workspace._resolve_project_dir(proj)
        (pdir / "a.py").write_text("GLOB_NEEDLE_42 in python\n", encoding="utf-8")
        (pdir / "b.ts").write_text("GLOB_NEEDLE_42 in ts\n", encoding="utf-8")
        (pdir / "c.tsx").write_text("GLOB_NEEDLE_42 in tsx\n", encoding="utf-8")
        (pdir / "d.md").write_text("GLOB_NEEDLE_42 in md\n", encoding="utf-8")

        r_py = server.fs(action="grep", project=proj, pattern="GLOB_NEEDLE_42", target="*.py")
        self.assertTrue(r_py["ok"] and r_py["matched"])
        self.assertIn("a.py", r_py["stdout"])
        self.assertNotIn("b.ts", r_py["stdout"])

        r_ts = server.fs(action="grep", project=proj, pattern="GLOB_NEEDLE_42", target="*.{ts,tsx}")
        self.assertTrue(r_ts["ok"] and r_ts["matched"])
        self.assertIn("b.ts", r_ts["stdout"])
        self.assertIn("c.tsx", r_ts["stdout"])
        self.assertNotIn("a.py", r_ts["stdout"])

        r_neg = server.fs(action="grep", project=proj, pattern="GLOB_NEEDLE_42", target="!*.md")
        self.assertTrue(r_neg["ok"] and r_neg["matched"])
        self.assertNotIn("d.md", r_neg["stdout"])

        # Exercise stdlib _python_grep fallback directly (brace expansion, negation, literal fallback)
        p_ts = filesystem._python_grep(pdir, "GLOB_NEEDLE_42", "*.{ts,tsx}", pdir)
        self.assertTrue(p_ts["ok"] and p_ts["matched"])
        self.assertIn("b.ts", p_ts["stdout"])
        self.assertIn("c.tsx", p_ts["stdout"])
        self.assertNotIn("a.py", p_ts["stdout"])

        p_neg = filesystem._python_grep(pdir, "GLOB_NEEDLE_42", "!*.md", pdir)
        self.assertTrue(p_neg["ok"] and p_neg["matched"])
        self.assertNotIn("d.md", p_neg["stdout"])

        p_lit = filesystem._python_grep(pdir, "[invalid-regex", "*.py", pdir)
        self.assertTrue(p_lit["ok"] and p_lit.get("literal_fallback") is True)

    def test_trash_protects_registered_external_project_roots(self) -> None:
        ext_dir = home / "CustomZone" / "registered-root"
        ext_dir.mkdir(parents=True)
        inner = ext_dir / "file.txt"
        inner.write_text("safe", encoding="utf-8")
        self.assertTrue(projects.link_project(ext_dir, slug="registered-root")["ok"])

        # Registered project root and ~/Projects are protected even with allow_outside=True
        for protected in (ext_dir, home / "Projects"):
            res = server.fs(action="trash", path=str(protected), allow_outside=True)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "protected_root")
            self.assertTrue(protected.exists())

        # Trashing a regular file inside the registered project works & rewinds cleanly
        tr = server.fs(action="trash", project="registered-root", path="file.txt")
        self.assertTrue(tr["ok"], tr)
        self.assertFalse(inner.exists())
        self.assertTrue(server.fs(action="rewind", project="registered-root", target=tr["checkpoint_id"])["ok"])
        self.assertEqual(inner.read_text(encoding="utf-8"), "safe")

    def test_expanded_syntax_checks_outline_and_workspaces_registry(self) -> None:
        proj = "syntax-outline-proj"
        pdir = workspace._resolve_project_dir(proj)
        self.assertTrue(projects.set_active_project(proj)["ok"])

        # Shell syntax check
        sh_ok = server.fs(action="write", project=proj, path="ok.sh", content="#!/bin/sh\necho hi\n")
        self.assertTrue(sh_ok["ok"] and sh_ok.get("syntax_valid") is True)
        sh_bad = server.fs(action="write", project=proj, path="bad.sh", content="#!/bin/sh\nif then fi\n")
        self.assertTrue(sh_bad["ok"] and sh_bad.get("syntax_valid") is False)

        # JS / ESM syntax check when node is available
        if shutil.which("node"):
            js_esm = server.fs(action="write", project=proj, path="esm.js", content="export const answer = 42;\n")
            self.assertTrue(js_esm["ok"] and js_esm.get("syntax_valid") is True)
            js_bad = server.fs(action="write", project=proj, path="broken.js", content="function ( { }\n")
            self.assertTrue(js_bad["ok"] and js_bad.get("syntax_valid") is False)

        # fs(outline) delegates to core.codeintel for TS
        (pdir / "view.ts").write_text("export class Widget {\n  render() {}\n}\n", encoding="utf-8")
        outl = server.fs(action="outline", project=proj, path="view.ts")
        self.assertTrue(outl["ok"])
        self.assertEqual([s["name"] for s in outl["symbols"]], ["Widget", "Widget.render"])

        # fs(workspaces) includes active_project & registry
        ws = server.fs(action="workspaces", project="")
        self.assertTrue(ws["ok"])
        self.assertEqual(ws["active_project"], proj)
        self.assertIn("registry", ws)

    def test_ego_fetch_local_http_server_html_json_ssrf_and_needs_browser(self) -> None:
        proj = "fetch-test-proj"
        workspace._resolve_project_dir(proj)

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                if self.path == "/page.html":
                    body = (
                        "<!doctype html><html><head><title>Doc Title</title>"
                        "<style>body{color:red}</style><script>alert(1)</script></head>"
                        "<body><nav>SkipNav</nav><h1>Hello World</h1>"
                        "<p>See <a href='/docs/api'>API Docs</a> and <code>run()</code>.</p>"
                        "<ul><li>Item One</li><li>Item Two</li></ul>"
                        "<pre>x = 1</pre></body></html>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/gzip.html":
                    body = gzip.compress(b"<html><head><title>GZ</title></head><body><h1>Compressed</h1></body></html>")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Encoding", "gzip")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/data.json":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{\n  "ok": true,\n  "items": [1, 2, 3]\n}')
                elif self.path == "/doc.md":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/markdown; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b"# Raw MD\n\nBody text.")
                elif self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/data.json")
                    self.end_headers()
                elif self.path == "/redirect-ssrf":
                    self.send_response(302)
                    self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                    self.end_headers()
                elif self.path == "/forbidden":
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<html><body>Forbidden</body></html>")
                elif self.path == "/ratelimit":
                    self.send_response(429)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(b"Too Many Requests")
                elif self.path == "/spa":
                    padding = "<!-- " + ("a" * 5000) + " -->"
                    body = f"<html><head><title>App</title></head><body><div id='root'></div>{padding}</body></html>".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/cloudflare":
                    body = b"<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/binary":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.end_headers()
                    self.wfile.write(b"\x89PNG\r\n\x1a\n\x00\x00")
                elif self.path == "/huge":
                    lines = [f"row-{i:04d} " + ("H" * 50) for i in range(400)]
                    lines[200] = "row-0200 FETCH_SPILL_NEEDLE_5521"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write("\n".join(lines).encode("utf-8"))
                else:
                    self.send_response(404)
                    self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{port}"

        # HTML -> Markdown (works even when EGO_BIN does not exist!)
        with patch.object(browser, "EGO_BIN", str(home / "missing-ego-bin")):
            html_res = server.ego(action="fetch", url=f"{base}/page.html", project=proj)
        self.assertTrue(html_res["ok"], html_res)
        self.assertEqual(html_res["format"], "markdown")
        self.assertEqual(html_res["title"], "Doc Title")
        self.assertIn("# Hello World", html_res["content"])
        self.assertIn(f"[API Docs]({base}/docs/api)", html_res["content"])
        self.assertIn("`run()`", html_res["content"])
        self.assertIn("- Item One", html_res["content"])
        self.assertNotIn("SkipNav", html_res["content"])
        self.assertNotIn("alert(1)", html_res["content"])

        # Gzip HTML
        gz_res = server.ego(action="fetch", url=f"{base}/gzip.html", project=proj)
        self.assertTrue(gz_res["ok"] and "# Compressed" in gz_res["content"])

        # Compact JSON & raw Markdown
        js_res = server.ego(action="fetch", url=f"{base}/data.json", project=proj)
        self.assertTrue(js_res["ok"] and js_res["format"] == "json")
        self.assertEqual(js_res["content"], '{"ok":true,"items":[1,2,3]}')

        md_res = server.ego(action="fetch", url=f"{base}/doc.md", project=proj)
        self.assertTrue(md_res["ok"] and md_res["format"] == "markdown" and "# Raw MD" in md_res["content"])

        # Redirect follow & SSRF redirect block
        rd_res = server.ego(action="fetch", url=f"{base}/redirect", project=proj)
        self.assertTrue(rd_res["ok"] and rd_res["redirects"] == 1 and rd_res["format"] == "json")

        rd_ssrf = server.ego(action="fetch", url=f"{base}/redirect-ssrf", project=proj)
        self.assertFalse(rd_ssrf["ok"])
        self.assertEqual(rd_ssrf["code"], "blocked_url")

        # Direct SSRF metadata / scheme / DNS-rebind blocks
        for bad_url in (
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://[::ffff:169.254.169.254]/",
            "http://[fd00:ec2::254]/",
            "file:///etc/passwd",
        ):
            with self.subTest(bad_url=bad_url):
                r_blk = server.ego(action="fetch", url=bad_url, project=proj)
                self.assertFalse(r_blk["ok"])
                self.assertEqual(r_blk["code"], "blocked_url")

        fake_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]
        with patch.object(socket, "getaddrinfo", return_value=fake_addr):
            dns_blk = server.ego(action="fetch", url="http://rebind.example.test/", project=proj)
        self.assertFalse(dns_blk["ok"])
        self.assertEqual(dns_blk["code"], "blocked_url")

        # 403 / 429 / SPA shell / Cloudflare -> needs_browser: True
        for path_4xx, code_4xx in (("/forbidden", "http_403"), ("/ratelimit", "http_429")):
            r4 = server.ego(action="fetch", url=f"{base}{path_4xx}", project=proj)
            self.assertFalse(r4["ok"])
            self.assertEqual(r4["code"], code_4xx)
            self.assertTrue(r4.get("needs_browser"))
            self.assertIn("open_read", r4.get("hint", ""))

        for soft_path in ("/spa", "/cloudflare"):
            rs = server.ego(action="fetch", url=f"{base}{soft_path}", project=proj)
            self.assertTrue(rs["ok"])
            self.assertTrue(rs.get("needs_browser"))
            self.assertIn("open_read", rs.get("hint", ""))

        # Unsupported binary content type
        r_bin = server.ego(action="fetch", url=f"{base}/binary", project=proj)
        self.assertFalse(r_bin["ok"])
        self.assertEqual(r_bin["code"], "unsupported_content_type")

        # Large response spills into FTS5 output_search
        r_big = server.ego(action="fetch", url=f"{base}/huge", project=proj)
        self.assertTrue(r_big["ok"] and r_big.get("truncated") and r_big.get("output_spill"))
        hit = server.fs(action="output_search", target=r_big["output_spill"]["out_id"], pattern="FETCH_SPILL_NEEDLE_5521")
        self.assertTrue(hit["ok"] and hit["total"] >= 1)


class ProjectToolBatchSdkAndDashboardTests(_IsolatedCase):
    def test_project_tool_all_13_actions_and_mcp_wire(self) -> None:
        ext_repo = _init_git_repo(
            home / "Projects" / "wired-app",
            {
                "AGENTS.md": "# Wired App\nUse project tool.\n",
                "main.py": "def run_app():\n    return 42\n",
                "tests/test_app.py": (
                    "import unittest\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self): self.assertEqual(42, 42)\n"
                ),
            },
        )
        # 1. scan + 2. list
        sc = server.project(action="scan")
        self.assertTrue(sc["ok"] and sc["added"] >= 1)
        ls = server.project(action="list", query="wired")
        self.assertTrue(ls["ok"] and ls["count"] == 1 and ls["projects"][0]["slug"] == "wired-app")

        # 3. create
        cr = server.project(action="create", slug="created-via-tool", content="Tool created")
        self.assertTrue(cr["ok"] and cr["slug"] == "created-via-tool")

        # 4. link
        extra = home / "Manual" / "extra-proj"
        extra.mkdir(parents=True)
        (extra / "main.py").write_text("x = 1\n", encoding="utf-8")
        lk = server.project(action="link", path=str(extra), slug="extra-proj")
        self.assertTrue(lk["ok"] and lk["slug"] == "extra-proj")

        # 5. select (fuzzy + MCP wire compact JSON + _project_context piggyback)
        wire_sel = asyncio.run(server.mcp.call_tool("project", {"action": "select", "slug": "wired_app"}))
        self.assertFalse(wire_sel.is_error)
        raw_text = wire_sel.content[0].text
        self.assertEqual(raw_text, json.dumps(wire_sel.structured_content, ensure_ascii=False, separators=(",", ":")))
        self.assertEqual(wire_sel.structured_content["active_project"], "wired-app")
        self.assertIn("_project_context", wire_sel.structured_content)

        # 6. current
        cur = server.project(action="current")
        self.assertTrue(cur["ok"] and cur["active_project"] == "wired-app")
        self.assertEqual(cur["instructions_file"], "AGENTS.md")

        # 7. pin (toggle on + explicit unpin)
        self.assertTrue(server.project(action="pin", slug="wired-app")["pinned"])
        self.assertFalse(server.project(action="pin", slug="wired-app", target="unpin")["pinned"])

        # 8. map (defaults to active project when slug omitted)
        mp = server.project(action="map")
        self.assertTrue(mp["ok"] and mp["project"] == "wired-app" and "run_app" in mp["map"])

        # 9. git (defaults to active project)
        gt = server.project(action="git", query="status")
        self.assertTrue(gt["ok"] and gt["branch"] == "main")

        # 10. todo (defaults to active project)
        t_add = server.project(action="todo", query="add", content="Ship v3")
        self.assertTrue(t_add["ok"] and t_add["open_count"] == 1)
        t_done = server.project(action="todo", query="done", target=str(t_add["id"]))
        self.assertTrue(t_done["ok"] and t_done["done_count"] == 1)

        # 11. verify (persists last_verify into registry -> visible in current)
        vf = server.project(
            action="verify",
            query="test",
            content=f'"{sys.executable}" -m unittest discover -s tests -q',
        )
        self.assertTrue(vf["ok"] and "Ran 1 test" in vf["summary"])
        cur_after = server.project(action="current")
        self.assertTrue(cur_after["last_verify"]["ok"])
        self.assertIn("Ran 1 test", cur_after["last_verify"]["summary"])

        # 12. archive + unarchive (on non-active created project)
        self.assertTrue(server.project(action="archive", slug="created-via-tool")["archived"])
        self.assertFalse(server.project(action="archive", slug="created-via-tool", target="unarchive")["archived"])

        # 13. unlink + select clear
        self.assertTrue(server.project(action="unlink", slug="extra-proj")["ok"])
        self.assertTrue(server.project(action="select", target="clear")["active_project"] is None)
        self.assertIsNone(server.project(action="current")["active_project"])

        # Error propagation over MCP wire
        wire_err = asyncio.run(server.mcp.call_tool("project", {"action": "git", "slug": "wired-app", "query": "push"}))
        self.assertTrue(wire_err.is_error)
        self.assertEqual(wire_err.structured_content["code"], "invalid_git_subcommand")

    def test_batch_with_project_tool_and_compact(self) -> None:
        proj_dir = _init_git_repo(
            home / "Projects" / "batch-proj",
            {
                f"src/service_module_component_{i:02d}.py": (
                    f"class ServiceComponent{i:02d}:\n"
                    f"    def execute_pipeline_{i:02d}(self, a, b):\n"
                    f"        return a + b\n"
                )
                for i in range(60)
            },
        )
        self.assertTrue(projects.link_project(proj_dir, slug="batch-proj")["ok"])

        res = server.batch(
            calls=[
                {"tool": "project", "args": {"action": "select", "slug": "batch-proj"}},
                {"tool": "project", "args": {"action": "git", "query": "status"}},
                {"tool": "project", "args": {"action": "todo", "query": "add", "content": "Batch todo"}},
                {"tool": "project", "args": {"action": "map", "slug": "batch-proj", "max_chars": 4000}},
            ],
            compact=True,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["executed"], 4)
        map_step = res["results"][3]["result"]
        self.assertTrue(map_step["ok"])
        # Oversized map (>2048 B) is compacted with recoverable output_ref
        self.assertTrue(map_step.get("compacted"), map_step)
        ref = map_step["output_ref"]["read"]
        chunk = server.fs(**ref)
        self.assertTrue(chunk["ok"] and "ServiceComponent00" in chunk["content"])

    def test_host_sdk_project_and_scope_fence(self) -> None:
        a_dir = _init_git_repo(
            home / "Projects" / "sdk-alpha",
            {
                "core.py": "def alpha_fn():\n    return 1\n",
                "tests/test_alpha.py": (
                    "import unittest\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self): self.assertTrue(True)\n"
                ),
            },
        )
        b_dir = _init_git_repo(home / "Projects" / "sdk-beta", {"core.py": "def beta_fn():\n    return 2\n"})
        self.assertTrue(projects.link_project(a_dir, slug="sdk-alpha")["ok"])
        self.assertTrue(projects.link_project(b_dir, slug="sdk-beta")["ok"])

        code = (
            "assert host.project_slug == 'sdk-alpha'\n"
            "for forbidden in ('think', 'step', 'observe', 'plan'):\n"
            "    assert not hasattr(host, forbidden), forbidden\n"
            "assert host.project('list')['ok']\n"
            "m = host.project('map')\n"
            "assert m['ok'] and 'alpha_fn' in m['map'], m\n"
            "g = host.project('git', query='status')\n"
            "assert g['ok'] and g['branch'] == 'main', g\n"
            "t = host.project('todo', query='add', content='from sdk')\n"
            "assert t['ok'] and t['open_count'] == 1, t\n"
            "v = host.project('verify', query='test', content='python3 -c \"print(1)\"')\n"
            "assert v['ok'], v\n"
            "fenced = host.project('map', slug='sdk-beta')\n"
            "assert not fenced['ok'] and fenced['code'] == 'project_scope_fence', fenced\n"
            "print('SDK_PROJECT_OK')\n"
        )
        out = server.py(code=code, project="sdk-alpha")
        self.assertTrue(out["ok"], out.get("stderr") or out)
        self.assertIn("SDK_PROJECT_OK", out["stdout"])

    def test_active_project_fallback_sdk_fence_and_ego_space(self) -> None:
        a_dir = _init_git_repo(home / "Projects" / "fallback-alpha", {"mod.py": "def alpha_only(): return 1\n"})
        b_dir = _init_git_repo(home / "Projects" / "fallback-beta", {"mod.py": "def beta_only(): return 2\n"})
        self.assertTrue(projects.link_project(a_dir, slug="fallback-alpha")["ok"])
        self.assertTrue(projects.link_project(b_dir, slug="fallback-beta")["ok"])
        self.assertTrue(projects.set_active_project("fallback-alpha")["ok"])

        # Fix #1: py(..., project="") under active-project fallback keeps host.project_slug & scope fence locked
        code = (
            "assert host.project_slug == 'fallback-alpha', repr(host.project_slug)\n"
            "m = host.project('map')\n"
            "assert m['ok'] and 'alpha_only' in m['map'], m\n"
            "for act in ('map', 'git', 'todo', 'verify'):\n"
            "    blocked = host.project(act, slug='fallback-beta')\n"
            "    assert not blocked['ok'] and blocked['code'] == 'project_scope_fence', (act, blocked)\n"
            "print('FALLBACK_FENCE_OK')\n"
        )
        out = server.py(code=code, project="")
        self.assertTrue(out["ok"], out.get("stderr") or out)
        self.assertIn("FALLBACK_FENCE_OK", out["stdout"])

        # Fix #3: ego(action='tabs', project='') under active-project fallback names space 'proj:<active_slug>'
        fake_ego = home / "fake-ego-space-probe"
        fake_ego.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "js = sys.argv[sys.argv.index('-e') + 1] if '-e' in sys.argv else sys.stdin.read()\n"
            "print(json.dumps({'ok': True, 'captured_js': js}))\n",
            encoding="utf-8",
        )
        fake_ego.chmod(0o700)
        with patch.object(browser, "EGO_BIN", str(fake_ego)):
            ego_res = server.ego(action="tabs", project="")
            self.assertTrue(ego_res["ok"], ego_res)
            self.assertIn('taskSpace("proj:fallback-alpha")', ego_res["captured_js"])
            self.assertNotIn('taskSpace("proj:")', ego_res["captured_js"])

            # Also verify nested inbox slug replaces '/' with ':'
            self.assertTrue(projects.create_project("inbox/2026-12-26-ego")["ok"])
            self.assertTrue(projects.set_active_project("inbox/2026-12-26-ego")["ok"])
            ego_inbox = server.ego(action="tabs", project="")
            self.assertTrue(ego_inbox["ok"], ego_inbox)
            self.assertIn('taskSpace("proj:inbox:2026-12-26-ego")', ego_inbox["captured_js"])

    def test_dashboard_state_and_all_7_csrf_project_ops(self) -> None:
        from starlette.testclient import TestClient

        import gateway
        from gateway import __path__ as gw_pkg_path

        # Prepare an external git repo with a passing test & a second folder to link via dashboard
        scan_repo = _init_git_repo(
            home / "Projects" / "dash-repo",
            {
                "app.py": "def dash_entry():\n    return 1\n",
                ".fast-host.json": json.dumps({"verify": {"test": f'"{sys.executable}" -c "print(\'PASS\')"'}}),
            },
        )
        link_dir = home / "OutsideLink" / "linked-via-dash"
        link_dir.mkdir(parents=True)
        (link_dir / "main.py").write_text("print('linked')\n", encoding="utf-8")

        # Copy gateway package into temp home so oauth.STATE_FILE never touches the real repo
        copied_gw = shutil.copytree(
            Path(gw_pkg_path[0]), home / "gateway_dash_test", ignore=shutil.ignore_patterns("__pycache__")
        )
        with patch.object(gateway, "__path__", [str(copied_gw)]):
            import cloud_gateway
            from gateway import dashboard, oauth, proxy
        self.assertTrue(oauth.STATE_FILE.is_relative_to(home))

        with (
            patch.object(sys, "argv", ["server.py", "--http"]),
            patch("uvicorn.run") as run_mock,
            patch.object(server, "_trim_daemon_log_in_place"),
        ):
            server.main()

        local_app = run_mock.call_args.args[0]
        with (
            TestClient(local_app, base_url="http://127.0.0.1:8788") as local,
            TestClient(cloud_gateway.app, base_url="http://127.0.0.1:8789", client=("127.0.0.1", 50001)) as client,
        ):

            def upstream(method: str, path: str, headers: dict[str, str], body: bytes):
                resp = local.request(method, path, headers=headers, content=body)
                return resp.status_code, list(resp.headers.items()), resp.content

            with (
                patch.object(proxy, "_proxy_sync", upstream),
                patch.object(dashboard, "_proxy_sync", upstream),
            ):
                endpoint = "/dashboard/api/action"
                csrf_hdrs = {"X-Dashboard-Token": dashboard._DASHBOARD_CSRF}

                # CSRF & proxy-header enforcement
                self.assertEqual(client.post(endpoint, json={"op": "project_scan"}).status_code, 403)
                self.assertEqual(
                    client.post(
                        endpoint,
                        json={"op": "project_scan"},
                        headers={**csrf_hdrs, "X-Forwarded-For": "203.0.113.5"},
                    ).status_code,
                    403,
                )

                # 1. project_scan
                r_scan = client.post(endpoint, json={"op": "project_scan"}, headers=csrf_hdrs)
                self.assertEqual(r_scan.status_code, 200)
                self.assertTrue(r_scan.json()["ok"])

                # 2. project_link (missing path -> 400; valid path -> 200)
                self.assertEqual(
                    client.post(endpoint, json={"op": "project_link", "path": ""}, headers=csrf_hdrs).status_code, 400
                )
                r_link = client.post(
                    endpoint,
                    json={"op": "project_link", "path": str(link_dir), "slug": "linked-via-dash"},
                    headers=csrf_hdrs,
                )
                self.assertEqual(r_link.status_code, 200)
                self.assertTrue(r_link.json()["ok"] and r_link.json()["slug"] == "linked-via-dash")

                # 3. project_select
                r_sel = client.post(endpoint, json={"op": "project_select", "slug": "dash-repo"}, headers=csrf_hdrs)
                self.assertEqual(r_sel.status_code, 200)
                self.assertEqual(r_sel.json()["active_project"], "dash-repo")

                # 4. project_pin (idempotent explicit pin/unpin + toggle when omitted)
                r_pin1 = client.post(
                    endpoint, json={"op": "project_pin", "slug": "dash-repo", "pinned": True}, headers=csrf_hdrs
                )
                self.assertTrue(r_pin1.json()["ok"] and r_pin1.json()["pinned"] is True)
                # Repeating pinned=True or unpin=False stays pinned (idempotent, never flips back)
                r_pin2 = client.post(
                    endpoint, json={"op": "project_pin", "slug": "dash-repo", "pinned": True}, headers=csrf_hdrs
                )
                self.assertTrue(r_pin2.json()["ok"] and r_pin2.json()["pinned"] is True)
                r_pin3 = client.post(
                    endpoint, json={"op": "project_pin", "slug": "dash-repo", "unpin": False}, headers=csrf_hdrs
                )
                self.assertTrue(r_pin3.json()["ok"] and r_pin3.json()["pinned"] is True)
                # Explicit unpin & repeated pinned=False stay unpinned
                r_unpin = client.post(
                    endpoint, json={"op": "project_pin", "slug": "dash-repo", "unpin": True}, headers=csrf_hdrs
                )
                self.assertTrue(r_unpin.json()["ok"] and r_unpin.json()["pinned"] is False)
                r_unpin2 = client.post(
                    endpoint, json={"op": "project_pin", "slug": "dash-repo", "pinned": False}, headers=csrf_hdrs
                )
                self.assertTrue(r_unpin2.json()["ok"] and r_unpin2.json()["pinned"] is False)
                # Omitting explicit flag toggles False -> True -> False
                r_tog_on = client.post(endpoint, json={"op": "project_pin", "slug": "dash-repo"}, headers=csrf_hdrs)
                self.assertTrue(r_tog_on.json()["ok"] and r_tog_on.json()["pinned"] is True)
                r_tog_off = client.post(endpoint, json={"op": "project_pin", "slug": "dash-repo"}, headers=csrf_hdrs)
                self.assertTrue(r_tog_off.json()["ok"] and r_tog_off.json()["pinned"] is False)

                # 5. project_archive (archive + unarchive)
                r_arch = client.post(
                    endpoint, json={"op": "project_archive", "slug": "linked-via-dash"}, headers=csrf_hdrs
                )
                self.assertTrue(r_arch.json()["ok"] and r_arch.json()["archived"] is True)
                r_unarch = client.post(
                    endpoint,
                    json={"op": "project_archive", "slug": "linked-via-dash", "unarchive": True},
                    headers=csrf_hdrs,
                )
                self.assertTrue(r_unarch.json()["ok"] and r_unarch.json()["archived"] is False)

                # 6. project_todo (add, done, clear)
                r_tadd = client.post(
                    endpoint,
                    json={"op": "project_todo", "slug": "dash-repo", "sub": "add", "content": "Dashboard checklist"},
                    headers=csrf_hdrs,
                )
                self.assertTrue(r_tadd.json()["ok"])
                todo_id = r_tadd.json()["id"]

                # 7. project_verify
                r_ver = client.post(
                    endpoint,
                    json={"op": "project_verify", "slug": "dash-repo", "kind": "auto"},
                    headers=csrf_hdrs,
                )
                self.assertTrue(r_ver.json()["ok"], r_ver.json())

                # Verify _build_dashboard_state() via /dashboard/api/state
                state = client.get("/dashboard/api/state").json()
                self.assertTrue(state["ok"])
                self.assertEqual(state["active_project"]["slug"], "dash-repo")
                self.assertEqual(state["active_project"]["root_path"], str(scan_repo.resolve()))
                by_slug = {p["slug"]: p for p in state["projects"]}
                self.assertIn("dash-repo", by_slug)
                self.assertIn("linked-via-dash", by_slug)
                self.assertTrue(by_slug["dash-repo"]["last_verify"]["ok"])
                self.assertEqual(len(state["active_todos"]), 1)
                self.assertEqual(state["active_todos"][0]["title"], "Dashboard checklist")

                # Finish todo & clear active project via project_select with empty slug
                self.assertTrue(
                    client.post(
                        endpoint,
                        json={"op": "project_todo", "slug": "dash-repo", "sub": "done", "target": str(todo_id)},
                        headers=csrf_hdrs,
                    ).json()["ok"]
                )
                r_clr = client.post(endpoint, json={"op": "project_select", "slug": ""}, headers=csrf_hdrs)
                self.assertTrue(r_clr.json()["ok"] and r_clr.json()["active_project"] is None)
                state2 = client.get("/dashboard/api/state").json()
                self.assertIsNone(state2["active_project"])
                self.assertEqual(state2["active_todos"], [])

    def test_project_current_explicit_slug_without_changing_active(self) -> None:
        repo_a = _init_git_repo(home / "Projects" / "cur-alpha", {"AGENTS.md": "# Alpha\n"})
        repo_b = _init_git_repo(
            home / "Projects" / "cur-beta",
            {"CLAUDE.md": "# Beta rules\n", "app.py": "print('beta')\n"},
        )
        self.assertTrue(projects.link_project(repo_a)["ok"])
        self.assertTrue(projects.link_project(repo_b)["ok"])
        projects.todo_op("cur-beta", "add", content="Beta task")

        # When no active project is set, explicit slug still returns summary
        res_no_act = server.project(action="current", slug="cur-beta")
        self.assertTrue(res_no_act["ok"], res_no_act)
        self.assertIsNone(res_no_act["active_project"])
        self.assertEqual(res_no_act["project"]["slug"], "cur-beta")
        self.assertEqual(res_no_act["project_dir"], str(repo_b.resolve()))
        self.assertEqual(res_no_act["instructions_file"], "CLAUDE.md")
        self.assertEqual(res_no_act["todos"]["open_count"], 1)

        # When active project is cur-alpha, current(slug='cur-beta') inspects beta without changing active
        self.assertTrue(projects.set_active_project("cur-alpha")["ok"])
        res_exp = server.project(action="current", slug="cur-beta")
        self.assertTrue(res_exp["ok"], res_exp)
        self.assertEqual(res_exp["active_project"], "cur-alpha")
        self.assertEqual(res_exp["project"]["slug"], "cur-beta")
        self.assertEqual(projects.get_active_project_slug(), "cur-alpha")

        # Empty slug falls back to active project
        res_def = server.project(action="current")
        self.assertTrue(res_def["ok"])
        self.assertEqual(res_def["active_project"], "cur-alpha")
        self.assertEqual(res_def["project"]["slug"], "cur-alpha")

        # Unknown explicit slug returns project_not_found
        res_miss = server.project(action="current", slug="no-such-proj")
        self.assertFalse(res_miss["ok"])
        self.assertEqual(res_miss["code"], "project_not_found")

    def test_overlay_api_auth_state_and_actions(self) -> None:
        from starlette.testclient import TestClient

        import gateway
        from gateway import __path__ as gw_pkg_path

        repo = _init_git_repo(
            home / "Projects" / "ov-repo",
            {
                "app.py": "def run():\n    return 1\n",
                ".fast-host.json": json.dumps(
                    {
                        "summary": "Overlay test repo summary",
                        "verify": {"test": f'"{sys.executable}" -c "print(\'OV_PASS\')"'},
                    }
                ),
            },
        )
        link_dir = home / "OutsideOverlay" / "ov-linked"
        link_dir.mkdir(parents=True)
        (link_dir / "main.py").write_text("print('ov')\n", encoding="utf-8")

        tok_file = home / "overlay_token_dir" / "overlay_token"
        self.enterContext(patch.dict(os.environ, {"FAST_HOST_OVERLAY_TOKEN_PATH": str(tok_file)}))

        if "gateway.oauth" not in sys.modules:
            copied_gw = shutil.copytree(
                Path(gw_pkg_path[0]), home / "gateway_ov_test", ignore=shutil.ignore_patterns("__pycache__")
            )
            with patch.object(gateway, "__path__", [str(copied_gw)]):
                import cloud_gateway
                from gateway import dashboard, oauth, proxy
        else:
            import cloud_gateway
            from gateway import dashboard, oauth, proxy
        self.assertTrue(oauth.STATE_FILE.is_relative_to(home))

        token = dashboard.get_overlay_token()
        self.assertTrue(len(token) >= 20)
        self.assertTrue(tok_file.is_file())
        if os.name != "nt":
            self.assertEqual(tok_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(dashboard.get_overlay_token(), token)

        with (
            patch.object(sys, "argv", ["server.py", "--http"]),
            patch("uvicorn.run") as run_mock,
            patch.object(server, "_trim_daemon_log_in_place"),
        ):
            server.main()

        local_app = run_mock.call_args.args[0]
        gw_app = cloud_gateway.create_app(enable_cloud_mcp=False)
        with (
            TestClient(local_app, base_url="http://127.0.0.1:8788") as local,
            TestClient(gw_app, base_url="http://127.0.0.1:8789", client=("127.0.0.1", 50002)) as client,
        ):

            def upstream(method: str, path: str, headers: dict[str, str], body: bytes):
                resp = local.request(method, path, headers=headers, content=body)
                return resp.status_code, list(resp.headers.items()), resp.content

            with (
                patch.object(proxy, "_proxy_sync", upstream),
                patch.object(dashboard, "_proxy_sync", upstream),
            ):
                ov_hdrs = {"X-Overlay-Token": token}

                # Auth enforcement: missing token, wrong token, and proxy headers all rejected with 403
                self.assertEqual(client.get("/api/overlay/state").status_code, 403)
                self.assertEqual(
                    client.get("/api/overlay/state", headers={"X-Overlay-Token": "wrong-token"}).status_code, 403
                )
                self.assertEqual(
                    client.get(
                        "/api/overlay/state", headers={**ov_hdrs, "X-Forwarded-For": "198.51.100.1"}
                    ).status_code,
                    403,
                )
                self.assertEqual(client.post("/api/overlay/action", json={"op": "scan"}).status_code, 403)
                self.assertEqual(
                    client.post(
                        "/api/overlay/action", json={"op": "scan"}, headers={"X-Overlay-Token": "bad"}
                    ).status_code,
                    403,
                )

                # 1. scan
                r_scan = client.post("/api/overlay/action", json={"op": "scan"}, headers=ov_hdrs)
                self.assertEqual(r_scan.status_code, 200)
                self.assertTrue(r_scan.json()["ok"])

                # 2. bind_conv with sync_active=True
                r_bind = client.post(
                    "/api/overlay/action",
                    json={"op": "bind_conv", "conv_id": "c_ov_1", "slug": "ov-repo", "sync_active": True},
                    headers=ov_hdrs,
                )
                self.assertEqual(r_bind.status_code, 200)
                self.assertTrue(r_bind.json()["ok"] and r_bind.json()["slug"] == "ov-repo")
                self.assertEqual(projects.get_active_project_slug(), "ov-repo")

                # 3. todo_add, todo_done, todo_remove
                r_ta1 = client.post(
                    "/api/overlay/action",
                    json={"op": "todo_add", "slug": "ov-repo", "content": "Overlay open todo"},
                    headers=ov_hdrs,
                )
                self.assertTrue(r_ta1.json()["ok"])
                tid1 = r_ta1.json()["id"]
                r_ta2 = client.post(
                    "/api/overlay/action",
                    json={"op": "todo_add", "slug": "ov-repo", "content": "Overlay temp todo"},
                    headers=ov_hdrs,
                )
                tid2 = r_ta2.json()["id"]

                # 4. GET /api/overlay/state?conv_id=c_ov_1
                st_resp = client.get("/api/overlay/state?conv_id=c_ov_1", headers=ov_hdrs)
                self.assertEqual(st_resp.status_code, 200)
                st = st_resp.json()
                self.assertTrue(st["ok"])
                self.assertEqual(st["conv_id"], "c_ov_1")
                self.assertEqual(st["bound_project"]["slug"], "ov-repo")
                self.assertEqual(st["bound_project"]["root_path"], str(repo.resolve()))
                self.assertEqual(st["bound_project"]["summary"], "Overlay test repo summary")
                self.assertEqual(st["bound_project"]["open_todos"], 2)
                self.assertEqual(st["active_project"]["slug"], "ov-repo")
                self.assertEqual(st["conv_bindings"].get("c_ov_1"), "ov-repo")
                self.assertEqual(len(st["todos"]), 2)

                # 5. todo_done & todo_remove (also test integer target)
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "todo_done", "slug": "ov-repo", "target": tid1},
                        headers=ov_hdrs,
                    ).json()["ok"]
                )
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "todo_remove", "slug": "ov-repo", "target": str(tid2)},
                        headers=ov_hdrs,
                    ).json()["ok"]
                )

                # 6. link with bind_conv_id & create with bind_conv_id
                r_link = client.post(
                    "/api/overlay/action",
                    json={"op": "link", "path": str(link_dir), "slug": "ov-linked", "bind_conv_id": "c_ov_2"},
                    headers=ov_hdrs,
                )
                self.assertTrue(r_link.json()["ok"] and r_link.json()["bound_conv_id"] == "c_ov_2")
                self.assertEqual(projects.get_conversation_project("c_ov_2")["slug"], "ov-linked")

                r_create = client.post(
                    "/api/overlay/action",
                    json={
                        "op": "create",
                        "slug": "ov-created",
                        "description": "Created from overlay",
                        "bind_conv_id": "__pending_new_chat__",
                    },
                    headers=ov_hdrs,
                )
                self.assertTrue(r_create.json()["ok"] and r_create.json()["slug"] == "ov-created")
                self.assertEqual(projects.get_conversation_project("__pending_new_chat__")["slug"], "ov-created")

                # 7. pin & archive (and include_archived=1 filter)
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "pin", "slug": "ov-repo", "pinned": True},
                        headers=ov_hdrs,
                    ).json()["pinned"]
                )
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "archive", "slug": "ov-linked", "archived": True},
                        headers=ov_hdrs,
                    ).json()["archived"]
                )
                st_no_arch = client.get("/api/overlay/state?conv_id=c_ov_1", headers=ov_hdrs).json()
                self.assertNotIn("ov-linked", {p["slug"] for p in st_no_arch["projects"]})
                st_with_arch = client.get(
                    "/api/overlay/state?conv_id=c_ov_1&include_archived=1", headers=ov_hdrs
                ).json()
                self.assertIn("ov-linked", {p["slug"] for p in st_with_arch["projects"]})

                # 8. verify
                r_ver = client.post(
                    "/api/overlay/action",
                    json={"op": "verify", "slug": "ov-repo", "kind": "auto"},
                    headers=ov_hdrs,
                )
                self.assertTrue(r_ver.json()["ok"], r_ver.json())

                # 9. bind_conv empty slug unbinds & select_active empty clears
                r_unbind = client.post(
                    "/api/overlay/action",
                    json={"op": "bind_conv", "conv_id": "c_ov_1", "slug": ""},
                    headers=ov_hdrs,
                )
                self.assertTrue(r_unbind.json()["ok"] and r_unbind.json()["unbound"] is True)
                r_clr = client.post(
                    "/api/overlay/action",
                    json={"op": "select_active", "slug": ""},
                    headers=ov_hdrs,
                )
                self.assertTrue(r_clr.json()["ok"] and r_clr.json()["active_project"] is None)
                st_final = client.get("/api/overlay/state?conv_id=c_ov_1", headers=ov_hdrs).json()
                self.assertIsNone(st_final["bound_project"])
                self.assertIsNone(st_final["active_project"])
                self.assertIsNone(st_final["selected_project"])
                self.assertEqual(st_final["project_chats"], [])
                self.assertEqual(st_final["todos"], [])

                # 10. Project-bound left sidebar ops: select_sidebar_project, sync_catalog, bind_conv(title), rename_conv
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "archive", "slug": "ov-linked", "archived": False},
                        headers=ov_hdrs,
                    ).json()["ok"]
                )
                r_sb = client.post(
                    "/api/overlay/action",
                    json={"op": "select_sidebar_project", "slug": "ov-repo", "sync_active": True},
                    headers=ov_hdrs,
                )
                self.assertEqual(r_sb.status_code, 200)
                self.assertTrue(r_sb.json()["ok"] and r_sb.json()["slug"] == "ov-repo")
                self.assertEqual(projects.get_sidebar_selected_project(), "ov-repo")
                self.assertEqual(projects.get_active_project_slug(), "ov-repo")
                self.assertEqual(projects.get_conversation_project("__pending_new_chat__")["slug"], "ov-repo")

                # Add distinct todos to ov-repo and ov-linked to verify state todos follow selected_slug
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "todo_add", "slug": "ov-repo", "content": "Repo sidebar todo"},
                        headers=ov_hdrs,
                    ).json()["ok"]
                )
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "todo_add", "slug": "ov-linked", "content": "Linked sidebar todo"},
                        headers=ov_hdrs,
                    ).json()["ok"]
                )

                # sync_catalog validation + upsert
                self.assertEqual(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "sync_catalog", "items": "not-a-list"},
                        headers=ov_hdrs,
                    ).status_code,
                    400,
                )
                r_cat = client.post(
                    "/api/overlay/action",
                    json={
                        "op": "sync_catalog",
                        "items": [
                            {"conv_id": "c_cat_1", "title": "Catalog Chat 1", "is_agent_chat": True, "updated_epoch": 1700000100.0},
                            {"conv_id": "c_cat_2", "title": "Unbound Catalog Chat", "updated_epoch": 1700000200.0},
                            {"conv_id": "bad_id", "title": "Ignored"},
                        ],
                    },
                    headers=ov_hdrs,
                )
                self.assertEqual(r_cat.status_code, 200)
                self.assertTrue(r_cat.json()["ok"] and r_cat.json()["upserted"] == 2)

                # bind_conv with title
                r_bt = client.post(
                    "/api/overlay/action",
                    json={"op": "bind_conv", "conv_id": "c_cat_1", "slug": "ov-repo", "title": "Bound Chat One"},
                    headers=ov_hdrs,
                )
                self.assertEqual(r_bt.status_code, 200)
                self.assertTrue(r_bt.json()["ok"] and r_bt.json()["title"] == "Bound Chat One")

                # rename_conv validation + update
                self.assertEqual(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "rename_conv", "conv_id": "c_cat_1", "title": ""},
                        headers=ov_hdrs,
                    ).status_code,
                    400,
                )
                r_ren = client.post(
                    "/api/overlay/action",
                    json={"op": "rename_conv", "conv_id": "c_cat_1", "title": "Renamed Chat One"},
                    headers=ov_hdrs,
                )
                self.assertEqual(r_ren.status_code, 200)
                self.assertTrue(r_ren.json()["ok"] and r_ren.json()["title"] == "Renamed Chat One")

                # GET /api/overlay/state uses sidebar_selected_project (ov-repo) even when conv_id is bound to ov-linked
                st_sb = client.get("/api/overlay/state?conv_id=c_ov_2", headers=ov_hdrs).json()
                self.assertEqual(st_sb["bound_project"]["slug"], "ov-linked")
                self.assertEqual(st_sb["selected_project"]["slug"], "ov-repo")
                self.assertEqual([t["title"] for t in st_sb["todos"]], ["Repo sidebar todo"])
                self.assertEqual(len(st_sb["project_chats"]), 1)
                self.assertEqual(st_sb["project_chats"][0]["conv_id"], "c_cat_1")
                self.assertEqual(st_sb["project_chats"][0]["title"], "Renamed Chat One")
                self.assertIs(st_sb["project_chats"][0]["is_agent_chat"], True)
                avail_by_id = {c["conv_id"]: c for c in st_sb["available_chats"]}
                self.assertEqual(avail_by_id["c_cat_1"]["bound_project"], "ov-repo")
                self.assertIsNone(avail_by_id["c_cat_2"]["bound_project"])

                # Explicit ?project= overrides sidebar_selected_project when valid; invalid falls back
                st_exp = client.get("/api/overlay/state?conv_id=c_ov_2&project=ov-linked", headers=ov_hdrs).json()
                self.assertEqual(st_exp["selected_project"]["slug"], "ov-linked")
                self.assertEqual([t["title"] for t in st_exp["todos"]], ["Linked sidebar todo"])
                self.assertEqual([c["conv_id"] for c in st_exp["project_chats"]], ["c_ov_2"])

                st_inv = client.get("/api/overlay/state?conv_id=c_ov_2&project=no-such-proj", headers=ov_hdrs).json()
                self.assertEqual(st_inv["selected_project"]["slug"], "ov-repo")

                # Clearing sidebar_selected_project falls back to active_project
                r_sb_clr = client.post(
                    "/api/overlay/action",
                    json={"op": "select_sidebar_project", "slug": ""},
                    headers=ov_hdrs,
                )
                self.assertTrue(r_sb_clr.json()["ok"] and r_sb_clr.json()["selected_project"] is None)
                self.assertIsNone(projects.get_sidebar_selected_project())
                st_fb = client.get("/api/overlay/state?conv_id=c_ov_2", headers=ov_hdrs).json()
                self.assertEqual(st_fb["selected_project"]["slug"], "ov-repo")

    def test_overlay_api_gemini_layout(self) -> None:
        from starlette.testclient import TestClient

        import gateway
        from gateway import __path__ as gw_pkg_path

        tok_file = home / "overlay_layout_token_dir" / "overlay_token"
        self.enterContext(patch.dict(os.environ, {"FAST_HOST_OVERLAY_TOKEN_PATH": str(tok_file)}))

        if "gateway.oauth" not in sys.modules:
            copied_gw = shutil.copytree(
                Path(gw_pkg_path[0]), home / "gateway_layout_test", ignore=shutil.ignore_patterns("__pycache__")
            )
            with patch.object(gateway, "__path__", [str(copied_gw)]):
                import cloud_gateway
                from gateway import dashboard, oauth
        else:
            import cloud_gateway
            from gateway import dashboard, oauth
        self.assertTrue(oauth.STATE_FILE.is_relative_to(home))

        token = dashboard.get_overlay_token()
        ov_hdrs = {"X-Overlay-Token": token}
        gw_app = cloud_gateway.create_app(enable_cloud_mcp=False)

        # Direct helper guards: invalid pids and non-macOS return cleanly without crashing.
        self.assertEqual(dashboard._read_gemini_sidebar_layout(0), {"ok": False, "trusted": False})
        self.assertEqual(dashboard._read_gemini_sidebar_layout(-42), {"ok": False, "trusted": False})
        with patch.object(dashboard.sys, "platform", "linux"):
            self.assertEqual(dashboard._read_gemini_sidebar_layout(67753), {"ok": False, "trusted": False})

        seen_pids: list[int] = []
        sample_open = {
            "ok": True,
            "trusted": True,
            "window": {"x": 33.0, "y": 35.0, "w": 1461.0, "h": 885.0},
            "title": "Gemini - Fast-Host-MCP",
            "minimized": False,
            "sidebar_open": True,
            "sidebar_x": 33.0,
            "sidebar_w": 215.5,
            "splitter_x": 248.5,
        }
        sample_closed = {
            "ok": True,
            "trusted": True,
            "window": {"x": 33.0, "y": 35.0, "w": 1461.0, "h": 885.0},
            "title": "Gemini - Fast-Host-MCP",
            "minimized": False,
            "sidebar_open": False,
            "sidebar_x": 33.0,
            "sidebar_w": 0.0,
            "splitter_x": 0.0,
        }

        def fake_layout(pid: int) -> dict[str, object]:
            seen_pids.append(pid)
            if pid == 67753:
                return dict(sample_open)
            if pid == 67754:
                return dict(sample_closed)
            return {"ok": False, "trusted": False}

        with (
            patch.object(dashboard, "_read_gemini_sidebar_layout", side_effect=fake_layout),
            TestClient(gw_app, base_url="http://127.0.0.1:8789", client=("127.0.0.1", 50003)) as client,
        ):
            # Missing / wrong token / proxy header -> 403
            self.assertEqual(client.get("/api/overlay/gemini_layout?pid=67753").status_code, 403)
            self.assertEqual(
                client.get(
                    "/api/overlay/gemini_layout?pid=67753", headers={"X-Overlay-Token": "bad-token"}
                ).status_code,
                403,
            )
            self.assertEqual(
                client.get(
                    "/api/overlay/gemini_layout?pid=67753",
                    headers={**ov_hdrs, "X-Forwarded-For": "198.51.100.1"},
                ).status_code,
                403,
            )
            self.assertEqual(seen_pids, [])

            # Valid token -> 200 with open sidebar payload and Cache-Control: no-store
            r_open = client.get("/api/overlay/gemini_layout?pid=67753", headers=ov_hdrs)
            self.assertEqual(r_open.status_code, 200)
            self.assertEqual(r_open.headers.get("cache-control"), "no-store")
            self.assertEqual(r_open.json(), sample_open)

            # Collapsed sidebar payload
            r_closed = client.get("/api/overlay/gemini_layout?pid=67754", headers=ov_hdrs)
            self.assertEqual(r_closed.status_code, 200)
            self.assertEqual(r_closed.json(), sample_closed)

            # Missing / non-integer pid passes 0 cleanly
            r_bad = client.get("/api/overlay/gemini_layout?pid=abc", headers=ov_hdrs)
            self.assertEqual(r_bad.status_code, 200)
            self.assertEqual(r_bad.json(), {"ok": False, "trusted": False})

            self.assertEqual(seen_pids, [67753, 67754, 0])


class OverlayV2BackendTests(_IsolatedCase):
    def _create_fake_chatinfo_store(self, path: Path, rows: list[tuple[str, str, float]]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        try:
            con.execute(
                """
                CREATE TABLE ZCHATINFOSTOREDMODEL (
                    Z_PK INTEGER PRIMARY KEY,
                    ZLASTUPDATEDTIME TIMESTAMP,
                    ZCHATUUID VARCHAR,
                    ZROBINCONVERSATIONID VARCHAR
                )
                """
            )
            for idx, (u, r, ts) in enumerate(rows, start=1):
                con.execute(
                    "INSERT INTO ZCHATINFOSTOREDMODEL(Z_PK, ZLASTUPDATEDTIME, ZCHATUUID, ZROBINCONVERSATIONID) VALUES (?, ?, ?, ?)",
                    (idx, ts, u, r),
                )
            con.commit()
        finally:
            con.close()
        return path

    def test_v2_schema_migration_title_priority_and_never_raw_conv_id(self) -> None:
        from core.memory import _connect

        repo = _init_git_repo(home / "Projects" / "v2-alpha", {"app.py": "print('a')\n"})
        self.assertTrue(projects.link_project(repo)["ok"])

        # Legacy 4-column conv_projects & conv_catalog without title_source/is_deleted
        conn = _connect()
        try:
            conn.execute("DROP TABLE IF EXISTS conv_projects")
            conn.execute("DROP TABLE IF EXISTS conv_catalog")
            conn.execute(
                """
                CREATE TABLE conv_projects (
                    conv_id TEXT PRIMARY KEY,
                    project_slug TEXT NOT NULL,
                    updated_epoch REAL NOT NULL,
                    title TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE conv_catalog (
                    conv_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    is_agent_chat INTEGER NOT NULL DEFAULT 0,
                    updated_epoch REAL NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                "INSERT INTO conv_projects VALUES ('c_00995aa0ca1b2011', 'v2-alpha', 100.0, 'c_00995aa0ca1b2011')"
            )
            conn.execute(
                "INSERT INTO conv_projects VALUES ('c_2448ace356db7b77', 'v2-alpha', 200.0, 'Turn 1 prompt snippet that shadows')"
            )
            conn.execute(
                "INSERT INTO conv_catalog VALUES ('c_2448ace356db7b77', 'Real Gemini Title', 1, 199.0)"
            )
            conn.commit()
            projects._ensure_conv_projects_table(conn)
            projects._ensure_conv_projects_table(conn)
            cp_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_projects)").fetchall()}
            cc_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conv_catalog)").fetchall()}
            self.assertTrue({"title", "title_source", "is_deleted"}.issubset(cp_cols))
            self.assertTrue({"title_source", "is_deleted"}.issubset(cc_cols))
            conn.commit()
        finally:
            conn.close()

        # Display title: cc.title beats legacy cp.title (title_source == ''), raw c_... becomes ''
        chats = {c["conv_id"]: c for c in projects.list_project_conversations("v2-alpha")}
        self.assertEqual(chats["c_00995aa0ca1b2011"]["title"], "")
        self.assertEqual(chats["c_2448ace356db7b77"]["title"], "Real Gemini Title")

        # Fallback title inserted with fractional local epoch 1000.85
        projects.upsert_conv_catalog(
            [{"conv_id": "c_1111222233334444", "title": "Turn 1 fallback", "updated_epoch": 1000.85}],
            title_source="fallback",
        )
        # Catalog title arrives with server integer epoch 1000.0 <= 1000.85 -> MUST overwrite fallback!
        projects.upsert_conv_catalog(
            [{"conv_id": "c_1111222233334444", "title": "Authoritative Server Title", "updated_epoch": 1000.0}],
            title_source="catalog",
        )
        by_id = {c["conv_id"]: c for c in projects.list_catalog_conversations()}
        self.assertEqual(by_id["c_1111222233334444"]["title"], "Authoritative Server Title")
        self.assertEqual(by_id["c_1111222233334444"]["title_source"], "catalog")

        # Fallback with much newer timestamp MUST NOT overwrite catalog!
        projects.upsert_conv_catalog(
            [{"conv_id": "c_1111222233334444", "title": "Late Fallback", "updated_epoch": 9999.0}],
            title_source="fallback",
        )
        by_id2 = {c["conv_id"]: c for c in projects.list_catalog_conversations()}
        self.assertEqual(by_id2["c_1111222233334444"]["title"], "Authoritative Server Title")
        self.assertEqual(by_id2["c_1111222233334444"]["title_source"], "catalog")

        # Manual rename sets title_source='manual', preserves updated_epoch, and resists newer catalog updates
        self.assertTrue(projects.bind_conversation_project("c_1111222233334444", "v2-alpha")["ok"])
        conn = _connect()
        try:
            conn.execute("UPDATE conv_projects SET updated_epoch = 500.0 WHERE conv_id = 'c_1111222233334444'")
            conn.execute("UPDATE conv_catalog SET updated_epoch = 500.0 WHERE conv_id = 'c_1111222233334444'")
            conn.commit()
        finally:
            conn.close()

        ren = projects.rename_conversation_title("c_1111222233334444", "Manual Custom Name")
        self.assertTrue(ren["ok"] and ren["title_source"] == "manual")
        conn = _connect()
        try:
            cp_row = conn.execute(
                "SELECT title, title_source, updated_epoch FROM conv_projects WHERE conv_id = 'c_1111222233334444'"
            ).fetchone()
            cc_row = conn.execute(
                "SELECT title, title_source, updated_epoch FROM conv_catalog WHERE conv_id = 'c_1111222233334444'"
            ).fetchone()
            self.assertEqual((cp_row["title"], cp_row["title_source"], cp_row["updated_epoch"]), ("Manual Custom Name", "manual", 500.0))
            self.assertEqual((cc_row["title"], cc_row["title_source"], cc_row["updated_epoch"]), ("Manual Custom Name", "manual", 500.0))
        finally:
            conn.close()

        # Catalog sync MUST NOT overwrite manual rename even with newer timestamp
        projects.upsert_conv_catalog(
            [{"conv_id": "c_1111222233334444", "title": "Server Overwrite Attempt", "updated_epoch": 50000.0}],
            title_source="catalog",
        )
        proj_chats = {c["conv_id"]: c for c in projects.list_project_conversations("v2-alpha")}
        self.assertEqual(proj_chats["c_1111222233334444"]["title"], "Manual Custom Name")
        self.assertEqual(proj_chats["c_1111222233334444"]["title_source"], "manual")

        # Unassigned catalog chat rename works and preserves updated_epoch
        projects.upsert_conv_catalog(
            [{"conv_id": "c_aaaa1111bbbb2222", "title": "Unassigned Orig", "updated_epoch": 420.0}],
            title_source="catalog",
        )
        ren_un = projects.rename_conversation_title("c_aaaa1111bbbb2222", "Unassigned Manual")
        self.assertTrue(ren_un["ok"] and ren_un["updated_catalog"] and not ren_un["updated_binding"])
        cat_map = {c["conv_id"]: c for c in projects.list_catalog_conversations()}
        self.assertEqual(cat_map["c_aaaa1111bbbb2222"]["title"], "Unassigned Manual")
        self.assertEqual(cat_map["c_aaaa1111bbbb2222"]["title_source"], "manual")
        self.assertEqual(cat_map["c_aaaa1111bbbb2222"]["updated_epoch"], 420.0)

    def test_v2_chatinfo_alias_canonicalization_and_ghost_reconciliation(self) -> None:
        from core.memory import _connect

        repo_a = _init_git_repo(home / "Projects" / "canon-a", {"a.py": "1\n"})
        repo_b = _init_git_repo(home / "Projects" / "canon-b", {"b.py": "2\n"})
        self.assertTrue(projects.link_project(repo_a)["ok"])
        self.assertTrue(projects.link_project(repo_b)["ok"])

        # Missing ChatInfo2.store -> graceful no-op, is_known_live_chat returns None
        missing_store = home / "no_such_store" / "ChatInfo2.store"
        with patch.dict(os.environ, {"FAST_HOST_CHATINFO_STORE_PATH": str(missing_store)}):
            self.assertEqual(projects.canonicalize_conv_id("c_a03fb95244cd4d11"), "c_a03fb95244cd4d11")
            self.assertEqual(projects.get_chat_uuid_for_conv("c_0387a32fc1b568b1"), "")
            self.assertIsNone(projects.is_known_live_chat("c_00995aa0ca1b2011"))

        # Populate fake read-only ChatInfo2.store with ZCHATUUID <-> ZROBINCONVERSATIONID pairs
        store_path = self._create_fake_chatinfo_store(
            home / "fake_gemini" / "ChatInfo2.store",
            [
                ("c_a03fb95244cd4d11", "c_0387a32fc1b568b1", 100.0),
                ("c_5298c568d43e9f84", "c_2448ace356db7b77", 200.0),
                ("c_1ecc09d54296eeb0", "c_1ecc09d54296eeb0", 150.0),
            ],
        )

        # Insert raw pre-reconcile duplicate/shadow/ghost rows before turning on ChatInfo2.store
        now = time.time()
        conn = _connect()
        try:
            projects._ensure_conv_projects_table(conn)
            # Duplicate alias pair in conv_projects (UUID has manual title; Robin is newer)
            conn.execute(
                "INSERT INTO conv_projects VALUES ('c_a03fb95244cd4d11', 'canon-a', ?, 'Keep Manual Alias Title', 'manual', 0)",
                (now - 500.0,),
            )
            conn.execute(
                "INSERT INTO conv_projects VALUES ('c_0387a32fc1b568b1', 'canon-b', ?, 'Turn 1 Snippet', '', 0)",
                (now - 300.0,),
            )
            # Duplicate alias pair in conv_catalog
            conn.execute(
                "INSERT INTO conv_catalog VALUES ('c_a03fb95244cd4d11', 'AX UUID Title', 0, ?, '', 0)",
                (now - 400.0,),
            )
            conn.execute(
                "INSERT INTO conv_catalog VALUES ('c_0387a32fc1b568b1', 'Robin Server Title', 1, ?, 'catalog', 0)",
                (now - 450.0,),
            )
            # Turn-1 snippet shadowing authoritative catalog title
            conn.execute(
                "INSERT INTO conv_projects VALUES ('c_2448ace356db7b77', 'canon-a', ?, 'Old Turn 1 Snippet', '', 0)",
                (now - 250.0,),
            )
            conn.execute(
                "INSERT INTO conv_catalog VALUES ('c_2448ace356db7b77', 'True Catalog Title', 1, ?, 'catalog', 0)",
                (now - 260.0,),
            )
            # Old ghost (>120s, absent from both ChatInfo2.store and conv_catalog) -> MUST soft-delete
            conn.execute(
                "INSERT INTO conv_projects VALUES ('c_00995aa0ca1b2011', 'canon-a', ?, '', '', 0)",
                (now - 500.0,),
            )
            # Brand-new Turn 1 (<120s, absent from store and catalog) -> MUST NOT soft-delete!
            conn.execute(
                "INSERT INTO conv_projects VALUES ('c_deadbeef00000001', 'canon-a', ?, '', '', 0)",
                (now - 10.0,),
            )
            # Old web chat absent from local ChatInfo2.store BUT present in conv_catalog -> MUST NOT soft-delete!
            conn.execute(
                "INSERT INTO conv_projects VALUES ('c_feedface00000002', 'canon-a', ?, '', '', 0)",
                (now - 500.0,),
            )
            conn.execute(
                "INSERT INTO conv_catalog VALUES ('c_feedface00000002', 'Web Chat Title', 0, ?, 'catalog', 0)",
                (now - 500.0,),
            )
            conn.commit()
        finally:
            conn.close()

        with patch.dict(os.environ, {"FAST_HOST_CHATINFO_STORE_PATH": str(store_path)}):
            self.assertEqual(projects.canonicalize_conv_id("c_a03fb95244cd4d11"), "c_0387a32fc1b568b1")
            self.assertEqual(projects.get_chat_uuid_for_conv("c_0387a32fc1b568b1"), "c_a03fb95244cd4d11")
            self.assertIs(projects.is_known_live_chat("c_0387a32fc1b568b1"), True)
            self.assertIs(projects.is_known_live_chat("c_a03fb95244cd4d11"), True)
            self.assertIs(projects.is_known_live_chat("c_00995aa0ca1b2011"), False)

            conn = _connect()
            try:
                res1 = projects.reconcile_conv_aliases_and_ghosts(conn)
                res2 = projects.reconcile_conv_aliases_and_ghosts(conn)
            finally:
                conn.close()

            self.assertEqual(res1["merged_projects"], 1)
            self.assertEqual(res1["merged_catalog"], 1)
            self.assertEqual(res1["fixed_titles"], 1)
            self.assertEqual(res1["soft_deleted"], 1)
            self.assertEqual(res2, {"merged_projects": 0, "merged_catalog": 0, "fixed_titles": 0, "soft_deleted": 0})

            # Merged alias preserved newer project_slug ('canon-b') AND manual title, and is_agent_chat=True
            chats_b = {c["conv_id"]: c for c in projects.list_project_conversations("canon-b")}
            self.assertIn("c_0387a32fc1b568b1", chats_b)
            self.assertEqual(chats_b["c_0387a32fc1b568b1"]["title"], "Keep Manual Alias Title")
            self.assertEqual(chats_b["c_0387a32fc1b568b1"]["title_source"], "manual")
            self.assertEqual(chats_b["c_0387a32fc1b568b1"]["chat_uuid"], "c_a03fb95244cd4d11")
            self.assertIs(chats_b["c_0387a32fc1b568b1"]["is_agent_chat"], True)

            # Lookup by ZCHATUUID resolves canonical project seamlessly!
            self.assertEqual(projects.get_conversation_project("c_a03fb95244cd4d11")["slug"], "canon-b")

            # Ghost soft-deleted; brand-new Turn 1 and web catalog chat preserved; Turn-1 shadow fixed
            chats_a = {c["conv_id"]: c for c in projects.list_project_conversations("canon-a")}
            self.assertNotIn("c_00995aa0ca1b2011", chats_a)
            self.assertIn("c_deadbeef00000001", chats_a)
            self.assertIn("c_feedface00000002", chats_a)
            self.assertEqual(chats_a["c_2448ace356db7b77"]["title"], "True Catalog Title")

            # Bind/unbind/rename/upsert canonicalize ZCHATUUID automatically
            b_alias = projects.bind_conversation_project("c_5298c568d43e9f84", "canon-b")
            self.assertTrue(b_alias["ok"])
            self.assertEqual(b_alias["conv_id"], "c_2448ace356db7b77")
            r_alias = projects.rename_conversation_title("c_5298c568d43e9f84", "Renamed Via UUID")
            self.assertTrue(r_alias["ok"])
            self.assertEqual(r_alias["conv_id"], "c_2448ace356db7b77")
            u_alias = projects.unbind_conversation_project("c_5298c568d43e9f84")
            self.assertTrue(u_alias["ok"] and u_alias["unbound"])
            self.assertIsNone(projects.get_conversation_project("c_2448ace356db7b77"))

    def test_v2_overlay_tree_state_actions_bridge_live_and_layout(self) -> None:
        from starlette.testclient import TestClient

        import gateway
        from gateway import __path__ as gw_pkg_path

        repo_a = _init_git_repo(home / "Projects" / "tree-alpha", {"a.py": "print('a')\n"})
        repo_b = _init_git_repo(home / "Projects" / "tree-beta", {"b.py": "print('b')\n"})
        self.assertTrue(projects.link_project(repo_a)["ok"])
        self.assertTrue(projects.link_project(repo_b)["ok"])

        tok_file = home / "ov2_tok" / "overlay_token"
        bridge_state_file = home / "bridge-state.json"
        missing_store = home / "no_store" / "ChatInfo2.store"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "FAST_HOST_OVERLAY_TOKEN_PATH": str(tok_file),
                    "FAST_HOST_BRIDGE_STATE_PATH": str(bridge_state_file),
                    "FAST_HOST_CHATINFO_STORE_PATH": str(missing_store),
                },
            )
        )

        if "gateway.oauth" not in sys.modules:
            copied_gw = shutil.copytree(
                Path(gw_pkg_path[0]), home / "gateway_v2_test", ignore=shutil.ignore_patterns("__pycache__")
            )
            with patch.object(gateway, "__path__", [str(copied_gw)]):
                import cloud_gateway
                from gateway import dashboard, oauth, proxy
        else:
            import cloud_gateway
            from gateway import dashboard, oauth, proxy
        self.assertTrue(oauth.STATE_FILE.is_relative_to(home))

        # Reset transient dashboard caches for deterministic test isolation
        dashboard._BRIDGE_STATE_CACHE = None
        dashboard._LAST_AX_TITLE_STATE = None
        dashboard._LAYOUT_CACHE.clear()

        token = dashboard.get_overlay_token()
        ov_hdrs = {"X-Overlay-Token": token}

        with (
            patch.object(sys, "argv", ["server.py", "--http"]),
            patch("uvicorn.run") as run_mock,
            patch.object(server, "_trim_daemon_log_in_place"),
        ):
            server.main()

        local_app = run_mock.call_args.args[0]
        gw_app = cloud_gateway.create_app(enable_cloud_mcp=False)
        with (
            TestClient(local_app, base_url="http://127.0.0.1:8788") as local,
            TestClient(gw_app, base_url="http://127.0.0.1:8789", client=("127.0.0.1", 50004)) as client,
        ):

            def upstream(method: str, path: str, headers: dict[str, str], body: bytes):
                resp = local.request(method, path, headers=headers, content=body)
                return resp.status_code, list(resp.headers.items()), resp.content

            with (
                patch.object(proxy, "_proxy_sync", upstream),
                patch.object(dashboard, "_proxy_sync", upstream),
            ):
                # 1. Atomic prepare_new_chat sets __pending_new_chat__, sidebar_selected_project, and active_project
                r_prep = client.post(
                    "/api/overlay/action",
                    json={"op": "prepare_new_chat", "slug": "tree-alpha"},
                    headers=ov_hdrs,
                )
                self.assertEqual(r_prep.status_code, 200)
                prep = r_prep.json()
                self.assertTrue(prep["ok"])
                self.assertEqual(prep["slug"], "tree-alpha")
                self.assertEqual(projects.get_sidebar_selected_project(), "tree-alpha")
                self.assertEqual(projects.get_active_project_slug(), "tree-alpha")
                self.assertEqual(projects.get_conversation_project("__pending_new_chat__")["slug"], "tree-alpha")

                # 1b. prepare_standalone_chat clears __pending_new_chat__ without altering active/sidebar project
                r_std = client.post(
                    "/api/overlay/action",
                    json={"op": "prepare_standalone_chat"},
                    headers=ov_hdrs,
                )
                self.assertEqual(r_std.status_code, 200)
                self.assertTrue(r_std.json()["ok"])
                self.assertTrue(r_std.json()["cleared_pending"])
                self.assertIsNone(projects.get_conversation_project("__pending_new_chat__"))
                self.assertEqual(projects.get_active_project_slug(), "tree-alpha")

                # Re-arm via prepare_new_chat, then confirm empty-slug prepare_new_chat also clears pending
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "prepare_new_chat", "slug": "tree-alpha"},
                        headers=ov_hdrs,
                    ).json()["ok"]
                )
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "prepare_new_chat", "slug": ""},
                        headers=ov_hdrs,
                    ).json()["cleared_pending"]
                )
                self.assertIsNone(projects.get_conversation_project("__pending_new_chat__"))

                # 2. Todo CRUD for tree-beta works WITHOUT changing global active_project ('tree-alpha')
                r_tb = client.post(
                    "/api/overlay/action",
                    json={"op": "todo_add", "slug": "tree-beta", "content": "Beta isolated todo"},
                    headers=ov_hdrs,
                )
                self.assertTrue(r_tb.json()["ok"])
                beta_tid = r_tb.json()["id"]
                self.assertEqual(projects.get_active_project_slug(), "tree-alpha")

                # 3. Sync catalog + bind chats + move chat between projects with sync_sidebar=True
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={
                            "op": "sync_catalog",
                            "items": [
                                {"conv_id": "c_aaaa00010001", "title": "Alpha Architecture Review", "is_agent_chat": True, "updated_epoch": 1700001000.0},
                                {"conv_id": "c_bbbb00020002", "title": "Beta Migration Plan", "is_agent_chat": False, "updated_epoch": 1700002000.0},
                                {"conv_id": "c_cccc00030003", "title": "Unassigned Brainstorm", "is_agent_chat": True, "updated_epoch": 1700003000.0},
                            ],
                        },
                        headers=ov_hdrs,
                    ).json()["ok"]
                )
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "bind_conv", "conv_id": "c_aaaa00010001", "slug": "tree-alpha"},
                        headers=ov_hdrs,
                    ).json()["ok"]
                )
                # Bind to alpha then move cleanly to beta in 1 call with sync_sidebar=True
                self.assertTrue(
                    client.post(
                        "/api/overlay/action",
                        json={"op": "bind_conv", "conv_id": "c_bbbb00020002", "slug": "tree-alpha"},
                        headers=ov_hdrs,
                    ).json()["ok"]
                )
                r_move = client.post(
                    "/api/overlay/action",
                    json={"op": "bind_conv", "conv_id": "c_bbbb00020002", "slug": "tree-beta", "sync_sidebar": True},
                    headers=ov_hdrs,
                )
                self.assertTrue(r_move.json()["ok"] and r_move.json()["slug"] == "tree-beta")
                self.assertEqual(projects.get_sidebar_selected_project(), "tree-beta")
                self.assertEqual(projects.get_conversation_project("c_bbbb00020002")["slug"], "tree-beta")

                # 4. Write live bridge state with current PID -> bridge_online=True, busy_conv_ids, active_conv_id
                now = time.time()
                bridge_state_file.write_text(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "updated_ts": now,
                            "last_active_conv_id": "c_bbbb00020002",
                            "last_active_ts": now - 2.0,
                            "busy_conv_ids": ["c_aaaa00010001"],
                            "in_flight_count": 1,
                        }
                    ),
                    encoding="utf-8",
                )

                # Multi-project tree state with AX title matching Alpha Architecture Review
                st = client.get(
                    "/api/overlay/state?title=Gemini%20-%20Alpha%20Architecture%20Review",
                    headers=ov_hdrs,
                ).json()
                self.assertTrue(st["ok"])
                self.assertIs(st["bridge_online"], True)
                self.assertEqual(st["busy_conv_ids"], ["c_aaaa00010001"])
                self.assertEqual(st["active_conv_id"], "c_aaaa00010001")
                self.assertIn("project_chats", st)
                self.assertIn("available_chats", st)

                proj_by_slug = {p["slug"]: p for p in st["projects"]}
                alpha = proj_by_slug["tree-alpha"]
                beta = proj_by_slug["tree-beta"]
                self.assertEqual(alpha["chat_count"], 1)
                self.assertEqual(alpha["busy_count"], 1)
                self.assertEqual(alpha["chats"][0]["conv_id"], "c_aaaa00010001")
                self.assertIs(alpha["chats"][0]["is_busy"], True)
                self.assertIs(alpha["chats"][0]["is_active"], True)
                self.assertEqual(beta["chat_count"], 1)
                self.assertEqual(beta["busy_count"], 0)
                self.assertEqual(beta["open_todos"], 1)
                self.assertEqual([t["title"] for t in beta["todos"]], ["Beta isolated todo"])
                self.assertEqual([c["conv_id"] for c in st["unassigned_chats"]], ["c_cccc00030003"])

                # ?compact=1 omits legacy project_chats & available_chats
                st_compact = client.get("/api/overlay/state?compact=1", headers=ov_hdrs).json()
                self.assertNotIn("project_chats", st_compact)
                self.assertNotIn("available_chats", st_compact)
                self.assertEqual(st_compact["active_conv_id"], "c_bbbb00020002")

                # Bare generic title ("Gemini") with old last_active_ts (>15s, not busy) -> active_conv_id == ""
                bridge_state_file.write_text(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "updated_ts": now,
                            "last_active_conv_id": "c_bbbb00020002",
                            "last_active_ts": now - 60.0,
                            "busy_conv_ids": [],
                            "in_flight_count": 0,
                        }
                    ),
                    encoding="utf-8",
                )
                st_newchat = client.get("/api/overlay/state?title=Gemini", headers=ov_hdrs).json()
                self.assertEqual(st_newchat["active_conv_id"], "")

                # Bare generic title ("新对话") during recent Turn 1 (last_active_ts <= 15s) -> falls back to last_active_conv_id
                bridge_state_file.write_text(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "updated_ts": now,
                            "last_active_conv_id": "c_bbbb00020002",
                            "last_active_ts": now - 3.0,
                            "busy_conv_ids": [],
                            "in_flight_count": 0,
                        }
                    ),
                    encoding="utf-8",
                )
                st_turn1 = client.get("/api/overlay/state?title=%E6%96%B0%E5%AF%B9%E8%AF%9D", headers=ov_hdrs).json()
                self.assertEqual(st_turn1["active_conv_id"], "c_bbbb00020002")

                # Stale bridge state (>600s) -> bridge_online=False and busy_conv_ids=[]
                bridge_state_file.write_text(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "updated_ts": now - 900.0,
                            "last_active_conv_id": "c_bbbb00020002",
                            "last_active_ts": now - 900.0,
                            "busy_conv_ids": ["c_aaaa00010001"],
                            "in_flight_count": 1,
                        }
                    ),
                    encoding="utf-8",
                )
                st_stale = client.get("/api/overlay/state", headers=ov_hdrs).json()
                self.assertIs(st_stale["bridge_online"], False)
                self.assertEqual(st_stale["busy_conv_ids"], [])

                # Dead PID -> bridge_online=False
                bridge_state_file.write_text(
                    json.dumps(
                        {
                            "pid": 99999999,
                            "updated_ts": now,
                            "last_active_conv_id": "c_bbbb00020002",
                            "last_active_ts": now,
                            "busy_conv_ids": ["c_aaaa00010001"],
                            "in_flight_count": 1,
                        }
                    ),
                    encoding="utf-8",
                )
                with patch.object(dashboard, "_is_pid_alive", return_value=False):
                    st_dead = client.get("/api/overlay/state", headers=ov_hdrs).json()
                self.assertIs(st_dead["bridge_online"], False)
                self.assertEqual(st_dead["busy_conv_ids"], [])

                # Cleanup beta todo using explicit slug while active_project stays tree-alpha
                r_td = client.post(
                    "/api/overlay/action",
                    json={"op": "todo_done", "slug": "tree-beta", "target": beta_tid},
                    headers=ov_hdrs,
                )
                self.assertTrue(r_td.json()["ok"])
                self.assertEqual(projects.get_active_project_slug(), "tree-alpha")

                # 5. Enhanced gemini_layout enrichment + 35ms single-flight coalescer
                call_count = 0

                class FakeAXBridge:
                    def read_sidebar_layout(self, pid: int) -> dict[str, Any]:
                        nonlocal call_count
                        call_count += 1
                        return {
                            "ok": True,
                            "trusted": True,
                            "window": {"x": 40.0, "y": 35.0, "w": 1441.0, "h": 888.0},
                            "title": "Gemini - Beta Migration Plan",
                            "minimized": False,
                            "is_frontmost": True,
                            "fullscreen": False,
                            "sidebar_open": True,
                            "sidebar_x": 40.0,
                            "sidebar_w": 310.5,
                            "splitter_x": 350.5,
                            "sidebar_rect": {"x": 40.0, "y": 35.0, "w": 311.0, "h": 888.0},
                            "splitter_rect": {"x": 350.5, "y": 87.0, "w": 0.5, "h": 836.0},
                            "toolbar_rect": {"x": 40.0, "y": 35.0, "w": 1441.0, "h": 52.0},
                            "toolbar_h": 52.0,
                            "splitter_y": 87.0,
                            "content_top_offset": 52.0,
                            "search_button_rect": {"x": 273.0, "y": 35.0, "w": 44.0, "h": 44.0},
                            "toggle_button_rect": {"x": 305.0, "y": 35.0, "w": 44.0, "h": 44.0},
                            "active_chat_title": "Beta Migration Plan",
                        }

                dashboard._LAYOUT_CACHE.clear()
                with (
                    patch.object(dashboard.sys, "platform", "darwin"),
                    patch.object(dashboard, "_get_ax_bridge", return_value=FakeAXBridge()),
                ):
                    r_lay1 = client.get("/api/overlay/gemini_layout?pid=77777", headers=ov_hdrs)
                    r_lay2 = client.get("/api/overlay/gemini_layout?pid=77777", headers=ov_hdrs)
                self.assertEqual(r_lay1.status_code, 200)
                lay = r_lay1.json()
                self.assertTrue(lay["ok"] and lay["is_frontmost"] and not lay["fullscreen"])
                self.assertEqual(lay["content_top_offset"], 52.0)
                self.assertEqual(lay["toolbar_h"], 52.0)
                self.assertEqual(lay["splitter_y"], 87.0)
                self.assertEqual(lay["sidebar_rect"]["w"], 311.0)
                self.assertEqual(lay["splitter_rect"]["y"], 87.0)
                self.assertEqual(lay["toolbar_rect"]["h"], 52.0)
                self.assertEqual(lay["search_button_rect"]["x"], 273.0)
                self.assertEqual(lay["toggle_button_rect"]["x"], 305.0)
                self.assertEqual(lay["active_chat_title"], "Beta Migration Plan")
                self.assertEqual(lay["active_conv_id"], "c_bbbb00020002")
                self.assertEqual(r_lay2.json()["active_conv_id"], "c_bbbb00020002")
                # 35ms coalescer served the second burst call without invoking AX bridge twice!
                self.assertEqual(call_count, 1)

    def test_v2_active_title_matching_git_dirty_cache_and_concurrent_coalescer(self) -> None:
        # 1. extract_active_chat_title & match_active_conv_id tiers (exact > prefix > substring, tie-breaks)
        self.assertEqual(projects.extract_active_chat_title("Gemini"), "")
        self.assertEqual(projects.extract_active_chat_title("新对话"), "")
        self.assertEqual(projects.extract_active_chat_title("New chat"), "")
        self.assertEqual(projects.extract_active_chat_title("Gemini - 新对话"), "")
        self.assertEqual(projects.extract_active_chat_title("Gemini - Fast-Host Refactor"), "Fast-Host Refactor")
        self.assertEqual(projects.extract_active_chat_title("Gemini — Deep Dive"), "Deep Dive")

        entries = [
            {"conv_id": "c_exact_old", "titles": ["Fast-Host Refactor"], "updated_epoch": 100.0},
            {"conv_id": "c_exact_new", "titles": ["Fast-Host Refactor"], "updated_epoch": 200.0},
            {"conv_id": "c_prefix", "titles": ["Fast-Host Refactor v2"], "updated_epoch": 300.0},
            {"conv_id": "c_substr", "titles": ["Discuss Fast-Host Refactor Plan"], "updated_epoch": 400.0},
        ]
        # Exact wins over newer prefix/substring; recency breaks tie between exact matches
        self.assertEqual(projects.match_active_conv_id("Gemini - Fast-Host Refactor", entries), "c_exact_new")
        # last_active_conv_id breaks tie between exact matches
        self.assertEqual(
            projects.match_active_conv_id(
                "Gemini - Fast-Host Refactor", entries, last_active_conv_id="c_exact_old"
            ),
            "c_exact_old",
        )
        # Prefix wins over newer substring
        self.assertEqual(
            projects.match_active_conv_id("Gemini - Fast-Host Refactor v2 Extra", entries),
            "c_prefix",
        )
        # Substring matches cleanly
        self.assertEqual(
            projects.match_active_conv_id("Gemini - Refactor Plan", entries),
            "c_substr",
        )

        # 2. Background async git_dirty_count cache: non-blocking & detects dirty tracked file
        repo = _init_git_repo(home / "Projects" / "dirty-check", {"tracked.py": "x = 1\n"})
        self.assertTrue(projects.link_project(repo)["ok"])
        (repo / "tracked.py").write_text("x = 2\n", encoding="utf-8")
        rp_str = str(repo.resolve())
        with projects._GIT_CACHE_LOCK:
            projects._GIT_DIRTY_CACHE.pop(rp_str, None)
            projects._GIT_DIRTY_INFLIGHT.discard(rp_str)

        snap1 = projects.get_overlay_tree_snapshot(refresh_git_dirty=True)
        p1 = next(p for p in snap1["projects"] if p["slug"] == "dirty-check")
        # Wait briefly for background thread pool worker to finish probing git status
        deadline = time.monotonic() + 3.0
        dirty_val = p1["git_dirty_count"]
        while dirty_val is None and time.monotonic() < deadline:
            time.sleep(0.05)
            snap2 = projects.get_overlay_tree_snapshot(refresh_git_dirty=False)
            dirty_val = next(p for p in snap2["projects"] if p["slug"] == "dirty-check")["git_dirty_count"]
        self.assertEqual(dirty_val, 1)

        # 3. Single-flight coalescer: concurrent bursts invoke AX bridge only once
        import gateway
        from gateway import __path__ as gw_pkg_path

        if "gateway.oauth" not in sys.modules:
            copied_gw = shutil.copytree(
                Path(gw_pkg_path[0]), home / "gateway_coalesce_test", ignore=shutil.ignore_patterns("__pycache__")
            )
            with patch.object(gateway, "__path__", [str(copied_gw)]):
                from gateway import dashboard, oauth
        else:
            from gateway import dashboard, oauth
        self.assertTrue(oauth.STATE_FILE.is_relative_to(home))

        calls = 0
        gate = threading.Event()

        class SlowFakeBridge:
            def read_sidebar_layout(self, pid: int) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                gate.wait(timeout=0.1)
                return {
                    "ok": True,
                    "trusted": True,
                    "window": {"x": 0.0, "y": 0.0, "w": 1200.0, "h": 800.0},
                    "title": "Gemini",
                    "minimized": False,
                    "is_frontmost": True,
                    "fullscreen": False,
                    "sidebar_open": True,
                    "sidebar_x": 0.0,
                    "sidebar_w": 260.0,
                    "splitter_x": 260.0,
                    "sidebar_rect": {"x": 0.0, "y": 0.0, "w": 260.0, "h": 800.0},
                    "splitter_rect": {"x": 260.0, "y": 52.0, "w": 0.5, "h": 748.0},
                    "toolbar_rect": {"x": 0.0, "y": 0.0, "w": 1200.0, "h": 52.0},
                    "toolbar_h": 52.0,
                    "splitter_y": 52.0,
                    "content_top_offset": 52.0,
                    "search_button_rect": None,
                    "toggle_button_rect": None,
                    "active_chat_title": "",
                }

        dashboard._LAYOUT_CACHE.clear()
        results: list[dict[str, Any]] = []
        with (
            patch.object(dashboard.sys, "platform", "darwin"),
            patch.object(dashboard, "_get_ax_bridge", return_value=SlowFakeBridge()),
        ):
            def worker() -> None:
                results.append(dashboard._read_gemini_sidebar_layout(88888))

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            time.sleep(0.02)
            gate.set()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)

        self.assertEqual(len(results), 2)
        self.assertEqual(calls, 1)
        self.assertTrue(all(r.get("ok") and r.get("content_top_offset") == 52.0 for r in results))

    def test_v2_delete_project_prune_empty_and_no_auto_repopulate(self) -> None:
        from starlette.testclient import TestClient

        from core.memory import _connect

        import gateway
        from gateway import __path__ as gw_pkg_path

        repo_keep = _init_git_repo(home / "Projects" / "keep-me", {"keep.py": "print('keep')\n"})
        repo_empty_1 = _init_git_repo(home / "Projects" / "empty-one", {"e1.py": "print('e1')\n"})
        repo_empty_2 = _init_git_repo(home / "Projects" / "empty-two", {"e2.py": "print('e2')\n"})
        repo_ghost_only = _init_git_repo(home / "Projects" / "ghost-only", {"g.py": "print('g')\n"})

        for r in (repo_keep, repo_empty_1, repo_empty_2, repo_ghost_only):
            self.assertTrue(projects.link_project(r)["ok"])

        store_path = self._create_fake_chatinfo_store(
            home / "prune_store" / "ChatInfo2.store",
            [("c_live_chat_11111111", "c_live_chat_11111111", 100.0)],
        )
        tok_file = home / "ov2_prune_tok" / "overlay_token"
        bridge_state_file = home / "prune-bridge-state.json"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "FAST_HOST_CHATINFO_STORE_PATH": str(store_path),
                    "FAST_HOST_OVERLAY_TOKEN_PATH": str(tok_file),
                    "FAST_HOST_BRIDGE_STATE_PATH": str(bridge_state_file),
                },
            )
        )

        # Bind 1 live chat to keep-me; give empty-one a todo + __pending_new_chat__ (0 real chats);
        # give ghost-only ONLY a stale (>120s) ghost conversation absent from ChatInfo2.store & conv_catalog.
        self.assertTrue(projects.bind_conversation_project("c_live_chat_11111111", "keep-me")["ok"])
        projects.upsert_conv_catalog(
            [{"conv_id": "c_live_chat_11111111", "title": "Keep Me Chat", "updated_epoch": time.time()}],
            title_source="catalog",
        )
        self.assertTrue(projects.todo_op("empty-one", "add", content="Orphan todo")["ok"])
        self.assertTrue(projects.prepare_new_chat_project("empty-one")["ok"])
        conn = _connect()
        try:
            projects._ensure_conv_projects_table(conn)
            conn.execute(
                "INSERT INTO conv_projects VALUES ('c_deadbeef99999999', 'ghost-only', ?, '', '', 0)",
                (time.time() - 500.0,),
            )
            conn.execute("DELETE FROM workspace_state WHERE key = 'last_scan_epoch'")
            conn.commit()
        finally:
            conn.close()

        # Verify prune_empty_projects reconciles ghosts, deletes all 3 empty projects, falls back active/sidebar to keep-me,
        # and NEVER touches any files on disk!
        pr = projects.prune_empty_projects()
        self.assertTrue(pr["ok"])
        self.assertEqual(pr["deleted_count"], 3)
        self.assertEqual(pr["deleted_slugs"], ["empty-one", "empty-two", "ghost-only"])
        self.assertEqual([p["slug"] for p in pr["remaining_projects"]], ["keep-me"])
        self.assertEqual(pr["remaining_projects"][0]["chat_count"], 1)
        self.assertEqual(pr["active_project"], "keep-me")
        self.assertEqual(pr["selected_project"], "keep-me")
        self.assertEqual(projects.get_active_project_slug(), "keep-me")
        self.assertEqual(projects.get_sidebar_selected_project(), "keep-me")

        # Disk files MUST remain 100% untouched
        self.assertTrue((repo_empty_1 / "e1.py").is_file())
        self.assertTrue((repo_empty_2 / "e2.py").is_file())
        self.assertTrue((repo_ghost_only / "g.py").is_file())

        # Polling get_overlay_tree_snapshot & list_projects MUST NOT auto-repopulate pruned empty projects
        snap = projects.get_overlay_tree_snapshot(refresh_git_dirty=False)
        self.assertEqual([p["slug"] for p in snap["projects"]], ["keep-me"])
        listed = projects.list_projects(include_archived=True)
        self.assertEqual([p["slug"] for p in listed["projects"]], ["keep-me"])

        # Re-link empty-one & test POST /api/overlay/action ops 'delete' and 'prune_empty'
        self.assertTrue(projects.link_project(repo_empty_1)["ok"])
        self.assertTrue(projects.link_project(repo_empty_2)["ok"])

        if "gateway.oauth" not in sys.modules:
            copied_gw = shutil.copytree(
                Path(gw_pkg_path[0]), home / "gateway_prune_test", ignore=shutil.ignore_patterns("__pycache__")
            )
            with patch.object(gateway, "__path__", [str(copied_gw)]):
                import cloud_gateway
                from gateway import dashboard, oauth, proxy
        else:
            import cloud_gateway
            from gateway import dashboard, oauth, proxy
        self.assertTrue(oauth.STATE_FILE.is_relative_to(home))

        token = dashboard.get_overlay_token()
        ov_hdrs = {"X-Overlay-Token": token}
        with (
            patch.object(sys, "argv", ["server.py", "--http"]),
            patch("uvicorn.run") as run_mock,
            patch.object(server, "_trim_daemon_log_in_place"),
        ):
            server.main()
        local_app = run_mock.call_args.args[0]
        gw_app = cloud_gateway.create_app(enable_cloud_mcp=False)
        with (
            TestClient(local_app, base_url="http://127.0.0.1:8788") as local,
            TestClient(gw_app, base_url="http://127.0.0.1:8789", client=("127.0.0.1", 50005)) as client,
        ):
            def upstream(method: str, path: str, headers: dict[str, str], body: bytes):
                resp = local.request(method, path, headers=headers, content=body)
                return resp.status_code, list(resp.headers.items()), resp.content

            with (
                patch.object(proxy, "_proxy_sync", upstream),
                patch.object(dashboard, "_proxy_sync", upstream),
            ):
                # Missing slug -> 400
                self.assertEqual(
                    client.post("/api/overlay/action", json={"op": "delete"}, headers=ov_hdrs).status_code,
                    400,
                )
                # Unknown slug -> ok=False
                r_miss = client.post(
                    "/api/overlay/action", json={"op": "delete", "slug": "no-such-slug"}, headers=ov_hdrs
                )
                self.assertFalse(r_miss.json()["ok"])

                # Set empty-one as active & sidebar, then delete via API -> falls back cleanly to remaining project
                self.assertTrue(projects.prepare_new_chat_project("empty-one")["ok"])
                r_del = client.post(
                    "/api/overlay/action", json={"op": "delete", "slug": "empty-one"}, headers=ov_hdrs
                )
                self.assertEqual(r_del.status_code, 200)
                del_body = r_del.json()
                self.assertTrue(del_body["ok"] and del_body["deleted"] == "empty-one")
                self.assertIn(del_body["active_project"], {"keep-me", "empty-two"})
                self.assertTrue((repo_empty_1 / "e1.py").is_file())

                # op="prune_empty" removes remaining empty-two and keeps keep-me
                r_pr = client.post("/api/overlay/action", json={"op": "prune_empty"}, headers=ov_hdrs)
                self.assertEqual(r_pr.status_code, 200)
                pr_body = r_pr.json()
                self.assertTrue(pr_body["ok"])
                self.assertEqual(pr_body["deleted_slugs"], ["empty-two"])
                self.assertEqual([p["slug"] for p in pr_body["remaining_projects"]], ["keep-me"])
                self.assertTrue((repo_empty_2 / "e2.py").is_file())

                # Deleting the last remaining project clears active_project & sidebar_selected_project to None
                r_del_last = client.post(
                    "/api/overlay/action", json={"op": "delete", "slug": "keep-me"}, headers=ov_hdrs
                )
                self.assertTrue(r_del_last.json()["ok"])
                self.assertIsNone(r_del_last.json()["active_project"])
                self.assertIsNone(r_del_last.json()["selected_project"])
                self.assertEqual(r_del_last.json()["remaining_count"], 0)
                self.assertTrue((repo_keep / "keep.py").is_file())


if __name__ == "__main__":
    unittest.main()
