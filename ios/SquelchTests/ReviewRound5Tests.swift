import XCTest
@testable import Squelch

/// Code review round 5: server switching (13, 18), credentials per server
/// (14), replay failures (15), transcript search (16), stale search
/// results (17).
@MainActor
final class ReviewRound5Tests: XCTestCase {

    // MARK: 14 · a LAN password belongs to one server

    func testOriginIgnoresPathAndCase() {
        XCTAssertEqual(ServerProfile.origin(of: URL(string: "HTTP://192.168.4.1:8888/x")!), "http://192.168.4.1:8888")
        XCTAssertNotEqual(ServerProfile.origin(of: URL(string: "http://192.168.4.1:8888")!),
                          ServerProfile.origin(of: URL(string: "http://192.168.4.2:8888")!))
        XCTAssertNotEqual(ServerProfile.origin(of: URL(string: "http://192.168.4.1:8888")!),
                          ServerProfile.origin(of: URL(string: "https://192.168.4.1:8888")!))
    }

    func testFilledInPasswordIsNeverSentToAnotherServer() {
        let a = URL(string: "http://192.168.4.1:8888")!
        let b = URL(string: "http://10.0.0.9:8888")!
        let filled = (origin: ServerProfile.origin(of: a), password: "hunter22")
        XCTAssertEqual(ServerProfile.credential(typed: "hunter22", filledIn: filled, for: a), "hunter22")
        XCTAssertEqual(ServerProfile.credential(typed: "hunter22", filledIn: filled, for: b), "")
        // Typed for the new server: sent.
        XCTAssertEqual(ServerProfile.credential(typed: "other", filledIn: filled, for: b), "other")
        XCTAssertEqual(ServerProfile.credential(typed: "typed", filledIn: nil, for: b), "typed")
    }

    // MARK: 16 · transcript search

    func testCallsQuerySendsSaidAndBothTogether() {
        let said = APIClient.callsQuery(said: "\"structure fire\"")
        XCTAssertEqual(said.first { $0.name == "said" }?.value, "\"structure fire\"")
        XCTAssertNil(said.first { $0.name == "q" })
        let both = APIClient.callsQuery(query: "1101", said: "engine")
        XCTAssertEqual(both.first { $0.name == "q" }?.value, "1101")
        XCTAssertEqual(both.first { $0.name == "said" }?.value, "engine")
    }

    func testWordsSaidScopeSearchesTranscripts() async {
        let model = CallsModel()
        var asked: [(String, String)] = []
        model.fetcher = { _, q, said in
            asked.append((q, said))
            return []
        }
        model.query = "ladder"
        model.scope = .said
        await model.reload()
        model.scope = .who
        await model.reload()
        XCTAssertEqual(asked.map { $0.0 }, ["", "ladder"])
        XCTAssertEqual(asked.map { $0.1 }, ["ladder", ""])
    }

    // MARK: 17 · only the latest search's results

    private func call(_ id: Int, _ tag: String) -> Call {
        Call(id: id, started: Double(1000 - id), duration: 3, tgid: id, tag: tag)
    }

    func testSlowOlderSearchDoesNotReplaceNewerResults() async {
        let model = CallsModel()
        model.fetcher = { [self] _, q, _ in
            if q == "fire" {
                try await Task.sleep(nanoseconds: 300_000_000)   // first search answers last
                return [call(1, "Fire")]
            }
            return [call(2, "Police")]
        }
        model.query = "fire"
        let first = Task { await model.reload() }
        try? await Task.sleep(nanoseconds: 50_000_000)
        model.query = "police"
        await model.reload()
        await first.value
        XCTAssertEqual(model.calls.map(\.id), [2])
        XCTAssertFalse(model.loading)
    }

    func testStalePageIsNotAppendedToANewSearch() async {
        let model = CallsModel()
        model.fetcher = { [self] before, q, _ in
            if q == "fire" && before == nil { return (0..<CallsModel.pageSize).map { call($0 + 10, "Fire") } }
            if q == "fire" {
                try await Task.sleep(nanoseconds: 300_000_000)
                return [call(500, "Fire, page 2")]
            }
            return [call(2, "Police")]
        }
        model.query = "fire"
        await model.reload()
        let more = Task { await model.loadMore() }
        try? await Task.sleep(nanoseconds: 50_000_000)
        model.query = "police"
        await model.reload()
        await more.value
        XCTAssertEqual(model.calls.map(\.id), [2])
    }

    // MARK: 15 · a failed replay brings the live audio back

    func testFailedReplayEndsAndRestoresLiveVolume() async throws {
        let player = CallPlayer()
        var active: [Bool] = []
        player.onActive = { active.append($0) }
        // Nothing listens on port 9: the recording never loads.
        let api = APIClient(profile: ServerProfile(url: URL(string: "http://127.0.0.1:9")!))
        player.play(call(7, "Missing"), api: api)
        XCTAssertEqual(player.playingID, 7)
        // AVPlayer can take 15 s or more to give up on a refused
        // connection on a slow CI runner: allow 45 s.
        for _ in 0..<450 where player.playingID != nil {
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        XCTAssertNil(player.playingID)
        XCTAssertEqual(active, [true, false])
        XCTAssertNotNil(player.failure)
    }

    // MARK: 13 · switching servers switches everything

    func testSwitchingServersPointsControlsAndAudioAtTheNewOne() {
        let app = AppState()
        defer { app.forgetServer() }
        let a = ServerProfile(url: URL(string: "http://127.0.0.1:9")!)
        let b = ServerProfile(url: URL(string: "http://127.0.0.2:9")!)
        app.use(a)
        let genA = app.generation
        app.use(b)
        XCTAssertGreaterThan(app.generation, genA)
        XCTAssertEqual(app.api?.profile.url, b.url)
        XCTAssertEqual(app.live.api?.profile.url, b.url)
        XCTAssertNil(app.replay.playingID)
        XCTAssertNil(app.status)
        XCTAssertTrue(app.recentCalls.isEmpty)
    }
}
