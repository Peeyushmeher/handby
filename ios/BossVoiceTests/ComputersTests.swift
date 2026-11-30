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
        XCTAssertThrowsError(try readTokenResponse(status: 401, data: Data(), store: store))
        XCTAssertEqual(store.load()?.deviceID, "mac")
        XCTAssertEqual(store.loadBook().computers.count, 1)
        store.clear()
        XCTAssertNil(store.load())
        XCTAssertEqual(initialLink(store), .needsPairing)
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
        XCTAssertTrue(plainMessage(URLError(.cancelled), pcName: "Desk PC").contains("pair again"))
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
