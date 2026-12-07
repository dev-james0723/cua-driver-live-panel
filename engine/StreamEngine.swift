import Foundation
import AppKit
import ApplicationServices
import CoreGraphics
import CoreMedia
import CoreVideo
import ScreenCaptureKit
import VideoToolbox

@_silgen_name("_AXUIElementGetWindow")
func _AXUIElementGetWindow(_ element: AXUIElement, _ outWindow: UnsafeMutablePointer<CGWindowID>) -> AXError

// Binary stdout packet framing:
//   [u8 type][u32be length][payload]
// Types:
//   0x01 = avcC config: [u16be width][u16be height][u32be window_id][avcC bytes]
//   0x02 = H.264 keyframe: [u64be ts_us][AVCC NAL data]
//   0x03 = H.264 delta:    [u64be ts_us][AVCC NAL data]
//   0x05 = JSON event (ready, started, error, action_feedback, windows_list)
//   0x06 = Thumbnail JPEG: [u32be req_id][u32be window_id][jpeg bytes]

final class PacketWriter {
    private let lock = NSLock()
    private let handle = FileHandle.standardOutput

    func write(type: UInt8, payload: Data) {
        lock.lock()
        defer { lock.unlock() }
        var header = Data(capacity: 5)
        header.append(type)
        var lenBE = UInt32(payload.count).bigEndian
        withUnsafeBytes(of: &lenBE) { header.append(contentsOf: $0) }
        handle.write(header)
        handle.write(payload)
    }

    func writeEvent(_ obj: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: obj) else { return }
        write(type: 0x05, payload: data)
    }

    func writeThumb(reqID: UInt32, windowID: UInt32, jpeg: Data) {
        var payload = Data(capacity: 8 + jpeg.count)
        var rBE = reqID.bigEndian
        var wBE = windowID.bigEndian
        withUnsafeBytes(of: &rBE) { payload.append(contentsOf: $0) }
        withUnsafeBytes(of: &wBE) { payload.append(contentsOf: $0) }
        payload.append(jpeg)
        write(type: 0x06, payload: payload)
    }
}

let writer = PacketWriter()

// MARK: - Universal Per-Window Background AX + Optional Full HID Input Engine

final class UniversalInput {
    private var axEnabledPids = Set<pid_t>()
    private var focusedTextByWin: [CGWindowID: AXUIElement] = [:]
    private var lastWebScrollTime: CFAbsoluteTime = 0
    private let lock = NSLock()

    private let keyCodes: [String: CGKeyCode] = [
        "Enter": 36, "Return": 36,
        "Tab": 48, " ": 49, "Space": 49,
        "Backspace": 51, "Escape": 53,
        "Delete": 117,
        "ArrowLeft": 123, "ArrowRight": 124,
        "ArrowDown": 125, "ArrowUp": 126,
        "Home": 115, "End": 119, "PageUp": 116, "PageDown": 121
    ]

