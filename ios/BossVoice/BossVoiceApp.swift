import PhotosUI
import QuickLook
import UniformTypeIdentifiers
import Security
import SwiftUI

@main
struct BossVoiceApp: App {
    var body: some Scene {
        WindowGroup {
            RootView(session: .shared)
                .tint(Pebble.accent)
                .font(Pebble.body())
        }
    }
}

/// No computer paired (first run, or the last one removed) = onboarding; a pairing that can't be read yet = wait;
/// otherwise the talk screen.
struct RootView: View {
    @ObservedObject var session: VoiceSession
    @ObservedObject var approvals = ApprovalCenter.shared

    var body: some View {
        Group {
            switch firstScreen(paired: session.pairing != nil, storeProblem: session.storeProblem) {
            case .talk: ContentView(session: session)
            case .pair: PairView(session: session)
            case .waiting:
                WaitingForUnlockView(status: session.storeProblem ?? 0) { Task { await session.phoneReady() } }
            }
        }
        // The computer is asking (payment, risky action, computer control). Oldest first. One sheet stays up while
        // any card waits and swaps to the next one: sheet(item:) dismissed and re-presented on every answer, and a
        // card that arrived during that dismissal could be left unshown.
        .sheet(isPresented: Binding(get: { !approvals.cards.isEmpty || approvals.awaitingPayment }, set: { _ in })) {
            if let card = approvals.cards.first {
                ApprovalSheet(center: approvals, card: card).id(card.id)
            } else {
                WaitingForPaymentSheet(center: approvals)
            }
        }
    }
}

/// The saved pairing can't be read yet. Never the pairing screen: the phone is still paired.
struct WaitingForUnlockView: View {
    let status: OSStatus
    let retry: () -> Void
    private var locked: Bool { status == errSecInteractionNotAllowed }

    var body: some View {
        VStack(spacing: 16) {
            Text(locked ? "Unlock your phone" : "Can't read the saved pairing").font(Pebble.display(34))
            Text(locked ? "Your pairing is safe. It opens after the first unlock since the restart."
                        : "Your pairing has not been removed. Try again, or restart the phone. (Code \(status))")
                .font(Pebble.body(16)).foregroundStyle(Pebble.soft)
            Button("Try again", action: retry).buttonStyle(.borderedProminent).foregroundStyle(Pebble.onAccent)
        }
        .multilineTextAlignment(.center)
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .foregroundStyle(Pebble.ink)
        .background(Pebble.bg.ignoresSafeArea())
    }
}

/// O-0108 Pebble main screen: the orb and what it is doing, the last reply, round controls, a compose bar.
/// Daily use is still the Action Button; this screen shows the same state the Lock Screen bar does.
struct ContentView: View {
    @ObservedObject var session: VoiceSession
    @ObservedObject var inbox = ShowInbox.shared
    @State private var preview: URL?
    @State private var caption = ""
    @State private var pick: PhotosPickerItem?
    @State private var importing = false
    @State private var pickingPhoto = false  // the picker is presented from outside the Menu (inside it never opens)
    @State private var settings = false
    @State private var inboxOpen = false
    @State private var linkError: String?
    @State private var pairingAgain = false
    @State private var teaching = false
    @State private var pendingLink: String?
    @State private var taskName = ""
    @FocusState private var captionFocused: Bool  // the keyboard can always be closed

    private var pcName: String { session.pairing?.pcName ?? "your computer" }

