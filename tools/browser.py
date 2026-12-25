"""Browser space, navigation, scripts and screenshots."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from core.execution import _exec_adaptive, cap_payload_text
from core.permissions import _check_project_fence, _require_project_or_outside
from core.runtime import CLOUD_FG_DEADLINE_SEC, EGO_BIN
from core.telemetry import instrument
from core.workspace import _resolve_scoped_path
from tools.job_output import decode_output
from tools.media import _with_image_result


def _run_ego_nodejs(
    js_code: str, timeout_sec: int, proj_dir: Path | None, project: str, label: str, *, json_result: bool = False
) -> dict[str, Any]:
    if len(js_code) <= 100_000:
        cmd = [EGO_BIN, "nodejs", "-e", js_code]
        inp = None
    else:
        cmd = [EGO_BIN, "nodejs"]
        inp = js_code
    return _exec_adaptive(
        cmd,
        cwd=str(proj_dir) if proj_dir is not None else None,
        timeout_sec=timeout_sec,
        input_text=inp,
        fg_deadline_sec=CLOUD_FG_DEADLINE_SEC,
        proj_dir=proj_dir,
        project=project,
        label=label,
        # Ego Lite 2.2.1 routes console.log to stderr, other versions may use stdout.
        merge_stderr=True,
        structured_stdout=label != "ego.nodejs" or json_result,
        result_kind="nodejs_json" if json_result else "text" if label == "ego.nodejs" else "browser",
    )


# ---------------------------------------------------------------------------
# 5. ego — Background Space-isolated Chromium 158 browser (never steals mouse/focus)
# ---------------------------------------------------------------------------
def _tag_ego_error(res: dict[str, Any], action: str) -> dict[str, Any]:
    if not res.get("code"):
        res["code"] = "ego_timeout" if res.get("timeout") else "ego_cli_error"
    if not res.get("error"):
        detail = (res.get("stderr") or res.get("stdout") or f"ego {action} failed (exit={res.get('exit_code')})").strip()
        res["error"] = detail[:500]
    return res


@instrument
def ego(
    action: Annotated[
        Literal[
            "open_read",
            "open",
            "snapshot",
            "tabs",
            "click",
            "type",
            "fill",
            "eval",
            "screenshot",
            "handoff",
            "finish",
            "nodejs",
        ],
        Field(description="Browser action."),
    ] = "open_read",
    url: Annotated[str, Field(description="URL for open_read/open/snapshot.")] = "",
    ref: Annotated[int | str, Field(description="Element @ref index or selector for click/type/fill.")] = 0,
    text: Annotated[str, Field(description="Input text for type/fill.")] = "",
    expression: Annotated[str, Field(description="JS expression for eval.")] = "",
    script: Annotated[str, Field(description="Node.js script for nodejs action.")] = "",
    output_path: str = "/tmp/fast-ego-shot.png",
    space: str = "gemini-agent",
    page_label: str = "",
    full_page: bool = False,
    timeout_sec: int = 45,
    project: Annotated[str, Field(description="Project slug scoping browser space.")] = "",
    allow_outside: bool = False,
    result_format: Literal["text", "json"] = "text",
) -> Any:
    """Automate a project Chromium space without stealing focus. Click caps auto-snapshot to 4k; use snapshot for full DOM. With nodejs and result_format=json, last line must be JSON with boolean ok."""
    if not Path(EGO_BIN).is_file():
        return {"ok": False, "code": "ego_not_installed", "error": f"ego-browser not found at {EGO_BIN}"}
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
        return scope_err
    if proj_dir is not None:
        if space == "gemini-agent":
            space = f"proj:{project.strip('/').replace('/', ':')}"
        if output_path == "/tmp/fast-ego-shot.png":
            output_path = str(proj_dir / ".scratch" / "ego-shot.png")
        elif os.name == "nt" and output_path.startswith("/tmp/"):
            output_path = str(Path(tempfile.gettempdir()) / output_path[5:])
        elif not os.path.isabs(os.path.expanduser(output_path)):
            output_path = str((proj_dir / output_path).resolve())
    elif os.name == "nt":
        if output_path == "/tmp/fast-ego-shot.png":
            output_path = str(Path(tempfile.gettempdir()) / "fast-ego-shot.png")
        elif output_path.startswith("/tmp/"):
            output_path = str(Path(tempfile.gettempdir()) / output_path[5:])
    if action == "screenshot":
        out_p_obj = _resolve_scoped_path(output_path, proj_dir)
        fence_err = _check_project_fence(out_p_obj, project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        out_p_obj.parent.mkdir(parents=True, exist_ok=True)
        output_path = str(out_p_obj)
    if action == "nodejs":
        structured = result_format == "json"
        res = _run_ego_nodejs(
            script,
            timeout_sec=timeout_sec,
            proj_dir=proj_dir,
            project=project,
            label="ego.nodejs",
            json_result=structured,
        )
        if res.get("promoted_to_bg"):
            return res
        if not res.get("ok"):
            return _tag_ego_error(res, action)
        if not structured:
            if isinstance(res.get("stdout"), str) and len(res["stdout"]) > 16_000:
                capped_out, spill = cap_payload_text(
                    res["stdout"], label="ego_nodejs_out", proj_dir=proj_dir, limit=16_000
                )
                res["stdout"] = capped_out
                if spill:
                    res["output_spill"] = spill
                    res["truncated"] = True
            return res
        return decode_output(res["stdout"], "nodejs_json", proj_dir, res["ms"], label="ego.nodejs")
    if result_format != "text":
        return {"ok": False, "code": "invalid_arguments", "error": "result_format is only for nodejs"}

    sp_js = json.dumps(int(space)) if str(space).isdigit() else json.dumps(space)
    lbl_js = json.dumps(page_label)
    snap_opts = '{ scope: "full_page" }' if full_page else "{}"
    target_sel = json.dumps(f"@{ref}" if isinstance(ref, int) or str(ref).isdigit() else str(ref))

    # Shared helper that adopts any unmanaged popup/active tab and picks requested label or active tab
    resolve_page_js = f"""
