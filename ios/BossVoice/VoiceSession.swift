import ActivityKit
import AVFoundation
import CallKit
import Foundation
import LiveKit
import Network
import UIKit
import UserNotifications

/// One LiveKit room (`boss`), one mic track. Mute = mute the published track; the audio engine keeps
/// running so iOS keeps the app alive in the background (design §4.8).
@MainActor
final class VoiceSession: NSObject, ObservableObject, RoomDelegate, UNUserNotificationCenterDelegate, CXCallObserverDelegate {
    static let shared = VoiceSession()

    @Published private(set) var state: MicState = .idle { didSet { if state != oldValue { AppLog.record("mic \(state)") } } }
    @Published private(set) var lastError: String? {
        didSet { if let lastError { lastFailure = "\(Self.clock.string(from: Date())) \(lastError)"; AppLog.record("error: \(lastError)") } }
    }
    /// Sticky copy of the last error for the footer (lastError clears on success).
    @Published private(set) var lastFailure: String?
    private static let clock: DateFormatter = { let f = DateFormatter(); f.dateFormat = "HH:mm"; return f }()
    nonisolated private static let disconnectedID = "voice-disconnected"
    @Published private(set) var lastUpload: String?
    /// "Talk over other apps" (persisted, default on). Off = relay holds replies while other audio plays.
    @Published var talkOver: Bool = UserDefaults.standard.object(forKey: AudioMix.talkOverKey) as? Bool ?? true {
        didSet { UserDefaults.standard.set(talkOver, forKey: AudioMix.talkOverKey) }
    }

    /// O-0078: the computer holds its speech until Resume ("stop talking until I'm done").
    @Published private(set) var speechPaused = false
    /// Settings (persisted, default on): Lock Screen buttons, and the mic status in the Dynamic Island.
    @Published var showLockControls: Bool = UserDefaults.standard.object(forKey: "showLockControls") as? Bool ?? true {
        didSet { UserDefaults.standard.set(showLockControls, forKey: "showLockControls"); refreshActivity() }
    }
    @Published var showStatus: Bool = UserDefaults.standard.object(forKey: "showStatus") as? Bool ?? true {
        didSet { UserDefaults.standard.set(showStatus, forKey: "showStatus"); refreshActivity() }
    }

    /// O-0108 status cues (label, orb, sound, haptic, Lock Screen) for the conversation.
    @Published private(set) var cues = CueMachine()
    /// Settings › Status sounds (persisted, default on).
    @Published var statusSounds: Bool = UserDefaults.standard.object(forKey: "statusSounds") as? Bool ?? true {
        didSet { UserDefaults.standard.set(statusSounds, forKey: "statusSounds") }
    }
    /// Loudness for the orb; written off the main thread by the speaker delegate.
    nonisolated static let meter = LevelMeter()
    private let cuePlayer = CuePlayer()
    private var cueTicker: Task<Void, Never>?
    private var userSpeaking = false
    private var agentSpeaking = false

    private var sentHold: Bool?
    private var sentHP: Bool?
    private var loggedRoute: String?
    private var holdTask: Task<Void, Never>?

    private let mute = MuteController()
    private let room = Room()
    private var activity: Activity<ListeningAttributes>?
    private var reconnectTask: Task<Void, Never>?
    private var audioRecovery = AudioRecovery()
    /// O-0151: our own setInputMuted calls, so their late echoes are not followed (the mute ping-pong).
    private var echo = MuteEcho()
    /// O-0151: mute and audio-engine changes run one at a time, never overlapping on the SDK.
    private var audioChain: Task<Void, Never>?
    private let callObserver = CXCallObserver()
    /// Restarting audio after a call: the status line says reconnecting meanwhile.
    @Published private(set) var recovering = false
    var shownRoom: RoomLink { recovering ? .down : roomState }

    // Pairing (Task 15): base URL + secret live in the Keychain, set by PairView.
    private let store: SecretStore = KeychainStore()
    @Published private(set) var pairing: Pairing?
    /// Every paired computer (Settings); `pairing` is the active one.
    @Published private(set) var computers: [Pairing] = []
    /// Why the saved pairing can't be read yet; nil = it was read.
    @Published private(set) var storeProblem: OSStatus?
    /// The LiveKit room's own state, for the status line.
    @Published private(set) var roomState: RoomLink = .down { didSet { if roomState != oldValue { AppLog.record("room \(roomState)") } } }
    /// The last thing the computer said (relay text stream on topic `reply`).
    @Published private(set) var lastReply: String?
    @Published private(set) var link: LinkStatus = .ok { didSet { if link != oldValue { AppLog.record("link \(link)") } } }
    /// The relay is paused after Stop until Resume (relay/main.py kill switch).
    @Published private(set) var agentStopped = false
    /// O-0192: which side plays the replies (relay topic `handoff`); reset when the room drops.
    @Published private(set) var handoff = HandoffState()
    /// O-0187: the device id whose computer last said it takes a card (its /token). SEC C1: only a hint; the
    /// decision is cardAllowed() on the pairing, so switching computers can't carry a stale yes over.
    @Published private(set) var phoneCardFor: String?
    var phoneCard: Bool { pairing.map { cardAllowed($0, serverSays: phoneCardFor == $0.deviceID) } ?? false }
    private let pathMonitor = NWPathMonitor()
    /// On Wi-Fi or Ethernet, i.e. could be on the same LAN as the PC.
    private var onLocalLink = true

