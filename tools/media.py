"""MCP images, Gemini media and one-way Finder / clipboard imports."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from mcp.types import ImageContent, TextContent

from core.checkpoints import _record_agent_seen
from core.execution import _trunc
from core.jobs import _send_macos_banner
from core.runtime import BG_LOG_DIR, CLOUD_FG_DEADLINE_SEC, EGO_BIN
from core.workspace import _proj_event_key, _push_project_event


def _encode_image_content(
    img_path: Path,
    max_dim: int = 1280,
    quality: int = 82,
) -> tuple[ImageContent | None, dict[str, Any]]:
    """Compress an image (or PDF first page) via macOS `sips` and return MCP ImageContent + metadata."""
    if not img_path.is_file():
        return None, {"image_error": f"File not found: {img_path}"}
    if os.name == "nt":
        try:
            import io
            from PIL import Image, ImageOps

            with Image.open(img_path) as im:
                im = ImageOps.exif_transpose(im)
                im.thumbnail((max_dim, max_dim))
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=quality, optimize=True)
                raw = buf.getvalue()
                b64 = base64.b64encode(raw).decode("ascii")
                return ImageContent(type="image", data=b64, mimeType="image/jpeg"), {
                    "image_attached": True,
                    "image_mime": "image/jpeg",
                    "image_bytes": len(raw),
                    "max_dim": max_dim,
                }
        except Exception as e:
            return None, {"image_error": f"{type(e).__name__}: {e}"}
    tmp_jpg: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="fast-host-img-", suffix=".jpg")
        os.close(fd)
        tmp_jpg = Path(tmp_name)
        proc = subprocess.run(
            [
                "/usr/bin/sips",
                "-Z",
                str(max_dim),
                "-s",
                "format",
                "jpeg",
                "-s",
                "formatOptions",
                str(quality),
                str(img_path),
                "--out",
                str(tmp_jpg),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0 and tmp_jpg.is_file() and tmp_jpg.stat().st_size > 0:
            raw = tmp_jpg.read_bytes()
            b64 = base64.b64encode(raw).decode("ascii")
            return ImageContent(type="image", data=b64, mimeType="image/jpeg"), {
                "image_attached": True,
                "image_mime": "image/jpeg",
                "image_bytes": len(raw),
                "max_dim": max_dim,
            }
        # A filename suffix alone does not prove a failed conversion produced an image.
        return None, {"image_error": (proc.stderr or proc.stdout or "sips conversion failed").strip()[:300]}
    except Exception as e:
        return None, {"image_error": f"{type(e).__name__}: {e}"}
    finally:
        if tmp_jpg and tmp_jpg.exists():
            try:
                tmp_jpg.unlink()
            except Exception:
                pass


def _with_image_result(meta: dict[str, Any], img_path: Path, max_dim: int = 1280) -> Any:
    img_block, img_meta = _encode_image_content(img_path, max_dim=max_dim)
    meta.update(img_meta)
    if img_block is not None:
        return [TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)), img_block]
    meta.update(
        ok=False,
        image_attached=False,
        code="image_unavailable",
        error=img_meta.get("image_error", "Image conversion failed"),
    )
    return meta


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
        subprocess.run(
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
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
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
    const btn = document.querySelector('button[aria-label*="临时对话"], button[aria-label*="Temporary"], [data-test-id*="temp-chat"]');
    if (btn) { btn.click(); return true; }
    const navToggle = document.querySelector('button[aria-label*="主菜单"], button[aria-label*="Main menu"], [data-test-id="side-nav-menu-button"]');
    if (navToggle) navToggle.click();
    return false;
  });
  if (!isTempChat) {
    await page.waitForTimeout(450);
    isTempChat = await page.evaluate(() => {
      const btn = document.querySelector('button[aria-label*="临时对话"], button[aria-label*="Temporary"], [data-test-id*="temp-chat"]');
      if (btn) { btn.click(); return true; }
      return false;
    });
  }
  await page.waitForTimeout(600);

  // Switch to fast Hydrogen mode if currently on deep-thinking Neon/Carbon
  const curMode = await page.evaluate(() => {
    const btn = document.querySelector('button[aria-label*="模式选择器"], button[aria-label*="mode"]');
    return btn ? (btn.innerText || btn.getAttribute("aria-label") || "") : "";
  });
  if (curMode.includes("Neon") || curMode.includes("Carbon")) {
    await page.evaluate(() => {
      const btn = document.querySelector('button[aria-label*="模式选择器"], button[aria-label*="mode"]');
      if (btn) btn.click();
    });
    await page.waitForTimeout(450);
    await page.evaluate(() => {
      const items = [...document.querySelectorAll('[role="menuitemradio"], [role="menuitem"]')];
      const fast = items.find((el) => (el.innerText || "").includes("Hydrogen") || (el.innerText || "").includes("日常帮助") || (el.innerText || "").includes("自动"));
      if (fast) fast.click();
    });
    await page.waitForTimeout(450);
  }

  // Optional reference images from inside the active project
  if (Array.isArray(cfg.refPaths) && cfg.refPaths.length > 0) {
    await page.click('button[aria-label="上传和工具"]');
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


def _run_sync_chat_images(
    proj_dir: Path,
    dest: Path,
    keyword: str,
    target_conv: str,
    kind: str,
) -> dict[str, Any]:
    if not Path(EGO_BIN).is_file():
        return {"ok": False, "error": f"ego-browser not found at {EGO_BIN}"}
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
    stamp = f"{int(time.time() * 1000)}_{os.getpid()}"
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

    err_fh = open(err_path, "wb")
    proc = subprocess.Popen(
        [EGO_BIN, "nodejs", "-e", js_code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=err_fh,
        start_new_session=True,
    )
    err_fh.close()

    def _finalize() -> dict[str, Any]:
        try:
            if res_path.is_file():
                data = json.loads(res_path.read_text(encoding="utf-8"))
            else:
                err_txt = err_path.read_text(encoding="utf-8", errors="replace").strip() if err_path.is_file() else ""
                data = {"ok": False, "error": err_txt or "No result emitted by sync worker"}
        finally:
            for fp in (res_path, err_path):
                try:
                    fp.unlink(missing_ok=True)
                except Exception:
                    pass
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
    while time.perf_counter() - t0 < CLOUD_FG_DEADLINE_SEC:
        if proc.poll() is not None:
            out = _finalize()
            out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return out
        time.sleep(0.2)

    def _bg_wait() -> None:
        proc.wait()
        res_bg = _finalize()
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


_MEDIA_EGO_THREAD_LOCK = threading.Lock()
_MEDIA_BG_QUEUE: queue.Queue[Callable[[], None]] = queue.Queue()
_MEDIA_BG_WORKER_LOCK = threading.Lock()
_MEDIA_BG_WORKER_STARTED = False


@contextlib.contextmanager
def _ego_media_flock():
    """Cross-process file lock so concurrent gen_image workers never trample a single ego-browser session."""
    lock_file = Path(BG_LOG_DIR) / "fast-host-ego-media.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_file, "a+b")
    try:
        if os.name != "nt":
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if os.name != "nt":
            try:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        fh.close()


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
        return {"ok": False, "error": f"ego-browser not found at {EGO_BIN}"}
    if not prompt.strip():
        return {"ok": False, "error": "content (image generation prompt) is required for action='gen_image'"}
    if dest.is_dir() or dest.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        dest = dest / f"generated_{int(time.time())}.png"
    dest.parent.mkdir(parents=True, exist_ok=True)
    scratch = proj_dir / ".scratch"
    scratch.mkdir(parents=True, exist_ok=True)

    stamp = f"{int(time.time() * 1000)}_{os.getpid()}_{threading.get_ident()}"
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

    def _finalize() -> dict[str, Any]:
        try:
            if res_path.is_file():
                data = json.loads(res_path.read_text(encoding="utf-8"))
            else:
                err_txt = err_path.read_text(encoding="utf-8", errors="replace").strip() if err_path.is_file() else ""
                data = {"ok": False, "error": err_txt or "No result emitted by gen_image worker"}
            _hide_ephemeral_gen_conv(data.get("created_conv_id"))
            data.pop("created_conv_id", None)
            if data.get("ok") and raw_png.is_file():
                _convert_image_format_if_needed(raw_png, dest)
                data["path"] = str(dest)
                data["bytes"] = dest.stat().st_size
                data.pop("raw_png", None)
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
            with _MEDIA_EGO_THREAD_LOCK:
                with _ego_media_flock():
                    err_fh_q = open(err_path, "wb")
                    p_q = subprocess.Popen(
                        [EGO_BIN, "nodejs", "-e", js_code],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=err_fh_q,
                        start_new_session=True,
                    )
                    err_fh_q.close()
                    p_q.wait()
                    res_q = _finalize()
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

    flock_ctx = _ego_media_flock()
    flock_ctx.__enter__()
    t0 = time.perf_counter()
    try:
        err_fh = open(err_path, "wb")
        proc = subprocess.Popen(
            [EGO_BIN, "nodejs", "-e", js_code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
            start_new_session=True,
        )
        err_fh.close()
    except Exception:
        flock_ctx.__exit__(None, None, None)
        _MEDIA_EGO_THREAD_LOCK.release()
        raise

    while time.perf_counter() - t0 < CLOUD_FG_DEADLINE_SEC:
        if proc.poll() is not None:
            try:
                out = _finalize()
                out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
                if out.get("ok"):
                    _record_agent_seen(dest)
                return out
            finally:
                flock_ctx.__exit__(None, None, None)
                _MEDIA_EGO_THREAD_LOCK.release()
        time.sleep(0.25)

    def _bg_wait() -> None:
        try:
            proc.wait()
            res_bg = _finalize()
        finally:
            flock_ctx.__exit__(None, None, None)
            _MEDIA_EGO_THREAD_LOCK.release()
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
    tmp_png = scratch / f"clip_raw_{int(time.time() * 1000)}_{os.getpid()}.png"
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
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            pr = subprocess.run(
                [
                    "powershell.exe",
                    "-NoLogo",
                    "-NoProfile",
                    "-Command",
                    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Get-Clipboard -Raw",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
                timeout=5,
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
            return {"ok": False, "error": f"Windows import_clipboard error: {e}"}
        finally:
            tmp_png.unlink(missing_ok=True)

    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", _CLIPBOARD_READ_JXA, str(tmp_png), pb_spec],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode != 0:
            return {"ok": False, "error": f"Clipboard read failed: {(proc.stderr or proc.stdout).strip()[:300]}"}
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
        return {"ok": False, "error": f"import_clipboard error ({type(e).__name__}): {e}"}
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
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            ps_cmd = (
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                "$sh = New-Object -ComObject Shell.Application; "
                "foreach ($w in $sh.Windows()) { try { foreach ($it in $w.Document.SelectedItems()) { Write-Output $it.Path } } catch {} }"
            )
            pr = subprocess.run(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
                timeout=6,
            )
            source_override_paths = [Path(ln.strip()) for ln in (pr.stdout or "").splitlines() if ln.strip()]
        except Exception as e:
            return {"ok": False, "error": f"Failed to query Windows Explorer selection: {e}"}
    if source_override_paths is not None:
        src_paths = source_override_paths
    else:
        try:
            proc = subprocess.run(
                ["/usr/bin/osascript", "-e", _FINDER_SELECTION_APPLESCRIPT],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=6,
                stdin=subprocess.DEVNULL,
            )
        except Exception as e:
            return {"ok": False, "error": f"Failed to query Finder selection: {e}"}
        if proc.returncode != 0:
            return {
                "ok": False,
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
