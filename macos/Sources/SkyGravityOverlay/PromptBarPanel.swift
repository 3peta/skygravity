import AppKit
import Carbon
import SwiftUI

/// Floating Japanese prompt popup panel (`⌃Space`) that takes key focus only while visible.
final class PromptBarPanel: NSPanel {
    init() {
        super.init(
            contentRect: NSRect(x: 0, y: 0, width: 560, height: 104),
            styleMask: [.nonactivatingPanel, .borderless, .fullSizeContentView],
            backing: .buffered,
            defer: true
        )
        isFloatingPanel = true
        level = NSWindow.Level(rawValue: NSWindow.Level.floating.rawValue + 1)
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        hidesOnDeactivate = false
        sharingType = .none
    }

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}

struct PromptBarView: View {
    @ObservedObject var client: OverlaySSEClient
    let onClose: @MainActor () -> Void

    @State private var inputText: String = ""
    @State private var feedback: String = "信楽（ローカル音声）連携: POST /api/prompt · Escで閉じる"
    @State private var isInstant: Bool = false
    @FocusState private var isFocused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Image(systemName: "sparkles")
                    .font(.system(size: 16, weight: .bold))
                    .foregroundStyle(Color(red: 0.22, green: 0.74, blue: 0.97))

                TextField("日本語で指示（例: 下にスクロール / 右半分に並べて / Apple Watchを調べて）", text: $inputText)
                    .textFieldStyle(.plain)
                    .font(.system(size: 15, weight: .medium))
                    .foregroundStyle(.white)
                    .focused($isFocused)
                    .onSubmit {
                        submit()
                    }

                Button("送信") {
                    submit()
                }
                .buttonStyle(.borderedProminent)
                .tint(Color(red: 0.01, green: 0.52, blue: 0.78))
            }

            HStack {
                Text(feedback)
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(isInstant ? Color(red: 0.53, green: 0.94, blue: 0.67) : Color.white.opacity(0.68))
                    .lineLimit(1)
                Spacer()
                Text("⌃Space")
                    .font(.system(size: 10, weight: .bold, design: .monospaced))
                    .foregroundStyle(Color.white.opacity(0.55))
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .background(Color(red: 0.04, green: 0.08, blue: 0.16).opacity(0.95), in: RoundedRectangle(cornerRadius: 16))
        .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color(red: 0.22, green: 0.74, blue: 0.97).opacity(0.55), lineWidth: 1.5))
        .padding(8)
        .onAppear {
            isFocused = true
        }
        .onExitCommand {
            onClose()
        }
    }

    @MainActor
    private func submit() {
        let trimmed = inputText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            onClose()
            return
        }
        inputText = ""
        Task { @MainActor in
            if let resp = await client.sendPrompt(trimmed, source: "popup") {
                if resp.matchedInstant == true {
                    let ms = String(format: "%.2f", resp.latencyMs ?? 0.0)
                    isInstant = true
                    feedback = "0ms即応 (\(resp.intent ?? "instant"), \(ms)ms): \(resp.thoughtLine ?? "実行")"
                } else {
                    isInstant = false
                    feedback = "送信完了 (#\(resp.seq ?? 0)) — エージェントへ引き継ぎました"
                }
            } else {
                isInstant = false
                feedback = "送信エラー: ボードサーバー (\(client.baseURL.absoluteString)) を確認してください"
            }
            try? await Task.sleep(nanoseconds: 550_000_000)
            onClose()
        }
    }
}

/// Carbon global hotkey registrar for `⌃Space`.
final class GlobalHotkeyController {
    private var hotKeyRef: EventHotKeyRef?
    private var handlerRef: EventHandlerRef?
    private let onTrigger: () -> Void

    private static var sharedCallback: (() -> Void)?

    init(onTrigger: @escaping () -> Void) {
        self.onTrigger = onTrigger
    }

    func registerControlSpace() {
        GlobalHotkeyController.sharedCallback = onTrigger
        var eventSpec = EventTypeSpec(
            eventClass: OSType(kEventClassKeyboard),
            eventKind: UInt32(kEventHotKeyPressed)
        )
        let status = InstallEventHandler(
            GetApplicationEventTarget(),
            { _, _, _ -> OSStatus in
                DispatchQueue.main.async {
                    GlobalHotkeyController.sharedCallback?()
                }
                return noErr
            },
            1,
            &eventSpec,
            nil,
            &handlerRef
        )
        guard status == noErr else { return }
        let hotKeyID = EventHotKeyID(signature: OSType(0x534B5947), id: 1)
        RegisterEventHotKey(
            UInt32(kVK_Space),
            UInt32(controlKey),
            hotKeyID,
            GetApplicationEventTarget(),
            0,
            &hotKeyRef
        )
    }

    func unregister() {
        if let ref = hotKeyRef {
            UnregisterEventHotKey(ref)
            hotKeyRef = nil
        }
        if let h = handlerRef {
            RemoveEventHandler(h)
            handlerRef = nil
        }
        GlobalHotkeyController.sharedCallback = nil
    }

    deinit {
        unregister()
    }
}
