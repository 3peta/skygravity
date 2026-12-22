import Combine
import Foundation
import SkyGravityOverlayCore

/// Async SSE client for `GET /api/events` with reconnect backoff + POST helpers.
@MainActor
final class OverlaySSEClient: ObservableObject {
    @Published var snapshot: BoardSnapshot?
    @Published var connected: Bool = false
    @Published var lastError: String?

    let baseURL: URL
    private var streamTask: Task<Void, Never>?
    private let decoder = JSONDecoder()
    private let session: URLSession

    init(baseURL: URL = URL(string: "http://127.0.0.1:8787")!) {
        self.baseURL = baseURL
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 60
        config.timeoutIntervalForResource = 0
        self.session = URLSession(configuration: config)
    }

    func start() {
        guard streamTask == nil else { return }
        streamTask = Task { [weak self] in
            await self?.runStreamLoop()
        }
    }

    func stop() {
        streamTask?.cancel()
        streamTask = nil
        connected = false
    }

    private func runStreamLoop() async {
        var backoffNs: UInt64 = 300_000_000
        let eventsURL = baseURL.appendingPathComponent("api/events")
        while !Task.isCancelled {
            let parser = SSEParser()
            do {
                var req = URLRequest(url: eventsURL)
                req.setValue("text/event-stream", forHTTPHeaderField: "Accept")
                let (bytes, response) = try await session.bytes(for: req)
                guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                    throw URLError(.badServerResponse)
                }
                connected = true
                lastError = nil
                backoffNs = 300_000_000
                // Read raw bytes instead of `bytes.lines` because Foundation skips blank lines,
                // which are required SSE event delimiters (`\n\n`).
                var lineBytes: [UInt8] = []
                lineBytes.reserveCapacity(4096)
                for try await byte in bytes {
                    if Task.isCancelled { break }
                    if byte == 0x0A { // '\n'
                        let line = String(decoding: lineBytes, as: UTF8.self)
                        lineBytes.removeAll(keepingCapacity: true)
                        if let payload = parser.feedLine(line),
                           let data = payload.data(using: .utf8),
                           let snap = try? decoder.decode(BoardSnapshot.self, from: data)
                        {
                            self.snapshot = snap
                        }
                    } else {
                        lineBytes.append(byte)
                    }
                }
            } catch {
                if Task.isCancelled { break }
                connected = false
                lastError = error.localizedDescription
            }
            if Task.isCancelled { break }
            try? await Task.sleep(nanoseconds: backoffNs)
            backoffNs = min(backoffNs * 2, 4_000_000_000)
        }
    }

    func postJSON(path: String, body: [String: Any]) async throws -> Data {
        let url = baseURL.appendingPathComponent(path.trimmingCharacters(in: CharacterSet(charactersIn: "/")))
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: body, options: [])
        let (data, response) = try await session.data(for: req)
        if let http = response as? HTTPURLResponse, !(200...299).contains(http.statusCode) {
            throw URLError(.badServerResponse)
        }
        return data
    }

    func sendPrompt(_ text: String, source: String = "popup") async -> PromptResponse? {
        do {
            let data = try await postJSON(
                path: "/api/prompt",
                body: ["text": text, "source": source, "platform": "macos"]
            )
            return try? decoder.decode(PromptResponse.self, from: data)
        } catch {
            lastError = error.localizedDescription
            return nil
        }
    }

    func sendStop(reason: String = "esc_double") async {
        _ = try? await postJSON(path: "/api/stop", body: ["reason": reason])
    }

    func sendStandbyAll() async {
        _ = try? await postJSON(path: "/api/session", body: ["phase": "standby", "reset": true])
    }

    func sendDemo(stepDelay: Double = 0.45) async {
        _ = try? await postJSON(path: "/api/demo", body: ["step_delay_s": stepDelay])
    }

    func sendTiles(rects: [String: [String: Any]], region: String = "right_half", layout: String = "auto") async {
        _ = try? await postJSON(
            path: "/api/tiles",
            body: ["rects": rects, "region": region, "layout": layout]
        )
    }

    func clearTiles() async {
        _ = try? await postJSON(path: "/api/tiles", body: ["clear": true])
    }
}
