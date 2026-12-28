"""Single source of truth for all registered fast-host-mcp tools."""

from __future__ import annotations

import functools
import importlib
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ToolEntry:
    name: str
    fn: Callable[..., Any]
    read_only_hint: bool = False
    cloud_exposed: bool = True
    sandbox_wrap: str | None = None
    parallel_ro_actions: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    module: str
    attr: str
    read_only_hint: bool = False
    cloud_exposed: bool = True
    sandbox_wrap: str | None = None
    parallel_ro_actions: frozenset[str] = frozenset()
    default_action: str = ""


_TOOL_SPECS: tuple[_ToolSpec, ...] = tuple(
    sorted(
        (
            _ToolSpec("batch", "tools.batch", "batch"),
            _ToolSpec("bg", "tools.shell", "bg", parallel_ro_actions=frozenset({"list", "status", "logs"})),
            _ToolSpec("cua", "tools.desktop", "cua", parallel_ro_actions=frozenset({"list", "describe", "status"})),
            _ToolSpec("ego", "tools.browser", "ego", parallel_ro_actions=frozenset({"tabs", "fetch"}), default_action="open_read"),
            _ToolSpec(
                "fs",
                "tools.filesystem",
                "fs",
                parallel_ro_actions=frozenset(
                    {
                        "workspaces",
                        "list",
                        "find",
                        "grep",
                        "spotlight",
                        "outline",
                        "read",
                        "read_slices",
                        "read_chunk",
                        "read_image",
                        "read_image_crop",
                        "ocr",
                        "checkpoints",
                        "diff_checkpoint",
                        "memory_read",
                        "output_search",
                    }
                ),
            ),
            _ToolSpec(
                "gui",
                "tools.desktop",
                "gui",
                parallel_ro_actions=frozenset(
                    {
                        "apps",
                        "clipboard_get",
                        "finder_selection",
                        "notes_list",
                        "read_image_crop",
                        "reminders_list",
                        "calendar_today",
                    }
                ),
            ),
            _ToolSpec(
                "project",
                "tools.project",
                "project",
                parallel_ro_actions=frozenset({"list", "current", "map", "git"}),
                default_action="list",
            ),
            _ToolSpec(
                "pty_term",
                "tools.shell",
                "pty_term",
                sandbox_wrap="open_command",
                parallel_ro_actions=frozenset({"list"}),
            ),
            _ToolSpec("py", "tools.python_repl", "py"),
            _ToolSpec("sh", "tools.shell", "sh", sandbox_wrap="command"),
            _ToolSpec(
                "sys_info",
                "tools.desktop",
                "sys_info",
                read_only_hint=True,
                parallel_ro_actions=frozenset({"ports", "procs", "hw", "telemetry", "dashboard_state"}),
                default_action="ports",
            ),
        ),
        key=lambda s: s.name,
    )
)
_SPEC_MAP: dict[str, _ToolSpec] = {s.name: s for s in _TOOL_SPECS}


def get_expected_tool_names(*, cloud_only: bool = False) -> tuple[str, ...]:
    """Return deterministically sorted registered tool names."""
    return tuple(s.name for s in _TOOL_SPECS if (not cloud_only or s.cloud_exposed))


@functools.lru_cache(maxsize=2)
def get_registered_tools(*, include_batch: bool = True) -> tuple[ToolEntry, ...]:
    """Lazily resolve and return deterministically sorted ToolEntry objects."""
    entries: list[ToolEntry] = []
    for spec in _TOOL_SPECS:
        if not include_batch and spec.name == "batch":
            continue
        mod = importlib.import_module(spec.module)
        fn = getattr(mod, spec.attr)
        entries.append(
            ToolEntry(
                name=spec.name,
                fn=fn,
                read_only_hint=spec.read_only_hint,
                cloud_exposed=spec.cloud_exposed,
                sandbox_wrap=spec.sandbox_wrap,
                parallel_ro_actions=spec.parallel_ro_actions,
            )
        )
    return tuple(entries)


def get_tool_map(*, include_batch: bool = True) -> dict[str, ToolEntry]:
    """Return sorted name -> ToolEntry mapping."""
    return {e.name: e for e in get_registered_tools(include_batch=include_batch)}


def is_cloud_exposed(name: Any) -> bool:
    if not isinstance(name, str):
        return True
    spec = _SPEC_MAP.get(name)
    if spec is not None:
        return spec.cloud_exposed
    return name != "chrome"


def is_parallel_ro_call(tool_name: Any, args: Any) -> bool:
    """Return True iff (tool_name, args) is a strictly read-only call safe for concurrent execution."""
    if not isinstance(tool_name, str):
        return False
    spec = _SPEC_MAP.get(tool_name)
    if spec is None or not spec.parallel_ro_actions:
        return False
    if not isinstance(args, dict):
        return False
    raw_action = args.get("action")
    action = raw_action.strip().lower() if isinstance(raw_action, str) and raw_action.strip() else spec.default_action
    return bool(action and action in spec.parallel_ro_actions)


def maybe_wrap_sandbox_args(tool_name: Any, args: Any, wrap_fn: Callable[[str], str]) -> bool:
    """Apply registry-driven allow_outside sandbox wrapping in-place; return True if modified."""
    if not isinstance(tool_name, str) or not isinstance(args, dict):
        return False
    spec = _SPEC_MAP.get(tool_name)
    if spec is None or not spec.sandbox_wrap or args.get("allow_outside") is not True:
        return False
    if spec.sandbox_wrap == "command":
        if isinstance(args.get("command"), str):
            args["command"] = wrap_fn(args["command"])
            return True
    elif spec.sandbox_wrap == "open_command":
        if args.get("action") == "open":
            raw_cmd = args.get("command") if isinstance(args.get("command"), str) and args.get("command") else "/bin/zsh -i"
            args["command"] = wrap_fn(raw_cmd)
            return True
    return False