const task = await taskSpace({sp_js});
for (const t of await task.tabs()) {{
  if (!t.label) await task.adopt(t.page);
}}
const allTabs = await task.tabs();
const chosen = ({lbl_js} && allTabs.find(t => t.label === {lbl_js})) || allTabs.find(t => t.active) || allTabs[allTabs.length - 1];
const page = chosen && chosen.label ? task.page(chosen.label) : task.page("p1");
"""

    if action == "tabs":
        js = (
            resolve_page_js
            + """
console.log(JSON.stringify({ ok: true, space_id: task.spaceId, active_page: page.label, tabs: (await task.tabs()).map(t => ({ label: t.label, title: t.title, url: t.url, active: t.active, openedBy: t.openedBy })) }));
"""
        )
    elif action == "handoff":
        js = f"""
const task = await taskSpace({sp_js});
await task.handOff();
console.log(JSON.stringify({{ ok: true, space_id: task.spaceId, status: "handed_off_to_user" }}));
"""
    elif action == "finish":
        keep_js = json.dumps([page_label] if page_label else [])
        js = f"""
const task = await taskSpace({sp_js});
await task.finish({{ keep: {keep_js} }});
console.log(JSON.stringify({{ ok: true, space_id: task.spaceId, status: "finished" }}));
"""
    elif action in ("open_read", "open", "snapshot"):
        js = (
            resolve_page_js
            + f"""
if ({json.dumps(bool(url))}) await page.goto({json.dumps(url)});
const snap = await page.snapshot({snap_opts});
console.log(JSON.stringify({{ ok: true, space_id: task.spaceId, page: page.label, tabs_count: (await task.tabs()).length, url: await page.url(), title: await page.title(), snapshot: snap }}));
"""
        )
    elif action == "click":
        js = (
            resolve_page_js
            + f"""
const receipt = await page.click({target_sel});
await page.waitForTimeout(350);
for (const t of await task.tabs()) {{
  if (!t.label) await task.adopt(t.page);
}}
const afterTabs = await task.tabs();
const cur = (receipt && receipt.popups && receipt.popups[0] && task.page(receipt.popups[0].label)) || task.page((afterTabs.find(t => t.active) || afterTabs[afterTabs.length - 1]).label);
try {{ await cur.waitForLoadState(); }} catch {{}}
console.log(JSON.stringify({{ ok: true, space_id: task.spaceId, page: cur.label, popups: (receipt && receipt.popups) || [], tabs_count: afterTabs.length, url: await cur.url(), title: await cur.title(), snapshot: await cur.snapshot({snap_opts}) }}));
"""
        )
    elif action in ("type", "fill"):
        js = (
            resolve_page_js
            + f"""
await page.fill({target_sel}, {json.dumps(text)});
console.log(JSON.stringify({{ ok: true, space_id: task.spaceId, page: page.label, url: await page.url() }}));
"""
        )
    elif action == "eval":
        js = (
            resolve_page_js
            + f"""
const val = await page.evaluate(() => ({expression}));
console.log(JSON.stringify({{ ok: true, space_id: task.spaceId, page: page.label, url: await page.url(), result: val }}));
"""
        )
    elif action == "screenshot":
        out_p = str(Path(output_path).expanduser().resolve())
        js = (
            resolve_page_js
            + f"""
await page.screenshot({{ path: {json.dumps(out_p)} }});
const fs = await import('node:fs');
console.log(JSON.stringify({{ ok: true, space_id: task.spaceId, page: page.label, path: {json.dumps(out_p)}, bytes: fs.statSync({json.dumps(out_p)}).size, url: await page.url() }}));
"""
        )
    else:
        return {"ok": False, "code": "unknown_action", "error": f"Unknown ego action: {action}"}

    res = _run_ego_nodejs(js, timeout_sec=timeout_sec, proj_dir=proj_dir, project=project, label=f"ego.{action}")
    if res.get("promoted_to_bg"):
        return res
    if not res.get("ok"):
        return _tag_ego_error(res, action)
    result = decode_output(res["stdout"], "browser", proj_dir, res["ms"], label=f"ego.{action}")
    if action == "screenshot" and result.get("ok") and result.get("path"):
        return _with_image_result(result, Path(result["path"]))
    return result
