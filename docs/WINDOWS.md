<div align="center">

# 🪟 Fast Host MCP — Windows 10/11 完整部署与使用指南

<table>
  <tr>
    <td align="center"><a href="../README.md">🏠 <b>总览 Overview</b></a></td>
    <td align="center"><a href="./MACOS.md">← 🍎 <b>切换到 macOS 指南</b></a></td>
    <td align="center">🪟 <b>当前：Windows 10/11 完整指南</b></td>
  </tr>
</table>

<sub>适用于 Windows 10 / Windows 11（原生支持 WSL2 + PowerShell 双引擎、NVIDIA GPU 算力工作站与原版 <code>Gemini.exe</code> 零弹窗虚拟挂载）</sub>

</div>

---

## 目录

1. [Windows 11 专题演示与核心特性](#1-windows-11-专题演示与核心特性)
2. [环境准备与一键零黑框安装](#2-环境准备与一键零黑框安装)
3. [原版 `Gemini.exe` 零弹窗接入（`:8899` 通信层虚拟 MCP 桥接）](#3-原版-geminiexe-零弹窗接入8899-通信层虚拟-mcp-桥接)
4. [Antigravity / Cursor / Claude Desktop / Codex 直连接入](#4-antigravity--cursor--claude-desktop--codex-直连接入)
5. [Windows 原生后台执行、被遮挡窗口 OCR 与 GPU 遥测](#5-windows-原生后台执行被遮挡窗口-ocr-与-gpu-遥测)
6. [Windows 原生自动审批伴侣 `gemini-auto-allow-win.ps1`](#6-windows-原生自动审批伴侣-gemini-auto-allow-winps1)
7. [Mac + Windows GPU 工作站多机共存方案](#7-mac--windows-gpu-工作站多机共存方案)
8. [计划任务运维、环境变量与排障清单](#8-计划任务运维环境变量与排障清单)

---

## 1. Windows 11 专题演示与核心特性

<div align="center">

<a href="https://github.com/siloar/fast-host-mcp/releases/download/v2.0.0/fast-host-mcp-win-demo.mp4" title="点击观看 / 下载 Windows 11 后台浏览器与电脑操控专题演示（1080p 有声 MP4）">
  <img src="../assets/win-demo-preview.gif" alt="Windows 11 后台浏览器与桌面操控演示" width="90%" />
</a>

</div>

- **零黑框后台常驻**：自带 [`../fast_host_hidden.cs`](../fast_host_hidden.cs) 编译为 `/target:winexe` 零窗口启动器 `fast-host-hidden.exe`（`CREATE_NO_WINDOW` + Win32 Job Object `KILL_ON_JOB_CLOSE`），彻底消灭 Windows 11 计划任务弹出 Windows Terminal 黑框的问题；仅运行 Server + Gateway 约 `36 MB` 内存、`0%` 空闲 CPU。
- **原版 `Gemini.exe` 零改客户端本地挂载**：即使官方 Windows `Gemini.exe` 未开放本地 MCP 配置入口，内置 [`../gateway/win_grpc_bridge.py`](../gateway/win_grpc_bridge.py)（`:8899`）也能在通信层透明虚拟挂载 `@win-host`（`custom_local_mcp__win-host:*`），实现与 macOS 同等的 **0 审批弹窗** 体验。
- **WSL2 + PowerShell 双引擎秒切**：`sh` 与 `pty_term` 默认运行于 WSL2 Bash（`wsl.exe --cd ... bash -lc`），命令开头加 `pwsh:` 或 `powershell:` 前缀即可单次秒切原生 UTF-8 PowerShell。
- **被遮挡窗口后台抓屏与离线 WinRT OCR**：[`../vision_ocr_win.cs`](../vision_ocr_win.cs) 调用系统内置 `.NET csc.exe` 编译为 `fast-vision-ocr.exe`，结合 `PrintWindow(PW_RENDERFULLCONTENT)` 与 `Windows.Media.Ocr`，窗口被完全挡在后台也能截图识字并返回精准坐标。

---

## 2. 环境准备与一键零黑框安装

### 基础依赖

- **Windows 10 / Windows 11（64 位）**（直接使用系统自带 `.NET Framework v4.0.30319\csc.exe` 与 Windows PowerShell 5.1，无需安装 Visual Studio）
- **Python `>=3.11, <3.15`** + **[`uv`](https://docs.astral.sh/uv/)**（`winget install astral-sh.uv`）
- **推荐可选组件**：
  - **WSL2**（默认 Shell 环境；如仅需 PowerShell 可设环境变量 `FAST_HOST_WIN_SHELL=powershell`）
  - **ego-browser（Windows 版）**：自动探测 `Citro Labs\ego lite\ego-browser.exe`，提供独立后台浏览器操控
  - **`cua-driver.exe`**：通过 Named Pipe `\\.\pipe\cua-driver` 提供后台窗口无抢焦点击与输入

### 一键安装并注册开机自启计划任务

打开 PowerShell 执行：

```powershell
git clone https://github.com/siloar/fast-host-mcp.git
cd fast-host-mcp

# 1) 安装 Python 依赖（含 Pillow / h2 / cryptography），自动编译 fast-vision-ocr.exe 与零黑框启动器 fast-host-hidden.exe
.\install_win.ps1

# 2) 注册并启动零黑框开机自启计划任务：
#    - FastHostMCP-Server    (127.0.0.1:8788 本地 MCP)
#    - FastHostMCP-Gateway   (127.0.0.1:8789 本地双栏控制台)
#    - FastHostMCP-RpcBridge (127.0.0.1:8899 通信层虚拟 MCP 桥接，自动生成并信任本地 CA)
.\install_win.ps1 -RegisterTasks
```

> **按需附加参数**：
> - 同时启用 Windows UIAutomation 自动审批守护：`.\install_win.ps1 -RegisterTasks -WithAutoAllow`
> - 同时开启 OAuth 2.1 云端远程网关（供跨机 / 手机 / 云端子智能体 `@WinOnline` 调用）：`.\install_win.ps1 -RegisterTasks -WithCloudMcp`
> - 不使用 `Gemini.exe`（仅用 Antigravity / Cursor / Claude / Codex 直连 `:8788`）：`.\install_win.ps1 -RegisterTasks -NoRpcBridge`
> - 一键停止并卸载全部计划任务：`.\install_win.ps1 -UninstallTasks`
> - 不注册计划任务、手动无窗口一键拉起：`pythonw start_fast_host_win.pyw`（加 `--no-rpc-bridge` 可跳过 8899）

---

## 3. 原版 `Gemini.exe` 零弹窗接入（`:8899` 通信层虚拟 MCP 桥接）

### 步骤 1：确认桥接服务与本地 CA 已就绪

```powershell
.\install_win.ps1 -RegisterTasks
.\.venv\Scripts\python.exe gateway\win_grpc_bridge.py --status
```

- 确认输出中 `listening: true` 且 `cached_tool_count > 0`。
- 本地 CA 证书自动生成于 `%LOCALAPPDATA%\fast-host-mcp\win-grpc-bridge\certs\ca.pem`，并自动导入 `Cert:\LocalMachine\Root`（无管理员权限时回退 `CurrentUser\Root`）。
- 桥接**严格只对两个域名做 TLS MITM**：`robinfrontend-pa.googleapis.com:443`（`RegisterDevice` 注入本地工具 Schema 与能力位 `451/506/558`、`ExecuteRemoteTools` 拦截并转发到本地 `:8788/mcp`）与 `geminiweb-pa.clients6.google.com:443`（WebChannel Task 模式首轮自动注入 `@win-host `），其余流量 100% 原始 TCP 透传。

### 步骤 2：在 Clash Verge（Mihomo TUN）中添加定向故障回落分流（零系统代理）

在 Clash Verge 全局扩展脚本（`Script.js`）中加入以下规则（桥接故障或关闭时 `GEMINI_BRIDGE_FAILOVER` 会在 10 秒内自动切回原代理节点，不影响 `Gemini.exe` 正常联网）：

```javascript
// FAST_HOST_WIN_BRIDGE_8899_V1_BEGIN
const __fastHostWinBridgePrevMain = main;
main = function (config, profileName) {
  config = __fastHostWinBridgePrevMain(config, profileName);
  config.sniffer = Object.assign({ enable: true, 'force-dns-mapping': true, 'parse-pure-ip': true }, config.sniffer || {});
  config.sniffer.sniff = Object.assign({}, config.sniffer.sniff || {}, {
    TLS: { ports: [443, 8443], 'override-destination': true },
    HTTP: { ports: [80, 8080], 'override-destination': true },
    QUIC: { ports: [443, 8443], 'override-destination': true },
  });

  const groups = config['proxy-groups'] || [];
  const selectGroup = groups.find(g => g && g.type === 'select');
  const fallbackTarget = selectGroup ? selectGroup.name : 'PROXY';

  const bridgeProxy = { name: 'GEMINI_BRIDGE_8899', type: 'http', server: '127.0.0.1', port: 8899 };
  config.proxies = (config.proxies || []).filter(p => p && p.name !== bridgeProxy.name).concat([bridgeProxy]);

  const failoverGroup = {
    name: 'GEMINI_BRIDGE_FAILOVER',
    type: 'fallback',
    proxies: ['GEMINI_BRIDGE_8899', fallbackTarget],
    url: 'https://www.gstatic.com/generate_204',
    'expected-status': '204',
    interval: 10,
    timeout: 2000,
    lazy: false,
  };
  config['proxy-groups'] = groups.filter(g => g && g.name !== failoverGroup.name).concat([failoverGroup]);

  const winBridgeRules = [
    'AND,((PROCESS-NAME,Gemini.exe),(NETWORK,UDP),(DST-PORT,443),(DOMAIN,geminiweb-pa.clients6.google.com)),REJECT',
    'AND,((PROCESS-NAME,GeminiConnector.exe),(NOT,((IN-PORT,7897))),(DOMAIN-SUFFIX,robinfrontend-pa.googleapis.com)),GEMINI_BRIDGE_FAILOVER',
    'AND,((PROCESS-NAME,Gemini.exe),(NOT,((IN-PORT,7897))),(DOMAIN,geminiweb-pa.clients6.google.com)),GEMINI_BRIDGE_FAILOVER',
  ];
  config.rules = winBridgeRules.concat((config.rules || []).filter(r => !winBridgeRules.includes(r)));
  config['find-process-mode'] = 'always';
  return config;
};
// FAST_HOST_WIN_BRIDGE_8899_V1_END
```

### 步骤 3：打开 `Gemini.exe`（Task 模式）直接使用

- 新建 **Task** 对话时，桥接自动在首轮注入 `@win-host `，云端直接识别并调用 `custom_local_mcp__win-host:*`（后续轮次 `smart` 模式自动跳过，普通 Chat 模式永不注入，消息以 `!raw ` 开头可单次跳过）。
- 混合工具批次（原生 `client:*` 与 `@win-host` 并行）由桥接自动拆分：本地 MCP 走 `:8788`，原生工具透传给 `Gemini.exe`。

---

## 4. Antigravity / Cursor / Claude Desktop / Codex 直连接入

支持标准 MCP 的客户端无需 `:8899` 桥接，直接在配置中填入本地 Streamable HTTP 地址即可：

```json
{
  "mcpServers": {
    "fast-host-mcp": {
      "url": "http://127.0.0.1:8788/mcp"
    }
  }
}
```

---

## 5. Windows 原生后台执行、被遮挡窗口 OCR 与 GPU 遥测

| 模块 | Windows 10/11 原生实现细节 |
| :--- | :--- |
| **`sh` / `pty_term`** | 默认调用 `wsl.exe --cd <project_dir> bash -lc`，自动过滤 WSL NAT 噪声；命令加 `pwsh:` / `powershell:` 前缀秒切 UTF-8 PowerShell；超 18s 长任务自动转入 `bg` 后台托管 |
| **`gui`（后台抓屏 & OCR）** | `fast-vision-ocr.exe` 基于 `PrintWindow(PW_RENDERFULLCONTENT)` + `Windows.Media.Ocr`，支持高分屏 DPI 坐标换算与中日韩同行聚类；`Pillow ImageGrab` 与 `Shell.Application` 读取剪贴板图片及 Explorer 选中项 |
| **`cua`（后台键鼠投递）** | 对接 `\\.\pipe\cua-driver` Named Pipe（未启动时自动触发 `autostart kick`），不移动物理鼠标指针 |
| **`ego`（后台浏览器）** | 自动定位 `Citro Labs\ego lite\ego-browser.exe`，独立后台浏览器零焦点抢占 |
| **`sys_info(action="hw")`** | WMI 采集 CPU / 内存 / 磁盘信息，并自动调用 `nvidia-smi` 返回 **NVIDIA GPU 型号、显存占用、核心温度与实时利用率** |
| **高危命令拦截（Action Guard）** | 仅在识别到 `Remove-Item -Recurse`、`rmdir /s`、`format`、`diskpart`、`rm -rf`、`git reset --hard` 等破坏性命令时弹出 Win32 `MessageBoxTimeoutW` 置顶确认窗（14 秒超时自动拒绝） |

---

## 6. Windows 原生自动审批伴侣 `gemini-auto-allow-win.ps1`

位于 [`../gemini_auto_allow/gemini-auto-allow-win.ps1`](../gemini_auto_allow/gemini-auto-allow-win.ps1)，零依赖调用 `.NET UIAutomation` + `InvokePattern`（**不移动鼠标、不切窗口焦点**），同时支持 Windows `Gemini.exe`（多窗口 + Electron 嵌套卡片分组 + 历史卡片防重复 + 后台会话快切 + Win32 打字空闲保护）以及 Edge / Chrome 中的 Gemini 标签页：

```powershell
# 运行内置 8 项自测
powershell -NoProfile -ExecutionPolicy Bypass -File gemini_auto_allow\gemini-auto-allow-win.ps1 -SelfTest

# 试运行扫描（不实际点击）
powershell -NoProfile -ExecutionPolicy Bypass -File gemini_auto_allow\gemini-auto-allow-win.ps1 -DryRun -Once

# 注册为 Windows 计划任务开机后台静默运行（日志写入 %TEMP%\gemini-auto-allow-win.log）
.\install_win.ps1 -RegisterTasks -WithAutoAllow
```

---

## 7. Mac + Windows GPU 工作站多机共存方案

通过环境变量 `FAST_HOST_LOCAL_NAME` 与 `FAST_HOST_CLOUD_NAME`，你可以在 Mac 主力机与 Windows NVIDIA GPU 算力工作站上同时部署本套件并接入同一个 Gemini 账号：

- **macOS 主力机**：默认 `@host` / `@Online`（负责日常本机开发、文件处理与自媒体运营）。
- **Windows 算力工作站**：默认 `@win-host` / `@WinOnline`（可自定义如 `win-gpu`，负责 CUDA 推理训练、视频渲染与 Windows 专属软件自动化）。
- 在 Windows 上运行 `.\install_win.ps1 -RegisterTasks -WithCloudMcp` 并配合 Tailscale Funnel 或 Cloudflare Tunnel 将 `http://127.0.0.1:8789` 映射为 HTTPS `/mcp` 端点（输入 `.oauth_state.json` 中的 `owner_passphrase` 完成 OAuth 2.1 授权），即可在任意设备上远程调度 Windows 算力机。

---

## 8. 计划任务运维、环境变量与排障清单

```powershell
# 查看计划任务状态（内置 1 分钟巡检看门狗 + IgnoreNew 防重复进程）
Get-ScheduledTask -TaskName "FastHostMCP-*" | Select-Object TaskName, State

# 检查 8789 网关健康状态与本机双栏控制台
curl http://127.0.0.1:8789/health
Start-Process "http://127.0.0.1:8789/dashboard"
```

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `FAST_HOST_WIN_SHELL` / `FAST_HOST_WSL_DISTRO` | `wsl` / 系统默认发行版 | 默认走 WSL2 Bash；设为 `powershell` 则默认 PowerShell |
| `FAST_HOST_WIN_BRIDGE_PORT` / `FAST_HOST_WIN_BRIDGE_MODE` | `8899` / `inject` | `win_grpc_bridge.py` 监听端口与虚拟 MCP 注入模式（`inject`/`observe`） |
| `FAST_HOST_WIN_BRIDGE_PROMPT_MODE` | `smart` | WebChannel 首轮 `@win-host ` 注入模式（`smart`/`always`/`off`） |
| `FAST_HOST_WIN_BRIDGE_UPSTREAM_PROXY` | 空（直连或回退 `:7897`） | 指定桥接访问上游的 HTTP 代理 |
| `FAST_HOST_RUNTIME_DIR` | `%TEMP%` | 审计日志 `fast-host-mcp-audit.jsonl` 与后台任务日志目录 |

<div align="center">
  <br />
  <a href="../README.md">← 返回总览 README</a> &nbsp;·&nbsp; <a href="./MACOS.md">← 切换到 🍎 macOS 完整部署指南</a>
</div>
