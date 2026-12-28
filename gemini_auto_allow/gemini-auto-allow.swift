#!/usr/bin/env swift
import Cocoa
import ApplicationServices
import Foundation

setbuf(stdout, nil)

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

/// Pure multi-window selection: picks the next background "需要注意" conversation eligible for inspection.
/// Never picks a conversation already open in any window or still inside its backoff/cooldown window;
/// immediately re-evaluates if a previously no-card conversation's sidebar description changed.
func pickBackgroundTarget(
    helperAttentionItems: [SidebarCandidate],
    openConversationIds: Set<String>,
    backoffById: [String: AttentionBackoffState],
    now: Date
) -> SidebarCandidate? {
    helperAttentionItems.first { item in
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
        return !minimized && (sub.isEmpty || sub == "AXStandardWindow" || sub == "AXDialog" || sub == "AXFloatingWindow")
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

// MARK: - Self-tests

func runSelfTests() {
    // 1. 3-button active card prefers "在此对话中允许" over "允许一次"
    let threeButtons = [
        ButtonInfo(index: 0, identifier: "tab_stop_不允许", description: "不允许，键盘快捷键为 Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "tab_stop_允许一次", description: "允许一次", title: "", enabled: true),
        ButtonInfo(index: 2, identifier: "tab_stop_在此对话中允许", description: "在此对话中允许，键盘快捷键为 Command Return", title: "", enabled: true)
    ]
    let picked3 = selectTargetButton(buttons: threeButtons, siblingStaticTexts: ["正在等待输入"], inModalContainer: false)
    assert(picked3?.index == 2, "Expected 在此对话中允许 (index 2), got \(String(describing: picked3))")

    // 2. 3-button active card without shortcuts still works when "正在等待输入" is present
    let threeButtonsNoShortcut = [
        ButtonInfo(index: 0, identifier: "tab_stop_不允许", description: "不允许", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "tab_stop_允许一次", description: "允许一次", title: "", enabled: true),
        ButtonInfo(index: 2, identifier: "tab_stop_在此对话中允许", description: "在此对话中允许", title: "", enabled: true)
    ]
    let picked3Wait = selectTargetButton(buttons: threeButtonsNoShortcut, siblingStaticTexts: ["正在等待输入"], inModalContainer: false)
    assert(picked3Wait?.index == 2, "Expected 在此对话中允许 via waiting sibling")

    // 3. Historical 3-button card (has resolved sibling "在此对话中允许") must be ignored
    let historical3 = selectTargetButton(buttons: threeButtonsNoShortcut, siblingStaticTexts: ["在此对话中允许"], inModalContainer: false)
    assert(historical3 == nil, "Historical 3-button card must be ignored")

    // 4. 2-button active card picks "允许"
    let twoButtons = [
        ButtonInfo(index: 0, identifier: "tab_stop_跳过", description: "跳过，键盘快捷键为 Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "tab_stop_允许", description: "允许，键盘快捷键为 Command Return", title: "", enabled: true)
    ]
    let picked2 = selectTargetButton(buttons: twoButtons, siblingStaticTexts: ["正在等待输入"], inModalContainer: false)
    assert(picked2?.index == 1, "Expected 允许 (index 1)")

    // 5. Historical 2-button card (resolved sibling "允许") must be ignored even if enabled=true
    let historical2 = selectTargetButton(
        buttons: [
            ButtonInfo(index: 0, identifier: "tab_stop_跳过", description: "跳过", title: "", enabled: true),
            ButtonInfo(index: 1, identifier: "tab_stop_允许", description: "允许", title: "", enabled: true)
        ],
        siblingStaticTexts: ["允许"],
        inModalContainer: false
    )
    assert(historical2 == nil, "Historical 2-button card must be ignored")

    // 6. English 3-button card prefers "Allow for this chat" over "Allow once"
    let englishButtons = [
        ButtonInfo(index: 0, identifier: "", description: "Don't allow, keyboard shortcut Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "", description: "Allow once", title: "", enabled: true),
        ButtonInfo(index: 2, identifier: "", description: "Allow for this chat, keyboard shortcut Command Return", title: "", enabled: true)
    ]
    let pickedEn = selectTargetButton(buttons: englishButtons, siblingStaticTexts: [], inModalContainer: false)
    assert(pickedEn?.index == 2, "Expected English Allow for this chat")

    // 7. Non-permission card without negative button is ignored
    let nonPermission = selectTargetButton(
        buttons: [ButtonInfo(index: 0, identifier: "tab_stop_允许", description: "允许，键盘快捷键为 Command Return", title: "", enabled: true)],
        siblingStaticTexts: ["正在等待输入"],
        inModalContainer: false
    )
    assert(nonPermission == nil, "Button without negative companion must be ignored")

    // 8. "允许在此对话中使用" is prioritized over "允许一次"
    let cuButtons = [
        ButtonInfo(index: 0, identifier: "", description: "不允许", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "", description: "允许一次", title: "", enabled: true),
        ButtonInfo(index: 2, identifier: "", description: "允许在此对话中使用", title: "", enabled: true)
    ]
    assert(selectTargetButton(buttons: cuButtons, siblingStaticTexts: ["正在等待输入"], inModalContainer: false)?.index == 2)

    // 9. "继续" works when paired with cancel/negative, while "删除" is rejected
    let continueButtons = [
        ButtonInfo(index: 0, identifier: "", description: "取消，键盘快捷键为 Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "", description: "继续，键盘快捷键为 Command Return", title: "", enabled: true)
    ]
    assert(selectTargetButton(buttons: continueButtons, siblingStaticTexts: [], inModalContainer: false)?.index == 1)
    let deleteButtons = [
        ButtonInfo(index: 0, identifier: "", description: "取消，键盘快捷键为 Escape", title: "", enabled: true),
        ButtonInfo(index: 1, identifier: "", description: "删除，键盘快捷键为 Command Return", title: "", enabled: true)
    ]
    assert(selectTargetButton(buttons: deleteButtons, siblingStaticTexts: [], inModalContainer: false) == nil)

    // 10. Sidebar needs-attention badge matching
    assert(isSidebarNeedsAttention("“互联网行业求职资料收集”，需要注意"))
    assert(isSidebarNeedsAttention("“测试任务”，需要输入内容"))
    assert(isSidebarNeedsAttention("\"Resume Search\", Needs attention"))
    assert(isSidebarNeedsAttention("需要注意，等待确认") == false)
    assert(isSidebarNeedsAttention("需要注意的事项") == false)
    assert(isSidebarNeedsAttention("“互联网行业求职资料收集”，进行中") == false)
    assert(isSidebarNeedsAttention("“旅游照片识别”，准备就绪") == false)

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
    assert(chosen?.id == "c_retry_ready", "Expected c_retry_ready, got \(String(describing: chosen?.id))")

    // 12. Human-readable button label preferred over generic action-button-1 identifier
    let modalBtn = ButtonInfo(index: 0, identifier: "action-button-1", description: "继续，键盘快捷键为 Command Return", title: "", enabled: true)
    assert(displayButtonLabel(modalBtn) == "继续", "Expected 继续, got \(displayButtonLabel(modalBtn))")

    // 13. Window title extraction and new-chat detection
    assert(extractWindowConversationTitle("Gemini - Google Drive 文件系统整理") == "Google Drive 文件系统整理")
    assert(isNewChatTitle(extractWindowConversationTitle("Gemini - 新对话")))
    assert(isNewChatTitle(extractWindowConversationTitle("Gemini - New Chat")))
    assert(isNewChatTitle(extractWindowConversationTitle("Gemini - 互联网行业求职资料收集")) == false)

    // 14. Backoff schedule grows gracefully instead of permanent blacklisting
    assert(backoffInterval(forMissCount: 1) == 12.0)
    assert(backoffInterval(forMissCount: 2) == 45.0)
    assert(backoffInterval(forMissCount: 3) == 180.0)
    assert(backoffInterval(forMissCount: 5) == 300.0)

    // 15. Pinned + English Needs attention combinations match cleanly
    assert(isSidebarNeedsAttention("挂载MCP服务器配置, Pinned, Needs attention"))
    assert(isSidebarNeedsAttention("挂载MCP服务器配置, Needs attention, Pinned"))
    assert(isSidebarNeedsAttention("Task A, Waiting for input"))

    // 16. Non-MCP '需要注意' false-positive suppression & immediate wake on description change
    let fpItemSame = [SidebarCandidate(id: "c_grok", description: "“取消Grok订阅服务”，需要注意")]
    let fpState: [String: AttentionBackoffState] = [
        "c_grok": AttentionBackoffState(
            missCount: 1,
            nextEligibleAt: now.addingTimeInterval(verifiedNoPermissionCardCooldownSec),
            inspectedNoCardDescription: "“取消Grok订阅服务”，需要注意"
        )
    ]
    assert(
        pickBackgroundTarget(helperAttentionItems: fpItemSame, openConversationIds: [], backoffById: fpState, now: now.addingTimeInterval(60)) == nil,
        "Verified no-card conversation must stay suppressed during 15m quiet window"
    )
    let fpItemChanged = [SidebarCandidate(id: "c_grok", description: "“取消Grok订阅服务”，需要输入内容")]
    assert(
        pickBackgroundTarget(helperAttentionItems: fpItemChanged, openConversationIds: [], backoffById: fpState, now: now.addingTimeInterval(60))?.id == "c_grok",
        "Changed sidebar description must immediately wake suppressed conversation"
    )

    // 17. Single-line log snippet sanitizer prevents multi-line prompt body pollution
    let multilineRaw = "第一行标题\n   第二行很长很长的提示词内容   \t 第三行"
    let cleanLog = sanitizeLogSnippet(multilineRaw, maxChars: 16)
    assert(!cleanLog.contains("\n") && !cleanLog.contains("\t") && cleanLog.hasSuffix("…"))

    print("All 17 self-tests passed.")
}

// MARK: - Main loop

let args = Set(CommandLine.arguments.dropFirst())
if args.contains("--test") {
    runSelfTests()
    exit(0)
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
    Thread.sleep(forTimeInterval: 10.0)
    exit(0)
}
try? FileManager.default.removeItem(at: waitingStamp)
setAutoAllowSwitchingState(false)

log(dryRun
    ? "开始扫描 Gemini.app 权限提示（--dry-run，不会实际点击）..."
    : "开始监听 Gemini.app 权限提示（v5.2：前后台快切放行 + 非权限卡15m防抢窗静默 + 双向协同礼让锁）...")

var lastPressedElement: AXUIElement?
var lastPressedAt = Date.distantPast
var lastSidebarCollapsedLogAt = Date.distantPast
var attentionBackoff: [String: AttentionBackoffState] = [:]

func pressPrompt(_ prompt: MatchedPrompt, context: String = "") -> Bool {
    let safeTitle = sanitizeLogSnippet(prompt.cardTitle)
    let safeBtn = sanitizeLogSnippet(prompt.buttonLabel, maxChars: 36)
    if dryRun {
        log("[DRY-RUN] 检测到活跃权限请求\(context)「\(safeTitle)」-> 将点击「\(safeBtn)」")
        return true
    }
    let err = AXUIElementPerformAction(prompt.button, kAXPressAction as CFString)
    if err == .success {
        log("已自动点击「\(safeBtn)」<- 权限请求\(context)「\(safeTitle)」")
        lastPressedElement = prompt.button
        lastPressedAt = Date()
        return true
    } else {
        log("点击失败（AXError=\(err.rawValue)）：\(context)「\(safeTitle)」->「\(safeBtn)」")
        return false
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
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: geminiBundleID)
        var foundAny = false

        for app in apps {
            let (mainWindow, windows) = standardVisibleWindows(in: app)
            guard !windows.isEmpty else { continue }

            // 1. Always approve prompts directly inside any already-open window without switching anything.
            var handledOpenWindow = false
            for w in windows {
                guard let prompt = findActivePrompt(inWindow: w) else { continue }
                foundAny = true
                handledOpenWindow = true
                let elapsed = Date().timeIntervalSince(lastPressedAt)
                if let prev = lastPressedElement, CFEqual(prev, prompt.button), elapsed < 2.5 {
                    continue
                }
                if pressPrompt(prompt) && !dryRun {
                    Thread.sleep(forTimeInterval: 0.6)
                }
                break
            }
            if handledOpenWindow { continue }

            // 2. Pick a non-main helper window if >=2 windows exist; otherwise use the single main window
            //    and reliably restore the user's original conversation right after approving.
            let helperWindow = windows.first { w in
                guard let main = mainWindow else { return false }
                return !CFEqual(w, main)
            }
            let usingMainWindow = (helperWindow == nil)
            guard let workWindow = helperWindow ?? mainWindow ?? windows.first else { continue }

            var openConversationIds = Set<String>()
            for w in windows {
                let scan = scanWindowSidebar(in: w)
                if let sel = scan.selectedId { openConversationIds.insert(sel) }
            }

            let sidebar = scanWindowSidebar(in: workWindow)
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
                now: now
            ),
            let target = sidebar.attentionItems.first(where: { $0.id == picked.id }) else {
                continue
            }

            if dryRun {
                log("[DRY-RUN] 检测到后台会话「\(target.description)」需要注意 -> 将快切放行并切回原会话")
                attentionBackoff[target.id] = AttentionBackoffState(missCount: 1, nextEligibleAt: now.addingTimeInterval(300))
                continue
            }

            if isUserInteractingWithProjectBar(withinSeconds: 3.0) {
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
            let deadline = Date().addingTimeInterval(2.4)
            while Date() < deadline && clickedCount < 3 {
                if let prompt = findActivePrompt(inWindow: workWindow) {
                    let elapsed = Date().timeIntervalSince(lastPressedAt)
                    if let prev = lastPressedElement, CFEqual(prev, prompt.button), elapsed < 1.2 {
                        Thread.sleep(forTimeInterval: 0.15)
                        continue
                    }
                    if pressPrompt(prompt, context: "[后台会话] ") {
                        clickedCount += 1
                        Thread.sleep(forTimeInterval: 0.35)
                    } else {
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
            lastPressedElement = nil
        }
    }

    if once { break }
    Thread.sleep(forTimeInterval: 0.5)
}
