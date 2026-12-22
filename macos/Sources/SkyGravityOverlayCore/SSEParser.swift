import Foundation

/// Stateful parser for `text/event-stream` lines (handles `data:` payloads and ignores `: ping`).
public final class SSEParser {
    private var dataLines: [String] = []

    public init() {}

    /// Feed one line (without trailing CR/LF). Returns a complete JSON event string when a blank line ends an event.
    public func feedLine(_ rawLine: String) -> String? {
        let line = rawLine.hasSuffix("\r") ? String(rawLine.dropLast()) : rawLine
        if line.isEmpty {
            guard !dataLines.isEmpty else { return nil }
            let payload = dataLines.joined(separator: "\n")
            dataLines.removeAll(keepingCapacity: true)
            return payload
        }
        if line.hasPrefix(":") {
            return nil
        }
        if line.hasPrefix("data:") {
            var value = String(line.dropFirst(5))
            if value.hasPrefix(" ") {
                value.removeFirst()
            }
            dataLines.append(value)
        }
        return nil
    }

    public func reset() {
        dataLines.removeAll(keepingCapacity: false)
    }
}
