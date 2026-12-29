@preconcurrency import ApplicationServices
import Carbon.HIToolbox
import Cocoa
import Combine
import Darwin
import Foundation
import SwiftUI

// MARK: - Constants & Layout Geometry (Pure, Unit-Testable)

enum OverlayConstants {
    static let geminiBundleID = "com.google.GeminiMacOS"
    static let geminiBundleIDLower = "com.google.geminimacos"
    static let pendingNewChatConvId = "__pending_new_chat__"
    static let defaultBaseURL = "http://127.0.0.1:8789"
    static let dashboardURLString = "http://127.0.0.1:8789/dashboard"
    static let defaultTokenRelPath = "Library/Application Support/fast-host-mcp/overlay_token"
    static let launchAgentLabel = "com.sakura.gemini-project-bar"

    static let minWindowWidth: CGFloat = 500
    static let minWindowHeight: CGFloat = 300

    // Flush Docked Left Sidebar Geometry (pixel-aligned to Gemini.app AXToolbar & AXSplitter)
    static let defaultTopInset: CGFloat = 52
    static let sidebarLeftInset: CGFloat = 0
    static let sidebarMinWidth: CGFloat = 120
    static let sidebarDefaultWidth: CGFloat = 260
    static let sidebarMaxWidthFraction: CGFloat = 0.65
    static let sidebarSplitterTrim: CGFloat = 2
    static let sidebarMinNativeWidth: CGFloat = 100
    static let sidebarMinHeight: CGFloat = 200

    // Non-colliding Collapsed "Native Peek" Pill Geometry (empty whitespace across from Gemini wordmark)
    static let collapsedPillWidth: CGFloat = 96
    static let collapsedPillHeight: CGFloat = 22
    static let collapsedPillRightOffset: CGFloat = 108
    static let collapsedPillTopOffset: CGFloat = 53

    // UserDefaults Keys
    static let lastNativeSidebarWidthKey = "gemini_project_bar.v2.last_native_sidebar_width"
    static let expandedProjectSlugsKey = "gemini_project_bar.v2.expanded_project_slugs"
    static let hasSavedExpandedStateKey = "gemini_project_bar.v2.has_saved_expanded_state"
    static let inboxExpandedKey = "gemini_project_bar.v2.inbox_expanded"
    static let hasSavedInboxStateKey = "gemini_project_bar.v2.has_saved_inbox_state"

    // Bounded cache limits
    static let maxCacheEntries = 256

    // Standalone chat RPC pre-clear fallback delay (800ms so ~2ms localhost RPC always finishes clearing __pending_new_chat__ before googlegemini://newchat opens)
    static let prepareStandaloneChatFallbackDelayMs: Int = 800
    static let prepareStandaloneChatFallbackDelayNs: UInt64 = 800_000_000

    // Startup & periodic daemon log rotation cap (>512KB -> tail 64KB every 600s, aligned with server.py)
    static let daemonLogMaxBytes: UInt64 = 512_000
    static let daemonLogKeepBytes: Int = 64_000
    static let daemonLogTrimIntervalSec: TimeInterval = 600
}

/// Computes the active Swarm count from `state.busyConvIds`.
/// Returns `0` when idle or in solo mode (`<= 1` unique non-empty busy conversation),
/// and returns `N >= 2` only when multiple concurrent conversations are active.
func computeActiveSwarmCount(busyConvIds: [String]) -> Int {
    var unique = Set<String>()
    for raw in busyConvIds {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            unique.insert(trimmed)
        }
    }
    return unique.count > 1 ? unique.count : 0
}

/// Formats the bottom utility strip Swarm indicator text; returns `nil` in solo/idle mode (`<= 1`).
func formatActiveSwarmBadgeText(count: Int, compact: Bool = false) -> String? {
    guard count > 1 else { return nil }
    return compact ? "\(count)" : "Swarm · \(count)"
}

private let overlayLogTrimHeader = Data("[... auto-trimmed daemon log ...]\n".utf8)

func resolveOverlayRegularFilePath(forFD fd: Int32) -> String? {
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

/// Lightweight startup log-file trim guard (>512KB -> tail 64KB on newline boundary).
@discardableResult
func trimOverlayLogInPlace(
    path: String,
    maxBytes: UInt64 = OverlayConstants.daemonLogMaxBytes,
    keepBytes: Int = OverlayConstants.daemonLogKeepBytes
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
    trimmed.reserveCapacity(overlayLogTrimHeader.count + tail.count)
    trimmed.append(overlayLogTrimHeader)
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

func trimOverlayStartupLogs() {
    var paths: [String] = []
    if let envLog = ProcessInfo.processInfo.environment["FAST_HOST_OVERLAY_LOG"], !envLog.isEmpty {
        paths.append(envLog)
    }
    if let errPath = resolveOverlayRegularFilePath(forFD: STDERR_FILENO) {
        paths.append(errPath)
    }
    if let outPath = resolveOverlayRegularFilePath(forFD: STDOUT_FILENO) {
        paths.append(outPath)
    }
    paths.append("/tmp/gemini-project-bar.log")

    var seen = Set<String>()
    for p in paths where seen.insert(p).inserted {
        _ = trimOverlayLogInPlace(path: p)
    }
}

struct DockLayoutResult: Equatable, Sendable {
    let frame: CGRect
    let axTop: CGFloat
    let effectiveNativeWidth: CGFloat
    let topInset: CGFloat
}

enum PanelPresentationMode: Equatable, Sendable {
    case hidden
    case floating
    case dockedNormalAbove(CGWindowID)
}

/// Pure corner radius helper matching Gemini.app's window geometry:
/// - Fullscreen: 0pt
/// - macOS 26+: 20pt continuous squircle
/// - macOS 15 and earlier: 10pt continuous squircle
func computeSidebarBottomLeadingCornerRadius(
    isFullScreen: Bool,
    osMajorVersion: Int = ProcessInfo.processInfo.operatingSystemVersion.majorVersion
) -> CGFloat {
    if isFullScreen { return 0 }
    return osMajorVersion >= 26 ? 20 : 10
}

/// Resolves the effective native Gemini sidebar width with priority:
/// 1. `splitterX - winRect.minX` (when valid > 100 and reasonable for window width)
/// 2. `nativeSidebarWidth` (when valid > 100 and reasonable)
/// 3. Persisted `UserDefaults` width (when > 100)
/// 4. Fallback `260.0`
func resolveEffectiveNativeSidebarWidth(
    windowMinX: CGFloat,
    windowWidth: CGFloat,
    splitterX: CGFloat?,
    nativeSidebarWidth: CGFloat?,
    persistedSidebarWidth: CGFloat?,
    defaultWidth: CGFloat = OverlayConstants.sidebarDefaultWidth
) -> CGFloat {
    let maxReasonable = max(
        OverlayConstants.sidebarMinWidth,
        floor(windowWidth * OverlayConstants.sidebarMaxWidthFraction)
    ) + 40

    if let sx = splitterX, sx > 0 {
        let fromSplitter = sx - windowMinX
        if fromSplitter > OverlayConstants.sidebarMinNativeWidth && fromSplitter <= maxReasonable {
            return fromSplitter
        }
    }
    if let sw = nativeSidebarWidth, sw > OverlayConstants.sidebarMinNativeWidth && sw <= maxReasonable {
        return sw
    }
    if let pw = persistedSidebarWidth, pw > OverlayConstants.sidebarMinNativeWidth {
        return pw
    }
    return defaultWidth
}

/// Pure z-order & visibility state machine eliminating click flicker and cross-Space ghosting:
/// - Requires a valid onscreen `geminiCGWindowID` (prevents cross-Space ghosting when AX succeeds off-Space).
/// - When `isShowingOpenPanel` is true, drops panel to `.dockedNormalAbove` so it never floats over other apps.
/// - While Gemini.app is frontmost (or user is typing in our panel), stays at `.floating` (layer 3)
///   so clicking anywhere in Gemini.app NEVER drops our sidebar behind Gemini for even 1 frame.
/// - When another app activates, drops to `.normal` (layer 0) ordered strictly above Gemini's CGWindowID.
/// - Hides completely whenever Gemini's native sidebar is collapsed, minimized, or offscreen.
func resolvePanelPresentation(
    userManuallyHidden: Bool,
    hasValidWindowRect: Bool,
    geminiCGWindowID: CGWindowID?,
    isGeminiFront: Bool,
    isPanelTemporarilyKey: Bool,
    nativeSidebarOpen: Bool,
    geminiMinimized: Bool,
    isShowingOpenPanel: Bool = false
) -> PanelPresentationMode {
    guard !userManuallyHidden, !geminiMinimized, nativeSidebarOpen, hasValidWindowRect else {
        return .hidden
    }
    guard let winID = geminiCGWindowID else {
        return .hidden
    }
    if isShowingOpenPanel {
        return .dockedNormalAbove(winID)
    }
    if isGeminiFront || isPanelTemporarilyKey {
        return .floating
    }
    return .dockedNormalAbove(winID)
}

private final class BarDiagLoggerState: @unchecked Sendable {
    let lock = NSLock()
    var lastLogByKey: [String: TimeInterval] = [:]
    let formatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()
}

private let barDiagLoggerState = BarDiagLoggerState()

func logBarDiag(_ msg: String, key: String? = nil, minInterval: TimeInterval = 5.0) {
    let now = Date().timeIntervalSinceReferenceDate
    let throttleKey = key ?? msg
    barDiagLoggerState.lock.lock()
    if let prev = barDiagLoggerState.lastLogByKey[throttleKey], (now - prev) < minInterval {
        barDiagLoggerState.lock.unlock()
        return
    }
    barDiagLoggerState.lastLogByKey[throttleKey] = now
    if barDiagLoggerState.lastLogByKey.count > OverlayConstants.maxCacheEntries {
        barDiagLoggerState.lastLogByKey.removeAll(keepingCapacity: true)
    }
    let ts = barDiagLoggerState.formatter.string(from: Date())
    barDiagLoggerState.lock.unlock()
    if let data = "[\(ts)] [GeminiProjectBar] \(msg)\n".data(using: .utf8) {
        FileHandle.standardError.write(data)
    }
}

/// Authoritative CG/AX top-origin display height (multi-monitor safe even when external monitor is rearranged).
func primaryCGScreenHeight() -> CGFloat {
    let cgH = CGDisplayBounds(CGMainDisplayID()).height
    if cgH > 0 { return cgH }
    return NSScreen.screens.first(where: { $0.frame.origin == .zero })?.frame.height
        ?? NSScreen.main?.frame.height
        ?? 900
}

/// Detects active background fast-switch by gemini-auto-allow (< 4.5s mtime) so sidebar freezes title thrashing.
func isGeminiAutoAllowSwitching(
    lockPath: String = "/tmp/gemini-auto-allow-switching.json",
    maxAge: TimeInterval = 4.5,
    now: Date = Date()
) -> Bool {
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: lockPath),
          let mtime = attrs[.modificationDate] as? Date else {
        return false
    }
    let age = now.timeIntervalSince(mtime)
    guard age <= maxAge && age >= -1.0,
          let data = try? Data(contentsOf: URL(fileURLWithPath: lockPath)),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let switching = obj["switching"] as? Bool else {
        return false
    }
    return switching
}

/// Converts a top-down AX/CG rectangle to bottom-up AppKit screen coordinates.
func axRectToAppKit(axRect: CGRect, primaryScreenHeight: CGFloat? = nil) -> CGRect {
    let resolvedH = primaryScreenHeight ?? primaryCGScreenHeight()
    let appKitY = resolvedH - (axRect.origin.y + axRect.size.height)
    return CGRect(x: axRect.origin.x, y: appKitY, width: axRect.size.width, height: axRect.size.height)
}

/// Computes the pixel-exact AppKit frame for the flush-docked v2 sidebar (expanded)
/// or the non-colliding top-right "Native Peek" capsule (collapsed).
///
/// Expanded guarantees:
/// - `topInset = max(contentTopOffset ?? 52.0, 52.0)` (100% flush below Gemini's 52pt `AXToolbar`, clearing `🔍` & `[|]`).
/// - `axX = winRect.minX` (`0pt` left gap — flush with Gemini window left edge).
/// - `axY = winRect.minY + topInset`.
/// - `axWidth = clamp(floor(effectiveNativeW - 2.0), min: 120, max: floor(winRect.width * 0.65))`
///   (covers native sidebar & scrollbar while leaving an invisible 6pt native `AXSplitter` drag zone and never overflowing!).
/// - `axHeight = max(200, winRect.height - topInset)`, clamped ONLY to `targetScreen.frame.minY` (never clips `"账号和设置"`!).
///
/// Collapsed Native-Peek capsule guarantees:
/// - `96×22` capsule at `relX = effectiveNativeW - 108` (clamped `>= 8`), `relY = max(53, topInset + 1)`.
func computeDockedPanelFrame(
    geminiWindowAXRect winRect: CGRect,
    primaryScreenHeight: CGFloat,
    sidebarVisible: Bool,
    contentTopOffset: CGFloat? = nil,
    splitterX: CGFloat? = nil,
    nativeSidebarWidth: CGFloat? = nil,
    persistedSidebarWidth: CGFloat? = nil,
    targetScreenFrameAppKitRect: CGRect? = nil
) -> DockLayoutResult {
    let topInset = max(contentTopOffset ?? OverlayConstants.defaultTopInset, OverlayConstants.defaultTopInset)
    let effectiveNativeW = resolveEffectiveNativeSidebarWidth(
        windowMinX: winRect.minX,
        windowWidth: winRect.width,
        splitterX: splitterX,
        nativeSidebarWidth: nativeSidebarWidth,
        persistedSidebarWidth: persistedSidebarWidth
    )

    if !sidebarVisible {
        let relX = max(8.0, floor(effectiveNativeW - OverlayConstants.collapsedPillRightOffset))
        let relY = max(OverlayConstants.collapsedPillTopOffset, topInset + 1.0)
        let axX = winRect.minX + relX
        let axY = winRect.minY + relY
        let axRect = CGRect(
            x: axX,
            y: axY,
            width: OverlayConstants.collapsedPillWidth,
            height: OverlayConstants.collapsedPillHeight
        )
        return DockLayoutResult(
            frame: axRectToAppKit(axRect: axRect, primaryScreenHeight: primaryScreenHeight),
            axTop: axRect.origin.y,
            effectiveNativeWidth: effectiveNativeW,
            topInset: topInset
        )
    }

    let axX = winRect.minX + OverlayConstants.sidebarLeftInset
    let axY = winRect.minY + topInset
    let maxWidth = max(
        OverlayConstants.sidebarMinWidth,
        floor(winRect.width * OverlayConstants.sidebarMaxWidthFraction)
    )
    let rawWidth = floor(effectiveNativeW - OverlayConstants.sidebarSplitterTrim)
    let axWidth = min(maxWidth, max(OverlayConstants.sidebarMinWidth, rawWidth))

    var axHeight = max(OverlayConstants.sidebarMinHeight, winRect.height - topInset)

    if let screenFrame = targetScreenFrameAppKitRect {
        let appKitTop = primaryScreenHeight - axY
        let maxHeightBeforeScreenBottom = floor(appKitTop - screenFrame.minY)
        if maxHeightBeforeScreenBottom >= OverlayConstants.sidebarMinHeight {
            axHeight = min(axHeight, maxHeightBeforeScreenBottom)
        }
    }

    let axRect = CGRect(x: axX, y: axY, width: axWidth, height: axHeight)
    return DockLayoutResult(
        frame: axRectToAppKit(axRect: axRect, primaryScreenHeight: primaryScreenHeight),
        axTop: axRect.origin.y,
        effectiveNativeWidth: effectiveNativeW,
        topInset: topInset
    )
}

func isValidGeminiWindowSize(_ size: CGSize) -> Bool {
    size.width >= OverlayConstants.minWindowWidth && size.height >= OverlayConstants.minWindowHeight
}

// MARK: - Adaptive Burst Polling Controller (Pure, Unit-Testable)

/// Smoothly switches between 60Hz (16ms CGWindow / 33ms layout) burst tracking during
/// window drag, resize, or splitter hover (`±14pt` of `splitterX`) for `1.2s`,
/// decaying cleanly to `150ms` idle frontmost / `500ms` background.
struct AdaptivePollState: Equatable, Sendable {
    static let burstDuration: TimeInterval = 1.2
    static let splitterProximityThreshold: CGFloat = 14.0
    static let burstCGInterval: TimeInterval = 0.016
    static let burstLayoutInterval: TimeInterval = 0.033
    static let idleFrontmostInterval: TimeInterval = 0.15
    static let idleFrontmostLayoutInterval: TimeInterval = 0.15
    static let backgroundInterval: TimeInterval = 0.50
    static let backgroundLayoutInterval: TimeInterval = 0.50
    static let dormantInterval: TimeInterval = 1.0

    var burstUntil: TimeInterval = 0
    var lastObservedWinRect: CGRect? = nil
    var lastObservedSidebarWidth: CGFloat? = nil

    @discardableResult
    mutating func observe(
        now: TimeInterval,
        winRect: CGRect?,
        sidebarWidth: CGFloat?,
        mouseAXPoint: CGPoint?,
        splitterX: CGFloat?
    ) -> Bool {
        var triggered = false
        if let rect = winRect {
            if let prev = lastObservedWinRect {
                let delta = abs(prev.minX - rect.minX)
                    + abs(prev.minY - rect.minY)
                    + abs(prev.width - rect.width)
                    + abs(prev.height - rect.height)
                if delta > 0.25 {
                    triggered = true
                }
            }
            lastObservedWinRect = rect
        }

        if let sw = sidebarWidth, sw > 0 {
            if let prevW = lastObservedSidebarWidth, abs(prevW - sw) > 0.25 {
                triggered = true
            }
            lastObservedSidebarWidth = sw
        }

        if let mouse = mouseAXPoint, let sx = splitterX, sx > 0, let rect = winRect {
            let withinY = mouse.y >= rect.minY && mouse.y <= rect.maxY
            if withinY && abs(mouse.x - sx) <= Self.splitterProximityThreshold {
                triggered = true
            }
        }

        if triggered {
            burstUntil = max(burstUntil, now + Self.burstDuration)
        }
        return isBursting(at: now)
    }

    mutating func triggerBurst(now: TimeInterval) {
        burstUntil = max(burstUntil, now + Self.burstDuration)
    }

    func isBursting(at now: TimeInterval) -> Bool {
        now < burstUntil
    }

    func pollInterval(
        at now: TimeInterval,
        presentation: PanelPresentationMode,
        isGeminiFront: Bool,
        geminiMinimized: Bool
    ) -> TimeInterval {
        switch presentation {
        case .floating:
            return isBursting(at: now) ? Self.burstCGInterval : Self.idleFrontmostInterval
        case .dockedNormalAbove:
            return isBursting(at: now) ? Self.burstCGInterval : Self.backgroundInterval
        case .hidden:
            return (isGeminiFront && !geminiMinimized) ? Self.idleFrontmostInterval : Self.dormantInterval
        }
    }

    func remoteLayoutInterval(at now: TimeInterval, isFrontmost: Bool) -> TimeInterval {
        if isBursting(at: now) {
            return Self.burstLayoutInterval
        }
        return isFrontmost ? Self.idleFrontmostLayoutInterval : Self.backgroundLayoutInterval
    }
}

// MARK: - Gemini.app Deep Link Builders & Title Sanitization (Pure, Unit-Testable)

func buildGeminiConversationURL(convId: String) -> URL? {
    let trimmed = convId.trimmingCharacters(in: .whitespacesAndNewlines)
    guard trimmed.hasPrefix("c_"), trimmed.count > 2, trimmed.count <= 128 else { return nil }
    let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "_-"))
    guard trimmed.unicodeScalars.allSatisfy({ allowed.contains($0) }) else { return nil }
    return URL(string: "googlegemini://conversation/\(trimmed)")
}

/// Brand-new conversation (`发起新对话` / `action=ask_gemini`).
/// Note: `googlegemini://vega` opens the persistent Vega daily-briefing assistant thread, NOT a new chat.
func buildGeminiNewChatURL() -> URL {
    URL(string: "googlegemini://newchat?ext_src=app_shortcut")!
}

/// Detects raw internal conversation IDs matching `^c_[0-9a-fA-F]{8,}$`.
func isRawConversationIdString(_ raw: String) -> Bool {
    let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard s.hasPrefix("c_"), s.count >= 10 else { return false }
    let hexPart = s.dropFirst(2)
    return hexPart.unicodeScalars.allSatisfy { scalar in
        (scalar >= "0" && scalar <= "9")
            || (scalar >= "a" && scalar <= "f")
            || (scalar >= "A" && scalar <= "F")
    }
}

