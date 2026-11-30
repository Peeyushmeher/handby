@testable import BossVoice
import XCTest

/// O-0151 (port from BossVoice): following our own late setInputMuted echoes caused a mute/unmute ping-pong.
final class MuteEchoTests: XCTestCase {
    func testOurOwnSetComingBackLateIsAnEchoNotAnOrder() {
        var echo = MuteEcho()
        let t0 = Date()
        XCTAssertFalse(echo.isEcho(true, now: t0))  // nothing set yet: an AirPods press is followed
        echo.didSet(true, now: t0)
        XCTAssertTrue(echo.isEcho(true, now: t0.addingTimeInterval(0.2)))
        echo.didSet(false, now: t0.addingTimeInterval(0.3))
        XCTAssertTrue(echo.isEcho(true, now: t0.addingTimeInterval(0.5)))  // the stale first echo: not followed
        XCTAssertFalse(echo.isEcho(true, now: t0.addingTimeInterval(5)))   // later: a real stem press
    }

    func testThePingPongStopsAfterOneRound() {
        var echo = MuteEcho()
        var state = MicState.listening
        var sets = 0
        let t0 = Date()
        func set(_ m: Bool, _ t: TimeInterval) { echo.didSet(m, now: t0.addingTimeInterval(t)); sets += 1 }
        state = .muted; set(true, 0)
        state = .listening; set(false, 0.2)
        for (muted, t) in [(true, 0.4), (false, 0.6)] where !echo.isEcho(muted, now: t0.addingTimeInterval(t)) {
            if let next = followSystemMute(muted, state: state) { state = next; set(muted, t) }
        }
        XCTAssertEqual(state, .listening)
        XCTAssertEqual(sets, 2)
    }

    func testAnEngineFailureNeverMutesHim() {
        // A build-16 screen recording: reconnect, engine error -3001, then the app sat on "Muted"
        XCTAssertNil(followSystemMute(true, state: .listening, recovering: true))
        XCTAssertEqual(followSystemMute(true, state: .listening, recovering: false), .muted)  // a real press still works
    }

    func testEngineRestartIsRetriedWhileTheRouteSettles() {
        XCTAssertEqual(engineRetryDelays, [0.5, 1, 2])
        XCTAssertLessThan(engineRetryDelays.reduce(0, +), 5)  // gives up quickly; the next audio event retries again
    }
}
