# fhm_ipc.ps1 — 100% OFFLINE local file-mailbox IPC bridge for Windows Gemini.exe (AppContainer-safe, zero Python, zero network)
$ErrorActionPreference = 'Stop'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
try { [Console]::OutputEncoding = $utf8NoBom } catch {}
try { [Console]::InputEncoding  = $utf8NoBom } catch {}
$OutputEncoding = $utf8NoBom

function Resolve-IpcDir {
    if ($env:FAST_HOST_IPC_DIR -and $env:FAST_HOST_IPC_DIR.Trim()) {
        return [System.IO.Path]::GetFullPath($env:FAST_HOST_IPC_DIR.Trim())
    }
    $here = Join-Path $PSScriptRoot 'fhm_ipc'
    if ((Test-Path -LiteralPath $here -PathType Container) -or ((Split-Path -Leaf $PSScriptRoot).ToLowerInvariant() -eq 'workspaces')) {
        return $here
    }
    $ws = Join-Path $HOME 'Workspaces\fhm_ipc'
    if (Test-Path -LiteralPath (Split-Path -Parent $ws) -PathType Container) {
        return $ws
    }
    return $here
}

function Remove-SafeFile([string]$Path) {
    for ($i = 0; $i -lt 4; $i++) {
        try {
            if ([System.IO.File]::Exists($Path)) {
                [System.IO.File]::Delete($Path)
            }
            return
        } catch [System.UnauthorizedAccessException] {
            Start-Sleep -Milliseconds 20
        } catch [System.IO.IOException] {
            Start-Sleep -Milliseconds 20
        } catch {
            return
        }
    }
}

function Read-TextRetry([string]$Path) {
    $lastErr = $null
    for ($i = 0; $i -lt 6; $i++) {
        try {
            return [System.IO.File]::ReadAllText($Path, $utf8NoBom)
        } catch {
            $lastErr = $_
            Start-Sleep -Milliseconds 25
        }
    }
    if ($lastErr) { throw $lastErr }
    return ''
}

function Convert-JsonObject($Obj) {
    if ($null -eq $Obj) { return @{} }
    if ($Obj -is [System.Collections.IDictionary]) {
        $ht = @{}
        foreach ($k in $Obj.Keys) { $ht[$k] = Convert-JsonObject $Obj[$k] }
        return $ht
    }
    if ($Obj -is [System.Management.Automation.PSCustomObject]) {
        $ht = @{}
        foreach ($p in $Obj.PSObject.Properties) { $ht[$p.Name] = Convert-JsonObject $p.Value }
        return $ht
    }
    if ($Obj -is [System.Collections.IEnumerable] -and -not ($Obj -is [string])) {
        $arr = New-Object System.Collections.ArrayList
        foreach ($item in $Obj) { [void]$arr.Add((Convert-JsonObject $item)) }
        return ,$arr.ToArray()
    }
    return $Obj
}

function Parse-JsonText([string]$Raw) {
    $parsed = $Raw | ConvertFrom-Json
    return (Convert-JsonObject $parsed)
}

function Strip-OuterQuotes([string]$Raw) {
    $s = $Raw.Trim()
    if ($s.Length -ge 2 -and $s[0] -eq "'" -and $s[$s.Length - 1] -eq "'" -and $s.Substring(1, $s.Length - 2).TrimStart().StartsWith('{')) {
        return $s.Substring(1, $s.Length - 2)
    }
    return $s
}

function Parse-KvTokens([string[]]$Tokens) {
    $res = @{}
    foreach ($tok in $Tokens) {
        $idx = $tok.IndexOf('=')
        if ($idx -gt 0) {
            $k = $tok.Substring(0, $idx)
            $v = $tok.Substring($idx + 1)
            if ($v -ceq 'true' -or $v -ceq 'True') { $res[$k] = $true }
            elseif ($v -ceq 'false' -or $v -ceq 'False') { $res[$k] = $false }
            elseif ($v -match '^\d+$') { $res[$k] = [int64]$v }
            else { $res[$k] = $v }
        }
    }
    return $res
}

