<div align="center">

# 🍎 Fast Host MCP — macOS 完整部署与使用指南

<table>
  <tr>
    <td align="center"><a href="../README.md">🏠 <b>总览 Overview</b></a></td>
    <td align="center">🍎 <b>当前：macOS 完整指南</b></td>
    <td align="center"><a href="./WINDOWS.md">🪟 <b>切换到 Windows 10/11 指南 →</b></a></td>
  </tr>
</table>

<sub>适用于 macOS 14 Sonoma · macOS 15 Sequoia · macOS 26 Tahoe（Apple Silicon &amp; Intel）</sub>

</div>

---

## 目录

1. [环境准备与一键安装](#1-环境准备与一键安装)
2. [权限配置（兼容 macOS 15 辅助功能 & macOS 26.4「系统与 App 保护覆盖」）](#2-权限配置兼容-macos-15-辅助功能--macos-264系统与-app-保护覆盖)
3. [客户端接入：macOS `Gemini.app` 与主流 MCP 客户端](#3-客户端接入macos-geminiapp-与主流-mcp-客户端)
4. [原生项目侧边栏 `GeminiProjectBar v2.1`](#4-原生项目侧边栏-geminiprojectbar-v21)
5. [通信层 gRPC 桥接 `gemini_rpc_bridge.py`（`:8899`）](#5-通信层-grpc-桥接-gemini_rpc_bridgepy8899)
6. [自动审批伴侣 `GeminiAutoAllow.app v5.1` 与双向礼让锁](#6-自动审批伴侣-geminiautoallowapp-v51-与双向礼让锁)
7. [双平面协同：主对话 `@host` + 云端子智能体 `@Online`](#7-双平面协同主对话-host--云端子智能体-online)
8. [常驻服务管理、自检与常见问题](#8-常驻服务管理自检与常见问题)

---

## 1. 环境准备与一键安装

### 基础依赖

- **Python `>=3.11, <3.15`** + **[`uv`](https://docs.astral.sh/uv/)**（`brew install uv`）
- **Xcode Command Line Tools**（提供 `swiftc` 编译原生侧边栏、自动审批与 Vision OCR：`xcode-select --install`）
- **可选增强组件**：
  - `ego-browser`（Citro Labs / ego lite，`ego` 后台独立 Space 隔离 Chromium，零焦点抢占）
  - `CuaDriver.app`（`cua` 后台窗口 AX 树与键鼠事件投递）
  - `mitmproxy`（运行 `:8899` `gemini_rpc_bridge.py` 时使用：`uv tool install mitmproxy`）

### 一键编译并注册开机自启

```bash
git clone https://github.com/siloar/fast-host-mcp.git
cd fast-host-mcp

# 1) 安装 Python 依赖并自动编译：
#    - ~/.local/bin/fast-vision-ocr（离线 Vision.framework 窗口 OCR）
#    - gemini_auto_allow/GeminiAutoAllow.app + ~/.local/bin/gemini-auto-allow（v5.1 自动审批守护）
#    - gemini_project_bar/GeminiProjectBar.app（v2.1 原生项目侧边栏，含 96 项自测）
./install.sh

# 2) 一键注册并启动本地 LaunchAgents（:8788 本地 MCP + :8789 本地控制台/侧边栏网关 + 项目侧边栏 + 自动审批）
./install.sh --launchagents --with-project-bar --with-auto-allow
```

> **按需参数**：
> - 仅启动核心服务与本地控制台：`./install.sh --launchagents`
> - 同时开启手机 / Web / 云端子智能体远程 OAuth 2.1 网关：`./install.sh --launchagents --with-project-bar --with-auto-allow --with-cloud-mcp`
> - 一键卸载 LaunchAgents：`./install.sh --uninstall-launchagents`
> - **自动开发者证书签名**：`install.sh` 与 `gemini_project_bar/build.sh` 会自动检测钥匙串中的 `Apple Development` 证书进行签名（无证书时回退 ad-hoc 签名），签名锚定 Bundle Identifier 后**后续重编译更新代码不会再掉系统权限**。

---

## 2. 权限配置（兼容 macOS 15 辅助功能 & macOS 26.4「系统与 App 保护覆盖」）

- **`GeminiProjectBar.app`**：内置 **零权限自适应模式（Zero-TCC）**，未授权时也能通过 `:8789` Overlay 布局接口自动跟随 `Gemini.app` 窗口；授予权限后自动升级为进程内原生 **`AXObserver` 极速事件直连（`axTrusted=true`）** 与本地毫秒级会话切换。
- **`GeminiAutoAllow.app`**：需要辅助功能权限以扫描并自动放行 `Gemini.app` 权限确认卡片。

### 授权步骤（3 秒完成）

1. 在访达中定位编译生成的两个 `.app`：
   ```bash
   open -R gemini_project_bar/GeminiProjectBar.app
   open -R gemini_auto_allow/GeminiAutoAllow.app
   ```
2. 打开 **系统设置 -> 隐私与安全性 -> 辅助功能**（**macOS 26.4+ 特别提示**：Apple 在 macOS 26.4 中已将该页面改名为 **「隐私与安全性 -> 系统与 App 保护覆盖」**；左侧一级菜单的「无障碍」仅包含视觉/听觉设置，不含应用权限列表，且系统会拦截未公证本地编译程序的自动弹窗）。
3. 将访达中的 **`GeminiProjectBar.app`** 与 **`GeminiAutoAllow.app`** 直接拖入列表中并打开开关，后台常驻进程会在数秒内自动感知权限并切换至满血模式。

---

## 3. 客户端接入：macOS `Gemini.app` 与主流 MCP 客户端

### Streamable HTTP 直连（推荐 · 常驻 0-Hop 零弹窗）

在 `Gemini.app`、Antigravity、Cursor、Claude Desktop 或 Codex 的 MCP 配置中添加：

```json
{
  "mcpServers": {
    "fast-host-mcp": {
      "url": "http://127.0.0.1:8788/mcp"
    }
  }
}
```

### Stdio 按需拉起模式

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

### `Gemini.app` 本地 Schema 缓存同步与配套 Skill

当你同时在 `Gemini.app` 中注册了本地连接器（`@host`）与可选远程连接器（`@Online`）时：

```bash
# 只读检查 Gemini.app 本地 CoreData 工具 Schema 缓存是否最新
uv run python sync_gemini_local_mcp.py --status

# 自动备份并同步最新 11 工具 Schema，随后重启 Gemini.app
uv run python sync_gemini_local_mcp.py --sync --quit-and-reopen
```

推荐同时配置配套 Agent Skill [`../skills/proactive-tool-subagent-execution/SKILL.md`](../skills/proactive-tool-subagent-execution/SKILL.md)，确保主对话严格走本地 `@host` 零弹窗通道、云端子智能体按需走 `@Online`。

---

## 4. 原生项目侧边栏 `GeminiProjectBar v2.1`

<div align="center">
  <img src="../assets/sidebar-v2-preview.png" alt="GeminiProjectBar v2.1 浅色与深色模式原生视觉预览" width="92%" />
  <br />
  <sub><code>GeminiProjectBar v2.1</code> 浅色（<code>#F6F7F9</code>）与深色（<code>#16181D</code>）原生毛玻璃侧边栏实机渲染效果</sub>
</div>

### v2.1 核心升级亮点

- **清透原生材质与 4 档大字号排版**：采用原生 `NSVisualEffectView(.sidebar)` 毛玻璃叠加冷中性清透层（浅色 `#F6F7F9` / 深色 `#16181D`）与 `0.5pt` 极细分割线；升级 4 档清晰字阶（项目组标题 `13.5pt .semibold` / 行高 `33pt`，对话与 Todo 项 `13pt` / 行高 `31pt`，分区与工具栏 `12–12.5pt`，时间戳与快捷键帽 `10.5–11.5pt`），单层克制选中高亮与去油腻低饱和语义色（钢蓝灰置顶图钉、薄荷绿流式运行呼吸点、柔琥珀 Todo 点与纯矢量高清底部图标）。
- **全链路 `0ms` 乐观更新与防回弹**：置顶、归档、重命名、移动对话、移出项目、增删改 Todo 本地 `0ms` 即刻生效，通过 `mutationEpoch` 拦截旧轮询快照造成的列表闪烁回弹，仅在后端报错时自动回滚并弹出底部悬浮 `.overlay` Toast。
- **极速交互、中文输入法保护与动态全局热键**：
  - 单击对话 `0ms` 立即切换，`+ 新建对话` 并行预热工作区绑定、`<= 220ms` 直接唤起新对话窗口；
  - `FocusAwareTextField` 原生检测 `hasMarkedText()`，彻底保护中文拼音选词候选框与 `ESC` 取消体验；
  - 基于 Carbon `RegisterEventHotKey` 在 `Gemini.app` 或侧边栏处于前台时动态启用 **`⌘K`**（直达搜索）与 **`⌥⌘P`**（收起/展开侧边栏），切到其他应用自动释放，零全局热键污染。
- **零主线程阻塞跟随与多屏精准对齐**：跨进程 AX 查询全部下沉至专用 `axLayoutQueue`，多显示器统一锚定 `CGDisplayBounds(CGMainDisplayID()).height`，面板宽度直接对齐原生 `splitterX` 消除拖拽宽度时的橡皮筋抖动，并通过 `(windowID, title)` + `15s` TTL 复合缓存杜绝同名对话串台高亮。

### 常用编译与调试命令

```bash
# 编译、运行 96 项内置自测并自动热重启常驻进程
./gemini_project_bar/build.sh --test --restart

# 离屏渲染浅色/深色高清验收预览图（输出 preview_light.png / preview_dark.png）
./gemini_project_bar/GeminiProjectBar --render-preview /tmp/gpbar_preview

# 单独安装 / 卸载侧边栏 LaunchAgent
./gemini_project_bar/GeminiProjectBar.app/Contents/MacOS/GeminiProjectBar --install-agent
./gemini_project_bar/GeminiProjectBar.app/Contents/MacOS/GeminiProjectBar --uninstall-agent
```

---

## 5. 通信层 gRPC 桥接 `gemini_rpc_bridge.py`（`:8899`）

[`../gateway/gemini_rpc_bridge.py`](../gateway/gemini_rpc_bridge.py) 作为 `mitmdump` 插件运行于本地 `127.0.0.1:8899`，仅对 `Gemini.app` 的 gRPC / WebChannel 通信做本地增强（其余所有域名 100% 原始透传）：

- **首轮自动注入 `@host` 与项目上下文头**：新建 Task 对话时按 `conv_projects` 或侧边栏选中项自动注入 `@host [Project: <slug> | dir: <root_path>] `，支持消息前缀 `/p <slug> <消息>` 秒切项目、`/p clear <消息>` 解绑、`!raw <消息>` 单次跳过。
- **防串台隔离与干净标题生成**：自动识别并隔离 `@Online` 子智能体流与未挂载本地 MCP 的普通闲聊，防止后台子任务抢走 `__pending_new_chat__` 或误绑当前侧边栏选中项目；被动解析 `ListConversations` 与 `ax_backfill` 自动同步 `conv_catalog`，并剥离注入前缀生成干净的会话标题。
- **低延迟工具加载**：默认 `FAST_HOST_BRIDGE_UNDEFER_LOCAL_MCP=1` 自动移除本地工具 `defer_loading`，省去首轮 `expand_tools` 往返。

---

## 6. 自动审批伴侣 `GeminiAutoAllow.app v5.1` 与双向礼让锁

- **精准识别活跃权限卡片**：按 **`在此对话中允许 > 允许 > 允许一次`** 优先级自动放行，严格过滤历史卡片与「删除/移除」非授权按钮（内置 15 项自测）。
- **多会话后台快切 + 双向协同礼让锁**：
  - 自动发现侧边栏「需要注意 / Needs attention」的后台会话，毫秒级快切点击允许后切回原会话，打字期间自动保护未发送草稿；
  - 与 `GeminiProjectBar v2.1` 通过 `/tmp/gemini-project-bar-interaction.ts`（操作侧边栏 3 秒内自动礼让）与 `/tmp/gemini-auto-allow-switching.json`（后台快切期间冻结侧边栏绑定跳转）双向互斥，彻底消除抢焦与项目误跳。

```bash
# 运行 15 项内置自测
./gemini_auto_allow/GeminiAutoAllow.app/Contents/MacOS/GeminiAutoAllow --test

# 单次试运行扫描（不实际点击）
./gemini_auto_allow/GeminiAutoAllow.app/Contents/MacOS/GeminiAutoAllow --dry-run --once
```

---

## 7. 双平面协同：主对话 `@host` + 云端子智能体 `@Online`

1. 按需开启云端网关：`./install.sh --launchagents --with-cloud-mcp`，使用 Tailscale Funnel 或 Cloudflare Named Tunnel 将 HTTPS 流量转发至 `http://127.0.0.1:8789`（授权口令位于项目根目录 `0600` 权限的 `.oauth_state.json` -> `owner_passphrase`）。
2. **主对话**全程锁定使用本地 `@host`（`custom_local_mcp__*`），保持 0-Hop 低延迟与 0 审批弹窗。
3. **派发云端子智能体（`invoke_subagent`）** 时，在 `description` 开头写入 `@Online [Project: <slug> | dir: <root_path>] `，仅由云端子智能体按需挂载 `@Online`，服务端自动以 15 秒冷启动 TTL 注入最新项目目录边界与 Todo 上下文。

---

## 8. 常驻服务管理、自检与常见问题

```bash
# 1) 运行全套 174 项 Python 单测 + 96 项侧边栏自测 + 15 项自动审批自测（共 285 项本机自检）
uv run python -m unittest discover -s tests -q
./gemini_project_bar/GeminiProjectBar --self-test
./gemini_auto_allow/GeminiAutoAllow.app/Contents/MacOS/GeminiAutoAllow --test

# 2) 检查语法、双通道服务探针与驻留进程代码漂移（确认 DRIFT: []）
uv run python -c "import ops_verify_and_pack as o; print(o.verify_syntax_and_assets()); print('DRIFT:', o.check_daemon_code_drift())"

# 3) 查看本机可视化双栏控制台与健康检查
curl http://127.0.0.1:8789/health
```

在浏览器打开 `http://127.0.0.1:8789/dashboard` 即可实时查看工具调用流、Checkpoint 红绿 Diff、一键 `Rewind` 回滚或终止后台任务。

<div align="center">
  <br />
  <a href="../README.md">← 返回总览 README</a> &nbsp;·&nbsp; <a href="./WINDOWS.md">切换到 🪟 Windows 10/11 完整部署指南 →</a>
</div>