    override private init() {
        super.init()
        room.add(delegate: self)
        ApprovalCenter.shared.send = { [weak self] data in await self?.sendApproval(data) }
        ApprovalCenter.shared.postKey = { [weak self] signer in await self?.postKey(signer) }
        ApprovalCenter.shared.postValue = { [weak self] body in
            guard let self else { return "Not connected to the computer." }
            return await self.postValue(body)
        }
        ApprovalCenter.shared.getProfile = { [weak self] in await self?.getProfile() }
        reloadPairings()
        link = initialLink(store)
        pathMonitor.pathUpdateHandler = { path in
            let local = path.status == .satisfied
                && (path.usesInterfaceType(.wifi) || path.usesInterfaceType(.wiredEthernet))
            Task { @MainActor in VoiceSession.shared.onLocalLink = local }
        }
        pathMonitor.start(queue: DispatchQueue(label: "path"))

        // Only read by the SDK's automatic session config, which is off below: AudioMix.options carries
        // .defaultToSpeaker itself (iOS applies it only with no headset connected, so headsets still win).
        AudioManager.shared.isSpeakerOutputPreferred = true
        AudioManager.shared.audioSession.isAutomaticDeactivationEnabled = false
        // We own the session (AudioMix): .default mode, mixed with other apps, no HFP.
        AudioManager.shared.audioSession.isAutomaticConfigurationEnabled = false
        // O-0373: no Apple voice processing (it thins and ducks other audio); WebRTC's software echo
        // cancellation takes over. Must run before any connect.
        do { try AudioManager.shared.setPlatformVoiceProcessingAllowed(false) }
        catch { AppLog.record("voice processing still on: \(error.localizedDescription)") }
        // inputMixer: muting zeroes the input but leaves the engine + session running.
        try? AudioManager.shared.set(microphoneMuteMode: .inputMixer)

        // O-0076: a phone call (or Siri, an alarm) kills the audio; recover on whichever signal comes.
        Self.observe(AVAudioSession.interruptionNotification) { note in
            let type = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt
            return type == AVAudioSession.InterruptionType.began.rawValue ? .interruptionBegan : .interruptionEnded
        }
        Self.observe(AVAudioSession.routeChangeNotification) { _ in .routeChanged }
        Self.observe(AVAudioSession.mediaServicesWereResetNotification) { _ in .mediaServicesReset }
        Self.observe(UIApplication.willEnterForegroundNotification) { _ in .foreground }
        callObserver.setDelegate(self, queue: .main)

        // O-0118 AirPods press-to-mute (iOS 17+). Observing this notification opts the app in; iOS then mutes the
        // uplink and plays its own tone on a stem press, and tells us so we follow (state, cue, Live Activity, LiveKit).
        _ = NotificationCenter.default.addObserver(forName: AVAudioApplication.inputMuteStateChangeNotification,
                                                   object: nil, queue: .main) { note in
            guard let muted = note.userInfo?[AVAudioApplication.muteStateKey] as? Bool else { return }
            Task { @MainActor in await VoiceSession.shared.systemMute(muted) }
        }

        // `show`: files from the boss. Handlers live on the Room, so they survive reconnects.
        UNUserNotificationCenter.current().delegate = self
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
        Task { [room, weak self] in
            do {
                try await room.registerByteStreamHandler(for: "show") { reader, sender in
                    guard fromRelay(sender.stringValue) else { return }  // O-0138 S4: only the computer
                    await VoiceSession.receiveShow(reader)
                }
            } catch {
                self?.lastError = "show: \(error.localizedDescription)"
            }
            // ponytail: shows only the latest reply; the relay sends it with send_text(topic="reply").
            try? await room.registerTextStreamHandler(for: "reply") { reader, sender in
                guard fromRelay(sender.stringValue) else { return }  // O-0138 S4: only the computer
                let text = try await reader.readAll()
                await MainActor.run {
                    let session = VoiceSession.shared
                    session.lastReply = text
                    session.cue(.replyText) // the same words are about to be spoken
                }
            }
        }

        // A relaunch starts idle; drop any activity left over from a killed process.
        endActivities(except: nil)

        // Started before the first unlock: read what was locked once it opens. Never connects by itself.
        for name in [UIApplication.didBecomeActiveNotification, UIApplication.protectedDataDidBecomeAvailableNotification] {
            _ = NotificationCenter.default.addObserver(forName: name, object: nil, queue: .main) { _ in
                Task { @MainActor in await VoiceSession.shared.phoneReady() }
            }
        }
    }

    // MARK: - Action Button

    func toggle() async {
        let previous = state
        state = mute.toggle()
        lastError = nil

        if previous == .idle {
            if pairing == nil { reloadPairings() }  // started before the first unlock
            guard pairing != nil else {
                mute.state = .idle
                state = .idle
                if storeProblem == nil { link = .needsPairing }
                return
            }
            await begin()
            return
        }

        await applyMute()
    }

    private func begin() async {
        cue(.started)
        startActivity()
        startHoldWatch()
        do { try await connect() } catch {
            await failed(error)
            scheduleReconnect()
        }
    }

    /// The phone was unlocked or the app was opened: read what was locked. One press then connects.
    func phoneReady() async {
        if pairing == nil {
            reloadPairings()
            if pairing != nil { link = .ok }
        }
        let hadKey = ApprovalCenter.shared.signer != nil
        ApprovalCenter.shared.loadSigner()
        if !hadKey, ApprovalCenter.shared.signer != nil, roomState == .up { await ApprovalCenter.shared.connected() }
    }

    /// O-0118 Siri: start voice or unmute, never mute.
    func start() async {
        if startNeedsToggle(state) { await toggle() }
    }

    /// O-0118 AirPods stem press (iOS already muted the uplink and played its tone).
    private func systemMute(_ muted: Bool) async {
        if echo.isEcho(muted) {  // O-0151: our own set coming back late: following it flipped the state
            AppLog.record("system mute \(muted): ignored, our own echo")
            return
        }
        if recovering {  // O-0151: the engine is restarting/failed: this mute change isn't his
            AppLog.record("system mute \(muted): ignored during audio recovery")
            return
        }
        guard let next = followSystemMute(muted, state: state, recovering: recovering) else { return }
        mute.state = next
        state = next
        await applyMute()
    }

    private func applyMute() async {
        cue(.muted(state == .muted))
        updateActivity()
        AppLog.record("mic -> \(state)")
        await serially { [self] in
            // Keep iOS's app-level mute in step, so the next stem press goes the right way.
            setSystemMute(state == .muted)
            do {
                try await room.localParticipant.setMicrophone(enabled: state == .listening) // the state NOW
            } catch {
                lastError = plainMessage(error, pcName: pairing?.pcName ?? "your computer")
            }
        }
    }

    /// O-0151: only when it changes (no tone, no echo); remembered so its echo is ignored.
    private func setSystemMute(_ muted: Bool) {
        guard AVAudioApplication.shared.isInputMuted != muted else { return }
        echo.didSet(muted)
        try? AVAudioApplication.shared.setInputMuted(muted)
    }

    /// O-0151: run `op` after every earlier mute/audio change has finished.
    private func serially<T: Sendable>(_ op: @escaping @MainActor () async -> T) async -> T {
        let previous = audioChain
        let task = Task { @MainActor in
            _ = await previous?.value
            return await op()
        }
        audioChain = Task { @MainActor in _ = await task.value }
        return await task.value
    }

    // MARK: - Connection

