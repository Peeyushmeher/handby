@testable import BossVoice
import CryptoKit
import Security
import XCTest

/// Keychain stand-in for tests (Task 15 reuses it).
final class MemoryStore: SecretStore {
    private var book = PairingBook()
    func loadBook() -> PairingBook { book }
    func saveBook(_ b: PairingBook) throws { book = b }
}

final class PairingTests: XCTestCase {
    func testErrorCodesShowURLAndStreamCodes() {
        let e = NSError(domain: NSURLErrorDomain, code: -1200, userInfo: ["_kCFStreamErrorCodeKey": -9802])
        XCTAssertEqual(errorCodes(e), "(-1200/-9802)")
        XCTAssertEqual(errorCodes(NSError(domain: NSURLErrorDomain, code: -999)), "(-999)")
    }

    let fp = String(repeating: "ab", count: 32)

    func link(_ query: String) -> String { "app://pair?" + query }

    func testParseTailscale() throws {
        let p = try XCTUnwrap(parsePairURL(link("v=1&m=tailscale&u=https%3A%2F%2Fpc.tail1.ts.net&c=abc123&n=Office%20PC")))
        XCTAssertEqual(p, PairPayload(mode: .tailscale, baseURL: URL(string: "https://pc.tail1.ts.net")!,
                                      code: "abc123", pcName: "Office PC", certSHA256: nil))
    }

    func testParseLanNeedsFingerprint() throws {
        XCTAssertNil(parsePairURL(link("v=1&m=lan&u=https://192.168.1.20:18788&c=abc&n=pc")))
        XCTAssertNil(parsePairURL(link("v=1&m=lan&u=https://192.168.1.20:18788&c=abc&n=pc&fp=abcd")))
        XCTAssertNil(parsePairURL(link("v=1&m=lan&u=https://192.168.1.20:18788&c=abc&n=pc&fp=" + String(repeating: "zz", count: 32))))
        let p = try XCTUnwrap(parsePairURL(link("v=1&m=lan&u=https://192.168.1.20:18788&c=abc&n=pc&fp=" + fp.uppercased())))
        XCTAssertEqual(p.mode, .lan)
        XCTAssertEqual(p.certSHA256, fp)  // normalised to lower case
        XCTAssertEqual(p.baseURL.port, 18788)
    }

    func testParseRejectsWrongVersion() {
        XCTAssertNil(parsePairURL(link("v=2&m=tailscale&u=https://pc.ts.net&c=abc&n=pc")))
        XCTAssertNil(parsePairURL(link("m=tailscale&u=https://pc.ts.net&c=abc&n=pc")))
        XCTAssertNil(parsePairURL(link("v=1&m=wan&u=https://pc.ts.net&c=abc&n=pc")))
        XCTAssertNil(parsePairURL("app://other?v=1&m=tailscale&u=https://pc.ts.net&c=abc&n=pc"))
        XCTAssertNil(parsePairURL("not a url"))
    }

    func testParseRejectsHTTP() {
        XCTAssertNil(parsePairURL(link("v=1&m=tailscale&u=http://pc.ts.net&c=abc&n=pc")))
        XCTAssertNil(parsePairURL(link("v=1&m=lan&u=http://192.168.1.20:18788&c=abc&n=pc&fp=" + fp)))
        XCTAssertNil(parsePairURL(link("v=1&m=tailscale&u=https://&c=abc&n=pc")))
    }

    func testParseRejectsMissingCode() {
        XCTAssertNil(parsePairURL(link("v=1&m=tailscale&u=https://pc.ts.net&n=pc")))
        XCTAssertNil(parsePairURL(link("v=1&m=tailscale&u=https://pc.ts.net&c=&n=pc")))
    }

    func testParseTrimsWhitespaceAndDefaultsName() throws {
        let p = try XCTUnwrap(parsePairURL("  " + link("v=1&m=tailscale&u=https://pc.ts.net&c=abc") + "\n"))
        XCTAssertEqual(p.pcName, "pc.ts.net")
    }

