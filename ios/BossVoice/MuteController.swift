import Foundation

enum MicState: Equatable { case idle, listening, muted }

/// Pure state machine behind the Action Button: idle→listening, listening→muted, muted→listening.
final class MuteController {
    var state: MicState = .idle

    @discardableResult
    func toggle() -> MicState {
        state = state == .listening ? .muted : .listening
        return state
    }
}

/// O-0118 AirPods stem press: iOS has already muted/unmuted the uplink and played its tone; follow it.
/// nil = nothing to do (voice is off, or we're already in that state, e.g. the echo of our own setInputMuted).
/// O-0151 (BossVoice build 16): iOS answers our own `setInputMuted(x)` with an inputMuteStateChange notification
/// (and its tone). Echoes arrive late; following a stale one flipped the state back and set it again: a mute/unmute
/// ping-pong. Anything right after our own set is our echo.
struct MuteEcho {
    static let window: TimeInterval = 1.5
    private(set) var lastSet: Bool?
    private(set) var at: Date = .distantPast

    mutating func didSet(_ muted: Bool, now: Date = Date()) {
        lastSet = muted
        at = now
    }

    /// true = ignore this notification (it's ours, or it repeats what we just set).
    func isEcho(_ muted: Bool, now: Date = Date()) -> Bool {
        now.timeIntervalSince(at) < Self.window || muted == lastSet && lastSet != nil && now.timeIntervalSince(at) < 10
    }
}

func followSystemMute(_ muted: Bool, state: MicState) -> MicState? {
    guard state != .idle, muted != (state == .muted) else { return nil }
    return muted ? .muted : .listening
}

/// O-0118 Siri "talk to <app>": start voice, or unmute. Never mutes or stops (that's what toggle does).
/// O-0151 (a build-16 screen recording): during a reconnect the engine restart failed (-3001) and iOS's input
/// mute changed with it; following that left him muted. While the audio is recovering, iOS mute changes are ignored.
func followSystemMute(_ muted: Bool, state: MicState, recovering: Bool) -> MicState? {
    recovering ? nil : followSystemMute(muted, state: state)
}

/// O-0151: an engine restart that fails (e.g. -3001 while the route settles) is tried again after these waits.
let engineRetryDelays: [TimeInterval] = [0.5, 1, 2]

func startNeedsToggle(_ state: MicState) -> Bool { state != .listening }

/// Seconds to wait before reconnect attempt `attempt` (0-based): 1, 2, 4, 8, 16, then 30 forever.
/// `immediate` (he tapped "Voice disconnected"): the first attempt goes at once.
func reconnectDelay(attempt: Int, immediate: Bool = false) -> TimeInterval {
    immediate && attempt == 0 ? 0 : min(30, pow(2, Double(max(0, attempt))))
}

/// Things iOS tells us about the audio session (a phone call, Siri, an alarm, coming back to the app).
enum AudioEvent: Equatable {
    case interruptionBegan, interruptionEnded, callBegan, callEnded, foreground, routeChanged, mediaServicesReset
}
enum AudioAction: Equatable { case none, restartAudio, reconnect }

/// Pure: what to do after an audio event. O-0373: a call pauses from the first ring until the last call ends,
/// and audio restarts only if iOS really interrupted us (a declined call leaves it alone). `interrupted` stays
/// set until a recovery runs, because iOS often never sends interruption .ended after a phone call; the call
/// ending, a route change, or coming back to the app then does the recovery instead. A failed recovery sets it
/// again (VoiceSession).
struct AudioRecovery {
    var interrupted = false
    var onCall = false
    /// Speech is paused while true.
    var held: Bool { onCall || interrupted }

    mutating func handle(_ event: AudioEvent, mic: MicState, room: RoomLink) -> AudioAction {
        if event == .callBegan { onCall = true; return .none }
        if event == .callEnded { onCall = false }
        if event == .interruptionBegan { interrupted = mic != .idle; return .none }
        guard mic != .idle else { interrupted = false; return .none }
        if onCall { // wait for the call to end; a route change is not a fault
            if event == .mediaServicesReset { interrupted = true }
            return .none
        }
        let pending = interrupted
        switch event {
        case .callBegan, .interruptionBegan: return .none
        case .mediaServicesReset: interrupted = false; return .reconnect
        case .interruptionEnded, .callEnded, .foreground, .routeChanged:
            // Nothing broken: leave the audio alone.
            guard pending || event == .interruptionEnded || (room == .down && event == .foreground) else { return .none }
            interrupted = false
            return room == .down ? .reconnect : .restartAudio
        }
    }
}
