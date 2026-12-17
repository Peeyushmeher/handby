import CryptoKit
import Foundation
import Security

/// Runtime pairing with the user's PC. The QR / link is
/// `<app scheme>://pair?v=1&m=<tailscale|lan>&u=<https base url>&c=<code>&n=<pc name>[&fp=<sha256 hex>]`.
/// The scheme isn't checked here, so the product name stays out of the code.
enum NetMode: String, Codable { case tailscale, lan }

struct PairPayload: Equatable {
    let mode: NetMode
    let baseURL: URL
    let code: String
    let pcName: String
    let certSHA256: String?
    /// O-0187 SEC C1: card=1, which only the elevated `admin pair` tool puts in a pinned QR.
    var cardOK = false
}

/// nil unless v == 1, the base URL is https with a host, a code is present, and LAN carries a fingerprint.
func parsePairURL(_ s: String) -> PairPayload? {
    guard let c = URLComponents(string: s.trimmingCharacters(in: .whitespacesAndNewlines)),
          c.host == "pair", let items = c.queryItems else { return nil }
    func q(_ name: String) -> String? {
        guard let v = items.first(where: { $0.name == name })?.value, !v.isEmpty else { return nil }
        return v
    }
    guard q("v") == "1",
          let mode = q("m").flatMap(NetMode.init(rawValue:)),
          let u = q("u"), let base = URL(string: u), base.scheme?.lowercased() == "https",
          let host = base.host, !host.isEmpty,
          let code = q("c") else { return nil }
    var fp: String?
    if let raw = q("fp") {
        guard let f = normalisedFingerprint(raw) else { return nil }
        fp = f
    }
    if mode == .lan && fp == nil { return nil }
    return PairPayload(mode: mode, baseURL: base, code: code, pcName: q("n") ?? host, certSHA256: fp,
                       cardOK: q("card") == "1" && fp != nil)
}

/// 64 ASCII hex chars, lower-cased; nil otherwise.
private func normalisedFingerprint(_ s: String) -> String? {
    let f = s.lowercased()
    let hex = f.utf8.allSatisfy { (0x30...0x39).contains($0) || (0x61...0x66).contains($0) }
    return f.utf8.count == 64 && hex ? f : nil
}

struct Pairing: Codable, Equatable {
    let mode: NetMode
    let baseURL: URL
    let deviceID: String
    let secret: String
    let pcName: String
    let certSHA256: String?
    /// O-0187 SEC C1: this pairing came from an `admin pair` QR with card=1 (nil = an older pairing: no cards).
    var cardOK: Bool? = nil
}

/// O-0187 SEC C1: the phone decides, from what it stored at pairing; the server's flag can only say no.
func cardAllowed(_ p: Pairing, serverSays: Bool) -> Bool { serverSays && p.cardOK == true && p.certSHA256 != nil }

/// Every paired computer (Mac or Windows) plus which one the talk button uses. A re-pair of the same computer
/// (same base URL) replaces its old entry.
struct PairingBook: Codable, Equatable {
    var computers: [Pairing] = []
    var activeID: String?

    var active: Pairing? { computers.first { $0.deviceID == activeID } }

    /// Adds or replaces, and makes it the active one. Replaces only the same computer: same host (reinstalled, new
    /// certificate), same certificate (new address) or same device id. Never by name: the link chooses the name.
    mutating func add(_ p: Pairing) {
        computers.removeAll { $0.deviceID == p.deviceID || Self.isSameComputer($0, host: p.baseURL.host, certSHA256: p.certSHA256) }
        computers.append(p)
        activeID = p.deviceID
    }

    /// Removing the active one falls back to the first one left (nil = none left: the pair screen).
    mutating func remove(_ deviceID: String) {
        computers.removeAll { $0.deviceID == deviceID }
        if active == nil { activeID = computers.first?.deviceID }
    }

    /// The pairing a scan of this host / certificate would replace (shown in the confirm text).
    func replaced(host: String?, certSHA256: String?) -> Pairing? {
        computers.first { Self.isSameComputer($0, host: host, certSHA256: certSHA256) }
    }

    private static func isSameComputer(_ old: Pairing, host: String?, certSHA256: String?) -> Bool {
        (host != nil && old.baseURL.host?.lowercased() == host?.lowercased())
            || (certSHA256 != nil && old.certSHA256?.lowercased() == certSHA256?.lowercased())
    }

    mutating func select(_ deviceID: String) {
        if computers.contains(where: { $0.deviceID == deviceID }) { activeID = deviceID }
    }

    /// Reads what the Keychain holds: a book, or the single Pairing older builds saved.
    static func decode(_ data: Data) -> PairingBook? {
        if let b = try? JSONDecoder().decode(PairingBook.self, from: data) { return b }
        guard let p = try? JSONDecoder().decode(Pairing.self, from: data) else { return nil }
        var b = PairingBook()
        b.add(p)
        return b
    }
}

protocol SecretStore {
    /// No item = an empty book. Throws when the Keychain can't answer (locked since the restart): never "not paired".
    func loadBook() throws -> PairingBook
    func saveBook(_ b: PairingBook) throws
}

struct KeychainError: Error, Equatable { let status: OSStatus }
/// The item is there but isn't a pairing book. Only a new pairing may overwrite it.
struct BookUnreadable: Error {}

extension SecretStore {
    /// The active pairing.
    func load() throws -> Pairing? { try loadBook().active }
    func save(_ p: Pairing) throws {
        var b: PairingBook
        do { b = try loadBook() } catch is BookUnreadable { b = PairingBook() }
        b.add(p)
        try saveBook(b)
    }
    /// Forgets one computer (removed in Settings).
    func forget(_ deviceID: String) throws {
        var b = try loadBook()
        b.remove(deviceID)
        try saveBook(b)
    }
    /// Forgets the active pairing only.
    func clear() throws { if let id = try loadBook().activeID { try forget(id) } }
}

