"""MCP images, Gemini media and one-way Finder / clipboard imports."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import math
import os
import queue
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from mcp.types import ImageContent, TextContent

from core import execution as _core_execution
from core import runtime as _core_runtime
from core.checkpoints import _record_agent_seen
from core.execution import _trunc
from core.jobs import _kill_proc_group, _send_macos_banner
from core.runtime import BG_LOG_DIR, CLOUD_FG_DEADLINE_SEC, EGO_BIN
from core.workspace import _proj_event_key, _push_project_event

DEFAULT_IMAGE_MAX_BYTES = 250_000
_LOCAL_MEDIA_PTR_DIR = Path("/tmp")
_LOCAL_MEDIA_PTR_PREFIX = "fhm-media-"
_LOCAL_MEDIA_PTR_TTL_SEC = 1200.0
_LOCAL_MEDIA_PTR_MAX_BYTES = 512_000
_LOCAL_MEDIA_PTR_GC_INTERVAL_SEC = 30.0
_LOCAL_MEDIA_PTR_GC_LOCK = threading.Lock()
_LOCAL_MEDIA_PTR_LAST_GC = 0.0
_MEDIA_MIME_EXT = {
    "image/webp": "webp",
    "image/png": "png",
    "image/jpeg": "jpg",
}


def _media_popen_kwargs(*, hide_window: bool = False) -> dict[str, Any]:
    """Cross-platform process-group isolation kwargs for media subprocesses."""
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        if hide_window:
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flags}
    return {"start_new_session": True}


def _run_media_cmd(
    cmd: list[str],
    *,
    timeout: float = 15.0,
    capture_output: bool = True,
    text: bool = True,
    encoding: str | None = None,
    errors: str | None = None,
    stdin: Any = subprocess.DEVNULL,
    stdout: Any = None,
    stderr: Any = None,
    hide_window: bool = False,
) -> subprocess.CompletedProcess[Any]:
    """Run a media helper command in its own process group with hard timeout and group kill + reap."""
    eff_timeout = max(0.05, float(timeout))
    out_pipe = subprocess.PIPE if (capture_output and stdout is None) else stdout
    err_pipe = subprocess.PIPE if (capture_output and stderr is None) else stderr
    popen_kw: dict[str, Any] = {
        "stdin": stdin,
        "stdout": out_pipe,
        "stderr": err_pipe,
        "text": text,
        **_media_popen_kwargs(hide_window=hide_window),
    }
    if encoding is not None:
        popen_kw["encoding"] = encoding
    if errors is not None:
        popen_kw["errors"] = errors
    proc = subprocess.Popen(cmd, **popen_kw)
    try:
        out, err = proc.communicate(timeout=eff_timeout)
    except subprocess.TimeoutExpired:
        _kill_proc_group(proc, wait_sec=0.8)
        try:
            proc.wait(timeout=0.5)
        except Exception:
            pass
        for pipe in (proc.stdout, proc.stderr, proc.stdin):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
        raise
    except BaseException:
        _kill_proc_group(proc, wait_sec=0.5)
        try:
            proc.wait(timeout=0.3)
        except Exception:
            pass
        for pipe in (proc.stdout, proc.stderr, proc.stdin):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)

_CROP_IMAGE_JXA = r"""
ObjC.import("ImageIO");
ObjC.import("CoreGraphics");
ObjC.import("Foundation");