    /// Fresh token every attempt: GET <base>/token with the Bearer secret (pinned cert on LAN).
    private func connect() async throws {
        guard let p = pairing else { throw PairingError.unauthorized }
        let http = PinnedTrust.session(certSHA256: p.certSHA256)
        defer { if http !== URLSession.shared { http.finishTasksAndInvalidate() } }
        let out: (Data, URLResponse)
        do { out = try await http.data(for: tokenRequest(p)) } catch { throw PinnedTrust.explain(error, http) }
        let (data, resp) = out
        let token = try readTokenResponse(status: (resp as? HTTPURLResponse)?.statusCode ?? 0, data: data)
        phoneCardFor = token.phone_card == true ? p.deviceID : nil
        // O-0373: iOS refuses to record during a call. Join anyway, silent; the call ending restarts the audio.
        let duringCall = callObserver.calls.contains { !$0.hasEnded }
        audioRecovery.onCall = duringCall
        if duringCall {
            try? AudioMix.configureSession()
            audioRecovery.interrupted = true
        } else {
            try AudioMix.configureSession()
        }
        try await room.connect(url: token.serverUrl, token: token.participantToken)
        sentHold = nil // a new connection has no attributes yet
        sentHP = nil
        setSystemMute(state == .muted)
        await applyPause() // before any mic audio; also clears a stale pause in the relay
        if duringCall {
            try? await room.localParticipant.setMicrophone(enabled: state == .listening)
        } else {
            try await room.localParticipant.setMicrophone(enabled: state == .listening)
        }
        link = .ok
        UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: [Self.disconnectedID])
        // The call ended while we were connecting, or a failed restart is still pending: nothing else may retry it.
        if audioRecovery.interrupted, !audioRecovery.onCall { await audioEvent(.foreground) }
    }

    /// Turn a connect error into words. A 401 keeps the pairing and goes idle: no retry storm.
    private func failed(_ error: Error) async {
        let mode = pairing?.mode ?? .tailscale
        var denied = false
        if mode == .lan, onLocalLink, let url = pairing?.baseURL,
           classifyFailure(error, mode: mode, onLocalLink: true, localNetworkDenied: false) == .pcNotAnswering {
            denied = await Self.localNetworkDenied(url)
        }
        let name = pairing?.pcName ?? "your computer"
        guard let status = classifyFailure(error, mode: mode, onLocalLink: onLocalLink, localNetworkDenied: denied) else {
            lastError = plainMessage(error, pcName: name)
            lastFailure = (lastFailure ?? "") + " \(errorCodes(error))" // codes stay in the footer only
            return
        }
        link = status
        lastError = status.message(pcName: name)
        if status == .needsPairing || status == .pinMismatch {  // retrying can't fix either: stop, say pair again
            await goIdle()
            reloadPairings()
        }
    }

    /// iOS has no "is Local Network allowed?" call; a denied app's connection reports it as the path's reason.
    /// ponytail: polls a throwaway TCP connection for 2 s.
    private nonisolated static func localNetworkDenied(_ url: URL) async -> Bool {
        guard let host = url.host, let port = NWEndpoint.Port(rawValue: UInt16(exactly: url.port ?? 443) ?? 0) else { return false }
        let c = NWConnection(host: NWEndpoint.Host(host), port: port, using: .tcp)
        c.start(queue: DispatchQueue(label: "lan-probe"))
        defer { c.cancel() }
        for _ in 0 ..< 20 {
            if c.currentPath?.unsatisfiedReason == .localNetworkDenied { return true }
            if case .ready = c.state { return false }
            try? await Task.sleep(for: .milliseconds(100))
        }
        return false
    }

    private func goIdle() async {
        reconnectTask?.cancel()
        reconnectTask = nil
        mute.state = .idle
        state = .idle
        cueTicker?.cancel()
        cueTicker = nil
        cue(.stopped)
        agentStopped = false
        speechPaused = false
        audioRecovery.interrupted = false
        setSystemMute(false)
        await room.disconnect()
        endActivities(except: nil)
        activity = nil
    }

    // MARK: - Pairing (PairView, Settings)

    /// Scanned, pasted, or tapped link -> POST /pair -> Keychain. Returns an error message, nil on success.
    func pair(link raw: String) async -> String? {
        guard let q = parsePairURL(raw) else {
            return "That isn't a pairing code. On your computer, run \(pairCommand) and scan the code it shows."
        }
        do { _ = try store.loadBook() } catch is KeychainError {
            return "This phone can't open its saved pairings yet. Unlock it, then scan again."
        } catch {}  // a damaged book: the new pairing overwrites it
        guard let request = pairingRequest(q, deviceName: UIDevice.current.name, approvals: ApprovalCenter.shared)
        else { return "Unlock this phone, then scan again." }
        let http = PinnedTrust.session(certSHA256: q.certSHA256)
        defer { if http !== URLSession.shared { http.finishTasksAndInvalidate() } }
        do {
            let out: (Data, URLResponse)
            do {
                out = try await http.data(for: request)
            } catch { throw PinnedTrust.explain(error, http) }
            let (data, resp) = out
            let p = try readPairResponse(q, status: (resp as? HTTPURLResponse)?.statusCode ?? 0, data: data)
            if state != .idle { await goIdle() } // a new computer: drop the call to the old one
            try store.save(p)
            reloadPairings()
            link = .ok
            lastError = nil
            return nil
        } catch PairingError.http(401) {
            return "That code was already used or has expired. Run \(pairCommand) again and scan the new code."
        } catch PairingError.http(429) {
            return "Too many tries. Wait a minute, then scan again."
        } catch {
            let status = classifyFailure(error, mode: q.mode, onLocalLink: onLocalLink, localNetworkDenied: false)
            if status == .pinMismatch {  // a new scan: the code on screen is older than the computer's security code
                return "That code is old. On \(q.pcName), run \(pairCommand) again and scan the new code."
            }
            return status?.message(pcName: q.pcName) ?? plainMessage(error, pcName: q.pcName) + " \(errorCodes(error))"
        }
    }

    /// Forgets one computer on this phone first (never waits on it), then tells it to drop this phone.
    /// Hang up first, so the computer's "phone removed" isn't spoken into the call.
    func remove(_ deviceID: String) async {
        guard let p = computers.first(where: { $0.deviceID == deviceID }) else { return }
        if deviceID == pairing?.deviceID { await goIdle() }
        do { try store.forget(deviceID) } catch {
            lastError = Self.pairingsNotSaved
            return
        }
        reloadPairings()
        link = initialLink(store)
        lastError = nil
        let status = await bearerStatus(p, forgetRequest(p))  // pinned, 8 s; the secret now lives only in `p`
        if readForgetStatus(status) == .notTold {
            lastError = "Removed \(p.pcName) from this phone, but it didn't answer, so it may still list this phone. "
                + "On it, run \"\(appSlug) devices\" and \"\(appSlug) admin revoke <id>\"."
        }
    }

    /// Talk to another paired computer from now on.
    func switchTo(_ deviceID: String) async {
        guard deviceID != pairing?.deviceID else { return }
        await goIdle()
        do {
            var b = try store.loadBook()
            b.select(deviceID)
            try store.saveBook(b)
        } catch {
            lastError = Self.pairingsNotSaved
            return
        }
        reloadPairings()
        lastError = nil
        lastReply = nil
        link = .ok
    }

    private static let pairingsNotSaved = "Couldn't change the saved pairings. Unlock the phone and try again."

    private func reloadPairings() {
        do {
            let b = try store.loadBook()
            computers = b.computers
            pairing = b.active
            storeProblem = nil
        } catch let e as KeychainError {  // keep what is in memory; phoneReady() tries again
            storeProblem = e.status
            AppLog.record("pairing not readable: \(e.status)")
        } catch {
            storeProblem = nil
            lastError = "The pairing saved on this phone is damaged. Pair again."
        }
    }

    /// The command the user types on the computer; the CLI is the app name in lower case.
    var pairCommand: String { "\"\(appSlug) pair\"" }

    // MARK: - Voice picker (O-0146)

    @Published var voiceID: String = UserDefaults.standard.string(forKey: "voice") ?? "heart"

    /// Preview plays a snippet in that voice; otherwise the computer switches to it (and says so in it).
    func pickVoice(_ id: String, preview: Bool) async {
        guard room.connectionState == .connected else { lastError = "Start voice first to hear the voices"; return }
        let p = voicePacket(id, preview: preview)
        do {
            try await room.localParticipant.publish(data: p.data, options: DataPublishOptions(
                destinationIdentities: [Participant.Identity(from: p.destination)], topic: p.topic, reliable: p.reliable))
            if !preview { voiceID = id; UserDefaults.standard.set(id, forKey: "voice") }
        } catch {
            lastError = "voice: \(error.localizedDescription)"
        }
    }

    // MARK: - Teach it once (O-0145)

    /// nil = "I'm done". The status line then says "Recording: <task>" until it stops.
    func teach(_ name: String?) async {
        guard room.connectionState == .connected else { lastError = "Start voice first"; return }
        let trimmed = name?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let trimmed, trimmed.isEmpty { return }
        let p = learnPacket(trimmed)
        do {
            try await room.localParticipant.publish(data: p.data, options: DataPublishOptions(
                destinationIdentities: [Participant.Identity(from: p.destination)], topic: p.topic, reliable: p.reliable))
        } catch {
            lastError = "teach: \(error.localizedDescription)"
        }
    }

    // MARK: - Approvals (O-0139): topic `approval`, to the relay only

    func sendApproval(_ data: Data) async {
        do {
            try await room.localParticipant.publish(data: data, options: DataPublishOptions(
                destinationIdentities: [Participant.Identity(from: "relay")], topic: ApprovalCenter.topic, reliable: true))
        } catch {
            lastError = "approval: \(error.localizedDescription)"
        }
    }

    // MARK: - Stop / Resume (relay kill switch)

    /// P6: first POST /stop or /resume to the computer's safety helper with this phone's secret (works even with
    /// the relay down, and the relay can't fake or block it), then the data message for computers without a helper.
    func sendControl(_ cmd: ControlCommand) async {
        var sent = false
        if let p = pairing, await bearerStatus(p, controlRequest(p, cmd)) == 200 {
            sent = true
            AppLog.record("control \(cmd.rawValue) via helper")
        }
        if room.connectionState == .connected {
            let packet = controlPacket(cmd)
            do {
                try await room.localParticipant.publish(data: packet.data, options: DataPublishOptions(
                    destinationIdentities: [Participant.Identity(from: packet.destination)], topic: packet.topic,
                    reliable: packet.reliable))
                sent = true
            } catch {
                if !sent { lastError = "\(cmd.rawValue): \(error.localizedDescription)" }
            }
        } else if !sent {
            lastError = "Start voice first"
        }
        if sent { agentStopped = cmd == .stop }
    }

    // MARK: - pc-voice switch (O-0192)

    /// Relay topic `handoff`. Edit 2: the computer live mutes the phone; the phone live never unmutes it.
    private func handleHandoff(_ h: HandoffState) async {
        let wasPC = handoff.live == .pc
        handoff = h
        if let next = handoffMute(h, state: state) {
            mute.state = next
            state = next
            await applyMute()  // also redraws the Live Activity
        } else if wasPC != (h.live == .pc) {
            updateActivity()
        }
    }

    /// "Use computer" / "Use phone", and accepting a suggestion (same path, via suggest).
    /// To the phone: unmute first, then the action (the relay then hears the unmuted track: edit 1).
    func handOff(to side: HandoffSide, viaSuggest: Bool = false) async {
        guard room.connectionState == .connected else { lastError = "Start voice first"; return }
        if side == .phone, state == .muted {
            mute.state = .listening
            state = .listening
            await applyMute()
        }
        await publishControl(handoffPacket(to: side, viaSuggest: viaSuggest), what: "switch")
    }

    func dismissSuggestion() async {
        handoff.suggest = nil
        await publishControl(suggestDismissPacket(), what: "dismiss")
    }

    private func publishControl(_ p: ControlPacket, what: String) async {
        do {
            try await room.localParticipant.publish(data: p.data, options: DataPublishOptions(
                destinationIdentities: [Participant.Identity(from: p.destination)], topic: p.topic, reliable: p.reliable))
        } catch {
            lastError = "\(what): \(error.localizedDescription)"
        }
    }

    /// P6: POST /key with the active pairing (ApprovalCenter.connected).
    /// O-0187: POST /card_nonce, then /card with the body built around the nonce. Both go straight to the safety
    /// helper over the pinned HTTPS; only for a pinned (same-Wi-Fi) pairing. The body is never logged.
    func sendCard(_ body: (String) -> [String: Any]) async -> Result<String, CardSendError> {
        guard let p = pairing, cardAllowed(p, serverSays: true) else {  // SEC C1: the phone's own record decides
            return .failure(CardSendError(message: "Only for a computer paired at the computer with `handby admin pair` "
                                          + "(same Wi-Fi, safety helper installed)."))
        }
        let http = PinnedTrust.session(certSHA256: p.certSHA256)
        defer { http.finishTasksAndInvalidate() }
        func post(_ path: String, _ b: [String: Any]) async -> (Int, [String: Any]) {
            var r = bearerPost(p, path, body: b)
            r.timeoutInterval = 10
            guard let out = try? await http.data(for: r) else { return (0, [:]) }
            let json = (try? JSONSerialization.jsonObject(with: out.0)) as? [String: Any] ?? [:]
            return ((out.1 as? HTTPURLResponse)?.statusCode ?? 0, json)
        }
        let (s1, n) = await post("card_nonce", [:])
        guard s1 == 200, let nonce = n["nonce"] as? String else {
            return .failure(CardSendError(message: n["error"] as? String ?? "The computer didn't answer."))
        }
        let (s2, out) = await post("card", body(nonce))
        if s2 == 200, let last4 = out["last4"] as? String { return .success(last4) }
        return .failure(CardSendError(message: out["error"] as? String ?? "The computer didn't answer."))
    }

    /// PLAN-pay2: one pinned bearer POST to the safety helper (same gate as the card). Never logs the body.
    private func helperPost(_ path: String, _ body: [String: Any]) async -> (Int, [String: Any])? {
        guard let p = pairing, cardAllowed(p, serverSays: true) else { return nil }
        let http = PinnedTrust.session(certSHA256: p.certSHA256)
        defer { http.finishTasksAndInvalidate() }
        var r = bearerPost(p, path, body: body)
        r.timeoutInterval = 10
        guard let out = try? await http.data(for: r) else { return (0, [:]) }
        let json = (try? JSONSerialization.jsonObject(with: out.0)) as? [String: Any] ?? [:]
        return ((out.1 as? HTTPURLResponse)?.statusCode ?? 0, json)
    }

    /// POST /value {id, key_id, sig, value, save}: nil when the computer took it, else the error to show.
    func postValue(_ body: [String: Any]) async -> String? {
        guard let (s, out) = await helperPost("value", body) else {
            return "Only for a computer paired with `handby admin pair` (same Wi-Fi, safety helper installed)."
        }
        return s == 200 ? nil : (out["error"] as? String ?? "The computer didn't answer.")
    }

    /// POST /profile: the saved address / email, or nil.
    func getProfile() async -> [String: Any]? {
        guard let (s, out) = await helperPost("profile", [:]), s == 200 else { return nil }
        return out
    }

    func postKey(_ signer: ApprovalSigner) async -> Int? {
        guard let p = pairing else { return nil }
        return await bearerStatus(p, keyRequest(p, signer: signer))
    }

    /// The HTTP status of one pinned bearer POST, or nil if the computer didn't answer.
    private func bearerStatus(_ p: Pairing, _ req: URLRequest) async -> Int? {
        let http = PinnedTrust.session(certSHA256: p.certSHA256)
        defer { if http !== URLSession.shared { http.finishTasksAndInvalidate() } }
        var r = req
        r.timeoutInterval = 8
        guard let out = try? await http.data(for: r) else { return nil }
        return (out.1 as? HTTPURLResponse)?.statusCode
    }

    private func scheduleReconnect(immediate: Bool = false) {
        guard reconnectTask == nil, state != .idle else { return }
        reconnectTask = Task {
            var attempt = 0
            while state != .idle, !Task.isCancelled {
                try? await Task.sleep(for: .seconds(reconnectDelay(attempt: attempt, immediate: immediate)))
                guard !Task.isCancelled else { break }
                do {
                    try await connect()
                    lastError = nil
                    break
                } catch {
                    await failed(error)
                    attempt += 1
                }
            }
            if !Task.isCancelled { reconnectTask = nil } // a cancelled loop was replaced; don't clear the new one
        }
    }

    /// He tapped "Voice disconnected": drop the backoff wait and try now.
    private func reconnectNow() {
        guard state != .idle else { return }
        if room.connectionState == .connected { // connected, but a restart failed: the tap retries it
            if audioRecovery.interrupted { Task { await audioEvent(.foreground) } }
            return
        }
        reconnectTask?.cancel()
        reconnectTask = nil
        scheduleReconnect(immediate: true)
    }

    /// The SDK already retries short network blips itself; this fires once it gives up.
    /// iOS may suspend us in the background now (no live audio), so tell him (O-0015).
    nonisolated func room(_: Room, didUpdateConnectionState connectionState: ConnectionState, from _: ConnectionState) {
        let rl: RoomLink = connectionState == .connected ? .up : connectionState == .connecting ? .connecting : .down
        Task { @MainActor in
            let session = VoiceSession.shared
            session.roomState = rl
            if rl == .up { Task { await ApprovalCenter.shared.connected() } }
            if rl != .up { session.userSpeaking = false; session.agentSpeaking = false }
            // Edit 3: dropped = phone live, computer not ready. Not on .connecting: an SDK resume may get no fresh packet.
            if rl == .down, session.handoff != HandoffState() { session.handoff = HandoffState(); session.updateActivity() }
            session.cue(.room(rl))
            // The pause or resume is skipped while the SDK reconnects itself: send the current one again.
            if rl == .up { await session.applyPause() }
        }
    }

    // MARK: - Status cues (O-0108)

    /// LiveKit's active speakers: the phone (us) and the relay. Also feeds the orb's loudness.
    nonisolated func room(_: Room, didUpdateSpeakingParticipants participants: [Participant]) {
        let me = participants.first { $0 is LocalParticipant }
        let agent = participants.filter { $0 is RemoteParticipant }.map(\.audioLevel).max()
        Self.meter.set(user: me?.audioLevel ?? 0, agent: agent ?? 0)
        let user = me != nil, talking = agent != nil
        Task { @MainActor in VoiceSession.shared.speakers(user: user, agent: talking) }
    }

    /// Relay data topic `status` (proposed for relay/; until it exists the app guesses from the speakers).
    nonisolated func room(_: Room, participant: RemoteParticipant?, didReceiveData data: Data, forTopic topic: String,
                          encryptionType _: EncryptionType) {
        // O-0138 S4: approval cards, status and files come only from the computer's relay, never another participant
        guard fromRelay(participant?.identity?.stringValue) else { return }
        if topic == ApprovalCenter.topic {
            Task { @MainActor in ApprovalCenter.shared.handle(data) }
            return
        }
        if topic == "handoff" {  // O-0192; garbled = ignored
            guard let h = HandoffState(json: data) else { return }
            Task { @MainActor in await VoiceSession.shared.handleHandoff(h) }
            return
        }
        guard topic == "status", let status = RelayStatus(json: data) else { return }
        Task { @MainActor in VoiceSession.shared.cue(.relay(status)) }
    }

    private func speakers(user: Bool, agent: Bool) {
        if user != userSpeaking { userSpeaking = user; cue(.userSpeaking(user)) }
        if agent != agentSpeaking { agentSpeaking = agent; cue(.agentSpeaking(agent)) }
    }

    /// One place every cue event goes through: state, sound, Lock Screen.
    private func cue(_ event: CueEvent) {
        let before = cues.cue
        // O-0373: only "ready" may sound over other apps' audio.
        if let sound = cues.handle(event, at: Date()), statusSounds,
           sound == .ready || !AVAudioSession.sharedInstance().isOtherAudioPlaying { cuePlayer.play(sound) }
        if cues.cue != before { updateActivity() }
        if event == .started, cueTicker == nil {
            cueTicker = Task { [weak self] in
                while !Task.isCancelled {
                    try? await Task.sleep(for: .milliseconds(500))
                    guard !Task.isCancelled, let self else { return }
                    self.cue(.tick)
                }
            }
        }
    }

    nonisolated func room(_: Room, didDisconnectWithError error: LiveKitError?) {
        Task { @MainActor in
            let session = VoiceSession.shared
            guard session.state != .idle else { return }
            if error != nil {
                session.lastError = "Lost the connection to \(session.pairing?.pcName ?? "your computer"). Trying again…"
            }
            await session.notifyDisconnected()
            session.scheduleReconnect()
        }
    }

    private func notifyDisconnected() async {
        let content = UNMutableNotificationContent()
        content.title = "Voice disconnected - tap to reconnect"
        content.sound = .default
        try? await UNUserNotificationCenter.current().add(
            UNNotificationRequest(identifier: Self.disconnectedID, content: content, trigger: nil))
    }

    /// O-0137: not the `async` variant. Its Swift thunk calls UIKit's completion handler on a background thread
    /// after the body returns, UIKit asserts "main thread only" and the app aborts (3/3 BossVoice crash reports,
    /// builds 14-15: tapping a notification). Completion handler, called on the main thread, after the work.
    nonisolated func userNotificationCenter(
        _: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let reconnect = Self.reconnectsOnTap(response.notification.request.identifier)
        DispatchQueue.main.async {
            if reconnect { MainActor.assumeIsolated { VoiceSession.shared.reconnectNow() } }
            completionHandler()
        }
    }

    nonisolated static func reconnectsOnTap(_ id: String) -> Bool { id == disconnectedID }

    // MARK: - Pause speaking (O-0078)

    /// Lock Screen / Shortcut / Control Center / app button. Works before voice is on too: sent on connect.
    func togglePause() async {
        speechPaused.toggle()
        updateActivity()
        await applyPause()
    }

    /// Tell the relay (topic `control`, {"action": "pause"|"resume"}) and stop/restart what is playing now.
    private func applyPause() async {
        guard room.connectionState == .connected else { return }
        let hold = speechPaused || audioRecovery.held // O-0373: a call or interruption pauses too
        let p = speechPacket(paused: hold, why: audioRecovery.onCall ? "call" : nil)
        do {
            try await room.localParticipant.publish(data: p.data, options: DataPublishOptions(
                destinationIdentities: [Participant.Identity(from: p.destination)], topic: p.topic, reliable: p.reliable))
        } catch {
            lastError = "pause: \(error.localizedDescription)"
        }
        // Current playback: the server stops sending the computer's audio while paused.
        for participant in room.remoteParticipants.values {
            for case let pub as RemoteTrackPublication in participant.audioTracks {
                try? await pub.set(enabled: !hold)
            }
        }
    }

    // MARK: - Interruptions (call, Siri, alarm) - O-0076

    private static func observe(_ name: Notification.Name, _ event: @escaping (Notification) -> AudioEvent?) {
        _ = NotificationCenter.default.addObserver(forName: name, object: nil, queue: .main) { note in
            guard let e = event(note) else { return }
            Task { @MainActor in await VoiceSession.shared.audioEvent(e) }
        }
    }

    /// CallKit sees a call ring and end even when iOS sends no interruption notification.
    nonisolated func callObserver(_ o: CXCallObserver, callChanged _: CXCall) {
        let busy = o.calls.contains { !$0.hasEnded } // ringing, active, on hold, second call
        Task { @MainActor in
            let s = VoiceSession.shared
            guard busy != s.audioRecovery.onCall else { return }
            await s.audioEvent(busy ? .callBegan : .callEnded)
        }
    }

    private func audioEvent(_ event: AudioEvent) async {
        if event == .foreground, audioRecovery.onCall, !callObserver.calls.contains(where: { !$0.hasEnded }) { await audioEvent(.callEnded); return }
        // `onCall` too: an interruption that beats the call event must still send why "call".
        let was = (audioRecovery.held, audioRecovery.onCall)
        let action = audioRecovery.handle(event, mic: state, room: roomState)
        if action != .none {
            if await restartAudio() {
                UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: [Self.disconnectedID])
            } else {
                audioRecovery.interrupted = true // retry on the next signal
                if !audioRecovery.onCall { await notifyDisconnected() }
            }
            if action == .reconnect { reconnectNow() }
        }
        AppLog.record("audio \(event) -> \(action), held \(audioRecovery.held)")
        if was != (audioRecovery.held, audioRecovery.onCall) { await applyPause() }
    }

    /// Reactivate our session, bounce the SDK's audio engine (it stopped during the call), restore the mic.
    private func restartAudio() async -> Bool {
        await serially { [self] in await restartAudioNow() }
    }

    private func restartAudioNow() async -> Bool {
        recovering = true
        defer { recovering = false }
        // O-0151: -3001 while the route/session settles: try again (still inside `serially`), then re-sync the mute
        for (attempt, wait) in ([0] + engineRetryDelays).enumerated() {
            if wait > 0 { try? await Task.sleep(nanoseconds: UInt64(wait * 1_000_000_000)) }
            do {
                try AudioMix.configureSession()
                try AudioManager.shared.setEngineAvailability(.none)
                try AudioManager.shared.setEngineAvailability(.default)
                if room.connectionState == .connected {
                    try await room.localParticipant.setMicrophone(enabled: state == .listening)
                }
                setSystemMute(state == .muted)  // iOS may have muted the input during the failure: back to OUR state
                AppLog.record("audio restarted (try \(attempt + 1))")
                return true
            } catch {
                AppLog.record("audio restart failed (try \(attempt + 1)): \(error.localizedDescription)")
            }
        }
        return false
    }

    // MARK: - Upload (phone -> boss photos)

    /// Sends a photo/screenshot to the relay as JPEG; the boss gets `[voice] [image: <path>] <caption>`.
    func sendPhoto(_ data: Data, caption: String) async -> Bool {
        guard let jpg = Upload.jpeg(data) else { lastUpload = "Not an image"; return false }
        return await upload(jpg, name: "photo.jpg", mime: "image/jpeg", attributes: ["caption": caption])
    }

    /// Typed/pasted text (links, site names); the boss gets `[voice] [text] <text>`.
    func sendText(_ text: String) async -> Bool {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return false }
        return await upload(Data(text.utf8), name: "text.txt", mime: "text/plain", attributes: ["kind": "text"])
    }

    /// Any file (Files picker or "Open in BossVoice"); the boss gets `[voice] [file: <path>] <caption>`.
    func sendFile(_ url: URL, caption: String) async -> Bool {
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        let size = (try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
        guard size <= Upload.maxBytes else { lastUpload = "Too big (max 100 MB)"; return false }
        guard let data = try? Data(contentsOf: url) else { lastUpload = "Can't read file"; return false }
        return await upload(data, name: url.lastPathComponent, mime: Upload.mime(for: url),
                            attributes: ["caption": caption])
    }

    private func upload(_ data: Data, name: String, mime: String, attributes: [String: String]) async -> Bool {
        guard state != .idle else { lastUpload = "Start voice first"; return false }
        lastUpload = "Sending…"
        do {
            _ = try await room.localParticipant.sendBytes(data, options: StreamByteOptions(
                topic: Upload.topic, attributes: attributes,
                destinationIdentities: [Participant.Identity(from: "relay")],
                mimeType: mime, name: name, compress: false))
            lastUpload = "Sent"
            return true
        } catch {
            lastUpload = "Send failed: \(error.localizedDescription)"
            return false
        }
    }

    // MARK: - Show (boss -> phone files)

    private nonisolated static func receiveShow(_ reader: ByteStreamReader) async {
        do {
            let dir = await ShowInbox.shared.dir
            let url = try await reader.writeToFile(in: dir)
            let id = url.lastPathComponent
            let caption = reader.info.attributes["caption"] ?? ""
            await ShowInbox.shared.add(id: id, caption: caption)
            let content = UNMutableNotificationContent()
            content.title = "From Boss"
            content.body = caption.isEmpty ? id : caption
            content.sound = .default
            try? await UNUserNotificationCenter.current()
                .add(UNNotificationRequest(identifier: id, content: content, trigger: nil))
        } catch {
            await MainActor.run { VoiceSession.shared.lastError = "show: \(error.localizedDescription)" }
        }
    }

    /// Ping also while the app is open.
    /// O-0137: completion-handler variant here too (same background-thread thunk as didReceive).
    nonisolated func userNotificationCenter(
        _: UNUserNotificationCenter, willPresent _: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound, .list])
    }

    // MARK: - Live Activity

    /// Debug footer: which build is installed and how many of our activities iOS holds.
    /// ponytail: not @Published; refreshes whenever the view re-renders (any state change).
    var diagnostics: String {
        Self.diagnosticsLine(
            build: Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "?",
            states: Activity<ListeningAttributes>.activities.map { "\($0.activityState)" },
            lastFailure: lastFailure)
            + (sentHold == true ? " · replies held" : "")
    }

    // MARK: - Phone attributes: `hold` (talk-over OFF and another app plays audio), `hp` (headphones)

    /// ponytail: 2 s poll; isOtherAudioPlaying is readable in the background, the change
    /// notification (silenceSecondaryAudioHint) is foreground-only.
    private func startHoldWatch() {
        guard holdTask == nil else { return }
        holdTask = Task {
            while !Task.isCancelled {
                let hold = AudioMix.shouldHold(
                    talkOver: talkOver, otherAudioPlaying: AVAudioSession.sharedInstance().isOtherAudioPlaying)
                let route = AVAudioSession.sharedInstance().currentRoute
                let inputs = route.inputs.map(\.portType), outputs = route.outputs.map(\.portType)
                let ports = "in \(inputs.map(\.rawValue)) out \(outputs.map(\.rawValue))" // types only, no names
                if ports != loggedRoute { loggedRoute = ports; AppLog.record("audio route \(ports)") }
                let hp = AudioMix.onHeadphones(outputs: outputs, inputs: inputs)
                if hold != sentHold || hp != sentHP, room.connectionState == .connected {
                    do {
                        try await room.localParticipant.set(attributes: ["hold": hold ? "1" : "0", "hp": hp ? "1" : "0"])
                        sentHold = hold
                        sentHP = hp
                    } catch {
                        lastError = "hold: \(error.localizedDescription)"
                    }
                }
                try? await Task.sleep(for: .seconds(2))
            }
        }
    }

    nonisolated static func diagnosticsLine(build: String, states: [String], lastFailure: String? = nil) -> String {
        "build \(build) · activities \(states.count)"
            + (states.isEmpty ? "" : " (\(states.joined(separator: ", ")))")
            + (lastFailure.map { " · last error \($0)" } ?? "")
    }

    private var content: ActivityContent<ListeningAttributes.ContentState> {
        .init(state: .init(muted: state == .muted, paused: speechPaused,
                           controls: showLockControls, status: showStatus,
                           title: handoffTitle(cues.lockTitle, live: handoff.live), since: cues.timerStart, orb: cues.orb,
                           pcName: pairing?.pcName ?? ""), staleDate: nil)
    }

    /// One activity max: every start ends all others first (old builds, killed processes, dismissed ones).
    private func startActivity() {
        guard ActivityAuthorizationInfo().areActivitiesEnabled,
              activityWanted(controls: showLockControls, status: showStatus) else { return endActivities(except: nil) }
        if let activity, activity.activityState == .active { return endActivities(except: activity.id) }
        activity = nil
        endActivities(except: nil)
        activity = try? Activity.request(attributes: ListeningAttributes(), content: content)
    }

    private func endActivities(except keep: String?) {
        for old in Activity<ListeningAttributes>.activities where old.id != keep {
            Task { await old.end(nil, dismissalPolicy: .immediate) }
        }
    }

    /// A Settings toggle changed: show, redraw or drop the activity (only while voice is on).
    private func refreshActivity() {
        guard state != .idle else { return }
        if activityWanted(controls: showLockControls, status: showStatus) { updateActivity() } else {
            endActivities(except: nil)
            activity = nil
        }
    }

    private func updateActivity() {
        guard state != .idle else { return }
        guard let activity, activity.activityState == .active else { return startActivity() }
        let content = content
        Task { await activity.update(content) }
    }
}