/// Guarantees raw `c_...` IDs are NEVER rendered in UI rows: returns `("新对话", true)` when empty or raw ID.
func sanitizeChatDisplayTitle(_ rawTitle: String?, fallback: String = "新对话") -> (text: String, isPlaceholder: Bool) {
    let trimmed = (rawTitle ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.isEmpty || isRawConversationIdString(trimmed) {
        return (fallback, true)
    }
    return (trimmed, false)
}

// MARK: - AX Title & Conversation ID Matching (Pure, Unit-Testable)

struct SidebarConvItem: Equatable, Sendable {
    let identifier: String
    let convId: String
    let title: String
    let description: String
    let isSelected: Bool
}

struct ConversationIdentity: Equatable, Sendable {
    let convId: String
    let label: String
    let isNewChat: Bool
    let isGlobalFallback: Bool
}

func extractWindowConversationTitle(_ rawWindowTitle: String) -> String {
    let trimmed = rawWindowTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    for prefix in ["Gemini - ", "Gemini — ", "Gemini – "] {
        if trimmed.hasPrefix(prefix) {
            return String(trimmed.dropFirst(prefix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
    }
    return trimmed
}

func isNewChatWindowTitle(_ rawWindowTitle: String) -> Bool {
    let trimmed = rawWindowTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    let lowerRaw = trimmed.lowercased()
    if lowerRaw.isEmpty || lowerRaw == "gemini" || lowerRaw == "gemini - 新对话" || lowerRaw == "gemini - new chat" {
        return true
    }
    let extracted = extractWindowConversationTitle(trimmed).lowercased()
    return extracted.isEmpty || extracted == "新对话" || extracted == "new chat" || extracted == "gemini"
}

func extractConvId(fromSidebarIdentifier identifier: String) -> String? {
    let prefix = "sidebar.conversation."
    guard identifier.hasPrefix(prefix) else { return nil }
    let rest = String(identifier.dropFirst(prefix.count))
    guard rest.hasPrefix("c_"), rest.count > 2 else { return nil }
    return rest
}

private let sidebarStatusSuffixes: [String] = [
    "，需要注意", "，需要输入内容", "，正在等待输入", "，等待输入",
    "，进行中", "，准备就绪", "，已固定", "，置顶", "，已完成", "，出错",
    ", needs attention", ", needs input", ", waiting for input",
    ", in progress", ", ready", ", pinned", ", completed", ", error"
]

private func stripSidebarDecorations(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if s.isEmpty { return "" }

    var changed = true
    while changed {
        changed = false
        let lower = s.lowercased()
        for suffix in sidebarStatusSuffixes {
            if lower.hasSuffix(suffix) {
                s = String(s.dropLast(suffix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
                changed = true
                break
            }
        }
    }

    let quotePairs: [(Character, Character)] = [
        ("“", "”"), ("\"", "\""), ("‘", "’"), ("'", "'"), ("「", "」")
    ]
    for (openQ, closeQ) in quotePairs {
        if s.count >= 2, s.first == openQ, s.last == closeQ {
            s = String(s.dropFirst().dropLast()).trimmingCharacters(in: .whitespacesAndNewlines)
            break
        }
    }

    while s.hasSuffix("…") {
        s = String(s.dropLast()).trimmingCharacters(in: .whitespacesAndNewlines)
    }
    while s.hasSuffix("...") {
        s = String(s.dropLast(3)).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    return s.components(separatedBy: .whitespacesAndNewlines)
        .filter { !$0.isEmpty }
        .joined(separator: " ")
}

func normalizeConversationLabel(_ raw: String) -> String {
    stripSidebarDecorations(raw).lowercased()
}

func extractCleanSidebarTitle(title: String, description: String) -> String {
    let cleanTitle = stripSidebarDecorations(title)
    if !cleanTitle.isEmpty { return cleanTitle }
    return stripSidebarDecorations(description)
}

func matchConversationId(chatTitle: String, sidebarItems: [SidebarConvItem]) -> String? {
    let target = normalizeConversationLabel(chatTitle)
    guard !target.isEmpty else {
        let selectedOnly = sidebarItems.filter { $0.isSelected && $0.convId.hasPrefix("c_") }
        return selectedOnly.count == 1 ? selectedOnly[0].convId : nil
    }

    let candidates: [(item: SidebarConvItem, labels: [String])] = sidebarItems.compactMap { item in
        guard item.convId.hasPrefix("c_") else { return nil }
        var labels: [String] = []
        let t = normalizeConversationLabel(item.title)
        if !t.isEmpty { labels.append(t) }
        let d = normalizeConversationLabel(item.description)
        if !d.isEmpty && !labels.contains(d) { labels.append(d) }
        return (item, labels)
    }

    let exactMatches = candidates.filter { $0.labels.contains(target) }
    if exactMatches.count == 1 {
        return exactMatches[0].item.convId
    } else if exactMatches.count > 1 {
        let selectedExacts = exactMatches.filter { $0.item.isSelected }
        return selectedExacts.count == 1 ? selectedExacts[0].item.convId : nil
    }

    var prefixMatches: [(item: SidebarConvItem, overlap: Int)] = []
    for cand in candidates {
        for lbl in cand.labels {
            let minLen = min(lbl.count, target.count)
            let maxLen = max(lbl.count, target.count)
            guard minLen >= 6, maxLen > 0, Double(minLen) / Double(maxLen) >= 0.65 else { continue }
            if lbl.hasPrefix(target) || target.hasPrefix(lbl) {
                prefixMatches.append((cand.item, minLen))
                break
            }
        }
    }
    if !prefixMatches.isEmpty {
        let selectedPrefixes = prefixMatches.filter { $0.item.isSelected }
        if selectedPrefixes.count == 1 {
            return selectedPrefixes[0].item.convId
        }
        let maxOverlap = prefixMatches.map(\.overlap).max() ?? 0
        let top = prefixMatches.filter { $0.overlap == maxOverlap }
        return top.count == 1 ? top[0].item.convId : nil
    }

    var containsMatches: [(item: SidebarConvItem, overlap: Int)] = []
    for cand in candidates {
        for lbl in cand.labels {
            let minLen = min(lbl.count, target.count)
            let maxLen = max(lbl.count, target.count)
            guard minLen >= 8, maxLen > 0, Double(minLen) / Double(maxLen) >= 0.65 else { continue }
            if lbl.contains(target) || target.contains(lbl) {
                containsMatches.append((cand.item, minLen))
                break
            }
        }
    }
    if !containsMatches.isEmpty {
        let selectedContains = containsMatches.filter { $0.item.isSelected }
        if selectedContains.count == 1 {
            return selectedContains[0].item.convId
        }
        let maxOverlap = containsMatches.map(\.overlap).max() ?? 0
        let top = containsMatches.filter { $0.overlap == maxOverlap }
        return top.count == 1 ? top[0].item.convId : nil
    }

    let selectedEmpty = candidates.filter { $0.item.isSelected && $0.labels.isEmpty }
    if selectedEmpty.count == 1 {
        return selectedEmpty[0].item.convId
    }
    return nil
}

func resolveConversationIdentity(
    rawWindowTitle: String,
    cache: [String: String],
    sidebarItems: [SidebarConvItem]?
) -> (identity: ConversationIdentity, cacheHit: Bool) {
    if isNewChatWindowTitle(rawWindowTitle) {
        return (
            ConversationIdentity(
                convId: OverlayConstants.pendingNewChatConvId,
                label: "新对话",
                isNewChat: true,
                isGlobalFallback: false
            ),
            true
        )
    }

    let chatTitle = extractWindowConversationTitle(rawWindowTitle)
    if let cachedId = cache[chatTitle], !cachedId.isEmpty {
        return (
            ConversationIdentity(
                convId: cachedId,
                label: chatTitle,
                isNewChat: false,
                isGlobalFallback: false
            ),
            true
        )
    }

    if let items = sidebarItems, let matched = matchConversationId(chatTitle: chatTitle, sidebarItems: items) {
        return (
            ConversationIdentity(
                convId: matched,
                label: chatTitle,
                isNewChat: false,
                isGlobalFallback: false
            ),
            false
        )
    }

    return (
        ConversationIdentity(
            convId: "",
            label: chatTitle.isEmpty ? "Gemini" : chatTitle,
            isNewChat: false,
            isGlobalFallback: true
        ),
        false
    )
}

// MARK: - API Models (Forward- & Backward-Compatible Codable)

private func decodeFlexibleBool<K: CodingKey>(from container: KeyedDecodingContainer<K>, forKey key: K) -> Bool? {
    if let b = try? container.decodeIfPresent(Bool.self, forKey: key) {
        return b
    }
    if let n = try? container.decodeIfPresent(Int.self, forKey: key) {
        return n != 0
    }
    return nil
}

struct ProjectBrief: Codable, Equatable, Sendable {
    let slug: String
    let rootPath: String
    let stack: String
    let gitBranch: String
    let instructionsFile: String
    let openTodos: Int
    let summary: String

    enum CodingKeys: String, CodingKey {
        case slug
        case rootPath = "root_path"
        case stack
        case gitBranch = "git_branch"
        case instructionsFile = "instructions_file"
        case openTodos = "open_todos"
        case summary
    }

    init(
        slug: String,
        rootPath: String = "",
        stack: String = "",
        gitBranch: String = "",
        instructionsFile: String = "",
        openTodos: Int = 0,
        summary: String = ""
    ) {
        self.slug = slug
        self.rootPath = rootPath
        self.stack = stack
        self.gitBranch = gitBranch
        self.instructionsFile = instructionsFile
        self.openTodos = openTodos
        self.summary = summary
    }

    init(from decoder: Decoder) throws {
        if let single = try? decoder.singleValueContainer(), let bareSlug = try? single.decode(String.self) {
            self.init(slug: bareSlug)
            return
        }
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.init(
            slug: try c.decodeIfPresent(String.self, forKey: .slug) ?? "",
            rootPath: try c.decodeIfPresent(String.self, forKey: .rootPath) ?? "",
            stack: try c.decodeIfPresent(String.self, forKey: .stack) ?? "",
            gitBranch: try c.decodeIfPresent(String.self, forKey: .gitBranch) ?? "",
            instructionsFile: try c.decodeIfPresent(String.self, forKey: .instructionsFile) ?? "",
            openTodos: try c.decodeIfPresent(Int.self, forKey: .openTodos) ?? 0,
            summary: try c.decodeIfPresent(String.self, forKey: .summary) ?? ""
        )
    }
}

typealias OverlayProjectBrief = ProjectBrief

struct TodoItem: Codable, Identifiable, Equatable, Sendable {
    let id: String
    var status: String
    var title: String

    enum CodingKeys: String, CodingKey {
        case id, status, title
    }

    init(id: String, status: String, title: String) {
        self.id = id
        self.status = status
        self.title = title
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        if let intId = try? c.decode(Int.self, forKey: .id) {
            self.id = String(intId)
        } else if let strId = try? c.decode(String.self, forKey: .id) {
            self.id = strId
        } else {
            let fallbackTitle = (try? c.decodeIfPresent(String.self, forKey: .title)) ?? ""
            self.id = "todo_\(abs(fallbackTitle.hashValue))"
        }
        self.status = try c.decodeIfPresent(String.self, forKey: .status) ?? "pending"
        self.title = try c.decodeIfPresent(String.self, forKey: .title) ?? ""
    }
}

/// Unified v2 conversation item used across `projects[].chats`, `unassigned_chats`,
/// and backward-compatible legacy payloads.
struct ChatItem: Codable, Identifiable, Equatable, Sendable {
    var id: String { convId }
    let convId: String
    let chatUuid: String?
    var projectSlug: String
    var title: String
    let fallbackTitle: String?
    var titleSource: String
    let isAgentChat: Bool?
    var isBusy: Bool
    var isActive: Bool
    var updatedEpoch: Double?

    enum CodingKeys: String, CodingKey {
        case convId = "conv_id"
        case chatUuid = "chat_uuid"
        case projectSlug = "project_slug"
        case boundProject = "bound_project"
        case title
        case fallbackTitle = "fallback_title"
        case titleSource = "title_source"
        case isAgentChat = "is_agent_chat"
        case isBusy = "is_busy"
        case isActive = "is_active"
        case updatedEpoch = "updated_epoch"
    }

    init(
        convId: String,
        chatUuid: String? = nil,
        projectSlug: String = "",
        title: String = "",
        fallbackTitle: String? = nil,
        titleSource: String = "",
        isAgentChat: Bool? = nil,
        isBusy: Bool = false,
        isActive: Bool = false,
        updatedEpoch: Double? = nil
    ) {
        self.convId = convId
        self.chatUuid = (chatUuid?.isEmpty == false) ? chatUuid : nil
        self.projectSlug = projectSlug
        self.title = title
        self.fallbackTitle = (fallbackTitle?.isEmpty == false) ? fallbackTitle : nil
        self.titleSource = titleSource
        self.isAgentChat = isAgentChat
        self.isBusy = isBusy
        self.isActive = isActive
        self.updatedEpoch = updatedEpoch
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.convId = try c.decode(String.self, forKey: .convId)
        let uuid = try c.decodeIfPresent(String.self, forKey: .chatUuid)
        self.chatUuid = (uuid?.isEmpty == false) ? uuid : nil
        let pSlug = try c.decodeIfPresent(String.self, forKey: .projectSlug)
        let bSlug = try c.decodeIfPresent(String.self, forKey: .boundProject)
        self.projectSlug = (pSlug?.isEmpty == false) ? pSlug! : (bSlug ?? "")
        self.title = try c.decodeIfPresent(String.self, forKey: .title) ?? ""
        let fb = try c.decodeIfPresent(String.self, forKey: .fallbackTitle)
        self.fallbackTitle = (fb?.isEmpty == false) ? fb : nil
        self.titleSource = try c.decodeIfPresent(String.self, forKey: .titleSource) ?? ""
        self.isAgentChat = decodeFlexibleBool(from: c, forKey: .isAgentChat)
        self.isBusy = decodeFlexibleBool(from: c, forKey: .isBusy) ?? false
        self.isActive = decodeFlexibleBool(from: c, forKey: .isActive) ?? false
        self.updatedEpoch = try c.decodeIfPresent(Double.self, forKey: .updatedEpoch)
    }

    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(convId, forKey: .convId)
        try c.encodeIfPresent(chatUuid, forKey: .chatUuid)
        try c.encode(projectSlug, forKey: .projectSlug)
        try c.encode(title, forKey: .title)
        try c.encodeIfPresent(fallbackTitle, forKey: .fallbackTitle)
        try c.encode(titleSource, forKey: .titleSource)
        try c.encodeIfPresent(isAgentChat, forKey: .isAgentChat)
        try c.encode(isBusy, forKey: .isBusy)
        try c.encode(isActive, forKey: .isActive)
        try c.encodeIfPresent(updatedEpoch, forKey: .updatedEpoch)
    }

    /// Always-safe display title — NEVER exposes raw `c_...` IDs.
    var displayTitleResult: (text: String, isPlaceholder: Bool) {
        let primary = sanitizeChatDisplayTitle(title)
        if !primary.isPlaceholder { return primary }
        if let fb = fallbackTitle {
            let secondary = sanitizeChatDisplayTitle(fb)
            if !secondary.isPlaceholder { return secondary }
        }
        return ("新对话", true)
    }

    var displayTitle: String {
        displayTitleResult.text
    }

    var isPlaceholderTitle: Bool {
        displayTitleResult.isPlaceholder
    }
}

struct ProjectChatItem: Codable, Identifiable, Equatable, Sendable {
    var id: String { convId }
    let convId: String
    let projectSlug: String
    let title: String
    let isAgentChat: Bool?
    let updatedEpoch: Double?

    enum CodingKeys: String, CodingKey {
        case convId = "conv_id"
        case projectSlug = "project_slug"
        case title
        case isAgentChat = "is_agent_chat"
        case updatedEpoch = "updated_epoch"
    }

    init(
        convId: String,
        projectSlug: String,
        title: String,
        isAgentChat: Bool? = nil,
        updatedEpoch: Double? = nil
    ) {
        self.convId = convId
        self.projectSlug = projectSlug
        self.title = title
        self.isAgentChat = isAgentChat
        self.updatedEpoch = updatedEpoch
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.convId = try c.decode(String.self, forKey: .convId)
        self.projectSlug = try c.decodeIfPresent(String.self, forKey: .projectSlug) ?? ""
        self.title = try c.decodeIfPresent(String.self, forKey: .title) ?? ""
        self.isAgentChat = decodeFlexibleBool(from: c, forKey: .isAgentChat)
        self.updatedEpoch = try c.decodeIfPresent(Double.self, forKey: .updatedEpoch)
    }

    var displayTitle: String {
        sanitizeChatDisplayTitle(title).text
    }

    func toChatItem() -> ChatItem {
        ChatItem(
            convId: convId,
            projectSlug: projectSlug,
            title: title,
            isAgentChat: isAgentChat,
            updatedEpoch: updatedEpoch
        )
    }
}

struct CatalogChatItem: Codable, Identifiable, Equatable, Sendable {
    var id: String { convId }
    let convId: String
    let title: String
    let isAgentChat: Bool?
    let boundProject: String?
    let updatedEpoch: Double?

    enum CodingKeys: String, CodingKey {
        case convId = "conv_id"
        case title
        case isAgentChat = "is_agent_chat"
        case boundProject = "bound_project"
        case updatedEpoch = "updated_epoch"
    }

    init(
        convId: String,
        title: String,
        isAgentChat: Bool? = nil,
        boundProject: String? = nil,
        updatedEpoch: Double? = nil
    ) {
        self.convId = convId
        self.title = title
        self.isAgentChat = isAgentChat
        self.boundProject = (boundProject?.isEmpty == false) ? boundProject : nil
        self.updatedEpoch = updatedEpoch
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.convId = try c.decode(String.self, forKey: .convId)
        self.title = try c.decodeIfPresent(String.self, forKey: .title) ?? ""
        self.isAgentChat = decodeFlexibleBool(from: c, forKey: .isAgentChat)
        let rawBound = try c.decodeIfPresent(String.self, forKey: .boundProject)
        self.boundProject = (rawBound?.isEmpty == false) ? rawBound : nil
        self.updatedEpoch = try c.decodeIfPresent(Double.self, forKey: .updatedEpoch)
    }

    var displayTitle: String {
        sanitizeChatDisplayTitle(title).text
    }

    func toChatItem() -> ChatItem {
        ChatItem(
            convId: convId,
            projectSlug: boundProject ?? "",
            title: title,
            isAgentChat: isAgentChat,
            updatedEpoch: updatedEpoch
        )
    }
}

struct ProjectItem: Codable, Identifiable, Equatable, Sendable {
    var id: String { slug }
    let slug: String
    let displayName: String
    let rootPath: String
    let stack: String
    let gitBranch: String
    let gitDirtyCount: Int?
    var pinned: Bool
    var archived: Bool
    var active: Bool
    var openTodos: Int
    var lastUsedEpoch: Double
    let exists: Bool
    var chatCount: Int?
    var busyCount: Int?
    var chats: [ChatItem]?
    var todos: [TodoItem]?

    enum CodingKeys: String, CodingKey {
        case slug
        case displayName = "display_name"
        case rootPath = "root_path"
        case stack
        case gitBranch = "git_branch"
        case gitDirtyCount = "git_dirty_count"
        case gitDirty = "git_dirty"
        case pinned
        case archived
        case active
        case openTodos = "open_todos"
        case lastUsedEpoch = "last_used_epoch"
        case exists
        case chatCount = "chat_count"
        case busyCount = "busy_count"
        case chats
        case todos
    }

    init(
        slug: String,
        displayName: String = "",
        rootPath: String = "",
        stack: String = "",
        gitBranch: String = "",
        gitDirtyCount: Int? = nil,
        pinned: Bool = false,
        archived: Bool = false,
        active: Bool = false,
        openTodos: Int = 0,
        lastUsedEpoch: Double = 0,
        exists: Bool = true,
        chatCount: Int? = nil,
        busyCount: Int? = nil,
        chats: [ChatItem]? = nil,
        todos: [TodoItem]? = nil
    ) {
        self.slug = slug
        self.displayName = displayName.isEmpty ? slug : displayName
        self.rootPath = rootPath
        self.stack = stack
        self.gitBranch = gitBranch
        self.gitDirtyCount = gitDirtyCount
        self.pinned = pinned
        self.archived = archived
        self.active = active
        self.openTodos = openTodos
        self.lastUsedEpoch = lastUsedEpoch
        self.exists = exists
        self.chatCount = chatCount
        self.busyCount = busyCount
        self.chats = chats
        self.todos = todos
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let slugVal = try c.decode(String.self, forKey: .slug)
        let disp = try c.decodeIfPresent(String.self, forKey: .displayName) ?? ""
        self.slug = slugVal
        self.displayName = disp.isEmpty ? slugVal : disp
        self.rootPath = try c.decodeIfPresent(String.self, forKey: .rootPath) ?? ""
        self.stack = try c.decodeIfPresent(String.self, forKey: .stack) ?? ""
        self.gitBranch = try c.decodeIfPresent(String.self, forKey: .gitBranch) ?? ""
        if let dirtyCount = try? c.decodeIfPresent(Int.self, forKey: .gitDirtyCount) {
            self.gitDirtyCount = dirtyCount
        } else if let dirtyBool = try? c.decodeIfPresent(Bool.self, forKey: .gitDirty) {
            self.gitDirtyCount = dirtyBool ? 1 : 0
        } else if let dirtyInt = try? c.decodeIfPresent(Int.self, forKey: .gitDirty) {
            self.gitDirtyCount = dirtyInt
        } else {
            self.gitDirtyCount = nil
        }
        self.pinned = decodeFlexibleBool(from: c, forKey: .pinned) ?? false
        self.archived = decodeFlexibleBool(from: c, forKey: .archived) ?? false
        self.active = decodeFlexibleBool(from: c, forKey: .active) ?? false
        self.openTodos = try c.decodeIfPresent(Int.self, forKey: .openTodos) ?? 0
        self.lastUsedEpoch = try c.decodeIfPresent(Double.self, forKey: .lastUsedEpoch) ?? 0.0
        self.exists = decodeFlexibleBool(from: c, forKey: .exists) ?? true
        self.chatCount = try c.decodeIfPresent(Int.self, forKey: .chatCount)
        self.busyCount = try c.decodeIfPresent(Int.self, forKey: .busyCount)
        self.chats = try c.decodeIfPresent([ChatItem].self, forKey: .chats)
        self.todos = try c.decodeIfPresent([TodoItem].self, forKey: .todos)
    }

    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(slug, forKey: .slug)
        try c.encode(displayName, forKey: .displayName)
        try c.encode(rootPath, forKey: .rootPath)
        try c.encode(stack, forKey: .stack)
        try c.encode(gitBranch, forKey: .gitBranch)
        try c.encodeIfPresent(gitDirtyCount, forKey: .gitDirtyCount)
        try c.encode(pinned, forKey: .pinned)
        try c.encode(archived, forKey: .archived)
        try c.encode(active, forKey: .active)
        try c.encode(openTodos, forKey: .openTodos)
        try c.encode(lastUsedEpoch, forKey: .lastUsedEpoch)
        try c.encode(exists, forKey: .exists)
        try c.encodeIfPresent(chatCount, forKey: .chatCount)
        try c.encodeIfPresent(busyCount, forKey: .busyCount)
        try c.encodeIfPresent(chats, forKey: .chats)
        try c.encodeIfPresent(todos, forKey: .todos)
    }

    func toBrief() -> ProjectBrief {
        ProjectBrief(
            slug: slug,
            rootPath: rootPath,
            stack: stack,
            gitBranch: gitBranch,
            instructionsFile: "",
            openTodos: openTodos,
            summary: ""
        )
    }
}

struct OverlayStateResponse: Codable, Equatable, Sendable {
    let ok: Bool
    let convId: String
    let activeConvId: String
    let busyConvIds: [String]
    let bridgeOnline: Bool?
    let boundProject: ProjectBrief?
    let activeProject: ProjectBrief?
    let selectedProject: OverlayProjectBrief?
    var projects: [ProjectItem]
    var unassignedChats: [ChatItem]?
    var todos: [TodoItem]
    var convBindings: [String: String]
    let projectChats: [ProjectChatItem]
    let availableChats: [CatalogChatItem]
    let error: String?

    enum CodingKeys: String, CodingKey {
        case ok
        case convId = "conv_id"
        case activeConvId = "active_conv_id"
        case busyConvIds = "busy_conv_ids"
        case bridgeOnline = "bridge_online"
        case boundProject = "bound_project"
        case activeProject = "active_project"
        case selectedProject = "selected_project"
        case projects
        case unassignedChats = "unassigned_chats"
        case todos
        case convBindings = "conv_bindings"
        case projectChats = "project_chats"
        case availableChats = "available_chats"
        case error
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.ok = decodeFlexibleBool(from: c, forKey: .ok) ?? false
        self.convId = try c.decodeIfPresent(String.self, forKey: .convId) ?? ""
        self.activeConvId = try c.decodeIfPresent(String.self, forKey: .activeConvId) ?? ""
        self.busyConvIds = try c.decodeIfPresent([String].self, forKey: .busyConvIds) ?? []
        self.bridgeOnline = decodeFlexibleBool(from: c, forKey: .bridgeOnline)
        self.boundProject = try c.decodeIfPresent(ProjectBrief.self, forKey: .boundProject)
        self.activeProject = try c.decodeIfPresent(ProjectBrief.self, forKey: .activeProject)
        self.selectedProject = try c.decodeIfPresent(OverlayProjectBrief.self, forKey: .selectedProject)
        self.projects = try c.decodeIfPresent([ProjectItem].self, forKey: .projects) ?? []
        self.unassignedChats = try c.decodeIfPresent([ChatItem].self, forKey: .unassignedChats)
        self.todos = try c.decodeIfPresent([TodoItem].self, forKey: .todos) ?? []
        self.convBindings = try c.decodeIfPresent([String: String].self, forKey: .convBindings) ?? [:]
        self.projectChats = try c.decodeIfPresent([ProjectChatItem].self, forKey: .projectChats) ?? []
        self.availableChats = try c.decodeIfPresent([CatalogChatItem].self, forKey: .availableChats) ?? []
        self.error = try c.decodeIfPresent(String.self, forKey: .error)
    }

    static let empty = OverlayStateResponse(
        ok: false,
        convId: "",
        activeConvId: "",
        busyConvIds: [],
        bridgeOnline: nil,
        boundProject: nil,
        activeProject: nil,
        selectedProject: nil,
        projects: [],
        unassignedChats: nil,
        todos: [],
        convBindings: [:],
        projectChats: [],
        availableChats: [],
        error: nil
    )

    init(
        ok: Bool,
        convId: String = "",
        activeConvId: String = "",
        busyConvIds: [String] = [],
        bridgeOnline: Bool? = nil,
        boundProject: ProjectBrief? = nil,
        activeProject: ProjectBrief? = nil,
        selectedProject: OverlayProjectBrief? = nil,
        projects: [ProjectItem] = [],
        unassignedChats: [ChatItem]? = nil,
        todos: [TodoItem] = [],
        convBindings: [String: String] = [:],
        projectChats: [ProjectChatItem] = [],
        availableChats: [CatalogChatItem] = [],
        error: String? = nil
    ) {
        self.ok = ok
        self.convId = convId
        self.activeConvId = activeConvId
        self.busyConvIds = busyConvIds
        self.bridgeOnline = bridgeOnline
        self.boundProject = boundProject
        self.activeProject = activeProject
        self.selectedProject = selectedProject
        self.projects = projects
        self.unassignedChats = unassignedChats
        self.todos = todos
        self.convBindings = convBindings
        self.projectChats = projectChats
        self.availableChats = availableChats
        self.error = error
    }

    /// Resolves chats for a given project with full v2 support + graceful fallback to legacy gateways.
    func resolvedChats(forProject project: ProjectItem) -> [ChatItem] {
        if let inlineChats = project.chats {
            return inlineChats
        }
        var seen = Set<String>()
        var result: [ChatItem] = []

        if selectedProject?.slug == project.slug || activeProject?.slug == project.slug {
            for item in projectChats where item.projectSlug.isEmpty || item.projectSlug == project.slug {
                if seen.insert(item.convId).inserted {
                    result.append(item.toChatItem())
                }
            }
        }
        for item in availableChats where item.boundProject == project.slug {
            if seen.insert(item.convId).inserted {
                result.append(item.toChatItem())
            }
        }
        return result.sorted { ($0.updatedEpoch ?? 0) > ($1.updatedEpoch ?? 0) }
    }

    /// Resolves unassigned inbox chats with full v2 support + legacy fallback.
    var resolvedUnassignedChats: [ChatItem] {
        if let v2Inbox = unassignedChats {
            return v2Inbox
        }
        return availableChats
            .filter { $0.convId.hasPrefix("c_") && ($0.boundProject ?? "").isEmpty }
            .sorted { ($0.updatedEpoch ?? 0) > ($1.updatedEpoch ?? 0) }
            .map { $0.toChatItem() }
    }

    /// Resolves todos for any target project slug (v2 per-project `todos` -> legacy top-level `todos`).
    func resolvedTodos(forProjectSlug slug: String) -> [TodoItem] {
        if let proj = projects.first(where: { $0.slug == slug }), let projTodos = proj.todos {
            return projTodos
        }
        if selectedProject?.slug == slug || activeProject?.slug == slug {
            return todos
        }
        return []
    }

    /// All known chats across every project + unassigned inbox (for title matching & canonicalization).
    var allKnownChats: [ChatItem] {
        var seen = Set<String>()
        var all: [ChatItem] = []
        for proj in projects where !proj.archived {
            for c in resolvedChats(forProject: proj) {
                if seen.insert(c.convId).inserted {
                    all.append(c)
                }
            }
        }
        for c in resolvedUnassignedChats {
            if seen.insert(c.convId).inserted {
                all.append(c)
            }
        }
        return all
    }
}

struct OverlayActionResponse: Codable, Equatable, Sendable {
    let ok: Bool
    let slug: String?
    let error: String?
    let summary: String?
    let kind: String?
    let command: String?
    let exitCode: Int?
    let ms: Int?
    let tail: String?
    let count: Int?
    let deletedCount: Int?

    enum CodingKeys: String, CodingKey {
        case ok, slug, error, summary, kind, command, ms, tail, count
        case exitCode = "exit_code"
        case deletedCount = "deleted_count"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.ok = decodeFlexibleBool(from: c, forKey: .ok) ?? false
        self.slug = try c.decodeIfPresent(String.self, forKey: .slug)
        self.error = try c.decodeIfPresent(String.self, forKey: .error)
        self.summary = try c.decodeIfPresent(String.self, forKey: .summary)
        self.kind = try c.decodeIfPresent(String.self, forKey: .kind)
        self.command = try c.decodeIfPresent(String.self, forKey: .command)
        self.exitCode = try c.decodeIfPresent(Int.self, forKey: .exitCode)
        self.ms = try c.decodeIfPresent(Int.self, forKey: .ms)
        self.tail = try c.decodeIfPresent(String.self, forKey: .tail)
        self.count = try c.decodeIfPresent(Int.self, forKey: .count)
        self.deletedCount = try c.decodeIfPresent(Int.self, forKey: .deletedCount)
    }
}

struct GeminiLayoutWindowRect: Codable, Equatable, Sendable {
    let x: Double
    let y: Double
    let w: Double
    let h: Double

    enum CodingKeys: String, CodingKey {
        case x, y, w, h
    }

    var cgRect: CGRect {
        CGRect(x: x, y: y, width: w, height: h)
    }

    init(x: Double, y: Double, w: Double, h: Double) {
        self.x = x
        self.y = y
        self.w = w
        self.h = h
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.x = try c.decodeIfPresent(Double.self, forKey: .x) ?? 0
        self.y = try c.decodeIfPresent(Double.self, forKey: .y) ?? 0
        self.w = try c.decodeIfPresent(Double.self, forKey: .w) ?? 0
        self.h = try c.decodeIfPresent(Double.self, forKey: .h) ?? 0
    }
}

struct GeminiSidebarLayout: Equatable, Sendable {
    let sidebarOpen: Bool
    let sidebarX: CGFloat
    let sidebarWidth: CGFloat
    let splitterX: CGFloat
    let contentTopOffset: CGFloat
    let windowRect: CGRect
    let title: String
    let minimized: Bool
    let isFullScreen: Bool
    let isFrontmost: Bool?
    let activeChatTitle: String?
    let activeConvId: String?

    init(
        sidebarOpen: Bool,
        sidebarX: CGFloat,
        sidebarWidth: CGFloat,
        splitterX: CGFloat,
        contentTopOffset: CGFloat = OverlayConstants.defaultTopInset,
        windowRect: CGRect,
        title: String,
        minimized: Bool,
        isFullScreen: Bool = false,
        isFrontmost: Bool? = nil,
        activeChatTitle: String? = nil,
        activeConvId: String? = nil
    ) {
        self.sidebarOpen = sidebarOpen
        self.sidebarX = sidebarX
        self.sidebarWidth = sidebarWidth
        self.splitterX = splitterX
        self.contentTopOffset = max(contentTopOffset, OverlayConstants.defaultTopInset)
        self.windowRect = windowRect
        self.title = title
        self.minimized = minimized
        self.isFullScreen = isFullScreen
        self.isFrontmost = isFrontmost
        self.activeChatTitle = activeChatTitle
        self.activeConvId = activeConvId
    }
}

struct GeminiLayoutResponse: Codable, Equatable, Sendable {
    let ok: Bool
    let trusted: Bool
    let window: GeminiLayoutWindowRect?
    let sidebarOpen: Bool
    let sidebarX: Double
    let sidebarW: Double
    let splitterX: Double
    let splitterY: Double?
    let toolbarH: Double?
    let contentTopOffset: Double?
    let sidebarRect: GeminiLayoutWindowRect?
    let splitterRect: GeminiLayoutWindowRect?
    let toolbarRect: GeminiLayoutWindowRect?
    let searchButtonRect: GeminiLayoutWindowRect?
    let toggleButtonRect: GeminiLayoutWindowRect?
    let fullscreen: Bool
    let isFrontmost: Bool?
    let activeChatTitle: String?
    let activeConvId: String?
    let title: String
    let minimized: Bool
    let error: String?

    enum CodingKeys: String, CodingKey {
        case ok
        case trusted
        case window
        case sidebarOpen = "sidebar_open"
        case sidebarX = "sidebar_x"
        case sidebarW = "sidebar_w"
        case splitterX = "splitter_x"
        case splitterY = "splitter_y"
        case toolbarH = "toolbar_h"
        case contentTopOffset = "content_top_offset"
        case sidebarRect = "sidebar_rect"
        case splitterRect = "splitter_rect"
        case toolbarRect = "toolbar_rect"
        case searchButtonRect = "search_button_rect"
        case toggleButtonRect = "toggle_button_rect"
        case fullscreen
        case isFrontmost = "is_frontmost"
        case activeChatTitle = "active_chat_title"
        case activeConvId = "active_conv_id"
        case title
        case minimized
        case error
    }

    init(
        ok: Bool,
        trusted: Bool = false,
        window: GeminiLayoutWindowRect? = nil,
        sidebarOpen: Bool = false,
        sidebarX: Double = 0,
        sidebarW: Double = 0,
        splitterX: Double = 0,
        splitterY: Double? = nil,
        toolbarH: Double? = nil,
        contentTopOffset: Double? = nil,
        sidebarRect: GeminiLayoutWindowRect? = nil,
        splitterRect: GeminiLayoutWindowRect? = nil,
        toolbarRect: GeminiLayoutWindowRect? = nil,
        searchButtonRect: GeminiLayoutWindowRect? = nil,
        toggleButtonRect: GeminiLayoutWindowRect? = nil,
        fullscreen: Bool = false,
        isFrontmost: Bool? = nil,
        activeChatTitle: String? = nil,
        activeConvId: String? = nil,
        title: String = "",
        minimized: Bool = false,
        error: String? = nil
    ) {
        self.ok = ok
        self.trusted = trusted
        self.window = window
        self.sidebarOpen = sidebarOpen
        self.sidebarX = sidebarX
        self.sidebarW = sidebarW
        self.splitterX = splitterX
        self.splitterY = splitterY
        self.toolbarH = toolbarH
        self.contentTopOffset = contentTopOffset
        self.sidebarRect = sidebarRect
        self.splitterRect = splitterRect
        self.toolbarRect = toolbarRect
        self.searchButtonRect = searchButtonRect
        self.toggleButtonRect = toggleButtonRect
        self.fullscreen = fullscreen
        self.isFrontmost = isFrontmost
        self.activeChatTitle = activeChatTitle
        self.activeConvId = activeConvId
        self.title = title
        self.minimized = minimized
        self.error = error
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.ok = decodeFlexibleBool(from: c, forKey: .ok) ?? false
        self.trusted = decodeFlexibleBool(from: c, forKey: .trusted) ?? false
        self.window = try c.decodeIfPresent(GeminiLayoutWindowRect.self, forKey: .window)
        self.sidebarOpen = decodeFlexibleBool(from: c, forKey: .sidebarOpen) ?? false
        self.sidebarX = try c.decodeIfPresent(Double.self, forKey: .sidebarX) ?? 0
        self.sidebarW = try c.decodeIfPresent(Double.self, forKey: .sidebarW) ?? 0
        self.splitterX = try c.decodeIfPresent(Double.self, forKey: .splitterX) ?? 0
        self.splitterY = try c.decodeIfPresent(Double.self, forKey: .splitterY)
        self.toolbarH = try c.decodeIfPresent(Double.self, forKey: .toolbarH)
        self.contentTopOffset = try c.decodeIfPresent(Double.self, forKey: .contentTopOffset)
        self.sidebarRect = try c.decodeIfPresent(GeminiLayoutWindowRect.self, forKey: .sidebarRect)
        self.splitterRect = try c.decodeIfPresent(GeminiLayoutWindowRect.self, forKey: .splitterRect)
        self.toolbarRect = try c.decodeIfPresent(GeminiLayoutWindowRect.self, forKey: .toolbarRect)
        self.searchButtonRect = try c.decodeIfPresent(GeminiLayoutWindowRect.self, forKey: .searchButtonRect)
        self.toggleButtonRect = try c.decodeIfPresent(GeminiLayoutWindowRect.self, forKey: .toggleButtonRect)
        self.fullscreen = decodeFlexibleBool(from: c, forKey: .fullscreen) ?? false
        self.isFrontmost = decodeFlexibleBool(from: c, forKey: .isFrontmost)
        let chatTitle = try c.decodeIfPresent(String.self, forKey: .activeChatTitle)
        self.activeChatTitle = (chatTitle?.isEmpty == false) ? chatTitle : nil
        let conv = try c.decodeIfPresent(String.self, forKey: .activeConvId)
        self.activeConvId = (conv?.isEmpty == false) ? conv : nil
        self.title = try c.decodeIfPresent(String.self, forKey: .title) ?? ""
        self.minimized = decodeFlexibleBool(from: c, forKey: .minimized) ?? false
        self.error = try c.decodeIfPresent(String.self, forKey: .error)
    }

    func toSidebarLayout() -> GeminiSidebarLayout? {
        guard ok, trusted else { return nil }
        let rect = window?.cgRect ?? .zero
        if !minimized && !isValidGeminiWindowSize(rect.size) {
            return nil
        }

        let resolvedSplitterX: CGFloat
        if splitterX > 0 {
            resolvedSplitterX = CGFloat(splitterX)
        } else if let sr = splitterRect, sr.x > 0 {
            resolvedSplitterX = CGFloat(sr.x)
        } else {
            resolvedSplitterX = 0
        }

        let resolvedSidebarW: CGFloat
        if sidebarW > 0 {
            resolvedSidebarW = CGFloat(sidebarW)
        } else if let sRect = sidebarRect, sRect.w > 0 {
            resolvedSidebarW = CGFloat(sRect.w)
        } else {
            resolvedSidebarW = 0
        }

        let resolvedTopOffset: CGFloat
        if let explicit = contentTopOffset, explicit > 0 {
            resolvedTopOffset = max(CGFloat(explicit), OverlayConstants.defaultTopInset)
        } else {
            let tbH = CGFloat(toolbarH ?? toolbarRect?.h ?? 0)
            let spOffset: CGFloat
            if let sy = splitterY ?? splitterRect?.y, sy > 0, rect.height > 0 {
                spOffset = CGFloat(sy) - rect.minY
            } else {
                spOffset = 0
            }
            resolvedTopOffset = max(OverlayConstants.defaultTopInset, max(tbH, spOffset))
        }

        return GeminiSidebarLayout(
            sidebarOpen: sidebarOpen,
            sidebarX: CGFloat(sidebarRect?.x ?? sidebarX),
            sidebarWidth: resolvedSidebarW,
            splitterX: resolvedSplitterX,
            contentTopOffset: resolvedTopOffset,
            windowRect: rect,
            title: title,
            minimized: minimized,
            isFullScreen: fullscreen,
            isFrontmost: isFrontmost,
            activeChatTitle: activeChatTitle,
            activeConvId: activeConvId
        )
    }
}

// MARK: - Pure Filtering, Multi-Project Tree Builder & URL Helpers

func buildGeminiLayoutURL(baseURL: String, pid: pid_t) -> URL? {
    guard pid > 0, var comps = URLComponents(string: baseURL) else { return nil }
    comps.path = "/api/overlay/gemini_layout"
    comps.queryItems = [URLQueryItem(name: "pid", value: String(pid))]
    return comps.url
}

func buildOverlayStateURL(baseURL: String, convId: String, selectedProject: String? = nil) -> URL? {
    guard var comps = URLComponents(string: baseURL) else { return nil }
    comps.path = "/api/overlay/state"
    var items = [URLQueryItem(name: "conv_id", value: convId)]
    if let proj = selectedProject?.trimmingCharacters(in: .whitespacesAndNewlines), !proj.isEmpty {
        items.append(URLQueryItem(name: "project", value: proj))
    }
    comps.queryItems = items
    return comps.url
}

func matchChatIdByWindowTitle(rawWindowTitle: String, chats: [ChatItem]) -> String? {
    if isNewChatWindowTitle(rawWindowTitle) { return nil }
    let target = normalizeConversationLabel(extractWindowConversationTitle(rawWindowTitle))
    guard !target.isEmpty else { return nil }

    let candidates: [(convId: String, label: String, updated: Double)] = chats.compactMap { chat in
        guard chat.convId.hasPrefix("c_") else { return nil }
        guard !chat.isPlaceholderTitle else { return nil }
        let lbl = normalizeConversationLabel(chat.displayTitle)
        guard !lbl.isEmpty else { return nil }
        return (chat.convId, lbl, chat.updatedEpoch ?? 0)
    }

    let exact = candidates.filter { $0.label == target }
    if exact.count == 1 {
        return exact[0].convId
    } else if exact.count > 1 {
        let sorted = exact.sorted { $0.updated > $1.updated }
        return sorted[0].updated > sorted[1].updated ? sorted[0].convId : nil
    }

    var prefixHits: [(convId: String, overlap: Int, updated: Double)] = []
    for cand in candidates {
        let minLen = min(cand.label.count, target.count)
        let maxLen = max(cand.label.count, target.count)
        guard minLen >= 6, maxLen > 0, Double(minLen) / Double(maxLen) >= 0.65 else { continue }
        if cand.label.hasPrefix(target) || target.hasPrefix(cand.label) {
            prefixHits.append((cand.convId, minLen, cand.updated))
        }
    }
    if !prefixHits.isEmpty {
        let maxOv = prefixHits.map(\.overlap).max() ?? 0
        let top = prefixHits.filter { $0.overlap == maxOv }
        if top.count == 1 { return top[0].convId }
        let sorted = top.sorted { $0.updated > $1.updated }
        return sorted[0].updated > sorted[1].updated ? sorted[0].convId : nil
    }

    var containsHits: [(convId: String, overlap: Int, updated: Double)] = []
    for cand in candidates {
        let minLen = min(cand.label.count, target.count)
        let maxLen = max(cand.label.count, target.count)
        guard minLen >= 8, maxLen > 0, Double(minLen) / Double(maxLen) >= 0.65 else { continue }
        if cand.label.contains(target) || target.contains(cand.label) {
            containsHits.append((cand.convId, minLen, cand.updated))
        }
    }
    if !containsHits.isEmpty {
        let maxOv = containsHits.map(\.overlap).max() ?? 0
        let top = containsHits.filter { $0.overlap == maxOv }
        if top.count == 1 { return top[0].convId }
        let sorted = top.sorted { $0.updated > $1.updated }
        return sorted[0].updated > sorted[1].updated ? sorted[0].convId : nil
    }
    return nil
}

func matchProjectChatId(rawWindowTitle: String, projectChats: [ProjectChatItem]) -> String? {
    matchChatIdByWindowTitle(rawWindowTitle: rawWindowTitle, chats: projectChats.map { $0.toChatItem() })
}

func abbreviateHomePath(_ path: String) -> String {
    guard !path.isEmpty else { return "" }
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    if path == home { return "~" }
    if path.hasPrefix(home + "/") {
        return "~" + String(path.dropFirst(home.count))
    }
    return path
}

func sortProjectsForDisplay(_ projects: [ProjectItem]) -> [ProjectItem] {
    projects.sorted { lhs, rhs in
        if lhs.pinned != rhs.pinned {
            return lhs.pinned && !rhs.pinned
        }
        if lhs.lastUsedEpoch != rhs.lastUsedEpoch {
            return lhs.lastUsedEpoch > rhs.lastUsedEpoch
        }
        return lhs.slug.localizedCaseInsensitiveCompare(rhs.slug) == .orderedAscending
    }
}

struct FilteredProjectNode: Identifiable, Equatable, Sendable {
    var id: String { project.slug }
    let project: ProjectItem
    let chats: [ChatItem]
    let totalChatCount: Int
    let matchedByProjectMetadata: Bool
    let busyCount: Int
}

struct SidebarTreeSnapshot: Equatable, Sendable {
    let projects: [FilteredProjectNode]
    let unassignedChats: [ChatItem]
    let isSearching: Bool
    let totalProjectChatsCount: Int
}

/// Pure global filter for the v2 collapsible multi-project tree + unassigned inbox.
func buildFilteredSidebarTree(
    state: OverlayStateResponse,
    query: String,
    busyConvIds: Set<String>
) -> SidebarTreeSnapshot {
    let q = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let isSearching = !q.isEmpty
    let nonArchived = sortProjectsForDisplay(state.projects.filter { !$0.archived })

    var nodes: [FilteredProjectNode] = []
    var totalProjectChats = 0

    for proj in nonArchived {
        let allChats = state.resolvedChats(forProject: proj)
        let chatTotal = max(proj.chatCount ?? 0, allChats.count)
        totalProjectChats += chatTotal
        let busyInProj = max(
            proj.busyCount ?? 0,
            allChats.filter { chat in
                chat.isBusy
                    || busyConvIds.contains(chat.convId)
                    || (chat.chatUuid.map { busyConvIds.contains($0) } ?? false)
            }.count
        )

        if !isSearching {
            nodes.append(FilteredProjectNode(
                project: proj,
                chats: allChats,
                totalChatCount: chatTotal,
                matchedByProjectMetadata: false,
                busyCount: busyInProj
            ))
            continue
        }

        let metaMatch = proj.slug.lowercased().contains(q)
            || proj.displayName.lowercased().contains(q)
            || proj.gitBranch.lowercased().contains(q)
            || proj.stack.lowercased().contains(q)
            || proj.rootPath.lowercased().contains(q)

        let matchingChats = allChats.filter { chat in
            chat.displayTitle.lowercased().contains(q)
                || chat.title.lowercased().contains(q)
                || chat.convId.lowercased().contains(q)
        }

        if metaMatch {
            nodes.append(FilteredProjectNode(
                project: proj,
                chats: matchingChats.isEmpty ? allChats : matchingChats,
                totalChatCount: chatTotal,
                matchedByProjectMetadata: true,
                busyCount: busyInProj
            ))
        } else if !matchingChats.isEmpty {
            nodes.append(FilteredProjectNode(
                project: proj,
                chats: matchingChats,
                totalChatCount: chatTotal,
                matchedByProjectMetadata: false,
                busyCount: busyInProj
            ))
        }
    }

    let rawInbox = state.resolvedUnassignedChats
    let filteredInbox: [ChatItem]
    if !isSearching {
        filteredInbox = rawInbox
    } else {
        filteredInbox = rawInbox.filter { chat in
            chat.displayTitle.lowercased().contains(q)
                || chat.title.lowercased().contains(q)
                || chat.convId.lowercased().contains(q)
        }
    }

    return SidebarTreeSnapshot(
        projects: nodes,
        unassignedChats: filteredInbox,
        isSearching: isSearching,
        totalProjectChatsCount: totalProjectChats
    )
}

func formatRelativeChatTime(_ epoch: Double?, now: Double = Date().timeIntervalSince1970) -> String {
    guard let epoch, epoch > 1_000_000_000 else { return "" }
    let delta = max(0, now - epoch)
    if delta < 90 { return "刚刚" }
    if delta < 3600 { return "\(Int(delta / 60))m" }
    if delta < 86400 { return "\(Int(delta / 3600))h" }
    if delta < 86400 * 7 { return "\(Int(delta / 86400))d" }
    let date = Date(timeIntervalSince1970: epoch)
    let cal = Calendar.current
    let month = cal.component(.month, from: date)
    let day = cal.component(.day, from: date)
    return String(format: "%02d-%02d", month, day)
}

// MARK: - Overlay API Client

final class OverlayAPIClient: @unchecked Sendable {
    static let sharedDecoder = JSONDecoder()
    let baseURL: String
    let tokenURL: URL
    private let session: URLSession
    private let tokenLock = NSLock()
    private var cachedToken: String = ""

    init(
        baseURL: String = ProcessInfo.processInfo.environment["FAST_HOST_OVERLAY_URL"] ?? OverlayConstants.defaultBaseURL,
        tokenURL: URL? = nil
    ) {
        self.baseURL = baseURL
        if let explicit = tokenURL {
            self.tokenURL = explicit
        } else if let envPath = ProcessInfo.processInfo.environment["FAST_HOST_OVERLAY_TOKEN_PATH"], !envPath.isEmpty {
            self.tokenURL = URL(fileURLWithPath: envPath)
        } else {
            self.tokenURL = FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent(OverlayConstants.defaultTokenRelPath)
        }
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 8
        cfg.timeoutIntervalForResource = 65
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        self.session = URLSession(configuration: cfg)
    }

    private func loadToken(forceReload: Bool = false) -> String {
        tokenLock.lock()
        defer { tokenLock.unlock() }
        if !forceReload && !cachedToken.isEmpty {
            return cachedToken
        }
        if let raw = try? String(contentsOf: tokenURL, encoding: .utf8) {
            let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                cachedToken = trimmed
                return trimmed
            }
        }
        return cachedToken
    }

    private func performRequest(_ baseReq: URLRequest, retriedAuth: Bool = false) async throws -> (Data, HTTPURLResponse) {
        var req = baseReq
        let token = loadToken(forceReload: retriedAuth)
        if !token.isEmpty {
            req.setValue(token, forHTTPHeaderField: "X-Overlay-Token")
        }
        let (data, resp) = try await session.data(for: req)
        guard let http = resp as? HTTPURLResponse else {
            throw URLError(.badServerResponse)
        }
        if http.statusCode == 403 && !retriedAuth {
            return try await performRequest(baseReq, retriedAuth: true)
        }
        return (data, http)
    }

    func fetchState(convId: String, selectedProject: String? = nil) async throws -> OverlayStateResponse {
        guard let url = buildOverlayStateURL(baseURL: baseURL, convId: convId, selectedProject: selectedProject) else {
            throw URLError(.badURL)
        }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 6
        let (data, http) = try await performRequest(req)
        if http.statusCode == 403 {
            return OverlayStateResponse(
                ok: false,
                convId: convId,
                error: "鉴权失败 (403)：请确认网关已启动并生成 overlay_token"
            )
        }
        return try Self.sharedDecoder.decode(OverlayStateResponse.self, from: data)
    }

    func fetchGeminiLayout(pid: pid_t) async throws -> GeminiLayoutResponse {
        guard let url = buildGeminiLayoutURL(baseURL: baseURL, pid: pid) else {
            throw URLError(.badURL)
        }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 1.5
        let (data, http) = try await performRequest(req)
        guard http.statusCode == 200 else {
            return GeminiLayoutResponse(ok: false, trusted: false, error: "HTTP \(http.statusCode)")
        }
        return try Self.sharedDecoder.decode(GeminiLayoutResponse.self, from: data)
    }

    func performAction(_ payload: [String: Any], timeout: TimeInterval = 12) async throws -> OverlayActionResponse {
        guard let url = URL(string: baseURL + "/api/overlay/action") else {
            throw URLError(.badURL)
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = timeout
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: payload, options: [])
        let (data, http) = try await performRequest(req)
        if http.statusCode == 403 {
            throw NSError(domain: "OverlayAPI", code: 403, userInfo: [NSLocalizedDescriptionKey: "Overlay Token 无效 (403)"])
        }
        if let decoded = try? Self.sharedDecoder.decode(OverlayActionResponse.self, from: data) {
            return decoded
        }
        let bodyText = String(data: data, encoding: .utf8) ?? ""
        throw NSError(
            domain: "OverlayAPI",
            code: http.statusCode,
            userInfo: [NSLocalizedDescriptionKey: "HTTP \(http.statusCode): \(bodyText.prefix(120))"]
        )
    }
}

// MARK: - Window & Optional Accessibility Helpers (Zero-TCC Docking + Optional AXObserver)

struct SendableAXElement: @unchecked Sendable {
    let element: AXUIElement
}

enum AXHelper {
    private static let skipRecurseRoles: Set<String> = [
        "AXMenuBar", "AXScrollBar", "AXStaticText", "AXLink",
        "AXImage", "AXTextArea", "AXTextField", "AXHeading", "AXColumn", "AXWebArea"
    ]

    static func attr(_ el: AXUIElement, _ name: String) -> AnyObject? {
        var value: AnyObject?
        return AXUIElementCopyAttributeValue(el, name as CFString, &value) == .success ? value : nil
    }

    static func string(_ el: AXUIElement, _ name: String) -> String {
        (attr(el, name) as? String) ?? ""
    }

    static func bool(_ el: AXUIElement, _ name: String) -> Bool {
        if let b = attr(el, name) as? Bool { return b }
        if let n = attr(el, name) as? NSNumber { return n.boolValue }
        return false
    }

    static func point(_ el: AXUIElement, _ name: String) -> CGPoint? {
        guard let val = attr(el, name), CFGetTypeID(val) == AXValueGetTypeID() else { return nil }
        var pt = CGPoint.zero
        return AXValueGetValue(val as! AXValue, .cgPoint, &pt) ? pt : nil
    }

    static func size(_ el: AXUIElement, _ name: String) -> CGSize? {
        guard let val = attr(el, name), CFGetTypeID(val) == AXValueGetTypeID() else { return nil }
        var sz = CGSize.zero
        return AXValueGetValue(val as! AXValue, .cgSize, &sz) ? sz : nil
    }

    static func element(_ el: AXUIElement, _ name: String) -> AXUIElement? {
        guard let val = attr(el, name), CFGetTypeID(val) == AXUIElementGetTypeID() else { return nil }
        return (val as! AXUIElement)
    }

    static func children(_ el: AXUIElement) -> [AXUIElement] {
        (attr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? []
    }

    static func findRunningGeminiApp() -> NSRunningApplication? {
        if let exact = NSRunningApplication.runningApplications(withBundleIdentifier: OverlayConstants.geminiBundleID).first(where: { !$0.isTerminated }) {
            return exact
        }
        return NSWorkspace.shared.runningApplications.first {
            !$0.isTerminated && ($0.bundleIdentifier?.lowercased() == OverlayConstants.geminiBundleIDLower)
        }
    }

    struct GeminiWindowSnapshot {
        let windowElement: AXUIElement
        let axRect: CGRect
        let rawTitle: String
        let isFullScreen: Bool
    }

    struct GeminiCGWindowSnapshot {
        let cgWindowID: CGWindowID
        let axRect: CGRect
    }

    /// Works with ZERO TCC permissions: reads Gemini's exact live onscreen frame and window ID on the current Space.
    /// When `preferredRect` is provided (from AX/remote layout), selects the closest matching onscreen window
    /// to avoid multi-window / MiniChat mismatches.
    static func mainVisibleCGWindow(
        for pid: pid_t,
        preferredWindowID: CGWindowID? = nil,
        preferredRect: CGRect? = nil
    ) -> GeminiCGWindowSnapshot? {
        guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }
        var candidates: [GeminiCGWindowSnapshot] = []
        for item in list {
            guard let ownerPID = item[kCGWindowOwnerPID as String] as? pid_t, ownerPID == pid else { continue }
            let layer = (item[kCGWindowLayer as String] as? Int) ?? -1
            guard layer == 0 else { continue }
            guard let winNum = item[kCGWindowNumber as String] as? UInt32 else { continue }
            guard let boundsDict = item[kCGWindowBounds as String] as? NSDictionary else { continue }
            var rect = CGRect.zero
            guard CGRectMakeWithDictionaryRepresentation(boundsDict, &rect) else { continue }
            guard isValidGeminiWindowSize(rect.size) else { continue }
            candidates.append(GeminiCGWindowSnapshot(cgWindowID: CGWindowID(winNum), axRect: rect))
        }
        guard !candidates.isEmpty else { return nil }

        if let prefID = preferredWindowID,
           let matchedByID = candidates.first(where: { $0.cgWindowID == prefID }) {
            return matchedByID
        }

        if let pref = preferredRect, isValidGeminiWindowSize(pref.size) {
            if let closest = candidates.min(by: { lhs, rhs in
                let dl = abs(lhs.axRect.minX - pref.minX) + abs(lhs.axRect.minY - pref.minY)
                    + abs(lhs.axRect.width - pref.width) + abs(lhs.axRect.height - pref.height)
                let dr = abs(rhs.axRect.minX - pref.minX) + abs(rhs.axRect.minY - pref.minY)
                    + abs(rhs.axRect.width - pref.width) + abs(rhs.axRect.height - pref.height)
                return dl < dr
            }) {
                let d = abs(closest.axRect.minX - pref.minX) + abs(closest.axRect.minY - pref.minY)
                    + abs(closest.axRect.width - pref.width) + abs(closest.axRect.height - pref.height)
                if d < 120 { return closest }
            }
        }
        return candidates.max(by: { ($0.axRect.width * $0.axRect.height) < ($1.axRect.width * $1.axRect.height) })
    }

    static func mainVisibleWindow(in app: NSRunningApplication) -> GeminiWindowSnapshot? {
        let axApp = AXUIElementCreateApplication(app.processIdentifier)

        func snapshotIfValid(_ w: AXUIElement) -> GeminiWindowSnapshot? {
            if bool(w, kAXMinimizedAttribute) { return nil }
            let subrole = string(w, kAXSubroleAttribute)
            if !subrole.isEmpty && subrole != "AXStandardWindow" { return nil }
            guard let pos = point(w, kAXPositionAttribute),
                  let sz = size(w, kAXSizeAttribute),
                  isValidGeminiWindowSize(sz) else {
                return nil
            }
            let title = string(w, kAXTitleAttribute)
            let isFS = bool(w, "AXFullScreen")
            return GeminiWindowSnapshot(windowElement: w, axRect: CGRect(origin: pos, size: sz), rawTitle: title, isFullScreen: isFS)
        }

        if let focused = element(axApp, kAXFocusedWindowAttribute), let snap = snapshotIfValid(focused) {
            return snap
        }
        if let main = element(axApp, kAXMainWindowAttribute), let snap = snapshotIfValid(main) {
            return snap
        }
        guard let rawWindows = attr(axApp, kAXWindowsAttribute) as? [AXUIElement] else {
            return nil
        }
        let valid = rawWindows.compactMap(snapshotIfValid)
        return valid.max(by: { ($0.axRect.width * $0.axRect.height) < ($1.axRect.width * $1.axRect.height) })
    }

    private static let layoutSkipRoles: Set<String> = [
        "AXOutline", "AXTable", "AXWebArea", "AXStaticText",
        "AXTextArea", "AXTextField", "AXMenuBar",
        "AXButton", "AXImage", "AXScrollBar", "AXLink"
    ]

    static func readSidebarLayout(in window: AXUIElement, winRect: CGRect, title: String, isFullScreen: Bool = false) -> GeminiSidebarLayout {
        var toolbarH: CGFloat = 0
        for child in children(window).prefix(12) {
            if string(child, kAXRoleAttribute) == "AXToolbar",
               let sz = size(child, kAXSizeAttribute) {
                toolbarH = max(toolbarH, sz.height)
            }
        }

        func findSplitGroup(_ el: AXUIElement, depth: Int) -> AXUIElement? {
            if depth > 4 { return nil }
            let role = string(el, kAXRoleAttribute)
            if role == "AXSplitGroup" { return el }
            if depth > 0 && (layoutSkipRoles.contains(role) || role == "AXToolbar") { return nil }
            for child in children(el).prefix(12) {
                if let found = findSplitGroup(child, depth: depth + 1) {
                    return found
                }
            }
            return nil
        }

        let winX = winRect.minX
        let winY = winRect.minY
        let winW = winRect.width
        let maxSidebarW = winW * OverlayConstants.sidebarMaxWidthFraction

        guard let splitGroup = findSplitGroup(window, depth: 0) else {
            return GeminiSidebarLayout(
                sidebarOpen: false,
                sidebarX: winX,
                sidebarWidth: 0,
                splitterX: 0,
                contentTopOffset: max(OverlayConstants.defaultTopInset, toolbarH),
                windowRect: winRect,
                title: title,
                minimized: false,
                isFullScreen: isFullScreen
            )
        }

        var splitterX: CGFloat? = nil
        var splitterY: CGFloat? = nil
        var leftSidebarX: CGFloat? = nil
        var leftSidebarW: CGFloat? = nil

        for child in children(splitGroup).prefix(12) {
            let role = string(child, kAXRoleAttribute)
            if role == "AXSplitter" {
                if let pos = point(child, kAXPositionAttribute) {
                    splitterX = pos.x
                    splitterY = pos.y
                }
                continue
            }
            if role == "AXGroup" || role == "AXScrollArea" {
                if let pos = point(child, kAXPositionAttribute),
                   let sz = size(child, kAXSizeAttribute),
                   pos.x <= winX + 24,
                   sz.width > OverlayConstants.sidebarMinNativeWidth,
                   sz.width <= maxSidebarW {
                    if leftSidebarW == nil || pos.x < (leftSidebarX ?? .greatestFiniteMagnitude) {
                        leftSidebarX = pos.x
                        leftSidebarW = sz.width
                    }
                }
            }
        }

        let splitterWidth = splitterX.map { $0 - winX }
        let splitterValid: Bool
        if let sw = splitterWidth {
            splitterValid = sw > OverlayConstants.sidebarMinNativeWidth && sw <= maxSidebarW
        } else {
            splitterValid = true
        }

        let sidebarOpen = (leftSidebarW != nil) && splitterValid
        let effectiveWidth: CGFloat
        if !sidebarOpen {
            effectiveWidth = 0
        } else if let sw = splitterWidth, sw > OverlayConstants.sidebarMinNativeWidth && sw <= maxSidebarW {
            effectiveWidth = sw
        } else {
            effectiveWidth = leftSidebarW ?? 0
        }

        let splitterTopOffset = splitterY.map { $0 - winY } ?? 0
        let contentTop = max(OverlayConstants.defaultTopInset, max(toolbarH, splitterTopOffset))

        return GeminiSidebarLayout(
            sidebarOpen: sidebarOpen,
            sidebarX: sidebarOpen ? (leftSidebarX ?? winX) : winX,
            sidebarWidth: effectiveWidth,
            splitterX: splitterX ?? 0,
            contentTopOffset: contentTop,
            windowRect: winRect,
            title: title,
            minimized: false,
            isFullScreen: isFullScreen
        )
    }

    static func readGeminiSidebarLayout(in app: NSRunningApplication) -> GeminiSidebarLayout? {
        let axApp = AXUIElementCreateApplication(app.processIdentifier)

        func candidateWindow(_ w: AXUIElement) -> GeminiSidebarLayout? {
            let subrole = string(w, kAXSubroleAttribute)
            if !subrole.isEmpty && subrole != "AXStandardWindow" { return nil }
            let title = string(w, kAXTitleAttribute)
            let isFS = bool(w, "AXFullScreen")
            if bool(w, kAXMinimizedAttribute) {
                return GeminiSidebarLayout(
                    sidebarOpen: false,
                    sidebarX: 0,
                    sidebarWidth: 0,
                    splitterX: 0,
                    windowRect: .zero,
                    title: title,
                    minimized: true,
                    isFullScreen: isFS
                )
            }
            guard let pos = point(w, kAXPositionAttribute),
                  let sz = size(w, kAXSizeAttribute),
                  isValidGeminiWindowSize(sz) else {
                return nil
            }
            return readSidebarLayout(in: w, winRect: CGRect(origin: pos, size: sz), title: title, isFullScreen: isFS)
        }

        if let focused = element(axApp, kAXFocusedWindowAttribute), let layout = candidateWindow(focused) {
            return layout
        }
        if let main = element(axApp, kAXMainWindowAttribute), let layout = candidateWindow(main) {
            return layout
        }
        guard let rawWindows = attr(axApp, kAXWindowsAttribute) as? [AXUIElement] else {
            return nil
        }
        let layouts = rawWindows.compactMap(candidateWindow)
        if let visibleBest = layouts
            .filter({ !$0.minimized })
            .max(by: { ($0.windowRect.width * $0.windowRect.height) < ($1.windowRect.width * $1.windowRect.height) }) {
            return visibleBest
        }
        return layouts.first
    }

    struct LocalAXLayoutSnapshot: @unchecked Sendable {
        let windowElement: AXUIElement?
        let layout: GeminiSidebarLayout
    }

    static func readLocalAXSnapshot(pid: pid_t) -> LocalAXLayoutSnapshot? {
        guard pid > 0, let app = NSRunningApplication(processIdentifier: pid), !app.isTerminated else {
            return nil
        }
        if let axSnap = mainVisibleWindow(in: app) {
            let layout = readSidebarLayout(
                in: axSnap.windowElement,
                winRect: axSnap.axRect,
                title: axSnap.rawTitle,
                isFullScreen: axSnap.isFullScreen
            )
            return LocalAXLayoutSnapshot(windowElement: axSnap.windowElement, layout: layout)
        }
        if let fallbackLayout = readGeminiSidebarLayout(in: app) {
            return LocalAXLayoutSnapshot(windowElement: nil, layout: fallbackLayout)
        }
        return nil
    }

    static func scanSidebarConversations(in window: AXUIElement) -> [SidebarConvItem] {
        let winX = point(window, kAXPositionAttribute)?.x ?? 0
        let winW = size(window, kAXSizeAttribute)?.width ?? 1200

        func runPass(splitToleranceX: CGFloat) -> [SidebarConvItem] {
            var results: [SidebarConvItem] = []
            var visited = 0
            let maxVisited = 1500
            let maxDepth = 16
            let maxItems = 160

            func walk(_ el: AXUIElement, _ depth: Int) {
                if visited >= maxVisited || depth > maxDepth || results.count >= maxItems { return }
                visited += 1
                let role = string(el, kAXRoleAttribute)
                if skipRecurseRoles.contains(role) { return }

                if role == "AXButton" {
                    let ident = string(el, kAXIdentifierAttribute)
                    if let convId = extractConvId(fromSidebarIdentifier: ident) {
                        results.append(SidebarConvItem(
                            identifier: ident,
                            convId: convId,
                            title: string(el, kAXTitleAttribute),
                            description: string(el, kAXDescriptionAttribute),
                            isSelected: bool(el, kAXSelectedAttribute)
                        ))
                        return
                    }
                    // Allow 1 level inside composite buttons if identifier is on child
                    if depth < maxDepth {
                        for child in children(el).prefix(4) {
                            let cIdent = string(child, kAXIdentifierAttribute)
                            if let convId = extractConvId(fromSidebarIdentifier: cIdent) {
                                results.append(SidebarConvItem(
                                    identifier: cIdent,
                                    convId: convId,
                                    title: string(child, kAXTitleAttribute),
                                    description: string(child, kAXDescriptionAttribute),
                                    isSelected: bool(child, kAXSelectedAttribute) || bool(el, kAXSelectedAttribute)
                                ))
                                break
                            }
                        }
                    }
                    return
                }

                let kids = children(el)
                if role == "AXSplitGroup" {
                    let sidebarCandidate = kids
                        .filter { string($0, kAXRoleAttribute) != "AXSplitter" }
                        .min(by: {
                            (point($0, kAXPositionAttribute)?.x ?? .greatestFiniteMagnitude)
                                < (point($1, kAXPositionAttribute)?.x ?? .greatestFiniteMagnitude)
                        })
                    if let candidate = sidebarCandidate {
                        let cx = point(candidate, kAXPositionAttribute)?.x ?? winX
                        if cx <= winX + splitToleranceX {
                            walk(candidate, depth + 1)
                            return
                        }
                    }
                }
                for child in kids {
                    walk(child, depth + 1)
                }
            }
            walk(window, 0)
            return results
        }

        let firstPass = runPass(splitToleranceX: 48)
        if !firstPass.isEmpty { return firstPass }
        return runPass(splitToleranceX: max(220, floor(winW * 0.35)))
    }
}

// MARK: - ViewModel

struct ToastBanner: Equatable {
    enum Kind { case info, success, failure }
    let id = UUID()
    let kind: Kind
    let text: String
}

@MainActor
final class OverlayViewModel: ObservableObject {
    @Published var isSidebarVisible: Bool = true {
        didSet {
            if oldValue != isSidebarVisible {
                onLayoutInvalidated?()
                if isSidebarVisible {
                    Task { await self.refreshState(force: true) }
                } else {
                    isCreatingProject = false
                    isTodoDrawerOpen = false
                    renamingChatId = nil
                    onResignKeyRequested?()
                }
            }
        }
    }

    @Published var currentSidebarWidth: CGFloat = OverlayConstants.sidebarDefaultWidth
    @Published var isFullScreen: Bool = false

    // Zone 1: Global Filter + Create Project
    @Published var searchQuery: String = "" {
        didSet {
            if oldValue != searchQuery {
                cachedTree = nil
            }
        }
    }
    @Published var searchFocusTrigger: Int = 0
    @Published var isCreatingProject: Bool = false {
        didSet {
            if isCreatingProject {
                newProjectFocusTrigger &+= 1
            } else {
                newProjectSlug = ""
                newProjectDescription = ""
            }
        }
    }
    @Published var newProjectSlug: String = ""
    @Published var newProjectDescription: String = ""
    @Published var newProjectFocusTrigger: Int = 0

    // Zone 2: Multi-Project Collapsible Tree State
    @Published var expandedProjectSlugs: Set<String> = []
    @Published var isInboxExpanded: Bool = false
    @Published var renamingChatId: String? = nil
    @Published var renamingChatTitle: String = ""
    @Published var renameFocusTrigger: Int = 0

    // Zone 3: Scoped Todo Drawer
    @Published var isTodoDrawerOpen: Bool = false {
        didSet {
            if isTodoDrawerOpen {
                todoInputFocusTrigger &+= 1
            } else {
                newTodoText = ""
            }
        }
    }
    @Published var todoTargetSlug: String = ""
    @Published var newTodoText: String = ""
    @Published var todoInputFocusTrigger: Int = 0

    // Active / Live State
    @Published var optimisticClickedConvId: String = ""
    @Published var optimisticClickedAt: Date = .distantPast
    @Published var layoutActiveConvId: String = ""
    @Published var remoteWindowTitle: String = ""
    @Published var selectedChatId: String = ""
    @Published var conversation: ConversationIdentity = ConversationIdentity(
        convId: OverlayConstants.pendingNewChatConvId,
        label: "新对话",
        isNewChat: true,
        isGlobalFallback: true
    )

    @Published var state: OverlayStateResponse = .empty {
        didSet {
            invalidateDerivedCaches()
        }
    }
    @Published var isGatewayOnline: Bool = false
    @Published var isRefreshing: Bool = false
    @Published var verifyingSlug: String? = nil
    @Published var toast: ToastBanner? = nil
    @Published var axTrusted: Bool = AXIsProcessTrusted()

    var isPreviewRenderMode: Bool = false

    let api: OverlayAPIClient
    var onLayoutInvalidated: (() -> Void)?
    var onRequestKeyWindow: (() -> Void)?
    var onRequestDirectoryPicker: (() -> Void)?
    var onResignKeyRequested: (() -> Void)?

    private var toastDismissTask: Task<Void, Never>?
    private var lastFetchAt: Date = .distantPast
    private var fetchTask: Task<Void, Never>?
    private var fetchGeneration: UInt64 = 0
    private(set) var mutationEpoch: UInt64 = 0
    private var activeMutationCount: Int = 0
    private var hasInitializedExpansionDefaults: Bool = false
    private var hasUserToggledInbox: Bool = false
    private var lastSyncedCatalogSignature: String = ""
    private var lastCatalogSyncAt: Date = .distantPast
    private var catalogSyncInFlight: Bool = false

    // O(1) derived caches eliminating O(P * C^2) SwiftUI body recomputation
    private var cachedTree: SidebarTreeSnapshot?
    private var cachedBusyIds: Set<String>?
    private var cachedCanonicalMap: [String: String]?
    private var cachedNonArchivedProjects: [ProjectItem]?

    private static let optimisticClickWindow: TimeInterval = 3.0

    init(api: OverlayAPIClient = OverlayAPIClient(), loadPersistedState: Bool = true) {
        self.api = api
        if loadPersistedState {
            let defaults = UserDefaults.standard
            if defaults.bool(forKey: OverlayConstants.hasSavedExpandedStateKey),
               let saved = defaults.stringArray(forKey: OverlayConstants.expandedProjectSlugsKey) {
                self.expandedProjectSlugs = Set(saved)
                self.hasInitializedExpansionDefaults = true
            }
            if defaults.bool(forKey: OverlayConstants.hasSavedInboxStateKey) {
                self.isInboxExpanded = defaults.bool(forKey: OverlayConstants.inboxExpandedKey)
                self.hasUserToggledInbox = true
            }
        }
    }

    private func invalidateDerivedCaches() {
        cachedTree = nil
        cachedBusyIds = nil
        cachedCanonicalMap = nil
        cachedNonArchivedProjects = nil
    }

    var isMutating: Bool {
        activeMutationCount > 0
    }

    var busyConvIdSet: Set<String> {
        if let cached = cachedBusyIds { return cached }
        var ids = Set(state.busyConvIds)
        for chat in state.allKnownChats where chat.isBusy {
            ids.insert(chat.convId)
            if let uuid = chat.chatUuid, !uuid.isEmpty {
                ids.insert(uuid)
            }
        }
        cachedBusyIds = ids
        return ids
    }

    /// Active Swarm worker count (>1 only when multiple conversations are concurrently busy in `state.busyConvIds`).
    var activeSwarmCount: Int {
        computeActiveSwarmCount(busyConvIds: state.busyConvIds)
    }

    private var canonicalLookupMap: [String: String] {
        if let cached = cachedCanonicalMap { return cached }
        var map: [String: String] = [:]
        let all = state.allKnownChats
        map.reserveCapacity(all.count * 2)
        for chat in all {
            map[chat.convId] = chat.convId
            if let uuid = chat.chatUuid, !uuid.isEmpty {
                map[uuid] = chat.convId
            }
        }
        cachedCanonicalMap = map
        return map
    }

    var effectiveContextProject: ProjectItem? {
        let nonArchived = nonArchivedSortedProjects
        if !todoTargetSlug.isEmpty, let matched = nonArchived.first(where: { $0.slug == todoTargetSlug }) {
            return matched
        }
        let active = effectiveActiveConvId
        if !active.isEmpty, let activeConv = nonArchived.first(where: { proj in
            state.resolvedChats(forProject: proj).contains(where: { $0.convId == active || $0.chatUuid == active })
        }) {
            return activeConv
        }
        if let selSlug = state.selectedProject?.slug ?? state.activeProject?.slug,
           let matched = nonArchived.first(where: { $0.slug == selSlug }) {
            return matched
        }
        return nonArchived.first
    }

    var effectiveTodoSlug: String {
        if !todoTargetSlug.isEmpty { return todoTargetSlug }
        return effectiveContextProject?.slug ?? state.selectedProject?.slug ?? state.activeProject?.slug ?? ""
    }

    var activeTodoProjectName: String {
        let slug = effectiveTodoSlug
        if let proj = state.projects.first(where: { $0.slug == slug }) {
            return proj.displayName
        }
        return slug.isEmpty ? "项目" : slug
    }

    var currentProjectOpenTodos: [TodoItem] {
        let slug = effectiveTodoSlug
        guard !slug.isEmpty else { return [] }
        return state.resolvedTodos(forProjectSlug: slug).filter { $0.status.lowercased() != "done" }
    }

    var currentProjectOpenTodosCount: Int {
        let slug = effectiveTodoSlug
        guard !slug.isEmpty else { return 0 }
        if let proj = state.projects.first(where: { $0.slug == slug }) {
            if let inlineTodos = proj.todos {
                return inlineTodos.filter { $0.status.lowercased() != "done" }.count
            }
            return proj.openTodos
        }
        return currentProjectOpenTodos.count
    }

    var nonArchivedSortedProjects: [ProjectItem] {
        if let cached = cachedNonArchivedProjects { return cached }
        let sorted = sortProjectsForDisplay(state.projects.filter { !$0.archived })
        cachedNonArchivedProjects = sorted
        return sorted
    }

    var treeSnapshot: SidebarTreeSnapshot {
        if let cached = cachedTree { return cached }
        let snap = buildFilteredSidebarTree(state: state, query: searchQuery, busyConvIds: busyConvIdSet)
        cachedTree = snap
        return snap
    }

    private var isWithinOptimisticClickWindow: Bool {
        !optimisticClickedConvId.isEmpty && Date().timeIntervalSince(optimisticClickedAt) < Self.optimisticClickWindow
    }

    var effectiveActiveConvId: String {
        if isWithinOptimisticClickWindow {
            return canonicalizeKnownConvId(optimisticClickedConvId)
        }
        if !layoutActiveConvId.isEmpty {
            return canonicalizeKnownConvId(layoutActiveConvId)
        }
        if !state.activeConvId.isEmpty {
            return canonicalizeKnownConvId(state.activeConvId)
        }
        if axTrusted && conversation.convId.hasPrefix("c_") {
            return canonicalizeKnownConvId(conversation.convId)
        }
        if !remoteWindowTitle.isEmpty {
            if isNewChatWindowTitle(remoteWindowTitle) {
                return ""
            }
            if let matched = matchChatIdByWindowTitle(rawWindowTitle: remoteWindowTitle, chats: state.allKnownChats) {
                return matched
            }
        }
        return canonicalizeKnownConvId(selectedChatId)
    }

    func canonicalizeKnownConvId(_ rawId: String) -> String {
        guard !rawId.isEmpty else { return "" }
        return canonicalLookupMap[rawId] ?? rawId
    }

    func isChatActive(_ chat: ChatItem) -> Bool {
        let active = effectiveActiveConvId
        if !active.isEmpty {
            return chat.convId == active || chat.chatUuid == active
        }
        return chat.isActive
    }

    func isChatBusy(_ chat: ChatItem) -> Bool {
        if chat.isBusy { return true }
        let busy = busyConvIdSet
        if busy.contains(chat.convId) { return true }
        if let uuid = chat.chatUuid, busy.contains(uuid) { return true }
        return false
    }

    func isProjectExpanded(_ slug: String) -> Bool {
        if !searchQuery.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return true
        }
        return expandedProjectSlugs.contains(slug)
    }

    var effectiveInboxExpanded: Bool {
        if !searchQuery.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return true
        }
        return isInboxExpanded
    }

    func toggleProjectExpanded(_ slug: String) {
        if expandedProjectSlugs.contains(slug) {
            expandedProjectSlugs.remove(slug)
        } else {
            expandedProjectSlugs.insert(slug)
        }
        if todoTargetSlug.isEmpty {
            todoTargetSlug = slug
        }
        persistExpandedSlugs()
    }

    func ensureProjectExpanded(_ slug: String) {
        guard !slug.isEmpty else { return }
        if !expandedProjectSlugs.contains(slug) {
            expandedProjectSlugs.insert(slug)
            persistExpandedSlugs()
        }
    }

    func ensureInboxExpanded() {
        if !isInboxExpanded {
            isInboxExpanded = true
            let defaults = UserDefaults.standard
            defaults.set(true, forKey: OverlayConstants.hasSavedInboxStateKey)
            defaults.set(true, forKey: OverlayConstants.inboxExpandedKey)
        }
    }

    func toggleInboxExpanded() {
        isInboxExpanded.toggle()
        hasUserToggledInbox = true
        let defaults = UserDefaults.standard
        defaults.set(true, forKey: OverlayConstants.hasSavedInboxStateKey)
        defaults.set(isInboxExpanded, forKey: OverlayConstants.inboxExpandedKey)
    }

    private func persistExpandedSlugs() {
        let defaults = UserDefaults.standard
        defaults.set(true, forKey: OverlayConstants.hasSavedExpandedStateKey)
        defaults.set(Array(expandedProjectSlugs).sorted(), forKey: OverlayConstants.expandedProjectSlugsKey)
    }

    private func applyDefaultExpansionIfNeeded(for response: OverlayStateResponse) {
        let nonArchived = sortProjectsForDisplay(response.projects.filter { !$0.archived })
        guard !nonArchived.isEmpty else { return }

        if !hasInitializedExpansionDefaults {
            hasInitializedExpansionDefaults = true
            var initial = Set<String>()
            for p in nonArchived where p.pinned || p.active {
                initial.insert(p.slug)
            }
            if let sel = response.selectedProject?.slug, !sel.isEmpty {
                initial.insert(sel)
            }
            for p in nonArchived where !response.resolvedChats(forProject: p).isEmpty {
                if initial.count >= 4 { break }
                initial.insert(p.slug)
            }
            if initial.isEmpty, let first = nonArchived.first {
                initial.insert(first.slug)
            }
            expandedProjectSlugs = initial
            persistExpandedSlugs()
        }

        if !hasUserToggledInbox {
            isInboxExpanded = true
        }
    }

    func updateRemoteLayoutIdentity(rawTitle: String, activeConvId: String?) {
        let trimmedTitle = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        if remoteWindowTitle != trimmedTitle {
            remoteWindowTitle = trimmedTitle
        }
        let rawTrimmedConv = (activeConvId ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let canonicalConv = rawTrimmedConv.isEmpty ? "" : canonicalizeKnownConvId(rawTrimmedConv)
        if canonicalConv.hasPrefix("c_") {
            if isWithinOptimisticClickWindow && canonicalConv != canonicalizeKnownConvId(optimisticClickedConvId) {
                return
            }
            if isWithinOptimisticClickWindow && canonicalConv == canonicalizeKnownConvId(optimisticClickedConvId) {
                optimisticClickedConvId = ""
            }
            if layoutActiveConvId != canonicalConv {
                layoutActiveConvId = canonicalConv
                selectedChatId = canonicalConv
            }
        } else if !trimmedTitle.isEmpty {
            if isNewChatWindowTitle(trimmedTitle) {
                if !isWithinOptimisticClickWindow {
                    layoutActiveConvId = ""
                    selectedChatId = ""
                }
            } else if !isWithinOptimisticClickWindow,
                      let matched = matchChatIdByWindowTitle(rawWindowTitle: trimmedTitle, chats: state.allKnownChats) {
                layoutActiveConvId = matched
                selectedChatId = matched
            }
        }
    }

    func updateConversation(_ newIdentity: ConversationIdentity) {
        guard newIdentity != conversation else { return }
        conversation = newIdentity
        if !isWithinOptimisticClickWindow {
            let canon = canonicalizeKnownConvId(newIdentity.convId)
            if canon.hasPrefix("c_") {
                selectedChatId = canon
            } else if newIdentity.isNewChat && axTrusted {
                selectedChatId = ""
                layoutActiveConvId = ""
            }
        }
        refreshIfStale(minInterval: 0.8)
    }

    func refreshIfStale(minInterval: TimeInterval? = nil) {
        guard !isMutating else { return }
        let interval = minInterval ?? (busyConvIdSet.isEmpty ? 4.0 : 2.0)
        guard Date().timeIntervalSince(lastFetchAt) >= interval else { return }
        Task { await self.refreshState() }
    }

    func refreshState(force: Bool = false, explicitProject: String? = nil) async {
        if !force && (fetchTask != nil || isMutating) { return }
        fetchTask?.cancel()
        fetchGeneration &+= 1
        let myGen = fetchGeneration
        let startEpoch = mutationEpoch
        let convId = conversation.convId
        let queryProj = explicitProject ?? (todoTargetSlug.isEmpty ? nil : todoTargetSlug)

        if force {
            isRefreshing = true
        }

        let task = Task { @MainActor in
            defer {
                if self.fetchGeneration == myGen {
                    self.fetchTask = nil
                    self.isRefreshing = false
                }
            }
            do {
                let resp = try await self.api.fetchState(convId: convId, selectedProject: queryProj)
                guard !Task.isCancelled, self.fetchGeneration == myGen else { return }
                // Discard stale snapshots if a local optimistic mutation occurred mid-flight!
                if !force && self.mutationEpoch != startEpoch { return }
                self.lastFetchAt = Date()
                if resp.ok {
                    self.state = resp
                    self.isGatewayOnline = true
                    self.applyDefaultExpansionIfNeeded(for: resp)
                    if !resp.activeConvId.isEmpty && !self.isWithinOptimisticClickWindow {
                        self.selectedChatId = self.canonicalizeKnownConvId(resp.activeConvId)
                    }
                } else {
                    self.isGatewayOnline = false
                    if let err = resp.error, !err.isEmpty {
                        self.showToast(.failure, err, duration: 4.5)
                    }
                }
            } catch is CancellationError {
                return
            } catch {
                guard self.fetchGeneration == myGen else { return }
                self.isGatewayOnline = false
                self.lastFetchAt = Date()
            }
        }
        fetchTask = task
        await task.value
    }

    func showToast(_ kind: ToastBanner.Kind, _ text: String, duration: TimeInterval = 2.8) {
        toastDismissTask?.cancel()
        let banner = ToastBanner(kind: kind, text: text)
        toast = banner
        toastDismissTask = Task { @MainActor in
            try? await Task.sleep(nanoseconds: UInt64(duration * 1_000_000_000))
            if !Task.isCancelled && self.toast?.id == banner.id {
                self.toast = nil
            }
        }
    }

    private func beginMutation() {
        mutationEpoch &+= 1
        activeMutationCount += 1
    }

    private func endMutation() {
        activeMutationCount = max(0, activeMutationCount - 1)
    }

    // MARK: - Focus & Search Actions

    func focusSearchBar() {
        if !isSidebarVisible {
            isSidebarVisible = true
        }
        onRequestKeyWindow?()
        searchFocusTrigger &+= 1
    }

    func finishActiveRenameIfNeeded() {
        guard renamingChatId != nil else { return }
        let trimmed = renamingChatTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty {
            cancelRenameChat()
        } else {
            commitRenameChat()
        }
    }

    // MARK: - Project & Chat Actions (0ms Optimistic Engine)

    func openChat(_ chat: ChatItem, projectSlug: String? = nil) {
        let canonId = canonicalizeKnownConvId(chat.convId)
        guard let url = buildGeminiConversationURL(convId: canonId) else {
            showToast(.failure, "无效的对话 ID")
            return
        }
        optimisticClickedConvId = canonId
        optimisticClickedAt = Date()
        selectedChatId = canonId
        layoutActiveConvId = canonId
        if let slug = projectSlug, !slug.isEmpty {
            todoTargetSlug = slug
        }
        onResignKeyRequested?()
        openGeminiURL(url)
    }

    /// Instantaneous new chat launch: opens Gemini immediately after a 250ms head-start for `prepare_new_chat`
    /// while finishing binding asynchronously so the UI NEVER stalls for 5-10s!
    func startNewChat(in project: ProjectItem) {
        let slug = project.slug
        guard !slug.isEmpty else { return }
        ensureProjectExpanded(slug)
        todoTargetSlug = slug
        optimisticClickedConvId = ""
        optimisticClickedAt = .distantPast
        layoutActiveConvId = ""
        selectedChatId = ""
        onResignKeyRequested?()

        let targetURL = buildGeminiNewChatURL()

        Task { @MainActor in
            beginMutation()
            var didOpen = false

            let openFallback = Task { @MainActor in
                try? await Task.sleep(nanoseconds: 220_000_000)
                if !didOpen {
                    didOpen = true
                    self.openGeminiURL(targetURL)
                }
            }

            do {
                let res = try await api.performAction([
                    "op": "prepare_new_chat",
                    "slug": slug
                ], timeout: 2.5)
                if !res.ok {
                    _ = try? await api.performAction([
                        "op": "bind_conv",
                        "conv_id": OverlayConstants.pendingNewChatConvId,
                        "slug": slug,
                        "sync_active": true
                    ], timeout: 2.5)
                }
            } catch {
                showToast(.failure, "预绑定稍慢，已先打开新对话", duration: 2.2)
            }

            openFallback.cancel()
            if !didOpen {
                didOpen = true
                openGeminiURL(targetURL)
            }
            endMutation()
            await refreshState(force: true, explicitProject: slug)
        }
    }

    /// Starts a standalone casual conversation (NEVER bound to any project).
    /// Explicitly clears any armed `__pending_new_chat__` before opening `googlegemini://newchat`.
    func startStandaloneChat() {
        ensureInboxExpanded()
        optimisticClickedConvId = ""
        optimisticClickedAt = .distantPast
        layoutActiveConvId = ""
        selectedChatId = ""
        onResignKeyRequested?()

        let targetURL = buildGeminiNewChatURL()

        Task { @MainActor in
            beginMutation()
            var didOpen = false

            let openFallback = Task { @MainActor in
                try? await Task.sleep(nanoseconds: OverlayConstants.prepareStandaloneChatFallbackDelayNs)
                if !didOpen {
                    didOpen = true
                    self.openGeminiURL(targetURL)
                }
            }

            do {
                let res = try await api.performAction([
                    "op": "prepare_standalone_chat"
                ], timeout: 2.5)
                if !res.ok {
                    _ = try? await api.performAction([
                        "op": "bind_conv",
                        "conv_id": OverlayConstants.pendingNewChatConvId,
                        "slug": ""
                    ], timeout: 2.5)
                }
            } catch {
                // Non-fatal: bridge no longer auto-binds casual chats anyway
            }

            openFallback.cancel()
            if !didOpen {
                didOpen = true
                openGeminiURL(targetURL)
            }
            endMutation()
            await refreshState(force: true)
        }
    }

    func moveChat(_ chat: ChatItem, toProject target: ProjectItem) {
        let slug = target.slug
        guard !slug.isEmpty else { return }
        let backup = state
        ensureProjectExpanded(slug)

        // 0ms optimistic move across projects & unassigned inbox
        var next = state
        let nowEpoch = Date().timeIntervalSince1970
        var movedItem = chat
        movedItem.projectSlug = slug
        movedItem.updatedEpoch = nowEpoch

        for i in next.projects.indices {
            if var list = next.projects[i].chats {
                let beforeCount = list.count
                list.removeAll { $0.convId == chat.convId }
                if list.count != beforeCount {
                    next.projects[i].chats = list
                    next.projects[i].chatCount = list.count
                }
            }
            if next.projects[i].slug == slug {
                var targetList = next.projects[i].chats ?? next.resolvedChats(forProject: next.projects[i])
                targetList.removeAll { $0.convId == chat.convId }
                targetList.insert(movedItem, at: 0)
                next.projects[i].chats = targetList
                next.projects[i].chatCount = targetList.count
            }
        }
        if var unassigned = next.unassignedChats {
            unassigned.removeAll { $0.convId == chat.convId }
            next.unassignedChats = unassigned
        }
        next.convBindings[chat.convId] = slug
        state = next

        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                var payload: [String: Any] = [
                    "op": "bind_conv",
                    "conv_id": chat.convId,
                    "slug": slug,
                    "sync_active": false
                ]
                if !chat.isPlaceholderTitle {
                    payload["title"] = chat.displayTitle
                }
                let res = try await api.performAction(payload)
                if res.ok {
                    showToast(.success, "已移入「\(target.displayName)」", duration: 2.0)
                    await refreshState(force: true)
                } else {
                    state = backup
                    showToast(.failure, res.error ?? "移动对话失败")
                }
            } catch {
                state = backup
                showToast(.failure, "移动失败: \(error.localizedDescription)")
            }
        }
    }

    func unbindChat(_ chat: ChatItem) {
        let backup = state
        if renamingChatId == chat.convId {
            renamingChatId = nil
        }

        // 0ms optimistic unbind to Inbox
        var next = state
        var unbound = chat
        unbound.projectSlug = ""
        for i in next.projects.indices {
            if var list = next.projects[i].chats {
                let before = list.count
                list.removeAll { $0.convId == chat.convId }
                if list.count != before {
                    next.projects[i].chats = list
                    next.projects[i].chatCount = list.count
                }
            }
        }
        var unassigned = next.unassignedChats ?? next.resolvedUnassignedChats
        unassigned.removeAll { $0.convId == chat.convId }
        unassigned.insert(unbound, at: 0)
        next.unassignedChats = unassigned
        next.convBindings.removeValue(forKey: chat.convId)
        state = next

        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "bind_conv",
                    "conv_id": chat.convId,
                    "slug": ""
                ])
                if res.ok {
                    showToast(.info, "已移出项目", duration: 1.8)
                    await refreshState(force: true)
                } else {
                    state = backup
                    showToast(.failure, res.error ?? "移出对话失败")
                }
            } catch {
                state = backup
                showToast(.failure, "移出失败: \(error.localizedDescription)")
            }
        }
    }

    func beginRenameChat(_ chat: ChatItem) {
        renamingChatId = chat.convId
        renamingChatTitle = chat.isPlaceholderTitle ? "" : chat.displayTitle
        onRequestKeyWindow?()
        renameFocusTrigger &+= 1
    }

    func cancelRenameChat() {
        renamingChatId = nil
        renamingChatTitle = ""
        onResignKeyRequested?()
    }

    func commitRenameChat() {
        guard let convId = renamingChatId else { return }
        let title = renamingChatTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !title.isEmpty else {
            cancelRenameChat()
            return
        }

        // Exit rename field immediately with 0ms local update
        let backup = state
        renamingChatId = nil
        renamingChatTitle = ""
        onResignKeyRequested?()

        var next = state
        for i in next.projects.indices {
            if var list = next.projects[i].chats {
                var touched = false
                for j in list.indices where list[j].convId == convId {
                    list[j].title = title
                    list[j].titleSource = "manual"
                    touched = true
                }
                if touched { next.projects[i].chats = list }
            }
        }
        if var unassigned = next.unassignedChats {
            var touched = false
            for j in unassigned.indices where unassigned[j].convId == convId {
                unassigned[j].title = title
                unassigned[j].titleSource = "manual"
                touched = true
            }
            if touched { next.unassignedChats = unassigned }
        }
        state = next

        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "rename_conv",
                    "conv_id": convId,
                    "title": title
                ])
                if res.ok {
                    await refreshState(force: true)
                } else {
                    state = backup
                    showToast(.failure, res.error ?? "重命名失败")
                }
            } catch {
                state = backup
                showToast(.failure, "重命名失败: \(error.localizedDescription)")
            }
        }
    }

    func copyConversationId(_ convId: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(convId, forType: .string)
        showToast(.info, "已复制 ID", duration: 1.6)
    }

    /// AX catalog sync: when bridge is online, safely backfills ONLY missing/placeholder titles (`mode: "ax_backfill"`).
    func syncCatalogFromAX(_ items: [SidebarConvItem]) {
        guard !catalogSyncInFlight else { return }
        let bridgeUp = (state.bridgeOnline == true)
        let knownMap: [String: ChatItem] = bridgeUp
            ? Dictionary(state.allKnownChats.map { ($0.convId, $0) }, uniquingKeysWith: { first, _ in first })
            : [:]

        let payloadItems: [[String: String]] = items.compactMap { item in
            let canonId = canonicalizeKnownConvId(item.convId)
            guard canonId.hasPrefix("c_") else { return nil }
            let cleanTitle = extractCleanSidebarTitle(title: item.title, description: item.description)
            guard !cleanTitle.isEmpty, !isRawConversationIdString(cleanTitle) else { return nil }
            if bridgeUp {
                if let existing = knownMap[canonId], !existing.isPlaceholderTitle && existing.titleSource != "fallback" {
                    return nil
                }
            }
            return ["conv_id": canonId, "title": cleanTitle]
        }
        guard !payloadItems.isEmpty else { return }

        let sig = payloadItems.map { "\($0["conv_id"] ?? "")=\($0["title"] ?? "")" }.joined(separator: "|")
        if sig == lastSyncedCatalogSignature && Date().timeIntervalSince(lastCatalogSyncAt) < 60.0 {
            return
        }
        guard Date().timeIntervalSince(lastCatalogSyncAt) >= 10.0 || lastSyncedCatalogSignature.isEmpty else {
            return
        }
        lastSyncedCatalogSignature = sig
        lastCatalogSyncAt = Date()
        catalogSyncInFlight = true

        let syncMode = bridgeUp ? "ax_backfill" : "default"
        Task { @MainActor in
            defer { self.catalogSyncInFlight = false }
            _ = try? await api.performAction([
                "op": "sync_catalog",
                "mode": syncMode,
                "items": payloadItems
            ], timeout: 8)
        }
    }

    private func openGeminiURL(_ url: URL) {
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = true
        NSWorkspace.shared.open(url, configuration: cfg) { [weak self] _, err in
            if let err {
                Task { @MainActor in
                    logBarDiag("openGeminiURL failed url=\(url.absoluteString) err=\(err.localizedDescription)", key: "open_url_err")
                    self?.showToast(.failure, "打开 Gemini 会话失败")
                }
            }
        }
    }

    // MARK: - Project CRUD & Tools (0ms Optimistic Engine)

    func linkDirectory(_ path: String) {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "link",
                    "path": trimmed,
                    "slug": "",
                    "sync_active": true
                ])
                if res.ok {
                    let linkedSlug = (res.slug?.isEmpty == false)
                        ? res.slug!
                        : URL(fileURLWithPath: trimmed).lastPathComponent
                    if !linkedSlug.isEmpty {
                        ensureProjectExpanded(linkedSlug)
                        todoTargetSlug = linkedSlug
                    }
                    await refreshState(force: true, explicitProject: linkedSlug)
                    showToast(.success, "已关联「\(linkedSlug)」")
                } else {
                    showToast(.failure, res.error ?? "关联目录失败")
                }
            } catch {
                showToast(.failure, "关联失败: \(error.localizedDescription)")
            }
        }
    }

    func createProject() {
        let slug = newProjectSlug.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !slug.isEmpty else { return }
        let desc = newProjectDescription.trimmingCharacters(in: .whitespacesAndNewlines)
        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "create",
                    "slug": slug,
                    "description": desc,
                    "sync_active": true
                ])
                if res.ok {
                    let createdSlug = (res.slug?.isEmpty == false) ? res.slug! : slug
                    isCreatingProject = false
                    onResignKeyRequested?()
                    ensureProjectExpanded(createdSlug)
                    todoTargetSlug = createdSlug
                    await refreshState(force: true, explicitProject: createdSlug)
                    showToast(.success, "已创建「\(createdSlug)」")
                } else {
                    showToast(.failure, res.error ?? "创建项目失败")
                }
            } catch {
                showToast(.failure, "创建失败: \(error.localizedDescription)")
            }
        }
    }

    func scanProjects() {
        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction(["op": "scan"], timeout: 20)
                if res.ok {
                    await refreshState(force: true)
                    showToast(.success, "扫描完成\((res.count ?? 0) > 0 ? "（\(res.count!) 个项目）" : "")")
                } else {
                    showToast(.failure, res.error ?? "扫描失败")
                }
            } catch {
                showToast(.failure, "扫描失败: \(error.localizedDescription)")
            }
        }
    }

    func togglePin(_ item: ProjectItem) {
        let nextPinned = !item.pinned
        let backup = state
        if let idx = state.projects.firstIndex(where: { $0.slug == item.slug }) {
            var next = state
            next.projects[idx].pinned = nextPinned
            state = next
        }

        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "pin",
                    "slug": item.slug,
                    "pinned": nextPinned
                ])
                if res.ok {
                    await refreshState(force: true)
                } else {
                    state = backup
                    showToast(.failure, res.error ?? "置顶操作失败")
                }
            } catch {
                state = backup
                showToast(.failure, "操作失败: \(error.localizedDescription)")
            }
        }
    }

    func archiveProject(_ item: ProjectItem) {
        let backup = state
        let backupExpanded = expandedProjectSlugs
        expandedProjectSlugs.remove(item.slug)
        persistExpandedSlugs()
        if let idx = state.projects.firstIndex(where: { $0.slug == item.slug }) {
            var next = state
            next.projects[idx].archived = true
            state = next
        }

        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "archive",
                    "slug": item.slug,
                    "archived": true
                ])
                if res.ok {
                    await refreshState(force: true)
                    showToast(.info, "已归档「\(item.displayName)」", duration: 2.2)
                } else {
                    state = backup
                    expandedProjectSlugs = backupExpanded
                    persistExpandedSlugs()
                    showToast(.failure, res.error ?? "归档失败")
                }
            } catch {
                state = backup
                expandedProjectSlugs = backupExpanded
                persistExpandedSlugs()
                showToast(.failure, "归档失败: \(error.localizedDescription)")
            }
        }
    }

    func deleteProject(_ item: ProjectItem) {
        let slug = item.slug
        guard !slug.isEmpty else { return }
        let backup = state
        let backupExpanded = expandedProjectSlugs
        expandedProjectSlugs.remove(slug)
        persistExpandedSlugs()
        if todoTargetSlug == slug {
            todoTargetSlug = ""
        }
        var next = state
        next.projects.removeAll { $0.slug == slug }
        state = next

        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "delete",
                    "slug": slug
                ])
                if res.ok {
                    await refreshState(force: true)
                    showToast(.info, "已移除「\(item.displayName)」", duration: 2.2)
                } else {
                    state = backup
                    expandedProjectSlugs = backupExpanded
                    persistExpandedSlugs()
                    showToast(.failure, res.error ?? "移除项目失败")
                }
            } catch {
                state = backup
                expandedProjectSlugs = backupExpanded
                persistExpandedSlugs()
                showToast(.failure, "移除失败: \(error.localizedDescription)")
            }
        }
    }

    func pruneEmptyProjects() {
        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction(["op": "prune_empty"], timeout: 15)
                if res.ok {
                    await refreshState(force: true)
                    let liveSlugs = Set(state.projects.map(\.slug))
                    expandedProjectSlugs = expandedProjectSlugs.intersection(liveSlugs)
                    if !todoTargetSlug.isEmpty && !liveSlugs.contains(todoTargetSlug) {
                        todoTargetSlug = ""
                    }
                    persistExpandedSlugs()
                    let deleted = res.deletedCount ?? res.count ?? 0
                    if deleted > 0 {
                        showToast(.success, "已清理 \(deleted) 个空项目", duration: 2.4)
                    } else {
                        showToast(.info, "没有需要清理的空项目", duration: 2.0)
                    }
                } else {
                    showToast(.failure, res.error ?? "清理空项目失败")
                }
            } catch {
                showToast(.failure, "清理失败: \(error.localizedDescription)")
            }
        }
    }

    func verifyProject(_ item: ProjectItem) {
        guard verifyingSlug == nil else { return }
        let slug = item.slug
        verifyingSlug = slug
        Task { @MainActor in
            beginMutation()
            defer {
                verifyingSlug = nil
                endMutation()
            }
            do {
                let res = try await api.performAction([
                    "op": "verify",
                    "slug": slug,
                    "kind": "auto"
                ], timeout: 60)
                let summary = (res.summary?.isEmpty == false ? res.summary! : (res.error ?? ""))
                let timing = res.ms.map { " (\($0)ms)" } ?? ""
                if res.ok {
                    let kindLabel = res.kind.map { " [\($0)]" } ?? ""
                    showToast(.success, "PASS · \(slug)\(kindLabel)\(timing)\(summary.isEmpty ? "" : " — \(summary)")", duration: 5.0)
                } else {
                    let rc = res.exitCode.map { " exit=\($0)" } ?? ""
                    showToast(.failure, "FAIL · \(slug)\(rc)\(summary.isEmpty ? "" : " — \(summary)")", duration: 6.0)
                }
                await refreshState(force: true)
            } catch {
                showToast(.failure, "自检失败: \(error.localizedDescription)", duration: 5.0)
            }
        }
    }

    func revealInFinder(_ rootPath: String) {
        guard !rootPath.isEmpty else { return }
        let url = URL(fileURLWithPath: rootPath)
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    func openDashboard() {
        if let url = URL(string: OverlayConstants.dashboardURLString) {
            NSWorkspace.shared.open(url)
        }
    }

    // MARK: - Scoped Todos (0ms Optimistic Engine)

    func openTodos(for project: ProjectItem) {
        todoTargetSlug = project.slug
        isTodoDrawerOpen = true
        onRequestKeyWindow?()
        Task { await refreshState(force: true, explicitProject: project.slug) }
    }

    func toggleBottomTodoDrawer() {
        isTodoDrawerOpen.toggle()
        if isTodoDrawerOpen {
            let slug = effectiveTodoSlug
            if !slug.isEmpty {
                todoTargetSlug = slug
                Task { await refreshState(force: true, explicitProject: slug) }
            }
            onRequestKeyWindow?()
        } else {
            onResignKeyRequested?()
        }
    }

    func addTodo() {
        let content = newTodoText.trimmingCharacters(in: .whitespacesAndNewlines)
        let slug = effectiveTodoSlug
        guard !content.isEmpty, !slug.isEmpty else { return }

        let backup = state
        let tempItem = TodoItem(id: "optimistic_\(UUID().uuidString)", status: "pending", title: content)
        newTodoText = ""
        if let idx = state.projects.firstIndex(where: { $0.slug == slug }) {
            var next = state
            var curTodos = next.projects[idx].todos ?? next.resolvedTodos(forProjectSlug: slug)
            curTodos.append(tempItem)
            next.projects[idx].todos = curTodos
            next.projects[idx].openTodos = curTodos.filter { $0.status.lowercased() != "done" }.count
            state = next
        }

        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "todo_add",
                    "slug": slug,
                    "content": content
                ])
                if res.ok {
                    await refreshState(force: true, explicitProject: slug)
                } else {
                    state = backup
                    newTodoText = content
                    showToast(.failure, res.error ?? "添加 Todo 失败")
                }
            } catch {
                state = backup
                newTodoText = content
                showToast(.failure, "添加失败: \(error.localizedDescription)")
            }
        }
    }

    func completeTodo(_ todo: TodoItem) {
        let slug = effectiveTodoSlug
        guard !slug.isEmpty else { return }
        let backup = state
        if let idx = state.projects.firstIndex(where: { $0.slug == slug }) {
            var next = state
            var curTodos = next.projects[idx].todos ?? next.resolvedTodos(forProjectSlug: slug)
            curTodos.removeAll { $0.id == todo.id }
            next.projects[idx].todos = curTodos
            next.projects[idx].openTodos = curTodos.filter { $0.status.lowercased() != "done" }.count
            state = next
        }

        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "todo_done",
                    "slug": slug,
                    "target": todo.id
                ])
                if res.ok {
                    await refreshState(force: true, explicitProject: slug)
                } else {
                    state = backup
                    showToast(.failure, res.error ?? "完成 Todo 失败")
                }
            } catch {
                state = backup
                showToast(.failure, "操作失败: \(error.localizedDescription)")
            }
        }
    }

    func removeTodo(_ todo: TodoItem) {
        let slug = effectiveTodoSlug
        guard !slug.isEmpty else { return }
        let backup = state
        if let idx = state.projects.firstIndex(where: { $0.slug == slug }) {
            var next = state
            var curTodos = next.projects[idx].todos ?? next.resolvedTodos(forProjectSlug: slug)
            curTodos.removeAll { $0.id == todo.id }
            next.projects[idx].todos = curTodos
            next.projects[idx].openTodos = curTodos.filter { $0.status.lowercased() != "done" }.count
            state = next
        }

        Task { @MainActor in
            beginMutation()
            defer { endMutation() }
            do {
                let res = try await api.performAction([
                    "op": "todo_remove",
                    "slug": slug,
                    "target": todo.id
                ])
                if res.ok {
                    await refreshState(force: true, explicitProject: slug)
                } else {
                    state = backup
                    showToast(.failure, res.error ?? "删除 Todo 失败")
                }
            } catch {
                state = backup
                showToast(.failure, "操作失败: \(error.localizedDescription)")
            }
        }
    }
}

