@testable import BossVoice
import XCTest

/// O-0076: several paired computers, status line, plain-word errors.
final class ComputersTests: XCTestCase {
    func pc(_ id: String, _ url: String, name: String = "pc") -> Pairing {
        Pairing(mode: .tailscale, baseURL: URL(string: url)!, deviceID: id, secret: "s-\(id)", pcName: name, certSHA256: nil)
    }

    func testAddMakesActiveAndRepairReplaces() {
        var b = PairingBook()
        XCTAssertNil(b.active)
        b.add(pc("mac", "https://192.0.2.1:8788", name: "Mac"))
        b.add(pc("win", "https://192.0.2.2:8788", name: "Desk PC"))
        XCTAssertEqual(b.active?.deviceID, "win")
        XCTAssertEqual(b.computers.count, 2)
        // the Mac paired again: same URL, new device id -> one entry, now active
        b.add(pc("mac2", "https://192.0.2.1:8788", name: "Mac"))
        XCTAssertEqual(b.computers.map(\.deviceID), ["win", "mac2"])
        XCTAssertEqual(b.active?.deviceID, "mac2")
    }

    func testSelectAndRemove() {
        var b = PairingBook()
        b.add(pc("a", "https://192.0.2.1"))
        b.add(pc("b", "https://192.0.2.2"))
        b.select("a")
        XCTAssertEqual(b.active?.deviceID, "a")
        b.select("nope")  // unknown id: no change
        XCTAssertEqual(b.active?.deviceID, "a")
        b.remove("b")  // not active: stays on a
        XCTAssertEqual(b.active?.deviceID, "a")
        b.add(pc("b", "https://192.0.2.2"))
        b.remove("b")  // active removed: falls back to the first left
        XCTAssertEqual(b.active?.deviceID, "a")
        b.remove("a")
        XCTAssertNil(b.active)
        XCTAssertTrue(b.computers.isEmpty)
    }

    func testDecodesOldSinglePairing() throws {
        let old = pc("d1", "https://pc.ts.net")
        let b = try XCTUnwrap(PairingBook.decode(JSONEncoder().encode(old)))
        XCTAssertEqual(b.computers, [old])
        XCTAssertEqual(b.active, old)
        var two = b
        two.add(pc("d2", "https://other.ts.net"))
        XCTAssertEqual(PairingBook.decode(try JSONEncoder().encode(two)), two)
        XCTAssertNil(PairingBook.decode(Data("junk".utf8)))
    }

    func testStoreClearForgetsOnlyTheActiveComputer() throws {
        let store = MemoryStore()
        try store.save(pc("mac", "https://192.0.2.1"))
        try store.save(pc("win", "https://192.0.2.2"))
        // a 401 from the Windows PC forgets it and falls back to the Mac
        XCTAssertThrowsError(try readTokenResponse(status: 401, data: Data(), store: store, deviceID: "win"))
        XCTAssertEqual(store.load()?.deviceID, "mac")
        XCTAssertEqual(store.loadBook().computers.count, 1)
        store.clear()
        XCTAssertNil(store.load())
        XCTAssertEqual(initialLink(store), .needsPairing)
    }

    /// A late 401 for a computer already removed must not forget the one that is active now.
    func testUnauthorizedForgetsTheAskedComputerNotTheActiveOne() throws {
        let store = MemoryStore()
        try store.save(pc("a", "https://192.0.2.1"))
        try store.save(pc("b", "https://192.0.2.2"))
        store.forget("a")  // removed in Settings while its /token was in flight
        XCTAssertThrowsError(try readTokenResponse(status: 401, data: Data(), store: store, deviceID: "a"))
        XCTAssertEqual(store.load()?.deviceID, "b")
        XCTAssertEqual(store.loadBook().computers.count, 1)
    }

