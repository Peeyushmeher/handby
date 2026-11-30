// The Mac app (O-0172): a menu-bar item with status at a glance, and a window on the existing control panel.
// AppKit + WebKit only (part of macOS): no packages. desktop/mac/build_app.sh compiles it with swiftc, adds the
// generated Naming.swift (from relay/naming.py) and Info.plist, and signs it. UNTESTED ON A MAC until the user's
// Mac runs it: the status rules are checked here through desktop/app.py SUMMARY_CASES on any Mac with swiftc.
//   Handby.app/Contents/MacOS/Handby [--show]       menu-bar item (+ the window with --show, first run, or a click)
//   Handby --summary <status.json|->                print "level|title|detail" for a status reply (tests)
import AppKit
import ServiceManagement
import WebKit

/// Same rules as desktop/windows/HandbyApp.cs and desktop/app.py SUMMARY_CASES (a test runs them).
/// level: ok (sage), idle (grey), attn (coral), off (grey, hollow)
func summary(_ d: [String: Any]?) -> [String] {
    guard let d else { return ["off", "\(Naming.app) is not running", "Click Start \(Naming.app)."] }
    if let e = d["error"] { return ["off", "Can't open \(Naming.app)", "\(e)"] }
    if d["stopped"] as? Bool == true { return ["attn", "Agent stopped", "Resume it from your phone."] }
    if (d["devices"] as? [Any])?.isEmpty ?? true {
        return ["attn", "Pair your iPhone", "Open \(Naming.app) and scan the code."]
    }
    if let net = d["network"] as? [Any], net.count == 2, net[0] as? Bool != true {
        return ["attn", "Phone can't reach this computer", "\(net[1])"]
    }
    if d["connected"] as? Bool == true { return ["ok", "Phone connected", "Ready to talk."] }
    let heard = d["last_heard"] as? String ?? ""
    return ["idle", "Ready", heard.isEmpty ? "Phone away right now." : "Phone away · last heard \(heard)"]
}