// MARK: - Adaptive Surface Palette (Sequoia Cool Neutral Frosted Glass — Zero Warm Grease)

struct SidebarVisualEffectView: NSViewRepresentable {
    var material: NSVisualEffectView.Material = .sidebar
    var blendingMode: NSVisualEffectView.BlendingMode = .behindWindow
    var state: NSVisualEffectView.State = .active
    var colorScheme: ColorScheme

    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = material
        view.blendingMode = blendingMode
        view.state = state
        view.isEmphasized = false
        view.appearance = NSAppearance(named: colorScheme == .dark ? .darkAqua : .aqua)
        return view
    }

    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {
        if nsView.material != material { nsView.material = material }
        if nsView.blendingMode != blendingMode { nsView.blendingMode = blendingMode }
        if nsView.state != state { nsView.state = state }
        let targetAppearance = NSAppearance(named: colorScheme == .dark ? .darkAqua : .aqua)
        if nsView.appearance?.name != targetAppearance?.name {
            nsView.appearance = targetAppearance
        }
    }
}

struct SidebarPalette {
    let colorScheme: ColorScheme

    var isDark: Bool { colorScheme == .dark }

    /// Crisp cool neutral base (`#F6F7F9` Light, `#16181D` Dark) — replaces muddy warm `#F2F0F0` / `#1B1B1B`
    var surface: Color { previewSurface }

