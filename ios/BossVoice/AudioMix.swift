import AVFoundation
import LiveKit

/// "Talk over other apps". We own the audio session (SDK auto-config off) so it can mix with
/// TikTok/YouTube/music instead of interrupting them, while staying in .videoChat for Apple's
/// echo cancellation (the loudspeaker reply must not come back as a [voice] utterance).
enum AudioMix {
    static let talkOverKey = "talkOverOtherApps"

    /// The SDK's playAndRecordSpeaker options (2.19.0) plus .mixWithOthers.
    static let options: AVAudioSession.CategoryOptions =
        [.allowBluetooth, .allowBluetoothA2DP, .allowAirPlay, .defaultToSpeaker, .mixWithOthers]

    static func configureSession() throws {
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.playAndRecord, mode: .videoChat, options: options)
        try session.setPreferredIOBufferDuration(0.02) // WebRTC's preferred 20 ms, as the SDK sets it
        try session.setActive(true)
    }

    /// ON: voice-processing ducking follows voice on either side and ducks hard while the boss talks.
    /// OFF: the SDK default (minimal fixed ducking); the relay holds replies while other audio plays.
    @MainActor static func applyTalkOver(_ on: Bool) {
        AudioManager.shared.isAdvancedDuckingEnabled = on
        AudioManager.shared.duckingLevel = on ? .max : .min
    }

    static func shouldHold(talkOver: Bool, otherAudioPlaying: Bool) -> Bool {
        !talkOver && otherAudioPlaying
    }
}
