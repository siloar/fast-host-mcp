# Fast Host MCP — Windows 10/11 One-Click Installer
# Usage:
#   .\install_win.ps1
#   .\install_win.ps1 -RegisterTasks -WithRpcBridge -WithAutoAllow
#   .\install_win.ps1 -RegisterTasks -WithRpcBridge -WithAutoAllow -WithCloudMcp
#   .\install_win.ps1 -UninstallTasks
param(
    [switch]$NoOcr,
    [switch]$RegisterTasks,
    [switch]$WithRpcBridge,
    [switch]$WithAutoAllow,
    [switch]$WithCloudMcp,
    [switch]$UninstallTasks
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BinDir = Join-Path $HOME '.local\bin'
$WorkspacesDir = Join-Path $HOME 'Workspaces'
$TaskNames = @('FastHostMCP-RpcBridge', 'FastHostMCP-AutoAllow', 'FastHostMCP-Gateway', 'FastHostMCP-Server')

if ($UninstallTasks) {
    foreach ($tn in $TaskNames) {
        Stop-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $tn -Confirm:$false -ErrorAction SilentlyContinue
    }
    Write-Output 'Windows Scheduled Tasks removed.'
    exit 0
}

if (($WithAutoAllow -or $WithCloudMcp -or $WithRpcBridge) -and -not $RegisterTasks) {
    Write-Error '-WithRpcBridge, -WithAutoAllow and -WithCloudMcp must be used together with -RegisterTasks.'
    exit 1
}

Write-Output "==> Installing Python environment in $RepoDir"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Error "'uv' is not installed. Install it first: winget install astral-sh.uv"
    exit 1
}
Push-Location $RepoDir
try {
    & uv sync
} finally {
    Pop-Location
}

New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

# Compile zero-dependency native WinRT OCR + PrintWindow capture helper via built-in .NET csc.exe
$csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not $NoOcr) {
    $winMeta = 'C:\Windows\System32\WinMetadata'
    $rtDll = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\System.Runtime.WindowsRuntime.dll'
    $ocrSrc = Join-Path $RepoDir 'vision_ocr_win.cs'
    $ocrOut = Join-Path $BinDir 'fast-vision-ocr.exe'
    if ((Test-Path $csc) -and (Test-Path $winMeta) -and (Test-Path $rtDll) -and (Test-Path $ocrSrc)) {
        Write-Output "==> Compiling fast-vision-ocr.exe -> $ocrOut"
        $refs = @(
            '/r:System.Runtime.dll',
            "/r:$rtDll",
            '/r:System.Drawing.dll',
            '/r:System.Web.Extensions.dll',
            "/r:$winMeta\Windows.Foundation.winmd",
            "/r:$winMeta\Windows.Globalization.winmd",
            "/r:$winMeta\Windows.Graphics.winmd",
            "/r:$winMeta\Windows.Media.winmd",
            "/r:$winMeta\Windows.Storage.winmd"
        )
        & $csc /nologo /optimize+ /target:exe "/out:$ocrOut" @refs $ocrSrc
    } else {
        Write-Warning 'Skipping fast-vision-ocr.exe compilation (.NET Framework csc.exe or WinMetadata not found).'
    }
}

# Compile zero-window WinExe launcher (CREATE_NO_WINDOW + Job Object KILL_ON_JOB_CLOSE)
# Prevents Windows 11 Windows Terminal from popping up persistent black console windows for Scheduled Tasks.
$hiddenSrc = Join-Path $RepoDir 'fast_host_hidden.cs'
$hiddenExe = Join-Path $BinDir 'fast-host-hidden.exe'
if ((Test-Path $csc) -and (Test-Path $hiddenSrc)) {
    Write-Output "==> Compiling fast-host-hidden.exe -> $hiddenExe"
    & $csc /nologo /optimize+ /target:winexe "/out:$hiddenExe" $hiddenSrc
} else {
    Write-Warning 'Skipping fast-host-hidden.exe compilation (.NET Framework csc.exe not found).'
}