    func prepareApp(pid: pid_t) {
        guard pid > 0 else { return }
        lock.lock()
        let already = axEnabledPids.contains(pid)
        if !already { axEnabledPids.insert(pid) }
        lock.unlock()
        if !already {
            let appAX = AXUIElementCreateApplication(pid)
            AXUIElementSetAttributeValue(appAX, "AXManualAccessibility" as CFString, kCFBooleanTrue)
            AXUIElementSetAttributeValue(appAX, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
        }
    }

    // MARK: AX Helpers

    private func axVal(_ el: AXUIElement, _ attr: String) -> CFTypeRef? {
        var v: CFTypeRef?
        return AXUIElementCopyAttributeValue(el, attr as CFString, &v) == .success ? v : nil
    }

    private func axStr(_ el: AXUIElement, _ attr: String) -> String? {
        axVal(el, attr) as? String
    }

    private func axFrame(_ el: AXUIElement) -> CGRect? {
        guard let pVal = axVal(el, kAXPositionAttribute),
              let sVal = axVal(el, kAXSizeAttribute) else { return nil }
        var pt = CGPoint.zero
        var sz = CGSize.zero
        AXValueGetValue(pVal as! AXValue, .cgPoint, &pt)
        AXValueGetValue(sVal as! AXValue, .cgSize, &sz)
        return CGRect(origin: pt, size: sz)
    }

    private func axActions(_ el: AXUIElement) -> [String] {
        var arr: CFArray?
        guard AXUIElementCopyActionNames(el, &arr) == .success, let a = arr as? [String] else { return [] }
        return a
    }

    private func axSettable(_ el: AXUIElement, _ attr: String) -> Bool {
        var b: DarwinBoolean = false
        return AXUIElementIsAttributeSettable(el, attr as CFString, &b) == .success && b.boolValue
    }

    private func extractLabel(_ el: AXUIElement, depth: Int = 0) -> String {
        for attr in [kAXTitleAttribute, kAXDescriptionAttribute, kAXHelpAttribute, kAXValueAttribute] {
            if let s = axStr(el, attr)?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty {
                return String(s.prefix(60))
            }
        }
        if depth < 2, let kids = axVal(el, kAXChildrenAttribute) as? [AXUIElement] {
            for k in kids.prefix(6) {
                let s = extractLabel(k, depth: depth + 1)
                if !s.isEmpty { return s }
            }
        }
        return ""
    }

    private func findAXWindow(pid: pid_t, targetWid: CGWindowID) -> AXUIElement? {
        let app = AXUIElementCreateApplication(pid)
        guard let wins = axVal(app, kAXWindowsAttribute) as? [AXUIElement] else { return nil }
        for w in wins {
            var wid: CGWindowID = 0
            if _AXUIElementGetWindow(w, &wid) == .success && wid == targetWid {
                return w
            }
        }
        return nil
    }

    private func windowBounds(windowID: CGWindowID) -> CGRect? {
        guard let list = CGWindowListCopyWindowInfo([.optionIncludingWindow], windowID) as? [[String: Any]],
              let info = list.first,
              let dict = info[kCGWindowBounds as String] as? NSDictionary else {
            return nil
        }
        var rect = CGRect.zero
        guard CGRectMakeWithDictionaryRepresentation(dict, &rect) else { return nil }
        return rect
    }

    /// Per-window geometric hit-tester: works even when the window is buried behind Antigravity
    /// and never accidentally hits a sibling window of Finder / Terminal / Xcode / ego lite.
    private func hitChainInWindow(_ win: AXUIElement, pt: CGPoint) -> [AXUIElement] {
        struct Cand {
            let chain: [AXUIElement] // [leaf, parent, ..., win]
            let area: CGFloat
            let depth: Int
        }
        var best: Cand?
        var visited = 0
        let nonPruningRoles: Set<String> = [
            "AXWindow", "AXSplitGroup", "AXScrollArea", "AXOutline",
            "AXTable", "AXList", "AXToolbar", "AXGroup", "AXWebArea"
        ]

        func walk(_ el: AXUIElement, ancestors: [AXUIElement], depth: Int) {
            if depth > 18 || visited > 1400 { return }
            visited += 1
            let f = axFrame(el)
            let role = axStr(el, kAXRoleAttribute) ?? ""
            let chain = [el] + ancestors
            if let r = f, r.width > 0, r.height > 0, r.contains(pt) {
                let area = r.width * r.height
                if best == nil || depth > best!.depth || (depth == best!.depth && area < best!.area) {
                    best = Cand(chain: chain, area: area, depth: depth)
                }
            } else if depth > 1, !nonPruningRoles.contains(role), let r = f, r.width > 10, r.height > 10 {
                if !r.insetBy(dx: -6, dy: -6).contains(pt) { return }
            } else if depth > 1, let r = f, r.width > 40, r.height > 40, !r.insetBy(dx: -12, dy: -12).contains(pt) {
                // Even for containers with valid large frames, prune if point is clearly outside
                if role != "AXSplitGroup" && role != "AXWindow" { return }
            }
            if let kids = axVal(el, kAXChildrenAttribute) as? [AXUIElement] {
                for k in kids {
                    walk(k, ancestors: chain, depth: depth + 1)
                }
            }
        }
        walk(win, ancestors: [], depth: 0)
        return best?.chain ?? [win]
    }

    private func attachTargetFields(_ ev: CGEvent, pid: pid_t, windowID: CGWindowID) {
        if let f41 = CGEventField(rawValue: 41) { ev.setIntegerValueField(f41, value: Int64(pid)) }
        if let f51 = CGEventField(rawValue: 51) { ev.setIntegerValueField(f51, value: Int64(windowID)) }
        if let f91 = CGEventField(rawValue: 91) { ev.setIntegerValueField(f91, value: Int64(windowID)) }
        if let f92 = CGEventField(rawValue: 92) { ev.setIntegerValueField(f92, value: Int64(windowID)) }
    }

    // MARK: Optional Full-Control HID Dispatch (only when user explicitly enables Full Mode)

    private func withBriefForeground(pid: pid_t, wid: CGWindowID, body: () -> Void) {
        let prevApp = NSWorkspace.shared.frontmostApplication
        let savedLoc = CGEvent(source: nil)?.location
        if let targetApp = NSRunningApplication(processIdentifier: pid) {
            if let axWin = findAXWindow(pid: pid, targetWid: wid) {
                AXUIElementPerformAction(axWin, kAXRaiseAction as CFString)
            }
            targetApp.activate(options: [])
            Thread.sleep(forTimeInterval: 0.04)
        }
        body()
        Thread.sleep(forTimeInterval: 0.03)
        if let loc = savedLoc {
            CGWarpMouseCursorPosition(loc)
        }
        if let prev = prevApp, prev.processIdentifier != pid {
            prev.activate(options: [])
        }
    }

    // MARK: Entry Point

    func handle(_ msg: [String: Any]) {
        guard let pidNum = msg["pid"] as? Int,
              let widNum = msg["window_id"] as? Int,
              let type = msg["type"] as? String else { return }

        let pid = pid_t(pidNum)
        let wid = CGWindowID(widNum)
        let fullMode = (msg["control_mode"] as? String) == "full"
        prepareApp(pid: pid)

        let nx = max(0.0, min(1.0, (msg["nx"] as? Double) ?? 0.5))
        let ny = max(0.0, min(1.0, (msg["ny"] as? Double) ?? 0.5))

        if type == "key" {
            handleKey(pid: pid, wid: wid, msg: msg, fullMode: fullMode)
            return
        }

        guard let bounds = windowBounds(windowID: wid) else { return }
        let gx = bounds.origin.x + nx * bounds.width
        let gy = bounds.origin.y + ny * bounds.height
        let pt = CGPoint(x: gx, y: gy)

        switch type {
        case "move":
            if let ev = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
                attachTargetFields(ev, pid: pid, windowID: wid)
                ev.postToPid(pid)
            }

        case "down":
            let btn = (msg["button"] as? Int) ?? 0
            let (mType, cgBtn): (CGEventType, CGMouseButton) = btn == 2 ? (.rightMouseDown, .right) : (btn == 1 ? (.otherMouseDown, .center) : (.leftMouseDown, .left))
            if fullMode {
                withBriefForeground(pid: pid, wid: wid) {
                    if let ev = CGEvent(mouseEventSource: nil, mouseType: mType, mouseCursorPosition: pt, mouseButton: cgBtn) {
                        ev.post(tap: .cghidEventTap)
                    }
                }
            } else if let ev = CGEvent(mouseEventSource: nil, mouseType: mType, mouseCursorPosition: pt, mouseButton: cgBtn) {
                ev.setIntegerValueField(.mouseEventClickState, value: 1)
                attachTargetFields(ev, pid: pid, windowID: wid)
                ev.postToPid(pid)
            }

        case "drag":
            if let ev = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDragged, mouseCursorPosition: pt, mouseButton: .left) {
                attachTargetFields(ev, pid: pid, windowID: wid)
                ev.postToPid(pid)
            }

        case "up":
            let btn = (msg["button"] as? Int) ?? 0
            let (mType, cgBtn): (CGEventType, CGMouseButton) = btn == 2 ? (.rightMouseUp, .right) : (btn == 1 ? (.otherMouseUp, .center) : (.leftMouseUp, .left))
            if let ev = CGEvent(mouseEventSource: nil, mouseType: mType, mouseCursorPosition: pt, mouseButton: cgBtn) {
                ev.setIntegerValueField(.mouseEventClickState, value: 1)
                attachTargetFields(ev, pid: pid, windowID: wid)
                ev.postToPid(pid)
            }

        case "click", "dblclick":
            handleClick(pid: pid, wid: wid, pt: pt, isDbl: type == "dblclick", btn: (msg["button"] as? Int) ?? 0, fullMode: fullMode)

        case "wheel":
            handleWheel(pid: pid, wid: wid, pt: pt, dx: (msg["dx"] as? Double) ?? 0, dy: (msg["dy"] as? Double) ?? 0, fullMode: fullMode)

        default:
            break
        }
    }

    // MARK: Universal Click / Double-Click (Finder + Xcode + Electron + AppKit + Full HID)

    private func handleClick(pid: pid_t, wid: CGWindowID, pt: CGPoint, isDbl: Bool, btn: Int, fullMode: Bool) {
        var hitLabel = ""
        var method = "none"

        if let axWin = findAXWindow(pid: pid, targetWid: wid) {
            let chain = hitChainInWindow(axWin, pt: pt)
            for el in chain {
                let lbl = extractLabel(el)
                if !lbl.isEmpty { hitLabel = lbl; break }
            }

            let containerRoles: Set<String> = [
                "AXWindow", "AXApplication", "AXScrollArea", "AXWebArea", "AXSplitGroup", "AXToolbar"
            ]
            let textRoles: Set<String> = [
                "AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"
            ]

            if btn == 2 {
                // Right-click -> AXShowMenu
                for el in chain {
                    if axActions(el).contains(kAXShowMenuAction) {
                        if AXUIElementPerformAction(el, kAXShowMenuAction as CFString) == .success {
                            method = "ax_menu"
                            break
                        }
                    }
                }
            } else if isDbl && btn == 0 {
                // Double-click -> AXOpen (opens Finder folders/files!) -> AXConfirm -> AXPress
                for el in chain {
                    let acts = axActions(el)
                    if acts.contains("AXOpen") {
                        if AXUIElementPerformAction(el, "AXOpen" as CFString) == .success {
                            method = "ax_open"
                            if hitLabel.isEmpty { hitLabel = extractLabel(el) }
                            break
                        }
                    } else if acts.contains(kAXConfirmAction) {
                        if AXUIElementPerformAction(el, kAXConfirmAction as CFString) == .success {
                            method = "ax_confirm"
                            break
                        }
                    }
                }
            } else if btn == 0 {
                // Single left-click universal ladder:
                // 1. Editable text field -> focus + store for background typing
                for el in chain.prefix(4) {
                    let role = axStr(el, kAXRoleAttribute) ?? ""
                    if textRoles.contains(role) && axSettable(el, kAXValueAttribute) {
                        AXUIElementSetAttributeValue(el, kAXFocusedAttribute as CFString, kCFBooleanTrue)
                        lock.lock()
                        focusedTextByWin[wid] = el
                        lock.unlock()
                        method = "ax_focus"
                        break
                    }
                }

                // 2. Pressable control (buttons, links, tabs, checkboxes, Electron buttons, Finder toolbar)
                if method == "none" {
                    for el in chain.prefix(6) {
                        let role = axStr(el, kAXRoleAttribute) ?? ""
                        if !containerRoles.contains(role) && axActions(el).contains(kAXPressAction) {
                            if AXUIElementPerformAction(el, kAXPressAction as CFString) == .success {
                                method = "ax_press"
                                let lbl = extractLabel(el)
                                if !lbl.isEmpty { hitLabel = lbl }
                                break
                            }
                        }
                    }
                }

                // 3. Selectable Row (Finder sidebar, Finder list view, Xcode navigator, Mail, Notes, System Settings!)
                if method == "none" {
                    for (idx, el) in chain.enumerated() {
                        let role = axStr(el, kAXRoleAttribute) ?? ""
                        if role == "AXRow" || role == "AXOutlineRow" {
                            // Prefer setting parent AXOutline/AXTable's AXSelectedRows so Finder navigates cleanly!
                            var selectedViaParent = false
                            for p in chain.dropFirst(idx + 1).prefix(3) {
                                let pRole = axStr(p, kAXRoleAttribute) ?? ""
                                if (pRole == "AXOutline" || pRole == "AXTable") && axSettable(p, kAXSelectedRowsAttribute) {
                                    if AXUIElementSetAttributeValue(p, kAXSelectedRowsAttribute as CFString, [el] as CFArray) == .success {
                                        selectedViaParent = true
                                        break
                                    }
                                }
                            }
                            if selectedViaParent || (axSettable(el, kAXSelectedAttribute) && AXUIElementSetAttributeValue(el, kAXSelectedAttribute as CFString, kCFBooleanTrue) == .success) {
                                method = "ax_select_row"
                                let lbl = extractLabel(el)
                                if !lbl.isEmpty { hitLabel = lbl }
                                break
                            }
                        }
                    }
                }

                // 4. Selectable Icon / Item inside AXList (Finder icon view, galleries)
                if method == "none" {
                    for (idx, el) in chain.enumerated() {
                        let role = axStr(el, kAXRoleAttribute) ?? ""
                        if role == "AXGroup" || role == "AXImage" || role == "AXCell" || role == "AXRadioButton" {
                            for p in chain.dropFirst(idx + 1).prefix(3) {
                                let pRole = axStr(p, kAXRoleAttribute) ?? ""
                                if pRole == "AXList" && axSettable(p, kAXSelectedChildrenAttribute) {
                                    if AXUIElementSetAttributeValue(p, kAXSelectedChildrenAttribute as CFString, [el] as CFArray) == .success {
                                        method = "ax_select_item"
                                        let lbl = extractLabel(el)
                                        if !lbl.isEmpty { hitLabel = lbl }
                                        break
                                    }
                                }
                            }
                            if method != "none" { break }
                        }
                    }
                }
            }
        }

        // 5. Fallback when no AX control matched (e.g. WebGL canvas, custom view, empty area)
        if method == "none" {
            let (downType, upType, cgBtn): (CGEventType, CGEventType, CGMouseButton) =
                btn == 2 ? (.rightMouseDown, .rightMouseUp, .right) :
                (btn == 1 ? (.otherMouseDown, .otherMouseUp, .center) : (.leftMouseDown, .leftMouseUp, .left))
            let clicks = isDbl ? 2 : 1
            if fullMode {
                withBriefForeground(pid: pid, wid: wid) {
                    for c in 1...clicks {
                        if let down = CGEvent(mouseEventSource: nil, mouseType: downType, mouseCursorPosition: pt, mouseButton: cgBtn),
                           let up = CGEvent(mouseEventSource: nil, mouseType: upType, mouseCursorPosition: pt, mouseButton: cgBtn) {
                            down.setIntegerValueField(.mouseEventClickState, value: Int64(c))
                            up.setIntegerValueField(.mouseEventClickState, value: Int64(c))
                            down.post(tap: .cghidEventTap)
                            up.post(tap: .cghidEventTap)
                        }
                    }
                }
                method = "hid_full"
            } else {
                for c in 1...clicks {
                    if let down = CGEvent(mouseEventSource: nil, mouseType: downType, mouseCursorPosition: pt, mouseButton: cgBtn),
                       let up = CGEvent(mouseEventSource: nil, mouseType: upType, mouseCursorPosition: pt, mouseButton: cgBtn) {
                        down.setIntegerValueField(.mouseEventClickState, value: Int64(c))
                        up.setIntegerValueField(.mouseEventClickState, value: Int64(c))
                        attachTargetFields(down, pid: pid, windowID: wid)
                        attachTargetFields(up, pid: pid, windowID: wid)
                        down.postToPid(pid)
                        up.postToPid(pid)
                    }
                }
                method = "bg_no_ax"
            }
        }

        writer.writeEvent([
            "event": "action_feedback",
            "kind": isDbl ? "dblclick" : "click",
            "method": method,
            "label": hitLabel
        ])
    }

    // MARK: Universal 3-Tier Smooth Scroll (AXScrollBar -> AXScrollToVisible -> Full HID / CGEvent)

    private func handleWheel(pid: pid_t, wid: CGWindowID, pt: CGPoint, dx: Double, dy: Double, fullMode: Bool) {
        var method = "none"

        if let axWin = findAXWindow(pid: pid, targetWid: wid) {
            let chain = hitChainInWindow(axWin, pt: pt)
            let horizontal = abs(dx) > abs(dy)
            let primaryDelta = horizontal ? dx : dy

            // Tier 1: Settable native AXScrollBar inside the hit AXScrollArea (Finder, Xcode, Terminal, Notes, Safari!)
            for el in chain {
                if axStr(el, kAXRoleAttribute) == "AXScrollArea" {
                    let sbAttr = horizontal ? kAXHorizontalScrollBarAttribute : kAXVerticalScrollBarAttribute
                    if let sbObj = axVal(el, sbAttr) {
                        let sb = sbObj as! AXUIElement
                        if axSettable(sb, kAXValueAttribute), let cur = axVal(sb, kAXValueAttribute) as? Double {
                            let step = primaryDelta / 1200.0
                            let next = max(0.0, min(1.0, cur + step))
                            if AXUIElementSetAttributeValue(sb, kAXValueAttribute as CFString, next as CFNumber) == .success {
                                method = "ax_scrollbar"
                                break
                            }
                        }
                    }
                }
            }

            // Tier 2: Electron / Chromium AXWebArea AXScrollToVisible (Electron, Slack, Discord, VS Code!)
            if method == "none" && !horizontal && abs(dy) >= 8 {
                let now = CFAbsoluteTimeGetCurrent()
                if now - lastWebScrollTime >= 0.11 {
                    let container = chain.first(where: {
                        let r = axStr($0, kAXRoleAttribute) ?? ""
                        return r == "AXWebArea" || r == "AXScrollArea"
                    }) ?? axWin
                    if let cf = axFrame(container), cf.height > 40 {
                        var candidate: AXUIElement?
                        var bestDist = CGFloat.greatestFiniteMagnitude
                        var scanned = 0
                        let scrollingDown = dy > 0

                        func scan(_ node: AXUIElement, depth: Int) {
                            if depth > 14 || scanned > 280 { return }
                            scanned += 1
                            if axActions(node).contains("AXScrollToVisible"), let f = axFrame(node), f.height > 4 {
                                if scrollingDown && f.minY >= cf.maxY - 24 {
                                    let dist = f.minY - (cf.maxY - 24)
                                    if dist < bestDist { bestDist = dist; candidate = node }
                                } else if !scrollingDown && f.maxY <= cf.minY + 60 {
                                    let dist = (cf.minY + 60) - f.maxY
                                    if dist < bestDist { bestDist = dist; candidate = node }
                                }
                            }
                            if let kids = axVal(node, kAXChildrenAttribute) as? [AXUIElement] {
                                for k in kids { scan(k, depth: depth + 1) }
                            }
                        }
                        scan(container, depth: 0)
                        if let target = candidate {
                            if AXUIElementPerformAction(target, "AXScrollToVisible" as CFString) == .success {
                                lastWebScrollTime = now
                                method = "ax_scroll_to_visible"
                            }
                        }
                    }
                } else {
                    method = "ax_scroll_throttled"
                }
            }
        }

        // Tier 3: Full HID scroll or background CGEvent scroll fallback
        if method == "none" {
            let wy = Int32(max(-500, min(500, -Int(dy.rounded()))))
            let wx = Int32(max(-500, min(500, -Int(dx.rounded()))))
            if fullMode {
                withBriefForeground(pid: pid, wid: wid) {
                    if let ev = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 2, wheel1: wy, wheel2: wx, wheel3: 0) {
                        ev.location = pt
                        ev.post(tap: .cghidEventTap)
                    }
                }
                method = "hid_full"
            } else if let ev = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 2, wheel1: wy, wheel2: wx, wheel3: 0) {
                ev.location = pt
                attachTargetFields(ev, pid: pid, windowID: wid)
                ev.postToPid(pid)
                method = "bg_cgevent_scroll"
            }
        }

        if method != "ax_scroll_throttled" {
            writer.writeEvent(["event": "action_feedback", "kind": "scroll", "method": method, "label": ""])
        }
    }

    // MARK: Universal Keyboard Typing (AXSelectedText/AXValue -> CGEvent -> Full HID)

    private func handleKey(pid: pid_t, wid: CGWindowID, msg: [String: Any], fullMode: Bool) {
        guard let key = msg["key"] as? String else { return }
        let shift = (msg["shift"] as? Bool) == true
        let ctrl = (msg["ctrl"] as? Bool) == true
        let alt = (msg["alt"] as? Bool) == true
        let meta = (msg["meta"] as? Bool) == true
        let plainChar = (key.count == 1 && !ctrl && !meta && !alt)

        // Try direct background AX text editing on focused text field first!
        lock.lock()
        let cachedField = focusedTextByWin[wid]
        lock.unlock()
        if let field = cachedField, !fullMode {
            if plainChar {
                if axSettable(field, kAXSelectedTextAttribute),
                   AXUIElementSetAttributeValue(field, kAXSelectedTextAttribute as CFString, key as CFString) == .success {
                    writer.writeEvent(["event": "action_feedback", "kind": "type", "method": "ax_text", "label": ""])
                    return
                }
                if axSettable(field, kAXValueAttribute) {
                    let cur = axStr(field, kAXValueAttribute) ?? ""
                    if AXUIElementSetAttributeValue(field, kAXValueAttribute as CFString, (cur + key) as CFString) == .success {
                        writer.writeEvent(["event": "action_feedback", "kind": "type", "method": "ax_value", "label": ""])
                        return
                    }
                }
            } else if key == "Backspace", axSettable(field, kAXValueAttribute) {
                var cur = axStr(field, kAXValueAttribute) ?? ""
                if !cur.isEmpty {
                    cur.removeLast()
                    if AXUIElementSetAttributeValue(field, kAXValueAttribute as CFString, cur as CFString) == .success {
                        writer.writeEvent(["event": "action_feedback", "kind": "key", "method": "ax_backspace", "label": ""])
                        return
                    }
                }
            } else if key == "Enter", axActions(field).contains(kAXConfirmAction) {
                if AXUIElementPerformAction(field, kAXConfirmAction as CFString) == .success {
                    writer.writeEvent(["event": "action_feedback", "kind": "key", "method": "ax_confirm", "label": ""])
                    return
                }
            }
        }

        var flags: CGEventFlags = []
        if shift { flags.insert(.maskShift) }
        if ctrl { flags.insert(.maskControl) }
        if alt { flags.insert(.maskAlternate) }
        if meta { flags.insert(.maskCommand) }

        let vkey = keyCodes[key] ?? 0
        let sendCG: (Bool) -> Void = { toHid in
            if let down = CGEvent(keyboardEventSource: nil, virtualKey: vkey, keyDown: true),
               let up = CGEvent(keyboardEventSource: nil, virtualKey: vkey, keyDown: false) {
                down.flags = flags
                up.flags = flags
                if plainChar {
                    let chars = Array(key.utf16)
                    down.keyboardSetUnicodeString(stringLength: chars.count, unicodeString: chars)
                    up.keyboardSetUnicodeString(stringLength: chars.count, unicodeString: chars)
                }
                if toHid {
                    down.post(tap: .cghidEventTap)
                    up.post(tap: .cghidEventTap)
                } else {
                    self.attachTargetFields(down, pid: pid, windowID: wid)
                    self.attachTargetFields(up, pid: pid, windowID: wid)
                    down.postToPid(pid)
                    up.postToPid(pid)
                }
            }
        }

        if fullMode {
            withBriefForeground(pid: pid, wid: wid) { sendCG(true) }
            writer.writeEvent(["event": "action_feedback", "kind": "key", "method": "hid_full", "label": ""])
        } else {
            sendCG(false)
            writer.writeEvent(["event": "action_feedback", "kind": "key", "method": "bg_cgevent_key", "label": ""])
        }
    }
}

