import CryptoKit
import Foundation
import LocalAuthentication
import Security
import UIKit
import UserNotifications

/// O-0139: the phone side of P4a tier 2 (docs/approvals.md "Phone yes"). The computer asks before a payment or a
/// risky action; this shows a card built ONLY from the payload the computer sent, and a yes is that payload signed
/// by a Secure Enclave key that needs Face ID for every signature. Topic `approval`, both directions.

/// What signs. Real phone: Secure Enclave. Tests: a software P-256 key (the simulator has no Secure Enclave).
protocol ApprovalSigner {
    var keyID: String { get }
    /// 65-byte X9.63 uncompressed P-256 point (what the computer stores on first use).
    var publicKeyX963: Data { get }
    /// DER ECDSA over SHA-256(message). `reason` is the Face ID prompt.
    func sign(_ message: Data, reason: String) throws -> Data
}

extension ApprovalSigner {
    static func keyID(for pub: Data) -> String {
        SHA256.hash(data: pub).prefix(8).map { String(format: "%02x", $0) }.joined()
    }
}

struct SoftwareSigner: ApprovalSigner {
    let key = P256.Signing.PrivateKey()
    var publicKeyX963: Data { key.publicKey.x963Representation }
    var keyID: String { Self.keyID(for: publicKeyX963) }
    func sign(_ message: Data, reason _: String) throws -> Data { try key.signature(for: message).derRepresentation }
}

/// The key never leaves the Secure Enclave; the Keychain holds only its wrapped handle (this device only).
struct EnclaveSigner: ApprovalSigner {
    private static let account = "approval-key-v1"
    private let handle: Data
    let publicKeyX963: Data
    var keyID: String { Self.keyID(for: publicKeyX963) }

    /// nil when there is no Secure Enclave or no Face ID / Touch ID set up.
    static func load() -> EnclaveSigner? {
        guard SecureEnclave.isAvailable else { return nil }
        if let blob = keychainRead(), let k = try? SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: blob) {
            return EnclaveSigner(handle: blob, publicKeyX963: k.publicKey.x963Representation)
        }
        var err: Unmanaged<CFError>?
        guard let ac = SecAccessControlCreateWithFlags(nil, kSecAttrAccessibleWhenPasscodeSetThisDeviceOnly,
                                                       [.privateKeyUsage, .biometryCurrentSet], &err),
              let k = try? SecureEnclave.P256.Signing.PrivateKey(accessControl: ac) else { return nil }
        keychainWrite(k.dataRepresentation)
        return EnclaveSigner(handle: k.dataRepresentation, publicKeyX963: k.publicKey.x963Representation)
    }

    func sign(_ message: Data, reason: String) throws -> Data {
        let ctx = LAContext()
        ctx.localizedReason = reason
        let k = try SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: handle, authenticationContext: ctx)
        return try k.signature(for: message).derRepresentation  // Face ID happens here
    }

    private static func query() -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: "approvals",
         kSecAttrAccount as String: account]
    }

    private static func keychainRead() -> Data? {
        var q = query()
        q[kSecReturnData as String] = true
        var out: CFTypeRef?
        return SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess ? out as? Data : nil
    }

    private static func keychainWrite(_ blob: Data) {
        SecItemDelete(query() as CFDictionary)
        var q = query()
        q[kSecValueData as String] = blob
        q[kSecAttrAccessible as String] = kSecAttrAccessibleWhenPasscodeSetThisDeviceOnly
        SecItemAdd(q as CFDictionary, nil)
    }
}

/// One card. Every field shown comes from `payload` (what is signed), never from the outer message.
struct ApprovalCard: Identifiable, Equatable {
    let id: String
    let payload: String
    let action: String
    let summary: String
    let params: [(String, String)]
    let pc: String
    let expiresAt: Date
    /// 1 = a plain Yes tap (low risk, e.g. "do you mean this?"); 2 = Face ID signs the payload.
    let tier: Int
    var needsFaceID: Bool { tier >= 2 }

    static func == (a: ApprovalCard, b: ApprovalCard) -> Bool { a.payload == b.payload }

    /// An `approval_request` message, or nil if it isn't one or its payload doesn't match its id.
    init?(message: Data) {
        guard let m = try? JSONSerialization.jsonObject(with: message) as? [String: Any],
              m["type"] as? String == "approval_request", let id = m["id"] as? String,
              let payload = m["payload"] as? String,
              let p = try? JSONSerialization.jsonObject(with: Data(payload.utf8)) as? [String: Any],
              p["id"] as? String == id, let action = p["action"] as? String,
              let exp = (p["expires_at"] as? NSNumber)?.doubleValue else { return nil }
        self.id = id
        self.payload = payload
        self.action = action
        summary = p["summary"] as? String ?? ""
        params = ((p["params"] as? [String: Any]) ?? [:]).map { ($0.key, "\($0.value)") }.sorted { $0.0 < $1.0 }
        pc = p["pc"] as? String ?? ""
        expiresAt = Date(timeIntervalSince1970: exp)
        tier = (p["tier"] as? NSNumber)?.intValue ?? 2  // unknown = the safe side
    }