    /// POST <base>/forget with the bearer and no device id (a phone can only remove itself).
    func testForgetRequest() throws {
        let r = forgetRequest(pc("d7", "https://192.0.2.1:8788"))
        XCTAssertEqual(r.url?.absoluteString, "https://192.0.2.1:8788/forget")
        XCTAssertEqual(r.httpMethod, "POST")
        XCTAssertEqual(r.value(forHTTPHeaderField: "Authorization"), "Bearer s-d7")
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: XCTUnwrap(r.httpBody)) as? [String: Any])
        XCTAssertTrue(body.isEmpty)
    }

    /// Only 200 (dropped) and 401 (already gone) mean the computer no longer lists this phone.
    func testForgetStatus() {
        XCTAssertEqual(readForgetStatus(200), .told)
        XCTAssertEqual(readForgetStatus(401), .told)
        for s: Int? in [nil, 403, 404, 405, 409, 429, 500, 503] {
            XCTAssertEqual(readForgetStatus(s), .notTold, "\(String(describing: s))")
        }
    }

    private func lan(_ id: String, _ url: String, name: String, cert: String) -> Pairing {
        Pairing(mode: .lan, baseURL: URL(string: url)!, deviceID: id, secret: "s", pcName: name, certSHA256: cert)
    }

    /// Same host (reinstalled, new certificate) or same certificate (new address) replaces; a name never does.
    func testFreshScanReplacesOnlyTheSameComputer() {
        var b = PairingBook()
        b.add(lan("real", "https://192.0.2.10:8788", name: "Desk PC", cert: "aa"))
        b.add(lan("reinstall", "https://192.0.2.10:8788", name: "Desk PC", cert: "bb"))  // same host, new cert
        XCTAssertEqual(b.computers.map(\.deviceID), ["reinstall"])
        b.add(lan("moved", "https://192.168.1.9:8788", name: "Desk PC", cert: "BB"))  // same cert, new address
        XCTAssertEqual(b.computers.map(\.deviceID), ["moved"])
        b.add(lan("evil", "https://198.51.100.7:8788", name: "Desk PC", cert: "cc"))  // only the name matches
        XCTAssertEqual(b.computers.map(\.deviceID), ["moved", "evil"])  // added alongside: the real one stays
    }

    func testConfirmTextSaysWhatItReplaces() throws {
        var b = PairingBook()
        b.add(lan("real", "https://192.0.2.10:8788", name: "Desk PC", cert: String(repeating: "ab", count: 32)))
        let same = "\(appSlug)://pair?v=1&m=lan&u=https%3A%2F%2F192.0.2.10%3A8788&c=123456&n=Desk%20PC&fp="
            + String(repeating: "cd", count: 32)
        let other = same.replacingOccurrences(of: "192.0.2.10", with: "198.51.100.7")
        XCTAssertNotNil(parsePairURL(same))
        XCTAssertTrue(try XCTUnwrap(pairLinkConfirmation(same, book: b)).contains("This replaces your pairing with Desk PC at 192.0.2.10"))
        XCTAssertFalse(try XCTUnwrap(pairLinkConfirmation(other, book: b)).contains("replaces"))
        XCTAssertEqual(b.replaced(host: "192.0.2.10", certSHA256: nil)?.deviceID, "real")
        XCTAssertNil(b.replaced(host: "198.51.100.7", certSHA256: "ff"))
    }

    /// Only a certificate PinnedTrust refused is "security code changed"; a plain cancel (hang up) is not.
    func testPinMismatchOnlyWhenThePinRefused() {
        XCTAssertEqual(classifyFailure(PairingError.pinRejected, mode: .lan, onLocalLink: true, localNetworkDenied: false),
                       .pinMismatch)
        XCTAssertNotEqual(classifyFailure(URLError(.cancelled), mode: .lan, onLocalLink: true, localNetworkDenied: false),
                          .pinMismatch)
        XCTAssertFalse(plainMessage(URLError(.cancelled), pcName: "Desk PC").contains("security code"))
        let m = LinkStatus.pinMismatch.message(pcName: "Desk PC")
        XCTAssertTrue(m.contains("pair again"), m)
        XCTAssertFalse(m.contains("reinstall"))
        XCTAssertEqual(plainMessage(PairingError.pinRejected, pcName: "Desk PC"), m)
        let refused = URLSession(configuration: .ephemeral, delegate: PinnedTrust(certSHA256: "ab"), delegateQueue: nil)
        XCTAssertTrue(PinnedTrust.explain(URLError(.cancelled), refused) is URLError)  // not refused yet: unchanged
    }

    func testPlainMessagesHaveNoCodes() {
        let errors: [Error] = [URLError(.cancelled), URLError(.secureConnectionFailed), URLError(.notConnectedToInternet),
                               URLError(.timedOut), URLError(.badServerResponse), PairingError.http(500),
                               PairingError.http(403), NSError(domain: "x", code: -9802)]
        for e in errors {
            let m = plainMessage(e, pcName: "Desk PC")
            XCTAssertNil(m.range(of: #"-\d"#, options: .regularExpression), m)  // no "-1200" style codes on screen
            XCTAssertFalse(m.isEmpty)
        }
        XCTAssertTrue(plainMessage(PairingError.pinRejected, pcName: "Desk PC").contains("pair again"))
        XCTAssertTrue(plainMessage(URLError(.notConnectedToInternet), pcName: "Desk PC").contains("offline"))
        XCTAssertTrue(plainMessage(URLError(.timedOut), pcName: "Desk PC").contains("Desk PC"))
    }

    func testTailscaleUnreachableSaysOpenTailscale() {
        let s = classifyFailure(URLError(.timedOut), mode: .tailscale, onLocalLink: true, localNetworkDenied: false)
        XCTAssertEqual(s, .tailscaleUnreachable)
        XCTAssertTrue(s?.message(pcName: "Mac").contains("Tailscale") ?? false)
        // non-network errors still get no specific status on Tailscale
        XCTAssertNil(classifyFailure(URLError(.badServerResponse), mode: .tailscale, onLocalLink: true, localNetworkDenied: false))
    }
}
