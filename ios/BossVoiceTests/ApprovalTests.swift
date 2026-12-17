import CryptoKit
import LocalAuthentication
import XCTest
@testable import BossVoice

/// O-0139: the phone side of the signed yes (docs/approvals.md). Software key: the simulator has no Secure Enclave.
@MainActor
final class ApprovalTests: XCTestCase {
    private func request(id: String = "abc123", payloadID: String? = nil, expires: Double = Date().timeIntervalSince1970 + 120) -> Data {
        let payload = #"{"action":"payment","expires_at":\#(Int(expires)),"id":"\#(payloadID ?? id)","nonce":"n1","params":{"total":"$22.50","card":"5705"},"pc":"Mac","summary":"Kleenex on Amazon","tier":2,"v":1}"#
        return try! JSONSerialization.data(withJSONObject: ["type": "approval_request", "v": 1, "id": id,
                                                            "payload": payload, "expires_at": Int(expires)])
    }

    private func json(_ d: Data) -> [String: Any] { try! JSONSerialization.jsonObject(with: d) as! [String: Any] }

    func testCardComesOnlyFromThePayload() throws {
        let c = try XCTUnwrap(ApprovalCard(message: request()))
        XCTAssertEqual(c.action, "payment")
        XCTAssertEqual(c.title, "Payment")
        XCTAssertEqual(c.summary, "Kleenex on Amazon")
        XCTAssertEqual(c.params.map(\.0), ["card", "total"])
        XCTAssertEqual(c.pc, "Mac")
        XCTAssertNil(ApprovalCard(message: request(id: "abc123", payloadID: "other")))  // id must match the payload
        XCTAssertNil(ApprovalCard(message: Data(#"{"type":"approval_done","id":"x"}"#.utf8)))
    }

    func testAdminScriptSignsItsOwnWordAndMustBeReadToTheEnd() throws {
        let payload = #"{"action":"admin_script","expires_at":\#(Int(Date().timeIntervalSince1970 + 120)),"id":"s1","nonce":"n","params":{"purpose":"x","script":"Get-Date","sha256":"ab"},"pc":"PC","summary":"Runs as SYSTEM","tier":2,"v":1}"#
        let m = try JSONSerialization.data(withJSONObject: ["type": "approval_request", "v": 1, "id": "s1",
                                                             "payload": payload])
        let c = try XCTUnwrap(ApprovalCard(message: m))
        XCTAssertTrue(c.mustReadToEnd)
        XCTAssertEqual(c.params.first(where: { $0.0 == "script" })?.1, "Get-Date")
        XCTAssertEqual(ApprovalMessage.signedMessage(c.payload, action: c.action), Data((payload + "\napprove-script").utf8))
        let pay = try XCTUnwrap(ApprovalCard(message: request()))
        XCTAssertFalse(pay.mustReadToEnd)
        XCTAssertEqual(ApprovalMessage.signedMessage(pay.payload, action: pay.action), Data((pay.payload + "\napprove").utf8))
    }

    func testScriptLinesAreTheRealLinesNumbered() {
        let lines = ApprovalCard.numberedLines("Get-Date\n\n# a very long comment that wraps on a phone screen; Stop-Computer")
        XCTAssertEqual(lines.map(\.0), [1, 2, 3])
        XCTAssertEqual(lines.map(\.1), ["Get-Date", "", "# a very long comment that wraps on a phone screen; Stop-Computer"])
    }

    func testKeyMessageIsAnX963PointTheComputerAccepts() throws {
        let s = SoftwareSigner()
        let m = json(ApprovalMessage.key(s))
        XCTAssertEqual(m["type"] as? String, "approval_key")
        let pub = try XCTUnwrap(Data(base64Encoded: m["pub"] as! String))
        XCTAssertEqual(pub.count, 65)
        XCTAssertEqual(pub.first, 4)
        XCTAssertEqual((m["key_id"] as! String).count, 16)
    }

    func testApproveSignsExactlyPayloadNewlineApprove() async throws {
        let s = SoftwareSigner()
        let center = ApprovalCenter(signer: s)
        var sent: [Data] = []
        center.send = { sent.append($0) }
        center.handle(request())
        center.handle(request())  // resent on rejoin: still one card
        XCTAssertEqual(center.cards.count, 1)
        let card = center.cards[0]
        let err = await center.approve(card)
        XCTAssertNil(err)
        XCTAssertTrue(center.cards.isEmpty)
        let m = json(try XCTUnwrap(sent.last))
        XCTAssertEqual(m["decision"] as? String, "approve")
        XCTAssertEqual(m["id"] as? String, card.id)
        XCTAssertEqual(m["key_id"] as? String, s.keyID)
        let sig = try P256.Signing.ECDSASignature(derRepresentation: Data(base64Encoded: m["sig"] as! String)!)
        let pub = try P256.Signing.PublicKey(x963Representation: s.publicKeyX963)
        XCTAssertTrue(pub.isValidSignature(sig, for: Data((card.payload + "\napprove").utf8)))
        XCTAssertFalse(pub.isValidSignature(sig, for: Data((card.payload + "\ndeny").utf8)))
    }

    func testDenyNeedsNoSignatureAndDoneClosesTheCard() async {
        let center = ApprovalCenter(signer: nil)  // no Face ID: can still refuse
        var sent: [Data] = []
        center.send = { sent.append($0) }
        XCTAssertNotNil(center.keyProblem)
        center.handle(request(id: "a1"))
        center.handle(request(id: "a2"))
        await center.deny(center.cards[0])
        XCTAssertEqual(json(sent[0]) as NSDictionary, ["type": "approval_response", "v": 1, "id": "a1", "decision": "deny"])
        let noSigner = await center.approve(center.cards[0])
        XCTAssertNotNil(noSigner)  // no signer: nothing approved
        center.handle(Data(#"{"type":"approval_done","v":1,"id":"a2","decision":"timeout"}"#.utf8))
        XCTAssertTrue(center.cards.isEmpty)
        XCTAssertEqual(sent.count, 1)
    }

    /// O-0373: launched before the unlock. The key loads later; nothing is posted or replaced meanwhile.
    func testLockedKeyLoadsAfterUnlock() async {
        let s = SoftwareSigner()
        var loads = 0
        var unlocked = false
        let center = ApprovalCenter(signer: nil, reload: { loads += 1; return unlocked ? .ready(s) : .locked })
        var posted: [String] = []
        center.postKey = { posted.append($0.keyID); return 200 }
        XCTAssertNil(center.signer)
        XCTAssertTrue(center.keyProblem?.contains("Unlock") == true)
        await center.connected()
        XCTAssertTrue(posted.isEmpty)
        unlocked = true
        await center.connected()
        XCTAssertNil(center.keyProblem)
        XCTAssertEqual(posted, [s.keyID])
        let before = loads
        center.loadSigner()
        XCTAssertEqual(loads, before)
    }

    /// O-0373: a re-pair after a locked launch must still send the Face ID key, or not happen at all.
    func testPairingWaitsForALockedKey() throws {
        let s = SoftwareSigner()
        var results: [SignerLoad] = [.locked, .locked, .ready(s)]
        let center = ApprovalCenter(signer: nil, reload: { results.removeFirst() })  // init takes one
        let q = try XCTUnwrap(parsePairURL("app://pair?v=1&m=tailscale&u=https%3A%2F%2Fpc.ts.net&c=abc&n=pc"))
        XCTAssertNil(pairingRequest(q, deviceName: "iPhone", approvals: center))
        let r = try XCTUnwrap(pairingRequest(q, deviceName: "iPhone", approvals: center))
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: XCTUnwrap(r.httpBody)) as? [String: Any])
        XCTAssertEqual(body["key_id"] as? String, s.keyID)
        XCTAssertNotNil(body["pub"])
    }

    /// No Face ID at all still pairs; a stale key is replaced by pairing, not before.
    func testPairingWithoutFaceIDOrWithAStaleKey() {
        XCTAssertTrue(ApprovalCenter(signer: nil, reload: { .unavailable }).readyToPair())
        let old = SoftwareSigner(), new = SoftwareSigner()
        let center = ApprovalCenter(signer: nil, renew: { new }, reload: { .ready(old) }, stale: { true })
        XCTAssertEqual(center.signer?.keyID, old.keyID)
        XCTAssertTrue(center.readyToPair())
        XCTAssertEqual(center.signer?.keyID, new.keyID)
    }

    func testTier1IsAPlainTapWithNoSignature() async throws {
        let center = ApprovalCenter(signer: nil)  // no Face ID needed for a tier-1 tap
        var sent: [Data] = []
        center.send = { sent.append($0) }
        let payload = #"{"action":"confirm_item","expires_at":\#(Int(Date().timeIntervalSince1970 + 60)),"id":"t1","nonce":"n","params":{"item":"Kleenex"},"pc":"Mac","summary":"Is this the right item: Kleenex?","tier":1,"v":1}"#
        center.handle(try JSONSerialization.data(withJSONObject: ["type": "approval_request", "v": 1, "id": "t1",
                                                                  "payload": payload, "expires_at": 0]))
        let card = try XCTUnwrap(center.cards.first)
        XCTAssertFalse(card.needsFaceID)
        XCTAssertEqual(card.title, "Do you mean this?")
        let err = await center.approve(card)
        XCTAssertNil(err)
        XCTAssertEqual(json(sent[0]) as NSDictionary, ["type": "approval_response", "v": 1, "id": "t1", "decision": "approve"])
        XCTAssertTrue(try XCTUnwrap(ApprovalCard(message: request())).needsFaceID)  // the payment card still needs it
    }

    func testExpiredCardIsNotApproved() async {
        let center = ApprovalCenter(signer: SoftwareSigner())
        var sent: [Data] = []
        center.send = { sent.append($0) }
        center.handle(request(expires: Date().timeIntervalSince1970 - 1))
        let late = await center.approve(center.cards[0])
        XCTAssertNotNil(late)
        XCTAssertTrue(sent.isEmpty)
    }
    // P6: the key goes to the safety helper over the pinned HTTPS, not only through the relay.
    private func pairing() -> Pairing {
        Pairing(mode: .lan, baseURL: URL(string: "https://192.168.1.20:18788")!, deviceID: "d1", secret: "s3cret",
                pcName: "pc", certSHA256: String(repeating: "ab", count: 32))
    }

    func testPairRequestCarriesTheKey() throws {
        let s = SoftwareSigner()
        let q = PairPayload(mode: .lan, baseURL: URL(string: "https://192.168.1.20:18788")!, code: "c1", pcName: "pc",
                            certSHA256: String(repeating: "ab", count: 32))
        let m = json(try XCTUnwrap(pairRequest(q, deviceName: "iPhone", signer: s).httpBody))
        XCTAssertEqual(m["code"] as? String, "c1")
        XCTAssertEqual(m["key_id"] as? String, s.keyID)
        XCTAssertEqual(Data(base64Encoded: m["pub"] as! String), s.publicKeyX963)
        let old = json(try XCTUnwrap(pairRequest(q, deviceName: "iPhone").httpBody))  // no Face ID: no key
        XCTAssertNil(old["pub"])
    }

    func testKeyStopResumeAreBearerPostsToTheHelper() throws {
        let s = SoftwareSigner()
        let k = keyRequest(pairing(), signer: s)
        XCTAssertEqual(k.httpMethod, "POST")
        XCTAssertEqual(k.url?.path, "/key")
        XCTAssertEqual(k.value(forHTTPHeaderField: "Authorization"), "Bearer s3cret")
        let m = json(try XCTUnwrap(k.httpBody))
        XCTAssertEqual(m["key_id"] as? String, s.keyID)
        XCTAssertEqual(Data(base64Encoded: m["pub"] as! String), s.publicKeyX963)
        for (cmd, path) in [(ControlCommand.stop, "/stop"), (.resume, "/resume")] {
            let r = controlRequest(pairing(), cmd)
            XCTAssertEqual(r.httpMethod, "POST")
            XCTAssertEqual(r.url?.path, path)
            XCTAssertEqual(r.value(forHTTPHeaderField: "Authorization"), "Bearer s3cret")
        }
    }

    func testKeyStatusAndConnectedRetriesEveryTime() async {
        XCTAssertEqual(readKeyStatus(200), .ok)
        XCTAssertEqual(readKeyStatus(409), .conflict)
        XCTAssertEqual(readKeyStatus(404), .old)
        XCTAssertEqual(readKeyStatus(nil), .failed)
        let center = ApprovalCenter(signer: SoftwareSigner())
        var posts = 0, sent: [Data] = []
        center.send = { sent.append($0) }
        center.postKey = { _ in posts += 1; return posts == 1 ? nil : 200 }  // first try: computer not answering
        await center.connected()
        await center.connected()  // the next connect posts again (idempotent on the computer)
        XCTAssertEqual(posts, 2)
        XCTAssertNil(center.keyProblem)
        XCTAssertEqual(sent.count, 2)  // the data message stays for computers without the helper
        center.postKey = { _ in 409 }
        await center.connected()
        XCTAssertNotNil(center.keyProblem)  // a different key on file: pair again
        center.postKey = { _ in 200 }
        await center.connected()
        XCTAssertNil(center.keyProblem)  // paired again: the computer has this key now
    }

    /// Face ID changed: the key still loads but every signature fails with no prompt.
    func testDeadKeyClassification() {
        let os = { (c: OSStatus) in NSError(domain: NSOSStatusErrorDomain, code: Int(c)) }
        XCTAssertFalse(approvalKeyIsDead(os(errSecAuthFailed), biometryChanged: false))  // a face that didn't match
        XCTAssertTrue(approvalKeyIsDead(os(errSecItemNotFound), biometryChanged: false))
        XCTAssertTrue(approvalKeyIsDead(NSError(domain: "CryptoTokenKit", code: -3), biometryChanged: false))
        XCTAssertTrue(approvalKeyIsDead(CryptoKitError.underlyingCoreCryptoError(error: errSecItemNotFound),
                                        biometryChanged: false))
        XCTAssertTrue(approvalKeyIsDead(NSError(domain: "x", code: 1), biometryChanged: true))
        // he cancelled, or his face didn't match: the key is fine
        XCTAssertFalse(approvalKeyIsDead(os(errSecUserCanceled), biometryChanged: true))
        XCTAssertFalse(approvalKeyIsDead(LAError(.userCancel), biometryChanged: true))
        XCTAssertFalse(approvalKeyIsDead(LAError(.authenticationFailed), biometryChanged: false))
        XCTAssertFalse(approvalKeyIsDead(NSError(domain: "x", code: 1), biometryChanged: false))
    }

    private struct FailingSigner: ApprovalSigner {
        let error: Error
        let inner = SoftwareSigner()
        var keyID: String { inner.keyID }
        var publicKeyX963: Data { inner.publicKeyX963 }
        func sign(_: Data, reason _: String) throws -> Data { throw error }
    }

    func testDeadKeyIsReplacedAndSaysPairAgainAndSendsNothing() async throws {
        let dead = FailingSigner(error: NSError(domain: NSOSStatusErrorDomain, code: Int(errSecItemNotFound)))
        let fresh = SoftwareSigner()
        var renewed = 0
        let center = ApprovalCenter(signer: dead, renew: { renewed += 1; return fresh })
        var sent: [Data] = []
        center.send = { sent.append($0) }
        center.handle(request())
        let card = try XCTUnwrap(center.cards.first)
        let answer = await center.approve(card)
        let err = try XCTUnwrap(answer)
        XCTAssertTrue(err.contains("Pair again"), err)
        XCTAssertEqual(center.keyProblem, err)
        XCTAssertEqual(renewed, 1)
        XCTAssertEqual(center.signer?.keyID, fresh.keyID)  // the next pairing carries the new key
        XCTAssertTrue(sent.isEmpty)  // nothing approved
        XCTAssertEqual(center.cards.count, 1)  // still there: he can refuse it
    }

    func testCancelledFaceIDKeepsTheKey() async throws {
        let s = FailingSigner(error: LAError(.userCancel))
        var renewed = 0
        let center = ApprovalCenter(signer: s, renew: { renewed += 1; return SoftwareSigner() })
        center.handle(request())
        let err = await center.approve(try XCTUnwrap(center.cards.first))
        XCTAssertEqual(err, "Face ID didn't confirm it, so nothing was approved.")
        XCTAssertEqual(renewed, 0)
        XCTAssertEqual(center.signer?.keyID, s.keyID)
        XCTAssertNil(center.keyProblem)
    }

    private func itemCard(id: String = "item1") -> Data {
        let exp = Int(Date().timeIntervalSince1970 + 120)
        let payload = #"{"action":"confirm_item","expires_at":\#(exp),"id":"\#(id)","params":{"item":"Kleenex"},"pc":"Mac","summary":"","tier":1,"v":1}"#
        return try! JSONSerialization.data(withJSONObject: ["type": "approval_request", "v": 1, "id": id,
                                                            "payload": payload, "expires_at": exp])
    }

    /// Yes on the item keeps the sheet up until the payment card shows in it. Never Face ID without his tap.
    func testYesOnItemWaitsForThePaymentButNeverApprovesIt() async throws {
        let center = ApprovalCenter(signer: SoftwareSigner())
        var sent: [Data] = []
        center.send = { sent.append($0) }
        center.handle(itemCard())
        let err = await center.approve(try XCTUnwrap(center.cards.first))
        XCTAssertNil(err)
        XCTAssertTrue(center.cards.isEmpty)
        XCTAssertTrue(center.awaitingPayment)  // the sheet stays: "Waiting for the payment…"
        center.handle(request())
        XCTAssertFalse(center.awaitingPayment)
        XCTAssertEqual(center.cards.first?.action, "payment")  // shown in the same sheet
        XCTAssertEqual(sent.count, 1)  // only the item tap: the payment waits for his Approve
    }

    func testPaymentAlreadyQueuedNeedsNoWaitAndNoForAnItemStopsIt() async throws {
        let center = ApprovalCenter(signer: SoftwareSigner())
        center.handle(itemCard())
        center.handle(request())  // the agent was faster than his tap
        _ = await center.approve(try XCTUnwrap(center.cards.first))
        XCTAssertFalse(center.awaitingPayment)
        XCTAssertEqual(center.cards.first?.action, "payment")
        center.close(center.cards[0].id)
        center.handle(itemCard(id: "item2"))
        await center.deny(try XCTUnwrap(center.cards.first))
        XCTAssertFalse(center.awaitingPayment)
    }
}
