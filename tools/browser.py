"""Browser space, navigation, scripts and screenshots."""

from __future__ import annotations

import contextlib
import html.parser
import ipaddress
import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from core import runtime as _core_runtime
from core.execution import _exec_adaptive, cap_payload_text
from core.jobs import _BG_REG_LOCK, _kill_proc_group
from core.memory import canonical_project_slug
from core.permissions import _check_project_fence, _require_project_or_outside
from core.runtime import _BG, _CHANNEL_CTX, BG_LOG_DIR, CLOUD_FG_DEADLINE_SEC, EGO_BIN, MAX_OUT, WORKSPACES_ROOT
from core.telemetry import instrument
from core.workspace import _resolve_scoped_path
from tools.job_output import decode_output
from tools.media import _with_image_result

_FETCH_MAX_BYTES = 2 * 1024 * 1024
_FETCH_MAX_DECOMPRESSED = 4 * 1024 * 1024
_FETCH_MAX_REDIRECTS = 5
_FETCH_TIMEOUT_CAP = 15
_FETCH_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) fast-host-mcp/1.0"
_FETCH_BROWSER_HINT = "Use ego(action='open_read', url=...) for JS-rendered or auth-gated pages"
_BLOCKED_HOSTS = frozenset({"metadata.google.internal", "metadata.goog", "metadata", "instance-data"})
_BLOCKED_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)
_STRONG_CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "cf_chl_opt",
    "/cdn-cgi/challenge-platform",
    "attention required! | cloudflare",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "ddos-guard",
    "__cf_chl_",
)
_SOFT_CHALLENGE_MARKERS = (
    "g-recaptcha",
    "hcaptcha",
    "cf-turnstile",
    "verify you are human",
    "are you a robot",
    "bot protection",
    "please complete the security check",
    "access denied",
)
_JS_SHELL_MARKERS = (
    "you need to enable javascript to run this app",
    "please enable javascript to view",
    "javascript is required",
    "this site requires javascript",
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_FETCH_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _is_blocked_ip(ip_str: str) -> bool:
    clean = ip_str.split("%", 1)[0].strip("[]")
    try:
        ip_obj = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if _is_blocked_ip(str(ip_obj.ipv4_mapped)):
            return True
    if ip_obj.is_link_local:
        return True
    return any(ip_obj in net for net in _BLOCKED_NETS)


def _validate_fetch_url(raw_url: str) -> tuple[str | None, dict[str, Any] | None]:
    target = (raw_url or "").strip()
    if not target:
        return None, {"ok": False, "code": "url_required", "error": "url is required for ego(action='fetch')"}
    parsed = urllib.parse.urlsplit(target)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None, {
            "ok": False,
            "code": "blocked_url",
            "error": f"Blocked URL scheme '{scheme or '(none)'}'. Only http and https are allowed.",
        }
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return None, {"ok": False, "code": "invalid_url", "error": f"URL has no hostname: {target}"}
    if host in _BLOCKED_HOSTS or host.endswith(".metadata.google.internal"):
        return None, {"ok": False, "code": "blocked_url", "error": f"Blocked metadata host: {host}"}
    if _is_blocked_ip(host):
        return None, {"ok": False, "code": "blocked_url", "error": f"Blocked link-local/metadata IP: {host}"}
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return None, {"ok": False, "code": "fetch_error", "url": target, "error": f"DNS lookup failed for {host}: {exc}"}
    for info in infos:
        addr = info[4][0]
        if _is_blocked_ip(addr):
            return None, {
                "ok": False,
                "code": "blocked_url",
                "error": f"Blocked resolved link-local/metadata IP {addr} for host {host}",
            }
    return target, None


def _read_bounded_bytes(stream: Any, max_bytes: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total = 0
    truncated = False
    while True:
        chunk = stream.read(min(65536, max_bytes - total + 1))
        if not chunk:
            break
        if total + len(chunk) > max_bytes:
            chunks.append(chunk[: max_bytes - total])
            truncated = True
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks), truncated


def _decompress_body(raw: bytes, encoding: str) -> bytes:
    enc = (encoding or "").strip().lower()
    if not raw or enc not in ("gzip", "x-gzip", "deflate"):
        return raw
    try:
        dc = zlib.decompressobj(16 + zlib.MAX_WBITS) if enc in ("gzip", "x-gzip") else zlib.decompressobj()
        return dc.decompress(raw, _FETCH_MAX_DECOMPRESSED)
    except Exception:
        if enc == "deflate":
            try:
                return zlib.decompressobj(-zlib.MAX_WBITS).decompress(raw, _FETCH_MAX_DECOMPRESSED)
            except Exception:
                pass
        return raw


def _decode_bytes(raw: bytes, header_charset: str | None) -> str:
    if header_charset:
        try:
            return raw.decode(header_charset, errors="replace")
        except LookupError:
            pass
    head = raw[:4096]
    m = re.search(rb'<meta[^>]+charset=["\']?\s*([A-Za-z0-9._-]+)', head, re.I)
    if m:
        try:
            return raw.decode(m.group(1).decode("ascii", errors="ignore"), errors="replace")
        except LookupError:
            pass
    return raw.decode("utf-8", errors="replace")


class _HTMLToMarkdown(html.parser.HTMLParser):
    _SKIP_TAGS = frozenset({"script", "style", "nav", "noscript", "svg", "template", "iframe"})
    _BLOCK_TAGS = frozenset({"div", "section", "article", "main", "header", "footer", "tr", "dt", "dd"})

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title_parts: list[str] = []
        self._parts: list[str] = []
        self._skip_depth = 0
        self._in_head = False
        self._in_title = False
        self._in_pre = False
        self._in_inline_code = False
        self._list_depth = 0
        self._link_href: str | None = None
        self._link_buf: list[str] | None = None

    def _emit(self, text: str) -> None:
        if self._link_buf is not None:
            self._link_buf.append(text)
        else:
            self._parts.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "head":
            self._in_head = True
            return
        if t == "title":
            if self._skip_depth == 0:
                self._in_title = True
            return
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0 or self._in_head:
            return
        if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit(f"\n\n{'#' * int(t[1])} ")
        elif t == "p":
            self._emit("\n\n")
        elif t == "br":
            self._emit("\n")
        elif t == "hr":
            self._emit("\n\n---\n\n")
        elif t == "blockquote":
            self._emit("\n\n> ")
        elif t in ("ul", "ol"):
            self._list_depth += 1
            self._emit("\n")
        elif t == "li":
            indent = "  " * max(0, self._list_depth - 1)
            self._emit(f"\n{indent}- ")
        elif t == "pre":
            self._in_pre = True
            self._emit("\n\n```\n")
        elif t == "code":
            if not self._in_pre:
                self._in_inline_code = True
                self._emit("`")
        elif t == "a":
            href = ""
            for k, v in attrs:
                if k.lower() == "href" and v:
                    href = v.strip()
                    break
            self._link_href = href
            self._link_buf = []
        elif t in ("td", "th"):
            self._emit(" | ")
        elif t in self._BLOCK_TAGS:
            self._emit("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "head":
            self._in_head = False
            return
        if t == "title":
            self._in_title = False
            return
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or self._in_head:
            return
        if t in ("h1", "h2", "h3", "h4", "h5", "h6", "p"):
            self._emit("\n\n")
        elif t in ("ul", "ol"):
            if self._list_depth > 0:
                self._list_depth -= 1
            self._emit("\n")
        elif t == "li":
            self._emit("\n")
        elif t == "pre":
            self._in_pre = False
            self._emit("\n```\n\n")
        elif t == "code":
            if self._in_inline_code:
                self._in_inline_code = False
                self._emit("`")
        elif t == "a" and self._link_buf is not None:
            label = " ".join("".join(self._link_buf).split())
            href = self._link_href or ""
            self._link_buf = None
            self._link_href = None
            if label:
                resolved = urllib.parse.urljoin(self.base_url, href) if href and not href.startswith("#") else ""
                if resolved and urllib.parse.urlsplit(resolved).scheme.lower() in ("http", "https", "mailto") and resolved != label:
                    self._emit(f"[{label}]({resolved})")
                else:
                    self._emit(label)
        elif t in self._BLOCK_TAGS:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth > 0 or self._in_head:
            return
        if self._in_pre:
            self._emit(data)
            return
        collapsed = re.sub(r"[ \t\r\n]+", " ", data)
        if not collapsed:
            return
        if collapsed == " ":
            target = self._link_buf if self._link_buf is not None else self._parts
            if not target or target[-1].endswith(("\n", " ", "`", "> ")):
                return
        self._emit(collapsed)

    def get_title(self) -> str:
        return " ".join("".join(self.title_parts).split())

    def get_markdown(self) -> str:
        if self._link_buf is not None:
            leftover = " ".join("".join(self._link_buf).split())
            self._link_buf = None
            if leftover:
                self._parts.append(leftover)
        raw = "".join(self._parts)
        lines = [ln.rstrip(" \t") for ln in raw.splitlines()]
        cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
        return cleaned.strip()


def _detect_needs_browser(raw_html: str, extracted: str, title: str, raw_byte_len: int) -> bool:
    low_html = raw_html[:131_072].lower()
    low_title = title.lower()
    ext_stripped = extracted.strip()
    if any(marker in low_html for marker in _STRONG_CHALLENGE_MARKERS):
        return True
    if low_title in ("just a moment...", "attention required! | cloudflare", "verify you are human", "access denied"):
        return True
    if len(ext_stripped) < 1500 and any(marker in low_html for marker in _SOFT_CHALLENGE_MARKERS):
        return True
    if len(ext_stripped) < 200 and any(marker in low_html for marker in _JS_SHELL_MARKERS):
        return True
    if raw_byte_len > 4096 and len(ext_stripped) < 120:
        return True
    return False


def _ego_fetch(url: str, timeout_sec: int, proj_dir: Path | None) -> dict[str, Any]:
    t0 = time.perf_counter()
    eff_timeout = min(max(1, int(timeout_sec)), _FETCH_TIMEOUT_CAP)
    current_url, err = _validate_fetch_url(url)
    if err is not None or current_url is None:
        return err or {"ok": False, "code": "invalid_url", "error": "Invalid URL"}

    status = 0
    headers: Any = None
    raw_bytes = b""
    download_truncated = False
    redirects = 0

    for _ in range(_FETCH_MAX_REDIRECTS + 1):
        req = urllib.request.Request(
            current_url,
            headers={
                "User-Agent": _FETCH_UA,
                "Accept": "text/markdown, text/html, application/json, text/plain;q=0.9, */*;q=0.5",
                "Accept-Encoding": "gzip, deflate",
            },
            method="GET",
        )
        try:
            with _FETCH_OPENER.open(req, timeout=eff_timeout) as resp:
                status = getattr(resp, "status", resp.getcode())
                headers = resp.headers
                raw_bytes, download_truncated = _read_bounded_bytes(resp, _FETCH_MAX_BYTES)
                break
        except urllib.error.HTTPError as exc:
            code = exc.code
            if code in (301, 302, 303, 307, 308):
                loc = exc.headers.get("Location") if exc.headers else None
                exc.close()
                if not loc:
                    return {
                        "ok": False,
                        "code": f"http_{code}",
                        "status": code,
                        "url": current_url,
                        "error": f"HTTP {code} redirect without Location header",
                    }
                if redirects >= _FETCH_MAX_REDIRECTS:
                    return {
                        "ok": False,
                        "code": "too_many_redirects",
                        "status": code,
                        "url": current_url,
                        "error": f"Exceeded maximum {_FETCH_MAX_REDIRECTS} redirects",
                    }
                next_url = urllib.parse.urljoin(current_url, loc.strip())
                validated, v_err = _validate_fetch_url(next_url)
                if v_err is not None or validated is None:
                    return v_err or {"ok": False, "code": "blocked_url", "error": "Blocked redirect target"}
                current_url = validated
                redirects += 1
                continue
            err_body = b""
            try:
                err_body, _ = _read_bounded_bytes(exc, 65536)
                err_body = _decompress_body(err_body, exc.headers.get("Content-Encoding", "") if exc.headers else "")
            except Exception:
                pass
            finally:
                exc.close()
            err_text = _decode_bytes(err_body, exc.headers.get_content_charset() if exc.headers else None)
            low_err = err_text.lower()
            needs_browser = (
                code in (403, 429)
                or any(m in low_err for m in _STRONG_CHALLENGE_MARKERS)
                or (code == 503 and any(m in low_err for m in _SOFT_CHALLENGE_MARKERS))
            )
            out_err: dict[str, Any] = {
                "ok": False,
                "code": f"http_{code}",
                "status": code,
                "url": current_url,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": f"HTTP {code} ({exc.reason}) fetching {current_url}",
            }
            if needs_browser:
                out_err["needs_browser"] = True
                out_err["hint"] = _FETCH_BROWSER_HINT
            return out_err
        except (TimeoutError, socket.timeout):
            return {
                "ok": False,
                "code": "fetch_timeout",
                "url": current_url,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": f"Fetch timed out after {eff_timeout}s",
            }
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                return {
                    "ok": False,
                    "code": "fetch_timeout",
                    "url": current_url,
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "error": f"Fetch timed out after {eff_timeout}s",
                }
            return {
                "ok": False,
                "code": "fetch_error",
                "url": current_url,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": f"Fetch failed: {exc.reason}",
            }
        except Exception as exc:
            return {
                "ok": False,
                "code": "fetch_error",
                "url": current_url,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": f"Fetch failed: {exc}",
            }

    content_encoding = headers.get("Content-Encoding", "") if headers else ""
    body_bytes = _decompress_body(raw_bytes, content_encoding)
    raw_ctype = (headers.get("Content-Type", "") if headers else "").strip()
    mime = raw_ctype.split(";", 1)[0].strip().lower()
    charset = headers.get_content_charset() if headers else None

    if mime and not (
        mime.startswith("text/")
        or mime in ("application/json", "application/xhtml+xml", "application/xml", "application/javascript")
        or mime.endswith("+json")
        or mime.endswith("+xml")
    ):
        return {
            "ok": False,
            "code": "unsupported_content_type",
            "status": status,
            "url": current_url,
            "content_type": mime,
            "bytes": len(body_bytes),
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "error": f"Unsupported binary/non-text content type: {mime}",
        }

    decoded = _decode_bytes(body_bytes, charset)
    title = ""
    fmt = "text"
    needs_browser = False

    is_json = mime in ("application/json", "text/json") or mime.endswith("+json")
    is_md_or_plain = mime in ("text/markdown", "text/x-markdown", "text/plain")
    is_html = mime in ("text/html", "application/xhtml+xml") or (
        not is_json and not is_md_or_plain and bool(re.match(r"^\s*(?:<!doctype\s+html|<html[\s>])", decoded[:512], re.I))
    )

    if is_json:
        fmt = "json"
        try:
            extracted = json.dumps(json.loads(decoded), ensure_ascii=False, separators=(",", ":"))
        except Exception:
            extracted = decoded
    elif is_md_or_plain:
        fmt = "markdown" if "markdown" in mime else "text"
        extracted = decoded
    elif is_html:
        fmt = "markdown"
        parser = _HTMLToMarkdown(current_url)
        parser.feed(decoded)
        parser.close()
        title = parser.get_title()
        extracted = parser.get_markdown()
        needs_browser = _detect_needs_browser(decoded, extracted, title, len(body_bytes))
    else:
        extracted = decoded

    capped, spill = cap_payload_text(extracted, label="ego_fetch", proj_dir=proj_dir, limit=MAX_OUT)
    out: dict[str, Any] = {
        "ok": True,
        "status": status,
        "url": current_url,
        "content_type": mime or "text/plain",
        "format": fmt,
        "bytes": len(body_bytes),
        "ms": round((time.perf_counter() - t0) * 1000, 1),
        "content": capped,
    }
    if title:
        out["title"] = title
    if redirects:
        out["redirects"] = redirects
    if download_truncated:
        out["download_truncated"] = True
    if spill:
        out["truncated"] = True
        out["output_spill"] = spill
    if needs_browser:
        out["needs_browser"] = True
        out["hint"] = _FETCH_BROWSER_HINT
    return out


def _run_ego_nodejs(
    js_code: str,
    timeout_sec: int,
    proj_dir: Path | None,
    project: str,
    label: str,
    *,
    json_result: bool = False,
    cwd_override: Path | None = None,
) -> dict[str, Any]:
    if len(js_code) <= 100_000:
        cmd = [EGO_BIN, "nodejs", "-e", js_code]
        inp = None
    else:
        cmd = [EGO_BIN, "nodejs"]
        inp = js_code
    eff_cwd = str(proj_dir) if proj_dir is not None else (str(cwd_override) if cwd_override is not None else None)
    return _exec_adaptive(
        cmd,
        cwd=eff_cwd,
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


_EGO_FLOCK_INPROC_GUARD = threading.Lock()
_EGO_FLOCK_THREADS: dict[str, threading.Lock] = {}
_EGO_NODEJS_DEFAULT_TIMEOUT_SEC = 15
_EGO_NODEJS_MAX_TIMEOUT_SEC = 120


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


EGO_SPACE_IDLE_TTL_SEC: float = _env_float("FAST_HOST_EGO_IDLE_TTL_SEC", 3600.0)
_EGO_SPACE_TRACK_LOCK = threading.Lock()
_EGO_SPACE_LAST_ACTIVE: dict[str, float] = {}
_EGO_SPACE_REAPING: set[str] = set()
_EGO_SPACE_REAP_MAX_PER_CALL = 2
_EGO_SPACE_TRACK_MAX = 512


def _canonical_ego_lock_key(lock_key: str) -> str:
    """Unify legacy ego-nodejs-<space> keys onto the shared ego-space-<space> lock."""
    raw = (lock_key or "").strip()
    if raw.startswith("ego-nodejs-"):
        return "ego-space-" + raw[len("ego-nodejs-") :]
    return raw


def _touch_ego_space(space: str, *, now: float | None = None) -> None:
    """Record activity timestamp for an MCP-created named ego space."""
    sp = (space or "").strip()
    if not sp or sp.isdigit():
        return
    ts = time.time() if now is None else float(now)
    with _EGO_SPACE_TRACK_LOCK:
        _EGO_SPACE_LAST_ACTIVE[sp] = ts
        if len(_EGO_SPACE_LAST_ACTIVE) > _EGO_SPACE_TRACK_MAX:
            overflow = len(_EGO_SPACE_LAST_ACTIVE) - _EGO_SPACE_TRACK_MAX
            for old_sp, _ in sorted(_EGO_SPACE_LAST_ACTIVE.items(), key=lambda kv: kv[1])[:overflow]:
                if old_sp != sp:
                    _EGO_SPACE_LAST_ACTIVE.pop(old_sp, None)


def _untrack_ego_space(space: str) -> None:
    sp = (space or "").strip()
    if not sp:
        return
    with _EGO_SPACE_TRACK_LOCK:
        _EGO_SPACE_LAST_ACTIVE.pop(sp, None)


def _finish_idle_ego_space(space: str, timeout_sec: float = 5.0) -> bool:
    """Best-effort finish of an idle MCP-created ego space to release background Chromium Helpers."""
    if not Path(EGO_BIN).is_file():
        return False
    sp_js = json.dumps(space)
    finish_js = f"const task = await taskSpace({sp_js}); await task.finish({{ keep: [] }});"
    popen_kw: dict[str, Any] = {}
    if os.name == "nt":
        popen_kw["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        popen_kw["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            [EGO_BIN, "nodejs", "-e", finish_js],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **popen_kw,
        )
    except OSError:
        return False
    try:
        proc.wait(timeout=max(0.1, float(timeout_sec)))
        return proc.returncode == 0
    except subprocess.TimeoutExpired:
        _kill_proc_group(proc, wait_sec=0.6)
        try:
            proc.wait(timeout=0.5)
        except Exception:
            pass
        return False
    except Exception:
        _kill_proc_group(proc, wait_sec=0.5)
        return False


def _reap_idle_ego_spaces(exclude_space: str = "", *, now: float | None = None) -> list[str]:
    """Lazily reap/finish MCP-created spaces idle longer than EGO_SPACE_IDLE_TTL_SEC."""
    ttl = float(EGO_SPACE_IDLE_TTL_SEC)
    if ttl <= 0:
        return []
    cur_now = time.time() if now is None else float(now)
    cutoff = cur_now - ttl
    excl = (exclude_space or "").strip()

    candidates: list[str] = []
    with _EGO_SPACE_TRACK_LOCK:
        stale = [
            (ts, sp)
            for sp, ts in _EGO_SPACE_LAST_ACTIVE.items()
            if sp != excl and not sp.isdigit() and ts <= cutoff and sp not in _EGO_SPACE_REAPING
        ]
        if not stale:
            return []
        stale.sort(key=lambda item: item[0])
        for _, sp in stale[:_EGO_SPACE_REAP_MAX_PER_CALL]:
            _EGO_SPACE_LAST_ACTIVE.pop(sp, None)
            _EGO_SPACE_REAPING.add(sp)
            candidates.append(sp)

    reaped: list[str] = []
    for sp in candidates:
        handle: _EgoStateLockHandle | None = None
        try:
            try:
                handle = _acquire_ego_state_flock(f"ego-space-{sp}", timeout_sec=0.05)
            except TimeoutError:
                # Space is currently locked by an active foreground or promoted-bg call; refresh timestamp.
                with _EGO_SPACE_TRACK_LOCK:
                    _EGO_SPACE_LAST_ACTIVE[sp] = cur_now
                continue
            _finish_idle_ego_space(sp)
            reaped.append(sp)
        finally:
            if handle is not None:
                handle.release()
            with _EGO_SPACE_TRACK_LOCK:
                _EGO_SPACE_REAPING.discard(sp)
    return reaped


def _sanitize_ego_token(raw: str, default: str = "agent", max_len: int = 32) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip()).strip("_")
    return cleaned[:max_len] or default


def _ego_standalone_dir() -> Path:
    """Return temp workspace/output directory for standalone unbound ego sessions."""
    out_dir = (Path(BG_LOG_DIR) / "ego").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def _resolve_ego_isolation(
    space: str,
    page_label: str,
    proj_dir: Path | None,
    eff_project: str,
) -> tuple[str, str, bool]:
    """Resolve space and page_label, falling back to 'scratch' when standalone and isolating by agent_id when multi-agent."""
    raw_space = (space or "").strip()
    raw_label = (page_label or "").strip()
    space_is_default = (not raw_space) or (raw_space == "gemini-agent")
    label_is_default = not raw_label

    if space_is_default:
        eff_space = f"proj:{eff_project.strip('/').replace('/', ':')}" if proj_dir is not None else "scratch"
    else:
        eff_space = raw_space
    eff_label = raw_label
    isolated = False

    if _core_runtime.is_multi_agent_active():
        _, agent_id = _core_runtime.parse_channel(_CHANNEL_CTX.get())
        if agent_id:
            safe_agent = _sanitize_ego_token(agent_id, default="agent", max_len=32)
            if space_is_default:
                eff_space = f"{eff_space}:{safe_agent}"
                isolated = True
            if label_is_default:
                eff_label = f"p_{safe_agent}"
                isolated = True
    return eff_space, eff_label, isolated


def _unique_ego_screenshot_path(proj_dir: Path | None = None) -> Path:
    """Generate a collision-free PID+UUID screenshot filename for ego."""
    fname = f"fast-ego-shot-{os.getpid()}-{uuid.uuid4().hex[:12]}.png"
    if proj_dir is not None:
        out_dir = proj_dir / ".scratch"
        out_dir.mkdir(parents=True, exist_ok=True)
        return (out_dir / fname).resolve()
    return (_ego_standalone_dir() / fname).resolve()


class _EgoStateLockHandle:
    """Idempotent handle holding both in-process Lock and cross-process fcntl.flock."""

    def __init__(self, lock_file: Path, tlock: threading.Lock, fh: Any, flocked: bool) -> None:
        self.lock_file = lock_file
        self._tlock = tlock
        self._fh = fh
        self._flocked = flocked
        self._released = False
        self._rel_lock = threading.Lock()

    @property
    def is_held(self) -> bool:
        return not self._released

    def release(self) -> None:
        with self._rel_lock:
            if self._released:
                return
            self._released = True
        if self._flocked and self._fh is not None and os.name != "nt":
            try:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
        try:
            self._tlock.release()
        except RuntimeError:
            pass


def _acquire_ego_state_flock(lock_key: str = "ego-state", timeout_sec: float = 10.0) -> _EgoStateLockHandle:
    """Acquire non-blocking cross-process fcntl.flock + in-process lock with bounded timeout."""
    safe_key = _sanitize_ego_token(_canonical_ego_lock_key(lock_key), default="ego-state", max_len=64)
    lock_dir = Path(BG_LOG_DIR) / "ego-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / f"fast-host-{safe_key}.lock"
    deadline = time.monotonic() + max(0.05, float(timeout_sec))

    with _EGO_FLOCK_INPROC_GUARD:
        tlock = _EGO_FLOCK_THREADS.get(safe_key)
        if tlock is None:
            tlock = threading.Lock()
            _EGO_FLOCK_THREADS[safe_key] = tlock

    rem = max(0.01, deadline - time.monotonic())
    if not tlock.acquire(timeout=rem):
        raise TimeoutError(f"Timed out acquiring in-process ego lock '{safe_key}' after {timeout_sec:.1f}s")

    fh = None
    flocked = False
    try:
        fh = open(lock_file, "a+b")
        if os.name != "nt":
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    flocked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring cross-process ego flock '{safe_key}' after {timeout_sec:.1f}s"
                        )
                    time.sleep(0.025)
        return _EgoStateLockHandle(lock_file, tlock, fh, flocked)
    except Exception:
        if flocked and fh is not None and os.name != "nt":
            try:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        tlock.release()
        raise


def _transfer_flock_to_bg_job(handle: _EgoStateLockHandle, bg_name: str, *, touch_space: str = "") -> None:
    """Keep ego flock held across background promotion until the child process actually exits."""
    proc = None
    with _BG_REG_LOCK:
        entry = _BG.get(bg_name)
        if isinstance(entry, dict):
            proc = entry.get("proc")
    if proc is None or proc.poll() is not None:
        if touch_space:
            _touch_ego_space(touch_space)
        handle.release()
        return

    def _reap_and_release() -> None:
        try:
            proc.wait()
        except Exception:
            pass
        finally:
            if touch_space:
                _touch_ego_space(touch_space)
            handle.release()

    threading.Thread(target=_reap_and_release, name=f"ego-flock-reap-{bg_name}", daemon=True).start()


@contextlib.contextmanager
def _ego_state_flock(lock_key: str = "ego-state", timeout_sec: float = 10.0):
    """Cross-process non-blocking fcntl.flock with bounded timeout protecting ego space/session writes."""
    handle = _acquire_ego_state_flock(lock_key=lock_key, timeout_sec=timeout_sec)
    try:
        yield handle.lock_file
    finally:
        handle.release()


# ---------------------------------------------------------------------------
# 5. ego — Background Space-isolated Chromium 158 browser (never steals mouse/focus)
# ---------------------------------------------------------------------------
def _extract_ego_error_summary(raw_detail: str, action: str, exit_code: Any) -> str:
    lines = [ln.strip() for ln in raw_detail.splitlines() if ln.strip()]
    for ln in lines:
        if any(
            tok in ln
            for tok in (
                "SyntaxError:",
                "ReferenceError:",
                "TypeError:",
                "RangeError:",
                "TimeoutError:",
                "ECONNREFUSED",
                "Target closed",
                "Target page",
                "ERR_MODULE_NOT_FOUND",
                "Error:",
            )
        ):
            return ln[:500]
    if lines:
        return " | ".join(lines[:3])[:500]
    return f"ego {action} failed (exit={exit_code})"


def _classify_ego_error(res: dict[str, Any], action: str) -> tuple[str, str]:
    """Classify ego / ego(nodejs) stderr into granular actionable error codes."""
    raw_detail = (str(res.get("stderr") or "") + "\n" + str(res.get("stdout") or "")).strip()
    low = raw_detail.lower()
    is_nodejs = action == "nodejs"
    summary = _extract_ego_error_summary(raw_detail, action, res.get("exit_code"))

    if res.get("timeout") or res.get("timed_out"):
        return ("nodejs_timeout" if is_nodejs else "ego_timeout"), summary

    if any(
        m in low
        for m in (
            "syntaxerror:",
            "unexpected token",
            "unexpected end of input",
            "invalid or unexpected token",
            "cannot use import statement outside a module",
        )
    ):
        return "nodejs_syntax_error", summary

    if any(
        m in low
        for m in (
            "econnrefused",
            "browser is not running",
            "browser not running",
            "failed to connect to browser",
            "cannot connect to browser",
            "could not connect",
            "socket hang up",
            "cdp unavailable",
            "connect failed",
        )
    ):
        return "browser_not_running", summary

    if any(
        m in low
        for m in (
            "target page, context or browser has been closed",
            "target closed",
            "page has been closed",
            "page closed",
            "session closed",
            "execution context was destroyed",
            "frame was detached",
            "browser has been closed",
        )
    ):
        return "page_closed", summary

    if any(
        m in low
        for m in (
            "timeouterror",
            "pagenavigationtimeouterror",
            "navigation timeout",
            "timed out",
            "timeout exceeded",
        )
    ) or re.search(r"timeout\s+\d+\s*ms\s+exceeded", low):
        return ("nodejs_timeout" if is_nodejs else "ego_timeout"), summary

    if any(m in low for m in ("err_module_not_found", "cannot find module", "cannot find package")):
        return "nodejs_module_not_found", summary

    if any(m in low for m in ("net::err_", "err_name_not_resolved", "err_connection_")):
        return "navigation_error", summary

    if is_nodejs and any(
        m in low
        for m in ("referenceerror:", "typeerror:", "rangeerror:", "urierror:", "unhandledpromiserejection")
    ):
        return "nodejs_runtime_error", summary

    return ("nodejs_error" if is_nodejs else "ego_cli_error"), summary


def _tag_ego_error(res: dict[str, Any], action: str) -> dict[str, Any]:
    code, summary = _classify_ego_error(res, action)
    if not res.get("code") or res.get("code") in ("ego_cli_error", "tool_error"):
        res["code"] = code
    if code in ("nodejs_timeout", "ego_timeout"):
        res["timed_out"] = True
    if not res.get("error"):
        res["error"] = summary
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
            "fetch",
        ],
        Field(description="Browser action."),
    ] = "open_read",
    url: Annotated[str, Field(description="URL for open_read/open/snapshot.")] = "",
    ref: Annotated[int | str, Field(description="Element @ref index or selector for click/type/fill.")] = 0,
    text: Annotated[str, Field(description="Input text for type/fill.")] = "",
    expression: Annotated[str, Field(description="JS expression for eval.")] = "",
    script: Annotated[str, Field(description="Node.js script for nodejs action.")] = "",
    output_path: str = "",
    space: str = "gemini-agent",
    page_label: str = "",
    full_page: bool = False,
    timeout_sec: int = 45,
    project: Annotated[str, Field(description="Project slug scoping browser space.")] = "",
    allow_outside: bool = False,
    result_format: Literal["text", "json"] = "text",
) -> Any:
    """Automate a project Chromium space without stealing focus. Click caps auto-snapshot to 4k; use snapshot for full DOM. With nodejs and result_format=json, last line must be JSON with boolean ok."""
    if action == "fetch":
        if result_format != "text":
            return {"ok": False, "code": "invalid_arguments", "error": "result_format is only for nodejs"}
        fetch_proj_dir: Path | None = None
        if project and project.strip():
            fetch_proj_dir, scope_err = _require_project_or_outside(project, allow_outside, auto_create=False)
            if scope_err:
                return scope_err
        else:
            try:
                from core.projects import get_active_project

                ap = get_active_project()
                ap_slug = ap.get("slug") if isinstance(ap, dict) else (ap if isinstance(ap, str) else "")
                if ap_slug:
                    fetch_proj_dir, _ = _require_project_or_outside(ap_slug, False, auto_create=False)
            except Exception:
                pass
        return _ego_fetch(url=url, timeout_sec=timeout_sec, proj_dir=fetch_proj_dir)
    if not Path(EGO_BIN).is_file():
        return {"ok": False, "code": "ego_not_installed", "error": f"ego-browser not found at {EGO_BIN}"}
    raw_output_path = (output_path or "").strip()
    is_default_shot = (not raw_output_path) or (raw_output_path == "/tmp/fast-ego-shot.png")
    standalone_dir: Path | None = None
    proj_dir, scope_err = _require_project_or_outside(project, allow_outside)
    if scope_err:
        if scope_err.get("code") == "project_required" and not project.strip():
            # Allow standalone unbound chats ('对话') to use ego cleanly via space='scratch' + temp output dir.
            standalone_dir = _ego_standalone_dir()
            if (
                action == "screenshot"
                and not is_default_shot
                and os.path.isabs(os.path.expanduser(raw_output_path))
                and not raw_output_path.startswith(("/tmp/", tempfile.gettempdir(), str(BG_LOG_DIR)))
            ):
                return scope_err
            proj_dir = None
            allow_outside = True
        else:
            return scope_err
    elif proj_dir is None:
        standalone_dir = _ego_standalone_dir()
    eff_project = (
        canonical_project_slug(project, proj_dir, WORKSPACES_ROOT)
        if proj_dir is not None and not project.strip()
        else project
    )
    space, page_label, _ = _resolve_ego_isolation(space, page_label, proj_dir, eff_project)
    auto_screenshot_path = False
    if action == "screenshot":
        if is_default_shot:
            output_path = str(_unique_ego_screenshot_path(proj_dir))
            auto_screenshot_path = True
        elif proj_dir is not None:
            if os.name == "nt" and raw_output_path.startswith("/tmp/"):
                output_path = str(Path(tempfile.gettempdir()) / raw_output_path[5:])
            elif not os.path.isabs(os.path.expanduser(raw_output_path)):
                output_path = str((proj_dir / raw_output_path).resolve())
            else:
                output_path = raw_output_path
        elif not os.path.isabs(os.path.expanduser(raw_output_path)):
            output_path = str(((standalone_dir or _ego_standalone_dir()) / raw_output_path).resolve())
        elif os.name == "nt" and raw_output_path.startswith("/tmp/"):
            output_path = str(Path(tempfile.gettempdir()) / raw_output_path[5:])
        else:
            output_path = raw_output_path
        out_p_obj = _resolve_scoped_path(output_path, proj_dir)
        fence_err = _check_project_fence(out_p_obj, eff_project, proj_dir, allow_outside)
        if fence_err:
            return fence_err
        out_p_obj.parent.mkdir(parents=True, exist_ok=True)
        output_path = str(out_p_obj)
    if action == "nodejs":
        structured = result_format == "json"
        # Default nodejs calls enforce a bounded foreground timeout (15s <= 18s) instead of vaguely stalling to bg.
        raw_t = int(timeout_sec)
        nodejs_timeout = _EGO_NODEJS_DEFAULT_TIMEOUT_SEC if raw_t == 45 else max(1, min(raw_t, _EGO_NODEJS_MAX_TIMEOUT_SEC))
        _reap_idle_ego_spaces(exclude_space=space)
        try:
            lock_handle = _acquire_ego_state_flock(f"ego-space-{space}", timeout_sec=min(float(nodejs_timeout), 15.0))
        except TimeoutError as exc:
            return {"ok": False, "code": "ego_lock_timeout", "error": str(exc)}
        lock_transferred = False
        _touch_ego_space(space)
        try:
            extra_kw: dict[str, Any] = {"cwd_override": standalone_dir} if standalone_dir is not None else {}
            res = _run_ego_nodejs(
                script,
                timeout_sec=nodejs_timeout,
                proj_dir=proj_dir,
                project=eff_project,
                label="ego.nodejs",
                json_result=structured,
                **extra_kw,
            )
            if res.get("promoted_to_bg") and res.get("bg_name"):
                _transfer_flock_to_bg_job(lock_handle, str(res["bg_name"]), touch_space=space)
                lock_transferred = True
        finally:
            if not lock_transferred:
                _touch_ego_space(space)
                lock_handle.release()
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

    # Shared helper that adopts unmanaged popups and isolates requested/agent page_label cleanly
    resolve_page_js = f"""
const task = await taskSpace({sp_js});
for (const t of await task.tabs()) {{
  if (!t.label) await task.adopt(t.page);
}}
const allTabs = await task.tabs();
const chosen = {lbl_js}
  ? allTabs.find(t => t.label === {lbl_js})
  : (allTabs.find(t => t.active) || allTabs[allTabs.length - 1]);
const page = chosen && chosen.label ? task.page(chosen.label) : task.page({lbl_js} || "p1");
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
        nav_timeout_ms = max(15000, min(40000, int(timeout_sec) * 1000 - 3000))
        js = (
            resolve_page_js
            + f"""
