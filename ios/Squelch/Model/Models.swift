import Foundation

// Shapes the Squelch server sends. Every field is optional on the wire and
// gets a default here, so a newer or older server never breaks decoding.

/// The Monitor tab's status (GET /api/status, and every status message on /ws).
/// See server/op25_client.py normalize_update.
struct RadioStatus: Decodable, Equatable {
    var system: String = ""
    var topLine: String = ""
    var tgid: Int = 0
    var tgidTag: String = ""
    var callActive: Bool = false
    var srcAddr: Int = 0
    var srcTag: String = ""
    var encrypted: Bool = false
    var emergency: Bool = false
    var holdTgid: Int = 0
    var receiver: String = ""
    var signal: Signal?

    init() {}

    enum CodingKeys: String, CodingKey {
        case system = "rx_sys", topLine = "top_line", tgid, tgidTag = "tgid_tag"
        case callActive = "call_active", srcAddr = "src_addr", srcTag = "src_tag"
        case encrypted, emergency, holdTgid = "hold_tgid", receiver, signal
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        system = c.lenientString(.system)
        topLine = c.lenientString(.topLine)
        tgid = c.lenientInt(.tgid)
        tgidTag = c.lenientString(.tgidTag)
        callActive = c.lenientBool(.callActive)
        srcAddr = c.lenientInt(.srcAddr)
        srcTag = c.lenientString(.srcTag)
        encrypted = c.lenientBool(.encrypted)
        emergency = c.lenientBool(.emergency)
        holdTgid = c.lenientInt(.holdTgid)
        receiver = c.lenientString(.receiver)
        signal = try? c.decodeIfPresent(Signal.self, forKey: .signal)
    }

    var isHolding: Bool { holdTgid != 0 }

    /// What to call the current talkgroup on screen and on the lock screen.
    var talkgroupName: String {
        if !tgidTag.isEmpty { return tgidTag }
        return tgid != 0 ? "TG \(tgid)" : ""
    }

    var unitName: String {
        if !srcTag.isEmpty { return srcTag }
        return srcAddr != 0 ? "Unit \(srcAddr)" : ""
    }
}

/// Decode-quality reading (server/signal_quality.py).
struct Signal: Decodable, Equatable {
    var level: String = "none"     // none, poor, fair, good
    var pct: Int = 0

    enum CodingKeys: String, CodingKey { case level, pct }

    init(level: String = "none", pct: Int = 0) {
        self.level = level
        self.pct = pct
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        level = c.lenientString(.level, default: "none")
        pct = c.lenientInt(.pct)
    }
}

/// A logged call (GET /api/calls rows and "call" messages on /ws).
struct Call: Decodable, Identifiable, Equatable {
    var id: Int
    var started: Double = 0          // unix time
    var duration: Double = 0         // seconds
    var tgid: Int?
    var tag: String = ""
    var system: String = ""
    var src: Int?
    var hasAudio: Bool = false
    var keep: Bool = false
    var emergency: Bool = false
    var muted: Bool = false
    var transcript: String?
    var summary: String?

    enum CodingKeys: String, CodingKey {
        case id, started, duration, tgid, tag, system, src, file, keep, emergency, muted, transcript, summary
    }

    init(id: Int, started: Double, duration: Double, tgid: Int?, tag: String, system: String = "",
         src: Int? = nil, hasAudio: Bool = true, emergency: Bool = false, transcript: String? = nil) {
        self.id = id
        self.started = started
        self.duration = duration
        self.tgid = tgid
        self.tag = tag
        self.system = system
        self.src = src
        self.hasAudio = hasAudio
        self.emergency = emergency
        self.transcript = transcript
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.lenientInt(.id)
        started = c.lenientDouble(.started)
        duration = c.lenientDouble(.duration)
        tgid = c.lenientOptionalInt(.tgid)
        tag = c.lenientString(.tag)
        system = c.lenientString(.system)
        src = c.lenientOptionalInt(.src)
        hasAudio = !(c.lenientOptionalString(.file) ?? "").isEmpty
        keep = c.lenientBool(.keep)
        emergency = c.lenientBool(.emergency)
        muted = c.lenientBool(.muted)
        transcript = c.lenientOptionalString(.transcript)
        summary = c.lenientOptionalString(.summary)
    }

    var startDate: Date { Date(timeIntervalSince1970: started) }

    var title: String {
        if !tag.isEmpty { return tag }
        if let tgid { return "TG \(tgid)" }
        return "Unknown talkgroup"
    }

    var durationText: String {
        let s = Int(duration.rounded())
        return s >= 60 ? "\(s / 60)m \(s % 60)s" : "\(s)s"
    }
}

/// The watchdog's state ("type": "watchdog" on /ws, GET /api/watchdog).
struct WatchdogState: Decodable, Equatable {
    var state: String = ""
    var message: String = ""

    enum CodingKeys: String, CodingKey { case state, message }

