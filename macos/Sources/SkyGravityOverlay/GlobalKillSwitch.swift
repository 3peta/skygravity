import AppKit
import SkyGravityOverlayCore

/// Global + local `Esc × 2` kill switch backed by `DoubleEscDetector`.
final class GlobalKillSwitch {
    private let detector = DoubleEscDetector(windowSeconds: 0.65)
    private let onTrigger: () -> Void
    private var globalMonitor: Any?
    private var localMonitor: Any?

    init(onTrigger: @escaping () -> Void) {
        self.onTrigger = onTrigger
    }

    func start() {
        guard globalMonitor == nil, localMonitor == nil else { return }
        globalMonitor = NSEvent.addGlobalMonitorForEvents(matching: .keyDown) { [weak self] event in
            self?.handleKeyDown(event)
        }
        localMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            self?.handleKeyDown(event)
            return event
        }
    }

    func stop() {
        if let g = globalMonitor {
            NSEvent.removeMonitor(g)
            globalMonitor = nil
        }
        if let l = localMonitor {
            NSEvent.removeMonitor(l)
            localMonitor = nil
        }
        detector.reset()
    }

    private func handleKeyDown(_ event: NSEvent) {
        // macOS virtual key code 53 = Escape
        guard event.keyCode == 53 else { return }
        let now = ProcessInfo.processInfo.systemUptime
        if detector.registerEscape(at: now) {
            DispatchQueue.main.async { [weak self] in
                self?.onTrigger()
            }
        }
    }

    deinit {
        stop()
    }
}