if ({json.dumps(bool(url))}) {{
  try {{
    await page.goto({json.dumps(url)}, {{ waitUntil: "domcontentloaded", timeout: {nav_timeout_ms} }});
    await page.waitForTimeout(600);
  }} catch (navErr) {{
    if (!String(navErr).includes("Timeout")) throw navErr;
  }}
}}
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

    _reap_idle_ego_spaces(exclude_space=space)
    try:
        lock_handle = _acquire_ego_state_flock(f"ego-space-{space}", timeout_sec=min(float(timeout_sec), 15.0))
    except TimeoutError as exc:
        if action == "screenshot" and auto_screenshot_path and output_path:
            try:
                Path(output_path).unlink(missing_ok=True)
            except Exception:
                pass
        return {"ok": False, "code": "ego_lock_timeout", "error": str(exc)}
    lock_transferred = False
    is_closing_action = action in ("finish", "handoff")
    if not is_closing_action:
        _touch_ego_space(space)
    try:
        extra_kw = {"cwd_override": standalone_dir} if standalone_dir is not None else {}
        res = _run_ego_nodejs(
            js,
            timeout_sec=timeout_sec,
            proj_dir=proj_dir,
            project=eff_project,
            label=f"ego.{action}",
            **extra_kw,
        )
        if res.get("promoted_to_bg") and res.get("bg_name"):
            if is_closing_action:
                _untrack_ego_space(space)
            _transfer_flock_to_bg_job(
                lock_handle,
                str(res["bg_name"]),
                touch_space="" if is_closing_action else space,
            )
            lock_transferred = True
    finally:
        if not lock_transferred:
            if not is_closing_action:
                _touch_ego_space(space)
            lock_handle.release()
    if res.get("promoted_to_bg"):
        return res
    if not res.get("ok"):
        if action == "screenshot" and auto_screenshot_path and output_path:
            try:
                Path(output_path).unlink(missing_ok=True)
            except Exception:
                pass
        return _tag_ego_error(res, action)
    if is_closing_action:
        _untrack_ego_space(space)
    result = decode_output(res["stdout"], "browser", proj_dir, res["ms"], label=f"ego.{action}")
    if action == "screenshot" and result.get("ok") and result.get("path"):
        return _with_image_result(result, Path(result["path"]), check_etag=False)
    if action == "screenshot" and auto_screenshot_path and output_path and not result.get("ok"):
        try:
            Path(output_path).unlink(missing_ok=True)
        except Exception:
            pass
    return result
