import Cocoa
import Foundation
import WebKit
import Darwin

final class NonActivatingPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

struct HitRect: Equatable {
    let x: CGFloat
    let y: CGFloat
    let w: CGFloat
    let h: CGFloat

    func contains(px: CGFloat, py: CGFloat) -> Bool {
        return px >= x && px <= (x + w) && py >= y && py <= (y + h)
    }
}

final class HUDController: NSObject, WKScriptMessageHandler, WKNavigationDelegate {
    private let baseStageSize = NSSize(width: 420, height: 590)
    private let hudAppURL = URL(string: "http://127.0.0.1:8789/dashboard/hud-app/index.html")!
    private let hudApiURL = URL(string: "http://127.0.0.1:8789/dashboard/api/hud")!
    private let hudStopURL = URL(string: "http://127.0.0.1:8789/dashboard/api/hud_stop")!
    private let dashURL = URL(string: "http://127.0.0.1:8789/dashboard")!

    private var panel: NonActivatingPanel!
    private var webView: WKWebView!

    private var activeHitRects: [HitRect] = []
    private var currentZoom: CGFloat = 1.0
    private var webReady: Bool = false
    private var isReloadingPage: Bool = false

    private var isDraggingWindow: Bool = false
    private var dragStartMouse: NSPoint = .zero
    private var dragStartOrigin: NSPoint = .zero

    private var lastDockX: String = ""
    private var lastDockY: String = ""
    private var lastCheckedMouse: NSPoint = NSPoint(x: -99999, y: -99999)
    private var lastGazeMouse: NSPoint = .zero
    private var lastGazeSentAt: TimeInterval = 0
    private var gazeWasNear: Bool = false

    private var latestRawPayload: String = ""
    private var lastPushedSignature: String = ""
    private var isBackendActive: Bool = false
    private var lastBackendActiveAt: Date = .distantPast
    private var pollInFlight: Bool = false

    private var hitTimer: Timer?
    private var hitTimerInterval: TimeInterval = 0
    private var pollTimer: Timer?
    private var urlSession: URLSession!

    private var statusItem: NSStatusItem?
    private var hideEdgeMenuItem: NSMenuItem?
    private var hideFullMenuItem: NSMenuItem?
    private var isCompanionHidden: Bool = false
    private var isCompletelyOrderedOut: Bool = false
    private var savedPreHideOrigin: NSPoint? = nil

    func start() {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 1.6
        cfg.timeoutIntervalForResource = 2.4
        cfg.httpMaximumConnectionsPerHost = 2
        urlSession = URLSession(configuration: cfg)

        let savedZoom = UserDefaults.standard.double(forKey: "hakimi_hud_zoom")
        if savedZoom >= 0.75 && savedZoom <= 1.35 {
            currentZoom = CGFloat(savedZoom)
        }

        let initSize = NSSize(
            width: round(baseStageSize.width * currentZoom),
            height: round(baseStageSize.height * currentZoom)
        )
        let screenFrame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)

        var initOrigin = NSPoint(
            x: screenFrame.maxX - initSize.width - 8,
            y: screenFrame.minY + 8
        )
        if UserDefaults.standard.object(forKey: "hakimi_hud_x") != nil {
            let sx = CGFloat(UserDefaults.standard.double(forKey: "hakimi_hud_x"))
            let sy = CGFloat(UserDefaults.standard.double(forKey: "hakimi_hud_y"))
            initOrigin = clampOrigin(NSPoint(x: sx, y: sy), size: initSize)
        }

        panel = NonActivatingPanel(
            contentRect: NSRect(origin: initOrigin, size: initSize),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.isFloatingPanel = true
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.isMovableByWindowBackground = false
        panel.hidesOnDeactivate = false
        panel.ignoresMouseEvents = true

        let wkConfig = WKWebViewConfiguration()
        wkConfig.userContentController.add(self, name: "hudBridge")
        wkConfig.suppressesIncrementalRendering = false

        webView = WKWebView(frame: NSRect(origin: .zero, size: initSize), configuration: wkConfig)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.setValue(false, forKey: "drawsBackground")
        if #available(macOS 11.0, *) {
            webView.pageZoom = currentZoom
        }