    /// Return / Send: send the text, or just close the keyboard when there's nothing to send.
    private func submitCaption() {
        guard !caption.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { captionFocused = false; return }
        Task {
            if await session.sendText(caption) { caption = "" }
            captionFocused = false
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            topBar
            Spacer(minLength: 8)
            status
            Spacer(minLength: 8)
            handoffNote
            if let error = linkError ?? session.lastError {
                ErrorNote(text: error, link: session.link, pairAgain: { pairingAgain = true }).padding(.horizontal, 16).padding(.bottom, 8)
            }
            controls.padding(.bottom, 16)
            compose
        }
        .foregroundStyle(Pebble.ink)
        .background(Pebble.bg.ignoresSafeArea().onTapGesture { captionFocused = false })  // tap outside closes it
        .toolbar {  // a Done button above the keyboard
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Done") { captionFocused = false }
            }
        }
        .sensoryFeedback(trigger: session.cues.cue) { _, _ in
            switch session.cues.haptic {
            case .firm: .impact(weight: .heavy)
            case .light: .impact(weight: .light)
            case .warning: .warning
            case nil: nil
            }
        }
        .sheet(isPresented: $settings) { SettingsView(session: session) }
        .sheet(isPresented: $pairingAgain) { PairView(session: session) { pairingAgain = false } }
        .sheet(isPresented: $inboxOpen) { inboxList }
        // O-0145: the computer watches its screen while you do the task once, then asks you why.
        .alert("Teach a task", isPresented: $teaching) {
            TextField("e.g. payment sheet", text: $taskName)
            Button("Start watching") { Task { await session.teach(taskName) } }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Do it on your computer while saying what you're doing. Password and card screens are skipped.")
        }
        .photosPicker(isPresented: $pickingPhoto, selection: $pick, matching: .any(of: [.images, .videos]))
        .fileImporter(isPresented: $importing, allowedContentTypes: [.item]) { result in
            guard case let .success(url) = result else { return }
            sendFile(url)
        }
        // Share sheet / "Open in" (CFBundleDocumentTypes) brings files; a tapped pairing link adds a computer.
        .onOpenURL { url in
            if url.isFileURL { return sendFile(url, delete: true) }
            pendingLink = url.absoluteString  // O-0138 S5: confirm first, never pair from a tap alone
        }
        .alert("Pair a computer?", isPresented: Binding(get: { pendingLink != nil }, set: { if !$0 { pendingLink = nil } })) {
            Button("Pair") {
                let link = pendingLink ?? ""
                pendingLink = nil
                Task { linkError = await session.pair(link: link) }
            }
            Button("Cancel", role: .cancel) { pendingLink = nil }
        } message: {
            Text(pendingLink.flatMap { pairLinkConfirmation($0, book: PairingBook(computers: session.computers)) } ?? "That isn't a pairing link.")
        }
        .onChange(of: pick) { _, item in
            guard let item else { return }
            Task {
                if Upload.isVideo(item.supportedContentTypes) {  // a screen recording: the File way
                    if let movie = try? await item.loadTransferable(type: PickedMovie.self) {
                        if await session.sendFile(movie.url, caption: caption) { caption = "" }
                        try? FileManager.default.removeItem(at: movie.url)
                    }
                } else if let data = try? await item.loadTransferable(type: Data.self),
                   await session.sendPhoto(data, caption: caption) {
                    caption = ""
                }
                pick = nil
            }
        }
    }

    // MARK: Top: which computer, files from it, settings

    private var topBar: some View {
        HStack(spacing: 10) {
            HStack(spacing: 8) {
                Circle().fill(chipDot).frame(width: 8, height: 8)
                Text(pcName).font(Pebble.body(14, .subheadline).weight(.medium)).lineLimit(1)
            }
            .padding(.horizontal, 14).padding(.vertical, 8)
            .background(Capsule().fill(Pebble.btn))
            .accessibilityElement(children: .combine)
            Spacer()
            if !inbox.items.isEmpty {
                circleButton("tray.full", label: "From your computer, \(inbox.items.count)") { inboxOpen = true }
            }
            circleButton("gearshape", label: "Settings") { settings = true }
        }
        .padding(.horizontal, 20).padding(.top, 8)
    }

    private var chipDot: Color {
        if session.state == .idle { return Pebble.soft }
        return session.shownRoom == .up ? Pebble.ok : Pebble.offline
    }

    private func circleButton(_ symbol: String, label: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol).font(.system(size: 17, weight: .medium))
                .frame(width: 40, height: 40).background(Circle().fill(Pebble.btn))
        }
        .buttonStyle(.plain)
        .accessibilityLabel(label)
    }

    // MARK: Middle: the orb, what it's doing, the last reply

    private var status: some View {
        let text = session.cues.text(pcName: pcName, now: Date())
        let orb = session.cues.orb
        return VStack(spacing: 12) {
            PebbleOrb(mode: orb, level: { VoiceSession.meter.level(agent: orb == .speaking || orb == .ready) })
                .aspectRatio(1, contentMode: .fit)
                .frame(maxWidth: 300)
                .layoutPriority(-1)
                .contentShape(Circle())
                .onTapGesture { if session.state == .idle { Task { await session.toggle() } } }
            VStack(spacing: 6) {
                Text(text.title).font(Pebble.display(34)).multilineTextAlignment(.center).lineLimit(2)
                if let detail = text.detail {
                    Text(detail).font(Pebble.body(16)).foregroundStyle(Pebble.soft).multilineTextAlignment(.center)
                        .monospacedDigit()
                }
            }
            .padding(.horizontal, 24)
            .accessibilityElement(children: .combine)
            .accessibilityAddTraits(.updatesFrequently)
            if let reply = session.lastReply, session.state != .idle {
                Text(reply)
                    .font(Pebble.body(16))
                    .lineLimit(5)
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(16)
                    .background(RoundedRectangle(cornerRadius: 26).fill(Pebble.card))
                    .padding(.horizontal, 16)
                    .accessibilityLabel("Last reply: \(reply)")
            }
        }
    }

    // MARK: Round controls (same as the Action Button / Lock Screen)

    @ViewBuilder private var controls: some View {
        if session.state == .idle {
            RoundControl(title: "Start", symbol: "mic.fill", hot: true) { Task { await session.toggle() } }
        } else {
            HStack(spacing: 22) {
                RoundControl(title: session.state == .muted ? "Unmute" : "Mute",
                             symbol: session.state == .muted ? "mic.fill" : "mic.slash", hot: session.state == .muted) {
                    Task { await session.toggle() }
                }
                // O-0078: the computer holds what it wants to say until Resume.
                RoundControl(title: session.speechPaused ? "Resume voice" : "Pause voice",
                             symbol: session.speechPaused ? "play.fill" : "pause", hot: session.speechPaused) {
                    Task { await session.togglePause() }
                }
                // Kill switch: the relay drops the agent's work and ignores speech until Resume.
                if session.agentStopped {
                    RoundControl(title: "Resume agent", symbol: "play.fill", hot: true) {
                        Task { await session.sendControl(.resume) }
                    }
                } else {
                    RoundControl(title: "Stop agent", symbol: "stop") { Task { await session.sendControl(.stop) } }
                }
                // O-0192: replies on the computer's speaker. Shown only when its Talk window can take them.
                if session.handoff.live == .pc {
                    RoundControl(title: "Use phone", symbol: "iphone", hot: true) {
                        Task { await session.handOff(to: .phone) }
                    }
                } else if session.handoff.pcReady {
                    RoundControl(title: "Use computer", symbol: "desktopcomputer") {
                        Task { await session.handOff(to: .pc) }
                    }
                }
            }
        }
    }

    // MARK: pc-voice switch (O-0192): which side is live, and a switch suggestion (never switches by itself)

    @ViewBuilder private var handoffNote: some View {
        if session.state != .idle {
            if let side = session.handoff.suggest {
                VStack(spacing: 10) {
                    Text(suggestionText(side)).font(Pebble.body(16)).multilineTextAlignment(.center)
                    HStack(spacing: 12) {
                        Button("Switch") { Task { await session.handOff(to: side, viaSuggest: true) } }
                            .buttonStyle(.borderedProminent).foregroundStyle(Pebble.onAccent)
                        Button("Dismiss") { Task { await session.dismissSuggestion() } }
                            .buttonStyle(.bordered)
                    }
                }
                .padding(14)
                .frame(maxWidth: .infinity)
                .background(RoundedRectangle(cornerRadius: 22).fill(Pebble.card))
                .padding(.horizontal, 16).padding(.bottom, 8)
                .accessibilityElement(children: .contain)
            } else if session.handoff.live == .pc {
                Label("Live on your computer", systemImage: "desktopcomputer")
                    .font(Pebble.body(14, .subheadline)).foregroundStyle(Pebble.soft)
                    .padding(.bottom, 8)
            }
        }
    }

    // MARK: Bottom: send text, a photo or a file

    private var compose: some View {
        VStack(spacing: 6) {
            HStack(alignment: .bottom, spacing: 10) {
                Menu {
                    Button { pickingPhoto = true } label: { Label("Photo or video", systemImage: "photo") }
                    Button { importing = true } label: { Label("File", systemImage: "doc") }
                    Divider()
                    Button { taskName = ""; teaching = true } label: { Label("Teach a task…", systemImage: "record.circle") }
                    Button { Task { await session.teach(nil) } } label: {
                        Label("I'm done teaching", systemImage: "stop.circle")
                    }
                } label: {
                    Image(systemName: "plus").font(.system(size: 18, weight: .medium))
                        .frame(width: 48, height: 48).background(Circle().fill(Pebble.btn))
                }
                .accessibilityLabel("Send a photo or a file")
                TextField("Send text, a link or a caption", text: $caption, axis: .vertical)
                    .lineLimit(1 ... 5)
                    .focused($captionFocused)
                    .submitLabel(.send)
                    .onSubmit(submitCaption)
                    .onChange(of: caption) { old, new in  // Return in the multi-line field: send, not a newline
                        if Keyboard.returnTyped(old: old, new: new) { caption = old; submitCaption() }
                    }
                    .padding(.horizontal, 18).padding(.vertical, 13)
                    .background(RoundedRectangle(cornerRadius: 24).fill(Pebble.btn))
                if !caption.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    Button(action: submitCaption) {
                        Image(systemName: "arrow.up").font(.system(size: 18, weight: .semibold)).foregroundStyle(Pebble.onAccent)
                            .frame(width: 48, height: 48).background(Circle().fill(Pebble.accent))
                    }
                    .accessibilityLabel("Send")
                }
            }
            if let status = session.lastUpload {
                Text(status).font(Pebble.body(13, .footnote)).foregroundStyle(Pebble.soft)
            }
        }
        .padding(.horizontal, 16).padding(.bottom, 8)
    }

    // MARK: Files the computer sent

    private var inboxList: some View {
        NavigationStack {
            List {
                ForEach(inbox.items) { item in
                    Button { preview = inbox.url(for: item) } label: { row(item) }
                        .foregroundStyle(Pebble.ink)
                }
                .onDelete { offsets in offsets.map { inbox.items[$0] }.forEach { inbox.remove($0) } }
                .listRowBackground(Pebble.card)
            }
            .scrollContentBackground(.hidden)
            .background(Pebble.bg)
            .navigationTitle("From your computer")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("Done") { inboxOpen = false } }
            .quickLookPreview($preview)
        }
    }

    private func row(_ item: ShowItem) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(item.caption.isEmpty ? item.id : item.caption).lineLimit(2)
            HStack {
                Text((item.id as NSString).pathExtension.uppercased())
                Text(item.received, style: .relative)
            }
            .font(Pebble.body(13, .caption)).foregroundStyle(Pebble.soft)
        }
    }

    private func sendFile(_ url: URL, delete: Bool = false) {
        Task {
            if await session.sendFile(url, caption: caption) { caption = "" }
            if delete { try? FileManager.default.removeItem(at: url) }
        }
    }
}