function run(argv) {
    var srcPath = argv[0];
    var dstPath = argv[1];
    var x = Number(argv[2]);
    var y = Number(argv[3]);
    var w = Number(argv[4]);
    var h = Number(argv[5]);
    var srcUrl = $.NSURL.fileURLWithPath($(srcPath));
    var dstUrl = $.NSURL.fileURLWithPath($(dstPath));
    var src = $.CGImageSourceCreateWithURL(srcUrl, null);
    if (!src) return JSON.stringify({ ok: false, error: "CGImageSourceCreateWithURL failed" });
    var img = $.CGImageSourceCreateImageAtIndex(src, 0, null);
    if (!img) return JSON.stringify({ ok: false, error: "CGImageSourceCreateImageAtIndex failed" });
    var rect = $.CGRectMake(x, y, w, h);
    var cropped = $.CGImageCreateWithImageInRect(img, rect);
    if (!cropped) return JSON.stringify({ ok: false, error: "CGImageCreateWithImageInRect failed" });
    var dst = $.CGImageDestinationCreateWithURL(dstUrl, $("public.png"), 1, null);
    if (!dst) return JSON.stringify({ ok: false, error: "CGImageDestinationCreateWithURL failed" });
    $.CGImageDestinationAddImage(dst, cropped, null);
    var ok = Boolean($.CGImageDestinationFinalize(dst));
    return JSON.stringify({
        ok: ok,
        width: Number($.CGImageGetWidth(cropped)),
        height: Number($.CGImageGetHeight(cropped))
    });
}
"""


def _sha256_file(img_path: Path) -> str:
    h = hashlib.sha256()
    with img_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _probe_image_dims_bytes(raw: bytes, mime: str = "") -> tuple[int, int]:
    """Fast header-only dimension probe for PNG, WebP, and JPEG byte buffers."""
    if len(raw) >= 24 and raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        return int(w), int(h)
    if len(raw) >= 30 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        chunk = raw[12:16]
        if chunk == b"VP8X":
            w = int.from_bytes(raw[24:27], "little") + 1
            h = int.from_bytes(raw[27:30], "little") + 1
            return w, h
        if chunk == b"VP8L" and raw[20] == 0x2F:
            bits = int.from_bytes(raw[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if chunk == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
            w = struct.unpack("<H", raw[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", raw[28:30])[0] & 0x3FFF
            return int(w), int(h)
    if len(raw) >= 4 and raw[:2] == b"\xff\xd8":
        i = 2
        n = len(raw)
        while i + 4 <= n:
            if raw[i] != 0xFF:
                i += 1
                continue
            while i < n and raw[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = raw[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", raw[i + 3 : i + 7])
                    return int(w), int(h)
                break
            i += seg_len
    return 0, 0


def _probe_png_alpha_bytes(raw: bytes) -> bool:
    """Detect alpha/tRNS transparency in a PNG byte buffer."""
    if len(raw) < 26 or raw[:8] != b"\x89PNG\r\n\x1a\n" or raw[12:16] != b"IHDR":
        return False
    color_type = raw[25]
    if color_type in (4, 6):
        return True
    if color_type != 3:
        return False
    pos = 8
    n = len(raw)
    while pos + 12 <= n:
        ln = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        if ctype == b"tRNS":
            return True
        if ctype in (b"IDAT", b"IEND"):
            break
        pos += 12 + ln
    return False


def _probe_image_file_info(img_path: Path) -> dict[str, Any]:
    """Probe dimensions, alpha presence, and source format via Pillow, sips, or header bytes."""
    try:
        from PIL import Image, ImageOps

        with Image.open(img_path) as im:
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            has_alpha = (
                im.mode in ("RGBA", "LA", "PA")
                or (im.mode == "P" and "transparency" in im.info)
                or ("A" in im.getbands())
            )
            return {
                "width": int(w),
                "height": int(h),
                "has_alpha": bool(has_alpha),
                "format": (im.format or "").lower(),
            }
    except Exception:
        pass

    if os.name != "nt" and Path("/usr/bin/sips").is_file():
        try:
            proc = _run_media_cmd(
                [
                    "/usr/bin/sips",
                    "-g",
                    "pixelWidth",
                    "-g",
                    "pixelHeight",
                    "-g",
                    "hasAlpha",
                    "-g",
                    "format",
                    str(img_path),
                ],
                timeout=10.0,
            )
            if proc.returncode == 0:
                props: dict[str, str] = {}
                for ln in proc.stdout.splitlines():
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        props[k.strip()] = v.strip()
                pw = int(props["pixelWidth"]) if props.get("pixelWidth", "").isdigit() else 0
                ph = int(props["pixelHeight"]) if props.get("pixelHeight", "").isdigit() else 0
                has_a = props.get("hasAlpha", "").lower() in ("yes", "true", "1")
                fmt = props.get("format", "").lower()
                if pw > 0 and ph > 0:
                    return {"width": pw, "height": ph, "has_alpha": has_a, "format": fmt}
        except Exception:
            pass

    try:
        head = img_path.read_bytes()[:65536]
        w, h = _probe_image_dims_bytes(head)
        if w > 0 and h > 0:
            fmt = (
                "png"
                if head[:8] == b"\x89PNG\r\n\x1a\n"
                else "webp"
                if (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
                else "jpeg"
                if head[:2] == b"\xff\xd8"
                else ""
            )
            has_a = _probe_png_alpha_bytes(head) if fmt == "png" else False
            return {"width": w, "height": h, "has_alpha": has_a, "format": fmt}
    except Exception:
        pass
    return {"width": 0, "height": 0, "has_alpha": False, "format": ""}


def _build_dim_ladder(orig_w: int, orig_h: int, max_dim: int) -> list[int]:
    orig_max = max(int(orig_w), int(orig_h))
    cap = max(32, int(max_dim))
    start = min(cap, orig_max) if orig_max > 0 else cap
    raw_steps = [
        start,
        int(start * 0.78),
        int(start * 0.60),
        int(start * 0.45),
        int(start * 0.32),
        256,
        160,
        128,
        96,
    ]
    floor_dim = min(64, start)
    out: list[int] = []
    for d in raw_steps:
        d = max(floor_dim, min(start, d))
        if not out or d < out[-1]:
            out.append(d)
    return out or [start]


def _build_quality_ladder(quality: int) -> list[int]:
    top = max(20, min(95, int(quality)))
    out: list[int] = [top]
    for q in (72, 60, 48, 36, 26):
        if q < out[-1]:
            out.append(q)
    return out


def _try_cwebp_encode(src_path: Path, quality: int, tmp_dir: Path) -> bytes | None:
    cwebp_bin = shutil.which("cwebp")
    if not cwebp_bin:
        return None
    out_webp = tmp_dir / f"enc_{uuid.uuid4().hex[:8]}.webp"
    try:
        proc = _run_media_cmd(
            [cwebp_bin, "-quiet", "-q", str(quality), str(src_path), "-o", str(out_webp)],
            timeout=15.0,
        )
        if proc.returncode == 0 and out_webp.is_file() and out_webp.stat().st_size > 0:
            return out_webp.read_bytes()
    except Exception:
        pass
    finally:
        out_webp.unlink(missing_ok=True)
    return None


def _build_encoded_result(
    raw: bytes,
    mime: str,
    *,
    orig_w: int,
    orig_h: int,
    out_w: int,
    out_h: int,
    max_dim: int,
    max_bytes: int,
    has_alpha: bool,
    sha256: str,
) -> tuple[ImageContent, dict[str, Any]]:
    if out_w <= 0 or out_h <= 0:
        pw, ph = _probe_image_dims_bytes(raw, mime)
        if pw > 0 and ph > 0:
            out_w, out_h = pw, ph
    b64 = base64.b64encode(raw).decode("ascii")
    return ImageContent(type="image", data=b64, mimeType=mime), {
        "image_attached": True,
        "image_mime": mime,
        "image_bytes": len(raw),
        "orig_width": int(orig_w),
        "orig_height": int(orig_h),
        "out_width": int(out_w),
        "out_height": int(out_h),
        "max_dim": int(max_dim),
        "max_bytes": int(max_bytes),
        "has_alpha": bool(has_alpha),
        "sha256": sha256,
    }


def _encode_image_via_pil(
    img_path: Path,
    *,
    max_dim: int,
    quality: int,
    max_bytes: int,
    sha256: str,
) -> tuple[ImageContent | None, dict[str, Any]] | None:
    """Adaptive WebP / alpha-preserving PNG / stepped JPEG encoder using Pillow when available."""
    try:
        from PIL import Image, ImageOps, features as pil_features
    except ImportError:
        return None

    try:
        with Image.open(img_path) as opened:
            im = ImageOps.exif_transpose(opened)
            im.load()
    except Exception:
        # Let macOS sips handle PDF or formats PIL cannot open directly.
        return None

    orig_w, orig_h = im.size
    has_alpha = (
        im.mode in ("RGBA", "LA", "PA")
        or (im.mode == "P" and "transparency" in im.info)
        or ("A" in im.getbands())
    )
    pil_webp = bool(pil_features.check("webp"))
    cwebp_avail = bool(shutil.which("cwebp"))
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", getattr(Image, "BICUBIC", 3))
    dim_ladder = _build_dim_ladder(orig_w, orig_h, max_dim)
    q_ladder = _build_quality_ladder(quality)

    best: tuple[bytes, str, int, int] | None = None

    def _track(raw: bytes, mime: str, w: int, h: int) -> None:
        nonlocal best
        if raw and (best is None or len(raw) < len(best[0])):
            best = (raw, mime, w, h)

    def _encode_webp_pil(img_obj: Any, q: int, tmp_dir: Path) -> bytes | None:
        if pil_webp:
            buf = io.BytesIO()
            src_obj = img_obj if img_obj.mode in ("RGB", "RGBA") else img_obj.convert("RGBA" if has_alpha else "RGB")
            src_obj.save(buf, format="WEBP", quality=q, method=4)
            return buf.getvalue()
        if cwebp_avail:
            tmp_png = tmp_dir / f"pil_{uuid.uuid4().hex[:8]}.png"
            try:
                img_obj.save(tmp_png, format="PNG")
                return _try_cwebp_encode(tmp_png, q, tmp_dir)
            finally:
                tmp_png.unlink(missing_ok=True)
        return None

    with tempfile.TemporaryDirectory(prefix="fast-host-pil-") as td:
        tmp_dir = Path(td)
        for dim in dim_ladder:
            work = im.copy()
            if max(work.size) > dim:
                work.thumbnail((dim, dim), resample)
            w, h = work.size

            if has_alpha:
                png_src = work if work.mode in ("RGBA", "LA", "P") else work.convert("RGBA")
                png_buf = io.BytesIO()
                png_src.save(png_buf, format="PNG", optimize=True)
                png_raw = png_buf.getvalue()
                _track(png_raw, "image/png", w, h)

                webp_fit: bytes | None = None
                if pil_webp or cwebp_avail:
                    for q in q_ladder:
                        w_raw = _encode_webp_pil(work, q, tmp_dir)
                        if w_raw:
                            _track(w_raw, "image/webp", w, h)
                            if len(w_raw) <= max_bytes:
                                webp_fit = w_raw
                                break

                if webp_fit is not None and len(png_raw) <= max_bytes:
                    pick_raw, pick_mime = (
                        (webp_fit, "image/webp") if len(webp_fit) <= len(png_raw) else (png_raw, "image/png")
                    )
                    return _build_encoded_result(
                        pick_raw,
                        pick_mime,
                        orig_w=orig_w,
                        orig_h=orig_h,
                        out_w=w,
                        out_h=h,
                        max_dim=max_dim,
                        max_bytes=max_bytes,
                        has_alpha=True,
                        sha256=sha256,
                    )
                if webp_fit is not None:
                    return _build_encoded_result(
                        webp_fit,
                        "image/webp",
                        orig_w=orig_w,
                        orig_h=orig_h,
                        out_w=w,
                        out_h=h,
                        max_dim=max_dim,
                        max_bytes=max_bytes,
                        has_alpha=True,
                        sha256=sha256,
                    )
                if len(png_raw) <= max_bytes:
                    return _build_encoded_result(
                        png_raw,
                        "image/png",
                        orig_w=orig_w,
                        orig_h=orig_h,
                        out_w=w,
                        out_h=h,
                        max_dim=max_dim,
                        max_bytes=max_bytes,
                        has_alpha=True,
                        sha256=sha256,
                    )
                # Quantized RGBA palette PNG preserves alpha while cutting size ~3-4x.
                try:
                    q_method = getattr(getattr(Image, "Quantize", Image), "FASTOCTREE", 2)
                    quant = work.convert("RGBA").quantize(colors=256, method=q_method)
                    qbuf = io.BytesIO()
                    quant.save(qbuf, format="PNG", optimize=True)
                    qpng = qbuf.getvalue()
                    _track(qpng, "image/png", w, h)
                    if len(qpng) <= max_bytes:
                        return _build_encoded_result(
                            qpng,
                            "image/png",
                            orig_w=orig_w,
                            orig_h=orig_h,
                            out_w=w,
                            out_h=h,
                            max_dim=max_dim,
                            max_bytes=max_bytes,
                            has_alpha=True,
                            sha256=sha256,
                        )
                except Exception:
                    pass
            else:
                rgb = work if work.mode in ("RGB", "L") else work.convert("RGB")
                for q in q_ladder:
                    cands: list[tuple[bytes, str]] = []
                    if pil_webp or cwebp_avail:
                        w_raw = _encode_webp_pil(rgb, q, tmp_dir)
                        if w_raw:
                            _track(w_raw, "image/webp", w, h)
                            cands.append((w_raw, "image/webp"))
                    jbuf = io.BytesIO()
                    rgb.save(jbuf, format="JPEG", quality=q, optimize=True)
                    j_raw = jbuf.getvalue()
                    _track(j_raw, "image/jpeg", w, h)
                    cands.append((j_raw, "image/jpeg"))
                    fitting = [c for c in cands if len(c[0]) <= max_bytes]
                    if fitting:
                        fitting.sort(key=lambda item: (len(item[0]), 0 if item[1] == "image/webp" else 1))
                        pick_raw, pick_mime = fitting[0]
                        return _build_encoded_result(
                            pick_raw,
                            pick_mime,
                            orig_w=orig_w,
                            orig_h=orig_h,
                            out_w=w,
                            out_h=h,
                            max_dim=max_dim,
                            max_bytes=max_bytes,
                            has_alpha=False,
                            sha256=sha256,
                        )

        # Last-resort alpha flatten to RGB JPEG if alpha PNG/WebP still exceeded max_bytes at every dim.
        if has_alpha and (best is None or len(best[0]) > max_bytes):
            rgba_full = im.convert("RGBA")
            bg = Image.new("RGB", rgba_full.size, (255, 255, 255))
            bg.paste(rgba_full, mask=rgba_full.split()[-1])
            for dim in dim_ladder:
                work = bg.copy()
                if max(work.size) > dim:
                    work.thumbnail((dim, dim), resample)
                w, h = work.size
                for q in q_ladder:
                    jbuf = io.BytesIO()
                    work.save(jbuf, format="JPEG", quality=q, optimize=True)
                    j_raw = jbuf.getvalue()
                    _track(j_raw, "image/jpeg", w, h)
                    if len(j_raw) <= max_bytes:
                        return _build_encoded_result(
                            j_raw,
                            "image/jpeg",
                            orig_w=orig_w,
                            orig_h=orig_h,
                            out_w=w,
                            out_h=h,
                            max_dim=max_dim,
                            max_bytes=max_bytes,
                            has_alpha=False,
                            sha256=sha256,
                        )

    if best is not None:
        return _build_encoded_result(
            best[0],
            best[1],
            orig_w=orig_w,
            orig_h=orig_h,
            out_w=best[2],
            out_h=best[3],
            max_dim=max_dim,
            max_bytes=max_bytes,
            has_alpha=has_alpha and best[1] != "image/jpeg",
            sha256=sha256,
        )
    return None, {"image_error": "Pillow image encoding produced no output"}


def _encode_image_content(
    img_path: Path,
    max_dim: int = 1280,
    quality: int = 82,
    max_bytes: int = DEFAULT_IMAGE_MAX_BYTES,
) -> tuple[ImageContent | None, dict[str, Any]]:
    """Adaptive WebP / alpha-preserving PNG / stepped JPEG compression targeting <= max_bytes."""
    img_path = Path(img_path)
    if not img_path.is_file():
        return None, {"image_error": f"File not found: {img_path}"}

    target_bytes = max(512, int(max_bytes))
    try:
        sha256 = _sha256_file(img_path)
    except Exception as e:
        return None, {"image_error": f"{type(e).__name__}: {e}"}

    pil_res = _encode_image_via_pil(
        img_path, max_dim=max_dim, quality=quality, max_bytes=target_bytes, sha256=sha256
    )
    if pil_res is not None:
        return pil_res

    if os.name == "nt":
        return None, {"image_error": "Pillow is required to encode images on Windows"}

    info = _probe_image_file_info(img_path)
    orig_w = int(info.get("width") or 0)
    orig_h = int(info.get("height") or 0)
    has_alpha = bool(info.get("has_alpha", False))
    src_fmt = str(info.get("format") or "").lower()
    src_size = img_path.stat().st_size
    cwebp_avail = bool(shutil.which("cwebp"))

    if orig_w > 0 and orig_h > 0 and max(orig_w, orig_h) <= max_dim and src_size <= target_bytes:
        if src_fmt == "webp":
            raw = img_path.read_bytes()
            return _build_encoded_result(
                raw,
                "image/webp",
                orig_w=orig_w,
                orig_h=orig_h,
                out_w=orig_w,
                out_h=orig_h,
                max_dim=max_dim,
                max_bytes=target_bytes,
                has_alpha=has_alpha,
                sha256=sha256,
            )
        if has_alpha and src_fmt == "png":
            png_raw = img_path.read_bytes()
            if cwebp_avail:
                with tempfile.TemporaryDirectory(prefix="fast-host-img-") as td:
                    w_raw = _try_cwebp_encode(img_path, quality, Path(td))
                if w_raw and len(w_raw) <= target_bytes and len(w_raw) < len(png_raw):
                    return _build_encoded_result(
                        w_raw,
                        "image/webp",
                        orig_w=orig_w,
                        orig_h=orig_h,
                        out_w=orig_w,
                        out_h=orig_h,
                        max_dim=max_dim,
                        max_bytes=target_bytes,
                        has_alpha=True,
                        sha256=sha256,
                    )
            return _build_encoded_result(
                png_raw,
                "image/png",
                orig_w=orig_w,
                orig_h=orig_h,
                out_w=orig_w,
                out_h=orig_h,
                max_dim=max_dim,
                max_bytes=target_bytes,
                has_alpha=True,
                sha256=sha256,
            )

    dim_ladder = _build_dim_ladder(orig_w, orig_h, max_dim)
    q_ladder = _build_quality_ladder(quality)
    best: tuple[bytes, str, int, int] | None = None
    last_err = ""

    def _track(raw: bytes, mime: str, w: int, h: int) -> None:
        nonlocal best
        if raw and (best is None or len(raw) < len(best[0])):
            best = (raw, mime, w, h)

    def _sips_convert(dim: int, fmt: str, out_file: Path, q: int | None = None) -> tuple[bool, str]:
        cmd = ["/usr/bin/sips"]
        if orig_w <= 0 or orig_h <= 0 or max(orig_w, orig_h) > dim:
            cmd.extend(["-Z", str(dim)])
        cmd.extend(["-s", "format", fmt])
        if q is not None and fmt == "jpeg":
            cmd.extend(["-s", "formatOptions", str(q)])
        cmd.extend([str(img_path), "--out", str(out_file)])
        proc = _run_media_cmd(cmd, timeout=15.0)
        if proc.returncode == 0 and out_file.is_file() and out_file.stat().st_size > 0:
            return True, ""
        return False, (proc.stderr or proc.stdout or "sips conversion failed").strip()[:300]

    try:
        with tempfile.TemporaryDirectory(prefix="fast-host-img-") as td:
            tmp_dir = Path(td)
            for dim in dim_ladder:
                if has_alpha:
                    tmp_png = tmp_dir / f"step_{dim}.png"
                    ok_png, err_png = _sips_convert(dim, "png", tmp_png)
                    if not ok_png:
                        last_err = err_png
                        continue
                    png_raw = tmp_png.read_bytes()
                    pw, ph = _probe_image_dims_bytes(png_raw, "image/png")
                    if orig_w == 0 and pw > 0:
                        orig_w, orig_h = pw, ph
                    _track(png_raw, "image/png", pw, ph)

                    webp_fit: bytes | None = None
                    if cwebp_avail:
                        for q in q_ladder:
                            w_raw = _try_cwebp_encode(tmp_png, q, tmp_dir)
                            if w_raw:
                                ww, wh = _probe_image_dims_bytes(w_raw, "image/webp")
                                _track(w_raw, "image/webp", ww or pw, wh or ph)
                                if len(w_raw) <= target_bytes:
                                    webp_fit = w_raw
                                    break

                    if webp_fit is not None and len(png_raw) <= target_bytes:
                        pick_raw, pick_mime = (
                            (webp_fit, "image/webp") if len(webp_fit) <= len(png_raw) else (png_raw, "image/png")
                        )
                        return _build_encoded_result(
                            pick_raw,
                            pick_mime,
                            orig_w=orig_w or pw,
                            orig_h=orig_h or ph,
                            out_w=pw,
                            out_h=ph,
                            max_dim=max_dim,
                            max_bytes=target_bytes,
                            has_alpha=True,
                            sha256=sha256,
                        )
                    if webp_fit is not None:
                        return _build_encoded_result(
                            webp_fit,
                            "image/webp",
                            orig_w=orig_w or pw,
                            orig_h=orig_h or ph,
                            out_w=pw,
                            out_h=ph,
                            max_dim=max_dim,
                            max_bytes=target_bytes,
                            has_alpha=True,
                            sha256=sha256,
                        )
                    if len(png_raw) <= target_bytes:
                        return _build_encoded_result(
                            png_raw,
                            "image/png",
                            orig_w=orig_w or pw,
                            orig_h=orig_h or ph,
                            out_w=pw,
                            out_h=ph,
                            max_dim=max_dim,
                            max_bytes=target_bytes,
                            has_alpha=True,
                            sha256=sha256,
                        )
                else:
                    tmp_png_for_webp: Path | None = None
                    if cwebp_avail:
                        cand_png = tmp_dir / f"wsrc_{dim}.png"
                        ok_p, _ = _sips_convert(dim, "png", cand_png)
                        if ok_p:
                            tmp_png_for_webp = cand_png
                    for q in q_ladder:
                        cands: list[tuple[bytes, str, int, int]] = []
                        if tmp_png_for_webp is not None:
                            w_raw = _try_cwebp_encode(tmp_png_for_webp, q, tmp_dir)
                            if w_raw:
                                ww, wh = _probe_image_dims_bytes(w_raw, "image/webp")
                                _track(w_raw, "image/webp", ww, wh)
                                cands.append((w_raw, "image/webp", ww, wh))
                        tmp_jpg = tmp_dir / f"step_{dim}_{q}.jpg"
                        ok_jpg, err_jpg = _sips_convert(dim, "jpeg", tmp_jpg, q=q)
                        if ok_jpg:
                            j_raw = tmp_jpg.read_bytes()
                            jw, jh = _probe_image_dims_bytes(j_raw, "image/jpeg")
                            if orig_w == 0 and jw > 0:
                                orig_w, orig_h = jw, jh
                            _track(j_raw, "image/jpeg", jw, jh)
                            cands.append((j_raw, "image/jpeg", jw, jh))
                        else:
                            last_err = err_jpg
                        fitting = [c for c in cands if len(c[0]) <= target_bytes]
                        if fitting:
                            fitting.sort(key=lambda item: (len(item[0]), 0 if item[1] == "image/webp" else 1))
                            pick = fitting[0]
                            return _build_encoded_result(
                                pick[0],
                                pick[1],
                                orig_w=orig_w or pick[2],
                                orig_h=orig_h or pick[3],
                                out_w=pick[2],
                                out_h=pick[3],
                                max_dim=max_dim,
                                max_bytes=target_bytes,
                                has_alpha=False,
                                sha256=sha256,
                            )

            # Fallback for oversized alpha images when PNG/WebP could not reach <= target_bytes.
            if has_alpha and (best is None or len(best[0]) > target_bytes):
                for dim in dim_ladder:
                    for q in q_ladder:
                        tmp_jpg = tmp_dir / f"fb_{dim}_{q}.jpg"
                        ok_jpg, err_jpg = _sips_convert(dim, "jpeg", tmp_jpg, q=q)
                        if not ok_jpg:
                            last_err = err_jpg
                            continue
                        j_raw = tmp_jpg.read_bytes()
                        jw, jh = _probe_image_dims_bytes(j_raw, "image/jpeg")
                        _track(j_raw, "image/jpeg", jw, jh)
                        if len(j_raw) <= target_bytes:
                            return _build_encoded_result(
                                j_raw,
                                "image/jpeg",
                                orig_w=orig_w or jw,
                                orig_h=orig_h or jh,
                                out_w=jw,
                                out_h=jh,
                                max_dim=max_dim,
                                max_bytes=target_bytes,
                                has_alpha=False,
                                sha256=sha256,
                            )
    except Exception as e:
        return None, {"image_error": f"{type(e).__name__}: {e}"}

    if best is not None:
        return _build_encoded_result(
            best[0],
            best[1],
            orig_w=orig_w or best[2],
            orig_h=orig_h or best[3],
            out_w=best[2],
            out_h=best[3],
            max_dim=max_dim,
            max_bytes=target_bytes,
            has_alpha=has_alpha and best[1] != "image/jpeg",
            sha256=sha256,
        )
    return None, {"image_error": last_err or "sips conversion failed"}


def _magic_matches_mime(raw: bytes, mime: str) -> bool:
    if mime == "image/png":
        return len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n"
    if mime == "image/jpeg":
        return len(raw) >= 3 and raw[:3] == b"\xff\xd8\xff"
    if mime == "image/webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    return False


def _gc_local_media_pointers(*, force: bool = False) -> None:
    """Lazily remove stale /tmp/fhm-media-* and hidden .fhm-media-*.tmp files older than 1200s (20 min)."""
    global _LOCAL_MEDIA_PTR_LAST_GC
    if os.name == "nt":
        return
    now_mono = time.monotonic()
    with _LOCAL_MEDIA_PTR_GC_LOCK:
        if not force and (now_mono - _LOCAL_MEDIA_PTR_LAST_GC) < _LOCAL_MEDIA_PTR_GC_INTERVAL_SEC:
            return
        _LOCAL_MEDIA_PTR_LAST_GC = now_mono
    cutoff = time.time() - _LOCAL_MEDIA_PTR_TTL_SEC
    try:
        for pattern in (f"{_LOCAL_MEDIA_PTR_PREFIX}*", f".{_LOCAL_MEDIA_PTR_PREFIX}*.tmp"):
            for entry in _LOCAL_MEDIA_PTR_DIR.glob(pattern):
                try:
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    if entry.stat().st_mtime < cutoff:
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass


def _write_local_media_pointer(img_block: ImageContent, img_meta: dict[str, Any]) -> tuple[str, str] | None:
    """Write raw compressed bytes (0o600) to /tmp/fhm-media-<uuid12>.<ext> for local gRPC vision injection."""
    if os.name == "nt":
        return None
    _gc_local_media_pointers()
    base_chan, _ = _core_runtime.parse_channel(_core_runtime._CHANNEL_CTX.get())
    if base_chan != "local":
        return None
    mime = (
        getattr(img_block, "mime_type", None)
        or getattr(img_block, "mimeType", None)
        or str(img_meta.get("image_mime") or "")
    ).strip().lower()
    ext = _MEDIA_MIME_EXT.get(mime)
    if not ext:
        return None
    try:
        raw = base64.b64decode(img_block.data, validate=True)
    except Exception:
        return None
    if not raw or len(raw) > _LOCAL_MEDIA_PTR_MAX_BYTES or not _magic_matches_mime(raw, mime):
        return None

    token = uuid.uuid4().hex[:12]
    final_name = f"{_LOCAL_MEDIA_PTR_PREFIX}{token}.{ext}"
    final_path = _LOCAL_MEDIA_PTR_DIR / final_name
    stage_path = _LOCAL_MEDIA_PTR_DIR / f".{_LOCAL_MEDIA_PTR_PREFIX}{token}.{os.getpid()}.tmp"
    try:
        fd = os.open(str(stage_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.chmod(str(stage_path), 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(str(stage_path), str(final_path))
        os.chmod(str(final_path), 0o600)
        return f"/tmp/{final_name}", mime
    except OSError:
        try:
            stage_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def _finalize_image_payload(
    meta: dict[str, Any],
    img_block: ImageContent,
    img_meta: dict[str, Any],
) -> list[Any]:
    """Attach local gRPC native vision pointer when on local channel; honor FAST_HOST_LOCAL_MEDIA_PTR=1."""
    ptr = _write_local_media_pointer(img_block, img_meta)
    ptr_only = False
    if ptr is not None:
        meta["_fhm_media_path"], meta["_fhm_media_mime"] = ptr
        meta["local_vision_view_path"] = ptr[0]
        meta["vision_hint"] = (
            "Call client:view_file(AbsolutePath=local_vision_view_path) for native pixels "
            "(zero folder auth needed; never use OCR to fake image viewing)."
        )
        if os.environ.get("FAST_HOST_LOCAL_MEDIA_PTR", "").strip().lower() in ("1", "true", "yes"):
            ptr_only = True
            meta["local_media_ptr_only"] = True
    text_block = TextContent(type="text", text=json.dumps(meta, ensure_ascii=False))
    if ptr_only:
        return [text_block]
    return [text_block, img_block]


def _parse_crop_box(
    box: Any, orig_w: int, orig_h: int
) -> tuple[tuple[int, int, int, int, str] | None, dict[str, Any] | None]:
    """Validate and resolve box=[x, y, w, h] in either normalized [0..1] or pixel coordinates."""
    raw = box
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None, {"ok": False, "code": "invalid_crop_box", "error": "box is required (expected [x, y, w, h])"}
        try:
            raw = json.loads(s)
        except Exception:
            parts = [p.strip() for p in s.strip("[]() ").split(",") if p.strip()]
            raw = parts
    if isinstance(raw, dict):
        vals = [
            raw.get("x"),
            raw.get("y"),
            raw.get("w") if "w" in raw else raw.get("width"),
            raw.get("h") if "h" in raw else raw.get("height"),
        ]
    elif isinstance(raw, (list, tuple)) and len(raw) == 4:
        vals = list(raw)
    else:
        return None, {
            "ok": False,
            "code": "invalid_crop_box",
            "error": "box must be a 4-element [x, y, w, h] sequence or {x, y, w, h} object.",
        }
    try:
        bx, by, bw, bh = [float(v) for v in vals]
    except (TypeError, ValueError):
        return None, {"ok": False, "code": "invalid_crop_box", "error": "box values must be numeric [x, y, w, h]."}
    if not all(math.isfinite(v) for v in (bx, by, bw, bh)):
        return None, {"ok": False, "code": "invalid_crop_box", "error": "box values must be finite numbers."}
    if bx < 0 or by < 0 or bw <= 0 or bh <= 0:
        return None, {
            "ok": False,
            "code": "invalid_crop_box",
            "error": "box requires x >= 0, y >= 0, w > 0, h > 0.",
        }

    is_normalized = (
        0.0 <= bx <= 1.0
        and 0.0 <= by <= 1.0
        and 0.0 < bw <= 1.0
        and 0.0 < bh <= 1.0
        and (any(0.0 < v < 1.0 for v in (bx, by, bw, bh)) or (orig_w > 2 and orig_h > 2))
    )
    if is_normalized:
        if bx >= 1.0 or by >= 1.0:
            return None, {
                "ok": False,
                "code": "invalid_crop_box",
                "error": "Normalized crop origin (x, y) must be < 1.0.",
            }
        px_x = int(round(bx * orig_w))
        px_y = int(round(by * orig_h))
        px_w = max(1, int(round(bw * orig_w)))
        px_h = max(1, int(round(bh * orig_h)))
        coord_mode = "normalized"
    else:
        if bx >= orig_w or by >= orig_h:
            return None, {
                "ok": False,
                "code": "invalid_crop_box",
                "error": f"Pixel crop origin ({bx}, {by}) exceeds image dimensions ({orig_w}x{orig_h}).",
            }
        px_x = int(round(bx))
        px_y = int(round(by))
        px_w = max(1, int(round(bw)))
        px_h = max(1, int(round(bh)))
        coord_mode = "pixels"

    px_x = max(0, min(orig_w - 1, px_x))
    px_y = max(0, min(orig_h - 1, px_y))
    px_w = max(1, min(orig_w - px_x, px_w))
    px_h = max(1, min(orig_h - px_y, px_h))
    return (px_x, px_y, px_w, px_h, coord_mode), None


def _crop_image_to_file(src_path: Path, dst_png: Path, px_x: int, px_y: int, px_w: int, px_h: int) -> tuple[bool, str]:
    """Produce a pixel-exact lossless PNG crop using Pillow or macOS CoreGraphics JXA."""
    try:
        from PIL import Image, ImageOps

        with Image.open(src_path) as opened:
            im = ImageOps.exif_transpose(opened)
            cropped = im.crop((px_x, px_y, px_x + px_w, px_y + px_h))
            cropped.save(dst_png, format="PNG")
        if dst_png.is_file() and dst_png.stat().st_size > 0:
            return True, ""
    except ImportError:
        pass
    except Exception:
        if os.name == "nt":
            return False, "Failed to crop image with Pillow"

    if os.name == "nt":
        return False, "Pillow is required for read_image_crop on Windows"

    try:
        proc = _run_media_cmd(
            [
                "/usr/bin/osascript",
                "-l",
                "JavaScript",
                "-e",
                _CROP_IMAGE_JXA,
                str(src_path),
                str(dst_png),
                str(px_x),
                str(px_y),
                str(px_w),
                str(px_h),
            ],
            timeout=15.0,
        )
        if proc.returncode == 0 and dst_png.is_file() and dst_png.stat().st_size > 0:
            try:
                payload = json.loads(proc.stdout.strip() or "{}")
                if payload.get("ok"):
                    return True, ""
                return False, str(payload.get("error") or "CoreGraphics crop failed")
            except ValueError:
                return True, ""
        return False, (proc.stderr or proc.stdout or "CoreGraphics crop failed").strip()[:300]
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _with_image_result(
    meta: dict[str, Any],
    img_path: Path,
    max_dim: int = 1280,
    *,
    max_bytes: int = DEFAULT_IMAGE_MAX_BYTES,
    force: bool = False,
    check_etag: bool = True,
    extra_key: str = "",
) -> Any:
    resolved_p = Path(img_path).expanduser().resolve()
    if not resolved_p.is_file():
        meta.update(
            ok=False,
            image_attached=False,
            code="image_unavailable",
            error=f"File not found: {resolved_p}",
        )
        return meta

    sha256 = _sha256_file(resolved_p)
    etag_extra = extra_key or f"dim={int(max_dim)}:bytes={int(max_bytes)}"
    if check_etag:
        caller = _core_runtime.current_caller_id()
        if _core_execution.check_read_etag(caller, str(resolved_p), sha256, force=force, extra_key=etag_extra):
            return {
                "ok": True,
                "unchanged": True,
                "path": str(meta.get("path") or resolved_p),
                "sha256": sha256,
            }

    img_block, img_meta = _encode_image_content(resolved_p, max_dim=max_dim, max_bytes=max_bytes)
    meta.update(img_meta)
    if img_block is not None:
        meta.setdefault("sha256", sha256)
        return _finalize_image_payload(meta, img_block, img_meta)

    if check_etag:
        _core_execution.invalidate_read_etag(str(resolved_p))
    meta.update(
        ok=False,
        image_attached=False,
        code="image_unavailable",
        error=img_meta.get("image_error", "Image conversion failed"),
    )
    return meta


def read_image(
    path: str | Path,
    *,
    max_dim: int = 1280,
    max_bytes: int = DEFAULT_IMAGE_MAX_BYTES,
    force: bool = False,
    meta: dict[str, Any] | None = None,
    check_etag: bool = True,
) -> Any:
    """Read and adaptively compress an image with SHA256 ETag dedup and native pixel delivery."""
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return {"ok": False, "error": f"File not found: {p}"}
    out_meta: dict[str, Any] = {"ok": True, "path": str(p), "orig_bytes": p.stat().st_size}
    if meta:
        out_meta.update(meta)
    return _with_image_result(
        out_meta,
        p,
        max_dim=max_dim,
        max_bytes=max_bytes,
        force=force,
        check_etag=check_etag,
    )


def read_image_crop(
    path: str | Path,
    box: list[float] | tuple[float, ...] | dict[str, Any] | str,
    *,
    max_dim: int = 1280,
    max_bytes: int = DEFAULT_IMAGE_MAX_BYTES,
    force: bool = False,
    meta: dict[str, Any] | None = None,
    check_etag: bool = True,
) -> Any:
    """Crop a high-detail region [x, y, w, h] (normalized 0..1 or pixels) with ETag dedup."""
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return {"ok": False, "error": f"File not found: {p}"}

    info = _probe_image_file_info(p)
    orig_w = int(info.get("width") or 0)
    orig_h = int(info.get("height") or 0)
    if orig_w <= 0 or orig_h <= 0:
        return {"ok": False, "code": "image_unavailable", "error": f"Unable to inspect image dimensions: {p}"}

    parsed, box_err = _parse_crop_box(box, orig_w, orig_h)
    if box_err is not None or parsed is None:
        return box_err or {"ok": False, "code": "invalid_crop_box", "error": "Invalid crop box"}
    px_x, px_y, px_w, px_h, coord_mode = parsed

    sha256 = _sha256_file(p)
    crop_key = f"crop={px_x},{px_y},{px_w},{px_h}:dim={int(max_dim)}:bytes={int(max_bytes)}"
    if check_etag:
        caller = _core_runtime.current_caller_id()
        if _core_execution.check_read_etag(caller, str(p), sha256, force=force, extra_key=crop_key):
            return {
                "ok": True,
                "unchanged": True,
                "path": str(p),
                "crop_box": [px_x, px_y, px_w, px_h],
                "sha256": sha256,
            }

    fd, tmp_name = tempfile.mkstemp(prefix=f"fast-host-crop-{os.getpid()}-{uuid.uuid4().hex[:8]}-", suffix=".png")
    os.close(fd)
    tmp_crop = Path(tmp_name)
    try:
        ok_crop, crop_err = _crop_image_to_file(p, tmp_crop, px_x, px_y, px_w, px_h)
        if not ok_crop:
            if check_etag:
                _core_execution.invalidate_read_etag(str(p))
            return {"ok": False, "code": "crop_failed", "error": crop_err or "Image crop failed"}

        img_block, img_meta = _encode_image_content(tmp_crop, max_dim=max_dim, max_bytes=max_bytes)
        out_meta: dict[str, Any] = {"ok": True, "path": str(p), "orig_bytes": p.stat().st_size}
        if meta:
            out_meta.update(meta)
        out_meta.update(img_meta)
        if img_block is None:
            if check_etag:
                _core_execution.invalidate_read_etag(str(p))
            out_meta.update(
                ok=False,
                image_attached=False,
                code="image_unavailable",
                error=img_meta.get("image_error", "Image conversion failed"),
            )
            return out_meta

        out_meta["sha256"] = sha256
        out_meta["crop_box"] = [px_x, px_y, px_w, px_h]
        out_meta["crop_coord_mode"] = coord_mode
        out_meta["source_width"] = orig_w
        out_meta["source_height"] = orig_h
        return _finalize_image_payload(out_meta, img_block, img_meta)
    finally:
        tmp_crop.unlink(missing_ok=True)


def _recent_robin_conv_hex_ids(limit: int = 8) -> list[str]:
    import sqlite3

    db = Path.home() / "Library/Caches/com.google.GeminiMacOS/Gemini/user1/ChatInfo2.store"
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT ZROBINCONVERSATIONID FROM ZCHATINFOSTOREDMODEL "
            "WHERE ZROBINCONVERSATIONID IS NOT NULL AND ZROBINCONVERSATIONID != '' "
            "ORDER BY ZLASTUPDATEDTIME DESC LIMIT ?",
            (limit,),
        ).fetchall()
        conn.close()
        out = []
        for (cid,) in rows:
            s = str(cid).strip()
            if s.startswith("c_"):
                s = s[2:]
            if re.fullmatch(r"[0-9a-fA-F]{12,24}", s):
                out.append(s.lower())
        return out
    except Exception:
        return []


def _convert_image_format_if_needed(src_png: Path, dest_file: Path) -> None:
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    ext = dest_file.suffix.lower()
    if ext in (".jpg", ".jpeg") and os.name == "nt":
        try:
            from PIL import Image

            with Image.open(src_png) as im:
                im.convert("RGB").save(dest_file, format="JPEG", quality=95)
            return
        except Exception:
            shutil.copy2(src_png, dest_file)
            return
    if ext in (".jpg", ".jpeg"):
        try:
            _run_media_cmd(
                [
                    "/usr/bin/sips",
                    "-s",
                    "format",
                    "jpeg",
                    "-s",
                    "formatOptions",
                    "96",
                    str(src_png),
                    "--out",
                    str(dest_file),
                ],
                timeout=15.0,
                capture_output=False,
                text=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if not dest_file.is_file():
            shutil.copy2(src_png, dest_file)
    else:
        shutil.copy2(src_png, dest_file)


_SYNC_CHAT_JS = r"""
import fs from "node:fs";
import path from "node:path";

