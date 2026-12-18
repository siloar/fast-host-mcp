# fast-host-mcp

面向 macOS 的超低延迟本机宿主机、浏览器与桌面自动化 **MCP (Model Context Protocol)** 服务套件（v2.0.0）。

默认**纯本地运行**（零云端依赖、零 OAuth、零隧道），通过 **10 个高密度聚合工具**、项目级 **Seatbelt 沙盒隔离**、**高危命令原生弹窗拦截**、**本机回环控制台**与 **Live2D 悬浮思维伴侣 HUD**，让 AI 客户端以极低往返开销安全操作你的 Mac；同时内置**可选的 OAuth 2.1 云端 MCP 网关**，按需开启即可供手机或 Web 远程接入。

## 架构概览

```text
【核心 · 默认纯本地】
本地客户端 (Gemini / Codex / Antigravity / Cursor / Claude)
  └── Streamable HTTP (0-hop) ──▶ server.py (127.0.0.1:8788/mcp)  [或 stdio 模式]
                                     ├── 10 个聚合 MCP 工具 (sh / py / fs / batch / bg / pty_term / ego / cua / gui / sys_info)
                                     ├── 项目隔离 (~/Workspaces) + Seatbelt 沙盒 + Action Guard 弹窗
                                     └── Checkpoint 快照回滚 / 遥测审计 / 后台任务注册表

本地控制台与悬浮 HUD（可选，默认 --local-only，仅回环 127.0.0.1）
  └── cloud_gateway.py --local-only (127.0.0.1:8789)
        ├── /health & /dashboard       仅限本机 127.0.0.1 访问的协同控制台
        └── /dashboard/hud-app ──▶ fast-thought-hud (原生悬浮伴侣窗口)

【可选扩展 · 默认关闭】云端 MCP 远程网关（--enable-cloud-mcp / --with-cloud-mcp）
手机 / Web 远程客户端 (经 Tailscale Funnel 或 Cloudflare Named Tunnel)
  └── HTTPS + OAuth 2.1 (PKCE) ──▶ cloud_gateway.py --enable-cloud-mcp (127.0.0.1:8789)
                                     └── /mcp & /oauth/*  OAuth 鉴权 + 设备路由分流 + 远程沙盒包装
```

## 内置 MCP 工具（10 个）