    var previewSurface: Color {
        isDark
            ? Color(red: 22.0 / 255.0, green: 24.0 / 255.0, blue: 29.0 / 255.0)
            : Color(red: 246.0 / 255.0, green: 247.0 / 255.0, blue: 249.0 / 255.0)
    }

    var glassTintOverlay: Color {
        isDark
            ? Color(red: 22.0 / 255.0, green: 24.0 / 255.0, blue: 29.0 / 255.0).opacity(0.62)
            : Color(red: 246.0 / 255.0, green: 247.0 / 255.0, blue: 249.0 / 255.0).opacity(0.60)
    }

    var searchFieldFill: Color {
        isDark
            ? Color.white.opacity(0.072)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.048)
    }

    var searchFieldBorder: Color {
        isDark
            ? Color.white.opacity(0.10)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.085)
    }

    var rowHoverFill: Color {
        isDark
            ? Color.white.opacity(0.062)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.045)
    }

    /// Clean single-layer restrained active highlight (no card shadow + thick border + accent bar stack)
    var activeChatFill: Color {
        isDark
            ? Color.white.opacity(0.11)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.075)
    }

    var activeChatStroke: Color { .clear }
    var activeChatShadow: Color { .clear }

    var hairline: Color {
        isDark
            ? Color.white.opacity(0.085)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.075)
    }

    var hairlineDivider: Color {
        isDark
            ? Color.white.opacity(0.10)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.10)
    }

    var elevatedCardFill: Color {
        isDark
            ? Color(red: 31.0 / 255.0, green: 34.0 / 255.0, blue: 41.0 / 255.0).opacity(0.95)
            : Color.white.opacity(0.94)
    }

    var elevatedCardStroke: Color {
        isDark
            ? Color.white.opacity(0.11)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.095)
    }

    var collapsedPillFill: Color {
        isDark
            ? Color(red: 28.0 / 255.0, green: 30.0 / 255.0, blue: 36.0 / 255.0).opacity(0.88)
            : Color(red: 248.0 / 255.0, green: 249.0 / 255.0, blue: 251.0 / 255.0).opacity(0.90)
    }

    var collapsedPillStroke: Color {
        isDark
            ? Color.white.opacity(0.14)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.12)
    }

    /// Mint emerald for active streaming/busy indicator
    var busyDotColor: Color {
        isDark
            ? Color(red: 52.0 / 255.0, green: 211.0 / 255.0, blue: 153.0 / 255.0)
            : Color(red: 16.0 / 255.0, green: 185.0 / 255.0, blue: 129.0 / 255.0)
    }

    /// Muted low-saturation amber dot (distinct from pinTint, never greasy orange)
    var todoAmber: Color {
        isDark
            ? Color(red: 218.0 / 255.0, green: 170.0 / 255.0, blue: 92.0 / 255.0)
            : Color(red: 176.0 / 255.0, green: 120.0 / 255.0, blue: 48.0 / 255.0)
    }

    var todoDot: Color { todoAmber }

    /// Cool steel slate/indigo for pinned folders (completely distinct from todoAmber)
    var pinTint: Color {
        isDark
            ? Color(red: 147.0 / 255.0, green: 171.0 / 255.0, blue: 206.0 / 255.0)
            : Color(red: 78.0 / 255.0, green: 104.0 / 255.0, blue: 142.0 / 255.0)
    }

    var primaryText: Color {
        isDark
            ? Color(red: 248.0 / 255.0, green: 250.0 / 255.0, blue: 252.0 / 255.0).opacity(0.94)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.91)
    }

    var secondaryText: Color {
        isDark
            ? Color(red: 226.0 / 255.0, green: 232.0 / 255.0, blue: 240.0 / 255.0).opacity(0.64)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.58)
    }

    var tertiaryText: Color {
        isDark
            ? Color(red: 203.0 / 255.0, green: 213.0 / 255.0, blue: 225.0 / 255.0).opacity(0.44)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.40)
    }

    var keycapFill: Color {
        isDark
            ? Color.white.opacity(0.07)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.045)
    }

    var keycapBorder: Color {
        isDark
            ? Color.white.opacity(0.12)
            : Color(red: 15.0 / 255.0, green: 23.0 / 255.0, blue: 42.0 / 255.0).opacity(0.10)
    }
}

// MARK: - Scoped-Focus AppKit NSTextField (Full CJK IME Marked-Text Safety + Zero Focus Theft)

final class ClickFocusTextField: NSTextField {
    var onWillFocus: (() -> Void)?

    override func mouseDown(with event: NSEvent) {
        onWillFocus?()
        super.mouseDown(with: event)
    }
}

struct FocusAwareTextField: NSViewRepresentable {
    let placeholder: String
    @Binding var text: String
    var fontSize: CGFloat = 13
    var fontWeight: NSFont.Weight = .regular
    var focusTrigger: Int = 0
    var selectAllOnFocus: Bool = false
    var onRequestKeyWindow: (() -> Void)? = nil
    var onSubmit: (() -> Void)? = nil
    var onCancel: (() -> Void)? = nil

    func makeCoordinator() -> Coordinator {
        Coordinator(self)
    }

    func makeNSView(context: Context) -> ClickFocusTextField {
        let tf = ClickFocusTextField()
        let font = NSFont.systemFont(ofSize: fontSize, weight: fontWeight)
        tf.isBordered = false
        tf.isBezeled = false
        tf.drawsBackground = false
        tf.focusRingType = .none
        tf.lineBreakMode = .byTruncatingTail
        tf.usesSingleLineMode = true
        tf.cell?.isScrollable = true
        tf.cell?.wraps = false
        tf.font = font
        tf.textColor = .labelColor
        tf.placeholderAttributedString = NSAttributedString(
            string: placeholder,
            attributes: [
                .font: font,
                .foregroundColor: NSColor.tertiaryLabelColor
            ]
        )
        tf.stringValue = text
        tf.delegate = context.coordinator
        tf.onWillFocus = onRequestKeyWindow
        context.coordinator.lastFocusTrigger = focusTrigger
        context.coordinator.lastPlaceholder = placeholder
        context.coordinator.lastFontSize = fontSize
        context.coordinator.lastFontWeight = fontWeight
        return tf
    }

    func updateNSView(_ nsView: ClickFocusTextField, context: Context) {
        let coordinator = context.coordinator
        coordinator.parent = self
        nsView.onWillFocus = onRequestKeyWindow

        let editor = nsView.currentEditor() as? NSTextView
        let isComposing = editor?.hasMarkedText() ?? false
        if !isComposing && nsView.stringValue != text {
            nsView.stringValue = text
        }

        let fontChanged = (coordinator.lastFontSize != fontSize) || (coordinator.lastFontWeight != fontWeight)
        let placeholderChanged = (coordinator.lastPlaceholder != placeholder)
        if fontChanged || placeholderChanged {
            let font = NSFont.systemFont(ofSize: fontSize, weight: fontWeight)
            if fontChanged {
                nsView.font = font
            }
            nsView.placeholderAttributedString = NSAttributedString(
                string: placeholder,
                attributes: [
                    .font: font,
                    .foregroundColor: NSColor.tertiaryLabelColor
                ]
            )
            coordinator.lastPlaceholder = placeholder
            coordinator.lastFontSize = fontSize
            coordinator.lastFontWeight = fontWeight
        }

        if coordinator.lastFocusTrigger != focusTrigger {
            coordinator.lastFocusTrigger = focusTrigger
            let shouldSelectAll = selectAllOnFocus
            DispatchQueue.main.async { [weak nsView] in
                guard let nsView else { return }
                self.onRequestKeyWindow?()
                nsView.window?.makeFirstResponder(nsView)
                if shouldSelectAll {
                    nsView.selectText(nil)
                }
            }
        }
    }

    final class Coordinator: NSObject, NSTextFieldDelegate {
        var parent: FocusAwareTextField
        var lastFocusTrigger: Int = 0
        var lastPlaceholder: String = ""
        var lastFontSize: CGFloat = 0
        var lastFontWeight: NSFont.Weight = .regular

        init(_ parent: FocusAwareTextField) {
            self.parent = parent
        }

        func controlTextDidChange(_ obj: Notification) {
            if let editor = obj.userInfo?["NSFieldEditor"] as? NSTextView, editor.hasMarkedText() {
                return
            }
            guard let tf = obj.object as? NSTextField else { return }
            if parent.text != tf.stringValue {
                parent.text = tf.stringValue
            }
        }

        func control(_ control: NSControl, textView: NSTextView, doCommandBy commandSelector: Selector) -> Bool {
            if textView.hasMarkedText() {
                if commandSelector == #selector(NSResponder.insertNewline(_:))
                    || commandSelector == #selector(NSResponder.cancelOperation(_:)) {
                    return false
                }
            }
            if commandSelector == #selector(NSResponder.insertNewline(_:)) {
                parent.onSubmit?()
                return true
            }
            if commandSelector == #selector(NSResponder.cancelOperation(_:)) {
                parent.onCancel?()
                return true
            }
            return false
        }
    }
}

// MARK: - GPU-Composited Pulsing Busy Indicator (Zero Layout Thrash)

struct PulsingBusyDotView: View {
    let color: Color
    let staticPreview: Bool
    @State private var pulsing: Bool = false

    var body: some View {
        ZStack {
            Circle()
                .fill(color)
                .frame(width: 10, height: 10)
                .scaleEffect(staticPreview ? 1.0 : (pulsing ? 1.18 : 0.65))
                .opacity(staticPreview ? 0.28 : (pulsing ? 0.08 : 0.34))
            Circle()
                .fill(color)
                .frame(width: 6, height: 6)
        }
        .frame(width: 14, height: 14)
        .onAppear {
            guard !staticPreview else { return }
            pulsing = false
            withAnimation(.easeInOut(duration: 1.05).repeatForever(autoreverses: true)) {
                pulsing = true
            }
        }
        .onDisappear {
            pulsing = false
        }
    }
}

// MARK: - Root Views (Expanded Flush Sidebar + Collapsed Native-Peek Capsule)

struct OverlayRootView: View {
    @ObservedObject var vm: OverlayViewModel

