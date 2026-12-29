"""Edit guard, sidecar snapshots and undo."""

from __future__ import annotations

import difflib
import errno
import functools
import hashlib
import inspect
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.audit import _audit
from core.permissions import _check_project_fence
from core.runtime import (
    _ACTIVE_CALL_ID,
    _AGENT_FILE_HASHES,
    _AGENT_FILE_MTIMES,
    _CHANNEL_CTX,
    _CP_LOCK,
    _IN_FLIGHT,
    _IN_FLIGHT_LOCK,
    _NOTIFIED_EXT_MTIMES,
    BG_LOG_DIR,
    current_caller_id,
    is_multi_agent_active,
    parse_channel,
)
from core.workspace import _push_project_event, _resolve_project_dir, _resolve_scoped_path

_CP_INDEX_FILE = BG_LOG_DIR / "checkpoints_index.json"


def _file_sha256(p: Path) -> str:
    if not p.is_file():
        return ""
    try:
        with p.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except Exception:
        return ""


# The event scanner observes the filesystem globally. Overwrite checks also
# retain each channel's own observation across batch / Python SDK calls.
_SEEN_VERSIONS: OrderedDict[tuple[str, str], str] = OrderedDict()
_SEEN_VERSIONS_MAX = 8192


def _reader_key(path: str) -> tuple[str, str]:
    return (current_caller_id(), path)


def _record_agent_seen(p: Path, *, content: bytes | None = None) -> str:
    sha = _file_sha256(p) if content is None else hashlib.sha256(content).hexdigest()
    if sha:
        try:
            rp_str = str(p.resolve())
            mtime_ns = p.stat().st_mtime_ns
        except OSError:
            return sha
        with _CP_LOCK:
            rkey = _reader_key(rp_str)
            _SEEN_VERSIONS[rkey] = sha
            _SEEN_VERSIONS.move_to_end(rkey)
            while len(_SEEN_VERSIONS) > _SEEN_VERSIONS_MAX:
                _SEEN_VERSIONS.popitem(last=False)
            _AGENT_FILE_HASHES[rp_str] = sha
            _AGENT_FILE_MTIMES[rp_str] = mtime_ns
            _NOTIFIED_EXT_MTIMES.pop(rp_str, None)
    return sha


