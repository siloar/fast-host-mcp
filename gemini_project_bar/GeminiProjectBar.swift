@preconcurrency import ApplicationServices
import Cocoa
import Combine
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

    // Expanded Project-Bound Left Sidebar geometry (docks over Gemini.app's left sidebar below toolbar/traffic lights)
    // Leaves a 6px clear right edge strip (4px left inset + 6px right gap = 10px margin) so Gemini's AXSplitter stays draggable.
    static let sidebarLeftInset: CGFloat = 4
    static let sidebarTopInset: CGFloat = 46
    static let sidebarMinWidth: CGFloat = 176
    static let sidebarDefaultWidth: CGFloat = 206
    static let sidebarSplitterMargin: CGFloat = 10
    static let sidebarMinNativeWidth: CGFloat = 120
    static let sidebarMinHeight: CGFloat = 280
    static let sidebarVerticalMargin: CGFloat = 54

    // Collapsed pill geometry (top-left below traffic lights so user can peek at Gemini's native sidebar)
    static let collapsedPillLeftInset: CGFloat = 8
    static let collapsedPillTopInset: CGFloat = 48
    static let collapsedPillWidth: CGFloat = 148
    static let collapsedPillHeight: CGFloat = 26
}

struct DockLayoutResult: Equatable, Sendable {
    let frame: CGRect
    let axTop: CGFloat
}

enum PanelPresentationMode: Equatable, Sendable {
    case hidden
    case floating
    case dockedNormalAbove(CGWindowID)
}

/// Pure z-order & visibility state machine eliminating click flicker:
/// - While Gemini.app is frontmost (or user is interacting with our panel), stays at `.floating` (layer 3)
///   so clicking anywhere in Gemini.app NEVER drops our sidebar behind Gemini for even 1 frame.
/// - The instant another app activates, drops to `.normal` (layer 0) ordered strictly above Gemini's CGWindowID
///   so overlapping foreground apps cover our sidebar while split-screen stays glued.
/// - Hides completely whenever Gemini's native sidebar is collapsed (`⌃⌘S` / `sidebar_toggle`), minimized, or offscreen.
func resolvePanelPresentation(
    userManuallyHidden: Bool,
    hasValidWindowRect: Bool,
    geminiCGWindowID: CGWindowID?,
    isGeminiFront: Bool,
    isPanelTemporarilyKey: Bool,
    nativeSidebarOpen: Bool,
    geminiMinimized: Bool
) -> PanelPresentationMode {
    guard !userManuallyHidden, !geminiMinimized, nativeSidebarOpen, hasValidWindowRect else {
        return .hidden
    }
    if isGeminiFront || isPanelTemporarilyKey {
        return .floating
    }
    if let winID = geminiCGWindowID {
        return .dockedNormalAbove(winID)
    }
    return .hidden
}

/// Converts a top-down AX/CG rectangle to bottom-up AppKit screen coordinates.
/// `primaryScreenHeight` must be `NSScreen.screens.first!.frame.height` (full height including notch/menu bar).
func axRectToAppKit(axRect: CGRect, primaryScreenHeight: CGFloat) -> CGRect {
    let appKitY = primaryScreenHeight - (axRect.origin.y + axRect.size.height)
    return CGRect(x: axRect.origin.x, y: appKitY, width: axRect.size.width, height: axRect.size.height)
}

/// Computes the exact AppKit frame for the Project-Bound Left Sidebar (expanded) or top-left compact pill (collapsed)
/// given `Gemini.app`'s window frame in AX/CG top-down coordinates and optional live native sidebar width.
///
/// Guarantees:
/// - Expanded sidebar (`sidebarVisible == true`):
///   - `x = winRect.minX + 4`
///   - `y = winRect.minY + 46` (leaves traffic lights, search, and `sidebar_toggle` 100% uncovered & clickable)
///   - When `nativeSidebarWidth` is provided (`>= 120`):
///     `width = max(176, nativeSidebarWidth - 10)` -> right edge at `winRect.minX + nativeSidebarWidth - 6`
///     (always leaves a 6px clear grab strip for Gemini's native `AXSplitter`!)
///   - Fallback when `nativeSidebarWidth` is nil or `< 120`:
///     `width = 206` (matches Gemini's default `216px - 10px` from frame 1)
///   - `height = max(280, winRect.height - 54)` (clamped above visible screen bottom if window extends offscreen)
/// - Collapsed pill (`sidebarVisible == false`):
///   - `x = winRect.minX + 8`, `y = winRect.minY + 48`, `width = 148`, `height = 26`
func computeDockedPanelFrame(
    geminiWindowAXRect winRect: CGRect,
    primaryScreenHeight: CGFloat,
    sidebarVisible: Bool,
    nativeSidebarWidth: CGFloat? = nil,
    targetScreenVisibleAppKitRect: CGRect? = nil
) -> DockLayoutResult {
    if !sidebarVisible {
        let axX = (winRect.minX + OverlayConstants.collapsedPillLeftInset).rounded()
        let axY = (winRect.minY + OverlayConstants.collapsedPillTopInset).rounded()
        let axRect = CGRect(
            x: axX,
            y: axY,
            width: OverlayConstants.collapsedPillWidth,
            height: OverlayConstants.collapsedPillHeight
        )
        return DockLayoutResult(
            frame: axRectToAppKit(axRect: axRect, primaryScreenHeight: primaryScreenHeight),
            axTop: axRect.origin.y
        )
    }

    let axX = (winRect.minX + OverlayConstants.sidebarLeftInset).rounded()
    let axY = (winRect.minY + OverlayConstants.sidebarTopInset).rounded()
    let sidebarW: CGFloat
    if let nativeW = nativeSidebarWidth, nativeW >= OverlayConstants.sidebarMinNativeWidth {
        let maxReasonableW = max(OverlayConstants.sidebarMinWidth, (winRect.width * 0.65).rounded())
        sidebarW = min(
            maxReasonableW,
            max(OverlayConstants.sidebarMinWidth, (nativeW - OverlayConstants.sidebarSplitterMargin).rounded())
        )
    } else {
        sidebarW = OverlayConstants.sidebarDefaultWidth
    }
    var sidebarH = max(
        OverlayConstants.sidebarMinHeight,
        winRect.height - OverlayConstants.sidebarVerticalMargin
    ).rounded()

    if let visible = targetScreenVisibleAppKitRect {
        let appKitTop = primaryScreenHeight - axY
        let maxHeightBeforeScreenBottom = floor(appKitTop - (visible.minY + 6))
        if maxHeightBeforeScreenBottom >= OverlayConstants.sidebarMinHeight {
            sidebarH = min(sidebarH, maxHeightBeforeScreenBottom)
        }
    }

    let axRect = CGRect(x: axX, y: axY, width: sidebarW, height: sidebarH)
    return DockLayoutResult(
        frame: axRectToAppKit(axRect: axRect, primaryScreenHeight: primaryScreenHeight),
        axTop: axRect.origin.y
    )
}

func isValidGeminiWindowSize(_ size: CGSize) -> Bool {
    size.width >= OverlayConstants.minWindowWidth && size.height >= OverlayConstants.minWindowHeight
}

// MARK: - Gemini.app Deep Link Builders (Zero-TCC, Pure, Unit-Testable)

/// Builds a verified `googlegemini://conversation/<conv_id>` URL for switching Gemini.app directly to a chat.
func buildGeminiConversationURL(convId: String) -> URL? {
    let trimmed = convId.trimmingCharacters(in: .whitespacesAndNewlines)
    guard trimmed.hasPrefix("c_"), trimmed.count > 2, trimmed.count <= 128 else { return nil }
    let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "_-"))
    guard trimmed.unicodeScalars.allSatisfy({ allowed.contains($0) }) else { return nil }
    return URL(string: "googlegemini://conversation/\(trimmed)")
}

/// Builds a verified `googlegemini://newchat?ext_src=app_shortcut` URL to open a brand-new chat in Gemini.app.
func buildGeminiNewChatURL() -> URL {
    URL(string: "googlegemini://newchat?ext_src=app_shortcut")!
}

// MARK: - AX Title & Conversation ID Matching (Pure, Unit-Testable)

struct SidebarConvItem: Equatable, Sendable {
    let identifier: String     // e.g. "sidebar.conversation.c_abc123"
    let convId: String         // e.g. "c_abc123"
    let title: String          // AXTitle
    let description: String    // AXDescription
    let isSelected: Bool
}

struct ConversationIdentity: Equatable, Sendable {
    let convId: String         // "c_...", "__pending_new_chat__", or ""
    let label: String          // Human-readable title ("新对话" or chatTitle)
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

/// Preserves original case for syncing clean human-readable sidebar titles to `conv_catalog`.
func extractCleanSidebarTitle(title: String, description: String) -> String {
    let cleanTitle = stripSidebarDecorations(title)
    if !cleanTitle.isEmpty { return cleanTitle }
    return stripSidebarDecorations(description)
}

/// Resolves a Gemini `c_...` conversation ID by matching `chatTitle` against sidebar AX items.
func matchConversationId(chatTitle: String, sidebarItems: [SidebarConvItem]) -> String? {
    let target = normalizeConversationLabel(chatTitle)
    guard !target.isEmpty else { return nil }

    let candidates: [(item: SidebarConvItem, labels: [String])] = sidebarItems.compactMap { item in
        guard item.convId.hasPrefix("c_") else { return nil }
        var labels: [String] = []
        let t = normalizeConversationLabel(item.title)
        if !t.isEmpty { labels.append(t) }
        let d = normalizeConversationLabel(item.description)
        if !d.isEmpty && !labels.contains(d) { labels.append(d) }
        return (item, labels)
    }

    // 1. Exact match (prefer selected item on tie).
    let exactMatches = candidates.filter { $0.labels.contains(target) }
    if let best = exactMatches.first(where: { $0.item.isSelected }) ?? exactMatches.first {
        return best.item.convId
    }

    // 2. Prefix match (handles truncated sidebar/titlebar strings; requires >= 4 chars overlap).
    var prefixMatches: [(item: SidebarConvItem, overlap: Int)] = []
    for cand in candidates {
        for lbl in cand.labels {
            let minLen = min(lbl.count, target.count)
            guard minLen >= 4 else { continue }
            if lbl.hasPrefix(target) || target.hasPrefix(lbl) {
                prefixMatches.append((cand.item, minLen))
                break
            }
        }
    }
    if let best = prefixMatches.max(by: { lhs, rhs in
        if lhs.item.isSelected != rhs.item.isSelected {
            return !lhs.item.isSelected && rhs.item.isSelected
        }
        return lhs.overlap < rhs.overlap
    }) {
        return best.item.convId
    }

    // 3. Substring containment match for longer titles (>= 6 chars).
    var containsMatches: [(item: SidebarConvItem, overlap: Int)] = []
    for cand in candidates {
        for lbl in cand.labels {
            let minLen = min(lbl.count, target.count)
            guard minLen >= 6 else { continue }
            if lbl.contains(target) || target.contains(lbl) {
                containsMatches.append((cand.item, minLen))
                break
            }
        }
    }
    if let best = containsMatches.max(by: { lhs, rhs in
        if lhs.item.isSelected != rhs.item.isSelected {
            return !lhs.item.isSelected && rhs.item.isSelected
        }
        return lhs.overlap < rhs.overlap
    }) {
        return best.item.convId
    }

    // 4. If a uniquely selected sidebar row has no exposed title/description, trust AXSelected.
    let selectedEmpty = candidates.filter { $0.item.isSelected && $0.labels.isEmpty }
    if selectedEmpty.count == 1 {
        return selectedEmpty[0].item.convId
    }

    return nil
}

/// High-level pure resolver combining window title + cache + optional sidebar items.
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

// MARK: - API Models (Resilient Codable, Byte-for-Byte Matched to gateway/dashboard.py)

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

struct ProjectItem: Codable, Identifiable, Equatable, Sendable {
    var id: String { slug }
    let slug: String
    let displayName: String
    let rootPath: String
    let stack: String
    let gitBranch: String
    let pinned: Bool
    let archived: Bool
    let openTodos: Int
    let lastUsedEpoch: Double
    let exists: Bool

    enum CodingKeys: String, CodingKey {
        case slug
        case displayName = "display_name"
        case rootPath = "root_path"
        case stack
        case gitBranch = "git_branch"
        case pinned
        case archived
        case openTodos = "open_todos"
        case lastUsedEpoch = "last_used_epoch"
        case exists
    }

    init(
        slug: String,
        displayName: String = "",
        rootPath: String = "",
        stack: String = "",
        gitBranch: String = "",
        pinned: Bool = false,
        archived: Bool = false,
        openTodos: Int = 0,
        lastUsedEpoch: Double = 0,
        exists: Bool = true
    ) {
        self.slug = slug
        self.displayName = displayName.isEmpty ? slug : displayName
        self.rootPath = rootPath
        self.stack = stack
        self.gitBranch = gitBranch
        self.pinned = pinned
        self.archived = archived
        self.openTodos = openTodos
        self.lastUsedEpoch = lastUsedEpoch
        self.exists = exists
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
        self.pinned = try c.decodeIfPresent(Bool.self, forKey: .pinned) ?? false
        self.archived = try c.decodeIfPresent(Bool.self, forKey: .archived) ?? false
        self.openTodos = try c.decodeIfPresent(Int.self, forKey: .openTodos) ?? 0
        self.lastUsedEpoch = try c.decodeIfPresent(Double.self, forKey: .lastUsedEpoch) ?? 0.0
        self.exists = try c.decodeIfPresent(Bool.self, forKey: .exists) ?? true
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

struct TodoItem: Codable, Identifiable, Equatable, Sendable {
    let id: String
    let status: String
    let title: String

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
            self.id = UUID().uuidString
        }
        self.status = try c.decodeIfPresent(String.self, forKey: .status) ?? "pending"
        self.title = try c.decodeIfPresent(String.self, forKey: .title) ?? ""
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
        if let b = try? c.decodeIfPresent(Bool.self, forKey: .isAgentChat) {
            self.isAgentChat = b
        } else if let n = try? c.decodeIfPresent(Int.self, forKey: .isAgentChat) {
            self.isAgentChat = (n != 0)
        } else {
            self.isAgentChat = nil
        }
        self.updatedEpoch = try c.decodeIfPresent(Double.self, forKey: .updatedEpoch)
    }

    var displayTitle: String {
        let trimmed = title.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? convId : trimmed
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
        if let b = try? c.decodeIfPresent(Bool.self, forKey: .isAgentChat) {
            self.isAgentChat = b
        } else if let n = try? c.decodeIfPresent(Int.self, forKey: .isAgentChat) {
            self.isAgentChat = (n != 0)
        } else {
            self.isAgentChat = nil
        }
        let rawBound = try c.decodeIfPresent(String.self, forKey: .boundProject)
        self.boundProject = (rawBound?.isEmpty == false) ? rawBound : nil
        self.updatedEpoch = try c.decodeIfPresent(Double.self, forKey: .updatedEpoch)
    }

    var displayTitle: String {
        let trimmed = title.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? convId : trimmed
    }
}

struct OverlayStateResponse: Codable, Equatable, Sendable {
    let ok: Bool
    let convId: String
    let boundProject: ProjectBrief?
    let activeProject: ProjectBrief?
    let selectedProject: OverlayProjectBrief?
    let projects: [ProjectItem]
    let todos: [TodoItem]
    let convBindings: [String: String]
    let projectChats: [ProjectChatItem]
    let availableChats: [CatalogChatItem]
    let error: String?

    enum CodingKeys: String, CodingKey {
        case ok
        case convId = "conv_id"
        case boundProject = "bound_project"
        case activeProject = "active_project"
        case selectedProject = "selected_project"
        case projects
        case todos
        case convBindings = "conv_bindings"
        case projectChats = "project_chats"
        case availableChats = "available_chats"
        case error
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        self.convId = try c.decodeIfPresent(String.self, forKey: .convId) ?? ""
        self.boundProject = try c.decodeIfPresent(ProjectBrief.self, forKey: .boundProject)
        self.activeProject = try c.decodeIfPresent(ProjectBrief.self, forKey: .activeProject)
        self.selectedProject = try c.decodeIfPresent(OverlayProjectBrief.self, forKey: .selectedProject)
        self.projects = try c.decodeIfPresent([ProjectItem].self, forKey: .projects) ?? []
        self.todos = try c.decodeIfPresent([TodoItem].self, forKey: .todos) ?? []
        self.convBindings = try c.decodeIfPresent([String: String].self, forKey: .convBindings) ?? [:]
        self.projectChats = try c.decodeIfPresent([ProjectChatItem].self, forKey: .projectChats) ?? []
        self.availableChats = try c.decodeIfPresent([CatalogChatItem].self, forKey: .availableChats) ?? []
        self.error = try c.decodeIfPresent(String.self, forKey: .error)
    }

