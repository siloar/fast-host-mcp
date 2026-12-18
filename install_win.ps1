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

# Create pure-local CLI bridge shim (fhm.cmd)
$venvPy = Join-Path $RepoDir '.venv\Scripts\python.exe'
$venvPyw = Join-Path $RepoDir '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $venvPyw)) { $venvPyw = $venvPy }
$fhmCmd = Join-Path $BinDir 'fhm.cmd'
$fhmCli = Join-Path $RepoDir 'fhm_cli.py'
Set-Content -Path $fhmCmd -Value "@`"$venvPy`" `"$fhmCli`" %*" -Encoding ASCII
Write-Output "==> Installed CLI bridge -> $fhmCmd"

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
- CLI bridge:          $fhmCmd
- Gemini auto-allow:   $autoStatus
- Cloud MCP gateway:   $cloudStatus
"@