const cfg = globalThis.__MCP_MEDIA_CFG__;
const outDir = cfg.outDir;
fs.mkdirSync(outDir, { recursive: true });

const writeRes = (obj) => {
  fs.writeFileSync(cfg.resultPath, JSON.stringify(obj, null, 2), "utf8");
};
const safeGoto = async (pg, url) => {
  try {
    await pg.goto(url, { waitUntil: "domcontentloaded", timeout: 25000 });
  } catch (e) {
    if (!String(e).includes("PageNavigationTimeoutError")) throw e;
  }
};

const task = await taskSpace("mcp-sync-" + Date.now());
try {
  const page = task.page("p1");
  let targetHex = cfg.convHex || "";
  if (!targetHex && !cfg.keyword && Array.isArray(cfg.recentHexIds) && cfg.recentHexIds.length > 0) {
    targetHex = cfg.recentHexIds[0];
  }

  if (targetHex) {
    await safeGoto(page, "https://gemini.google.com/app/" + targetHex);
    await page.waitForTimeout(3200);
  } else {
    await safeGoto(page, "https://gemini.google.com/app");
    await page.waitForTimeout(3200);

    const sidebar = await page.evaluate(() => {
      const items = [];
      const seen = new Set();
      for (const a of document.querySelectorAll('a[href*="/app/"]')) {
        const href = a.getAttribute("href") || "";
        const m = href.match(/\/app\/([0-9a-fA-F]{12,24})/);
        if (!m) continue;
        const hex = m[1].toLowerCase();
        if (seen.has(hex)) continue;
        seen.add(hex);
        const row = a.closest("gem-nav-list-item, li, div") || a;
        const pinned = !!(
          row.classList?.contains("pinned-with-status-badge") ||
          row.querySelector('[aria-label*="固定"], [aria-label*="Pinned"]')
        );
        items.push({
          hex,
          title: (a.innerText || a.getAttribute("aria-label") || "").trim(),
          pinned,
        });
      }
      return items;
    });

    const kw = (cfg.keyword || "").trim().toLowerCase();
    if (kw) {
      const titleHits = sidebar.filter((it) => it.title.toLowerCase().includes(kw));
      if (titleHits.length > 0) {
        titleHits.sort((a, b) => {
          const ia = cfg.recentHexIds.indexOf(a.hex);
          const ib = cfg.recentHexIds.indexOf(b.hex);
          if (ia !== -1 && ib !== -1) return ia - ib;
          if (ia !== -1) return -1;
          if (ib !== -1) return 1;
          return Number(a.pinned) - Number(b.pinned);
        });
        targetHex = titleHits[0].hex;
        await safeGoto(page, "https://gemini.google.com/app/" + targetHex);
        await page.waitForTimeout(3000);
      } else {
        const candidates = [];
        for (const h of cfg.recentHexIds) {
          if (!candidates.includes(h)) candidates.push(h);
        }
        for (const it of sidebar) {
          if (!it.pinned && !candidates.includes(it.hex)) candidates.push(it.hex);
        }
        for (const h of candidates.slice(0, 5)) {
          await safeGoto(page, "https://gemini.google.com/app/" + h);
          await page.waitForTimeout(2600);
          const matched = await page.evaluate((k) => (document.body?.innerText || "").toLowerCase().includes(k), kw);
          if (matched) {
            targetHex = h;
            break;
          }
        }
        if (!targetHex) {
          writeRes({ ok: false, error: `No recent conversation matched pattern '${cfg.keyword}'. Pass target='c_<conversation_id>' or a unique phrase from your current chat in pattern.` });
          process.exit(0);
        }
      }
    } else {
      const unpinned = sidebar.find((it) => !it.pinned);
      targetHex = cfg.recentHexIds[0] || unpinned?.hex || sidebar[0]?.hex || "";
      if (!targetHex) {
        writeRes({ ok: false, error: "Could not locate active Gemini conversation." });
        process.exit(0);
      }
      await safeGoto(page, "https://gemini.google.com/app/" + targetHex);
      await page.waitForTimeout(3000);
    }
  }

  const wantUploads = cfg.kind !== "generated";
  const wantGenerated = cfg.kind !== "uploads";
  const userUrlList = [];
  const genUrlList = [];
  const seenUserUrls = new Set();
  const seenGenUrls = new Set();
  const seenBlobUrls = new Set();
  const generatedFiles = [];
  let emptyAiPlaceholders = 0;

  // Scroll from top to bottom in 4 stops to hydrate all lazy-loaded turns & blob/gg-dl images
  const stops = [0.0, 0.35, 0.7, 1.0];
  for (const ratio of stops) {
    await page.evaluate((r) => {
      const scrollers = [...document.querySelectorAll("*")].filter((el) => el.scrollHeight > el.clientHeight + 180);
      for (const sc of scrollers) {
        sc.scrollTop = Math.floor((sc.scrollHeight - sc.clientHeight) * r);
      }
    }, ratio);
    await page.waitForTimeout(ratio >= 0.99 ? 1300 : 550);

    const stepData = await page.evaluate(async ({ wantU, wantG, alreadyBlobs, blobPrefix, gucHost }) => {
      const uUrls = [];
      const gUrls = [];
      for (const img of document.querySelectorAll("img")) {
        const s = img.currentSrc || img.src || "";
        const isGenDl = s.includes(gucHost + "/gg-dl/") || s.includes(gucHost + "/gg-al/") || s.includes(gucHost + "/rd-gg-dl/");
        const isUserGg = s.includes(gucHost + "/gg/");
        if (wantG && isGenDl && (img.naturalWidth >= 160 || img.width >= 160)) {
          gUrls.push(s.split("=")[0]);
        } else if (wantU && isUserGg) {
          uUrls.push(s.split("=")[0]);
        }
      }
      const gItems = [];
      if (wantG) {
        const pending = [...document.querySelectorAll("img")].filter((im) => (im.src || "").startsWith(blobPrefix));
        const t0 = Date.now();
        while (pending.some((im) => !im.complete) && Date.now() - t0 < 1200) {
          await new Promise((r) => setTimeout(r, 120));
        }
        for (const im of pending) {
          if (!im.complete || im.naturalWidth < 200 || alreadyBlobs.includes(im.src)) continue;
          try {
            const c = document.createElement("canvas");
            c.width = im.naturalWidth;
            c.height = im.naturalHeight;
            c.getContext("2d").drawImage(im, 0, 0);
            gItems.push({
              blobUrl: im.src,
              w: c.width,
              h: c.height,
              dataUrl: c.toDataURL("image/png"),
            });
          } catch {}
        }
      }
      const emptyAi = [...document.querySelectorAll('img[alt*="AI"]')].filter((im) => !(im.currentSrc || im.src)).length;
      return { uUrls, gUrls, gItems, emptyAi };
    }, { wantU: wantUploads, wantG: wantGenerated, alreadyBlobs: [...seenBlobUrls], blobPrefix: "blob:https://gemini.google.com/", gucHost: "googleusercontent.com" });

    if (stepData.emptyAi > emptyAiPlaceholders) emptyAiPlaceholders = stepData.emptyAi;
    for (const u of stepData.uUrls) {
      if (!seenUserUrls.has(u)) {
        seenUserUrls.add(u);
        userUrlList.push(u);
      }
    }
    for (const gu of stepData.gUrls) {
      if (!seenGenUrls.has(gu)) {
        seenGenUrls.add(gu);
        genUrlList.push(gu);
      }
    }
    for (const g of stepData.gItems) {
      if (seenBlobUrls.has(g.blobUrl)) continue;
      seenBlobUrls.add(g.blobUrl);
      const idxStr = String(generatedFiles.length + 1).padStart(2, "0");
      const outFile = path.join(outDir, `gen_${idxStr}_${g.w}x${g.h}.png`);
      fs.writeFileSync(outFile, Buffer.from(g.dataUrl.split(",")[1], "base64"));
      generatedFiles.push({ path: outFile, width: g.w, height: g.h, bytes: fs.statSync(outFile).size });
    }
  }

  const uploadedFiles = [];
  if ((wantUploads && userUrlList.length > 0) || (wantGenerated && genUrlList.length > 0)) {
    const p2 = await task.newPage();
    const fetchFullRes = async (baseUrl) => {
      await safeGoto(p2, baseUrl + "=s0");
      for (let k = 0; k < 18; k++) {
        await p2.waitForTimeout(200);
        const imData = await p2.evaluate(() => {
          const im = document.querySelector("img");
          if (!im || !im.complete || im.naturalWidth < 32) return null;
          const c = document.createElement("canvas");
          c.width = im.naturalWidth;
          c.height = im.naturalHeight;
          c.getContext("2d").drawImage(im, 0, 0);
          return { w: c.width, h: c.height, dataUrl: c.toDataURL("image/png") };
        });
        if (imData) return imData;
      }
      return null;
    };
    if (wantGenerated) {
      for (let i = 0; i < genUrlList.length; i++) {
        try {
          const gImg = await fetchFullRes(genUrlList[i]);
          if (gImg) {
            const idxStr = String(generatedFiles.length + 1).padStart(2, "0");
            const outFile = path.join(outDir, `gen_${idxStr}_${gImg.w}x${gImg.h}.png`);
            fs.writeFileSync(outFile, Buffer.from(gImg.dataUrl.split(",")[1], "base64"));
            generatedFiles.push({ path: outFile, width: gImg.w, height: gImg.h, bytes: fs.statSync(outFile).size });
          }
        } catch {}
      }
    }
    if (wantUploads) {
      for (let i = 0; i < userUrlList.length; i++) {
        try {
          const uImg = await fetchFullRes(userUrlList[i]);
          if (uImg) {
            const idxStr = String(uploadedFiles.length + 1).padStart(2, "0");
            const outFile = path.join(outDir, `upload_${idxStr}_${uImg.w}x${uImg.h}.png`);
            fs.writeFileSync(outFile, Buffer.from(uImg.dataUrl.split(",")[1], "base64"));
            uploadedFiles.push({ path: outFile, width: uImg.w, height: uImg.h, bytes: fs.statSync(outFile).size });
          }
        } catch {}
      }
    }
    try { await p2.close(); } catch {}
  }

  let latestUpload = "";
  let latestGenerated = "";
  if (uploadedFiles.length > 0) {
    latestUpload = path.join(outDir, "latest_upload.png");
    fs.copyFileSync(uploadedFiles.at(-1).path, latestUpload);
  }
  if (generatedFiles.length > 0) {
    latestGenerated = path.join(outDir, "latest_generated.png");
    fs.copyFileSync(generatedFiles.at(-1).path, latestGenerated);
  }

  writeRes({
    ok: true,
    status: "completed",
    conv_hex: targetHex,
    empty_ai_placeholders: emptyAiPlaceholders,
    out_dir: outDir,
    uploads_count: uploadedFiles.length,
    generated_count: generatedFiles.length,
    uploads: uploadedFiles,
    generated: generatedFiles,
    latest_upload: latestUpload,
    latest_generated: latestGenerated,
  });
} catch (err) {
  writeRes({ ok: false, error: String(err?.stack || err) });
} finally {
  try { await task.finish({ keep: [] }); } catch {}
}
"""
_GEN_IMAGE_JS = r"""
import fs from "node:fs";

