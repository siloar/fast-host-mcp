"""Wave A unit tests for tools/media.py, tools/python_repl.py, tools/browser.py, and tools/desktop.py.

IMPORTANT: Never import core.*, tools.*, gateway.*, or server at module level so
`unittest discover -s tests` stays strictly isolated from host paths and sibling test modules.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mcp.types import ImageContent, TextContent

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_REPO_MODULE_PREFIXES = ("core.", "tools.", "gateway.")
_REPO_MODULE_EXACT = {"server", "cloud_gateway", "core", "tools", "gateway"}

batch_mod: Any = None
browser: Any = None
desktop: Any = None
execution: Any = None
media: Any = None
python_repl: Any = None
runtime: Any = None
telemetry: Any = None
workspace: Any = None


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
    global batch_mod, browser, desktop, execution, media, python_repl, runtime, telemetry, workspace

    pre_loaded = set(sys.modules)
    keep_on_teardown = {m for m in pre_loaded if _is_repo_module(m) and m in {"core", "core.memory"}}
    _evict_repo_modules(keep_on_teardown)

    folder = tempfile.TemporaryDirectory(prefix="fhm_wave_a_tools_")
    unittest.addModuleCleanup(folder.cleanup)
    home = Path(folder.name).resolve()
    rt_dir = home / "runtime"
    rt_dir.mkdir(parents=True, exist_ok=True)
    media_ptr_dir = home / "media-ptrs"
    media_ptr_dir.mkdir(parents=True, exist_ok=True)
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
    unittest.addModuleCleanup(setattr, sys, "stdout", sys.stdout)
    unittest.addModuleCleanup(setattr, sys, "stderr", sys.stderr)
    unittest.addModuleCleanup(_evict_repo_modules, keep_on_teardown)

    from core import execution as _execution, runtime as _runtime, telemetry as _telemetry, workspace as _workspace
    from tools import (
        batch as _batch,
        browser as _browser,
        desktop as _desktop,
        media as _media,
        python_repl as _python_repl,
    )

    batch_mod = _batch
    browser = _browser
    desktop = _desktop
    execution = _execution
    media = _media
    python_repl = _python_repl
    runtime = _runtime
    telemetry = _telemetry
    workspace = _workspace

    ptr_patch = patch.object(media, "_LOCAL_MEDIA_PTR_DIR", media_ptr_dir)
    ptr_patch.start()
    unittest.addModuleCleanup(ptr_patch.stop)


def _make_png_bytes(
    width: int,
    height: int,
    *,
    rgba: bool = True,
    pixel_fn=None,
) -> bytes:
    """Pure-Python valid PNG generator (no Pillow required)."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    color_type = 6 if rgba else 2
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            if pixel_fn is not None:
                px = pixel_fn(x, y)
            else:
                px = (255, 0, 0, 128) if rgba else (40, 120, 200)
            row.extend(px)
        rows.append(bytes(row))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(b"".join(rows), level=1)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_noisy_rgb_png(path: Path, width: int, height: int) -> None:
    """Create a high-entropy RGB PNG large enough to trigger stepped compression."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    # Deterministic pseudo-random byte stream so zlib & JPEG both produce realistic payload sizes.
    state = 0x12345678
    rows = []
    for y in range(height):
        row = bytearray(1 + width * 3)
        row[0] = 0
        pos = 1
        for x in range(width):
            state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
            row[pos] = (state >> 16) & 0xFF
            row[pos + 1] = (state >> 8) & 0xFF
            row[pos + 2] = (state ^ (x * 17 + y * 31)) & 0xFF
            pos += 3
        rows.append(bytes(row))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"".join(rows), level=1)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b""))


def _read_png_pixel0(raw: bytes) -> tuple[int, int, int, tuple[int, ...]]:
    """Read (width, height, color_type, first_pixel) from an uncompressed/filtered PNG buffer."""
    assert raw[:8] == b"\x89PNG\r\n\x1a\n", "Not a PNG buffer"
    pos = 8
    idat = bytearray()
    w = h = ct = 0
    while pos < len(raw):
        ln = struct.unpack(">I", raw[pos : pos + 4])[0]
        typ = raw[pos + 4 : pos + 8]
        body = raw[pos + 8 : pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, _bd, ct = struct.unpack(">IIBB", body[:10])
        elif typ == b"IDAT":
            idat.extend(body)
    unpacked = zlib.decompress(bytes(idat))
    bpp = 4 if ct == 6 else (3 if ct == 2 else 1)
    return w, h, ct, tuple(unpacked[1 : 1 + bpp])


def _make_minimal_webp_bytes(width: int, height: int) -> bytes:
    """Create a minimal valid WebP VP8X container header for cwebp preference/probing tests."""
    vp8x_payload = bytearray(10)
    vp8x_payload[0] = 0x10  # alpha flag
    vp8x_payload[4:7] = (width - 1).to_bytes(3, "little")
    vp8x_payload[7:10] = (height - 1).to_bytes(3, "little")
    chunk = b"VP8X" + struct.pack("<I", len(vp8x_payload)) + bytes(vp8x_payload)
    body = b"WEBP" + chunk
    return b"RIFF" + struct.pack("<I", len(body)) + body


class _RuntimeStateResetMixin:
    def _reset_multi_agent_state(self) -> None:
        with runtime._MULTI_AGENT_LOCK:
            runtime._LAST_MULTI_AGENT_TS = 0.0
            runtime._ACTIVE_AGENTS.clear()

    def _isolate_test_env(self, root: Path) -> Path:
        """Strictly isolate DB, spill DB, audit log, and local media pointer dir inside root."""
        rt_dir = root / "runtime"
        rt_dir.mkdir(parents=True, exist_ok=True)
        ptr_dir = root / "media-ptrs"
        ptr_dir.mkdir(parents=True, exist_ok=True)
        env_p = patch.dict(
            os.environ,
            {
                "HOME": str(root),
                "FAST_HOST_RUNTIME_DIR": str(rt_dir),
                "FAST_HOST_MEMORY_DB": str(root / "memory_index.db"),
                "FAST_HOST_SPILL_DB": str(rt_dir / "fast-host-mcp-logs" / "spill_index.db"),
                "FAST_HOST_AUDIT_LOG": str(rt_dir / "fast-host-mcp-audit.jsonl"),
            },
            clear=False,
        )
        env_p.start()
        self.addCleanup(env_p.stop)
        ptr_p = patch.object(media, "_LOCAL_MEDIA_PTR_DIR", ptr_dir)
        ptr_p.start()
        self.addCleanup(ptr_p.stop)
        return ptr_dir


class MediaUpgradeTests(_RuntimeStateResetMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fhm-wa-media-")
        self.tmp = Path(self._td.name)
        self.media_ptr_dir = self._isolate_test_env(self.tmp)
        self._reset_multi_agent_state()

    def tearDown(self) -> None:
        python_repl._shutdown_all_py_workers()
        self._reset_multi_agent_state()
        self._td.cleanup()

    def test_alpha_png_preserved_and_metadata_accurate(self) -> None:
        img = self.tmp / "alpha.png"
        img.write_bytes(_make_png_bytes(64, 48, rgba=True, pixel_fn=lambda x, y: (10, 180, 240, 128)))
        expected_sha = hashlib.sha256(img.read_bytes()).hexdigest()

        block, meta = media._encode_image_content(img, max_dim=1280, max_bytes=250_000)
        self.assertIsInstance(block, ImageContent)
        assert block is not None
        self.assertTrue(meta["image_attached"])
        self.assertIn(meta["image_mime"], ("image/png", "image/webp"))
        self.assertLessEqual(meta["image_bytes"], 250_000)
        self.assertEqual(meta["orig_width"], 64)
        self.assertEqual(meta["orig_height"], 48)
        self.assertEqual(meta["out_width"], 64)
        self.assertEqual(meta["out_height"], 48)
        self.assertEqual(meta["sha256"], expected_sha)
        self.assertTrue(meta["has_alpha"])
        if meta["image_mime"] == "image/png":
            raw = base64.b64decode(block.data)
            w, h, ct, px0 = _read_png_pixel0(raw)
            self.assertEqual((w, h, ct), (64, 48, 6))
            self.assertEqual(px0[3], 128)

    def test_stepped_compression_enforces_max_bytes(self) -> None:
        big = self.tmp / "noisy.png"
        _make_noisy_rgb_png(big, 640, 480)
        self.assertGreater(big.stat().st_size, 100_000)

        budget = 20_000
        block, meta = media._encode_image_content(big, max_dim=1280, max_bytes=budget)
        self.assertIsInstance(block, ImageContent)
        assert block is not None
        self.assertTrue(meta["image_attached"])
        self.assertLessEqual(meta["image_bytes"], budget)
        self.assertEqual(meta["orig_width"], 640)
        self.assertEqual(meta["orig_height"], 480)
        self.assertGreater(meta["out_width"], 0)
        self.assertGreater(meta["out_height"], 0)
        self.assertLessEqual(meta["out_width"], 640)
        self.assertEqual(meta["sha256"], hashlib.sha256(big.read_bytes()).hexdigest())
        self.assertEqual(len(base64.b64decode(block.data)), meta["image_bytes"])

    def test_prefers_webp_when_cwebp_available_and_smaller(self) -> None:
        img = self.tmp / "alpha_webp.png"
        img.write_bytes(_make_png_bytes(96, 64, rgba=True, pixel_fn=lambda x, y: (x % 256, y % 256, 100, 180)))
        tiny_webp = _make_minimal_webp_bytes(96, 64)
        self.assertLess(len(tiny_webp), img.stat().st_size)

        fake_cwebp = self.tmp / "fake-cwebp"
        fake_cwebp.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "out = sys.argv[sys.argv.index('-o') + 1]\n"
            f"open(out, 'wb').write({tiny_webp!r})\n",
            encoding="utf-8",
        )
        fake_cwebp.chmod(0o700)

        with patch.object(media.shutil, "which", side_effect=lambda name: str(fake_cwebp) if name == "cwebp" else None):
            block, meta = media._encode_image_content(img, max_dim=1280, max_bytes=250_000)
        self.assertIsInstance(block, ImageContent)
        assert block is not None
        self.assertEqual(meta["image_mime"], "image/webp")
        self.assertEqual(block.mime_type, "image/webp")
        self.assertEqual(meta["image_bytes"], len(tiny_webp))
        self.assertEqual((meta["out_width"], meta["out_height"]), (96, 64))

        # Also test non-alpha image prefers cwebp when smaller than JPEG
        opaque = self.tmp / "opaque_webp.png"
        opaque.write_bytes(_make_png_bytes(96, 64, rgba=False, pixel_fn=lambda x, y: (x % 256, y % 256, 80)))
        with patch.object(media.shutil, "which", side_effect=lambda name: str(fake_cwebp) if name == "cwebp" else None):
            block2, meta2 = media._encode_image_content(opaque, max_dim=1280, max_bytes=250_000)
        self.assertIsInstance(block2, ImageContent)
        assert block2 is not None
        self.assertEqual(meta2["image_mime"], "image/webp")
        self.assertEqual(block2.mime_type, "image/webp")

    def test_read_image_crop_normalized_and_pixel_boxes_are_pixel_exact(self) -> None:
        # 4 quadrants (80x40):
        # TL (x<40,y<20): Red alpha=200
        # TR (x>=40,y<20): Green alpha=255
        # BL (x<40,y>=20): Blue alpha=200
        # BR (x>=40,y>=20): Yellow alpha=128
        def _quad_px(x: int, y: int) -> tuple[int, int, int, int]:
            a = 200 if x == 0 else (128 if (y >= 20 and x >= 40) else 255)
            if y < 20 and x < 40:
                return (255, 0, 0, a)
            if y < 20 and x >= 40:
                return (0, 255, 0, a)
            if y >= 20 and x < 40:
                return (0, 0, 255, a)
            return (255, 255, 0, a)

        quad = self.tmp / "quads.png"
        quad.write_bytes(_make_png_bytes(80, 40, rgba=True, pixel_fn=_quad_px))

        # Normalized bottom-right quadrant: [0.5, 0.5, 0.5, 0.5]
        res_norm = media.read_image_crop(quad, [0.5, 0.5, 0.5, 0.5], check_etag=False)
        self.assertIsInstance(res_norm, list)
        meta_norm = json.loads(res_norm[0].text)
        self.assertTrue(meta_norm["ok"])
        self.assertEqual(meta_norm["crop_coord_mode"], "normalized")
        self.assertEqual(meta_norm["crop_box"], [40, 20, 40, 20])
        self.assertEqual((meta_norm["source_width"], meta_norm["source_height"]), (80, 40))
        self.assertEqual((meta_norm["out_width"], meta_norm["out_height"]), (40, 20))
        if meta_norm["image_mime"] == "image/png":
            w, h, _ct, px0 = _read_png_pixel0(base64.b64decode(res_norm[1].data))
            self.assertEqual((w, h), (40, 20))
            self.assertEqual(px0, (255, 255, 0, 128))

        # Pixel bottom-left quadrant (x=0, y=20, w=40, h=20) — verifies zero-offset bug avoidance
        res_px = media.read_image_crop(quad, [0, 20, 40, 20], check_etag=False)
        self.assertIsInstance(res_px, list)
        meta_px = json.loads(res_px[0].text)
        self.assertEqual(meta_px["crop_coord_mode"], "pixels")
        self.assertEqual(meta_px["crop_box"], [0, 20, 40, 20])
        self.assertEqual((meta_px["out_width"], meta_px["out_height"]), (40, 20))
        if meta_px["image_mime"] == "image/png":
            w, h, _ct, px0 = _read_png_pixel0(base64.b64decode(res_px[1].data))
            self.assertEqual((w, h), (40, 20))
            self.assertEqual(px0, (0, 0, 255, 200))

        # Validation errors for invalid boxes
        for bad_box in ([0, 0, 0, 10], [-1, 0, 10, 10], [80, 0, 10, 10], [1, 2, 3], "bad"):
            err = media.read_image_crop(quad, bad_box, check_etag=False)
            self.assertIsInstance(err, dict)
            self.assertFalse(err["ok"])
            self.assertEqual(err["code"], "invalid_crop_box")

        # Also verify gui(action='read_image_crop') entrypoint
        gui_res = desktop.gui(action="read_image_crop", value=str(quad), extra="[0, 0, 40, 20]")
        self.assertIsInstance(gui_res, list)
        gui_meta = json.loads(gui_res[0].text)
        self.assertEqual(gui_meta["crop_box"], [0, 0, 40, 20])
        if gui_meta["image_mime"] == "image/png":
            _, _, _, px0 = _read_png_pixel0(base64.b64decode(gui_res[1].data))
            self.assertEqual(px0, (255, 0, 0, 200))

    def test_image_etag_dedup_force_and_crop(self) -> None:
        img = self.tmp / "etag_test.png"
        img.write_bytes(_make_png_bytes(60, 40, rgba=True))
        expected_sha = hashlib.sha256(img.read_bytes()).hexdigest()

        tok = runtime._CHANNEL_CTX.set("cloud:media_w1")
        try:
            # First read encodes and attaches ImageContent
            first = media.read_image(img)
            self.assertIsInstance(first, list)
            self.assertIsInstance(first[1], ImageContent)
            meta1 = json.loads(first[0].text)
            self.assertEqual(meta1["sha256"], expected_sha)

            # Second read returns compact unchanged dict without calling _encode_image_content
            with patch.object(media, "_encode_image_content", side_effect=AssertionError("should not re-encode")):
                second = media.read_image(img)
            self.assertIsInstance(second, dict)
            self.assertEqual(second, {"ok": True, "unchanged": True, "path": str(img.resolve()), "sha256": expected_sha})

            # force=True bypasses ETag and re-attaches ImageContent
            forced = media.read_image(img, force=True)
            self.assertIsInstance(forced, list)
            self.assertIsInstance(forced[1], ImageContent)

            # Crop uses crop_key in extra_key: first crop attaches, same crop dedups, different crop attaches
            crop1 = media.read_image_crop(img, [0, 0, 30, 20])
            self.assertIsInstance(crop1, list)
            with patch.object(media, "_encode_image_content", side_effect=AssertionError("should not re-encode crop")):
                crop1_again = media.read_image_crop(img, [0, 0, 30, 20])
            self.assertIsInstance(crop1_again, dict)
            self.assertTrue(crop1_again["unchanged"])
            self.assertEqual(crop1_again["crop_box"], [0, 0, 30, 20])

            crop2 = media.read_image_crop(img, [30, 0, 30, 20])
            self.assertIsInstance(crop2, list)
            self.assertEqual(json.loads(crop2[0].text)["crop_box"], [30, 0, 30, 20])

            # force=True on crop bypasses ETag
            crop1_forced = media.read_image_crop(img, [0, 0, 30, 20], force=True)
            self.assertIsInstance(crop1_forced, list)
        finally:
            runtime._CHANNEL_CTX.reset(tok)

        # Different caller does NOT hit media_w1's ETag cache
        tok2 = runtime._CHANNEL_CTX.set("cloud:media_w2")
        try:
            other_caller = media.read_image(img)
            self.assertIsInstance(other_caller, list)
        finally:
            runtime._CHANNEL_CTX.reset(tok2)

        # Failed read on corrupt file must NOT poison ETag
        bad = self.tmp / "corrupt.png"
        bad.write_text("not an image", encoding="utf-8")
        fail_res = media.read_image(bad)
        self.assertIsInstance(fail_res, dict)
        self.assertFalse(fail_res["ok"])
        fake_img = ImageContent(type="image", mimeType="image/png", data="YQ==")
        with patch.object(media, "_encode_image_content", return_value=(fake_img, {"image_attached": True})):
            retry_res = media.read_image(bad)
        self.assertIsInstance(retry_res, list)

    @unittest.skipIf(os.name == "nt", "POSIX /tmp local media pointer test")
    def test_local_media_pointer_emission_permissions_cloud_skip_and_ptr_only_mode(self) -> None:
        img = self.tmp / "ptr_test.png"
        img.write_bytes(_make_png_bytes(64, 48, rgba=True, pixel_fn=lambda x, y: (30, 120, 220, 180)))
        ptr_re = re.compile(r"^/tmp/fhm-media-[A-Za-z0-9_-]{8,48}\.(?:webp|png|jpe?g)$")
        ptr_dir = self.media_ptr_dir
        # 1. Local channel (default env): emits _fhm_media_path (0o600) AND still attaches ImageContent
        tok_loc = runtime._CHANNEL_CTX.set("local")
        try:
            with patch.dict(os.environ, {"FAST_HOST_LOCAL_MEDIA_PTR": ""}):
                res_loc = media.read_image(img, force=True)
            self.assertIsInstance(res_loc, list)
            self.assertEqual(len(res_loc), 2)
            self.assertIsInstance(res_loc[1], ImageContent)
            meta_loc = json.loads(res_loc[0].text)
            self.assertIn("_fhm_media_path", meta_loc)
            self.assertRegex(meta_loc["_fhm_media_path"], ptr_re)
            self.assertEqual(meta_loc["local_vision_view_path"], meta_loc["_fhm_media_path"])
            self.assertIn("client:view_file", str(meta_loc.get("vision_hint", "")))
            self.assertEqual(meta_loc["_fhm_media_mime"], meta_loc["image_mime"])
            ptr_name = Path(meta_loc["_fhm_media_path"]).name
            ptr_p = ptr_dir / ptr_name
            self.assertTrue(ptr_p.is_file() and not ptr_p.is_symlink())
            self.assertFalse((Path("/tmp") / ptr_name).exists(), "Isolated media pointer test must not touch host /tmp")
            self.assertEqual(stat.S_IMODE(ptr_p.stat().st_mode), 0o600)
            self.assertEqual(ptr_p.read_bytes(), base64.b64decode(res_loc[1].data))

            # 2. Local channel with FAST_HOST_LOCAL_MEDIA_PTR=1: compact [TextContent] only (no Base64 ImageContent)
            with patch.dict(os.environ, {"FAST_HOST_LOCAL_MEDIA_PTR": "1"}):
                res_ptr_only = media.read_image_crop(img, [0.0, 0.0, 0.5, 0.5], force=True)
            self.assertIsInstance(res_ptr_only, list)
            self.assertEqual(len(res_ptr_only), 1)
            self.assertIsInstance(res_ptr_only[0], TextContent)
            meta_po = json.loads(res_ptr_only[0].text)
            self.assertTrue(meta_po.get("local_media_ptr_only"))
            self.assertRegex(meta_po["_fhm_media_path"], ptr_re)
            crop_name = Path(meta_po["_fhm_media_path"]).name
            ptr_crop = ptr_dir / crop_name
            self.assertTrue(ptr_crop.is_file())
            self.assertFalse((Path("/tmp") / crop_name).exists())
            self.assertEqual(stat.S_IMODE(ptr_crop.stat().st_mode), 0o600)
        finally:
            runtime._CHANNEL_CTX.reset(tok_loc)

        # 3. Cloud channel: NEVER emits _fhm_media_path
        tok_cloud = runtime._CHANNEL_CTX.set("cloud:w1")
        try:
            with patch.dict(os.environ, {"FAST_HOST_LOCAL_MEDIA_PTR": "1"}):
                res_cloud = media.read_image(img, force=True)
            self.assertIsInstance(res_cloud, list)
            self.assertEqual(len(res_cloud), 2)
            meta_cloud = json.loads(res_cloud[0].text)
            self.assertNotIn("_fhm_media_path", meta_cloud)
            self.assertNotIn("local_vision_view_path", meta_cloud)
            self.assertNotIn("_fhm_media_mime", meta_cloud)
        finally:
            runtime._CHANNEL_CTX.reset(tok_cloud)

        # 4. Lazy GC preserves 700s-old files (<20m TTL) and removes stale fhm-media-* AND .fhm-media-*.tmp files > 1200s
        # Strictly inside isolated ptr_dir (never touches host /tmp/fhm-media-*).
        fresh_ptr = ptr_dir / f"fhm-media-fresh{os.getpid()}ab.png"
        fresh_ptr.write_bytes(b"\x89PNG\r\n\x1a\n")
        mid_ts = time.time() - 700.0
        os.utime(fresh_ptr, (mid_ts, mid_ts))
        stale_ptr = ptr_dir / f"fhm-media-stale{os.getpid()}ab.png"
        stale_ptr.write_bytes(b"\x89PNG\r\n\x1a\n")
        old_ts = time.time() - 1300.0
        os.utime(stale_ptr, (old_ts, old_ts))
        fresh_tmp = ptr_dir / f".fhm-media-freshtmp{os.getpid()}.tmp"
        fresh_tmp.write_bytes(b"staging")
        os.utime(fresh_tmp, (mid_ts, mid_ts))
        stale_tmp = ptr_dir / f".fhm-media-staletmp{os.getpid()}.tmp"
        stale_tmp.write_bytes(b"abandoned")
        os.utime(stale_tmp, (old_ts, old_ts))
        media._gc_local_media_pointers(force=True)
        self.assertTrue(fresh_ptr.exists())
        self.assertFalse(stale_ptr.exists())
        self.assertTrue(fresh_tmp.exists())
        self.assertFalse(stale_tmp.exists())

        # 5. Cloud channel still triggers throttled GC on stale hidden .tmp while returning None (no pointer emitted)
        stale_cloud_tmp = ptr_dir / f".fhm-media-cloudgc{os.getpid()}.tmp"
        stale_cloud_tmp.write_bytes(b"orphan")
        os.utime(stale_cloud_tmp, (old_ts, old_ts))
        tok_c2 = runtime._CHANNEL_CTX.set("cloud:w2")
        try:
            with patch.object(media, "_LOCAL_MEDIA_PTR_LAST_GC", 0.0):
                fake_block = ImageContent(type="image", mimeType="image/png", data=base64.b64encode(_make_png_bytes(8, 8)).decode("ascii"))
                self.assertIsNone(media._write_local_media_pointer(fake_block, {"image_mime": "image/png"}))
        finally:
            runtime._CHANNEL_CTX.reset(tok_c2)
        self.assertFalse(stale_cloud_tmp.exists())

    def test_run_media_cmd_bounded_timeout_kills_process_group(self) -> None:
        t0 = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            media._run_media_cmd([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.2)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.5)

    def test_gen_image_and_sync_chat_bounded_timeout_granular_codes_and_lock(self) -> None:
        proj_dir = self.tmp / "media_proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        hung_ego = self.tmp / "hung-media-ego"
        hung_ego.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(10)\n", encoding="utf-8")
        hung_ego.chmod(0o700)

        err_ego = self.tmp / "err-media-ego"
        err_ego.write_text(
            f"#!{sys.executable}\nimport sys\nprint('Error: connect ECONNREFUSED 127.0.0.1:9222', file=sys.stderr)\nsys.exit(1)\n",
            encoding="utf-8",
        )
        err_ego.chmod(0o700)

        # 1. gen_image bounded timeout kills hung subprocess and releases locks cleanly
        with (
            patch.object(media, "EGO_BIN", str(hung_ego)),
            patch.object(media, "BG_LOG_DIR", self.tmp),
            patch.object(media, "_MEDIA_PROC_TIMEOUT_SEC", 0.25),
            patch.object(media, "CLOUD_FG_DEADLINE_SEC", 2.0),
        ):
            t0 = time.monotonic()
            r_to = media._run_gen_project_image(proj_dir, proj_dir / "out.png", "a cat", [])
            elapsed = time.monotonic() - t0
        self.assertFalse(r_to["ok"])
        self.assertEqual(r_to.get("code"), "gen_image_timeout")
        self.assertTrue(r_to.get("timed_out"))
        self.assertLess(elapsed, 2.5)
        self.assertTrue(media._MEDIA_EGO_THREAD_LOCK.acquire(blocking=False))
        media._MEDIA_EGO_THREAD_LOCK.release()

        # 2. gen_image granular error code on browser crash/refused
        with (
            patch.object(media, "EGO_BIN", str(err_ego)),
            patch.object(media, "BG_LOG_DIR", self.tmp),
        ):
            r_err = media._run_gen_project_image(proj_dir, proj_dir / "out2.png", "a dog", [])
        self.assertFalse(r_err["ok"])
        self.assertEqual(r_err.get("code"), "browser_not_running")

        # 3. sync_chat_images acquires shared media lock (returns media_lock_busy when contended)
        self.assertTrue(media._MEDIA_EGO_THREAD_LOCK.acquire(blocking=False))
        try:
            with (
                patch.object(media, "EGO_BIN", str(err_ego)),
                patch.object(media, "BG_LOG_DIR", self.tmp),
                patch.object(media, "_MEDIA_FLOCK_TIMEOUT_SEC", 0.1),
            ):
                r_busy = media._run_sync_chat_images(proj_dir, proj_dir / "chat", "", "", "all")
            self.assertFalse(r_busy["ok"])
            self.assertEqual(r_busy.get("code"), "media_lock_busy")
        finally:
            media._MEDIA_EGO_THREAD_LOCK.release()

        # 4. sync_chat_images bounded timeout kills hung subprocess and releases locks cleanly
        with (
            patch.object(media, "EGO_BIN", str(hung_ego)),
            patch.object(media, "BG_LOG_DIR", self.tmp),
            patch.object(media, "_MEDIA_PROC_TIMEOUT_SEC", 0.25),
            patch.object(media, "CLOUD_FG_DEADLINE_SEC", 2.0),
        ):
            t1 = time.monotonic()
            r_sync_to = media._run_sync_chat_images(proj_dir, proj_dir / "chat2", "", "", "all")
            elapsed_sync = time.monotonic() - t1
        self.assertFalse(r_sync_to["ok"])
        self.assertEqual(r_sync_to.get("code"), "sync_timeout")
        self.assertTrue(r_sync_to.get("timed_out"))
        self.assertLess(elapsed_sync, 2.5)
        self.assertTrue(media._MEDIA_EGO_THREAD_LOCK.acquire(blocking=False))
        media._MEDIA_EGO_THREAD_LOCK.release()


class PythonReplIsolationTests(_RuntimeStateResetMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fhm-wa-py-")
        self.tmp = Path(self._td.name)
        self.ws_root = self.tmp / "Workspaces"
        self.ws_root.mkdir(parents=True, exist_ok=True)
        self.media_ptr_dir = self._isolate_test_env(self.tmp)
        self._reset_multi_agent_state()

    def tearDown(self) -> None:
        python_repl._shutdown_all_py_workers()
        self._reset_multi_agent_state()
        self._td.cleanup()

    def test_solo_default_session_preserved_vs_multi_agent_auto_scoping(self) -> None:
        with (
            patch.object(runtime, "WORKSPACES_ROOT", self.ws_root),
            patch.object(workspace, "WORKSPACES_ROOT", self.ws_root),
            patch.object(python_repl, "WORKSPACES_ROOT", self.ws_root),
        ):
            # 1. Solo mode: is_multi_agent_active() is False -> default/omitted session unchanged
            self.assertFalse(runtime.is_multi_agent_active())
            tok_solo = runtime._CHANNEL_CTX.set("local")
            try:
                r1 = python_repl.py("solo_var = 42", project="py-iso")
                self.assertTrue(r1["ok"], r1.get("stderr"))
                self.assertNotIn("session_id", r1)
                r2 = python_repl.py("print(solo_var)", project="py-iso")
                self.assertEqual(r2["stdout"].strip(), "42")
                # Explicit "default" stays "default" in solo mode
                eff, auto, _ = python_repl._resolve_py_session_id("default")
                self.assertEqual((eff, auto), ("default", False))
            finally:
                runtime._CHANNEL_CTX.reset(tok_solo)

            # 2. Multi-agent active: default/omitted/None session_id auto-scopes per caller_id
            runtime.mark_multi_agent_activity("cloud:w1")
            runtime.mark_multi_agent_activity("cloud:w2")
            self.assertTrue(runtime.is_multi_agent_active())

            def _run_as(ch: str, code: str, **kw):
                t = runtime._CHANNEL_CTX.set(ch)
                try:
                    return python_repl.py(code, project="py-iso", **kw)
                finally:
                    runtime._CHANNEL_CTX.reset(t)

            w1_set = _run_as("cloud:w1", "agent_val = 'W1'")
            self.assertTrue(w1_set["ok"], w1_set.get("stderr"))
            self.assertEqual(w1_set.get("session_id"), "default__cloud_w1")

            # w2 with "default" does NOT see w1's globals and gets its own default__cloud_w2 namespace
            w2_set = _run_as("cloud:w2", "assert 'agent_val' not in globals(); agent_val = 'W2'", session_id="default")
            self.assertTrue(w2_set["ok"], w2_set.get("stderr"))
            self.assertEqual(w2_set.get("session_id"), "default__cloud_w2")

            # w1 & w2 each retain their own state across calls (including session_id=None)
            self.assertEqual(_run_as("cloud:w1", "print(agent_val)", session_id=None)["stdout"].strip(), "W1")
            self.assertEqual(_run_as("cloud:w2", "print(agent_val)")["stdout"].strip(), "W2")

            # Concurrent workers with distinct agent_ids run without variable collisions
            def _worker(idx: int) -> str:
                ch = f"cloud:par_{idx}"
                runtime.mark_multi_agent_activity(ch)
                r = _run_as(ch, f"import time; x = {idx}; time.sleep(0.08); print(x)")
                self.assertTrue(r["ok"], r)
                self.assertEqual(r.get("session_id"), f"default__cloud_par_{idx}")
                return r["stdout"].strip()

            with ThreadPoolExecutor(max_workers=4) as pool:
                outs = list(pool.map(_worker, range(4)))
            self.assertEqual(outs, ["0", "1", "2", "3"])

            # 3. Explicit custom session_id is NOT rewritten even in multi-agent mode
            c1 = _run_as("cloud:w1", "shared_v = 'SHARED'", session_id="custom_team")
            self.assertTrue(c1["ok"], c1.get("stderr"))
            self.assertNotIn("session_id", c1)
            c2 = _run_as("cloud:w2", "print(shared_v)", session_id="custom_team")
            self.assertTrue(c2["ok"], c2.get("stderr"))
            self.assertEqual(c2["stdout"].strip(), "SHARED")

            # 4. host.read_image_crop works inside py SDK and preserves agent_id in channel ctx
            proj_dir = workspace._resolve_project_dir("py-iso")
            sample_img = proj_dir / "sample.png"
            sample_img.write_bytes(_make_png_bytes(40, 40, rgba=True))
            sdk_res = _run_as(
                "cloud:w1",
                "r = host.read_image_crop('sample.png', [0.0, 0.0, 0.5, 0.5])\n"
                "assert r['ok'] and r['crop_box'] == [0, 0, 20, 20], r\n"
                "print('SDK_CROP_OK')",
            )
            self.assertTrue(sdk_res["ok"], sdk_res.get("stderr"))
            self.assertIn("SDK_CROP_OK", sdk_res["stdout"])

    def test_subprocess_worker_persistence_reverse_rpc_hard_kill_and_no_gil_starvation(self) -> None:
        with (
            patch.object(runtime, "WORKSPACES_ROOT", self.ws_root),
            patch.object(workspace, "WORKSPACES_ROOT", self.ws_root),
            patch.object(python_repl, "WORKSPACES_ROOT", self.ws_root),
        ):
            parent_pid = os.getpid()

            # 1. Persistent subprocess PID stays constant across calls and resets cleanly on reset=True
            r_pid1 = python_repl.py("import os; persistent_x = 123; print(os.getpid())", project="py-sub")
            self.assertTrue(r_pid1["ok"], r_pid1.get("stderr"))
            worker_pid1 = int(r_pid1["stdout"].strip())
            self.assertNotEqual(worker_pid1, parent_pid)

            r_pid2 = python_repl.py("import os; print(os.getpid(), persistent_x)", project="py-sub")
            self.assertTrue(r_pid2["ok"], r_pid2.get("stderr"))
            self.assertEqual(r_pid2["stdout"].strip(), f"{worker_pid1} 123")

            r_reset = python_repl.py(
                "import os; assert 'persistent_x' not in globals(); print(os.getpid())",
                project="py-sub",
                reset=True,
            )
            self.assertTrue(r_reset["ok"], r_reset.get("stderr"))
            worker_pid2 = int(r_reset["stdout"].strip())
            self.assertNotEqual(worker_pid2, parent_pid)
            self.assertNotEqual(worker_pid2, worker_pid1)

            # 2. Bidirectional reverse-RPC: host.write / host.read / host.batch run in parent process
            r_rpc = python_repl.py(
                "w = host.write('rpc_note.txt', 'hello-from-worker')\n"
                "assert w['ok'], w\n"
                "rd = host.read('rpc_note.txt')\n"
                "assert rd['ok'] and 'hello-from-worker' in rd['content'], rd\n"
                "b = host.batch([{'tool': 'fs', 'args': {'action': 'list'}}])\n"
                "assert b['ok'], b\n"
                "print('RPC_OK')",
                project="py-sub",
            )
            self.assertTrue(r_rpc["ok"], r_rpc.get("stderr"))
            self.assertIn("RPC_OK", r_rpc["stdout"])
            self.assertEqual(
                (workspace._resolve_project_dir("py-sub") / "rpc_note.txt").read_text(encoding="utf-8"),
                "hello-from-worker",
            )

            # 3. Hard proc.kill() on runaway pure-Python infinite loop + clean recovery on next call
            t_kill0 = time.monotonic()
            r_loop = python_repl.py("while True:\n    pass", project="py-sub", timeout_sec=0.25)
            kill_elapsed = time.monotonic() - t_kill0
            self.assertFalse(r_loop["ok"])
            self.assertEqual(r_loop.get("code"), "py_timeout")
            self.assertTrue(r_loop.get("timed_out"))
            self.assertLess(kill_elapsed, 2.0)

            r_recover = python_repl.py("print('RECOVERED')", project="py-sub")
            self.assertTrue(r_recover["ok"], r_recover.get("stderr"))
            self.assertEqual(r_recover["stdout"].strip(), "RECOVERED")

            # 4. Heavy pure-Python CPU loop in py MUST NOT starve parent asyncio event loop (no GIL lockup)
            cpu_code = (
                "import time\n"
                "t0 = time.monotonic()\n"
                "acc = 0\n"
                "while time.monotonic() - t0 < 0.45:\n"
                "    for i in range(50000):\n"
                "        acc += (i * i) & 0xFFFF\n"
                "print(acc)\n"
            )
            cpu_res: dict[str, Any] = {}

            def _run_cpu() -> None:
                cpu_res.update(python_repl.py(cpu_code, project="py-sub", session_id="cpu_gil"))

            async def _measure_event_loop() -> tuple[int, float]:
                t = threading.Thread(target=_run_cpu, daemon=True)
                t.start()
                ticks = 0
                max_gap = 0.0
                prev = time.monotonic()
                while t.is_alive():
                    await asyncio.sleep(0.015)
                    now = time.monotonic()
                    max_gap = max(max_gap, now - prev)
                    prev = now
                    ticks += 1
                t.join(timeout=3.0)
                return ticks, max_gap

            ticks, max_gap = asyncio.run(_measure_event_loop())
            self.assertTrue(cpu_res.get("ok"), cpu_res)
            self.assertGreaterEqual(ticks, 10, f"Event loop starved during CPU loop (only {ticks} ticks)")
            self.assertLess(max_gap, 0.25, f"Event loop stall detected ({max_gap:.3f}s)")

    def test_batch_py_enforces_hard_timeout_even_on_infinite_and_c_regex_loops(self) -> None:
        with (
            patch.object(runtime, "WORKSPACES_ROOT", self.ws_root),
            patch.object(workspace, "WORKSPACES_ROOT", self.ws_root),
            patch.object(python_repl, "WORKSPACES_ROOT", self.ws_root),
        ):
            # 1. Omitted timeout_sec inside batch() enforces bounded CLOUD_FG_DEADLINE_SEC with hard SIGKILL
            with patch.object(python_repl, "CLOUD_FG_DEADLINE_SEC", 0.25):
                t0 = time.monotonic()
                res_inf = batch_mod.batch(
                    calls=[{"tool": "py", "args": {"code": "while True:\n    pass", "project": "py-batch-to"}}]
                )
                elapsed = time.monotonic() - t0
            self.assertFalse(res_inf["ok"])
            sub0 = res_inf["results"][0]["result"]
            self.assertEqual(sub0.get("code"), "py_timeout")
            self.assertTrue(sub0.get("timed_out"))
            self.assertLess(elapsed, 2.5)

            # 2. Explicit timeout_sec inside batch() hard-kills C-level backtracking regex loop
            t1 = time.monotonic()
            res_re = batch_mod.batch(
                calls=[
                    {
                        "tool": "py",
                        "args": {
                            "code": "import re; re.match(r'(a+)+b', 'a' * 42)",
                            "project": "py-batch-to",
                            "timeout_sec": 0.25,
                        },
                    }
                ]
            )
            elapsed_re = time.monotonic() - t1
            self.assertFalse(res_re["ok"])
            sub1 = res_re["results"][0]["result"]
            self.assertEqual(sub1.get("code"), "py_timeout")
            self.assertTrue(sub1.get("timed_out"))
            self.assertLess(elapsed_re, 2.5)

            # 3. Worker recovers cleanly on subsequent batch call
            res_ok = batch_mod.batch(
                calls=[{"tool": "py", "args": {"code": "print('BATCH_RECOVERED')", "project": "py-batch-to"}}]
            )
            self.assertTrue(res_ok["ok"], res_ok)
            self.assertIn("BATCH_RECOVERED", res_ok["results"][0]["result"]["stdout"])

    def test_wave_b2_promoted_py_stop_fn_timeout_race_and_ipc_guards(self) -> None:
        import io
        from tools import shell as shell_mod

        self.assertGreaterEqual(python_repl._PY_MAX_WORKERS, 48)

        # 1. _ipc_json_safe circular-ref + max_depth guards (shared DAG refs preserved!)
        cyc_list: list[Any] = [1]
        cyc_list.append(cyc_list)
        safe_list = python_repl._ipc_json_safe(cyc_list)
        self.assertEqual(safe_list, [1, "<circular list>"])

        cyc_dict: dict[str, Any] = {"a": 1}
        cyc_dict["self"] = cyc_dict
        safe_dict = python_repl._ipc_json_safe(cyc_dict)
        self.assertEqual(safe_dict, {"a": 1, "self": "<circular dict>"})

        shared = [10, 20]
        self.assertEqual(python_repl._ipc_json_safe([shared, shared]), [[10, 20], [10, 20]])

        deep: Any = "leaf"
        for _ in range(10):
            deep = [deep]
        safe_deep = python_repl._ipc_json_safe(deep, max_depth=3)
        self.assertIn("max_depth(3) exceeded", json.dumps(safe_deep))

        # 2. >64MB IPC frame raises PyIPCFrameTooLargeError (and surfaces code='py_ipc_frame_too_large')
        oversized_hdr = struct.pack(">I", python_repl._PY_IPC_MAX_FRAME_BYTES + 1)
        with self.assertRaises(python_repl.PyIPCFrameTooLargeError):
            python_repl._ipc_read_frame(io.BytesIO(oversized_hdr))

        with patch.object(python_repl, "_PY_IPC_MAX_FRAME_BYTES", 64):
            with self.assertRaises(python_repl.PyIPCFrameTooLargeError):
                python_repl._ipc_write_frame(io.BytesIO(), {"big": "x" * 200})

        with (
            patch.object(runtime, "WORKSPACES_ROOT", self.ws_root),
            patch.object(workspace, "WORKSPACES_ROOT", self.ws_root),
            patch.object(python_repl, "WORKSPACES_ROOT", self.ws_root),
            patch.object(execution, "_send_macos_banner"),
        ):
            # 3. Promoted-to-bg py job registers stop_fn and bg(action='stop') kills subprocess cleanly
            with patch.object(python_repl, "CLOUD_FG_DEADLINE_SEC", 0.12):
                r_prom = python_repl.py(
                    "import time\ntime.sleep(30)\nprint('SHOULD_NOT_FINISH')",
                    project="py-stop-b2",
                    timeout_sec=30,
                )
            self.assertTrue(r_prom["ok"], r_prom)
            self.assertTrue(r_prom.get("promoted_to_bg"), r_prom)
            bg_name = r_prom["bg_name"]
            with execution._BG_REG_LOCK:
                entry = runtime._BG.get(bg_name)
            self.assertIsNotNone(entry)
            assert entry is not None
            self.assertTrue(callable(entry.get("stop_fn")))

            t0 = time.monotonic()
            r_stop = shell_mod.bg(action="stop", name=bg_name, project="py-stop-b2")
            stop_elapsed = time.monotonic() - t0
            self.assertTrue(r_stop.get("ok"), r_stop)
            self.assertTrue(r_stop.get("stopped"), r_stop)
            self.assertFalse(r_stop.get("running", True))
            self.assertLess(stop_elapsed, 3.0)

            # Worker respawns cleanly on next py call
            r_after = python_repl.py("print('AFTER_STOP_OK')", project="py-stop-b2")
            self.assertTrue(r_after["ok"], r_after)
            self.assertEqual(r_after["stdout"].strip(), "AFTER_STOP_OK")

            # 4. Timeout close-stream race (ValueError/OSError on closed pipe) ALWAYS returns code='py_timeout'
            def _racy_read(fh):
                time.sleep(0.05)
                raise ValueError("I/O operation on closed file.")

            proj_dir = workspace._resolve_project_dir("py-stop-b2")
            w = python_repl._PyWorkerProc("race-key", proj_dir=proj_dir, allow_outside=True)
            self.addCleanup(w.close, force=True)
            to_evt = threading.Event()
            to_evt.set()
            with patch.object(python_repl, "_ipc_read_frame", side_effect=_racy_read):
                res_race = w.execute(
                    req_id="req-race-1",
                    code="x = 1",
                    cwd=str(proj_dir),
                    project="py-stop-b2",
                    allow_outside=True,
                    host_sdk=None,
                    out_buf=python_repl._LockedBuffer(),
                    err_buf=python_repl._LockedBuffer(),
                    timeout_sec=0.1,
                    timed_out_evt=to_evt,
                )
            self.assertFalse(res_race["ok"])
            self.assertEqual(res_race.get("code"), "py_timeout")
            self.assertTrue(res_race.get("timed_out"))

            # 5. End-to-end py_ipc_frame_too_large error surfacing
            w2 = python_repl._PyWorkerProc("bigframe-key", proj_dir=proj_dir, allow_outside=True)
            self.addCleanup(w2.close, force=True)
            with patch.object(
                python_repl,
                "_ipc_read_frame",
                side_effect=python_repl.PyIPCFrameTooLargeError(70 * 1024 * 1024, 64 * 1024 * 1024),
            ):
                res_big = w2.execute(
                    req_id="req-big-1",
                    code="x = 1",
                    cwd=str(proj_dir),
                    project="py-stop-b2",
                    allow_outside=True,
                    host_sdk=None,
                    out_buf=python_repl._LockedBuffer(),
                    err_buf=python_repl._LockedBuffer(),
                )
            self.assertFalse(res_big["ok"])
            self.assertEqual(res_big.get("code"), "py_ipc_frame_too_large")


class BrowserIsolationAndFlockTests(_RuntimeStateResetMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fhm-wa-ego-")
        self.tmp = Path(self._td.name)
        self.ws_root = self.tmp / "Workspaces"
        self.ws_root.mkdir(parents=True, exist_ok=True)
        self.media_ptr_dir = self._isolate_test_env(self.tmp)
        self._reset_multi_agent_state()

    def tearDown(self) -> None:
        python_repl._shutdown_all_py_workers()
        self._reset_multi_agent_state()
        self._td.cleanup()

    def test_ego_multi_agent_space_and_page_label_auto_isolation(self) -> None:
        proj_dir = self.ws_root / "webproj"
        proj_dir.mkdir(parents=True, exist_ok=True)

        # Solo mode: no agent suffix
        self.assertFalse(runtime.is_multi_agent_active())
        sp_solo, lbl_solo, iso_solo = browser._resolve_ego_isolation("gemini-agent", "", proj_dir, "webproj")
        self.assertEqual((sp_solo, lbl_solo, iso_solo), ("proj:webproj", "", False))

        # Multi-agent active: isolates default space & page_label by sanitized agent_id
        runtime.mark_multi_agent_activity("cloud:worker-1")
        tok1 = runtime._CHANNEL_CTX.set("cloud:worker-1")
        try:
            sp1, lbl1, iso1 = browser._resolve_ego_isolation("gemini-agent", "", proj_dir, "webproj")
            self.assertEqual((sp1, lbl1, iso1), ("proj:webproj:worker-1", "p_worker-1", True))
            # Explicit space and explicit page_label are preserved untouched
            sp_exp, lbl_exp, iso_exp = browser._resolve_ego_isolation("shared-space", "tab-a", proj_dir, "webproj")
            self.assertEqual((sp_exp, lbl_exp, iso_exp), ("shared-space", "tab-a", False))
        finally:
            runtime._CHANNEL_CTX.reset(tok1)

        tok2 = runtime._CHANNEL_CTX.set("cloud:worker-2")
        try:
            sp2, lbl2, iso2 = browser._resolve_ego_isolation("gemini-agent", "", proj_dir, "webproj")
            self.assertEqual((sp2, lbl2, iso2), ("proj:webproj:worker-2", "p_worker-2", True))
            self.assertNotEqual(sp1, sp2)
            self.assertNotEqual(lbl1, lbl2)
        finally:
            runtime._CHANNEL_CTX.reset(tok2)

    def test_ego_unique_screenshot_filenames_and_isolated_js_generation(self) -> None:
        fake_ego = self.tmp / "fake-ego"
        fake_ego.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_ego.chmod(0o700)

        captured_scripts: list[str] = []
        created_paths: list[Path] = []

        def _fake_run_ego(js_code, timeout_sec, proj_dir, project, label, *, json_result=False, cwd_override=None):
            captured_scripts.append(js_code)
            m = re.search(r'path:\s*"([^"]+\.png)"', js_code)
            assert m, f"Expected screenshot path in JS: {js_code}"
            out_p = Path(m.group(1))
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(_make_png_bytes(32, 24, rgba=True))
            created_paths.append(out_p)
            return {
                "ok": True,
                "ms": 5.0,
                "stdout": json.dumps(
                    {
                        "ok": True,
                        "space_id": "sp1",
                        "page": "p_w1",
                        "path": str(out_p),
                        "bytes": out_p.stat().st_size,
                        "url": "https://example.com",
                    }
                ),
            }

        runtime.mark_multi_agent_activity("cloud:w1")
        tok = runtime._CHANNEL_CTX.set("cloud:w1")
        try:
            with (
                patch.object(browser, "EGO_BIN", str(fake_ego)),
                patch.object(browser, "_run_ego_nodejs", side_effect=_fake_run_ego),
                patch.object(browser, "BG_LOG_DIR", self.tmp),
                patch.object(runtime, "WORKSPACES_ROOT", self.ws_root),
                patch.object(workspace, "WORKSPACES_ROOT", self.ws_root),
                patch.object(browser, "WORKSPACES_ROOT", self.ws_root),
            ):
                # Call twice: once omitting output_path, once with legacy fixed default "/tmp/fast-ego-shot.png"
                r1 = browser.ego(action="screenshot", project="shotproj")
                r2 = browser.ego(action="screenshot", project="shotproj", output_path="/tmp/fast-ego-shot.png")
            self.assertIsInstance(r1, list)
            self.assertIsInstance(r2, list)
            p1 = Path(json.loads(r1[0].text)["path"])
            p2 = Path(json.loads(r2[0].text)["path"])
            self.assertNotEqual(p1, p2)
            for p in (p1, p2):
                self.assertIn(f"-{os.getpid()}-", p.name)
                self.assertNotEqual(p.name, "ego-shot.png")
                self.assertNotEqual(p.name, "fast-ego-shot.png")
            # Confirm JS targeted isolated space & page_label
            self.assertIn('taskSpace("proj:shotproj:w1")', captured_scripts[0])
            self.assertIn('task.page("p_w1" || "p1")', captured_scripts[0])
        finally:
            runtime._CHANNEL_CTX.reset(tok)

    @unittest.skipIf(os.name == "nt", "fcntl.flock cross-process test is POSIX-only")
    def test_ego_state_flock_cross_process_bounded_timeout(self) -> None:
        lock_key = f"xproc_{os.getpid()}"
        with patch.object(browser, "BG_LOG_DIR", self.tmp):
            lock_file = self.tmp / "ego-locks" / f"fast-host-{lock_key}.lock"
            lock_file.parent.mkdir(parents=True, exist_ok=True)
            ready_file = self.tmp / "ready"
            release_file = self.tmp / "release"

            holder_code = (
                "import fcntl, pathlib, time\n"
                f"lf = pathlib.Path({str(lock_file)!r})\n"
                f"rf = pathlib.Path({str(ready_file)!r})\n"
                f"rel = pathlib.Path({str(release_file)!r})\n"
                "fh = open(lf, 'a+b')\n"
                "fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
                "rf.write_text('locked')\n"
                "t0 = time.monotonic()\n"
                "while not rel.exists() and time.monotonic() - t0 < 5.0:\n"
                "    time.sleep(0.02)\n"
                "fcntl.flock(fh.fileno(), fcntl.LOCK_UN)\n"
                "fh.close()\n"
            )
            proc = subprocess.Popen([sys.executable, "-c", holder_code])
            try:
                t0 = time.monotonic()
                while not ready_file.exists() and time.monotonic() - t0 < 3.0:
                    time.sleep(0.02)
                self.assertTrue(ready_file.exists(), "Child failed to acquire flock")

                t_start = time.monotonic()
                with self.assertRaises(TimeoutError):
                    with browser._ego_state_flock(lock_key, timeout_sec=0.15):
                        pass
                elapsed = time.monotonic() - t_start
                self.assertLess(elapsed, 2.0)

                release_file.write_text("go")
                proc.wait(timeout=3.0)

                with browser._ego_state_flock(lock_key, timeout_sec=1.0) as acquired:
                    self.assertEqual(acquired, lock_file)
            finally:
                release_file.write_text("go")
                proc.wait(timeout=3.0)

    def test_ego_standalone_scratch_fallback_and_nodejs_granular_diagnostics(self) -> None:
        fake_ego = self.tmp / "fake-ego-diag"
        fake_ego.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_ego.chmod(0o700)

        captured_calls: list[dict[str, Any]] = []

        def _fake_run_nodejs(js_code, timeout_sec, proj_dir, project, label, *, json_result=False, cwd_override=None):
            captured_calls.append(
                {"js": js_code, "timeout_sec": timeout_sec, "proj_dir": proj_dir, "label": label, "cwd": cwd_override}
            )
            if label == "ego.nodejs":
                return {"ok": True, "ms": 3.0, "stdout": "NODE_OK"}
            return {
                "ok": True,
                "ms": 4.0,
                "stdout": json.dumps(
                    {
                        "ok": True,
                        "space_id": "scratch",
                        "page": "p1",
                        "tabs_count": 1,
                        "url": "https://example.com",
                        "title": "Example",
                        "snapshot": "ok",
                    }
                ),
            }

        req_err = {"ok": False, "code": "project_required", "error": "No active project selected."}
        with (
            patch.object(browser, "EGO_BIN", str(fake_ego)),
            patch.object(browser, "BG_LOG_DIR", self.tmp),
            patch.object(browser, "_require_project_or_outside", return_value=(None, req_err)),
            patch.object(browser, "_run_ego_nodejs", side_effect=_fake_run_nodejs),
        ):
            r_open = browser.ego(action="open_read", url="https://example.com", project="")
            r_tabs = browser.ego(action="tabs", project="")
            r_node = browser.ego(action="nodejs", script="console.log('hi')", project="")

        self.assertTrue(r_open["ok"], r_open)
        self.assertTrue(r_tabs["ok"], r_tabs)
        self.assertTrue(r_node["ok"], r_node)
        expected_dir = (self.tmp / "ego").resolve()
        self.assertTrue(expected_dir.is_dir())
        self.assertIn('taskSpace("scratch")', captured_calls[0]["js"])
        self.assertIn('taskSpace("scratch")', captured_calls[1]["js"])
        self.assertEqual(captured_calls[0]["cwd"], expected_dir)
        self.assertEqual(captured_calls[2]["cwd"], expected_dir)
        # Default nodejs timeout is bounded <= CLOUD_FG_DEADLINE_SEC (15s <= 18s)
        self.assertEqual(captured_calls[2]["timeout_sec"], 15)

        # Granular stderr error classification on ego(action='nodejs')
        cases = [
            ({"ok": False, "timeout": True, "stderr": "Timed out after 1s"}, "nodejs_timeout"),
            ({"ok": False, "exit_code": 1, "stderr": "SyntaxError: Unexpected token '}'"}, "nodejs_syntax_error"),
            (
                {"ok": False, "exit_code": 1, "stderr": "Error: connect ECONNREFUSED 127.0.0.1:9222"},
                "browser_not_running",
            ),
            (
                {
                    "ok": False,
                    "exit_code": 1,
                    "stderr": "Error: Target page, context or browser has been closed",
                },
                "page_closed",
            ),
        ]
        for raw_res, expected_code in cases:
            with (
                patch.object(browser, "EGO_BIN", str(fake_ego)),
                patch.object(browser, "BG_LOG_DIR", self.tmp),
                patch.object(browser, "_require_project_or_outside", return_value=(None, req_err)),
                patch.object(browser, "_run_ego_nodejs", return_value=dict(raw_res)),
            ):
                tagged = browser.ego(action="nodejs", script="broken()", project="")
            self.assertFalse(tagged["ok"])
            self.assertEqual(tagged["code"], expected_code, tagged)

        # Real hung nodejs subprocess with timeout_sec=1 returns nodejs_timeout (never promotes to bg)
        hung_cli = self.tmp / "hung-ego"
        hung_cli.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(10)\n", encoding="utf-8")
        hung_cli.chmod(0o700)
        with (
            patch.object(browser, "EGO_BIN", str(hung_cli)),
            patch.object(browser, "BG_LOG_DIR", self.tmp),
            patch.object(browser, "_require_project_or_outside", return_value=(None, req_err)),
        ):
            t0 = time.monotonic()
            r_to = browser.ego(action="nodejs", script="await new Promise(() => {})", project="", timeout_sec=1)
            elapsed = time.monotonic() - t0
        self.assertFalse(r_to["ok"])
        self.assertEqual(r_to["code"], "nodejs_timeout")
        self.assertTrue(r_to.get("timed_out"))
        self.assertFalse(r_to.get("promoted_to_bg", False))
        self.assertLess(elapsed, 4.0)

    def test_ego_state_flock_stays_held_across_bg_promotion_until_child_exits(self) -> None:
        slow_cli = self.tmp / "slow-ego-bg"
        slow_cli.write_text(
            f"#!{sys.executable}\nimport json, time\ntime.sleep(0.45)\nprint(json.dumps({{'ok': True}}))\n",
            encoding="utf-8",
        )
        slow_cli.chmod(0o700)

        with (
            patch.object(browser, "EGO_BIN", str(slow_cli)),
            patch.object(browser, "BG_LOG_DIR", self.tmp),
            patch.object(browser, "CLOUD_FG_DEADLINE_SEC", 0.05),
            patch.object(runtime, "WORKSPACES_ROOT", self.ws_root),
            patch.object(workspace, "WORKSPACES_ROOT", self.ws_root),
            patch.object(browser, "WORKSPACES_ROOT", self.ws_root),
            patch.object(execution, "_send_macos_banner"),
        ):
            r = browser.ego(action="nodejs", script="console.log(1)", project="bg-flock", timeout_sec=5)
            self.assertTrue(r.get("ok"), r)
            self.assertTrue(r.get("promoted_to_bg"), r)
            bg_name = r["bg_name"]
            lock_key = "ego-nodejs-proj:bg-flock"

            # While the background child is STILL running, BOTH unified ego-space-<space> and legacy alias lock stay held!
            self.assertEqual(browser._canonical_ego_lock_key("ego-nodejs-proj:bg-flock"), "ego-space-proj:bg-flock")
            with self.assertRaises(TimeoutError):
                with browser._ego_state_flock("ego-space-proj:bg-flock", timeout_sec=0.08):
                    pass
            with self.assertRaises(TimeoutError):
                with browser._ego_state_flock(lock_key, timeout_sec=0.08):
                    pass

            # Once background child exits, reaper thread releases the unified lock cleanly.
            proc = runtime._BG[bg_name]["proc"]
            proc.wait(timeout=3.0)
            with browser._ego_state_flock("ego-space-proj:bg-flock", timeout_sec=1.5) as lf:
                self.assertTrue(lf.exists())

    def test_ego_nodejs_and_click_share_unified_space_lock_and_parallel_spaces(self) -> None:
        fake_ego = self.tmp / "fake-ego-unif"
        fake_ego.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_ego.chmod(0o700)

        with (
            patch.object(browser, "EGO_BIN", str(fake_ego)),
            patch.object(browser, "BG_LOG_DIR", self.tmp),
            patch.object(runtime, "WORKSPACES_ROOT", self.ws_root),
            patch.object(workspace, "WORKSPACES_ROOT", self.ws_root),
            patch.object(browser, "WORKSPACES_ROOT", self.ws_root),
        ):
            # Hold unified ego-space-proj:shared-lock (as ego.nodejs does) -> ego.click on same space contends!
            with browser._ego_state_flock("ego-space-proj:shared-lock", timeout_sec=1.0):
                t0 = time.monotonic()
                r_busy = browser.ego(action="click", ref="#btn", project="shared-lock", timeout_sec=0.12)
                elapsed = time.monotonic() - t0
                self.assertFalse(r_busy["ok"])
                self.assertEqual(r_busy.get("code"), "ego_lock_timeout")
                self.assertLess(elapsed, 2.0)

                # Distinct space acquires its own lock in parallel without blocking!
                with browser._ego_state_flock("ego-space-proj:other-space", timeout_sec=0.5) as other_lf:
                    self.assertTrue(other_lf.exists())

            # Default idle TTL is generous (>= 3600s per high-concurrency directive)
            self.assertGreaterEqual(browser.EGO_SPACE_IDLE_TTL_SEC, 3600.0)


class DesktopScreenshotPathTests(_RuntimeStateResetMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fhm-wa-gui-")
        self.tmp = Path(self._td.name)
        self.media_ptr_dir = self._isolate_test_env(self.tmp)
        self._reset_multi_agent_state()

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_make_unique_screenshot_path_produces_distinct_pid_uuid_files(self) -> None:
        p1 = desktop._make_unique_screenshot_path(prefix="fast-host-screen-")
        p2 = desktop._make_unique_screenshot_path(prefix="fast-host-screen-")
        try:
            self.assertNotEqual(p1, p2)
            self.assertIn(f"-{os.getpid()}-", p1.name)
            self.assertIn(f"-{os.getpid()}-", p2.name)
            self.assertNotEqual(p1.name, "fast-host-screen.png")
            self.assertTrue(p1.exists() and p2.exists())
        finally:
            desktop._unlink_quietly(p1)
            desktop._unlink_quietly(p2)

    @unittest.skipIf(os.name == "nt", "macOS screencapture path test")
    def test_gui_capture_screen_and_ocr_window_unique_paths_and_error_cleanup(self) -> None:
        seen_paths: list[Path] = []

        def _ok_screencap(cmd, timeout_sec=10, **kw):
            out = Path(cmd[-1])
            seen_paths.append(out)
            out.write_bytes(_make_png_bytes(40, 30, rgba=True))
            return {"ok": True, "ms": 4.0, "stdout": "", "stderr": ""}

        with patch.object(desktop, "_exec", side_effect=_ok_screencap):
            r1 = desktop.gui(action="capture_screen")
            r2 = desktop.gui(action="capture_screen")
        try:
            self.assertIsInstance(r1, list)
            self.assertIsInstance(r2, list)
            p1 = Path(json.loads(r1[0].text)["path"])
            p2 = Path(json.loads(r2[0].text)["path"])
            self.assertNotEqual(p1, p2)
            self.assertNotEqual(p1.name, "fast-host-screen.png")
            self.assertIn(f"-{os.getpid()}-", p1.name)
            self.assertIn(f"-{os.getpid()}-", p2.name)
        finally:
            for p in seen_paths:
                desktop._unlink_quietly(p)

        # Failed capture_screen MUST clean up the mkstemp file
        failed_paths: list[Path] = []

        def _fail_screencap(cmd, timeout_sec=10, **kw):
            failed_paths.append(Path(cmd[-1]))
            return {"ok": False, "error": "screencapture failed"}

        with patch.object(desktop, "_exec", side_effect=_fail_screencap):
            rf = desktop.gui(action="capture_screen")
        self.assertIsInstance(rf, dict)
        self.assertFalse(rf["ok"])
        self.assertEqual(len(failed_paths), 1)
        self.assertFalse(failed_paths[0].exists(), "Auto-created temp screenshot must be cleaned up on failure")

        # ocr_window uses unique PID+UUID temp path per call and ALWAYS cleans up on success & error
        win_paths: list[Path] = []
        fake_windows = {
            "ok": True,
            "screen_width": 1440,
            "screen_height": 900,
            "windows": [
                {
                    "window_id": 777,
                    "layer": 0,
                    "owner_name": "Notes",
                    "window_name": "Notes",
                    "bounds": {"x": 0, "y": 0, "width": 600, "height": 400},
                }
            ],
        }

        def _win_cap_fail(cmd, timeout_sec=10, **kw):
            win_paths.append(Path(cmd[-1]))
            return {"ok": False, "error": "window gone"}

        with (
            patch.object(desktop, "_list_ocr_windows", return_value=fake_windows),
            patch.object(desktop, "_exec", side_effect=_win_cap_fail),
        ):
            rw1 = desktop.gui(action="ocr_window", value="Notes")
            rw2 = desktop.gui(action="ocr_window", value="Notes")
        self.assertFalse(rw1["ok"])
        self.assertFalse(rw2["ok"])
        self.assertEqual(len(win_paths), 2)
        self.assertNotEqual(win_paths[0], win_paths[1])
        for wp in win_paths:
            self.assertNotEqual(wp.name, "fast-ocr-win-777.png")
            self.assertIn(f"fast-ocr-win-777-{os.getpid()}-", wp.name)
            self.assertFalse(wp.exists(), "ocr_window temp file must be cleaned up on capture failure")

        # ocr_screen uses unique PID+UUID temp path and cleans up when screencapture fails
        ocr_screen_paths: list[Path] = []

        def _ocr_screen_fail(cmd, timeout_sec=10, **kw):
            ocr_screen_paths.append(Path(cmd[-1]))
            return {"ok": False, "error": "screen denied"}

        with patch.object(desktop, "_exec", side_effect=_ocr_screen_fail):
            rs1 = desktop.gui(action="ocr_screen")
            rs2 = desktop.gui(action="ocr_screen")
        self.assertFalse(rs1["ok"])
        self.assertFalse(rs2["ok"])
        self.assertEqual(len(ocr_screen_paths), 2)
        self.assertNotEqual(ocr_screen_paths[0], ocr_screen_paths[1])
        for sp in ocr_screen_paths:
            self.assertNotEqual(sp.name, "fast-ocr-screen.png")
            self.assertIn(f"fast-ocr-screen-{os.getpid()}-", sp.name)
            self.assertFalse(sp.exists(), "ocr_screen auto temp file must be cleaned up on capture failure")

    def test_sys_info_procs_truncates_commands_and_caps_total_under_6kb(self) -> None:
        header = "  PID  %CPU %MEM COMM"
        long_cmd = "/Applications/VeryLongApp.app/Contents/Frameworks/Helper.app/Contents/MacOS/Helper " + ("--flag=value " * 30)
        self.assertGreater(len(long_cmd), 400)
        rows = [header] + [f"{1000 + i:5d}  12.3  1.5 {long_cmd}" for i in range(180)]
        raw_ps = "\n".join(rows)
        self.assertGreater(len(raw_ps.encode("utf-8")), 70_000)

        captured_structured: list[bool] = []

        def _fake_exec(cmd, timeout_sec=3, tag="procs", structured_stdout=False, **kw):
            captured_structured.append(bool(structured_stdout))
            return {"ok": True, "ms": 2.0, "stdout": raw_ps, "stderr": ""}

        with patch.object(desktop, "_exec", side_effect=_fake_exec):
            res = desktop.sys_info(action="procs")
        self.assertTrue(res["ok"])
        self.assertTrue(captured_structured and captured_structured[0], "sys_info(procs) must avoid pre-format spill")
        self.assertEqual(res["total_procs"], 180)
        self.assertTrue(res.get("truncated"))
        out_bytes = len(res["stdout"].encode("utf-8"))
        self.assertLessEqual(out_bytes, 6 * 1024, f"procs output exceeded 6 KB: {out_bytes} bytes")
        self.assertNotIn("spilled to", res["stdout"])
        for ln in res["stdout"].splitlines()[1:]:
            m = desktop._PS_ROW_RE.match(ln)
            self.assertIsNotNone(m, ln)
            assert m is not None
            self.assertLessEqual(len(m.group(2)), 160, f"Command column >160 chars: {len(m.group(2))}")
            self.assertTrue(m.group(2).endswith("..."))

        # Live host check on macOS
        if os.name != "nt":
            live = desktop.sys_info(action="procs")
            self.assertTrue(live["ok"], live)
            self.assertLessEqual(len(live["stdout"].encode("utf-8")), 6 * 1024)

    def test_gui_read_image_crop_path_fence_and_type_validation(self) -> None:
        outside_path = Path("/etc/hosts") if os.name != "nt" else Path("C:/Windows/System32/drivers/etc/hosts")
        res_fence = desktop.gui(action="read_image_crop", value=str(outside_path), extra="[0, 0, 10, 10]")
        self.assertIsInstance(res_fence, dict)
        self.assertFalse(res_fence["ok"])
        self.assertEqual(res_fence.get("code"), "project_scope_fence")

        # Sibling project path blocked when active project is bound
        ws_root = self.tmp / "ws_fence"
        proj_a = ws_root / "projects" / "proj-a"
        proj_b = ws_root / "projects" / "proj-b"
        proj_a.mkdir(parents=True, exist_ok=True)
        proj_b.mkdir(parents=True, exist_ok=True)
        img_b = proj_b / "secret.png"
        img_b.write_bytes(_make_png_bytes(32, 32, rgba=True))
        with (
            patch.object(desktop, "WORKSPACES_ROOT", ws_root),
            patch.object(desktop, "_require_project_or_outside", return_value=(proj_a, None)),
        ):
            res_sib = desktop.gui(action="read_image_crop", value=str(img_b), extra="[0, 0, 10, 10]")
        self.assertIsInstance(res_sib, dict)
        self.assertFalse(res_sib["ok"])
        self.assertEqual(res_sib.get("code"), "project_scope_fence")

        # Type safety: invalid max_dim / max_bytes / malformed JSON return structured invalid_arguments (no ValueError)
        img_tmp = self.tmp / "valid_tmp.png"
        img_tmp.write_bytes(_make_png_bytes(32, 32, rgba=True))
        for bad_extra in (
            '{"box": [0, 0, 10, 10], "max_dim": "abc"}',
            '{"box": [0, 0, 10, 10], "max_dim": true}',
            '{"box": [0, 0, 10, 10], "max_dim": 0}',
            '{"box": [0, 0, 10, 10], "max_bytes": -5}',
            "{malformed json",
            '{"max_dim": 512}',
        ):
            r_bad = desktop.gui(action="read_image_crop", value=str(img_tmp), extra=bad_extra)
            self.assertIsInstance(r_bad, dict)
            self.assertFalse(r_bad["ok"])
            self.assertEqual(r_bad.get("code"), "invalid_arguments", (bad_extra, r_bad))

    def test_desktop_granular_error_codes_and_ocr_screen_temp_cleanup(self) -> None:
        # 1. window_not_found when no window matches query
        empty_wins = {"ok": True, "screen_width": 1440, "screen_height": 900, "windows": []}
        with patch.object(desktop, "_list_ocr_windows", return_value=empty_wins):
            r_nf = desktop.gui(action="ocr_window", value="NoSuchWindow_XYZ_999")
        self.assertFalse(r_nf["ok"])
        self.assertEqual(r_nf.get("code"), "window_not_found")

        # 2. ocr_unavailable when OCR_BIN does not exist
        fake_img = self.tmp / "ocr_missing_bin.png"
        fake_img.write_bytes(_make_png_bytes(16, 16, rgba=True))
        with patch.object(desktop, "OCR_BIN", str(self.tmp / "no-such-ocr-bin")):
            r_unavail = desktop._run_vision_ocr(fake_img)
        self.assertFalse(r_unavail["ok"])
        self.assertEqual(r_unavail.get("code"), "ocr_unavailable")

        # 3. unknown_action and capture_failed codes
        r_unk = desktop.gui(action="definitely_unknown_action")
        self.assertFalse(r_unk["ok"])
        self.assertEqual(r_unk.get("code"), "unknown_action")

        if os.name != "nt":
            captured_tmp: list[Path] = []

            def _ok_ocr_cap(cmd, timeout_sec=10, **kw):
                out_p = Path(cmd[-1])
                captured_tmp.append(out_p)
                out_p.write_bytes(_make_png_bytes(32, 24, rgba=True))
                return {"ok": True, "ms": 2.0, "stdout": "", "stderr": ""}

            with (
                patch.object(desktop, "_exec", side_effect=_ok_ocr_cap),
                patch.object(desktop, "_list_ocr_windows", return_value=empty_wins),
                patch.object(desktop, "_run_vision_ocr", return_value={"ok": True, "items": []}),
            ):
                r_ocr_ok = desktop.gui(action="ocr_screen")
            self.assertTrue(r_ocr_ok["ok"])
            self.assertEqual(len(captured_tmp), 1)
            self.assertFalse(captured_tmp[0].exists(), "ocr_screen must clean up auto-created temp screenshot in finally")
            self.assertNotIn("screenshot_path", r_ocr_ok)

            with patch.object(desktop, "_exec", return_value={"ok": False, "error": "capture denied"}):
                r_cap_fail = desktop.gui(action="capture_screen")
            self.assertFalse(r_cap_fail["ok"])
            self.assertEqual(r_cap_fail.get("code"), "capture_failed")


class TelemetryHardeningTests(_RuntimeStateResetMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="fhm-wa-telem-")
        self.tmp = Path(self._td.name)
        self.media_ptr_dir = self._isolate_test_env(self.tmp)
        self._reset_multi_agent_state()
        telemetry._invalidate_dashboard_cache()

    def tearDown(self) -> None:
        telemetry._invalidate_dashboard_cache()
        self._reset_multi_agent_state()
        self._td.cleanup()

    def test_ro_classification_agent_id_preservation_and_dashboard_cache_safety(self) -> None:
        # 1. Read-only cognitive state classification includes read_image_crop, read_chunk, output_search
        for act in ("read_image_crop", "read_chunk", "output_search"):
            mood, _phase = telemetry._classify_cognitive_state("fs", act, {}, ok_flag=True)
            self.assertEqual(mood, "reading", act)

        # 2. First-call project context preserves agent_id (cloud:w1 and cloud:w2 don't collide on 'cloud')
        proj_dir = workspace._resolve_project_dir("telem-agent-ctx")
        seen_caller_keys: list[str] = []

        def _spy_ctx(proj, pdir, caller_key, force=False):
            seen_caller_keys.append(caller_key)
            return None

        @telemetry.instrument
        def _dummy_ro_tool(project: str = "") -> dict[str, Any]:
            return {"ok": True}

        with patch.object(telemetry, "_build_first_call_project_context", side_effect=_spy_ctx):
            for ch in ("cloud:w1", "cloud:w2"):
                tok = runtime._CHANNEL_CTX.set(ch)
                try:
                    _dummy_ro_tool(project="telem-agent-ctx")
                finally:
                    runtime._CHANNEL_CTX.reset(tok)
        self.assertEqual(seen_caller_keys, ["cloud:w1", "cloud:w2"])

        # 3. _build_dashboard_state() 1s TTL cache + no finished _BG mutation + finished tail cache + concurrency safety
        fin_log = self.tmp / "fin.log"
        fin_log.write_text("line1\nline2\nfinished!\n", encoding="utf-8")
        fin_entry: dict[str, Any] = {
            "proc": None,
            "display_name": "fin_job",
            "log": str(fin_log),
            "cmd": "echo done",
            "project": "demo",
            "started_at": time.time() - 5.0,
            "exit_code": 0,
        }
        with patch.dict(runtime._BG, {"fin_job": fin_entry}, clear=True):
            telemetry._invalidate_dashboard_cache()
            with patch.object(telemetry, "_load_audit_tail_cached", wraps=telemetry._load_audit_tail_cached) as load_spy:
                st1 = telemetry._build_dashboard_state()
                st2 = telemetry._build_dashboard_state()
            self.assertEqual(load_spy.call_count, 1, "Second poll within 1s with unchanged state must hit cache")
            self.assertEqual(st1["bg_jobs"][0]["name"], "fin_job")
            self.assertEqual(st2["bg_jobs"][0]["tail_preview"], "line1\nline2\nfinished!")
            # Finished _BG entry must NOT be mutated with instance_id during read-only polling
            self.assertNotIn("instance_id", fin_entry)

            # Tail cache: even after invalidating dashboard cache, finished job log isn't re-read from disk
            telemetry._invalidate_dashboard_cache()
            with patch.object(telemetry, "read_log_tail", side_effect=AssertionError("should use finished tail cache")):
                st3 = telemetry._build_dashboard_state()
            self.assertEqual(st3["bg_jobs"][0]["tail_preview"], "line1\nline2\nfinished!")

        # 4. Concurrent snapshot safety while _BG and _PY_SPACES mutate under locks
        stop_evt = threading.Event()
        errors: list[Exception] = []

        def _mutator() -> None:
            i = 0
            while not stop_evt.is_set():
                with telemetry._BG_REG_LOCK:
                    runtime._BG[f"tmp_{i % 5}"] = {"proc": None, "display_name": f"j{i}", "exit_code": 0}
                    if i > 5:
                        runtime._BG.pop(f"tmp_{(i - 3) % 5}", None)
                with runtime._PY_LOCK:
                    runtime._PY_SPACES[f"ns_{i % 4}"] = {"__name__": "x", f"v_{i}": i}
                i += 1
                time.sleep(0.002)

        def _poller() -> None:
            try:
                for _ in range(12):
                    telemetry._invalidate_dashboard_cache()
                    s = telemetry._build_dashboard_state()
                    assert s["ok"] is True
            except Exception as exc:
                errors.append(exc)

        mut_t = threading.Thread(target=_mutator, daemon=True)
        mut_t.start()
        try:
            pollers = [threading.Thread(target=_poller) for _ in range(4)]
            for pt in pollers:
                pt.start()
            for pt in pollers:
                pt.join(timeout=10.0)
        finally:
            stop_evt.set()
            mut_t.join(timeout=2.0)
            with telemetry._BG_REG_LOCK:
                for k in list(runtime._BG):
                    if k.startswith("tmp_"):
                        runtime._BG.pop(k, None)
            with runtime._PY_LOCK:
                for k in list(runtime._PY_SPACES):
                    if k.startswith("ns_"):
                        runtime._PY_SPACES.pop(k, None)
        self.assertEqual(errors, [], f"Concurrent dashboard polling raised errors: {errors}")


if __name__ == "__main__":
    unittest.main()
