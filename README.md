<div align="center">

<img src="assets/hero-banner.png" alt="fast-host-mcp banner" width="100%" />

<br />

[![Platform](https://img.shields.io/badge/Platform-macOS%20%26%20Windows%2011-0f172a?style=flat-square&logo=apple&logoColor=38bdf8)](https://github.com/siloar/fast-host-mcp)
[![Background](https://img.shields.io/badge/Desktop%20%26%20Browser-100%25%20Background-0f172a?style=flat-square&color=38bdf8)](#why)
[![Zero Approval](https://img.shields.io/badge/Approvals-Zero%20Popups%20%2B%20Auto--Allow-0f172a?style=flat-square&color=22c55e)](#auto-allow)
[![Mode](https://img.shields.io/badge/Mode-Local--First%20%C2%B7%20Cloud%20Optional-0f172a?style=flat-square&color=10b981)](#cloud)
[![License](https://img.shields.io/badge/License-MIT-0f172a?style=flat-square&color=a78bfa)](LICENSE)

<p>
  <strong>你在前台照常忙你的，让 Gemini 在「后台」直接操控你的 Mac / Windows 电脑和浏览器、零审批干完一整天活</strong><br />
  <sub>macOS &amp; Windows 10/11 双端支持 · 原生项目侧边栏 v2.1 · 后台运营 X &amp; B站 · 控真机清磁盘 · 跨机调 GPU · 双端自动审批守护（174 Py + 111 Swift + 8 Win 自检）</sub>
</p>

<table>
  <tr>
    <td align="center">🏠 <b>当前：项目总览 Overview</b></td>
    <td align="center"><a href="docs/MACOS.md">🍎 <b>macOS 完整部署指南 →</b></a></td>
    <td align="center"><a href="docs/WINDOWS.md">🪟 <b>Windows 10/11 完整部署指南 →</b></a></td>
  </tr>
</table>

<p>
  <a href="#promo">🎬 宣传视频</a> &nbsp;·&nbsp;
  <a href="#cases">🔥 真实玩法</a> &nbsp;·&nbsp;
  <a href="#why">💡 核心原理</a> &nbsp;·&nbsp;
  <a href="#project-sidebar">📌 项目侧边栏 v2.1</a> &nbsp;·&nbsp;
  <a href="#auto-allow">🚀 零审批方案</a> &nbsp;·&nbsp;
  <a href="#quickstart">⚡ 平台切换与快速开始</a> &nbsp;·&nbsp;
  <a href="#tools">🧰 11 工具箱</a> &nbsp;·&nbsp;
  <a href="#cloud">☁️ 可选云端与多机协同</a>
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

不是玩具 Demo，而是每天都在本机 Mac 与 Windows GPU 工作站后台自动跑的生产力场景：

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>𝕏 自动运营 X（Twitter）&amp; B 站自媒体</h3>
      <p>Gemini 在独立后台浏览器（<code>ego</code>）里刷热点趋势、沉淀每日运营情报台账、起草文案与配图、发帖并抓取互动数据复盘——<b>完全不抢你前台正在看的浏览器</b>。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎬 一句话全自动出 2K / 1080p 短片</h3>
      <p>后台自动写分镜脚本、生成 2K 封面与动画素材、合成旁白配音 + BGM 响度归一化，再用 <code>ffmpeg</code> 一键封装完整成片并准备好发布物料。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>📱 后台操控真机 &amp; 批量桌面自动化</h3>
      <p>后台连接真机或通过无抢焦控件树（<code>cua</code>）与被遮挡窗口离线 OCR（<code>gui</code>）操作桌面软件，全程实时输出进度，零人工点击。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🧹 深度清理磁盘 / 跨机调度 RTX GPU</h3>
      <p>Mac 主力机日常交互，同时无感调度局域网或远程 Windows GPU 工作站（<code>@win-host</code> / <code>@WinOnline</code>）跑 CUDA 推理、训练与渲染 Benchmark。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🎭 从零构建完整工程与创意交互产品</h3>
      <p>多项目隔离读写、自动跑完整测试套件、后台拉起服务并截图/OCR 视觉验收，所有文件变更自动创建旁路快照，随时一键回滚。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🔍 多子智能体并行考古与协同落地</h3>
      <p>主对话走本地 <code>@host</code> 0-Hop 零弹窗执行，云端子智能体按需接入 <code>@Online</code> 并行调研与代码分析，15 秒冷启动自动同步项目上下文。</p>
    </td>
  </tr>
</table>

---

<a id="why"></a>
## 💡 为什么它能做到？（三大核心能力）

用一句话说：**把 Gemini 变成一个真正能干活、不打扰你、也不用你一直点“允许”的 macOS / Windows 后台全自动代理。**

<table>
  <tr>
    <td width="33.3%" valign="top">
      <h3>🖥️ 后台直接用你的电脑</h3>
      <p><b>不抢鼠标、不抢键盘、不切前台窗口。</b></p>
      <p>后台执行 Shell / WSL2 / PowerShell / Python / 持久 PTY 终端，并通过 <code>cua</code>（macOS AX 树 / Windows Named Pipe）+ <code>gui</code>（macOS Vision / Windows WinRT + <code>PrintWindow</code> 被遮挡抓屏 OCR）在后台操控桌面软件。</p>
    </td>
    <td width="33.3%" valign="top">
      <h3>🌐 后台直接用浏览器</h3>
      <p><b>独立后台空间，零窗口打扰。</b></p>
      <p>通过 <code>ego</code>（<code>ego-browser</code> 独立后台 Chromium），Gemini 在看不见的后台空间里打开网页、抓数据、填表、点击、执行脚本与截图，<b>绝不抢走你正在用的浏览器焦点</b>。</p>
    </td>
    <td width="33.3%" valign="top">
      <h3>🚀 彻底避免频繁审批</h3>
      <p><b>告别每步都点“允许”，真正无人值守。</b></p>
      <p>第一层用本地 0-Hop MCP / 通信层虚拟 MCP 绕开常规工具审批卡；第二层内置双端自动审批守护（macOS <code>GeminiAutoAllow.app v5.1</code> + Windows UIA + 浏览器扩展），自动放行残留权限卡。</p>
    </td>
  </tr>
</table>

---

<a id="project-sidebar"></a>
## 📌 原生项目侧边栏 `GeminiProjectBar v2.1` & 统一项目控制面

为解决长周期多项目并行开发时的上下文串台与历史对话散落问题，仓库提供 **macOS 原生无焦点项目侧边栏（[gemini_project_bar/](gemini_project_bar/)）** 与跨平台 **统一项目控制面（`project` 工具）**：

<div align="center">
  <img src="assets/sidebar-v2-preview.png" alt="GeminiProjectBar v2.1 浅色与深色模式原生视觉预览" width="90%" />
  <br />
  <sub><code>GeminiProjectBar v2.1</code> 浅色（<code>#F6F7F9</code>）与深色（<code>#16181D</code>）毛玻璃实机渲染 · 4 档大字号排版 · <code>0ms</code> 乐观交互</sub>
</div>

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🧭 macOS 原生项目侧边栏（<code>v2.1</code>）</h3>
      <ul>
        <li><b>清透毛玻璃与大字号层级</b>：原生 <code>NSVisualEffectView(.sidebar)</code> 叠加冷中性底色，4 档舒展字号（项目头 <code>13.5pt</code> / 行高 <code>33pt</code>，对话与 Todo <code>13pt</code> / 行高 <code>31pt</code>），单层克制选中态与低饱和语义色。</li>
        <li><b><code>0ms</code> 乐观更新与极速手感</b>：置顶、归档、重命名、移动对话、Todo 增删改全链路 <code>0ms</code> 本地生效 + <code>mutationEpoch</code> 防闪烁回弹；单击对话立即秒切，<code>+ 新建对话</code> <code>&lt;= 220ms</code> 并行唤起窗口。</li>
        <li><b>中文输入法友好 &amp; 动态热键</b>：<code>FocusAwareTextField</code> 原生保护中文拼音候选框（<code>hasMarkedText</code>）；前台动态启用 Carbon <code>⌘K</code> 搜索与 <code>⌥⌘P</code> 显隐热键，切走自动释放。</li>
        <li><b>零阻塞跟随 &amp; 防串台</b>：后台专用 <code>axLayoutQueue</code> 零主线程卡顿，对齐原生 <code>splitterX</code> 拖拽零抖动，<code>(windowID, title)</code> 复合缓存杜绝同名对话误高亮。</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>🎛️ 跨平台项目控制面 &amp; gRPC 桥接</h3>
      <ul>
        <li><b>统一 <code>project</code> 控制面</b>：macOS 与 Windows 共享同一套项目注册与切换（<code>list</code> / <code>select</code> / <code>create</code> / <code>link</code> / <code>scan</code> / <code>pin</code> / <code>archive</code>）、代码地图（<code>map</code>）、结构化 Git（<code>git</code>）、项目 Todo（<code>todo</code>）与一键验收（<code>verify</code>）。</li>
        <li><b>逐会话上下文自动注入</b>：<code>gemini_rpc_bridge.py</code> 自动为项目会话注入 <code>@host [Project: &lt;slug&gt; | dir: &lt;root_path&gt;]</code>，支持 <code>/p &lt;slug&gt;</code> 快捷切换与 <code>/p clear</code> 解绑。</li>
        <li><b>子智能体与闲聊严格隔离</b>：自动隔离 <code>@Online</code> 子智能体流与无本地 MCP 的普通闲聊，防止后台子任务抢走新会话绑定，并自动剥离注入头生成干净会话标题。</li>
      </ul>
    </td>
  </tr>
</table>

---

<a id="auto-allow"></a>
## 🚀 双层「零审批」全自动方案

1. **第一层 · 0 弹窗纯本地通道**：
   - **macOS**：`Gemini.app` 直挂本地 `http://127.0.0.1:8788/mcp`（`@host`），配合 [gateway/gemini_rpc_bridge.py](gateway/gemini_rpc_bridge.py)（`:8899`）首轮自动注入 `@host ` 与项目头，日常操作 **0 审批弹窗**。
   - **Windows 10/11**：通过通信层虚拟 MCP + WebChannel 双协议桥（[gateway/win_grpc_bridge.py](gateway/win_grpc_bridge.py)，`:8899`）将本地 `:8788/mcp` 透明虚拟挂载为原版 `Gemini.exe` 的原生本地 MCP（`custom_local_mcp__win-host:*`）并在 Task 首轮自动注入 `@win-host `——**零改客户端二进制、零系统代理、零公网隧道、0 审批弹窗**。
2. **第二层 · 三端自动审批伴侣（[gemini_auto_allow/](gemini_auto_allow/)）**：
   - **macOS `GeminiAutoAllow.app v5.1`**：自动放行活跃权限卡片、毫秒级后台会话快切放行，并与 `GeminiProjectBar v2.1` 建立双向协同礼让锁（内置 15 项自测）。
   - **Windows `gemini-auto-allow-win.ps1`**：零依赖 `.NET UIAutomation` + `InvokePattern` 无抢焦后台放行，同时覆盖 `Gemini.exe` 多窗口与 Edge/Chrome（内置 8 项自测）。
   - **网页版扩展 `gemini_auto_allow/web-extension/`**：Manifest V3 浏览器扩展，自动放行 `https://gemini.google.com/*` 多标签页活跃权限卡。

---

<a id="quickstart"></a>
## ⚡ 平台切换与快速开始（macOS / Windows 独立分册）

本仓库所有核心工具协议在 **macOS** 与 **Windows 10/11** 上完全一致，同时针对各自操作系统提供深度原生实现。**请直接点击下方独立平台指南，或展开对应系统快速命令：**

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🍎 macOS 独立完整指南</h3>
      <p>包含 <code>install.sh</code> 一键部署、<code>GeminiProjectBar v2.1</code> 原生侧边栏、<code>GeminiAutoAllow.app v5.1</code>、macOS 15 / 26.4「系统与 App 保护覆盖」权限配置与 <code>:8899</code> gRPC 桥接。</p>
      <p><a href="docs/MACOS.md"><b>👉 打开 docs/MACOS.md 查看完整 macOS 文档 →</b></a></p>
    </td>
    <td width="50%" valign="top">
      <h3>🪟 Windows 10/11 独立完整指南</h3>
      <p>包含 <code>install_win.ps1</code> 零黑框计划任务、原版 <code>Gemini.exe</code> <code>:8899</code> 虚拟 MCP 挂载 + Clash Verge TUN 故障回落脚本、WSL2/PowerShell 双引擎、<code>PrintWindow</code> 后台 OCR 与 NVIDIA GPU 遥测。</p>
      <p><a href="docs/WINDOWS.md"><b>👉 打开 docs/WINDOWS.md 查看完整 Windows 文档 →</b></a></p>
    </td>
  </tr>
</table>

<details open>
<summary><b>🍎 展开 / 收起：macOS 30 秒极速安装命令（完整说明见 <a href="docs/MACOS.md">docs/MACOS.md</a>）</b></summary>

```bash
git clone https://github.com/siloar/fast-host-mcp.git
cd fast-host-mcp

# 1) 安装依赖并编译 fast-vision-ocr / GeminiAutoAllow.app (v5.1) / GeminiProjectBar.app (v2.1)
./install.sh

# 2) 注册并启动本地开机自启（8788 本地 MCP + 8789 本地控制台 + 原生项目侧边栏 + 自动审批）
./install.sh --launchagents --with-project-bar --with-auto-allow

# 3) 在访达中定位两个 .app，拖入「系统设置 -> 隐私与安全性 -> 辅助功能」（macOS 26.4+ 为「系统与 App 保护覆盖」）
open -R gemini_project_bar/GeminiProjectBar.app
open -R gemini_auto_allow/GeminiAutoAllow.app
```

</details>

<details>
<summary><b>🪟 展开 / 收起：Windows 10/11 30 秒极速安装命令（完整说明见 <a href="docs/WINDOWS.md">docs/WINDOWS.md</a>）</b></summary>

```powershell
git clone https://github.com/siloar/fast-host-mcp.git
cd fast-host-mcp

# 1) 安装 Python 依赖，使用系统内置 .NET csc.exe 编译 fast-vision-ocr.exe 与零黑框启动器 fast-host-hidden.exe
.\install_win.ps1

# 2) 注册零黑框开机自启计划任务（8788 本地 MCP + 8789 本地控制台 + 8899 虚拟 MCP 桥接并自动信任本地 CA）
.\install_win.ps1 -RegisterTasks -WithAutoAllow
```

> 原版 `Gemini.exe` 的 Clash Verge TUN 分流脚本与状态校验步骤详见 **[`docs/WINDOWS.md`](docs/WINDOWS.md)**；Antigravity / Cursor / Claude Desktop / Codex 直接连接 `http://127.0.0.1:8788/mcp` 即可。

</details>

### 双平台原生能力对照表

| 核心能力 | 🍎 macOS 实现（详见 [`docs/MACOS.md`](docs/MACOS.md)） | 🪟 Windows 10/11 实现（详见 [`docs/WINDOWS.md`](docs/WINDOWS.md)） |
| :--- | :--- | :--- |
| **Gemini 桌面端接入** | `Gemini.app` 直挂 `:8788/mcp` + `gemini_rpc_bridge.py` 自动 `@host` & 项目头 + `GeminiProjectBar v2.1` 原生项目侧边栏 | `win_grpc_bridge.py`（`:8899`）通信层虚拟挂载 `custom_local_mcp__win-host:*` + Task 首轮自动 `@win-host `（零改客户端 · 0 弹窗） |
| **Shell & 交互终端 (`sh` / `pty_term`)** | `/bin/zsh` + Seatbelt 动态项目沙盒 | 默认 **WSL2 Bash**，命令加 `pwsh:` 前缀秒切 UTF-8 PowerShell |
| **后台窗口抓屏 & 离线 OCR (`gui`)** | Swift `Vision.framework` (`vision_ocr.swift`) | 零依赖 C# WinRT `Windows.Media.Ocr` + `PrintWindow(PW_RENDERFULLCONTENT)` 被遮挡窗口抓屏 (`vision_ocr_win.cs`) |
| **后台桌面自动化 (`cua`)** | `CuaDriver.app` (Unix Socket + AX 树) | `cua-driver.exe` (Named Pipe `\\.\pipe\cua-driver`) |
| **后台浏览器 (`ego`)** | `ego-browser` 独立后台 Space | 自动探测 `Citro Labs\ego lite\ego-browser.exe` |
| **高危命令拦截 (`Action Guard`)** | 原生 `osascript` 14s 超时确认弹窗 | Win32 `MessageBoxTimeoutW` 14s 置顶确认弹窗 |
| **硬件 & GPU 遥测 (`sys_info hw`)** | `sw_vers` / `sysctl` / 磁盘遥测 | WMI CPU/内存/磁盘 + **`nvidia-smi` NVIDIA GPU 显存/温度/利用率** |
| **后台常驻 & 自动审批** | `LaunchAgents` + `GeminiAutoAllow.app v5.1`（Apple 证书自动签名 + 双向礼让锁） | `fast-host-hidden.exe` 零黑框启动器 + 计划任务看门狗 + `gemini-auto-allow-win.ps1` UIA 无抢焦放行 |

---

<a id="arch"></a>
## 🏗️ 架构概览与本机双栏控制台

```mermaid
flowchart LR
    subgraph Local["核心 · 纯本地后台执行 + 零审批"]
        GEM["Gemini.app / Gemini.exe / MCP 客户端"]
        BRIDGE["gRPC 桥接 (:8899 gemini_rpc_bridge / win_grpc_bridge)"]
        ALLOW["自动审批伴侣 (GeminiAutoAllow v5.1 / UIA / WebExt)"]
        SRV["server.py (127.0.0.1:8788/mcp 或 stdio)"]
        BG_PC["后台电脑操控 (project / fs / sh / py / pty_term / cua / gui)"]
        BG_WEB["后台浏览器操控 (ego 独立空间 Chromium · 不抢焦点)"]
        GEM -- "0-Hop 直连或虚拟本地 MCP" --> SRV
        BRIDGE -. "首轮自动注入 @host/@win-host 与项目头" .-> GEM
        ALLOW -. "无感放行残留审批卡" .-> GEM
        SRV --> BG_PC
        SRV --> BG_WEB
    end

    subgraph UI["本地可视化与项目侧边栏 · 默认 --local-only"]
        GW_LOC["cloud_gateway.py --local-only (127.0.0.1:8789)"]
        DASH["/dashboard 本机双栏协同控制台 (仅回环)"]
        SIDEBAR["GeminiProjectBar v2.1 (macOS 原生毛玻璃项目侧边栏)"]
        GW_LOC --> SRV
        GW_LOC --> DASH
        GW_LOC --> SIDEBAR
    end

    subgraph Cloud["可选远程与子智能体通道 · 默认关闭 (--with-cloud-mcp)"]
        RC["手机 / Web / invoke_subagent (@Online / @WinOnline)"]
        TUN["Tailscale Funnel / Cloudflare Tunnel"]
        GW_CLD["cloud_gateway.py --enable-cloud-mcp (OAuth 2.1 + PKCE)"]
        RC -- "HTTPS" --> TUN --> GW_CLD --> SRV
    end
```

全后台运行并不意味着“黑箱”——随时打开本机回环控制台 `http://127.0.0.1:8789/dashboard` 即可查看实时工具流、审计文件红绿 Diff、终止后台长任务或一键 `Rewind` 回滚文件快照：

<div align="center">
  <img src="assets/showcase-dashboard.png" alt="Fast Host MCP 本地双栏协同控制台与原生 Action Guard 预览" width="94%" />
</div>

---

<a id="tools"></a>
## 🧰 内置 MCP 工具箱（11 个跨平台聚合工具）

| 工具 | 定位 | 核心能力 |
| :--- | :---: | :--- |
| **`project`** | `项目控制面` | 统一项目注册与工作区切换（`list` / `current` / `select` / `create` / `link` / `unlink` / `scan` / `pin` / `archive`）、代码库 `map`、结构化 `git`、`todo` 与自动 `verify` |
| **`ego`** | `后台浏览器` | 独立后台 Chromium 自动化（`open_read` / `nodejs` / `click` / `type` / `eval` / `screenshot` / `handoff`，全程不抢前台焦点） |
| **`cua`** | `后台桌面 GUI` | macOS AX Tree / Windows Named Pipe 后台窗口点击、输入、快捷键与控件树操控 |
| **`gui`** | `识屏 & 桌面辅助` | 离线窗口坐标 OCR（macOS `Vision.framework` / Windows WinRT + `PrintWindow` 被遮挡抓屏）、剪贴板读写、Finder/Explorer 选中项 |
| **`sh`** | `后台终端` | 项目作用域 Shell 执行（macOS `/bin/zsh` + Seatbelt；Windows WSL2 + `pwsh:` 秒切 PowerShell）、>18s 自动转后台、高危命令弹窗兜底 |
| **`py`** | `Python SDK` | 持久化 Python 会话，内置 `host` SDK（脚本内直接串行编排 `host.fs/sh/ego/gui/cua/ocr`） |
| **`fs`** | `项目文件与记忆` | 项目隔离读写、SHA-256 乐观锁、`preview_edits`/`apply_edits`、`read_slices`/`read_chunk`、`outline`/`grep`/`find`、旁路 Checkpoint 与一键 `rewind`、SQLite FTS5 项目记忆与大输出 `output_search` |
| **`batch`** | `高速批处理` | 单次 MCP 请求顺序执行 1–20 步工具调用，支持 `stop_on_error`、`compact` 与 `operation_id` 幂等重试 |
| **`bg`** | `后台任务` | 后台长任务全生命周期管理（`list` / `status` / `logs` / `result` 长轮询 / `stop`） |
| **`pty_term`** | `交互终端` | 持久化交互式 PTY 终端会话（`open` / `send` / `read` / `signal` / `list` / `close`） |
| **`sys_info`** | `状态与 GPU 遥测` | 监听端口、Top 进程、硬件与 NVIDIA GPU 信息、`64KB` 尾部增量缓存遥测统计 |

---

<a id="security"></a>
## 🛡️ 安全兜底机制（日常 0 打断，真正危险才拦截）

- **📁 单项目目录边界**：工具默认绑定 `project="<slug>"`，文件读写与命令执行严格限制在对应项目根目录内，防止跨项目误改。
- **🧱 动态沙盒隔离**：macOS 项目内 `sh` / `pty_term` 自动套用动态 Seatbelt 沙盒；远程调用受 [workspace_sandbox.sb](workspace_sandbox.sb) 约束。
- **⚠️ 高危命令原生弹窗（Action Guard）**：日常开发命令全部 0 弹窗放行，仅命中 `rm -rf`、`git reset --hard`、`git push -f`、`sudo`、`diskutil erase`、`Remove-Item -Recurse`、`format` 等不可逆命令时弹出 14 秒超时拒绝警告窗。
- **🔒 乐观锁与一键回滚**：`fs` 修改校验 `expected_sha256` 并自动生成旁路 Checkpoint，随时在 `/dashboard` 查看 Diff 并一键 `rewind`。
- **🏠 回环独占控制台**：`/dashboard` 强制校验来源为 `127.0.0.1` / `localhost`，拒绝任何携带代理转发头的外部请求。

---

<a id="cloud"></a>
## ☁️ 可选云端网关、双平面子智能体与多机协同

默认安装运行在纯本地 `--local-only` 模式（不暴露 `/mcp` 与 `/oauth/*`，不生成 `.oauth_state.json`）。需要手机/Web 远程控制、云端子智能体（`invoke_subagent`）访问本地项目，或 **Mac + Windows GPU 工作站双机联动** 时：

1. **按需开启 OAuth 2.1 云端网关**：
   - macOS：`./install.sh --launchagents --with-cloud-mcp`
   - Windows：`.\install_win.ps1 -RegisterTasks -WithCloudMcp`
2. **配置 HTTPS 隧道并授权**：通过 Tailscale Funnel 或 Cloudflare Named Tunnel 将 HTTPS 流量转发至 `http://127.0.0.1:8789`（见 `./upgrade_permanent_tunnel.sh`），在客户端填入 `https://<你的域名>/mcp` 并使用 `.oauth_state.json` 中的 `owner_passphrase` 完成 PKCE 授权。
3. **双平面协同与多机命名**：
   - 主对话严格锁定本地 `@host` / `@win-host`（0 弹窗），派发云端子智能体时以 `@Online [Project: <slug> | dir: <root_path>] ` 按需交接（详见 [skills/proactive-tool-subagent-execution/SKILL.md](skills/proactive-tool-subagent-execution/SKILL.md)）；
   - 通过 `FAST_HOST_LOCAL_NAME` / `FAST_HOST_CLOUD_NAME`，Mac（`@host` / `@Online`）与 Windows 算力机（`@win-host` / `@WinOnline`）可同时挂载在同一账号下协同工作。

---

## 🧪 测试验收、环境变量与目录结构

```bash
# 1) 运行全部 174 项 Python 单元测试（核心控制面、项目记忆、macOS/Windows gRPC 桥接等）
uv run python -m unittest discover -s tests -q

# 2) macOS：运行 GeminiProjectBar v2.1 96 项自测 + GeminiAutoAllow v5.1 15 项自测（共 111 项 Swift 自测）
./gemini_project_bar/GeminiProjectBar --self-test
./gemini_auto_allow/GeminiAutoAllow.app/Contents/MacOS/GeminiAutoAllow --test

# 3) Windows：运行 UIAutomation 自动审批 8 项自测
powershell -NoProfile -ExecutionPolicy Bypass -File gemini_auto_allow\gemini-auto-allow-win.ps1 -SelfTest

# 4) 验证全部 Python/Dashboard JS 语法与驻留服务代码漂移（确认 DRIFT: []）
uv run python -c "import ops_verify_and_pack as o; print(o.verify_syntax_and_assets()); print('DRIFT:', o.check_daemon_code_drift())"
```

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `FAST_HOST_ENABLE_CLOUD_MCP` | `1`（命令行 `--local-only` 优先） | 控制 `cloud_gateway.py` 是否挂载云端 OAuth 2.1 与 `/mcp` 远程路由 |
| `FAST_HOST_LOCAL_NAME` / `FAST_HOST_CLOUD_NAME` | macOS: `host`/`Online`；Win: `win-host`/`WinOnline` | 自定义多机共存时的本地与云端连接器名称 |
| `FAST_HOST_BRIDGE_MODE` / `FAST_HOST_BRIDGE_MENTION` | `smart` / `@host ` | macOS `gemini_rpc_bridge.py` 注入模式与默认连接器前缀 |
| `FAST_HOST_BRIDGE_UNDEFER_LOCAL_MCP` | `1` | 自动清除本地工具 `defer_loading`，避免首轮延迟展开 |
| `FAST_HOST_WIN_SHELL` / `FAST_HOST_WSL_DISTRO` | `wsl` / 系统默认发行版 | Windows 默认走 WSL2 Bash（设为 `powershell` 切原生 PowerShell） |
| `FAST_HOST_WIN_BRIDGE_PORT` / `FAST_HOST_WIN_BRIDGE_UPSTREAM_PROXY` | `8899` / 自动探测 `:7897` | Windows `win_grpc_bridge.py` 端口与上游代理 |
| `FAST_HOST_RUNTIME_DIR` | macOS: `/tmp`；Windows: `%TEMP%` | 审计日志 `fast-host-mcp-audit.jsonl` 与后台任务日志目录 |

<details>
<summary><b>📁 查看完整项目目录结构</b></summary>

```text
fast-host-mcp/
├── docs/
│   ├── MACOS.md                # 🍎 macOS 独立完整部署与使用指南（侧边栏 v2.1 / 自动审批 v5.1 / gRPC 桥接）
│   └── WINDOWS.md              # 🪟 Windows 10/11 独立完整部署与使用指南（零黑框服务 / Gemini.exe 虚拟挂载 / GPU）
├── server.py                   # 核心 MCP 服务入口（stdio / Streamable HTTP :8788）
├── cloud_gateway.py            # 本地双栏控制台、侧边栏 Overlay API 与可选 OAuth 2.1 云端网关 (:8789)
├── gemini_project_bar/         # macOS 原生毛玻璃项目侧边栏 v2.1（GeminiProjectBar.swift + build.sh）
├── gemini_auto_allow/          # 三端自动审批伴侣（macOS Swift v5.1 + Windows UIA PS1 + Chrome/Edge 扩展）
├── core/                       # 权限沙盒、工作区隔离、项目控制面（projects/codeintel/git_ops/verify）、Checkpoint、遥测
├── tools/                      # 11 个跨平台聚合 MCP 工具实现（project/fs/sh/py/pty_term/batch/bg/cua/gui/ego/sys_info）
├── gateway/                    # OAuth 2.1、Dashboard UI、macOS/Windows gRPC 桥接（gemini_rpc_bridge.py / win_grpc_bridge.py）
├── assets/                     # 宣传视频、动态预览、侧边栏 v2.1 双色渲染图与控制台展示素材
├── vision_ocr.swift            # macOS Vision.framework 离线窗口 OCR 源码
├── vision_ocr_win.cs           # Windows WinRT Media.Ocr + PrintWindow 被遮挡窗口后台抓屏源码
├── fast_host_hidden.cs         # Windows /target:winexe 零黑框启动器（CREATE_NO_WINDOW + Job Object）
├── start_fast_host_win.pyw     # Windows 无窗口幂等启动脚本（8788 + 8789 + 8899）
├── sync_gemini_local_mcp.py    # macOS Gemini.app 本地 CoreData 工具 Schema 同步工具
├── workspace_sandbox.sb        # macOS Seatbelt 沙盒配置模板
├── ops_verify_and_pack.py      # 语法检查、双通道探针、侧边栏自检、代码漂移检测与打包脚本
├── skills/                     # 配套 Agent Skill（主对话 @host 与云端子智能体 @Online 协同规范）
├── tests/                      # 174 项 Python 单元测试（回归、契约、项目控制面、双端 gRPC 桥接）
├── install.sh                  # macOS 一键编译、开发者证书自动签名与 LaunchAgents 安装脚本
└── install_win.ps1             # Windows 一键编译、桥接 CA 信任与零黑框计划任务安装脚本
```

</details>

---

<div align="center">

Released under the [MIT License](LICENSE) · Copyright © 2026 [siloar](https://github.com/siloar)

</div>
