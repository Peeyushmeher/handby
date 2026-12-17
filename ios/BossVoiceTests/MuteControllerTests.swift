@testable import BossVoice
import UIKit
import XCTest

final class MuteControllerTests: XCTestCase {
    func testToggleCycle() {
        let mute = MuteController()
        XCTAssertEqual(mute.state, .idle)
        XCTAssertEqual(mute.toggle(), .listening)
        XCTAssertEqual(mute.toggle(), .muted)
        XCTAssertEqual(mute.toggle(), .listening)
        XCTAssertEqual(mute.state, .listening)
    }

    func testLiveActivityShowsSymbolAndShortText() {
        let muted = ListeningAttributes.ContentState(muted: true)
        let live = ListeningAttributes.ContentState(muted: false)
        XCTAssertEqual([muted.symbol, live.symbol], ["mic.slash.fill", "mic.fill"])
        XCTAssertEqual([muted.shortLabel, live.shortLabel], ["Muted", "Live"])
        XCTAssertNotNil(UIImage(systemName: muted.symbol))
        XCTAssertNotNil(UIImage(systemName: live.symbol))
    }

    func testDiagnosticsLine() {
        XCTAssertEqual(VoiceSession.diagnosticsLine(build: "8", states: []), "build 8 · activities 0")
        XCTAssertEqual(VoiceSession.diagnosticsLine(build: "8", states: ["active", "ended"]),
                       "build 8 · activities 2 (active, ended)")
        // O-0015: the last error stays in the footer so a screenshot names the failure.
        XCTAssertEqual(VoiceSession.diagnosticsLine(build: "8", states: [], lastFailure: "03:58 timed out"),
                       "build 8 · activities 0 · last error 03:58 timed out")
    }

    func testReconnectDelayImmediateOnTap() {
        XCTAssertEqual(reconnectDelay(attempt: 0, immediate: true), 0)
        XCTAssertEqual(reconnectDelay(attempt: 1, immediate: true), 2)
    }

    func testUploadMimeFromExtension() {
        XCTAssertEqual(Upload.mime(for: URL(fileURLWithPath: "/x/Report.PDF")), "application/pdf")
        XCTAssertEqual(Upload.mime(for: URL(fileURLWithPath: "/x/blob")), "application/octet-stream")
    }

    // O-0076: after a phone call the app stayed dead until a force restart.
    func testAudioRecoveryAfterPhoneCall() {
        var r = AudioRecovery()
        XCTAssertEqual(r.handle(.interruptionBegan, mic: .listening, room: .up), .none)
        XCTAssertTrue(r.interrupted)
        XCTAssertEqual(r.handle(.interruptionEnded, mic: .listening, room: .up), .restartAudio)
        XCTAssertFalse(r.interrupted)
        // the room dropped during the call: reconnect
        _ = r.handle(.interruptionBegan, mic: .muted, room: .up)
        XCTAssertEqual(r.handle(.interruptionEnded, mic: .muted, room: .down), .reconnect)
    }

    func testAudioRecoveryWithoutEndedNotification() {
        var r = AudioRecovery()
        _ = r.handle(.interruptionBegan, mic: .listening, room: .up)
        // iOS never sent .ended; the call ending / a route change / foreground recovers once
        XCTAssertEqual(r.handle(.routeChanged, mic: .listening, room: .up), .restartAudio)
        XCTAssertEqual(r.handle(.routeChanged, mic: .listening, room: .up), .none)
        _ = r.handle(.interruptionBegan, mic: .listening, room: .up)
        XCTAssertEqual(r.handle(.foreground, mic: .listening, room: .up), .restartAudio)
        _ = r.handle(.interruptionBegan, mic: .listening, room: .up)
        XCTAssertEqual(r.handle(.callEnded, mic: .listening, room: .up), .restartAudio)
    }

    func testAudioRecoveryLeavesHealthyOrIdleAlone() {
        var r = AudioRecovery()
        XCTAssertEqual(r.handle(.routeChanged, mic: .listening, room: .up), .none) // headphones plugged in
        XCTAssertEqual(r.handle(.foreground, mic: .listening, room: .up), .none)
        XCTAssertEqual(r.handle(.foreground, mic: .listening, room: .down), .reconnect) // suspended in background
        XCTAssertEqual(r.handle(.mediaServicesReset, mic: .muted, room: .up), .reconnect)
        _ = r.handle(.interruptionBegan, mic: .idle, room: .down)
        XCTAssertEqual(r.handle(.interruptionEnded, mic: .idle, room: .down), .none)
        XCTAssertEqual(r.handle(.mediaServicesReset, mic: .idle, room: .down), .none)
    }