// MARK: - Window Inventory & Fast GPU Thumbnail Capture (ScreenCaptureKit)

actor WindowCatalog {
    private let skipApps: Set<String> = [
        "Window Server", "Dock", "Control Center", "Notification Center",
        "Spotlight", "SystemUIServer", "Wallpaper", "TextInputMenuAgent",
        "Cua Driver", "ScreenSharingViewService"
    ]
    private var cachedContent: SCShareableContent?
    private var cachedAt: CFAbsoluteTime = 0

    private func getShareableContent(forceRefresh: Bool = false) async throws -> SCShareableContent {
        let now = CFAbsoluteTimeGetCurrent()
        if !forceRefresh, let hit = cachedContent, (now - cachedAt) < 2.0 {
            return hit
        }
        let fresh = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
        cachedContent = fresh
        cachedAt = CFAbsoluteTimeGetCurrent()
        return fresh
    }

    nonisolated func listWindows(reqID: Int) {
        Task {
            do {
                let content = try await self.getShareableContent(forceRefresh: true)
                var items: [[String: Any]] = []
                for w in content.windows {
                    guard w.windowLayer == 0, w.frame.width >= 140, w.frame.height >= 120 else { continue }
                    let appName = w.owningApplication?.applicationName ?? ""
                    let pid = Int(w.owningApplication?.processID ?? 0)
                    guard pid > 0, !appName.isEmpty, !skipApps.contains(appName) else { continue }
                    if appName.hasPrefix("AutoFill") || appName.contains("Open and Save Panel") { continue }
                    if appName.lowercased() == "ego lite" && !w.isOnScreen { continue }
                    let title = (w.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    if title.isEmpty && !w.isOnScreen { continue }
                    items.append([
                        "window_id": Int(w.windowID),
                        "pid": pid,
                        "app": appName,
                        "title": title.isEmpty ? appName : title,
                        "width": Int(w.frame.width),
                        "height": Int(w.frame.height),
                        "on_screen": w.isOnScreen
                    ])
                }
                writer.writeEvent([
                    "event": "windows_list",
                    "req_id": reqID,
                    "windows": items
                ])
            } catch {
                writer.writeEvent([
                    "event": "windows_list",
                    "req_id": reqID,
                    "windows": [],
                    "error": error.localizedDescription
                ])
            }
        }
    }

    nonisolated func captureThumb(reqID: UInt32, windowID: CGWindowID, maxDim: Int) {
        Task {
            do {
                let content = try await self.getShareableContent(forceRefresh: false)
                guard let win = content.windows.first(where: { $0.windowID == windowID }) else {
                    writer.writeThumb(reqID: reqID, windowID: windowID, jpeg: Data())
                    return
                }
                let filter = SCContentFilter(desktopIndependentWindow: win)
                let cfg = SCStreamConfiguration()
                let scale = min(1.0, Double(maxDim) / max(Double(win.frame.width), Double(win.frame.height)))
                cfg.width = max(64, Int(Double(win.frame.width) * scale))
                cfg.height = max(48, Int(Double(win.frame.height) * scale))
                cfg.showsCursor = false
                let cgImg = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
                let rep = NSBitmapImageRep(cgImage: cgImg)
                let jpg = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.72]) ?? Data()
                writer.writeThumb(reqID: reqID, windowID: windowID, jpeg: jpg)
            } catch {
                writer.writeThumb(reqID: reqID, windowID: windowID, jpeg: Data())
            }
        }
    }
}