// MARK: - Pairing, link status, control (pure; tested in AppPairingTests)

/// What the main screen tells the user when voice can't connect.
enum LinkStatus: Equatable {
    case ok, needsPairing, offHomeNetwork, pcNotAnswering, localNetworkDenied, tailscaleUnreachable, pinMismatch

    func message(pcName: String) -> String {
        switch self {
        case .ok: ""
        case .needsPairing: "This phone isn't paired with \(pcName) any more. Pair it again from Settings."
        case .offHomeNetwork: "This phone isn't on Wi-Fi. Join the same network as \(pcName) to talk to it."
        case .pcNotAnswering:
            "\(pcName) isn't answering. Check it's on and running, and on this Wi-Fi. If its address changed, scan the code again."
        case .localNetworkDenied: "Local Network access is off. Turn it on in Settings › Privacy & Security › Local Network."
        case .pinMismatch:
            "\(pcName)'s security code changed, so this phone won't talk to it. Show a new pairing code on \(pcName) and pair again."
        case .tailscaleUnreachable:
            "Can't reach \(pcName). Open the Tailscale app on this phone, turn it on, and sign in with the same account as \(pcName)."
        }
    }
}

enum PairingError: Error, Equatable { case unauthorized, http(Int), pinRejected }

struct TokenResponse: Decodable {
    let serverUrl: String
    let participantToken: String
    let phone_card: Bool?  // O-0187; absent on older computers
}

