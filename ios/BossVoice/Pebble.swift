import SwiftUI
#if canImport(UIKit)
import UIKit
#endif

/// Direction A "Pebble" (O-0103/O-0108): warm paper / warm black, coral accent, Fraunces + DM Sans
/// (bundled in Fonts/, SIL OFL 1.1, licences beside them; registered with UIAppFonts in Info.plist).
enum Pebble {
    // O-0207 colours: sampled from the orb app icon; dark bg is the icon's own background. Text pairs pass WCAG AA.
    static let bg = dynamic(light: 0xF5F1EA, dark: 0x090808)
    static let ink = dynamic(light: 0x221D19, dark: 0xF7EDE3)
    static let soft = dynamic(light: 0x6E655D, dark: 0xA8988B)
    static let card = dynamic(light: 0xFFFAF3, dark: 0x1A1311)
    static let line = dynamic(light: 0xE7DFD3, dark: 0x2D201A)
    static let btn = dynamic(light: 0xEBE4D9, dark: 0x241A16)
    static let accent = Color(hex: 0xFB724B)
    static let ok = dynamic(light: 0x36714F, dark: 0x6FAE8C)
    static let offline = dynamic(light: 0x8C847C, dark: 0x857B73)
    /// Text and symbols on accent: white on the orb coral is 2.9:1, this is 7.25:1.
    static let onAccent = Color(hex: 0x090808)

    /// Fraunces for titles, DM Sans for everything else. relativeTo: keeps Dynamic Type working.
    static func display(_ size: CGFloat, _ style: Font.TextStyle = .largeTitle) -> Font {
        .custom("Fraunces", size: size, relativeTo: style).weight(.medium)
    }

    static func body(_ size: CGFloat = 16, _ style: Font.TextStyle = .body) -> Font {
        .custom("DM Sans", size: size, relativeTo: style)
    }

    private static func dynamic(light: UInt32, dark: UInt32) -> Color {
        #if canImport(UIKit)
        Color(uiColor: UIColor { $0.userInterfaceStyle == .dark ? UIColor(hex: dark) : UIColor(hex: light) })
        #else
        Color(hex: light) // ponytail: macOS only type-checks this file; the app is iOS
        #endif
    }
}

extension Color {
    init(hex: UInt32, opacity: Double = 1) {
        self.init(.sRGB, red: Double(hex >> 16 & 0xFF) / 255, green: Double(hex >> 8 & 0xFF) / 255,
                  blue: Double(hex & 0xFF) / 255, opacity: opacity)
    }
}

#if canImport(UIKit)
extension UIColor {
    convenience init(hex: UInt32) {
        self.init(red: CGFloat(hex >> 16 & 0xFF) / 255, green: CGFloat(hex >> 8 & 0xFF) / 255,
                  blue: CGFloat(hex & 0xFF) / 255, alpha: 1)
    }
}
#endif

/// The round 64 pt control with its caption underneath (Mute / Pause voice / Stop agent).
struct RoundControl: View {
    let title: String
    let symbol: String
    var hot = false
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            VStack(spacing: 8) {
                Image(systemName: symbol)
                    .font(.system(size: 22, weight: .medium))
                    .frame(width: 64, height: 64)
                    .foregroundStyle(hot ? Pebble.onAccent : Pebble.ink)
                    .background(Circle().fill(hot ? Pebble.accent : Pebble.btn))
                Text(title).font(Pebble.body(13, .caption)).foregroundStyle(Pebble.soft)
            }
        }
        .buttonStyle(.plain)
        .accessibilityLabel(title)
    }
}