// MARK: - 120Hz ScreenCaptureKit + VideoToolbox Hardware H.264 Streamer

final class WindowStreamer: NSObject, SCStreamOutput, SCStreamDelegate {
    private let queue = DispatchQueue(label: "cua.stream.capture", qos: .userInteractive)
    private var stream: SCStream?
    private var session: VTCompressionSession?
    private var currentWindowID: CGWindowID = 0
    private var currentFps: Int = 120
    private var currentWidth: Int32 = 0
    private var currentHeight: Int32 = 0
    private var lastFrameCheck: CFAbsoluteTime = 0
    private var sentConfig = false
    private var forceNextKey = true
    private var startTimeUs: Int64 = 0

    func start(windowID: CGWindowID, fps: Int) {
        Task { await self.switchWindow(windowID: windowID, fps: fps) }
    }

    func stop() {
        Task { await self.teardown() }
    }

    func requestKeyframe() {
        queue.async { [weak self] in
            self?.forceNextKey = true
            self?.sentConfig = false
        }
    }

    private func teardown() async {
        if let s = stream {
            try? await s.stopCapture()
            stream = nil
        }
        queue.sync {
            if let vt = session {
                VTCompressionSessionInvalidate(vt)
                session = nil
            }
            currentWindowID = 0
            currentWidth = 0
            currentHeight = 0
            sentConfig = false
        }
    }