/// Can't read yet (locked since the restart) is not "not paired".
func initialLink(_ store: SecretStore) -> LinkStatus {
    do { return try store.load() == nil ? .needsPairing : .ok }
    catch is BookUnreadable { return .needsPairing }
    catch { return .ok }
}

enum FirstScreen: Equatable { case talk, pair, waiting }
func firstScreen(paired: Bool, storeProblem: OSStatus?) -> FirstScreen {
    paired ? .talk : storeProblem == nil ? .pair : .waiting
}

/// 401 = the computer doesn't know this phone. Keep the pairing: the computer's data may come back (restored
/// backup), and the user may be far away. Only Remove or a new pairing drops it.
func readTokenResponse(status: Int, data: Data) throws -> TokenResponse {
    if status == 401 { throw PairingError.unauthorized }
    guard status == 200 else { throw PairingError.http(status) }
    return try JSONDecoder().decode(TokenResponse.self, from: data)
}

/// The /pair request, or nil while the Face ID key is locked (a launch before the unlock has none yet).
@MainActor
func pairingRequest(_ q: PairPayload, deviceName: String, approvals: ApprovalCenter) -> URLRequest? {
    guard approvals.readyToPair() else { return nil }
    return pairRequest(q, deviceName: deviceName, signer: approvals.signer)
}