    static let empty = OverlayStateResponse(
        ok: false,
        convId: "",
        boundProject: nil,
        activeProject: nil,
        selectedProject: nil,
        projects: [],
        todos: [],
        convBindings: [:],
        projectChats: [],
        availableChats: [],
        error: nil
    )

    init(
        ok: Bool,
        convId: String,
        boundProject: ProjectBrief?,
        activeProject: ProjectBrief?,
        selectedProject: OverlayProjectBrief? = nil,
        projects: [ProjectItem],
        todos: [TodoItem],
        convBindings: [String: String],
        projectChats: [ProjectChatItem] = [],
        availableChats: [CatalogChatItem] = [],
        error: String?
    ) {
        self.ok = ok
        self.convId = convId
        self.boundProject = boundProject
        self.activeProject = activeProject
        self.selectedProject = selectedProject
        self.projects = projects
        self.todos = todos
        self.convBindings = convBindings
        self.projectChats = projectChats
        self.availableChats = availableChats
        self.error = error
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

    enum CodingKeys: String, CodingKey {
        case ok, slug, error, summary, kind, command, ms, tail, count
        case exitCode = "exit_code"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        self.slug = try c.decodeIfPresent(String.self, forKey: .slug)
        self.error = try c.decodeIfPresent(String.self, forKey: .error)
        self.summary = try c.decodeIfPresent(String.self, forKey: .summary)
        self.kind = try c.decodeIfPresent(String.self, forKey: .kind)
        self.command = try c.decodeIfPresent(String.self, forKey: .command)
        self.exitCode = try c.decodeIfPresent(Int.self, forKey: .exitCode)
        self.ms = try c.decodeIfPresent(Int.self, forKey: .ms)
        self.tail = try c.decodeIfPresent(String.self, forKey: .tail)
        self.count = try c.decodeIfPresent(Int.self, forKey: .count)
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
    let windowRect: CGRect
    let title: String
    let minimized: Bool
}

struct GeminiLayoutResponse: Codable, Equatable, Sendable {
    let ok: Bool
    let trusted: Bool
    let window: GeminiLayoutWindowRect?
    let sidebarOpen: Bool
    let sidebarX: Double
    let sidebarW: Double
    let splitterX: Double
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
        self.title = title
        self.minimized = minimized
        self.error = error
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        self.trusted = try c.decodeIfPresent(Bool.self, forKey: .trusted) ?? false
        self.window = try c.decodeIfPresent(GeminiLayoutWindowRect.self, forKey: .window)
        self.sidebarOpen = try c.decodeIfPresent(Bool.self, forKey: .sidebarOpen) ?? false
        self.sidebarX = try c.decodeIfPresent(Double.self, forKey: .sidebarX) ?? 0
        self.sidebarW = try c.decodeIfPresent(Double.self, forKey: .sidebarW) ?? 0
        self.splitterX = try c.decodeIfPresent(Double.self, forKey: .splitterX) ?? 0
        self.title = try c.decodeIfPresent(String.self, forKey: .title) ?? ""
        self.minimized = try c.decodeIfPresent(Bool.self, forKey: .minimized) ?? false
        self.error = try c.decodeIfPresent(String.self, forKey: .error)
    }

    func toSidebarLayout() -> GeminiSidebarLayout? {
        guard ok, trusted else { return nil }
        let rect = window?.cgRect ?? .zero
        if !minimized && !isValidGeminiWindowSize(rect.size) {
            return nil
        }
        return GeminiSidebarLayout(
            sidebarOpen: sidebarOpen,
            sidebarX: CGFloat(sidebarX),
            sidebarWidth: CGFloat(sidebarW),
            splitterX: CGFloat(splitterX),
            windowRect: rect,
            title: title,
            minimized: minimized
        )
    }
}

// MARK: - Pure Filtering, Formatting & URL Helpers

func buildGeminiLayoutURL(baseURL: String, pid: pid_t) -> URL? {
    guard pid > 0, var comps = URLComponents(string: baseURL) else { return nil }
    comps.path = "/api/overlay/gemini_layout"
    comps.queryItems = [URLQueryItem(name: "pid", value: String(pid))]
    return comps.url
}

/// Matches a Gemini window title (from `/api/overlay/gemini_layout` or AX) against `project_chats`
/// so the active conversation stays highlighted even without local AX TCC permission.
func matchProjectChatId(rawWindowTitle: String, projectChats: [ProjectChatItem]) -> String? {
    if isNewChatWindowTitle(rawWindowTitle) { return nil }
    let target = normalizeConversationLabel(extractWindowConversationTitle(rawWindowTitle))
    guard !target.isEmpty else { return nil }

    let candidates: [(convId: String, label: String)] = projectChats.compactMap { chat in
        guard chat.convId.hasPrefix("c_") else { return nil }
        let lbl = normalizeConversationLabel(chat.title)
        guard !lbl.isEmpty else { return nil }
        return (chat.convId, lbl)
    }

    if let exact = candidates.first(where: { $0.label == target }) {
        return exact.convId
    }

    var bestPrefix: (convId: String, overlap: Int)? = nil
    for cand in candidates {
        let minLen = min(cand.label.count, target.count)
        guard minLen >= 4 else { continue }
        if cand.label.hasPrefix(target) || target.hasPrefix(cand.label) {
            if bestPrefix == nil || minLen > bestPrefix!.overlap {
                bestPrefix = (cand.convId, minLen)
            }
        }
    }
    if let bestPrefix { return bestPrefix.convId }

    var bestContains: (convId: String, overlap: Int)? = nil
    for cand in candidates {
        let minLen = min(cand.label.count, target.count)
        guard minLen >= 6 else { continue }
        if cand.label.contains(target) || target.contains(cand.label) {
            if bestContains == nil || minLen > bestContains!.overlap {
                bestContains = (cand.convId, minLen)
            }
        }
    }
    return bestContains?.convId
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

func filterProjects(_ projects: [ProjectItem], query: String) -> [ProjectItem] {
    let sorted = sortProjectsForDisplay(projects.filter { !$0.archived })
    let q = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    guard !q.isEmpty else { return sorted }
    return sorted.filter { item in
        item.slug.lowercased().contains(q)
            || item.displayName.lowercased().contains(q)
            || item.rootPath.lowercased().contains(q)
            || item.stack.lowercased().contains(q)
            || item.gitBranch.lowercased().contains(q)
    }
}

func filterProjectChats(_ chats: [ProjectChatItem], query: String) -> [ProjectChatItem] {
    let q = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    guard !q.isEmpty else { return chats }
    return chats.filter { chat in
        chat.title.lowercased().contains(q)
            || chat.convId.lowercased().contains(q)
    }
}

/// Filters `available_chats` for the "+ 归入对话" picker:
/// excludes chats already belonging to `selectedProjectSlug`, puts unassigned chats first, then sorts by recency.
func filterAvailableChatsForAttach(
    _ catalog: [CatalogChatItem],
    selectedProjectSlug: String?,
    query: String
) -> [CatalogChatItem] {
    let q = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let targetSlug = selectedProjectSlug?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""

    let matching = catalog.filter { item in
        guard item.convId.hasPrefix("c_") else { return false }
        if !targetSlug.isEmpty && item.boundProject == targetSlug {
            return false
        }
        guard !q.isEmpty else { return true }
        return item.title.lowercased().contains(q)
            || item.convId.lowercased().contains(q)
            || (item.boundProject?.lowercased().contains(q) ?? false)
    }

    return matching.sorted { lhs, rhs in
        let lUnbound = (lhs.boundProject ?? "").isEmpty
        let rUnbound = (rhs.boundProject ?? "").isEmpty
        if lUnbound != rUnbound {
            return lUnbound && !rUnbound
        }
        let lEpoch = lhs.updatedEpoch ?? 0
        let rEpoch = rhs.updatedEpoch ?? 0
        if lEpoch != rEpoch {
            return lEpoch > rEpoch
        }
        return lhs.convId < rhs.convId
    }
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
                boundProject: nil,
                activeProject: nil,
                selectedProject: nil,
                projects: [],
                todos: [],
                convBindings: [:],
                projectChats: [],
                availableChats: [],
                error: "鉴权失败 (403)：请确认网关已启动并生成 overlay_token"
            )
        }
        return try JSONDecoder().decode(OverlayStateResponse.self, from: data)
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
        return try JSONDecoder().decode(GeminiLayoutResponse.self, from: data)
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
        if let decoded = try? JSONDecoder().decode(OverlayActionResponse.self, from: data) {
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

// MARK: - Window & Optional Accessibility Helpers (Zero-TCC Docking + Optional AX Sync)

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
    }

    struct GeminiCGWindowSnapshot {
        let cgWindowID: CGWindowID
        let axRect: CGRect
    }

    /// Works with ZERO TCC permissions: reads Gemini's exact live onscreen frame and window ID.
    static func mainVisibleCGWindow(for pid: pid_t) -> GeminiCGWindowSnapshot? {
        guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }
        var best: GeminiCGWindowSnapshot?
        var bestArea: CGFloat = 0
        for item in list {
            guard let ownerPID = item[kCGWindowOwnerPID as String] as? pid_t, ownerPID == pid else { continue }
            let layer = (item[kCGWindowLayer as String] as? Int) ?? -1
            guard layer == 0 else { continue }
            guard let winNum = item[kCGWindowNumber as String] as? UInt32 else { continue }
            guard let boundsDict = item[kCGWindowBounds as String] as? NSDictionary else { continue }
            var rect = CGRect.zero
            guard CGRectMakeWithDictionaryRepresentation(boundsDict, &rect) else { continue }
            guard isValidGeminiWindowSize(rect.size) else { continue }
            let area = rect.width * rect.height
            if area > bestArea {
                bestArea = area
                best = GeminiCGWindowSnapshot(cgWindowID: CGWindowID(winNum), axRect: rect)
            }
        }
        return best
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
            return GeminiWindowSnapshot(windowElement: w, axRect: CGRect(origin: pos, size: sz), rawTitle: title)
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
        "AXTextArea", "AXTextField", "AXMenuBar", "AXToolbar",
        "AXButton", "AXImage", "AXScrollBar", "AXLink"
    ]