    var body: some View {
        Group {
            if vm.isSidebarVisible {
                SidebarRootView(vm: vm)
            } else {
                CollapsedNativePeekPillView(vm: vm)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

struct CollapsedNativePeekPillView: View {
    @ObservedObject var vm: OverlayViewModel
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovered: Bool = false

    private var palette: SidebarPalette { SidebarPalette(colorScheme: colorScheme) }
    private var isCompact: Bool { vm.currentSidebarWidth < 210 }
    private var hasBusyChat: Bool { !vm.busyConvIdSet.isEmpty }

    var body: some View {
        Button {
            vm.isSidebarVisible = true
        } label: {
            HStack(spacing: isCompact ? 4 : 5.5) {
                if hasBusyChat {
                    PulsingBusyDotView(color: palette.busyDotColor, staticPreview: vm.isPreviewRenderMode)
                } else {
                    Image(systemName: "folder.fill")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(vm.isGatewayOnline ? palette.pinTint : palette.todoDot)
                }

                if !isCompact {
                    Text("项目")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(palette.primaryText)
                        .lineLimit(1)
                }

                Image(systemName: "chevron.right")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundStyle(palette.secondaryText)
            }
            .padding(.horizontal, isCompact ? 7 : 10)
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background {
                ZStack {
                    if !vm.isPreviewRenderMode {
                        SidebarVisualEffectView(
                            material: .sidebar,
                            blendingMode: .behindWindow,
                            state: .active,
                            colorScheme: colorScheme
                        )
                    }
                    Capsule(style: .continuous)
                        .fill(isHovered ? palette.activeChatFill : palette.collapsedPillFill)
                }
                .clipShape(Capsule(style: .continuous))
            }
            .overlay(
                Capsule(style: .continuous)
                    .strokeBorder(palette.collapsedPillStroke, lineWidth: 0.5)
            )
            .contentShape(Capsule(style: .continuous))
        }
        .buttonStyle(.plain)
        .onHover { isHovered = $0 }
        .help("展开项目工作区边栏 (⌥⌘P)")
    }
}

struct SidebarRootView: View {
    @ObservedObject var vm: OverlayViewModel
    @Environment(\.colorScheme) private var colorScheme

    private var palette: SidebarPalette { SidebarPalette(colorScheme: colorScheme) }
    private var bottomLeadingCorner: CGFloat {
        computeSidebarBottomLeadingCornerRadius(isFullScreen: vm.isFullScreen)
    }

    var body: some View {
        VStack(spacing: 0) {
            TopFilterBarView(vm: vm, palette: palette)

            if vm.isCreatingProject {
                InlineCreateProjectCard(vm: vm, palette: palette)
                    .padding(.horizontal, 10)
                    .padding(.bottom, 8)
            }

            MultiProjectTreeView(vm: vm, palette: palette)
                .frame(maxWidth: .infinity, maxHeight: .infinity)

            if vm.isTodoDrawerOpen {
                ScopedTodoDrawerView(vm: vm, palette: palette)
                    .padding(.horizontal, 10)
                    .padding(.bottom, 8)
            }

            Rectangle()
                .fill(palette.hairline)
                .frame(height: 0.5)

            BottomUtilityStripView(vm: vm, palette: palette)
        }
        .overlay(alignment: .bottom) {
            if let toast = vm.toast {
                ToastBannerView(toast: toast, palette: palette) {
                    vm.toast = nil
                }
                .padding(.horizontal, 10)
                .padding(.bottom, 44)
                .transition(.move(edge: .bottom).combined(with: .opacity))
            }
        }
        .animation(.spring(response: 0.26, dampingFraction: 0.86), value: vm.toast != nil)
        .symbolRenderingMode(.monochrome)
        .overlay(alignment: .trailing) {
            Rectangle()
                .fill(palette.hairlineDivider)
                .frame(width: 0.5)
        }
        .background {
            if vm.isPreviewRenderMode {
                palette.previewSurface
            } else {
                ZStack {
                    SidebarVisualEffectView(
                        material: .sidebar,
                        blendingMode: .behindWindow,
                        state: .active,
                        colorScheme: colorScheme
                    )
                    palette.glassTintOverlay
                }
            }
        }
        .clipShape(
            UnevenRoundedRectangle(
                topLeadingRadius: 0,
                bottomLeadingRadius: bottomLeadingCorner,
                bottomTrailingRadius: 0,
                topTrailingRadius: 0,
                style: .continuous
            )
        )
    }
}

// MARK: - Zone 1: Crisp Top Filter Bar (44pt, 13pt Search Input)

struct TopFilterBarView: View {
    @ObservedObject var vm: OverlayViewModel
    let palette: SidebarPalette
    @State private var isPlusHovered: Bool = false

    var body: some View {
        HStack(spacing: 8) {
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundStyle(palette.tertiaryText)

                FocusAwareTextField(
                    placeholder: "筛选项目或对话…",
                    text: $vm.searchQuery,
                    fontSize: 13,
                    fontWeight: .regular,
                    focusTrigger: vm.searchFocusTrigger,
                    selectAllOnFocus: true,
                    onRequestKeyWindow: { vm.onRequestKeyWindow?() },
                    onSubmit: {},
                    onCancel: {
                        if !vm.searchQuery.isEmpty {
                            vm.searchQuery = ""
                        } else {
                            vm.onResignKeyRequested?()
                        }
                    }
                )
                .frame(height: 20)

                if !vm.searchQuery.isEmpty {
                    Button {
                        vm.searchQuery = ""
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .font(.system(size: 12.5))
                            .foregroundStyle(palette.tertiaryText)
                            .frame(width: 22, height: 22)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .help("清空筛选")
                } else if vm.currentSidebarWidth >= 220 {
                    Text("⌘K")
                        .font(.system(size: 10.5, weight: .medium, design: .rounded))
                        .foregroundStyle(palette.tertiaryText)
                        .padding(.horizontal, 5)
                        .padding(.vertical, 2)
                        .background(palette.keycapFill, in: RoundedRectangle(cornerRadius: 4.5, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 4.5, style: .continuous)
                                .strokeBorder(palette.keycapBorder, lineWidth: 0.5)
                        )
                }
            }
            .padding(.horizontal, 9)
            .frame(height: 32)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(palette.searchFieldFill)
            )
            .overlay(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(palette.searchFieldBorder, lineWidth: 0.5)
            )

            Menu {
                Button {
                    vm.startStandaloneChat()
                } label: {
                    Label("新建普通对话（不挂项目）", systemImage: "square.and.pencil")
                }

                Divider()

                Button {
                    vm.onRequestDirectoryPicker?()
                } label: {
                    Label("关联本地目录…", systemImage: "folder.badge.plus")
                }

                Button {
                    vm.isCreatingProject = true
                    vm.onRequestKeyWindow?()
                } label: {
                    Label("新建项目…", systemImage: "plus.square")
                }

                Divider()

                Button {
                    vm.scanProjects()
                } label: {
                    Label("自动扫描工作区", systemImage: "arrow.triangle.2.circlepath")
                }

                Button {
                    vm.pruneEmptyProjects()
                } label: {
                    Label("清理空项目", systemImage: "folder.badge.minus")
                }
            } label: {
                Image(systemName: "plus")
                    .font(.system(size: 13.5, weight: .medium))
                    .foregroundStyle(isPlusHovered ? palette.primaryText : palette.secondaryText)
                    .frame(width: 31, height: 31)
                    .background(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .fill(isPlusHovered ? palette.rowHoverFill : Color.clear)
                    )
                    .contentShape(Rectangle())
            }
            .menuStyle(.borderlessButton)
            .menuIndicator(.hidden)
            .fixedSize()
            .onHover { isPlusHovered = $0 }
            .help("添加或扫描项目")
        }
        .padding(.horizontal, 10)
        .frame(height: 44)
    }
}

struct InlineCreateProjectCard: View {
    @ObservedObject var vm: OverlayViewModel
    let palette: SidebarPalette

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("新建项目")
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundStyle(palette.primaryText)
                Spacer()
                Button {
                    vm.isCreatingProject = false
                    vm.onResignKeyRequested?()
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(palette.secondaryText)
                        .frame(width: 22, height: 22)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
            }

            FocusAwareTextField(
                placeholder: "项目名称 / slug（如 my-service）",
                text: $vm.newProjectSlug,
                fontSize: 13,
                focusTrigger: vm.newProjectFocusTrigger,
                onRequestKeyWindow: { vm.onRequestKeyWindow?() },
                onSubmit: { vm.createProject() },
                onCancel: {
                    vm.isCreatingProject = false
                    vm.onResignKeyRequested?()
                }
            )
            .padding(.horizontal, 8)
            .padding(.vertical, 5.5)
            .background(palette.searchFieldFill, in: RoundedRectangle(cornerRadius: 6.5, style: .continuous))

            HStack(spacing: 6) {
                FocusAwareTextField(
                    placeholder: "简短说明（可选）",
                    text: $vm.newProjectDescription,
                    fontSize: 12.5,
                    onRequestKeyWindow: { vm.onRequestKeyWindow?() },
                    onSubmit: { vm.createProject() },
                    onCancel: {
                        vm.isCreatingProject = false
                        vm.onResignKeyRequested?()
                    }
                )
                .padding(.horizontal, 8)
                .padding(.vertical, 5)
                .background(palette.searchFieldFill, in: RoundedRectangle(cornerRadius: 6.5, style: .continuous))

                Button("创建") {
                    vm.createProject()
                }
                .font(.system(size: 12, weight: .semibold))
                .buttonStyle(.borderedProminent)
                .controlSize(.small)
                .disabled(vm.newProjectSlug.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .padding(10)
        .background(
            RoundedRectangle(cornerRadius: 8.5, style: .continuous)
                .fill(palette.elevatedCardFill)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 8.5, style: .continuous)
                .strokeBorder(palette.elevatedCardStroke, lineWidth: 0.5)
        )
    }
}

// MARK: - Zone 2: Collapsible Multi-Project Tree + Inbox (13.5pt Headers, 13pt Rows, 0ms Single-Click)

struct MultiProjectTreeView: View {
    @ObservedObject var vm: OverlayViewModel
    let palette: SidebarPalette

    var body: some View {
        let snapshot = vm.treeSnapshot
        let allProjects = vm.nonArchivedSortedProjects
        let activeConvId = vm.effectiveActiveConvId
        let activeProjectNode = snapshot.projects.first { node in
            guard !activeConvId.isEmpty else { return false }
            return node.chats.contains { $0.convId == activeConvId || $0.chatUuid == activeConvId }
        }
        let activeInInbox = !activeConvId.isEmpty && snapshot.unassignedChats.contains {
            $0.convId == activeConvId || $0.chatUuid == activeConvId
        }
        let backendProjectSlug = vm.state.selectedProject?.slug ?? vm.state.activeProject?.slug ?? ""
        let backendProjectName: String = {
            guard !backendProjectSlug.isEmpty else { return "" }
            return vm.state.projects.first(where: { $0.slug == backendProjectSlug })?.displayName
                ?? backendProjectSlug
        }()
        let hasCrossProjectMismatch: Bool = {
            guard !backendProjectSlug.isEmpty else { return false }
            if let node = activeProjectNode {
                return node.project.slug != backendProjectSlug
            }
            return false
        }()

        ScrollViewReader { proxy in
            VStack(alignment: .leading, spacing: 0) {
                if hasCrossProjectMismatch {
                    let chatLocationLabel = activeProjectNode?.project.displayName ?? "对话"
                    HStack(spacing: 7) {
                        Circle()
                            .fill(palette.todoDot)
                            .frame(width: 6, height: 6)

                        Text("当前对话在「\(chatLocationLabel)」· 预设在「\(backendProjectName)」")
                            .font(.system(size: 11.5, weight: .medium))
                            .foregroundStyle(palette.secondaryText)
                            .lineLimit(1)
                            .truncationMode(.tail)

                        Spacer(minLength: 4)

                        Button("定位") {
                            if let node = activeProjectNode {
                                vm.ensureProjectExpanded(node.project.slug)
                            }
                            if !activeConvId.isEmpty {
                                withAnimation(.easeOut(duration: 0.18)) {
                                    proxy.scrollTo(activeConvId, anchor: .center)
                                }
                            }
                        }
                        .font(.system(size: 11.5, weight: .semibold))
                        .foregroundStyle(Color.accentColor)
                        .buttonStyle(.plain)
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 6.5)
                    .background(
                        RoundedRectangle(cornerRadius: 7.5, style: .continuous)
                            .fill(palette.elevatedCardFill)
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: 7.5, style: .continuous)
                            .strokeBorder(palette.hairline, lineWidth: 0.5)
                    )
                    .padding(.horizontal, 10)
                    .padding(.top, 2)
                    .padding(.bottom, 6)
                }

                ScrollView(.vertical, showsIndicators: true) {
                    LazyVStack(alignment: .leading, spacing: 3) {
                        if snapshot.projects.isEmpty && snapshot.unassignedChats.isEmpty {
                            EmptySidebarStateView(
                                isGatewayOnline: vm.isGatewayOnline,
                                isSearching: snapshot.isSearching,
                                palette: palette,
                                onClearSearch: { vm.searchQuery = "" },
                                onLinkDir: { vm.onRequestDirectoryPicker?() },
                                onScan: { vm.scanProjects() }
                            )
                        } else {
                            ForEach(snapshot.projects) { node in
                                let expanded = vm.isProjectExpanded(node.project.slug)
                                let groupHasActive = activeProjectNode?.project.slug == node.project.slug

                                ProjectGroupHeaderRow(
                                    node: node,
                                    isExpanded: expanded,
                                    hasActiveChat: groupHasActive,
                                    isVerifying: vm.verifyingSlug == node.project.slug,
                                    showGitBranch: vm.currentSidebarWidth >= 215,
                                    palette: palette,
                                    onToggleExpand: { vm.toggleProjectExpanded(node.project.slug) },
                                    onNewChat: { vm.startNewChat(in: node.project) },
                                    onVerify: { vm.verifyProject(node.project) },
                                    onReveal: { vm.revealInFinder(node.project.rootPath) },
                                    onOpenTodos: { vm.openTodos(for: node.project) },
                                    onTogglePin: { vm.togglePin(node.project) },
                                    onArchive: { vm.archiveProject(node.project) },
                                    onDelete: { vm.deleteProject(node.project) }
                                )

                                if expanded {
                                    if node.chats.isEmpty {
                                        HStack(spacing: 8) {
                                            Text("暂无对话")
                                                .font(.system(size: 12.5))
                                                .foregroundStyle(palette.tertiaryText)
                                            Button("新建对话") {
                                                vm.startNewChat(in: node.project)
                                            }
                                            .font(.system(size: 12.5, weight: .medium))
                                            .foregroundStyle(Color.accentColor)
                                            .buttonStyle(.plain)
                                        }
                                        .padding(.leading, 30)
                                        .frame(minHeight: 30)
                                    } else {
                                        ForEach(node.chats) { chat in
                                            ConversationRowView(
                                                chat: chat,
                                                isActive: vm.isChatActive(chat),
                                                isBusy: vm.isChatBusy(chat),
                                                isRenaming: vm.renamingChatId == chat.convId,
                                                isInboxRow: false,
                                                currentProjectSlug: node.project.slug,
                                                allProjects: allProjects,
                                                staticPreview: vm.isPreviewRenderMode,
                                                palette: palette,
                                                renameText: $vm.renamingChatTitle,
                                                renameFocusTrigger: vm.renameFocusTrigger,
                                                onRequestKeyWindow: { vm.onRequestKeyWindow?() },
                                                onOpen: { vm.openChat(chat, projectSlug: node.project.slug) },
                                                onBeginRename: { vm.beginRenameChat(chat) },
                                                onCommitRename: { vm.commitRenameChat() },
                                                onCancelRename: { vm.cancelRenameChat() },
                                                onMoveToProject: { target in vm.moveChat(chat, toProject: target) },
                                                onUnbind: { vm.unbindChat(chat) },
                                                onCopyId: { vm.copyConversationId(chat.convId) }
                                            )
                                            .id(chat.convId)
                                        }
                                    }
                                }
                            }

                            if !snapshot.isSearching || !snapshot.unassignedChats.isEmpty {
                                if !snapshot.projects.isEmpty {
                                    Rectangle()
                                        .fill(palette.hairline)
                                        .frame(height: 0.5)
                                        .padding(.vertical, 8)
                                        .padding(.horizontal, 6)
                                }

                                InboxSectionHeaderRow(
                                    count: snapshot.unassignedChats.count,
                                    isExpanded: vm.effectiveInboxExpanded,
                                    hasActiveChat: activeInInbox,
                                    palette: palette,
                                    onToggle: { vm.toggleInboxExpanded() },
                                    onNewChat: { vm.startStandaloneChat() }
                                )

                                if vm.effectiveInboxExpanded {
                                    if snapshot.unassignedChats.isEmpty {
                                        HStack(spacing: 8) {
                                            Text("暂无普通对话")
                                                .font(.system(size: 12.5))
                                                .foregroundStyle(palette.tertiaryText)
                                            Button("新建对话") {
                                                vm.startStandaloneChat()
                                            }
                                            .font(.system(size: 12.5, weight: .medium))
                                            .foregroundStyle(Color.accentColor)
                                            .buttonStyle(.plain)
                                        }
                                        .padding(.leading, 30)
                                        .frame(minHeight: 30)
                                    } else {
                                        ForEach(snapshot.unassignedChats) { chat in
                                            ConversationRowView(
                                                chat: chat,
                                                isActive: vm.isChatActive(chat),
                                                isBusy: vm.isChatBusy(chat),
                                                isRenaming: vm.renamingChatId == chat.convId,
                                                isInboxRow: true,
                                                currentProjectSlug: "",
                                                allProjects: allProjects,
                                                staticPreview: vm.isPreviewRenderMode,
                                                palette: palette,
                                                renameText: $vm.renamingChatTitle,
                                                renameFocusTrigger: vm.renameFocusTrigger,
                                                onRequestKeyWindow: { vm.onRequestKeyWindow?() },
                                                onOpen: { vm.openChat(chat, projectSlug: nil) },
                                                onBeginRename: { vm.beginRenameChat(chat) },
                                                onCommitRename: { vm.commitRenameChat() },
                                                onCancelRename: { vm.cancelRenameChat() },
                                                onMoveToProject: { target in vm.moveChat(chat, toProject: target) },
                                                onUnbind: {},
                                                onCopyId: { vm.copyConversationId(chat.convId) }
                                            )
                                            .id(chat.convId)
                                        }
                                    }
                                }
                            }
                        }
                    }
                    .padding(.horizontal, 10)
                    .padding(.top, 2)
                    .padding(.bottom, 14)
                }
            }
            .onChange(of: activeConvId) { _, newId in
                guard !newId.isEmpty else { return }
                let currentSnapshot = vm.treeSnapshot
                if let matchedNode = currentSnapshot.projects.first(where: { node in
                    node.chats.contains { $0.convId == newId || $0.chatUuid == newId }
                }) {
                    if !vm.isProjectExpanded(matchedNode.project.slug) {
                        vm.ensureProjectExpanded(matchedNode.project.slug)
                    }
                    let targetId = matchedNode.chats.first(where: { $0.convId == newId || $0.chatUuid == newId })?.convId ?? newId
                    DispatchQueue.main.async {
                        withAnimation(.easeOut(duration: 0.18)) {
                            proxy.scrollTo(targetId, anchor: .center)
                        }
                    }
                }
            }
        }
    }
}

struct ProjectGroupHeaderRow: View {
    let node: FilteredProjectNode
    let isExpanded: Bool
    let hasActiveChat: Bool
    let isVerifying: Bool
    let showGitBranch: Bool
    let palette: SidebarPalette

    let onToggleExpand: () -> Void
    let onNewChat: () -> Void
    let onVerify: () -> Void
    let onReveal: () -> Void
    let onOpenTodos: () -> Void
    let onTogglePin: () -> Void
    let onArchive: () -> Void
    let onDelete: () -> Void

    @State private var isHovered: Bool = false
    @State private var isAddHovered: Bool = false
    @State private var isMoreHovered: Bool = false

    private var project: ProjectItem { node.project }

    var body: some View {
        ZStack(alignment: .trailing) {
            Button(action: onToggleExpand) {
                HStack(spacing: 6.5) {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(palette.tertiaryText)
                        .rotationEffect(.degrees(isExpanded ? 90 : 0))
                        .frame(width: 12)
                        .animation(.easeOut(duration: 0.14), value: isExpanded)

                    Image(systemName: isExpanded ? "folder.fill" : "folder")
                        .font(.system(size: 13.5, weight: .medium))
                        .foregroundStyle(
                            project.pinned
                                ? palette.pinTint
                                : (hasActiveChat ? palette.primaryText : palette.secondaryText)
                        )
                        .frame(width: 16)

                    Text(project.displayName)
                        .font(.system(size: 13.5, weight: .semibold))
                        .foregroundStyle(palette.primaryText)
                        .lineLimit(1)
                        .truncationMode(.tail)

                    if project.pinned {
                        Image(systemName: "pin.fill")
                            .font(.system(size: 9.5, weight: .semibold))
                            .foregroundStyle(palette.pinTint.opacity(0.88))
                    }

                    if hasActiveChat && !isExpanded {
                        Circle()
                            .fill(palette.busyDotColor)
                            .frame(width: 5.5, height: 5.5)
                            .help("当前活跃对话所属项目")
                    }

                    if isVerifying {
                        ProgressView()
                            .controlSize(.mini)
                            .scaleEffect(0.65)
                            .frame(width: 13, height: 13)
                    }

                    Spacer(minLength: 6)

                    HStack(spacing: 6) {
                        if showGitBranch && !project.gitBranch.isEmpty {
                            HStack(spacing: 2) {
                                Text(project.gitBranch)
                                    .font(.system(size: 11, weight: .regular, design: .monospaced))
                                    .foregroundStyle(palette.tertiaryText)
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                    .frame(maxWidth: 72, alignment: .trailing)

                                if let dirty = project.gitDirtyCount, dirty > 0 {
                                    Text("*\(dirty)")
                                        .font(.system(size: 11, weight: .medium, design: .monospaced))
                                        .foregroundStyle(palette.secondaryText)
                                        .lineLimit(1)
                                        .fixedSize(horizontal: true, vertical: false)
                                }
                            }
                        }

                        if project.openTodos > 0 {
                            Circle()
                                .fill(palette.todoDot)
                                .frame(width: 5.5, height: 5.5)
                                .help("\(project.openTodos) 个未完成 Todo")
                        }

                        if node.totalChatCount > 0 {
                            Text("\(node.totalChatCount)")
                                .font(.system(size: 11, weight: .medium).monospacedDigit())
                                .foregroundStyle(palette.tertiaryText)
                                .lineLimit(1)
                                .fixedSize(horizontal: true, vertical: false)
                        }
                    }
                    .padding(.trailing, 2)
                    .opacity(isHovered ? 0 : 1)
                }
                .padding(.horizontal, 8)
                .frame(maxWidth: .infinity, minHeight: 33, maxHeight: 33, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            HStack(spacing: 2) {
                Button(action: onNewChat) {
                    Image(systemName: "plus")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(isAddHovered ? palette.primaryText : palette.secondaryText)
                        .frame(width: 24, height: 24)
                        .background(
                            RoundedRectangle(cornerRadius: 6, style: .continuous)
                                .fill(isAddHovered ? palette.rowHoverFill : Color.clear)
                        )
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .onHover { isAddHovered = $0 }
                .help("在此项目新建对话")

                Menu {
                    projectMenuItems
                } label: {
                    Image(systemName: "ellipsis")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(isMoreHovered ? palette.primaryText : palette.secondaryText)
                        .frame(width: 24, height: 24)
                        .background(
                            RoundedRectangle(cornerRadius: 6, style: .continuous)
                                .fill(isMoreHovered ? palette.rowHoverFill : Color.clear)
                        )
                        .contentShape(Rectangle())
                }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .fixedSize()
                .onHover { isMoreHovered = $0 }
                .help("项目操作")
            }
            .padding(.trailing, 6)
            .opacity(isHovered ? 1 : 0)
            .allowsHitTesting(isHovered)
        }
        .frame(minHeight: 33)
        .background(
            RoundedRectangle(cornerRadius: 7.5, style: .continuous)
                .fill(isHovered ? palette.rowHoverFill : Color.clear)
        )
        .contentShape(Rectangle())
        .animation(.easeOut(duration: 0.12), value: isHovered)
        .onHover { isHovered = $0 }
        .contextMenu {
            projectMenuItems
        }
        .help(projectTooltip)
    }

    private var projectTooltip: String {
        var parts: [String] = [project.displayName]
        if !project.rootPath.isEmpty {
            parts.append(abbreviateHomePath(project.rootPath))
        }
        if !project.gitBranch.isEmpty {
            let dirtySuffix = (project.gitDirtyCount ?? 0) > 0 ? " (\(project.gitDirtyCount!) modified)" : ""
            parts.append("git: \(project.gitBranch)\(dirtySuffix)")
        }
        if project.openTodos > 0 {
            parts.append("\(project.openTodos) Todo")
        }
        return parts.joined(separator: " · ")
    }

    @ViewBuilder
    private var projectMenuItems: some View {
        Button(action: onNewChat) {
            Label("新建对话", systemImage: "square.and.pencil")
        }

        Divider()

        Button(action: onVerify) {
            Label("运行自检 (Verify)", systemImage: "checkmark.shield")
        }

        if !project.rootPath.isEmpty {
            Button(action: onReveal) {
                Label("在 Finder 中显示", systemImage: "folder")
            }
        }

        Button(action: onOpenTodos) {
            let suffix = project.openTodos > 0 ? " (\(project.openTodos))" : ""
            Label("项目 Todo\(suffix)", systemImage: "checklist")
        }

        Divider()

        Button(action: onTogglePin) {
            Label(project.pinned ? "取消置顶" : "置顶项目", systemImage: project.pinned ? "pin.slash" : "pin")
        }

        Button(action: onArchive) {
            Label("归档隐藏", systemImage: "archivebox")
        }

        Divider()

        Button(role: .destructive, action: onDelete) {
            Label("从列表移除（不删本地文件）", systemImage: "trash")
        }
    }
}

struct InboxSectionHeaderRow: View {
    let count: Int
    let isExpanded: Bool
    var hasActiveChat: Bool = false
    let palette: SidebarPalette
    let onToggle: () -> Void
    let onNewChat: () -> Void
    @State private var isHovered: Bool = false
    @State private var isAddHovered: Bool = false

    var body: some View {
        HStack(spacing: 4) {
            Button(action: onToggle) {
                HStack(spacing: 6) {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(palette.tertiaryText)
                        .rotationEffect(.degrees(isExpanded ? 90 : 0))
                        .frame(width: 12)
                        .animation(.easeOut(duration: 0.14), value: isExpanded)

                    Image(systemName: "bubble.left.and.bubble.right")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(palette.secondaryText)
                        .frame(width: 15)

                    Text("对话")
                        .font(.system(size: 12.5, weight: .semibold))
                        .foregroundStyle(palette.secondaryText)
                        .lineLimit(1)

                    if hasActiveChat && !isExpanded {
                        Circle()
                            .fill(palette.busyDotColor)
                            .frame(width: 5, height: 5)
                    }

                    Spacer(minLength: 4)

                    if count > 0 {
                        Text("\(count)")
                            .font(.system(size: 11, weight: .medium).monospacedDigit())
                            .foregroundStyle(palette.tertiaryText)
                    }
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            Button(action: onNewChat) {
                Image(systemName: "plus")
                    .font(.system(size: 11.5, weight: .semibold))
                    .foregroundStyle(isAddHovered ? palette.primaryText : palette.secondaryText)
                    .frame(width: 22, height: 22)
                    .background(
                        RoundedRectangle(cornerRadius: 5.5, style: .continuous)
                            .fill(isAddHovered ? palette.activeChatFill : palette.searchFieldFill)
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: 5.5, style: .continuous)
                            .stroke(palette.searchFieldBorder, lineWidth: 0.5)
                    )
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .onHover { isAddHovered = $0 }
            .help("新建普通对话（不挂载项目）")
        }
        .padding(.leading, 8)
        .padding(.trailing, 4)
        .frame(height: 30)
        .background(
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .fill(isHovered ? palette.rowHoverFill : Color.clear)
        )
        .contentShape(Rectangle())
        .onHover { isHovered = $0 }
    }
}

struct ConversationRowView: View {
    let chat: ChatItem
    let isActive: Bool
    let isBusy: Bool
    let isRenaming: Bool
    let isInboxRow: Bool
    let currentProjectSlug: String
    let allProjects: [ProjectItem]
    let staticPreview: Bool
    let palette: SidebarPalette

    @Binding var renameText: String
    let renameFocusTrigger: Int
    let onRequestKeyWindow: () -> Void
    let onOpen: () -> Void
    let onBeginRename: () -> Void
    let onCommitRename: () -> Void
    let onCancelRename: () -> Void
    let onMoveToProject: (ProjectItem) -> Void
    let onUnbind: () -> Void
    let onCopyId: () -> Void

    @State private var isHovered: Bool = false
    @State private var isMenuHovered: Bool = false

    private var sanitized: (text: String, isPlaceholder: Bool) {
        chat.displayTitleResult
    }

    var body: some View {
        ZStack(alignment: .trailing) {
            if isRenaming {
                HStack(spacing: 7) {
                    leadingIcon
                    FocusAwareTextField(
                        placeholder: "输入新标题…",
                        text: $renameText,
                        fontSize: 13,
                        fontWeight: .regular,
                        focusTrigger: renameFocusTrigger,
                        selectAllOnFocus: true,
                        onRequestKeyWindow: onRequestKeyWindow,
                        onSubmit: onCommitRename,
                        onCancel: onCancelRename
                    )
                    .frame(height: 21)
                    .padding(.horizontal, 6)
                    .background(
                        RoundedRectangle(cornerRadius: 5, style: .continuous)
                            .fill(palette.searchFieldFill)
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: 5, style: .continuous)
                            .strokeBorder(Color.accentColor.opacity(0.65), lineWidth: 1)
                    )
                }
                .padding(.leading, 9)
                .padding(.trailing, 8)
                .frame(maxWidth: .infinity, minHeight: 31, maxHeight: 31, alignment: .leading)
            } else {
                // Single instantaneous Button (NO double-tap gesture recognizer delay!)
                Button(action: onOpen) {
                    HStack(spacing: 7) {
                        leadingIcon

                        Text(sanitized.text)
                            .font(.system(size: 13, weight: isActive ? .medium : .regular))
                            .foregroundStyle(
                                isActive
                                    ? palette.primaryText
                                    : (sanitized.isPlaceholder ? palette.secondaryText : palette.primaryText.opacity(0.92))
                            )
                            .lineLimit(1)
                            .truncationMode(.tail)
                            .frame(maxWidth: .infinity, alignment: .leading)

                        let timeLabel = formatRelativeChatTime(chat.updatedEpoch)
                        if !timeLabel.isEmpty {
                            Text(timeLabel)
                                .font(.system(size: 11, weight: .regular).monospacedDigit())
                                .foregroundStyle(palette.tertiaryText)
                                .lineLimit(1)
                                .fixedSize(horizontal: true, vertical: false)
                                .opacity(isHovered ? 0 : 1)
                        }
                    }
                    .padding(.leading, 9)
                    .padding(.trailing, 8)
                    .frame(maxWidth: .infinity, minHeight: 31, maxHeight: 31, alignment: .leading)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)

                Menu {
                    conversationMenuItems
                } label: {
                    Image(systemName: isInboxRow ? "folder.badge.plus" : "ellipsis")
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(isMenuHovered ? palette.primaryText : palette.secondaryText)
                        .frame(width: 23, height: 23)
                        .background(
                            RoundedRectangle(cornerRadius: 5.5, style: .continuous)
                                .fill(isMenuHovered ? palette.rowHoverFill : Color.clear)
                        )
                        .contentShape(Rectangle())
                }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .fixedSize()
                .padding(.trailing, 5)
                .opacity(isHovered ? 1 : 0)
                .allowsHitTesting(isHovered)
                .onHover { isMenuHovered = $0 }
                .help(isInboxRow ? "归入项目或更多操作" : "对话操作")
            }
        }
        .frame(minHeight: 31)
        .background(
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .fill(isActive ? palette.activeChatFill : (isHovered ? palette.rowHoverFill : Color.clear))
        )
        .overlay(alignment: .leading) {
            if !isInboxRow {
                Rectangle()
                    .fill(palette.hairline)
                    .frame(width: 1, height: 20)
                    .offset(x: -6)
            }
        }
        .padding(.leading, isInboxRow ? 8 : 20)
        .contentShape(Rectangle())
        .onHover { isHovered = $0 }
        .contextMenu {
            conversationMenuItems
        }
        .help(sanitized.text)
    }

    @ViewBuilder
    private var leadingIcon: some View {
        if isBusy {
            PulsingBusyDotView(color: palette.busyDotColor, staticPreview: staticPreview)
        } else if chat.isAgentChat == true {
            Image(systemName: "sparkles")
                .font(.system(size: 11.5, weight: .medium))
                .foregroundStyle(isActive ? palette.primaryText : palette.secondaryText)
                .frame(width: 14, height: 14)
        } else {
            Image(systemName: "bubble.left")
                .font(.system(size: 11, weight: .regular))
                .foregroundStyle(isActive ? palette.primaryText : palette.tertiaryText)
                .frame(width: 14, height: 14)
        }
    }

    @ViewBuilder
    private var conversationMenuItems: some View {
        Button(action: onOpen) {
            Label("打开对话", systemImage: "arrow.up.right")
        }

        Button(action: onBeginRename) {
            Label("重命名…", systemImage: "pencil")
        }

        if !allProjects.isEmpty {
            Menu {
                ForEach(allProjects) { target in
                    let isCurrent = (!isInboxRow && target.slug == currentProjectSlug)
                    Button {
                        if !isCurrent {
                            onMoveToProject(target)
                        }
                    } label: {
                        if isCurrent {
                            Label(target.displayName, systemImage: "checkmark")
                        } else {
                            Text(target.displayName)
                        }
                    }
                    .disabled(isCurrent)
                }
            } label: {
                Label(isInboxRow ? "归入项目" : "移动到项目", systemImage: "folder")
            }
        }

        if !isInboxRow {
            Button(action: onUnbind) {
                Label("移出项目", systemImage: "folder.badge.minus")
            }
        }

        Divider()

        Button(action: onCopyId) {
            Label("复制对话 ID", systemImage: "doc.on.doc")
        }
    }
}

struct EmptySidebarStateView: View {
    let isGatewayOnline: Bool
    let isSearching: Bool
    let palette: SidebarPalette
    let onClearSearch: () -> Void
    let onLinkDir: () -> Void
    let onScan: () -> Void

    var body: some View {
        VStack(spacing: 10) {
            Image(systemName: isSearching ? "magnifyingglass" : (isGatewayOnline ? "folder" : "bolt.slash"))
                .font(.system(size: 20, weight: .light))
                .foregroundStyle(palette.tertiaryText)

            Text(isSearching ? "无匹配的项目或对话" : (isGatewayOnline ? "暂无工作区项目" : "正在连接本地网关…"))
                .font(.system(size: 13.5, weight: .semibold))
                .foregroundStyle(palette.secondaryText)

            if isSearching {
                Button("清空筛选", action: onClearSearch)
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundStyle(Color.accentColor)
                    .buttonStyle(.plain)
            } else if isGatewayOnline {
                HStack(spacing: 14) {
                    Button("关联目录…", action: onLinkDir)
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(Color.accentColor)
                        .buttonStyle(.plain)

                    Button("扫描工作区", action: onScan)
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(palette.secondaryText)
                        .buttonStyle(.plain)
                }
            }
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 40)
    }
}

// MARK: - Zone 3: Comfortable Bottom Utility Strip (36pt) & Scoped Todo Drawer (13pt Items)

/// Pure SwiftUI vector checklist glyph — 100% immune to macOS SF Symbol hierarchical NSAppearance inversion
struct TodoChecklistIcon: View {
    let color: Color

    var body: some View {
        Canvas { ctx, size in
            var checkPath = Path()
            checkPath.move(to: CGPoint(x: 1.0, y: 3.5))
            checkPath.addLine(to: CGPoint(x: 2.7, y: 5.2))
            checkPath.addLine(to: CGPoint(x: 5.6, y: 1.8))
            ctx.stroke(
                checkPath,
                with: .color(color),
                style: StrokeStyle(lineWidth: 1.35, lineCap: .round, lineJoin: .round)
            )

            let topBar = Path(roundedRect: CGRect(x: 7.4, y: 2.75, width: 5.1, height: 1.4), cornerRadius: 0.7)
            ctx.fill(topBar, with: .color(color))

            let dotRect = CGRect(x: 1.6, y: 7.8, width: 3.1, height: 3.1)
            ctx.stroke(
                Path(ellipseIn: dotRect),
                with: .color(color),
                style: StrokeStyle(lineWidth: 1.2)
            )

            let bottomBar = Path(roundedRect: CGRect(x: 7.4, y: 8.65, width: 5.1, height: 1.4), cornerRadius: 0.7)
            ctx.fill(bottomBar, with: .color(color))
        }
        .frame(width: 13.5, height: 12.5)
    }
}

/// Pure SwiftUI vector 2x2 grid glyph — crisp monochrome stroke in both Light & Dark appearances
struct DashboardGridIcon: View {
    let color: Color

    var body: some View {
        VStack(spacing: 2.2) {
            HStack(spacing: 2.2) {
                RoundedRectangle(cornerRadius: 1.35, style: .continuous)
                    .stroke(color, lineWidth: 1.25)
                    .frame(width: 4.9, height: 4.9)
                RoundedRectangle(cornerRadius: 1.35, style: .continuous)
                    .stroke(color, lineWidth: 1.25)
                    .frame(width: 4.9, height: 4.9)
            }
            HStack(spacing: 2.2) {
                RoundedRectangle(cornerRadius: 1.35, style: .continuous)
                    .stroke(color, lineWidth: 1.25)
                    .frame(width: 4.9, height: 4.9)
                RoundedRectangle(cornerRadius: 1.35, style: .continuous)
                    .stroke(color, lineWidth: 1.25)
                    .frame(width: 4.9, height: 4.9)
            }
        }
        .frame(width: 13, height: 13)
    }
}

struct ScopedTodoDrawerView: View {
    @ObservedObject var vm: OverlayViewModel
    let palette: SidebarPalette

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                TodoChecklistIcon(color: palette.todoDot)

                Menu {
                    ForEach(vm.nonArchivedSortedProjects) { proj in
                        Button {
                            vm.todoTargetSlug = proj.slug
                            Task { await vm.refreshState(force: true, explicitProject: proj.slug) }
                        } label: {
                            let suffix = proj.openTodos > 0 ? " (\(proj.openTodos))" : ""
                            if proj.slug == vm.effectiveTodoSlug {
                                Label("\(proj.displayName)\(suffix)", systemImage: "checkmark")
                            } else {
                                Text("\(proj.displayName)\(suffix)")
                            }
                        }
                    }
                } label: {
                    HStack(spacing: 4) {
                        Text(vm.activeTodoProjectName)
                            .font(.system(size: 12.5, weight: .semibold))
                            .foregroundStyle(palette.primaryText)
                            .lineLimit(1)
                        Image(systemName: "chevron.up.chevron.down")
                            .font(.system(size: 9.5, weight: .semibold))
                            .foregroundStyle(palette.tertiaryText)
                    }
                }
                .menuStyle(.borderlessButton)
                .fixedSize()

                Spacer()

                Button {
                    vm.isTodoDrawerOpen = false
                    vm.onResignKeyRequested?()
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(palette.secondaryText)
                        .frame(width: 22, height: 22)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
            }

            if !vm.effectiveTodoSlug.isEmpty {
                HStack(spacing: 6) {
                    FocusAwareTextField(
                        placeholder: "添加 Todo，回车提交…",
                        text: $vm.newTodoText,
                        fontSize: 12.5,
                        focusTrigger: vm.todoInputFocusTrigger,
                        onRequestKeyWindow: { vm.onRequestKeyWindow?() },
                        onSubmit: { vm.addTodo() },
                        onCancel: {
                            vm.isTodoDrawerOpen = false
                            vm.onResignKeyRequested?()
                        }
                    )
                    .frame(height: 20)

                    if !vm.newTodoText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        Button("添加") {
                            vm.addTodo()
                        }
                        .font(.system(size: 11.5, weight: .semibold))
                        .buttonStyle(.borderedProminent)
                        .controlSize(.small)
                    }
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 5)
                .background(palette.searchFieldFill, in: RoundedRectangle(cornerRadius: 6.5, style: .continuous))

                let todos = vm.currentProjectOpenTodos
                if todos.isEmpty {
                    Text("没有未完成的 Todo")
                        .font(.system(size: 12))
                        .foregroundStyle(palette.tertiaryText)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 10)
                } else {
                    ScrollView {
                        LazyVStack(spacing: 3) {
                            ForEach(todos) { todo in
                                TodoItemRowView(
                                    todo: todo,
                                    palette: palette,
                                    onComplete: { vm.completeTodo(todo) },
                                    onRemove: { vm.removeTodo(todo) }
                                )
                            }
                        }
                    }
                    .frame(maxHeight: 150)
                }
            } else {
                Text("请先关联一个项目")
                    .font(.system(size: 12))
                    .foregroundStyle(palette.tertiaryText)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 10)
            }
        }
        .padding(10)
        .background(
            RoundedRectangle(cornerRadius: 8.5, style: .continuous)
                .fill(palette.elevatedCardFill)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 8.5, style: .continuous)
                .strokeBorder(palette.elevatedCardStroke, lineWidth: 0.5)
        )
    }
}