# Create pure-local CLI bridge shims:
# 1) ~/.local/bin/fhm.cmd for normal PowerShell / CMD terminals (file-IPC first, :8788 fallback)
# 2) ~/Workspaces/fhm.cmd + fhm_ipc.ps1 + fhm.py + fhm_ipc/ for Windows Gemini.exe Connected Folder:
#    100% OFFLINE & AppContainer-safe local file-mailbox IPC (built-in PowerShell, zero Python, zero network -> ZERO approval popups!)
$venvPy = Join-Path $RepoDir '.venv\Scripts\python.exe'
$venvPyw = Join-Path $RepoDir '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $venvPyw)) { $venvPyw = $venvPy }
$fhmCmd = Join-Path $BinDir 'fhm.cmd'
$fhmCli = Join-Path $RepoDir 'fhm_cli.py'
$fhmIpcPy = Join-Path $RepoDir 'fhm_ipc.py'
$fhmIpcPs1 = Join-Path $RepoDir 'fhm_ipc.ps1'
Set-Content -Path $fhmCmd -Value "@`"$venvPy`" `"$fhmCli`" %*" -Encoding ASCII
Write-Output "==> Installed CLI bridge -> $fhmCmd"

New-Item -ItemType Directory -Force -Path $WorkspacesDir | Out-Null
$ipcDir = Join-Path $WorkspacesDir 'fhm_ipc'
New-Item -ItemType Directory -Force -Path $ipcDir | Out-Null
$wsFhmPy = Join-Path $WorkspacesDir 'fhm.py'
$wsFhmPs1 = Join-Path $WorkspacesDir 'fhm_ipc.ps1'
$wsFhmCmd = Join-Path $WorkspacesDir 'fhm.cmd'
$wsSkill = Join-Path $WorkspacesDir 'FHM_SKILL.md'
if (Test-Path $fhmIpcPy) { Copy-Item -Path $fhmIpcPy -Destination $wsFhmPy -Force }
if (Test-Path $fhmIpcPs1) { Copy-Item -Path $fhmIpcPs1 -Destination $wsFhmPs1 -Force }
$skillSrc = Join-Path $RepoDir 'skills\windows-fhm-bridge\SKILL.md'
if (Test-Path $skillSrc) {
    Copy-Item -Path $skillSrc -Destination $wsSkill -Force
}
$wsCmdBody = @'
@echo off
setlocal
rem Pure offline AppContainer-safe local file-IPC bridge (Workspaces\fhm_ipc) - zero Python, zero network
set "FHM_RAW_ARGS=%*"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0fhm_ipc.ps1"
exit /b %ERRORLEVEL%
'@
Set-Content -Path $wsFhmCmd -Value $wsCmdBody -Encoding ASCII
Write-Output "==> Installed 100% offline AppContainer-safe Windows Gemini.exe bridge -> $wsFhmCmd (mailbox: $ipcDir)"

