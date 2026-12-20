# Fast Host MCP — Windows Native Gemini Auto-Allow Companion (v2)
# Uses Windows UIAutomation InvokePattern (zero mouse steal, zero focus steal).
# Covers Gemini.exe (Electron multi-window + nested DOM cards + background sidebar fast-switch)
# and optionally Edge/Chrome windows titled *Gemini*.
param(
    [switch]$Once,
    [switch]$DryRun,
    [switch]$SelfTest,
    [switch]$NoBrowsers,
    [switch]$NoSidebarSwitch
)

$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

[void][System.Reflection.Assembly]::LoadWithPartialName('UIAutomationClient')
[void][System.Reflection.Assembly]::LoadWithPartialName('UIAutomationTypes')

$AllowP1 = @(
    '在此对话中允许', '允许在此对话中使用', '在此聊天中允许', '始终允许',
    'allow for this chat', 'allow in this chat', 'allow for this conversation', 'always allow'
)
$AllowP2 = @('允许', '继续', 'allow', 'continue')
$AllowP3 = @('允许一次', 'allow once')
$NegSet = @(
    '不允许', '拒绝', '跳过', '取消',
    "don't allow", 'do not allow', 'deny', 'reject', 'skip', 'decline', 'cancel'
)
$ResolvedExtra = @('已允许', '已跳过', '已拒绝', 'allowed', 'skipped', 'denied')
$WaitingTexts = @('正在等待输入', 'waiting for input')

function Normalize-Label([string]$raw) {
    if (-not $raw) { return '' }
    $s = $raw.Trim()
    if ($s.StartsWith('tab_stop_')) {
        $s = $s.Substring(9)
    }
    foreach ($sep in @('，键盘快捷键', ', keyboard shortcut', '（键盘快捷键', ' (')) {
        $idx = $s.IndexOf($sep, [System.StringComparison]::OrdinalIgnoreCase)
        if ($idx -ge 0) {
            $s = $s.Substring(0, $idx)
        }
    }
    return (($s.Trim() -replace '\s+', ' ').ToLowerInvariant())
}

function Classify-Button([hashtable]$btn) {
    foreach ($cand in @($btn.AutomationId, $btn.Name, $btn.HelpText)) {
        if (-not $cand) { continue }
        $n = Normalize-Label $cand
        if (-not $n) { continue }
        if ($AllowP1 -contains $n) { return @{ Role = 'allow'; Priority = 1; Label = $n } }
        if ($AllowP2 -contains $n) { return @{ Role = 'allow'; Priority = 2; Label = $n } }
        if ($AllowP3 -contains $n) { return @{ Role = 'allow'; Priority = 3; Label = $n } }
        if ($NegSet  -contains $n) { return @{ Role = 'negative'; Priority = 99; Label = $n } }
    }
    return @{ Role = 'other'; Priority = 999; Label = (Normalize-Label $btn.Name) }
}

function Test-ResolvedLabel([string]$text) {
    $n = Normalize-Label $text
    if (-not $n) { return $false }
    return ($ResolvedExtra -contains $n) -or ($AllowP1 -contains $n) -or ($AllowP2 -contains $n) -or ($AllowP3 -contains $n) -or ($NegSet -contains $n)
}

