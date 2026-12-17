import AVFoundation

/// We own the audio session (SDK auto-config off): one quiet mode that leaves other apps' audio alone.
/// "Talk over other apps" OFF only makes the relay hold replies while other audio plays (`shouldHold`).
enum AudioMix {
    static let talkOverKey = "talkOverOtherApps"

    /// O-0373: no HFP, no chat mode, no ducking, so music keeps its quality and volume.
    static let options: AVAudioSession.CategoryOptions =
        [.allowBluetoothA2DP, .allowAirPlay, .defaultToSpeaker, .mixWithOthers]

    /// Never setActive(false): restarting a mixable mic from the background can fail.
    static func configureSession() throws {
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.playAndRecord, mode: .default, options: options)
        try session.setPreferredIOBufferDuration(0.02) // WebRTC's preferred 20 ms, as the SDK sets it
        try session.setActive(true)
    }

    /// Only routes the mic can't hear: wired headphones, with or without an in-line mic. A car or a
    /// Bluetooth speaker is A2DP too, so anything else = false.
    static func onHeadphones(outputs: [AVAudioSession.Port], inputs: [AVAudioSession.Port]) -> Bool {
        inputs.contains(.headsetMic) || (!outputs.isEmpty && outputs.allSatisfy { $0 == .headphones || $0 == .usbAudio })
    }

    static func shouldHold(talkOver: Bool, otherAudioPlaying: Bool) -> Bool {
        !talkOver && otherAudioPlaying
    }
}