    private func switchWindow(windowID: CGWindowID, fps: Int) async {
        await teardown()
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            guard let win = content.windows.first(where: { $0.windowID == windowID }) else {
                writer.writeEvent(["event": "error", "message": "Window \(windowID) not found in ScreenCaptureKit"])
                return
            }

            let filter = SCContentFilter(desktopIndependentWindow: win)
            let cfg = SCStreamConfiguration()
            let rawW = max(64.0, win.frame.width * 2.0)
            let rawH = max(64.0, win.frame.height * 2.0)
            let scale = min(1.0, 2560.0 / max(rawW, rawH))
            let encW = max(64, (Int(rawW * scale) / 2) * 2)
            let encH = max(64, (Int(rawH * scale) / 2) * 2)

            cfg.width = encW
            cfg.height = encH
            cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(max(30, min(120, fps))))
            cfg.queueDepth = 3
            cfg.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
            cfg.showsCursor = false
            cfg.capturesAudio = false

            queue.sync {
                currentWindowID = windowID
                currentFps = fps
                startTimeUs = Int64(CFAbsoluteTimeGetCurrent() * 1_000_000)
                forceNextKey = true
                sentConfig = false
            }

            let sc = SCStream(filter: filter, configuration: cfg, delegate: self)
            try sc.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
            try await sc.startCapture()
            self.stream = sc
            writer.writeEvent([
                "event": "started",
                "window_id": Int(windowID),
                "width": encW,
                "height": encH,
                "fps": fps
            ])
        } catch {
            writer.writeEvent(["event": "error", "message": "SCStream start failed: \(error.localizedDescription)"])
        }
    }

    private func ensureEncoder(w: Int32, h: Int32) {
        if session != nil && currentWidth == w && currentHeight == h { return }
        if let old = session {
            VTCompressionSessionInvalidate(old)
            session = nil
        }
        let cb: VTCompressionOutputCallback = { refcon, _, status, _, sb in
            guard status == noErr, let sb = sb, let refcon = refcon else { return }
            let me = Unmanaged<WindowStreamer>.fromOpaque(refcon).takeUnretainedValue()
            me.onEncodedSample(sb)
        }
        var vt: VTCompressionSession?
        let status = VTCompressionSessionCreate(
            allocator: nil,
            width: w,
            height: h,
            codecType: kCMVideoCodecType_H264,
            encoderSpecification: nil,
            imageBufferAttributes: nil,
            compressedDataAllocator: nil,
            outputCallback: cb,
            refcon: Unmanaged.passUnretained(self).toOpaque(),
            compressionSessionOut: &vt
        )
        guard status == noErr, let s = vt else { return }
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanTrue)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_ProfileLevel, value: kVTProfileLevel_H264_High_AutoLevel)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_MaxKeyFrameInterval, value: 120 as CFNumber)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_ExpectedFrameRate, value: 120 as CFNumber)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_AverageBitRate, value: 14_000_000 as CFNumber)
        VTCompressionSessionPrepareToEncodeFrames(s)
        session = s
        currentWidth = w
        currentHeight = h
        sentConfig = false
        forceNextKey = true
    }

    private func onEncodedSample(_ sb: CMSampleBuffer) {
        let attachments = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[CFString: Any]]
        let isKey = !(attachments?.first?[kCMSampleAttachmentKey_NotSync] as? Bool ?? false)

        if isKey && !sentConfig {
            if let fmt = CMSampleBufferGetFormatDescription(sb),
               let exts = CMFormatDescriptionGetExtensions(fmt) as? [CFString: Any],
               let atoms = exts[kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms] as? [String: Any],
               let avcc = atoms["avcC"] as? Data {
                var cfgPayload = Data(capacity: 8 + avcc.count)
                var wBE = UInt16(currentWidth).bigEndian
                var hBE = UInt16(currentHeight).bigEndian
                var widBE = UInt32(currentWindowID).bigEndian
                withUnsafeBytes(of: &wBE) { cfgPayload.append(contentsOf: $0) }
                withUnsafeBytes(of: &hBE) { cfgPayload.append(contentsOf: $0) }
                withUnsafeBytes(of: &widBE) { cfgPayload.append(contentsOf: $0) }
                cfgPayload.append(avcc)
                writer.write(type: 0x01, payload: cfgPayload)
                sentConfig = true
            }
        }

        guard sentConfig, let bb = CMSampleBufferGetDataBuffer(sb) else { return }
        var totalLen = 0
        var ptr: UnsafeMutablePointer<Int8>?
        guard CMBlockBufferGetDataPointer(bb, atOffset: 0, lengthAtOffsetOut: nil, totalLengthOut: &totalLen, dataPointerOut: &ptr) == kCMBlockBufferNoErr,
              let rawPtr = ptr, totalLen > 0 else { return }

        let nowUs = max(0, Int64(CFAbsoluteTimeGetCurrent() * 1_000_000) - startTimeUs)
        var framePayload = Data(capacity: 8 + totalLen)
        var tsBE = UInt64(nowUs).bigEndian
        withUnsafeBytes(of: &tsBE) { framePayload.append(contentsOf: $0) }
        framePayload.append(UnsafeBufferPointer(start: UnsafeRawPointer(rawPtr).assumingMemoryBound(to: UInt8.self), count: totalLen))
        writer.write(type: isKey ? 0x02 : 0x03, payload: framePayload)
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, sb.isValid, let pb = CMSampleBufferGetImageBuffer(sb) else { return }
        let w = Int32(CVPixelBufferGetWidth(pb))
        let h = Int32(CVPixelBufferGetHeight(pb))
        guard w >= 16, h >= 16 else { return }
        ensureEncoder(w: w, h: h)
        guard let vt = session else { return }

        var props: CFDictionary? = nil
        if forceNextKey {
            props = [kVTEncodeFrameOptionKey_ForceKeyFrame: kCFBooleanTrue] as CFDictionary
            forceNextKey = false
        }
        let pts = CMSampleBufferGetPresentationTimeStamp(sb)
        VTCompressionSessionEncodeFrame(vt, imageBuffer: pb, presentationTimeStamp: pts, duration: .invalid, frameProperties: props, sourceFrameRefcon: nil, infoFlagsOut: nil)

        // Periodically check if target macOS window resized and adapt SCStreamConfiguration dynamically
        let now = CFAbsoluteTimeGetCurrent()
        if now - lastFrameCheck >= 0.75, currentWindowID != 0 {
            lastFrameCheck = now
            let wid = currentWindowID
            let fps = currentFps
            if let list = CGWindowListCopyWindowInfo([.optionIncludingWindow], wid) as? [[String: Any]],
               let dict = list.first?[kCGWindowBounds as String] as? NSDictionary {
                var rect = CGRect.zero
                if CGRectMakeWithDictionaryRepresentation(dict, &rect), rect.width >= 64, rect.height >= 64 {
                    let rawW = rect.width * 2.0
                    let rawH = rect.height * 2.0
                    let scale = min(1.0, 2560.0 / max(rawW, rawH))
                    let newW = Int32(max(64, (Int(rawW * scale) / 2) * 2))
                    let newH = Int32(max(64, (Int(rawH * scale) / 2) * 2))
                    if abs(newW - currentWidth) >= 8 || abs(newH - currentHeight) >= 8 {
                        let newCfg = SCStreamConfiguration()
                        newCfg.width = Int(newW)
                        newCfg.height = Int(newH)
                        newCfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(max(30, min(120, fps))))
                        newCfg.queueDepth = 3
                        newCfg.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
                        newCfg.showsCursor = false
                        newCfg.capturesAudio = false
                        Task { try? await stream.updateConfiguration(newCfg) }
                    }
                }
            }
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        writer.writeEvent(["event": "stopped", "message": error.localizedDescription])
    }
}