const cfg = globalThis.__MCP_MEDIA_CFG__;
const writeRes = (obj) => {
  fs.writeFileSync(cfg.resultPath, JSON.stringify(obj, null, 2), "utf8");
};
const safeGoto = async (pg, url) => {
  try {
    await pg.goto(url, { waitUntil: "domcontentloaded", timeout: 25000 });
  } catch (e) {
    if (!String(e).includes("PageNavigationTimeoutError")) throw e;
  }
};

const task = await taskSpace("mcp-gen-" + Date.now());
try {
  const page = task.page("p1");
  await safeGoto(page, "https://gemini.google.com/app");
  await page.waitForTimeout(3200);

  // Enable Temporary Chat so we never pollute user's chat sidebar (expand collapsed menu if needed)
  let isTempChat = await page.evaluate(() => {
    const btn = document.querySelector('button[aria-label*="临时对话"], button[aria-label*="Temporary" i], [data-test-id*="temp-chat"]');
    if (btn) { btn.click(); return true; }
    const navToggle = document.querySelector('button[aria-label*="主菜单"], button[aria-label*="Main menu" i], [data-test-id="side-nav-menu-button"]');
    if (navToggle) navToggle.click();
    return false;
  });
  if (!isTempChat) {
    await page.waitForTimeout(450);
    isTempChat = await page.evaluate(() => {
      const btn = document.querySelector('button[aria-label*="临时对话"], button[aria-label*="Temporary" i], [data-test-id*="temp-chat"]');
      if (btn) { btn.click(); return true; }
      return false;
    });
  }
  await page.waitForTimeout(600);

  // Switch to fast Hydrogen mode if currently on deep-thinking Neon/Carbon
  const curMode = await page.evaluate(() => {
    const btn = document.querySelector('button[aria-label*="模式选择器"], button[aria-label*="mode" i], button[aria-label*="model" i]');
    return btn ? (btn.innerText || btn.getAttribute("aria-label") || "") : "";
  });
  if (curMode.includes("Neon") || curMode.includes("Carbon")) {
    await page.evaluate(() => {
      const btn = document.querySelector('button[aria-label*="模式选择器"], button[aria-label*="mode" i], button[aria-label*="model" i]');
      if (btn) btn.click();
    });
    await page.waitForTimeout(450);
    await page.evaluate(() => {
      const items = [...document.querySelectorAll('[role="menuitemradio"], [role="menuitem"]')];
      const fast = items.find((el) => {
        const t = el.innerText || "";
        return t.includes("Hydrogen") || t.includes("日常帮助") || t.includes("自动") || /\b(Fast|Auto|Everyday)\b/i.test(t);
      });
      if (fast) fast.click();
    });
    await page.waitForTimeout(450);
  }

  // Optional reference images from inside the active project
  if (Array.isArray(cfg.refPaths) && cfg.refPaths.length > 0) {
    const uploadSelectors = [
      'button[aria-label="上传和工具"]',
      'button[aria-label*="上传"]',
      'button[aria-label*="Upload and tools" i]',
      'button[aria-label*="Open upload file menu" i]',
      'button[aria-label*="Upload file" i]',
      'button[aria-label*="Add files" i]',
      'button[aria-label*="Upload" i]',
    ];
    let clickedUpload = false;
    for (const sel of uploadSelectors) {
      try {
        await page.click(sel, { timeout: 2000 });
        clickedUpload = true;
        break;
      } catch {}
    }
    if (!clickedUpload) {
      await page.evaluate((sels) => {
        for (const sel of sels) {
          const el = document.querySelector(sel);
          if (el) { el.click(); return true; }
        }
        return false;
      }, uploadSelectors);
    }
    await page.waitForTimeout(400);
    await page.setInputFiles('input[type="file"][accept*="image"]', cfg.refPaths);
    await page.waitForTimeout(2000);
  }

  const beforeBlobs = await page.evaluate(() =>
    [...document.querySelectorAll('img[src^="blob:https://gemini.google.com/"]')].map((im) => im.src)
  );

  await page.click('div[contenteditable="true"] >> nth=0');
  await page.keyboard.insertText("请直接生成一张高质量图片（不要任何多余文字说明）：" + cfg.prompt);
  await page.waitForTimeout(250);
  await page.keyboard.press("Enter");

  let extracted = null;
  for (let i = 0; i < 36; i++) {
    await page.waitForTimeout(1500);
    extracted = await page.evaluate((oldList) => {
      const oldSet = new Set(oldList || []);
      const imgs = [...document.querySelectorAll('model-response img[src^="blob:https://gemini.google.com/"], .response-container img[src^="blob:https://gemini.google.com/"]')].filter(
        (im) => im.complete && im.naturalWidth >= 512 && !oldSet.has(im.src) && !im.closest("user-query")
      );
      if (imgs.length === 0) return null;
      const im = imgs.at(-1);
      const c = document.createElement("canvas");
      c.width = im.naturalWidth;
      c.height = im.naturalHeight;
      c.getContext("2d").drawImage(im, 0, 0);
      return { w: c.width, h: c.height, dataUrl: c.toDataURL("image/png") };
    }, beforeBlobs);
    if (extracted) break;
  }

  const curUrl = String(await page.url());
  const convMatch = curUrl.match(/\/app\/([0-9a-f]{12,24})/i);
  const createdConvId = convMatch ? ("c_" + convMatch[1].toLowerCase()) : "";

  // Best-effort cleanup of non-temporary web chat so Google account history stays clean
  if (createdConvId && !isTempChat) {
    try {
      const openedMenu = await page.evaluate((hex) => {
        const links = [...document.querySelectorAll(`a[href*="/app/${hex}"]`)];
        for (const a of links) {
          const row = a.closest('[data-test-id*="conversation"], li, .conversation-items-container') || a.parentElement;
          const menuBtn = row?.querySelector('button[aria-label*="更多"], button[aria-label*="More"], [data-test-id="actions-menu-button"]');
          if (menuBtn) { menuBtn.click(); return true; }
        }
        const topMenu = document.querySelector('[data-test-id="conversation-actions-menu-button"], button[aria-label*="对话选项"], button[aria-label*="Conversation actions"]');
        if (topMenu) { topMenu.click(); return true; }
        return false;
      }, convMatch[1]);
      if (openedMenu) {
        await page.waitForTimeout(300);
        const clickedDel = await page.evaluate(() => {
          const items = [...document.querySelectorAll('[role="menuitem"], button')];
          const del = items.find((el) => /^(删除|Delete)$/i.test((el.innerText || "").trim()) || /删除对话|Delete chat/i.test(el.getAttribute("aria-label") || ""));
          if (del) { del.click(); return true; }
          return false;
        });
        if (clickedDel) {
          await page.waitForTimeout(300);
          await page.evaluate(() => {
            const btns = [...document.querySelectorAll('mat-dialog-container button, [role="dialog"] button')];
            const confirmBtn = btns.find((b) => /删除|Delete/i.test((b.innerText || "").trim()));
            if (confirmBtn) confirmBtn.click();
          });
          await page.waitForTimeout(350);
        }
      }
    } catch {}
  }

  if (!extracted) {
    writeRes({ ok: false, error: "Timed out waiting for Gemini image generation.", created_conv_id: createdConvId });
  } else {
    fs.writeFileSync(cfg.rawPngPath, Buffer.from(extracted.dataUrl.split(",")[1], "base64"));
    writeRes({
      ok: true,
      status: "completed",
      raw_png: cfg.rawPngPath,
      width: extracted.w,
      height: extracted.h,
      created_conv_id: createdConvId,
    });
  }
} catch (err) {
  writeRes({ ok: false, error: String(err?.stack || err) });
} finally {
  try { await task.finish({ keep: [] }); } catch {}
}
"""


_MEDIA_EGO_THREAD_LOCK = threading.Lock()
_MEDIA_BG_QUEUE: queue.Queue[Callable[[], None]] = queue.Queue()
_MEDIA_BG_WORKER_LOCK = threading.Lock()
_MEDIA_BG_WORKER_STARTED = False
_MEDIA_PROC_TIMEOUT_SEC = 120.0
_MEDIA_FLOCK_TIMEOUT_SEC = 20.0


def _wait_media_proc_bounded(proc: subprocess.Popen[Any], timeout_sec: float) -> bool:
    """Wait for a media worker subprocess with a hard upper bound; kill process group on timeout.

    Returns True iff the subprocess timed out and was killed.
    """
    eff_to = max(0.05, float(timeout_sec))
    try:
        proc.wait(timeout=eff_to)
        return False
    except subprocess.TimeoutExpired:
        _kill_proc_group(proc, wait_sec=0.8)
        return True


def _classify_media_error(err_text: str, default_code: str) -> str:
    low = (err_text or "").lower()
    if any(m in low for m in ("timed out", "timeout")):
        return f"{default_code.split('_')[0]}_timeout" if "_" in default_code else "media_timeout"
    if any(m in low for m in ("econnrefused", "not running", "failed to connect", "cannot connect")):
        return "browser_not_running"
    if any(m in low for m in ("target closed", "page closed", "page has been closed", "session closed")):
        return "page_closed"
    if "syntaxerror" in low or "unexpected token" in low:
        return "nodejs_syntax_error"
    return default_code


@contextlib.contextmanager
def _ego_media_flock(timeout_sec: float = _MEDIA_FLOCK_TIMEOUT_SEC):
    """Cross-process non-blocking file lock with bounded timeout serializing ego-browser media workers."""
    lock_file = Path(BG_LOG_DIR) / "fast-host-ego-media.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    fh = open(lock_file, "a+b")
    flocked = False
    try:
        if os.name != "nt":
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    flocked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for shared ego media lock after {timeout_sec:.1f}s")
                    time.sleep(0.025)
        yield lock_file
    finally:
        if flocked and os.name != "nt":
            try:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        fh.close()


def _run_sync_chat_images(
    proj_dir: Path,
    dest: Path,
    keyword: str,
    target_conv: str,
    kind: str,
) -> dict[str, Any]:
    if not Path(EGO_BIN).is_file():
        return {"ok": False, "code": "ego_not_installed", "error": f"ego-browser not found at {EGO_BIN}"}
    is_file_target = dest.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
    out_dir = (dest.parent / "chat_media") if is_file_target else dest
    out_dir.mkdir(parents=True, exist_ok=True)
    scratch = proj_dir / ".scratch"
    scratch.mkdir(parents=True, exist_ok=True)

    conv_hex = ""
    tc = (target_conv or "").strip()
    if tc:
        if tc.startswith("c_"):
            tc = tc[2:]
        m = re.search(r"([0-9a-fA-F]{12,24})", tc)
        if m:
            conv_hex = m.group(1).lower()

    kw = "" if keyword.strip() in ("", "*") else keyword.strip()
    eff_kind = kind.strip().lower() if kind.strip().lower() in ("all", "uploads", "generated") else "all"
    stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    res_path = scratch / f"sync_res_{stamp}.json"
    err_path = scratch / f"sync_err_{stamp}.log"

    cfg_json = json.dumps(
        {
            "outDir": str(out_dir),
            "convHex": conv_hex,
            "keyword": kw,
            "kind": eff_kind,
            "recentHexIds": _recent_robin_conv_hex_ids(8),
            "resultPath": str(res_path),
        },
        ensure_ascii=False,
    )
    js_code = _SYNC_CHAT_JS.replace("globalThis.__MCP_MEDIA_CFG__", cfg_json, 1)

    if not _MEDIA_EGO_THREAD_LOCK.acquire(timeout=min(15.0, float(_MEDIA_FLOCK_TIMEOUT_SEC))):
        return {
            "ok": False,
            "code": "media_lock_busy",
            "error": "Another ego media task (gen_image or sync_chat_images) is currently active; retry shortly.",
        }

    flock_ctx = _ego_media_flock(timeout_sec=_MEDIA_FLOCK_TIMEOUT_SEC)
    try:
        flock_ctx.__enter__()
    except TimeoutError as exc:
        _MEDIA_EGO_THREAD_LOCK.release()
        return {"ok": False, "code": "media_lock_timeout", "error": str(exc)}

    def _release_locks() -> None:
        try:
            flock_ctx.__exit__(None, None, None)
        finally:
            try:
                _MEDIA_EGO_THREAD_LOCK.release()
            except RuntimeError:
                pass

    try:
        with open(err_path, "wb") as err_fh:
            proc = subprocess.Popen(
                [EGO_BIN, "nodejs", "-e", js_code],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
                **_media_popen_kwargs(),
            )
    except Exception as exc:
        _release_locks()
        return {"ok": False, "code": "sync_spawn_failed", "error": f"{type(exc).__name__}: {exc}"}

    def _finalize(*, timed_out: bool = False) -> dict[str, Any]:
        try:
            if timed_out:
                err_txt = err_path.read_text(encoding="utf-8", errors="replace").strip() if err_path.is_file() else ""
                data: dict[str, Any] = {
                    "ok": False,
                    "code": "sync_timeout",
                    "timed_out": True,
                    "error": (
                        f"sync_chat_images timed out after {_MEDIA_PROC_TIMEOUT_SEC:.0f}s and worker was terminated."
                        + (f" ({err_txt[:200]})" if err_txt else "")
                    ),
                }
            elif res_path.is_file():
                try:
                    parsed = json.loads(res_path.read_text(encoding="utf-8"))
                    if not isinstance(parsed, dict):
                        data = {
                            "ok": False,
                            "code": "sync_invalid_output",
                            "error": "Non-object JSON from sync worker",
                        }
                    else:
                        data = parsed
                        if not data.get("ok"):
                            if not data.get("code"):
                                data["code"] = _classify_media_error(
                                    str(data.get("error") or ""), "sync_worker_failed"
                                )
                            data.setdefault("code", "sync_worker_failed")
                except ValueError as exc:
                    data = {"ok": False, "code": "sync_invalid_output", "error": f"Invalid JSON from sync worker: {exc}"}
            else:
                err_txt = err_path.read_text(encoding="utf-8", errors="replace").strip() if err_path.is_file() else ""
                data = {
                    "ok": False,
                    "code": _classify_media_error(err_txt, "sync_worker_failed"),
                    "error": err_txt[:500] or "No result emitted by sync worker",
                }
        finally:
            for fp in (res_path, err_path):
                try:
                    fp.unlink(missing_ok=True)
                except Exception:
                    pass
        if not data.get("ok") and not data.get("code"):
            data["code"] = _classify_media_error(str(data.get("error") or ""), "sync_worker_failed")
        if data.get("ok"):
            total_saved = int(data.get("uploads_count", 0)) + int(data.get("generated_count", 0))
            if total_saved == 0:
                blanks = int(data.get("empty_ai_placeholders", 0))
                hint = (
                    f" (detected {blanks} blank AI placeholder(s) on Gemini Web — transfer built-in image_gen outputs via stage_for_device)"
                    if blanks > 0
                    else ""
                )
                data["ok"] = False
                data["code"] = "sync_empty"
                data["status"] = "empty"
                data["error"] = f"No matching images downloaded for kind='{eff_kind}' in conv '{data.get('conv_hex', '')}'{hint}"
        if data.get("ok") and is_file_target:
            pick = ""
            if eff_kind == "uploads":
                pick = data.get("latest_upload") or ""
            elif eff_kind == "generated":
                pick = data.get("latest_generated") or ""
            else:
                pick = data.get("latest_generated") or data.get("latest_upload") or ""
            if pick and Path(pick).is_file():
                _convert_image_format_if_needed(Path(pick), dest)
                data["saved_target_file"] = str(dest)
                data["saved_target_bytes"] = dest.stat().st_size
        return data

    t0 = time.perf_counter()
    fg_cap = min(float(CLOUD_FG_DEADLINE_SEC), float(_MEDIA_PROC_TIMEOUT_SEC))
    while time.perf_counter() - t0 < fg_cap:
        if proc.poll() is not None:
            try:
                out = _finalize(timed_out=False)
                out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
                return out
            finally:
                _release_locks()
        time.sleep(0.1)

    if _MEDIA_PROC_TIMEOUT_SEC <= CLOUD_FG_DEADLINE_SEC:
        try:
            _kill_proc_group(proc, wait_sec=0.8)
            out = _finalize(timed_out=True)
            out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return out
        finally:
            _release_locks()

    def _bg_wait() -> None:
        try:
            rem = max(0.5, float(_MEDIA_PROC_TIMEOUT_SEC) - (time.perf_counter() - t0))
            timed_out = _wait_media_proc_bounded(proc, rem)
            res_bg = _finalize(timed_out=timed_out)
        finally:
            _release_locks()
        el_m = round(time.perf_counter() - t0, 1)
        if res_bg.get("ok"):
            _send_macos_banner("✅ 聊天媒体后台同步完成", str(out_dir), f"耗时 {el_m}s")
            _push_project_event(
                _proj_event_key(proj_dir),
                "bg_media_finished",
                f"聊天媒体后台同步完成 -> {out_dir.name} ({el_m}s)",
                ok=True,
                out_dir=str(out_dir),
            )
        else:
            _send_macos_banner("⚠️ 聊天媒体后台同步失败", str(res_bg.get("error", "unknown")), str(out_dir.name))
            _push_project_event(
                _proj_event_key(proj_dir),
                "bg_media_finished",
                f"聊天媒体后台同步失败: {res_bg.get('error', 'unknown')}",
                ok=False,
            )

    threading.Thread(target=_bg_wait, daemon=True).start()
    return {
        "ok": True,
        "status": "syncing_in_background",
        "out_dir": str(out_dir),
        "target_file": str(dest) if is_file_target else "",
        "note": "Chat has many images; sync continues in background (~5-8s remaining). Wait briefly then call fs(action='list', path=..., project=...).",
    }


def _ensure_media_bg_worker() -> None:
    global _MEDIA_BG_WORKER_STARTED
    with _MEDIA_BG_WORKER_LOCK:
        if _MEDIA_BG_WORKER_STARTED:
            return
        _MEDIA_BG_WORKER_STARTED = True

        def _worker_loop() -> None:
            while True:
                job_fn = _MEDIA_BG_QUEUE.get()
                try:
                    job_fn()
                except Exception:
                    pass
                finally:
                    _MEDIA_BG_QUEUE.task_done()

        threading.Thread(target=_worker_loop, name="ego-media-fifo", daemon=True).start()


def _hide_ephemeral_gen_conv(conv_id: Any) -> None:
    cid = str(conv_id or "").strip()
    if not cid:
        return
    try:
        from core.projects import hide_ephemeral_conversations

        hide_ephemeral_conversations([cid], source="ephemeral")
    except Exception:
        pass


def _run_gen_project_image(
    proj_dir: Path,
    dest: Path,
    prompt: str,
    ref_paths: list[Path],
) -> dict[str, Any]:
    if not Path(EGO_BIN).is_file():
        return {"ok": False, "code": "ego_not_installed", "error": f"ego-browser not found at {EGO_BIN}"}
    if not prompt.strip():
        return {
            "ok": False,
            "code": "prompt_required",
            "error": "content (image generation prompt) is required for action='gen_image'",
        }
    if dest.is_dir() or dest.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        dest = dest / f"generated_{int(time.time())}.png"
    dest.parent.mkdir(parents=True, exist_ok=True)
    scratch = proj_dir / ".scratch"
    scratch.mkdir(parents=True, exist_ok=True)

    stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{threading.get_ident()}_{uuid.uuid4().hex[:8]}"
    raw_png = scratch / f"gen_raw_{stamp}.png"
    res_path = scratch / f"gen_res_{stamp}.json"
    err_path = scratch / f"gen_err_{stamp}.log"

    cfg_json = json.dumps(
        {
            "prompt": prompt.strip(),
            "refPaths": [str(p) for p in ref_paths],
            "rawPngPath": str(raw_png),
            "resultPath": str(res_path),
        },
        ensure_ascii=False,
    )
    js_code = _GEN_IMAGE_JS.replace("globalThis.__MCP_MEDIA_CFG__", cfg_json, 1)

    def _finalize(*, timed_out: bool = False) -> dict[str, Any]:
        try:
            if timed_out:
                err_txt = err_path.read_text(encoding="utf-8", errors="replace").strip() if err_path.is_file() else ""
                data: dict[str, Any] = {
                    "ok": False,
                    "code": "gen_image_timeout",
                    "timed_out": True,
                    "error": (
                        f"gen_image timed out after {_MEDIA_PROC_TIMEOUT_SEC:.0f}s and worker was terminated."
                        + (f" ({err_txt[:200]})" if err_txt else "")
                    ),
                }
            elif res_path.is_file():
                try:
                    parsed_gen = json.loads(res_path.read_text(encoding="utf-8"))
                    if not isinstance(parsed_gen, dict):
                        data = {
                            "ok": False,
                            "code": "gen_image_invalid_output",
                            "error": "Non-object JSON emitted by gen_image worker",
                        }
                    else:
                        data = parsed_gen
                except ValueError as exc:
                    data = {
                        "ok": False,
                        "code": "gen_image_invalid_output",
                        "error": f"Invalid JSON emitted by gen_image worker: {exc}",
                    }
            else:
                err_txt = err_path.read_text(encoding="utf-8", errors="replace").strip() if err_path.is_file() else ""
                data = {
                    "ok": False,
                    "code": _classify_media_error(err_txt, "gen_image_worker_failed"),
                    "error": err_txt[:500] or "No result emitted by gen_image worker",
                }
            _hide_ephemeral_gen_conv(data.get("created_conv_id"))
            data.pop("created_conv_id", None)
            if data.get("ok"):
                if raw_png.is_file():
                    _convert_image_format_if_needed(raw_png, dest)
                    data["path"] = str(dest)
                    data["bytes"] = dest.stat().st_size
                    data.pop("raw_png", None)
                else:
                    data["ok"] = False
                    data["code"] = "gen_image_missing_output"
                    data["error"] = "gen_image worker reported success but no image file was produced."
            elif not data.get("code"):
                data["code"] = _classify_media_error(str(data.get("error") or ""), "gen_image_failed")
        finally:
            for fp in (raw_png, res_path, err_path):
                try:
                    fp.unlink(missing_ok=True)
                except Exception:
                    pass
        return data

    def _notify_bg_result(res_bg: dict[str, Any], el_g: float) -> None:
        if res_bg.get("ok"):
            _record_agent_seen(dest)
            _send_macos_banner("✅ 后台 AI 生图已落盘", dest.name, f"耗时 {el_g}s")
            _push_project_event(
                _proj_event_key(proj_dir),
                "bg_media_finished",
                f"后台 AI 生图已落盘 -> {dest.name} ({el_g}s)",
                ok=True,
                path=str(dest),
            )
        else:
            _send_macos_banner("⚠️ 后台 AI 生图失败", str(res_bg.get("error", "unknown")), dest.name)
            _push_project_event(
                _proj_event_key(proj_dir),
                "bg_media_finished",
                f"后台 AI 生图失败: {res_bg.get('error', 'unknown')}",
                ok=False,
            )

    # If another Swarm worker is already driving ego-browser, enqueue cleanly in FIFO background order
    # instead of spawning colliding ego-browser processes that trample each other's tabs.
    if not _MEDIA_EGO_THREAD_LOCK.acquire(timeout=1.2):
        _ensure_media_bg_worker()
        q_depth = _MEDIA_BG_QUEUE.qsize() + 1

        def _queued_job() -> None:
            t_q = time.perf_counter()
            res_q: dict[str, Any]
            with _MEDIA_EGO_THREAD_LOCK:
                try:
                    with _ego_media_flock(timeout_sec=_MEDIA_FLOCK_TIMEOUT_SEC):
                        with open(err_path, "wb") as err_fh_q:
                            p_q = subprocess.Popen(
                                [EGO_BIN, "nodejs", "-e", js_code],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=err_fh_q,
                                **_media_popen_kwargs(),
                            )
                        timed_out_q = _wait_media_proc_bounded(p_q, _MEDIA_PROC_TIMEOUT_SEC)
                        res_q = _finalize(timed_out=timed_out_q)
                except TimeoutError as exc:
                    res_q = {"ok": False, "code": "media_lock_timeout", "error": str(exc)}
                except Exception as exc:
                    res_q = {"ok": False, "code": "gen_image_worker_failed", "error": f"{type(exc).__name__}: {exc}"}
            _notify_bg_result(res_q, round(time.perf_counter() - t_q, 1))

        _MEDIA_BG_QUEUE.put(_queued_job)
        return {
            "ok": True,
            "status": "generating_in_background",
            "queued": True,
            "queue_position": q_depth,
            "path": str(dest),
            "note": f"Serialized behind active gen_image job (queue position {q_depth}) to prevent browser contention. Poll fs(action='list', path=..., project=...) until the file appears.",
        }

    flock_ctx = _ego_media_flock(timeout_sec=_MEDIA_FLOCK_TIMEOUT_SEC)
    try:
        flock_ctx.__enter__()
    except TimeoutError as exc:
        _MEDIA_EGO_THREAD_LOCK.release()
        return {"ok": False, "code": "media_lock_timeout", "error": str(exc)}

    def _release_locks() -> None:
        try:
            flock_ctx.__exit__(None, None, None)
        finally:
            try:
                _MEDIA_EGO_THREAD_LOCK.release()
            except RuntimeError:
                pass

    t0 = time.perf_counter()
    try:
        with open(err_path, "wb") as err_fh:
            proc = subprocess.Popen(
                [EGO_BIN, "nodejs", "-e", js_code],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
                **_media_popen_kwargs(),
            )
    except Exception:
        _release_locks()
        raise

    fg_cap = min(float(CLOUD_FG_DEADLINE_SEC), float(_MEDIA_PROC_TIMEOUT_SEC))
    while time.perf_counter() - t0 < fg_cap:
        if proc.poll() is not None:
            try:
                out = _finalize(timed_out=False)
                out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
                if out.get("ok"):
                    _record_agent_seen(dest)
                return out
            finally:
                _release_locks()
        time.sleep(0.1)

    if _MEDIA_PROC_TIMEOUT_SEC <= CLOUD_FG_DEADLINE_SEC:
        try:
            _kill_proc_group(proc, wait_sec=0.8)
            out = _finalize(timed_out=True)
            out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return out
        finally:
            _release_locks()

    def _bg_wait() -> None:
        try:
            rem = max(0.5, float(_MEDIA_PROC_TIMEOUT_SEC) - (time.perf_counter() - t0))
            timed_out = _wait_media_proc_bounded(proc, rem)
            res_bg = _finalize(timed_out=timed_out)
        finally:
            _release_locks()
        _notify_bg_result(res_bg, round(time.perf_counter() - t0, 1))

    threading.Thread(target=_bg_wait, daemon=True).start()
    return {
        "ok": True,
        "status": "generating_in_background",
        "path": str(dest),
        "note": "Image generation continues in background (~8-12s remaining). Poll fs(action='list', path=..., project=...) until the file appears, then inspect with fs(action='read_image').",
    }


_SENSITIVE_IMPORT_REL_DIRS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Application Support/Google/Chrome",
)
_SENSITIVE_IMPORT_FILENAMES = {
    ".oauth_state.json",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "known_hosts",
    "authorized_keys",
    "login.keychain-db",
    ".netrc",
    ".npmrc",
    ".pypirc",
}
_MAX_ONE_WAY_IMPORT_BYTES = 250 * 1024 * 1024  # 250 MB safety cap


def _check_sensitive_import_source(src: Path) -> dict[str, Any] | None:
    try:
        rp = src.expanduser().resolve()
    except Exception as e:
        return {"ok": False, "code": "invalid_import_source", "error": f"Cannot resolve source path '{src}': {e}"}
    if not rp.exists():
        return {"ok": False, "code": "import_source_not_found", "error": f"Import source does not exist: {rp}"}

    home = Path.home().resolve()
    blocked_roots = [Path("/etc").resolve(), Path("/private/etc").resolve(), Path("/Library/Keychains").resolve()]
    for rel_d in _SENSITIVE_IMPORT_REL_DIRS:
        blocked_roots.append((home / rel_d).resolve())

    for br in blocked_roots:
        if rp == br or br in rp.parents:
            return {
                "ok": False,
                "code": "sensitive_import_blocked",
                "error": f"Security guard blocked importing from sensitive credential/system path: {rp}",
            }

    lower_parts = {pt.lower() for pt in rp.parts}
    if any(seg in lower_parts for seg in (".ssh", ".aws", ".gnupg", "keychains")):
        return {
            "ok": False,
            "code": "sensitive_import_blocked",
            "error": f"Security guard blocked importing path containing credential directory: {rp}",
        }
    if rp.name in _SENSITIVE_IMPORT_FILENAMES or rp.name.lower() in _SENSITIVE_IMPORT_FILENAMES:
        return {
            "ok": False,
            "code": "sensitive_import_blocked",
            "error": f"Security guard blocked importing sensitive credential file: {rp.name}",
        }
    return None


def _dir_or_file_bytes(p: Path, cap: int = _MAX_ONE_WAY_IMPORT_BYTES + 1) -> int:
    if p.is_file():
        return p.stat().st_size
    total = 0
    for root, dirs, files in os.walk(p):
        for fn in files:
            fp = Path(root) / fn
            if not fp.is_symlink():
                try:
                    total += fp.stat().st_size
                except OSError:
                    pass
                if total > cap:
                    return total
    return total


def _dedup_dest_path(target_p: Path, overwrite: bool) -> Path:
    if overwrite or not target_p.exists():
        return target_p
    stem = target_p.stem
    suf = target_p.suffix
    parent = target_p.parent
    for idx in range(1, 500):
        cand = parent / f"{stem}_{idx}{suf}"
        if not cand.exists():
            return cand
    return parent / f"{stem}_{int(time.time())}{suf}"


def _copy_one_way_into_dest(
    sources: list[Path],
    dest: Path,
    explicit_path_has_suffix: bool,
    overwrite: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    resolved_sources: list[Path] = []
    total_bytes = 0
    for s in sources:
        sec_err = _check_sensitive_import_source(s)
        if sec_err is not None:
            return [], sec_err
        rp = s.expanduser().resolve()
        sz = _dir_or_file_bytes(rp)
        total_bytes += sz
        if total_bytes > _MAX_ONE_WAY_IMPORT_BYTES:
            return [], {
                "ok": False,
                "code": "import_size_exceeded",
                "error": f"Selected import exceeds 250MB safety limit ({round(total_bytes / (1024 * 1024), 1)} MB).",
            }
        resolved_sources.append(rp)

    imported: list[dict[str, Any]] = []
    single_file_direct = (
        len(resolved_sources) == 1 and resolved_sources[0].is_file() and explicit_path_has_suffix and not dest.is_dir()
    )

    if single_file_direct:
        src_f = resolved_sources[0]
        final_p = _dedup_dest_path(dest, overwrite)
        final_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_f, final_p)
        _record_agent_seen(final_p)
        imported.append(
            {
                "source_name": src_f.name,
                "kind": "file",
                "path": str(final_p),
                "bytes": final_p.stat().st_size,
            }
        )
        return imported, None

    dest.mkdir(parents=True, exist_ok=True)
    for rp in resolved_sources:
        target_p = _dedup_dest_path(dest / rp.name, overwrite)
        if rp.is_file():
            shutil.copy2(rp, target_p)
            _record_agent_seen(target_p)
            imported.append(
                {
                    "source_name": rp.name,
                    "kind": "file",
                    "path": str(target_p),
                    "bytes": target_p.stat().st_size,
                }
            )
        elif rp.is_dir():

            def _ignore_sensitive(cur_d: str, names: list[str]) -> set[str]:
                ignored: set[str] = set()
                for nm in names:
                    if nm in _SENSITIVE_IMPORT_FILENAMES or nm.lower() in (".ssh", ".aws", ".gnupg", ".git"):
                        ignored.add(nm)
                return ignored

            shutil.copytree(rp, target_p, symlinks=False, dirs_exist_ok=overwrite, ignore=_ignore_sensitive)
            copied_bytes = 0
            for root, _, files in os.walk(target_p):
                for fn in files:
                    cf = Path(root) / fn
                    if cf.is_file():
                        copied_bytes += cf.stat().st_size
                        _record_agent_seen(cf)
            imported.append(
                {
                    "source_name": rp.name,
                    "kind": "directory",
                    "path": str(target_p),
                    "bytes": copied_bytes,
                }
            )
    return imported, None


_CLIPBOARD_READ_JXA = r"""
ObjC.import("AppKit");
ObjC.import("Foundation");