    func testTokenRequestHasBearer() {
        let p = Pairing(mode: .tailscale, baseURL: URL(string: "https://pc.ts.net")!, deviceID: "d1",
                        secret: "s3cr3t", pcName: "pc", certSHA256: nil)
        let r = tokenRequest(p)
        XCTAssertEqual(r.url?.absoluteString, "https://pc.ts.net/token")
        XCTAssertEqual(r.httpMethod, "GET")
        XCTAssertEqual(r.value(forHTTPHeaderField: "Authorization"), "Bearer s3cr3t")
    }

    func testPairRequestBody() throws {
        let q = PairPayload(mode: .lan, baseURL: URL(string: "https://192.168.1.20:18788")!, code: "c0de",
                            pcName: "pc", certSHA256: fp)
        let r = pairRequest(q, deviceName: "Sam's iPhone \"✓\"")
        XCTAssertEqual(r.url?.absoluteString, "https://192.168.1.20:18788/pair")
        XCTAssertEqual(r.httpMethod, "POST")
        XCTAssertEqual(r.value(forHTTPHeaderField: "Content-Type"), "application/json")
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: XCTUnwrap(r.httpBody)) as? [String: String])
        XCTAssertEqual(body, ["code": "c0de", "device_name": "Sam's iPhone \"✓\""])
        XCTAssertNil(r.value(forHTTPHeaderField: "Authorization"))
    }

    func testCertMatches() {
        let der = Data([0x30, 0x82, 0x01, 0x0A])
        let hex = SHA256.hash(data: der).map { String(format: "%02x", $0) }.joined()
        XCTAssertTrue(certMatches(der, sha256Hex: hex))
        XCTAssertTrue(certMatches(der, sha256Hex: hex.uppercased()))
        XCTAssertFalse(certMatches(der + Data([0]), sha256Hex: hex))
        XCTAssertFalse(certMatches(der, sha256Hex: ""))
    }

    func testInMemoryStoreRoundTrip() throws {
        let store: SecretStore = MemoryStore()
        XCTAssertNil(try store.load())
        let p = Pairing(mode: .lan, baseURL: URL(string: "https://192.168.1.20:18788")!, deviceID: "d1",
                        secret: "s", pcName: "pc", certSHA256: fp)
        try store.save(p)
        XCTAssertEqual(try store.load(), p)
        // What KeychainStore stores: the Codable round trip must be lossless.
        XCTAssertEqual(try JSONDecoder().decode(Pairing.self, from: JSONEncoder().encode(p)), p)
        try store.clear()
        XCTAssertNil(try store.load())
    }
}

// MARK: - Task 15: pairing in the app, pinned TLS, off-LAN message, Stop

/// Two throwaway self-signed P-256 certs (no private keys kept); only their DER bytes matter here.
private let pinnedDER = Data(base64Encoded: "MIIBEzCBuaADAgECAgEBMAoGCCqGSM49BAMCMBMxETAPBgNVBAMMCHBpbm5lZC1hMB4XDTI2MDEwMTAwMDAwMFoXDTM1MTIzMDAwMDAwMFowEzERMA8GA1UEAwwIcGlubmVkLWEwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAASnbgCJn3bvcCBMhiJa+2U1/KQCh/swJIeu4+eF7TlJ58hvqCawgTuh2GtHd8b5+18+Fa6kYNHAvbARb4VtsQ+3MAoGCCqGSM49BAMCA0kAMEYCIQCtDSacCLQn8DkYbXT8pNp6rQE7SouJGiaZcbgRmeWTuAIhAMY/EfS3Eie6nhqExwmcQVfSWehC3WVfYR8vnSeuki8n")!
private let otherDER = Data(base64Encoded: "MIIBDzCBt6ADAgECAgEBMAoGCCqGSM49BAMCMBIxEDAOBgNVBAMMB290aGVyLWIwHhcNMjYwMTAxMDAwMDAwWhcNMzUxMjMwMDAwMDAwWjASMRAwDgYDVQQDDAdvdGhlci1iMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEMV3FXr61kKJ0VgZuf76tjy2xrgQJQwqosSnnQucAODpzHzf/6tOH7bvJc3V3Pk6fIJRNp0AXnlVvXSMpLNvVhTAKBggqhkjOPQQDAgNHADBEAiAWGCBhGPuOV+omBnjCijHjjJp8NibALzeW1wd3US9XRwIgZi6MhZ/HLz+zidbEB1IvtM/rHRR8V9R2Lu3Ot6w615c=")!

