// Incremental parser for text/event-stream (the WHATWG server-sent events format).
// Fed bytes as they arrive; returns each complete event. Handles LF, CR and CRLF line
// ends (also a CRLF split across two reads), multi-line data, comments and a leading BOM.

import Foundation

public struct SSEMessage: Equatable, Sendable {
    public var event: String
    public var data: String
    public var id: String?
    public init(event: String, data: String, id: String? = nil) { self.event = event; self.data = data; self.id = id }
}

public struct SSEParser: Sendable {
    private var line: [UInt8] = []
    private var lastWasCR = false
    private var sawFirstLine = false
    private var event = ""
    private var data = ""
    private var hasData = false
    private var id: String?
    /// Number of comment lines seen (the server's heartbeat is a comment).
    public private(set) var comments = 0
    /// Last `retry:` value in milliseconds, if the server sent one.
    public private(set) var retryMillis: Int?

    public init() {}

    /// Feeds one byte; returns an event when this byte completes one.
    public mutating func feed(_ byte: UInt8) -> SSEMessage? {
        if byte == 0x0A {  // LF
            if lastWasCR { lastWasCR = false; return nil }  // second half of CRLF
            return endLine()
        }
        if byte == 0x0D {  // CR
            lastWasCR = true
            return endLine()
        }
        lastWasCR = false
        line.append(byte)
        return nil
    }

    /// Feeds many bytes; returns the events they complete, in order.
    public mutating func feed<S: Sequence>(_ bytes: S) -> [SSEMessage] where S.Element == UInt8 {
        var out: [SSEMessage] = []
        for b in bytes { if let m = feed(b) { out.append(m) } }
        return out
    }

    private mutating func endLine() -> SSEMessage? {
        var bytes = line
        line.removeAll(keepingCapacity: true)
        if !sawFirstLine {
            sawFirstLine = true
            if bytes.starts(with: [0xEF, 0xBB, 0xBF]) { bytes.removeFirst(3) }
        }
        if bytes.isEmpty { return dispatch() }
        let text = String(decoding: bytes, as: UTF8.self)
        if text.hasPrefix(":") { comments += 1; return nil }
        let field: Substring
        var value: Substring
        if let colon = text.firstIndex(of: ":") {
            field = text[..<colon]
            value = text[text.index(after: colon)...]
            if value.hasPrefix(" ") { value = value.dropFirst() }
        } else {
            field = Substring(text)
            value = ""
        }
        switch field {
        case "event": event = String(value)
        case "data":
            if hasData { data += "\n" }
            data += value
            hasData = true
        case "id":
            if !value.contains("\0") { id = String(value) }
        case "retry":
            if let n = Int(value), n >= 0 { retryMillis = n }
        default: break
        }
        return nil
    }

    private mutating func dispatch() -> SSEMessage? {
        defer { event = ""; data = ""; hasData = false }
        guard hasData else { return nil }
        return SSEMessage(event: event.isEmpty ? "message" : event, data: data, id: id)
    }
}
