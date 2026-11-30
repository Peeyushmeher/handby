import XCTest
@testable import BossVoice

/// O-0138 S4 + S5 (security review): data only from the computer's relay; tapped pairing links are confirmed first.
final class LinkSafetyTests: XCTestCase {
    func testOnlyTheRelayIsTrusted() {
        XCTAssertTrue(fromRelay("relay"))
        XCTAssertFalse(fromRelay("phone-abc"))
        XCTAssertFalse(fromRelay("intruder"))
        XCTAssertFalse(fromRelay(nil))
    }

    func testTappedPairLinkNamesTheComputerAndWhereItIs() throws {
        let link = "\(appSlug)://pair?v=1&m=tailscale&u=https%3A%2F%2Fevil.example%3A8788&c=x&n=Home%20Mac&fp="
            + String(repeating: "ab", count: 32)
        let text = try XCTUnwrap(pairLinkConfirmation(link))
        XCTAssertTrue(text.contains("Home Mac"))
        XCTAssertTrue(text.contains("evil.example"))  // the reviewer's page: the user sees where it really goes
        XCTAssertNil(pairLinkConfirmation("https://example.com"))
    }
}