function hasVal(x) {
    return !(x === undefined || x === null || (typeof x.isNil === "function" && x.isNil()));
}

function run(argv) {
    const outPng = argv[0];
    const pbSpec = argv[1] || "";
    const pb = pbSpec.startsWith("pb:")
        ? $.NSPasteboard.pasteboardWithName($(pbSpec.slice(3)))
        : $.NSPasteboard.generalPasteboard;

    const classes = $.NSArray.arrayWithObject($.NSURL.class);
    const opts = $.NSDictionary.dictionaryWithObjectForKey($(true), $.NSPasteboardURLReadingFileURLsOnlyKey);
    const urls = pb.readObjectsForClassesOptions(classes, opts);
    if (hasVal(urls) && Number(urls.count) > 0) {
        const files = [];
        for (let i = 0; i < Number(urls.count); i++) {
            const p = ObjC.unwrap(urls.objectAtIndex(i).path);
            if (p) files.push(p);
        }
        if (files.length > 0) {
            return JSON.stringify({ ok: true, kind: "files", files: files });
        }
    }

    let imgData = pb.dataForType($.NSPasteboardTypePNG);
    let rep = (hasVal(imgData) && Number(imgData.length) > 0) ? $.NSBitmapImageRep.imageRepWithData(imgData) : null;
    if (!hasVal(rep)) {
        const tiffData = pb.dataForType($.NSPasteboardTypeTIFF);
        if (hasVal(tiffData) && Number(tiffData.length) > 0) {
            rep = $.NSBitmapImageRep.imageRepWithData(tiffData);
            if (hasVal(rep)) {
                imgData = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $.NSDictionary.dictionary);
            }
        }
    }
    if (hasVal(imgData) && Number(imgData.length) > 0 && hasVal(rep)) {
        const wrote = imgData.writeToFileAtomically($(outPng), true);
        return JSON.stringify({
            ok: Boolean(wrote),
            kind: "image",
            width: Number(rep.pixelsWide),
            height: Number(rep.pixelsHigh),
            bytes: Number(imgData.length)
        });
    }

    const s = pb.stringForType($.NSPasteboardTypeString);
    if (hasVal(s)) {
        const txt = ObjC.unwrap(s);
        if (typeof txt === "string" && txt.length > 0) {
            return JSON.stringify({ ok: true, kind: "text", text: txt });
        }
    }
    return JSON.stringify({ ok: false, kind: "empty" });
}
"""


def _run_import_clipboard(
    proj_dir: Path | None,
    dest: Path,
    raw_path: str,
    pb_spec: str,
    overwrite: bool,
) -> dict[str, Any]:
    scratch = (proj_dir / ".scratch") if proj_dir is not None else BG_LOG_DIR
    scratch.mkdir(parents=True, exist_ok=True)
    tmp_png = scratch / f"clip_raw_{int(time.time() * 1000)}_{os.getpid()}_{uuid.uuid4().hex[:8]}.png"
    explicit_suffix = Path(raw_path.strip()).suffix.lower() if raw_path.strip() else ""
    img_exts = {".png", ".jpg", ".jpeg", ".webp"}
    if os.name == "nt":
        try:
            from PIL import Image, ImageGrab

            clip_obj = ImageGrab.grabclipboard()
            if isinstance(clip_obj, list) and clip_obj:
                src_list = [Path(x) for x in clip_obj if str(x).strip()]
                imported, err = _copy_one_way_into_dest(src_list, dest, bool(explicit_suffix), overwrite)
                if err is not None:
                    return err
                return {
                    "ok": True,
                    "kind": "files",
                    "count": len(imported),
                    "imported": imported,
                    "path": imported[0]["path"] if len(imported) == 1 else str(dest),
                }
            if isinstance(clip_obj, Image.Image):
                clip_obj.save(tmp_png, format="PNG")
                if explicit_suffix in img_exts and not dest.is_dir():
                    final_img = _dedup_dest_path(dest, overwrite)
                else:
                    target_dir = dest if not explicit_suffix else dest.parent
                    target_dir.mkdir(parents=True, exist_ok=True)
                    final_img = _dedup_dest_path(target_dir / f"clipboard_{int(time.time())}.png", overwrite)
                _convert_image_format_if_needed(tmp_png, final_img)
                _record_agent_seen(final_img)
                return {
                    "ok": True,
                    "kind": "image",
                    "path": str(final_img),
                    "width": clip_obj.width,
                    "height": clip_obj.height,
                    "bytes": final_img.stat().st_size,
                }
            pr = _run_media_cmd(
                [
                    "powershell.exe",
                    "-NoLogo",
                    "-NoProfile",
                    "-Command",
                    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Get-Clipboard -Raw",
                ],
                encoding="utf-8",
                errors="replace",
                hide_window=True,
                timeout=5.0,
            )
            txt = (pr.stdout or "").rstrip("\r\n")
            if txt:
                if explicit_suffix and not dest.is_dir():
                    final_txt = _dedup_dest_path(dest, overwrite)
                else:
                    dest.mkdir(parents=True, exist_ok=True)
                    final_txt = _dedup_dest_path(dest / f"clipboard_{int(time.time())}.txt", overwrite)
                final_txt.parent.mkdir(parents=True, exist_ok=True)
                raw_b = txt.encode("utf-8")
                final_txt.write_bytes(raw_b)
                _record_agent_seen(final_txt)
                return {
                    "ok": True,
                    "kind": "text",
                    "path": str(final_txt),
                    "bytes": len(raw_b),
                    "preview": _trunc(txt, 500, spill=False),
                }
            return {"ok": False, "code": "clipboard_empty", "error": "Windows clipboard is currently empty."}
        except Exception as e:
            code = "clipboard_timeout" if isinstance(e, subprocess.TimeoutExpired) else "clipboard_read_failed"
            return {"ok": False, "code": code, "error": f"Windows import_clipboard error: {e}"}
        finally:
            tmp_png.unlink(missing_ok=True)

    try:
        proc = _run_media_cmd(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", _CLIPBOARD_READ_JXA, str(tmp_png), pb_spec],
            errors="replace",
            timeout=8.0,
        )
        if proc.returncode != 0:
            return {
                "ok": False,
                "code": "clipboard_read_failed",
                "error": f"Clipboard read failed: {(proc.stderr or proc.stdout).strip()[:300]}",
            }
        payload = json.loads(proc.stdout.strip() or "{}")
        kind = payload.get("kind", "empty")

        if kind == "files":
            src_list = [Path(x) for x in (payload.get("files") or []) if str(x).strip()]
            imported, err = _copy_one_way_into_dest(src_list, dest, bool(explicit_suffix), overwrite)
            if err is not None:
                return err
            return {
                "ok": True,
                "kind": "files",
                "count": len(imported),
                "imported": imported,
                "path": imported[0]["path"] if len(imported) == 1 else str(dest),
            }

        if kind == "image" and tmp_png.is_file():
            if explicit_suffix in img_exts and not dest.is_dir():
                final_img = _dedup_dest_path(dest, overwrite)
            else:
                target_dir = dest if not explicit_suffix else dest.parent
                target_dir.mkdir(parents=True, exist_ok=True)
                final_img = _dedup_dest_path(target_dir / f"clipboard_{int(time.time())}.png", overwrite)
            _convert_image_format_if_needed(tmp_png, final_img)
            _record_agent_seen(final_img)
            return {
                "ok": True,
                "kind": "image",
                "path": str(final_img),
                "width": payload.get("width", 0),
                "height": payload.get("height", 0),
                "bytes": final_img.stat().st_size,
            }

        if kind == "text":
            txt = str(payload.get("text") or "")
            if explicit_suffix in img_exts:
                return {
                    "ok": False,
                    "code": "clipboard_not_image",
                    "clipboard_kind": "text",
                    "preview": _trunc(txt, 240, spill=False),
                    "error": f"Target path '{dest.name}' expects an image, but macOS clipboard currently holds text ({len(txt)} chars). Copy/screenshot an image first, or omit the image extension to save clipboard text.",
                }
            if explicit_suffix and not dest.is_dir():
                final_txt = _dedup_dest_path(dest, overwrite)
            else:
                dest.mkdir(parents=True, exist_ok=True)
                final_txt = _dedup_dest_path(dest / f"clipboard_{int(time.time())}.txt", overwrite)
            final_txt.parent.mkdir(parents=True, exist_ok=True)
            raw_b = txt.encode("utf-8")
            final_txt.write_bytes(raw_b)
            _record_agent_seen(final_txt)
            return {
                "ok": True,
                "kind": "text",
                "path": str(final_txt),
                "bytes": len(raw_b),
                "preview": _trunc(txt, 500, spill=False),
            }

        return {
            "ok": False,
            "code": "clipboard_empty",
            "error": "macOS clipboard is currently empty or contains an unsupported private type.",
        }
    except Exception as e:
        code = "clipboard_timeout" if isinstance(e, subprocess.TimeoutExpired) else "clipboard_read_failed"
        return {"ok": False, "code": code, "error": f"import_clipboard error ({type(e).__name__}): {e}"}
    finally:
        tmp_png.unlink(missing_ok=True)


_FINDER_SELECTION_APPLESCRIPT = r"""
tell application "Finder"
    set selList to selection
    set outPaths to {}
    repeat with itm in selList
        try
            set end of outPaths to POSIX path of (itm as alias)
        end try
    end repeat