function Show-Help {
    Write-Output @"
fhm — 100% OFFLINE local file-mailbox bridge (Workspaces\fhm_ipc; AppContainer-safe, NO network needed).
Always run with requires_network_access=false.

Usage:
  fhm --status
  fhm <tool> '<json_args>'
  fhm <tool> @<json_file_path>
  fhm <tool> -                  (reads UTF-8 JSON from stdin)
  fhm <tool> key=value ...
  fhm sys_info [ports|procs|hw|telemetry]
  fhm sh <project> <command>    (default WSL2; prefix 'pwsh: ' for PowerShell)
  fhm py <project> <code>       (host Python REPL with host SDK)
  fhm fs <project> <action> [path]
  fhm ego <project> <action> [url_or_script]
  fhm gui <action> [value] [extra]  (apps|open|ocr_window|ocr_screen|capture_screen|clipboard_get|clipboard_set|finder_selection|notify)
  fhm cua <action> [tool] [params_json]  (e.g. cua call list_windows '{}')
  fhm batch -                   (pipe {"calls":[...]} to run multiple steps in 1 call)
"@
}

function Invoke-FileIpc([string]$Tool, [hashtable]$ToolArgs) {
    $mailbox = Resolve-IpcDir
    if (-not [System.IO.Directory]::Exists($mailbox)) {
        [void][System.IO.Directory]::CreateDirectory($mailbox)
    }

    $epochMs = [int64]([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())
    $hex = ([Guid]::NewGuid().ToString('N')).Substring(0, 8)
    $reqId = "${epochMs}_${PID}_${hex}"

    $tmpPath  = Join-Path $mailbox "req_${reqId}.tmp"
    $reqPath  = Join-Path $mailbox "req_${reqId}.json"
    $resPath  = Join-Path $mailbox "res_${reqId}.json"
    $donePath = Join-Path $mailbox "done_${reqId}.flag"

    # Pre-create response & done files from client side so AppContainer ACLs are preserved
    [System.IO.File]::WriteAllBytes($resPath, [byte[]]@())
    [System.IO.File]::WriteAllBytes($donePath, [byte[]]@())

    $ts = [double]([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()) / 1000.0
    $envelope = @{
        id   = $reqId
        tool = $Tool
        args = $ToolArgs
        ts   = $ts
    }
    $payloadJson = $envelope | ConvertTo-Json -Depth 20 -Compress
    [System.IO.File]::WriteAllBytes($tmpPath, $utf8NoBom.GetBytes($payloadJson))
    [System.IO.File]::Move($tmpPath, $reqPath)

    $extraT = 0.0
    if ($ToolArgs.ContainsKey('timeout_sec')) { try { $extraT = [double]$ToolArgs['timeout_sec'] } catch {} }
    elseif ($ToolArgs.ContainsKey('timeout')) { try { $extraT = [double]$ToolArgs['timeout'] } catch {} }
    $execTimeoutSec = [Math]::Max(120.0, $extraT + 30.0)
    $ackTimeoutSec = 3.5

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $claimed = $false
    try {
        while ($true) {
            try {
                if ([System.IO.File]::Exists($donePath)) {
                    $fi = New-Object System.IO.FileInfo($donePath)
                    if ($fi.Length -gt 0) {
                        $rawRes = (Read-TextRetry $resPath).Trim()
                        if ($rawRes) {
                            return @{ claimed = $true; raw = $rawRes }
                        }
                        $errObj = @{ ok = $false; code = 'empty_ipc_response'; error = 'Host IPC returned empty response.' }
                        return @{ claimed = $true; raw = ($errObj | ConvertTo-Json -Depth 5) }
                    }
                }
            } catch {}

            $elapsed = $sw.Elapsed.TotalSeconds
            if (-not $claimed) {
                if (-not [System.IO.File]::Exists($reqPath)) {
                    $claimed = $true
                } elseif ($elapsed -ge $ackTimeoutSec) {
                    return @{ claimed = $false; raw = $null }
                }
            }
            if ($elapsed -ge $execTimeoutSec) {
                $toObj = @{ ok = $false; code = 'ipc_timeout'; error = "Host file-IPC timed out after $([int]$execTimeoutSec)s waiting for tool '$Tool'." }
                return @{ claimed = $true; raw = ($toObj | ConvertTo-Json -Depth 5) }
            }
            if ($elapsed -lt 2.0) { Start-Sleep -Milliseconds 15 } else { Start-Sleep -Milliseconds 35 }
        }
    } finally {
        Remove-SafeFile $tmpPath
        Remove-SafeFile $reqPath
        Remove-SafeFile $resPath
        Remove-SafeFile $donePath
    }
}

function Split-RawCommandLine([string]$CmdLine) {
    $list = New-Object System.Collections.Generic.List[string]
    if (-not $CmdLine) { return $list }
    $sb = New-Object System.Text.StringBuilder
    $inQuotes = $false
    $hasToken = $false
    $i = 0
    $len = $CmdLine.Length
    while ($i -lt $len) {
        $ch = $CmdLine[$i]
        if ($ch -eq '\') {
            $bs = 0
            while ($i -lt $len -and $CmdLine[$i] -eq '\') { $bs++; $i++ }
            if ($i -lt $len -and $CmdLine[$i] -eq '"') {
                [void]$sb.Append('\', [int][Math]::Floor($bs / 2))
                if (($bs % 2) -eq 1) {
                    [void]$sb.Append('"')
                    $hasToken = $true
                    $i++
                } else {
                    $inQuotes = -not $inQuotes
                    $hasToken = $true
                    $i++
                }
            } else {
                [void]$sb.Append('\', $bs)
                $hasToken = $true
            }
            continue
        }
        if ($ch -eq '"') {
            $inQuotes = -not $inQuotes
            $hasToken = $true
            $i++
            continue
        }
        if (-not $inQuotes -and [char]::IsWhiteSpace($ch)) {
            if ($hasToken) {
                [void]$list.Add($sb.ToString())
                [void]$sb.Clear()
                $hasToken = $false
            }
            $i++
            continue
        }
        [void]$sb.Append($ch)
        $hasToken = $true
        $i++
    }
    if ($hasToken) { [void]$list.Add($sb.ToString()) }
    return $list.ToArray()
}

# Collect raw positional args from FHM_RAW_ARGS (immune to PowerShell -File '-' parsing bugs) or $args
$argv = @()
if ($null -ne $env:FHM_RAW_ARGS -and $env:FHM_RAW_ARGS.Length -gt 0) {
    $argv = @(Split-RawCommandLine $env:FHM_RAW_ARGS)
} else {
    $tmpList = New-Object System.Collections.Generic.List[string]
    foreach ($a in $args) {
        if ($tmpList.Count -eq 0 -and $a -eq '--') { continue }
        [void]$tmpList.Add([string]$a)
    }
    $argv = @($tmpList.ToArray())
}

if ($argv.Count -eq 0 -or $argv[0] -eq '-h' -or $argv[0] -eq '--help') {
    Show-Help
    exit 0
}

if ($argv[0] -eq '--status') {
    $stFile = Join-Path (Resolve-IpcDir) 'ipc_status.json'
    if ([System.IO.File]::Exists($stFile)) {
        Write-Output ((Read-TextRetry $stFile).Trim())
        exit 0
    }
    $err = @{ ok = $false; error = "IPC status file not found at $stFile" } | ConvertTo-Json -Compress
    Write-Output $err
    exit 1
}

$tool = $argv[0]
$toolArgs = @{}
$rest = @()
if ($argv.Count -gt 1) {
    $rest = @($argv[1..($argv.Count - 1)])
}

$hasEq = $false
foreach ($t in $rest) { if ($t.Contains('=')) { $hasEq = $true; break } }

if ($rest.Count -eq 0) {
    $toolArgs = @{}
} elseif ($rest.Count -eq 1 -and $rest[0] -eq '-') {
    $stdinRaw = [Console]::In.ReadToEnd()
    $toolArgs = Parse-JsonText $stdinRaw
} elseif ($rest.Count -eq 1 -and $rest[0].StartsWith('@')) {
    $fPath = $rest[0].Substring(1)
    $rawFile = [System.IO.File]::ReadAllText($fPath, [System.Text.Encoding]::UTF8)
    $toolArgs = Parse-JsonText $rawFile
} elseif ($rest.Count -eq 1 -and (Strip-OuterQuotes $rest[0]).TrimStart().StartsWith('{')) {
    $toolArgs = Parse-JsonText (Strip-OuterQuotes $rest[0])
} elseif ($hasEq -and $tool -ne 'sh' -and $tool -ne 'py') {
    $toolArgs = Parse-KvTokens $rest
} elseif ($tool -eq 'sys_info') {
    $toolArgs = @{ action = $rest[0] }
} elseif ($tool -eq 'sh' -and $rest.Count -ge 2) {
    $cmdText = ($rest[1..($rest.Count - 1)] -join ' ')
    $toolArgs = @{ project = $rest[0]; command = $cmdText }
} elseif ($tool -eq 'py' -and $rest.Count -ge 2) {
    $codeText = ($rest[1..($rest.Count - 1)] -join ' ')
    $toolArgs = @{ project = $rest[0]; code = $codeText }
} elseif ($tool -eq 'fs' -and $rest.Count -ge 2) {
    $toolArgs = @{ project = $rest[0]; action = $rest[1] }
    if ($rest.Count -ge 3) { $toolArgs['path'] = $rest[2] }
} elseif ($tool -eq 'ego' -and $rest.Count -ge 2) {
    $toolArgs = @{ project = $rest[0]; action = $rest[1] }
    if ($rest.Count -ge 3) {
        if ($rest[1] -eq 'nodejs') {
            $toolArgs['script'] = ($rest[2..($rest.Count - 1)] -join ' ')
        } elseif ($rest[1] -eq 'screenshot') {
            $toolArgs['output_path'] = $rest[2]
        } else {
            $toolArgs['url'] = $rest[2]
        }
    }
} elseif ($tool -eq 'gui' -and $rest.Count -ge 1) {
    $toolArgs = @{ action = $rest[0] }
    if ($rest.Count -ge 2) { $toolArgs['value'] = $rest[1] }
    if ($rest.Count -ge 3) { $toolArgs['extra'] = $rest[2] }
} elseif ($tool -eq 'cua' -and $rest.Count -ge 1) {
    $toolArgs = @{ action = $rest[0] }
    if ($rest.Count -ge 2) { $toolArgs['tool'] = $rest[1] }
    if ($rest.Count -ge 3) { $toolArgs['params_json'] = (Strip-OuterQuotes $rest[2]) }
} elseif ($tool -eq 'bg' -and $rest.Count -ge 1) {
    $toolArgs = @{ action = $rest[0] }
    if ($rest.Count -ge 2) { $toolArgs['name'] = $rest[1] }
} else {
    $toolArgs = Parse-KvTokens $rest
}

$ipcRes = Invoke-FileIpc -Tool $tool -ToolArgs $toolArgs
if (-not $ipcRes.claimed) {
    $mailbox = Resolve-IpcDir
    $offline = @{
        ok    = $false
        code  = 'ipc_server_offline'
        error = "Fast Host local file-IPC server did not claim request in $mailbox. Ensure FastHostMCP-Server is running on the host."
    } | ConvertTo-Json -Depth 5
    Write-Output $offline
    exit 1
}

Write-Output $ipcRes.raw
exit 0