struct TodoItemRowView: View {
    let todo: TodoItem
    let palette: SidebarPalette
    let onComplete: () -> Void
    let onRemove: () -> Void
    @State private var isHovered: Bool = false

    var body: some View {
        HStack(spacing: 7) {
            Button(action: onComplete) {
                Image(systemName: todo.status == "in_progress" ? "clock.circle" : "circle")
                    .font(.system(size: 13))
                    .foregroundStyle(todo.status == "in_progress" ? Color.accentColor : palette.secondaryText)
                    .frame(width: 22, height: 22)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .help("标记已完成")

            Text(todo.title)
                .font(.system(size: 13))
                .foregroundStyle(palette.primaryText)
                .lineLimit(2)
                .frame(maxWidth: .infinity, alignment: .leading)

            if isHovered {
                Button(action: onRemove) {
                    Image(systemName: "trash")
                        .font(.system(size: 11))
                        .foregroundStyle(palette.secondaryText)
                        .frame(width: 22, height: 22)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .help("删除 Todo")
            }
        }
        .padding(.horizontal, 6)
        .padding(.vertical, 4)
        .frame(minHeight: 28)
        .background(
            RoundedRectangle(cornerRadius: 6, style: .continuous)
                .fill(isHovered ? palette.rowHoverFill : Color.clear)
        )
        .onHover { isHovered = $0 }
    }
}

struct BottomUtilityStripView: View {
    @ObservedObject var vm: OverlayViewModel
    let palette: SidebarPalette

    @State private var isTodoHovered: Bool = false
    @State private var isRefreshHovered: Bool = false
    @State private var isDashHovered: Bool = false
    @State private var isPeekHovered: Bool = false

    var body: some View {
        let openCount = vm.currentProjectOpenTodosCount
        let swarmCount = vm.activeSwarmCount

        HStack(spacing: 6) {
            Button {
                vm.toggleBottomTodoDrawer()
            } label: {
                HStack(spacing: 5) {
                    TodoChecklistIcon(color: openCount > 0 ? palette.todoDot : palette.secondaryText)

                    if vm.currentSidebarWidth >= (swarmCount > 1 ? 215 : 190) {
                        Text("Todo")
                            .font(.system(size: 12, weight: openCount > 0 ? .semibold : .medium))
                            .foregroundStyle(openCount > 0 ? palette.primaryText : palette.secondaryText)
                    }

                    if openCount > 0 {
                        Text("\(openCount)")
                            .font(.system(size: 11, weight: .semibold).monospacedDigit())
                            .foregroundStyle(palette.todoDot)
                    }
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 4.5)
                .background(
                    Capsule(style: .continuous)
                        .fill(isTodoHovered || vm.isTodoDrawerOpen ? palette.activeChatFill : Color.clear)
                )
                .contentShape(Capsule(style: .continuous))
            }
            .buttonStyle(.plain)
            .onHover { isTodoHovered = $0 }
            .help("打开项目 Todo 抽屉")

            if !vm.isGatewayOnline {
                HStack(spacing: 4) {
                    Circle()
                        .fill(palette.todoDot)
                        .frame(width: 5.5, height: 5.5)
                    if vm.currentSidebarWidth >= 220 {
                        Text("离线")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(palette.secondaryText)
                    }
                }
            } else if swarmCount > 1,
                      let swarmBadge = formatActiveSwarmBadgeText(
                          count: swarmCount,
                          compact: vm.currentSidebarWidth < 245
                      ) {
                HStack(spacing: 4) {
                    PulsingBusyDotView(
                        color: palette.busyDotColor,
                        staticPreview: vm.isPreviewRenderMode
                    )
                    .scaleEffect(0.82)
                    .frame(width: 11, height: 11)

                    Text(swarmBadge)
                        .font(.system(size: 10.5, weight: .semibold).monospacedDigit())
                        .foregroundStyle(palette.busyDotColor)
                        .lineLimit(1)
                        .fixedSize(horizontal: true, vertical: false)
                }
                .padding(.horizontal, 6.5)
                .padding(.vertical, 3)
                .background(
                    Capsule(style: .continuous)
                        .fill(palette.busyDotColor.opacity(palette.isDark ? 0.14 : 0.11))
                )
                .overlay(
                    Capsule(style: .continuous)
                        .stroke(palette.busyDotColor.opacity(palette.isDark ? 0.28 : 0.24), lineWidth: 0.5)
                )
                .help("\(swarmCount) 个并行对话运行中 (Swarm)")
            }

            Spacer(minLength: 4)

            HStack(spacing: 3) {
                Button {
                    Task { await vm.refreshState(force: true) }
                } label: {
                    Group {
                        if vm.isRefreshing {
                            ProgressView()
                                .controlSize(.mini)
                                .scaleEffect(0.7)
                        } else {
                            Image(systemName: "arrow.clockwise")
                                .font(.system(size: 12.5, weight: .medium))
                        }
                    }
                    .foregroundStyle(isRefreshHovered ? palette.primaryText : palette.secondaryText)
                    .frame(width: 28, height: 28)
                    .background(
                        RoundedRectangle(cornerRadius: 6.5, style: .continuous)
                            .fill(isRefreshHovered ? palette.rowHoverFill : Color.clear)
                    )
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .onHover { isRefreshHovered = $0 }
                .help("立即同步工作区状态")

                Button {
                    vm.openDashboard()
                } label: {
                    DashboardGridIcon(color: isDashHovered ? palette.primaryText : palette.secondaryText)
                        .frame(width: 28, height: 28)
                        .background(
                            RoundedRectangle(cornerRadius: 6.5, style: .continuous)
                                .fill(isDashHovered ? palette.rowHoverFill : Color.clear)
                        )
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .onHover { isDashHovered = $0 }
                .help("打开本地控制台看板")

                Button {
                    vm.isSidebarVisible = false
                } label: {
                    Image(systemName: "sidebar.left")
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(isPeekHovered ? palette.primaryText : palette.secondaryText)
                        .frame(width: 28, height: 28)
                        .background(
                            RoundedRectangle(cornerRadius: 6.5, style: .continuous)
                                .fill(isPeekHovered ? palette.rowHoverFill : Color.clear)
                        )
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .onHover { isPeekHovered = $0 }
                .help("切换 Gemini 原生边栏 (⌥⌘P)")
            }
        }
        .padding(.leading, 10)
        .padding(.trailing, 8)
        .frame(height: 36)
    }
}

struct ToastBannerView: View {
    let toast: ToastBanner
    let palette: SidebarPalette
    let onDismiss: () -> Void

    private var tint: Color {
        switch toast.kind {
        case .success: return palette.busyDotColor
        case .failure: return Color(red: 239.0 / 255.0, green: 68.0 / 255.0, blue: 68.0 / 255.0)
        case .info: return .accentColor
        }
    }

    private var iconName: String {
        switch toast.kind {
        case .success: return "checkmark.circle.fill"
        case .failure: return "xmark.octagon.fill"
        case .info: return "info.circle.fill"
        }
    }

    var body: some View {
        HStack(spacing: 7) {
            Image(systemName: iconName)
                .font(.system(size: 12.5))
                .foregroundStyle(tint)
            Text(toast.text)
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(palette.primaryText)
                .lineLimit(2)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(action: onDismiss) {
                Image(systemName: "xmark")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(palette.secondaryText)
                    .frame(width: 20, height: 20)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 7.5)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(palette.elevatedCardFill)
                .shadow(color: Color.black.opacity(palette.isDark ? 0.28 : 0.08), radius: 8, x: 0, y: 3)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(palette.elevatedCardStroke, lineWidth: 0.5)
        )
    }
}

// MARK: - Scoped-Key Non-Activating NSPanel (IME-Safe + Auto-Allow Interaction Stamp)

final class OverlayPanel: NSPanel {
    var onEscapePressed: (() -> Void)?
    var onOutsideTextClick: (() -> Void)?

    private static let interactionTimestampPath = "/tmp/gemini-project-bar-interaction.ts"
    private static let interactionQueue = DispatchQueue(
        label: "com.sakura.gemini-project-bar.interaction-ts",
        qos: .utility
    )

    private var lastInteractionWriteAt: TimeInterval = 0
    private var pendingResignAfterMouseUp: Bool = false

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    override func makeKey() {
        pendingResignAfterMouseUp = false
        super.makeKey()
    }

    private func recordInteractionIfNeeded() {
        let now = Date().timeIntervalSince1970
        guard now - lastInteractionWriteAt >= 1.0 else { return }
        lastInteractionWriteAt = now
        let stamp = String(format: "%.3f", now)
        let path = Self.interactionTimestampPath
        Self.interactionQueue.async {
            try? stamp.write(toFile: path, atomically: true, encoding: .utf8)
        }
    }

    private func isTextInputView(_ view: NSView?) -> Bool {
        var cur = view
        while let v = cur {
            if v is NSTextView { return true }
            if let tf = v as? NSTextField, tf.isEditable { return true }
            cur = v.superview
        }
        return false
    }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .leftMouseDown, .rightMouseDown, .otherMouseDown, .keyDown:
            recordInteractionIfNeeded()
        default:
            break
        }

        if event.type == .leftMouseDown {
            let hit = contentView?.hitTest(event.locationInWindow)
            if isTextInputView(hit) {
                pendingResignAfterMouseUp = false
                if !isKeyWindow {
                    makeKey()
                }
            } else if isKeyWindow {
                onOutsideTextClick?()
                pendingResignAfterMouseUp = true
            }
            super.sendEvent(event)
            return
        }

        if event.type == .leftMouseUp {
            let shouldResign = pendingResignAfterMouseUp
            pendingResignAfterMouseUp = false
            super.sendEvent(event)
            if shouldResign,
               isKeyWindow,
               !pendingResignAfterMouseUp,
               (firstResponder as? NSTextView)?.hasMarkedText() != true {
                let hit = contentView?.hitTest(event.locationInWindow)
                if !isTextInputView(hit) {
                    resignKey()
                }
            }
            return
        }

        super.sendEvent(event)
    }

    override func cancelOperation(_ sender: Any?) {
        if (firstResponder as? NSTextView)?.hasMarkedText() == true {
            return
        }
        onEscapePressed?()
    }
}

// MARK: - AXObserver Callback Bridge

private func geminiAXObserverCallback(
    _ observer: AXObserver,
    _ element: AXUIElement,
    _ notification: CFString,
    _ refcon: UnsafeMutableRawPointer?
) {
    guard let refcon else { return }
    let delegate = Unmanaged<OverlayAppDelegate>.fromOpaque(refcon).takeUnretainedValue()
    Task { @MainActor in
        delegate.handleAXObserverNotification(notification as String)
    }
}

// MARK: - App Controller & Window Tracker

private func geminiProjectBarCarbonHotKeyHandler(
    _ nextHandler: EventHandlerCallRef?,
    _ event: EventRef?,
    _ userData: UnsafeMutableRawPointer?
) -> OSStatus {
    guard let event, let userData else { return OSStatus(eventNotHandledErr) }
    var hotKeyID = EventHotKeyID()
    let status = GetEventParameter(
        event,
        EventParamName(kEventParamDirectObject),
        EventParamType(typeEventHotKeyID),
        nil,
        MemoryLayout<EventHotKeyID>.size,
        nil,
        &hotKeyID
    )
    guard status == noErr, hotKeyID.signature == OverlayAppDelegate.hotKeySignature else {
        return OSStatus(eventNotHandledErr)
    }
    let delegate = Unmanaged<OverlayAppDelegate>.fromOpaque(userData).takeUnretainedValue()
    let id = hotKeyID.id
    Task { @MainActor in
        delegate.handleGlobalHotKey(id: id)
    }
    return noErr
}

@MainActor
final class OverlayAppDelegate: NSObject, NSApplicationDelegate {
    nonisolated fileprivate static let hotKeySignature: OSType = 0x47504252 // "GPBR"
    private static let hotKeyToggleSidebarID: UInt32 = 1 // ⌥⌘P
    private static let hotKeyFocusSearchID: UInt32 = 2   // ⌘K

    private let viewModel = OverlayViewModel()
    private var panel: OverlayPanel!
    private var statusItem: NSStatusItem?
    private var statusToggleSidebarItem: NSMenuItem?
    private var statusToggleHideItem: NSMenuItem?
    private var statusProjectItem: NSMenuItem?
    private var statusAXItem: NSMenuItem?

    private var pollTimer: Timer?
    private var logTrimTimer: Timer?
    private let logTrimQueue = DispatchQueue(label: "com.sakura.gemini-project-bar.log-trim", qos: .utility)
    private var currentPollInterval: TimeInterval = 0
    private var adaptivePoll = AdaptivePollState()
    private var userManuallyHidden: Bool = false
    private var isShowingOpenPanel: Bool = false

    private var lastGeminiWindowRect: CGRect?
    private var lastContentTopOffset: CGFloat?
    private var lastSplitterX: CGFloat?
    private var lastNativeSidebarWidth: CGFloat?
    private var persistedNativeSidebarWidth: CGFloat?
    private var pendingPersistSidebarWidth: CGFloat?
    private var persistSidebarWidthWorkItem: DispatchWorkItem?
    private var lastGeminiCGWindowID: CGWindowID?
    private var trackedCGWindowID: CGWindowID?

    private var cachedRemoteLayout: GeminiSidebarLayout?
    private var cachedRemoteLayoutPID: pid_t = 0
    private var cachedRemoteLayoutAt: Date = .distantPast
    private var lastRemoteLayoutFetchAt: Date = .distantPast
    private var remoteLayoutTask: Task<Void, Never>?

    // Background zero-IPC local AX layout queue
    private let axLayoutQueue = DispatchQueue(label: "com.sakura.gemini-project-bar.ax-layout", qos: .userInteractive)
    private var axLayoutInFlight: Bool = false
    private var lastAXTrustCheckAt: TimeInterval = 0
    private var cachedAXTrusted: Bool = AXIsProcessTrusted()
    private var lastAXLayoutFetchAt: TimeInterval = 0
    private var cachedLocalAXLayout: GeminiSidebarLayout?
    private var cachedLocalAXWindowElement: AXUIElement?
    private var cachedLocalAXLayoutPID: pid_t = 0
    private var cachedLocalAXLayoutAt: TimeInterval = 0

    // Debounce sidebarOpen true -> false (2 consecutive misses or 180ms) to prevent single-frame flashes
    private var lastConfirmedSidebarOpen: Bool = true
    private var sidebarCloseConfirmCount: Int = 0
    private var sidebarCloseFirstSeenAt: TimeInterval = 0

    // Presentation / z-order cache
    private var lastPresentationMode: PanelPresentationMode?
    private var lastOrderedAboveWindowID: CGWindowID?

    // Auto-allow fast-switch lock cache
    private var lastAutoAllowLockCheckAt: TimeInterval = 0
    private var cachedAutoAllowSwitching: Bool = false

    // Window-scoped 15s TTL conversation title cache (never caches ambiguous titles)
    private struct CachedConvEntry {
        let convId: String
        let cachedAt: Date
    }
    private var lastWindowTitle: String = ""
    private var titleToConvIdCache: [String: CachedConvEntry] = [:]
    private var lastSidebarMissScanAt: [String: Date] = [:]
    private var sidebarScanInFlight: Bool = false
    private let sidebarQueue = DispatchQueue(label: "com.sakura.gemini-project-bar.ax-sidebar", qos: .userInteractive)

    // Local AXObserver
    private var axObserver: AXObserver?
    private var axObservedPID: pid_t = 0
    private var axObservedWindow: AXUIElement?
    private var axSyncCoalesced: Bool = false
    private var lastAXLayoutChangedAt: TimeInterval = 0
    private var pendingLayoutChangedWorkItem: DispatchWorkItem?

    // Event monitors & dynamic Carbon global hotkeys
    private var globalClickMonitor: Any?
    private var localKeyMonitor: Any?
    private var globalHotKeyHandlerRef: EventHandlerRef?
    private var toggleSidebarHotKeyRef: EventHotKeyRef?
    private var focusSearchHotKeyRef: EventHotKeyRef?
    private var globalHotKeysRegistered: Bool = false
    private var cancellables = Set<AnyCancellable>()

    func applicationDidFinishLaunching(_ notification: Notification) {
        trimOverlayStartupLogs()
        schedulePeriodicLogTrim()
        NSApp.setActivationPolicy(.accessory)
        setupMainMenu()

        let savedW = UserDefaults.standard.double(forKey: OverlayConstants.lastNativeSidebarWidthKey)
        if savedW > Double(OverlayConstants.sidebarMinNativeWidth) {
            persistedNativeSidebarWidth = CGFloat(savedW)
        }

        setupPanel()
        setupStatusBarItem()
        setupMonitorsAndNotifications()

        viewModel.onLayoutInvalidated = { [weak self] in
            guard let self else { return }
            self.panel.hasShadow = !self.viewModel.isSidebarVisible
            self.repositionPanelIfPossible()
            self.refreshMenuStatusLabels()
        }
        viewModel.onRequestKeyWindow = { [weak self] in
            self?.panel.makeKey()
        }
        viewModel.onRequestDirectoryPicker = { [weak self] in
            self?.presentDirectoryPicker()
        }
        viewModel.onResignKeyRequested = { [weak self] in
            self?.panel.resignKey()
        }

        viewModel.$state
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in self?.refreshMenuStatusLabels() }
            .store(in: &cancellables)
        viewModel.$todoTargetSlug
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in self?.refreshMenuStatusLabels() }
            .store(in: &cancellables)

        logBarDiag(
            "launched v2.2 axTrusted=\(AXIsProcessTrusted()) primaryCGH=\(primaryCGScreenHeight())",
            key: "startup",
            minInterval: 0
        )

        Task { await viewModel.refreshState(force: true) }
        syncWithGemini(forceSidebarRescan: true)
    }

    func applicationWillTerminate(_ notification: Notification) {
        pollTimer?.invalidate()
        pollTimer = nil
        logTrimTimer?.invalidate()
        logTrimTimer = nil
        remoteLayoutTask?.cancel()
        remoteLayoutTask = nil
        pendingLayoutChangedWorkItem?.cancel()
        pendingLayoutChangedWorkItem = nil
        if let pendingW = pendingPersistSidebarWidth, pendingW > OverlayConstants.sidebarMinNativeWidth {
            UserDefaults.standard.set(Double(pendingW), forKey: OverlayConstants.lastNativeSidebarWidthKey)
        }
        persistSidebarWidthWorkItem?.cancel()
        persistSidebarWidthWorkItem = nil
        detachAXObserver()
        unregisterGlobalHotKeys()
        if let handlerRef = globalHotKeyHandlerRef {
            RemoveEventHandler(handlerRef)
            globalHotKeyHandlerRef = nil
        }
        if let m = globalClickMonitor {
            NSEvent.removeMonitor(m)
            globalClickMonitor = nil
        }
        if let m = localKeyMonitor {
            NSEvent.removeMonitor(m)
            localKeyMonitor = nil
        }
        NSWorkspace.shared.notificationCenter.removeObserver(self)
        NotificationCenter.default.removeObserver(self)
        cancellables.removeAll()
        logBarDiag("terminating", key: "shutdown", minInterval: 0)
    }
    /// Hidden Edit menu on `NSApp.mainMenu` so `⌘C / ⌘V / ⌘X / ⌘A / ⌘Z / ⇧⌘Z` work natively in every TextField.
    private func setupMainMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "退出 Gemini Project Bar", action: #selector(quitApp), keyEquivalent: "q")
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redoItem = NSMenuItem(title: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redoItem.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(redoItem)
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        NSApp.mainMenu = mainMenu
    }

    private func setupPanel() {
        let initialWidth = persistedNativeSidebarWidth ?? OverlayConstants.sidebarDefaultWidth
        let initialRect = NSRect(x: 100, y: 120, width: initialWidth, height: 680)
        let p = OverlayPanel(
            contentRect: initialRect,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.becomesKeyOnlyIfNeeded = true
        p.acceptsMouseMovedEvents = true
        p.hidesOnDeactivate = false
        p.backgroundColor = .clear
        p.isOpaque = false
        // Seamless expanded sidebar has NO floating drop shadow; shadow enabled only for collapsed Native Peek pill.
        p.hasShadow = !viewModel.isSidebarVisible
        p.level = .normal
        // Explicitly omit `.moveToActiveSpace` to prevent cross-Space ghosting!
        p.collectionBehavior = [.fullScreenAuxiliary, .ignoresCycle]
        p.isMovable = false
        p.isReleasedWhenClosed = false

        p.onEscapePressed = { [weak self] in
            self?.handleEscape()
        }
        p.onOutsideTextClick = { [weak self] in
            guard let self else { return }
            if (self.panel.firstResponder as? NSTextView)?.hasMarkedText() == true { return }
            self.viewModel.finishActiveRenameIfNeeded()
        }

        let hosting = NSHostingView(rootView: OverlayRootView(vm: viewModel))
        hosting.frame = NSRect(origin: .zero, size: initialRect.size)
        hosting.autoresizingMask = [.width, .height]
        p.contentView = hosting
        p.orderOut(nil)
        self.panel = p
    }

    private func setupStatusBarItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "📁"
        item.button?.toolTip = "Gemini Project Sidebar v2"

        let menu = NSMenu()

        let projItem = NSMenuItem(title: "项目工作区: 加载中…", action: nil, keyEquivalent: "")
        projItem.isEnabled = false
        menu.addItem(projItem)
        self.statusProjectItem = projItem

        let axItem = NSMenuItem(title: "辅助功能: 检查中…", action: #selector(requestAXPermission), keyEquivalent: "")
        axItem.target = self
        menu.addItem(axItem)
        self.statusAXItem = axItem

        menu.addItem(.separator())

        let toggleSidebar = NSMenuItem(title: "切换 Gemini 原生边栏", action: #selector(toggleSidebarFromMenu), keyEquivalent: "p")
        toggleSidebar.keyEquivalentModifierMask = [.command, .option]
        toggleSidebar.target = self
        menu.addItem(toggleSidebar)
        self.statusToggleSidebarItem = toggleSidebar

        let toggleHide = NSMenuItem(title: "完全隐藏侧边栏", action: #selector(toggleHideFromMenu), keyEquivalent: "")
        toggleHide.target = self
        menu.addItem(toggleHide)
        self.statusToggleHideItem = toggleHide

        let reloadItem = NSMenuItem(title: "立即刷新", action: #selector(reloadFromMenu), keyEquivalent: "r")
        reloadItem.target = self
        menu.addItem(reloadItem)

        let dashItem = NSMenuItem(title: "打开控制看板", action: #selector(openDashboardFromMenu), keyEquivalent: "")
        dashItem.target = self
        menu.addItem(dashItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "退出 Gemini Project Bar", action: #selector(quitApp), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        item.menu = menu
        self.statusItem = item
        refreshMenuStatusLabels()
    }

    private func refreshMenuStatusLabels() {
        let projectCount = viewModel.nonArchivedSortedProjects.count
        let chatCount = viewModel.treeSnapshot.totalProjectChatsCount
        statusProjectItem?.title = "工作区: \(projectCount) 项目 · \(chatCount) 对话"

        let trusted = AXIsProcessTrusted()
        viewModel.axTrusted = trusted
        if trusted {
            statusAXItem?.title = "辅助功能权限: 已授权 (AXObserver)"
            statusAXItem?.isEnabled = false
        } else {
            statusAXItem?.title = "辅助功能权限: 未开启（零权限自适应模式）"
            statusAXItem?.isEnabled = true
        }
        statusToggleSidebarItem?.title = viewModel.isSidebarVisible ? "切换 Gemini 原生边栏" : "展开项目工作区边栏"
        statusToggleHideItem?.title = userManuallyHidden ? "显示项目边栏" : "完全隐藏项目边栏"
    }

    @objc private func requestAXPermission() {
        _ = CGRequestPostEventAccess()
        let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        _ = AXIsProcessTrustedWithOptions([key: true] as CFDictionary)
    }

    @objc private func toggleSidebarFromMenu() {
        userManuallyHidden = false
        viewModel.isSidebarVisible.toggle()
        refreshMenuStatusLabels()
        syncWithGemini(forceSidebarRescan: false)
    }

    @objc private func toggleHideFromMenu() {
        userManuallyHidden.toggle()
        if userManuallyHidden {
            hidePanelImmediately()
        } else {
            syncWithGemini(forceSidebarRescan: false)
        }
        refreshMenuStatusLabels()
    }

    @objc private func reloadFromMenu() {
        titleToConvIdCache.removeAll()
        lastSidebarMissScanAt.removeAll()
        syncWithGemini(forceSidebarRescan: true)
        Task { await viewModel.refreshState(force: true) }
    }

    @objc private func openDashboardFromMenu() {
        viewModel.openDashboard()
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }

    private func handleEscape() {
        if (panel.firstResponder as? NSTextView)?.hasMarkedText() == true {
            return
        }
        if viewModel.renamingChatId != nil {
            viewModel.cancelRenameChat()
            return
        }
        if viewModel.isCreatingProject {
            viewModel.isCreatingProject = false
            panel.resignKey()
            return
        }
        if viewModel.isTodoDrawerOpen {
            viewModel.isTodoDrawerOpen = false
            panel.resignKey()
            return
        }
        if !viewModel.searchQuery.isEmpty {
            viewModel.searchQuery = ""
            return
        }
        panel.resignKey()
    }

    private func triggerSearchShortcut() {
        userManuallyHidden = false
        if !viewModel.isSidebarVisible {
            viewModel.isSidebarVisible = true
        }
        syncWithGemini(forceSidebarRescan: false)
        panel.makeKeyAndOrderFront(nil)
        viewModel.focusSearchBar()
    }

    fileprivate func handleGlobalHotKey(id: UInt32) {
        guard !isShowingOpenPanel else { return }
        switch id {
        case Self.hotKeyToggleSidebarID:
            toggleSidebarFromMenu()
        case Self.hotKeyFocusSearchID:
            triggerSearchShortcut()
        default:
            break
        }
    }

    private func installGlobalHotKeyHandlerIfNeeded() {
        guard globalHotKeyHandlerRef == nil else { return }
        var eventType = EventTypeSpec(
            eventClass: OSType(kEventClassKeyboard),
            eventKind: UInt32(kEventHotKeyPressed)
        )
        let userData = Unmanaged.passUnretained(self).toOpaque()
        var handler: EventHandlerRef?
        let status = InstallEventHandler(
            GetApplicationEventTarget(),
            geminiProjectBarCarbonHotKeyHandler,
            1,
            &eventType,
            userData,
            &handler
        )
        if status == noErr {
            globalHotKeyHandlerRef = handler
        } else {
            logBarDiag("InstallEventHandler failed status=\(status)", key: "hotkey_handler")
        }
    }

    private func updateGlobalHotKeysRegistration(shouldRegister: Bool) {
        if shouldRegister {
            guard !globalHotKeysRegistered else { return }
            installGlobalHotKeyHandlerIfNeeded()
            let toggleID = EventHotKeyID(signature: Self.hotKeySignature, id: Self.hotKeyToggleSidebarID)
            var toggleRef: EventHotKeyRef?
            let s1 = RegisterEventHotKey(
                UInt32(kVK_ANSI_P),
                UInt32(cmdKey | optionKey),
                toggleID,
                GetApplicationEventTarget(),
                0,
                &toggleRef
            )
            if s1 == noErr { toggleSidebarHotKeyRef = toggleRef }

            let searchID = EventHotKeyID(signature: Self.hotKeySignature, id: Self.hotKeyFocusSearchID)
            var searchRef: EventHotKeyRef?
            let s2 = RegisterEventHotKey(
                UInt32(kVK_ANSI_K),
                UInt32(cmdKey),
                searchID,
                GetApplicationEventTarget(),
                0,
                &searchRef
            )
            if s2 == noErr { focusSearchHotKeyRef = searchRef }
            globalHotKeysRegistered = (s1 == noErr || s2 == noErr)
        } else {
            unregisterGlobalHotKeys()
        }
    }

    private func unregisterGlobalHotKeys() {
        if let ref = toggleSidebarHotKeyRef {
            UnregisterEventHotKey(ref)
            toggleSidebarHotKeyRef = nil
        }
        if let ref = focusSearchHotKeyRef {
            UnregisterEventHotKey(ref)
            focusSearchHotKeyRef = nil
        }
        globalHotKeysRegistered = false
    }

    private func setupMonitorsAndNotifications() {
        let wsCenter = NSWorkspace.shared.notificationCenter
        let wsNames: [NSNotification.Name] = [
            NSWorkspace.didActivateApplicationNotification,
            NSWorkspace.didDeactivateApplicationNotification,
            NSWorkspace.didHideApplicationNotification,
            NSWorkspace.didUnhideApplicationNotification,
            NSWorkspace.didTerminateApplicationNotification,
            NSWorkspace.didLaunchApplicationNotification,
            NSWorkspace.activeSpaceDidChangeNotification
        ]
        for name in wsNames {
            wsCenter.addObserver(self, selector: #selector(handleWorkspaceNotification(_:)), name: name, object: nil)
        }

        NotificationCenter.default.addObserver(
            self,
            selector: #selector(handleScreenParametersChanged(_:)),
            name: NSApplication.didChangeScreenParametersNotification,
            object: nil
        )

        globalClickMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] _ in
            let capturedLoc = NSEvent.mouseLocation
            Task { @MainActor [weak self] in
                guard let self, !self.isShowingOpenPanel, !self.userManuallyHidden else { return }
                let insideOwnWindow = NSApp.windows.contains { win in
                    win.isVisible && win.frame.contains(capturedLoc)
                }
                if !insideOwnWindow, self.panel.isKeyWindow {
                    self.viewModel.finishActiveRenameIfNeeded()
                    self.panel.resignKey()
                    let frontBundle = NSWorkspace.shared.frontmostApplication?.bundleIdentifier?.lowercased()
                    if frontBundle != OverlayConstants.geminiBundleIDLower {
                        self.syncWithGemini(forceSidebarRescan: false)
                    }
                }
            }
        }

        localKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            guard let self, !self.isShowingOpenPanel else { return event }
            let mods = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
            let chars = event.charactersIgnoringModifiers?.lowercased() ?? ""

            if event.keyCode == 53 && self.panel.isKeyWindow {
                if (self.panel.firstResponder as? NSTextView)?.hasMarkedText() == true {
                    return event
                }
                self.handleEscape()
                return nil
            }
            if !self.globalHotKeysRegistered {
                if mods == [.command] && chars == "k" {
                    self.triggerSearchShortcut()
                    return nil
                }
                if mods == [.command, .option] && chars == "p" {
                    self.toggleSidebarFromMenu()
                    return nil
                }
            }
            return event
        }
    }

    @objc private func handleScreenParametersChanged(_ notification: Notification) {
        adaptivePoll.triggerBurst(now: Date().timeIntervalSinceReferenceDate)
        syncWithGemini(forceSidebarRescan: false)
    }

    @objc private func handleWorkspaceNotification(_ notification: Notification) {
        if notification.name == NSWorkspace.activeSpaceDidChangeNotification {
            hidePanelImmediately()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.14) { [weak self] in
                guard let self else { return }
                self.adaptivePoll.triggerBurst(now: Date().timeIntervalSinceReferenceDate)
                self.syncWithGemini(forceSidebarRescan: false)
            }
            return
        }

        var activatedApp: NSRunningApplication? = nil
        if notification.name == NSWorkspace.didActivateApplicationNotification,
           let app = notification.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication {
            activatedApp = app
            let isGemini = app.bundleIdentifier?.lowercased() == OverlayConstants.geminiBundleIDLower
            let isSelf = app.processIdentifier == ProcessInfo.processInfo.processIdentifier
            if !isGemini && !isSelf && !isShowingOpenPanel && panel.isKeyWindow {
                viewModel.finishActiveRenameIfNeeded()
                panel.resignKey()
            }
        }
        syncWithGemini(forceSidebarRescan: false, activatedApp: activatedApp)
    }

    // MARK: - Local AXObserver Lifecycle

    private func attachAXObserverIfNeeded(pid: pid_t, windowElement: AXUIElement?) {
        guard AXIsProcessTrusted(), pid > 0 else {
            detachAXObserver()
            return
        }

        let samePID = (axObservedPID == pid && axObserver != nil)
        let sameWin: Bool
        if let cur = axObservedWindow, let next = windowElement {
            sameWin = CFEqual(cur, next)
        } else {
            sameWin = (axObservedWindow == nil && windowElement == nil)
        }
        if samePID && sameWin { return }

        detachAXObserver()

        var observer: AXObserver?
        let createStatus = AXObserverCreate(pid, geminiAXObserverCallback, &observer)
        guard createStatus == .success, let observer else {
            logBarDiag("AXObserverCreate failed pid=\(pid) status=\(createStatus.rawValue)", key: "ax_obs_err", minInterval: 15.0)
            return
        }

        let refcon = Unmanaged.passUnretained(self).toOpaque()
        let axApp = AXUIElementCreateApplication(pid)
        for notif in [
            kAXFocusedWindowChangedNotification as String,
            kAXMainWindowChangedNotification as String,
            kAXWindowCreatedNotification as String
        ] {
            AXObserverAddNotification(observer, axApp, notif as CFString, refcon)
        }

        if let win = windowElement {
            for notif in [
                kAXMovedNotification as String,
                kAXResizedNotification as String,
                kAXLayoutChangedNotification as String,
                kAXTitleChangedNotification as String,
                kAXWindowMiniaturizedNotification as String,
                kAXWindowDeminiaturizedNotification as String,
                kAXUIElementDestroyedNotification as String
            ] {
                AXObserverAddNotification(observer, win, notif as CFString, refcon)
            }
        }

        CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), .commonModes)
        self.axObserver = observer
        self.axObservedPID = pid
        self.axObservedWindow = windowElement
    }

    private func detachAXObserver() {
        pendingLayoutChangedWorkItem?.cancel()
        pendingLayoutChangedWorkItem = nil
        if let observer = axObserver {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), .commonModes)
        }
        axObserver = nil
        axObservedPID = 0
        axObservedWindow = nil
    }

