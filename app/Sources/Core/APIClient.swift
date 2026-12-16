// HTTP client for the ears local API: bearer token, JSON in and out, plain-sentence errors.

import Foundation

public enum APIError: Error, Equatable, CustomStringConvertible {
    /// The server answered `{"ok": false, "error": "..."}`.
    case server(String)
    case unauthorized
    case badResponse(Int)
    case transport(String)
    case decoding(String)

    public var description: String {
        switch self {
        case .server(let s): return s
        case .unauthorized: return "ears refused the connection (the token changed). Reconnecting."
        case .badResponse(let code): return "ears answered with an unexpected status (\(code))."
        case .transport: return "Could not reach ears."
        case .decoding: return "ears sent something this app could not read. Update the app and the plugin together."
        }
    }
}

public struct OKResponse: Decodable, Sendable {
    public var ok: Bool
    public var error: String?
}

public struct EidResponse: Decodable, Sendable { public var eid: String }
public struct StopResponse: Decodable, Sendable { public var transcript: String? }
public struct StartResponse: Decodable, Sendable { public var notes: [String]? }
public struct SettingsResponse: Decodable, Sendable { public var settings: Settings }
public struct SummaryResponse: Decodable, Sendable { public var summary: Summary? }

public final class APIClient: Sendable {
    public let endpoint: Endpoint
    private let session: URLSession

    public init(endpoint: Endpoint) {
        self.endpoint = endpoint
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 90  // each request sets its own, shorter where it can
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        cfg.connectionProxyDictionary = [:]  // never route 127.0.0.1 through a proxy
        session = URLSession(configuration: cfg)
    }

