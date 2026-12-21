import Foundation

/// The /ws WebSocket: status updates, new calls, transcripts, watchdog state.
/// Reconnects on its own with backoff (1 s doubling to 30 s), like the web UI.
@MainActor
final class LiveFeed {
    enum State: Equatable {
        case idle
        case connecting
        case live
        case offline(String)
    }

    var onMessage: @MainActor (FeedMessage) -> Void = { _ in }
    var onState: @MainActor (State) -> Void = { _ in }

    private var task: Task<Void, Never>?

    func start(_ api: APIClient) {
        stop()
        task = Task { [weak self] in await self?.run(api) }
    }

    func stop() {
        task?.cancel()
        task = nil
        onState(.idle)
    }

    private func run(_ api: APIClient) async {
        var backoff: Double = 1
        while !Task.isCancelled {
            onState(.connecting)
            let ws = URLSession.shared.webSocketTask(with: api.webSocketRequest())
            ws.resume()
            // The server only reads to keep the socket open; a ping now and
            // then keeps NAT and the Tailscale tunnel from timing it out.
            let pinger = Task {
                while !Task.isCancelled {
                    try? await Task.sleep(nanoseconds: 20_000_000_000)
                    try? await ws.send(.string("ping"))
                }
            }
            var reason = "Disconnected"
            do {
                var first = true
                while !Task.isCancelled {
                    let msg = try await ws.receive()
                    if Task.isCancelled { break }     // stopped (e.g. another server): drop it
                    if first {
                        first = false
                        backoff = 1
                        onState(.live)
                    }
                    let data: Data?
                    switch msg {
                    case .string(let s): data = s.data(using: .utf8)
                    case .data(let d): data = d
                    @unknown default: data = nil
                    }
                    if let data, let parsed = FeedMessage.parse(data) { onMessage(parsed) }
                }
            } catch {
                reason = Self.describe(error, ws)
            }
            pinger.cancel()
            ws.cancel(with: .goingAway, reason: nil)
            if Task.isCancelled { break }
            onState(.offline(reason))
            try? await Task.sleep(nanoseconds: UInt64(backoff * 1_000_000_000))
            backoff = min(backoff * 2, 30)
        }
    }

    private static func describe(_ error: Error, _ ws: URLSessionWebSocketTask) -> String {
        if let http = ws.response as? HTTPURLResponse, !(200..<300).contains(http.statusCode), http.statusCode != 101 {
            return APIClient.explain(http.statusCode, Data())
        }
        let ns = error as NSError
        if ns.domain == NSURLErrorDomain {
            switch ns.code {
            case NSURLErrorNotConnectedToInternet: return "No network"
            case NSURLErrorCannotFindHost, NSURLErrorDNSLookupFailed:
                return "Can't find the box. Is Tailscale on?"
            case NSURLErrorTimedOut, NSURLErrorCannotConnectToHost:
                return "Can't reach the box. Is Tailscale on?"
            default: break
            }
        }
        return "Disconnected"
    }
}
