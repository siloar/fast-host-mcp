using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using Windows.Foundation;
using Windows.Globalization;
using Windows.Graphics.Imaging;
using Windows.Media.Ocr;
using Windows.Storage;
using Windows.Storage.Streams;

namespace FastVisionOcr
{
    internal static class Program
    {
        [StructLayout(LayoutKind.Sequential)]
        private struct RECT
        {
            public int Left;
            public int Top;
            public int Right;
            public int Bottom;
        }

        private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

        [DllImport("user32.dll")]
        private static extern bool SetProcessDpiAwarenessContext(IntPtr dpiContext);

        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        [DllImport("user32.dll")]
        private static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll")]
        private static extern bool IsWindowVisible(IntPtr hWnd);

        [DllImport("user32.dll")]
        private static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern int GetWindowTextLength(IntPtr hWnd);

        [DllImport("user32.dll")]
        private static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

        [DllImport("user32.dll")]
        private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

        [DllImport("user32.dll")]
        private static extern int GetSystemMetrics(int nIndex);

        [DllImport("user32.dll")]
        private static extern int GetWindowLong(IntPtr hWnd, int nIndex);

        [DllImport("user32.dll")]
        private static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);

        [DllImport("dwmapi.dll")]
        private static extern int DwmGetWindowAttribute(IntPtr hwnd, int dwAttribute, out int pvAttribute, int cbAttribute);

        private const int SM_CXSCREEN = 0;
        private const int SM_CYSCREEN = 1;
        private const int GWL_EXSTYLE = -20;
        private const int WS_EX_TRANSPARENT = 0x00000020;
        private const int DWMWA_CLOAKED = 14;
        private const uint PW_RENDERFULLCONTENT = 0x00000002;

        private sealed class OcrItem
        {
            public string Text;
            public double Confidence;
            public int Cx;
            public int Cy;
            public int X;
            public int Y;
            public int W;
            public int H;
        }

        private static void EnablePerMonitorDpi()
        {
            try
            {
                // DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
                if (!SetProcessDpiAwarenessContext(new IntPtr(-4)))
                {
                    SetProcessDPIAware();
                }
            }
            catch
            {
                try { SetProcessDPIAware(); } catch { }
            }
        }

        private static void EmitJson(Dictionary<string, object> obj, int exitCode)
        {
            Console.OutputEncoding = new UTF8Encoding(false);
            JavaScriptSerializer ser = new JavaScriptSerializer();
            ser.MaxJsonLength = int.MaxValue;
            Console.WriteLine(ser.Serialize(obj));
            Environment.Exit(exitCode);
        }

        private static void EmitError(string err, int exitCode)
        {
            Dictionary<string, object> d = new Dictionary<string, object>();
            d["ok"] = false;
            d["error"] = err;
            EmitJson(d, exitCode);
        }

        private static T WaitWinRt<T>(IAsyncOperation<T> op)
        {
            while (op.Status == AsyncStatus.Started)
            {
                Thread.Sleep(2);
            }
            if (op.Status == AsyncStatus.Error)
            {
                if (op.ErrorCode != null)
                {
                    throw op.ErrorCode;
                }
                throw new InvalidOperationException("WinRT async operation failed.");
            }
            return op.GetResults();
        }

        private static bool IsCjk(char c)
        {
            int code = (int)c;
            return (code >= 0x2E80 && code <= 0x9FFF)
                || (code >= 0xAC00 && code <= 0xD7AF)
                || (code >= 0xF900 && code <= 0xFAFF)
                || (code >= 0xFE30 && code <= 0xFE4F)
                || (code >= 0xFF00 && code <= 0xFFEF);
        }

