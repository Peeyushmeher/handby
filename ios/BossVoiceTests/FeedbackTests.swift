import XCTest
@testable import BossVoice

@MainActor
final class FeedbackTests: XCTestCase {
    override func setUp() { AppLog.clear() }

    func testLogKeepsOnlyTheNewestLines() {
        for i in 0 ..< AppLog.limit + 5 { AppLog.record("line \(i)") }
        XCTAssertEqual(AppLog.lines.count, AppLog.limit)
        XCTAssertTrue(AppLog.lines.first!.hasSuffix("line 5"))
        XCTAssertTrue(AppLog.lines.last!.hasSuffix("line \(AppLog.limit + 4)"))
    }

    func testReportHasVersionDeviceAndLog() {
        let r = FeedbackReport(what: "it stopped hearing me", how: "", version: "1.0", build: "12",
                               device: "iPhone16,2", system: "18.1", log: ["10:00:00 mic listening"])
        XCTAssertEqual(r.subject, "\(appName) feedback (1.0 build 12)")
        for s in ["it stopped hearing me", "(not filled in)", "App: 1.0 (build 12)", "Device: iPhone16,2",
                  "iOS: 18.1", "Recent app log (1 lines)", "10:00:00 mic listening"] {
            XCTAssertTrue(r.body.contains(s), s)
        }
    }

    func testSessionEventsLandInTheLog() {
        AppLog.record("error: boom")
        XCTAssertTrue(FeedbackReport.current(what: " x ", how: "").body.contains("error: boom"))
        XCTAssertEqual(FeedbackReport.current(what: " x ", how: "").what, "x")
    }
}