// MARK: - Main Entrypoint

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)
_ = CGMainDisplayID()

let streamer = WindowStreamer()
let input = UniversalInput()
let catalog = WindowCatalog()
let inputQueue = DispatchQueue(label: "cua.stream.input", qos: .userInteractive)

DispatchQueue.global(qos: .userInteractive).async {
    while let line = readLine() {
        guard let data = line.data(using: .utf8),
              let msg = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let cmd = msg["cmd"] as? String else { continue }

        switch cmd {
        case "watch":
            if let wid = msg["window_id"] as? Int {
                let fps = (msg["fps"] as? Int) ?? 120
                if let pid = msg["pid"] as? Int, pid > 0 {
                    inputQueue.async { input.prepareApp(pid: pid_t(pid)) }
                }
                streamer.start(windowID: CGWindowID(wid), fps: fps)
            }
        case "stop":
            streamer.stop()
        case "keyframe":
            streamer.requestKeyframe()
        case "input":
            inputQueue.async {
                input.handle(msg)
            }
        case "list_windows":
            let reqID = (msg["req_id"] as? Int) ?? 0
            catalog.listWindows(reqID: reqID)
        case "thumb":
            if let reqID = msg["req_id"] as? Int, let wid = msg["window_id"] as? Int {
                let maxDim = (msg["max_dim"] as? Int) ?? 420
                catalog.captureThumb(reqID: UInt32(reqID), windowID: CGWindowID(wid), maxDim: maxDim)
            }
        case "quit":
            exit(0)
        default:
            break
        }
    }
    exit(0)
}

writer.writeEvent(["event": "ready"])
app.run()
