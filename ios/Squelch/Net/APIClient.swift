import Foundation
import Security

/// Where the Squelch server is. Over Tailscale that's the `tailscale serve`
/// address (https://gobox.tailXXXX.ts.net) and no password is needed: the
/// server trusts requests that come through serve. In LAN mode it's
/// http://<box-ip>:8888 plus the LAN password, sent as a Bearer token
/// (server/security.py accepts that from any non-local peer).
struct ServerProfile: Equatable {
    var url: URL
    var lanPassword: String = ""

    private static let urlKey = "server.url"
    /// Before passwords were kept per server: one password for whatever
    /// server was saved. Moved to that server's own entry on first load.
    private static let legacyAccount = "lan-password"

    /// scheme://host:port. A LAN password belongs to one origin and is never
    /// sent to another.
    var origin: String { Self.origin(of: url) }

    static func origin(of url: URL) -> String {
        let scheme = url.scheme?.lowercased() ?? ""
        let host = url.host?.lowercased() ?? ""
        let port = url.port.map { ":\($0)" } ?? ""
        return "\(scheme)://\(host)\(port)"
    }

    private static func passwordAccount(_ url: URL) -> String { "lan-password " + origin(of: url) }

    static func load() -> ServerProfile? {
        guard let s = UserDefaults.standard.string(forKey: urlKey), let url = URL(string: s) else { return nil }
        if Keychain.read(passwordAccount(url)) == nil, let legacy = Keychain.read(legacyAccount) {
            Keychain.write(passwordAccount(url), legacy)     // it was saved with this server
            Keychain.delete(legacyAccount)
        }
        return ServerProfile(url: url, lanPassword: savedPassword(for: url))
    }

    /// The LAN password kept for this server, or "".
    static func savedPassword(for url: URL) -> String {
        Keychain.read(passwordAccount(url)) ?? ""
    }

    func save() {
        UserDefaults.standard.set(url.absoluteString, forKey: Self.urlKey)
        if lanPassword.isEmpty {
            Keychain.delete(Self.passwordAccount(url))
        } else {
            Keychain.write(Self.passwordAccount(url), lanPassword)
        }
    }

    static func forget() {
        if let s = UserDefaults.standard.string(forKey: urlKey), let url = URL(string: s) {
            Keychain.delete(passwordAccount(url))
        }
        UserDefaults.standard.removeObject(forKey: urlKey)
        Keychain.delete(legacyAccount)
    }

    /// The password to try against `url`: what was typed, unless the field
    /// still holds a password filled in for a different server, which is
    /// never sent anywhere else.
    static func credential(typed: String, filledIn: (origin: String, password: String)?, for url: URL) -> String {
        if let f = filledIn, !f.password.isEmpty, typed == f.password, f.origin != origin(of: url) {
            return ""
        }
        return typed
    }

    /// Accepts "gobox.tail1234.ts.net", "https://gobox...", "192.168.4.1:8888".
    static func normalizedURL(from text: String) -> URL? {
        var s = text.trimmingCharacters(in: .whitespacesAndNewlines)
        while s.hasSuffix("/") { s.removeLast() }
        guard !s.isEmpty else { return nil }
        if !s.contains("://") {
            // A tailnet name is HTTPS through tailscale serve; anything else
            // (an IP or .local name on the go box's Wi-Fi) is LAN mode on 8888.
            let host = s.split(separator: ":").first.map(String.init) ?? s
            if host.hasSuffix(".ts.net") {
                s = "https://" + s
            } else {
                s = "http://" + s + (s.contains(":") ? "" : ":8888")
            }
        }
        guard let url = URL(string: s), let scheme = url.scheme, ["http", "https"].contains(scheme),
              url.host != nil else { return nil }
        return url
    }
}

struct APIError: LocalizedError {
    var status: Int
    var detail: String
    var errorDescription: String? { detail }
}

/// Thin REST client for the endpoints the app uses. Paths and bodies match
/// server/main.py.
struct APIClient {
    var profile: ServerProfile
    var session: URLSession = .shared

    var authHeaders: [String: String] {
        profile.lanPassword.isEmpty ? [:] : ["Authorization": "Bearer \(profile.lanPassword)"]
    }

    func url(_ path: String, query: [URLQueryItem] = []) -> URL {
        var comps = URLComponents(url: profile.url, resolvingAgainstBaseURL: false)!
        comps.path = (comps.path.hasSuffix("/") ? String(comps.path.dropLast()) : comps.path) + path
        comps.queryItems = query.isEmpty ? nil : query
        return comps.url!
    }

