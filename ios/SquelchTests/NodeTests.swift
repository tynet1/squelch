import XCTest
@testable import Squelch

/// Multi-node phase 3: following a node on Monitor.
final class NodeTests: XCTestCase {
    func testNodeStatusMessage() {
        let json = """
        {"type":"node_status","node":"abc","name":"Car","online":true,
         "live":{"connected":true,"status":{"rx_sys":"County","tgid":200,"tgid_tag":"Police","hold_tgid":200}}}
        """
        guard case .nodeStatus(let id, let online, let s)? = FeedMessage.parse(Data(json.utf8)) else {
            return XCTFail("not a node status")
        }
        XCTAssertEqual(id, "abc")
        XCTAssertTrue(online)
        XCTAssertEqual(s?.talkgroupName, "Police")
        XCTAssertEqual(s?.isHolding, true)
    }

    func testNodeGoneAndOp25DownOnNode() {
        let gone = #"{"type":"node_status","node":"abc","name":"Car","online":false,"live":null}"#
        XCTAssertEqual(FeedMessage.parse(Data(gone.utf8)), .nodeStatus(id: "abc", online: false, status: nil))
        let down = #"{"type":"node_status","node":"abc","online":true,"live":{"status":{"error":"op25_unavailable"}}}"#
        XCTAssertEqual(FeedMessage.parse(Data(down.utf8)), .nodeStatus(id: "abc", online: true, status: nil))
    }

    func testNodesListAndStreamURL() throws {
        let json = """
        {"role":"standalone","proto":1,"nodes":[
          {"id":"a","name":"Car","url":"https://car.tail1.ts.net/","online":1,"revoked":0,
           "live":{"status":{"tgid":5,"tgid_tag":"Fire"}}},
          {"id":"b","name":"Home","url":"","online":false,"revoked":false,"live":null}]}
        """
        let res = try JSONDecoder().decode(NodesResponse.self, from: Data(json.utf8))
        XCTAssertEqual(res.nodes.count, 2)
        XCTAssertEqual(res.nodes[0].streamURL?.absoluteString, "https://car.tail1.ts.net/stream")
        XCTAssertTrue(res.nodes[0].online)
        XCTAssertEqual(res.nodes[0].status?.tgid, 5)
        XCTAssertNil(res.nodes[1].streamURL)
        XCTAssertNil(res.nodes[1].status)
    }
}
