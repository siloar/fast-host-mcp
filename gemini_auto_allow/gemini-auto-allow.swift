#!/usr/bin/env swift
import Cocoa
import ApplicationServices
import Darwin
import Foundation

setbuf(stdout, nil)

// MARK: - Daemon Guard Constants & Helpers (Pure, Unit-Testable)

let singleInstanceHeartbeatTTLSec: TimeInterval = 8.0
let singleInstanceHeartbeatRefreshSec: TimeInterval = 2.0
let pointerIdleGuardSec: TimeInterval = 0.35
let daemonLogMaxBytes: UInt64 = 512_000
let daemonLogKeepBytes: Int = 64_000
let daemonLogTrimIntervalSec: TimeInterval = 60.0
let daemonLogTrimHeader = Data("[... auto-trimmed daemon log ...]\n".utf8)

struct PointerIdleSnapshot: Equatable {
    let sinceMouseMoved: TimeInterval
    let sinceScrollWheel: TimeInterval
    let sinceLeftMouseDown: TimeInterval
    let sinceLeftMouseDragged: TimeInterval
    let sinceRightMouseDown: TimeInterval

    var minIdleSeconds: TimeInterval {
        min(
            sinceMouseMoved,
            min(
                sinceScrollWheel,
                min(sinceLeftMouseDown, min(sinceLeftMouseDragged, sinceRightMouseDown))
            )
        )
    }
}

/// Returns true while the user is actively moving the pointer, dragging, clicking, or scrolling.
func isUserPointerActive(
    _ snapshot: PointerIdleSnapshot,
    thresholdSec: TimeInterval = pointerIdleGuardSec
) -> Bool {
    let idle = snapshot.minIdleSeconds
    return idle.isFinite && idle >= 0 && idle < thresholdSec
}

func currentPointerIdleSnapshot() -> PointerIdleSnapshot {
    PointerIdleSnapshot(
        sinceMouseMoved: CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .mouseMoved),
        sinceScrollWheel: CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .scrollWheel),
        sinceLeftMouseDown: CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .leftMouseDown),
        sinceLeftMouseDragged: CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .leftMouseDragged),
        sinceRightMouseDown: CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .rightMouseDown)
    )
}

func rotatedIndices(count: Int, startOffset: Int) -> [Int] {
    guard count > 0 else { return [] }
    let start = ((startOffset % count) + count) % count
    return (0..<count).map { (start + $0) % count }
}

func rotateArray<T>(_ items: [T], startOffset: Int) -> [T] {
    rotatedIndices(count: items.count, startOffset: startOffset).map { items[$0] }
}

enum LockHeartbeatDecision: Equatable {
    case activeDuplicate(pid: Int32, ageSec: TimeInterval)
    case staleTakeover(stalePid: Int32, ageSec: TimeInterval)
}

func evaluateLockedHeartbeat(
    ownerPid: Int32?,
    heartbeatEpoch: TimeInterval?,
    nowEpoch: TimeInterval,
    ttlSec: TimeInterval = singleInstanceHeartbeatTTLSec,
    isOwnerAlive: Bool
) -> LockHeartbeatDecision {
    let pid = ownerPid ?? 0
    guard let hb = heartbeatEpoch, hb.isFinite, hb > 0 else {
        return .staleTakeover(stalePid: pid, ageSec: ttlSec + 1.0)
    }
    let age = max(0, nowEpoch - hb)
    if pid > 0 && isOwnerAlive && age <= ttlSec {
        return .activeDuplicate(pid: pid, ageSec: age)
    }
    return .staleTakeover(stalePid: pid, ageSec: age)
}

func parseLockMetadata(_ raw: String) -> (pid: Int32?, heartbeat: TimeInterval?) {
    guard let data = raw.data(using: .utf8),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        return (nil, nil)
    }
    let pid = (obj["pid"] as? NSNumber)?.int32Value
    let hb = (obj["heartbeat"] as? NSNumber)?.doubleValue
    return (pid, hb)
}

func isProcessAlive(_ pid: Int32) -> Bool {
    guard pid > 0 else { return false }
    if kill(pid, 0) == 0 { return true }
    return errno == EPERM
}

final class SingleInstanceHeartbeatLock {
    let lockPath: String
    let ttlSec: TimeInterval
    private var fd: Int32 = -1
    private var lastHeartbeatAt: Date = .distantPast

    init(
        lockPath: String = ProcessInfo.processInfo.environment["FAST_HOST_AUTO_ALLOW_LOCK_PATH"] ?? "/tmp/gemini-auto-allow.lock",
        ttlSec: TimeInterval = singleInstanceHeartbeatTTLSec
    ) {
        self.lockPath = lockPath
        self.ttlSec = ttlSec
    }

    enum AcquireResult: Equatable {
        case acquired(recoveredStalePid: Int32?)
        case alreadyRunning(pid: Int32, ageSec: TimeInterval)
        case failed(String)
    }

    func acquire(now: Date = Date()) -> AcquireResult {
        if fd >= 0 {
            writeHeartbeat(now: now)
            return .acquired(recoveredStalePid: nil)
        }

        let openFd = open(lockPath, O_CREAT | O_RDWR, S_IRUSR | S_IWUSR | S_IRGRP | S_IROTH)
        guard openFd >= 0 else {
            return .failed("open(\(lockPath)) failed: errno=\(errno)")
        }

        if flock(openFd, LOCK_EX | LOCK_NB) == 0 {
            let meta = readLockMetadata(from: openFd)
            let recoveredPid: Int32? = (meta.pid != nil && meta.pid != getpid()) ? meta.pid : nil
            fd = openFd
            writeHeartbeat(now: now)
            return .acquired(recoveredStalePid: recoveredPid)
        }

        let lockErr = errno
        guard lockErr == EWOULDBLOCK || lockErr == EAGAIN else {
            close(openFd)
            return .failed("flock(\(lockPath)) failed: errno=\(lockErr)")
        }

        // Another fd holds flock; inspect the 8s TTL heartbeat timestamp to distinguish active daemon vs stale/hung process.
        let meta = readLockMetadata(from: openFd)
        let alive = meta.pid.map { $0 != getpid() && isProcessAlive($0) } ?? false
        let decision = evaluateLockedHeartbeat(
            ownerPid: meta.pid,
            heartbeatEpoch: meta.heartbeat,
            nowEpoch: now.timeIntervalSince1970,
            ttlSec: ttlSec,
            isOwnerAlive: alive
        )
        switch decision {
        case .activeDuplicate(let pid, let ageSec):
            close(openFd)
            return .alreadyRunning(pid: pid, ageSec: ageSec)
        case .staleTakeover(let stalePid, _):
            if stalePid > 0 && stalePid != getpid() && isProcessAlive(stalePid) {
                _ = kill(stalePid, SIGTERM)
                for _ in 0..<5 {
                    Thread.sleep(forTimeInterval: 0.08)
                    if flock(openFd, LOCK_EX | LOCK_NB) == 0 {
                        fd = openFd
                        writeHeartbeat(now: Date())
                        return .acquired(recoveredStalePid: stalePid)
                    }
                }
            }
            close(openFd)
            // Unlink stale lock inode so a wedged holder cannot permanently wedge recovery.
            _ = unlink(lockPath)
            let freshFd = open(lockPath, O_CREAT | O_RDWR, S_IRUSR | S_IWUSR | S_IRGRP | S_IROTH)
            guard freshFd >= 0 else {
                return .failed("re-open(\(lockPath)) failed after stale unlink: errno=\(errno)")
            }
            guard flock(freshFd, LOCK_EX | LOCK_NB) == 0 else {
                let err2 = errno
                close(freshFd)
                return .failed("re-flock(\(lockPath)) failed after stale unlink: errno=\(err2)")
            }
            fd = freshFd
            writeHeartbeat(now: Date())
            return .acquired(recoveredStalePid: stalePid > 0 ? stalePid : nil)
        }
    }

    func refreshHeartbeat(now: Date = Date(), force: Bool = false) {
        guard fd >= 0 else { return }
        if !force && now.timeIntervalSince(lastHeartbeatAt) < singleInstanceHeartbeatRefreshSec {
            return
        }
        writeHeartbeat(now: now)
    }

    func release() {
        guard fd >= 0 else { return }
        _ = flock(fd, LOCK_UN)
        close(fd)
        fd = -1
    }

    deinit {
        release()
    }

