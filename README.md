<div align="center">

<img src="assets/hero-banner.png" alt="fast-host-mcp banner" width="100%" />

<br />

[![macOS](https://img.shields.io/badge/macOS-Apple%20Silicon%20%26%20Intel-0f172a?style=flat-square&logo=apple&logoColor=38bdf8)](https://github.com/siloar/fast-host-mcp)
[![Python](https://img.shields.io/badge/Python-3.11%E2%80%933.13-0f172a?style=flat-square&logo=python&logoColor=38bdf8)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-2.3%20Streamable%20HTTP%20%2F%20stdio-0f172a?style=flat-square&color=6366f1)](server.py)
[![Mode](https://img.shields.io/badge/Mode-Local--First%20%C2%B7%20Cloud%20Optional-0f172a?style=flat-square&color=10b981)](#cloud)
[![Tests](https://img.shields.io/badge/Tests-72%2F72%20Passing-0f172a?style=flat-square&color=22c55e)](tests/test_regressions.py)
[![License](https://img.shields.io/badge/License-MIT-0f172a?style=flat-square&color=a78bfa)](LICENSE)

<p>
  <strong>超低延迟 macOS 宿主机 · 浏览器 · 桌面自动化 MCP 服务套件</strong><br />
  <sub>默认纯本地 0-Hop 直连运行 · 10 个高密度聚合工具 · Seatbelt 沙盒与原生弹窗护栏 · 本机控制台与 Live2D 伴侣 · 云端 OAuth 网关按需开启</sub>
</p>

<p>
  <a href="#promo">🎬 宣传视频</a> &nbsp;·&nbsp;
  <a href="#features">✨ 核心亮点</a> &nbsp;·&nbsp;
  <a href="#arch">🏗️ 架构概览</a> &nbsp;·&nbsp;
  <a href="#quickstart">⚡ 快速开始</a> &nbsp;·&nbsp;
  <a href="#tools">🧰 工具箱</a> &nbsp;·&nbsp;
  <a href="#security">🛡️ 安全机制</a> &nbsp;·&nbsp;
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

[![Watch 1080p HD Promo](https://img.shields.io/badge/%E2%96%B6%20%E8%A7%82%E7%9C%8B%20%2F%20%E4%B8%8B%E8%BD%BD%201080p%20%E6%9C%89%E5%A3%B0%E5%AE%8C%E6%95%B4%E5%AE%A3%E4%BC%A0%E7%89%87%20(MP4)-0ea5e9?style=for-the-badge)](https://github.com/siloar/fast-host-mcp/releases/download/v2.0.0/fast-host-mcp-promo.mp4)
&nbsp;
[![Release v2.0.0](https://img.shields.io/badge/Release-v2.0.0-7c3aed?style=for-the-badge)](https://github.com/siloar/fast-host-mcp/releases/tag/v2.0.0)

<sub>上方为 README 自动播放的轻量动图预览；点击按钮可获取 1920×1080 @ 30fps 带配乐完整版（亦位于仓库 <a href="assets/fast-host-mcp-promo.mp4">assets/fast-host-mcp-promo.mp4</a>）。</sub>

</div>

---

<a id="features"></a>
## ✨ 核心亮点

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>⚡ 0-Hop 纯本地极速直连</h3>
      <p>默认通过 <code>127.0.0.1:8788/mcp</code>（Streamable HTTP）或 <code>stdio</code> 本地直连，<b>零云端依赖、零 OAuth、零隧道</b>即可开箱使用，规避远程代理往返延迟。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🧰 10 个高密度聚合工具</h3>
      <p>涵盖 Shell、持久 Python REPL、文件快照编辑、PTY、离线 Vision OCR、浏览器与桌面自动化；支持 <code>batch</code> 单次顺序执行 <b>1–20 步</b> 及 <code>operation_id</code> 幂等重试。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🛡️ Seatbelt + 原生弹窗双护栏</h3>
      <p>默认隔离至单项目目录（<code>~/Workspaces</code>），动态注入 macOS Seatbelt 规则；检测到 <code>rm -rf</code>、<code>git reset --hard</code>、<code>sudo</code> 等高危命令自动弹出原生确认框，14 秒超时默认拒绝。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎭 双栏控制台 + Hakimi Live2D 伴侣</h3>
      <p>本机回环独占 <code>/dashboard</code> 实时展示在途推理、红绿 Diff 与一键 <code>Rewind</code>；原生 Swift + PixiJS 非激活悬浮窗 <code>fast-thought-hud</code> 同步呈现 Agent 思考流。</p>
    </td>
  </tr>
</table>

<div align="center">
  <img src="assets/showcase-dashboard.png" alt="Fast Host MCP 本地双栏控制台、Hakimi Live2D 悬浮伴侣与原生 Action Guard 预览" width="96%" />
  <br />
  <sub>本机双栏协同控制台（<code>127.0.0.1:8789/dashboard</code>） · Hakimi Live2D 悬浮伴侣 · 原生 macOS Action Guard 高危拦截弹窗</sub>
</div>

---

<a id="arch"></a>
## 🏗️ 架构概览

```mermaid
flowchart LR
    subgraph Local["核心 · 默认纯本地运行"]
        LC["Mac 本地客户端 (Gemini / Codex / Antigravity / Cursor / Claude)"]
        SRV["server.py (127.0.0.1:8788/mcp 或 stdio)"]
        CORE["10 个聚合工具 · Seatbelt 沙盒 · Action Guard · Checkpoint"]
        LC -- "0-Hop 本地直连" --> SRV
        SRV --> CORE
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

> **环境要求**：macOS（Apple Silicon / Intel） · Python `>=3.11, <3.14` · [`uv`](https://docs.astral.sh/uv/) · Xcode Command Line Tools（可选，用于编译 `swiftc` 原生组件）

### 1. 一键安装与启动（默认纯本地）

```bash
git clone https://github.com/siloar/fast-host-mcp.git
cd fast-host-mcp

# 安装 Python 依赖并编译 fast-vision-ocr / fast-thought-hud 到 ~/.local/bin
./install.sh

# 注册纯本地 LaunchAgents 开机自启（8788 本地 MCP + 8789 本地控制台/HUD + 悬浮伴侣，不开启云端 MCP）
./install.sh --launchagents
```

> 按需可选参数：
> - `./install.sh --launchagents --with-cloud-mcp`：同时启用可选的云端 OAuth 2.1 远程网关
> - `./install.sh --no-swift`：仅安装 Python 环境，跳过 Swift 二进制编译
> - `./install.sh --uninstall-launchagents`：停止并移除已安装的 LaunchAgents

### 2. 验证服务状态

```bash
# 检查本地 MCP 工具列表（返回 10 个聚合工具）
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

按需启动本地控制台、悬浮 HUD 或云端 MCP 网关：

```bash
# （可选）启动本地控制台与 HUD 后端（纯本地模式，不暴露 /mcp 和 /oauth/*，不生成 .oauth_state.json）
uv run python cloud_gateway.py --local-only

# （可选）启动桌面悬浮 HUD 伴侣（依赖上方 8789 端口）
~/.local/bin/fast-thought-hud

# （可选）需要手机 / Web 远程访问时，启用云端 MCP 模式
uv run python cloud_gateway.py --enable-cloud-mcp
```

</details>

<details>
<summary><b>🔌 客户端接入配置（Streamable HTTP / stdio / Gemini.app）</b></summary>

#### Streamable HTTP 模式（推荐，常驻零冷启动）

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

#### Gemini.app 本地缓存同步与配套 Skill（可选）

如果同时在 macOS Gemini.app 中注册了本地连接器（`@host`）与远程连接器（`@Online`）：

```bash
# 只读检查本地 MCP Schema 缓存是否过期
uv run python sync_gemini_local_mcp.py --status

# 自动备份后同步最新工具 Schema 与本地优先路由规则
uv run python sync_gemini_local_mcp.py --sync --quit-and-reopen
```

仓库内还附带配套 Agent Skill：[skills/proactive-tool-subagent-execution/SKILL.md](skills/proactive-tool-subagent-execution/SKILL.md)，可按需复制到客户端的 skills 目录。

</details>

---

<a id="tools"></a>
## 🧰 内置 MCP 工具箱（10 个）

| 工具 | 类型 | 核心能力 |
| :--- | :---: | :--- |
| **`sh`** | `内置` | 项目作用域 Shell 执行、macOS Seatbelt 沙盒、>18s 长任务自动转后台、高危命令原生弹窗拦截（Action Guard） |
| **`py`** | `内置` | 持久化 Python REPL，内置 `host` SDK（脚本内直接调用 `host.fs/sh/ego/gui/cua/ocr` 及思维流推送） |
| **`fs`** | `内置` | 项目隔离文件读写、SHA-256 乐观锁、`preview_edits`/`apply_edits`、`read_slices`/`read_chunk`、`outline`/`grep`/`find`/`spotlight`、Checkpoint 快照与 `rewind` 回滚、`.scratch/MEMORY.md` 记忆持久化、剪贴板/Finder/聊天媒体导入 |
| **`batch`** | `内置` | 单次 MCP 请求顺序执行 1–20 步工具调用，支持 `stop_on_error`、`compact` 大输出落盘与 `operation_id` 幂等重试 |
| **`bg`** | `内置` | 后台任务全生命周期管理（`list` / `status` / `logs` / `result` 10s 长轮询 / `stop`） |
| **`pty_term`** | `内置` | 持久化交互式 PTY 终端会话（`open` / `send` / `read` / `signal` / `list` / `close`） |
| **`gui`** | `内置` | macOS 原生控制与离线 `Vision.framework` 坐标 OCR（`apps` / `ocr_window` / `ocr_screen` / `applescript` / `open` / `capture_screen` / `clipboard_get/set` / `notify`，依赖本仓编译的 `fast-vision-ocr`） |
| **`sys_info`** | `内置` | 监听端口、进程、硬件信息、JSONL 遥测统计、Dashboard 与 HUD 状态 |
| **`ego`** | `可选` | 后台 Space 隔离的 Chromium 自动化（`open_read` / `nodejs` / `click` / `type` / `eval` / `screenshot` / `handoff`，需安装 `ego-browser`） |
| **`cua`** | `可选` | macOS 原生辅助功能树（AX Tree）与后台窗口自动化（需安装 `cua-driver`） |

---

<a id="security"></a>
## 🛡️ 安全机制

- **📁 单项目目录隔离**：绝大多数工具默认要求传入 `project="<slug>"`，所有读写与命令被严格围栏在 `~/Workspaces/projects/<slug>` 内，除非用户显式授权 `allow_outside=True`。
- **🧱 macOS Seatbelt 沙盒**：项目内 `sh` / `pty_term` 自动套用动态 Seatbelt 配置隔离其他工作区；远程 `allow_outside=True` 调用受 [workspace_sandbox.sb](workspace_sandbox.sb) 约束（可按需取消注释增强限制）。
- **⚠️ 高危命令 Action Guard**：识别 `rm -rf`、`git reset --hard`、`git push -f`、`sudo`、`diskutil erase`、`find -delete` 等危险操作时弹出原生 macOS 警告窗，**14 秒未点击批准自动拒绝（fail-closed）**。
- **🔒 并发保护与无损回滚**：`fs` 写入与补丁支持 `expected_sha256` 校验，变更前自动记录旁路 Checkpoint，外部编辑器改动即时提醒，随时通过工具或 `/dashboard` 红绿 Diff 与 `rewind`。
- **🏠 回环独占控制台**：`/dashboard` 与 `/dashboard/hud-app` 强制校验来源 IP 与 Host 为 `127.0.0.1`/`localhost`，并拒绝任何携带 `X-Forwarded-For` / `CF-Connecting-IP` / `Tailscale-User-*` 代理头的请求。

---

<a id="cloud"></a>
## ☁️ 可选：启用云端 MCP（手机 / Web 远程访问 + OAuth 2.1）

如果只需要在 Mac 本机使用，**完全可以跳过本节**——默认 `./install.sh --launchagents` 或 `cloud_gateway.py --local-only` 不会挂载 `/mcp` 与 `/oauth/*` 路由，也不会生成 `.oauth_state.json`。

当需要从手机或网页端远程连接本机 Mac 时，按需开启云端 MCP 网关：

1. **启动云端模式**：
   - LaunchAgents 方式：`./install.sh --launchagents --with-cloud-mcp`
   - 手动方式：`uv run python cloud_gateway.py --enable-cloud-mcp`
2. **获取本机授权口令**：首次以云端模式启动时会在项目根目录生成 `.oauth_state.json`（权限 `0600`），其中包含随机生成的 `owner_passphrase`。**切勿泄露或提交该文件。**
3. **配置 HTTPS 隧道**：通过 Tailscale Funnel 或 Cloudflare Named Tunnel 将 HTTPS 流量转发至 `http://127.0.0.1:8789`（运行 `./upgrade_permanent_tunnel.sh` 查看完整命令指引）。
4. **客户端 OAuth 授权**：在远程客户端填入 `https://<你的域名>/mcp`，通过标准 OAuth 2.1（PKCE + 动态客户端注册）输入 `owner_passphrase` 完成授权。
5. **智能设备分流**：网关（`gateway/routing.py`）会自动识别桌面端请求并优先引导使用本地 `@host`，手机/网页端或传 `caller_device="macos_unmounted"` 时无缝走云端通道。

---

## 🧪 开发、结构与环境变量

```bash
# 运行全部 72 项契约与回归测试
uv run python -m unittest discover -s tests -v

# 验证全部 Python/JS 语法与 HUD 静态资源完整性
uv run python -c "import ops_verify_and_pack as o; print(o.verify_syntax_and_hud_assets())"
```

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `FAST_HOST_ENABLE_CLOUD_MCP` | `1`（命令行 `--local-only` / `--enable-cloud-mcp` 优先） | 控制 `cloud_gateway.py` 是否挂载云端 OAuth 与 `/mcp` 远程路由（设为 `0` 仅提供本地控制台与 HUD） |
| `FAST_HOST_RUNTIME_DIR` | `/tmp` | 审计日志（`fast-host-mcp-audit.jsonl`）与后台任务日志存放目录 |
| `FAST_HOST_PRIVACY_EXTRA_RE` | 空 | 运行 `ops_verify_and_pack.py` 打包时追加的自定义隐私扫描正则 |

<details>
<summary><b>📁 查看完整项目目录结构</b></summary>

```text
fast-host-mcp/
├── server.py                   # 本地 MCP 服务入口（stdio / Streamable HTTP :8788）
├── cloud_gateway.py            # 本地控制台、HUD 后端与可选 OAuth 2.1 云端网关 (:8789)
├── core/                       # 权限沙盒、工作区隔离、Checkpoint、后台任务、遥测审计
├── tools/                      # 10 个聚合 MCP 工具实现
├── gateway/                    # OAuth 2.1、反代、设备路由分流、Dashboard UI
├── hud_web/                    # 离线 PixiJS WebGL Live2D 悬浮伴侣前端资源
├── assets/                     # 宣传视频、动态预览与 README 视觉展示素材
├── thought_hud.swift           # macOS 原生非激活悬浮 WKWebView 伴侣源码
├── vision_ocr.swift            # macOS Vision.framework 本地 OCR + 窗口列表源码
├── sync_gemini_local_mcp.py    # Gemini.app 本地 MCP Schema 缓存同步工具
├── workspace_sandbox.sb        # 远程 Seatbelt 沙盒配置模板
├── upgrade_permanent_tunnel.sh # Cloudflare Tunnel / Tailscale Funnel 配置指引
├── ops_verify_and_pack.py      # 语法检查、服务探测与便携打包脚本
├── skills/                     # 配套 Agent Skill
├── tests/                      # 72 项回归与契约测试
└── install.sh                  # macOS 一键安装与 LaunchAgent 配置脚本
```

</details>

---

<div align="center">

Released under the [MIT License](LICENSE) · Copyright © 2026 [siloar](https://github.com/siloar)

</div>