    init(state: String = "", message: String = "") {
        self.state = state
        self.message = message
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        state = c.lenientString(.state)
        message = c.lenientString(.message)
    }

    /// Worth showing a banner for (anything but a healthy or idle watchdog).
    var isProblem: Bool {
        !["", "ok", "disabled", "waiting", "paused", "op25_stopped"].contains(state.lowercased())
    }
}

/// One message from /ws, routed by its "type" (status messages have none).
/// A remote node paired with this server (Central), from /api/nodes.
/// Monitor can follow one: its audio plays from the node's own address.
struct NodeInfo: Decodable, Equatable, Identifiable {
    var id: String
    var name: String
    var url: String = ""
    var online: Bool = false
    var revoked: Bool = false
    /// What the node reported last over its control channel (nil: not connected).
    var status: RadioStatus?

    enum CodingKeys: String, CodingKey { case id, name, url, online, revoked, live }
    enum LiveKeys: String, CodingKey { case status }

    init(id: String, name: String, url: String = "", online: Bool = false, status: RadioStatus? = nil) {
        self.id = id
        self.name = name
        self.url = url
        self.online = online
        self.status = status
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.lenientString(.id)
        name = c.lenientString(.name)
        url = c.lenientString(.url)
        online = c.lenientBool(.online)
        revoked = c.lenientBool(.revoked)
        if let live = try? c.nestedContainer(keyedBy: LiveKeys.self, forKey: .live) {
            status = try? live.decodeIfPresent(RadioStatus.self, forKey: .status)
        }
    }

    /// The node's live audio, or nil if it has no usable address.
    var streamURL: URL? {
        var s = url.trimmingCharacters(in: .whitespaces)
        while s.hasSuffix("/") { s.removeLast() }
        guard s.hasPrefix("http://") || s.hasPrefix("https://"), let u = URL(string: s + "/stream") else { return nil }
        return u
    }
}

struct NodesResponse: Decodable {
    var role: String = "standalone"
    var nodes: [NodeInfo] = []
}

enum FeedMessage: Equatable {
    case status(RadioStatus)
    case op25Unavailable
    /// A node's control channel opened, closed or reported what's playing.
    case nodeStatus(id: String, online: Bool, status: RadioStatus?)
    case call(Call)
    case transcript(callID: Int, text: String?)
    case watchdog(WatchdogState)
    case other(String)

    static func parse(_ data: Data) -> FeedMessage? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        let dec = JSONDecoder()
        switch obj["type"] as? String {
        case nil:
            if obj["error"] != nil { return .op25Unavailable }
            return (try? dec.decode(RadioStatus.self, from: data)).map(FeedMessage.status)
        case "call":
            return (try? dec.decode(Call.self, from: data)).map(FeedMessage.call)
        case "transcript":
            guard let id = obj["id"] as? Int else { return nil }
            return .transcript(callID: id, text: obj["text"] as? String)
        case "watchdog":
            return (try? dec.decode(WatchdogState.self, from: data)).map(FeedMessage.watchdog)
        case "node_status":
            guard let id = obj["node"] as? String else { return nil }
            var status: RadioStatus?
            if let live = obj["live"] as? [String: Any], let st = live["status"] as? [String: Any],
               st["error"] == nil, let raw = try? JSONSerialization.data(withJSONObject: st) {
                status = try? dec.decode(RadioStatus.self, from: raw)
            }
            return .nodeStatus(id: id, online: obj["online"] as? Bool ?? false, status: status)
        case let t?:
            return .other(t)
        }
    }
}

// MARK: - Lenient decoding helpers (SQLite booleans arrive as 0/1, ids may be null)

extension KeyedDecodingContainer {
    func lenientString(_ key: Key, default def: String = "") -> String {
        lenientOptionalString(key) ?? def
    }

    func lenientOptionalString(_ key: Key) -> String? {
        if let s = try? decodeIfPresent(String.self, forKey: key) { return s }
        if let i = try? decodeIfPresent(Int.self, forKey: key) { return String(i) }
        return nil
    }

    func lenientOptionalInt(_ key: Key) -> Int? {
        if let i = try? decodeIfPresent(Int.self, forKey: key) { return i }
        if let d = try? decodeIfPresent(Double.self, forKey: key) { return Int(d) }
        if let s = try? decodeIfPresent(String.self, forKey: key) { return Int(s) }
        return nil
    }

    func lenientInt(_ key: Key) -> Int { lenientOptionalInt(key) ?? 0 }

    func lenientDouble(_ key: Key) -> Double {
        if let d = try? decodeIfPresent(Double.self, forKey: key) { return d }
        return 0
    }

    func lenientBool(_ key: Key) -> Bool {
        if let b = try? decodeIfPresent(Bool.self, forKey: key) { return b }
        if let i = try? decodeIfPresent(Int.self, forKey: key) { return i != 0 }
        return false
    }
}
