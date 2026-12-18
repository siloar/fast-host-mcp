"""Native GUI, CUA, Vision OCR and host diagnostics."""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from core.execution import _exec, _exec_adaptive
from core.jobs import _bg_is_running, _send_macos_banner
from core.runtime import (
    _BG,
    BG_LOG_DIR,
    CLOUD_FG_DEADLINE_SEC,
    CUA_BIN,
    CUA_SOCK,
    OCR_BIN,
    WORKSPACES_ROOT,
)
from core.telemetry import (
    _build_dashboard_state,
    _build_hud_state,
    _read_telemetry_summary,
    instrument,
)
from tools.job_output import decode_output
from tools.media import _with_image_result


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
        return {"ok": False, "error": f"fast-vision-ocr not found at {OCR_BIN}"}
    r = _exec([OCR_BIN, str(img_path)], timeout_sec=17, structured_stdout=True)
    if not r.get("ok") and not r.get("stdout"):
        return r
    raw = (r.get("stdout") or "").strip()
    if not raw:
        return {"ok": False, "error": (r.get("stderr") or "fast-vision-ocr produced no output").strip()}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or "ok" not in data:
            raise ValueError("Missing OCR status")
        if not data.get("ok"):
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
    data["count"] = len(data["blocks"])
    return data


def _ensure_cua_daemon() -> None:
    if CUA_SOCK.exists():
        return
    if "cua_driver_daemon" not in _BG or not _bg_is_running(_BG["cua_driver_daemon"]):
        log_path = BG_LOG_DIR / "cua_driver_daemon.log"
        lf = open(log_path, "wb")
        try:
            proc = subprocess.Popen(
                [CUA_BIN, "serve"],
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            lf.close()
        _BG["cua_driver_daemon"] = {
            "proc": proc,
            "display_name": "cua_driver_daemon",
            "log": str(log_path),
            "cmd": f"{CUA_BIN} serve",
            "file": None,
            "internal": True,
            "started_at": time.time(),
        }
        for _ in range(15):
            if CUA_SOCK.exists():
                break
            time.sleep(0.1)


@instrument
def cua(
    action: str = "call", tool: str = "list_windows", params_json: str = "{}", timeout_sec: int = 30, intent: str = ""
) -> dict[str, Any]:
    """Cua Driver native macOS GUI automation (AX tree, background window clicks/drag/hotkey, virtual display, run_steps): action = call | list | describe | status."""
    if not Path(CUA_BIN).is_file():
        return {"ok": False, "error": f"cua-driver not found at {CUA_BIN}"}
    if action == "status":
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
        if r.get("promoted_to_bg") or not r.get("ok"):
            return r
        return decode_output(r["stdout"], "cua", None, r["ms"], label=f"cua:{tool}")
    return {"ok": False, "error": f"Unknown cua action: {action}"}


@instrument
def gui(action: str, value: str = "", extra: str = "", intent: str = "") -> Any:
    """Native macOS host GUI controls + fast Vision coordinate OCR (NEVER use for web URLs or Google Chrome — use ego for ALL browser tasks): action = apps | ocr_window | ocr_screen | applescript | open | capture_screen | clipboard_get | clipboard_set | notify."""
    if action in ("ocr_window", "applescript", "open") and (
        "gemini" in value.lower() or extra.strip().lower().startswith("gemini")
    ):
        return {
            "ok": False,
            "code": "protected_window",
            "error": "Controlling host chat client window via gui is forbidden.",
        }

    def _safe_gui_out_path(raw_v: str, default_tmp: str) -> tuple[Path, dict[str, Any] | None]:
        out_p = Path(raw_v or default_tmp).expanduser().resolve()
        allowed_roots = (Path("/tmp").resolve(), Path("/private/tmp").resolve(), WORKSPACES_ROOT.resolve())
        if not any(out_p == ar or ar in out_p.parents for ar in allowed_roots):
            return out_p, {
                "ok": False,
                "code": "gui_output_fence",
                "error": f"GUI screenshot output path must be inside ~/Workspaces or /tmp (got {out_p}).",
            }
        return out_p, None

    if action == "ocr_screen":
        out, g_err = _safe_gui_out_path(value, "/tmp/fast-ocr-screen.png")
        if g_err is not None:
            return g_err
        out.parent.mkdir(parents=True, exist_ok=True)
        r = _exec(["screencapture", "-m", "-x", str(out)], timeout_sec=10)
        if not r.get("ok") or not out.is_file():
            return r
        meta = _list_ocr_windows()
        if not meta.get("ok"):
            return meta
        bounds = {"x": 0.0, "y": 0.0, "width": float(meta["screen_width"]), "height": float(meta["screen_height"])}
        res = _run_vision_ocr(out, query_regex=extra, win_bounds=bounds)
        res["screenshot_path"] = str(out)
        return res

    if action == "ocr_window":
        q = value.strip()
        if not q:
            return {"ok": False, "error": "value must be a window_id or app/window name substring (e.g. '微信')"}
        meta = _list_ocr_windows()
        if not meta.get("ok"):
            return meta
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
            return {"ok": False, "error": f"No visible window matched '{q}'"}
        win = max(cands, key=lambda w: float(w["bounds"]["width"]) * float(w["bounds"]["height"]))
        wid = int(win["window_id"])
        out = Path(f"/tmp/fast-ocr-win-{wid}.png").resolve()
        r = _exec(["screencapture", "-l", str(wid), "-o", "-x", str(out)], timeout_sec=10)
        if not r.get("ok") or not out.is_file():
            return r
        try:
            res = _run_vision_ocr(out, query_regex=extra, win_bounds=win["bounds"])
            res["window"] = win
            return res
        finally:
            try:
                out.unlink(missing_ok=True)
            except Exception:
                pass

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
            return {"ok": False, "error": "Google Chrome automation is disabled. Use ego(...) for all browser tasks."}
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
        out, g_err = _safe_gui_out_path(value, "/tmp/fast-host-screen.png")
        if g_err is not None:
            return g_err
        out.parent.mkdir(parents=True, exist_ok=True)
        r = _exec(["screencapture", "-x", str(out)], timeout_sec=10)
        if r.get("ok") and out.is_file():
            return _with_image_result({"ok": True, "ms": r["ms"], "path": str(out), "bytes": out.stat().st_size}, out)
        return r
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
    return {"ok": False, "error": f"Unknown gui action: {action}"}


@instrument
def sys_info(action: str = "ports", intent: str = "") -> dict[str, Any]:
    """Inspect host system and MCP JSONL telemetry: action = ports | procs | hw | telemetry | dashboard_state | hud_state."""
    if action == "ports":
        return _exec(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"], timeout_sec=10, tag="ports")
    if action == "procs":
        return _exec(["ps", "-Ao", "pid,pcpu,pmem,comm", "-r"], timeout_sec=10, tag="procs")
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
    if action == "hud_state":
        return _build_hud_state()
    if action == "test_banner":
        _send_macos_banner(
            "🔔 Fast Host MCP 通知已就绪", "后台长任务完结时将自动推送此类横幅通知", "127.0.0.1:8789/dashboard"
        )
        return {"ok": True, "sent": True}
    return {
        "ok": False,
        "error": f"Unknown sys_info action: {action} (valid: ports | procs | hw | telemetry | dashboard_state | hud_state)",
    }
