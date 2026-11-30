import AVFoundation
@testable import BossVoice
import XCTest

final class AudioMixTests: XCTestCase {
    func testSessionMixesAndKeepsSpeakerAndBluetooth() {
        XCTAssertTrue(AudioMix.options.contains(.mixWithOthers))
        XCTAssertTrue(AudioMix.options.contains(.defaultToSpeaker))
        XCTAssertTrue(AudioMix.options.contains(.allowBluetoothA2DP))
        XCTAssertFalse(AudioMix.options.contains(.duckOthers))
    }

    func testHoldOnlyWhenTalkOverOffAndOtherAudioPlays() {
        XCTAssertFalse(AudioMix.shouldHold(talkOver: true, otherAudioPlaying: true))
        XCTAssertFalse(AudioMix.shouldHold(talkOver: true, otherAudioPlaying: false))
        XCTAssertTrue(AudioMix.shouldHold(talkOver: false, otherAudioPlaying: true))
        XCTAssertFalse(AudioMix.shouldHold(talkOver: false, otherAudioPlaying: false))
    }
}
