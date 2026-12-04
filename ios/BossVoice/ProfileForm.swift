import SwiftUI

/// PLAN-pay2 P4: the address / email the assistant gives a shop. Read from the computer (POST /profile), edited
/// here, and sent with the Face ID yes. Never spoken, never logged; cleared on send and close.
let profileKeys = ["name", "line1", "line2", "city", "region", "postal", "country", "phone"]

/// What the helper's `_clean_value("address")` accepts: only the known keys, trimmed, empty ones dropped.
func addressValue(_ f: [String: String]) -> [String: String] {
    var out: [String: String] = [:]
    for k in profileKeys { if let v = f[k]?.trimmingCharacters(in: .whitespacesAndNewlines), !v.isEmpty { out[k] = v } }
    return out
}

/// A saved profile (the POST /profile answer) as strings; anything that isn't a string is dropped.
func savedProfile(_ raw: [String: Any]?) -> [String: String] {
    ((raw?["profile"] as? [String: Any]) ?? [:]).compactMapValues { $0 as? String }
}

/// One line for "Use this address".
func addressLine(_ f: [String: String]) -> String {
    ["name", "line1", "line2", "city", "region", "postal", "country"].compactMap { f[$0] }.filter { !$0.isEmpty }.joined(separator: ", ")
}

struct ProfileForm: View {
    @Binding var fields: [String: String]
    private let labels = ["name": "Full name", "line1": "Street address", "line2": "Apt, suite (optional)", "city": "City",
                          "region": "Province / state", "postal": "Postal / ZIP code", "country": "Country",
                          "phone": "Phone (optional)"]

    var body: some View {
        ForEach(profileKeys, id: \.self) { k in
            TextField(labels[k] ?? k, text: Binding(get: { fields[k] ?? "" }, set: { fields[k] = $0 }))
                .textInputAutocapitalization(k == "name" || k == "line1" || k == "city" ? TextInputAutocapitalization.words : TextInputAutocapitalization.never)
                .keyboardType(k == "phone" ? .phonePad : .default).autocorrectionDisabled()
        }
    }
}