/// One generic-password item holding the JSON-encoded PairingBook, never synced or backed up off-device.
final class KeychainStore: SecretStore {
    private let query: [String: Any]

    init(service: String = (Bundle.main.bundleIdentifier ?? "app") + ".pairing") {
        query = [kSecClass as String: kSecClassGenericPassword,
                 kSecAttrService as String: service,
                 kSecAttrAccount as String: "pairing"]
    }

    func loadBook() throws -> PairingBook {
        var q = query
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &out)
        if status == errSecItemNotFound { return PairingBook() }
        guard status == errSecSuccess else { throw KeychainError(status: status) }
        guard let data = out as? Data, let b = PairingBook.decode(data) else { throw BookUnreadable() }
        return b
    }

    func saveBook(_ b: PairingBook) throws {
        var status: OSStatus
        if b.computers.isEmpty {
            status = SecItemDelete(query as CFDictionary)
            if status == errSecItemNotFound { status = errSecSuccess }
        } else {  // update in place: a failed write must not lose the old pairing
            let values: [String: Any] = [
                kSecValueData as String: try JSONEncoder().encode(b),
                kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            ]
            status = SecItemUpdate(query as CFDictionary, values as CFDictionary)
            if status == errSecItemNotFound {
                status = SecItemAdd(query.merging(values) { $1 } as CFDictionary, nil)
            }
        }
        guard status == errSecSuccess else { throw KeychainError(status: status) }
    }
}

/// GET <base>/token with the device secret.
func tokenRequest(_ p: Pairing) -> URLRequest {
    var r = URLRequest(url: p.baseURL.appendingPathComponent("token"))
    r.httpMethod = "GET"
    r.setValue("Bearer \(p.secret)", forHTTPHeaderField: "Authorization")
    return r
}

/// POST <base>/pair {code, device_name[, key_id, pub]}: trades the one-time code for a device secret.
/// P6: the approval key rides along, so it reaches the computer's safety helper over the pinned HTTPS and never
/// passes through the relay (which could swap it).
func pairRequest(_ q: PairPayload, deviceName: String, signer: ApprovalSigner? = nil) -> URLRequest {
    var body: [String: Any] = ["code": q.code, "device_name": deviceName]
    if let signer {
        body["key_id"] = signer.keyID
        body["pub"] = signer.publicKeyX963.base64EncodedString()
    }
    var r = URLRequest(url: q.baseURL.appendingPathComponent("pair"))
    r.httpMethod = "POST"
    r.setValue("application/json", forHTTPHeaderField: "Content-Type")
    r.httpBody = try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys])
    return r
}

/// P6: POST <base>/<path> with the device secret, straight to the safety helper (the relay never sees it).
func bearerPost(_ p: Pairing, _ path: String, body: [String: Any] = [:]) -> URLRequest {
    var r = URLRequest(url: p.baseURL.appendingPathComponent(path))
    r.httpMethod = "POST"
    r.setValue("Bearer \(p.secret)", forHTTPHeaderField: "Authorization")
    r.setValue("application/json", forHTTPHeaderField: "Content-Type")
    r.httpBody = try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys])
    return r
}

/// POST /key {key_id, pub}: registers this phone's approval key (trust on first use; idempotent for the same key).
func keyRequest(_ p: Pairing, signer: ApprovalSigner) -> URLRequest {
    bearerPost(p, "key", body: ["key_id": signer.keyID, "pub": signer.publicKeyX963.base64EncodedString()])
}

/// POST /stop or /resume: the kill switch, which works even when the relay is down or not to be trusted.
func controlRequest(_ p: Pairing, _ cmd: ControlCommand) -> URLRequest { bearerPost(p, cmd.rawValue) }

/// POST /forget: the computer drops this phone. No device id: the bearer says which phone, so a phone can
/// only ever remove itself.
func forgetRequest(_ p: Pairing) -> URLRequest { bearerPost(p, "forget") }

/// told = the computer dropped this phone (200) or no longer knew it (401). Anything else (offline, an older
/// computer's 404, a pre-helper phone's 403) = it may still list this phone.
enum ForgetStatus: Equatable { case told, notTold }

func readForgetStatus(_ status: Int?) -> ForgetStatus { status == 200 || status == 401 ? .told : .notTold }

/// What a /key answer means. `old` = a computer without the safety helper (404/405): the data message is the way.
enum KeyRegistration: Equatable { case ok, conflict, old, failed }

func readKeyStatus(_ status: Int?) -> KeyRegistration {
    switch status {
    case 200: return .ok
    case 409: return .conflict
    case 404, 405: return .old
    default: return .failed
    }
}

/// "(-1200/-9802)": NSURLError code / CFNetwork stream code, so a screenshot of a failed pairing says which TLS
/// layer refused (-999 = our pin check cancelled, -9802/-9813 = trust or ATS, -98xx else = handshake).
func errorCodes(_ error: Error) -> String {
    let e = error as NSError
    let stream = e.userInfo["_kCFStreamErrorCodeKey"].map { "/\($0)" } ?? ""
    return "(\(e.code)\(stream))"
}

/// True if the certificate's DER SHA-256 equals the fingerprint from the QR (hex, any case).
func certMatches(_ der: Data, sha256Hex: String) -> Bool {
    SHA256.hash(data: der).map { String(format: "%02x", $0) }.joined() == sha256Hex.lowercased()
}