private func trust(_ der: Data) throws -> SecTrust {
    let cert = try XCTUnwrap(SecCertificateCreateWithData(nil, der as CFData))
    var t: SecTrust?
    XCTAssertEqual(SecTrustCreateWithCertificates(cert, SecPolicyCreateBasicX509(), &t), errSecSuccess)
    return try XCTUnwrap(t)
}

private func hex(_ d: Data) -> String { SHA256.hash(data: d).map { String(format: "%02x", $0) }.joined() }

final class AppPairingTests: XCTestCase {
    let lan = Pairing(mode: .lan, baseURL: URL(string: "https://192.168.1.20:18788")!, deviceID: "d1",
                      secret: "s", pcName: "pc", certSHA256: String(repeating: "ab", count: 32))

    func testUnauthorizedKeepsPairing() throws {
        let store = MemoryStore()
        try store.save(lan)
        XCTAssertThrowsError(try readTokenResponse(status: 401, data: Data("{}".utf8))) {
            XCTAssertEqual($0 as? PairingError, .unauthorized)
            XCTAssertEqual(classifyFailure($0, mode: .lan, onLocalLink: true, localNetworkDenied: false), .needsPairing)
        }
        XCTAssertEqual(try store.load(), lan)
        // a good answer decodes
        let ok = try readTokenResponse(status: 200, data: Data(#"{"serverUrl":"ws://192.168.1.20:17880","participantToken":"t"}"#.utf8))
        XCTAssertEqual(ok.serverUrl, "ws://192.168.1.20:17880")
        XCTAssertEqual(ok.participantToken, "t")
        XCTAssertNotNil(try store.load())
        // other HTTP errors (429, 500) keep the pairing too
        XCTAssertThrowsError(try readTokenResponse(status: 429, data: Data()))
        XCTAssertNotNil(try store.load())
    }

    func testNoPairingShowsPairView() throws {
        let store = MemoryStore()
        XCTAssertEqual(initialLink(store), .needsPairing)
        try store.save(lan)
        XCTAssertEqual(initialLink(store), .ok)
    }

    func testUnreachableShowsOffLanMessage() {
        let down = URLError(.cannotConnectToHost)
        XCTAssertEqual(classifyFailure(down, mode: .lan, onLocalLink: false, localNetworkDenied: false), .offHomeNetwork)
        XCTAssertEqual(classifyFailure(URLError(.timedOut), mode: .lan, onLocalLink: true, localNetworkDenied: false), .pcNotAnswering)
        XCTAssertEqual(classifyFailure(down, mode: .lan, onLocalLink: true, localNetworkDenied: true), .localNetworkDenied)
        XCTAssertEqual(classifyFailure(down, mode: .tailscale, onLocalLink: false, localNetworkDenied: false), .tailscaleUnreachable)
        XCTAssertNil(classifyFailure(URLError(.badServerResponse), mode: .lan, onLocalLink: false, localNetworkDenied: false))
        // every status the UI can show has words for the user
        for s in [LinkStatus.needsPairing, .offHomeNetwork, .pcNotAnswering, .localNetworkDenied, .tailscaleUnreachable] {
            XCTAssertFalse(s.message(pcName: "pc").isEmpty)
        }
    }

    func testPinnedTrustRejectsOtherCert() throws {
        let pin = PinnedTrust(certSHA256: hex(pinnedDER).uppercased())
        XCTAssertTrue(pin.accepts(try trust(pinnedDER)))
        XCTAssertFalse(pin.accepts(try trust(otherDER)))
    }

    func testStopSendsControlTopic() throws {
        let p = controlPacket(.stop)
        XCTAssertEqual(p.topic, "control")
        XCTAssertEqual(p.destination, "relay")
        XCTAssertTrue(p.reliable)
        XCTAssertEqual(try JSONSerialization.jsonObject(with: p.data) as? [String: String], ["cmd": "stop"])
        XCTAssertEqual(try JSONSerialization.jsonObject(with: controlPacket(.resume).data) as? [String: String],
                       ["cmd": "resume"])
    }

    func testPairResponseMakesPairing() throws {
        let q = try XCTUnwrap(parsePairURL("app://pair?v=1&m=lan&u=https://192.168.1.20:18788&c=abc&n=Desk&fp=" + hex(pinnedDER)))
        let body = Data(#"{"device_id":"d9","secret":"x","pc_name":"DESK-PC","identity":"phone-d9"}"#.utf8)
        let p = try readPairResponse(q, status: 200, data: body)
        XCTAssertEqual(p, Pairing(mode: .lan, baseURL: q.baseURL, deviceID: "d9", secret: "x",
                                  pcName: "Desk", certSHA256: hex(pinnedDER)))
        XCTAssertThrowsError(try readPairResponse(q, status: 401, data: Data()))  // code used, late, or wrong
    }
}

// MARK: - O-0373: a restart must not lose the pairing

/// A Keychain that can't answer (not unlocked since the restart), or holds a damaged item.
final class LockedStore: SecretStore {
    var problem: Error? = KeychainError(status: errSecInteractionNotAllowed)
    var book = PairingBook()
    var writes = 0
    func loadBook() throws -> PairingBook {
        if let problem { throw problem }
        return book
    }
    func saveBook(_ b: PairingBook) throws { writes += 1; book = b }
}

final class LockedPairingTests: XCTestCase {
    let p = Pairing(mode: .lan, baseURL: URL(string: "https://192.168.1.20:18788")!, deviceID: "d1",
                    secret: "s", pcName: "pc", certSHA256: String(repeating: "ab", count: 32))

    func testLockedIsNotUnpaired() throws {
        let store = LockedStore()
        store.book.add(p)
        XCTAssertThrowsError(try store.load())
        XCTAssertEqual(initialLink(store), .ok)
        store.problem = nil
        XCTAssertEqual(try store.load(), p)
    }

    func testLockedStoreIsNeverWritten() {
        let store = LockedStore()
        XCTAssertThrowsError(try store.save(p))
        XCTAssertThrowsError(try store.forget("d1"))
        XCTAssertThrowsError(try store.clear())
        XCTAssertEqual(store.writes, 0)
    }

    func testDamagedBookOnlyReplacedByPairing() throws {
        let store = LockedStore()
        store.problem = BookUnreadable()
        XCTAssertEqual(initialLink(store), .needsPairing)
        XCTAssertThrowsError(try store.forget("d1"))
        XCTAssertEqual(store.writes, 0)
        try store.save(p)
        XCTAssertEqual(store.writes, 1)
    }

    func testFirstScreen() {
        XCTAssertEqual(firstScreen(paired: true, storeProblem: nil), .talk)
        XCTAssertEqual(firstScreen(paired: true, storeProblem: errSecInteractionNotAllowed), .talk)
        XCTAssertEqual(firstScreen(paired: false, storeProblem: nil), .pair)
        XCTAssertEqual(firstScreen(paired: false, storeProblem: errSecInteractionNotAllowed), .waiting)
    }
}