    func handleAXObserverNotification(_ notificationName: String) {
        let now = Date().timeIntervalSinceReferenceDate
        let isMovedOrResized = (notificationName == (kAXMovedNotification as String))
            || (notificationName == (kAXResizedNotification as String))
        let isLayoutChanged = (notificationName == (kAXLayoutChangedNotification as String))

        if isMovedOrResized {
            adaptivePoll.triggerBurst(now: now)
        }

        // Throttle streaming kAXLayoutChangedNotification to 120ms without triggering 60Hz burst
        if isLayoutChanged {
            let elapsed = now - lastAXLayoutChangedAt
            if elapsed < 0.120 {
                if pendingLayoutChangedWorkItem == nil {
                    let delay = max(0.02, 0.120 - elapsed)
                    let work = DispatchWorkItem { [weak self] in
                        guard let self else { return }
                        self.pendingLayoutChangedWorkItem = nil
                        self.lastAXLayoutChangedAt = Date().timeIntervalSinceReferenceDate
                        self.syncWithGemini(forceSidebarRescan: false)
                    }
                    pendingLayoutChangedWorkItem = work
                    DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
                }
                return
            }
            lastAXLayoutChangedAt = now
            pendingLayoutChangedWorkItem?.cancel()
            pendingLayoutChangedWorkItem = nil
        }

        guard !axSyncCoalesced else { return }
        axSyncCoalesced = true
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.axSyncCoalesced = false
            let forceRescan = (notificationName == (kAXTitleChangedNotification as String))
            self.syncWithGemini(forceSidebarRescan: forceRescan)
        }
    }

    // MARK: - Zero-Main-Thread-IPC Polling & Layout Sync

    private func schedulePeriodicLogTrim() {
        logTrimTimer?.invalidate()
        let queue = logTrimQueue
        let timer = Timer.scheduledTimer(
            withTimeInterval: OverlayConstants.daemonLogTrimIntervalSec,
            repeats: true
        ) { _ in
            queue.async {
                trimOverlayStartupLogs()
            }
        }
        timer.tolerance = min(30.0, OverlayConstants.daemonLogTrimIntervalSec * 0.1)
        RunLoop.main.add(timer, forMode: .common)
        logTrimTimer = timer
    }

    private func schedulePoll(interval: TimeInterval) {
        guard abs(currentPollInterval - interval) > 0.004 || pollTimer == nil else { return }
        pollTimer?.invalidate()
        currentPollInterval = interval
        pollTimer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.syncWithGemini(forceSidebarRescan: false)
            }
        }
        if let timer = pollTimer {
            RunLoop.main.add(timer, forMode: .common)
        }
    }

    private func hidePanelImmediately() {
        lastGeminiCGWindowID = nil
        lastPresentationMode = .hidden
        lastOrderedAboveWindowID = nil
        if panel.isVisible {
            panel.resignKey()
            panel.orderOut(nil)
        }
        if panel.level != .normal {
            panel.level = .normal
        }
    }

    private func currentMouseAXPoint() -> CGPoint? {
        let primaryHeight = primaryCGScreenHeight()
        let loc = NSEvent.mouseLocation
        return CGPoint(x: loc.x, y: primaryHeight - loc.y)
    }

    private func schedulePersistSidebarWidth(_ width: CGFloat) {
        guard width > OverlayConstants.sidebarMinNativeWidth else { return }
        guard abs((persistedNativeSidebarWidth ?? 0) - width) >= 1.0 else { return }
        persistedNativeSidebarWidth = width
        pendingPersistSidebarWidth = width
        persistSidebarWidthWorkItem?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self, let pending = self.pendingPersistSidebarWidth else { return }
            self.persistSidebarWidthWorkItem = nil
            self.pendingPersistSidebarWidth = nil
            UserDefaults.standard.set(Double(pending), forKey: OverlayConstants.lastNativeSidebarWidthKey)
        }
        persistSidebarWidthWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4, execute: work)
    }

    private func isAutoAllowSwitchingActive(now: TimeInterval) -> Bool {
        if (now - lastAutoAllowLockCheckAt) < 0.25 {
            return cachedAutoAllowSwitching
        }
        lastAutoAllowLockCheckAt = now
        let active = isGeminiAutoAllowSwitching()
        cachedAutoAllowSwitching = active
        return active
    }

    private func resolveAXTrusted(now: TimeInterval, force: Bool = false) -> Bool {
        if force || lastAXTrustCheckAt == 0 || (now - lastAXTrustCheckAt) >= 2.0 {
            lastAXTrustCheckAt = now
            cachedAXTrusted = AXIsProcessTrusted()
        }
        return cachedAXTrusted
    }

    private func triggerLocalAXFetchIfNeeded(pid: pid_t, isFrontmost: Bool, now: TimeInterval, forceRescan: Bool) {
        guard cachedAXTrusted, pid > 0, !axLayoutInFlight else { return }
        let minInterval: TimeInterval
        if forceRescan || cachedLocalAXLayoutPID != pid || cachedLocalAXLayout == nil {
            minInterval = 0
        } else if adaptivePoll.isBursting(at: now) {
            minInterval = 0.060
        } else if isFrontmost {
            minInterval = 0.180
        } else {
            minInterval = 0.600
        }
        guard (now - lastAXLayoutFetchAt) >= minInterval else { return }
        lastAXLayoutFetchAt = now
        axLayoutInFlight = true

        axLayoutQueue.async { [weak self] in
            let snap = AXHelper.readLocalAXSnapshot(pid: pid)
            let sendableWin = snap?.windowElement.map { SendableAXElement(element: $0) }
            let layout = snap?.layout
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.axLayoutInFlight = false
                if let layout {
                    let prev = self.cachedLocalAXLayout
                    self.cachedLocalAXLayout = layout
                    self.cachedLocalAXWindowElement = sendableWin?.element
                    self.cachedLocalAXLayoutPID = pid
                    self.cachedLocalAXLayoutAt = Date().timeIntervalSinceReferenceDate
                    self.attachAXObserverIfNeeded(pid: pid, windowElement: sendableWin?.element)
                    let geomChanged = prev == nil
                        || prev?.sidebarOpen != layout.sidebarOpen
                        || abs((prev?.sidebarWidth ?? 0) - layout.sidebarWidth) > 0.5
                        || prev?.title != layout.title
                    if geomChanged || forceRescan {
                        self.syncWithGemini(forceSidebarRescan: forceRescan, skipRemoteLayoutTrigger: true)
                    }
                }
            }
        }
    }

    private func triggerRemoteLayoutFetchIfNeeded(pid: pid_t, isFrontmost: Bool, now: TimeInterval) {
        guard pid > 0, remoteLayoutTask == nil else { return }
        let minInterval = max(0.065, adaptivePoll.remoteLayoutInterval(at: now, isFrontmost: isFrontmost))
        guard Date().timeIntervalSince(lastRemoteLayoutFetchAt) >= minInterval || cachedRemoteLayoutPID != pid else {
            return
        }
        lastRemoteLayoutFetchAt = Date()
        let api = viewModel.api
        remoteLayoutTask = Task { @MainActor [weak self] in
            defer { self?.remoteLayoutTask = nil }
            do {
                let resp = try await api.fetchGeminiLayout(pid: pid)
                guard !Task.isCancelled, let self else { return }
                if let layout = resp.toSidebarLayout() {
                    let prev = self.cachedRemoteLayout
                    let changed = prev == nil
                        || self.cachedRemoteLayoutPID != pid
                        || prev?.sidebarOpen != layout.sidebarOpen
                        || abs((prev?.sidebarWidth ?? 0) - layout.sidebarWidth) > 0.5
                        || prev?.activeConvId != layout.activeConvId
                        || prev?.title != layout.title
                    self.cachedRemoteLayout = layout
                    self.cachedRemoteLayoutPID = pid
                    self.cachedRemoteLayoutAt = Date()
                    if changed {
                        self.syncWithGemini(forceSidebarRescan: false, skipRemoteLayoutTrigger: true)
                    }
                } else if resp.trusted && !resp.ok {
                    if self.cachedRemoteLayout != nil {
                        self.cachedRemoteLayout = nil
                        self.syncWithGemini(forceSidebarRescan: false, skipRemoteLayoutTrigger: true)
                    }
                } else if self.cachedRemoteLayoutPID == pid && Date().timeIntervalSince(self.cachedRemoteLayoutAt) > 3.0 {
                    self.cachedRemoteLayout = nil
                }
            } catch is CancellationError {
                return
            } catch {
                if let self, Date().timeIntervalSince(self.cachedRemoteLayoutAt) > 3.0 {
                    self.cachedRemoteLayout = nil
                }
            }
        }
    }

    private func evaluateDebouncedSidebarOpen(rawOpen: Bool, now: TimeInterval) -> Bool {
        if rawOpen {
            lastConfirmedSidebarOpen = true
            sidebarCloseConfirmCount = 0
            sidebarCloseFirstSeenAt = 0
            return true
        }
        if !lastConfirmedSidebarOpen {
            return false
        }
        if sidebarCloseConfirmCount == 0 {
            sidebarCloseConfirmCount = 1
            sidebarCloseFirstSeenAt = now
            return true
        }
        sidebarCloseConfirmCount += 1
        if sidebarCloseConfirmCount >= 2 && (now - sidebarCloseFirstSeenAt) >= 0.12 {
            lastConfirmedSidebarOpen = false
            return false
        }
        return true
    }

    private func syncWithGemini(
        forceSidebarRescan: Bool,
        activatedApp: NSRunningApplication? = nil,
        skipRemoteLayoutTrigger: Bool = false
    ) {
        let now = Date().timeIntervalSinceReferenceDate
        let trusted = resolveAXTrusted(now: now, force: forceSidebarRescan)
        if trusted != viewModel.axTrusted {
            viewModel.axTrusted = trusted
            refreshMenuStatusLabels()
        }

        guard !userManuallyHidden else {
            updateGlobalHotKeysRegistration(shouldRegister: false)
            hidePanelImmediately()
            schedulePoll(interval: 1.0)
            return
        }

        guard let geminiApp = AXHelper.findRunningGeminiApp(), !geminiApp.isHidden else {
            updateGlobalHotKeysRegistration(shouldRegister: false)
            remoteLayoutTask?.cancel()
            remoteLayoutTask = nil
            cachedRemoteLayout = nil
            cachedRemoteLayoutPID = 0
            cachedLocalAXLayout = nil
            cachedLocalAXWindowElement = nil
            trackedCGWindowID = nil
            detachAXObserver()
            hidePanelImmediately()
            schedulePoll(interval: 1.0)
            return
        }

        let pid = geminiApp.processIdentifier
        let effectiveFrontApp = activatedApp ?? NSWorkspace.shared.frontmostApplication
        let isGeminiFront: Bool
        if let front = effectiveFrontApp {
            isGeminiFront = (front.bundleIdentifier?.lowercased() == OverlayConstants.geminiBundleIDLower)
        } else {
            isGeminiFront = geminiApp.isActive
        }
        let isSelfFront = (effectiveFrontApp?.processIdentifier == ProcessInfo.processInfo.processIdentifier)
        let isPanelTemporarilyKey = panel.isKeyWindow || (isSelfFront && !isShowingOpenPanel)

        // Register ⌘K and ⌥⌘P ONLY when Gemini or our sidebar is frontmost (zero shortcut pollution in other apps!)
        updateGlobalHotKeysRegistration(shouldRegister: (isGeminiFront || isPanelTemporarilyKey) && !isShowingOpenPanel)

        let activeLayout: GeminiSidebarLayout?
        let localWindowEl: AXUIElement?
        if trusted {
            if !skipRemoteLayoutTrigger {
                triggerLocalAXFetchIfNeeded(pid: pid, isFrontmost: isGeminiFront || isPanelTemporarilyKey, now: now, forceRescan: forceSidebarRescan)
            }
            if cachedLocalAXLayoutPID == pid, (now - cachedLocalAXLayoutAt) <= 5.0 {
                activeLayout = cachedLocalAXLayout
                localWindowEl = cachedLocalAXWindowElement
            } else {
                activeLayout = nil
                localWindowEl = nil
            }
        } else {
            detachAXObserver()
            cachedLocalAXLayout = nil
            cachedLocalAXWindowElement = nil
            cachedLocalAXLayoutPID = 0
            localWindowEl = nil
            if !skipRemoteLayoutTrigger {
                triggerRemoteLayoutFetchIfNeeded(pid: pid, isFrontmost: isGeminiFront || isPanelTemporarilyKey, now: now)
            }
            if cachedRemoteLayoutPID == pid,
               let remote = cachedRemoteLayout,
               Date().timeIntervalSince(cachedRemoteLayoutAt) <= 3.0 {
                activeLayout = remote
            } else {
                activeLayout = nil
            }
        }

        let cgSnap = AXHelper.mainVisibleCGWindow(
            for: pid,
            preferredWindowID: trackedCGWindowID,
            preferredRect: activeLayout?.windowRect
        )
        if let cid = cgSnap?.cgWindowID {
            trackedCGWindowID = cid
        } else {
            trackedCGWindowID = nil
        }

        let geminiMinimized = activeLayout?.minimized ?? false
        let rawSidebarOpen = activeLayout?.sidebarOpen ?? true
        let nativeSidebarOpen = activeLayout != nil ? evaluateDebouncedSidebarOpen(rawOpen: rawSidebarOpen, now: now) : true
        let contentTopOffset = activeLayout?.contentTopOffset

        // Authoritative live onscreen window rect (60Hz pure CGWindow zero-IPC!)
        let winRect = cgSnap?.axRect ?? activeLayout?.windowRect

        // Eliminate rubber-band width jitter: align asynchronous `splitterX` by the same-frame relative offset!
        var alignedSplitterX: CGFloat? = nil
        var nativeSidebarWidth: CGFloat? = nil
        if let layout = activeLayout, nativeSidebarOpen {
            if layout.sidebarWidth > OverlayConstants.sidebarMinNativeWidth {
                nativeSidebarWidth = layout.sidebarWidth
            }
            if layout.splitterX > 0 && layout.windowRect.width > 0, let liveRect = winRect {
                let sameFrameRelW = layout.splitterX - layout.windowRect.minX
                if sameFrameRelW > OverlayConstants.sidebarMinNativeWidth {
                    alignedSplitterX = liveRect.minX + sameFrameRelW
                    if nativeSidebarWidth == nil {
                        nativeSidebarWidth = sameFrameRelW
                    }
                }
            }
        }

        if let rect = winRect {
            let liveWidthForPersist = resolveEffectiveNativeSidebarWidth(
                windowMinX: rect.minX,
                windowWidth: rect.width,
                splitterX: alignedSplitterX,
                nativeSidebarWidth: nativeSidebarWidth,
                persistedSidebarWidth: nil,
                defaultWidth: 0
            )
            if liveWidthForPersist > OverlayConstants.sidebarMinNativeWidth {
                schedulePersistSidebarWidth(liveWidthForPersist)
            }
        }

        adaptivePoll.observe(
            now: now,
            winRect: winRect,
            sidebarWidth: nativeSidebarWidth,
            mouseAXPoint: currentMouseAXPoint(),
            splitterX: alignedSplitterX
        )

        let isFS = activeLayout?.isFullScreen ?? false
        if viewModel.isFullScreen != isFS {
            viewModel.isFullScreen = isFS
        }

        let presentation = resolvePanelPresentation(
            userManuallyHidden: userManuallyHidden,
            hasValidWindowRect: winRect != nil,
            geminiCGWindowID: cgSnap?.cgWindowID,
            isGeminiFront: isGeminiFront,
            isPanelTemporarilyKey: isPanelTemporarilyKey,
            nativeSidebarOpen: nativeSidebarOpen,
            geminiMinimized: geminiMinimized,
            isShowingOpenPanel: isShowingOpenPanel
        )

        let nextInterval = adaptivePoll.pollInterval(
            at: now,
            presentation: presentation,
            isGeminiFront: isGeminiFront || isPanelTemporarilyKey,
            geminiMinimized: geminiMinimized
        )
        schedulePoll(interval: nextInterval)

        if presentation != .hidden, let rect = winRect {
            lastGeminiWindowRect = rect
            lastContentTopOffset = contentTopOffset
            lastSplitterX = alignedSplitterX
            lastNativeSidebarWidth = nativeSidebarWidth
            lastGeminiCGWindowID = cgSnap?.cgWindowID

            let wantShadow = !viewModel.isSidebarVisible
            if panel.hasShadow != wantShadow {
                panel.hasShadow = wantShadow
            }
            repositionPanel(
                using: rect,
                contentTopOffset: contentTopOffset,
                splitterX: alignedSplitterX,
                nativeSidebarWidth: nativeSidebarWidth
            )
        }

        switch presentation {
        case .floating:
            let wasFloating = (panel.level == .floating && panel.isVisible)
            if panel.level != .floating {
                panel.level = .floating
            }
            if !wasFloating || lastPresentationMode != .floating {
                panel.orderFrontRegardless()
            }
            lastPresentationMode = .floating
            lastOrderedAboveWindowID = nil
        case .dockedNormalAbove(let winID):
            if panel.isKeyWindow && !isShowingOpenPanel {
                viewModel.finishActiveRenameIfNeeded()
                panel.resignKey()
            }
            if panel.level != .normal {
                panel.level = .normal
            }
            if !panel.isVisible || lastPresentationMode != presentation || lastOrderedAboveWindowID != winID {
                panel.order(.above, relativeTo: Int(winID))
                lastOrderedAboveWindowID = winID
            }
            lastPresentationMode = presentation
        case .hidden:
            hidePanelImmediately()
        }

        // Freeze conversation title tracking while gemini-auto-allow is briefly fast-switching background chats!
        if !isAutoAllowSwitchingActive(now: now) {
            if let layout = activeLayout {
                viewModel.updateRemoteLayoutIdentity(
                    rawTitle: layout.activeChatTitle ?? layout.title,
                    activeConvId: layout.activeConvId
                )
                if let winEl = localWindowEl {
                    updateConversationTracking(
                        windowElement: winEl,
                        windowKey: String(cgSnap?.cgWindowID ?? 0),
                        rawTitle: layout.title,
                        forceRescan: forceSidebarRescan
                    )
                }
            }
        }

        if presentation != .hidden {
            viewModel.refreshIfStale()
        }
    }

    private func repositionPanelIfPossible() {
        guard let rect = lastGeminiWindowRect else { return }
        repositionPanel(
            using: rect,
            contentTopOffset: lastContentTopOffset,
            splitterX: lastSplitterX,
            nativeSidebarWidth: lastNativeSidebarWidth
        )
    }

    private func repositionPanel(
        using geminiAXRect: CGRect,
        contentTopOffset: CGFloat?,
        splitterX: CGFloat?,
        nativeSidebarWidth: CGFloat?
    ) {
        let primaryHeight = primaryCGScreenHeight()
        let appKitWinRect = axRectToAppKit(axRect: geminiAXRect, primaryScreenHeight: primaryHeight)
        let winCenter = CGPoint(x: appKitWinRect.midX, y: appKitWinRect.midY)
        let fallbackScreen = NSScreen.screens.first(where: { $0.frame.origin == .zero }) ?? NSScreen.main ?? NSScreen.screens.first
        guard let targetScreen = NSScreen.screens.first(where: { $0.frame.contains(winCenter) })
            ?? NSScreen.screens.first(where: { $0.frame.intersects(appKitWinRect) })
            ?? fallbackScreen else {
            return
        }

        let layout = computeDockedPanelFrame(
            geminiWindowAXRect: geminiAXRect,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: viewModel.isSidebarVisible,
            contentTopOffset: contentTopOffset,
            splitterX: splitterX,
            nativeSidebarWidth: nativeSidebarWidth,
            persistedSidebarWidth: persistedNativeSidebarWidth,
            targetScreenFrameAppKitRect: targetScreen.frame
        )

        if viewModel.isSidebarVisible && abs(viewModel.currentSidebarWidth - layout.frame.width) >= 1.0 {
            viewModel.currentSidebarWidth = layout.frame.width
        }

        let cur = panel.frame
        let target = layout.frame
        let delta = abs(cur.origin.x - target.origin.x)
            + abs(cur.origin.y - target.origin.y)
            + abs(cur.size.width - target.size.width)
            + abs(cur.size.height - target.size.height)
        if delta >= 0.5 {
            panel.setFrame(target, display: true, animate: false)
        }
    }

    private func trimCachesIfNeeded() {
        let now = Date()
        if titleToConvIdCache.count > OverlayConstants.maxCacheEntries {
            titleToConvIdCache = titleToConvIdCache.filter { now.timeIntervalSince($0.value.cachedAt) < 15.0 }
            if titleToConvIdCache.count > OverlayConstants.maxCacheEntries {
                let sortedKeys = titleToConvIdCache.sorted { $0.value.cachedAt < $1.value.cachedAt }.map(\.key)
                for k in sortedKeys.prefix(sortedKeys.count / 2) {
                    titleToConvIdCache.removeValue(forKey: k)
                }
            }
        }
        if lastSidebarMissScanAt.count > OverlayConstants.maxCacheEntries {
            let sortedKeys = lastSidebarMissScanAt.sorted { $0.value < $1.value }.map(\.key)
            for k in sortedKeys.prefix(sortedKeys.count / 2) {
                lastSidebarMissScanAt.removeValue(forKey: k)
            }
        }
    }

    private func updateConversationTracking(
        windowElement: AXUIElement,
        windowKey: String,
        rawTitle: String,
        forceRescan: Bool
    ) {
        let titleChanged = (rawTitle != lastWindowTitle)
        if titleChanged {
            lastWindowTitle = rawTitle
        }

        if isNewChatWindowTitle(rawTitle) {
            viewModel.updateConversation(
                ConversationIdentity(
                    convId: OverlayConstants.pendingNewChatConvId,
                    label: "新对话",
                    isNewChat: true,
                    isGlobalFallback: false
                )
            )
            return
        }

        let chatTitle = extractWindowConversationTitle(rawTitle)
        let cacheKey = "\(windowKey)::\(chatTitle)"
        let now = Date()
        if !forceRescan,
           let cached = titleToConvIdCache[cacheKey],
           now.timeIntervalSince(cached.cachedAt) < 15.0,
           !cached.convId.isEmpty {
            viewModel.updateConversation(
                ConversationIdentity(
                    convId: cached.convId,
                    label: chatTitle,
                    isNewChat: false,
                    isGlobalFallback: false
                )
            )
            return
        }

        let lastMiss = lastSidebarMissScanAt[cacheKey] ?? .distantPast
        let shouldScan = forceRescan || titleChanged || now.timeIntervalSince(lastMiss) >= 3.0
        guard shouldScan, !sidebarScanInFlight else { return }

        sidebarScanInFlight = true
        let capturedRawTitle = rawTitle
        let capturedChatTitle = chatTitle
        let capturedKey = cacheKey
        let sendableWindow = SendableAXElement(element: windowElement)

        sidebarQueue.async { [weak self] in
            let items = AXHelper.scanSidebarConversations(in: sendableWindow.element)
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.sidebarScanInFlight = false
                if !items.isEmpty {
                    self.viewModel.syncCatalogFromAX(items)
                }

                // Prefer unique AXSelected item if valid, otherwise disambiguated title match
                let selectedItems = items.filter { $0.isSelected && $0.convId.hasPrefix("c_") }
                let matchedId: String?
                if selectedItems.count == 1 {
                    let selClean = normalizeConversationLabel(
                        extractCleanSidebarTitle(title: selectedItems[0].title, description: selectedItems[0].description)
                    )
                    let targetNorm = normalizeConversationLabel(capturedChatTitle)
                    if selClean.isEmpty || targetNorm.isEmpty || selClean == targetNorm
                        || selClean.hasPrefix(targetNorm) || targetNorm.hasPrefix(selClean) {
                        matchedId = selectedItems[0].convId
                    } else {
                        matchedId = matchConversationId(chatTitle: capturedChatTitle, sidebarItems: items)
                    }
                } else {
                    matchedId = matchConversationId(chatTitle: capturedChatTitle, sidebarItems: items)
                }

                self.trimCachesIfNeeded()
                let matchedIdentity: ConversationIdentity
                if let cid = matchedId, !cid.isEmpty {
                    // Only cache when title is unambiguous among scanned items
                    let normTarget = normalizeConversationLabel(capturedChatTitle)
                    let duplicateCount = items.filter {
                        normalizeConversationLabel(extractCleanSidebarTitle(title: $0.title, description: $0.description)) == normTarget
                    }.count
                    if duplicateCount <= 1 {
                        self.titleToConvIdCache[capturedKey] = CachedConvEntry(convId: cid, cachedAt: Date())
                    }
                    self.lastSidebarMissScanAt.removeValue(forKey: capturedKey)
                    matchedIdentity = ConversationIdentity(
                        convId: cid,
                        label: capturedChatTitle,
                        isNewChat: false,
                        isGlobalFallback: false
                    )
                } else {
                    self.lastSidebarMissScanAt[capturedKey] = Date()
                    matchedIdentity = ConversationIdentity(
                        convId: "",
                        label: capturedChatTitle.isEmpty ? "Gemini" : capturedChatTitle,
                        isNewChat: false,
                        isGlobalFallback: true
                    )
                }
                if self.lastWindowTitle == capturedRawTitle {
                    self.viewModel.updateConversation(matchedIdentity)
                }
            }
        }
    }

    private func presentDirectoryPicker() {
        guard !isShowingOpenPanel else { return }
        isShowingOpenPanel = true
        // Drop panel level immediately so it NEVER floats over other apps while NSOpenPanel is open.
        if panel.level != .normal {
            panel.level = .normal
        }
        if panel.isKeyWindow {
            panel.resignKey()
        }

        let geminiApp = AXHelper.findRunningGeminiApp()

        let openPanel = NSOpenPanel()
        openPanel.title = "选择要关联的项目目录"
        openPanel.message = "关联后将自动加入左侧项目工作区"
        openPanel.prompt = "关联目录"
        openPanel.canChooseFiles = false
        openPanel.canChooseDirectories = true
        openPanel.allowsMultipleSelection = false
        openPanel.canCreateDirectories = true
        let projectsDir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Projects")
        if FileManager.default.fileExists(atPath: projectsDir.path) {
            openPanel.directoryURL = projectsDir
        }

        NSApp.activate(ignoringOtherApps: true)
        openPanel.level = .modalPanel
        openPanel.begin { [weak self] response in
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.isShowingOpenPanel = false
                if response == .OK, let url = openPanel.url {
                    self.viewModel.linkDirectory(url.path)
                }
                geminiApp?.activate()
                self.syncWithGemini(forceSidebarRescan: false)
            }
        }
    }
}

// MARK: - Offscreen Visual Preview Renderer (`--render-preview <output_dir>`)

@MainActor
enum OffscreenPreviewRenderer {
    static func makeSampleViewModel() -> OverlayViewModel {
        let now = Date().timeIntervalSince1970
        let vm = OverlayViewModel(loadPersistedState: false)
        vm.isPreviewRenderMode = true
        vm.isGatewayOnline = true
        vm.currentSidebarWidth = 308
        vm.isFullScreen = false

        let proj1Chats: [ChatItem] = [
            ChatItem(
                convId: "c_2448ace356db7b77",
                projectSlug: "fast-host-mcp",
                title: "重构 GeminiProjectBar v2 侧边栏与几何对齐",
                titleSource: "catalog",
                isAgentChat: true,
                isBusy: false,
                isActive: true,
                updatedEpoch: now - 180
            ),
            ChatItem(
                convId: "c_a79ed78f1baeac9d",
                projectSlug: "fast-host-mcp",
                title: "排查 gRPC Bridge 并发流状态同步",
                titleSource: "catalog",
                isAgentChat: true,
                isBusy: true,
                isActive: false,
                updatedEpoch: now - 25
            ),
            ChatItem(
                convId: "c_f39111107d8d4b58",
                projectSlug: "fast-host-mcp",
                title: "优化 SQLite 单连接快照与缓存性能",
                titleSource: "catalog",
                isAgentChat: false,
                isBusy: false,
                isActive: false,
                updatedEpoch: now - 3900
            )
        ]

        let proj2Chats: [ChatItem] = [
            ChatItem(
                convId: "c_0387a32fc1b568b1",
                projectSlug: "antigravity-sdk",
                title: "设计插件工具链流式协议规范",
                titleSource: "catalog",
                isAgentChat: true,
                isBusy: true,
                isActive: false,
                updatedEpoch: now - 40
            ),
            ChatItem(
                convId: "c_d7226c42ddec807a",
                projectSlug: "antigravity-sdk",
                title: "修复 Swift 6 并发隔离编译警告",
                titleSource: "catalog",
                isAgentChat: false,
                isBusy: false,
                isActive: false,
                updatedEpoch: now - 18000
            )
        ]

        let proj3Chats: [ChatItem] = [
            ChatItem(convId: "c_3333aaaa1111bbbb", projectSlug: "codex-desktop", title: "多项目侧边栏交互状态机", isAgentChat: true, updatedEpoch: now - 86400),
            ChatItem(convId: "c_4444bbbb2222cccc", projectSlug: "codex-desktop", title: "自适应窗口跟踪轮询策略", isAgentChat: false, updatedEpoch: now - 172800),
            ChatItem(convId: "c_5555cccc3333dddd", projectSlug: "codex-desktop", title: "快捷键响应链与焦点管理", isAgentChat: false, updatedEpoch: now - 259200)
        ]

        let proj4Chats: [ChatItem] = [
            ChatItem(convId: "c_6666dddd4444eeee", projectSlug: "rust-kv-engine", title: "LSM Compaction 内存峰值分析", isAgentChat: true, updatedEpoch: now - 345600)
        ]

        let inboxChats: [ChatItem] = [
            ChatItem(
                convId: "c_7777eeee5555ffff",
                projectSlug: "",
                title: "调研 macOS 26 窗口圆角与材质规范",
                titleSource: "catalog",
                isAgentChat: false,
                isBusy: false,
                isActive: false,
                updatedEpoch: now - 2520
            ),
            ChatItem(
                convId: "c_8888ffff66660000",
                projectSlug: "",
                title: "比较 SQLite WAL 模式并发读吞吐",
                titleSource: "catalog",
                isAgentChat: true,
                isBusy: false,
                isActive: false,
                updatedEpoch: now - 90000
            )
        ]

        let proj1Todos: [TodoItem] = [
            TodoItem(id: "1", status: "in_progress", title: "验证 Light / Dark 双主题渲染与边距对齐"),
            TodoItem(id: "2", status: "pending", title: "回归测试 AXSplitter 拖拽跟手性")
        ]

        let projects: [ProjectItem] = [
            ProjectItem(
                slug: "fast-host-mcp",
                displayName: "fast-host-mcp",
                rootPath: "/Users/demo/Projects/fast-host-mcp",
                stack: "python+swift",
                gitBranch: "main",
                gitDirtyCount: 2,
                pinned: true,
                archived: false,
                active: true,
                openTodos: 2,
                lastUsedEpoch: now - 20,
                exists: true,
                chatCount: proj1Chats.count,
                busyCount: 1,
                chats: proj1Chats,
                todos: proj1Todos
            ),
            ProjectItem(
                slug: "antigravity-sdk",
                displayName: "antigravity-sdk",
                rootPath: "/Users/demo/Projects/antigravity-sdk",
                stack: "swift",
                gitBranch: "feat/v2",
                gitDirtyCount: 0,
                pinned: false,
                archived: false,
                active: false,
                openTodos: 0,
                lastUsedEpoch: now - 40,
                exists: true,
                chatCount: proj2Chats.count,
                busyCount: 1,
                chats: proj2Chats,
                todos: []
            ),
            ProjectItem(
                slug: "codex-desktop",
                displayName: "codex-desktop",
                rootPath: "/Users/demo/Projects/codex-desktop",
                stack: "typescript",
                gitBranch: "release/0.9",
                gitDirtyCount: 1,
                pinned: false,
                archived: false,
                active: false,
                openTodos: 1,
                lastUsedEpoch: now - 86400,
                exists: true,
                chatCount: proj3Chats.count,
                busyCount: 0,
                chats: proj3Chats,
                todos: [TodoItem(id: "9", status: "pending", title: "发布说明整理")]
            ),
            ProjectItem(
                slug: "rust-kv-engine",
                displayName: "rust-kv-engine",
                rootPath: "/Users/demo/Projects/rust-kv-engine",
                stack: "rust",
                gitBranch: "main",
                gitDirtyCount: 0,
                pinned: false,
                archived: false,
                active: false,
                openTodos: 0,
                lastUsedEpoch: now - 345600,
                exists: true,
                chatCount: proj4Chats.count,
                busyCount: 0,
                chats: proj4Chats,
                todos: []
            )
        ]

        vm.state = OverlayStateResponse(
            ok: true,
            convId: "c_2448ace356db7b77",
            activeConvId: "c_2448ace356db7b77",
            busyConvIds: ["c_a79ed78f1baeac9d", "c_0387a32fc1b568b1"],
            bridgeOnline: true,
            boundProject: projects[0].toBrief(),
            activeProject: projects[0].toBrief(),
            selectedProject: projects[0].toBrief(),
            projects: projects,
            unassignedChats: inboxChats,
            todos: proj1Todos,
            convBindings: [
                "c_2448ace356db7b77": "fast-host-mcp",
                "c_a79ed78f1baeac9d": "fast-host-mcp",
                "c_f39111107d8d4b58": "fast-host-mcp"
            ]
        )
        vm.expandedProjectSlugs = ["fast-host-mcp", "antigravity-sdk"]
        vm.isInboxExpanded = true
        vm.todoTargetSlug = "fast-host-mcp"
        return vm
    }

    static func render(to outputDirPath: String) -> Int32 {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)

        let dirURL = URL(fileURLWithPath: outputDirPath, isDirectory: true)
        do {
            try FileManager.default.createDirectory(at: dirURL, withIntermediateDirectories: true)
        } catch {
            fputs("Failed to create preview output directory \(outputDirPath): \(error)\n", stderr)
            return 1
        }

        let vm = makeSampleViewModel()
        let variants: [(name: String, appearanceName: NSAppearance.Name, scheme: ColorScheme)] = [
            ("preview_light.png", .aqua, .light),
            ("preview_dark.png", .darkAqua, .dark)
        ]

        let width: CGFloat = 308
        let height: CGFloat = 836
        let scale: Int = 2

        let previousAppAppearance = NSApplication.shared.appearance
        defer { NSApplication.shared.appearance = previousAppAppearance }

        for variant in variants {
            guard let appearance = NSAppearance(named: variant.appearanceName) else {
                fputs("Failed to construct NSAppearance \(variant.appearanceName.rawValue)\n", stderr)
                return 1
            }
            NSApplication.shared.appearance = appearance

            let rootView = SidebarRootView(vm: vm)
                .environment(\.colorScheme, variant.scheme)
                .frame(width: width, height: height)

            let hosting = NSHostingView(rootView: rootView)
            hosting.frame = NSRect(x: 0, y: 0, width: width, height: height)
            hosting.appearance = appearance

            let offscreenWindow = NSWindow(
                contentRect: NSRect(x: -10000, y: -10000, width: width, height: height),
                styleMask: [.borderless],
                backing: .buffered,
                defer: false
            )
            offscreenWindow.isOpaque = false
            offscreenWindow.backgroundColor = .clear
            offscreenWindow.hasShadow = false
            offscreenWindow.appearance = appearance
            offscreenWindow.contentView = hosting

            // Force SwiftUI layout & hosting hierarchy resolution cleanly offscreen
            appearance.performAsCurrentDrawingAppearance {
                hosting.layoutSubtreeIfNeeded()
            }
            RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.08))
            appearance.performAsCurrentDrawingAppearance {
                hosting.layoutSubtreeIfNeeded()
            }

            guard let rep = NSBitmapImageRep(
                bitmapDataPlanes: nil,
                pixelsWide: Int(width) * scale,
                pixelsHigh: Int(height) * scale,
                bitsPerSample: 8,
                samplesPerPixel: 4,
                hasAlpha: true,
                isPlanar: false,
                colorSpaceName: .deviceRGB,
                bytesPerRow: 0,
                bitsPerPixel: 0
            ) else {
                fputs("Failed to allocate NSBitmapImageRep for \(variant.name)\n", stderr)
                return 1
            }
            rep.size = NSSize(width: width, height: height)

            appearance.performAsCurrentDrawingAppearance {
                hosting.cacheDisplay(in: hosting.bounds, to: rep)
            }

            guard let pngData = rep.representation(using: .png, properties: [:]) else {
                fputs("Failed to encode PNG for \(variant.name)\n", stderr)
                return 1
            }

            let fileURL = dirURL.appendingPathComponent(variant.name)
            do {
                try pngData.write(to: fileURL, options: .atomic)
                print("Rendered \(fileURL.path) (\(Int(width) * scale)x\(Int(height) * scale))")
            } catch {
                fputs("Failed to write \(fileURL.path): \(error)\n", stderr)
                return 1
            }
        }

        return 0
    }
}

// MARK: - LaunchAgent Installer Helper