    // O-0078: pause speaking + lock-screen controls.
    func testSpeechPacketForRelay() throws {
        for (paused, action) in [(true, "pause"), (false, "resume")] {
            let p = speechPacket(paused: paused)
            XCTAssertEqual(try JSONSerialization.jsonObject(with: p.data) as? [String: String], ["action": action])
            XCTAssertEqual([p.topic, p.destination], ["control", "relay"])
            XCTAssertTrue(p.reliable)
        }
    }

    // O-0373: pause from the first ring; restart only if iOS interrupted us.
    func testDeclinedCallLeavesAudioAlone() {
        var r = AudioRecovery()
        XCTAssertEqual(r.handle(.callBegan, mic: .listening, room: .up), .none)
        XCTAssertTrue(r.held)
        XCTAssertEqual(r.handle(.routeChanged, mic: .listening, room: .up), .none)
        XCTAssertEqual(r.handle(.callEnded, mic: .listening, room: .up), .none)
        XCTAssertFalse(r.held)
    }

    func testAnsweredCallRestartsAfterItEnds() {
        var r = AudioRecovery()
        _ = r.handle(.callBegan, mic: .listening, room: .up)
        _ = r.handle(.interruptionBegan, mic: .listening, room: .up)
        XCTAssertEqual(r.handle(.interruptionEnded, mic: .listening, room: .up), .none)
        XCTAssertTrue(r.held)
        XCTAssertEqual(r.handle(.callEnded, mic: .listening, room: .up), .restartAudio)
        XCTAssertFalse(r.held)
    }

    func testVoiceStartedDuringACallRestartsAfterIt() {
        var r = AudioRecovery()
        r.interrupted = true // connect() during a call
        _ = r.handle(.callBegan, mic: .listening, room: .up)
        XCTAssertEqual(r.handle(.callEnded, mic: .listening, room: .up), .restartAudio)
    }

    func testPauseSaysWhyOnlyWhenPausing() throws {
        for (paused, want) in [(true, ["action": "pause", "why": "call"]), (false, ["action": "resume"])] {
            let p = speechPacket(paused: paused, why: "call")
            XCTAssertEqual(try JSONSerialization.jsonObject(with: p.data) as? [String: String], want)
        }
    }

    func testLiveActivityControlsAndSettings() {
        var s = ListeningAttributes.ContentState(muted: false)
        XCTAssertEqual([s.muteButton, s.pauseButton, s.pauseSymbol], ["Mute", "Pause", "pause.fill"])
        XCTAssertTrue(s.controls && s.status && !s.paused) // Settings default on
        s.muted = true
        s.paused = true
        XCTAssertEqual([s.muteButton, s.pauseButton, s.pauseSymbol], ["Unmute", "Resume", "play.fill"])
        XCTAssertNotNil(UIImage(systemName: s.pauseSymbol))
        XCTAssertTrue(activityWanted(controls: true, status: false))
        XCTAssertTrue(activityWanted(controls: false, status: true))
        XCTAssertFalse(activityWanted(controls: false, status: false))
    }

    // The QR/CLI scheme: build setting first, else the first word of the display name.
    func testAppSlug() {
        XCTAssertEqual(slug("Handby Voice", plist: nil), "handby")
        XCTAssertEqual(slug("Handby Voice", plist: "$(APP_SLUG)"), "handby")
        XCTAssertEqual(slug("Foo", plist: ""), "foo")
        XCTAssertEqual(slug("Foo Bar", plist: "baz"), "baz")
    }

    // O-0118: AirPods stem press. iOS mutes the uplink and plays its tone itself; the app follows.
    func testFollowSystemMute() {
        XCTAssertNil(followSystemMute(true, state: .idle)) // voice off: nothing to mute
        XCTAssertEqual(followSystemMute(true, state: .listening), .muted)
        XCTAssertEqual(followSystemMute(false, state: .muted), .listening)
        XCTAssertNil(followSystemMute(true, state: .muted)) // already there (echo of our own setInputMuted)
        XCTAssertNil(followSystemMute(false, state: .listening))
    }

    // O-0118: "Hey Siri, talk to <app>" starts voice or unmutes; it never mutes or stops.
    func testSiriStartNeverMutes() {
        XCTAssertTrue(startNeedsToggle(.idle))
        XCTAssertTrue(startNeedsToggle(.muted))
        XCTAssertFalse(startNeedsToggle(.listening))
    }

    // O-0118: Siri also knows the app by its one-word name ("talk to Handby" for "Handby Voice").
    func testSiriKnowsShortAppName() {
        let names = Bundle(for: VoiceSession.self).object(forInfoDictionaryKey: "INAlternativeAppNames") as? [[String: String]]
        let first = names?.first?["INAlternativeAppName"] ?? ""
        XCTAssertFalse(first.isEmpty)
        XCTAssertFalse(first.contains("$("), "build setting not expanded: \(first)")
    }

    func testReconnectDelayCaps() {
        XCTAssertEqual((0 ... 7).map { reconnectDelay(attempt: $0) }, [1, 2, 4, 8, 16, 30, 30, 30])
    }
}
