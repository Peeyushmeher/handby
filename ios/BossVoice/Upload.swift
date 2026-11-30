import CoreTransferable
import UIKit
import UniformTypeIdentifiers

/// Phone -> boss photos, files and text. Photos are always JPEG: the boss's Read tool can't open HEIC.
enum Upload {
    static let topic = "upload"
    static let maxBytes = 100 * 1024 * 1024 // relay SHOW_MAX_BYTES

    static func jpeg(_ data: Data) -> Data? {
        UIImage(data: data)?.jpegData(compressionQuality: 0.85)
    }

    static func mime(for url: URL) -> String {
        UTType(filenameExtension: url.pathExtension)?.preferredMIMEType ?? "application/octet-stream"
    }
}

extension Upload {
    /// Screen recordings and videos from the photo picker go the File way (sent as the file, up to maxBytes).
    static func isVideo(_ types: [UTType]) -> Bool { types.contains { $0.conforms(to: .movie) } }
}

/// A picked video, copied to a temp file (never loaded whole into memory by the picker).
struct PickedMovie: Transferable {
    let url: URL

    static var transferRepresentation: some TransferRepresentation {
        FileRepresentation(importedContentType: .movie) { received in
            let copy = FileManager.default.temporaryDirectory
                .appendingPathComponent(UUID().uuidString + "-" + received.file.lastPathComponent)
            try FileManager.default.copyItem(at: received.file, to: copy)
            return Self(url: copy)
        }
    }
}

/// The text field is multi-line, so Return types a newline. One newline typed (not pasted) = "send".
enum Keyboard {
    static func returnTyped(old: String, new: String) -> Bool {
        new.count == old.count + 1 && new.filter { $0 == "\n" }.count == old.filter { $0 == "\n" }.count + 1
    }
}
