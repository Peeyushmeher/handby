@testable import BossVoice
import UIKit
import XCTest

final class UploadTests: XCTestCase {
    func testJpegFromPng() throws {
        let png = try XCTUnwrap(UIGraphicsImageRenderer(size: CGSize(width: 4, height: 4)).image { ctx in
            UIColor.red.setFill()
            ctx.fill(CGRect(x: 0, y: 0, width: 4, height: 4))
        }.pngData())
        let jpg = try XCTUnwrap(Upload.jpeg(png))
        XCTAssertEqual(Array(jpg.prefix(2)), [0xFF, 0xD8])
    }

    func testJpegRejectsGarbage() {
        XCTAssertNil(Upload.jpeg(Data("nope".utf8)))
    }

    func testScreenRecordingsGoTheFileWay() {
        XCTAssertTrue(Upload.isVideo([.mpeg4Movie]))
        XCTAssertTrue(Upload.isVideo([.quickTimeMovie, .jpeg]))
        XCTAssertFalse(Upload.isVideo([.jpeg, .heic]))
        XCTAssertEqual(Upload.maxBytes, 100 * 1024 * 1024)
    }

    func testReturnSendsButPastedLinesDoNot() {
        XCTAssertTrue(Keyboard.returnTyped(old: "hi", new: "hi\n"))
        XCTAssertTrue(Keyboard.returnTyped(old: "", new: "\n"))          // empty: closes the keyboard
        XCTAssertFalse(Keyboard.returnTyped(old: "hi", new: "hi!"))
        XCTAssertFalse(Keyboard.returnTyped(old: "", new: "a\nb"))       // a paste with lines is kept as typed
    }
}