/// POST /pair answer -> what goes in the Keychain. The QR's name wins: it's what the user saw on the PC.
func readPairResponse(_ q: PairPayload, status: Int, data: Data) throws -> Pairing {
    struct Body: Decodable { let device_id: String; let secret: String }
    guard status == 200 else { throw PairingError.http(status) }
    let b = try JSONDecoder().decode(Body.self, from: data)
    return Pairing(mode: q.mode, baseURL: q.baseURL, deviceID: b.device_id, secret: b.secret,
                   pcName: q.pcName, certSHA256: q.certSHA256, cardOK: q.cardOK ? true : nil)
}

/// nil = nothing specific to say (show the raw error). LAN reachability errors are split into
/// "you're not on Wi-Fi/Ethernet", "iOS blocked Local Network", and "the PC isn't answering".
func classifyFailure(_ error: Error, mode: NetMode, onLocalLink: Bool, localNetworkDenied: Bool) -> LinkStatus? {
    if error as? PairingError == .unauthorized { return .needsPairing }
    if error as? PairingError == .pinRejected { return .pinMismatch }  // not a bare cancel: hang-ups cancel too
    let badCert: [URLError.Code] = [.secureConnectionFailed, .serverCertificateUntrusted, .serverCertificateHasBadDate]
    if let code = (error as? URLError)?.code, badCert.contains(code) { return .pinMismatch }
    let unreachable: [URLError.Code] = [.cannotConnectToHost, .timedOut, .networkConnectionLost,
                                        .notConnectedToInternet, .cannotFindHost]
    guard let code = (error as? URLError)?.code, unreachable.contains(code) else { return nil }
    if mode == .tailscale { return .tailscaleUnreachable }
    if !onLocalLink { return .offHomeNetwork }
    return localNetworkDenied ? .localNetworkDenied : .pcNotAnswering
}