| 工具 | 核心能力 | 依赖 |
| :--- | :--- | :--- |
| `sh` | 项目作用域 Shell 执行、macOS Seatbelt 沙盒、长任务自动转后台、高危命令原生弹窗确认（Action Guard） | 内置 |
| `py` | 持久化 Python REPL，内置 `host` SDK（可在脚本中直接调用 `host.fs/sh/ego/gui/cua/ocr` 及思维流推送） | 内置 |
| `fs` | 项目隔离文件读写、SHA-256 乐观锁校验、`preview_edits`/`apply_edits` 批量编辑、`read_slices`/`read_chunk`、`outline`/`grep`/`find`/`spotlight`、Checkpoint 快照与 `rewind` 回滚、`.scratch/MEMORY.md` 持久化、剪贴板/Finder/聊天媒体导入 | 内置 |
| `batch` | 单次请求顺序执行 1–20 步工具调用，支持 `stop_on_error`、`compact` 大输出落盘与 `operation_id` 幂等重试 | 内置 |
| `bg` | 后台任务管理（`list` / `status` / `logs` / `result` 长轮询 / `stop`） | 内置 |
| `pty_term` | 持久化交互式 PTY 终端会话（`open` / `send` / `read` / `signal` / `list` / `close`） | 内置 |
| `gui` | macOS 原生界面控制与离线 Vision 坐标 OCR（`apps` / `ocr_window` / `ocr_screen` / `applescript` / `open` / `capture_screen` / `clipboard_get/set` / `notify`） | `fast-vision-ocr`（本仓编译） |
| `sys_info` | 监听端口、进程、硬件信息、JSONL 遥测统计、Dashboard 与 HUD 状态 | 内置 |
| `ego` | 后台 Space 隔离的 Chromium 自动化（`open_read` / `nodejs` / `click` / `type` / `eval` / `screenshot` / `handoff`） | 可选：[ego-browser](https://github.com/search?q=ego-browser) |
| `cua` | macOS 原生辅助功能树（AX Tree）与后台窗口自动化 | 可选：`cua-driver` |

## 环境要求

- **操作系统**：macOS（Apple Silicon 或 Intel）
- **Python**：`>=3.11, <3.14`，推荐使用 [`uv`](https://docs.astral.sh/uv/) 管理依赖
- **Xcode Command Line Tools**（可选但推荐）：提供 `swiftc`，用于编译 `fast-vision-ocr` 与 `fast-thought-hud`
- **Node.js**（可选）：用于运行 `ego(action="nodejs")` 脚本及前端内联脚本回归测试

## 快速开始

### 1. 安装依赖与编译原生组件

```bash
git clone https://github.com/siloar/fast-host-mcp.git
cd fast-host-mcp

# 仅安装 Python 依赖并编译 fast-vision-ocr / fast-thought-hud 到 ~/.local/bin
./install.sh

# 注册纯本地 LaunchAgents 开机自启（8788 Local MCP + 8789 本地控制台/HUD + 悬浮伴侣，不开启云端 MCP）
./install.sh --launchagents

# （可选）同时开启云端 MCP（OAuth 2.1 远程网关 /mcp 与 /oauth/*）
./install.sh --launchagents --with-cloud-mcp
```

其他安装选项：
- `./install.sh --no-swift`：仅安装 Python 环境，跳过 Swift 二进制编译
- `./install.sh --uninstall-launchagents`：停止并移除已安装的 LaunchAgents

### 2. 手动运行（开发/调试）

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

# （可选）需要手机/Web 远程访问时，再改用云端 MCP 模式启动 8789
uv run python cloud_gateway.py --enable-cloud-mcp
```

### 3. 验证服务

```bash
# 检查本地 MCP 工具列表（应返回 10 个工具）
curl -s http://127.0.0.1:8788/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# （如已启动 8789）检查服务状态与云端模式开关（mode: local_only / cloud_enabled）
curl http://127.0.0.1:8789/health
```

打开本地协同控制台：[`http://127.0.0.1:8789/dashboard`](http://127.0.0.1:8789/dashboard)（仅允许本机回环访问，自动拒绝一切经代理/隧道转发的外部请求）。

## 客户端接入

### Streamable HTTP 模式（推荐，常驻低延迟）

在支持 Streamable HTTP 的 MCP 客户端中指向 `http://127.0.0.1:8788/mcp`：

```json
{
  "mcpServers": {
    "fast-host-mcp": {
      "url": "http://127.0.0.1:8788/mcp"
    }
  }
}
```

### Stdio 模式

在支持 stdio MCP 的客户端（如 Claude Desktop / Cursor / Codex / Antigravity）中配置：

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

### Gemini.app 本地缓存同步与配套 Skill（可选）

如果同时在 macOS Gemini.app 中注册了本地连接器（`@host`）与远程连接器（`@Online`）：

```bash
# 仅检查本地 MCP Schema 缓存是否过期（只读）
uv run python sync_gemini_local_mcp.py --status

# 自动备份后同步最新工具 Schema 与本地优先路由规则
uv run python sync_gemini_local_mcp.py --sync --quit-and-reopen
```

仓库内还附带配套 Agent Skill：[skills/proactive-tool-subagent-execution/SKILL.md](skills/proactive-tool-subagent-execution/SKILL.md)，可按需复制到客户端的 skills 目录。

## 可选：启用云端 MCP（手机 / Web 远程访问 + OAuth 2.1）

如果只需要在本机使用，**完全可以跳过本节**——默认 `./install.sh --launchagents` 或 `cloud_gateway.py --local-only` 不会注册 `/mcp` 与 `/oauth/*` 路由，也不会生成 `.oauth_state.json`。

当你希望在手机或网页端远程调用本机 Mac 时，再启用云端 MCP 网关：

1. 启动云端模式：
   - LaunchAgents 方式：`./install.sh --launchagents --with-cloud-mcp`
   - 手动方式：`uv run python cloud_gateway.py --enable-cloud-mcp`
2. 首次以云端模式启动时，会在项目根目录自动生成 `.oauth_state.json`（权限 `0600`），其中包含随机生成的 `owner_passphrase` 授权口令。**切勿泄露或提交该文件。**
3. 通过 Tailscale Funnel 或 Cloudflare Named Tunnel 将 HTTPS 流量转发到 `http://127.0.0.1:8789`（具体命令可运行 `./upgrade_permanent_tunnel.sh` 查看）。
4. 在远程客户端中填写 `https://<你的域名>/mcp`，按 OAuth 2.1（PKCE + 动态客户端注册）引导输入本机 `owner_passphrase` 完成授权。
5. 网关内置设备路由保护（`gateway/routing.py`）：来自 macOS 桌面端的请求默认提示切换本地 `@host`，手机/网页端或传 `caller_device="macos_unmounted"` 时允许走远程通道。

## 安全机制

- **项目目录隔离**：绝大多数工具默认要求传 `project="<slug>"`，文件读写和 Shell 执行被限制在 `~/Workspaces/projects/<slug>`（除非显式授权 `allow_outside=True`）。
- **macOS Seatbelt 沙盒**：项目内 `sh` / `pty_term` 自动套用动态生成的 Seatbelt 规则阻止跨项目读写；远程 `allow_outside=True` 调用受 [workspace_sandbox.sb](workspace_sandbox.sb) 约束（可按需取消注释增强限制）。
- **高危命令 Action Guard**：检测到 `rm -rf`、`git reset --hard`、`git push -f`、`sudo`、`diskutil erase`、`find -delete` 等高危指令时，弹出原生 macOS 警告窗，14 秒未点击批准自动拒绝（fail-closed）。
- **并发编辑保护与回滚**：`fs` 写入/补丁支持 `expected_sha256` 校验，修改前自动创建 Checkpoint，可随时通过工具或 `/dashboard` 查看 Diff 并 `rewind`。
- **回环独占控制台**：`/dashboard` 与 `/dashboard/hud-app` 强制校验来源 IP 与 Host，并拒绝携带 `X-Forwarded-For` / `CF-Connecting-IP` / `Tailscale-User-*` 等代理头的请求。

## 项目结构

```text
fast-host-mcp/
├── server.py                   # MCP 服务入口（stdio / Streamable HTTP :8788）
├── cloud_gateway.py            # OAuth 网关与本地控制台入口 (:8789)
├── core/                       # 权限沙盒、工作区隔离、Checkpoint、后台任务、遥测审计
├── tools/                      # 10 个聚合 MCP 工具实现
├── gateway/                    # OAuth 2.1、反代、设备路由分流、Dashboard UI
├── hud_web/                    # 离线 PixiJS WebGL Live2D 悬浮伴侣前端资源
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

## 环境变量

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `FAST_HOST_ENABLE_CLOUD_MCP` | `1`（命令行 `--local-only` / `--enable-cloud-mcp` 优先） | 控制 `cloud_gateway.py` 是否挂载云端 OAuth 与 `/mcp` 远程路由（设为 `0` 时仅提供本地 Dashboard 与 HUD） |
| `FAST_HOST_RUNTIME_DIR` | `/tmp` | 审计日志（`fast-host-mcp-audit.jsonl`）与后台任务日志存放目录 |
| `FAST_HOST_PRIVACY_EXTRA_RE` | 空 | 运行 `ops_verify_and_pack.py` 打包时额外追加的自定义隐私扫描正则 |

## 开发与测试

```bash
# 运行全部回归测试
uv run python -m unittest discover -s tests -v

# 验证语法与 HUD 静态资源完整性（服务运行中时还会探测 8788/8789 端口）
uv run python -c "import ops_verify_and_pack as o; print(o.verify_syntax_and_hud_assets())"
```

## License

[MIT](LICENSE)