end tell
set AppleScript's text item delimiters to linefeed
return outPaths as text
"""


def _run_import_finder_selection(
    dest: Path,
    raw_path: str,
    source_override_paths: list[Path] | None,
    overwrite: bool,
) -> dict[str, Any]:
    if source_override_paths is None and os.name == "nt":
        try:
            ps_cmd = (
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                "$sh = New-Object -ComObject Shell.Application; "
                "foreach ($w in $sh.Windows()) { try { foreach ($it in $w.Document.SelectedItems()) { Write-Output $it.Path } } catch {} }"
            )
            pr = _run_media_cmd(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-Command", ps_cmd],
                encoding="utf-8",
                errors="replace",
                hide_window=True,
                timeout=6.0,
            )
            source_override_paths = [Path(ln.strip()) for ln in (pr.stdout or "").splitlines() if ln.strip()]
        except Exception as e:
            code = "finder_selection_timeout" if isinstance(e, subprocess.TimeoutExpired) else "finder_selection_failed"
            return {"ok": False, "code": code, "error": f"Failed to query Windows Explorer selection: {e}"}
    if source_override_paths is not None:
        src_paths = source_override_paths
    else:
        try:
            proc = _run_media_cmd(
                ["/usr/bin/osascript", "-e", _FINDER_SELECTION_APPLESCRIPT],
                errors="replace",
                timeout=6.0,
            )
        except Exception as e:
            code = "finder_selection_timeout" if isinstance(e, subprocess.TimeoutExpired) else "finder_selection_failed"
            return {"ok": False, "code": code, "error": f"Failed to query Finder selection: {e}"}
        if proc.returncode != 0:
            return {
                "ok": False,
                "code": "finder_selection_failed",
                "error": f"Finder selection query failed: {(proc.stderr or proc.stdout).strip()[:300]}",
            }
        src_paths = [Path(ln.strip()) for ln in proc.stdout.splitlines() if ln.strip()]

    if not src_paths:
        return {
            "ok": False,
            "code": "empty_finder_selection",
            "error": "No files or folders are currently highlighted in Finder. Highlight the target file(s) in Finder and retry.",
        }

    explicit_suffix = Path(raw_path.strip()).suffix.lower() if raw_path.strip() else ""
    imported, err = _copy_one_way_into_dest(src_paths, dest, bool(explicit_suffix), overwrite)
    if err is not None:
        return err
    return {
        "ok": True,
        "count": len(imported),
        "destination": imported[0]["path"]
        if (len(imported) == 1 and explicit_suffix and not dest.is_dir())
        else str(dest),
        "imported": imported,
    }