    private func readLockMetadata(from descriptor: Int32) -> (pid: Int32?, heartbeat: TimeInterval?) {
        guard lseek(descriptor, 0, SEEK_SET) == 0 else { return (nil, nil) }
        var buf = [UInt8](repeating: 0, count: 512)
        let n = buf.withUnsafeMutableBytes { raw -> Int in
            guard let base = raw.baseAddress else { return -1 }
            return read(descriptor, base, 512)
        }
        guard n > 0 else { return (nil, nil) }
        let rawStr = String(decoding: buf.prefix(n), as: UTF8.self)
        return parseLockMetadata(rawStr)
    }

    private func writeHeartbeat(now: Date) {
        guard fd >= 0 else { return }
        let payload: [String: Any] = [
            "pid": Int(getpid()),
            "heartbeat": now.timeIntervalSince1970
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: []) else { return }
        _ = lseek(fd, 0, SEEK_SET)
        _ = ftruncate(fd, 0)
        _ = data.withUnsafeBytes { raw -> Int in
            guard let base = raw.baseAddress else { return -1 }
            return write(fd, base, data.count)
        }
        lastHeartbeatAt = now
    }
}

func resolveRegularFilePath(forFD fd: Int32) -> String? {
    var st = stat()
    guard fstat(fd, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG else { return nil }
    var pathBuf = [CChar](repeating: 0, count: Int(MAXPATHLEN))
    guard fcntl(fd, F_GETPATH, &pathBuf) != -1 else { return nil }
    let path = pathBuf.withUnsafeBufferPointer { ptr -> String in
        guard let base = ptr.baseAddress else { return "" }
        return String(cString: base)
    }
    return path.isEmpty ? nil : path
}

/// Trims an oversized daemon log file in-place (default: >512KB -> tail 64KB aligned to newline),
/// matching `server.py:_trim_daemon_log_in_place`, and keeps stdout/stderr fd offsets aligned.
@discardableResult
func trimDaemonLogInPlace(
    path: String,
    maxBytes: UInt64 = daemonLogMaxBytes,
    keepBytes: Int = daemonLogKeepBytes
) -> Bool {
    guard !path.isEmpty, keepBytes > 0, UInt64(keepBytes) < maxBytes else { return false }
    let fd = open(path, O_RDWR)
    guard fd >= 0 else { return false }
    defer { close(fd) }

    var st = stat()
    guard fstat(fd, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG else { return false }
    let fileSize = UInt64(max(0, st.st_size))
    guard fileSize > maxBytes else { return false }

    fflush(stdout)
    fflush(stderr)

    let readStart = off_t(fileSize - UInt64(keepBytes))
    guard lseek(fd, readStart, SEEK_SET) == readStart else { return false }

    var buf = [UInt8](repeating: 0, count: keepBytes)
    var totalRead = 0
    while totalRead < keepBytes {
        let n = buf.withUnsafeMutableBytes { raw -> Int in
            guard let base = raw.baseAddress else { return -1 }
            return read(fd, base.advanced(by: totalRead), keepBytes - totalRead)
        }
        if n <= 0 { break }
        totalRead += n
    }
    guard totalRead > 0 else { return false }

    var tail = Data(buf.prefix(totalRead))
    if let nlIdx = tail.firstIndex(of: 0x0A) {
        tail = Data(tail[tail.index(after: nlIdx)...])
    }
    var trimmed = Data()
    trimmed.reserveCapacity(daemonLogTrimHeader.count + tail.count)
    trimmed.append(daemonLogTrimHeader)
    trimmed.append(tail)

    guard lseek(fd, 0, SEEK_SET) == 0 else { return false }
    var written = 0
    while written < trimmed.count {
        let n = trimmed.withUnsafeBytes { raw -> Int in
            guard let base = raw.baseAddress else { return -1 }
            return write(fd, base.advanced(by: written), trimmed.count - written)
        }
        if n <= 0 { return false }
        written += n
    }
    guard ftruncate(fd, off_t(trimmed.count)) == 0 else { return false }

    for stdFd in [STDOUT_FILENO, STDERR_FILENO] {
        var stdSt = stat()
        if fstat(stdFd, &stdSt) == 0,
           stdSt.st_dev == st.st_dev,
           stdSt.st_ino == st.st_ino {
            _ = lseek(stdFd, 0, SEEK_END)
        }
    }
    return true
}

func trimAutoAllowDaemonLogs() {
    var paths: [String] = []
    if let envLog = ProcessInfo.processInfo.environment["FAST_HOST_AUTO_ALLOW_LOG"], !envLog.isEmpty {
        paths.append(envLog)
    }
    if let errPath = resolveRegularFilePath(forFD: STDERR_FILENO) {
        paths.append(errPath)
    }
    if let outPath = resolveRegularFilePath(forFD: STDOUT_FILENO) {
        paths.append(outPath)
    }
    paths.append("/tmp/gemini-auto-allow.log")

    var seen = Set<String>()
    for p in paths where seen.insert(p).inserted {
        _ = trimDaemonLogInPlace(path: p)
    }
}

// MARK: - Core matching logic (pure, unit-testable)

struct ButtonInfo {
    let index: Int
    let identifier: String
    let description: String
    let title: String
    let enabled: Bool
}

enum DecisionRole: Equatable {
    case allowForChat   // Priority 1: 在此对话中允许 / Allow for this chat
    case allow          // Priority 2: 允许 / Allow
    case allowOnce      // Priority 3: 允许一次 / Allow once
    case negative       // 不允许 / 拒绝 / 跳过 / Don't allow / Deny / Skip
    case other

    var allowPriority: Int? {
        switch self {
        case .allowForChat: return 1
        case .allow: return 2
        case .allowOnce: return 3
        case .negative, .other: return nil
        }
    }
}

private let allowForChatLabels: Set<String> = [
    "在此对话中允许", "允许在此对话中使用", "在此聊天中允许", "始终允许",
    "allow for this chat", "allow in this chat", "allow for this conversation", "always allow"
]
private let allowLabels: Set<String> = ["允许", "继续", "allow", "continue"]
private let allowOnceLabels: Set<String> = ["允许一次", "allow once"]
private let negativeLabels: Set<String> = [
    "不允许", "拒绝", "跳过", "取消",
    "don't allow", "do not allow", "deny", "reject", "skip", "decline", "cancel"
]
private let resolvedExtraLabels: Set<String> = ["已允许", "已跳过", "已拒绝", "allowed", "skipped", "denied"]
private let waitingTexts: Set<String> = ["正在等待输入", "waiting for input"]

func normalizeLabel(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if s.hasPrefix("tab_stop_") {
        s = String(s.dropFirst("tab_stop_".count))
    }
    for sep in ["，键盘快捷键", ", keyboard shortcut", "（键盘快捷键", " ("] {
        if let range = s.range(of: sep, options: .caseInsensitive) {
            s = String(s[..<range.lowerBound])
        }
    }
    return s.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
}

func hasKeyboardShortcut(_ description: String) -> Bool {
    let lower = description.lowercased()
    return lower.contains("键盘快捷键")
        || lower.contains("keyboard shortcut")
        || lower.contains("command return")
        || lower.contains("escape")
}

func classifyButton(_ btn: ButtonInfo) -> DecisionRole {
    for candidate in [btn.identifier, btn.description, btn.title] where !candidate.isEmpty {
        let label = normalizeLabel(candidate)
        if allowForChatLabels.contains(label) { return .allowForChat }
        if allowLabels.contains(label) { return .allow }
        if allowOnceLabels.contains(label) { return .allowOnce }
        if negativeLabels.contains(label) { return .negative }
    }
    return .other
}

func isResolvedLabel(_ text: String) -> Bool {
    let label = normalizeLabel(text)
    return allowForChatLabels.contains(label)
        || allowLabels.contains(label)
        || allowOnceLabels.contains(label)
        || negativeLabels.contains(label)
        || resolvedExtraLabels.contains(label)
}

func isWaitingText(_ text: String) -> Bool {
    waitingTexts.contains(text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
}

func isSidebarNeedsAttention(_ description: String) -> Bool {
    let trimmed = description.trimmingCharacters(in: .whitespacesAndNewlines)
    let lower = trimmed.lowercased()
    return trimmed.hasSuffix("，需要注意")
        || trimmed.contains("，需要注意，")
        || trimmed.hasSuffix("，需要输入内容")
        || trimmed.contains("，需要输入内容，")
        || lower.hasSuffix(", needs attention")
        || lower.contains(", needs attention,")
        || lower.hasSuffix(", needs input")
        || lower.hasSuffix(", waiting for input")
}

/// Picks the target allow button from a candidate card's direct buttons.
/// Returns the chosen ButtonInfo only when the card is an active (unresolved) permission prompt.
func selectTargetButton(
    buttons: [ButtonInfo],
    siblingStaticTexts: [String],
    inModalContainer: Bool
) -> ButtonInfo? {
    // Must contain at least one negative/cancel button to confirm this is a permission prompt card.
    let hasNegative = buttons.contains { classifyButton($0) == .negative }
    guard hasNegative else { return nil }

    // Historical cards in Gemini.app keep AXEnabled=true, but have a resolved choice AXStaticText sibling.
    if siblingStaticTexts.contains(where: isResolvedLabel) {
        return nil
    }

    // Confirm card is active: either buttons advertise shortcuts, container says waiting for input, or it's a modal sheet/dialog.
    let cardHasShortcut = buttons.contains { hasKeyboardShortcut($0.description) }
    let hasWaitingIndicator = siblingStaticTexts.contains(where: isWaitingText)
    guard cardHasShortcut || hasWaitingIndicator || inModalContainer else {
        return nil
    }

    // Pick highest-priority enabled allow button: 在此对话中允许 > 允许 > 允许一次.
    let candidates = buttons.compactMap { btn -> (Int, ButtonInfo)? in
        guard btn.enabled, let prio = classifyButton(btn).allowPriority else { return nil }
        return (prio, btn)
    }
    return candidates.min(by: { $0.0 < $1.0 })?.1
}

struct SidebarCandidate {
    let id: String
    let description: String
}

struct AttentionBackoffState {
    var missCount: Int = 0
    var nextEligibleAt: Date = .distantPast
    var inspectedNoCardDescription: String? = nil
}

let verifiedNoPermissionCardCooldownSec: TimeInterval = 900.0

func sanitizeLogSnippet(_ raw: String, maxChars: Int = 72) -> String {
    let collapsed = raw
        .components(separatedBy: .whitespacesAndNewlines)
        .filter { !$0.isEmpty }
        .joined(separator: " ")
    if collapsed.count <= maxChars {
        return collapsed
    }
    return String(collapsed.prefix(maxChars)) + "…"
}

func backoffInterval(forMissCount misses: Int) -> TimeInterval {
    switch misses {
    case ..<1: return 0
    case 1: return 12.0
    case 2: return 45.0
    case 3: return 180.0
    default: return 300.0
    }
}

/// Pure multi-window selection: picks the next background "需要注意" conversation eligible for inspection
/// using fair Round-Robin rotation past `lastServedId` so later conversations are never starved.
/// Never picks a conversation already open in any window or still inside its backoff/cooldown window;
/// immediately re-evaluates if a previously no-card conversation's sidebar description changed.
func pickBackgroundTarget(
    helperAttentionItems: [SidebarCandidate],
    openConversationIds: Set<String>,
    backoffById: [String: AttentionBackoffState],
    now: Date,
    lastServedId: String? = nil
) -> SidebarCandidate? {
    guard !helperAttentionItems.isEmpty else { return nil }
    let orderedItems: [SidebarCandidate]
    if let lastId = lastServedId,
       let lastIdx = helperAttentionItems.firstIndex(where: { $0.id == lastId }) {
        orderedItems = rotateArray(helperAttentionItems, startOffset: lastIdx + 1)
    } else {
        orderedItems = helperAttentionItems
    }
    return orderedItems.first { item in
        guard !openConversationIds.contains(item.id) else { return false }
        guard let state = backoffById[item.id] else { return true }
        if let prevDesc = state.inspectedNoCardDescription, prevDesc != item.description {
            return true
        }
        return now >= state.nextEligibleAt
    }
}

func displayButtonLabel(_ btn: ButtonInfo) -> String {
    let descLabel = normalizeLabel(btn.description)
    if !descLabel.isEmpty { return descLabel }
    let titleLabel = normalizeLabel(btn.title)
    if !titleLabel.isEmpty { return titleLabel }
    return normalizeLabel(btn.identifier)
}

func extractWindowConversationTitle(_ windowTitle: String) -> String {
    for prefix in ["Gemini - ", "Gemini — ", "Gemini – "] {
        if windowTitle.hasPrefix(prefix) {
            return String(windowTitle.dropFirst(prefix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
    }
    return windowTitle.trimmingCharacters(in: .whitespacesAndNewlines)
}

func isNewChatTitle(_ title: String) -> Bool {
    let lower = title.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return lower.isEmpty || lower == "新对话" || lower == "new chat" || lower == "gemini"
}

// MARK: - Accessibility traversal

private let geminiBundleID = "com.google.GeminiMacOS"

func axAttr(_ el: AXUIElement, _ name: String) -> AnyObject? {
    var value: AnyObject?
    return AXUIElementCopyAttributeValue(el, name as CFString, &value) == .success ? value : nil
}

func axString(_ el: AXUIElement, _ name: String) -> String {
    (axAttr(el, name) as? String) ?? ""
}

func axBool(_ el: AXUIElement, _ name: String) -> Bool {
    (axAttr(el, name) as? Bool) ?? ((axAttr(el, name) as? NSNumber)?.boolValue ?? false)
}

func axChildren(_ el: AXUIElement) -> [AXUIElement] {
    (axAttr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? []
}

func axSize(_ el: AXUIElement) -> CGSize {
    guard let val = axAttr(el, kAXSizeAttribute) else { return .zero }
    var sz = CGSize.zero
    AXValueGetValue(val as! AXValue, .cgSize, &sz)
    return sz
}

struct SidebarConversation {
    let id: String
    let description: String
    let element: AXUIElement
    let selected: Bool
    let visibleClickable: Bool
}

private let skipRecurseRoles: Set<String> = [
    "AXMenuBar", "AXScrollBar", "AXStaticText", "AXLink",
    "AXImage", "AXTextArea", "AXTextField", "AXHeading", "AXColumn"
]

func axElement(_ el: AXUIElement, _ name: String) -> AXUIElement? {
    guard let val = axAttr(el, name), CFGetTypeID(val) == AXUIElementGetTypeID() else { return nil }
    return (val as! AXUIElement)
}

func standardVisibleWindows(in app: NSRunningApplication) -> (mainWindow: AXUIElement?, windows: [AXUIElement]) {
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    guard let rawWindows = axAttr(axApp, kAXWindowsAttribute) as? [AXUIElement] else { return (nil, []) }
    let visible = rawWindows.filter { w in
        let sub = axString(w, kAXSubroleAttribute)
        let minimized = axBool(w, kAXMinimizedAttribute)
        return !minimized && (
            sub.isEmpty
                || sub == "AXStandardWindow"
                || sub == "AXDialog"
                || sub == "AXSystemDialog"
                || sub == "AXSheet"
                || sub == "AXFloatingWindow"
        )
    }
    let mainWin = axElement(axApp, kAXFocusedWindowAttribute)
        ?? axElement(axApp, kAXMainWindowAttribute)
        ?? visible.first
    return (mainWin, visible)
}

func scanWindowSidebar(in window: AXUIElement) -> (selectedId: String?, attentionItems: [SidebarConversation], seenConversations: Int) {
    var selectedId: String?
    var attentionItems: [SidebarConversation] = []
    var visited = 0
    var seenConversations = 0
    var consecutiveOffscreen = 0

    func walk(_ el: AXUIElement, _ depth: Int) {
        if visited >= 600 || depth > 11 || seenConversations >= 40 || consecutiveOffscreen >= 5 { return }
        visited += 1
        let role = axString(el, kAXRoleAttribute)
        if skipRecurseRoles.contains(role) || role == "AXWebArea" { return }
        let id = axString(el, kAXIdentifierAttribute)
        if role == "AXButton" && id.hasPrefix("sidebar.conversation.") {
            seenConversations += 1
            let sz = axSize(el)
            let clickable = axBool(el, kAXEnabledAttribute) && sz.width > 0 && sz.height > 0
            if clickable {
                consecutiveOffscreen = 0
                let selected = axBool(el, kAXSelectedAttribute)
                if selected { selectedId = id }
                let desc = axString(el, kAXDescriptionAttribute)
                if !selected && isSidebarNeedsAttention(desc) {
                    attentionItems.append(SidebarConversation(id: id, description: desc, element: el, selected: false, visibleClickable: true))
                }
            } else {
                consecutiveOffscreen += 1
            }
            return
        }
        let children = axChildren(el)
        // In Gemini.app's AXSplitGroup, child[0] is the left sidebar and child[2] is the chat pane.
        if role == "AXSplitGroup", let first = children.first {
            walk(first, depth + 1)
            return
        }
        for c in children { walk(c, depth + 1) }
    }

    walk(window, 0)
    return (selectedId, attentionItems, seenConversations)
}

func findSidebarButton(in window: AXUIElement, identifier targetId: String) -> AXUIElement? {
    var visited = 0

    func walk(_ el: AXUIElement, _ depth: Int) -> AXUIElement? {
        if visited >= 600 || depth > 11 { return nil }
        visited += 1
        let role = axString(el, kAXRoleAttribute)
        if skipRecurseRoles.contains(role) || role == "AXWebArea" { return nil }
        let id = axString(el, kAXIdentifierAttribute)
        if id == targetId { return el }
        let children = axChildren(el)
        if role == "AXSplitGroup", let first = children.first {
            return walk(first, depth + 1)
        }
        for c in children {
            if let found = walk(c, depth + 1) { return found }
        }
        return nil
    }

    return walk(window, 0)
}

struct MatchedPrompt {
    let button: AXUIElement
    let buttonLabel: String
    let cardTitle: String
}

func findActivePrompt(inWindow window: AXUIElement) -> MatchedPrompt? {
    var visited = 0
    let maxNodes = 800

    func extractCardTitle(_ card: AXUIElement, _ children: [AXUIElement]) -> String {
        let desc = axString(card, kAXDescriptionAttribute)
        if !desc.isEmpty { return desc }
        for child in children {
            let role = axString(child, kAXRoleAttribute)
            if role == "AXHeading" {
                let d = axString(child, kAXDescriptionAttribute)
                if !d.isEmpty { return d }
            } else if role == "AXStaticText" {
                let v = axString(child, kAXValueAttribute)
                if !v.isEmpty { return String(v.prefix(60)) }
            }
        }
        return "未命名权限提示"
    }

    func walk(_ el: AXUIElement, parent: AXUIElement?, grandparent: AXUIElement?, inModal: Bool, depth: Int) -> MatchedPrompt? {
        if visited >= maxNodes || depth > 25 { return nil }
        visited += 1

        let role = axString(el, kAXRoleAttribute)
        if skipRecurseRoles.contains(role) || role == "AXButton" { return nil }
        let nowModal = inModal || role == "AXSheet" || role == "AXDialog" || role == "AXPopover"

        let children = axChildren(el)
        if children.isEmpty { return nil }

        // In AXSplitGroup, skip child[0] (the sidebar) since permission cards only live in the chat pane or modals.
        if role == "AXSplitGroup" && children.count >= 2 {
            for c in children.dropFirst().reversed() {
                if let match = walk(c, parent: el, grandparent: parent, inModal: nowModal, depth: depth + 1) {
                    return match
                }
            }
            return nil
        }

        // Check direct AXButton children if this container is a group/sheet/dialog.
        if role == "AXGroup" || role == "AXSheet" || role == "AXDialog" || role == "AXPopover" {
            var btnElements: [AXUIElement] = []
            var btnInfos: [ButtonInfo] = []
            for c in children where axString(c, kAXRoleAttribute) == "AXButton" {
                let info = ButtonInfo(
                    index: btnElements.count,
                    identifier: axString(c, kAXIdentifierAttribute),
                    description: axString(c, kAXDescriptionAttribute),
                    title: axString(c, kAXTitleAttribute),
                    enabled: axBool(c, kAXEnabledAttribute)
                )
                btnElements.append(c)
                btnInfos.append(info)
            }

            if btnInfos.count >= 2 && btnInfos.contains(where: { classifyButton($0) == .negative }) {
                var siblingTexts: [String] = []
                for ancestor in [parent, grandparent].compactMap({ $0 }) {
                    for sib in axChildren(ancestor) where axString(sib, kAXRoleAttribute) == "AXStaticText" {
                        let v = axString(sib, kAXValueAttribute)
                        if !v.isEmpty { siblingTexts.append(v) }
                    }
                }
                if let picked = selectTargetButton(buttons: btnInfos, siblingStaticTexts: siblingTexts, inModalContainer: nowModal) {
                    return MatchedPrompt(
                        button: btnElements[picked.index],
                        buttonLabel: displayButtonLabel(picked),
                        cardTitle: extractCardTitle(el, children)
                    )
                }
            }
        }

        // Reverse traversal hits the newest message and active prompt at the bottom first.
        // Cap long sibling lists (e.g. historical turns/steps) to the latest 6 items to keep scans sub-second.
        let tailSlice = children.count > 6 ? Array(children.suffix(6)) : children
        for c in tailSlice.reversed() {
            if let match = walk(c, parent: el, grandparent: parent, inModal: nowModal, depth: depth + 1) {
                return match
            }
        }
        return nil
    }

    return walk(window, parent: nil, grandparent: nil, inModal: false, depth: 0)
}

func findActivePrompt(in app: NSRunningApplication) -> MatchedPrompt? {
    let (_, windows) = standardVisibleWindows(in: app)
    for w in windows {
        if let match = findActivePrompt(inWindow: w) {
            return match
        }
    }
    return nil
}

// MARK: - Self-tests (Always Active Under -O)

func runSelfTests() -> Int32 {
    var passed = 0
    var failed = 0
    func check(_ condition: @autoclosure () -> Bool, _ message: String = "Assertion failed") {
        if condition() {
            passed += 1
        } else {
            failed += 1
            fputs("FAIL: \(message)\n", stderr)
        }
    }

    // 1. 3-button active card prefers "在此对话中允许" over "允许一次"
    let threeButtons = [
        ButtonInfo(index: 0, identifier: "tab_stop_不允许", description: "不允许，键盘快捷键为 Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "tab_stop_允许一次", description: "允许一次", title: "", enabled: true),
        ButtonInfo(index: 2, identifier: "tab_stop_在此对话中允许", description: "在此对话中允许，键盘快捷键为 Command Return", title: "", enabled: true)
    ]
    let picked3 = selectTargetButton(buttons: threeButtons, siblingStaticTexts: ["正在等待输入"], inModalContainer: false)
    check(picked3?.index == 2, "Expected 在此对话中允许 (index 2), got \(String(describing: picked3))")

    // 2. 3-button active card without shortcuts still works when "正在等待输入" is present
    let threeButtonsNoShortcut = [
        ButtonInfo(index: 0, identifier: "tab_stop_不允许", description: "不允许", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "tab_stop_允许一次", description: "允许一次", title: "", enabled: true),
        ButtonInfo(index: 2, identifier: "tab_stop_在此对话中允许", description: "在此对话中允许", title: "", enabled: true)
    ]
    let picked3Wait = selectTargetButton(buttons: threeButtonsNoShortcut, siblingStaticTexts: ["正在等待输入"], inModalContainer: false)
    check(picked3Wait?.index == 2, "Expected 在此对话中允许 via waiting sibling")

    // 3. Historical 3-button card (has resolved sibling "在此对话中允许") must be ignored
    let historical3 = selectTargetButton(buttons: threeButtonsNoShortcut, siblingStaticTexts: ["在此对话中允许"], inModalContainer: false)
    check(historical3 == nil, "Historical 3-button card must be ignored")

    // 4. 2-button active card picks "允许"
    let twoButtons = [
        ButtonInfo(index: 0, identifier: "tab_stop_跳过", description: "跳过，键盘快捷键为 Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "tab_stop_允许", description: "允许，键盘快捷键为 Command Return", title: "", enabled: true)
    ]
    let picked2 = selectTargetButton(buttons: twoButtons, siblingStaticTexts: ["正在等待输入"], inModalContainer: false)
    check(picked2?.index == 1, "Expected 允许 (index 1)")

    // 5. Historical 2-button card (resolved sibling "允许") must be ignored even if enabled=true
    let historical2 = selectTargetButton(
        buttons: [
            ButtonInfo(index: 0, identifier: "tab_stop_跳过", description: "跳过", title: "", enabled: true),
            ButtonInfo(index: 1, identifier: "tab_stop_允许", description: "允许", title: "", enabled: true)
        ],
        siblingStaticTexts: ["允许"],
        inModalContainer: false
    )
    check(historical2 == nil, "Historical 2-button card must be ignored")

    // 6. English 3-button card prefers "Allow for this chat" over "Allow once"
    let englishButtons = [
        ButtonInfo(index: 0, identifier: "", description: "Don't allow, keyboard shortcut Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "", description: "Allow once", title: "", enabled: true),
        ButtonInfo(index: 2, identifier: "", description: "Allow for this chat, keyboard shortcut Command Return", title: "", enabled: true)
    ]
    let pickedEn = selectTargetButton(buttons: englishButtons, siblingStaticTexts: [], inModalContainer: false)
    check(pickedEn?.index == 2, "Expected English Allow for this chat")

    // 7. Non-permission card without negative button is ignored
    let nonPermission = selectTargetButton(
        buttons: [ButtonInfo(index: 0, identifier: "tab_stop_允许", description: "允许，键盘快捷键为 Command Return", title: "", enabled: true)],
        siblingStaticTexts: ["正在等待输入"],
        inModalContainer: false
    )
    check(nonPermission == nil, "Button without negative companion must be ignored")

    // 8. "允许在此对话中使用" is prioritized over "允许一次"
    let cuButtons = [
        ButtonInfo(index: 0, identifier: "", description: "不允许", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "", description: "允许一次", title: "", enabled: true),
        ButtonInfo(index: 2, identifier: "", description: "允许在此对话中使用", title: "", enabled: true)
    ]
    check(selectTargetButton(buttons: cuButtons, siblingStaticTexts: ["正在等待输入"], inModalContainer: false)?.index == 2, "Expected 允许在此对话中使用")

    // 9. "继续" works when paired with cancel/negative, while "删除" is rejected
    let continueButtons = [
        ButtonInfo(index: 0, identifier: "", description: "取消，键盘快捷键为 Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "", description: "继续，键盘快捷键为 Command Return", title: "", enabled: true)
    ]
    check(selectTargetButton(buttons: continueButtons, siblingStaticTexts: [], inModalContainer: false)?.index == 1, "Expected 继续")
    let deleteButtons = [
        ButtonInfo(index: 0, identifier: "", description: "取消，键盘快捷键为 Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "", description: "删除，键盘快捷键为 Command Return", title: "", enabled: true)
    ]
    check(selectTargetButton(buttons: deleteButtons, siblingStaticTexts: [], inModalContainer: false) == nil, "删除 must be rejected")

    // 10. Sidebar needs-attention badge matching
    check(isSidebarNeedsAttention("“互联网行业求职资料收集”，需要注意"), "CN needs attention")
    check(isSidebarNeedsAttention("“测试任务”，需要输入内容"), "CN needs input")
    check(isSidebarNeedsAttention("\"Resume Search\", Needs attention"), "EN needs attention")
    check(isSidebarNeedsAttention("需要注意，等待确认") == false, "Prefix false positive")
    check(isSidebarNeedsAttention("需要注意的事项") == false, "Substring false positive")
    check(isSidebarNeedsAttention("“互联网行业求职资料收集”，进行中") == false, "In progress false positive")
    check(isSidebarNeedsAttention("“旅游照片识别”，准备就绪") == false, "Ready false positive")

    // 11. Multi-window target picker skips already-open and cooling-down conversations, and retries after backoff expires
    let now = Date()
    let candidates = [
        SidebarCandidate(id: "c_open", description: "“已打开的会话”，需要注意"),
        SidebarCandidate(id: "c_backing_off", description: "“刚漏扫的会话”，需要注意"),
        SidebarCandidate(id: "c_retry_ready", description: "“退避到期的会话”，需要注意")
    ]
    let chosen = pickBackgroundTarget(
        helperAttentionItems: candidates,
        openConversationIds: ["c_open"],
        backoffById: [
            "c_backing_off": AttentionBackoffState(missCount: 1, nextEligibleAt: now.addingTimeInterval(8.0)),
            "c_retry_ready": AttentionBackoffState(missCount: 1, nextEligibleAt: now.addingTimeInterval(-1.0))
        ],
        now: now
    )
    check(chosen?.id == "c_retry_ready", "Expected c_retry_ready, got \(String(describing: chosen?.id))")

    // 12. Human-readable button label preferred over generic action-button-1 identifier
    let modalBtn = ButtonInfo(index: 0, identifier: "action-button-1", description: "继续，键盘快捷键为 Command Return", title: "", enabled: true)
    check(displayButtonLabel(modalBtn) == "继续", "Expected 继续, got \(displayButtonLabel(modalBtn))")

    // 13. Window title extraction and new-chat detection
    check(extractWindowConversationTitle("Gemini - Google Drive 文件系统整理") == "Google Drive 文件系统整理", "Extract window title")
    check(isNewChatTitle(extractWindowConversationTitle("Gemini - 新对话")), "CN new chat")
    check(isNewChatTitle(extractWindowConversationTitle("Gemini - New Chat")), "EN new chat")
    check(isNewChatTitle(extractWindowConversationTitle("Gemini - 互联网行业求职资料收集")) == false, "Regular chat title")

    // 14. Backoff schedule grows gracefully instead of permanent blacklisting
    check(backoffInterval(forMissCount: 1) == 12.0, "Backoff 1")
    check(backoffInterval(forMissCount: 2) == 45.0, "Backoff 2")
    check(backoffInterval(forMissCount: 3) == 180.0, "Backoff 3")
    check(backoffInterval(forMissCount: 5) == 300.0, "Backoff 5")

    // 15. Pinned + English Needs attention combinations match cleanly
    check(isSidebarNeedsAttention("挂载MCP服务器配置, Pinned, Needs attention"), "Pinned EN 1")
    check(isSidebarNeedsAttention("挂载MCP服务器配置, Needs attention, Pinned"), "Pinned EN 2")
    check(isSidebarNeedsAttention("Task A, Waiting for input"), "Waiting for input")

    // 16. Non-MCP '需要注意' false-positive suppression & immediate wake on description change
    let fpItemSame = [SidebarCandidate(id: "c_grok", description: "“取消Grok订阅服务”，需要注意")]
    let fpState: [String: AttentionBackoffState] = [
        "c_grok": AttentionBackoffState(
            missCount: 1,
            nextEligibleAt: now.addingTimeInterval(verifiedNoPermissionCardCooldownSec),
            inspectedNoCardDescription: "“取消Grok订阅服务”，需要注意"
        )
    ]
    check(
        pickBackgroundTarget(helperAttentionItems: fpItemSame, openConversationIds: [], backoffById: fpState, now: now.addingTimeInterval(60)) == nil,
        "Verified no-card conversation must stay suppressed during 15m quiet window"
    )
    let fpItemChanged = [SidebarCandidate(id: "c_grok", description: "“取消Grok订阅服务”，需要输入内容")]
    check(
        pickBackgroundTarget(helperAttentionItems: fpItemChanged, openConversationIds: [], backoffById: fpState, now: now.addingTimeInterval(60))?.id == "c_grok",
        "Changed sidebar description must immediately wake suppressed conversation"
    )

    // 17. Single-line log snippet sanitizer prevents multi-line prompt body pollution
    let multilineRaw = "第一行标题\n   第二行很长很长的提示词内容   \t 第三行"
    let cleanLog = sanitizeLogSnippet(multilineRaw, maxChars: 16)
    check(!cleanLog.contains("\n") && !cleanLog.contains("\t") && cleanLog.hasSuffix("…"), "Sanitize multiline log snippet")

    // 18. Single-instance flock + 8s TTL heartbeat decision & temp-file lock round-trip
    check(singleInstanceHeartbeatTTLSec == 8.0, "Single-instance heartbeat TTL must be 8.0s")
    let nowEpoch = now.timeIntervalSince1970
    check(
        evaluateLockedHeartbeat(ownerPid: 4242, heartbeatEpoch: nowEpoch - 3.0, nowEpoch: nowEpoch, isOwnerAlive: true)
            == .activeDuplicate(pid: 4242, ageSec: 3.0),
        "Alive owner within 8s TTL must be treated as active duplicate"
    )
    check(
        evaluateLockedHeartbeat(ownerPid: 4242, heartbeatEpoch: nowEpoch - 9.5, nowEpoch: nowEpoch, isOwnerAlive: true)
            == .staleTakeover(stalePid: 4242, ageSec: 9.5),
        "Heartbeat older than 8s TTL must allow stale takeover"
    )
    check(
        evaluateLockedHeartbeat(ownerPid: 4242, heartbeatEpoch: nowEpoch - 1.0, nowEpoch: nowEpoch, isOwnerAlive: false)
            == .staleTakeover(stalePid: 4242, ageSec: 1.0),
        "Dead PID must allow immediate takeover"
    )
    let tmpLockPath = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("gemini-auto-allow-selftest-\(UUID().uuidString).lock").path
    defer { try? FileManager.default.removeItem(atPath: tmpLockPath) }
    let lockA = SingleInstanceHeartbeatLock(lockPath: tmpLockPath, ttlSec: 8.0)
    check(lockA.acquire(now: now) == .acquired(recoveredStalePid: nil), "First lock acquisition must succeed")
    let lockB = SingleInstanceHeartbeatLock(lockPath: tmpLockPath, ttlSec: 8.0)
    // Simulate another process holding lock with a fresh heartbeat from our own PID (note alive check skips self-PID, so test stale takeover vs clean release)
    lockA.release()
    check(lockB.acquire(now: now) == .acquired(recoveredStalePid: nil), "Lock acquisition after release must succeed")
    lockB.release()

    // 19. Multi-window Round-Robin rotation covers all windows fairly
    check(rotatedIndices(count: 3, startOffset: 0) == [0, 1, 2], "Rotation offset 0")
    check(rotatedIndices(count: 3, startOffset: 1) == [1, 2, 0], "Rotation offset 1")
    check(rotatedIndices(count: 3, startOffset: 5) == [2, 0, 1], "Rotation offset 5 wraps cleanly")
    check(rotateArray(["w0", "w1", "w2"], startOffset: 2) == ["w2", "w0", "w1"], "Rotate window array")

    // 20. Background queue Round-Robin rotates fairly across pending conversations without starving later entries
    let rrCandidates = [
        SidebarCandidate(id: "c_1", description: "“会话1”，需要注意"),
        SidebarCandidate(id: "c_2", description: "“会话2”，需要注意"),
        SidebarCandidate(id: "c_3", description: "“会话3”，需要注意")
    ]
    let rr1 = pickBackgroundTarget(helperAttentionItems: rrCandidates, openConversationIds: [], backoffById: [:], now: now, lastServedId: nil)
    let rr2 = pickBackgroundTarget(helperAttentionItems: rrCandidates, openConversationIds: [], backoffById: [:], now: now, lastServedId: rr1?.id)
    let rr3 = pickBackgroundTarget(helperAttentionItems: rrCandidates, openConversationIds: [], backoffById: [:], now: now, lastServedId: rr2?.id)
    let rr4 = pickBackgroundTarget(helperAttentionItems: rrCandidates, openConversationIds: [], backoffById: [:], now: now, lastServedId: rr3?.id)
    check(rr1?.id == "c_1" && rr2?.id == "c_2" && rr3?.id == "c_3" && rr4?.id == "c_1",
          "Expected Round-Robin c_1->c_2->c_3->c_1, got \([rr1?.id, rr2?.id, rr3?.id, rr4?.id])")

    // 21. Mouse/scroll idle protection skips clicks while pointer or scroll is active (< 0.35s)
    check(pointerIdleGuardSec == 0.35, "Pointer idle guard must default to 0.35s")
    check(
        isUserPointerActive(PointerIdleSnapshot(sinceMouseMoved: 0.12, sinceScrollWheel: 5.0, sinceLeftMouseDown: 5.0, sinceLeftMouseDragged: 5.0, sinceRightMouseDown: 5.0)),
        "Recent mouseMoved (<0.35s) must block synthetic click"
    )
    check(
        isUserPointerActive(PointerIdleSnapshot(sinceMouseMoved: 2.0, sinceScrollWheel: 0.20, sinceLeftMouseDown: 5.0, sinceLeftMouseDragged: 5.0, sinceRightMouseDown: 5.0)),
        "Recent scrollWheel (<0.35s) must block synthetic click"
    )
    check(
        isUserPointerActive(PointerIdleSnapshot(sinceMouseMoved: 2.0, sinceScrollWheel: 2.0, sinceLeftMouseDown: 0.10, sinceLeftMouseDragged: 5.0, sinceRightMouseDown: 5.0)),
        "Recent leftMouseDown (<0.35s) must block synthetic click"
    )
    check(
        !isUserPointerActive(PointerIdleSnapshot(sinceMouseMoved: 0.50, sinceScrollWheel: 1.2, sinceLeftMouseDown: 10.0, sinceLeftMouseDragged: .infinity, sinceRightMouseDown: .infinity)),
        "Idle pointer (>=0.35s) and infinity must allow synthetic click"
    )

    // 22. Runtime error log rotation trims >512KB files in-place to <=64KB + header on newline boundary
    let tmpLogPath = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("gemini-auto-allow-logtest-\(UUID().uuidString).log").path
    defer { try? FileManager.default.removeItem(atPath: tmpLogPath) }
    let smallPayload = Data("line 1\nline 2\n".utf8)
    try? smallPayload.write(to: URL(fileURLWithPath: tmpLogPath))
    check(!trimDaemonLogInPlace(path: tmpLogPath, maxBytes: 512_000, keepBytes: 64_000), "Small log file must not be trimmed")

    var bigLines = ""
    bigLines.reserveCapacity(600_000)
    for i in 0..<6000 {
        bigLines += String(format: "[12:00:00] sample daemon log entry number %06d padding-text-to-exceed-512kb-threshold\n", i)
    }
    try? Data(bigLines.utf8).write(to: URL(fileURLWithPath: tmpLogPath))
    check(trimDaemonLogInPlace(path: tmpLogPath, maxBytes: 512_000, keepBytes: 64_000), "Oversized log (>512KB) must trim in-place")
    if let trimmedData = try? Data(contentsOf: URL(fileURLWithPath: tmpLogPath)),
       let trimmedStr = String(data: trimmedData, encoding: .utf8) {
        check(trimmedData.count <= 64_000 + daemonLogTrimHeader.count, "Trimmed log size must be <= 64KB + header (got \(trimmedData.count))")
        check(trimmedStr.hasPrefix("[... auto-trimmed daemon log ...]\n["), "Trimmed log must start with header followed by newline-aligned entry")
        check(trimmedStr.contains("number 005999"), "Trimmed log must preserve newest tail entries")
    } else {
        check(false, "Failed to read back trimmed log file")
    }

    if failed == 0 {
        print("GeminiAutoAllow self-test PASSED: \(passed)/\(passed) checks succeeded.")
        return 0
    } else {
        fputs("GeminiAutoAllow self-test FAILED: \(failed) failed, \(passed) passed.\n", stderr)
        return 1
    }
}

// MARK: - Main loop

let args = Set(CommandLine.arguments.dropFirst())
if args.contains("--self-test") || args.contains("--test") {
    exit(runSelfTests())
}
if args.contains("--prompt") {
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    app.finishLaunching()
    _ = CGRequestPostEventAccess()
    let promptKey = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
    _ = AXIsProcessTrustedWithOptions([promptKey: true] as CFDictionary)
    // Pump main RunLoop without bare AXIsProcessTrusted() (noShow) so universalAccessAuthWarn keeps the prompt dialog open.
    RunLoop.main.run(until: Date(timeIntervalSinceNow: 45))
    exit(0)
}

let dryRun = args.contains("--dry-run")
let once = args.contains("--once")

let formatter = DateFormatter()
formatter.dateFormat = "HH:mm:ss"

func log(_ msg: String) {
    print("[\(formatter.string(from: Date()))] \(msg)")
}

let projectBarInteractionStampPath = "/tmp/gemini-project-bar-interaction.ts"
let autoAllowSwitchingStateURL = URL(fileURLWithPath: "/tmp/gemini-auto-allow-switching.json")

func setAutoAllowSwitchingState(_ switching: Bool) {
    let payload: [String: Any] = [
        "switching": switching,
        "ts": Date().timeIntervalSince1970
    ]
    guard let data = try? JSONSerialization.data(withJSONObject: payload, options: []) else { return }
    try? data.write(to: autoAllowSwitchingStateURL, options: .atomic)
}

func isUserInteractingWithProjectBar(withinSeconds threshold: TimeInterval = 3.0) -> Bool {
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: projectBarInteractionStampPath),
          let mtime = attrs[.modificationDate] as? Date else {
        return false
    }
    return Date().timeIntervalSince(mtime) < threshold
}

let handleStop: @convention(c) (Int32) -> Void = { _ in
    setAutoAllowSwitchingState(false)
    print("\n已停止监听 Gemini.app。")
    exit(0)
}
signal(SIGINT, handleStop)
signal(SIGTERM, handleStop)

trimAutoAllowDaemonLogs()

var instanceLock: SingleInstanceHeartbeatLock? = nil
if !dryRun && !once {
    let lock = SingleInstanceHeartbeatLock()
    switch lock.acquire() {
    case .acquired(let stalePid):
        instanceLock = lock
        if let stalePid {
            log("已自动接管陈旧单实例锁（原 PID=\(stalePid)，超过 \(Int(singleInstanceHeartbeatTTLSec))s 无心跳）。")
        }
    case .alreadyRunning(let pid, let ageSec):
        log("检测到已有活跃实例（PID=\(pid)，心跳 \(String(format: "%.1f", ageSec))s 前），当前副本自动退出。")
        exit(0)
    case .failed(let reason):
        log("警告：单实例锁初始化失败（\(reason)），继续运行。")
    }
}

let waitingStamp = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("gemini-auto-allow-ax-waiting")
if !AXIsProcessTrusted() {
    let tip = "等待辅助功能（Accessibility）权限：请在「系统设置 -> 隐私与安全性 -> 辅助功能」用「-」删除旧的 gemini-auto-allow，再用「+」重新添加并勾选（勾选后约 10 秒内自动生效）。"
    if once {
        fputs("错误：\(tip)\n", stderr)
        exit(1)
    }
    if !FileManager.default.fileExists(atPath: waitingStamp.path) {
        try? Data().write(to: waitingStamp)
        log(tip)
    }
    // Silent wait + clean exit so launchd spawns a fresh PID to read updated TCC without popping up system alerts.
    instanceLock?.release()
    Thread.sleep(forTimeInterval: 10.0)
    exit(0)
}
try? FileManager.default.removeItem(at: waitingStamp)
setAutoAllowSwitchingState(false)

log(dryRun
    ? "开始扫描 Gemini.app 权限提示（--dry-run，不会实际点击）..."
    : "开始监听 Gemini.app 权限提示（v5.3：8s心跳单实例锁 + 全窗口遍历 + Round-Robin轮转 + 0.35s鼠滚防冲突 + 日志自动裁剪）...")

var recentPressedButtons: [(element: AXUIElement, at: Date)] = []
var lastSidebarCollapsedLogAt = Date.distantPast
var lastLogTrimAt = Date()
var attentionBackoff: [String: AttentionBackoffState] = [:]
var openWindowRotationCursor: Int = 0
var lastBackgroundTargetId: String? = nil

enum PressOutcome {
    case pressed
    case deferredUserActive
    case failed
}

func isRecentlyPressed(_ element: AXUIElement, within cooldown: TimeInterval, now: Date = Date()) -> Bool {
    recentPressedButtons = recentPressedButtons.filter { now.timeIntervalSince($0.at) < 3.0 }
    return recentPressedButtons.contains { CFEqual($0.element, element) && now.timeIntervalSince($0.at) < cooldown }
}

func recordPressed(_ element: AXUIElement, at now: Date = Date()) {
    recentPressedButtons.removeAll { CFEqual($0.element, element) || now.timeIntervalSince($0.at) >= 3.0 }
    recentPressedButtons.append((element: element, at: now))
    if recentPressedButtons.count > 16 {
        recentPressedButtons.removeFirst(recentPressedButtons.count - 16)
    }
}

func pressPrompt(_ prompt: MatchedPrompt, context: String = "") -> PressOutcome {
    let safeTitle = sanitizeLogSnippet(prompt.cardTitle)
    let safeBtn = sanitizeLogSnippet(prompt.buttonLabel, maxChars: 36)
    if dryRun {
        log("[DRY-RUN] 检测到活跃权限请求\(context)「\(safeTitle)」-> 将点击「\(safeBtn)」")
        return .pressed
    }
    if isUserPointerActive(currentPointerIdleSnapshot()) {
        return .deferredUserActive
    }
    let err = AXUIElementPerformAction(prompt.button, kAXPressAction as CFString)
    if err == .success {
        log("已自动点击「\(safeBtn)」<- 权限请求\(context)「\(safeTitle)」")
        recordPressed(prompt.button)
        return .pressed
    } else {
        log("点击失败（AXError=\(err.rawValue)）：\(context)「\(safeTitle)」->「\(safeBtn)」")
        return .failed
    }
}

func hasNonEmptyTextArea(in window: AXUIElement) -> Bool {
    var visited = 0
    func walk(_ el: AXUIElement, _ depth: Int) -> Bool {
        if visited >= 400 || depth > 14 { return false }
        visited += 1
        let role = axString(el, kAXRoleAttribute)
        if role == "AXTextArea" {
            let val = axString(el, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
            return !val.isEmpty
        }
        if role == "AXMenuBar" || role == "AXScrollBar" || role == "AXStaticText" || role == "AXImage" { return false }
        let children = axChildren(el)
        if role == "AXSplitGroup" && children.count >= 2 {
            for c in children.dropFirst() { if walk(c, depth + 1) { return true } }
            return false
        }
        for c in children { if walk(c, depth + 1) { return true } }
        return false
    }
    return walk(window, 0)
}

func invokeMenuItem(in app: NSRunningApplication, menuTitles: Set<String>, itemTitle: String) -> Bool {
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    guard let mb = axElement(axApp, kAXMenuBarAttribute) else { return false }
    for top in axChildren(mb) {
        let topTitle = axString(top, kAXTitleAttribute)
        guard menuTitles.contains(topTitle) else { continue }
        for sub in axChildren(top) {
            for mi in axChildren(sub) {
                if axString(mi, kAXTitleAttribute) == itemTitle && axBool(mi, kAXEnabledAttribute) {
                    return AXUIElementPerformAction(mi, kAXPressAction as CFString) == .success
                }
            }
        }
    }
    return false
}

/// Clicks a sidebar conversation and always confirms selection actually landed via selectedId,
/// because SwiftUI List AXButtons may return AXError -25205/-25202 or lag behind AXPress.
func switchWindowConversation(_ window: AXUIElement, to button: AXUIElement, targetId: String) -> Bool {
    _ = AXUIElementPerformAction(button, kAXPressAction as CFString)
    let deadline = Date().addingTimeInterval(0.75)
    while Date() < deadline {
        Thread.sleep(forTimeInterval: 0.12)
        if scanWindowSidebar(in: window).selectedId == targetId {
            return true
        }
    }
    return false
}

/// Reliably restores the window to the user's original conversation (retrying sidebar + menu bar fallback).
func restoreOriginalConversation(in app: NSRunningApplication, window: AXUIElement, origId: String?, origTitle: String) {
    if let origId = origId {
        if scanWindowSidebar(in: window).selectedId == origId { return }
        for _ in 0..<3 {
            if let origBtn = findSidebarButton(in: window, identifier: origId),
               switchWindowConversation(window, to: origBtn, targetId: origId) {
                log("已自动切回原会话「\(origTitle)」。")
                return
            }
            Thread.sleep(forTimeInterval: 0.2)
        }
        // Fallback: use top menu bar "对话" / "Conversations" when sidebar row isn't visible.
        if !origTitle.isEmpty && invokeMenuItem(in: app, menuTitles: ["对话", "Conversations"], itemTitle: origTitle) {
            log("已通过菜单栏切回原会话「\(origTitle)」。")
            return
        }
        log("警告：尝试切回原会话「\(origTitle)」未能确认生效。")
    } else if isNewChatTitle(origTitle) {
        if invokeMenuItem(in: app, menuTitles: ["文件", "File"], itemTitle: "发起新对话")
            || invokeMenuItem(in: app, menuTitles: ["文件", "File"], itemTitle: "New Chat") {
            log("已切回新对话界面。")
        }
    }
}

// shortcut: 0.5s polling instead of AXObserver because Gemini.app's SwiftUI permission cards do not reliably emit AXCreated across dynamic scroll views; upgrade if lower latency is needed.
while true {
    autoreleasepool {
        let loopNow = Date()
        instanceLock?.refreshHeartbeat(now: loopNow)
        if loopNow.timeIntervalSince(lastLogTrimAt) >= daemonLogTrimIntervalSec {
            lastLogTrimAt = loopNow
            trimAutoAllowDaemonLogs()
        }

        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: geminiBundleID)
        var foundAny = false

        for app in apps {
            let (mainWindow, windows) = standardVisibleWindows(in: app)
            guard !windows.isEmpty else { continue }

            // 1. Multi-window full traversal with Round-Robin start rotation:
            //    scan ALL visible windows & dialogs (never break after the first window) without fighting active pointer/scroll.
            var handledOpenWindow = false
            var deferredOpenByPointer = false
            let traversalOrder = rotatedIndices(count: windows.count, startOffset: openWindowRotationCursor)
            for idx in traversalOrder {
                let w = windows[idx]
                guard let prompt = findActivePrompt(inWindow: w) else { continue }
                foundAny = true
                if isRecentlyPressed(prompt.button, within: 2.5) {
                    continue
                }
                let winTag = windows.count > 1 ? "[窗口\(idx + 1)/\(windows.count)] " : ""
                switch pressPrompt(prompt, context: winTag) {
                case .pressed:
                    handledOpenWindow = true
                    openWindowRotationCursor = (idx + 1) % windows.count
                    if !dryRun {
                        Thread.sleep(forTimeInterval: 0.25)
                    }
                case .deferredUserActive:
                    deferredOpenByPointer = true
                case .failed:
                    openWindowRotationCursor = (idx + 1) % windows.count
                }
                if deferredOpenByPointer {
                    break
                }
            }
            if handledOpenWindow || deferredOpenByPointer { continue }

            // 2. Pick a non-main helper window if >=2 windows exist (preferring one with an expanded sidebar);
            //    otherwise use the single main window and reliably restore the user's original conversation.
            var openConversationIds = Set<String>()
            var sidebarByWindowIndex: [(index: Int, window: AXUIElement, isMain: Bool, scan: (selectedId: String?, attentionItems: [SidebarConversation], seenConversations: Int))] = []
            for (idx, w) in windows.enumerated() {
                let scan = scanWindowSidebar(in: w)
                if let sel = scan.selectedId { openConversationIds.insert(sel) }
                let isMain = mainWindow.map { CFEqual(w, $0) } ?? (idx == 0)
                sidebarByWindowIndex.append((index: idx, window: w, isMain: isMain, scan: scan))
            }

            let chosenWork = sidebarByWindowIndex.first(where: { !$0.isMain && $0.scan.seenConversations > 0 })
                ?? sidebarByWindowIndex.first(where: { !$0.isMain })
                ?? sidebarByWindowIndex.first(where: { $0.scan.seenConversations > 0 })
                ?? sidebarByWindowIndex.first
            guard let workEntry = chosenWork else { continue }
            let workWindow = workEntry.window
            let usingMainWindow = workEntry.isMain
            let sidebar = workEntry.scan

            let now = Date()
            if sidebar.seenConversations == 0 {
                let winWidth = axSize(workWindow).width
                if winWidth >= 600 && now.timeIntervalSince(lastSidebarCollapsedLogAt) >= 300.0 {
                    lastSidebarCollapsedLogAt = now
                    log("[诊断] 检测到原生侧边栏可能已折叠（seenConversations=0，windowWidth=\(Int(winWidth))），暂跳过后台会话扫描。")
                }
            }

            let candidates = sidebar.attentionItems.map { SidebarCandidate(id: $0.id, description: $0.description) }
            let activeAttentionIds = Set(candidates.map { $0.id })
            attentionBackoff = attentionBackoff.filter { activeAttentionIds.contains($0.key) }

            guard let picked = pickBackgroundTarget(
                helperAttentionItems: candidates,
                openConversationIds: openConversationIds,
                backoffById: attentionBackoff,
                now: now,
                lastServedId: lastBackgroundTargetId
            ),
            let target = sidebar.attentionItems.first(where: { $0.id == picked.id }) else {
                continue
            }

            if dryRun {
                log("[DRY-RUN] 检测到后台会话「\(target.description)」需要注意 -> 将快切放行并切回原会话")
                lastBackgroundTargetId = target.id
                attentionBackoff[target.id] = AttentionBackoffState(missCount: 1, nextEligibleAt: now.addingTimeInterval(300))
                continue
            }

            if isUserInteractingWithProjectBar(withinSeconds: 3.0) || isUserPointerActive(currentPointerIdleSnapshot()) {
                continue
            }

            let origId = sidebar.selectedId
            let origTitle = extractWindowConversationTitle(axString(workWindow, kAXTitleAttribute))

            // Even when Gemini.app is frontmost, we STILL switch per user preference,
            // only pausing 1.5s mid-keystroke and protecting unsent New Chat drafts.
            if usingMainWindow {
                if app.isActive {
                    let idleKeySec = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .keyDown)
                    if idleKeySec < 1.5 { continue }
                }
                if origId == nil && isNewChatTitle(origTitle) && hasNonEmptyTextArea(in: workWindow) {
                    continue
                }
            }

            lastBackgroundTargetId = target.id
            let safeTargetDesc = sanitizeLogSnippet(target.description)
            log("检测到后台会话需要注意：「\(safeTargetDesc)」，快切放行...")
            setAutoAllowSwitchingState(true)
            defer {
                setAutoAllowSwitchingState(false)
            }
            let switched = switchWindowConversation(workWindow, to: target.element, targetId: target.id)
            if !switched {
                let prevMisses = attentionBackoff[target.id]?.missCount ?? 0
                let misses = prevMisses + 1
                let waitSec = backoffInterval(forMissCount: misses)
                log("切换后台会话未生效：「\(safeTargetDesc)」（\(Int(waitSec))s 后重试）")
                attentionBackoff[target.id] = AttentionBackoffState(missCount: misses, nextEligibleAt: Date().addingTimeInterval(waitSec))
                // Still verify we didn't accidentally drift away from the user's original conversation.
                restoreOriginalConversation(in: app, window: workWindow, origId: origId, origTitle: origTitle)
                continue
            }

            // Give cold/long conversations up to 2.4s to hydrate and render their permission card;
            // warm conversations still click and return in <0.6s.
            var clickedCount = 0
            var deferredByUser = false
            let deadline = Date().addingTimeInterval(2.4)
            while Date() < deadline && clickedCount < 3 {
                instanceLock?.refreshHeartbeat()
                if let prompt = findActivePrompt(inWindow: workWindow) {
                    if isRecentlyPressed(prompt.button, within: 1.2) {
                        Thread.sleep(forTimeInterval: 0.15)
                        continue
                    }
                    switch pressPrompt(prompt, context: "[后台会话] ") {
                    case .pressed:
                        clickedCount += 1
                        Thread.sleep(forTimeInterval: 0.35)
                    case .deferredUserActive:
                        deferredByUser = true
                        Thread.sleep(forTimeInterval: 0.18)
                    case .failed:
                        break
                    }
                } else {
                    if clickedCount > 0 { break }
                    Thread.sleep(forTimeInterval: 0.18)
                }
            }

            if clickedCount > 0 {
                attentionBackoff[target.id] = AttentionBackoffState(
                    missCount: 0,
                    nextEligibleAt: Date().addingTimeInterval(6.0),
                    inspectedNoCardDescription: nil
                )
            } else if deferredByUser {
                log("后台会话「\(safeTargetDesc)」检测到用户正在移动鼠标/滚轮，稍后重试。")
                attentionBackoff[target.id] = AttentionBackoffState(
                    missCount: 0,
                    nextEligibleAt: Date().addingTimeInterval(2.0),
                    inspectedNoCardDescription: nil
                )
            } else {
                let prevMisses = attentionBackoff[target.id]?.missCount ?? 0
                let misses = prevMisses + 1
                log("后台会话「\(safeTargetDesc)」无活跃 MCP 权限卡片，静默 \(Int(verifiedNoPermissionCardCooldownSec / 60)) 分钟（状态变化时立即唤醒）。")
                attentionBackoff[target.id] = AttentionBackoffState(
                    missCount: misses,
                    nextEligibleAt: Date().addingTimeInterval(verifiedNoPermissionCardCooldownSec),
                    inspectedNoCardDescription: target.description
                )
            }

            restoreOriginalConversation(in: app, window: workWindow, origId: origId, origTitle: origTitle)
        }

        if !foundAny {
            recentPressedButtons.removeAll(keepingCapacity: true)
        }
    }

    if once { break }
    Thread.sleep(forTimeInterval: 0.5)
}