/// Relay kill switch (relay/main.py `_on_control`): {"cmd": "stop" | "resume"} on topic `control`.
enum ControlCommand: String { case stop, resume }

struct ControlPacket {
    let data: Data
    let topic: String
    let destination: String
    let reliable: Bool
}

/// O-0078 pause speaking: {"action": "pause" | "resume"} on topic `control` (relay holds speech while paused).
/// O-0373: a pause may carry "why": "call".
func speechPacket(paused: Bool, why: String? = nil) -> ControlPacket {
    var body = ["action": paused ? "pause" : "resume"]
    if paused, let why { body["why"] = why }
    return ControlPacket(data: (try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys])) ?? Data(),
                         topic: "control", destination: "relay", reliable: true)
}

/// O-0138 S4: the only participant whose data, files, replies and cards the app accepts.
func fromRelay(_ identity: String?) -> Bool { identity == "relay" }

/// O-0138 S5: a link tapped outside the app (a web page, a message) must not silently pair and switch computers.
/// The confirm text names the computer and where it is, or nil if it isn't a pairing link.
func pairLinkConfirmation(_ raw: String, book: PairingBook = PairingBook()) -> String? {
    guard let q = parsePairURL(raw) else { return nil }
    let old = book.replaced(host: q.baseURL.host, certSHA256: q.certSHA256)
    return "Pair with \"\(q.pcName)\" at \(q.baseURL.host ?? "?")? Only say yes if you are setting up your own "
        + "computer right now and it shows this name. Your next conversations will go to it."
        + (old.map { " This replaces your pairing with \($0.pcName) at \($0.baseURL.host ?? "?")." } ?? "")
}

