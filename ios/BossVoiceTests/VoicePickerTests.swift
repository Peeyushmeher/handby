import XCTest
@testable import BossVoice

/// O-0146: Settings > Assistant voice sends {"action":"voice","voice":id,"preview":bool} on topic `control`.
final class VoicePickerTests: XCTestCase {
    func testPacket() throws {
        let p = voicePacket("butler", preview: true)
        XCTAssertEqual(p.topic, "control")
        XCTAssertEqual(p.destination, "relay")
        let m = try XCTUnwrap(JSONSerialization.jsonObject(with: p.data) as? [String: Any])
        XCTAssertEqual(m["action"] as? String, "voice")
        XCTAssertEqual(m["voice"] as? String, "butler")
        XCTAssertEqual(m["preview"] as? Bool, true)
        XCTAssertEqual((try JSONSerialization.jsonObject(with: voicePacket("heart", preview: false).data)
            as? [String: Any])?["preview"] as? Bool, false)
    }

    func testTeachPackets() throws {
        let start = try XCTUnwrap(JSONSerialization.jsonObject(with: learnPacket("payment sheet").data) as? [String: Any])
        XCTAssertEqual(start["action"] as? String, "learn")
        XCTAssertEqual(start["name"] as? String, "payment sheet")
        let stop = try XCTUnwrap(JSONSerialization.jsonObject(with: learnPacket(nil).data) as? [String: Any])
        XCTAssertEqual(stop["stop"] as? Bool, true)
        XCTAssertEqual(learnPacket(nil).topic, "control")
    }

    func testFiveVoices() {
        XCTAssertEqual(assistantVoices.map(\.id), ["heart", "bella", "michael", "fenrir", "butler"])
    }
}
