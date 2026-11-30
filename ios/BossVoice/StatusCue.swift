import Foundation

/// O-0108 status cues: what the main screen, the orb, the Lock Screen bar and the little sounds say about
/// the conversation. Pure (no LiveKit, no UIKit) so BossVoiceTests drive it with fake clocks.
enum Cue: Equatable {
    case off, connecting, connected, listening, muted, heard, thinking, working(String), aboutToSpeak, speaking
    case disconnected, reconnecting, reconnected, didntCatch
}

/// Short original sounds in Sounds/cue-<name>.wav (made by ios/make_sounds.py).
enum CueSound: String, CaseIterable { case connected, heard, breath, typing, ready, disconnected, tick, reconnected, knock }

/// What the relay says about the turn on data topic `status` (proposed, docs in .boss/al-implementer-21.md):
/// {"state": "heard" | "thinking" | "working" | "didnt_catch" | "idle", "label": "Searching 3 sites"}.
struct RelayStatus: Equatable {
    let state: String
    let label: String?

    init(state: String, label: String? = nil) { self.state = state; self.label = label }

    init?(json: Data) {
        guard let o = try? JSONSerialization.jsonObject(with: json) as? [String: Any],
              let s = o["state"] as? String else { return nil }
        self.init(state: s, label: o["label"] as? String)
    }
}

enum CueEvent: Equatable {
    case started, stopped
    case muted(Bool)
    case room(RoomLink)
    /// LiveKit active speakers: the phone's mic (the user) and the relay's track (the computer).
    case userSpeaking(Bool), agentSpeaking(Bool)
    /// Relay text stream `reply`: sent just before the audio of the same words.
    case replyText
    case relay(RelayStatus)
    /// Every ~0.5 s while voice is on: timed steps and repeating sounds.
    case tick
}

struct CueMachine: Equatable {
    private(set) var cue: Cue = .off
    private(set) var since = Date.distantPast
    /// Start of the wait the timer counts: the turn (heard -> thinking -> working) or the outage.
    private(set) var waitStart: Date?
    private var linkUp = false
    private var wasUp = false
    private var muted = false
    private var lastRepeat: Date?
    private var agentQuietAt: Date?
    /// Once the relay sends `status`, its "heard" replaces our guess from the mic going quiet.
    private var relayDriven = false

    /// ponytail: without relay `status` events a turn the computer never answers would say "Thinking" forever.
    static let giveUp: TimeInterval = 120

    private var resting: Cue { muted ? .muted : .listening }

    /// Feed one event; returns the sound to play (if any). Haptics follow `cue` (see `haptic`).
    mutating func handle(_ e: CueEvent, at now: Date) -> CueSound? {
        switch e {
        case .started:
            self = CueMachine()
            return go(.connecting, now)
        case .stopped:
            self = CueMachine()
            return nil
        default:
            guard cue != .off else { return nil }
        }
        switch e {
        case let .muted(m):
            muted = m
            if linkUp, [.listening, .muted, .connected, .reconnected].contains(cue) { return go(resting, now) }
        case .room(.up):
            guard !linkUp else { return nil }
            linkUp = true
            defer { wasUp = true }
            waitStart = nil
            return wasUp ? go(.reconnected, now, sound: .reconnected) : go(.connected, now, sound: .connected)
        case .room:
            guard linkUp else { return nil } // first connect still in progress: stay "Connecting"
            linkUp = false
            waitStart = now
            relayDriven = false // a restarted relay may be an older one
            return go(.disconnected, now, sound: .disconnected)
        case let .userSpeaking(on):
            guard linkUp, !muted else { return nil }
            if on {
                // ignore our own speaker coming back through the mic while the computer talks
                if [.speaking, .aboutToSpeak].contains(cue) { return nil }
                waitStart = nil
                return go(.listening, now)
            }
            if cue == .listening, !relayDriven {
                waitStart = now
                return go(.heard, now, sound: .heard)
            }
        case let .agentSpeaking(on):
            guard linkUp else { return nil }
            if on {
                agentQuietAt = nil
                waitStart = nil
                return go(.speaking, now)
            }
            if cue == .speaking { agentQuietAt = now }
        case .replyText:
            guard linkUp, cue != .speaking else { return nil }
            waitStart = nil
            return go(.aboutToSpeak, now, sound: .ready)
        case let .relay(s):
            guard linkUp else { return nil }
            relayDriven = true
            switch s.state {
            case "heard":
                waitStart = now
                return go(.heard, now, sound: .heard)
            case "thinking":
                if waitStart == nil { waitStart = now }
                return go(.thinking, now)
            case "working":
                if waitStart == nil { waitStart = now }
                let label = s.label.flatMap { $0.isEmpty ? nil : $0 } ?? "Working"
                if case .working = cue { cue = .working(label); return nil } // new words, same wait
                return go(.working(label), now, sound: .typing)
            case "didnt_catch":
                waitStart = nil
                return go(.didntCatch, now, sound: .knock)
            case "idle":
                waitStart = nil
                return go(resting, now)
            default: return nil
            }
        case .tick:
            return tick(now)
        default: break
        }
        return nil
    }

