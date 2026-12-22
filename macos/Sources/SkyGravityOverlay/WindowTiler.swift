import AppKit
import ApplicationServices
import SkyGravityOverlayCore

/// Tiles visible Chrome/Chromium (or frontmost app) windows via macOS Accessibility API
/// and reports their exact top-left-origin screen rects to SkyGravity's `/api/tiles`.
enum WindowTiler {
    private static let chromiumBundleIDs: Set<String> = [
        "com.google.Chrome",
        "org.chromium.Chromium",
        "com.brave.Browser",
        "com.microsoft.edgemac",
        "company.thebrowser.Browser",
    ]

    static func isAccessibilityTrusted() -> Bool {
        AXIsProcessTrusted()
    }

    static func primaryDisplayTopLeftVisibleRect() -> ScreenRect {
        let primaryHeight = Double(NSScreen.screens.first?.frame.height ?? NSScreen.main?.frame.height ?? 900)
        guard let visible = NSScreen.main?.visibleFrame else {
            return ScreenRect(x: 0, y: 0, w: 1440, h: 900)
        }
        let topLeftY = primaryHeight - Double(visible.maxY)
        return ScreenRect(
            x: Double(visible.minX),
            y: topLeftY,
            w: Double(visible.width),
            h: Double(visible.height)
        )
    }

    private static func targetApplications() -> [NSRunningApplication] {
        let running = NSWorkspace.shared.runningApplications.filter { app in
            guard let bid = app.bundleIdentifier else { return false }
            return chromiumBundleIDs.contains(bid)
        }
        if !running.isEmpty {
            return running
        }
        if let front = NSWorkspace.shared.frontmostApplication,
           front.bundleIdentifier != Bundle.main.bundleIdentifier
        {
            return [front]
        }
        return []
    }

    private static func stringAttr(_ el: AXUIElement, _ name: String) -> String {
        var val: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, name as CFString, &val) == .success else { return "" }
        return (val as? String) ?? ""
    }

    private static func boolAttr(_ el: AXUIElement, _ name: String) -> Bool {
        var val: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, name as CFString, &val) == .success else { return false }
        return (val as? Bool) ?? false
    }

    private static func standardWindows(for app: NSRunningApplication) -> [(AXUIElement, String)] {
        let axApp = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(axApp, 0.5)
        var rawWindows: CFTypeRef?
        guard AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &rawWindows) == .success,
              let windows = rawWindows as? [AXUIElement]
        else { return [] }

        var result: [(AXUIElement, String)] = []
        for win in windows {
            AXUIElementSetMessagingTimeout(win, 0.5)
            let subrole = stringAttr(win, kAXSubroleAttribute)
            if !subrole.isEmpty && subrole != "AXStandardWindow" {
                continue
            }
            if boolAttr(win, kAXMinimizedAttribute) {
                continue
            }
            result.append((win, stringAttr(win, kAXTitleAttribute)))
        }
        return result
    }

    private static func setWindowRect(_ win: AXUIElement, rect: ScreenRect) {
        var pt = CGPoint(x: rect.x, y: rect.y)
        var sz = CGSize(width: rect.w, height: rect.h)
        if let posVal = AXValueCreate(.cgPoint, &pt) {
            AXUIElementSetAttributeValue(win, kAXPositionAttribute as CFString, posVal)
        }
        if let sizeVal = AXValueCreate(.cgSize, &sz) {
            AXUIElementSetAttributeValue(win, kAXSizeAttribute as CFString, sizeVal)
        }
    }

    /// Tile up to 6 windows into `region` and return slot->rect metadata for `POST /api/tiles`.
    /// Falls back to virtual tile geometry when Accessibility permission is not yet granted.
    static func tileAndCollectBindings(
        region: TileRegion = .rightHalf,
        layout: String = "auto",
        maxCount: Int = 6
    ) -> (rects: [String: [String: Any]], tiledRealCount: Int) {
        let display = primaryDisplayTopLeftVisibleRect()
        let trusted = isAccessibilityTrusted()

        var targets: [(NSRunningApplication, AXUIElement, String)] = []
        if trusted {
            for app in targetApplications() {
                for (win, title) in standardWindows(for: app) {
                    targets.append((app, win, title))
                    if targets.count >= maxCount { break }
                }
                if targets.count >= maxCount { break }
            }
        }

        let effectiveCount = targets.isEmpty ? max(1, min(6, maxCount)) : targets.count
        let computed = TileLayout.computeTileRects(
            display: display,
            count: effectiveCount,
            region: region,
            layout: layout
        )

        var payload: [String: [String: Any]] = [:]
        if targets.isEmpty {
            for (sid, rect) in computed {
                payload[String(sid)] = [
                    "x": rect.x,
                    "y": rect.y,
                    "w": rect.w,
                    "h": rect.h,
                    "content_inset_top": 78.0,
                ]
            }
            return (payload, 0)
        }

        for (idx, item) in targets.enumerated() {
            let sid = idx + 1
            guard let rect = computed[sid] else { continue }
            let (app, win, title) = item
            setWindowRect(win, rect: rect)
            let isChromium = chromiumBundleIDs.contains(app.bundleIdentifier ?? "")
            payload[String(sid)] = [
                "x": rect.x,
                "y": rect.y,
                "w": rect.w,
                "h": rect.h,
                "content_inset_top": isChromium ? 78.0 : 28.0,
                "pid": Int(app.processIdentifier),
                "app_name": app.localizedName ?? "",
                "title": title,
            ]
        }
        return (payload, targets.count)
    }
}