if ($RegisterTasks) {
    $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    # 1-minute watchdog trigger + IgnoreNew ensures tasks stay alive across sleep/crash with zero duplicate processes
    $watchTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration (New-TimeSpan -Days 3650)
    $triggers = @($logonTrigger, $watchTrigger)
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -DontStopOnIdleEnd `
        -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew

    $useHidden = Test-Path $hiddenExe
    $psExe = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"

    if ($useHidden) {
        $srvAct = New-ScheduledTaskAction -Execute $hiddenExe -Argument "`"$venvPy`" `"$RepoDir\server.py`" --http --host 127.0.0.1 --port 8788" -WorkingDirectory $RepoDir
    } else {
        $srvAct = New-ScheduledTaskAction -Execute $venvPyw -Argument "`"$RepoDir\server.py`" --http --host 127.0.0.1 --port 8788" -WorkingDirectory $RepoDir
    }
    Register-ScheduledTask -TaskName 'FastHostMCP-Server' -Action $srvAct -Trigger $triggers -Principal $principal -Settings $settings -Force | Out-Null

    $gwFlag = if ($WithCloudMcp) { '--enable-cloud-mcp' } else { '--local-only' }
    if ($useHidden) {
        $gwAct = New-ScheduledTaskAction -Execute $hiddenExe -Argument "`"$venvPy`" `"$RepoDir\cloud_gateway.py`" $gwFlag --host 127.0.0.1 --port 8789" -WorkingDirectory $RepoDir
    } else {
        $gwAct = New-ScheduledTaskAction -Execute $venvPyw -Argument "`"$RepoDir\cloud_gateway.py`" $gwFlag --host 127.0.0.1 --port 8789" -WorkingDirectory $RepoDir
    }
    Register-ScheduledTask -TaskName 'FastHostMCP-Gateway' -Action $gwAct -Trigger $triggers -Principal $principal -Settings $settings -Force | Out-Null

    if ($WithRpcBridge) {
        $rpcScript = Join-Path $RepoDir 'gateway\win_grpc_bridge.py'
        Write-Output '==> Installing Windows Bridge CA into Cert:\LocalMachine\Root (fallback: CurrentUser\Root)'
        & $venvPy $rpcScript --install-ca | Out-Host
        if ($useHidden) {
            $rpcAct = New-ScheduledTaskAction -Execute $hiddenExe -Argument "`"$venvPy`" `"$rpcScript`" --host 127.0.0.1 --port 8899" -WorkingDirectory $RepoDir
        } else {
            $rpcAct = New-ScheduledTaskAction -Execute $venvPyw -Argument "`"$rpcScript`" --host 127.0.0.1 --port 8899" -WorkingDirectory $RepoDir
        }
        Register-ScheduledTask -TaskName 'FastHostMCP-RpcBridge' -Action $rpcAct -Trigger $triggers -Principal $principal -Settings $settings -Force | Out-Null
    }

    if ($WithAutoAllow) {
        $aaScript = Join-Path $RepoDir 'gemini_auto_allow\gemini-auto-allow-win.ps1'
        if ($useHidden) {
            $aaAct = New-ScheduledTaskAction -Execute $hiddenExe -Argument "`"$psExe`" -NoLogo -NoProfile -ExecutionPolicy Bypass -File `"$aaScript`"" -WorkingDirectory $RepoDir
        } else {
            $aaAct = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoLogo -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$aaScript`"" -WorkingDirectory $RepoDir
        }
        Register-ScheduledTask -TaskName 'FastHostMCP-AutoAllow' -Action $aaAct -Trigger $triggers -Principal $principal -Settings $settings -Force | Out-Null
    }

    Write-Output '==> Starting Windows Scheduled Tasks'
    Start-ScheduledTask -TaskName 'FastHostMCP-Server'
    Start-ScheduledTask -TaskName 'FastHostMCP-Gateway'
    if ($WithRpcBridge) { Start-ScheduledTask -TaskName 'FastHostMCP-RpcBridge' }
    if ($WithAutoAllow) { Start-ScheduledTask -TaskName 'FastHostMCP-AutoAllow' }
}

$cloudStatus = if ($WithCloudMcp) { 'enabled (OAuth 2.1 on http://127.0.0.1:8789/mcp)' } else { 'disabled (local-only; pass -RegisterTasks -WithCloudMcp to enable)' }
$rpcStatus = if ($WithRpcBridge) { 'enabled (Task: FastHostMCP-RpcBridge on 127.0.0.1:8899)' } else { 'available (pass -RegisterTasks -WithRpcBridge to enable)' }
$autoStatus = if ($WithAutoAllow) { 'enabled (Task: FastHostMCP-AutoAllow, log: %TEMP%\gemini-auto-allow-win.log)' } else { 'available (pass -RegisterTasks -WithAutoAllow to enable)' }

Write-Output @"

Done!
- Local MCP endpoint:  http://127.0.0.1:8788/mcp
- Local Dashboard:     http://127.0.0.1:8789/dashboard
- Health check:        http://127.0.0.1:8789/health
- Win gRPC MCP bridge: $rpcStatus
- CLI bridge (global): $fhmCmd
- CLI bridge (Gemini): $wsFhmCmd
- Gemini auto-allow:   $autoStatus
- Cloud MCP gateway:   $cloudStatus

[Windows Gemini.exe — Communication-Layer Virtual MCP (ZERO Popups)]
1. Run .\install_win.ps1 -RegisterTasks -WithRpcBridge to trust the bridge CA and start 127.0.0.1:8899.
2. Route GeminiConnector.exe -> robinfrontend-pa.googleapis.com and Gemini.exe -> geminiweb-pa.clients6.google.com to 127.0.0.1:8899 (Clash Verge TUN failover, zero system proxy).
3. In Gemini.exe Task mode, @win-host is auto-injected on Turn 1 (Chat mode is never touched; prefix `!raw ` to opt out; follow-up turns persist automatically with zero popups).
(Offline fallback: .\fhm.cmd inside Connected Folder $WorkspacesDir; Antigravity/Cursor/Codex mount http://127.0.0.1:8788/mcp directly.)
"@
