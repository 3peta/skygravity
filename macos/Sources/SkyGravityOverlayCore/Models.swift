import Foundation

/// Screen rectangle in top-left-origin logical points matching SkyGravity Python core.
public struct ScreenRect: Codable, Equatable, Sendable {
    public var x: Double
    public var y: Double
    public var w: Double
    public var h: Double

    public init(x: Double, y: Double, w: Double, h: Double) {
        self.x = x
        self.y = y
        self.w = max(1.0, w)
        self.h = max(1.0, h)
    }

    public var minX: Double { x }
    public var minY: Double { y }
    public var maxX: Double { x + w }
    public var maxY: Double { y + h }
}

public struct NormalizedRect: Codable, Equatable, Sendable {
    public var x: Double
    public var y: Double
    public var w: Double
    public var h: Double

    public init(x: Double, y: Double, w: Double, h: Double) {
        self.x = x
        self.y = y
        self.w = w
        self.h = h
    }
}

public struct ScreenPoint: Codable, Equatable, Sendable {
    public var x: Double
    public var y: Double

    public init(x: Double, y: Double) {
        self.x = x
        self.y = y
    }
}

public struct SlotWindowRect: Codable, Equatable, Sendable {
    public var x: Double
    public var y: Double
    public var w: Double
    public var h: Double
    public var contentInsetTop: Double
    public var windowId: Int?
    public var pid: Int?
    public var appName: String?
    public var title: String?

    enum CodingKeys: String, CodingKey {
        case x, y, w, h
        case contentInsetTop = "content_inset_top"
        case windowId = "window_id"
        case pid
        case appName = "app_name"
        case title
    }

    public init(
        x: Double,
        y: Double,
        w: Double,
        h: Double,
        contentInsetTop: Double = 0.0,
        windowId: Int? = nil,
        pid: Int? = nil,
        appName: String? = nil,
        title: String? = nil
    ) {
        self.x = x
        self.y = y
        self.w = max(1.0, w)
        self.h = max(1.0, h)
        self.contentInsetTop = max(0.0, contentInsetTop)
        self.windowId = windowId
        self.pid = pid
        self.appName = appName
        self.title = title
    }

    public var rect: ScreenRect {
        ScreenRect(x: x, y: y, w: w, h: h)
    }

    public var contentRect: ScreenRect {
        let inset = max(0.0, min(h - 1.0, contentInsetTop))
        return ScreenRect(x: x, y: y + inset, w: w, h: max(1.0, h - inset))
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.x = try c.decode(Double.self, forKey: .x)
        self.y = try c.decode(Double.self, forKey: .y)
        self.w = max(1.0, try c.decode(Double.self, forKey: .w))
        self.h = max(1.0, try c.decode(Double.self, forKey: .h))
        self.contentInsetTop = try c.decodeIfPresent(Double.self, forKey: .contentInsetTop) ?? 0.0
        self.windowId = try c.decodeIfPresent(Int.self, forKey: .windowId)
        self.pid = try c.decodeIfPresent(Int.self, forKey: .pid)
        self.appName = try c.decodeIfPresent(String.self, forKey: .appName)
        self.title = try c.decodeIfPresent(String.self, forKey: .title)
    }
}

public struct CursorState: Codable, Equatable, Sendable {
    public var x: Double
    public var y: Double
    public var clickSeq: Int
    public var state: String

    enum CodingKeys: String, CodingKey {
        case x, y
        case clickSeq = "click_seq"
        case state
    }

    public init(x: Double = 0.5, y: Double = 0.5, clickSeq: Int = 0, state: String = "idle") {
        self.x = x
        self.y = y
        self.clickSeq = clickSeq
        self.state = state
    }
}

public struct ReportCard: Codable, Equatable, Sendable {
    public var tag: String
    public var color: String
    public var text: String
}

public struct SlotReport: Codable, Equatable, Sendable {
    public var heading: String
    public var cards: [ReportCard]
    public var tableHeaders: [String]
    public var tableRows: [[String]]
    public var hint: String
    public var confirmLabel: String
    public var confirmState: String

