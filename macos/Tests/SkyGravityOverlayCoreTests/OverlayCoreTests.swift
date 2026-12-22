import XCTest
@testable import SkyGravityOverlayCore

final class OverlayCoreTests: XCTestCase {
    func testTileLayoutAutoAspectRightHalfVsFull() throws {
        let display = ScreenRect(x: 0, y: 0, w: 1440, h: 900)

        let rightHalf = TileLayout.computeTileRects(display: display, count: 6, region: .rightHalf, layout: "auto", gap: 8, padding: 8)
        XCTAssertEqual(rightHalf.count, 6)
        // Right half is 720x900 (aspect 0.8 <= 1.2) -> 2 cols x 3 rows
        let r1 = try XCTUnwrap(rightHalf[1])
        let r2 = try XCTUnwrap(rightHalf[2])
        let r3 = try XCTUnwrap(rightHalf[3])
        XCTAssertEqual(r1.y, r2.y, accuracy: 0.01)
        XCTAssertGreaterThan(r3.y, r1.maxY)
        XCTAssertGreaterThanOrEqual(r1.x, 720.0)

        let full = TileLayout.computeTileRects(display: display, count: 6, region: .full, layout: "auto", gap: 8, padding: 8)
        XCTAssertEqual(full.count, 6)
        // Full 1440x900 (aspect 1.6 > 1.2) -> 3 cols x 2 rows
        let f1 = try XCTUnwrap(full[1])
        let f2 = try XCTUnwrap(full[2])
        let f3 = try XCTUnwrap(full[3])
        let f4 = try XCTUnwrap(full[4])
        XCTAssertEqual(f1.y, f2.y, accuracy: 0.01)
        XCTAssertEqual(f2.y, f3.y, accuracy: 0.01)
        XCTAssertGreaterThan(f4.y, f1.maxY)
    }

    func testNormalizedCursorAndHighlightWithContentInsetTop() {
        let win = SlotWindowRect(x: 720, y: 100, w: 400, h: 500, contentInsetTop: 78)
        let cursor = TileLayout.mapNormalizedCursor(nx: 0.5, ny: 0.5, window: win)
        // content rect is y=178, h=422
        XCTAssertEqual(cursor.x, 920.0, accuracy: 0.01)
        XCTAssertEqual(cursor.y, 389.0, accuracy: 0.01)

        let clamped = TileLayout.mapNormalizedCursor(nx: -0.5, ny: 1.5, window: win)
        XCTAssertEqual(clamped.x, 720.0, accuracy: 0.01)
        XCTAssertEqual(clamped.y, 600.0, accuracy: 0.01)

        let hl = TileLayout.mapNormalizedHighlight(NormalizedRect(x: 0.1, y: 0.2, w: 0.5, h: 0.25), window: win)
        XCTAssertEqual(hl.x, 760.0, accuracy: 0.01)
        XCTAssertEqual(hl.y, 178.0 + 422.0 * 0.2, accuracy: 0.01)
        XCTAssertEqual(hl.w, 200.0, accuracy: 0.01)
        XCTAssertEqual(hl.h, 422.0 * 0.25, accuracy: 0.01)
    }

    func testBubblePlacementZones() {
        let bounds = ScreenRect(x: 100, y: 200, w: 400, h: 400)
        XCTAssertEqual(
            TileLayout.bubblePlacement(cursor: ScreenPoint(x: 140, y: 250), bounds: bounds),
            BubblePlacement(horizontal: .right, vertical: .below)
        )
        XCTAssertEqual(
            TileLayout.bubblePlacement(cursor: ScreenPoint(x: 300, y: 400), bounds: bounds),
            BubblePlacement(horizontal: .center, vertical: .above)
        )
        XCTAssertEqual(
            TileLayout.bubblePlacement(cursor: ScreenPoint(x: 450, y: 500), bounds: bounds),
            BubblePlacement(horizontal: .left, vertical: .above)
        )
    }