func colour(_ level: String) -> NSColor {
    switch level {
    case "ok": return NSColor(srgbRed: 0x5F / 255, green: 0x9E / 255, blue: 0x7C / 255, alpha: 1)  // Pebble.ok
    case "attn": return NSColor(srgbRed: 0xE8 / 255, green: 0x60 / 255, blue: 0x3F / 255, alpha: 1)  // Pebble.accent
    default: return NSColor(srgbRed: 0x9A / 255, green: 0x92 / 255, blue: 0x8A / 255, alpha: 1)  // Pebble.offline
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, NSWindowDelegate {
    let home = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent(".\(Naming.slug)")
    var item: NSStatusItem!
    var window: NSWindow?
    var web: WKWebView?
    let titleItem = NSMenuItem(), detailItem = NSMenuItem()
    lazy var startItem = NSMenuItem(title: "Start \(Naming.app)", action: #selector(startRelay), keyEquivalent: "")
    var level = ""
    var polling = false
    var firstPoll = true
    let show = CommandLine.arguments.contains("--show")

    var port: Int {
        let cfg = (try? Data(contentsOf: home.appendingPathComponent("config.json")))
            .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        return cfg?["speak_port"] as? Int ?? 8787
    }

    var token: String {
        ((try? String(contentsOf: home.appendingPathComponent(".local-token"), encoding: .utf8)) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.setAccessibilityLabel(Naming.app)
        let menu = NSMenu()
        titleItem.isEnabled = false
        detailItem.isEnabled = false
        menu.addItem(titleItem)
        menu.addItem(detailItem)
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Open \(Naming.app)", action: #selector(openMain), keyEquivalent: "o"))
        menu.addItem(NSMenuItem(title: "Pair a phone", action: #selector(openPair), keyEquivalent: ""))
        menu.addItem(startItem)
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Quit (\(Naming.app) keeps running)", action: #selector(quit), keyEquivalent: "q"))
        item.menu = menu
        render(summary(nil))
        // Starts at login: the app's own login item (System Settings > General > Login Items lists it).
        if SMAppService.mainApp.status != .enabled { try? SMAppService.mainApp.register() }
        Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in self?.poll() }
        poll()
        if show { open(section: "") }
    }

    /// Opened again from Finder / Launchpad / Spotlight while running: show the window.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        open(section: "")
        return false
    }

    func poll() {
        guard !polling, let url = URL(string: "http://127.0.0.1:\(port)/setup/status") else { return }
        polling = true
        var req = URLRequest(url: url, timeoutInterval: 20)
        req.setValue(token, forHTTPHeaderField: Naming.tokenHeader)
        URLSession.shared.dataTask(with: req) { [weak self] data, resp, _ in
            var d: [String: Any]?
            if let code = (resp as? HTTPURLResponse)?.statusCode {
                d = code == 200 ? data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
                    : ["error": code == 401 ? "Its key does not match: reinstall \(Naming.app)." : "It answered \(code)."]
            }
            let s = summary(d)
            DispatchQueue.main.async {
                guard let self else { return }
                self.polling = false
                self.render(s)
                // first run: nobody has paired a phone yet, so show the pairing code right away
                if self.firstPoll, s[1] == "Pair your iPhone", self.window == nil { self.open(section: "") }
                self.firstPoll = false
            }
        }.resume()
    }

    func render(_ s: [String]) {
        titleItem.attributedTitle = NSAttributedString(string: s[1], attributes: [.font: NSFont.boldSystemFont(ofSize: 13)])
        detailItem.title = s[2]
        startItem.isHidden = s[0] != "off"
        item.button?.toolTip = "\(Naming.app): \(s[1])"
        guard s[0] != level else { return }
        level = s[0]
        item.button?.image = icon(level)
    }

    /// A mic in the menu bar's own colour, with the status dot (like the dot on the phone's computer chip).
    func icon(_ level: String) -> NSImage {
        let img = NSImage(size: NSSize(width: 20, height: 18), flipped: false) { r in
            if let mic = NSImage(systemSymbolName: "mic.fill", accessibilityDescription: nil)?
                .withSymbolConfiguration(.init(pointSize: 13, weight: .medium)) {
                let m = NSImage(size: mic.size, flipped: false) { mr in
                    mic.draw(in: mr)
                    NSColor.labelColor.set()
                    mr.fill(using: .sourceAtop)
                    return true
                }
                m.draw(in: NSRect(x: 2, y: (r.height - mic.size.height) / 2, width: mic.size.width, height: mic.size.height))
            }
            let dot = NSBezierPath(ovalIn: NSRect(x: r.width - 8, y: 1, width: 7, height: 7))
            colour(level).set()
            if level == "off" { dot.lineWidth = 1.5; dot.stroke() } else { dot.fill() }
            return true
        }
        img.isTemplate = false
        return img
    }

    @objc func openMain() { open(section: "") }
    @objc func openPair() { open(section: "phones") }

    func open(section: String) {
        // The token rides in the fragment: never sent over the network; the page keeps it for this window only.
        let url = URL(string: "http://127.0.0.1:\(port)/setup#t=\(token)" + (section.isEmpty ? "" : "&s=\(section)"))!
        if window == nil {
            let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1000, height: 740),
                             styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
            w.title = Naming.app
            w.minSize = NSSize(width: 520, height: 480)
            w.isReleasedWhenClosed = false
            w.delegate = self
            w.setFrameAutosaveName("\(Naming.app)Window")
            if !w.setFrameUsingName("\(Naming.app)Window") { w.center() }
            let v = WKWebView(frame: w.contentView!.bounds, configuration: WKWebViewConfiguration())
            v.autoresizingMask = [.width, .height]
            v.navigationDelegate = self
            v.uiDelegate = self
            w.contentView = v
            window = w
            web = v
            web?.load(URLRequest(url: url))
        } else if !section.isEmpty || web?.url == nil {
            web?.load(URLRequest(url: url))
        }
        NSApp.setActivationPolicy(.regular)  // in the Dock and Cmd-Tab while the window is open
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func windowWillClose(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)  // back to the menu bar only
    }

    // Links to other sites (TestFlight, Tailscale, Deepgram) open in the browser, not in this window.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let u = action.request.url, u.host != "127.0.0.1", u.scheme != "about" {
            NSWorkspace.shared.open(u)
            return decisionHandler(.cancel)
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, createWebViewWith c: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let u = action.request.url { NSWorkspace.shared.open(u) }  // target="_blank"
        return nil
    }

    // The panel asks before Remove / Uninstall / turning on computer control: WebKit needs these to show them.
    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.addButton(withTitle: "OK")
        a.addButton(withTitle: "Cancel")
        completionHandler(a.runModal() == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.runModal()
        completionHandler()
    }

    // O-0153 (pc_voice): the talk page's mic, and only that: microphone, from this PC's own relay page. Camera and
    // every other origin are denied. UNTESTED ON MAC. macOS still asks once (NSMicrophoneUsageDescription).
    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        let ok = type == .microphone && origin.protocol == "http" && origin.host == "127.0.0.1" && origin.port == port
        decisionHandler(ok ? .grant : .deny)
    }

    @objc func startRelay() {
        // the same command the login item runs
        let p = Process()
        p.executableURL = home.appendingPathComponent("bin").appendingPathComponent(Naming.slug)
        p.arguments = ["up"]
        try? p.run()
    }

    @objc func quit() { NSApp.terminate(nil) }
}

if let i = CommandLine.arguments.firstIndex(of: "--summary"), i + 1 < CommandLine.arguments.count {
    let path = CommandLine.arguments[i + 1]
    let data = path == "-" ? FileHandle.standardInput.readDataToEndOfFile() : (try? Data(contentsOf: URL(fileURLWithPath: path))) ?? Data()
    let d = try? JSONSerialization.jsonObject(with: data, options: .fragmentsAllowed) as? [String: Any]
    print(summary(d).joined(separator: "|"), terminator: "")
    exit(0)
}
let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
