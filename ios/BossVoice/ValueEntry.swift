import SwiftUI

/// PLAN-pay2 P4: the computer asks for ONE value (security code, site password, one-time code, address, email) as a
/// `credential_fill` approval. You type it here and Face ID signs the request; both go straight to the computer's
/// safety helper over the pinned HTTPS (POST /value). Never over the voice channel, never spoken, never logged.
/// The kind and the site come only from the signed payload. Fields are cleared on send and on close.

/// The POST /value body (helper_api.py `phone_value`). `value` is a String, or the address fields.
func valueBody(id: String, keyID: String, sig: Data, value: Any, save: Bool) -> [String: Any] {
    ["id": id, "key_id": keyID, "sig": sig.base64EncodedString(), "value": value, "save": save]
}

struct ValueEntryView: View {
    @ObservedObject var center: ApprovalCenter
    let card: ApprovalCard
    @Environment(\.scenePhase) private var phase
    @State private var text = ""
    @State private var fields: [String: String] = [:]
    @State private var save = false
    @State private var editing = false
    @State private var saved: [String: String] = [:]
    @State private var busy = false
    @State private var note: String?

    private var kind: String { card.param("kind") ?? "" }
    private var site: String { card.param("site") ?? "" }
    private var isProfile: Bool { kind == "address" || kind == "email" }
    private var hasSaved: Bool { kind == "address" ? !(saved["line1"] ?? "").isEmpty : !(saved["email"] ?? "").isEmpty }
    private var value: Any {
        switch kind {
        case "address": return addressValue(fields)
        case "email": return text.trimmingCharacters(in: .whitespacesAndNewlines)
        default: return text
        }
    }
    private var ready: Bool {
        switch kind {
        case "address": return !(fields["line1"] ?? "").trimmingCharacters(in: .whitespaces).isEmpty
        case "email": return text.contains("@")
        case "cvv": return (3...4).contains(text.filter(\.isNumber).count) && text.allSatisfy(\.isNumber)
        case "code": return text.trimmingCharacters(in: .whitespaces).count >= 4
        case "password": return !text.isEmpty
        default: return false
        }
    }
    private var title: String {
        switch kind {
        case "cvv": return "Security code for \(site)"
        case "password": return "Password for \(site)"
        case "code": return "One-time code for \(site)"
        case "address": return "Address for \(site)"
        case "email": return "Email for \(site)"
        default: return "Request from your computer"
        }
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    switch kind {
                    case "cvv": SecureField("Security code", text: $text).keyboardType(.numberPad)
                    case "password": SecureField("Password", text: $text).textContentType(.password)
                    case "code": TextField("Code", text: $text).keyboardType(.numberPad).textContentType(.oneTimeCode)
                    case "email":
                        if hasSaved && !editing {
                            Text(saved["email"] ?? "")
                            Button("Use this email") { text = saved["email"] ?? ""; Task { await send() } }.disabled(busy)
                            Button("A different one") { editing = true; text = "" }
                        } else {
                            TextField("Email", text: $text).keyboardType(.emailAddress)
                                .textInputAutocapitalization(.never).autocorrectionDisabled()
                        }
                    case "address":
                        if hasSaved && !editing {
                            Text(addressLine(saved))
                            Button("Use this address") { fields = saved; Task { await send() } }.disabled(busy)
                            Button("A different one") { editing = true; fields = [:] }
                        } else {
                            ProfileForm(fields: $fields)
                        }
                    default: Text("This phone can't answer that kind of request.")
                    }
                } header: {
                    Text(card.summary.isEmpty ? title : card.summary)
                } footer: {
                    Text("Type it, don't say it. It goes only to your computer, for \(site), and the assistant gets it "
                         + "only for that one use. \(center.signer == nil ? "" : "Face ID confirms it.")")
                }
                if isProfile && (!hasSaved || editing) {
                    Section { Toggle("Remember it for next time", isOn: $save) }
                }
                if let msg = note ?? center.keyProblem { Section { Text(msg).foregroundStyle(.red) } }
                if !isProfile || !hasSaved || editing {
                    Section {
                        Button(busy ? "Sending..." : "Send with Face ID") { Task { await send() } }.disabled(!ready || busy)
                    }
                }
                Section { Button("Refuse", role: .destructive) { clear(); Task { await center.deny(card) } }.disabled(busy) }
            }
            .privacySensitive()
            .blur(radius: phase == .active ? 0 : 20)  // hidden in the app switcher
            .navigationTitle(title).navigationBarTitleDisplayMode(.inline)
            .task { if isProfile { saved = savedProfile(await center.getProfile()) } }
            .task {  // the request runs out: close it like the other sheet does
                let left = card.expiresAt.timeIntervalSinceNow
                if left > 0 { do { try await Task.sleep(for: .seconds(left)) } catch { return } }
                center.close(card.id)
            }
            .onDisappear { clear(); saved = [:] }
        }
        .interactiveDismissDisabled()
    }

    private func clear() { text = ""; fields = [:] }

    private func send() async {
        busy = true
        defer { busy = false }
        note = await center.sendValue(card, value: value, save: save && (!hasSaved || editing))
        clear()
    }
}
