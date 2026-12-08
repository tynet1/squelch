import XCTest
@testable import Squelch

final class ModelTests: XCTestCase {
    func testStatusMessageDecodes() throws {
        let json = """
        {"rx_sys":"RWC","top_line":"RWC Site 1","cc_freq":851.0,"tgid":1101,"tgid_tag":"Fire Dispatch",
         "call_active":true,"du_freq":852.1,"src_addr":1402214,"src_tag":"","encrypted":false,
         "emergency":true,"hold_tgid":0,"voice_msgqid":0,"receiver":"voice",
         "signal":{"level":"good","rate":0.01,"pct":86,"silent_for":null}}
        """
        guard case .status(let s)? = FeedMessage.parse(Data(json.utf8)) else { return XCTFail("not a status") }
        XCTAssertEqual(s.talkgroupName, "Fire Dispatch")
        XCTAssertEqual(s.unitName, "Unit 1402214")
        XCTAssertTrue(s.emergency)
        XCTAssertEqual(s.signal?.pct, 86)
        XCTAssertFalse(s.isHolding)
    }

    func testOp25UnavailableMessage() {
        XCTAssertEqual(FeedMessage.parse(Data(#"{"error":"op25_unavailable"}"#.utf8)), .op25Unavailable)
    }

    func testCallRowWithSQLiteBooleans() throws {
        let json = """
        {"type":"call","id":42,"started":1765230000.5,"duration":12.4,"tgid":null,"tag":"","system":"RWC",
         "src":null,"freq":null,"muted":0,"file":"2026/12/08/42.mp3","size":1234,"keep":1,"emergency":0,
         "transcript":null,"transcript_status":null,"summary":null,"incidents":[]}
        """
        guard case .call(let c)? = FeedMessage.parse(Data(json.utf8)) else { return XCTFail("not a call") }
        XCTAssertEqual(c.id, 42)
        XCTAssertTrue(c.keep)
        XCTAssertTrue(c.hasAudio)
        XCTAssertEqual(c.title, "Unknown talkgroup")
        XCTAssertEqual(c.durationText, "12s")
    }

    func testWatchdogAndUnknownTypes() {
        guard case .watchdog(let w)? = FeedMessage.parse(Data(#"{"type":"watchdog","state":"replug_needed","message":"Replug"}"#.utf8))
        else { return XCTFail() }
        XCTAssertTrue(w.isProblem)
        XCTAssertEqual(FeedMessage.parse(Data(#"{"type":"lists","mute":[]}"#.utf8)), .other("lists"))
    }

    func testAddressNormalizing() {
        XCTAssertEqual(ServerProfile.normalizedURL(from: "gobox.tail12.ts.net")?.absoluteString, "https://gobox.tail12.ts.net")
        XCTAssertEqual(ServerProfile.normalizedURL(from: " https://gobox.tail12.ts.net/ ")?.absoluteString, "https://gobox.tail12.ts.net")
        XCTAssertEqual(ServerProfile.normalizedURL(from: "192.168.4.1")?.absoluteString, "http://192.168.4.1:8888")
        XCTAssertEqual(ServerProfile.normalizedURL(from: "gobox.local:9000")?.absoluteString, "http://gobox.local:9000")
        XCTAssertNil(ServerProfile.normalizedURL(from: "   "))
    }

    func testAPIURLsAndAuth() {
        let api = APIClient(profile: ServerProfile(url: URL(string: "http://192.168.4.1:8888")!, lanPassword: "hunter22"))
        XCTAssertEqual(api.streamURL.absoluteString, "http://192.168.4.1:8888/stream")
        XCTAssertEqual(api.webSocketRequest().url?.absoluteString, "ws://192.168.4.1:8888/ws")
        XCTAssertEqual(api.authHeaders["Authorization"], "Bearer hunter22")
        let ts = APIClient(profile: ServerProfile(url: URL(string: "https://gobox.x.ts.net")!))
        XCTAssertEqual(ts.webSocketRequest().url?.absoluteString, "wss://gobox.x.ts.net/ws")
        XCTAssertTrue(ts.authHeaders.isEmpty)
        XCTAssertEqual(ts.url("/api/calls", query: [URLQueryItem(name: "q", value: "fire 7th")]).absoluteString,
                       "https://gobox.x.ts.net/api/calls?q=fire%207th")
    }
}
