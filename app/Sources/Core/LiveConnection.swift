// Keeps one live connection to the API: find the server, open the event stream, load
// /state once the stream is open (so nothing between the two is missed), forward events,
// and reconnect with backoff whenever the stream ends or fails.

import Foundation

public enum ConnectionSignal: Sendable {
    /// Stream open and state loaded; the client is ready for requests.
    case connected(APIClient, StateSnapshot)
    case event(ServerEvent)
    /// Lost or could not connect; `retryIn` seconds until the next try.
    case disconnected(reason: String, retryIn: Double)
}

public final class LiveConnection: Sendable {
    public typealias EndpointProvider = @Sendable () async throws -> Endpoint

    private let provider: EndpointProvider
    private let idleTimeout: TimeInterval
    private let backoffCap: Double

    public init(idleTimeout: TimeInterval = 45, backoffCap: Double = 5, provider: @escaping EndpointProvider) {
        self.provider = provider
        self.idleTimeout = idleTimeout
        self.backoffCap = backoffCap
    }

    /// Runs until the consumer stops iterating.
    public func signals() -> AsyncStream<ConnectionSignal> {
        let provider = self.provider, idle = self.idleTimeout, cap = self.backoffCap
        return AsyncStream { continuation in
            let task = Task {
                var backoff = Backoff(cap: cap)
                while !Task.isCancelled {
                    var reason = "Connection to ears closed."
                    do {
                        let ep = try await provider()
                        let client = APIClient(endpoint: ep)
                        for try await item in client.events(idleTimeout: idle) {
                            switch item {
                            case .opened:
                                let snap = try await client.state()
                                backoff.reset()
                                continuation.yield(.connected(client, snap))
                            case .message(let m):
                                if let ev = try? ServerEvent.decode(event: m.event, data: Data(m.data.utf8)) {
                                    continuation.yield(.event(ev))
                                }
                            }
                        }
                    } catch is CancellationError {
                        break
                    } catch {
                        reason = "\(error)"
                    }
                    if Task.isCancelled { break }
                    let wait = backoff.next()
                    continuation.yield(.disconnected(reason: reason, retryIn: wait))
                    try? await Task.sleep(nanoseconds: UInt64(wait * 1_000_000_000))
                }
                continuation.finish()
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }
}
