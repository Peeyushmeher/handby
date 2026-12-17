import AVFoundation
@testable import BossVoice
import XCTest

final class AudioMixTests: XCTestCase {
    func testSessionMixesAndKeepsSpeakerAndBluetooth() {
        XCTAssertTrue(AudioMix.options.contains(.mixWithOthers))
        XCTAssertTrue(AudioMix.options.contains(.defaultToSpeaker))
        XCTAssertTrue(AudioMix.options.contains(.allowBluetoothA2DP))
        XCTAssertFalse(AudioMix.options.contains(.allowBluetooth)) // HFP = call-quality music
        XCTAssertFalse(AudioMix.options.contains(.duckOthers))
    }

    func testOnlyWiredRoutesCountAsHeadphones() {
        XCTAssertTrue(AudioMix.onHeadphones(outputs: [.headphones], inputs: [.builtInMic]))
        XCTAssertTrue(AudioMix.onHeadphones(outputs: [.headphones], inputs: [.headsetMic])) // in-line mic
        XCTAssertTrue(AudioMix.onHeadphones(outputs: [.usbAudio], inputs: [.builtInMic])) // USB-C
        XCTAssertFalse(AudioMix.onHeadphones(outputs: [.carAudio], inputs: [.builtInMic]))
        XCTAssertFalse(AudioMix.onHeadphones(outputs: [.bluetoothA2DP], inputs: [.builtInMic]))
        XCTAssertFalse(AudioMix.onHeadphones(outputs: [.builtInSpeaker], inputs: [.builtInMic]))
        XCTAssertFalse(AudioMix.onHeadphones(outputs: [], inputs: []))
    }

    func testHoldOnlyWhenTalkOverOffAndOtherAudioPlays() {
        XCTAssertFalse(AudioMix.shouldHold(talkOver: true, otherAudioPlaying: true))
        XCTAssertFalse(AudioMix.shouldHold(talkOver: true, otherAudioPlaying: false))
        XCTAssertTrue(AudioMix.shouldHold(talkOver: false, otherAudioPlaying: true))
        XCTAssertFalse(AudioMix.shouldHold(talkOver: false, otherAudioPlaying: false))
    }
}