class RevisionError(ValueError):
    def __init__(self, code: str, path: Path, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.path = path
        self.details: dict[str, Any] = dict(details or {})


def check_revision(path: Path, current: str, expected: str | None, *, guard: bool = False) -> None:
    """Explicit preconditions take precedence even when force_overwrite is set."""
    cur_sha = current or "missing"
    if expected is not None:
        if not isinstance(expected, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{64}|missing)", expected):
            raise RevisionError("invalid_revision", path, "Use the sha256 from fs.read or 'missing' for a new file.")
        if expected.lower() != cur_sha:
            raise RevisionError(
                "revision_conflict",
                path,
                "The file changed. Read the latest version and merge before retrying.",
                details={"current_sha256": cur_sha, "sha256": cur_sha},
            )
        return
    if not guard:
        return
    key = str(path.resolve())
    base, _ = parse_channel(_CHANNEL_CTX.get())
    with _CP_LOCK:
        rkey = _reader_key(key)
        if rkey in _SEEN_VERSIONS:
            known = _SEEN_VERSIONS[rkey]
            _SEEN_VERSIONS.move_to_end(rkey)
        elif base == "cloud":
            known = None
        else:
            known = _AGENT_FILE_HASHES.get(key)
    if known and known != current:
        raise RevisionError(
            "human_concurrent_edit_detected",
            path,
            "The file changed since this channel last read it. Re-read and merge before writing.",
            details={"current_sha256": cur_sha, "sha256": cur_sha},
        )


def _compute_unified_diff(
    path_label: str, before_bytes: bytes | None, after_bytes: bytes | None
) -> tuple[str, int, int]:
    if (before_bytes and len(before_bytes) > 500_000) or (after_bytes and len(after_bytes) > 500_000):
        return "[Binary or large file >500KB — diff omitted]", 0, 0
    try:
        b_lines = before_bytes.decode("utf-8").splitlines() if before_bytes is not None else []
        a_lines = after_bytes.decode("utf-8").splitlines() if after_bytes is not None else []
    except UnicodeDecodeError:
        return "[Binary file changed]", 0, 0
    diff_iter = list(
        difflib.unified_diff(
            b_lines,
            a_lines,
            fromfile=f"a/{path_label}" if before_bytes is not None else "/dev/null",
            tofile=f"b/{path_label}" if after_bytes is not None else "/dev/null",
            lineterm="",
            n=3,
        )
    )
    added = sum(1 for ln in diff_iter if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_iter if ln.startswith("-") and not ln.startswith("---"))
    if len(diff_iter) > 360:
        diff_txt = "\n".join(diff_iter[:360]) + f"\n... [{len(diff_iter) - 360} more diff lines omitted]"
    else:
        diff_txt = "\n".join(diff_iter)
    return diff_txt[:18_000], added, removed


def _load_cp_index(*, strict: bool = False) -> list[dict[str, Any]]:
    if not _CP_INDEX_FILE.is_file():
        return []
    try:
        data = json.loads(_CP_INDEX_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ValueError("Invalid checkpoint index")
        return data
    except (ValueError, OSError):
        if strict:
            raise
        return []


class KeyedRLock:
    """Deadlock-free per-path reentrant lock acquiring canonical resolved paths in sorted order."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}
        self._refcounts: dict[str, int] = {}
        self._fallback = threading.RLock()

    @staticmethod
    def _canonical(path: str | Path) -> str:
        raw = str(path).strip()
        if not raw:
            return ""
        p = Path(raw).expanduser()
        try:
            return str(p.resolve())
        except OSError:
            return os.path.abspath(str(p))

    @contextmanager
    def acquire_paths(self, paths: Iterable[str | Path]) -> Iterator[None]:
        keys = sorted({c for p in paths if (c := self._canonical(p))})
        if not keys:
            yield
            return
        targets: list[tuple[str, threading.RLock]] = []
        with self._guard:
            for k in keys:
                lk = self._locks.get(k)
                if lk is None:
                    lk = threading.RLock()
                    self._locks[k] = lk
                self._refcounts[k] = self._refcounts.get(k, 0) + 1
                targets.append((k, lk))
        acquired: list[threading.RLock] = []
        try:
            for _, lk in targets:
                lk.acquire()
                acquired.append(lk)
            yield
        finally:
            for lk in reversed(acquired):
                lk.release()
            with self._guard:
                for k, _ in targets:
                    rc = self._refcounts.get(k, 1) - 1
                    if rc <= 0:
                        self._refcounts.pop(k, None)
                        self._locks.pop(k, None)
                    else:
                        self._refcounts[k] = rc

    def __enter__(self) -> KeyedRLock:
        self._fallback.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._fallback.release()


_MUTATION_LOCK = KeyedRLock()
acquire_paths = _MUTATION_LOCK.acquire_paths

_MUTATING_ACTIONS = frozenset({"write", "patch", "apply_edits", "trash", "rewind"})


def _extract_mutation_paths(
    sig: inspect.Signature, action: str, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> list[Path]:
    try:
        ba = sig.bind_partial(action, *args, **kwargs)
        ba.apply_defaults()
        bound = ba.arguments
    except Exception:
        bound = dict(kwargs)

    project = str(bound.get("project") or "")
    allow_outside = bool(bound.get("allow_outside", False))
    path = str(bound.get("path") or "")
    target = str(bound.get("target") or "")
    edits_json = str(bound.get("edits_json") or "")

    proj_dir: Path | None = None
    if project.strip():
        try:
            proj_dir = _resolve_project_dir(project, auto_create=False)
        except Exception:
            return []

    paths: list[Path] = []
    if action == "write":
        raw_p = path.strip() or target.strip()
        if raw_p:
            paths.append(_resolve_scoped_path(raw_p, proj_dir))
    elif action == "trash":
        if path.strip():
            paths.append(_resolve_scoped_path(path, proj_dir))
    elif action == "patch" and (target or not edits_json.strip()):
        if path.strip():
            paths.append(_resolve_scoped_path(path, proj_dir))
    elif action in {"apply_edits", "patch"} and edits_json.strip():
        try:
            edits = json.loads(edits_json)
        except Exception:
            edits = None
        if isinstance(edits, list):
            for ed in edits:
                if not isinstance(ed, dict):
                    continue
                ep_raw = ed.get("path", path)
                if isinstance(ep_raw, str) and ep_raw.strip():
                    paths.append(_resolve_scoped_path(ep_raw, proj_dir))
    elif action == "rewind":
        cp_dir, meta, err = _locate_cp_meta(target, proj_dir, allow_outside)
        if err is None and cp_dir is not None and meta is not None:
            paths.append(cp_dir)
            for item in meta.get("files") or []:
                if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                    paths.append(Path(item["path"]))
    return paths


def serialize_edits(fn):
    """Serialize conflicting path mutations via KeyedRLock; disjoint edits & preview_edits run concurrently."""
    sig = inspect.signature(fn)

    def _run_checked(action: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        try:
            return fn(action, *args, **kwargs)
        except RevisionError as exc:
            payload: dict[str, Any] = {
                "ok": False,
                "code": exc.code,
                "path": str(exc.path),
                "error": str(exc),
                "retryable": False,
            }
            if exc.details:
                payload.update(exc.details)
            return payload
        except RollbackError as exc:
            return {"ok": False, "code": "rollback_failed", "error": str(exc)}
        except (OSError, ValueError, KeyError, TypeError, shutil.Error) as exc:
            return {"ok": False, "code": "file_operation_failed", "error": str(exc)}

    @functools.wraps(fn)
    def guarded(action, *args, **kwargs):
        if action == "preview_edits":
            return _run_checked(action, args, kwargs)
        if action not in _MUTATING_ACTIONS:
            return fn(action, *args, **kwargs)
        lock_paths = _extract_mutation_paths(sig, action, args, kwargs)
        with _MUTATION_LOCK.acquire_paths(lock_paths):
            return _run_checked(action, args, kwargs)

    return guarded


def _digest(path: Path) -> str:
    """Missing, regular and directory targets have distinct fingerprints."""
    if path.is_symlink():
        raise ValueError(f"Refusing a changed symlink target: {path}")
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return ""
    if stat.S_ISREG(mode):
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    if not stat.S_ISDIR(mode):
        raise ValueError(f"Unsupported file type: {path}")
    digest = hashlib.sha256()
    for child in sorted(path.iterdir()):
        token = "link:" + os.readlink(child) if child.is_symlink() else _digest(child)
        digest.update(os.fsencode(child.name) + b"\0" + os.fsencode(token) + b"\0")
    return "directory:" + digest.hexdigest()


def _json_replace(path: Path, value: Any) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


_MULTI_AGENT_SNAPSHOT_WINDOW_SEC = 600.0


def _save_cp_index(entries: list[dict[str, Any]]) -> None:
    if is_multi_agent_active() and len(entries) > 45:
        cutoff_ms = int((time.time() - _MULTI_AGENT_SNAPSHOT_WINDOW_SEC) * 1000)
        recent = entries[-45:]
        older_recent = [e for e in entries[:-45] if int(e.get("epoch_ms") or 0) >= cutoff_ms]
        keep = (older_recent + recent)[-200:]
    else:
        keep = entries[-45:]
    _json_replace(_CP_INDEX_FILE, keep)


def _invalidate_path_etag(path: Path) -> None:
    from core.execution import invalidate_read_etag

    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    invalidate_read_etag(resolved)


def _forget_seen(path: Path) -> None:
    try:
        key = str(path.resolve())
    except OSError:
        key = str(path)
    with _CP_LOCK:
        _SEEN_VERSIONS.pop(_reader_key(key), None)
        for table in (_AGENT_FILE_HASHES, _AGENT_FILE_MTIMES, _NOTIFIED_EXT_MTIMES):
            table.pop(key, None)


def _copy_source(source: bytes | Path, dest: Path) -> None:
    if isinstance(source, bytes):
        dest.write_bytes(source)
    elif source.is_dir():
        shutil.copytree(source, dest, symlinks=True)
    else:
        shutil.copy2(source, dest)


class RollbackError(RuntimeError):
    """At least one original could not be put back. Preserve recovery files."""


def _move_path(src: Path, dst: Path) -> None:
    try:
        os.rename(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        _copy_source(src, dst)
        if src.is_dir() and not src.is_symlink():
            shutil.rmtree(src)
        else:
            src.unlink()


def _apply_changes(
    changes: dict[Path, bytes | Path | None],
    expected: dict[Path, str],
    moved_to: dict[Path, Path],
    publish: Callable[[], None],
    modes: dict[Path, int] | None = None,
) -> None:
    """Prepare every replacement first. Undo completed renames on a later I/O error."""
    staged: dict[Path, Path] = {}
    originals: dict[Path, Path] = {}
    done: list[Path] = []
    workdirs: list[Path] = []
    keep = False
    try:
        for path, source in changes.items():
            if source is None:
                dest = moved_to[path]
                dest.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(dest):
                    raise FileExistsError(dest)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            scratch = Path(tempfile.mkdtemp(prefix=".mcp-edit-", dir=path.parent))
            workdirs.append(scratch)
            temp = scratch / "next"
            _copy_source(source, temp)
            if expected[path]:
                if path.is_dir() or temp.is_dir():
                    raise ValueError(f"Cannot replace a directory: {path}")
                saved = scratch / "previous"
                os.link(path, saved)
                originals[path] = saved
                shutil.copystat(path, temp)
                os.utime(temp, None)
            if modes and path in modes:
                temp.chmod(modes[path])
            staged[path] = temp

        for path, source in changes.items():
            if _digest(path) != expected[path]:
                raise ValueError(f"File changed during operation: {path}")
            if source is None:
                _move_path(path, moved_to[path])
            else:
                os.replace(staged[path], path)
            done.append(path)
        publish()
    except BaseException as exc:
        failures = []
        for path in reversed(done):
            try:
                if path in moved_to:
                    _move_path(moved_to[path], path)
                elif path in originals:
                    os.replace(originals[path], path)
                else:
                    os.rename(path, staged[path])
            except OSError as restore_error:
                failures.append(str(restore_error))
        if failures:
            keep = True
            raise RollbackError(f"{exc}. Rollback failed: {failures}. Recovery paths: {workdirs}") from exc
        raise
    finally:
        if not keep:
            for folder in workdirs:
                shutil.rmtree(folder, ignore_errors=True)
    for path in changes:
        _invalidate_path_etag(path)
        if path in moved_to:
            _invalidate_path_etag(moved_to[path])
        if path.is_file():
            _record_agent_seen(path)
        else:
            _forget_seen(path)


def commit_edit(
    op: str,
    project: str,
    proj_dir: Path | None,
    before_map: dict[Path, bytes | Path | None],
    after_map: dict[Path, bytes | None],
    moved_to: dict[Path, Path] | None = None,
    expected_sha256: str | None = None,
    force_overwrite: bool = False,
) -> str:
    """A successful edit always has a verified, discoverable checkpoint."""
    with _MUTATION_LOCK.acquire_paths(before_map.keys()):
        return _commit_edit_locked(
            op,
            project,
            proj_dir,
            before_map,
            after_map,
            moved_to=moved_to,
            expected_sha256=expected_sha256,
            force_overwrite=force_overwrite,
        )


def _commit_edit_locked(
    op: str,
    project: str,
    proj_dir: Path | None,
    before_map: dict[Path, bytes | Path | None],
    after_map: dict[Path, bytes | None],
    moved_to: dict[Path, Path] | None = None,
    expected_sha256: str | None = None,
    force_overwrite: bool = False,
) -> str:
    cp_root = (proj_dir / ".scratch" if proj_dir else BG_LOG_DIR) / "checkpoints"
    if any(path.is_relative_to(cp_root.resolve()) or cp_root.resolve().is_relative_to(path) for path in before_map):
        raise ValueError("Cannot edit checkpoint storage or its parent")
    cp_root.mkdir(parents=True, exist_ok=True)
    now = time.time()
    cp_id = f"cp_{int(now * 1000)}_{secrets.token_hex(6)}"
    cp_dir = cp_root / cp_id
    cp_dir.mkdir(mode=0o700)
    files = []
    diffs = []
    expected = {}
    try:
        for idx, (path, source) in enumerate(before_map.items()):
            after = after_map[path]
            label = str(path.relative_to(proj_dir)) if proj_dir and path.is_relative_to(proj_dir) else path.name
            backup = ""
            before_sha = ""
            if source is not None:
                backup = f"{idx}.bak"
                before_sha = _digest(source) if isinstance(source, Path) else hashlib.sha256(source).hexdigest()
            if op in {"write", "trash"}:
                check_revision(path, before_sha, expected_sha256, guard=not force_overwrite)
            if source is not None:
                _copy_source(source, cp_dir / backup)
                if not before_sha or _digest(cp_dir / backup) != before_sha:
                    raise OSError(f"Could not verify backup for {path}")
            expected[path] = before_sha
            if isinstance(source, Path):
                diff, added, removed = "[Directory or large file moved to Trash]", 0, 0
            else:
                diff, added, removed = _compute_unified_diff(label, source, after)
            if diff:
                diffs.append(diff)
            files.append(
                {
                    "path": str(path),
                    "label": label,
                    "existed_before": source is not None,
                    "bak_file": backup,
                    "before_sha": before_sha,
                    "before_mode": stat.S_IMODE(path.stat().st_mode) if source is not None else None,
                    "after_sha": hashlib.sha256(after).hexdigest() if after is not None else "",
                    "added": added,
                    "removed": removed,
                }
            )

        meta = {
            "cp_id": cp_id,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "epoch_ms": int(now * 1000),
            "op": op,
            "project": project or "global",
            "proj_dir": str(proj_dir or ""),
            "cp_dir": str(cp_dir),
            "reverted": False,
            "added_lines": sum(f["added"] for f in files),
            "removed_lines": sum(f["removed"] for f in files),
            "files": files,
            "diff": "\n\n".join(diffs)[:24_000],
        }
        labels = [f["label"] for f in files]
        summary = {k: v for k, v in meta.items() if k != "diff"}
        summary["file_labels"] = labels
        _json_replace(cp_dir / "meta.json", meta)

        # Keep a damaged index intact. Re-read inside _CP_LOCK during publish so
        # concurrent disjoint commits never overwrite each other's index entries.
        with _CP_LOCK:
            _load_cp_index(strict=True)

        def publish():
            with _CP_LOCK:
                latest = _load_cp_index(strict=True)
                _save_cp_index([*latest, summary])

        _apply_changes(after_map, expected, moved_to or {}, publish)
    except RollbackError:
        raise
    except BaseException:
        shutil.rmtree(cp_dir, ignore_errors=True)
        raise

    # Only evict earlier snapshots after a complete successful commit.
    multi_active = is_multi_agent_active()
    try:
        with _CP_LOCK:
            stamped: list[tuple[float, Path]] = []
            for d in cp_root.glob("cp_*"):
                if d == cp_dir:
                    continue
                try:
                    if d.is_dir() and (d / "meta.json").is_file():
                        stamped.append((d.stat().st_mtime, d))
                except OSError:
                    continue
            stamped.sort(key=lambda item: item[0])
            cutoff = time.time() - _MULTI_AGENT_SNAPSHOT_WINDOW_SEC
            for mtime, old in stamped[:-34]:
                if multi_active and mtime >= cutoff:
                    continue
                shutil.rmtree(old, ignore_errors=True)
    except OSError:
        pass
    with _IN_FLIGHT_LOCK:
        ent = _IN_FLIGHT.get(_ACTIVE_CALL_ID.get())
        if ent is not None:
            ent["diff_plus"] += meta["added_lines"]
            ent["diff_minus"] += meta["removed_lines"]
            ent["target_badge"] = labels[0] if len(labels) == 1 else f"{labels[0]} +{len(labels) - 1}"
    return cp_id


def _locate_cp_meta(
    cp_id: str, proj_dir: Path | None, allow_outside: bool
) -> tuple[Path | None, dict[str, Any] | None, dict[str, Any] | None]:
    cid = (cp_id or "").strip()
    if not re.fullmatch(r"cp_\d+_[0-9a-f]+", cid):
        return None, None, {"ok": False, "error": "target='<cp_id>' is required"}
    cand_dirs: list[Path] = []
    if proj_dir is not None:
        cand_dirs.append(proj_dir / ".scratch" / "checkpoints" / cid)
    with _CP_LOCK:
        for item in reversed(_load_cp_index()):
            if item.get("cp_id") == cid and item.get("cp_dir"):
                cand_dirs.append(Path(item["cp_dir"]))
                break
    cand_dirs.append(BG_LOG_DIR / "checkpoints" / cid)
    for cd in cand_dirs:
        mp = cd / "meta.json"
        if mp.is_file():
            meta = json.loads(mp.read_text(encoding="utf-8"))
            if meta.get("cp_id") != cid or cd.name != cid or cd.is_symlink():
                return None, None, {"ok": False, "error": "Invalid checkpoint identity"}
            if not allow_outside:
                if not proj_dir or meta.get("proj_dir") != str(proj_dir) or not cd.resolve().is_relative_to(proj_dir):
                    return (
                        None,
                        None,
                        {
                            "ok": False,
                            "code": "project_scope_fence",
                            "error": f"Checkpoint '{cid}' belongs to another project scope.",
                        },
                    )
            return cd, meta, None
    return None, None, {"ok": False, "error": f"Checkpoint not found: {cid}"}


def backups_present(cp_dir: Path, meta: dict[str, Any], *, verify: bool = False) -> bool:
    """Check presence cheaply for dashboard polling. Hash file contents on demand."""
    try:
        if not meta.get("files"):
            return False
        for idx, entry in enumerate(meta["files"]):
            if not entry["existed_before"]:
                continue
            backup = cp_dir / f"{idx}.bak"
            if (
                entry.get("bak_file") != backup.name
                or not entry.get("before_sha")
                or backup.is_symlink()
                or not backup.exists()
            ):
                return False
            if verify and _digest(backup) != entry["before_sha"]:
                return False
        return True
    except (ValueError, KeyError, TypeError, OSError):
        return False


def _list_checkpoints(proj_dir: Path | None, allow_outside: bool, limit: int = 25) -> list[dict[str, Any]]:
    with _CP_LOCK:
        idx_list = _load_cp_index()
    out: list[dict[str, Any]] = []
    for item in reversed(idx_list):
        if not allow_outside and item.get("proj_dir") != (str(proj_dir) if proj_dir is not None else ""):
            continue
        mp = Path(item.get("cp_dir", "")) / "meta.json"
        if not mp.is_file():
            continue
        try:
            live_m = json.loads(mp.read_text(encoding="utf-8"))
            item["reverted"] = bool(live_m.get("reverted", False))
            item["restorable"] = backups_present(mp.parent, live_m)
        except Exception:
            pass
        out.append(
            {
                "cp_id": item.get("cp_id"),
                "ts": item.get("ts"),
                "op": item.get("op"),
                "project": item.get("project"),
                "reverted": bool(item.get("reverted", False)),
                "restorable": item.get("restorable", False),
                "added_lines": item.get("added_lines", 0),
                "removed_lines": item.get("removed_lines", 0),
                "files": item.get("file_labels") or [f.get("label") for f in item.get("files", [])],
            }
        )
        if len(out) >= limit:
            break
    return out


def _rewind_checkpoint(cp_id: str, proj_dir: Path | None, allow_outside: bool, force: bool = False) -> dict[str, Any]:
    cp_dir, meta, err = _locate_cp_meta(cp_id, proj_dir, allow_outside)
    if err is not None or cp_dir is None or meta is None:
        return err or {"ok": False, "error": "Checkpoint lookup failed"}

    lock_targets: list[Path] = [cp_dir]
    for item in meta.get("files") or []:
        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
            lock_targets.append(Path(item["path"]))

    with _MUTATION_LOCK.acquire_paths(lock_targets):
        # Reload metadata under path locks so concurrent rewind sees reverted=True immediately.
        cp_dir, meta, err = _locate_cp_meta(cp_id, proj_dir, allow_outside)
        if err is not None or cp_dir is None or meta is None:
            return err or {"ok": False, "error": "Checkpoint lookup failed"}
        return _rewind_checkpoint_locked(cp_id, cp_dir, meta, proj_dir, allow_outside, force)


def _rewind_checkpoint_locked(
    cp_id: str,
    cp_dir: Path,
    meta: dict[str, Any],
    proj_dir: Path | None,
    allow_outside: bool,
    force: bool = False,
) -> dict[str, Any]:

    if meta.get("reverted"):
        return {"ok": False, "code": "already_reverted", "error": "Checkpoint already restored"}
    if not meta.get("files"):
        return {"ok": False, "code": "invalid_checkpoint", "error": "No files in checkpoint"}
    if not backups_present(cp_dir, meta, verify=True):
        return {"ok": False, "code": "backup_unavailable", "error": f"Missing or damaged backup for {cp_id}"}
    conflicts = []
    changes = {}
    expected = {}
    modes = {}
    moved_to = {}
    restored = []
    for idx, item in enumerate(meta["files"]):
        fp = Path(item["path"])
        fence = _check_project_fence(fp, meta.get("project", ""), proj_dir, allow_outside)
        if fence:
            return fence
        if (
            not fp.is_absolute()
            or fp.resolve() != fp
            or fp in expected
            or fp == proj_dir
            or fp == Path.home()
            or fp == Path("/")
            or cp_dir.is_relative_to(fp)
        ):
            return {"ok": False, "code": "invalid_checkpoint", "error": f"Invalid target: {fp}"}
        current = _digest(fp)
        if current != item["after_sha"]:
            conflicts.append(item.get("label") or fp.name)
        expected[fp] = current
        if item["existed_before"]:
            backup = cp_dir / f"{idx}.bak"
            changes[fp] = backup
            if isinstance(item.get("before_mode"), int):
                modes[fp] = item["before_mode"]
            restored.append(str(fp))
        elif current:
            if not fp.is_file():
                return {"ok": False, "code": "rewind_conflict", "error": f"Expected a regular file: {fp}"}
            changes[fp] = None
            moved_to[fp] = cp_dir / "rewound_new" / str(idx) / fp.name
            restored.append(f"{fp} (stashed new file)")

    if conflicts and not force:
        return {
            "ok": False,
            "code": "rewind_conflict",
            "cp_id": cp_id,
            "conflicted_files": conflicts,
            "error": f"Files changed after the checkpoint: {conflicts}",
        }

    def publish():
        meta["reverted"] = True
        meta["reverted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _json_replace(cp_dir / "meta.json", meta)

    _apply_changes(changes, expected, moved_to, publish, modes)
    _audit("fs.rewind", f"[proj={meta.get('project')}] Rewound {cp_id} ({len(restored)} files)", cp_id=cp_id)
    if _CHANNEL_CTX.get().startswith("dashboard"):
        short_files = [Path(x.split(" (")[0]).name for x in restored[:5]]
        _push_project_event(
            str(meta.get("proj_dir") or "__global__"),
            "user_dashboard_rewind",
            f"用户在 Dashboard 手动回滚了快照 '{cp_id}'，已恢复文件: {', '.join(short_files)}",
            audit=True,
            cp_id=cp_id,
            restored=restored,
        )
    return {"ok": True, "cp_id": cp_id, "project": meta.get("project"), "restored": restored}
