import XCTest
@testable import BossVoice

/// O-0187: the phone side of a card typed for one purchase (the helper checks it all again).
final class CardEntryTests: XCTestCase {
    func testLuhn() {
        XCTAssertTrue(cardLuhnOK("4242 4242 4242 4242"))
        XCTAssertTrue(cardLuhnOK("5555-5555-5555-4444"))
        XCTAssertFalse(cardLuhnOK("4242424242424241"))
        XCTAssertFalse(cardLuhnOK("4242"))
        XCTAssertFalse(cardLuhnOK("42424242424242a2"))
        XCTAssertFalse(cardLuhnOK("٤٢٤٢٤٢٤٢٤٢٤٢٤٢٤٢"))  // non-ASCII digits
    }

    func testExpiry() {
        XCTAssertEqual(cardExpiry("1230"), "12/30")
        XCTAssertEqual(cardExpiry("12 / 30"), "12/30")
        XCTAssertNil(cardExpiry("13/30"))
        XCTAssertNil(cardExpiry("1/30"))
    }

    func testBodyMatchesTheHelperContract() {
        let b = cardBody(nonce: "n", number: "4242 4242 4242 4242", expiry: "12/30", name: " Test Person ", cvc: "737")
        XCTAssertEqual(Set(b.keys), ["nonce", "number", "exp", "name", "cvc"])
        XCTAssertEqual(b["number"] as? String, "4242424242424242")
        XCTAssertEqual(b["name"] as? String, "Test Person")
    }

    func testTokenWithoutTheFlagDecodes() throws {
        let old = try JSONDecoder().decode(TokenResponse.self, from: Data(#"{"serverUrl":"ws://x.invalid","participantToken":"t"}"#.utf8))
        XCTAssertNil(old.phone_card)
        let new = try JSONDecoder().decode(TokenResponse.self, from: Data(#"{"serverUrl":"ws://x.invalid","participantToken":"t","phone_card":true}"#.utf8))
        XCTAssertEqual(new.phone_card, true)
    }
}

/// SEC C1: only the elevated `admin pair` QR's card=1 (with a pin) lets this phone send a card to that computer.
final class CardTrustTests: XCTestCase {
    private let fp = String(repeating: "ab", count: 32)

    func testCardFlagNeedsAPinnedQR() {
        let yes = parsePairURL("x://pair?v=1&m=lan&u=https://192.168.1.2:1&c=c&n=pc&fp=\(fp)&card=1")
        XCTAssertEqual(yes?.cardOK, true)
        XCTAssertEqual(parsePairURL("x://pair?v=1&m=lan&u=https://192.168.1.2:1&c=c&n=pc&fp=\(fp)")?.cardOK, false)
        XCTAssertEqual(parsePairURL("x://pair?v=1&m=tailscale&u=https://pc.ts.net&c=c&card=1")?.cardOK, false)
    }

    func testPairingKeepsTheFlagAndOldPairingsDecodeWithout() throws {
        let q = parsePairURL("x://pair?v=1&m=lan&u=https://192.168.1.2:1&c=c&n=pc&fp=\(fp)&card=1")!
        let p = try readPairResponse(q, status: 200, data: Data(#"{"device_id":"d","secret":"s"}"#.utf8))
        XCTAssertEqual(p.cardOK, true)
        let old = try JSONDecoder().decode(Pairing.self, from: Data(
            #"{"mode":"lan","baseURL":"https://192.168.1.2:1","deviceID":"d","secret":"s","pcName":"pc","certSHA256":"\#(fp)"}"#.utf8))
        XCTAssertNil(old.cardOK)
        XCTAssertFalse(cardAllowed(old, serverSays: true))
        XCTAssertTrue(cardAllowed(p, serverSays: true))
        XCTAssertFalse(cardAllowed(p, serverSays: false))
    }
}