/// O-0146 voice picker: the five free voices on the computer (relay/voices.py ids). Order = the Settings list.
let assistantVoices: [(id: String, name: String, kind: String)] = [
    ("heart", "Heart", "Woman"), ("bella", "Bella", "Woman"), ("michael", "Michael", "Man"),
    ("fenrir", "Fenrir", "Man"), ("butler", "Butler", "British butler"),
]

/// O-0145 Teach: {"action": "learn", "name": str} starts watching; {"action": "learn", "stop": true} ends it.
func learnPacket(_ name: String?) -> ControlPacket {
    let body: [String: Any] = name.map { ["action": "learn", "name": $0] } ?? ["action": "learn", "stop": true]
    return ControlPacket(data: (try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys])) ?? Data(),
                         topic: "control", destination: "relay", reliable: true)
}

/// {"action": "voice", "voice": id, "preview": bool} on topic `control`: preview = hear a snippet, else choose it.
func voicePacket(_ id: String, preview: Bool) -> ControlPacket {
    ControlPacket(data: Data(#"{"action":"voice","preview":\#(preview),"voice":"\#(id)"}"#.utf8), topic: "control",
                  destination: "relay", reliable: true)
}

func controlPacket(_ cmd: ControlCommand) -> ControlPacket {
    ControlPacket(data: Data(#"{"cmd":"\#(cmd.rawValue)"}"#.utf8), topic: "control", destination: "relay", reliable: true)
}

// MARK: - O-0192 pc-voice switch (CONTRACT §1-2; tested in HandoffTests)

enum HandoffSide: String { case pc, phone }

/// Relay topic `handoff`: which side plays the replies, whether the computer's Talk window can take them, and
/// a switch suggestion. The default (phone live, computer not ready) is also the state after a disconnect.
struct HandoffState: Equatable {
    var live: HandoffSide = .phone
    var pcReady = false
    var suggest: HandoffSide?
}

extension HandoffState {
    /// nil = garbled or an unknown value: ignore the packet. Unknown keys are fine.
    init?(json: Data) {
        struct Body: Decodable { let live: String; let pc_ready: Bool; let suggest: String? }
        guard let b = try? JSONDecoder().decode(Body.self, from: json),
              let live = HandoffSide(rawValue: b.live) else { return nil }
        var suggest: HandoffSide?
        if let s = b.suggest {
            guard let side = HandoffSide(rawValue: s) else { return nil }
            suggest = side
        }
        self.init(live: live, pcReady: b.pc_ready, suggest: suggest)
    }
}

/// Edit 2: the computer live mutes the phone mic; the phone live never unmutes it (only a tap does). nil = leave it.
func handoffMute(_ h: HandoffState, state: MicState) -> MicState? {
    h.live == .pc && state == .listening ? .muted : nil
}

/// Edit 7: the Live Activity title while the computer is live (no ContentState change).
func handoffTitle(_ title: String, live: HandoffSide) -> String { live == .pc ? "On your computer" : title }

func suggestionText(_ side: HandoffSide) -> String {
    side == .pc ? "You're at your computer. Switch?" : "Take back on the phone?"
}

/// {"action": "handoff", "to": "pc"|"phone", "via": "button"|"suggest"} on topic `control`.
func handoffPacket(to side: HandoffSide, viaSuggest: Bool) -> ControlPacket {
    let body = ["action": "handoff", "to": side.rawValue, "via": viaSuggest ? "suggest" : "button"]
    return ControlPacket(data: (try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys])) ?? Data(),
                         topic: "control", destination: "relay", reliable: true)
}

func suggestDismissPacket() -> ControlPacket {
    ControlPacket(data: Data(#"{"action":"suggest_dismiss"}"#.utf8), topic: "control", destination: "relay", reliable: true)
}

/// Plain words for errors classifyFailure has nothing specific for. Codes go to the footer, not here.
func plainMessage(_ error: Error, pcName: String) -> String {
    if case let PairingError.http(status) = error {
        return status >= 500 ? "\(pcName) had a problem. Restart \(appName) on it and try again."
            : "\(pcName) said no (error \(status)). Try pairing again."
    }
    if error as? PairingError == .pinRejected { return LinkStatus.pinMismatch.message(pcName: pcName) }
    let fallback = "Something went wrong talking to \(pcName). Try again."
    guard let code = (error as? URLError)?.code else { return fallback }
    switch code {
    case .secureConnectionFailed, .serverCertificateUntrusted, .serverCertificateHasBadDate:
        return LinkStatus.pinMismatch.message(pcName: pcName)
    case .notConnectedToInternet: return "This phone is offline. Connect to Wi-Fi or mobile data."
    case .timedOut, .cannotConnectToHost, .cannotFindHost, .networkConnectionLost:
        return "Can't reach \(pcName). Check it's on and \(appName) is running."
    default: return fallback
    }
}

/// LiveKit's ConnectionState boiled down (keeps the tests free of LiveKit).
enum RoomLink: Equatable { case down, connecting, up }

/// Display name from the build (APP_NAME); keeps the product name out of the code.
let appName = Bundle.main.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String ?? "the app"
/// The CLI name / QR scheme (Info.plist AppSlug); first word of the display name if the build didn't set it.
let appSlug = slug(appName, plist: Bundle.main.object(forInfoDictionaryKey: "AppSlug") as? String)
func slug(_ name: String, plist: String?) -> String {
    if let plist, !plist.isEmpty, !plist.hasPrefix("$(") { return plist }
    return name.split(separator: " ").first.map { $0.lowercased() } ?? name.lowercased()
}
