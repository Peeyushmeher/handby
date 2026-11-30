@testable import BossVoice
import XCTest

@MainActor
final class ShowInboxTests: XCTestCase {
    private func freshDir() -> URL {
        FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    }

    func testAddPersistsAndReloads() {
        let dir = freshDir()
        let inbox = ShowInbox(dir: dir)
        inbox.add(id: "a.png", caption: "first")
        inbox.add(id: "b.pdf", caption: "second")
        XCTAssertEqual(inbox.items.map(\.id), ["b.pdf", "a.png"])
        let again = ShowInbox(dir: dir)
        XCTAssertEqual(again.items.map(\.id), ["b.pdf", "a.png"])
        XCTAssertEqual(again.items.map(\.caption), ["second", "first"])
    }

    func testDuplicateIdIgnored() {
        let inbox = ShowInbox(dir: freshDir())
        inbox.add(id: "a.png", caption: "x")
        inbox.add(id: "a.png", caption: "x")
        XCTAssertEqual(inbox.items.count, 1)
    }

    func testRemoveDeletesFileAndEntry() throws {
        let dir = freshDir()
        let inbox = ShowInbox(dir: dir)
        inbox.add(id: "a.png", caption: "")
        let item = try XCTUnwrap(inbox.items.first)
        try Data([1, 2, 3]).write(to: inbox.url(for: item))
        inbox.remove(item)
        XCTAssertFalse(FileManager.default.fileExists(atPath: inbox.url(for: item).path))
        XCTAssertEqual(ShowInbox(dir: dir).items, [])
    }

    func testCorruptIndexLoadsEmpty() throws {
        let dir = freshDir()
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        try Data("nope".utf8).write(to: dir.appendingPathComponent("items.json"))
        XCTAssertEqual(ShowInbox(dir: dir).items, [])
    }
}