    /// "send email" from "send_email"; payments say so plainly.
    var title: String {
        if action.hasPrefix("payment") {  // review edit 2: the website the card may be typed into, in the big line
            if let site = params.first(where: { $0.0 == "site" })?.1, !site.isEmpty { return "Payment on \(site)" }
            return "Payment"
        }
        if action == "confirm_item" { return "Do you mean this?" }
        return action.replacingOccurrences(of: "_", with: " ").capitalized
    }
}

/// The messages this phone sends (docs/approvals.md tables). JSON with sorted keys, `"v": 1`.
enum ApprovalMessage {
    static func signedMessage(_ payload: String) -> Data { Data((payload + "\napprove").utf8) }

    static func key(_ s: ApprovalSigner) -> Data {
        encode(["type": "approval_key", "v": 1, "key_id": s.keyID, "pub": s.publicKeyX963.base64EncodedString()])
    }

    static func approve(_ card: ApprovalCard, signer: ApprovalSigner, signature: Data) -> Data {
        encode(["type": "approval_response", "v": 1, "id": card.id, "decision": "approve", "key_id": signer.keyID,
                "sig": signature.base64EncodedString()])
    }

    /// Tier 1 only: the computer accepts an unsigned yes from the paired phone for low-risk asks.
    static func tap(_ id: String) -> Data {
        encode(["type": "approval_response", "v": 1, "id": id, "decision": "approve"])
    }

    static func deny(_ id: String) -> Data {
        encode(["type": "approval_response", "v": 1, "id": id, "decision": "deny"])
    }

    private static func encode(_ d: [String: Any]) -> Data {
        (try? JSONSerialization.data(withJSONObject: d, options: [.sortedKeys])) ?? Data()
    }
}

@MainActor
final class ApprovalCenter: ObservableObject {
    static let shared = ApprovalCenter(signer: EnclaveSigner.load())
    static let topic = "approval"

    @Published private(set) var cards: [ApprovalCard] = []
    @Published private(set) var keyProblem: String?
    let signer: ApprovalSigner?
    /// Set by VoiceSession: publish on topic `approval` to the relay.
    var send: (Data) async -> Void = { _ in }
    /// Set by VoiceSession: POST /key to the computer's safety helper; the HTTP status, or nil if it didn't answer.
    var postKey: (ApprovalSigner) async -> Int? = { _ in nil }

    init(signer: ApprovalSigner?) {
        self.signer = signer
        keyProblem = signer == nil ? "Face ID isn't set up on this phone, so it can only refuse." : nil
    }

    /// After every connect (idempotent on the computer). P6: the key goes to the safety helper over HTTPS first;
    /// the data message stays for computers without the helper (a helper ignores the relay's copy).
    func connected() async {
        guard let signer else { return }
        if readKeyStatus(await postKey(signer)) == .conflict {
            keyProblem = "This computer already has a different key for this phone. Pair again."
            AppLog.record("approval key refused: conflict")
        }
        await send(ApprovalMessage.key(signer))
    }

    func handle(_ data: Data) {
        if let card = ApprovalCard(message: data) {
            guard !cards.contains(where: { $0.id == card.id }) else { return }  // resent on rejoin
            cards.append(card)
            AppLog.record("approval asked: \(card.action)")
            if UIApplication.shared.applicationState != .active { notify(card) }
            return
        }
        guard let m = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        switch m["type"] as? String {
        case "approval_done":
            if let id = m["id"] as? String { close(id) }
        case "approval_key_ack":
            if m["ok"] as? Bool == false {
                keyProblem = "The computer didn't accept this phone's key: \(m["reason"] as? String ?? "unknown"). Pair again."
            }
        default: break
        }
    }

    /// Face ID, then the signed yes. Returns an error to show, or nil when sent.
    func approve(_ card: ApprovalCard) async -> String? {
        guard card.expiresAt > Date() else { close(card.id); return "Too late: the request expired." }
        if !card.needsFaceID {
            await send(ApprovalMessage.tap(card.id))
            AppLog.record("approval tapped yes: \(card.action)")
            close(card.id)
            return nil
        }
        guard let signer else { return keyProblem }
        let msg = ApprovalMessage.signedMessage(card.payload)
        let reason = "Approve: \(card.summary.isEmpty ? card.title : card.summary)"
        do {
            let sig = try await Task.detached { try signer.sign(msg, reason: reason) }.value
            await send(ApprovalMessage.approve(card, signer: signer, signature: sig))
            AppLog.record("approval approved: \(card.action)")
            close(card.id)
            return nil
        } catch {
            return "Face ID didn't confirm it, so nothing was approved."
        }
    }

    func deny(_ card: ApprovalCard) async {
        await send(ApprovalMessage.deny(card.id))
        AppLog.record("approval denied: \(card.action)")
        close(card.id)
    }

    func close(_ id: String) {
        cards.removeAll { $0.id == id }
        UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: ["approval-\(id)"])
    }

    private func notify(_ card: ApprovalCard) {
        let c = UNMutableNotificationContent()
        c.title = "Approval needed"
        c.body = card.summary.isEmpty ? card.title : card.summary
        c.sound = .default
        c.interruptionLevel = .timeSensitive
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: "approval-\(card.id)", content: c,
                                                                     trigger: nil))
    }
}