    func request(_ path: String, method: String = "GET", query: [URLQueryItem] = [],
                 body: Data? = nil, timeout: TimeInterval = 15) -> URLRequest {
        var req = URLRequest(url: url(path, query: query), timeoutInterval: timeout)
        req.httpMethod = method
        for (k, v) in authHeaders { req.setValue(v, forHTTPHeaderField: k) }
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let body {
            req.httpBody = body
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        return req
    }

    @discardableResult
    func send(_ req: URLRequest) async throws -> Data {
        let (data, resp) = try await session.data(for: req)
        guard let http = resp as? HTTPURLResponse else { return data }
        guard (200..<300).contains(http.statusCode) else {
            throw APIError(status: http.statusCode, detail: Self.explain(http.statusCode, data))
        }
        return data
    }

    func get<T: Decodable>(_ path: String, query: [URLQueryItem] = [], as: T.Type = T.self) async throws -> T {
        let data = try await send(request(path, query: query))
        return try JSONDecoder().decode(T.self, from: data)
    }

    func post(_ path: String) async throws {
        try await send(request(path, method: "POST"))
    }

    // MARK: Endpoints

    /// Cheap check that the server is there and lets us in. /api/watchdog
    /// answers even when OP25 is down (unlike /api/status, which 503s).
    func checkConnection() async throws -> WatchdogState {
        try await get("/api/watchdog", as: WatchdogState.self)
    }

    func status() async throws -> RadioStatus { try await get("/api/status") }

    func nodes() async throws -> NodesResponse { try await get("/api/nodes") }

    /// Monitor's controls for a node, passed on by Central over the node's
    /// control channel: hold, skip, lockout or scan.
    func nodeCommand(_ nodeID: String, _ cmd: String) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["cmd": cmd])
        let id = nodeID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? nodeID
        try await send(request("/api/nodes/\(id)/command", method: "POST", body: body))
    }

    func hold() async throws { try await post("/api/hold") }
    func releaseHold() async throws { try await post("/api/scan") }
    func skip() async throws { try await post("/api/skip") }
    func lockout() async throws { try await post("/api/lockout") }

    /// query: talkgroup name or number, or unit. said: words in the
    /// transcript ("a phrase", pre*). Both together narrow the results.
    func calls(before: Double? = nil, query: String = "", said: String = "", limit: Int = 50) async throws -> [Call] {
        try await get("/api/calls", query: Self.callsQuery(before: before, query: query, said: said, limit: limit))
    }

    static func callsQuery(before: Double? = nil, query: String = "", said: String = "", limit: Int = 50) -> [URLQueryItem] {
        var q = [URLQueryItem(name: "limit", value: String(limit))]
        if let before { q.append(URLQueryItem(name: "before", value: String(before))) }
        if !query.isEmpty { q.append(URLQueryItem(name: "q", value: query)) }
        if !said.isEmpty { q.append(URLQueryItem(name: "said", value: said)) }
        return q
    }

    func setKeep(callID: Int, keep: Bool) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["keep": keep])
        try await send(request("/api/calls/\(callID)", method: "PATCH", body: body))
    }

    var streamURL: URL { url("/stream") }
    func callAudioURL(_ id: Int) -> URL { url("/api/calls/\(id)/audio") }

    func webSocketRequest() -> URLRequest {
        var comps = URLComponents(url: url("/ws"), resolvingAgainstBaseURL: false)!
        comps.scheme = comps.scheme == "https" ? "wss" : "ws"
        var req = URLRequest(url: comps.url!)
        for (k, v) in authHeaders { req.setValue(v, forHTTPHeaderField: k) }
        return req
    }

    static func explain(_ status: Int, _ data: Data) -> String {
        let detail = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["detail"] as? String
        switch status {
        case 401: return "Squelch wants the LAN password. Add it in Server settings."
        case 403: return detail ?? "This Tailscale login isn't allowed (SQUELCH_ALLOWED_USERS)."
        case 400 where detail == "Invalid host header":
            return "The server doesn't accept this address. Use the tailnet name (….ts.net) or add it to SQUELCH_ALLOWED_HOSTS."
        case 429: return detail ?? "Too many wrong passwords. Wait a minute."
        case 503: return detail ?? "OP25 isn't running."
        default: return detail ?? "Server answered \(status)."
        }
    }
}

/// Generic-password Keychain storage for the LAN password.
enum Keychain {
    private static let service = "com.tynet1.squelch"

    private static func base(_ account: String) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: account]
    }

    static func read(_ account: String) -> String? {
        var q = base(account)
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let data = out as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    static func write(_ account: String, _ value: String) {
        delete(account)
        var q = base(account)
        q[kSecValueData as String] = Data(value.utf8)
        // Readable in the background once the phone has been unlocked since boot
        // (the audio keeps running with the screen locked).
        q[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        SecItemAdd(q as CFDictionary, nil)
    }

    static func delete(_ account: String) {
        SecItemDelete(base(account) as CFDictionary)
    }
}
