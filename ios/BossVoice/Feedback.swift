import MessageUI
import PhotosUI
import SwiftUI
import UIKit

/// O-0136: the last few hundred app events (mic, link, errors), in memory only, for a feedback report.
/// ponytail: memory only, so a crash loses it; TestFlight's own crash reports cover crashes.
@MainActor
enum AppLog {
    static let limit = 300
    private(set) static var lines: [String] = []
    private static let clock: DateFormatter = {
        let f = DateFormatter(); f.dateFormat = "HH:mm:ss"; return f
    }()

    static func record(_ line: String, at date: Date = Date()) {
        lines.append("\(clock.string(from: date)) \(line)")
        if lines.count > limit { lines.removeFirst(lines.count - limit) }
    }

    static func clear() { lines = [] }
}

/// The report text: what went wrong, how, then app version/build, device, iOS and the recent log.
struct FeedbackReport {
    var what: String
    var how: String
    var version: String
    var build: String
    var device: String
    var system: String
    var log: [String]

    var subject: String { "\(appName) feedback (\(version) build \(build))" }

    var body: String {
        """
        What went wrong:
        \(what.isEmpty ? "(not filled in)" : what)

        How it happened:
        \(how.isEmpty ? "(not filled in)" : how)

        App: \(version) (build \(build))
        Device: \(device)
        iOS: \(system)

        Recent app log (\(log.count) lines):
        \(log.joined(separator: "\n"))
        """
    }

    @MainActor
    static func current(what: String, how: String) -> FeedbackReport {
        let info = Bundle.main.infoDictionary ?? [:]
        return FeedbackReport(
            what: what.trimmingCharacters(in: .whitespacesAndNewlines),
            how: how.trimmingCharacters(in: .whitespacesAndNewlines),
            version: info["CFBundleShortVersionString"] as? String ?? "?",
            build: info["CFBundleVersion"] as? String ?? "?",
            device: modelIdentifier(),
            system: UIDevice.current.systemVersion,
            log: AppLog.lines)
    }

    /// "iPhone16,2" (the exact model), not just "iPhone".
    static func modelIdentifier() -> String {
        var u = utsname(); uname(&u)
        return withUnsafeBytes(of: &u.machine) { String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self) }
    }

    /// Where reports go: Info.plist FeedbackEmail (the FEEDBACK_EMAIL build setting; empty = share sheet only).
    static var recipient: String? {
        let s = (Bundle.main.object(forInfoDictionaryKey: "FeedbackEmail") as? String ?? "")
            .trimmingCharacters(in: .whitespaces)
        return s.contains("@") && !s.contains("$(") ? s : nil
    }
}

/// Settings > Feedback / report a bug: two text boxes, an optional screenshot, Send.
struct FeedbackView: View {
    @Environment(\.dismiss) private var dismiss
    @State private var what = ""
    @State private var how = ""
    @State private var pick: PhotosPickerItem?
    @State private var shot: Data?
    @State private var mail: FeedbackReport?
    @State private var share: [Any]?
    @State private var sent = false

    var body: some View {
        NavigationStack {
            Form {
                Section("What went wrong?") {
                    TextField("e.g. it stopped hearing me", text: $what, axis: .vertical).lineLimit(2 ... 6)
                }
                Section("How did it happen?") {
                    TextField("What you did just before", text: $how, axis: .vertical).lineLimit(2 ... 6)
                }
                Section {
                    PhotosPicker(selection: $pick, matching: .screenshots) {
                        Label(shot == nil ? "Add a screenshot (optional)" : "Screenshot added", systemImage: "photo")
                    }
                    if shot != nil { Button("Remove screenshot", role: .destructive) { shot = nil; pick = nil } }
                } footer: {
                    Text("The report adds the app version, your iPhone model, the iOS version and the app's recent "
                        + "activity log. No voice, no messages. You can also take a screenshot and tap Share Beta "
                        + "Feedback in TestFlight.")
                }
                Section {
                    Button("Send report") { send() }.disabled(what.isEmpty && how.isEmpty && shot == nil)
                }
            }
            .navigationTitle("Feedback")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("Cancel") { dismiss() } }
            .onChange(of: pick) { _, item in
                Task { shot = try? await item?.loadTransferable(type: Data.self) }
            }
            .sheet(item: $mail, onDismiss: { if sent { dismiss() } }) { r in
                MailView(report: r, screenshot: shot) { sent = $0 }.ignoresSafeArea()
            }
            .sheet(isPresented: Binding(get: { share != nil }, set: { if !$0 { share = nil } })) {
                ShareSheet(items: share ?? [])
            }
        }
    }

    private func send() {
        let r = FeedbackReport.current(what: what, how: how)
        AppLog.record("feedback sent")
        if FeedbackReport.recipient != nil, MFMailComposeViewController.canSendMail() {
            mail = r
        } else {
            // No Mail account on this phone (or no address built in): share it any way the tester likes.
            var items: [Any] = [r.subject + "\n\n" + r.body]
            if let shot, let img = UIImage(data: shot) { items.append(img) }
            share = items
        }
    }
}

extension FeedbackReport: Identifiable { var id: String { subject + body } }

private struct MailView: UIViewControllerRepresentable {
    let report: FeedbackReport
    let screenshot: Data?
    let done: (Bool) -> Void

    func makeUIViewController(context: Context) -> MFMailComposeViewController {
        let vc = MFMailComposeViewController()
        vc.mailComposeDelegate = context.coordinator
        vc.setToRecipients(FeedbackReport.recipient.map { [$0] } ?? [])
        vc.setSubject(report.subject)
        vc.setMessageBody(report.body, isHTML: false)
        if let screenshot { vc.addAttachmentData(screenshot, mimeType: "image/png", fileName: "screenshot.png") }
        return vc
    }

    func updateUIViewController(_ vc: MFMailComposeViewController, context: Context) {}
    func makeCoordinator() -> Coordinator { Coordinator(done: done) }

    final class Coordinator: NSObject, MFMailComposeViewControllerDelegate {
        let done: (Bool) -> Void
        init(done: @escaping (Bool) -> Void) { self.done = done }
        func mailComposeController(_ c: MFMailComposeViewController, didFinishWith r: MFMailComposeResult, error: Error?) {
            done(r == .sent)
            c.dismiss(animated: true)
        }
    }
}

private struct ShareSheet: UIViewControllerRepresentable {
    let items: [Any]
    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: items, applicationActivities: nil)
    }
    func updateUIViewController(_ vc: UIActivityViewController, context: Context) {}
}
