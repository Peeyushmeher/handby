import AVFoundation
import SwiftUI
import VisionKit

/// First run and "Add a computer": clear steps, then the in-app scanner for the code the computer shows.
/// A tapped pairing link (onOpenURL) and a pasted one work too.
struct PairView: View {
    @State private var tappedLink: String?
    @ObservedObject var session: VoiceSession
    /// Set when shown as a sheet (Settings › Add a computer): called after a good pairing.
    var onPaired: (() -> Void)?
    @State private var pasted = ""
    @State private var error: String?
    @State private var busy = false
    @State private var scanning = false
    @State private var cameraDenied = false

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    Text("Talk to your computer from your phone.").foregroundStyle(.secondary)
                    Step(n: 1, title: "Install \(appName) on your Mac or Windows PC",
                         detail: "It runs in the background and listens for this phone.")
                    Step(n: 2, title: "Connect the phone and the computer",
                         detail: "Same Wi-Fi works at home. To talk from anywhere, install Tailscale on both and sign in with the same account.")
                    TailscaleLink().padding(.leading, 44)
                    Step(n: 3, title: "Show the code", detail: "On the computer, run \(session.pairCommand). A code appears on screen.")
                    Step(n: 4, title: "Scan it", detail: "Point this phone at the code.")
                    if scanning {
                        QRScanner { code in submit(code) }
                            .frame(height: 320)
                            .clipShape(RoundedRectangle(cornerRadius: 16))
                            .accessibilityLabel("Camera, looking for the code")
                    } else {
                        Button { startScan() } label: {
                            Label("Scan the code on your computer", systemImage: "qrcode.viewfinder")
                                .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.borderedProminent).foregroundStyle(Pebble.onAccent)
                        .controlSize(.large)
                    }
                    if cameraDenied {
                        Text("Camera access is off for this app. Turn it on in Settings, or paste the link below.")
                            .font(.footnote)
                        SettingsLink()
                    }
                    if busy { ProgressView("Pairing…").frame(maxWidth: .infinity) }
                    if let error = error ?? session.lastError {
                        ErrorNote(text: error, link: session.link)
                    }
                    DisclosureGroup("Other ways") {
                        Text("Tap the pairing link on this phone, or copy it and paste it here.")
                            .font(.footnote).foregroundStyle(.secondary)
                        HStack {
                            TextField("Pairing link", text: $pasted)
                                .textFieldStyle(.roundedBorder)
                                .textInputAutocapitalization(.never)
                                .autocorrectionDisabled()
                            Button("Pair") { submit(pasted) }
                                .buttonStyle(.bordered)
                                .disabled(pasted.isEmpty || busy)
                        }
                    }
                }
                .padding()
            }
            .navigationTitle(onPaired == nil ? "Welcome" : "Add a computer")
            .toolbar {
                if let onPaired { Button("Cancel") { onPaired() } }
            }
        }
        // Only as the first screen: once paired, ContentView takes links (else a sheet and the main screen both pair).
        .onOpenURL { url in if onPaired == nil, !url.isFileURL { tappedLink = url.absoluteString } }
        // O-0138 S5: a tapped link is confirmed first (a scanned code is already a deliberate act)
        .alert("Pair a computer?", isPresented: Binding(get: { tappedLink != nil }, set: { if !$0 { tappedLink = nil } })) {
            Button("Pair") {
                let link = tappedLink ?? ""
                tappedLink = nil
                submit(link)
            }
            Button("Cancel", role: .cancel) { tappedLink = nil }
        } message: {
            Text(tappedLink.flatMap { pairLinkConfirmation($0, book: PairingBook(computers: session.computers)) } ?? "That isn't a pairing link.")
        }
    }

    /// Ask for the camera first so a "no" shows the Settings hint instead of a blank scanner.
    private func startScan() {
        Task {
            let ok = await AVCaptureDevice.requestAccess(for: .video)
            cameraDenied = !ok || !DataScannerViewController.isSupported
            scanning = ok && DataScannerViewController.isSupported && DataScannerViewController.isAvailable
        }
    }

    private func submit(_ link: String) {
        guard !busy else { return }
        busy = true
        Task {
            error = await session.pair(link: link)
            busy = false
            if error == nil { scanning = false; onPaired?() }
        }
    }
}

private struct Step: View {
    let n: Int
    let title: String
    let detail: String

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Text("\(n)")
                .font(.headline).foregroundStyle(Pebble.onAccent)
                .frame(width: 32, height: 32)
                .background(Circle().fill(Pebble.accent))
            VStack(alignment: .leading, spacing: 4) {
                Text(title).font(.headline)
                Text(detail).font(.subheadline).foregroundStyle(.secondary)
            }
        }
        .accessibilityElement(children: .combine)
    }
}

/// Opens Tailscale's App Store page (the official app, id1470499037).
struct TailscaleLink: View {
    var body: some View {
        Link(destination: URL(string: "itms-apps://apps.apple.com/app/id1470499037")!) {
            Label("Get Tailscale on the App Store", systemImage: "arrow.down.app")
        }
        .font(.subheadline)
    }
}

/// "Open Settings" for the Local Network denied case (iOS has no deep link to that exact switch).
struct SettingsLink: View {
    var body: some View {
        Button("Open Settings") {
            if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
        }
        .buttonStyle(.bordered)
    }
}

/// VisionKit's live QR scanner; reports the first QR payload it sees, once per distinct value.
private struct QRScanner: UIViewControllerRepresentable {
    let onCode: (String) -> Void

    func makeUIViewController(context: Context) -> DataScannerViewController {
        let vc = DataScannerViewController(recognizedDataTypes: [.barcode(symbologies: [.qr])],
                                           qualityLevel: .balanced, isHighlightingEnabled: true)
        vc.delegate = context.coordinator
        return vc
    }

    // Start once SwiftUI has put the scanner on screen, not while it is being built.
    func updateUIViewController(_ vc: DataScannerViewController, context _: Context) {
        if !vc.isScanning { try? vc.startScanning() }
    }

    func makeCoordinator() -> Coordinator { Coordinator(onCode: onCode) }

    @MainActor
    final class Coordinator: NSObject, DataScannerViewControllerDelegate {
        let onCode: (String) -> Void
        private var last: String?
        init(onCode: @escaping (String) -> Void) { self.onCode = onCode }

        func dataScanner(_: DataScannerViewController, didAdd added: [RecognizedItem], allItems _: [RecognizedItem]) {
            for case let .barcode(code) in added {
                guard let s = code.payloadStringValue, s != last else { continue }
                last = s
                onCode(s)
                return
            }
        }
    }
}
