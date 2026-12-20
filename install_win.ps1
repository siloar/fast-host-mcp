# Fast Host MCP — Windows 10/11 One-Click Installer
# Usage:
#   .\install_win.ps1
#   .\install_win.ps1 -RegisterTasks -WithAutoAllow
#   .\install_win.ps1 -RegisterTasks -WithAutoAllow -WithCloudMcp
#   .\install_win.ps1 -UninstallTasks
param(
    [switch]$NoOcr,
    [switch]$RegisterTasks,
    [switch]$WithAutoAllow,
    [switch]$WithCloudMcp,
    [switch]$UninstallTasks
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BinDir = Join-Path $HOME '.local\bin'
$WorkspacesDir = Join-Path $HOME 'Workspaces'
$TaskNames = @('FastHostMCP-AutoAllow', 'FastHostMCP-Gateway', 'FastHostMCP-Server')

if ($UninstallTasks) {
    foreach ($tn in $TaskNames) {
        Stop-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $tn -Confirm:$false -ErrorAction SilentlyContinue
    }
    Write-Output 'Windows Scheduled Tasks removed.'
    exit 0
}

if (($WithAutoAllow -or $WithCloudMcp) -and -not $RegisterTasks) {
    Write-Error '-WithAutoAllow and -WithCloudMcp must be used together with -RegisterTasks.'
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
if (-not $NoOcr) {
    $csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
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

# Create pure-local CLI bridge shims:
# 1) ~/.local/bin/fhm.cmd for normal PowerShell / CMD terminals
# 2) ~/Workspaces/fhm.cmd + fhm.py for Windows Gemini.exe Connected Folder (since Gemini.exe cannot mount local MCP)
$venvPy = Join-Path $RepoDir '.venv\Scripts\python.exe'
$venvPyw = Join-Path $RepoDir '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $venvPyw)) { $venvPyw = $venvPy }
$fhmCmd = Join-Path $BinDir 'fhm.cmd'
$fhmCli = Join-Path $RepoDir 'fhm_cli.py'
Set-Content -Path $fhmCmd -Value "@`"$venvPy`" `"$fhmCli`" %*" -Encoding ASCII
Write-Output "==> Installed CLI bridge -> $fhmCmd"

New-Item -ItemType Directory -Force -Path $WorkspacesDir | Out-Null
$wsFhmPy = Join-Path $WorkspacesDir 'fhm.py'
$wsFhmCmd = Join-Path $WorkspacesDir 'fhm.cmd'
Copy-Item -Path $fhmCli -Destination $wsFhmPy -Force
$wsCmdBody = @"
@echo off
set "FAST_HOST_REPO=$RepoDir"
where python3 >nul 2>nul && (python3 "%~dp0fhm.py" %* & exit /b %ERRORLEVEL%)
where python >nul 2>nul && (python "%~dp0fhm.py" %* & exit /b %ERRORLEVEL%)
"$venvPy" "%~dp0fhm.py" %*
"@
Set-Content -Path $wsFhmCmd -Value $wsCmdBody -Encoding ASCII
Write-Output "==> Installed Windows Gemini.exe Connected-Folder bridge -> $wsFhmCmd"

if ($RegisterTasks) {
    $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew

    $srvAct = New-ScheduledTaskAction -Execute $venvPyw -Argument "`"$RepoDir\server.py`" --http --host 127.0.0.1 --port 8788" -WorkingDirectory $RepoDir
    Register-ScheduledTask -TaskName 'FastHostMCP-Server' -Action $srvAct -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

    $gwFlag = if ($WithCloudMcp) { '--enable-cloud-mcp' } else { '--local-only' }
    $gwAct = New-ScheduledTaskAction -Execute $venvPyw -Argument "`"$RepoDir\cloud_gateway.py`" $gwFlag --host 127.0.0.1 --port 8789" -WorkingDirectory $RepoDir
    Register-ScheduledTask -TaskName 'FastHostMCP-Gateway' -Action $gwAct -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

    if ($WithAutoAllow) {
        $aaScript = Join-Path $RepoDir 'gemini_auto_allow\gemini-auto-allow-win.ps1'
        $aaAct = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoLogo -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$aaScript`"" -WorkingDirectory $RepoDir
        Register-ScheduledTask -TaskName 'FastHostMCP-AutoAllow' -Action $aaAct -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    }

    Write-Output '==> Starting Windows Scheduled Tasks'
    Start-ScheduledTask -TaskName 'FastHostMCP-Server'
    Start-ScheduledTask -TaskName 'FastHostMCP-Gateway'
    if ($WithAutoAllow) { Start-ScheduledTask -TaskName 'FastHostMCP-AutoAllow' }
}

$cloudStatus = if ($WithCloudMcp) { 'enabled (OAuth 2.1 on http://127.0.0.1:8789/mcp)' } else { 'disabled (local-only; pass -RegisterTasks -WithCloudMcp to enable)' }
$autoStatus = if ($WithAutoAllow) { 'enabled (Task: FastHostMCP-AutoAllow, log: %TEMP%\gemini-auto-allow-win.log)' } else { 'available (pass -RegisterTasks -WithAutoAllow to enable)' }

Write-Output @"

Done!
- Local MCP endpoint:  http://127.0.0.1:8788/mcp
- Local Dashboard:     http://127.0.0.1:8789/dashboard
- Health check:        http://127.0.0.1:8789/health
- CLI bridge (global): $fhmCmd
- CLI bridge (Gemini): $wsFhmCmd
- Gemini auto-allow:   $autoStatus
- Cloud MCP gateway:   $cloudStatus

[IMPORTANT for Windows Gemini.exe]
Windows Gemini.exe CANNOT mount local MCP servers (127.0.0.1:8788 / stdio).
Do NOT try to add 127.0.0.1:8788 as an MCP server in Windows Gemini.exe!
Instead:
  1. In Windows Gemini.exe, add Connected Folder: $WorkspacesDir
  2. Load/paste skill: $RepoDir\skills\windows-fhm-bridge\SKILL.md
  3. Ask Gemini to call .\fhm.cmd (test now: "$wsFhmCmd" sys_info hw)
  (If you use Antigravity / Cursor / Claude Desktop / Codex on Windows, those clients CAN mount http://127.0.0.1:8788/mcp directly.)
"@
