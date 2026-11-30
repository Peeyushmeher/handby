import UserNotifications
import XCTest
@testable import BossVoice

/// O-0137: tapping a notification crashed the app (async delegate thunk finished on a background thread).
final class NotificationTapTests: XCTestCase {
    func testOnlyTheDisconnectedNoticeReconnects() {
        XCTAssertTrue(VoiceSession.reconnectsOnTap("voice-disconnected"))
        XCTAssertFalse(VoiceSession.reconnectsOnTap("something-else"))
    }

}
