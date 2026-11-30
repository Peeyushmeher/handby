@testable import BossVoice
import XCTest

final class StatusCueTests: XCTestCase {
    private var m = CueMachine()
    private var now = Date(timeIntervalSinceReferenceDate: 1000)

    @discardableResult
    private func send(_ e: CueEvent, after dt: TimeInterval = 0) -> CueSound? {
        now += dt
        return m.handle(e, at: now)
    }

    /// Ticks every 0.5 s for `seconds`; returns every sound they played.
    private func wait(_ seconds: TimeInterval) -> [CueSound] {
        var sounds: [CueSound] = []
        for _ in 0 ..< Int(seconds * 2) { if let s = send(.tick, after: 0.5) { sounds.append(s) } }
        return sounds
    }

    private func connect() {
        send(.started)
        send(.room(.up))
        _ = wait(2)
    }

    func testStartConnectsWithChimeThenListens() {
        send(.started)
        XCTAssertEqual(m.cue, .connecting)
        XCTAssertEqual(send(.room(.connecting)), nil, "first connect in progress is not a drop")
        XCTAssertEqual(m.cue, .connecting)
        XCTAssertEqual(send(.room(.up)), .connected)
        XCTAssertEqual(m.cue, .connected)
        XCTAssertEqual(m.haptic, .firm)
        XCTAssertEqual(m.lockTitle, "Connected, I can hear you")
        _ = wait(2)
        XCTAssertEqual(m.cue, .listening)
        XCTAssertEqual(m.text(pcName: "Studio PC", now: now).title, "Listening")
    }

    func testTurnHeardThinkingAboutToSpeakSpeaking() {
        connect()
        send(.userSpeaking(true))
        XCTAssertEqual(m.cue, .listening)
        XCTAssertEqual(send(.userSpeaking(false)), .heard)
        XCTAssertEqual(m.cue, .heard)
        XCTAssertEqual(m.text(pcName: "", now: now).title, "Got it")
        _ = wait(1)
        XCTAssertEqual(m.cue, .thinking)
        XCTAssertNil(m.text(pcName: "", now: now).detail, "no timer before 1.5 s")
        _ = wait(1)
        XCTAssertEqual(m.text(pcName: "", now: now).detail, "2 s")
        XCTAssertNotNil(m.timerStart)
        XCTAssertEqual(send(.replyText), .ready)
        XCTAssertEqual(m.cue, .aboutToSpeak)
        XCTAssertNil(m.timerStart)
        send(.agentSpeaking(true))
        XCTAssertEqual(m.cue, .speaking)
        XCTAssertEqual(m.orb, .speaking)
    }

    func testThinkingBreathsAndStillThinkingLabel() {
        connect()
        send(.userSpeaking(true))
        send(.userSpeaking(false))
        let sounds = wait(18)
        XCTAssertEqual(sounds, [.breath, .breath, .breath], "silent 1.5 s, then one breath every 8 s")
        let text = m.text(pcName: "", now: now)
        XCTAssertEqual(text.title, "Still thinking")
        XCTAssertEqual(text.detail, "18 s")
    }

    func testThinkingGivesUpWithoutRelayStatus() {
        connect()
        send(.userSpeaking(true))
        send(.userSpeaking(false))
        _ = wait(CueMachine.giveUp + 1)
        XCTAssertEqual(m.cue, .listening)
    }

    func testAgentPausesBetweenSentencesDoNotFlicker() {
        connect()
        send(.agentSpeaking(true))
        send(.agentSpeaking(false))
        _ = wait(0.5)
        XCTAssertEqual(m.cue, .speaking)
        send(.agentSpeaking(true))
        send(.agentSpeaking(false))
        _ = wait(1.5)
        XCTAssertEqual(m.cue, .listening)
    }

    func testOwnVoiceEchoWhileSpeakingIgnored() {
        connect()
        send(.agentSpeaking(true))
        send(.userSpeaking(true))
        XCTAssertEqual(m.cue, .speaking)
    }

    func testDropReconnectingTicksThenBack() {
        connect()
        XCTAssertEqual(send(.room(.down)), .disconnected)
        XCTAssertEqual(m.cue, .disconnected)
        XCTAssertEqual(m.haptic, .warning)
        XCTAssertEqual(m.text(pcName: "Studio PC", now: now).title, "Lost Studio PC")
        XCTAssertNil(send(.room(.connecting)), "still down: no second drop sound")
        let sounds = wait(21)
        XCTAssertEqual(m.cue, .reconnecting)
        XCTAssertEqual(sounds, [.tick, .tick], "one faint tick every 10 s")
        XCTAssertEqual(m.text(pcName: "", now: now).detail, "21 s · still trying")
        XCTAssertEqual(send(.room(.up)), .reconnected)
        XCTAssertEqual(m.lockTitle, "Back. I can hear you")
        XCTAssertNil(m.timerStart)
        _ = wait(2)
        XCTAssertEqual(m.cue, .listening)
    }

    func testMutedRestsOnMutedAndHearsNothing() {
        connect()
        send(.muted(true))
        XCTAssertEqual(m.cue, .muted)
        XCTAssertNil(send(.userSpeaking(false)))
        XCTAssertEqual(m.cue, .muted)
        send(.agentSpeaking(true))
        send(.agentSpeaking(false))
        _ = wait(1.5)
        XCTAssertEqual(m.cue, .muted, "after speaking it goes back to muted, not listening")
        send(.muted(false))
        XCTAssertEqual(m.cue, .listening)
    }

    func testRelayStatusWorkingWithTypingAndDidntCatch() {
        connect()
        XCTAssertEqual(send(.relay(RelayStatus(state: "heard"))), .heard)
        send(.relay(RelayStatus(state: "working", label: "Searching 3 sites")))
        XCTAssertEqual(m.cue, .working("Searching 3 sites"))
        XCTAssertEqual(m.orb, .working)
        XCTAssertEqual(wait(3).filter { $0 == .typing }.count, 3)
        XCTAssertEqual(m.text(pcName: "", now: now).detail, "3 s", "timer counts from heard")
        send(.relay(RelayStatus(state: "working", label: "Reading 2 pages")))
        XCTAssertEqual(m.cue, .working("Reading 2 pages"))
        // relay drives the turn now: the mic going quiet is no longer a guess at "heard"
        send(.userSpeaking(true))
        XCTAssertNil(send(.userSpeaking(false)))
        XCTAssertEqual(send(.relay(RelayStatus(state: "didnt_catch"))), .knock)
        XCTAssertEqual(m.text(pcName: "", now: now).title, "Say that again?")
        _ = wait(3)
        XCTAssertEqual(m.cue, .listening)
    }

    func testRelayStatusParsing() {
        XCTAssertEqual(RelayStatus(json: Data(#"{"state":"working","label":"Writing"}"#.utf8)),
                       RelayStatus(state: "working", label: "Writing"))
        XCTAssertNil(RelayStatus(json: Data("nope".utf8)))
        XCTAssertNil(RelayStatus(json: Data(#"{"label":"x"}"#.utf8)))
    }

    func testStopResetsAndIgnoresLateEvents() {
        connect()
        send(.stopped)
        XCTAssertEqual(m.cue, .off)
        XCTAssertNil(send(.room(.up)))
        XCTAssertEqual(m.cue, .off)
    }

    func testDuration() {
        XCTAssertEqual(CueMachine.duration(18.7), "18 s")
        XCTAssertEqual(CueMachine.duration(65), "1:05")
        XCTAssertEqual(CueMachine.duration(-3), "0 s")
    }
}
