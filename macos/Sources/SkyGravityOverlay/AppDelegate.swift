import AppKit
import SkyGravityOverlayCore
import SwiftUI

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem?
    private var overlayPanel: TransparentOverlayPanel?
    private var promptPanel: PromptBarPanel?
    private var hotkeyController: GlobalHotkeyController?
    private var killSwitch: GlobalKillSwitch?
    private var client: OverlaySSEClient!
    private var overlayVisible: Bool = true
    private var previousApp: NSRunningApplication?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApplication.shared.setActivationPolicy(.accessory)

        let rawURL = ProcessInfo.processInfo.environment["SKYGRAVITY_BOARD_URL"] ?? "http://127.0.0.1:8787"
        let baseURL = URL(string: rawURL) ?? URL(string: "http://127.0.0.1:8787")!
        client = OverlaySSEClient(baseURL: baseURL)

        setupOverlayPanel()
        setupPromptPanel()
        setupStatusBar()

        hotkeyController = GlobalHotkeyController { [weak self] in
            Task { @MainActor [weak self] in
                self?.togglePromptBar()
            }
        }
        hotkeyController?.registerControlSpace()

        killSwitch = GlobalKillSwitch { [weak self] in
            Task { @MainActor [weak self] in
                guard let self else { return }
                await self.client.sendStop(reason: "esc_double")
            }
        }
        killSwitch?.start()

        NotificationCenter.default.addObserver(
            self,
            selector: #selector(handleScreenParametersChanged),
            name: NSApplication.didChangeScreenParametersNotification,
            object: nil
        )

        client.start()
    }

    func applicationWillTerminate(_ notification: Notification) {
        killSwitch?.stop()
        hotkeyController?.unregister()
        client?.stop()
    }

    private func setupOverlayPanel() {
        let frame = NSScreen.main?.frame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let primaryHeight = Double(NSScreen.screens.first?.frame.height ?? frame.maxY)
        let topLeftOriginY = primaryHeight - Double(frame.maxY)

        let panel = TransparentOverlayPanel(screenFrame: frame)
        panel.host(
            rootView: MultiCursorCanvasView(
                client: client,
                screenSize: frame.size,
                originX: Double(frame.minX),
                originY: topLeftOriginY
            )
        )
        panel.orderFrontRegardless()
        overlayPanel = panel
    }

    @objc private func handleScreenParametersChanged() {
        guard let panel = overlayPanel, let frame = NSScreen.main?.frame else { return }
        let primaryHeight = Double(NSScreen.screens.first?.frame.height ?? frame.maxY)
        let topLeftOriginY = primaryHeight - Double(frame.maxY)
        panel.updateFrame(to: frame)
        panel.host(
            rootView: MultiCursorCanvasView(
                client: client,
                screenSize: frame.size,
                originX: Double(frame.minX),
                originY: topLeftOriginY
            )
        )
    }

    private func setupPromptPanel() {
        let panel = PromptBarPanel()
        let hosting = NSHostingView(
            rootView: PromptBarView(client: client) { [weak self] in
                self?.hidePromptBar()
            }
        )
        panel.contentView = hosting
        promptPanel = panel
    }

    private func setupStatusBar() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = item.button {
            if let img = NSImage(systemSymbolName: "cursorarrow.rays", accessibilityDescription: "SkyGravity") {
                btn.image = img
            } else {
                btn.title = "SG"
            }
        }

        let menu = NSMenu()
        menu.addItem(withTitle: "入力ポップアップ (⌃Space)", action: #selector(togglePromptBar), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "Chromeウィンドウを右半分にタイル配置", action: #selector(tileRightHalf), keyEquivalent: "")
        menu.addItem(withTitle: "全画面にタイル配置", action: #selector(tileFullScreen), keyEquivalent: "")
        menu.addItem(withTitle: "タイル解除（ボード座標モード）", action: #selector(clearTiles), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "デモ再生（6カーソル＋吹き出し）", action: #selector(playDemo), keyEquivalent: "")
        menu.addItem(withTitle: "オーバーレイ表示 / 非表示", action: #selector(toggleOverlayVisibility), keyEquivalent: "")
        menu.addItem(withTitle: "全スロット待機（青画面）", action: #selector(standbyAll), keyEquivalent: "")
        menu.addItem(withTitle: "緊急停止 (Esc×2)", action: #selector(emergencyStop), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "終了", action: #selector(quitApp), keyEquivalent: "q")
        for mi in menu.items {
            mi.target = self
        }
        item.menu = menu
        statusItem = item
    }

    @objc private func togglePromptBar() {
        guard let panel = promptPanel else { return }
        if panel.isVisible {
            hidePromptBar()
            return
        }
        previousApp = NSWorkspace.shared.frontmostApplication
        if let visible = NSScreen.main?.visibleFrame {
            let x = visible.midX - panel.frame.width * 0.5
            let y = visible.minY + visible.height * 0.62
            panel.setFrameOrigin(NSPoint(x: x, y: y))
        }
        panel.makeKeyAndOrderFront(nil)
        NSApp.activate()
    }

    private func hidePromptBar() {
        promptPanel?.orderOut(nil)
        if let prev = previousApp, prev.bundleIdentifier != Bundle.main.bundleIdentifier {
            prev.activate()
        }
        previousApp = nil
    }

    @objc private func tileRightHalf() {
        let (rects, _) = WindowTiler.tileAndCollectBindings(region: .rightHalf, layout: "auto", maxCount: 6)
        Task {
            await client.sendTiles(rects: rects, region: TileRegion.rightHalf.rawValue, layout: "auto")
        }
    }

    @objc private func tileFullScreen() {
        let (rects, _) = WindowTiler.tileAndCollectBindings(region: .full, layout: "auto", maxCount: 6)
        Task {
            await client.sendTiles(rects: rects, region: TileRegion.full.rawValue, layout: "auto")
        }
    }

    @objc private func clearTiles() {
        Task {
            await client.clearTiles()
        }
    }

    @objc private func playDemo() {
        Task {
            await client.sendDemo(stepDelay: 0.45)
        }
    }

    @objc private func toggleOverlayVisibility() {
        overlayVisible.toggle()
        if overlayVisible {
            overlayPanel?.orderFrontRegardless()
        } else {
            overlayPanel?.orderOut(nil)
        }
    }

    @objc private func standbyAll() {
        Task {
            await client.sendStandbyAll()
        }
    }

    @objc private func emergencyStop() {
        Task {
            await client.sendStop(reason: "menu_stop")
        }
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }
}
