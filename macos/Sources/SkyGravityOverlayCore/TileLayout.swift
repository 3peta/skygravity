import Foundation

public enum TileRegion: String, CaseIterable, Sendable {
    case rightHalf = "right_half"
    case leftHalf = "left_half"
    case rightTwoThirds = "right_two_thirds"
    case full = "full"
}

public enum HorizontalBubbleSide: Equatable, Sendable {
    case right
    case center
    case left
}

public enum VerticalBubbleSide: Equatable, Sendable {
    case above
    case below
}

public struct BubblePlacement: Equatable, Sendable {
    public var horizontal: HorizontalBubbleSide
    public var vertical: VerticalBubbleSide

    public init(horizontal: HorizontalBubbleSide, vertical: VerticalBubbleSide) {
        self.horizontal = horizontal
        self.vertical = vertical
    }
}

public enum TileLayout {
    public static func resolveRegionRect(display: ScreenRect, region: TileRegion = .rightHalf) -> ScreenRect {
        switch region {
        case .full:
            return display
        case .leftHalf:
            return ScreenRect(x: display.x, y: display.y, w: display.w * 0.5, h: display.h)
        case .rightTwoThirds:
            let w = display.w * (2.0 / 3.0)
            return ScreenRect(x: display.x + (display.w - w), y: display.y, w: w, h: display.h)
        case .rightHalf:
            let halfW = display.w * 0.5
            return ScreenRect(x: display.x + halfW, y: display.y, w: halfW, h: display.h)
        }
    }

    /// Deterministic grid math matching Python `skygravity.runtime.tiled_overlay.compute_tile_rects`.
    public static func computeTileRects(
        display: ScreenRect,
        count: Int = 6,
        region: TileRegion = .rightHalf,
        layout: String = "auto",
        gap: Double = 8.0,
        padding: Double = 8.0
    ) -> [Int: ScreenRect] {
        let clampedCount = max(1, min(6, count))
        let area = resolveRegionRect(display: display, region: region)
        let aspect = area.w / max(1.0, area.h)
        let lay = layout.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()

        let cols: Int
        let rows: Int
        switch lay {
        case "2x3":
            cols = 2; rows = 3
        case "3x2":
            cols = 3; rows = 2
        case "2x2":
            cols = 2; rows = 2
        default:
            if clampedCount == 1 {
                cols = 1; rows = 1
            } else if clampedCount == 2 {
                if aspect <= 1.2 { cols = 1; rows = 2 } else { cols = 2; rows = 1 }
            } else if clampedCount == 3 {
                if aspect <= 1.2 { cols = 1; rows = 3 } else { cols = 3; rows = 1 }
            } else if clampedCount == 4 {
                cols = 2; rows = 2
            } else {
                if aspect <= 1.2 { cols = 2; rows = 3 } else { cols = 3; rows = 2 }
            }
        }

        let pad = max(0.0, padding)
        let g = max(0.0, gap)
        let usableW = max(Double(cols), area.w - pad * 2.0 - g * Double(cols - 1))
        let usableH = max(Double(rows), area.h - pad * 2.0 - g * Double(rows - 1))
        let cellW = usableW / Double(cols)
        let cellH = usableH / Double(rows)

        let total = min(clampedCount, cols * rows)
        var out: [Int: ScreenRect] = [:]
        for idx in 0..<total {
            let col = idx % cols
            let row = idx / cols
            out[idx + 1] = ScreenRect(
                x: (area.x + pad + Double(col) * (cellW + g)),
                y: (area.y + pad + Double(row) * (cellH + g)),
                w: cellW,
                h: cellH
            )
        }
        return out
    }

    public static func mapNormalizedCursor(
        nx: Double,
        ny: Double,
        window: SlotWindowRect
    ) -> ScreenPoint {
        let cx = max(0.0, min(1.0, nx))
        let cy = max(0.0, min(1.0, ny))
        let content = window.contentRect
        return ScreenPoint(
            x: content.x + content.w * cx,
            y: content.y + content.h * cy
        )
    }

    public static func mapNormalizedHighlight(
        _ hl: NormalizedRect,
        window: SlotWindowRect
    ) -> ScreenRect {
        let nx = max(0.0, min(1.0, hl.x))
        let ny = max(0.0, min(1.0, hl.y))
        let nw = max(0.0, min(1.0, hl.w))
        let nh = max(0.0, min(1.0, hl.h))
        let content = window.contentRect
        return ScreenRect(
            x: content.x + content.w * nx,
            y: content.y + content.h * ny,
            w: max(1.0, content.w * nw),
            h: max(1.0, content.h * nh)
        )
    }

    /// 3-zone horizontal + vertical bubble placement keeping Japanese bubbles inside tile bounds.
    public static func bubblePlacement(cursor: ScreenPoint, bounds: ScreenRect) -> BubblePlacement {
        let relX = (cursor.x - bounds.x) / max(1.0, bounds.w)
        let relY = (cursor.y - bounds.y) / max(1.0, bounds.h)
        let horiz: HorizontalBubbleSide
        if relX > 0.62 {
            horiz = .left
        } else if relX >= 0.34 {
            horiz = .center
        } else {
            horiz = .right
        }
        let vert: VerticalBubbleSide = relY < 0.30 ? .below : .above
        return BubblePlacement(horizontal: horiz, vertical: vert)
    }
}

/// Pure timestamped `Esc × 2` kill-switch detector (default window 0.65s).
public final class DoubleEscDetector {
    public let windowSeconds: Double
    private var lastEscTime: Double?

    public init(windowSeconds: Double = 0.65) {
        self.windowSeconds = max(0.1, windowSeconds)
    }

    public func registerEscape(at timestamp: Double) -> Bool {
        if let prev = lastEscTime, (timestamp - prev) >= 0.0, (timestamp - prev) <= windowSeconds {
            lastEscTime = nil
            return true
        }
        lastEscTime = timestamp
        return false
    }

    public func reset() {
        lastEscTime = nil
    }
}