/// An error in plain words, plus the one button that fixes it when there is one.
struct ErrorNote: View {
    let text: String
    let link: LinkStatus
    var pairAgain: (() -> Void)? = nil

    var body: some View {
        VStack(spacing: 8) {
            Label(text, systemImage: "exclamationmark.triangle.fill")
                .font(.callout)
                .foregroundStyle(.primary)
                .multilineTextAlignment(.leading)
            if link == .localNetworkDenied { SettingsLink() }
            if link == .tailscaleUnreachable { TailscaleLink() }
            if link == .pinMismatch || link == .needsPairing, let pairAgain { Button("Pair again", action: pairAgain).buttonStyle(.borderedProminent) }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Pebble.accent.opacity(0.14), in: RoundedRectangle(cornerRadius: 18))
    }
}

/// Paired computers (Mac or Windows): switch, add, remove. Plus the few knobs that used to crowd the main screen.
struct SettingsView: View {
    @ObservedObject var session: VoiceSession
    @Environment(\.dismiss) private var dismiss
    @State private var adding = false
    @State private var feedback = false
    @State private var cardEntry = false
    @State private var removing: Pairing?  // never removed without the dialog

    var body: some View {
        NavigationStack {
            List {
                if session.phoneCard {  // O-0187: Mac + safety helper + `handby admin phone-card on` only
                    Section {
                        Button { cardEntry = true } label: { Label("Add a card for one purchase", systemImage: "creditcard") }
                    } footer: {
                        Text("Typed here, sent only to your computer's safety helper. Never say a card number out loud. "
                             + "Shown only for a Mac paired with `handby admin pair`; without the safety helper it can't be safe.")
                    }
                }
                Section {
                    ForEach(session.computers, id: \.deviceID) { p in
                        Button { Task { await session.switchTo(p.deviceID) } } label: { computerRow(p) }
                            .foregroundStyle(.primary)
                            .contextMenu {
                                Button("Remove", systemImage: "trash", role: .destructive) { removing = p }
                            }
                    }
                    .onDelete { offsets in removing = offsets.first.map { session.computers[$0] } }
                    Button { adding = true } label: { Label("Add a computer", systemImage: "plus") }
                } header: {
                    HStack {
                        Text("Computers")
                        Spacer()
                        if !session.computers.isEmpty { EditButton() }
                    }
                } footer: {
                    Text("Tap one to talk to it. Swipe left or tap Edit to remove it.")
                }
                Section {
                    ForEach(assistantVoices, id: \.id) { v in
                        HStack {
                            Button { Task { await session.pickVoice(v.id, preview: false) } } label: {
                                HStack {
                                    VStack(alignment: .leading) {
                                        Text(v.name)
                                        Text(v.kind).font(.caption).foregroundStyle(.secondary)
                                    }
                                    Spacer()
                                    if session.voiceID == v.id {
                                        Image(systemName: "checkmark").foregroundStyle(.tint).accessibilityLabel("Chosen")
                                    }
                                }
                            }
                            .foregroundStyle(.primary)
                            Button { Task { await session.pickVoice(v.id, preview: true) } } label: {
                                Image(systemName: "play.circle").font(.title2)
                            }
                            .buttonStyle(.borderless)
                            .accessibilityLabel("Play \(v.name)")
                        }
                    }
                } header: {
                    Text("Assistant voice")
                } footer: {
                    Text("Tap play to hear one, tap the name to choose it. Free voices that run on your computer. Voice must be on.")
                }
                Section {
                    Toggle("Talk over other apps", isOn: $session.talkOver)
                    Toggle(isOn: $session.statusSounds) {
                        Text("Status sounds")
                        Text("Chimes for connected, thinking, typing")
                    }
                } header: {
                    Text("Voice")
                }
                Section {
                    Toggle("Show controls on Lock Screen", isOn: $session.showLockControls)
                    Toggle("Show mic status in the Dynamic Island", isOn: $session.showStatus)
                } header: {
                    Text("While voice is on")
                } footer: {
                    Text("Mute and Pause speaking buttons on the Lock Screen, and the green/yellow mic at the top. "
                        + "The same actions are in Shortcuts, the Action Button and Control Center.")
                }
                Section {
                    Button { feedback = true } label: { Label("Feedback / report a bug", systemImage: "exclamationmark.bubble") }
                } footer: {
                    Text("Tell us what went wrong. It goes straight to the developer.")
                }
                Section("About") {
                    Text(session.diagnostics).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                }
            }
            .scrollContentBackground(.hidden)
            .background(Pebble.bg)
            .tint(Pebble.ok)
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("Done") { dismiss() } }
            .sheet(isPresented: $adding) { PairView(session: session) { adding = false } }
            .sheet(isPresented: $feedback) { FeedbackView() }
            .sheet(isPresented: $cardEntry) { CardEntryView(session: session) }
            .confirmationDialog("Remove \(removing?.pcName ?? "this computer")?",
                                isPresented: Binding(get: { removing != nil }, set: { if !$0 { removing = nil } }),
                                titleVisibility: .visible, presenting: removing) { p in
                Button("Remove from this phone", role: .destructive) { Task { await session.remove(p.deviceID) } }
            } message: { p in
                Text("This phone will stop talking to \(p.pcName). To use it again, pair at the computer "
                     + "(\"\(appSlug) admin pair\").")
            }
        }
    }

    private func computerRow(_ p: Pairing) -> some View {
        HStack {
            Image(systemName: "desktopcomputer")
            VStack(alignment: .leading) {
                Text(p.pcName)
                Text(p.mode == .lan ? "Same Wi-Fi" : "Tailscale").font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            if p.deviceID == session.pairing?.deviceID {
                Image(systemName: "checkmark").foregroundStyle(.tint).accessibilityLabel("In use")
            }
        }
    }
}
