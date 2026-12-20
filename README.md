<div align="center">

<img src="assets/hero-banner.png" alt="fast-host-mcp banner" width="100%" />

<br />

[![Platform](https://img.shields.io/badge/Platform-macOS%20%26%20Windows%2011-0f172a?style=flat-square&logo=apple&logoColor=38bdf8)](https://github.com/siloar/fast-host-mcp)
[![Background](https://img.shields.io/badge/Desktop%20%26%20Browser-100%25%20Background-0f172a?style=flat-square&color=38bdf8)](#why)
[![Zero Approval](https://img.shields.io/badge/Approvals-Zero%20Popups%20%2B%20Auto--Allow-0f172a?style=flat-square&color=22c55e)](#auto-allow)
[![Mode](https://img.shields.io/badge/Mode-Local--First%20%C2%B7%20Cloud%20Optional-0f172a?style=flat-square&color=10b981)](#cloud)
[![Tests](https://img.shields.io/badge/Tests-76%20Py%20%2B%2015%20Swift%20%2B%208%20Win-0f172a?style=flat-square&color=6366f1)](tests/test_regressions.py)
[![License](https://img.shields.io/badge/License-MIT-0f172a?style=flat-square&color=a78bfa)](LICENSE)

<p>
  <strong>你在前台照常忙你的，让 Gemini 在「后台」直接操控你的 Mac / Windows 电脑和浏览器、零审批干完一整天活</strong><br />
  <sub>macOS &amp; Windows 11 双端支持 · 后台运营 X &amp; B站 · 自动做 2K 短片 · 控真机清磁盘 · 跨机调 GPU · 内置双端自动审批守护</sub>
</p>

<p>
  <a href="#cases">🔥 真实玩法</a> &nbsp;·&nbsp;
  <a href="#promo">🎬 宣传视频</a> &nbsp;·&nbsp;
  <a href="#why">💡 核心原理</a> &nbsp;·&nbsp;
  <a href="#auto-allow">🚀 零审批方案</a> &nbsp;·&nbsp;
  <a href="#windows">🪟 Windows 版</a> &nbsp;·&nbsp;
  <a href="#quickstart">⚡ 快速开始</a> &nbsp;·&nbsp;
  <a href="#tools">🧰 工具箱</a> &nbsp;·&nbsp;
  <a href="#cloud">☁️ 可选云端</a>
</p>

</div>

---

<a id="promo"></a>
## 🎬 宣传视频

<div align="center">

<a href="https://github.com/siloar/fast-host-mcp/releases/download/v2.0.0/fast-host-mcp-promo.mp4" title="点击观看 / 下载 1080p 有声完整宣传片">
  <img src="assets/promo-preview.gif" alt="fast-host-mcp 宣传视频动态预览" width="92%" />
</a>

<br /><br />

[![Watch 1080p HD Promo](https://img.shields.io/badge/%E2%96%B6%20%E5%85%A8%E6%99%AF%E5%AE%A3%E4%BC%A0%E7%89%87%201080p%20(MP4)-0ea5e9?style=for-the-badge)](https://github.com/siloar/fast-host-mcp/releases/download/v2.0.0/fast-host-mcp-promo.mp4)
&nbsp;
[![Watch Windows 11 Demo](https://img.shields.io/badge/%F0%9F%AA%9F%20Windows%2011%20%E4%B8%93%E9%A2%98%E6%BC%94%E7%A4%BA%20(1080p%20MP4)-2563eb?style=for-the-badge)](https://github.com/siloar/fast-host-mcp/releases/download/v2.0.0/fast-host-mcp-win-demo.mp4)
&nbsp;
[![Release v2.0.0](https://img.shields.io/badge/Release-v2.0.0-7c3aed?style=for-the-badge)](https://github.com/siloar/fast-host-mcp/releases/tag/v2.0.0)

<sub>上方为 README 自动播放的轻量动图预览；点击按钮可观看/下载 1920×1080 @ 30fps 带配乐完整版（亦位于仓库 <a href="assets/fast-host-mcp-promo.mp4">assets/fast-host-mcp-promo.mp4</a> 与 <a href="assets/fast-host-mcp-win-demo.mp4">assets/fast-host-mcp-win-demo.mp4</a>）。</sub>

</div>

---

<a id="cases"></a>
## 🔥 用它实际在后台跑的真实玩法（全程不抢鼠标 · 零审批挂机）

不是玩具 Demo，而是每天都在本机 Mac 后台真刀真枪自动跑的生产力场景：

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>𝕏 自动运营 X（Twitter）&amp; B 站自媒体</h3>
      <p>Gemini 在独立后台浏览器（<code>ego</code>）里自己刷热点趋势、沉淀每日运营情报台账、起草文案与配图、发帖并抓取互动数据做复盘——<b>完全不抢你前台正在看的浏览器</b>。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎬 一句话全自动出 2K / 1080p 短片</h3>
      <p>后台自动写分镜脚本、生成 2K 封面与动画素材、合成旁白配音 + BGM 响度归一化，再用 <code>ffmpeg</code> 一键封装完整成片并准备好发布物料。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>📱 后台操控真机 iPhone &amp; 批量自动化</h3>
      <p>自己写极速真机控制内核连上手机，在后台一口气自动卸载并免密重装 <b>38 款 App</b>，全程后台实时输出任务进度，零人工点击。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🧹 深度清理 Mac 磁盘 / 整理相册 / 跨机调 GPU</h3>
      <p>后台扫描大文件垃圾与重复照片、安全整理本地目录；还能免密 SSH 联调局域网与远程 GPU 服务器跑推理优化和 Benchmark，彻底告别 <code>ssh</code> / <code>curl</code> 审批弹窗。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🎭 从零肝出完整创意产品（Live2D / 3D 网页）</h3>
      <p>自动完成 36 图层精准拆件、搭建 WebGL2 实时摄像头面捕 Live2D 工作台或 3D 视差交互网页，写完代码后自动拉起本地服务并截图验收。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🔍 后台考古多个开源标杆并直接落地工程</h3>
      <p>在后台浏览器一口气深度调研 8 个 GitHub 标杆项目、输出架构分析与红队审阅清单，再自动写完代码、跑完回归测试并注册 <code>LaunchAgent</code> 开机常驻。</p>
    </td>
  </tr>
</table>

---

<a id="why"></a>
## 💡 为什么它能做到？（三大核心能力）

用一句话说：**把 Gemini 变成一个真正能干活、不打扰你、也不用你一直点“允许”的 macOS 后台全自动代理。**

<table>
  <tr>
    <td width="33.3%" valign="top">
      <h3>🖥️ 后台直接用你的电脑</h3>
      <p><b>不抢鼠标、不抢键盘、不切前台窗口。</b></p>
      <p>Gemini 可直接在后台跑 Shell / Python / 读写项目文件 / 操作持久终端，还能通过 <code>cua</code>（后台 AX 树与窗口投递）+ <code>gui</code>（离线 Vision 窗口 OCR）在后台操作桌面软件，你照常在前台写代码、看剧、聊天，互不干扰。</p>
    </td>
    <td width="33.3%" valign="top">
      <h3>🌐 后台直接用浏览器</h3>
      <p><b>独立后台 Space，零窗口打扰。</b></p>
      <p>通过 <code>ego</code>（<code>ego-browser</code> 后台 Space 隔离 Chromium），Gemini 在看不见的独立后台空间里打开网页、抓数据、填表、点击、执行脚本与截图，<b>不会弹出新窗口，也不会抢走你正在用的浏览器焦点</b>。</p>
    </td>
    <td width="33.3%" valign="top">
      <h3>🚀 彻底避免所有审批</h3>
      <p><b>告别每步都点“允许”，真正无人值守。</b></p>
      <p>一方面通过本地 0-Hop MCP 绕开原生终端/网络/SSH 的频繁审批卡；另一方面仓库<b>内置 Gemini 自动审批守护（macOS 原生 Swift + 网页扩展）</b>，自动放行前后台对话中残留的权限弹窗，长任务挂机跑到结束。</p>
    </td>
  </tr>
</table>

---

<a id="auto-allow"></a>
## 🚀 双层「零审批」全自动方案

普通方式让 Gemini 操作本机时，只要涉及网络（`curl` / `git` / `ssh`）、跨目录读写或工具调用，就会反复弹出手动审批卡片，人一离开电脑任务就卡死。本项目通过**双层组合**彻底解决这个问题：

1. **第一层 · 0 弹窗纯本地通道（macOS 0-Hop MCP / Windows 离线文件邮箱 IPC）**：
   - **macOS**：Gemini 直接调用本地 `127.0.0.1:8788/mcp` 的 10 个聚合工具（`sh`、`py`、`fs`、`batch`、`ego`、`cua`、`gui` 等），日常开发、抓网页、跑测试、后台操作桌面软件 **0 审批弹窗**；配套 [skills/proactive-tool-subagent-execution/SKILL.md](skills/proactive-tool-subagent-execution/SKILL.md) 强制优先走本地通道。
   - **Windows `Gemini.exe`**：`~\Workspaces\fhm.cmd`（[fhm_ipc.py](fhm_ipc.py)）通过 **100% 离线本地文件邮箱 IPC（`~\Workspaces\fhm_ipc\` → Session 1 `server.py`）** 通信，完全不走 TCP/HTTP 端口，无需申请 `requires_network_access=true`，彻底消灭 Windows「需要网络访问权限的命令」单次审批卡与满屏 `You said 允许`！配套 [skills/windows-fhm-bridge/SKILL.md](skills/windows-fhm-bridge/SKILL.md) 锁定离线调用。
2. **第二层 · 内置 Gemini 自动审批伴侣（[gemini_auto_allow/](gemini_auto_allow/)，macOS + Windows + Web 全覆盖）**：
   - **macOS 客户端原生守护（[gemini_auto_allow/gemini-auto-allow.swift](gemini_auto_allow/gemini-auto-allow.swift)）**：
     - 监听 `Gemini.app` 的活跃权限卡片，按 **`在此对话中允许 > 允许 > 允许一次`** 优先级自动放行（严格过滤历史卡片与「删除」等非权限按钮，内置 15 项自测）。
     - **支持多会话后台自动审批**：识别侧边栏「需要注意 / Needs attention」的后台对话，自动快切放行后**毫秒级切回你原本正在看的对话**；同时会在你打字时礼让、保护未发送草稿。
   - **Windows 客户端原生守护（[gemini_auto_allow/gemini-auto-allow-win.ps1](gemini_auto_allow/gemini-auto-allow-win.ps1)）**：
     - 零依赖原生 `.NET UIAutomation` + `InvokePattern`（**不移动鼠标、不切窗口焦点**），同时支持 Windows `Gemini.exe`（多窗口 + Electron 嵌套卡片分组 + 历史卡片防重复 + 后台会话快切 + Win32 打字空闲保护）以及 Edge / Chrome 中的 Gemini 窗口，内置 8 项自测（`-SelfTest`）。
   - **网页版浏览器扩展（[gemini_auto_allow/web-extension/](gemini_auto_allow/web-extension/)）**：
     - Manifest V3 扩展，自动监听 `https://gemini.google.com/*`，支持多标签页后台自动放行活跃权限卡片。

<details>
<summary><b>⚙️ 单独运行、测试或加载 Gemini 自动审批伴侣（macOS / Windows / 网页版）</b></summary>

#### macOS 原生版（Gemini.app）

```bash
# 1. 编译（如已运行过 ./install.sh 则已在 ~/.local/bin/gemini-auto-allow）
swiftc -O gemini_auto_allow/gemini-auto-allow.swift -o ~/.local/bin/gemini-auto-allow

# 2. 运行内置 15 项单元测试
~/.local/bin/gemini-auto-allow --test

# 3. 弹出系统辅助功能（Accessibility）授权引导（首次使用需在 系统设置 -> 隐私与安全性 -> 辅助功能 勾选）
~/.local/bin/gemini-auto-allow --prompt

# 4. 试运行扫描（不实际点击）或直接启动监听
~/.local/bin/gemini-auto-allow --dry-run --once
~/.local/bin/gemini-auto-allow
```

> 推荐使用 `./install.sh --launchagents --with-auto-allow` 注册为开机自启守护进程（日志位于 `/tmp/gemini-auto-allow.log`）。

#### Windows 原生版（Gemini.exe + Edge/Chrome）

```powershell
# 运行内置 8 项自测
powershell -NoProfile -ExecutionPolicy Bypass -File gemini_auto_allow\gemini-auto-allow-win.ps1 -SelfTest

# 试运行扫描（不实际点击）
powershell -NoProfile -ExecutionPolicy Bypass -File gemini_auto_allow\gemini-auto-allow-win.ps1 -DryRun -Once

# 注册为 Windows 计划任务开机后台静默运行（Session 1 无窗口）
.\install_win.ps1 -RegisterTasks -WithAutoAllow
```

> 运行日志自动写入 `%TEMP%\gemini-auto-allow-win.log`。

#### 网页版扩展（gemini.google.com）

1. 打开 Chrome / Edge 扩展页 `chrome://extensions`（或 `edge://extensions`），开启 **开发者模式**。
2. 点击 **加载已解压的扩展程序**，选择仓库内的 [gemini_auto_allow/web-extension](gemini_auto_allow/web-extension) 目录即可生效。

</details>

---

<a id="windows"></a>
## 🪟 Windows 11 跨平台方案与多机协同概念

除了 macOS 主力机，本仓库同样原生支持 **Windows 10/11（特别是带独立 NVIDIA GPU 的算力工作站）**，同一套代码通过平台抽象实现完全一致的 10 工具协议：

<div align="center">

<a href="https://github.com/siloar/fast-host-mcp/releases/download/v2.0.0/fast-host-mcp-win-demo.mp4" title="点击观看 / 下载 Windows 11 后台浏览器与电脑操控专题演示（1080p 有声 MP4）">
  <img src="assets/win-demo-preview.gif" alt="Windows 11 后台浏览器（ego）与后台桌面操控（cua + WinRT OCR）展示视频动态预览" width="92%" />
</a>

<br /><br />

[![Watch Windows 11 Showcase](https://img.shields.io/badge/%E2%96%B6%20%E8%A7%82%E7%9C%8B%20%2F%20%E4%B8%8B%E8%BD%BD%20Windows%2011%20%E4%B8%93%E9%A2%98%E5%B1%95%E7%A4%BA%E8%A7%86%E9%A2%91%20(1080p%20MP4)-00a4ef?style=for-the-badge)](https://github.com/siloar/fast-host-mcp/releases/download/v2.0.0/fast-host-mcp-win-demo.mp4)

<sub>重点展示：<code>ego-browser.exe</code> 独立后台浏览器操控（零焦点抢占） · <code>cua-driver</code> Named Pipe + <code>WinRT OCR / PrintWindow</code> 被遮挡窗口识字点击 · WSL2 / PowerShell 秒切与 GPU 遥测 · Windows UIA 自动审批 v2 + Win32 14s 高危拦截（亦位于 <a href="assets/fast-host-mcp-win-demo.mp4">assets/fast-host-mcp-win-demo.mp4</a>）。</sub>

</div>

<br />

> [!IMPORTANT]
> **Windows 版 `Gemini.exe` 目前不支持直接挂载本地 MCP（`127.0.0.1:8788` / `stdio`）！**
> 在 Windows 上使用 `Gemini.exe` 时，**不要**去挂载本地 MCP —— 请直接使用下方 [**关联 `~\Workspaces` 文件夹 + `fhm.cmd` 纯本地桥接**](#win-usage)（免挂载 MCP、免公网隧道），或按需开启 `-WithCloudMcp` + HTTPS 隧道挂载远程连接器。

| 核心能力 | macOS 实现 | Windows 11 实现 |
| :--- | :--- | :--- |
| **Shell & 终端 (`sh` / `pty_term`)** | `/bin/zsh` + Seatbelt 项目沙盒 | **默认 WSL2 (`wsl.exe --cd ... bash -lc`)**，命令加 `pwsh:` / `powershell:` 前缀即秒切 UTF-8 PowerShell，自动过滤 WSL NAT 噪声 |
| **后台窗口抓屏 & 离线 OCR (`gui`)** | Swift `Vision.framework` (`vision_ocr.swift`) | 零依赖 C# WinRT **`Windows.Media.Ocr`** + **`PrintWindow(PW_RENDERFULLCONTENT)`**（[vision_ocr_win.cs](vision_ocr_win.cs)，被遮挡窗口也能后台抓屏识别 + CJK 聚类 + DPI 感知，直接用系统自带 `.NET csc.exe` 编译） |
| **后台桌面自动化 (`cua`)** | `cua-driver` (Unix Socket) | `cua-driver.exe` (Windows Named Pipe `\\.\pipe\cua-driver` + `autostart kick`) |
| **后台浏览器 (`ego`)** | `ego-browser` 独立后台 Space | 自动探测 `Citro Labs/ego lite` 的 `ego-browser.exe` |
| **高危命令兜底 (`Action Guard`)** | 原生 `osascript` 14s 弹窗 | Win32 `MessageBoxTimeoutW` 14s 置顶弹窗（拦截 `Remove-Item -Recurse`、`rmdir /s`、`format`、`diskpart`、`rm -rf` 等） |
| **硬件 & GPU 遥测 (`sys_info hw`)** | `sw_vers` / `sysctl` / `df` | WMI CPU/RAM/磁盘 + **`nvidia-smi` GPU 显存/温度/利用率** |
| **剪贴板 & 文件管理器 (`fs` / `gui`)** | `osascript` / Finder | `Pillow ImageGrab` 图片与文件剪贴板 + `Shell.Application` Explorer 选中项 |
| **Windows `Gemini.exe` 接入（[fhm_ipc.ps1](fhm_ipc.ps1) / [fhm_ipc.py](fhm_ipc.py)）** | `Gemini.app` 直挂本地 MCP | **免挂 MCP · 0 审批弹窗 · AppContainer 穿透**：自动部署 `~\Workspaces\fhm.cmd` + `fhm_ipc.ps1`（纯系统内置 PowerShell，零 Python 依赖，避免 Windows AppContainer 拦截外部 `python.exe`）+ `fhm_ipc\`（100% 离线文件邮箱 IPC 直连 Session 1 `server.py`） |
| **后台常驻 & 可选自动审批** | `LaunchAgents` + `gemini-auto-allow.swift` | 原生 `/target:winexe` 零窗口启动器（[fast_host_hidden.cs](fast_host_hidden.cs) → `fast-host-hidden.exe`，`CREATE_NO_WINDOW` + Job Object，彻底消灭 Windows 11 Windows Terminal 黑框）+ Windows 计划任务（`-DontStopOnIdleEnd` + 1 分钟巡检触发器；仅运行 Server + Gateway 约 36 MB 内存、0% 空闲 CPU）+ 可选 [gemini-auto-allow-win.ps1](gemini_auto_allow/gemini-auto-allow-win.ps1)（单次 UIA 扫描 + 自适应降频 + 定时内存回收） |

### 多机共存命名（Mac + Windows GPU 工作站同时接入 Gemini）

通过环境变量 `FAST_HOST_LOCAL_NAME` 与 `FAST_HOST_CLOUD_NAME`，你可以在 Mac（默认 `@host` / `@Online`）和 Windows 算力机（默认 `@win-host` / `@WinOnline`，可自定义如 `win-gpu`）上同时部署本套件，分别承担日常本机操作与远程 GPU 训练/渲染/Windows 软件自动化，互不冲突。

---

## 🖥️ 实时掌控：本机双栏控制台 + Hakimi Live2D 悬浮伴侣

全后台运行并不意味着“黑箱”——你可以随时通过本机回环控制台（`127.0.0.1:8789/dashboard`）和桌面非激活悬浮伴侣（`fast-thought-hud`）一眼看清 Gemini 正在后台做什么，随时查看红绿 Diff、终止后台任务或一键 `Rewind` 回滚文件：

<div align="center">
  <img src="assets/showcase-dashboard.png" alt="Fast Host MCP 本地双栏控制台、Hakimi Live2D 悬浮伴侣与原生 Action Guard 预览" width="96%" />
  <br />
  <sub>本机双栏协同控制台（<code>127.0.0.1:8789/dashboard</code>） · Hakimi Live2D 悬浮伴侣 · 原生 macOS 高危命令兜底弹窗</sub>
</div>

---

<a id="arch"></a>
## 🏗️ 架构概览

```mermaid
flowchart LR
    subgraph Local["核心 · 纯本地后台执行 + 零审批"]
        GEM["Gemini.app / 本地 AI 客户端"]
        ALLOW["gemini-auto-allow (可选伴侣 · 前后台会话权限卡全自动放行)"]
        SRV["server.py (127.0.0.1:8788/mcp 或 stdio)"]
        BG_PC["后台操作电脑 (cua / sh / py / fs / pty_term / Vision OCR)"]
        BG_WEB["后台操作浏览器 (ego 独立 Space Chromium · 不抢焦点)"]
        GEM -- "0-Hop 本地直连 (0 弹窗)" --> SRV
        ALLOW -. "AX 自动放行残留审批卡" .-> GEM
        SRV --> BG_PC
        SRV --> BG_WEB
    end

    subgraph UI["本地可视化 · 默认 --local-only"]
        GW_LOC["cloud_gateway.py --local-only (127.0.0.1:8789)"]
        DASH["/dashboard 双栏控制台 (仅回环)"]
        HUD["fast-thought-hud (Live2D 悬浮伴侣)"]
        GW_LOC --> SRV
        GW_LOC --> DASH
        GW_LOC --> HUD
    end

    subgraph Cloud["可选扩展 · 默认关闭 (--with-cloud-mcp)"]
        RC["手机 / Web 远程客户端"]
        TUN["Tailscale Funnel / Cloudflare Tunnel"]
        GW_CLD["cloud_gateway.py --enable-cloud-mcp (OAuth 2.1 + PKCE)"]
        RC -- "HTTPS" --> TUN --> GW_CLD --> SRV
    end
```

---

<a id="quickstart"></a>
## ⚡ 30 秒快速开始

> **环境要求**：macOS 或 Windows 10/11 · Python `>=3.11, <3.15` · [`uv`](https://docs.astral.sh/uv/) · macOS 需 Xcode Command Line Tools（`swiftc`），Windows 直接使用系统内置 `.NET csc.exe` 与 PowerShell 5.1

### 1. 一键安装与启动

#### macOS

```bash
git clone https://github.com/siloar/fast-host-mcp.git
cd fast-host-mcp

# 1) 安装 Python 依赖并编译 fast-vision-ocr / fast-thought-hud / gemini-auto-allow 到 ~/.local/bin
./install.sh

# 2) 注册纯本地开机自启（8788 本地 MCP + 8789 本地控制台/HUD + 悬浮伴侣 + Gemini 自动审批守护）
./install.sh --launchagents --with-auto-allow

# 3) 首次启用自动审批时，给 gemini-auto-allow 授予 macOS 辅助功能权限
~/.local/bin/gemini-auto-allow --prompt
```

#### Windows 10/11（PowerShell）

```powershell
git clone https://github.com/siloar/fast-host-mcp.git
cd fast-host-mcp

# 1) 安装 Python 依赖（含 Pillow）、编译 fast-vision-ocr.exe 与零窗口启动器 fast-host-hidden.exe，并生成 AppContainer 安全的 ~\Workspaces\fhm.cmd + fhm_ipc.ps1 桥接
.\install_win.ps1

# 2) 注册真正零黑框的开机自启计划任务（8788 本地服务 + 8789 本地控制台，含 1 分钟防掉线巡检；如需自动审批守护可追加 -WithAutoAllow）
.\install_win.ps1 -RegisterTasks
```

> 其他按需选项：
> - macOS：`./install.sh --launchagents`（不含自动审批）、`--with-cloud-mcp`（开启可选云端）、`--no-swift`、`--uninstall-launchagents`
> - Windows：`.\install_win.ps1 -RegisterTasks`（不含自动审批）、`-WithCloudMcp`（开启可选云端）、`-NoOcr`、`-UninstallTasks`；也可直接运行 `pythonw start_fast_host_win.pyw` 无窗口启动。
> - **可选依赖说明**：安装完即可开箱使用 `sh`（WSL2/PowerShell）、`py`、`fs`、`gui`（含 `fast-vision-ocr.exe` 后台识屏）、`sys_info`；若需后台浏览器 `ego` 请安装 Windows 版 `ego-browser`（Citro Labs / ego lite），若需后台窗口键鼠操控 `cua` 请安装 `cua-driver.exe`。

<a id="win-usage"></a>
### 2. 客户端接入方式（macOS 与 Windows 完全不同，必看！）

> [!WARNING]
> **踩坑提醒**：Windows 版 `Gemini.exe` **目前无法挂载本地 MCP**（填入 `http://127.0.0.1:8788/mcp` 或 `stdio` 均不会生效）！
> 请先按你使用的客户端对号入座，**不要**在 Windows `Gemini.exe` 里硬去挂本地 MCP：

| 你的系统与客户端 | 能否直接挂本地 MCP？ | 正确用法 |
| :--- | :---: | :--- |
| **Windows `Gemini.exe`（桌面端）** | ❌ **不能** | **推荐（纯本地·0 审批·免隧道）**：在 `Gemini.exe` 里关联 `~\Workspaces` 文件夹 + 使用内置 `.\fhm.cmd` **离线文件邮箱 IPC**（见下方 3 步）<br>**备选（远程连接器）**：用 `-WithCloudMcp` + HTTPS 隧道挂载公网 OAuth 远程 MCP |
| **macOS `Gemini.app`（桌面端）** | ✅ **可以** | 直接挂载本地 Streamable HTTP `http://127.0.0.1:8788/mcp`（`@host`） |
| **Windows / macOS 上的 Antigravity · Cursor · Claude Desktop · Codex** | ✅ **可以** | 直接在客户端 MCP 配置中填入 `http://127.0.0.1:8788/mcp` 或 `stdio` |

#### 🪟 Windows `Gemini.exe` 正确使用步骤（纯本地 · 离线文件 IPC · 0 审批弹窗 · 推荐）

1. **先用 PowerShell 测试离线文件 IPC 是否跑通**：
   ```powershell
   ~\Workspaces\fhm.cmd --status
   ~\Workspaces\fhm.cmd sys_info hw
   ```
   能直接返回本机 CPU / 内存 / 磁盘 / NVIDIA GPU 信息，说明 Session 1 `FastHostMCP-Server` 与 `~\Workspaces\fhm_ipc\` 离线邮箱已就绪。
2. **在 Windows `Gemini.exe` 中关联文件夹并完成零 `You said 允许` 设置（不要去挂载本地 MCP）**：
   - 打开 `Gemini.exe` → 按 `Ctrl+,` 进入桌面端 **设置 → 任务设置**：
     - 添加 **已关联的文件夹**：`C:\Users\<你的用户名>\Workspaces`；
     - **开启**「允许 Gemini 搜索文件和文件夹名称」（写入 `allowFolderSearch: true`，消除对话中「搜索文件夹 → `You said 允许`」）；
     - **关闭**「备份失败时发出提醒」（写入 `backupAlertsOff: true`，消除备份审批打断）。
   - `install_win.ps1` 已自动放好 AppContainer 安全的 `fhm.cmd` + `fhm_ipc.ps1`（纯系统内置 PowerShell 读写 `Workspaces\fhm_ipc\`，解决 Windows AppContainer 沙盒拒绝执行外部 `python.exe` 的问题，零网络依赖、不触发网络权限审批卡）。
   - 在新建 **Task** 对话时点击输入框下方 `Folder` 手动选中 `Workspaces`，即可零审批、零 `You said 允许` 地全程离线调用 `.\fhm.cmd`（无需常驻 `FastHostMCP-AutoAllow` 进程，后台仅 Server + Gateway 约 36 MB 内存 / ~0% 空闲 CPU）；如需自动兜底其他弹窗，可按需开启 `-WithAutoAllow`（`gemini-auto-allow-win.ps1` 已优化为单遍 UIA 按钮复用 + 自适应 0.65s/1.8s/2.5s 轮询 + 定时内存回收）。
3. **让 Gemini 无提示词自动调用 `.\fhm.cmd`（纯离线模式）**：
   - 将仓库配套的 [skills/windows-fhm-bridge/SKILL.md](skills/windows-fhm-bridge/SKILL.md)（已适配 Gemini Skill 安全扫描）添加到 `Customize → Skills`；
   - 在 `Settings → Personal Intelligence → Your instructions for Gemini`（`https://gemini.google.com/saved-info`）中添加一条全局偏好，例如：
     > 我在 Windows 电脑上使用 Gemini，已关联工作目录 Workspaces 并安装了 windows-fhm-bridge 技能。每当涉及本机系统或硬件信息、本地文件、运行脚本或命令、操作桌面软件、识屏截屏或后台浏览网页时，请自动启用 windows-fhm-bridge 技能，使用本地离线模式调用 fhm.cmd 完成，不需要请求网络权限。
   - 使用时在 `Gemini.exe` 输入框右下角切换至 **Task** 模式（`Describe a task`），直接用自然语言提需求即可全程 0 提示词、0 弹窗、0 次 `You said 允许` 执行（普通 Chat 模式为纯云端对话，不会开放本地目录）。
   - 复杂中文或长代码推荐用管道传 JSON，避免 `cmd.exe` 引号转义问题：`'{"project":"demo","command":"pwsh: Get-Process"}' | .\fhm.cmd sh -`。

> 如果你希望在 Windows `Gemini.exe` 或 `gemini.google.com` 网页版里看到远程连接器（`@WinOnline`），必须走公网 HTTPS OAuth：运行 `.\install_win.ps1 -RegisterTasks -WithAutoAllow -WithCloudMcp`，用 Tailscale Funnel 或 Cloudflare Tunnel 把 `127.0.0.1:8789` 映射成 `https://<你的域名>`，再在 Gemini 中填入 `https://<你的域名>/mcp` 并输入 `.oauth_state.json` 里的 `owner_passphrase`。

<details>
<summary><b>🔌 支持本地 MCP 的客户端配置（macOS Gemini.app / Antigravity / Cursor / Claude Desktop / Codex）</b></summary>

#### Streamable HTTP 模式（推荐，常驻 0-Hop 低延迟）

```json
{
  "mcpServers": {
    "fast-host-mcp": {
      "url": "http://127.0.0.1:8788/mcp"
    }
  }
}
```

#### Stdio 模式（Claude Desktop / Cursor / Codex / Antigravity）

```json
{
  "mcpServers": {
    "fast-host-mcp": {
      "command": "uv",
      "args": ["--directory", "/path/to/fast-host-mcp", "run", "python", "server.py"]
    }
  }
}
```

#### macOS Gemini.app 本地缓存同步与配套 Skill（推荐）

如果同时在 macOS Gemini.app 中注册了本地连接器（`@host`）与远程连接器（`@Online`）：

```bash
# 只读检查本地 MCP Schema 缓存是否过期
uv run python sync_gemini_local_mcp.py --status

# 自动备份后同步最新工具 Schema 与本地优先路由规则
uv run python sync_gemini_local_mcp.py --sync --quit-and-reopen
```

macOS 配套 Agent Skill：[skills/proactive-tool-subagent-execution/SKILL.md](skills/proactive-tool-subagent-execution/SKILL.md)（强制本地 0 弹窗通道与 `ego` 后台浏览器）；Windows `Gemini.exe` 配套 Skill：[skills/windows-fhm-bridge/SKILL.md](skills/windows-fhm-bridge/SKILL.md)。

</details>

### 3. 验证服务状态

```bash
# 检查本地 8788 工具列表（返回 10 个聚合工具）
curl -s http://127.0.0.1:8788/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# 检查 8789 健康状态与云端模式开关（mode: local_only / cloud_enabled）
curl http://127.0.0.1:8789/health
```

在浏览器打开本机协同控制台：[`http://127.0.0.1:8789/dashboard`](http://127.0.0.1:8789/dashboard)

<details>
<summary><b>🛠️ 手动运行（开发 / 调试模式）</b></summary>

如果只需要本地 MCP，仅启动 `server.py` 即可独立运行：

```bash
# 仅本地 MCP：Streamable HTTP 模式 (127.0.0.1:8788/mcp)
uv run python server.py --http --host 127.0.0.1 --port 8788

# 或仅本地 MCP：stdio 模式（由客户端直接拉起子进程）
uv run python server.py
```

按需启动本地控制台、悬浮 HUD、自动审批或云端 MCP 网关：

```bash
# （可选）启动本地控制台与 HUD 后端（纯本地模式，不暴露 /mcp 和 /oauth/*，不生成 .oauth_state.json）
uv run python cloud_gateway.py --local-only

# （可选）启动桌面悬浮 HUD 伴侣（macOS，依赖上方 8789 端口）
~/.local/bin/fast-thought-hud

# （可选）启动 Gemini.app 自动审批守护（macOS）
~/.local/bin/gemini-auto-allow

# （可选）需要手机 / Web / Windows 远程连接器访问时，启用云端 MCP 模式
uv run python cloud_gateway.py --enable-cloud-mcp
```

</details>

---

<a id="tools"></a>
## 🧰 内置 MCP 工具箱（10 个）

| 工具 | 定位 | 核心能力 |
| :--- | :---: | :--- |
| **`ego`** | `后台浏览器` | 后台 Space 隔离 Chromium 自动化（`open_read` / `nodejs` / `click` / `type` / `eval` / `screenshot` / `handoff`，不抢前台焦点；需安装 `ego-browser`） |
| **`cua`** | `后台电脑 GUI` | macOS AX Tree / Windows Named Pipe (`\\.\pipe\cua-driver`) 后台窗口点击、输入、拖拽与控件树操控（需安装 `cua-driver`） |
| **`gui`** | `电脑控制 & OCR` | 离线窗口坐标 OCR（macOS `Vision.framework` / Windows WinRT `Windows.Media.Ocr` + `PrintWindow` 被遮挡抓屏）、剪贴板、Finder/Explorer 选中项（依赖本仓编译的 `fast-vision-ocr`） |
| **`sh`** | `后台终端` | 项目作用域 Shell 执行（macOS `/bin/zsh` + Seatbelt；Windows 默认 WSL2 + `pwsh:` 秒切 PowerShell）、>18s 自动转后台、高危命令原生弹窗兜底 |
| **`py`** | `Python SDK` | 持久化 Python REPL，内置 `host` SDK（脚本内直接串行调用 `host.fs/sh/ego/gui/cua/ocr` 并向 HUD 推送思维流） |
| **`fs`** | `项目文件` | 项目隔离读写、SHA-256 乐观锁、`preview_edits`/`apply_edits`、`read_slices`/`read_chunk`、`outline`/`grep`/`find`/`spotlight`、旁路快照与一键 `rewind`、`.scratch/MEMORY.md`、剪贴板/Finder/聊天媒体导入 |
| **`batch`** | `高速批处理` | 单次 MCP 请求顺序执行 1–20 步工具调用，支持 `stop_on_error`、`compact` 大输出落盘与 `operation_id` 幂等重试 |
| **`bg`** | `后台任务` | 后台任务全生命周期管理（`list` / `status` / `logs` / `result` 10s 长轮询 / `stop`） |
| **`pty_term`** | `交互终端` | 持久化交互式 PTY 终端会话（`open` / `send` / `read` / `signal` / `list` / `close`） |
| **`sys_info`** | `状态遥测` | 监听端口、进程、硬件信息、JSONL 遥测统计、Dashboard 与 HUD 状态 |

---

<a id="security"></a>
## 🛡️ 安全兜底机制（日常 0 打断，真正危险才拦截）

- **📁 单项目目录隔离**：绝大多数工具默认绑定 `project="<slug>"`，所有读写与命令被严格限制在 `~/Workspaces/projects/<slug>` 内，防止越界改动无关项目。
- **🧱 macOS Seatbelt 沙盒**：项目内 `sh` / `pty_term` 自动套用动态 Seatbelt 沙盒隔离其他目录；远程 `allow_outside=True` 调用受 [workspace_sandbox.sb](workspace_sandbox.sb) 约束。
- **⚠️ 仅拦截真·破坏性命令（Action Guard）**：日常命令全部 0 弹窗放行，仅识别到 `rm -rf`、`git reset --hard`、`git push -f`、`sudo`、`diskutil erase`、`find -delete` 等不可逆危险命令时弹出原生 macOS 警告窗（**14 秒未点击批准自动拒绝**）。
- **🔒 并发保护与一键回滚**：`fs` 写入与补丁支持 `expected_sha256` 校验，变更前自动记录旁路 Checkpoint，外部编辑器改动即时提醒，随时在 `/dashboard` 红绿 Diff 并 `rewind`。
- **🏠 回环独占控制台**：`/dashboard` 与 `/dashboard/hud-app` 强制校验来源为 `127.0.0.1`/`localhost`，拒绝任何携带代理头的外部转发请求。

---

<a id="cloud"></a>
## ☁️ 可选：启用云端 MCP（手机 / Web 远程访问 + OAuth 2.1）

如果只需要在 Mac 本机使用，**完全可以跳过本节**——默认 `./install.sh --launchagents` 或 `cloud_gateway.py --local-only` 不会挂载 `/mcp` 与 `/oauth/*` 路由，也不会生成 `.oauth_state.json`。

当需要从手机或网页端远程操控本机 Mac 时，按需开启云端 MCP 网关：

1. **启动云端模式**：`./install.sh --launchagents --with-cloud-mcp` 或 `uv run python cloud_gateway.py --enable-cloud-mcp`。
2. **获取本机授权口令**：首次以云端模式启动时会在项目根目录生成 `.oauth_state.json`（权限 `0600`），其中包含随机生成的 `owner_passphrase`。**切勿泄露或提交该文件。**
3. **配置 HTTPS 隧道**：通过 Tailscale Funnel 或 Cloudflare Named Tunnel 将 HTTPS 流量转发至 `http://127.0.0.1:8789`（运行 `./upgrade_permanent_tunnel.sh` 查看完整命令指引）。
4. **客户端 OAuth 授权**：在远程客户端填入 `https://<你的域名>/mcp`，通过 OAuth 2.1（PKCE + 动态客户端注册）输入 `owner_passphrase` 完成授权；桌面端访问时网关仍会自动提示优先走本地 0-Hop 通道。

---

## 🧪 开发、结构与环境变量

```bash
# 运行全部 72 项 Python 契约与回归测试
uv run python -m unittest discover -s tests -v

# 运行 Gemini 自动审批 15 项 Swift 自测
swift gemini_auto_allow/gemini-auto-allow.swift --test

# 验证全部 Python/JS 语法与 HUD 静态资源完整性
uv run python -c "import ops_verify_and_pack as o; print(o.verify_syntax_and_hud_assets())"
```

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `FAST_HOST_ENABLE_CLOUD_MCP` | `1`（命令行 `--local-only` / `--enable-cloud-mcp` 优先） | 控制 `cloud_gateway.py` 是否挂载云端 OAuth 与 `/mcp` 远程路由（设为 `0` 仅提供本地控制台与 HUD） |
| `FAST_HOST_LOCAL_NAME` / `FAST_HOST_CLOUD_NAME` | macOS: `host`/`Online`；Windows: `win-host`/`WinOnline` | 自定义多机共存时的本地与云端连接器显示名称 |
| `FAST_HOST_WIN_SHELL` / `FAST_HOST_WSL_DISTRO` | `wsl` / 系统默认发行版 | Windows `sh` / `pty_term` 默认走 WSL2 Bash（设为 `powershell` 则默认 PowerShell；命令加 `pwsh:` 前缀可单次切 PowerShell） |
| `FAST_HOST_IPC_DIR` / `FAST_HOST_ENABLE_FILE_IPC` | Windows 默认 `~/Workspaces/fhm_ipc` 开启；macOS 默认关闭 | Windows 离线文件邮箱 IPC 目录与开关（让 Windows `Gemini.exe` 零网络、零审批调用宿主机工具） |
| `FAST_HOST_RUNTIME_DIR` | macOS: `/tmp`；Windows: `%TEMP%` | 审计日志（`fast-host-mcp-audit.jsonl`）与后台任务日志存放目录 |
| `FAST_HOST_PRIVACY_EXTRA_RE` | 空 | 运行 `ops_verify_and_pack.py` 打包时追加的自定义隐私扫描正则 |

<details>
<summary><b>📁 查看完整项目目录结构</b></summary>

```text
fast-host-mcp/
├── server.py                   # 跨平台本地 MCP 服务入口（stdio / Streamable HTTP :8788 + Windows 文件邮箱 IPC）
├── cloud_gateway.py            # 本地控制台、HUD 后端与可选 OAuth 2.1 云端网关 (:8789)
├── fhm_ipc.ps1                 # Windows AppContainer 安全纯 PowerShell 离线文件邮箱客户端（零 Python、零网络）
├── fhm_ipc.py                  # 100% 离线本地文件邮箱客户端（Python 版，部署到 ~\Workspaces\fhm.py）
├── fhm_cli.py                  # 通用本地 CLI 桥接器（优先文件邮箱 IPC，自动回退 :8788 与同进程）
├── fast_host_hidden.cs         # Windows /target:winexe 零窗口启动器（CREATE_NO_WINDOW + Job Object，消灭黑框）
├── start_fast_host_win.pyw     # Windows 无窗口幂等启动器
├── gemini_auto_allow/          # Gemini 自动审批伴侣（macOS Swift + Windows UIA PS1 + Chrome/Edge 扩展）
├── core/                       # 权限沙盒、工作区隔离、Checkpoint、后台任务、遥测审计
├── tools/                      # 10 个跨平台聚合 MCP 工具实现（后台电脑 + 后台浏览器）
├── gateway/                    # OAuth 2.1、反代、设备路由分流、Dashboard UI
├── hud_web/                    # 离线 PixiJS WebGL Live2D 悬浮伴侣前端资源
├── assets/                     # 宣传视频、动态预览与 README 视觉展示素材
├── thought_hud.swift           # macOS 原生非激活悬浮 WKWebView 伴侣源码
├── vision_ocr.swift            # macOS Vision.framework 本地 OCR + 窗口列表源码
├── vision_ocr_win.cs           # Windows WinRT Media.Ocr + PrintWindow 遮挡窗口后台抓屏源码
├── sync_gemini_local_mcp.py    # Gemini.app 本地 MCP Schema 缓存同步工具
├── workspace_sandbox.sb        # 远程 Seatbelt 沙盒配置模板（macOS）
├── upgrade_permanent_tunnel.sh # Cloudflare Tunnel / Tailscale Funnel 配置指引
├── ops_verify_and_pack.py      # 语法检查、服务探测与便携打包脚本
├── skills/                     # 配套 Skill（macOS 本地 0 弹窗规则 + Windows Gemini.exe fhm.cmd 桥接指南）
├── tests/                      # 76 项回归与契约测试
├── install.sh                  # macOS 一键安装与 LaunchAgent 配置脚本
└── install_win.ps1             # Windows 一键安装、C# OCR 编译与计划任务配置脚本
```

</details>

---

<div align="center">

Released under the [MIT License](LICENSE) · Copyright © 2026 [siloar](https://github.com/siloar)

</div>
