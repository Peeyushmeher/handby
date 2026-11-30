import AVFoundation
import Foundation

/// Plays the status cue sounds (Settings › Status sounds). Main actor only; each sound is loaded once.
/// They play through the shared .playAndRecord session LiveKit already holds, so they work in the pocket too.
@MainActor
final class CuePlayer {
    private var players: [CueSound: AVAudioPlayer] = [:]

    func play(_ sound: CueSound) {
        guard let p = players[sound] ?? load(sound) else { return }
        p.currentTime = 0
        p.play()
    }

    private func load(_ sound: CueSound) -> AVAudioPlayer? {
        guard let url = Bundle.main.url(forResource: "cue-\(sound.rawValue)", withExtension: "wav"),
              let p = try? AVAudioPlayer(contentsOf: url) else { return nil }
        p.prepareToPlay()
        players[sound] = p
        return p
    }
}

/// The latest LiveKit loudness (0...1) of the user and of the computer, written by the speaker delegate on the
/// SDK's queue and read by the orb every frame on the main thread.
final class LevelMeter: @unchecked Sendable {
    private let lock = NSLock()
    private var user: Float = 0
    private var agent: Float = 0
    /// LiveKit's speaker levels sit well under 1 for normal speech. ponytail: fixed gain, tune on a real phone.
    static let gain: Float = 2.5

    func set(user u: Float, agent a: Float) {
        lock.lock(); defer { lock.unlock() }
        user = u
        agent = a
    }

    func level(agent wantAgent: Bool) -> Double {
        lock.lock(); defer { lock.unlock() }
        return Double(min(1, (wantAgent ? agent : user) * Self.gain))
    }
}
