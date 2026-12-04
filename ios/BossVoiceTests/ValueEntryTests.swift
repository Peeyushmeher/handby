import XCTest
import CryptoKit
@testable import BossVoice

/// PLAN-pay2 P4: the phone side of a value typed for the computer (the helper checks it all again).
@MainActor
final class ValueEntryTests: XCTestCase {
    private func card(kind: String, site: String = "amazon.ca") throws -> ApprovalCard {
        let exp = Int(Date().timeIntervalSince1970 + 120)
        let payload = #"{"action":"credential_fill","expires_at":\#(exp),"id":"v1","nonce":"n","params":{"kind":"\#(kind)","site":"\#(site)"},"pc":"PC","summary":"Send your password to \#(site)?","tier":2,"v":1}"#
        let m = try JSONSerialization.data(withJSONObject: ["type": "approval_request", "v": 1, "id": "v1", "payload": payload])
        return try XCTUnwrap(ApprovalCard(message: m))
    }

    func testKindAndSiteComeFromTheSignedParams() throws {
        let c = try card(kind: "password")
        XCTAssertEqual(c.action, "credential_fill")
        XCTAssertEqual(c.param("kind"), "password")
        XCTAssertEqual(c.param("site"), "amazon.ca")
        XCTAssertNil(c.param("nope"))
        XCTAssertTrue(c.needsFaceID)
    }

    func testBodyMatchesTheHelperContract() {
        let b = valueBody(id: "v1", keyID: "k", sig: Data([1, 2, 3]), value: "123", save: false)
        XCTAssertEqual(Set(b.keys), ["id", "key_id", "sig", "value", "save"])
        XCTAssertEqual(b["sig"] as? String, "AQID")
        XCTAssertEqual(b["value"] as? String, "123")
        XCTAssertEqual(b["save"] as? Bool, false)
    }

    func testAddressKeepsOnlyKnownNonEmptyFields() {
        let a = addressValue(["line1": " 1 Main St ", "city": "", "evil": "x", "name": "A B"])
        XCTAssertEqual(a, ["line1": "1 Main St", "name": "A B"])
    }

    func testSavedProfileAndLine() {
        let p = savedProfile(["profile": ["line1": "1 Main St", "city": "Toronto", "n": 5]])
        XCTAssertEqual(p, ["line1": "1 Main St", "city": "Toronto"])
        XCTAssertEqual(addressLine(p), "1 Main St, Toronto")
        XCTAssertEqual(savedProfile(nil), [:])
    }

    func testValueSendGoesToTheHelperNotLiveKitAndIsSigned() async throws {
        let c = try card(kind: "cvv")
        let center = ApprovalCenter(signer: nil)
        var sentOverLiveKit = false
        center.send = { _ in sentOverLiveKit = true }
        // no key: nothing is posted, nothing is sent over LiveKit
        var posted = false
        center.postValue = { _ in posted = true; return nil }
        _ = await center.sendValue(c, value: "123", save: false)
        XCTAssertFalse(posted)
        XCTAssertFalse(sentOverLiveKit)
    }

    func testValueIsSignedThenPostedNotSentOverLiveKit() async throws {
        let c = try card(kind: "password")
        let signer = SoftwareSigner()
        let center = ApprovalCenter(signer: signer)
        var sentOverLiveKit = false
        center.send = { _ in sentOverLiveKit = true }
        var posted: [String: Any]?
        center.postValue = { posted = $0; return nil }
        let err = await center.sendValue(c, value: "pw", save: false)
        XCTAssertNil(err)
        XCTAssertFalse(sentOverLiveKit)
        let b = try XCTUnwrap(posted)
        XCTAssertEqual(b["id"] as? String, "v1")
        XCTAssertEqual(b["key_id"] as? String, signer.keyID)
        XCTAssertEqual(b["value"] as? String, "pw")
        let der = try XCTUnwrap(Data(base64Encoded: XCTUnwrap(b["sig"] as? String)))
        let sig = try P256.Signing.ECDSASignature(derRepresentation: der)
        XCTAssertTrue(signer.key.publicKey.isValidSignature(sig, for: Data((c.payload + "\napprove").utf8)))
    }
}