        private static string JoinClusterWords(List<OcrWord> words)
        {
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < words.Count; i++)
            {
                string t = (words[i].Text ?? "").Trim();
                if (t.Length == 0) continue;
                if (sb.Length > 0)
                {
                    char prev = sb[sb.Length - 1];
                    char next = t[0];
                    // Windows.Media.Ocr splits every CJK character into a separate OcrWord.
                    // Only insert a space when neither side is CJK/fullwidth punctuation.
                    if (!IsCjk(prev) && !IsCjk(next))
                    {
                        sb.Append(' ');
                    }
                }
                sb.Append(t);
            }
            return sb.ToString().Trim();
        }

        private static void HandleListWindows()
        {
            Stopwatch sw = Stopwatch.StartNew();
            double screenW = (double)GetSystemMetrics(SM_CXSCREEN);
            double screenH = (double)GetSystemMetrics(SM_CYSCREEN);
            List<Dictionary<string, object>> windows = new List<Dictionary<string, object>>();
            Dictionary<uint, string> pidNames = new Dictionary<uint, string>();

            EnumWindows(delegate(IntPtr hWnd, IntPtr lParam)
            {
                if (!IsWindowVisible(hWnd) || IsIconic(hWnd))
                    return true;

                int cloaked = 0;
                if (DwmGetWindowAttribute(hWnd, DWMWA_CLOAKED, out cloaked, sizeof(int)) == 0 && cloaked != 0)
                    return true;

                RECT r;
                if (!GetWindowRect(hWnd, out r))
                    return true;

                int w = r.Right - r.Left;
                int h = r.Bottom - r.Top;
                if (w <= 1 || h <= 1)
                    return true;

                uint pid = 0;
                GetWindowThreadProcessId(hWnd, out pid);
                string owner = "";
                if (pid != 0)
                {
                    if (!pidNames.TryGetValue(pid, out owner))
                    {
                        try
                        {
                            owner = Process.GetProcessById((int)pid).ProcessName;
                        }
                        catch
                        {
                            owner = "";
                        }
                        pidNames[pid] = owner;
                    }
                }

                int len = GetWindowTextLength(hWnd);
                string title = "";
                if (len > 0)
                {
                    StringBuilder sb = new StringBuilder(len + 2);
                    GetWindowText(hWnd, sb, sb.Capacity);
                    title = sb.ToString();
                }

                if (owner.Length == 0 && title.Length == 0)
                    return true;

                Dictionary<string, object> bounds = new Dictionary<string, object>();
                bounds["x"] = (double)r.Left;
                bounds["y"] = (double)r.Top;
                bounds["width"] = (double)w;
                bounds["height"] = (double)h;

                int exStyle = GetWindowLong(hWnd, GWL_EXSTYLE);
                int layer = ((exStyle & WS_EX_TRANSPARENT) != 0) ? 25 : 0;

                Dictionary<string, object> item = new Dictionary<string, object>();
                item["window_id"] = hWnd.ToInt64();
                item["owner_name"] = owner;
                item["window_name"] = title;
                item["owner_pid"] = (int)pid;
                item["layer"] = layer;
                item["bounds"] = bounds;
                windows.Add(item);
                return true;
            }, IntPtr.Zero);

            sw.Stop();
            Dictionary<string, object> outObj = new Dictionary<string, object>();
            outObj["ok"] = true;
            outObj["query_ms"] = Math.Round(sw.Elapsed.TotalMilliseconds, 2);
            outObj["screen_width"] = screenW;
            outObj["screen_height"] = screenH;
            outObj["count"] = windows.Count;
            outObj["windows"] = windows;
            EmitJson(outObj, 0);
        }

        private static void HandleCaptureWindow(string hwndRaw, string outPath)
        {
            long val;
            if (!long.TryParse(hwndRaw, out val) || val == 0)
            {
                EmitError("invalid_window_id: " + hwndRaw, 1);
            }
            IntPtr hWnd = new IntPtr(val);
            RECT r;
            if (!GetWindowRect(hWnd, out r))
            {
                EmitError("GetWindowRect_failed_for_" + hwndRaw, 1);
            }
            int w = r.Right - r.Left;
            int h = r.Bottom - r.Top;
            if (w <= 1 || h <= 1)
            {
                EmitError("window_empty_bounds", 1);
            }

            string fullOut = Path.GetFullPath(outPath);
            string dir = Path.GetDirectoryName(fullOut);
            if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir))
            {
                Directory.CreateDirectory(dir);
            }

            bool ok = false;
            using (Bitmap bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb))
            {
                using (Graphics g = Graphics.FromImage(bmp))
                {
                    IntPtr hdc = g.GetHdc();
                    try
                    {
                        ok = PrintWindow(hWnd, hdc, PW_RENDERFULLCONTENT);
                        if (!ok)
                        {
                            ok = PrintWindow(hWnd, hdc, 0);
                        }
                    }
                    finally
                    {
                        g.ReleaseHdc(hdc);
                    }
                }
                if (!ok)
                {
                    EmitError("PrintWindow_failed_for_" + hwndRaw, 1);
                }
                bmp.Save(fullOut, ImageFormat.Png);
            }

            Dictionary<string, object> res = new Dictionary<string, object>();
            res["ok"] = true;
            res["window_id"] = val;
            res["width"] = w;
            res["height"] = h;
            res["path"] = fullOut;
            EmitJson(res, 0);
        }

        private static void HandleCaptureScreen(string outPath)
        {
            int w = GetSystemMetrics(SM_CXSCREEN);
            int h = GetSystemMetrics(SM_CYSCREEN);
            if (w <= 0 || h <= 0)
            {
                EmitError("invalid_screen_metrics", 1);
            }
            string fullOut = Path.GetFullPath(outPath);
            string dir = Path.GetDirectoryName(fullOut);
            if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir))
            {
                Directory.CreateDirectory(dir);
            }
            using (Bitmap bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb))
            {
                using (Graphics g = Graphics.FromImage(bmp))
                {
                    g.CopyFromScreen(0, 0, 0, 0, new System.Drawing.Size(w, h), CopyPixelOperation.SourceCopy);
                }
                bmp.Save(fullOut, ImageFormat.Png);
            }
            Dictionary<string, object> res = new Dictionary<string, object>();
            res["ok"] = true;
            res["width"] = w;
            res["height"] = h;
            res["path"] = fullOut;
            EmitJson(res, 0);
        }

        private static OcrEngine CreateBestEngine()
        {
            string[] preferred = new string[] { "zh-Hans-CN", "zh-Hans", "zh-CN", "en-US" };
            for (int i = 0; i < preferred.Length; i++)
            {
                try
                {
                    Language lang = new Language(preferred[i]);
                    if (OcrEngine.IsLanguageSupported(lang))
                    {
                        OcrEngine eng = OcrEngine.TryCreateFromLanguage(lang);
                        if (eng != null) return eng;
                    }
                }
                catch { }
            }
            return OcrEngine.TryCreateFromUserProfileLanguages();
        }

        [STAThread]
        private static int Main(string[] args)
        {
            EnablePerMonitorDpi();

            if (args == null || args.Length == 0)
            {
                EmitError("Usage: fast-vision-ocr <image_path> [--fast] | fast-vision-ocr --list-windows | fast-vision-ocr --capture-window <hwnd> <out.png> | fast-vision-ocr --capture-screen <out.png>", 1);
            }

            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--list-windows")
                {
                    HandleListWindows();
                    return 0;
                }
                if (args[i] == "--capture-window")
                {
                    if (i + 2 >= args.Length)
                        EmitError("Usage: fast-vision-ocr --capture-window <hwnd> <out.png>", 1);
                    HandleCaptureWindow(args[i + 1], args[i + 2]);
                    return 0;
                }
                if (args[i] == "--capture-screen")
                {
                    if (i + 1 >= args.Length)
                        EmitError("Usage: fast-vision-ocr --capture-screen <out.png>", 1);
                    HandleCaptureScreen(args[i + 1]);
                    return 0;
                }
            }

            bool isFast = false;
            string imagePath = null;
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--fast")
                {
                    isFast = true;
                }
                else if (!args[i].StartsWith("-"))
                {
                    if (imagePath == null) imagePath = args[i];
                }
            }

            if (string.IsNullOrEmpty(imagePath))
            {
                EmitError("missing_image_path", 1);
            }

            string fullPath = Path.GetFullPath(imagePath);
            if (!File.Exists(fullPath))
            {
                EmitError("failed_to_load_image: " + fullPath, 1);
            }

            string tempScaledPath = null;
            try
            {
                int origW = 0;
                int origH = 0;
                double invScale = 1.0;
                string ocrInputPath = fullPath;

                using (Bitmap origBmp = new Bitmap(fullPath))
                {
                    origW = origBmp.Width;
                    origH = origBmp.Height;
                    int maxDim = (int)OcrEngine.MaxImageDimension;
                    if (maxDim <= 0) maxDim = 4096;

                    if (origW > maxDim || origH > maxDim)
                    {
                        double scale = (double)maxDim / (double)Math.Max(origW, origH);
                        invScale = 1.0 / scale;
                        int scaledW = Math.Max(1, (int)Math.Round(origW * scale));
                        int scaledH = Math.Max(1, (int)Math.Round(origH * scale));
                        tempScaledPath = Path.Combine(Path.GetTempPath(), "fast_ocr_scaled_" + Guid.NewGuid().ToString("N") + ".png");
                        using (Bitmap scaled = new Bitmap(scaledW, scaledH, PixelFormat.Format32bppArgb))
                        {
                            using (Graphics g = Graphics.FromImage(scaled))
                            {
                                g.InterpolationMode = System.Drawing.Drawing2D.InterpolationMode.HighQualityBicubic;
                                g.DrawImage(origBmp, 0, 0, scaledW, scaledH);
                            }
                            scaled.Save(tempScaledPath, ImageFormat.Png);
                        }
                        ocrInputPath = tempScaledPath;
                    }
                }

                Stopwatch sw = Stopwatch.StartNew();
                OcrEngine engine = CreateBestEngine();
                if (engine == null)
                {
                    EmitError("ocr_engine_unavailable", 1);
                }

                StorageFile sf = WaitWinRt(StorageFile.GetFileFromPathAsync(ocrInputPath));
                SoftwareBitmap softBmp = null;
                using (IRandomAccessStream ras = WaitWinRt(sf.OpenAsync(FileAccessMode.Read)))
                {
                    BitmapDecoder decoder = WaitWinRt(BitmapDecoder.CreateAsync(ras));
                    softBmp = WaitWinRt(decoder.GetSoftwareBitmapAsync(BitmapPixelFormat.Bgra8, BitmapAlphaMode.Premultiplied));
                }
                OcrResult result = WaitWinRt(engine.RecognizeAsync(softBmp));
                sw.Stop();

                List<OcrItem> items = new List<OcrItem>();
                if (result != null && result.Lines != null)
                {
                    foreach (OcrLine line in result.Lines)
                    {
                        if (line.Words == null || line.Words.Count == 0)
                            continue;

                        // Split horizontally distant UI columns on the same row into distinct clickable blocks
                        List<List<OcrWord>> clusters = new List<List<OcrWord>>();
                        List<OcrWord> cur = new List<OcrWord>();
                        cur.Add(line.Words[0]);

                        for (int wi = 1; wi < line.Words.Count; wi++)
                        {
                            OcrWord prev = cur[cur.Count - 1];
                            OcrWord next = line.Words[wi];
                            double prevRight = prev.BoundingRect.X + prev.BoundingRect.Width;
                            double gap = next.BoundingRect.X - prevRight;
                            double refH = Math.Max(prev.BoundingRect.Height, next.BoundingRect.Height);
                            if (gap > Math.Max(28.0, refH * 2.0))
                            {
                                clusters.Add(cur);
                                cur = new List<OcrWord>();
                            }
                            cur.Add(next);
                        }
                        clusters.Add(cur);

                        for (int ci = 0; ci < clusters.Count; ci++)
                        {
                            List<OcrWord> cl = clusters[ci];
                            string txt = JoinClusterWords(cl);
                            if (txt.Length == 0) continue;

                            double minX = double.MaxValue;
                            double minY = double.MaxValue;
                            double maxR = double.MinValue;
                            double maxB = double.MinValue;
                            for (int k = 0; k < cl.Count; k++)
                            {
                                Rect br = cl[k].BoundingRect;
                                if (br.X < minX) minX = br.X;
                                if (br.Y < minY) minY = br.Y;
                                if (br.X + br.Width > maxR) maxR = br.X + br.Width;
                                if (br.Y + br.Height > maxB) maxB = br.Y + br.Height;
                            }

                            int bx = (int)Math.Round(minX * invScale);
                            int by = (int)Math.Round(minY * invScale);
                            int bw = Math.Max(1, (int)Math.Round((maxR - minX) * invScale));
                            int bh = Math.Max(1, (int)Math.Round((maxB - minY) * invScale));
                            int cx = bx + bw / 2;
                            int cy = by + bh / 2;

                            OcrItem it = new OcrItem();
                            it.Text = txt;
                            it.Confidence = 0.98;
                            it.X = bx;
                            it.Y = by;
                            it.W = bw;
                            it.H = bh;
                            it.Cx = cx;
                            it.Cy = cy;
                            items.Add(it);
                        }
                    }
                }

                items.Sort(delegate(OcrItem a, OcrItem b)
                {
                    if (Math.Abs(a.Cy - b.Cy) > 8)
                        return a.Cy.CompareTo(b.Cy);
                    return a.Cx.CompareTo(b.Cx);
                });

                List<Dictionary<string, object>> blocks = new List<Dictionary<string, object>>(items.Count);
                for (int i = 0; i < items.Count; i++)
                {
                    OcrItem it = items[i];
                    Dictionary<string, object> b = new Dictionary<string, object>();
                    b["text"] = it.Text;
                    b["confidence"] = it.Confidence;
                    b["center_px"] = new int[] { it.Cx, it.Cy };
                    b["bbox_px"] = new int[] { it.X, it.Y, it.W, it.H };
                    blocks.Add(b);
                }

                Dictionary<string, object> outJson = new Dictionary<string, object>();
                outJson["ok"] = true;
                outJson["ocr_ms"] = Math.Round(sw.Elapsed.TotalMilliseconds, 2);
                outJson["mode"] = isFast ? "fast" : "accurate";
                outJson["image_width"] = origW;
                outJson["image_height"] = origH;
                outJson["count"] = blocks.Count;
                outJson["blocks"] = blocks;
                EmitJson(outJson, 0);
                return 0;
            }
            catch (Exception ex)
            {
                EmitError("vision_failed: " + ex.Message, 1);
                return 1;
            }
            finally
            {
                if (tempScaledPath != null)
                {
                    try { File.Delete(tempScaledPath); } catch { }
                }
            }
        }
    }
}
