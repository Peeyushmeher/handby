import SwiftUI

/// O-0139: "Approve with Face ID" / "Refuse". Shows the request exactly as signed (ApprovalCard = the payload).
struct ApprovalSheet: View {
    @ObservedObject var center: ApprovalCenter
    let card: ApprovalCard
    @State private var error: String?
    @State private var busy = false
    @State private var readToEnd = false  // O-0222: set when the end of the card scrolled into view

    var body: some View {
        if card.action == "credential_fill" {  // PLAN-pay2: typed on the phone, posted to the helper (not LiveKit)
            ValueEntryView(center: center, card: card)
        } else {
            generic
        }
    }

    private var generic: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Image(systemName: card.action.hasPrefix("payment") ? "creditcard" : "checkmark.shield")
                    .font(.title2).foregroundStyle(Pebble.accent)
                Text(card.title).font(Pebble.display(26, .title))
                Spacer()
                TimelineView(.periodic(from: .now, by: 1)) { ctx in
                    let left = max(0, Int(card.expiresAt.timeIntervalSince(ctx.date)))
                    Text("\(left)s").font(Pebble.body(14, .caption).monospacedDigit()).foregroundStyle(Pebble.soft)
                        .onChange(of: left) { _, l in if l == 0 { center.close(card.id) } }
                        .accessibilityLabel("\(left) seconds left")
                }
            }
            // O-0222: an admin script can be 4000 characters: it scrolls, never cut off (what is signed is shown)
            ScrollView {
            LazyVStack(alignment: .leading, spacing: 16) {  // lazy: the end marker appears only once scrolled to
            if !card.summary.isEmpty {  // a payment: amount, merchant and card in the big line, read before Face ID
                Text(card.summary).font(card.action.hasPrefix("payment") ? Pebble.display(24, .title2) : Pebble.body(19, .title3))
            }
            if !card.params.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(card.params, id: \.0) { p in
                        if p.0 == "script" {  // O-0222 review M1: one REAL line per row, numbered; a wrapped line
                            Text(p.0).foregroundStyle(Pebble.soft)  // has no number of its own, so it can't pass as two
                            ForEach(ApprovalCard.numberedLines(p.1), id: \.0) { n, line in
                                HStack(alignment: .top, spacing: 8) {
                                    Text(verbatim: "\(n)").foregroundStyle(Pebble.soft)
                                        .frame(minWidth: 32, alignment: .trailing)
                                    Text(verbatim: line.isEmpty ? " " : line).textSelection(.enabled)
                                }.font(.system(size: 13, design: .monospaced))
                            }
                        } else {
                            HStack(alignment: .top) {
                                Text(p.0).foregroundStyle(Pebble.soft).frame(width: 90, alignment: .leading)
                                Text(p.1).textSelection(.enabled)
                            }.font(Pebble.body(15, .callout))
                        }
                    }
                }
                .padding(12).frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 14).fill(Pebble.btn))
            }
            Color.clear.frame(height: 1).onAppear { readToEnd = true }
            }
            }
            if card.mustReadToEnd && !readToEnd {
                Text("Scroll to the end of the script to approve it.")
                    .font(Pebble.body(14, .callout)).foregroundStyle(Pebble.accent)
            }
            Text("Asked by \(card.pc.isEmpty ? "your computer" : card.pc)."
                 + (card.needsFaceID ? " Approving needs Face ID." : " The picture is in your inbox."))
                .font(Pebble.body(13, .caption)).foregroundStyle(Pebble.soft)
            if let error = error ?? (card.needsFaceID ? center.keyProblem : nil) {
                Text(error).font(Pebble.body(14, .callout)).foregroundStyle(Pebble.accent)
            }
            Spacer(minLength: 0)
            Button {
                busy = true
                Task { error = await center.approve(card); busy = false }
            } label: {
                Label(card.needsFaceID ? "Approve with Face ID" : "Yes, that's right",
                      systemImage: card.needsFaceID ? "faceid" : "checkmark")
                    .frame(maxWidth: .infinity).padding(.vertical, 6)
            }
            .buttonStyle(.borderedProminent).tint(Pebble.ok).disabled(busy || (card.needsFaceID && center.signer == nil) || (card.mustReadToEnd && !readToEnd))
            Button(role: .destructive) {
                Task { await center.deny(card) }
            } label: {
                Text(card.needsFaceID ? "Refuse" : "No").frame(maxWidth: .infinity).padding(.vertical, 6)
            }
            .buttonStyle(.bordered).disabled(busy)
        }
        .padding(24)
        .foregroundStyle(Pebble.ink)
        .background(Pebble.bg.ignoresSafeArea())
        .presentationDetents([.medium, .large])
        .interactiveDismissDisabled()  // answer it: approve or refuse
    }
}

/// After Yes on the item: the same sheet stays up until the payment card arrives (or the wait runs out).
struct WaitingForPaymentSheet: View {
    @ObservedObject var center: ApprovalCenter

    var body: some View {
        VStack(spacing: 16) {
            ProgressView()
            Text("Waiting for the payment…").font(Pebble.body(19, .title3))
            Text("It will show here as soon as it arrives.").font(Pebble.body(14, .callout)).foregroundStyle(Pebble.soft)
            Button("Close") { center.stopWaiting() }.buttonStyle(.bordered)
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .foregroundStyle(Pebble.ink)
        .background(Pebble.bg.ignoresSafeArea())
        .presentationDetents([.medium])
        .interactiveDismissDisabled()
    }
}