    enum CodingKeys: String, CodingKey {
        case heading, cards, hint
        case tableHeaders = "table_headers"
        case tableRows = "table_rows"
        case confirmLabel = "confirm_label"
        case confirmState = "confirm_state"
    }
}

public struct BoardSlot: Codable, Equatable, Identifiable, Sendable {
    public var id: Int
    public var mode: String
    public var color: String
    public var badgeBg: String
    public var label: String
    public var siteLabel: String
    public var url: String
    public var title: String
    public var status: String
    public var thoughtLine: String
    public var thoughtSeq: Int
    public var cursor: CursorState
    public var highlight: NormalizedRect?
    public var frameSeq: Int
    public var windowRect: SlotWindowRect?
    public var screenCursor: ScreenPoint?
    public var screenHighlight: ScreenRect?
    public var report: SlotReport?
    public var updatedAt: Double?

    enum CodingKeys: String, CodingKey {
        case id, mode, color, label, url, title, status, cursor, highlight, report
        case badgeBg = "badge_bg"
        case siteLabel = "site_label"
        case thoughtLine = "thought_line"
        case thoughtSeq = "thought_seq"
        case frameSeq = "frame_seq"
        case windowRect = "window_rect"
        case screenCursor = "screen_cursor"
        case screenHighlight = "screen_highlight"
        case updatedAt = "updated_at"
    }
}

public struct BoardSession: Codable, Equatable, Sendable {
    public var query: String
    public var phase: String
    public var phaseLabel: String
    public var layout: String
    public var overlayMode: String?
    public var tileRegion: String?
    public var startedAt: Double?
    public var finishedAt: Double?

    enum CodingKeys: String, CodingKey {
        case query, phase, layout
        case phaseLabel = "phase_label"
        case overlayMode = "overlay_mode"
        case tileRegion = "tile_region"
        case startedAt = "started_at"
        case finishedAt = "finished_at"
    }
}

public struct BoardSnapshot: Codable, Equatable, Sendable {
    public var session: BoardSession
    public var activeCount: Int
    public var slots: [BoardSlot]
    public var serverTime: Double?

    enum CodingKeys: String, CodingKey {
        case session, slots
        case activeCount = "active_count"
        case serverTime = "server_time"
    }
}

public struct PromptResponse: Codable, Equatable, Sendable {
    public var ok: Bool
    public var seq: Int?
    public var source: String?
    public var text: String?
    public var matchedInstant: Bool?
    public var kind: String?
    public var intent: String?
    public var commands: [String]?
    public var needsConfirmation: Bool?
    public var thoughtLine: String?
    public var latencyMs: Double?

    enum CodingKeys: String, CodingKey {
        case ok, seq, source, text, kind, intent, commands
        case matchedInstant = "matched_instant"
        case needsConfirmation = "needs_confirmation"
        case thoughtLine = "thought_line"
        case latencyMs = "latency_ms"
    }
}

/// Pure RGB parser for #RRGGBB strings (keeps SkyGravityOverlayCore free of AppKit/SwiftUI).
public struct RGBColor: Equatable, Sendable {
    public var red: Double
    public var green: Double
    public var blue: Double

    public init(red: Double, green: Double, blue: Double) {
        self.red = red
        self.green = green
        self.blue = blue
    }

    public static func parse(hex: String, fallback: RGBColor = RGBColor(red: 0.22, green: 0.74, blue: 0.97)) -> RGBColor {
        var cleaned = hex.trimmingCharacters(in: .whitespacesAndNewlines)
        if cleaned.hasPrefix("#") {
            cleaned.removeFirst()
        }
        guard cleaned.count == 6, let value = UInt32(cleaned, radix: 16) else {
            return fallback
        }
        let r = Double((value >> 16) & 0xFF) / 255.0
        let g = Double((value >> 8) & 0xFF) / 255.0
        let b = Double(value & 0xFF) / 255.0
        return RGBColor(red: r, green: g, blue: b)
    }
}
