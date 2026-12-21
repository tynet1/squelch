import Foundation
import Observation

/// Everything the screens share: the server, the live feed, the live player,
/// and the current radio status.
@MainActor
@Observable
final class AppState {
    private(set) var profile: ServerProfile?
    private(set) var status: RadioStatus?
    private(set) var op25Down = false
    private(set) var feedState: LiveFeed.State = .idle
    private(set) var watchdog: WatchdogState?
    private(set) var recentCalls: [Call] = []
    /// A short message after a control fails ("OP25 isn't running").
    var notice: String?
    /// A control waiting on the server, so its button can show a spinner.
    private(set) var busy: Control?

    let live = LivePlayer()
    let replay = CallPlayer()
    @ObservationIgnored private let feed = LiveFeed()
    /// Bumped on every server change: answers to requests made for an
    /// earlier server are dropped.
    @ObservationIgnored private(set) var generation = 0
    let demo: Bool

    enum Control: String { case hold, skip, lockout }

    var api: APIClient? { profile.map { APIClient(profile: $0) } }
    var isConnected: Bool { feedState == .live || demo }

    init(demo: Bool = false) {
        self.demo = demo
        feed.onMessage = { [weak self] in self?.handle($0) }
        feed.onState = { [weak self] state in
            guard let self else { return }
            self.feedState = state
            self.refreshNowPlaying()
        }
        live.onSkip = { [weak self] in self?.skip() }
        live.onHold = { [weak self] in self?.toggleHold() }
        replay.onActive = { [weak self] active in self?.live.duck(active) }

        if demo {
            loadDemo()
        } else if let saved = ServerProfile.load() {
            use(saved)
        }
    }

    // MARK: Server

    /// Connect to a server. Everything that talked to the previous one
    /// (live audio, a replay, the feed, requests in flight) stops first, so
    /// the controls and the audio always point at the same box. Live audio
    /// that was on comes back on the new server.
    func use(_ profile: ServerProfile) {
        let wasListening = live.isOn
        disconnect()
        profile.save()
        self.profile = profile
        live.api = api
        if let api {
            feed.start(api)
            let gen = generation
            Task { await loadRecentCalls(api, generation: gen) }
            if wasListening { live.start() }
        }
    }

    func forgetServer() {
        disconnect()
        ServerProfile.forget()
        profile = nil
    }

    private func disconnect() {
        generation += 1
        feed.stop()
        live.stop()
        replay.stop()
        live.api = nil
        status = nil
        op25Down = false
        recentCalls = []
        watchdog = nil
        notice = nil
        busy = nil
    }

    /// Back in the foreground: reconnect the feed at once instead of waiting
    /// out its backoff. In the background with nothing playing, let it go.
    func sceneBecameActive() {
        guard !demo, let api else { return }
        if feedState != .live { feed.start(api) }
    }

    func sceneEnteredBackground() {
        guard !demo, !live.isOn else { return }
        feed.stop()
    }

    private func loadRecentCalls(_ api: APIClient, generation gen: Int) async {
        if let calls = try? await api.calls(limit: 15), gen == generation { recentCalls = calls }
    }

    // MARK: Feed

    private func handle(_ msg: FeedMessage) {
        switch msg {
        case .status(let s):
            op25Down = false
            if s != status {
                status = s
                refreshNowPlaying()
            }
        case .op25Unavailable:
            op25Down = true
            status = nil
            refreshNowPlaying()
        case .call(let c):
            recentCalls.removeAll { $0.id == c.id }
            recentCalls.insert(c, at: 0)
            if recentCalls.count > 30 { recentCalls.removeLast(recentCalls.count - 30) }
        case .transcript(let id, let text):
            if let i = recentCalls.firstIndex(where: { $0.id == id }) { recentCalls[i].transcript = text }
        case .watchdog(let w):
            watchdog = w
        case .other:
            break
        }
    }

    private func refreshNowPlaying() {
        live.updateNowPlaying(status: status, connected: isConnected)
    }

    // MARK: Controls

    func toggleHold() {
        if status?.isHolding == true {
            run(.hold) { try await $0.releaseHold() }
        } else {
            run(.hold) { try await $0.hold() }
        }
    }

    func skip() { run(.skip) { try await $0.skip() } }
    func lockout() { run(.lockout) { try await $0.lockout() } }

    private func run(_ control: Control, _ op: @escaping (APIClient) async throws -> Void) {
        guard !demo, let api else { return }
        busy = control
        let gen = generation
        Task {
            defer { if gen == generation { busy = nil } }
            do {
                try await op(api)
            } catch {
                if gen == generation { notice = error.localizedDescription }
            }
        }
    }

    // MARK: Demo (Simulator screenshots in CI, launched with -demo)

    private func loadDemo() {
        profile = ServerProfile(url: URL(string: "https://gobox.example.ts.net")!)
        feedState = .live
        var s = RadioStatus()
        s.system = "RWC Phoenix"
        s.topLine = "RWC Phoenix · Site 1 Simulcast"
        s.tgid = 1101
        s.tgidTag = "PHX Fire Dispatch"
        s.callActive = true
        s.srcAddr = 1402214
        s.srcTag = "Engine 214"
        s.signal = Signal(level: "good", pct: 86)
        status = s
        let now = Date().timeIntervalSince1970
        recentCalls = [
            Call(id: 6, started: now - 40, duration: 12, tgid: 1101, tag: "PHX Fire Dispatch", src: 1402214,
                 transcript: "Engine 214, Ladder 9, respond to a structure fire, 3400 block of North 7th Street."),
            Call(id: 5, started: now - 95, duration: 6, tgid: 1203, tag: "PHX Fire Tac 3", src: 1402109,
                 transcript: "Tac 3 copies, staging on 7th Street."),
            Call(id: 4, started: now - 160, duration: 21, tgid: 2001, tag: "PHX PD South Mountain", src: 2100417,
                 emergency: true, transcript: "Emergency button activated, unit 417."),
            Call(id: 3, started: now - 300, duration: 4, tgid: 1101, tag: "PHX Fire Dispatch", src: 1400001),
            Call(id: 2, started: now - 420, duration: 9, tgid: 3005, tag: "Tempe PD Dispatch", src: 3000881,
                 transcript: "Copy, en route to Mill and University."),
        ]
    }
}