    func testSSEParserIgnoresCommentsAndEmitsOnBlankLine() {
        let parser = SSEParser()
        XCTAssertNil(parser.feedLine(": ping"))
        XCTAssertNil(parser.feedLine("data: {\"a\":1}"))
        XCTAssertEqual(parser.feedLine(""), "{\"a\":1}")
        XCTAssertNil(parser.feedLine(""))

        XCTAssertNil(parser.feedLine("data: line1\r"))
        XCTAssertNil(parser.feedLine("data: line2\r"))
        XCTAssertEqual(parser.feedLine("\r"), "line1\nline2")
    }

    func testRGBColorParse() {
        let c = RGBColor.parse(hex: "#38bdf8")
        XCTAssertEqual(c.red, 0x38 / 255.0, accuracy: 0.001)
        XCTAssertEqual(c.green, 0xBD / 255.0, accuracy: 0.001)
        XCTAssertEqual(c.blue, 0xF8 / 255.0, accuracy: 0.001)

        let fb = RGBColor(red: 1, green: 0, blue: 0)
        XCTAssertEqual(RGBColor.parse(hex: "invalid", fallback: fb), fb)
    }

    func testDoubleEscDetector() {
        let detector = DoubleEscDetector(windowSeconds: 0.65)
        XCTAssertFalse(detector.registerEscape(at: 10.0))
        XCTAssertTrue(detector.registerEscape(at: 10.4))
        // Resets after firing
        XCTAssertFalse(detector.registerEscape(at: 10.6))
        XCTAssertFalse(detector.registerEscape(at: 11.5))
    }

    func testBoardSnapshotJSONDecoding() throws {
        let json = """
        {
          "session": {
            "query": "テスト調査",
            "phase": "running",
            "phase_label": "並列調査中",
            "layout": "auto",
            "overlay_mode": "tiled_windows",
            "tile_region": "right_half",
            "started_at": 1700000000.0,
            "finished_at": null
          },
          "active_count": 2,
          "slots": [
            {
              "id": 1,
              "mode": "web",
              "color": "#38bdf8",
              "badge_bg": "#0284c7",
              "label": "公式ドキュメント",
              "site_label": "example.com",
              "url": "https://example.com",
              "title": "Example",
              "status": "調査中",
              "thought_line": "仕様を確認中…",
              "thought_seq": 1,
              "cursor": {"x": 0.5, "y": 0.4, "click_seq": 2, "state": "working"},
              "highlight": {"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.15},
              "frame_seq": 3,
              "window_rect": {"x": 728.0, "y": 8.0, "w": 348.0, "h": 289.33, "content_inset_top": 78.0, "pid": 1234, "app_name": "Google Chrome", "title": "Example"},
              "screen_cursor": {"x": 902.0, "y": 170.53},
              "screen_highlight": {"x": 762.8, "y": 128.27, "w": 174.0, "h": 31.7},
              "report": {
                "heading": "並列調査まとめノート",
                "cards": [{"tag": "W1", "color": "#38bdf8", "text": "要点"}],
                "table_headers": ["項目", "値"],
                "table_rows": [["状態", "OK"]],
                "hint": "確認中",
                "confirm_label": "確定",
                "confirm_state": "awaiting_confirm"
              },
              "updated_at": 1700000001.0
            }
          ],
          "server_time": 1700000002.0
        }
        """
        let data = try XCTUnwrap(json.data(using: .utf8))
        let snap = try JSONDecoder().decode(BoardSnapshot.self, from: data)
        XCTAssertEqual(snap.session.overlayMode, "tiled_windows")
        XCTAssertEqual(snap.session.tileRegion, "right_half")
        XCTAssertEqual(snap.activeCount, 2)
        XCTAssertEqual(snap.slots.count, 1)
        let s1 = snap.slots[0]
        XCTAssertEqual(s1.windowRect?.contentInsetTop, 78.0)
        XCTAssertEqual(s1.screenCursor?.x ?? 0.0, 902.0, accuracy: 0.01)
        XCTAssertEqual(s1.screenHighlight?.w ?? 0.0, 174.0, accuracy: 0.01)
        XCTAssertEqual(s1.report?.confirmState, "awaiting_confirm")
    }
}
