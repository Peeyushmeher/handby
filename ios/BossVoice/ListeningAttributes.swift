import ActivityKit
import Foundation

/// Shared by the app (starts/updates the activity) and the widget extension (draws it).
struct ListeningAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable {
        var muted: Bool
        /// The computer holds its speech until Resume (O-0078).
        var paused = false
        /// Settings: Mute + Pause buttons on the Lock Screen.
        var controls = true
        /// Settings: green/yellow mic in the Dynamic Island / status bar.
        var status = true
        /// O-0108 status cue, the same words as the main screen ("Searching 3 sites", "Reconnecting…").
        var title = "Listening"
        /// The timer counts up from here (thinking, working, reconnecting); nil = no timer.
        var since: Date?
        var orb: OrbMode = .listening
        var pcName = ""
    }
}

/// What the Live Activity draws; here (not in the widget) so BossVoiceTests can check it.
extension ListeningAttributes.ContentState {
    var symbol: String { muted ? "mic.slash.fill" : "mic.fill" }
    var shortLabel: String { muted ? "Muted" : "Live" }
    var muteButton: String { muted ? "Unmute" : "Mute" }
    var pauseButton: String { paused ? "Resume" : "Pause" }
    var pauseSymbol: String { paused ? "play.fill" : "pause.fill" }
}

/// The Live Activity runs while voice is on if either Settings toggle wants it.
func activityWanted(controls: Bool, status: Bool) -> Bool { controls || status }