function Test-SidebarNeedsAttention([string]$desc) {
    if (-not $desc) { return $false }
    $t = $desc.Trim()
    $l = $t.ToLowerInvariant()
    return $t.EndsWith('，需要注意') `
        -or $t.Contains('，需要注意，') `
        -or $t.EndsWith('，需要输入内容') `
        -or $t.Contains('，需要输入内容，') `
        -or $l.EndsWith(', needs attention') `
        -or $l.Contains(', needs attention,') `
        -or $l.EndsWith(', needs input') `
        -or $l.EndsWith(', waiting for input')
}

function Get-BackoffSec([int]$misses) {
    if ($misses -lt 1) { return 0 }
    if ($misses -eq 1) { return 12 }
    if ($misses -eq 2) { return 45 }
    if ($misses -eq 3) { return 180 }
    return 300
}

function Select-TargetButton([array]$buttons, [array]$siblingTexts) {
    $hasNeg = $false
    $best = $null
    foreach ($b in $buttons) {
        if (-not $b.Enabled) { continue }
        $info = Classify-Button $b
        if ($info.Role -eq 'negative') {
            $hasNeg = $true
        } elseif ($info.Role -eq 'allow') {
            if (-not $best -or $info.Priority -lt $best.Priority) {
                $best = @{ Button = $b; Info = $info; Priority = $info.Priority }
            }
        }
    }
    if (-not $hasNeg -or -not $best) { return $null }
    foreach ($st in $siblingTexts) {
        if (Test-ResolvedLabel $st) { return $null }
    }
    return $best
}

if ($SelfTest) {
    $tests = @(
        # 1. Chinese 3-button active card prefers P1 over P3
        {
            $btns = @(
                @{ Name = '不允许，键盘快捷键为 Escape'; AutomationId = 'tab_stop_不允许'; HelpText = ''; Enabled = $true },
                @{ Name = '允许一次'; AutomationId = ''; HelpText = ''; Enabled = $true },
                @{ Name = '在此对话中允许，键盘快捷键为 Command Return'; AutomationId = ''; HelpText = ''; Enabled = $true }
            )
            $r = Select-TargetButton $btns @('正在等待输入')
            ($null -ne $r) -and ($r.Priority -eq 1) -and ($r.Info.Label -eq '在此对话中允许')
        },
        # 2. Historical card with resolved text is skipped
        {
            $btns = @(
                @{ Name = '不允许'; AutomationId = ''; HelpText = ''; Enabled = $true },
                @{ Name = '在此对话中允许'; AutomationId = ''; HelpText = ''; Enabled = $true }
            )
            $null -eq (Select-TargetButton $btns @('已允许'))
        },
        # 3. English 3-button card picks Allow for this chat
        {
            $btns = @(
                @{ Name = "Don't allow (Esc)"; AutomationId = ''; HelpText = ''; Enabled = $true },
                @{ Name = 'Allow once'; AutomationId = ''; HelpText = ''; Enabled = $true },
                @{ Name = 'Allow for this chat'; AutomationId = ''; HelpText = ''; Enabled = $true }
            )
            $r = Select-TargetButton $btns @()
            ($null -ne $r) -and ($r.Priority -eq 1)
        },
        # 4. 2-button card picks Allow / Continue
        {
            $btns = @(
                @{ Name = '取消'; AutomationId = ''; HelpText = ''; Enabled = $true },
                @{ Name = '继续'; AutomationId = ''; HelpText = ''; Enabled = $true }
            )
            $r = Select-TargetButton $btns @()
            ($null -ne $r) -and ($r.Info.Label -eq '继续')
        },
        # 5. Delete confirmation card is NEVER clicked
        {
            $btns = @(
                @{ Name = '取消'; AutomationId = ''; HelpText = ''; Enabled = $true },
                @{ Name = '删除'; AutomationId = ''; HelpText = ''; Enabled = $true }
            )
            $null -eq (Select-TargetButton $btns @())
        },
        # 6. Solo allow button without negative companion is ignored
        {
            $btns = @(@{ Name = '允许'; AutomationId = ''; HelpText = ''; Enabled = $true })
            $null -eq (Select-TargetButton $btns @())
        },
        # 7. Sidebar attention matching (zh + en + negative cases)
        {
            (Test-SidebarNeedsAttention '“任务A”，需要注意') `
                -and (Test-SidebarNeedsAttention 'Task B, Needs attention') `
                -and (Test-SidebarNeedsAttention 'Task C, Waiting for input') `
                -and (-not (Test-SidebarNeedsAttention '需要注意的事项')) `
                -and (-not (Test-SidebarNeedsAttention '“任务A”，进行中'))
        },
        # 8. Backoff schedule
        {
            (Get-BackoffSec 1) -eq 12 -and (Get-BackoffSec 2) -eq 45 -and (Get-BackoffSec 3) -eq 180 -and (Get-BackoffSec 5) -eq 300
        }
    )
    $passed = 0
    for ($i = 0; $i -lt $tests.Count; $i++) {
        if (-not (& $tests[$i])) {
            Write-Output ("AUTO_ALLOW_SELFTEST_FAIL at case " + ($i + 1))
            exit 1
        }
        $passed++
    }
    Write-Output ("AUTO_ALLOW_SELFTEST_OK (" + $passed + "/" + $tests.Count + " passed)")
    exit 0
}

# Win32 idle time helper (protects active user typing during optional sidebar switch)
$idleTypeLoaded = $false
try {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class FastHostIdleHelper {
    [StructLayout(LayoutKind.Sequential)]
    struct LASTINPUTINFO {
        public uint cbSize;
        public uint dwTime;
    }
    [DllImport("user32.dll")]
    static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);
    [DllImport("user32.dll")]
    static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("kernel32.dll")]
    static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32.dll")]
    static extern bool SetProcessWorkingSetSize(IntPtr hProcess, IntPtr dwMinimumWorkingSetSize, IntPtr dwMaximumWorkingSetSize);
    public static double GetIdleSeconds() {
        LASTINPUTINFO lii = new LASTINPUTINFO();
        lii.cbSize = (uint)Marshal.SizeOf(typeof(LASTINPUTINFO));
        if (!GetLastInputInfo(ref lii)) return 999.0;
        uint diff = unchecked((uint)Environment.TickCount - lii.dwTime);
        return diff / 1000.0;
    }
    public static int GetForegroundPid() {
        IntPtr h = GetForegroundWindow();
        if (h == IntPtr.Zero) return 0;
        uint pid = 0;
        GetWindowThreadProcessId(h, out pid);
        return (int)pid;
    }
    public static void TrimMemory() {
        try {
            GC.Collect();
            GC.WaitForPendingFinalizers();
            GC.Collect();
            SetProcessWorkingSetSize(GetCurrentProcess(), (IntPtr)(-1), (IntPtr)(-1));
        } catch {}
    }
}
"@ -ErrorAction SilentlyContinue
    $idleTypeLoaded = $true
} catch {}

$logFile = Join-Path $env:TEMP 'gemini-auto-allow-win.log'
$cooldown = @{}
$sidebarBackoff = @{}
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$btnCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Button
)
$txtCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Text
)
$docCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Document
)
$liCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::ListItem
)

function Write-Log([string]$msg) {
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $line = "[$ts] $msg"
    if ($DryRun -or $Once) {
        Write-Output $line
    }
    try {
        if ((Test-Path $logFile) -and (Get-Item $logFile).Length -gt 262144) {
            $tail = Get-Content $logFile -Tail 200 -Encoding UTF8
            Set-Content -Path $logFile -Value $tail -Encoding UTF8
        }
        Add-Content -Path $logFile -Value $line -Encoding UTF8
    } catch {}
}

function Invoke-UiaElement($el) {
    if (-not $el) { return $false }
    $inv = $null
    if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$inv)) {
        $inv.Invoke()
        return $true
    }
    $sel = $null
    if ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$sel)) {
        $sel.Select()
        return $true
    }
    return $false
}

function Get-TargetWindows {
    $result = New-Object System.Collections.ArrayList
    $gemPids = @{}
    foreach ($p in (Get-Process -Name 'Gemini' -ErrorAction SilentlyContinue)) {
        $gemPids[$p.Id] = $true
    }
    $browserPids = @{}
    if (-not $NoBrowsers) {
        foreach ($bp in (Get-Process -Name 'msedge', 'chrome', 'ego' -ErrorAction SilentlyContinue)) {
            $browserPids[$bp.Id] = $true
        }
    }
    if ($gemPids.Count -eq 0 -and $browserPids.Count -eq 0) { return $result }

    $root = [System.Windows.Automation.AutomationElement]::RootElement
    $wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
    for ($i = 0; $i -lt $wins.Count; $i++) {
        $w = $wins.Item($i)
        try {
            $wpid = $w.Current.ProcessId
            $isGem = $gemPids.ContainsKey($wpid)
            $isBrowser = $browserPids.ContainsKey($wpid)
            if (-not $isGem -and -not $isBrowser) { continue }
            if ($w.Current.IsOffscreen) { continue }
            $rect = $w.Current.BoundingRectangle
            if ($rect.Width -lt 260 -or $rect.Height -lt 200) { continue }
            $title = $w.Current.Name
            if ($isBrowser -and ($title -notmatch '(?i)gemini')) { continue }
            [void]$result.Add(@{ Element = $w; Kind = $(if ($isGem) { 'Gemini.exe' } else { 'Browser' }); Title = $title; Pid = $wpid })
        } catch {}
    }
    return $result
}

function Get-CardContainerKey($btn) {
    # Walk up to 3 levels to handle Electron/Angular button wrappers without climbing to the whole page.
    $cur = $walker.GetParent($btn)
    $bestNode = $cur
    for ($depth = 1; $depth -le 3 -and $cur; $depth++) {
        $ct = $cur.Current.ControlType.ProgrammaticName
        if ($ct -eq 'ControlType.Window' -or $ct -eq 'ControlType.Document') { break }
        $bestNode = $cur
        $subBtns = $cur.FindAll([System.Windows.Automation.TreeScope]::Descendants, $btnCond)
        if ($subBtns -and $subBtns.Count -ge 2 -and $subBtns.Count -le 6) {
            return @{ Key = ($cur.GetRuntimeId() -join '.'); Node = $cur }
        }
        $cur = $walker.GetParent($cur)
    }
    if (-not $bestNode) { return $null }
    return @{ Key = ($bestNode.GetRuntimeId() -join '.'); Node = $bestNode }
}

function Approve-PromptsInWindow($winObj, [string]$ctxTag, $cachedBtns = $null) {
    $win = $winObj.Element
    $btns = if ($null -ne $cachedBtns) { $cachedBtns } else { $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $btnCond) }
    if (-not $btns -or $btns.Count -lt 2) { return 0 }

    $groups = @{}
    $groupNodes = @{}
    for ($i = 0; $i -lt $btns.Count; $i++) {
        $b = $btns.Item($i)
        try {
            if (-not $b.Current.IsEnabled -or $b.Current.IsOffscreen) { continue }
            $infoObj = @{
                El           = $b
                Name         = $b.Current.Name
                AutomationId = $b.Current.AutomationId
                HelpText     = $b.Current.HelpText
                Enabled      = $true
            }
            $cls = Classify-Button $infoObj
            if ($cls.Role -eq 'other') { continue }
            $card = Get-CardContainerKey $b
            if (-not $card) { continue }
            if (-not $groups.ContainsKey($card.Key)) {
                $groups[$card.Key] = New-Object System.Collections.ArrayList
                $groupNodes[$card.Key] = $card.Node
            }
            [void]$groups[$card.Key].Add($infoObj)
        } catch {}
    }

    $clicked = 0
    foreach ($gk in $groups.Keys) {
        $items = @($groups[$gk])
        if ($items.Count -lt 2) { continue }
        $sibTexts = @()
        try {
            $cardNode = $groupNodes[$gk]
            $txtEls = $cardNode.FindAll([System.Windows.Automation.TreeScope]::Children, $txtCond)
            if ($txtEls) {
                for ($ti = 0; $ti -lt $txtEls.Count; $ti++) {
                    $tn = $txtEls.Item($ti).Current.Name
                    if ($tn) { $sibTexts += $tn }
                }
            }
        } catch {}

        $picked = Select-TargetButton $items $sibTexts
        if (-not $picked) { continue }

        $now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
        $ckey = "$($winObj.Pid)::$gk::$($picked.Info.Label)"
        if ($cooldown.ContainsKey($ckey) -and ($now - $cooldown[$ckey]) -lt 3000) { continue }
        $cooldown[$ckey] = $now

        if ($DryRun) {
            Write-Log "[DRY-RUN][$($winObj.Kind)$ctxTag] Would click '$($picked.Button.Name)' (priority=$($picked.Priority))"
            $clicked++
        } else {
            if (Invoke-UiaElement $picked.Button.El) {
                Write-Log "Auto-approved [$($winObj.Kind)$ctxTag]: '$($picked.Button.Name)'"
                $clicked++
            }
        }
    }
    return $clicked
}

function Try-BackgroundSidebarApproval($winObj, $cachedBtns = $null) {
    if ($NoSidebarSwitch -or $winObj.Kind -ne 'Gemini.exe') { return 0 }
    if ($idleTypeLoaded -and ([FastHostIdleHelper]::GetIdleSeconds() -lt 1.8)) { return 0 }

    $win = $winObj.Element
    $btns = if ($null -ne $cachedBtns) { $cachedBtns } else { $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $btnCond) }
    if (-not $btns) { return 0 }

    $selectedBtn = $null
    $attentionTarget = $null
    $nowUtc = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()

    for ($i = 0; $i -lt $btns.Count; $i++) {
        $b = $btns.Item($i)
        try {
            if (-not $b.Current.IsEnabled -or $b.Current.IsOffscreen) { continue }
            $name = $b.Current.Name
            $aid = $b.Current.AutomationId
            $selPat = $null
            $isSelected = $false
            if ($b.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$selPat)) {
                $isSelected = [bool]$selPat.Current.IsSelected
            }
            if ($isSelected -and ($aid -match 'conversation' -or $b.Current.BoundingRectangle.X -lt ($win.Current.BoundingRectangle.X + 360))) {
                $selectedBtn = $b
            }
            if (-not $isSelected -and (Test-SidebarNeedsAttention $name)) {
                $key = if ($aid) { $aid } else { $name }
                $bk = $sidebarBackoff[$key]
                if ($bk -and $nowUtc -lt $bk.NextEligible) { continue }
                if (-not $attentionTarget) {
                    $attentionTarget = @{ El = $b; Key = $key; Name = $name }
                }
            }
        } catch {}
    }

    if (-not $attentionTarget) { return 0 }
    if ($DryRun) {
        Write-Log "[DRY-RUN][Sidebar] Detected attention conversation '$($attentionTarget.Name)'"
        return 0
    }

    Write-Log "Switching to background conversation needing attention: '$($attentionTarget.Name)'"
    if (-not (Invoke-UiaElement $attentionTarget.El)) {
        $misses = if ($sidebarBackoff[$attentionTarget.Key]) { $sidebarBackoff[$attentionTarget.Key].Misses + 1 } else { 1 }
        $sidebarBackoff[$attentionTarget.Key] = @{ Misses = $misses; NextEligible = $nowUtc + (Get-BackoffSec $misses) }
        return 0
    }

    $clicked = 0
    $deadline = [DateTime]::UtcNow.AddMilliseconds(2500)
    while ([DateTime]::UtcNow -lt $deadline -and $clicked -lt 3) {
        Start-Sleep -Milliseconds 220
        $c = Approve-PromptsInWindow $winObj ' / bg-chat'
        if ($c -gt 0) {
            $clicked += $c
            Start-Sleep -Milliseconds 300
        } elseif ($clicked -gt 0) {
            break
        }
    }

    if ($clicked -gt 0) {
        $sidebarBackoff[$attentionTarget.Key] = @{ Misses = 0; NextEligible = $nowUtc + 6 }
    } else {
        $misses = if ($sidebarBackoff[$attentionTarget.Key]) { $sidebarBackoff[$attentionTarget.Key].Misses + 1 } else { 1 }
        $wait = Get-BackoffSec $misses
        Write-Log "No active permission card in '$($attentionTarget.Name)', retry in ${wait}s."
        $sidebarBackoff[$attentionTarget.Key] = @{ Misses = $misses; NextEligible = $nowUtc + $wait }
    }

    if ($selectedBtn) {
        try { [void](Invoke-UiaElement $selectedBtn) } catch {}
    }
    return $clicked
}

function Scan-All {
    $wins = Get-TargetWindows
    $total = 0
    $fgPid = if ($idleTypeLoaded) { [FastHostIdleHelper]::GetForegroundPid() } else { 0 }
    $hasForegroundTarget = $false
    foreach ($w in $wins) {
        if ($w.Pid -eq $fgPid) { $hasForegroundTarget = $true }
        $btns = $null
        try {
            $btns = $w.Element.FindAll([System.Windows.Automation.TreeScope]::Descendants, $btnCond)
        } catch {}
        if (-not $btns) { continue }
        $c = Approve-PromptsInWindow $w '' $btns
        $total += $c
        if ($c -eq 0) {
            $total += (Try-BackgroundSidebarApproval $w $btns)
        }
    }
    return @{ Clicked = $total; WindowCount = $wins.Count; Foreground = $hasForegroundTarget }
}

$sessId = (Get-Process -Id $PID).SessionId
Write-Log "gemini-auto-allow-win v2 started (PID=$PID, SessionId=$sessId, Browsers=$(-not $NoBrowsers), SidebarSwitch=$(-not $NoSidebarSwitch), DryRun=$DryRun)"

if ($Once) {
    $res = Scan-All
    Write-Output ("SCAN_ONCE_DONE clicked=" + $res.Clicked)
    exit 0
}

$tick = 0
if ($idleTypeLoaded) { [FastHostIdleHelper]::TrimMemory() }
while ($true) {
    $sleepMs = 1800
    try {
        $res = Scan-All
        if ($res.WindowCount -eq 0) {
            $sleepMs = 2500
        } elseif ($res.Clicked -gt 0 -or $res.Foreground) {
            $sleepMs = 650
        } else {
            $sleepMs = 1800
        }
    } catch {}
    $tick++
    if (($tick % 40) -eq 0) {
        if ($idleTypeLoaded) { [FastHostIdleHelper]::TrimMemory() }
        else { try { [System.GC]::Collect(1, [System.GCCollectionMode]::Optimized) } catch {} }
    }
    Start-Sleep -Milliseconds $sleepMs
}