    static func readSidebarLayout(in window: AXUIElement, winRect: CGRect, title: String) -> GeminiSidebarLayout {
        func findSplitGroup(_ el: AXUIElement, depth: Int) -> AXUIElement? {
            if depth > 4 { return nil }
            let role = string(el, kAXRoleAttribute)
            if role == "AXSplitGroup" { return el }
            if depth > 0 && layoutSkipRoles.contains(role) { return nil }
            let kids = children(el)
            for child in kids.prefix(12) {
                if let found = findSplitGroup(child, depth: depth + 1) {
                    return found
                }
            }
            return nil
        }

        let winX = winRect.minX
        let winW = winRect.width
        let maxSidebarW = winW * 0.55

        guard let splitGroup = findSplitGroup(window, depth: 0) else {
            return GeminiSidebarLayout(
                sidebarOpen: false,
                sidebarX: winX,
                sidebarWidth: 0,
                splitterX: 0,
                windowRect: winRect,
                title: title,
                minimized: false
            )
        }

        var splitterX: CGFloat? = nil
        var leftSidebarX: CGFloat? = nil
        var leftSidebarW: CGFloat? = nil

        for child in children(splitGroup).prefix(12) {
            let role = string(child, kAXRoleAttribute)
            if role == "AXSplitter" {
                if let pos = point(child, kAXPositionAttribute) {
                    splitterX = pos.x
                }
                continue
            }
            if role == "AXGroup" || role == "AXScrollArea" {
                if let pos = point(child, kAXPositionAttribute),
                   let sz = size(child, kAXSizeAttribute),
                   pos.x <= winX + 24,
                   sz.width >= OverlayConstants.sidebarMinNativeWidth,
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
            splitterValid = sw >= OverlayConstants.sidebarMinNativeWidth && sw <= maxSidebarW
        } else {
            splitterValid = true
        }

        let sidebarOpen = (leftSidebarW != nil) && splitterValid
        let effectiveWidth: CGFloat
        if !sidebarOpen {
            effectiveWidth = 0
        } else if let sw = splitterWidth, sw >= OverlayConstants.sidebarMinNativeWidth && sw <= maxSidebarW {
            effectiveWidth = sw
        } else {
            effectiveWidth = leftSidebarW ?? 0
        }

        return GeminiSidebarLayout(
            sidebarOpen: sidebarOpen,
            sidebarX: sidebarOpen ? (leftSidebarX ?? winX) : winX,
            sidebarWidth: effectiveWidth,
            splitterX: splitterX ?? 0,
            windowRect: winRect,
            title: title,
            minimized: false
        )
    }

    static func readGeminiSidebarLayout(in app: NSRunningApplication) -> GeminiSidebarLayout? {
        let axApp = AXUIElementCreateApplication(app.processIdentifier)

        func candidateWindow(_ w: AXUIElement) -> GeminiSidebarLayout? {
            let subrole = string(w, kAXSubroleAttribute)
            if !subrole.isEmpty && subrole != "AXStandardWindow" { return nil }
            let title = string(w, kAXTitleAttribute)
            if bool(w, kAXMinimizedAttribute) {
                return GeminiSidebarLayout(
                    sidebarOpen: false,
                    sidebarX: 0,
                    sidebarWidth: 0,
                    splitterX: 0,
                    windowRect: .zero,
                    title: title,
                    minimized: true
                )
            }
            guard let pos = point(w, kAXPositionAttribute),
                  let sz = size(w, kAXSizeAttribute),
                  isValidGeminiWindowSize(sz) else {
                return nil
            }
            return readSidebarLayout(in: w, winRect: CGRect(origin: pos, size: sz), title: title)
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

    static func scanSidebarConversations(in window: AXUIElement) -> [SidebarConvItem] {
        var results: [SidebarConvItem] = []
        var visited = 0
        let maxVisited = 700
        let maxDepth = 12
        let maxItems = 80

        func walk(_ el: AXUIElement, _ depth: Int) {
            if visited >= maxVisited || depth > maxDepth || results.count >= maxItems { return }
            visited += 1

            let role = string(el, kAXRoleAttribute)
            if skipRecurseRoles.contains(role) { return }

            if role == "AXButton" {
                let ident = string(el, kAXIdentifierAttribute)
                if let convId = extractConvId(fromSidebarIdentifier: ident) {
                    let title = string(el, kAXTitleAttribute)
                    let desc = string(el, kAXDescriptionAttribute)
                    let selected = bool(el, kAXSelectedAttribute)
                    results.append(SidebarConvItem(
                        identifier: ident,
                        convId: convId,
                        title: title,
                        description: desc,
                        isSelected: selected
                    ))
                }
                return
            }

            let kids = children(el)
            if role == "AXSplitGroup", let first = kids.first {
                walk(first, depth + 1)
                return
            }
            for child in kids {
                walk(child, depth + 1)
            }
        }

        walk(window, 0)
        return results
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
    // Default TRUE: persistent Project-Bound Left Sidebar docked over Gemini.app's left sidebar.
    @Published var isSidebarVisible: Bool = true {
        didSet {
            if oldValue != isSidebarVisible {
                onLayoutInvalidated?()
                if isSidebarVisible {
                    Task { await self.refreshState(force: true) }
                } else {
                    isCreatingProject = false
                    isAttachChatOpen = false
                    renamingChatId = nil
                    onResignKeyRequested?()
                }
            }
        }
    }

    @Published var isProjectPickerOpen: Bool = false {
        didSet {
            if !isProjectPickerOpen {
                isCreatingProject = false
                projectSearchText = ""
            }
        }
    }
    @Published var isAttachChatOpen: Bool = false {
        didSet {
            if !isAttachChatOpen {
                attachChatSearchText = ""
            }
        }
    }
    @Published var isTodosExpanded: Bool = false
    @Published var isCreatingProject: Bool = false

    @Published var projectSearchText: String = ""
    @Published var attachChatSearchText: String = ""
    @Published var newTodoText: String = ""
    @Published var newProjectSlug: String = ""
    @Published var newProjectDescription: String = ""

    @Published var renamingChatId: String? = nil
    @Published var renamingChatTitle: String = ""

    /// Optimistic lock while user switches projects; synced with backend `selected_project`.
    @Published var pendingLockedSlug: String? = nil
    /// Tracks clicked/active conversation ID for row highlight even without AX TCC permission.
    @Published var selectedChatId: String = ""
    /// Live Gemini window title received from `/api/overlay/gemini_layout` or local AX for active-chat highlighting.
    @Published var remoteWindowTitle: String = ""

    @Published var conversation: ConversationIdentity = ConversationIdentity(
        convId: OverlayConstants.pendingNewChatConvId,
        label: "新对话",
        isNewChat: true,
        isGlobalFallback: true
    )
    @Published var state: OverlayStateResponse = .empty
    @Published var isGatewayOnline: Bool = false
    @Published var isBusy: Bool = false
    @Published var verifyingSlug: String? = nil
    @Published var toast: ToastBanner? = nil
    @Published var axTrusted: Bool = AXIsProcessTrusted()

    let api: OverlayAPIClient
    var onLayoutInvalidated: (() -> Void)?
    var onRequestKeyWindow: (() -> Void)?
    var onRequestDirectoryPicker: (() -> Void)?
    var onResignKeyRequested: (() -> Void)?

    private var toastDismissTask: Task<Void, Never>?
    private var lastFetchAt: Date = .distantPast
    private var fetchTask: Task<Void, Never>?
    private var lastSyncedCatalogSignature: String = ""
    private var lastCatalogSyncAt: Date = .distantPast

    init(api: OverlayAPIClient = OverlayAPIClient()) {
        self.api = api
    }

    /// The project locked to the left sidebar. NEVER jumps when the user switches conversations!
    var effectiveSelectedProject: OverlayProjectBrief? {
        if let pending = pendingLockedSlug, !pending.isEmpty {
            if let sel = state.selectedProject, sel.slug == pending {
                return sel
            }
            if let match = state.projects.first(where: { $0.slug == pending }) {
                return match.toBrief()
            }
        }
        return state.selectedProject ?? state.activeProject
    }

    var selectedSlug: String {
        effectiveSelectedProject?.slug ?? ""
    }

    /// Currently active conversation ID for row highlighting (local AX -> remote layout title match -> last clicked chat).
    var activeConvId: String {
        if axTrusted && conversation.convId.hasPrefix("c_") {
            return conversation.convId
        }
        if !remoteWindowTitle.isEmpty {
            if isNewChatWindowTitle(remoteWindowTitle) {
                return ""
            }
            if let matched = matchProjectChatId(rawWindowTitle: remoteWindowTitle, projectChats: state.projectChats) {
                return matched
            }
        }
        return selectedChatId
    }

    func updateRemoteWindowTitle(_ rawTitle: String) {
        let trimmed = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed != remoteWindowTitle else { return }
        remoteWindowTitle = trimmed
        if isNewChatWindowTitle(trimmed) {
            selectedChatId = ""
        } else if let matched = matchProjectChatId(rawWindowTitle: trimmed, projectChats: state.projectChats) {
            selectedChatId = matched
        }
    }

    /// True whenever an inline TextField is currently visible inside the sidebar, so clicking makes the panel key smoothly.
    var hasTextInputVisible: Bool {
        guard isSidebarVisible else { return false }
        return isProjectPickerOpen
            || effectiveSelectedProject == nil
            || isCreatingProject
            || isAttachChatOpen
            || isTodosExpanded
            || renamingChatId != nil
    }

    var filteredSortedProjects: [ProjectItem] {
        filterProjects(state.projects, query: projectSearchText)
    }

    var attachableCatalogChats: [CatalogChatItem] {
        filterAvailableChatsForAttach(
            state.availableChats,
            selectedProjectSlug: effectiveSelectedProject?.slug,
            query: attachChatSearchText
        )
    }

    var openTodos: [TodoItem] {
        state.todos.filter { $0.status.lowercased() != "done" }
    }

    var collapsedPillTooltip: String {
        if let proj = effectiveSelectedProject {
            var lines = ["点击展开左侧项目工作区", "当前锁定项目: \(proj.slug)"]
            if !proj.rootPath.isEmpty { lines.append("目录: \(proj.rootPath)") }
            lines.append("本项目对话: \(state.projectChats.count) 条")
            return lines.joined(separator: "\n")
        }
        return "点击展开 Gemini 项目工作区"
    }

    func updateConversation(_ newIdentity: ConversationIdentity) {
        guard newIdentity != conversation else { return }
        conversation = newIdentity
        if newIdentity.convId.hasPrefix("c_") {
            selectedChatId = newIdentity.convId
        } else if newIdentity.isNewChat && axTrusted {
            selectedChatId = ""
        }
        // Refresh chat list / highlight without changing the locked sidebar project!
        Task { await self.refreshState(force: false) }
    }

    func refreshIfStale(minInterval: TimeInterval = 4.0) {
        guard Date().timeIntervalSince(lastFetchAt) >= minInterval else { return }
        Task { await self.refreshState() }
    }

    func refreshState(force: Bool = false, explicitProject: String? = nil) async {
        if !force && fetchTask != nil { return }
        fetchTask?.cancel()
        let convId = conversation.convId
        let queryProj = explicitProject
        let task = Task { @MainActor in
            defer { self.fetchTask = nil }
            do {
                let resp = try await self.api.fetchState(convId: convId, selectedProject: queryProj)
                guard !Task.isCancelled else { return }
                self.lastFetchAt = Date()
                if resp.ok {
                    self.state = resp
                    self.isGatewayOnline = true
                    if let pending = self.pendingLockedSlug,
                       let serverSlug = resp.selectedProject?.slug,
                       serverSlug == pending {
                        self.pendingLockedSlug = nil
                    } else if queryProj == nil && self.pendingLockedSlug != nil {
                        self.pendingLockedSlug = nil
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
                self.isGatewayOnline = false
                self.lastFetchAt = Date()
            }
        }
        fetchTask = task
        await task.value
    }

    func showToast(_ kind: ToastBanner.Kind, _ text: String, duration: TimeInterval = 3.5) {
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

    // MARK: - Sidebar Project & Chat Actions

    func selectSidebarProject(_ slug: String, closePicker: Bool = true) {
        let trimmed = slug.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        fetchTask?.cancel()
        pendingLockedSlug = trimmed
        if closePicker {
            isProjectPickerOpen = false
        }
        isAttachChatOpen = false
        renamingChatId = nil
        onResignKeyRequested?()

        Task { @MainActor in
            isBusy = true
            defer { isBusy = false }
            do {
                let res = try await api.performAction([
                    "op": "select_sidebar_project",
                    "slug": trimmed,
                    "sync_active": true
                ])
                if res.ok {
                    let resolved = (res.slug?.isEmpty == false) ? res.slug! : trimmed
                    pendingLockedSlug = resolved
                    await refreshState(force: true, explicitProject: resolved)
                } else {
                    pendingLockedSlug = nil
                    showToast(.failure, res.error ?? "切换锁定项目失败")
                }
            } catch {
                pendingLockedSlug = nil
                showToast(.failure, "切换项目失败: \(error.localizedDescription)")
            }
        }
    }

    func openProjectChat(_ chat: ProjectChatItem) {
        guard let url = buildGeminiConversationURL(convId: chat.convId) else {
            showToast(.failure, "无效的对话 ID: \(chat.convId)")
            return
        }
        selectedChatId = chat.convId
        onResignKeyRequested?()
        openGeminiURL(url)
    }

    func startNewChatInSelectedProject() {
        guard let proj = effectiveSelectedProject, !proj.slug.isEmpty else {
            showToast(.info, "请先选择一个项目")
            return
        }
        let slug = proj.slug
        selectedChatId = ""
        onResignKeyRequested?()

        Task { @MainActor in
            isBusy = true
            defer { isBusy = false }
            do {
                let res = try await api.performAction([
                    "op": "bind_conv",
                    "conv_id": OverlayConstants.pendingNewChatConvId,
                    "slug": slug,
                    "sync_active": true
                ], timeout: 5)
                if !res.ok {
                    showToast(.failure, res.error ?? "预绑定新对话失败")
                }
            } catch {
                showToast(.failure, "预绑定失败，仍将打开新对话")
            }
            openGeminiURL(buildGeminiNewChatURL())
            await refreshState(force: true, explicitProject: slug)
        }
    }

    func attachChatToSelectedProject(_ chat: CatalogChatItem) {
        guard let proj = effectiveSelectedProject, !proj.slug.isEmpty else { return }
        let slug = proj.slug
        Task { @MainActor in
            isBusy = true
            defer { isBusy = false }
            do {
                let res = try await api.performAction([
                    "op": "bind_conv",
                    "conv_id": chat.convId,
                    "slug": slug,
                    "title": chat.displayTitle,
                    "sync_active": false
                ])
                if res.ok {
                    isAttachChatOpen = false
                    await refreshState(force: true, explicitProject: slug)
                    showToast(.success, "已归入「\(chat.displayTitle)」", duration: 2.5)
                } else {
                    showToast(.failure, res.error ?? "归入对话失败")
                }
            } catch {
                showToast(.failure, "归入失败: \(error.localizedDescription)")
            }
        }
    }

    func unbindChatFromProject(_ chat: ProjectChatItem) {
        let slug = effectiveSelectedProject?.slug
        Task { @MainActor in
            isBusy = true
            defer { isBusy = false }
            do {
                let res = try await api.performAction([
                    "op": "bind_conv",
                    "conv_id": chat.convId,
                    "slug": ""
                ])
                if res.ok {
                    if renamingChatId == chat.convId {
                        renamingChatId = nil
                    }
                    await refreshState(force: true, explicitProject: slug)
                    showToast(.info, "已从本项目移出对话", duration: 2.2)
                } else {
                    showToast(.failure, res.error ?? "移出对话失败")
                }
            } catch {
                showToast(.failure, "移出失败: \(error.localizedDescription)")
            }
        }
    }

    func beginRenameChat(_ chat: ProjectChatItem) {
        renamingChatId = chat.convId
        renamingChatTitle = chat.displayTitle
        onRequestKeyWindow?()
    }

    func commitRenameChat() {
        guard let convId = renamingChatId else { return }
        let title = renamingChatTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !title.isEmpty else {
            renamingChatId = nil
            return
        }
        let slug = effectiveSelectedProject?.slug
        Task { @MainActor in
            isBusy = true
            defer { isBusy = false }
            do {
                let res = try await api.performAction([
                    "op": "rename_conv",
                    "conv_id": convId,
                    "title": title
                ])
                if res.ok {
                    renamingChatId = nil
                    renamingChatTitle = ""
                    onResignKeyRequested?()
                    await refreshState(force: true, explicitProject: slug)
                } else {
                    showToast(.failure, res.error ?? "重命名失败")
                }
            } catch {
                showToast(.failure, "重命名失败: \(error.localizedDescription)")
            }
        }
    }

    func copyConversationId(_ convId: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(convId, forType: .string)
        showToast(.info, "已复制对话 ID: \(convId)", duration: 2.0)
    }

    func syncCatalogFromAX(_ items: [SidebarConvItem]) {
        let payloadItems: [[String: String]] = items.compactMap { item in
            guard item.convId.hasPrefix("c_") else { return nil }
            let cleanTitle = extractCleanSidebarTitle(title: item.title, description: item.description)
            guard !cleanTitle.isEmpty else { return nil }
            return ["conv_id": item.convId, "title": cleanTitle]
        }
        guard !payloadItems.isEmpty else { return }

        let sig = payloadItems.prefix(40).map { "\($0["conv_id"] ?? "")=\($0["title"] ?? "")" }.joined(separator: "|")
        if sig == lastSyncedCatalogSignature && Date().timeIntervalSince(lastCatalogSyncAt) < 60.0 {
            return
        }
        guard Date().timeIntervalSince(lastCatalogSyncAt) >= 12.0 || lastSyncedCatalogSignature.isEmpty else {
            return
        }
        lastSyncedCatalogSignature = sig
        lastCatalogSyncAt = Date()

        Task { @MainActor in
            _ = try? await api.performAction([
                "op": "sync_catalog",
                "items": payloadItems
            ], timeout: 8)
        }
    }

    private func openGeminiURL(_ url: URL) {
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = true
        NSWorkspace.shared.open(url, configuration: cfg, completionHandler: nil)
    }

    // MARK: - Project CRUD & Tools

    func linkDirectory(_ path: String) {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        Task { @MainActor in
            isBusy = true
            defer { isBusy = false }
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
                        pendingLockedSlug = linkedSlug
                        _ = try? await api.performAction([
                            "op": "select_sidebar_project",
                            "slug": linkedSlug,
                            "sync_active": true
                        ])
                    }
                    isProjectPickerOpen = false
                    await refreshState(force: true, explicitProject: linkedSlug)
                    showToast(.success, "已关联并锁定「\(linkedSlug)」", duration: 3.5)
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
            isBusy = true
            defer { isBusy = false }
            do {
                let res = try await api.performAction([
                    "op": "create",
                    "slug": slug,
                    "description": desc,
                    "sync_active": true
                ])
                if res.ok {
                    let createdSlug = (res.slug?.isEmpty == false) ? res.slug! : slug
                    pendingLockedSlug = createdSlug
                    _ = try? await api.performAction([
                        "op": "select_sidebar_project",
                        "slug": createdSlug,
                        "sync_active": true
                    ])
                    newProjectSlug = ""
                    newProjectDescription = ""
                    isCreatingProject = false
                    isProjectPickerOpen = false
                    onResignKeyRequested?()
                    await refreshState(force: true, explicitProject: createdSlug)
                    showToast(.success, "已新建并锁定「\(createdSlug)」", duration: 3.5)
                } else {
                    showToast(.failure, res.error ?? "新建项目失败")
                }
            } catch {
                showToast(.failure, "新建失败: \(error.localizedDescription)")
            }
        }
    }

    func scanProjects() {
        Task { @MainActor in
            isBusy = true
            defer { isBusy = false }
            do {
                let res = try await api.performAction(["op": "scan", "path": ""], timeout: 20)
                if res.ok {
                    await refreshState(force: true)
                    let msg = res.count.map { "扫描完成，共 \($0) 个项目" } ?? "项目扫描完成"
                    showToast(.success, msg, duration: 3.0)
                } else {
                    showToast(.failure, res.error ?? "扫描失败")
                }
            } catch {
                showToast(.failure, "扫描失败: \(error.localizedDescription)")
            }
        }
    }

    func togglePin(_ item: ProjectItem) {
        Task { @MainActor in
            do {
                let res = try await api.performAction([
                    "op": "pin",
                    "slug": item.slug,
                    "pinned": !item.pinned
                ])
                if res.ok {
                    await refreshState(force: true)
                } else {
                    showToast(.failure, res.error ?? "置顶操作失败")
                }
            } catch {
                showToast(.failure, "置顶失败: \(error.localizedDescription)")
            }
        }
    }

    func archiveProject(_ item: ProjectItem) {
        Task { @MainActor in
            do {
                let res = try await api.performAction([
                    "op": "archive",
                    "slug": item.slug,
                    "archived": !item.archived
                ])
                if res.ok {
                    await refreshState(force: true)
                    showToast(.info, "已归档「\(item.slug)」", duration: 2.5)
                } else {
                    showToast(.failure, res.error ?? "归档失败")
                }
            } catch {
                showToast(.failure, "归档失败: \(error.localizedDescription)")
            }
        }
    }

    func verifySelectedProject() {
        guard let slug = effectiveSelectedProject?.slug, !slug.isEmpty else { return }
        verifyProjectSlug(slug)
    }

    func verifyProject(_ item: ProjectItem) {
        verifyProjectSlug(item.slug)
    }

    private func verifyProjectSlug(_ slug: String) {
        guard verifyingSlug == nil else { return }
        verifyingSlug = slug
        Task { @MainActor in
            defer { verifyingSlug = nil }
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
                    showToast(.success, "PASS · \(slug)\(kindLabel)\(timing)\(summary.isEmpty ? "" : " — \(summary)")", duration: 6.0)
                } else {
                    let rc = res.exitCode.map { " exit=\($0)" } ?? ""
                    showToast(.failure, "FAIL · \(slug)\(rc)\(summary.isEmpty ? "" : " — \(summary)")", duration: 7.0)
                }
                await refreshState(force: true)
            } catch {
                showToast(.failure, "自检请求失败: \(error.localizedDescription)", duration: 6.0)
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

    // MARK: - Todos

    func addTodo() {
        let content = newTodoText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !content.isEmpty, let slug = effectiveSelectedProject?.slug, !slug.isEmpty else { return }
        Task { @MainActor in
            isBusy = true
            defer { isBusy = false }
            do {
                let res = try await api.performAction([
                    "op": "todo_add",
                    "slug": slug,
                    "content": content
                ])
                if res.ok {
                    newTodoText = ""
                    await refreshState(force: true, explicitProject: slug)
                } else {
                    showToast(.failure, res.error ?? "添加 Todo 失败")
                }
            } catch {
                showToast(.failure, "添加失败: \(error.localizedDescription)")
            }
        }
    }

    func completeTodo(_ todo: TodoItem) {
        guard let slug = effectiveSelectedProject?.slug, !slug.isEmpty else { return }
        Task { @MainActor in
            do {
                let res = try await api.performAction([
                    "op": "todo_done",
                    "slug": slug,
                    "target": todo.id
                ])
                if res.ok {
                    await refreshState(force: true, explicitProject: slug)
                } else {
                    showToast(.failure, res.error ?? "完成 Todo 失败")
                }
            } catch {
                showToast(.failure, "操作失败: \(error.localizedDescription)")
            }
        }
    }

    func removeTodo(_ todo: TodoItem) {
        guard let slug = effectiveSelectedProject?.slug, !slug.isEmpty else { return }
        Task { @MainActor in
            do {
                let res = try await api.performAction([
                    "op": "todo_remove",
                    "slug": slug,
                    "target": todo.id
                ])
                if res.ok {
                    await refreshState(force: true, explicitProject: slug)
                } else {
                    showToast(.failure, res.error ?? "删除 Todo 失败")
                }
            } catch {
                showToast(.failure, "操作失败: \(error.localizedDescription)")
            }
        }
    }
}

// MARK: - SwiftUI Native macOS Sidebar Views

struct VisualEffectBackground: NSViewRepresentable {
    let material: NSVisualEffectView.Material
    let cornerRadius: CGFloat

    func makeNSView(context: Context) -> NSVisualEffectView {
        let v = NSVisualEffectView()
        v.material = material
        v.blendingMode = .behindWindow
        v.state = .active
        v.wantsLayer = true
        v.layer?.cornerRadius = cornerRadius
        v.layer?.masksToBounds = true
        return v
    }

    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {
        nsView.material = material
        nsView.state = .active
        nsView.layer?.cornerRadius = cornerRadius
    }
}

struct OverlayRootView: View {
    @ObservedObject var vm: OverlayViewModel

    var body: some View {
        Group {
            if vm.isSidebarVisible {
                ExpandedProjectSidebarView(vm: vm)
            } else {
                CollapsedSidebarPillView(vm: vm)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// Collapsed 148x26 top-left pill so user can peek at Gemini's original native sidebar and restore in 1 click.
struct CollapsedSidebarPillView: View {
    @ObservedObject var vm: OverlayViewModel
    @State private var isHovered: Bool = false

    var body: some View {
        Button {
            vm.isSidebarVisible = true
        } label: {
            ZStack {
                VisualEffectBackground(material: .sidebar, cornerRadius: 13)

                HStack(spacing: 4) {
                    Image(systemName: vm.effectiveSelectedProject != nil ? "folder.fill" : "folder")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(vm.isGatewayOnline ? Color.accentColor : Color.orange)

                    Text(vm.effectiveSelectedProject?.slug ?? (vm.isGatewayOnline ? "选择项目" : "未连接"))
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                        .truncationMode(.tail)

                    Spacer(minLength: 2)

                    Image(systemName: "chevron.right")
                        .font(.system(size: 8.5, weight: .bold))
                        .foregroundStyle(.secondary)
                }
                .padding(.horizontal, 8)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(isHovered ? Color.primary.opacity(0.06) : Color.clear)
            }
            .clipShape(RoundedRectangle(cornerRadius: 13, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 13, style: .continuous)
                    .strokeBorder(Color.primary.opacity(0.14), lineWidth: 0.5)
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { isHovered = $0 }
        .help(vm.collapsedPillTooltip)
    }
}

/// Persistent Project-Bound Left Sidebar docked seamlessly over Gemini.app's left sidebar.
struct ExpandedProjectSidebarView: View {
    @ObservedObject var vm: OverlayViewModel

    var body: some View {
        ZStack {
            VisualEffectBackground(material: .sidebar, cornerRadius: 12)

            VStack(spacing: 0) {
                // Top Header
                SidebarTopHeader(vm: vm)

                Divider().opacity(0.35)

                // Toast Notification Banner
                if let toast = vm.toast {
                    ToastBannerView(toast: toast) {
                        vm.toast = nil
                    }
                    .padding(.horizontal, 8)
                    .padding(.top, 6)
                }

                // Section 1: Locked Project Selector (stays fixed when switching chats)
                LockedProjectSelectorSection(vm: vm)

                Divider().opacity(0.35)

                // Section 2: Project-Scoped Chat List (always visible when a project is selected)
                ProjectChatsSection(vm: vm)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)

                Divider().opacity(0.35)

                // Section 3: Collapsible Todo Drawer + Compact Footer Bar
                SidebarBottomSection(vm: vm)
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.14), lineWidth: 0.5)
        )
    }
}

// MARK: - Top Header

struct SidebarTopHeader: View {
    @ObservedObject var vm: OverlayViewModel

    var body: some View {
        HStack(spacing: 4) {
            Image(systemName: "folder.fill")
                .font(.system(size: 10.5, weight: .semibold))
                .foregroundStyle(vm.isGatewayOnline ? Color.accentColor : Color.orange)

            Text("项目工作区")
                .font(.system(size: 11.5, weight: .semibold))
                .foregroundStyle(.primary)
                .lineLimit(1)
                .layoutPriority(1)

            Button {
                Task { await vm.refreshState(force: true) }
            } label: {
                if vm.isBusy {
                    ProgressView()
                        .controlSize(.mini)
                        .scaleEffect(0.6)
                        .frame(width: 16, height: 16)
                } else {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 9.5, weight: .medium))
                        .foregroundStyle(.secondary)
                        .frame(width: 16, height: 16)
                        .contentShape(Rectangle())
                }
            }
            .buttonStyle(.plain)
            .help("刷新项目与对话列表")

            Spacer(minLength: 2)

            Button {
                vm.isSidebarVisible = false
            } label: {
                HStack(spacing: 2) {
                    Image(systemName: "chevron.left")
                        .font(.system(size: 7.5, weight: .bold))
                    Text("原生")
                        .font(.system(size: 10, weight: .medium))
                        .lineLimit(1)
                }
                .fixedSize(horizontal: true, vertical: false)
                .foregroundStyle(.secondary)
                .padding(.horizontal, 5.5)
                .padding(.vertical, 2.5)
                .background(Color.primary.opacity(0.07), in: Capsule())
            }
            .buttonStyle(.plain)
            .help("折叠为小胶囊，查看 Gemini 原生侧边栏")
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 7)
    }
}

// MARK: - Section 1: Locked Project Selector

struct LockedProjectSelectorSection: View {
    @ObservedObject var vm: OverlayViewModel

    private var pickerVisible: Bool {
        vm.isProjectPickerOpen || vm.effectiveSelectedProject == nil
    }

    var body: some View {
        VStack(spacing: 0) {
            if let proj = vm.effectiveSelectedProject {
                // Locked Project Summary Card (crisp down to 176px-206px width)
                VStack(alignment: .leading, spacing: 4.5) {
                    HStack(spacing: 4) {
                        Button {
                            vm.isProjectPickerOpen.toggle()
                        } label: {
                            HStack(spacing: 4) {
                                Image(systemName: "folder.fill")
                                    .font(.system(size: 10, weight: .semibold))
                                    .foregroundStyle(Color.accentColor)
                                Text(proj.slug)
                                    .font(.system(size: 12, weight: .bold))
                                    .foregroundStyle(.primary)
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                Spacer(minLength: 2)
                            }
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .help("已锁定项目目录：\(proj.rootPath)")

                        Button {
                            vm.isProjectPickerOpen.toggle()
                        } label: {
                            HStack(spacing: 2) {
                                Text(vm.isProjectPickerOpen ? "收起" : "切换")
                                    .font(.system(size: 10, weight: .medium))
                                    .lineLimit(1)
                                Image(systemName: vm.isProjectPickerOpen ? "chevron.up" : "chevron.down")
                                    .font(.system(size: 7.5, weight: .bold))
                            }
                            .fixedSize(horizontal: true, vertical: false)
                            .foregroundStyle(vm.isProjectPickerOpen ? Color.accentColor : Color.secondary)
                            .padding(.horizontal, 5.5)
                            .padding(.vertical, 2)
                            .background(
                                (vm.isProjectPickerOpen ? Color.accentColor.opacity(0.14) : Color.primary.opacity(0.07)),
                                in: Capsule()
                            )
                        }
                        .buttonStyle(.plain)
                    }

                    // Metadata badges row (git branch + stack + todos) cleanly truncated at narrow widths
                    if !proj.gitBranch.isEmpty || !proj.stack.isEmpty || vm.openTodos.count > 0 {
                        HStack(spacing: 4) {
                            if !proj.gitBranch.isEmpty {
                                HStack(spacing: 2) {
                                    Image(systemName: "arrow.triangle.branch")
                                        .font(.system(size: 8, weight: .medium))
                                    Text(proj.gitBranch)
                                        .font(.system(size: 9, weight: .medium, design: .monospaced))
                                        .lineLimit(1)
                                        .truncationMode(.tail)
                                }
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1.5)
                                .background(Color.primary.opacity(0.08), in: Capsule())
                                .foregroundStyle(.secondary)
                            }

                            if !proj.stack.isEmpty {
                                Text(proj.stack)
                                    .font(.system(size: 9, weight: .medium))
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 1.5)
                                    .background(Color.accentColor.opacity(0.12), in: Capsule())
                                    .foregroundStyle(Color.accentColor)
                            }

                            if vm.openTodos.count > 0 {
                                Button {
                                    vm.isTodosExpanded.toggle()
                                } label: {
                                    Text("\(vm.openTodos.count) todo")
                                        .font(.system(size: 8.5, weight: .semibold, design: .rounded))
                                        .lineLimit(1)
                                        .fixedSize(horizontal: true, vertical: false)
                                        .padding(.horizontal, 4.5)
                                        .padding(.vertical, 1.5)
                                        .background(Color.orange.opacity(0.16), in: Capsule())
                                        .foregroundStyle(Color.orange)
                                }
                                .buttonStyle(.plain)
                            }

                            Spacer(minLength: 0)
                        }
                    }
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 7)
                .background(Color.primary.opacity(0.035))
            } else {
                HStack(spacing: 5) {
                    Image(systemName: vm.isGatewayOnline ? "folder.badge.questionmark" : "bolt.slash")
                        .font(.system(size: 10.5))
                        .foregroundStyle(vm.isGatewayOnline ? Color.accentColor : Color.orange)
                    Text(vm.isGatewayOnline ? "选择锁定项目" : "连接网关中…")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Spacer(minLength: 2)
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 7)
                .background(Color.primary.opacity(0.035))
            }

            // Expandable Project List Picker
            if pickerVisible {
                VStack(spacing: 6) {
                    // Search box
                    HStack(spacing: 5) {
                        Image(systemName: "magnifyingglass")
                            .font(.system(size: 10))
                            .foregroundStyle(.secondary)
                        TextField("搜索项目 / 路径 / 技术栈…", text: $vm.projectSearchText)
                            .textFieldStyle(.plain)
                            .font(.system(size: 11))
                            .onTapGesture { vm.onRequestKeyWindow?() }
                        if !vm.projectSearchText.isEmpty {
                            Button {
                                vm.projectSearchText = ""
                            } label: {
                                Image(systemName: "xmark.circle.fill")
                                    .font(.system(size: 10))
                                    .foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                    .padding(.horizontal, 7)
                    .padding(.vertical, 4)
                    .background(Color.primary.opacity(0.065), in: RoundedRectangle(cornerRadius: 7, style: .continuous))

                    // Inline Create Project Form
                    if vm.isCreatingProject {
                        VStack(spacing: 5) {
                            HStack(spacing: 4) {
                                TextField("项目 slug (如 my-app)", text: $vm.newProjectSlug)
                                    .textFieldStyle(.plain)
                                    .font(.system(size: 11))
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 4)
                                    .background(Color.primary.opacity(0.06), in: RoundedRectangle(cornerRadius: 6))
                                    .onTapGesture { vm.onRequestKeyWindow?() }
                                    .onSubmit { vm.createProject() }
                                Button("创建") {
                                    vm.createProject()
                                }
                                .font(.system(size: 10, weight: .semibold))
                                .buttonStyle(.borderedProminent)
                                .controlSize(.mini)
                                .disabled(vm.newProjectSlug.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                                Button {
                                    vm.isCreatingProject = false
                                } label: {
                                    Image(systemName: "xmark")
                                        .font(.system(size: 9, weight: .bold))
                                        .foregroundStyle(.secondary)
                                }
                                .buttonStyle(.plain)
                            }
                            TextField("简短描述（可选）", text: $vm.newProjectDescription)
                                .textFieldStyle(.plain)
                                .font(.system(size: 10.5))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 3.5)
                                .background(Color.primary.opacity(0.05), in: RoundedRectangle(cornerRadius: 6))
                                .onTapGesture { vm.onRequestKeyWindow?() }
                                .onSubmit { vm.createProject() }
                        }
                        .padding(6)
                        .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                    }

                    // Scrollable compact project rows
                    ScrollView {
                        LazyVStack(spacing: 2) {
                            let items = vm.filteredSortedProjects
                            if items.isEmpty {
                                Text(vm.isGatewayOnline
                                    ? (vm.projectSearchText.isEmpty ? "暂无项目，点击下方关联或扫描" : "无匹配项目")
                                    : "网关未连接")
                                    .font(.system(size: 10.5))
                                    .foregroundStyle(.secondary)
                                    .frame(maxWidth: .infinity)
                                    .padding(.vertical, 16)
                            } else {
                                ForEach(items) { item in
                                    CompactProjectRowView(
                                        item: item,
                                        isSelected: vm.selectedSlug == item.slug,
                                        isVerifying: vm.verifyingSlug == item.slug,
                                        onSelect: { vm.selectSidebarProject(item.slug, closePicker: true) },
                                        onTogglePin: { vm.togglePin(item) },
                                        onVerify: { vm.verifyProject(item) },
                                        onReveal: { vm.revealInFinder(item.rootPath) },
                                        onArchive: { vm.archiveProject(item) }
                                    )
                                }
                            }
                        }
                    }
                    .frame(maxHeight: vm.effectiveSelectedProject == nil ? 260 : 196)

                    // Action row: 关联 | 新建 | 扫描 (fits crisply down to 176px)
                    HStack(spacing: 4) {
                        compactActionChip(title: "关联", icon: "folder.badge.plus") {
                            vm.onRequestDirectoryPicker?()
                        }
                        .help("关联已有本地项目目录")
                        compactActionChip(title: "新建", icon: "plus") {
                            vm.isCreatingProject.toggle()
                            if vm.isCreatingProject {
                                vm.onRequestKeyWindow?()
                            }
                        }
                        .help("创建新项目")
                        compactActionChip(title: "扫描", icon: "arrow.clockwise") {
                            vm.scanProjects()
                        }
                        .help("自动扫描项目目录")
                    }
                }
                .padding(.horizontal, 7)
                .padding(.top, 6)
                .padding(.bottom, 7)
                .background(Color.primary.opacity(0.02))
            }
        }
    }

    @ViewBuilder
    private func compactActionChip(title: String, icon: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 2.5) {
                Image(systemName: icon)
                    .font(.system(size: 9, weight: .semibold))
                Text(title)
                    .font(.system(size: 9.5, weight: .medium))
                    .lineLimit(1)
            }
            .fixedSize(horizontal: true, vertical: false)
            .frame(maxWidth: .infinity)
            .padding(.horizontal, 4)
            .padding(.vertical, 4)
            .background(Color.primary.opacity(0.075), in: RoundedRectangle(cornerRadius: 6, style: .continuous))
            .foregroundStyle(.primary)
        }
        .buttonStyle(.plain)
    }
}

struct CompactProjectRowView: View {
    let item: ProjectItem
    let isSelected: Bool
    let isVerifying: Bool
    let onSelect: () -> Void
    let onTogglePin: () -> Void
    let onVerify: () -> Void
    let onReveal: () -> Void
    let onArchive: () -> Void

    @State private var isHovered: Bool = false

    var body: some View {
        HStack(spacing: 6) {
            Button(action: onSelect) {
                HStack(spacing: 6) {
                    Image(systemName: isSelected ? "checkmark.circle.fill" : (item.pinned ? "pin.fill" : "folder.fill"))
                        .font(.system(size: 10.5))
                        .foregroundStyle(isSelected ? Color.accentColor : (item.pinned ? Color.orange : Color.secondary))
                        .frame(width: 14)

                    VStack(alignment: .leading, spacing: 1) {
                        HStack(spacing: 4) {
                            Text(item.slug)
                                .font(.system(size: 11.5, weight: isSelected ? .bold : .medium))
                                .foregroundStyle(.primary)
                                .lineLimit(1)
                                .truncationMode(.tail)

                            if !item.stack.isEmpty {
                                Text(item.stack)
                                    .font(.system(size: 8.5, weight: .medium))
                                    .foregroundStyle(.secondary)
                                    .lineLimit(1)
                            }
                        }

                        if !item.rootPath.isEmpty {
                            Text(abbreviateHomePath(item.rootPath))
                                .font(.system(size: 9, design: .monospaced))
                                .foregroundStyle(.tertiary)
                                .lineLimit(1)
                                .truncationMode(.middle)
                        }
                    }

                    Spacer(minLength: 2)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if isHovered || item.pinned {
                Button(action: onTogglePin) {
                    Image(systemName: item.pinned ? "pin.fill" : "pin")
                        .font(.system(size: 9.5))
                        .foregroundStyle(item.pinned ? Color.orange : Color.secondary)
                        .frame(width: 18, height: 18)
                }
                .buttonStyle(.plain)
                .help(item.pinned ? "取消置顶" : "置顶项目")
            }
        }
        .padding(.horizontal, 6)
        .padding(.vertical, 5)
        .background(
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .fill(isSelected ? Color.accentColor.opacity(0.14) : (isHovered ? Color.primary.opacity(0.065) : Color.clear))
        )
        .onHover { isHovered = $0 }
        .contextMenu {
            Button(isSelected ? "已锁定此项目" : "锁定到此项目", action: onSelect)
            Button(item.pinned ? "取消置顶" : "置顶项目", action: onTogglePin)
            Button("运行项目自检", action: onVerify)
            Button("在 Finder 中显示", action: onReveal)
            Divider()
            Button("归档项目", action: onArchive)
        }
    }
}

// MARK: - Section 2: Project-Scoped Chat List

struct ProjectChatsSection: View {
    @ObservedObject var vm: OverlayViewModel

    var body: some View {
        VStack(spacing: 0) {
            if let proj = vm.effectiveSelectedProject {
                // Prominent full-width "+ 新建对话" CTA (concise so it never clips even at 176px)
                Button {
                    vm.startNewChatInSelectedProject()
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: "plus")
                            .font(.system(size: 10.5, weight: .bold))
                        Text("新建对话")
                            .font(.system(size: 11.5, weight: .semibold))
                            .lineLimit(1)
                    }
                    .foregroundStyle(.white)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 6)
                    .background(Color.accentColor, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
                .buttonStyle(.plain)
                .padding(.horizontal, 7)
                .padding(.top, 7)
                .padding(.bottom, 6)
                .help("预绑定新对话到「\(proj.slug)」并在 Gemini 中开启新对话")

                // Header row: "对话 (N)" + "+ 归入"
                HStack(spacing: 4) {
                    Text("对话 (\(vm.state.projectChats.count))")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)

                    Spacer(minLength: 4)

                    Button {
                        vm.isAttachChatOpen.toggle()
                        if vm.isAttachChatOpen {
                            vm.onRequestKeyWindow?()
                        }
                    } label: {
                        HStack(spacing: 2) {
                            Image(systemName: vm.isAttachChatOpen ? "xmark" : "plus")
                                .font(.system(size: 8, weight: .bold))
                            Text(vm.isAttachChatOpen ? "关闭" : "归入")
                                .font(.system(size: 10, weight: .medium))
                                .lineLimit(1)
                        }
                        .fixedSize(horizontal: true, vertical: false)
                        .foregroundStyle(vm.isAttachChatOpen ? Color.accentColor : Color.secondary)
                        .padding(.horizontal, 5.5)
                        .padding(.vertical, 2.5)
                        .background(
                            (vm.isAttachChatOpen ? Color.accentColor.opacity(0.14) : Color.primary.opacity(0.065)),
                            in: Capsule()
                        )
                    }
                    .buttonStyle(.plain)
                    .help("将已有历史对话归入「\(proj.slug)」")
                }
                .padding(.horizontal, 8)
                .padding(.bottom, 5)

                // Inline searchable picker of available_chats
                if vm.isAttachChatOpen {
                    AttachChatPickerView(vm: vm)
                        .padding(.horizontal, 8)
                        .padding(.bottom, 6)
                }

                // Optional inline rename bar for a selected chat
                if vm.renamingChatId != nil {
                    HStack(spacing: 4) {
                        TextField("输入新标题…", text: $vm.renamingChatTitle)
                            .textFieldStyle(.plain)
                            .font(.system(size: 11))
                            .padding(.horizontal, 6)
                            .padding(.vertical, 4)
                            .background(Color.primary.opacity(0.065), in: RoundedRectangle(cornerRadius: 6))
                            .onTapGesture { vm.onRequestKeyWindow?() }
                            .onSubmit { vm.commitRenameChat() }
                        Button("保存") {
                            vm.commitRenameChat()
                        }
                        .font(.system(size: 10, weight: .semibold))
                        .buttonStyle(.borderedProminent)
                        .controlSize(.mini)
                        Button {
                            vm.renamingChatId = nil
                            vm.onResignKeyRequested?()
                        } label: {
                            Image(systemName: "xmark")
                                .font(.system(size: 9, weight: .bold))
                                .foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                    }
                    .padding(.horizontal, 8)
                    .padding(.bottom, 6)
                }

                // Scrollable list of project_chats
                ScrollView {
                    LazyVStack(spacing: 2) {
                        if vm.state.projectChats.isEmpty {
                            VStack(spacing: 6) {
                                Image(systemName: "bubble.left.and.bubble.right")
                                    .font(.system(size: 18))
                                    .foregroundStyle(.tertiary)
                                Text("本项目暂无对话")
                                    .font(.system(size: 11, weight: .medium))
                                    .foregroundStyle(.secondary)
                                Text("点击上方新建对话，或「+ 归入」导入历史记录")
                                    .font(.system(size: 10))
                                    .foregroundStyle(.tertiary)
                                    .multilineTextAlignment(.center)
                                    .padding(.horizontal, 6)
                            }
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 24)
                        } else {
                            ForEach(vm.state.projectChats) { chat in
                                ProjectChatRowView(
                                    chat: chat,
                                    isActive: !vm.activeConvId.isEmpty && chat.convId == vm.activeConvId,
                                    onOpen: { vm.openProjectChat(chat) },
                                    onUnbind: { vm.unbindChatFromProject(chat) },
                                    onRename: { vm.beginRenameChat(chat) },
                                    onCopyId: { vm.copyConversationId(chat.convId) }
                                )
                            }
                        }
                    }
                    .padding(.horizontal, 5)
                    .padding(.bottom, 8)
                }
            } else {
                VStack(spacing: 6) {
                    Image(systemName: "arrow.up.circle")
                        .font(.system(size: 18))
                        .foregroundStyle(.tertiary)
                    Text("请先在上方锁定一个项目")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
    }
}

struct AttachChatPickerView: View {
    @ObservedObject var vm: OverlayViewModel

    var body: some View {
        VStack(spacing: 5) {
            HStack(spacing: 5) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 10))
                    .foregroundStyle(.secondary)
                TextField("搜索历史对话标题或 ID…", text: $vm.attachChatSearchText)
                    .textFieldStyle(.plain)
                    .font(.system(size: 10.5))
                    .onTapGesture { vm.onRequestKeyWindow?() }
                if !vm.attachChatSearchText.isEmpty {
                    Button {
                        vm.attachChatSearchText = ""
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .font(.system(size: 10))
                            .foregroundStyle(.secondary)
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.horizontal, 6)
            .padding(.vertical, 4)
            .background(Color.primary.opacity(0.065), in: RoundedRectangle(cornerRadius: 6, style: .continuous))

            let candidates = vm.attachableCatalogChats
            if candidates.isEmpty {
                Text(vm.attachChatSearchText.isEmpty
                    ? "暂无可归入的对话（在 Gemini 中打开对话列表后自动同步）"
                    : "无匹配的历史对话")
                    .font(.system(size: 10))
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
            } else {
                ScrollView {
                    LazyVStack(spacing: 2) {
                        ForEach(candidates) { chat in
                            AttachChatRowView(chat: chat) {
                                vm.attachChatToSelectedProject(chat)
                            }
                        }
                    }
                }
                .frame(maxHeight: 155)
            }
        }
        .padding(6)
        .background(Color.primary.opacity(0.045), in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.10), lineWidth: 0.5)
        )
    }
}

struct AttachChatRowView: View {
    let chat: CatalogChatItem
    let onAttach: () -> Void
    @State private var isHovered: Bool = false

    var body: some View {
        Button(action: onAttach) {
            HStack(spacing: 5) {
                Image(systemName: "plus.circle")
                    .font(.system(size: 10.5))
                    .foregroundStyle(isHovered ? Color.accentColor : Color.secondary)

                VStack(alignment: .leading, spacing: 1) {
                    Text(chat.displayTitle)
                        .font(.system(size: 10.5, weight: .medium))
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                        .truncationMode(.tail)

                    HStack(spacing: 4) {
                        if let bound = chat.boundProject, !bound.isEmpty {
                            Text("原属 \(bound)")
                                .font(.system(size: 8.5, weight: .medium))
                                .foregroundStyle(.orange)
                                .lineLimit(1)
                        }
                        let ts = formatRelativeChatTime(chat.updatedEpoch)
                        if !ts.isEmpty {
                            Text(ts)
                                .font(.system(size: 8.5, design: .monospaced))
                                .foregroundStyle(.tertiary)
                        }
                    }
                }

                Spacer(minLength: 2)
            }
            .padding(.horizontal, 5)
            .padding(.vertical, 4)
            .background(
                RoundedRectangle(cornerRadius: 6, style: .continuous)
                    .fill(isHovered ? Color.accentColor.opacity(0.12) : Color.clear)
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { isHovered = $0 }
    }
}

struct ProjectChatRowView: View {
    let chat: ProjectChatItem
    let isActive: Bool
    let onOpen: () -> Void
    let onUnbind: () -> Void
    let onRename: () -> Void
    let onCopyId: () -> Void

    @State private var isHovered: Bool = false

    var body: some View {
        HStack(spacing: 5) {
            Button(action: onOpen) {
                HStack(alignment: .top, spacing: 5) {
                    Image(systemName: chat.isAgentChat == true ? "sparkles" : (isActive ? "bubble.left.fill" : "bubble.left"))
                        .font(.system(size: 10))
                        .foregroundStyle(isActive ? Color.accentColor : Color.secondary)
                        .padding(.top, 2)
                        .frame(width: 12)

                    Text(chat.displayTitle)
                        .font(.system(size: 11, weight: isActive ? .semibold : .regular))
                        .foregroundStyle(isActive ? Color.primary : Color.primary.opacity(0.92))
                        .lineLimit(2)
                        .truncationMode(.tail)
                        .multilineTextAlignment(.leading)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            // Trailing: relative time at rest, crisp x unbind button on hover
            if isHovered {
                Button(action: onUnbind) {
                    Image(systemName: "xmark")
                        .font(.system(size: 8, weight: .bold))
                        .foregroundStyle(.secondary)
                        .frame(width: 16, height: 16)
                        .background(Color.primary.opacity(0.08), in: Circle())
                }
                .buttonStyle(.plain)
                .help("从本项目移出（不删除 Gemini 对话）")
            } else {
                let timeLabel = formatRelativeChatTime(chat.updatedEpoch)
                if !timeLabel.isEmpty {
                    Text(timeLabel)
                        .font(.system(size: 9, design: .monospaced))
                        .foregroundStyle(.tertiary)
                        .lineLimit(1)
                        .fixedSize(horizontal: true, vertical: false)
                }
            }
        }
        .padding(.horizontal, 6)
        .padding(.vertical, 5.5)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(isActive
                    ? Color.accentColor.opacity(0.16)
                    : (isHovered ? Color.primary.opacity(0.065) : Color.clear))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(isActive ? Color.accentColor.opacity(0.28) : Color.clear, lineWidth: 0.75)
        )
        .onHover { isHovered = $0 }
        .contextMenu {
            Button("在 Gemini 中打开", action: onOpen)
            Button("重命名显示标题…", action: onRename)
            Button("复制对话 ID", action: onCopyId)
            Divider()
            Button("从本项目移出", action: onUnbind)
        }
    }
}

// MARK: - Section 3: Collapsible Todo Drawer & Footer Bar

struct SidebarBottomSection: View {
    @ObservedObject var vm: OverlayViewModel

    var body: some View {
        VStack(spacing: 0) {
            // Collapsible Todo (N) Header
            Button {
                vm.isTodosExpanded.toggle()
                if vm.isTodosExpanded {
                    vm.onRequestKeyWindow?()
                }
            } label: {
                HStack(spacing: 5) {
                    Image(systemName: "checklist")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(vm.openTodos.isEmpty ? Color.secondary : Color.accentColor)
                    Text("Todo")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(.primary)
                    Text("(\(vm.openTodos.count))")
                        .font(.system(size: 10.5, weight: .semibold, design: .rounded))
                        .foregroundStyle(vm.openTodos.isEmpty ? Color.secondary : Color.accentColor)

                    Spacer()

                    Image(systemName: vm.isTodosExpanded ? "chevron.down" : "chevron.up")
                        .font(.system(size: 9, weight: .bold))
                        .foregroundStyle(.secondary)
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            // Inline Compact Todo Drawer
            if vm.isTodosExpanded {
                VStack(spacing: 5) {
                    if vm.effectiveSelectedProject != nil {
                        HStack(spacing: 5) {
                            Image(systemName: "plus.circle.fill")
                                .font(.system(size: 11))
                                .foregroundStyle(Color.accentColor)
                            TextField("添加 Todo，回车提交…", text: $vm.newTodoText)
                                .textFieldStyle(.plain)
                                .font(.system(size: 11))
                                .onTapGesture { vm.onRequestKeyWindow?() }
                                .onSubmit { vm.addTodo() }
                            if !vm.newTodoText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                                Button("添加") {
                                    vm.addTodo()
                                }
                                .font(.system(size: 10, weight: .semibold))
                                .buttonStyle(.borderedProminent)
                                .controlSize(.mini)
                            }
                        }
                        .padding(.horizontal, 7)
                        .padding(.vertical, 4.5)
                        .background(Color.primary.opacity(0.065), in: RoundedRectangle(cornerRadius: 7, style: .continuous))

                        if vm.openTodos.isEmpty {
                            Text("当前项目没有未完成的 Todo")
                                .font(.system(size: 10))
                                .foregroundStyle(.secondary)
                                .frame(maxWidth: .infinity)
                                .padding(.vertical, 10)
                        } else {
                            ScrollView {
                                LazyVStack(spacing: 3) {
                                    ForEach(vm.openTodos) { todo in
                                        HStack(spacing: 6) {
                                            Button {
                                                vm.completeTodo(todo)
                                            } label: {
                                                Image(systemName: todo.status == "in_progress" ? "clock.circle" : "circle")
                                                    .font(.system(size: 11.5))
                                                    .foregroundStyle(todo.status == "in_progress" ? Color.accentColor : Color.secondary)
                                            }
                                            .buttonStyle(.plain)
                                            .help("标记为已完成")

                                            Text(todo.title)
                                                .font(.system(size: 11))
                                                .foregroundStyle(.primary)
                                                .lineLimit(2)
                                                .frame(maxWidth: .infinity, alignment: .leading)

                                            Button {
                                                vm.removeTodo(todo)
                                            } label: {
                                                Image(systemName: "trash")
                                                    .font(.system(size: 9.5))
                                                    .foregroundStyle(.secondary)
                                                    .frame(width: 16, height: 16)
                                            }
                                            .buttonStyle(.plain)
                                            .help("删除此 Todo")
                                        }
                                        .padding(.horizontal, 6)
                                        .padding(.vertical, 4)
                                        .background(Color.primary.opacity(0.045), in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                                    }
                                }
                            }
                            .frame(maxHeight: 132)
                        }
                    } else {
                        Text("请先锁定一个项目")
                            .font(.system(size: 10))
                            .foregroundStyle(.secondary)
                            .padding(.vertical, 8)
                    }
                }
                .padding(.horizontal, 8)
                .padding(.bottom, 7)
            }

            Divider().opacity(0.3)

            // Compact Footer Bar: 📂 目录 | ✓ 自检 | ↗ 看板 (single row from 176px up to 360px+)
            HStack(spacing: 4) {
                footerButton(
                    icon: "folder",
                    title: "目录",
                    disabled: (vm.effectiveSelectedProject?.rootPath ?? "").isEmpty
                ) {
                    if let path = vm.effectiveSelectedProject?.rootPath {
                        vm.revealInFinder(path)
                    }
                }

                footerVerifyButton()

                footerButton(
                    icon: "arrow.up.right.square",
                    title: "看板",
                    disabled: false
                ) {
                    vm.openDashboard()
                }
            }
            .padding(.horizontal, 6)
            .padding(.vertical, 5.5)
            .background(Color.primary.opacity(0.03))
        }
    }

    @ViewBuilder
    private func footerButton(icon: String, title: String, disabled: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 2.5) {
                Image(systemName: icon)
                    .font(.system(size: 9.5, weight: .medium))
                Text(title)
                    .font(.system(size: 10, weight: .medium))
                    .lineLimit(1)
            }
            .fixedSize(horizontal: true, vertical: false)
            .frame(maxWidth: .infinity)
            .padding(.vertical, 4)
            .background(Color.primary.opacity(0.06), in: RoundedRectangle(cornerRadius: 6, style: .continuous))
            .foregroundStyle(disabled ? Color.secondary.opacity(0.45) : Color.primary)
        }
        .buttonStyle(.plain)
        .disabled(disabled)
    }

    @ViewBuilder
    private func footerVerifyButton() -> some View {
        let disabled = vm.effectiveSelectedProject == nil || vm.verifyingSlug != nil
        Button {
            vm.verifySelectedProject()
        } label: {
            HStack(spacing: 2.5) {
                if vm.verifyingSlug != nil {
                    ProgressView()
                        .controlSize(.mini)
                        .scaleEffect(0.6)
                        .frame(width: 10, height: 10)
                } else {
                    Image(systemName: "checkmark.shield")
                        .font(.system(size: 9.5, weight: .medium))
                }
                Text("自检")
                    .font(.system(size: 10, weight: .medium))
                    .lineLimit(1)
            }
            .fixedSize(horizontal: true, vertical: false)
            .frame(maxWidth: .infinity)
            .padding(.vertical, 4)
            .background(Color.primary.opacity(0.06), in: RoundedRectangle(cornerRadius: 6, style: .continuous))
            .foregroundStyle(disabled ? Color.secondary.opacity(0.45) : Color.primary)
        }
        .buttonStyle(.plain)
        .disabled(disabled)
    }
}

struct ToastBannerView: View {
    let toast: ToastBanner
    let onDismiss: () -> Void

    private var tint: Color {
        switch toast.kind {
        case .success: return .green
        case .failure: return .red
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
        HStack(spacing: 5) {
            Image(systemName: iconName)
                .font(.system(size: 11))
                .foregroundStyle(tint)
            Text(toast.text)
                .font(.system(size: 10.5, weight: .medium))
                .foregroundStyle(.primary)
                .lineLimit(2)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(action: onDismiss) {
                Image(systemName: "xmark")
                    .font(.system(size: 8.5, weight: .bold))
                    .foregroundStyle(.secondary)
            }
            .buttonStyle(.plain)
        }
        .padding(.horizontal, 7)
        .padding(.vertical, 5)
        .background(tint.opacity(0.13), in: RoundedRectangle(cornerRadius: 7, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .strokeBorder(tint.opacity(0.28), lineWidth: 0.75)
        )
    }
}

// MARK: - Borderless Non-Activating NSPanel

final class OverlayPanel: NSPanel {
    var shouldBecomeKeyOnClick: () -> Bool = { false }
    var onEscapePressed: (() -> Void)?

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    override func sendEvent(_ event: NSEvent) {
        if event.type == .leftMouseDown && shouldBecomeKeyOnClick() && !isKeyWindow {
            makeKey()
        }
        super.sendEvent(event)
    }

    override func cancelOperation(_ sender: Any?) {
        onEscapePressed?()
    }
}

// MARK: - App Controller & Window Tracker

@MainActor
final class OverlayAppDelegate: NSObject, NSApplicationDelegate {
    private let viewModel = OverlayViewModel()
    private var panel: OverlayPanel!
    private var statusItem: NSStatusItem?
    private var statusToggleSidebarItem: NSMenuItem?
    private var statusToggleHideItem: NSMenuItem?
    private var statusProjectItem: NSMenuItem?
    private var statusAXItem: NSMenuItem?

    private var pollTimer: Timer?
    private var currentPollInterval: TimeInterval = 0
    private var userManuallyHidden: Bool = false
    private var isShowingOpenPanel: Bool = false

    private var lastGeminiWindowRect: CGRect?
    private var lastNativeSidebarWidth: CGFloat?
    private var lastGeminiCGWindowID: CGWindowID?
    private var cachedRemoteLayout: GeminiSidebarLayout?
    private var cachedRemoteLayoutPID: pid_t = 0
    private var cachedRemoteLayoutAt: Date = .distantPast
    private var lastRemoteLayoutFetchAt: Date = .distantPast
    private var remoteLayoutTask: Task<Void, Never>?
    private var lastWindowTitle: String = ""
    private var titleToConvIdCache: [String: String] = [:]
    private var lastSidebarMissScanAt: [String: Date] = [:]
    private var sidebarScanInFlight: Bool = false
    private let sidebarQueue = DispatchQueue(label: "com.sakura.gemini-project-bar.ax-sidebar", qos: .userInteractive)

    private var globalClickMonitor: Any?
    private var localKeyMonitor: Any?
    private var cancellables = Set<AnyCancellable>()

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        setupPanel()
        setupStatusBarItem()
        setupMonitorsAndNotifications()

        viewModel.onLayoutInvalidated = { [weak self] in
            self?.repositionPanelIfPossible()
            self?.refreshMenuStatusLabels()
        }
        viewModel.onRequestKeyWindow = { [weak self] in
            guard let self else { return }
            self.panel.makeKey()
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
        viewModel.$pendingLockedSlug
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in self?.refreshMenuStatusLabels() }
            .store(in: &cancellables)

        Task { await viewModel.refreshState(force: true) }
        syncWithGemini(forceSidebarRescan: true)
    }

    func applicationWillTerminate(_ notification: Notification) {
        pollTimer?.invalidate()
        remoteLayoutTask?.cancel()
        if let m = globalClickMonitor { NSEvent.removeMonitor(m) }
        if let m = localKeyMonitor { NSEvent.removeMonitor(m) }
    }

    private func setupPanel() {
        let initialRect = NSRect(
            x: 100,
            y: 120,
            width: OverlayConstants.sidebarDefaultWidth,
            height: 600
        )
        let p = OverlayPanel(
            contentRect: initialRect,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.becomesKeyOnlyIfNeeded = true
        p.hidesOnDeactivate = false
        p.backgroundColor = .clear
        p.isOpaque = false
        p.hasShadow = true
        // Dynamically switches between .floating (layer 3 while Gemini is frontmost -> zero click flicker)
        // and .normal (layer 0 ordered above Gemini's CGWindowID when another app activates -> clean split-screen).
        p.level = .normal
        p.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary, .ignoresCycle]
        p.isMovable = false
        p.isReleasedWhenClosed = false

        p.shouldBecomeKeyOnClick = { [weak self] in
            self?.viewModel.hasTextInputVisible ?? false
        }
        p.onEscapePressed = { [weak self] in
            self?.handleEscape()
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
        item.button?.toolTip = "Gemini Project Sidebar"

        let menu = NSMenu()

        let projItem = NSMenuItem(title: "锁定项目: 未选择", action: nil, keyEquivalent: "")
        projItem.isEnabled = false
        menu.addItem(projItem)
        self.statusProjectItem = projItem

        let axItem = NSMenuItem(title: "辅助功能: 检查中…", action: #selector(requestAXPermission), keyEquivalent: "")
        axItem.target = self
        menu.addItem(axItem)
        self.statusAXItem = axItem

        menu.addItem(.separator())

        let toggleSidebar = NSMenuItem(title: "收起为原生边栏模式", action: #selector(toggleSidebarFromMenu), keyEquivalent: "")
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
        let projSlug = viewModel.effectiveSelectedProject?.slug ?? "未选择"
        let chatCount = viewModel.state.projectChats.count
        statusProjectItem?.title = "锁定项目: \(projSlug) (\(chatCount) 对话)"
        let trusted = AXIsProcessTrusted()
        viewModel.axTrusted = trusted
        if trusted {
            statusAXItem?.title = "辅助功能权限: 已授权 (增强高亮)"
            statusAXItem?.isEnabled = false
        } else {
            statusAXItem?.title = "辅助功能权限: 未开启（零权限模式运行中）"
            statusAXItem?.isEnabled = true
        }
        statusToggleSidebarItem?.title = viewModel.isSidebarVisible ? "切换为原生边栏小胶囊" : "展开左侧项目边栏"
        statusToggleHideItem?.title = userManuallyHidden ? "显示项目边栏" : "完全隐藏项目边栏"
    }

    @objc private func requestAXPermission() {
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
        if viewModel.isCreatingProject {
            viewModel.isCreatingProject = false
            return
        }
        if viewModel.renamingChatId != nil {
            viewModel.renamingChatId = nil
            panel.resignKey()
            return
        }
        if viewModel.isAttachChatOpen {
            viewModel.isAttachChatOpen = false
            panel.resignKey()
            return
        }
        if viewModel.isProjectPickerOpen && viewModel.effectiveSelectedProject != nil {
            viewModel.isProjectPickerOpen = false
            panel.resignKey()
            return
        }
        if viewModel.isTodosExpanded {
            viewModel.isTodosExpanded = false
            panel.resignKey()
            return
        }
        panel.resignKey()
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

        // Clicking outside our persistent left sidebar NEVER collapses it and NEVER calls order(.above) while floating:
        // - Only resigns key if user was typing in a sidebar TextField so Gemini receives keystrokes immediately.
        // - If another app (not Gemini) is frontmost, immediately re-syncs so the panel drops back to .normal.
        globalClickMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, !self.isShowingOpenPanel, !self.userManuallyHidden else { return }
                let mouseLoc = NSEvent.mouseLocation
                if !self.panel.frame.contains(mouseLoc), self.panel.isKeyWindow {
                    self.panel.resignKey()
                    let frontBundle = NSWorkspace.shared.frontmostApplication?.bundleIdentifier?.lowercased()
                    if frontBundle != OverlayConstants.geminiBundleIDLower {
                        self.syncWithGemini(forceSidebarRescan: false)
                    }
                }
            }
        }

        // Handle Escape key for dismissing transient inline pickers (never collapses the persistent sidebar).
        localKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            if event.keyCode == 53, let self, self.panel.isKeyWindow {
                self.handleEscape()
                return nil
            }
            return event
        }
    }

    @objc private func handleWorkspaceNotification(_ notification: Notification) {
        var activatedApp: NSRunningApplication? = nil
        if notification.name == NSWorkspace.didActivateApplicationNotification,
           let app = notification.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication {
            activatedApp = app
            let isGemini = app.bundleIdentifier?.lowercased() == OverlayConstants.geminiBundleIDLower
            let isSelf = app.processIdentifier == ProcessInfo.processInfo.processIdentifier
            if !isGemini && !isSelf && !isShowingOpenPanel && panel.isKeyWindow {
                panel.resignKey()
            }
        }
        syncWithGemini(forceSidebarRescan: false, activatedApp: activatedApp)
    }

    private func schedulePoll(interval: TimeInterval) {
        guard abs(currentPollInterval - interval) > 0.01 || pollTimer == nil else { return }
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
        if panel.isVisible {
            panel.resignKey()
            panel.orderOut(nil)
        }
        if panel.level != .normal {
            panel.level = .normal
        }
    }

    /// Non-blocking poll of `GET /api/overlay/gemini_layout?pid=<pid>` when local AX is not trusted.
    /// Updates `cachedRemoteLayout` and immediately applies any width/collapse/title change without waiting for the next timer tick.
    private func triggerRemoteLayoutFetchIfNeeded(pid: pid_t, isFrontmost: Bool) {
        guard pid > 0, remoteLayoutTask == nil else { return }
        let minInterval: TimeInterval = isFrontmost ? 0.105 : 0.45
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
                    let changed = (self.cachedRemoteLayout != layout) || (self.cachedRemoteLayoutPID != pid)
                    self.cachedRemoteLayout = layout
                    self.cachedRemoteLayoutPID = pid
                    self.cachedRemoteLayoutAt = Date()
                    if changed {
                        self.syncWithGemini(forceSidebarRescan: false, skipRemoteLayoutTrigger: true)
                    }
                } else if resp.trusted && !resp.ok {
                    // Gateway has AX trust and explicitly reported no visible window (e.g. closed/minimized).
                    let hadCached = (self.cachedRemoteLayout != nil)
                    self.cachedRemoteLayout = nil
                    if hadCached {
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

    private func syncWithGemini(
        forceSidebarRescan: Bool,
        activatedApp: NSRunningApplication? = nil,
        skipRemoteLayoutTrigger: Bool = false
    ) {
        let trusted = AXIsProcessTrusted()
        if trusted != viewModel.axTrusted {
            viewModel.axTrusted = trusted
            refreshMenuStatusLabels()
        }

        guard !userManuallyHidden else {
            hidePanelImmediately()
            schedulePoll(interval: 1.0)
            return
        }

        guard let geminiApp = AXHelper.findRunningGeminiApp(), !geminiApp.isHidden else {
            remoteLayoutTask?.cancel()
            remoteLayoutTask = nil
            cachedRemoteLayout = nil
            cachedRemoteLayoutPID = 0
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
        let isPanelTemporarilyKey = panel.isKeyWindow || isShowingOpenPanel || isSelfFront

        let cgSnap = AXHelper.mainVisibleCGWindow(for: pid)

        let axSnap: AXHelper.GeminiWindowSnapshot?
        let activeLayout: GeminiSidebarLayout?
        if trusted {
            axSnap = AXHelper.mainVisibleWindow(in: geminiApp)
            if let axSnap {
                activeLayout = AXHelper.readSidebarLayout(
                    in: axSnap.windowElement,
                    winRect: axSnap.axRect,
                    title: axSnap.rawTitle
                )
            } else {
                activeLayout = AXHelper.readGeminiSidebarLayout(in: geminiApp)
            }
        } else {
            axSnap = nil
            if !skipRemoteLayoutTrigger {
                triggerRemoteLayoutFetchIfNeeded(pid: pid, isFrontmost: isGeminiFront || isPanelTemporarilyKey)
            }
            if cachedRemoteLayoutPID == pid,
               let remote = cachedRemoteLayout,
               Date().timeIntervalSince(cachedRemoteLayoutAt) <= 3.0 {
                activeLayout = remote
            } else {
                activeLayout = nil
            }
        }

        let geminiMinimized = activeLayout?.minimized ?? false
        let nativeSidebarOpen = activeLayout?.sidebarOpen ?? true
        let nativeSidebarWidth: CGFloat? = (activeLayout != nil && nativeSidebarOpen && activeLayout!.sidebarWidth >= OverlayConstants.sidebarMinNativeWidth)
            ? activeLayout!.sidebarWidth
            : nil

        // Authoritative live onscreen window rect: synchronous AX when locally trusted, else instant CGWindow onscreen snapshot.
        let winRect = axSnap?.axRect ?? cgSnap?.axRect

        let presentation = resolvePanelPresentation(
            userManuallyHidden: userManuallyHidden,
            hasValidWindowRect: winRect != nil,
            geminiCGWindowID: cgSnap?.cgWindowID,
            isGeminiFront: isGeminiFront,
            isPanelTemporarilyKey: isPanelTemporarilyKey,
            nativeSidebarOpen: nativeSidebarOpen,
            geminiMinimized: geminiMinimized
        )

        if let winRect {
            lastGeminiWindowRect = winRect
            lastNativeSidebarWidth = nativeSidebarWidth
            if presentation != .hidden {
                repositionPanel(using: winRect, nativeSidebarWidth: nativeSidebarWidth)
            }
        }

        lastGeminiCGWindowID = cgSnap?.cgWindowID

        switch presentation {
        case .floating:
            schedulePoll(interval: 0.12)
            let wasFloating = (panel.level == .floating)
            if !wasFloating {
                panel.level = .floating
            }
            if !panel.isVisible || !wasFloating {
                panel.orderFrontRegardless()
            }
        case .dockedNormalAbove(let winID):
            schedulePoll(interval: 0.5)
            if panel.isKeyWindow {
                panel.resignKey()
            }
            if panel.level != .normal {
                panel.level = .normal
            }
            panel.order(.above, relativeTo: Int(winID))
        case .hidden:
            hidePanelImmediately()
            // Stay responsive while Gemini is frontmost with native sidebar collapsed so re-expanding with ⌃⌘S shows immediately.
            schedulePoll(interval: (isGeminiFront && !geminiMinimized) ? 0.12 : 1.0)
        }

        if let axSnap {
            viewModel.updateRemoteWindowTitle(axSnap.rawTitle)
            updateConversationTracking(windowElement: axSnap.windowElement, rawTitle: axSnap.rawTitle, forceRescan: forceSidebarRescan)
        } else if let layoutTitle = activeLayout?.title, !layoutTitle.isEmpty {
            viewModel.updateRemoteWindowTitle(layoutTitle)
        } else {
            viewModel.updateConversation(ConversationIdentity(
                convId: OverlayConstants.pendingNewChatConvId,
                label: "新对话/全局",
                isNewChat: true,
                isGlobalFallback: true
            ))
        }

        if presentation != .hidden {
            viewModel.refreshIfStale(minInterval: 4.0)
        }
    }

    private func repositionPanelIfPossible() {
        guard let rect = lastGeminiWindowRect else { return }
        repositionPanel(using: rect, nativeSidebarWidth: lastNativeSidebarWidth)
    }

    private func repositionPanel(using geminiAXRect: CGRect, nativeSidebarWidth: CGFloat? = nil) {
        guard let primaryScreen = NSScreen.screens.first else { return }
        let primaryHeight = primaryScreen.frame.height
        let appKitWinRect = axRectToAppKit(axRect: geminiAXRect, primaryScreenHeight: primaryHeight)
        let winCenter = CGPoint(x: appKitWinRect.midX, y: appKitWinRect.midY)
        let targetScreen = NSScreen.screens.first(where: { $0.frame.contains(winCenter) })
            ?? NSScreen.screens.first(where: { $0.frame.intersects(appKitWinRect) })
            ?? primaryScreen

        let layout = computeDockedPanelFrame(
            geminiWindowAXRect: geminiAXRect,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: viewModel.isSidebarVisible,
            nativeSidebarWidth: nativeSidebarWidth,
            targetScreenVisibleAppKitRect: targetScreen.visibleFrame
        )

        let cur = panel.frame
        let target = layout.frame
        let delta = abs(cur.origin.x - target.origin.x)
            + abs(cur.origin.y - target.origin.y)
            + abs(cur.size.width - target.size.width)
            + abs(cur.size.height - target.size.height)
        if delta > 0.5 {
            panel.setFrame(target, display: true, animate: false)
        }
    }

    private func updateConversationTracking(windowElement: AXUIElement, rawTitle: String, forceRescan: Bool) {
        let titleChanged = (rawTitle != lastWindowTitle)
        if titleChanged {
            lastWindowTitle = rawTitle
        }

        let (resolved, cacheHit) = resolveConversationIdentity(
            rawWindowTitle: rawTitle,
            cache: titleToConvIdCache,
            sidebarItems: nil
        )

        if cacheHit && !forceRescan {
            viewModel.updateConversation(resolved)
            return
        }

        let chatTitle = extractWindowConversationTitle(rawTitle)
        let lastMiss = lastSidebarMissScanAt[chatTitle] ?? .distantPast
        let shouldScan = forceRescan || titleChanged || Date().timeIntervalSince(lastMiss) >= 3.0
        guard shouldScan, !sidebarScanInFlight else {
            if titleChanged {
                viewModel.updateConversation(resolved)
            }
            return
        }

        sidebarScanInFlight = true
        let capturedRawTitle = rawTitle
        let capturedChatTitle = chatTitle
        let sendableWindow = SendableAXElement(element: windowElement)

        sidebarQueue.async { [weak self] in
            let items = AXHelper.scanSidebarConversations(in: sendableWindow.element)
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.sidebarScanInFlight = false
                if !items.isEmpty {
                    self.viewModel.syncCatalogFromAX(items)
                }
                let (matchedIdentity, _) = resolveConversationIdentity(
                    rawWindowTitle: capturedRawTitle,
                    cache: self.titleToConvIdCache,
                    sidebarItems: items
                )
                if !matchedIdentity.convId.isEmpty && !matchedIdentity.isNewChat {
                    self.titleToConvIdCache[capturedChatTitle] = matchedIdentity.convId
                    self.lastSidebarMissScanAt.removeValue(forKey: capturedChatTitle)
                } else {
                    self.lastSidebarMissScanAt[capturedChatTitle] = Date()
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
        let geminiApp = AXHelper.findRunningGeminiApp()

        let openPanel = NSOpenPanel()
        openPanel.title = "选择要关联的项目目录"
        openPanel.message = "关联后将自动注册并锁定到左侧项目工作区"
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
    private static var passed = 0
    private static var failed = 0

    private static func check(_ condition: @autoclosure () -> Bool, _ message: String) {
        if condition() {
            passed += 1
        } else {
            failed += 1
            fputs("FAIL: \(message)\n", stderr)
        }
    }

    private static func approxEqual(_ a: CGFloat, _ b: CGFloat, tol: CGFloat = 0.5) -> Bool {
        abs(a - b) <= tol
    }

    static func runAll() -> Int32 {
        passed = 0
        failed = 0

        // 1. Left-Sidebar Expanded Mode geometry synced to Gemini's native sidebar width (216px default)
        let primaryHeight: CGFloat = 982
        let win1 = CGRect(x: 100, y: 37, width: 1200, height: 860) // AX top-down
        let expanded1 = computeDockedPanelFrame(
            geminiWindowAXRect: win1,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            nativeSidebarWidth: 216,
            targetScreenVisibleAppKitRect: CGRect(x: 0, y: 0, width: 1512, height: 945)
        )
        // x = 100 + 4 = 104, y = 37 + 46 = 83, w = 216 - 10 = 206 (right edge 310 -> 6px clear gap before splitter at 316),
        // h = 860 - 54 = 806, AppKit maxY = 982 - 83 = 899, minY = 899 - 806 = 93
        check(approxEqual(expanded1.frame.minX, 104), "Expanded sidebar minX must be 104, got \(expanded1.frame.minX)")
        check(approxEqual(expanded1.axTop, 83), "Expanded sidebar axTop must be 83, got \(expanded1.axTop)")
        check(approxEqual(expanded1.frame.width, 206), "Expanded sidebar width must be 206 for native 216px, got \(expanded1.frame.width)")
        check(approxEqual((win1.minX + 216) - expanded1.frame.maxX, 6), "Right grab zone before splitter must be 6px, got \((win1.minX + 216) - expanded1.frame.maxX)")
        check(approxEqual(expanded1.frame.height, 806), "Expanded sidebar height must be 806, got \(expanded1.frame.height)")
        check(approxEqual(expanded1.frame.maxY, 899), "Expanded sidebar AppKit maxY must be 899, got \(expanded1.frame.maxY)")
        check(approxEqual(expanded1.frame.minY, 93), "Expanded sidebar AppKit minY must be 93, got \(expanded1.frame.minY)")

        // 2. Dynamic native sidebar width sync (wider 320px, narrower 190px, floor clamp 176px, nil fallback 206px)
        let winMid = CGRect(x: 33, y: 35, width: 1461, height: 885)
        let expandedWide = computeDockedPanelFrame(
            geminiWindowAXRect: winMid,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            nativeSidebarWidth: 320
        )
        check(approxEqual(expandedWide.frame.minX, 37), "Wide sidebar minX must be 37, got \(expandedWide.frame.minX)")
        check(approxEqual(expandedWide.frame.width, 310), "Wide sidebar width must be 310 for native 320px, got \(expandedWide.frame.width)")
        check(approxEqual((winMid.minX + 320) - expandedWide.frame.maxX, 6), "Wide sidebar must preserve 6px splitter grab zone")
        check(approxEqual(expandedWide.frame.height, 831), "Wide sidebar height must be 831, got \(expandedWide.frame.height)")

        let expandedNarrow = computeDockedPanelFrame(
            geminiWindowAXRect: winMid,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            nativeSidebarWidth: 190
        )
        check(approxEqual(expandedNarrow.frame.width, 180), "Narrow sidebar width must be 180 for native 190px, got \(expandedNarrow.frame.width)")
        check(approxEqual((winMid.minX + 190) - expandedNarrow.frame.maxX, 6), "Narrow sidebar must preserve 6px splitter grab zone")

        let winShort = CGRect(x: 0, y: 40, width: 700, height: 310) // 310 - 54 = 256 -> clamp 280
        let expandedFloor = computeDockedPanelFrame(
            geminiWindowAXRect: winShort,
            primaryScreenHeight: 900,
            sidebarVisible: true,
            nativeSidebarWidth: 170
        )
        check(approxEqual(expandedFloor.frame.width, 176), "Very narrow sidebar width must clamp to 176, got \(expandedFloor.frame.width)")
        check(approxEqual(expandedFloor.frame.height, 280), "Short sidebar height must clamp to 280, got \(expandedFloor.frame.height)")

        let expandedFallback = computeDockedPanelFrame(
            geminiWindowAXRect: winMid,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: true,
            nativeSidebarWidth: nil
        )
        check(approxEqual(expandedFallback.frame.width, 206), "Fallback sidebar width (nil native) must be 206, got \(expandedFallback.frame.width)")

        // 3. Left-Sidebar Collapsed Pill Mode geometry (148x26 when user peeks at Gemini's native sidebar)
        let collapsed1 = computeDockedPanelFrame(
            geminiWindowAXRect: win1,
            primaryScreenHeight: primaryHeight,
            sidebarVisible: false,
            nativeSidebarWidth: 216
        )
        // x = 100 + 8 = 108, y = 37 + 48 = 85, w = 148, h = 26 -> AppKit maxY = 982 - 85 = 897, minY = 871
        check(approxEqual(collapsed1.frame.minX, 108), "Collapsed pill minX must be 108, got \(collapsed1.frame.minX)")
        check(approxEqual(collapsed1.axTop, 85), "Collapsed pill axTop must be 85, got \(collapsed1.axTop)")
        check(approxEqual(collapsed1.frame.width, 148), "Collapsed pill width must be 148, got \(collapsed1.frame.width)")
        check(approxEqual(collapsed1.frame.height, 26), "Collapsed pill height must be 26, got \(collapsed1.frame.height)")
        check(approxEqual(collapsed1.frame.maxY, 897), "Collapsed pill AppKit maxY must be 897, got \(collapsed1.frame.maxY)")
        check(approxEqual(collapsed1.frame.minY, 871), "Collapsed pill AppKit minY must be 871, got \(collapsed1.frame.minY)")

        // 4. Multi-monitor: secondary display positioned ABOVE primary display (negative AX Y)
        let winUpperMonitor = CGRect(x: 200, y: -1400, width: 1400, height: 900)
        let upperExpanded = computeDockedPanelFrame(
            geminiWindowAXRect: winUpperMonitor,
            primaryScreenHeight: 900,
            sidebarVisible: true,
            nativeSidebarWidth: 240
        )
        // AX top = -1400 + 46 = -1354 -> AppKit maxY = 900 - (-1354) = 2254, w = 230, h = 846, minY = 1408
        check(approxEqual(upperExpanded.frame.minX, 204), "Upper monitor minX should be 204, got \(upperExpanded.frame.minX)")
        check(approxEqual(upperExpanded.frame.width, 230), "Upper monitor width should be 230, got \(upperExpanded.frame.width)")
        check(approxEqual(upperExpanded.frame.maxY, 2254), "Upper monitor maxY should be 2254, got \(upperExpanded.frame.maxY)")
        check(approxEqual(upperExpanded.frame.minY, 1408), "Upper monitor minY should be 1408, got \(upperExpanded.frame.minY)")

        // 5. Minimum valid window size checks
        check(isValidGeminiWindowSize(CGSize(width: 500, height: 300)), "500x300 should be valid")
        check(!isValidGeminiWindowSize(CGSize(width: 499, height: 300)), "499x300 should be rejected")
        check(!isValidGeminiWindowSize(CGSize(width: 800, height: 299)), "800x299 should be rejected")

        // 6. Gemini deep link URL builders
        let convURL = buildGeminiConversationURL(convId: "c_a03fb95244cd4d11")
        check(convURL?.absoluteString == "googlegemini://conversation/c_a03fb95244cd4d11", "Conversation deep link mismatch: \(convURL?.absoluteString ?? "nil")")
        check(buildGeminiConversationURL(convId: "__pending_new_chat__") == nil, "Pending conv id must not produce conversation deep link")
        check(buildGeminiConversationURL(convId: "c_bad/../../path") == nil, "Invalid chars in conv_id must be rejected")
        check(buildGeminiConversationURL(convId: "c_") == nil, "Bare c_ must be rejected")
        check(buildGeminiNewChatURL().absoluteString == "googlegemini://newchat?ext_src=app_shortcut", "New chat deep link mismatch")

        // 7. AX title -> new chat detection, conv_id matching, and clean title extraction
        let (newChatZh, hit1) = resolveConversationIdentity(rawWindowTitle: "Gemini - 新对话", cache: [:], sidebarItems: nil)
        check(hit1 && newChatZh.convId == "__pending_new_chat__" && newChatZh.label == "新对话", "Chinese new chat failed")
        let (newChatEn, hit2) = resolveConversationIdentity(rawWindowTitle: "Gemini - New chat", cache: [:], sidebarItems: nil)
        check(hit2 && newChatEn.convId == "__pending_new_chat__", "English new chat failed")
        let (bareGemini, hit3) = resolveConversationIdentity(rawWindowTitle: "Gemini", cache: [:], sidebarItems: nil)
        check(hit3 && bareGemini.convId == "__pending_new_chat__", "Bare Gemini title should map to __pending_new_chat__")

        let sidebarItems = [
            SidebarConvItem(
                identifier: "sidebar.conversation.c_111aaa",
                convId: "c_111aaa",
                title: "",
                description: "“互联网行业求职资料收集”，需要注意",
                isSelected: false
            ),
            SidebarConvItem(
                identifier: "sidebar.conversation.c_222bbb",
                convId: "c_222bbb",
                title: "",
                description: "“重构 fast-host-mcp 项目管理与悬浮栏…”，准备就绪",
                isSelected: true
            ),
            SidebarConvItem(
                identifier: "sidebar.conversation.c_333ccc",
                convId: "c_333ccc",
                title: "MCP Server Setup",
                description: "\"MCP Server Setup\", Pinned, Needs attention",
                isSelected: false
            )
        ]

        let (exactRes, _) = resolveConversationIdentity(
            rawWindowTitle: "Gemini - 互联网行业求职资料收集",
            cache: [:],
            sidebarItems: sidebarItems
        )
        check(exactRes.convId == "c_111aaa" && !exactRes.isGlobalFallback, "Expected exact match c_111aaa, got \(exactRes.convId)")

        let (prefixRes, _) = resolveConversationIdentity(
            rawWindowTitle: "Gemini - 重构 fast-host-mcp 项目管理与悬浮栏架构设计",
            cache: [:],
            sidebarItems: sidebarItems
        )
        check(prefixRes.convId == "c_222bbb", "Expected truncated prefix match c_222bbb, got \(prefixRes.convId)")

        let (enRes, _) = resolveConversationIdentity(
            rawWindowTitle: "Gemini - MCP Server Setup",
            cache: [:],
            sidebarItems: sidebarItems
        )
        check(enRes.convId == "c_333ccc", "Expected English match c_333ccc, got \(enRes.convId)")

        let cleanTitle = extractCleanSidebarTitle(title: "", description: "“Fast-Host-MCP 状态检查”，已固定")
        check(cleanTitle == "Fast-Host-MCP 状态检查", "Expected clean case-preserving title, got \(cleanTitle)")

        // 8. State URL query encoding with and without ?project=
        let stateURLNoProj = buildOverlayStateURL(baseURL: "http://127.0.0.1:8789", convId: "__pending_new_chat__")
        check(stateURLNoProj?.absoluteString == "http://127.0.0.1:8789/api/overlay/state?conv_id=__pending_new_chat__", "URL mismatch without project: \(stateURLNoProj?.absoluteString ?? "nil")")
        let stateURLWithProj = buildOverlayStateURL(baseURL: "http://127.0.0.1:8789", convId: "c_a03fb95244cd4d11", selectedProject: "fast-host-mcp")
        check(stateURLWithProj?.absoluteString == "http://127.0.0.1:8789/api/overlay/state?conv_id=c_a03fb95244cd4d11&project=fast-host-mcp", "URL mismatch with project: \(stateURLWithProj?.absoluteString ?? "nil")")

        // 9. JSON decoding of Phase 2 /api/overlay/state (selected_project, project_chats, available_chats)
        let sampleStateJSON = """
        {
          "ok": true,
          "conv_id": "c_a03fb95244cd4d11",
          "bound_project": {
            "slug": "fast-host-mcp",
            "root_path": "/Users/<your-username>/Projects/fast-host-mcp",
            "stack": "python+swift",
            "git_branch": "main",
            "instructions_file": "AGENTS.md",
            "open_todos": 2,
            "summary": "Local host MCP server & Gemini sidebar"
          },
          "active_project": {
            "slug": "fast-host-mcp",
            "root_path": "/Users/<your-username>/Projects/fast-host-mcp",
            "stack": "python+swift",
            "git_branch": "main",
            "instructions_file": "AGENTS.md",
            "open_todos": 2,
            "summary": "Local host MCP server & Gemini sidebar"
          },
          "selected_project": {
            "slug": "fast-host-mcp",
            "root_path": "/Users/<your-username>/Projects/fast-host-mcp",
            "stack": "python+swift",
            "git_branch": "main",
            "instructions_file": "AGENTS.md",
            "open_todos": 2,
            "summary": "Local host MCP server & Gemini sidebar"
          },
          "projects": [
            {
              "slug": "zeta-old",
              "display_name": "Zeta Old",
              "root_path": "/Users/<your-username>/Projects/zeta-old",
              "stack": "node",
              "git_branch": "dev",
              "pinned": false,
              "archived": false,
              "open_todos": 0,
              "last_used_epoch": 1700000100.0
            },
            {
              "slug": "alpha-recent",
              "display_name": "Alpha Recent",
              "root_path": "/Users/<your-username>/Projects/alpha-recent",
              "stack": "rust",
              "git_branch": "main",
              "pinned": false,
              "archived": false,
              "open_todos": 1,
              "last_used_epoch": 1700000900.0
            },
            {
              "slug": "fast-host-mcp",
              "display_name": "fast-host-mcp",
              "root_path": "/Users/<your-username>/Projects/fast-host-mcp",
              "stack": "python+swift",
              "git_branch": "main",
              "pinned": true,
              "archived": false,
              "open_todos": 2,
              "last_used_epoch": 1700000500.0
            }
          ],
          "todos": [
            {"id": 101, "status": "in_progress", "title": "Build project-bound left sidebar"},
            {"id": "102", "status": "pending", "title": "Verify live docking"}
          ],
          "conv_bindings": {
            "c_a03fb95244cd4d11": "fast-host-mcp"
          },
          "project_chats": [
            {
              "conv_id": "c_a03fb95244cd4d11",
              "project_slug": "fast-host-mcp",
              "title": "系统端口与项目检查",
              "is_agent_chat": true,
              "updated_epoch": 1770000900.0
            },
            {
              "conv_id": "c_ad3688f3ea577813",
              "project_slug": "fast-host-mcp",
              "title": "Fast-Host-MCP 项目状态检查",
              "is_agent_chat": 1,
              "updated_epoch": 1770000500.0
            }
          ],
          "available_chats": [
            {
              "conv_id": "c_a03fb95244cd4d11",
              "title": "系统端口与项目检查",
              "is_agent_chat": true,
              "bound_project": "fast-host-mcp",
              "updated_epoch": 1770000900.0
            },
            {
              "conv_id": "c_other_proj_001",
              "title": "Rust 编译器优化记录",
              "is_agent_chat": false,
              "bound_project": "alpha-recent",
              "updated_epoch": 1770000800.0
            },
            {
              "conv_id": "c_unassigned_002",
              "title": "未归类的 MCP 调试对话",
              "is_agent_chat": 0,
              "bound_project": null,
              "updated_epoch": 1770000700.0
            }
          ]
        }
        """

        do {
            let decoded = try JSONDecoder().decode(OverlayStateResponse.self, from: Data(sampleStateJSON.utf8))
            check(decoded.ok, "Decoded ok should be true")
            check(decoded.selectedProject?.slug == "fast-host-mcp", "Decoded selected_project slug mismatch")
            check(decoded.projectChats.count == 2, "Expected 2 project_chats, got \(decoded.projectChats.count)")
            check(decoded.projectChats[0].convId == "c_a03fb95244cd4d11" && decoded.projectChats[0].isAgentChat == true, "ProjectChatItem[0] decode mismatch")
            check(decoded.projectChats[1].isAgentChat == true, "ProjectChatItem int->bool is_agent_chat decode failed")
            check(decoded.availableChats.count == 3, "Expected 3 available_chats, got \(decoded.availableChats.count)")
            check(decoded.availableChats[2].boundProject == nil && decoded.availableChats[2].isAgentChat == false, "CatalogChatItem[2] decode mismatch")

            // Conversation filtering for "+ 归入对话": excludes chats already in fast-host-mcp, prioritizes unassigned!
            let attachableAll = filterAvailableChatsForAttach(
                decoded.availableChats,
                selectedProjectSlug: "fast-host-mcp",
                query: ""
            )
            check(attachableAll.map(\.convId) == ["c_unassigned_002", "c_other_proj_001"], "Attachable chats filter/sort mismatch: \(attachableAll.map(\.convId))")

            let attachableQuery = filterAvailableChatsForAttach(
                decoded.availableChats,
                selectedProjectSlug: "fast-host-mcp",
                query: "rust"
            )
            check(attachableQuery.map(\.convId) == ["c_other_proj_001"], "Attachable query filter mismatch: \(attachableQuery.map(\.convId))")

            let projChatQuery = filterProjectChats(decoded.projectChats, query: "状态")
            check(projChatQuery.map(\.convId) == ["c_ad3688f3ea577813"], "Project chat filter mismatch")

            let sorted = sortProjectsForDisplay(decoded.projects)
            check(sorted.map(\.slug) == ["fast-host-mcp", "alpha-recent", "zeta-old"], "Expected pinned-first then recent sort, got \(sorted.map(\.slug))")
        } catch {
            check(false, "Phase 2 state JSON decode threw: \(error)")
        }

        // 10. Relative chat timestamp formatting
        let baseNow: Double = 1_770_001_000.0
        check(formatRelativeChatTime(baseNow - 30, now: baseNow) == "刚刚", "30s should format as 刚刚")
        check(formatRelativeChatTime(baseNow - 300, now: baseNow) == "5m", "300s should format as 5m")
        check(formatRelativeChatTime(baseNow - 7200, now: baseNow) == "2h", "7200s should format as 2h")
        check(formatRelativeChatTime(baseNow - 86400 * 3, now: baseNow) == "3d", "3d formatting mismatch")
        check(formatRelativeChatTime(nil, now: baseNow) == "", "nil epoch should format empty")

        // 11. Backwards-compatible decoding without Phase 2 optional fields + verify action response
        let legacyJSON = """
        {"ok": true, "conv_id": "__pending_new_chat__", "bound_project": null, "active_project": null, "projects": [], "todos": [], "conv_bindings": {}}
        """
        if let decodedLegacy = try? JSONDecoder().decode(OverlayStateResponse.self, from: Data(legacyJSON.utf8)) {
            check(decodedLegacy.ok && decodedLegacy.selectedProject == nil && decodedLegacy.projectChats.isEmpty && decodedLegacy.availableChats.isEmpty, "Legacy state JSON decode failed")
        } else {
            check(false, "Failed to decode legacy state JSON")
        }

        let verifyJSON = """
        {"ok": true, "slug": "fast-host-mcp", "kind": "pytest", "command": "pytest -q", "exit_code": 0, "ms": 412, "summary": "42 passed"}
        """
        if let v = try? JSONDecoder().decode(OverlayActionResponse.self, from: Data(verifyJSON.utf8)) {
            check(v.ok && v.slug == "fast-host-mcp" && v.kind == "pytest" && v.exitCode == 0 && v.ms == 412 && v.summary == "42 passed", "Verify response decode mismatch")
        } else {
            check(false, "Failed to decode verify response JSON")
        }

        // 12. GeminiLayoutResponse JSON decoding (open, collapsed, untrusted) + URL builder
        let layoutURL = buildGeminiLayoutURL(baseURL: "http://127.0.0.1:8789", pid: 67753)
        check(layoutURL?.absoluteString == "http://127.0.0.1:8789/api/overlay/gemini_layout?pid=67753", "Gemini layout URL mismatch: \(layoutURL?.absoluteString ?? "nil")")
        check(buildGeminiLayoutURL(baseURL: "http://127.0.0.1:8789", pid: 0) == nil, "PID 0 must not build layout URL")

        let layoutOpenJSON = """
        {"ok": true, "trusted": true, "window": {"x": 33, "y": 35, "w": 1461, "h": 885}, "sidebar_open": true, "sidebar_x": 33, "sidebar_w": 216, "splitter_x": 248.5, "title": "Gemini - Fast-Host-MCP 项目状态检查", "minimized": false}
        """
        if let decodedOpen = try? JSONDecoder().decode(GeminiLayoutResponse.self, from: Data(layoutOpenJSON.utf8)) {
            check(decodedOpen.ok && decodedOpen.trusted && decodedOpen.sidebarOpen, "Open layout decode flags mismatch")
            check(approxEqual(CGFloat(decodedOpen.sidebarW), 216), "Open layout sidebar_w mismatch: \(decodedOpen.sidebarW)")
            check(approxEqual(CGFloat(decodedOpen.splitterX), 248.5), "Open layout splitter_x mismatch: \(decodedOpen.splitterX)")
            check(decodedOpen.title == "Gemini - Fast-Host-MCP 项目状态检查", "Open layout title mismatch")
            let sb = decodedOpen.toSidebarLayout()
            check(sb != nil && sb!.sidebarOpen && approxEqual(sb!.sidebarWidth, 216) && approxEqual(sb!.windowRect.width, 1461), "toSidebarLayout() open conversion failed")
        } else {
            check(false, "Failed to decode open GeminiLayoutResponse JSON")
        }

        let layoutCollapsedJSON = """
        {"ok": true, "trusted": true, "window": {"x": 33, "y": 35, "w": 1461, "h": 885}, "sidebar_open": false, "sidebar_x": 33, "sidebar_w": 0, "splitter_x": 0, "title": "Gemini - 新对话", "minimized": false}
        """
        if let decodedClosed = try? JSONDecoder().decode(GeminiLayoutResponse.self, from: Data(layoutCollapsedJSON.utf8)) {
            check(decodedClosed.ok && decodedClosed.trusted && !decodedClosed.sidebarOpen, "Collapsed layout decode flags mismatch")
            check(approxEqual(CGFloat(decodedClosed.sidebarW), 0), "Collapsed layout sidebar_w must be 0")
            let sb = decodedClosed.toSidebarLayout()
            check(sb != nil && !sb!.sidebarOpen, "toSidebarLayout() collapsed conversion failed")
        } else {
            check(false, "Failed to decode collapsed GeminiLayoutResponse JSON")
        }

        let layoutUntrustedJSON = """
        {"ok": false, "trusted": false}
        """
        if let decodedUntrusted = try? JSONDecoder().decode(GeminiLayoutResponse.self, from: Data(layoutUntrustedJSON.utf8)) {
            check(!decodedUntrusted.ok && !decodedUntrusted.trusted && decodedUntrusted.toSidebarLayout() == nil, "Untrusted layout must yield nil sidebar layout")
        } else {
            check(false, "Failed to decode untrusted GeminiLayoutResponse JSON")
        }

        // 13. Zero-flicker Z-order presentation state machine (.floating when Gemini frontmost, .normal above CGWindowID when background, .hidden when sidebar collapsed/minimized)
        check(
            resolvePanelPresentation(
                userManuallyHidden: false,
                hasValidWindowRect: true,
                geminiCGWindowID: 901,
                isGeminiFront: true,
                isPanelTemporarilyKey: false,
                nativeSidebarOpen: true,
                geminiMinimized: false
            ) == .floating,
            "Gemini frontmost with open sidebar must present at .floating (zero click flicker)"
        )
        check(
            resolvePanelPresentation(
                userManuallyHidden: false,
                hasValidWindowRect: true,
                geminiCGWindowID: 901,
                isGeminiFront: false,
                isPanelTemporarilyKey: true,
                nativeSidebarOpen: true,
                geminiMinimized: false
            ) == .floating,
            "Temporarily key sidebar panel must stay at .floating"
        )
        check(
            resolvePanelPresentation(
                userManuallyHidden: false,
                hasValidWindowRect: true,
                geminiCGWindowID: 901,
                isGeminiFront: false,
                isPanelTemporarilyKey: false,
                nativeSidebarOpen: true,
                geminiMinimized: false
            ) == .dockedNormalAbove(901),
            "Background split-screen with another app frontmost must drop to .normal ordered above Gemini CGWindowID"
        )
        check(
            resolvePanelPresentation(
                userManuallyHidden: false,
                hasValidWindowRect: true,
                geminiCGWindowID: 901,
                isGeminiFront: true,
                isPanelTemporarilyKey: false,
                nativeSidebarOpen: false,
                geminiMinimized: false
            ) == .hidden,
            "Collapsing Gemini's native sidebar must hide our panel completely"
        )
        check(
            resolvePanelPresentation(
                userManuallyHidden: false,
                hasValidWindowRect: true,
                geminiCGWindowID: 901,
                isGeminiFront: false,
                isPanelTemporarilyKey: false,
                nativeSidebarOpen: true,
                geminiMinimized: true
            ) == .hidden,
            "Minimized Gemini window must hide our panel"
        )
        check(
            resolvePanelPresentation(
                userManuallyHidden: false,
                hasValidWindowRect: true,
                geminiCGWindowID: nil,
                isGeminiFront: false,
                isPanelTemporarilyKey: false,
                nativeSidebarOpen: true,
                geminiMinimized: false
            ) == .hidden,
            "Offscreen Gemini (no CGWindowID) when another app is frontmost must hide our panel"
        )

        // 14. Active chat highlight matching from remote layout.title without local AX
        let sampleChats = [
            ProjectChatItem(convId: "c_a03fb95244cd4d11", projectSlug: "fast-host-mcp", title: "系统端口与项目检查"),
            ProjectChatItem(convId: "c_ad3688f3ea577813", projectSlug: "fast-host-mcp", title: "Fast-Host-MCP 项目状态检查")
        ]
        check(
            matchProjectChatId(rawWindowTitle: "Gemini - Fast-Host-MCP 项目状态检查", projectChats: sampleChats) == "c_ad3688f3ea577813",
            "Remote layout title should match project chat c_ad3688f3ea577813"
        )
        check(
            matchProjectChatId(rawWindowTitle: "Gemini - 系统端口与项目检查完整记录", projectChats: sampleChats) == "c_a03fb95244cd4d11",
            "Remote layout prefix title should match project chat c_a03fb95244cd4d11"
        )
        check(
            matchProjectChatId(rawWindowTitle: "Gemini - 新对话", projectChats: sampleChats) == nil,
            "New chat title must not highlight any project chat"
        )

        if failed == 0 {
            print("GeminiProjectBar self-test PASSED: \(passed)/\(passed) checks succeeded.")
            return 0
        } else {
            fputs("GeminiProjectBar self-test FAILED: \(failed) failed, \(passed) passed.\n", stderr)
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

        if argSet.contains("--prompt") {
            let promptKey = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
            _ = AXIsProcessTrustedWithOptions([promptKey: true] as CFDictionary)
            let deadline = Date().addingTimeInterval(60)
            while Date() < deadline && !AXIsProcessTrusted() {
                Thread.sleep(forTimeInterval: 1.5)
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