    public func request(_ method: String, _ path: String, body: JSONValue? = nil, timeout: TimeInterval = 15) throws -> URLRequest {
        var r = URLRequest(url: endpoint.baseURL.appendingPathComponent(path))
        r.httpMethod = method
        r.timeoutInterval = timeout
        r.setValue("Bearer \(endpoint.token)", forHTTPHeaderField: "Authorization")
        r.setValue("application/json", forHTTPHeaderField: "Accept")
        // The API refuses requests with an Origin header (browser pages); never send one.
        r.setValue(nil, forHTTPHeaderField: "Origin")
        if let body {
            r.httpBody = try JSONEncoder().encode(body)
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        return r
    }

    /// Checks status and `ok`, and returns the raw body for decoding.
    public static func check(data: Data, response: URLResponse) throws -> Data {
        guard let http = response as? HTTPURLResponse else { throw APIError.badResponse(0) }
        if http.statusCode == 401 { throw APIError.unauthorized }
        let parsed = try? JSONDecoder().decode(OKResponse.self, from: data)
        if let parsed, !parsed.ok || !(200..<300).contains(http.statusCode) {
            throw APIError.server(parsed.error ?? "ears could not do that.")
        }
        guard (200..<300).contains(http.statusCode) else { throw APIError.badResponse(http.statusCode) }
        guard parsed != nil else { throw APIError.decoding("no ok field") }
        return data
    }

    /// Stop waits for the recorder to flush (up to about 40 s on the server), and summary
    /// and brief do work inline: 90 s for those, 15 s for everything else.
    public static func timeout(for path: String) -> TimeInterval {
        ["/stop", "/summary", "/brief"].contains(path) ? 90 : 15
    }

    func send(_ method: String, _ path: String, body: JSONValue? = nil) async throws -> Data {
        let req = try request(method, path, body: body, timeout: Self.timeout(for: path))
        let data: Data, response: URLResponse
        do {
            (data, response) = try await session.data(for: req)
        } catch {
            throw APIError.transport(error.localizedDescription)
        }
        return try Self.check(data: data, response: response)
    }

    func decode<T: Decodable>(_ type: T.Type, _ data: Data) throws -> T {
        do { return try JSONDecoder().decode(T.self, from: data) } catch { throw APIError.decoding("\(error)") }
    }

    // MARK: Endpoints

    public func state() async throws -> StateSnapshot {
        try decode(StateSnapshot.self, try await send("GET", "/state"))
    }

    /// Starts a recording; returns notes to show the user once (consent notice, engine
    /// fallbacks and the like).
    @discardableResult
    public func start(mode: String, local: Bool) async throws -> [String] {
        let data = try await send("POST", "/start", body: .object(["mode": .string(mode), "local": .bool(local)]))
        return ((try? JSONDecoder().decode(StartResponse.self, from: data))?.notes ?? []).filter { !$0.isEmpty }
    }

    @discardableResult
    public func stop() async throws -> String? {
        try decode(StopResponse.self, try await send("POST", "/stop", body: .object([:]))).transcript
    }

    public func pause() async throws { _ = try await send("POST", "/pause", body: .object([:])) }
    public func resume() async throws { _ = try await send("POST", "/resume", body: .object([:])) }

    public func live(_ on: Bool) async throws {
        _ = try await send("POST", "/live", body: .object(["on": .bool(on)]))
    }

    public func ask(_ text: String) async throws -> String {
        let clipped = String(text.prefix(500))
        return try decode(EidResponse.self, try await send("POST", "/ask", body: .object(["text": .string(clipped)]))).eid
    }

    public func variant(eid: String, want: String) async throws -> String {
        try decode(EidResponse.self, try await send("POST", "/variant",
                                                    body: .object(["eid": .string(eid), "want": .string(want)]))).eid
    }

    public func feedback(eid: String, good: Bool?) async throws {
        _ = try await send("POST", "/feedback",
                           body: .object(["eid": .string(eid), "good": good.map { .bool($0) } ?? .null]))
    }

    public func buildBrief(title: String? = nil) async throws {
        var body: [String: JSONValue] = [:]
        if let title, !title.isEmpty { body["title"] = .string(String(title.prefix(200))) }
        _ = try await send("POST", "/brief", body: .object(body))
    }

    public func setTodo(id: String, done: Bool) async throws {
        _ = try await send("POST", "/todo", body: .object(["id": .string(id), "done": .bool(done)]))
    }

    public func updateSettings(_ partial: [String: JSONValue]) async throws -> Settings {
        try decode(SettingsResponse.self, try await send("POST", "/settings", body: .object(partial))).settings
    }

    public func summary() async throws -> Summary? {
        try decode(SummaryResponse.self, try await send("POST", "/summary", body: .object([:]))).summary
    }

    // MARK: Events

    public enum StreamItem: Sendable {
        case opened
        case message(SSEMessage)
    }

    /// Opens `GET /events`. Yields `.opened` once the server accepted, then each event.
    /// Ends when the server closes; throws on transport errors or when no byte
    /// (event or heartbeat) arrives for `idleTimeout` seconds.
    public func events(idleTimeout: TimeInterval = 45) -> AsyncThrowingStream<StreamItem, Error> {
        let req: URLRequest
        do {
            var r = try request("GET", "/events", timeout: idleTimeout)
            r.setValue("text/event-stream", forHTTPHeaderField: "Accept")
            req = r
        } catch {
            return AsyncThrowingStream { $0.finish(throwing: error) }
        }
        let session = self.session
        return AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    let (bytes, response) = try await session.bytes(for: req)
                    guard let http = response as? HTTPURLResponse else { throw APIError.badResponse(0) }
                    if http.statusCode == 401 { throw APIError.unauthorized }
                    guard http.statusCode == 200 else { throw APIError.badResponse(http.statusCode) }
                    continuation.yield(.opened)
                    var parser = SSEParser()
                    for try await b in bytes {
                        if let m = parser.feed(b) { continuation.yield(.message(m)) }
                    }
                    continuation.finish()
                } catch let e as APIError {
                    continuation.finish(throwing: e)
                } catch {
                    continuation.finish(throwing: Task.isCancelled ? CancellationError() : APIError.transport(error.localizedDescription))
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }
}
