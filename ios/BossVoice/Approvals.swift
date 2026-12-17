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
    /// True when `error` from sign means this key can never sign again (not a cancel or a face that didn't match).
    func isDead(_ error: Error) -> Bool
}

extension ApprovalSigner {
    func isDead(_ error: Error) -> Bool { approvalKeyIsDead(error, biometryChanged: false) }
}

/// A Face ID key (.biometryCurrentSet) dies when the enrolled faces change: it still loads, but every signature
/// fails at once, with no Face ID prompt. Cancels and a face that didn't match are not that.
func approvalKeyIsDead(_ error: Error, biometryChanged: Bool) -> Bool {
    var code = (error as NSError).code
    var domain = (error as NSError).domain
    if case let CryptoKitError.underlyingCoreCryptoError(error: c) = error {
        code = Int(c)
        domain = NSOSStatusErrorDomain
    }
    let cancels: [(String, Int)] = [
        (LAError.errorDomain, LAError.Code.userCancel.rawValue), (LAError.errorDomain, LAError.Code.appCancel.rawValue),
        (LAError.errorDomain, LAError.Code.systemCancel.rawValue), (LAError.errorDomain, LAError.Code.userFallback.rawValue),
        (NSOSStatusErrorDomain, Int(errSecUserCanceled)), ("CryptoTokenKit", -4),  // TKError.canceledByUser
    ]
    if cancels.contains(where: { $0.0 == domain && $0.1 == code }) { return false }
    if biometryChanged { return true }
    let dead: [(String, Int)] = [
        (NSOSStatusErrorDomain, Int(errSecItemNotFound)),  // not errSecAuthFailed: a face that didn't match
        ("CryptoTokenKit", -3), ("CryptoTokenKit", -6),  // TKError.corruptedData, .objectNotFound
    ]
    return dead.contains(where: { $0.0 == domain && $0.1 == code })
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

/// .dead = a key is saved but won't open. Only pairing replaces it.
enum SignerLoad { case ready(ApprovalSigner), locked, unavailable, dead }

/// The key never leaves the Secure Enclave; the Keychain holds only its wrapped handle (this device only).
struct EnclaveSigner: ApprovalSigner {
    private static let account = "approval-key-v1"
    private let handle: Data
    let publicKeyX963: Data
    var keyID: String { Self.keyID(for: publicKeyX963) }

    /// Locked is not "no key": a key made then replaces the one the computer knows, and it refuses the new one (409).
    @MainActor static func load() -> SignerLoad {
        guard SecureEnclave.isAvailable else { return .unavailable }
        guard UIApplication.shared.isProtectedDataAvailable else { return .locked }
        let (status, blob) = keychainRead()
        guard status == errSecSuccess || status == errSecItemNotFound else { return .locked }
        if let blob {
            // Never replaced here, even after a Face ID change: the computer only knows this one until a new pairing.
            guard let k = try? SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: blob) else { return .dead }
            return .ready(EnclaveSigner(handle: blob, publicKeyX963: k.publicKey.x963Representation))
        }
        return create().map { SignerLoad.ready($0) } ?? .unavailable
    }

    /// The saved key can no longer sign (Face ID changed, or it won't open), so pairing must not hand it over.
    static func isStale() -> Bool {
        guard SecureEnclave.isAvailable, let blob = keychainRead().1 else { return false }
        if let then = UserDefaults.standard.data(forKey: stateKey), let now = biometryState(), now != then { return true }
        return (try? SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: blob)) == nil
    }

    /// The old key is dead (Face ID changed): replace it. The computer still holds the old public key and refuses a
    /// different one (409 / TOFU), so only pairing again teaches it this one. The old handle goes only once the new
    /// one is saved.
    static func renew() -> EnclaveSigner? { SecureEnclave.isAvailable ? create() : nil }

    private static func create() -> EnclaveSigner? {
        var err: Unmanaged<CFError>?
        guard let ac = SecAccessControlCreateWithFlags(nil, kSecAttrAccessibleWhenPasscodeSetThisDeviceOnly,
                                                       [.privateKeyUsage, .biometryCurrentSet], &err),
              let k = try? SecureEnclave.P256.Signing.PrivateKey(accessControl: ac),
              keychainWrite(k.dataRepresentation) == errSecSuccess else { return nil }
        UserDefaults.standard.set(biometryState(), forKey: stateKey)
        return EnclaveSigner(handle: k.dataRepresentation, publicKeyX963: k.publicKey.x963Representation)
    }

    /// Which faces are enrolled (an opaque hash, not secret). A key made before this was stored has none.
    private static let stateKey = "approval-key-v1-biometry"
    private static func biometryState() -> Data? {
        let ctx = LAContext()
        _ = ctx.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: nil)
        return ctx.evaluatedPolicyDomainState
    }

    func isDead(_ error: Error) -> Bool {
        let then = UserDefaults.standard.data(forKey: Self.stateKey)
        let changed = then != nil && Self.biometryState().map { $0 != then } == true
        return approvalKeyIsDead(error, biometryChanged: changed)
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

    private static func keychainRead() -> (OSStatus, Data?) {
        var q = query()
        q[kSecReturnData as String] = true
        var out: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &out)
        return (status, status == errSecSuccess ? out as? Data : nil)
    }

    private static func keychainWrite(_ blob: Data) -> OSStatus {
        let values: [String: Any] = [kSecValueData as String: blob,
                                     kSecAttrAccessible as String: kSecAttrAccessibleWhenPasscodeSetThisDeviceOnly]
        let status = SecItemUpdate(query() as CFDictionary, values as CFDictionary)
        guard status == errSecItemNotFound else { return status }
        return SecItemAdd(query().merging(values) { $1 } as CFDictionary, nil)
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
    /// O-0222: an admin script runs as SYSTEM. Approve stays off until the whole script was scrolled into view.
    var mustReadToEnd: Bool { action == "admin_script" }
    /// O-0222 review M1: the script's real lines, numbered from 1 (empty lines kept), one row each on the card.
    static func numberedLines(_ text: String) -> [(Int, String)] {
        text.split(separator: "\n", omittingEmptySubsequences: false).enumerated().map { ($0.offset + 1, String($0.element)) }
    }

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

    /// One signed param (PLAN-pay2: a credential_fill card's `kind` and `site` come only from here).
    func param(_ key: String) -> String? { params.first { $0.0 == key }?.1 }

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
    /// O-0222: a script yes signs a different word, so an app that can't show the whole script can't approve one.
    static func signedMessage(_ payload: String, action: String = "") -> Data {
        Data((payload + (action == "admin_script" ? "\napprove-script" : "\napprove")).utf8)
    }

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
    static let shared = ApprovalCenter(signer: nil, renew: { EnclaveSigner.renew() },
                                       reload: { EnclaveSigner.load() }, stale: { EnclaveSigner.isStale() })
    static let topic = "approval"

    @Published private(set) var cards: [ApprovalCard] = []
    @Published private(set) var keyProblem: String?
    /// Yes on "Do you mean this?": the payment card usually follows in seconds. Until then the sheet stays up saying
    /// so, and the payment card shows in it the moment it lands. He still reads it and taps Approve himself.
    @Published private(set) var awaitingPayment = false
    static let paymentWait: Duration = .seconds(30)
    private var waitTask: Task<Void, Never>?
    @Published private(set) var signer: ApprovalSigner?
    /// Makes a new key when the old one is dead (Face ID changed).
    private let renew: () -> ApprovalSigner?
    /// Set by VoiceSession: publish on topic `approval` to the relay.
    var send: (Data) async -> Void = { _ in }
    /// Set by VoiceSession: POST /key to the computer's safety helper; the HTTP status, or nil if it didn't answer.
    var postKey: (ApprovalSigner) async -> Int? = { _ in nil }
    /// Set by VoiceSession (PLAN-pay2): POST /value and POST /profile to the safety helper over the pinned HTTPS.
    /// postValue returns an error to show, or nil when the computer took it.
    var postValue: ([String: Any]) async -> String? = { _ in "Not connected to the computer." }
    var getProfile: () async -> [String: Any]? = { nil }

    private let reload: (@MainActor () -> SignerLoad)?
    private let stale: () -> Bool
    private(set) var keyLocked = false
    private static let noFaceID = "Face ID isn't set up on this phone, so it can only refuse."

    init(signer: ApprovalSigner?, renew: @escaping () -> ApprovalSigner? = { nil },
         reload: (@MainActor () -> SignerLoad)? = nil, stale: @escaping () -> Bool = { false }) {
        self.signer = signer
        self.renew = renew
        self.reload = reload
        self.stale = stale
        keyProblem = signer == nil ? Self.noFaceID : nil
        loadSigner()
    }

    /// Does nothing once there is a key. Called at launch, on unlock, on opening the app, before pairing and before
    /// each use.
    func loadSigner() {
        guard signer == nil, let reload else { return }
        let loaded = reload()
        keyLocked = false
        switch loaded {
        case .ready(let s):
            signer = s
            keyProblem = nil
        case .locked:
            keyLocked = true
            keyProblem = "Unlock this phone, then try again."
        case .unavailable: keyProblem = Self.noFaceID
        case .dead: keyProblem = "This phone's approval key stopped working. Pair again to make a new one."
        }
    }

    /// Before pairing: load the key and replace one that can't sign. false = locked, so don't pair: the computer
    /// would get no key, and then trust whichever one this phone sends first.
    func readyToPair() -> Bool {
        loadSigner()
        guard !keyLocked else { return false }
        if stale() {
            signer = renew()
            keyProblem = signer == nil ? Self.noFaceID : nil
        }
        return true
    }

    /// After every connect (idempotent on the computer). P6: the key goes to the safety helper over HTTPS first;
    /// the data message stays for computers without the helper (a helper ignores the relay's copy).
    func connected() async {
        loadSigner()
        guard let signer else { return }
        switch readKeyStatus(await postKey(signer)) {
        case .conflict:
            keyProblem = "This computer already has a different key for this phone. Pair again."
            AppLog.record("approval key refused: conflict")
        case .ok:
            keyProblem = nil  // paired again after a key change: the computer has this key now
        default: break
        }
        await send(ApprovalMessage.key(signer))
    }

    func handle(_ data: Data) {
        if let card = ApprovalCard(message: data) {
            guard !cards.contains(where: { $0.id == card.id }) else { return }  // resent on rejoin
            cards.append(card)
            if card.action.hasPrefix("payment") { stopWaiting() }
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
            if card.action == "confirm_item", !cards.contains(where: { $0.action.hasPrefix("payment") }) {
                startWaiting()  // a payment already queued behind it shows next anyway
            }
            close(card.id)
            return nil
        }
        loadSigner()
        guard let signer else { return keyProblem }
        let msg = ApprovalMessage.signedMessage(card.payload, action: card.action)
        let reason = "Approve: \(card.summary.isEmpty ? card.title : card.summary)"
        do {
            let sig = try await Task.detached { try signer.sign(msg, reason: reason) }.value
            await send(ApprovalMessage.approve(card, signer: signer, signature: sig))
            AppLog.record("approval approved: \(card.action)")
            close(card.id)
            return nil
        } catch {
            AppLog.record("approval sign failed: \(card.action): \(error)")
            guard signer.isDead(error) else { return "Face ID didn't confirm it, so nothing was approved." }
            self.signer = renew()
            AppLog.record("approval key dead (Face ID changed): \(self.signer == nil ? "no new key" : "new key made")")
            keyProblem = "Face ID changed on this phone, so its approval key stopped working and nothing was approved. "
                + "Pair again at the computer (\"\(appSlug) admin pair\") so it learns the new key."
            return keyProblem
        }
    }

    /// PLAN-pay2: Face ID signs the request, then the signature and the typed value go to the computer's helper in one
    /// POST (never over LiveKit: the LiveKit yes would approve it with no value). nil = sent; else the error to show.
    /// The value is never logged.
    func sendValue(_ card: ApprovalCard, value: Any, save: Bool) async -> String? {
        guard card.expiresAt > Date() else { close(card.id); return "Too late: the request expired." }
        loadSigner()
        guard let signer else { return keyProblem }
        let msg = ApprovalMessage.signedMessage(card.payload, action: card.action)
        let reason = "Send \(card.param("kind") ?? "a value") to \(card.param("site") ?? "the website")"
        do {
            let sig = try await Task.detached { try signer.sign(msg, reason: reason) }.value
            if let err = await postValue(valueBody(id: card.id, keyID: signer.keyID, sig: sig, value: value, save: save)) {
                return err
            }
            AppLog.record("value sent: \(card.param("kind") ?? "?")")
            close(card.id)
            return nil
        } catch {
            guard signer.isDead(error) else { return "Face ID didn't confirm it, so nothing was sent." }
            self.signer = renew()
            keyProblem = "Face ID changed on this phone, so its approval key stopped working and nothing was sent. "
                + "Pair again at the computer (\"\(appSlug) admin pair\") so it learns the new key."
            return keyProblem
        }
    }

    func stopWaiting() {
        waitTask?.cancel()
        waitTask = nil
        awaitingPayment = false
    }

    private func startWaiting() {
        stopWaiting()
        awaitingPayment = true
        waitTask = Task { [weak self] in
            try? await Task.sleep(for: Self.paymentWait)
            guard !Task.isCancelled else { return }
            self?.stopWaiting()
        }
    }

    func deny(_ card: ApprovalCard) async {
        if card.action == "confirm_item" { stopWaiting() }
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
