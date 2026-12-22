import SkyGravityOverlayCore
import SwiftUI

private struct CursorPointerShape: Shape {
    func path(in rect: CGRect) -> Path {
        var p = Path()
        let sx = rect.width / 36.0
        let sy = rect.height / 36.0
        p.move(to: CGPoint(x: 5 * sx, y: 4 * sy))
        p.addLine(to: CGPoint(x: 14.2 * sx, y: 31.2 * sy))
        p.addLine(to: CGPoint(x: 18.4 * sx, y: 20.6 * sy))
        p.addLine(to: CGPoint(x: 29 * sx, y: 16.4 * sy))
        p.closeSubpath()
        return p
    }
}

private func swiftUIColor(_ hex: String) -> Color {
    let rgb = RGBColor.parse(hex: hex)
    return Color(red: rgb.red, green: rgb.green, blue: rgb.blue)
}

/// 60fps transparent multi-cursor + highlight + Tachikoma thought_line bubble layer.
struct MultiCursorCanvasView: View {
    @ObservedObject var client: OverlaySSEClient
    let screenSize: CGSize
    let originX: Double
    let originY: Double

    @State private var lastClickSeqs: [Int: Int] = [:]
    @State private var activeRipples: [Int: UUID] = [:]

    var body: some View {
        let snapshot = client.snapshot
        let displayRect = ScreenRect(x: originX, y: originY, w: Double(screenSize.width), h: Double(screenSize.height))
        let regionEnum = TileRegion(rawValue: snapshot?.session.tileRegion ?? "right_half") ?? .rightHalf
        let fallbackRects = TileLayout.computeTileRects(
            display: displayRect,
            count: 6,
            region: regionEnum,
            layout: snapshot?.session.layout ?? "auto"
        )

        ZStack(alignment: .topLeading) {
            Color.clear

            if let snap = snapshot {
                ForEach(snap.slots) { slot in
                    if slot.mode != "standby" {
                        let winRect: SlotWindowRect = slot.windowRect ?? {
                            let r = fallbackRects[slot.id] ?? displayRect
                            return SlotWindowRect(x: r.x, y: r.y, w: r.w, h: r.h)
                        }()
                        slotOverlay(slot: slot, winRect: winRect)
                    } else if snap.session.overlayMode == "tiled_windows", let win = slot.windowRect {
                        standbyFrame(slot: slot, winRect: win)
                    }
                }
                floatingHUD(snapshot: snap)
                    .position(x: screenSize.width * 0.5, y: 28)
            }
        }
        .frame(width: screenSize.width, height: screenSize.height, alignment: .topLeading)
        .allowsHitTesting(false)
        .onChange(of: snapshot?.slots) { _, newSlots in
            guard let newSlots else { return }
            for slot in newSlots {
                let prev = lastClickSeqs[slot.id] ?? 0
                if slot.cursor.clickSeq > prev {
                    lastClickSeqs[slot.id] = slot.cursor.clickSeq
                    let rid = UUID()
                    activeRipples[slot.id] = rid
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                        if activeRipples[slot.id] == rid {
                            activeRipples.removeValue(forKey: slot.id)
                        }
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func standbyFrame(slot: BoardSlot, winRect: SlotWindowRect) -> some View {
        let localX = winRect.x - originX
        let localY = winRect.y - originY
        RoundedRectangle(cornerRadius: 10)
            .stroke(Color(red: 0.22, green: 0.74, blue: 0.97).opacity(0.30), style: StrokeStyle(lineWidth: 1.5, dash: [6, 5]))
            .frame(width: winRect.w, height: winRect.h)
            .position(x: localX + winRect.w * 0.5, y: localY + winRect.h * 0.5)
    }

    @ViewBuilder
    private func slotOverlay(slot: BoardSlot, winRect: SlotWindowRect) -> some View {
        let accent = swiftUIColor(slot.color)
        let badgeColor = swiftUIColor(slot.badgeBg)
        let localFrameX = winRect.x - originX
        let localFrameY = winRect.y - originY
        let cursorPt = slot.screenCursor ?? TileLayout.mapNormalizedCursor(nx: slot.cursor.x, ny: slot.cursor.y, window: winRect)
        let localCursorX = cursorPt.x - originX
        let localCursorY = cursorPt.y - originY
        let placement = TileLayout.bubblePlacement(cursor: cursorPt, bounds: winRect.rect)
        let isConfirm = slot.cursor.state == "confirm" || slot.report?.confirmState == "awaiting_confirm"

        // Window outline border
        RoundedRectangle(cornerRadius: 10)
            .stroke(accent.opacity(isConfirm ? 0.95 : 0.72), lineWidth: isConfirm ? 3.0 : 2.0)
            .frame(width: winRect.w, height: winRect.h)
            .position(x: localFrameX + winRect.w * 0.5, y: localFrameY + winRect.h * 0.5)

        // Glowing highlight box
        if let hl = slot.screenHighlight ?? slot.highlight.map({ TileLayout.mapNormalizedHighlight($0, window: winRect) }) {
            let hx = hl.x - originX
            let hy = hl.y - originY
            RoundedRectangle(cornerRadius: 6)
                .fill(accent.opacity(0.16))
                .overlay(
                    RoundedRectangle(cornerRadius: 6)
                        .stroke(accent, lineWidth: 2.5)
                )
                .shadow(color: accent.opacity(0.5), radius: 8)
                .frame(width: max(8, hl.w), height: max(8, hl.h))
                .position(x: hx + max(8, hl.w) * 0.5, y: hy + max(8, hl.h) * 0.5)
                .animation(.easeOut(duration: 0.24), value: hl)
        }

        // Click ripple
        if activeRipples[slot.id] != nil {
            Circle()
                .stroke(accent, lineWidth: 3)
                .frame(width: 44, height: 44)
                .opacity(0.75)
                .position(x: localCursorX, y: localCursorY)
                .transition(.scale(scale: 0.25).combined(with: .opacity))
        }

        // AI Cursor + Tag + Tachikoma thought_line bubble
        ZStack(alignment: .topLeading) {
            CursorPointerShape()
                .fill(accent)
                .overlay(CursorPointerShape().stroke(Color.white, lineWidth: 2.4))
                .frame(width: 32, height: 32)
                .shadow(color: accent.opacity(0.65), radius: 6, y: 2)
                .offset(x: -5, y: -4)

            Text(isConfirm ? "確認待ち・クリックして操作" : slot.label)
                .font(.system(size: 10.5, weight: .bold))
                .foregroundStyle(.white)
                .padding(.horizontal, 8)
                .padding(.vertical, 2.5)
                .background(isConfirm ? Color.orange : badgeColor, in: Capsule())
                .overlay(Capsule().stroke(Color.white, lineWidth: 1.5))
                .fixedSize()
                .offset(
                    x: placement.horizontal == .left ? -130 : 20,
                    y: placement.vertical == .below ? 22 : -22
                )

            if !slot.thoughtLine.isEmpty {
                thoughtBubble(text: slot.thoughtLine, accent: isConfirm ? .orange : accent)
                    .offset(
                        x: bubbleOffsetX(placement.horizontal),
                        y: placement.vertical == .below ? 48 : -54
                    )
            }
        }
        .position(x: localCursorX, y: localCursorY)
        .animation(.spring(response: 0.34, dampingFraction: 0.78), value: localCursorX)
        .animation(.spring(response: 0.34, dampingFraction: 0.78), value: localCursorY)
    }

    private func bubbleOffsetX(_ side: HorizontalBubbleSide) -> CGFloat {
        switch side {
        case .right: return 16
        case .center: return -90
        case .left: return -205
        }
    }

    @ViewBuilder
    private func thoughtBubble(text: String, accent: Color) -> some View {
        Text(text)
            .font(.system(size: 11.5, weight: .bold))
            .foregroundStyle(Color(red: 0.97, green: 0.98, blue: 0.99))
            .lineLimit(2)
            .padding(.horizontal, 10)
            .padding(.vertical, 5)
            .frame(maxWidth: 220, alignment: .leading)
            .background(Color(red: 0.04, green: 0.07, blue: 0.14).opacity(0.95), in: RoundedRectangle(cornerRadius: 12))
            .overlay(RoundedRectangle(cornerRadius: 12).stroke(accent, lineWidth: 1.8))
            .shadow(color: accent.opacity(0.35), radius: 8)
            .fixedSize(horizontal: false, vertical: true)
    }

    @ViewBuilder
    private func floatingHUD(snapshot: BoardSnapshot) -> some View {
        HStack(spacing: 8) {
            Text("SkyGravity v0.3")
                .font(.system(size: 11, weight: .heavy))
                .foregroundStyle(Color(red: 0.22, green: 0.74, blue: 0.97))
                .padding(.horizontal, 8)
                .padding(.vertical, 3)
                .background(Color(red: 0.22, green: 0.74, blue: 0.97).opacity(0.16), in: RoundedRectangle(cornerRadius: 7))

            Text(snapshot.session.query)
                .font(.system(size: 11.5, weight: .semibold))
                .foregroundStyle(.white)
                .lineLimit(1)
                .frame(maxWidth: 360, alignment: .leading)

            Text("\(snapshot.session.phaseLabel) · \(snapshot.activeCount)/6")
                .font(.system(size: 10.5, weight: .bold))
                .foregroundStyle(phaseColor(snapshot.session.phase))
                .padding(.horizontal, 8)
                .padding(.vertical, 2.5)
                .background(Color.black.opacity(0.45), in: Capsule())

            Text("物理カーソル占有: 0%")
                .font(.system(size: 10, weight: .semibold))
                .foregroundStyle(Color.white.opacity(0.75))
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 6)
        .background(Color(red: 0.04, green: 0.08, blue: 0.15).opacity(0.90), in: Capsule())
        .overlay(Capsule().stroke(Color(red: 0.22, green: 0.74, blue: 0.97).opacity(0.45), lineWidth: 1))
        .shadow(color: .black.opacity(0.35), radius: 10, y: 4)
    }

    private func phaseColor(_ phase: String) -> Color {
        switch phase {
        case "running": return Color(red: 0.49, green: 0.83, blue: 0.99)
        case "confirm": return Color.orange
        case "done": return Color(red: 0.53, green: 0.94, blue: 0.67)
        default: return Color.white.opacity(0.75)
        }
    }
}