enum LaunchAgentInstaller {
    static var plistDestination: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(OverlayConstants.launchAgentLabel).plist")
    }

    static func install(binaryPath: String) -> Int32 {
        let resolvedBinary = URL(fileURLWithPath: binaryPath).resolvingSymlinksInPath().path
        let plistContent = """
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <plist version="1.0">
        <dict>
          <key>Label</key>
          <string>\(OverlayConstants.launchAgentLabel)</string>
          <key>ProgramArguments</key>
          <array>
            <string>\(resolvedBinary)</string>
          </array>
          <key>RunAtLoad</key>
          <true/>
          <key>KeepAlive</key>
          <true/>
          <key>ThrottleInterval</key>
          <integer>10</integer>
          <key>ProcessType</key>
          <string>Interactive</string>
          <key>LimitLoadToSessionType</key>
          <string>Aqua</string>
          <key>StandardOutPath</key>
          <string>/tmp/gemini-project-bar.log</string>
          <key>StandardErrorPath</key>
          <string>/tmp/gemini-project-bar.log</string>
        </dict>
        </plist>
        """
        do {
            try FileManager.default.createDirectory(
                at: plistDestination.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            try plistContent.write(to: plistDestination, atomically: true, encoding: .utf8)
        } catch {
            fputs("Failed to write LaunchAgent plist: \(error)\n", stderr)
            return 1
        }

        let uid = getuid()
        _ = runLaunchctl(["bootout", "gui/\(uid)/\(OverlayConstants.launchAgentLabel)"])
        let rc = runLaunchctl(["bootstrap", "gui/\(uid)", plistDestination.path])
        if rc == 0 {
            print("Installed and started LaunchAgent: \(plistDestination.path)")
        } else {
            fputs("Wrote plist to \(plistDestination.path), launchctl bootstrap exited \(rc)\n", stderr)
        }
        return rc
    }

    static func uninstall() -> Int32 {
        let uid = getuid()
        _ = runLaunchctl(["bootout", "gui/\(uid)/\(OverlayConstants.launchAgentLabel)"])
        try? FileManager.default.removeItem(at: plistDestination)
        print("Uninstalled LaunchAgent: \(plistDestination.path)")
        return 0
    }

    private static func runLaunchctl(_ args: [String]) -> Int32 {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        proc.arguments = args
        try? proc.run()
        proc.waitUntilExit()
        return proc.terminationStatus
    }
}

// MARK: - Self-Test Suite (Always Active Under -O)

enum SelfTestRunner {
    private struct Counter {
        var passed = 0
        var failed = 0

        mutating func check(_ condition: @autoclosure () -> Bool, _ message: String) {
            if condition() {
                passed += 1
            } else {
                failed += 1
                fputs("FAIL: \(message)\n", stderr)
            }
        }
    }

    private static func approxEqual(_ a: CGFloat, _ b: CGFloat, tol: CGFloat = 0.5) -> Bool {
        abs(a - b) <= tol
    }

    static func runAll() -> Int32 {
        var counter = Counter()
        func check(_ condition: @autoclosure () -> Bool, _ message: String) {
            counter.check(condition(), message)
        }

        // 1. Pixel-Exact Flush Docked Geometry matching live Gemini.app measurements (40, 35, 1441, 888; splitter_x=350.5)
        let primaryHeight: CGFloat = 982
        let liveWin = CGRect(x: 40, y: 35, width: 1441, height: 888)
        let screenFrame = CGRect(x: 0, y: 0, width: 1512, height: 982)
        let flushLive = computeDockedPanelFrame(
            geminiWindowAXRect: liveWin,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            contentTopOffset: 52.0,
            splitterX: 350.5,
            nativeSidebarWidth: 311.0,
            persistedSidebarWidth: 260.0,
            targetScreenFrameAppKitRect: screenFrame
        )
        // axX = 40 (0pt left gap), axY = 35 + 52 = 87, effectiveNativeW = 350.5 - 40 = 310.5 -> width = floor(308.5) = 308
        // axHeight = 888 - 52 = 836 -> AppKit maxY = 982 - 87 = 895, minY = 895 - 836 = 59 (ZERO bottom clip!)
        check(approxEqual(flushLive.frame.minX, 40), "Flush minX must be 40 (0pt gap), got \(flushLive.frame.minX)")
        check(approxEqual(flushLive.axTop, 87), "Flush axTop must be 87 (winY+52), got \(flushLive.axTop)")
        check(approxEqual(flushLive.frame.width, 308), "Flush width must be floor(310.5 - 2) = 308, got \(flushLive.frame.width)")
        check(approxEqual(flushLive.frame.height, 836), "Flush height must be 836 (0pt bottom gap), got \(flushLive.frame.height)")
        check(approxEqual(flushLive.frame.maxY, 895), "Flush AppKit maxY must be 895, got \(flushLive.frame.maxY)")
        check(approxEqual(flushLive.frame.minY, 59), "Flush AppKit minY must be 59 (not clipped to visibleFrame+6!), got \(flushLive.frame.minY)")
        check(approxEqual(350.5 - flushLive.frame.maxX, 2.5), "Flush right edge must leave 2.5pt invisible strip before 350.5 splitter")

        // 2. Top-inset floor >= 52 & larger custom contentTopOffset
        let customTop = computeDockedPanelFrame(
            geminiWindowAXRect: liveWin,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            contentTopOffset: 44.0,
            splitterX: 350.5
        )
        check(approxEqual(customTop.axTop, 87), "contentTopOffset < 52 must floor to 52 -> axTop 87, got \(customTop.axTop)")

        let tallerToolbar = computeDockedPanelFrame(
            geminiWindowAXRect: liveWin,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            contentTopOffset: 60.0,
            splitterX: 350.5
        )
        check(approxEqual(tallerToolbar.axTop, 95), "contentTopOffset=60 must yield axTop 95, got \(tallerToolbar.axTop)")
        check(approxEqual(tallerToolbar.frame.height, 828), "contentTopOffset=60 must yield height 828, got \(tallerToolbar.frame.height)")

        // 3. Narrow-width non-overflow & 65% cap & fallback widths
        let narrowWin = CGRect(x: 20, y: 40, width: 520, height: 600)
        let narrowDocked = computeDockedPanelFrame(
            geminiWindowAXRect: narrowWin,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            splitterX: 170.0 // nativeW = 150 -> floor(148) = 148, never overflows splitter!
        )
        check(approxEqual(narrowDocked.frame.width, 148), "Narrow sidebar must be 148 (never overflow 150 splitter), got \(narrowDocked.frame.width)")
        check(narrowDocked.frame.maxX < 170.0, "Narrow sidebar must stay strictly left of splitterX")

        let clampedMin = computeDockedPanelFrame(
            geminiWindowAXRect: narrowWin,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            nativeSidebarWidth: 110.0 // floor(108) -> clamped to min 120
        )
        check(approxEqual(clampedMin.frame.width, 120), "Minimum sidebar width must clamp to 120, got \(clampedMin.frame.width)")

        let cappedMax = computeDockedPanelFrame(
            geminiWindowAXRect: narrowWin,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            nativeSidebarWidth: 420.0, // > 520*0.65=338 -> fallback/cap <= 338
            persistedSidebarWidth: 380.0
        )
        check(approxEqual(cappedMax.frame.width, 338), "Sidebar width must cap at floor(winW * 0.65) = 338, got \(cappedMax.frame.width)")

        let persistedFallback = computeDockedPanelFrame(
            geminiWindowAXRect: liveWin,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            splitterX: nil,
            nativeSidebarWidth: nil,
            persistedSidebarWidth: 292.0
        )
        check(approxEqual(persistedFallback.frame.width, 290), "Persisted width 292 must yield floor(292-2)=290, got \(persistedFallback.frame.width)")

        let defaultFallback = computeDockedPanelFrame(
            geminiWindowAXRect: liveWin,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            splitterX: nil,
            nativeSidebarWidth: nil,
            persistedSidebarWidth: nil
        )
        check(approxEqual(defaultFallback.frame.width, 258), "Default fallback 260 must yield floor(260-2)=258, got \(defaultFallback.frame.width)")

        // 4. Bottom clamp ONLY against targetScreen.frame.minY when window extends off bottom of screen
        let offscreenBottomWin = CGRect(x: 40, y: 400, width: 1200, height: 700) // bottom AX = 1100 > screen 982
        let clampedBottom = computeDockedPanelFrame(
            geminiWindowAXRect: offscreenBottomWin,
            primaryScreenHeight: 982,
            sidebarVisible: true,
            nativeSidebarWidth: 300,
            targetScreenFrameAppKitRect: screenFrame
        )
        // axY = 452 -> appKitTop = 982 - 452 = 530; raw height = 648; maxHeightBeforeScreenBottom = 530 - 0 = 530 -> minY = 0
        check(approxEqual(clampedBottom.frame.height, 530), "Offscreen-bottom height must clamp to screen.frame.minY (530), got \(clampedBottom.frame.height)")
        check(approxEqual(clampedBottom.frame.minY, 0), "Offscreen-bottom minY must clamp to 0, got \(clampedBottom.frame.minY)")

        // 5. Fullscreen & OS version continuous corner radius
        check(computeSidebarBottomLeadingCornerRadius(isFullScreen: true, osMajorVersion: 27) == 0, "Fullscreen corner radius must be 0")
        check(computeSidebarBottomLeadingCornerRadius(isFullScreen: false, osMajorVersion: 27) == 20, "macOS 27 non-fullscreen corner radius must be 20")
        check(computeSidebarBottomLeadingCornerRadius(isFullScreen: false, osMajorVersion: 26) == 20, "macOS 26 non-fullscreen corner radius must be 20")
        check(computeSidebarBottomLeadingCornerRadius(isFullScreen: false, osMajorVersion: 15) == 10, "macOS 15 non-fullscreen corner radius must be 10")

        // 6. Non-colliding Collapsed "Native Peek" Pill positioning (96x22 at relX = sidebarW - 108, relY = 53)
        let peekPill = computeDockedPanelFrame(
            geminiWindowAXRect: liveWin,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: false,
            contentTopOffset: 52.0,
            splitterX: nil,
            nativeSidebarWidth: 311.0
        )
        // relX = 311 - 108 = 203 -> absX = 40 + 203 = 243, relY = 53 -> absY = 35 + 53 = 88
        // AppKit maxY = 982 - 88 = 894, minY = 894 - 22 = 872
        check(approxEqual(peekPill.frame.minX, 243), "Collapsed peek pill minX must be 243 (40 + 311 - 108), got \(peekPill.frame.minX)")
        check(approxEqual(peekPill.axTop, 88), "Collapsed peek pill axTop must be 88 (35 + 53), got \(peekPill.axTop)")
        check(approxEqual(peekPill.frame.width, 96), "Collapsed peek pill width must be 96, got \(peekPill.frame.width)")
        check(approxEqual(peekPill.frame.height, 22), "Collapsed peek pill height must be 22, got \(peekPill.frame.height)")
        check(approxEqual(peekPill.frame.maxY, 894), "Collapsed peek pill AppKit maxY must be 894, got \(peekPill.frame.maxY)")
        check(approxEqual(peekPill.frame.minY, 872), "Collapsed peek pill AppKit minY must be 872, got \(peekPill.frame.minY)")
        // Verify zero collision with Gemini's wordmark (relX=16..77 -> absX=56..117)
        check(peekPill.frame.minX > (liveWin.minX + 77), "Collapsed peek pill must sit strictly right of Gemini wordmark")

        // 7. Multi-monitor: secondary display ABOVE primary display (negative AX Y)
        let winUpper = CGRect(x: 200, y: -1400, width: 1400, height: 900)
        let upperDocked = computeDockedPanelFrame(
            geminiWindowAXRect: winUpper,
            primaryScreenHeight: 900,
            sidebarVisible: true,
            nativeSidebarWidth: 280
        )
        // axX = 200, axY = -1348, width = 278, height = 848 -> AppKit maxY = 900 - (-1348) = 2248, minY = 1400
        check(approxEqual(upperDocked.frame.minX, 200), "Upper monitor minX must be 200, got \(upperDocked.frame.minX)")
        check(approxEqual(upperDocked.frame.width, 278), "Upper monitor width must be 278, got \(upperDocked.frame.width)")
        check(approxEqual(upperDocked.frame.maxY, 2248), "Upper monitor maxY must be 2248, got \(upperDocked.frame.maxY)")
        check(approxEqual(upperDocked.frame.minY, 1400), "Upper monitor minY must be 1400, got \(upperDocked.frame.minY)")

        // 8. Display-title raw `c_...` sanitization (NEVER render raw IDs!)
        check(isRawConversationIdString("c_00995aa0ca1b2011"), "c_00995aa0ca1b2011 must be detected as raw ID")
        check(isRawConversationIdString("c_ABCDEF12"), "8-hex-char c_ ID must be detected as raw ID")
        check(!isRawConversationIdString("c_project_notes"), "Human title starting with c_ must NOT be treated as raw ID")
        check(!isRawConversationIdString("c_1234"), "Short c_1234 (<8 hex) must NOT match ^c_[0-9a-f]{8,}$")
        let s1 = sanitizeChatDisplayTitle("c_00995aa0ca1b2011")
        check(s1.text == "新对话" && s1.isPlaceholder, "Raw c_ ID must sanitize to placeholder 新对话")
        let s2 = sanitizeChatDisplayTitle("   ")
        check(s2.text == "新对话" && s2.isPlaceholder, "Empty title must sanitize to placeholder 新对话")
        let s3 = sanitizeChatDisplayTitle("优化 SQLite 快照")
        check(s3.text == "优化 SQLite 快照" && !s3.isPlaceholder, "Normal title must remain intact")
        let rawChat = ChatItem(convId: "c_00995aa0ca1b2011", projectSlug: "demo", title: "c_00995aa0ca1b2011")
        check(rawChat.displayTitle == "新对话" && rawChat.isPlaceholderTitle, "ChatItem.displayTitle must never return raw c_... ID")

        // 9. Deep link URL builders (New Chat + Conversation; never persistent Vega thread)
        check(buildGeminiConversationURL(convId: "c_a03fb95244cd4d11")?.absoluteString == "googlegemini://conversation/c_a03fb95244cd4d11", "Conversation deep link mismatch")
        check(buildGeminiConversationURL(convId: "__pending_new_chat__") == nil, "Pending ID must not produce conversation URL")
        check(buildGeminiConversationURL(convId: "c_bad/../../path") == nil, "Invalid chars must be rejected")
        check(buildGeminiNewChatURL().absoluteString == "googlegemini://newchat?ext_src=app_shortcut", "New chat URL mismatch")
        check(!buildGeminiNewChatURL().absoluteString.contains("vega"), "New chat URL must never route to persistent Vega assistant")

        // 10. Adaptive Burst Polling State Machine transitions
        var poll = AdaptivePollState()
        let baseT: TimeInterval = 1000.0
        // Initial observation establishes baseline (no burst)
        let b0 = poll.observe(now: baseT, winRect: liveWin, sidebarWidth: 310.5, mouseAXPoint: CGPoint(x: 600, y: 300), splitterX: 350.5)
        check(!b0, "Initial observation should not trigger burst")
        check(approxEqual(CGFloat(poll.pollInterval(at: baseT, presentation: .floating, isGeminiFront: true, geminiMinimized: false)), 0.15, tol: 0.001), "Idle frontmost poll must be 150ms")
        check(approxEqual(CGFloat(poll.pollInterval(at: baseT, presentation: .dockedNormalAbove(901), isGeminiFront: false, geminiMinimized: false)), 0.50, tol: 0.001), "Idle background poll must be 500ms")

        // Moving window triggers 1.2s burst (16ms CGWindow / 33ms layout)
        let movedWin = CGRect(x: 52, y: 35, width: 1441, height: 888)
        let b1 = poll.observe(now: baseT + 0.1, winRect: movedWin, sidebarWidth: 310.5, mouseAXPoint: CGPoint(x: 600, y: 300), splitterX: 362.5)
        check(b1, "Window move must trigger burst mode")
        check(approxEqual(CGFloat(poll.pollInterval(at: baseT + 0.5, presentation: .floating, isGeminiFront: true, geminiMinimized: false)), 0.016, tol: 0.001), "Burst poll must be 16ms")
        check(approxEqual(CGFloat(poll.remoteLayoutInterval(at: baseT + 0.5, isFrontmost: true)), 0.033, tol: 0.001), "Burst layout interval must be 33ms")

        // Decays cleanly after 1.2s
        check(!poll.isBursting(at: baseT + 1.35), "Burst must decay after 1.2s")
        check(approxEqual(CGFloat(poll.pollInterval(at: baseT + 1.35, presentation: .floating, isGeminiFront: true, geminiMinimized: false)), 0.15, tol: 0.001), "Post-burst idle frontmost must decay to 150ms")

        // Pointer within ±14pt of splitterX triggers burst even without rect change
        let b2 = poll.observe(now: baseT + 2.0, winRect: movedWin, sidebarWidth: 310.5, mouseAXPoint: CGPoint(x: 355.0, y: 400), splitterX: 362.5)
        check(b2, "Mouse within ±14pt of splitterX must trigger burst mode")
        check(approxEqual(CGFloat(poll.remoteLayoutInterval(at: baseT + 2.2, isFrontmost: true)), 0.033, tol: 0.001), "Splitter hover burst layout interval must be 33ms")

        // 11. Z-Order & Cross-Space Ghosting + OpenPanel Trap State Machine
        check(
            resolvePanelPresentation(
                userManuallyHidden: false, hasValidWindowRect: true, geminiCGWindowID: 901,
                isGeminiFront: true, isPanelTemporarilyKey: false, nativeSidebarOpen: true, geminiMinimized: false
            ) == .floating,
            "Gemini frontmost with valid CGWindowID must be .floating"
        )
        check(
            resolvePanelPresentation(
                userManuallyHidden: false, hasValidWindowRect: true, geminiCGWindowID: nil,
                isGeminiFront: true, isPanelTemporarilyKey: true, nativeSidebarOpen: true, geminiMinimized: false
            ) == .hidden,
            "Missing CGWindowID (off-Space) must NEVER float or ghost — must be .hidden"
        )
        check(
            resolvePanelPresentation(
                userManuallyHidden: false, hasValidWindowRect: true, geminiCGWindowID: 901,
                isGeminiFront: false, isPanelTemporarilyKey: true, nativeSidebarOpen: true, geminiMinimized: false,
                isShowingOpenPanel: true
            ) == .dockedNormalAbove(901),
            "Active NSOpenPanel must drop panel to .normal above Gemini (fixes floating trap)"
        )
        check(
            resolvePanelPresentation(
                userManuallyHidden: false, hasValidWindowRect: true, geminiCGWindowID: 901,
                isGeminiFront: false, isPanelTemporarilyKey: false, nativeSidebarOpen: true, geminiMinimized: false
            ) == .dockedNormalAbove(901),
            "Background Gemini must drop to .dockedNormalAbove"
        )
        check(
            resolvePanelPresentation(
                userManuallyHidden: false, hasValidWindowRect: true, geminiCGWindowID: 901,
                isGeminiFront: true, isPanelTemporarilyKey: false, nativeSidebarOpen: false, geminiMinimized: false
            ) == .hidden,
            "Collapsed native sidebar must hide panel"
        )

        // 12. v2 Multi-Project Tree JSON Decoding & Global Filtering
        let v2StateJSON = """
        {
          "ok": true,
          "conv_id": "c_2448ace356db7b77",
          "active_conv_id": "c_2448ace356db7b77",
          "busy_conv_ids": ["c_a79ed78f1baeac9d"],
          "bridge_online": true,
          "selected_project": {"slug": "fast-host-mcp", "root_path": "/Users/demo/Projects/fast-host-mcp"},
          "projects": [
            {
              "slug": "beta-tools",
              "display_name": "Beta Tools",
              "root_path": "/Users/demo/Projects/beta-tools",
              "stack": "rust",
              "git_branch": "dev",
              "git_dirty_count": 0,
              "pinned": false,
              "archived": false,
              "open_todos": 0,
              "last_used_epoch": 1700000200.0,
              "chat_count": 1,
              "busy_count": 0,
              "chats": [
                {
                  "conv_id": "c_bbbb111122223333",
                  "project_slug": "beta-tools",
                  "title": "Rust 内存分析",
                  "title_source": "catalog",
                  "is_agent_chat": false,
                  "is_busy": false,
                  "is_active": false,
                  "updated_epoch": 1770000200.0
                }
              ]
            },
            {
              "slug": "fast-host-mcp",
              "display_name": "fast-host-mcp",
              "root_path": "/Users/demo/Projects/fast-host-mcp",
              "stack": "python+swift",
              "git_branch": "main",
              "git_dirty_count": 3,
              "pinned": true,
              "archived": false,
              "active": true,
              "open_todos": 2,
              "last_used_epoch": 1700000100.0,
              "chat_count": 2,
              "busy_count": 1,
              "chats": [
                {
                  "conv_id": "c_2448ace356db7b77",
                  "chat_uuid": "c_5298c568d43e9f84",
                  "project_slug": "fast-host-mcp",
                  "title": "侧边栏 v2 重构",
                  "title_source": "catalog",
                  "is_agent_chat": true,
                  "is_busy": false,
                  "is_active": true,
                  "updated_epoch": 1770000900.0
                },
                {
                  "conv_id": "c_a79ed78f1baeac9d",
                  "project_slug": "fast-host-mcp",
                  "title": "c_a79ed78f1baeac9d",
                  "title_source": "",
                  "is_agent_chat": 1,
                  "is_busy": true,
                  "is_active": false,
                  "updated_epoch": 1770000800.0
                }
              ],
              "todos": [
                {"id": 1, "status": "pending", "title": "Check Light/Dark renders"}
              ]
            }
          ],
          "unassigned_chats": [
            {
              "conv_id": "c_cccc444455556666",
              "title": "未归类的 Rust 基准测试",
              "is_agent_chat": 0,
              "updated_epoch": 1770000700.0
            }
          ],
          "todos": [],
          "conv_bindings": {"c_2448ace356db7b77": "fast-host-mcp"}
        }
        """

        do {
            let decoded = try JSONDecoder().decode(OverlayStateResponse.self, from: Data(v2StateJSON.utf8))
            check(decoded.ok && decoded.activeConvId == "c_2448ace356db7b77", "v2 active_conv_id decode failed")
            check(decoded.busyConvIds == ["c_a79ed78f1baeac9d"], "v2 busy_conv_ids decode failed")
            check(decoded.bridgeOnline == true, "v2 bridge_online decode failed")

            let treeAll = buildFilteredSidebarTree(state: decoded, query: "", busyConvIds: Set(decoded.busyConvIds))
            check(treeAll.projects.map(\.project.slug) == ["fast-host-mcp", "beta-tools"], "Pinned project must sort first")
            check(treeAll.projects[0].project.gitDirtyCount == 3, "git_dirty_count decode mismatch")
            check(treeAll.projects[0].busyCount == 1, "Project busyCount mismatch")
            check(treeAll.projects[0].chats[1].displayTitle == "新对话", "Raw ID inside decoded chat must sanitize to 新对话")
            check(treeAll.unassignedChats.count == 1, "Unassigned inbox count mismatch")

            // Global filter across projects + chats + inbox
            let treeRust = buildFilteredSidebarTree(state: decoded, query: "rust", busyConvIds: Set(decoded.busyConvIds))
            check(treeRust.isSearching, "Non-empty query must set isSearching=true")
            check(treeRust.projects.map(\.project.slug) == ["beta-tools"], "Query 'rust' must match beta-tools")
            check(treeRust.unassignedChats.map(\.convId) == ["c_cccc444455556666"], "Query 'rust' must match inbox chat")

            // Per-project todos resolution
            check(decoded.resolvedTodos(forProjectSlug: "fast-host-mcp").count == 1, "Per-project todos resolution failed")
        } catch {
            check(false, "v2 OverlayStateResponse decode threw: \(error)")
        }

        // 13. Backward-compatible decoding of legacy (v1) /api/overlay/state without `projects[].chats` or `unassigned_chats`
        let legacyStateJSON = """
        {
          "ok": true,
          "conv_id": "c_1111aaaa2222bbbb",
          "selected_project": {"slug": "legacy-proj"},
          "projects": [
            {"slug": "legacy-proj", "display_name": "Legacy", "root_path": "/Users/demo/legacy", "pinned": false, "archived": false, "open_todos": 1, "last_used_epoch": 1700000500.0}
          ],
          "todos": [{"id": "42", "status": "pending", "title": "Legacy todo"}],
          "conv_bindings": {"c_1111aaaa2222bbbb": "legacy-proj"},
          "project_chats": [
            {"conv_id": "c_1111aaaa2222bbbb", "project_slug": "legacy-proj", "title": "旧版网关对话", "is_agent_chat": true, "updated_epoch": 1770000500.0}
          ],
          "available_chats": [
            {"conv_id": "c_9999eeee8888ffff", "title": "旧版未归类对话", "is_agent_chat": false, "bound_project": null, "updated_epoch": 1770000400.0}
          ]
        }
        """
        if let legacy = try? JSONDecoder().decode(OverlayStateResponse.self, from: Data(legacyStateJSON.utf8)) {
            let legacyTree = buildFilteredSidebarTree(state: legacy, query: "", busyConvIds: [])
            check(legacyTree.projects.first?.chats.map(\.convId) == ["c_1111aaaa2222bbbb"], "Legacy fallback project_chats failed")
            check(legacyTree.unassignedChats.map(\.convId) == ["c_9999eeee8888ffff"], "Legacy fallback unassigned_chats failed")
            check(legacy.resolvedTodos(forProjectSlug: "legacy-proj").count == 1, "Legacy fallback todos failed")
        } else {
            check(false, "Failed to decode legacy state JSON")
        }

        // 14. v2 GeminiLayoutResponse decoding (toolbar_h, splitter_y, content_top_offset, fullscreen, active_conv_id)
        let v2LayoutJSON = """
        {
          "ok": true,
          "trusted": true,
          "is_frontmost": true,
          "fullscreen": true,
          "window": {"x": 0, "y": 0, "w": 1512, "h": 982},
          "sidebar_open": true,
          "sidebar_x": 0,
          "sidebar_w": 311,
          "splitter_x": 310.5,
          "splitter_y": 52.0,
          "toolbar_h": 52.0,
          "content_top_offset": 52.0,
          "sidebar_rect": {"x": 0, "y": 0, "w": 311, "h": 982},
          "splitter_rect": {"x": 310.5, "y": 52.0, "w": 0.5, "h": 930},
          "toolbar_rect": {"x": 0, "y": 0, "w": 1512, "h": 52.0},
          "active_chat_title": "侧边栏 v2 重构",
          "active_conv_id": "c_2448ace356db7b77",
          "title": "Gemini - 侧边栏 v2 重构",
          "minimized": false
        }
        """
        if let layoutResp = try? JSONDecoder().decode(GeminiLayoutResponse.self, from: Data(v2LayoutJSON.utf8)),
           let sb = layoutResp.toSidebarLayout() {
            check(sb.isFullScreen == true, "v2 layout fullscreen decode failed")
            check(sb.isFrontmost == true, "v2 layout is_frontmost decode failed")
            check(approxEqual(sb.contentTopOffset, 52.0), "v2 layout contentTopOffset mismatch")
            check(approxEqual(sb.splitterX, 310.5), "v2 layout splitterX mismatch")
            check(sb.activeConvId == "c_2448ace356db7b77", "v2 layout active_conv_id mismatch")
            check(sb.activeChatTitle == "侧边栏 v2 重构", "v2 layout active_chat_title mismatch")
        } else {
            check(false, "Failed to decode v2 GeminiLayoutResponse JSON")
        }

        // 15. Relative timestamp formatting & AX title matching
        let baseNow: Double = 1_770_001_000.0
        check(formatRelativeChatTime(baseNow - 30, now: baseNow) == "刚刚", "30s should format as 刚刚")
        check(formatRelativeChatTime(baseNow - 300, now: baseNow) == "5m", "300s should format as 5m")
        check(formatRelativeChatTime(baseNow - 7200, now: baseNow) == "2h", "7200s should format as 2h")
        check(formatRelativeChatTime(baseNow - 86400 * 3, now: baseNow) == "3d", "3d formatting mismatch")
        check(formatRelativeChatTime(nil, now: baseNow) == "", "nil epoch should format empty")

        let sampleChats = [
            ChatItem(convId: "c_a03fb95244cd4d11", projectSlug: "fast-host-mcp", title: "系统端口与项目检查", updatedEpoch: 100),
            ChatItem(convId: "c_ad3688f3ea577813", projectSlug: "fast-host-mcp", title: "Fast-Host-MCP 项目状态检查", updatedEpoch: 200)
        ]
        check(
            matchChatIdByWindowTitle(rawWindowTitle: "Gemini - Fast-Host-MCP 项目状态检查", chats: sampleChats) == "c_ad3688f3ea577813",
            "Window title match should resolve c_ad3688f3ea577813"
        )
        check(
            matchChatIdByWindowTitle(rawWindowTitle: "Gemini - 新对话", chats: sampleChats) == nil,
            "New chat window title must not highlight a chat"
        )

        // 16. OverlayActionResponse decoding for prune_empty and delete actions
        let pruneJSON = """
        {"ok": true, "deleted_count": 43, "count": 43}
        """
        if let pruneResp = try? JSONDecoder().decode(OverlayActionResponse.self, from: Data(pruneJSON.utf8)) {
            check(pruneResp.ok && pruneResp.deletedCount == 43 && pruneResp.count == 43, "prune_empty response decode mismatch")
        } else {
            check(false, "Failed to decode prune_empty OverlayActionResponse JSON")
        }
        let deleteJSON = """
        {"ok": true, "slug": "empty-proj"}
        """
        if let delResp = try? JSONDecoder().decode(OverlayActionResponse.self, from: Data(deleteJSON.utf8)) {
            check(delResp.ok && delResp.slug == "empty-proj", "delete project response decode mismatch")
        } else {
            check(false, "Failed to decode delete OverlayActionResponse JSON")
        }

        // 17. v2.1 Multi-Monitor Height, Disambiguated Prefix Anti-Collision & Palette Invariants
        check(primaryCGScreenHeight() > 200, "primaryCGScreenHeight must be positive")
        let ambiguousChats = [
            ChatItem(convId: "c_11111111aaaa2222", projectSlug: "proj-a", title: "帮我检查一下后端接口性能", updatedEpoch: 100),
            ChatItem(convId: "c_33333333bbbb4444", projectSlug: "proj-b", title: "帮我检查一下前端侧边栏样式", updatedEpoch: 200)
        ]
        check(
            matchChatIdByWindowTitle(rawWindowTitle: "Gemini - 帮我检查一下设置面板", chats: ambiguousChats) == nil,
            "4-6 char common prefix MUST NOT cross-highlight an unrelated project conversation"
        )
        let dupExactItems = [
            SidebarConvItem(identifier: "sidebar.conversation.c_aaaa1111", convId: "c_aaaa1111", title: "代码审查", description: "", isSelected: false),
            SidebarConvItem(identifier: "sidebar.conversation.c_bbbb2222", convId: "c_bbbb2222", title: "代码审查", description: "", isSelected: false)
        ]
        check(
            matchConversationId(chatTitle: "代码审查", sidebarItems: dupExactItems) == nil,
            "Duplicate unselected exact titles must return nil instead of guessing first"
        )
        let selExactItems = [
            SidebarConvItem(identifier: "sidebar.conversation.c_aaaa1111", convId: "c_aaaa1111", title: "代码审查", description: "", isSelected: false),
            SidebarConvItem(identifier: "sidebar.conversation.c_bbbb2222", convId: "c_bbbb2222", title: "代码审查", description: "", isSelected: true)
        ]
        check(
            matchConversationId(chatTitle: "代码审查", sidebarItems: selExactItems) == "c_bbbb2222",
            "Unique AXSelected item must resolve duplicate exact title"
        )
        let lightPal = SidebarPalette(colorScheme: .light)
        check(lightPal.pinTint != lightPal.todoAmber, "Light mode pinTint and todoAmber must be visually distinct")

        // 18. Wave A Polish: prepare_standalone_chat 800ms guard, Swarm active count helper, & startup log trim
        check(
            OverlayConstants.prepareStandaloneChatFallbackDelayMs == 800
                && OverlayConstants.prepareStandaloneChatFallbackDelayNs == 800_000_000,
            "prepare_standalone_chat fallback delay must be 800ms (800_000_000 ns)"
        )
        check(computeActiveSwarmCount(busyConvIds: []) == 0, "Empty busyConvIds must yield swarm count 0")
        check(computeActiveSwarmCount(busyConvIds: ["c_solo"]) == 0, "Solo busy conversation must yield swarm count 0")
        check(computeActiveSwarmCount(busyConvIds: ["c_solo", "c_solo", "  "]) == 0, "Duplicate/blank busy IDs must yield swarm count 0")
        check(computeActiveSwarmCount(busyConvIds: ["c_a", "c_b"]) == 2, "2 distinct busy conversations must yield swarm count 2")
        check(computeActiveSwarmCount(busyConvIds: ["c_a", "c_b", "c_c", "c_b"]) == 3, "3 distinct busy conversations must yield swarm count 3")
        check(formatActiveSwarmBadgeText(count: 0) == nil && formatActiveSwarmBadgeText(count: 1) == nil, "Swarm badge must be hidden for <=1")
        check(formatActiveSwarmBadgeText(count: 3, compact: false) == "Swarm · 3", "Expanded swarm badge text mismatch")
        check(formatActiveSwarmBadgeText(count: 3, compact: true) == "3", "Compact swarm badge text mismatch")

        let tmpOverlayLog = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("gemini-project-bar-logtest-\(UUID().uuidString).log").path
        defer { try? FileManager.default.removeItem(atPath: tmpOverlayLog) }
        try? Data("short log\n".utf8).write(to: URL(fileURLWithPath: tmpOverlayLog))
        check(!trimOverlayLogInPlace(path: tmpOverlayLog), "Small overlay log must not be trimmed")
        var bigOverlayLog = ""
        bigOverlayLog.reserveCapacity(600_000)
        for i in 0..<6000 {
            bigOverlayLog += String(format: "[12:00:00] [GeminiProjectBar] sample log entry %06d padding-text-for-512kb-trim-guard\n", i)
        }
        try? Data(bigOverlayLog.utf8).write(to: URL(fileURLWithPath: tmpOverlayLog))
        check(trimOverlayLogInPlace(path: tmpOverlayLog), "Oversized overlay log (>512KB) must trim in-place")
        if let trimmedData = try? Data(contentsOf: URL(fileURLWithPath: tmpOverlayLog)),
           let trimmedText = String(data: trimmedData, encoding: .utf8) {
            check(trimmedData.count <= OverlayConstants.daemonLogKeepBytes + 64, "Trimmed overlay log must stay <= 64KB + header")
            check(trimmedText.hasPrefix("[... auto-trimmed daemon log ...]\n["), "Trimmed overlay log must align on newline")
            check(trimmedText.contains("entry 005999"), "Trimmed overlay log must retain tail entries")
        } else {
            check(false, "Failed to read back trimmed overlay log")
        }
        check(
            OverlayConstants.daemonLogTrimIntervalSec == 600,
            "Periodic overlay log trim interval must be 600s"
        )
        check(
            !trimOverlayLogInPlace(path: tmpOverlayLog),
            "Already-trimmed overlay log must be a no-op on subsequent periodic trim ticks"
        )

        if counter.failed == 0 {
            print("GeminiProjectBar self-test PASSED: \(counter.passed)/\(counter.passed) checks succeeded.")
            return 0
        } else {
            fputs("GeminiProjectBar self-test FAILED: \(counter.failed) failed, \(counter.passed) passed.\n", stderr)
            return 1
        }
    }
}

// MARK: - Entry Point

@main
enum GeminiProjectBarMain {
    static func main() {
        setbuf(stdout, nil)
        let args = Array(CommandLine.arguments.dropFirst())
        let argSet = Set(args)

        if argSet.contains("--self-test") || argSet.contains("--test") {
            exit(SelfTestRunner.runAll())
        }

        if let idx = args.firstIndex(of: "--render-preview") {
            let outputDir: String
            if idx + 1 < args.count, !args[idx + 1].hasPrefix("--") {
                outputDir = args[idx + 1]
            } else {
                outputDir = FileManager.default.currentDirectoryPath
            }
            let rc = MainActor.assumeIsolated {
                OffscreenPreviewRenderer.render(to: outputDir)
            }
            exit(rc)
        }

        if argSet.contains("--prompt") {
            MainActor.assumeIsolated {
                let app = NSApplication.shared
                app.setActivationPolicy(.accessory)
                app.finishLaunching()
                _ = CGRequestPostEventAccess()
                let promptKey = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
                _ = AXIsProcessTrustedWithOptions([promptKey: true] as CFDictionary)
                RunLoop.main.run(until: Date(timeIntervalSinceNow: 45))
            }
            exit(0)
        }

        if argSet.contains("--install-agent") {
            exit(LaunchAgentInstaller.install(binaryPath: CommandLine.arguments[0]))
        }

        if argSet.contains("--uninstall-agent") {
            exit(LaunchAgentInstaller.uninstall())
        }

        MainActor.assumeIsolated {
            let app = NSApplication.shared
            let delegate = OverlayAppDelegate()
            app.delegate = delegate
            app.run()
        }
    }
}
