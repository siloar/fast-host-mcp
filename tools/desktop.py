"""Native GUI, CUA, Vision OCR and host diagnostics."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from core.execution import _exec, _exec_adaptive, cap_payload_text
from core.jobs import _BG_REG_LOCK, _bg_is_running, _send_macos_banner
from core.permissions import _check_project_fence, _require_project_or_outside
from core.runtime import (
    _BG,
    BG_LOG_DIR,
    CLOUD_FG_DEADLINE_SEC,
    CUA_BIN,
    CUA_SOCK,
    CUA_WIN_PIPE_NAME,
    OCR_BIN,
    WORKSPACES_ROOT,
)
from core.telemetry import (
    _build_dashboard_state,
    _read_telemetry_summary,
    instrument,
)
from tools.job_output import decode_output
from tools.media import _with_image_result, read_image_crop as _media_read_image_crop


def _make_unique_screenshot_path(prefix: str = "fast-host-shot-", suffix: str = ".png") -> Path:
    """Allocate a collision-free PID+UUID screenshot file path via tempfile.mkstemp."""
    tmp_dir = tempfile.gettempdir() if os.name == "nt" else "/tmp"
    os.makedirs(tmp_dir, exist_ok=True)
    tag = f"{prefix}{os.getpid()}-{uuid.uuid4().hex[:12]}-"
    fd, tmp_name = tempfile.mkstemp(prefix=tag, suffix=suffix, dir=tmp_dir)
    os.close(fd)
    return Path(tmp_name).resolve()


def _unlink_quietly(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass


def _query_main_display_bounds() -> dict[str, float] | None:
    """Query the real main display bounds (origin x, y, width, height) from the host OS when available."""
    if os.name == "nt":
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            # SM_CXSCREEN=0, SM_CYSCREEN=1 (main display origin is (0, 0) on Windows)
            w = float(user32.GetSystemMetrics(0))
            h = float(user32.GetSystemMetrics(1))
            if w > 0 and h > 0:
                return {"x": 0.0, "y": 0.0, "width": w, "height": h}
        except Exception:
            return None
        return None
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

        class _CGPoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

        class _CGSize(ctypes.Structure):
            _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

        class _CGRect(ctypes.Structure):
            _fields_ = [("origin", _CGPoint), ("size", _CGSize)]

        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        cg.CGDisplayBounds.restype = _CGRect
        rect = cg.CGDisplayBounds(cg.CGMainDisplayID())
        w = float(rect.size.width)
        h = float(rect.size.height)
        if w > 0 and h > 0:
            return {
                "x": float(rect.origin.x),
                "y": float(rect.origin.y),
                "width": w,
                "height": h,
            }
    except Exception:
        return None
    return None


def _resolve_screen_bounds(meta: dict[str, Any]) -> dict[str, float]:
    """Build screen bounds using real display origin from metadata or host OS before defaulting to (0.0, 0.0)."""
    for nested_key in ("screen_bounds", "display_bounds", "bounds"):
        nested = meta.get(nested_key)
        if isinstance(nested, dict) and "width" in nested and "height" in nested:
            try:
                return {
                    "x": float(nested.get("x", 0.0)),
                    "y": float(nested.get("y", 0.0)),
                    "width": float(nested["width"]),
                    "height": float(nested["height"]),
                }
            except (TypeError, ValueError):
                pass

    raw_w = meta.get("screen_width", meta.get("width"))
    raw_h = meta.get("screen_height", meta.get("height"))
    raw_x = next((meta[k] for k in ("screen_x", "origin_x", "x") if k in meta and meta[k] is not None), None)
    raw_y = next((meta[k] for k in ("screen_y", "origin_y", "y") if k in meta and meta[k] is not None), None)

    os_bounds = _query_main_display_bounds() if (raw_x is None or raw_y is None or raw_w is None or raw_h is None) else None
    ox = float(raw_x) if raw_x is not None else float((os_bounds or {}).get("x", 0.0))
    oy = float(raw_y) if raw_y is not None else float((os_bounds or {}).get("y", 0.0))
    ow = float(raw_w) if raw_w is not None else float((os_bounds or {}).get("width", 0.0))
    oh = float(raw_h) if raw_h is not None else float((os_bounds or {}).get("height", 0.0))
    return {"x": ox, "y": oy, "width": ow, "height": oh}


def _list_ocr_windows() -> dict[str, Any]:
    r = _exec([OCR_BIN, "--list-windows"], timeout_sec=5, structured_stdout=True)
    if not r.get("ok"):
        return r
    try:
        data = json.loads(r["stdout"])
        if isinstance(data, dict) and data.get("ok") and isinstance(data.get("windows"), list):
            return data
    except ValueError:
        pass
    return {"ok": False, "code": "invalid_window_list", "error": "Invalid OCR window list"}


def _run_vision_ocr(
    img_path: Path,
    query_regex: str = "",
    win_bounds: dict[str, float] | None = None,
    max_blocks: int = 120,
) -> dict[str, Any]:
    if not Path(OCR_BIN).is_file():
        return {"ok": False, "code": "ocr_unavailable", "error": f"fast-vision-ocr not found at {OCR_BIN}"}
    r = _exec([OCR_BIN, str(img_path)], timeout_sec=17, structured_stdout=True)
    if not r.get("ok") and not r.get("stdout"):
        out_err = dict(r)
        out_err.setdefault("code", "ocr_failed")
        return out_err
    raw = (r.get("stdout") or "").strip()
    if not raw:
        return {
            "ok": False,
            "code": "ocr_failed",
            "error": (r.get("stderr") or "fast-vision-ocr produced no output").strip(),
        }
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or "ok" not in data:
            raise ValueError("Missing OCR status")
        if not data.get("ok"):
            data.setdefault("code", "ocr_failed")
            return data
        if not isinstance(data.get("blocks"), list) or not r.get("ok"):
            raise ValueError("Missing OCR blocks or unsuccessful exit")
    except ValueError as exc:
        return {"ok": False, "code": "invalid_ocr_output", "error": str(exc)}

    img_w = float(data.get("image_width") or 0)
    img_h = float(data.get("image_height") or 0)
    blocks: list[dict[str, Any]] = data.get("blocks") or []

    if win_bounds and img_w > 0 and img_h > 0:
        wx = float(win_bounds["x"])
        wy = float(win_bounds["y"])
        ww = float(win_bounds["width"])
        wh = float(win_bounds["height"])
        for blk in blocks:
            cx, cy = blk["center_px"]
            wpt_x = round(cx * ww / img_w, 1)
            wpt_y = round(cy * wh / img_h, 1)
            blk["window_pt"] = [wpt_x, wpt_y]
            blk["screen_pt"] = [round(wx + wpt_x, 1), round(wy + wpt_y, 1)]

    data["total_blocks"] = len(blocks)
    q_clean = "" if query_regex in ("", "*") else query_regex
    if q_clean:
        try:
            rx = re.compile(q_clean, re.IGNORECASE)
            matched = [b for b in blocks if rx.search(b.get("text", ""))]
        except re.error:
            ql = q_clean.lower()
            matched = [b for b in blocks if ql in b.get("text", "").lower()]
    else:
        matched = blocks

    data["matched_count"] = len(matched)
    data["truncated"] = len(matched) > max_blocks
    data["blocks"] = matched[:max_blocks]
    raw_blocks = json.dumps(data["blocks"], ensure_ascii=False, separators=(",", ":"))
    if len(raw_blocks) > 16_000:
        _, spill = cap_payload_text(raw_blocks, label="ocr_blocks", proj_dir=None, limit=16_000)
        kept: list[dict[str, Any]] = []
        used = 2
        for blk in data["blocks"]:
            piece = len(json.dumps(blk, ensure_ascii=False, separators=(",", ":"))) + 1
            if used + piece > 14_500 and kept:
                break
            kept.append(blk)
            used += piece
        data["blocks"] = kept
        data["truncated"] = True
        if spill:
            data["output_spill"] = spill
    data["count"] = len(data["blocks"])
    return data


def _cua_daemon_alive() -> bool:
    if os.name == "nt":
        try:
            return CUA_WIN_PIPE_NAME in os.listdir(r"\\.\pipe")
        except OSError:
            return False
    return CUA_SOCK.exists()


def _ensure_cua_daemon() -> None:
    if _cua_daemon_alive():
        return
    if os.name == "nt":
        _exec([CUA_BIN, "autostart", "kick"], timeout_sec=6, tag="cua_kick")
        for _ in range(20):
            if _cua_daemon_alive():
                return
            time.sleep(0.1)
    proc: subprocess.Popen[Any] | None = None
    with _BG_REG_LOCK:
        if _cua_daemon_alive():
            return
        if "cua_driver_daemon" not in _BG or not _bg_is_running(_BG["cua_driver_daemon"]):
            log_path = BG_LOG_DIR / "cua_driver_daemon.log"
            popen_kw: dict[str, Any] = {}
            if os.name == "nt":
                popen_kw["creationflags"] = (
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                )
            else:
                popen_kw["start_new_session"] = True
            with open(log_path, "wb") as lf:
                proc = subprocess.Popen(
                    [CUA_BIN, "serve"],
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    **popen_kw,
                )
            _BG["cua_driver_daemon"] = {
                "proc": proc,
                "display_name": "cua_driver_daemon",
                "log": str(log_path),
                "cmd": f"{CUA_BIN} serve",
                "file": None,
                "internal": True,
                "started_at": time.time(),
            }
    if proc is not None:
        for _ in range(20):
            if _cua_daemon_alive():
                break
            if proc.poll() is not None:
                break
            time.sleep(0.1)


@instrument
def cua(
    action: Annotated[
        Literal["call", "list", "describe", "status"], Field(description="CUA action.")
    ] = "call",
    tool: Annotated[str, Field(description="CUA driver tool name for call/describe.")] = "list_windows",
    params_json: Annotated[str, Field(description="JSON object arguments for call.")] = "{}",
    timeout_sec: int = 30,
) -> dict[str, Any]:
    """Native desktop automation via cua-driver (AX tree, background window clicks/hotkeys, virtual display)."""
    if not Path(CUA_BIN).is_file():
        return {"ok": False, "code": "cua_unavailable", "error": f"cua-driver not found at {CUA_BIN}"}
    if action == "status":
        if os.name == "nt":
            _ensure_cua_daemon()
            r_st = _exec([CUA_BIN, "status"], timeout_sec=8, tag="cua_status")
            r_cp = _exec(
                [CUA_BIN, "call", "check_permissions", "{}"],
                timeout_sec=8,
                tag="cua_perm",
                structured_stdout=True,
            )
            perm_data: Any = None
            if r_cp.get("ok") and (r_cp.get("stdout") or "").strip():
                try:
                    perm_data = json.loads(r_cp["stdout"])
                except ValueError:
                    perm_data = r_cp["stdout"].strip()
            alive = _cua_daemon_alive()
            status_res: dict[str, Any] = {
                "ok": alive,
                "ms": round(float(r_st.get("ms", 0)) + float(r_cp.get("ms", 0)), 1),
                "status": {
                    "platform": "windows",
                    "daemon_running": alive,
                    "socket": rf"\\.\pipe\{CUA_WIN_PIPE_NAME}",
                    "daemon_info": (r_st.get("stdout") or "").strip(),
                    "permissions": perm_data,
                },
            }
            if not alive:
                status_res["code"] = "cua_daemon_not_running"
            return status_res
        r = _exec(
            [CUA_BIN, "permissions", "status", "--json"], timeout_sec=10, tag="cua_status", structured_stdout=True
        )
        if r.get("ok"):
            try:
                return {"ok": True, "ms": r["ms"], "status": json.loads(r["stdout"])}
            except ValueError as exc:
                return {"ok": False, "code": "invalid_cua_output", "error": str(exc)}
        return r
    if action == "list":
        return _exec([CUA_BIN, "list-tools"], timeout_sec=10, tag="cua_list")
    if action == "describe":
        return _exec([CUA_BIN, "describe", tool], timeout_sec=10, tag="cua_desc")
    if action == "call":
        if "gemini" in (params_json or "").lower():
            return {
                "ok": False,
                "code": "protected_window",
                "error": "Controlling host chat client window via cua is forbidden.",
            }
        _ensure_cua_daemon()
        r = _exec_adaptive(
            [CUA_BIN, "call", tool, params_json or "{}"],
            timeout_sec=timeout_sec,
            fg_deadline_sec=CLOUD_FG_DEADLINE_SEC,
            label=f"cua:{tool}",
            structured_stdout=True,
            result_kind="cua",
        )
        if r.get("promoted_to_bg"):
            return r
        if not r.get("ok"):
            err_r = dict(r)
            err_r.setdefault("code", "cua_failed")
            return err_r
        return decode_output(r["stdout"], "cua", None, r["ms"], label=f"cua:{tool}")
    return {"ok": False, "code": "unknown_action", "error": f"Unknown cua action: {action}"}


def _win_ps_exec(
    script: str, timeout_sec: int = 10, tag: str = "ps", *, structured_stdout: bool = False
) -> dict[str, Any]:
    wrapped = "$ProgressPreference='SilentlyContinue'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; " + script
    b64 = base64.b64encode(wrapped.encode("utf-16le")).decode("ascii")
    return _exec(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            b64,
        ],
        timeout_sec=timeout_sec,
        tag=tag,
        structured_stdout=structured_stdout,
    )


def _win_resolve_app_target(name: str) -> str | None:
    """Resolve a Windows app name (e.g. '微信', 'Weixin', 'notepad') via PATH, App Paths registry, or Start Menu shortcuts."""
    import shutil

    q = name.strip().strip('"').strip("'")
    if not q:
        return None
    ql = q.lower()
    alias_groups = [
        {"微信", "wechat", "weixin"},
        {"钉钉", "dingtalk"},
        {"飞书", "feishu", "lark"},
        {"网易云", "网易云音乐", "cloudmusic"},
        {"qq", "腾讯qq"},
        {"记事本", "notepad"},
        {"计算器", "calc", "calculator"},
        {"画图", "mspaint"},
        {"资源管理器", "explorer"},
        {"任务管理器", "taskmgr"},
    ]
    aliases: list[str] = [ql]
    for grp in alias_groups:
        if ql in grp:
            for item in grp:
                if item not in aliases:
                    aliases.append(item)
            break

    for al in aliases:
        for cand in (al, f"{al}.exe"):
            found = shutil.which(cand)
            if found:
                return found

    try:
        import winreg  # type: ignore[import-not-found]

        sub_base = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
        for root_key in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for al in aliases:
                exe_name = al if al.endswith(".exe") else f"{al}.exe"
                try:
                    with winreg.OpenKey(root_key, f"{sub_base}\\{exe_name}") as k:
                        val, _ = winreg.QueryValueEx(k, None)
                        if isinstance(val, str) and val.strip() and Path(val.strip().strip('"')).exists():
                            return val.strip().strip('"')
                except OSError:
                    pass
    except Exception:
        pass

    shortcut_roots = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft/Windows/Start Menu/Programs",
        Path(os.environ.get("APPDATA", str(Path.home() / "AppData/Roaming"))) / "Microsoft/Windows/Start Menu/Programs",
        Path.home() / "Desktop",
        Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop",
    ]
    exact_hit: str | None = None
    sub_hit: str | None = None
    for sroot in shortcut_roots:
        if not sroot.is_dir():
            continue
        try:
            for lnk in sroot.rglob("*.lnk"):
                stem = lnk.stem.lower()
                if any(stem == al for al in aliases):
                    exact_hit = str(lnk)
                    break
                if sub_hit is None and any(al in stem for al in aliases):
                    sub_hit = str(lnk)
            if exact_hit:
                break
        except OSError:
            continue
    return exact_hit or sub_hit


@instrument
def gui(
    action: Annotated[
        Literal[
            "apps",
            "ocr_window",
            "ocr_screen",
            "applescript",
            "open",
            "capture_screen",
            "read_image_crop",
            "clipboard_get",
            "clipboard_set",
            "notify",
            "finder_selection",
            "notes_list",
            "notes_create",
            "reminders_list",
            "reminders_create",
            "calendar_today",
        ],
        Field(description="Native desktop GUI/OCR action."),
    ],
    value: Annotated[str, Field(description="Window name/id, file/app path, AppleScript, text, or output path.")] = "",
    extra: Annotated[str, Field(description="Optional OCR regex, app name, notification title, or note body.")] = "",
) -> Any:
    """Native desktop GUI controls and Vision OCR (use ego for all web/browser tasks)."""
    if action in ("ocr_window", "applescript", "open") and (
        "gemini" in value.lower() or extra.strip().lower().startswith("gemini")
    ):
        return {
            "ok": False,
            "code": "protected_window",
            "error": "Controlling host chat client window via gui is forbidden.",
        }

    def _safe_gui_out_path(raw_v: str, default_prefix: str) -> tuple[Path, dict[str, Any] | None, bool]:
        if not (raw_v or "").strip():
            return _make_unique_screenshot_path(prefix=default_prefix), None, True
        cand = raw_v.strip()
        if os.name == "nt" and cand.startswith("/tmp/"):
            cand = str(Path(tempfile.gettempdir()) / cand[5:])
        out_p = Path(cand).expanduser().resolve()
        allowed_roots = tuple(
            {Path(tempfile.gettempdir()).resolve(), WORKSPACES_ROOT.resolve()}
            | ({Path("/tmp").resolve(), Path("/private/tmp").resolve()} if os.name != "nt" else set())
        )
        if not any(out_p == ar or ar in out_p.parents for ar in allowed_roots):
            return out_p, {
                "ok": False,
                "code": "gui_output_fence",
                "error": f"GUI screenshot output path must be inside ~/Workspaces or /tmp (got {out_p}).",
            }, False
        return out_p, None, False

    if action == "read_image_crop":
        if not value.strip():
            return {"ok": False, "code": "path_required", "error": "value must be an image file path."}
        crop_opts: dict[str, Any] = {}
        box_arg: Any = extra
        extra_s = (extra or "").strip()
        if extra_s.startswith("{"):
            try:
                parsed_extra = json.loads(extra_s)
            except ValueError as exc:
                return {"ok": False, "code": "invalid_arguments", "error": f"Invalid JSON in extra: {exc}"}
            if not isinstance(parsed_extra, dict):
                return {"ok": False, "code": "invalid_arguments", "error": "extra JSON object must be a mapping."}
            crop_opts = parsed_extra
            if "box" in parsed_extra:
                box_arg = parsed_extra["box"]
            elif all(k in parsed_extra for k in ("x", "y")) and ("w" in parsed_extra or "width" in parsed_extra):
                box_arg = parsed_extra
            else:
                return {"ok": False, "code": "invalid_arguments", "error": "extra JSON object requires 'box'."}

        raw_max_dim = crop_opts.get("max_dim", 1280)
        raw_max_bytes = crop_opts.get("max_bytes", 250_000)
        if isinstance(raw_max_dim, bool):
            return {"ok": False, "code": "invalid_arguments", "error": "max_dim must be a positive integer."}
        if isinstance(raw_max_bytes, bool):
            return {"ok": False, "code": "invalid_arguments", "error": "max_bytes must be a positive integer."}
        try:
            eff_max_dim = int(raw_max_dim)
            eff_max_bytes = int(raw_max_bytes)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "code": "invalid_arguments",
                "error": "max_dim and max_bytes must be positive integers.",
            }
        if eff_max_dim <= 0 or eff_max_bytes <= 0:
            return {
                "ok": False,
                "code": "invalid_arguments",
                "error": "max_dim and max_bytes must be > 0.",
            }

        cand_path = value.strip()
        if os.name == "nt" and cand_path.startswith("/tmp/"):
            cand_path = str(Path(tempfile.gettempdir()) / cand_path[5:])
        target_p = Path(cand_path).expanduser().resolve()
        ws_root = WORKSPACES_ROOT.resolve()
        in_ws = target_p == ws_root or ws_root in target_p.parents
        temp_roots = tuple(
            {Path(tempfile.gettempdir()).resolve()}
            | ({Path("/tmp").resolve(), Path("/private/tmp").resolve()} if os.name != "nt" else set())
        )
        in_temp = (not in_ws) and any(target_p == tr or tr in target_p.parents for tr in temp_roots)
        req_proj = str(crop_opts.get("project") or "").strip()
        if not in_temp or req_proj:
            proj_dir, scope_err = _require_project_or_outside(req_proj, False, auto_create=False)
            if scope_err is not None and proj_dir is None:
                if not in_temp and not in_ws:
                    return {
                        "ok": False,
                        "code": "project_scope_fence",
                        "attempted_path": str(target_p),
                        "error": f"gui(read_image_crop) path must be inside active project, ~/Workspaces, or /tmp (got {target_p}).",
                    }
            elif proj_dir is not None:
                fence_err = _check_project_fence(target_p, req_proj or proj_dir.name, proj_dir, False)
                if fence_err is not None:
                    return fence_err

        return _media_read_image_crop(
            target_p,
            box_arg,
            max_dim=eff_max_dim,
            max_bytes=eff_max_bytes,
            force=bool(crop_opts.get("force", False)),
        )

    if os.name == "nt":
        if action == "ocr_screen":
            out, g_err, auto_tmp = _safe_gui_out_path(value, "fast-ocr-screen-")
            if g_err is not None:
                return g_err
            out.parent.mkdir(parents=True, exist_ok=True)
            try:
                r = _exec([OCR_BIN, "--capture-screen", str(out)], timeout_sec=10, structured_stdout=True)
                if not r.get("ok") or not out.is_file() or out.stat().st_size == 0:
                    if not r.get("ok"):
                        err_r = dict(r)
                        err_r.setdefault("code", "capture_failed")
                        return err_r
                    return {"ok": False, "code": "capture_failed", "error": "Screen capture produced no image file"}
                try:
                    cap_meta = json.loads(r["stdout"])
                    if not isinstance(cap_meta, dict) or "width" not in cap_meta or "height" not in cap_meta:
                        raise ValueError("Missing screen dimensions")
                    bounds = _resolve_screen_bounds(cap_meta)
                except (ValueError, KeyError, TypeError):
                    meta = _list_ocr_windows()
                    if not meta.get("ok"):
                        err_m = dict(meta)
                        err_m.setdefault("code", "ocr_failed")
                        return err_m
                    bounds = _resolve_screen_bounds(meta)
                res = _run_vision_ocr(out, query_regex=extra, win_bounds=bounds)
                if not auto_tmp:
                    res["screenshot_path"] = str(out)
                return res
            finally:
                if auto_tmp:
                    _unlink_quietly(out)
        if action == "ocr_window":
            q = value.strip()
            if not q:
                return {
                    "ok": False,
                    "code": "invalid_arguments",
                    "error": "value must be a window_id or app/window name substring",
                }
            meta = _list_ocr_windows()
            if not meta.get("ok"):
                err_m = dict(meta)
                err_m.setdefault("code", "ocr_failed")
                return err_m
            wins = meta.get("windows") or []
            if q.isdigit():
                wid_num = int(q)
                cands = [w for w in wins if int(w["window_id"]) == wid_num]
            else:
                ql = q.lower()
                aliases = {ql}
                if ql in ("微信", "wechat"):
                    aliases.update({"weixin", "wechat", "微信"})
                cands = [
                    w
                    for w in wins
                    if int(w.get("layer", 0)) == 0
                    and any(
                        al in (w.get("owner_name") or "").lower() or al in (w.get("window_name") or "").lower()
                        for al in aliases
                    )
                    and float(w["bounds"]["width"]) > 40
                    and float(w["bounds"]["height"]) > 40
                ]
            if not cands:
                return {"ok": False, "code": "window_not_found", "error": f"No visible window matched '{q}'"}
            win = max(cands, key=lambda w: float(w["bounds"]["width"]) * float(w["bounds"]["height"]))
            wid = int(win["window_id"])
            out = _make_unique_screenshot_path(prefix=f"fast-ocr-win-{wid}-")
            try:
                r = _exec([OCR_BIN, "--capture-window", str(wid), str(out)], timeout_sec=10, structured_stdout=True)
                if not r.get("ok") or not out.is_file() or out.stat().st_size == 0:
                    if not r.get("ok"):
                        err_r = dict(r)
                        err_r.setdefault("code", "capture_failed")
                        return err_r
                    return {"ok": False, "code": "capture_failed", "error": "Window capture produced no image file"}
                res = _run_vision_ocr(out, query_regex=extra, win_bounds=win["bounds"])
                res["window"] = win
                return res
            finally:
                _unlink_quietly(out)
        if action == "apps":
            r = _win_ps_exec(
                "Get-Process | Where-Object { $_.MainWindowTitle } | Select-Object -ExpandProperty ProcessName -Unique",
                timeout_sec=8,
                tag="win_apps",
            )
            if r.get("ok"):
                apps = [ln.strip() for ln in r["stdout"].splitlines() if ln.strip()]
                return {"ok": True, "ms": r["ms"], "count": len(apps), "apps": apps}
            return r
        if action == "capture_screen":
            out, g_err, auto_tmp = _safe_gui_out_path(value, "fast-host-screen-")
            if g_err is not None:
                return g_err
            out.parent.mkdir(parents=True, exist_ok=True)
            t0 = time.perf_counter()
            try:
                from PIL import ImageGrab

                img = ImageGrab.grab(all_screens=True)
                img.save(out, format="PNG")
                ms = round((time.perf_counter() - t0) * 1000, 1)
                return _with_image_result(
                    {"ok": True, "ms": ms, "path": str(out), "bytes": out.stat().st_size}, out, check_etag=False
                )
            except Exception as e:
                if auto_tmp:
                    _unlink_quietly(out)
                return {"ok": False, "code": "capture_failed", "error": f"Windows screen capture failed: {e}"}
        if action == "clipboard_get":
            return _win_ps_exec("Get-Clipboard -Raw", timeout_sec=5, tag="clip_get")
        if action == "clipboard_set":
            b64_val = base64.b64encode(value.encode("utf-8")).decode("ascii")
            return _win_ps_exec(
                f"$s=[System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64_val}')); Set-Clipboard -Value $s",
                timeout_sec=5,
                tag="clip_set",
            )
        if action == "open":
            v_raw = value.strip()
            if v_raw.lower().startswith(("http://", "https://")) or "chrome" in v_raw.lower():
                return {
                    "ok": False,
                    "code": "policy_blocked",
                    "error": "Opening URLs or Chrome via gui(open) is disabled.",
                }
            try:
                os.startfile(v_raw)  # type: ignore[attr-defined]
                return {"ok": True, "opened": v_raw}
            except Exception as first_err:
                if not any(sep in v_raw for sep in ("\\", "/", ":")):
                    resolved = _win_resolve_app_target(v_raw)
                    if resolved:
                        try:
                            os.startfile(resolved)  # type: ignore[attr-defined]
                            return {"ok": True, "opened": resolved, "query": v_raw}
                        except Exception as e2:
                            return {"ok": False, "code": "open_failed", "error": str(e2), "resolved": resolved}
                return {"ok": False, "code": "open_failed", "error": str(first_err)}
        if action == "finder_selection":
            r = _win_ps_exec(
                "$sh = New-Object -ComObject Shell.Application; foreach ($w in $sh.Windows()) { try { foreach ($it in $w.Document.SelectedItems()) { Write-Output $it.Path } } catch {} }",
                timeout_sec=6,
                tag="explorer_sel",
            )
            if r.get("ok"):
                files = [ln.strip() for ln in r["stdout"].splitlines() if ln.strip()]
                return {"ok": True, "ms": r["ms"], "count": len(files), "files": files}
            return r
        if action == "notify":
            return {"ok": True, "title": extra or "Fast Host MCP", "message": value, "platform": "windows"}
        return {
            "ok": False,
            "code": "unsupported_action",
            "error": f"Action '{action}' is unsupported on Windows (supported: apps | ocr_window | ocr_screen | capture_screen | clipboard_get | clipboard_set | open | finder_selection | notify).",
        }

    if action == "ocr_screen":
        out, g_err, auto_tmp = _safe_gui_out_path(value, "fast-ocr-screen-")
        if g_err is not None:
            return g_err
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            r = _exec(["screencapture", "-m", "-x", str(out)], timeout_sec=10)
            if not r.get("ok") or not out.is_file() or out.stat().st_size == 0:
                if not r.get("ok"):
                    err_r = dict(r)
                    err_r.setdefault("code", "capture_failed")
                    return err_r
                return {"ok": False, "code": "capture_failed", "error": "Screen capture produced no image file"}
            meta = _list_ocr_windows()
            if not meta.get("ok"):
                err_m = dict(meta)
                err_m.setdefault("code", "ocr_failed")
                return err_m
            bounds = _resolve_screen_bounds(meta)
            res = _run_vision_ocr(out, query_regex=extra, win_bounds=bounds)
            if not auto_tmp:
                res["screenshot_path"] = str(out)
            return res
        finally:
            if auto_tmp:
                _unlink_quietly(out)

    if action == "ocr_window":
        q = value.strip()
        if not q:
            return {
                "ok": False,
                "code": "invalid_arguments",
                "error": "value must be a window_id or app/window name substring (e.g. '微信')",
            }
        meta = _list_ocr_windows()
        if not meta.get("ok"):
            err_m = dict(meta)
            err_m.setdefault("code", "ocr_failed")
            return err_m
        wins = meta.get("windows") or []
        if q.isdigit():
            wid_num = int(q)
            cands = [w for w in wins if int(w["window_id"]) == wid_num]
        else:
            ql = q.lower()
            cands = [
                w
                for w in wins
                if int(w.get("layer", 0)) == 0
                and (ql in (w.get("owner_name") or "").lower() or ql in (w.get("window_name") or "").lower())
                and float(w["bounds"]["width"]) > 40
                and float(w["bounds"]["height"]) > 40
            ]
        if not cands:
            return {"ok": False, "code": "window_not_found", "error": f"No visible window matched '{q}'"}
        win = max(cands, key=lambda w: float(w["bounds"]["width"]) * float(w["bounds"]["height"]))
        wid = int(win["window_id"])
        out = _make_unique_screenshot_path(prefix=f"fast-ocr-win-{wid}-")
        try:
            r = _exec(["screencapture", "-l", str(wid), "-o", "-x", str(out)], timeout_sec=10)
            if not r.get("ok") or not out.is_file() or out.stat().st_size == 0:
                if not r.get("ok"):
                    err_r = dict(r)
                    err_r.setdefault("code", "capture_failed")
                    return err_r
                return {"ok": False, "code": "capture_failed", "error": "Window capture produced no image file"}
            res = _run_vision_ocr(out, query_regex=extra, win_bounds=win["bounds"])
            res["window"] = win
            return res
        finally:
            _unlink_quietly(out)

    if action == "apps":
        r = _exec(
            [
                "osascript",
                "-e",
                'tell application "System Events" to get name of every process whose background only is false',
            ],
            timeout_sec=10,
        )
        if r.get("ok"):
            apps = [a.strip() for a in r["stdout"].split(",") if a.strip()]
            return {"ok": True, "ms": r["ms"], "count": len(apps), "apps": apps}
        return r
    if action == "applescript":
        vl = value.lower()
        if "google chrome" in vl:
            return {
                "ok": False,
                "code": "policy_blocked",
                "error": "Google Chrome automation is disabled. Use ego(...) for all browser tasks.",
            }
        if "do shell script" in vl or "nstask" in vl:
            return {
                "ok": False,
                "code": "applescript_shell_escape_blocked",
                "error": "Running shell commands via AppleScript 'do shell script' is blocked so project Seatbelt & Action Guards are not bypassed. Use sh(...) instead.",
            }
        return _exec(["osascript", "-e", value], timeout_sec=17, tag="applescript")
    if action == "open":
        v_raw, e_raw = value.strip(), extra.strip()
        v_low, e_low = v_raw.lower(), e_raw.lower()
        if v_low.startswith(("http://", "https://")) or "google chrome" in v_low or "google chrome" in e_low:
            return {
                "ok": False,
                "code": "policy_blocked",
                "error": "Opening URLs or Google Chrome via gui(open) is disabled. Use ego(action='open_read' | 'nodejs', ...) instead.",
            }
        if e_raw:
            cmd = ["open", "-a", e_raw, v_raw] if v_raw else ["open", "-a", e_raw]
        else:
            cand_file = Path(v_raw).expanduser()
            if not cand_file.exists() and v_raw and ("/" not in v_raw or v_low.endswith(".app")):
                cmd = ["open", "-a", v_raw]
            else:
                cmd = ["open", v_raw]
        return _exec(cmd, timeout_sec=10)
    if action == "capture_screen":
        out, g_err, auto_tmp = _safe_gui_out_path(value, "fast-host-screen-")
        if g_err is not None:
            return g_err
        out.parent.mkdir(parents=True, exist_ok=True)
        r = _exec(["screencapture", "-x", str(out)], timeout_sec=10)
        if r.get("ok") and out.is_file() and out.stat().st_size > 0:
            return _with_image_result(
                {"ok": True, "ms": r["ms"], "path": str(out), "bytes": out.stat().st_size}, out, check_etag=False
            )
        if auto_tmp:
            _unlink_quietly(out)
        if not r.get("ok"):
            err_r = dict(r)
            err_r.setdefault("code", "capture_failed")
            return err_r
        return {"ok": False, "code": "capture_failed", "error": "Screen capture produced no image file"}
    if action == "clipboard_get":
        return _exec(["pbpaste"], timeout_sec=5)
    if action == "clipboard_set":
        return _exec(["pbcopy"], timeout_sec=5, input_text=value)
    if action == "notify":
        title = extra or "Fast Host MCP"
        return _exec(
            ["osascript", "-e", f"display notification {json.dumps(value)} with title {json.dumps(title)}"],
            timeout_sec=5,
        )
    if action == "finder_selection":
        sc = 'tell application "Finder" to set s to selection\nset out to ""\nrepeat with i in s\nset out to out & POSIX path of (i as alias) & linefeed\nend repeat\nreturn out'
        r = _exec(["osascript", "-e", sc], timeout_sec=8)
        if r.get("ok"):
            files = [ln for ln in r["stdout"].splitlines() if ln.strip()]
            return {"ok": True, "ms": r["ms"], "count": len(files), "files": files}
        return r
    if action == "notes_list":
        sc = 'tell application "Notes"\nset out to ""\nset c to 0\nrepeat with n in notes\nset c to c + 1\nif c > 30 then exit repeat\nset out to out & (name of n) & linefeed\nend repeat\nreturn out\nend tell'
        r = _exec(["osascript", "-e", sc], timeout_sec=10)
        if r.get("ok"):
            notes = [ln for ln in r["stdout"].splitlines() if ln.strip()]
            return {"ok": True, "ms": r["ms"], "count": len(notes), "notes": notes}
        return r
    if action == "notes_create":
        body_html = f"<h1>{value}</h1><p>{extra}</p>" if extra else f"<p>{value}</p>"
        sc = f'tell application "Notes" to make new note at folder "Notes" with properties {{body:{json.dumps(body_html)}}}'
        return _exec(["osascript", "-e", sc], timeout_sec=10)
    if action == "reminders_list":
        sc = 'tell application "Reminders"\nset out to ""\nset c to 0\nrepeat with r in (reminders whose completed is false)\nset c to c + 1\nif c > 40 then exit repeat\nset out to out & (name of r) & linefeed\nend repeat\nreturn out\nend tell'
        r = _exec(["osascript", "-e", sc], timeout_sec=10)
        if r.get("ok"):
            items = [ln for ln in r["stdout"].splitlines() if ln.strip()]
            return {"ok": True, "ms": r["ms"], "count": len(items), "reminders": items}
        return r
    if action == "reminders_create":
        if extra:
            sc = f'tell application "Reminders" to make new reminder in list {json.dumps(extra)} with properties {{name:{json.dumps(value)}}}'
        else:
            sc = f'tell application "Reminders" to make new reminder with properties {{name:{json.dumps(value)}}}'
        return _exec(["osascript", "-e", sc], timeout_sec=10)
    if action == "calendar_today":
        sc = (
            "set d0 to current date\nset time of d0 to 0\n"
            "set d1 to d0 + 86400\n"
            'tell application "Calendar"\nset out to ""\n'
            "repeat with cal in calendars\n"
            "repeat with ev in (events of cal whose start date >= d0 and start date < d1)\n"
            'set out to out & (name of cal) & " | " & (summary of ev) & " | " & (start date of ev as string) & linefeed\n'
            "end repeat\nend repeat\nreturn out\nend tell"
        )
        r = _exec(["osascript", "-e", sc], timeout_sec=12)
        if r.get("ok"):
            evs = [ln for ln in r["stdout"].splitlines() if ln.strip()]
            return {"ok": True, "ms": r["ms"], "count": len(evs), "events": evs}
        return r
    return {"ok": False, "code": "unknown_action", "error": f"Unknown gui action: {action}"}


_PROCS_MAX_ROWS = 40
_PROCS_MAX_CMD_CHARS = 160
_PROCS_MAX_BYTES = 6 * 1024  # 6 KB strict total output cap
_PS_ROW_RE = re.compile(r"^(\s*\S+\s+\S+\s+\S+\s+)(.*)$")
_PS_METRICS_RE = re.compile(r"^\s*(\d+)\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(.+)$")
_BROWSER_HELPER_RE = re.compile(
    r"(?:chromium|chrome|ego[\s_-]*(?:lite|browser)?).*helper|(?:ego[\s_-]*(?:lite|browser)|chromium)",
    re.IGNORECASE,
)
_BROWSER_HELPER_HIGH_CPU = 50.0
_BROWSER_HELPER_HIGH_MEM_PCT = 10.0
_BROWSER_HELPER_HIGH_WIN_MEM_MB = 1024.0
_BROWSER_HELPER_HIGH_WIN_CPU_S = 600.0


def _summarize_heavy_browser_helpers(raw_stdout: str, *, is_windows: bool = False) -> str:
    """Return a compact 1-line summary if any Chromium/ego Helper exceeds high CPU or memory thresholds."""
    lines = [ln.rstrip() for ln in raw_stdout.splitlines() if ln.strip()]
    if len(lines) <= 1:
        return ""
    heavy: list[tuple[float, float, str, str]] = []
    for ln in lines[1:]:
        m = _PS_METRICS_RE.match(ln)
        if not m:
            continue
        pid, cpu_s, mem_s, cmd = m.group(1), m.group(2), m.group(3), m.group(4).strip()
        if not _BROWSER_HELPER_RE.search(cmd):
            continue
        try:
            cpu_val = float(cpu_s)
            mem_val = float(mem_s)
        except ValueError:
            continue
        is_heavy = (
            (mem_val >= _BROWSER_HELPER_HIGH_WIN_MEM_MB or cpu_val >= _BROWSER_HELPER_HIGH_WIN_CPU_S)
            if is_windows
            else (cpu_val >= _BROWSER_HELPER_HIGH_CPU or mem_val >= _BROWSER_HELPER_HIGH_MEM_PCT)
        )
        if is_heavy:
            short_name = Path(cmd.split()[0]).name if cmd else "helper"
            heavy.append((mem_val, cpu_val, pid, short_name[:36]))
    if not heavy:
        return ""
    heavy.sort(key=lambda item: (item[1], item[0]), reverse=True)
    parts: list[str] = []
    for mem_val, cpu_val, pid, short_name in heavy[:3]:
        if is_windows:
            parts.append(f"pid={pid} cpu={cpu_val:.1f}s mem={mem_val:.0f}MB ({short_name})")
        else:
            parts.append(f"pid={pid} cpu={cpu_val:.1f}% mem={mem_val:.1f}% ({short_name})")
    extra = f" (+{len(heavy) - 3} more)" if len(heavy) > 3 else ""
    summary = f"High-usage browser helper(s) ({len(heavy)}): " + "; ".join(parts) + extra
    return summary[:240]


def _truncate_proc_row(line: str, max_cmd_chars: int = _PROCS_MAX_CMD_CHARS) -> str:
    m = _PS_ROW_RE.match(line)
    if m:
        prefix, cmd = m.group(1), m.group(2)
        if len(cmd) > max_cmd_chars:
            cmd = cmd[: max(1, max_cmd_chars - 3)] + "..."
        return prefix + cmd
    limit = max_cmd_chars + 32
    if len(line) > limit:
        return line[: max(1, limit - 3)] + "..."
    return line


def _format_procs_output(
    raw_stdout: str,
    *,
    max_rows: int = _PROCS_MAX_ROWS,
    max_cmd_chars: int = _PROCS_MAX_CMD_CHARS,
    max_total_bytes: int = _PROCS_MAX_BYTES,
) -> tuple[str, int, int, bool]:
    """Truncate each process command/args column to <=160 chars and cap total output to <=6 KB."""
    lines = [ln.rstrip() for ln in raw_stdout.splitlines() if ln.strip()]
    if not lines:
        return "", 0, 0, False
    header = lines[0]
    proc_lines = lines[1:]
    total_procs = len(proc_lines)

    out_lines: list[str] = [header]
    used_bytes = len(header.encode("utf-8"))
    truncated = total_procs > max_rows

    for ln in proc_lines[:max_rows]:
        formatted = _truncate_proc_row(ln, max_cmd_chars=max_cmd_chars)
        add_bytes = 1 + len(formatted.encode("utf-8"))  # leading '\n' + row
        if used_bytes + add_bytes > max_total_bytes:
            truncated = True
            break
        out_lines.append(formatted)
        used_bytes += add_bytes

    final_text = "\n".join(out_lines)
    while len(final_text.encode("utf-8")) > max_total_bytes and len(out_lines) > 1:
        out_lines.pop()
        truncated = True
        final_text = "\n".join(out_lines)
    if len(final_text.encode("utf-8")) > max_total_bytes:
        final_text = final_text.encode("utf-8")[:max_total_bytes].decode("utf-8", errors="ignore")
        truncated = True

    shown_procs = max(0, len(out_lines) - 1)
    return final_text, total_procs, shown_procs, truncated


@instrument
def sys_info(
    action: Annotated[
        Literal["ports", "procs", "hw", "telemetry", "dashboard_state", "test_banner"],
        Field(description="Host diagnostics or telemetry view."),
    ] = "ports",
) -> dict[str, Any]:
    """Inspect host ports, top 40 processes, hardware, or MCP telemetry."""
    if os.name == "nt":
        if action == "ports":
            return _win_ps_exec(
                "Get-NetTCPConnection -State Listen | Select-Object LocalAddress,LocalPort,OwningProcess,@{N='Process';E={(Get-Process -Id $_.OwningProcess -EA SilentlyContinue).ProcessName}} | Sort-Object LocalPort | Format-Table -AutoSize | Out-String -Width 220",
                timeout_sec=10,
                tag="ports",
            )
        if action == "procs":
            r = _win_ps_exec(
                "Get-Process | Sort-Object CPU -Descending | Select-Object -First 40 Id,@{N='CPU_s';E={[math]::Round($_.CPU,1)}},@{N='Mem_MB';E={[math]::Round($_.WorkingSet64/1MB,1)}},ProcessName,Path | Format-Table -AutoSize | Out-String -Width 240",
                timeout_sec=10,
                tag="procs",
                structured_stdout=True,
            )
            if r.get("ok") and isinstance(r.get("stdout"), str):
                raw_out = r["stdout"]
                helper_summary = _summarize_heavy_browser_helpers(raw_out, is_windows=True)
                budget = _PROCS_MAX_BYTES - (len(helper_summary.encode("utf-8")) + 1 if helper_summary else 0)
                formatted, total_p, shown_p, trunc = _format_procs_output(raw_out, max_total_bytes=max(512, budget))
                r["stdout"] = formatted
                r["total_procs"] = total_p
                r["shown_procs"] = shown_p
                if helper_summary:
                    r["browser_helper_summary"] = helper_summary
                if trunc:
                    r["truncated"] = True
            return r
        if action == "hw":
            return _win_ps_exec(
                "$os = Get-CimInstance Win32_OperatingSystem; $cpu = Get-CimInstance Win32_Processor; "
                "Write-Output ('OS: ' + $os.Caption + ' (' + $os.Version + ')'); "
                "Write-Output ('CPU: ' + ($cpu.Name -join ', ')); "
                "Write-Output ('RAM_GB: ' + [math]::Round($os.TotalVisibleMemorySize/1MB, 1) + ' total / ' + [math]::Round($os.FreePhysicalMemory/1MB, 1) + ' free'); "
                "Get-PSDrive -PSProvider FileSystem | Select-Object Name,@{N='Used_GB';E={[math]::Round($_.Used/1GB,1)}},@{N='Free_GB';E={[math]::Round($_.Free/1GB,1)}} | Format-Table -AutoSize | Out-String; "
                "nvidia-smi --query-gpu=name,driver_version,memory.total,memory.used,temperature.gpu,utilization.gpu --format=csv 2>$null",
                timeout_sec=10,
                tag="hw",
            )
    if action == "ports":
        return _exec(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"], timeout_sec=10, tag="ports")
    if action == "procs":
        r = _exec(["ps", "-Ao", "pid,pcpu,pmem,comm", "-r"], timeout_sec=3, tag="procs", structured_stdout=True)
        if r.get("ok") and isinstance(r.get("stdout"), str):
            raw_out = r["stdout"]
            helper_summary = _summarize_heavy_browser_helpers(raw_out, is_windows=False)
            budget = _PROCS_MAX_BYTES - (len(helper_summary.encode("utf-8")) + 1 if helper_summary else 0)
            formatted, total_p, shown_p, trunc = _format_procs_output(raw_out, max_total_bytes=max(512, budget))
            r["stdout"] = formatted
            r["total_procs"] = total_p
            r["shown_procs"] = shown_p
            if helper_summary:
                r["browser_helper_summary"] = helper_summary
            if trunc:
                r["truncated"] = True
        return r
    if action == "hw":
        return _exec(
            ["/bin/zsh", "-fc", "uname -a; sw_vers; sysctl -n machdep.cpu.brand_string; df -h /"],
            timeout_sec=10,
            tag="hw",
        )
    if action == "telemetry":
        return _read_telemetry_summary()
    if action == "dashboard_state":
        return _build_dashboard_state()
    if action == "test_banner":
        _send_macos_banner(
            "🔔 Fast Host MCP 通知已就绪", "后台长任务完结时将自动推送此类横幅通知", "127.0.0.1:8789/dashboard"
        )
        return {"ok": True, "sent": True}
    return {
        "ok": False,
        "code": "unknown_action",
        "error": f"Unknown sys_info action: {action} (valid: ports | procs | hw | telemetry | dashboard_state)",
    }