        panel.contentView = webView
        panel.orderFrontRegardless()

        setupStatusBarMenu()
        loadHudWebApp()

        setHitTimerRate(dragging: false)
        pollHud()
    }

    private func setHitTimerRate(dragging: Bool) {
        let target: TimeInterval = dragging ? 0.016 : 0.040
        if abs(hitTimerInterval - target) < 0.001 && hitTimer != nil {
            return
        }
        hitTimer?.invalidate()
        hitTimerInterval = target
        let t = Timer.scheduledTimer(withTimeInterval: target, repeats: true) { [weak self] _ in
            self?.tickMouseAndHitTest()
        }
        RunLoop.main.add(t, forMode: .common)
        hitTimer = t
    }

    private func scheduleNextPoll(interval: TimeInterval) {
        pollTimer?.invalidate()
        let pt = Timer.scheduledTimer(withTimeInterval: interval, repeats: false) { [weak self] _ in
            self?.pollHud()
        }
        RunLoop.main.add(pt, forMode: .common)
        pollTimer = pt
    }

    private func loadHudWebApp() {
        guard !isReloadingPage else { return }
        isReloadingPage = true
        var req = URLRequest(url: hudAppURL)
        req.cachePolicy = .reloadIgnoringLocalCacheData
        webView.load(req)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        isReloadingPage = false
        if #available(macOS 11.0, *) {
            webView.pageZoom = currentZoom
        }
        syncScreenPlacement(force: true)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        isReloadingPage = false
        retryLoadLater()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        isReloadingPage = false
        retryLoadLater()
    }

    private func retryLoadLater() {
        webReady = false
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            self?.loadHudWebApp()
        }
    }

    private func screenForPoint(_ pt: NSPoint) -> NSScreen? {
        for s in NSScreen.screens {
            if s.frame.insetBy(dx: -40, dy: -40).contains(pt) {
                return s
            }
        }
        return NSScreen.main ?? NSScreen.screens.first
    }

    private func clampOrigin(_ origin: NSPoint, size: NSSize) -> NSPoint {
        let center = NSPoint(x: origin.x + size.width * 0.5, y: origin.y + size.height * 0.5)
        let vis = screenForPoint(center)?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let minX = vis.minX - size.width * 0.36
        let maxX = vis.maxX - size.width * 0.64
        let minY = vis.minY - 10
        let maxY = vis.maxY - size.height * 0.44
        return NSPoint(
            x: min(max(origin.x, minX), max(minX, maxX)),
            y: min(max(origin.y, minY), max(minY, maxY))
        )
    }

    private func saveWindowPlacement() {
        let f = panel.frame
        UserDefaults.standard.set(Double(f.origin.x), forKey: "hakimi_hud_x")
        UserDefaults.standard.set(Double(f.origin.y), forKey: "hakimi_hud_y")
        UserDefaults.standard.set(Double(currentZoom), forKey: "hakimi_hud_zoom")
    }

    private func syncScreenPlacement(force: Bool = false) {
        let f = panel.frame
        let center = NSPoint(x: f.midX, y: f.midY)
        let vis = screenForPoint(center)?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)

        let dockX = (f.midX < vis.minX + vis.width * 0.45) ? "left" : "right"
        let dockY = (f.maxY > vis.maxY + 14) ? "top" : "bottom"

        if !force && dockX == lastDockX && dockY == lastDockY {
            return
        }
        lastDockX = dockX
        lastDockY = dockY
        let js = "window.__updateScreenPlacement && window.__updateScreenPlacement({dockX:'\(dockX)',dockY:'\(dockY)'});"
        webView.evaluateJavaScript(js, completionHandler: nil)
    }

    private func applyZoom(_ newZoom: CGFloat) {
        let clamped = min(1.25, max(0.80, newZoom))
        let oldFrame = panel.frame
        currentZoom = clamped
        let newSize = NSSize(
            width: round(baseStageSize.width * currentZoom),
            height: round(baseStageSize.height * currentZoom)
        )
        var newOrigin = NSPoint(
            x: (lastDockX == "left") ? oldFrame.minX : (oldFrame.maxX - newSize.width),
            y: (lastDockY == "top") ? (oldFrame.maxY - newSize.height) : oldFrame.minY
        )
        newOrigin = clampOrigin(newOrigin, size: newSize)
        panel.setFrame(NSRect(origin: newOrigin, size: newSize), display: true, animate: false)
        if #available(macOS 11.0, *) {
            webView.pageZoom = currentZoom
        }
        saveWindowPlacement()
        syncScreenPlacement(force: true)
    }

    private func evaluateHitTest(at mouse: NSPoint) {
        let f = panel.frame
        var insideInteractive = false
        if webReady && f.insetBy(dx: -2, dy: -2).contains(mouse) {
            let localPtX = mouse.x - f.minX
            let localPtY = f.maxY - mouse.y
            let cssX = localPtX / max(0.5, currentZoom)
            let cssY = localPtY / max(0.5, currentZoom)
            for r in activeHitRects {
                if r.contains(px: cssX, py: cssY) {
                    insideInteractive = true
                    break
                }
            }
        }
        let shouldIgnore = !insideInteractive
        if panel.ignoresMouseEvents != shouldIgnore {
            panel.ignoresMouseEvents = shouldIgnore
        }
    }

    private func tickMouseAndHitTest() {
        if isCompletelyOrderedOut {
            return
        }
        let mouse = NSEvent.mouseLocation

        if isDraggingWindow {
            if (NSEvent.pressedMouseButtons & 1) == 0 {
                isDraggingWindow = false
                setHitTimerRate(dragging: false)
                saveWindowPlacement()
                syncScreenPlacement(force: true)
            } else {
                let f = panel.frame
                let dx = mouse.x - dragStartMouse.x
                let dy = mouse.y - dragStartMouse.y
                let cand = clampOrigin(NSPoint(x: dragStartOrigin.x + dx, y: dragStartOrigin.y + dy), size: f.size)
                if abs(cand.x - f.origin.x) > 0.25 || abs(cand.y - f.origin.y) > 0.25 {
                    panel.setFrameOrigin(cand)
                    syncScreenPlacement(force: false)
                }
                if panel.ignoresMouseEvents {
                    panel.ignoresMouseEvents = false
                }
                lastCheckedMouse = mouse
                return
            }
        }

        // Fast short-circuit: zero CPU and zero XPC IPC when cursor is stationary
        if abs(mouse.x - lastCheckedMouse.x) < 0.45 && abs(mouse.y - lastCheckedMouse.y) < 0.45 {
            return
        }
        lastCheckedMouse = mouse
        evaluateHitTest(at: mouse)

        if isCompanionHidden || !webReady {
            return
        }

        let now = Date().timeIntervalSince1970
        if (now - lastGazeSentAt) >= 0.055 {
            let moved = hypot(mouse.x - lastGazeMouse.x, mouse.y - lastGazeMouse.y)
            if moved > 3.5 {
                lastGazeMouse = mouse
                lastGazeSentAt = now
                let f = panel.frame
                let charCenterX = (lastDockX == "left") ? (f.minX + 150 * currentZoom) : (f.maxX - 150 * currentZoom)
                let charCenterY = (lastDockY == "top") ? (f.maxY - 155 * currentZoom) : (f.minY + 165 * currentZoom)
                let dist = hypot(mouse.x - charCenterX, mouse.y - charCenterY)
                if dist < 560 {
                    gazeWasNear = true
                    let nx = max(-1.0, min(1.0, (mouse.x - charCenterX) / 260.0))
                    let ny = max(-1.0, min(1.0, (mouse.y - charCenterY) / 220.0))
                    let js = String(format: "window.__onGlobalCursor && window.__onGlobalCursor(%.3f, %.3f);", nx, ny)
                    webView.evaluateJavaScript(js, completionHandler: nil)
                } else if gazeWasNear {
                    gazeWasNear = false
                    webView.evaluateJavaScript("window.__onGlobalCursor && window.__onGlobalCursor(0, 0);", completionHandler: nil)
                }
            }
        }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "hudBridge", let dict = message.body as? [String: Any],
              let mtype = dict["type"] as? String else { return }

        switch mtype {
        case "ready":
            webReady = true
            lastPushedSignature = ""
            if let z = dict["zoom"] as? Double, abs(CGFloat(z) - currentZoom) > 0.02 {
                applyZoom(CGFloat(z))
            } else {
                syncScreenPlacement(force: true)
            }
            if !latestRawPayload.isEmpty {
                pushPayloadToWeb(latestRawPayload)
            }

        case "hitRects":
            var parsed: [HitRect] = []
            if let arr = dict["rects"] as? [[String: Any]] {
                for item in arr {
                    let x = CGFloat((item["x"] as? NSNumber)?.doubleValue ?? 0)
                    let y = CGFloat((item["y"] as? NSNumber)?.doubleValue ?? 0)
                    let w = CGFloat((item["w"] as? NSNumber)?.doubleValue ?? 0)
                    let h = CGFloat((item["h"] as? NSNumber)?.doubleValue ?? 0)
                    if w > 1 && h > 1 {
                        parsed.append(HitRect(x: x, y: y, w: w, h: h))
                    }
                }
            }
            if parsed != activeHitRects {
                activeHitRects = parsed
                evaluateHitTest(at: NSEvent.mouseLocation)
            }

        case "dragStart":
            isDraggingWindow = true
            dragStartMouse = NSEvent.mouseLocation
            dragStartOrigin = panel.frame.origin
            panel.ignoresMouseEvents = false
            setHitTimerRate(dragging: true)

        case "dragEnd":
            if isDraggingWindow {
                isDraggingWindow = false
                setHitTimerRate(dragging: false)
                saveWindowPlacement()
                syncScreenPlacement(force: true)
            }

        case "setZoom":
            if let z = (dict["scale"] as? NSNumber)?.doubleValue {
                applyZoom(CGFloat(z))
            }

        case "openDashboard":
            NSWorkspace.shared.open(dashURL)

        case "setHidden":
            let wantHidden = (dict["hidden"] as? Bool) ?? false
            applyEdgeHiddenState(wantHidden, tellWeb: false)

        case "stopBg":
            if let instance = dict["instance_id"] as? String, !instance.isEmpty,
               let project = dict["project"] as? String, let name = dict["name"] as? String {
                triggerStopBg(instance: instance, project: project, name: name)
            }

        default:
            break
        }
    }

    private func setupStatusBarMenu() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = item.button {
            btn.title = "✦"
            btn.toolTip = "Gemini 猫娘思考伴侣"
        }
        let menu = NSMenu()

        let edgeItem = NSMenuItem(title: "隐藏至屏幕边缘", action: #selector(onToggleEdgeHide), keyEquivalent: "")
        edgeItem.target = self
        menu.addItem(edgeItem)
        self.hideEdgeMenuItem = edgeItem

        let fullItem = NSMenuItem(title: "彻底隐藏（仅保留菜单栏星标）", action: #selector(onToggleCompleteHide), keyEquivalent: "")
        fullItem.target = self
        menu.addItem(fullItem)
        self.hideFullMenuItem = fullItem

        menu.addItem(NSMenuItem.separator())

        let bubbleItem = NSMenuItem(title: "显示 / 收起头顶思考视窗", action: #selector(onToggleBubble), keyEquivalent: "")
        bubbleItem.target = self
        menu.addItem(bubbleItem)

        let resetItem = NSMenuItem(title: "重置回右下角默认位置", action: #selector(onResetPosition), keyEquivalent: "")
        resetItem.target = self
        menu.addItem(resetItem)

        let dashItem = NSMenuItem(title: "打开本机控制台 (:8789/dashboard)", action: #selector(onOpenDashboard), keyEquivalent: "")
        dashItem.target = self
        menu.addItem(dashItem)

        item.menu = menu
        self.statusItem = item
        refreshMenuTitles()
    }

    private func refreshMenuTitles() {
        if isCompletelyOrderedOut {
            hideEdgeMenuItem?.title = "唤醒 Gemini 猫娘"
            hideFullMenuItem?.state = .on
        } else if isCompanionHidden {
            hideEdgeMenuItem?.title = "唤醒 Gemini 猫娘"
            hideFullMenuItem?.state = .off
        } else {
            hideEdgeMenuItem?.title = "隐藏至屏幕边缘"
            hideFullMenuItem?.state = .off
        }
    }

    private func applyEdgeHiddenState(_ wantHidden: Bool, tellWeb: Bool) {
        if isCompletelyOrderedOut && !wantHidden {
            isCompletelyOrderedOut = false
            panel.orderFrontRegardless()
        }
        if wantHidden == isCompanionHidden {
            refreshMenuTitles()
            return
        }
        isCompanionHidden = wantHidden
        let f = panel.frame
        let vis = screenForPoint(NSPoint(x: f.midX, y: f.midY))?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)

        if wantHidden {
            savedPreHideOrigin = f.origin
            let dockLeft = (f.midX < vis.minX + vis.width * 0.45)
            let edgeX = dockLeft ? vis.minX : (vis.maxX - f.width)
            let clampedY = min(max(f.origin.y, vis.minY), max(vis.minY, vis.maxY - f.height))
            panel.setFrameOrigin(NSPoint(x: edgeX, y: clampedY))
            syncScreenPlacement(force: true)
        } else {
            if let prev = savedPreHideOrigin {
                panel.setFrameOrigin(clampOrigin(prev, size: f.size))
                savedPreHideOrigin = nil
            }
            panel.orderFrontRegardless()
            syncScreenPlacement(force: true)
            lastPushedSignature = ""
            pollHud()
        }

        if tellWeb && webReady {
            let flag = wantHidden ? "true" : "false"
            webView.evaluateJavaScript("window.__setCompanionHidden && window.__setCompanionHidden(\(flag));", completionHandler: nil)
        }
        refreshMenuTitles()
    }

    @objc private func onToggleEdgeHide() {
        if isCompletelyOrderedOut {
            isCompletelyOrderedOut = false
            panel.orderFrontRegardless()
            applyEdgeHiddenState(false, tellWeb: true)
            lastPushedSignature = ""
            pollHud()
            return
        }
        applyEdgeHiddenState(!isCompanionHidden, tellWeb: true)
    }

    @objc private func onToggleCompleteHide() {
        if isCompletelyOrderedOut {
            isCompletelyOrderedOut = false
            panel.orderFrontRegardless()
            applyEdgeHiddenState(false, tellWeb: true)
            lastPushedSignature = ""
            pollHud()
        } else {
            isCompletelyOrderedOut = true
            panel.ignoresMouseEvents = true
            panel.orderOut(nil)
            refreshMenuTitles()
        }
    }

    @objc private func onToggleBubble() {
        if isCompletelyOrderedOut || isCompanionHidden {
            onToggleEdgeHide()
        }
        webView.evaluateJavaScript("window.__toggleBubbleFromMenu && window.__toggleBubbleFromMenu();", completionHandler: nil)
    }

    @objc private func onResetPosition() {
        isCompletelyOrderedOut = false
        if isCompanionHidden {
            applyEdgeHiddenState(false, tellWeb: true)
        }
        let vis = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let sz = panel.frame.size
        savedPreHideOrigin = nil
        panel.setFrameOrigin(NSPoint(x: vis.maxX - sz.width - 8, y: vis.minY + 8))
        panel.orderFrontRegardless()
        saveWindowPlacement()
        syncScreenPlacement(force: true)
        refreshMenuTitles()
    }

    @objc private func onOpenDashboard() {
        NSWorkspace.shared.open(dashURL)
    }

    private func triggerStopBg(instance: String, project: String, name: String) {
        let alert = NSAlert()
        alert.messageText = "停止后台任务？"
        alert.informativeText = "项目　\(project)\n任务　\(name)"
        alert.addButton(withTitle: "取消")
        alert.addButton(withTitle: "停止")
        guard alert.runModal() == .alertSecondButtonReturn else { return }

        var req = URLRequest(url: hudStopURL, timeoutInterval: 8)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("native-macos-hud", forHTTPHeaderField: "X-Fast-Hud-Client")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["instance_id": instance])
        URLSession.shared.dataTask(with: req) { [weak self] data, response, _ in
            let result = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let stopped = (response as? HTTPURLResponse)?.statusCode == 200 &&
                result?["ok"] as? Bool == true && result?["stopped"] as? Bool == true
            let reason = result?["error"] as? String ?? "请在控制台确认任务状态。"
            DispatchQueue.main.async {
                if !stopped {
                    let error = NSAlert()
                    error.messageText = "未确认停止 \(name)"
                    error.informativeText = reason
                    error.runModal()
                }
                self?.lastPushedSignature = ""
                self?.pollHud()
            }
        }.resume()
    }

    private func pushPayloadToWeb(_ rawJson: String) {
        guard webReady else { return }
        webView.evaluateJavaScript("window.__applyHudState && window.__applyHudState(\(rawJson));", completionHandler: nil)
    }

    private func semanticSignature(of obj: [String: Any]) -> String {
        let active = (obj["active"] as? Bool) ?? false
        if active {
            // Always push live updates while tools are actively executing
            return "active-\(Date().timeIntervalSince1970)"
        }
        let bgs = (obj["running_bg"] as? [[String: Any]]) ?? []
        if !bgs.isEmpty {
            let bgSig = bgs.map { "\($0["instance_id"] ?? ""):\($0["tail"] ?? ""):\(Int(($0["elapsed_sec"] as? Double) ?? 0))" }.joined(separator: "|")
            return "bg-\(bgSig)"
        }
        let comp = (obj["companion"] as? [String: Any]) ?? [:]
        let mood = (comp["mood"] as? String) ?? "idle"
        let lastEpoch = (comp["last_epoch_ms"] as? NSNumber)?.int64Value ?? 0
        return "idle-\(mood)-\(lastEpoch)"
    }

    private func pollHud() {
        if isCompletelyOrderedOut {
            scheduleNextPoll(interval: 3.0)
            return
        }
        if pollInFlight {
            scheduleNextPoll(interval: 0.5)
            return
        }
        pollInFlight = true
        var req = URLRequest(url: hudApiURL)
        req.timeoutInterval = 1.5
        urlSession.dataTask(with: req) { [weak self] data, resp, err in
            guard let self = self else { return }
            DispatchQueue.main.async {
                self.pollInFlight = false
                guard err == nil,
                      let http = resp as? HTTPURLResponse, http.statusCode == 200,
                      let data = data,
                      let rawStr = String(data: data, encoding: .utf8),
                      let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
                    if self.lastPushedSignature != "err" {
                        self.lastPushedSignature = "err"
                        self.latestRawPayload = #"{"ok":false}"#
                        self.pushPayloadToWeb(#"{"ok":false}"#)
                    }
                    if !self.webReady && !self.isReloadingPage {
                        self.loadHudWebApp()
                    }
                    self.scheduleNextPoll(interval: 1.5)
                    return
                }

                if !self.webReady && !self.isReloadingPage {
                    self.loadHudWebApp()
                }

                let active = (obj["active"] as? Bool) ?? false
                let bgs = (obj["running_bg"] as? [[String: Any]]) ?? []
                self.isBackendActive = active
                if active {
                    self.lastBackendActiveAt = Date()
                }

                self.latestRawPayload = rawStr
                let sig = self.semanticSignature(of: obj)
                if sig != self.lastPushedSignature {
                    self.lastPushedSignature = sig
                    self.pushPayloadToWeb(rawStr)
                }

                let recentIdle = Date().timeIntervalSince(self.lastBackendActiveAt)
                let nextInterval: TimeInterval
                if self.isCompanionHidden {
                    nextInterval = 2.40
                } else if active {
                    nextInterval = 0.18
                } else if recentIdle < 6.0 || !bgs.isEmpty {
                    nextInterval = 0.45
                } else {
                    nextInterval = 1.15
                }
                self.scheduleNextPoll(interval: nextInterval)
            }
        }.resume()
    }
}

let lockFd = open("/tmp/fast-thought-hud.lock", O_CREAT | O_RDWR, 0o600)
if lockFd < 0 || flock(lockFd, LOCK_EX | LOCK_NB) != 0 {
    exit(0)
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let controller = HUDController()
controller.start()
app.run()
