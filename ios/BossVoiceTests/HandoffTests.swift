@testable import BossVoice
import XCTest

/// O-0192 pc-voice switch: topic `handoff` (relay -> phone) and the `control` actions (phone -> relay). CONTRACT §1-2.
final class HandoffTests: XCTestCase {
    private func json(_ data: Data) -> [String: Any] {
        (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    }

    private func state(_ s: String) -> HandoffState? { HandoffState(json: Data(s.utf8)) }

    // MARK: phone -> relay

    func testHandoffPacketToComputerFromButton() {
        let p = handoffPacket(to: .pc, viaSuggest: false)
        XCTAssertEqual(json(p.data) as NSDictionary, ["action": "handoff", "to": "pc", "via": "button"] as NSDictionary)
        XCTAssertEqual(p.topic, "control")
        XCTAssertEqual(p.destination, "relay")
        XCTAssertTrue(p.reliable)
    }

    func testHandoffPacketToPhoneFromSuggestion() {
        let p = handoffPacket(to: .phone, viaSuggest: true)
        XCTAssertEqual(json(p.data) as NSDictionary, ["action": "handoff", "to": "phone", "via": "suggest"] as NSDictionary)
    }

    func testDismissPacket() {
        let p = suggestDismissPacket()
        XCTAssertEqual(json(p.data) as NSDictionary, ["action": "suggest_dismiss"] as NSDictionary)
        XCTAssertEqual(p.topic, "control")
        XCTAssertEqual(p.destination, "relay")
    }

    // MARK: relay -> phone

    func testParsesComputerLive() {
        XCTAssertEqual(state(#"{"live":"pc","pc_ready":true,"suggest":null}"#),
                       HandoffState(live: .pc, pcReady: true, suggest: nil))
    }

    func testParsesSuggestion() {
        XCTAssertEqual(state(#"{"live":"phone","pc_ready":true,"suggest":"pc"}"#)?.suggest, .pc)
        XCTAssertEqual(state(#"{"live":"pc","pc_ready":true,"suggest":"phone"}"#)?.suggest, .phone)
    }

    func testMissingSuggestIsNone() {
        XCTAssertEqual(state(#"{"live":"phone","pc_ready":false}"#), HandoffState())
    }

    func testUnknownKeysAreIgnored() {
        XCTAssertEqual(state(#"{"live":"pc","pc_ready":true,"suggest":null,"extra":1}"#)?.live, .pc)
    }

    func testGarbledOrBadValuesAreDropped() {
        XCTAssertNil(state("not json"))
        XCTAssertNil(state("[]"))
        XCTAssertNil(state(#"{"pc_ready":true}"#), "no live")
        XCTAssertNil(state(#"{"live":"tv","pc_ready":true}"#))
        XCTAssertNil(state(#"{"live":"pc","pc_ready":"yes"}"#))
        XCTAssertNil(state(#"{"live":"pc","pc_ready":true,"suggest":"tv"}"#))
    }

    func testDefaultIsPhoneLiveComputerNotReady() {
        // Also what the app resets to on disconnect (edit 3).
        let h = HandoffState()
        XCTAssertEqual(h.live, .phone)
        XCTAssertFalse(h.pcReady)
        XCTAssertNil(h.suggest)
    }

    // MARK: edit 2: the phone mic follows live=pc, but never unmutes on its own

    func testComputerLiveMutesAListeningPhone() {
        XCTAssertEqual(handoffMute(HandoffState(live: .pc, pcReady: true), state: .listening), .muted)
    }

    func testPhoneLiveNeverUnmutes() {
        XCTAssertNil(handoffMute(HandoffState(live: .phone, pcReady: true), state: .muted))
        XCTAssertNil(handoffMute(HandoffState(), state: .muted))
    }

    func testNothingToDoWhenAlreadyMutedOrIdle() {
        XCTAssertNil(handoffMute(HandoffState(live: .pc, pcReady: true), state: .muted))
        XCTAssertNil(handoffMute(HandoffState(live: .pc, pcReady: true), state: .idle))
    }

    // MARK: edit 7: Live Activity title, no struct change

    func testLockTitleWhileComputerIsLive() {
        XCTAssertEqual(handoffTitle("Listening", live: .pc), "On your computer")
        XCTAssertEqual(handoffTitle("Listening", live: .phone), "Listening")
    }

    // MARK: banner words

    func testSuggestionWords() {
        XCTAssertEqual(suggestionText(.pc), "You're at your computer. Switch?")
        XCTAssertEqual(suggestionText(.phone), "Take back on the phone?")
    }
}
