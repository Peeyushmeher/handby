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

    /// Adds or replaces, and makes it the active one.
    mutating func add(_ p: Pairing) {
        computers.removeAll { $0.baseURL == p.baseURL || $0.deviceID == p.deviceID }
        computers.append(p)
        activeID = p.deviceID
    }

    /// Removing the active one falls back to the first one left (nil = none left: the pair screen).
    mutating func remove(_ deviceID: String) {
        computers.removeAll { $0.deviceID == deviceID }
        if active == nil { activeID = computers.first?.deviceID }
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
    func loadBook() -> PairingBook
    func saveBook(_ b: PairingBook) throws
}

extension SecretStore {
    /// The active pairing.
    func load() -> Pairing? { loadBook().active }
    func save(_ p: Pairing) throws { var b = loadBook(); b.add(p); try saveBook(b) }
    /// Forgets the active pairing only (Unpair, or a 401 from that computer).
    func clear() {
        var b = loadBook()
        guard let id = b.activeID else { return }
        b.remove(id)
        try? saveBook(b)
    }
}

struct KeychainError: Error { let status: OSStatus }

/// One generic-password item holding the JSON-encoded PairingBook, never synced or backed up off-device.
final class KeychainStore: SecretStore {
    private let query: [String: Any]

    init(service: String = (Bundle.main.bundleIdentifier ?? "app") + ".pairing") {
        query = [kSecClass as String: kSecClassGenericPassword,
                 kSecAttrService as String: service,
                 kSecAttrAccount as String: "pairing"]
    }

    func loadBook() -> PairingBook {
        var q = query
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let data = out as? Data else { return PairingBook() }
        return PairingBook.decode(data) ?? PairingBook()
    }

    func saveBook(_ b: PairingBook) throws {
        SecItemDelete(query as CFDictionary)
        guard !b.computers.isEmpty else { return }
        var q = query
        q[kSecValueData as String] = try JSONEncoder().encode(b)
        q[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status = SecItemAdd(q as CFDictionary, nil)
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