    private mutating func tick(_ now: Date) -> CueSound? {
        let inCue = now.timeIntervalSince(since)
        let waited = waitStart.map { now.timeIntervalSince($0) } ?? 0
        switch cue {
        case .connected, .reconnected: if inCue >= 2 { return go(resting, now) }
        case .heard: if inCue >= 0.8 { return go(.thinking, now) }
        case .disconnected: if inCue >= 1.5 { return go(.reconnecting, now) }
        case .didntCatch: if inCue >= 2.5 { return go(resting, now) }
        case .aboutToSpeak: if inCue >= 8 { return go(resting, now) }
        case .speaking:
            if let q = agentQuietAt, now.timeIntervalSince(q) >= 1.2 { agentQuietAt = nil; return go(resting, now) }
        case .thinking:
            if !relayDriven, waited >= Self.giveUp { waitStart = nil; return go(resting, now) }
            // silent for 1.5 s, then one faint breath every 8 s
            return every(8, first: 1.5, waited: waited, now: now, sound: .breath)
        case .working:
            if !relayDriven, waited >= Self.giveUp { waitStart = nil; return go(resting, now) }
            return every(1, first: 1, waited: inCue, now: now, sound: .typing)
        case .reconnecting:
            return every(10, first: 10, waited: waited, now: now, sound: .tick)
        default: break
        }
        return nil
    }

    private mutating func every(_ period: TimeInterval, first: TimeInterval, waited: TimeInterval, now: Date,
                                sound: CueSound) -> CueSound? {
        guard waited >= first else { return nil }
        if let last = lastRepeat, now.timeIntervalSince(last) < period - 0.01 { return nil }
        lastRepeat = now
        return sound
    }

    private mutating func go(_ c: Cue, _ now: Date, sound: CueSound? = nil) -> CueSound? {
        if c != cue { cue = c; since = now; lastRepeat = nil }
        return sound
    }

    // MARK: - What it looks like

    /// Big title + the smaller line under it, as the main screen shows them.
    func text(pcName: String, now: Date) -> (title: String, detail: String?) {
        let waited = waitStart.map { now.timeIntervalSince($0) } ?? 0
        switch cue {
        case .off: return ("Tap to talk", "Ready · \(pcName)")
        case .connecting: return ("Connecting", "Reaching \(pcName)…")
        case .connected: return ("Connected", "I can hear you.")
        case .listening: return ("Listening", "Go ahead, I'm with you.")
        case .muted: return ("Muted", "I can't hear you. I'll still talk if something comes up.")
        case .heard: return ("Got it", nil)
        case .thinking:
            if waited >= 10 { return ("Still thinking", Self.duration(waited)) }
            return ("Thinking", waited >= 1.5 ? Self.duration(waited) : nil)
        case let .working(label): return (label, Self.duration(waited))
        case .aboutToSpeak: return ("About to speak", nil)
        case .speaking: return ("Speaking", nil)
        case .disconnected: return ("Lost \(pcName)", "Trying again")
        case .reconnecting: return ("Reconnecting", "\(Self.duration(waited)) · still trying")
        case .reconnected: return ("Back", "I can hear you.")
        case .didntCatch: return ("Say that again?", "I didn't catch that.")
        }
    }

    /// One line for the Lock Screen / Dynamic Island; the timer is drawn next to it by the widget.
    var lockTitle: String {
        switch cue {
        case .connected: "Connected, I can hear you"
        case .reconnected: "Back. I can hear you"
        case .disconnected: "Connection lost"
        case .reconnecting: "Reconnecting…"
        case .thinking: "Thinking"
        default: text(pcName: "", now: since).title
        }
    }

    /// The Lock Screen timer counts from here (nil = no timer).
    var timerStart: Date? {
        switch cue {
        case .thinking, .working, .disconnected, .reconnecting: waitStart
        default: nil
        }
    }

    var orb: OrbMode {
        switch cue {
        case .off: .idle
        case .connecting, .connected: .waking
        case .listening: .listening
        case .muted: .muted
        case .heard: .heard
        case .thinking: .thinking
        case .working: .working
        case .aboutToSpeak: .ready
        case .speaking: .speaking
        case .disconnected: .offline
        case .reconnecting: .reconnecting
        case .reconnected: .reconnected
        case .didntCatch: .listening
        }
    }

    enum Haptic: Equatable { case firm, light, warning }

    var haptic: Haptic? {
        switch cue {
        case .connected, .reconnected: .firm
        case .heard, .didntCatch: .light
        case .disconnected: .warning
        default: nil
        }
    }

    /// "18 s", then "1:05" from a minute on.
    static func duration(_ s: TimeInterval) -> String {
        let n = max(0, Int(s))
        return n < 60 ? "\(n) s" : String(format: "%d:%02d", n / 60, n % 60)
    }
}
