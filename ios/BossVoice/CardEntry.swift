import LocalAuthentication
import SwiftUI

/// O-0187: type a card for ONE purchase, straight to the computer's safety helper over the pinned HTTPS (the relay
/// and the agent never see it). Never spoken (speech-to-text is AI-visible). Number and security code are
/// SecureFields: iOS uses its own keyboard there (no third-party keyboard, no dictation). Nothing is written to the
/// phone; the fields are cleared on send and on close. Mac computers with the safety helper only, for now.

/// Luhn check, digits only (spaces and dashes ignored).
func cardLuhnOK(_ raw: String) -> Bool {
    let digits = raw.filter { $0 != " " && $0 != "-" }
    guard (13...19).contains(digits.count), digits.allSatisfy(\.isASCII), digits.allSatisfy(\.isNumber) else { return false }
    var sum = 0
    for (i, ch) in digits.reversed().enumerated() {
        var d = Int(String(ch))!
        if i % 2 == 1 { d *= 2; if d > 9 { d -= 9 } }
        sum += d
    }
    return sum % 10 == 0
}

/// "1230", "12/30", "12 / 30" -> "12/30"; nil if it isn't a month and a 2-digit year.
func cardExpiry(_ raw: String) -> String? {
    let d = raw.filter(\.isNumber)
    guard d.count == 4, let m = Int(d.prefix(2)), (1...12).contains(m) else { return nil }
    return "\(d.prefix(2))/\(d.suffix(2))"
}

/// The POST /card body (helper_api.py `phone_card`).
func cardBody(nonce: String, number: String, expiry: String, name: String, cvc: String) -> [String: Any] {
    ["nonce": nonce, "number": number.filter(\.isNumber), "exp": expiry,
     "name": name.trimmingCharacters(in: .whitespaces), "cvc": cvc.filter(\.isNumber)]
}

struct CardEntryView: View {
    @ObservedObject var session: VoiceSession
    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var phase
    @State private var number = ""
    @State private var expiry = ""
    @State private var name = ""
    @State private var cvc = ""
    @State private var busy = false
    @State private var note: String?
    @State private var done: String?

    private var digits: String { number.filter(\.isNumber) }
    private var ready: Bool {
        cardLuhnOK(number) && cardExpiry(expiry) != nil && !name.trimmingCharacters(in: .whitespaces).isEmpty
            && (3...4).contains(cvc.filter(\.isNumber).count)
    }

    var body: some View {
        NavigationStack {
            Form {
                if let done {
                    Section { Label(done, systemImage: "checkmark.seal").font(Pebble.body(17, .body)) }
                } else {
                    Section {
                        SecureField("Card number", text: $number).keyboardType(.numberPad)
                        if digits.count >= 4 {
                            Text(cardLuhnOK(number) ? "Ending \(digits.suffix(4))" : "That number doesn't look right yet")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        TextField("Expiry MM/YY", text: $expiry).keyboardType(.numberPad)
                        TextField("Name on card", text: $name).textInputAutocapitalization(.words).autocorrectionDisabled()
                        SecureField("Security code", text: $cvc).keyboardType(.numberPad)
                    } footer: {
                        Text("For one purchase within 30 minutes, then the computer forgets it. Type it, don't say it: "
                             + "the assistant can't read it until you approve a payment with Face ID. After that "
                             + "payment, the computer has typed it into the shop's page.")
                    }
                    if let note { Section { Text(note).foregroundStyle(.red) } }
                    Section {
                        Button(busy ? "Sending..." : "Send with Face ID") { Task { await send() } }
                            .disabled(!ready || busy)
                    }
                }
            }
            .privacySensitive()
            .blur(radius: phase == .active ? 0 : 20)  // hidden in the app switcher
            .navigationTitle("Card for one purchase")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { Button(done == nil ? "Cancel" : "Done") { clear(); dismiss() } }
            .onDisappear { clear() }
        }
    }

    private func clear() { number = ""; expiry = ""; name = ""; cvc = "" }

    private func send() async {
        guard let exp = cardExpiry(expiry) else { note = "Expiry as MM/YY"; return }
        busy = true
        defer { busy = false }
        let ctx = LAContext()
        do {
            guard try await ctx.evaluatePolicy(.deviceOwnerAuthenticationWithBiometrics,
                                               localizedReason: "Send this card to \(session.pairing?.pcName ?? "your computer")") else { return }
        } catch {
            note = "Face ID didn't confirm it, so nothing was sent."
            return
        }
        let r = await session.sendCard { nonce in cardBody(nonce: nonce, number: number, expiry: exp, name: name, cvc: cvc) }
        clear()
        switch r {
        case .success(let last4): done = "Card ending \(last4) is ready for one purchase (30 minutes)."
        case .failure(let e): note = e.message
        }
    }
}

struct CardSendError: Error { let message: String }
