import SwiftUI

/// What the orb is doing; the Live Activity carries it as a string, so it is Codable.
enum OrbMode: String, Codable, Hashable {
    case idle, waking, listening, heard, thinking, working, ready, speaking, muted, offline, reconnecting, reconnected

    var grey: Bool { self == .muted || self == .offline || self == .reconnecting }
}

/// The Pebble orb (port of .boss/al-designer-1/orb.js drawPebble): a coral blob with a drifting sage lobe.
/// `level` is read every frame (0...1, real loudness from LiveKit); it is smoothed here.
struct PebbleOrb: View {
    var mode: OrbMode
    var level: () -> Double = { 0 }
    /// false = one still frame (Live Activity, Reduce Motion).
    var animated = true

    @Environment(\.colorScheme) private var scheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var modeStart = Date()
    @State private var smooth = Smoother()

    var body: some View {
        Group {
            if animated, !reduceMotion {
                TimelineView(.animation) { tl in canvas(tl.date) }
            } else {
                canvas(modeStart.addingTimeInterval(3))
            }
        }
        .onChange(of: mode) { _, _ in modeStart = Date() }
        .accessibilityHidden(true)
    }

    private func canvas(_ date: Date) -> some View {
        let lv = smooth.next(mode == .muted || mode.grey ? 0 : level())
        let t = date.timeIntervalSinceReferenceDate.truncatingRemainder(dividingBy: 10_000)
        let phase = max(0, date.timeIntervalSince(modeStart))
        let dark = scheme == .dark
        return Canvas { ctx, size in
            OrbDrawing(mode: mode, t: t, phase: phase, lv: lv, dark: dark).draw(&ctx, s: min(size.width, size.height))
        }
    }
}

/// Exponential smoothing of the coarse LiveKit levels (they arrive a few times a second).
final class Smoother {
    private var v = 0.0
    func next(_ target: Double) -> Double {
        v += (min(1, max(0, target)) - v) * 0.12
        return v
    }
}

struct OrbDrawing {
    let mode: OrbMode
    let t: Double
    /// Seconds since the mode started: one-shot motions (bloom, bounce, ripple, inhale) run on this.
    let phase: Double
    let lv: Double
    let dark: Bool

    private static let amp: [OrbMode: Double] = [.idle: 0.025, .listening: 0.05, .speaking: 0.07, .muted: 0.008,
        .offline: 0.004, .reconnecting: 0.012, .reconnected: 0.03, .heard: 0.03, .waking: 0.03, .thinking: 0.018,
        .working: 0.022, .ready: 0.035]
    private static let speed: [OrbMode: Double] = [.idle: 0.5, .listening: 1.0, .speaking: 1.7, .muted: 0.15,
        .offline: 0.1, .reconnecting: 0.4, .reconnected: 1.0, .heard: 1.0, .waking: 1.0, .thinking: 2.6,
        .working: 1.4, .ready: 0.8]
    private static let coral = (r: 232.0 / 255, g: 96.0 / 255, b: 63.0 / 255)

    private func accent(_ a: Double) -> Color { Color(.sRGB, red: Self.coral.r, green: Self.coral.g, blue: Self.coral.b, opacity: a) }

    private var scale: Double {
        switch mode {
        case .waking:
            let p = min(1, phase / 0.9)
            return 0.15 + 0.85 * (1 - pow(1 - p, 3)) + 0.06 * sin(p * .pi)
        case .offline: return 0.82
        case .reconnecting: return 0.86 + 0.03 * sin(t * 2)
        case .heard, .reconnected: return 1 + 0.08 * exp(-phase * 5) * cos(phase * 14)
        case .thinking: return 0.9 + 0.015 * sin(t * 3)
        case .working: return 0.9
        case .ready: return 0.92 + 0.1 * sin(min(1, phase / 1.6) * .pi / 2)
        default: return 1
        }
    }

    private func radius(_ th: Double, seed: Double) -> Double {
        let a = (Self.amp[mode] ?? 0.03) + lv * (mode == .speaking ? 0.09 : 0.06)
        let w = Self.speed[mode] ?? 1
        return 1 + a * sin(2 * th + w * t + seed)
            + a * 0.7 * sin(3 * th - w * t * 1.3 + seed * 2.1)
            + a * 0.45 * sin(5 * th + w * t * 1.9 + seed * 0.7)
            + a * 0.25 * sin(7 * th - w * t * 2.6 + seed * 1.6)
    }

    private func blob(_ c: CGPoint, _ r: Double) -> Path {
        Path { p in
            let n = 120
            for i in 0 ... n {
                let th = Double(i) / Double(n) * 2 * .pi
                let rr = r * radius(th, seed: 0.3)
                let pt = CGPoint(x: c.x + rr * cos(th), y: c.y + rr * sin(th))
                if i == 0 { p.move(to: pt) } else { p.addLine(to: pt) }
            }
            p.closeSubpath()
        }
    }

    private func ring(_ c: CGPoint, _ r: Double, from a0: Double = 0, to a1: Double = 2 * .pi) -> Path {
        Path { $0.addArc(center: c, radius: r, startAngle: .radians(a0), endAngle: .radians(a1), clockwise: false) }
    }

    func draw(_ ctx: inout GraphicsContext, s: Double) {
        let c = CGPoint(x: s / 2, y: s / 2)
        let breathe = 1 + 0.02 * sin(t * 1.2) + lv * 0.06
        let R = s * 0.34 * breathe * (mode == .muted ? 0.9 : 1) * scale
        let grey = mode.grey
        let rect = CGRect(x: 0, y: 0, width: s, height: s)

        // soft halo
        let haloIn = grey ? Color(.sRGB, red: 150 / 255, green: 140 / 255, blue: 130 / 255, opacity: 0.18)
            : Color(.sRGB, red: 1, green: 140 / 255, blue: 90 / 255, opacity: 0.22 + lv * 0.25)
        ctx.fill(Path(rect), with: .radialGradient(
            Gradient(colors: [haloIn, Color(.sRGB, red: 1, green: 140 / 255, blue: 90 / 255, opacity: 0)]),
            center: c, startRadius: R * 0.6, endRadius: R * 1.6))

        // body: highlight drifts around the top
        let ang = t * 0.4
        let hl = CGPoint(x: c.x + cos(ang) * R * 0.35, y: c.y - R * 0.35 + sin(ang) * R * 0.15)
        let stops: [Gradient.Stop] = grey
            ? [.init(color: Color(hex: dark ? 0x7D7670 : 0xE9E3DC), location: 0),
               .init(color: Color(hex: dark ? 0x3A3632 : 0xBDB4AA), location: 1)]
            : [.init(color: Color(hex: 0xFFF1E2), location: 0), .init(color: Color(hex: 0xFFB183), location: 0.35),
               .init(color: Color(hex: 0xF2694C), location: 0.75), .init(color: Color(hex: 0xC8483F), location: 1)]
        let body = blob(c, R)
        ctx.fill(body, with: .radialGradient(Gradient(stops: stops), center: hl, startRadius: R * 0.05, endRadius: R * 1.45))

        if !grey {
            // the cooler sage lobe drifting inside: the "life" layer
            var inner = ctx
            inner.clip(to: body)
            let lobe = CGPoint(x: c.x + cos(-t * 0.7) * R * 0.45, y: c.y + R * 0.45 + sin(-t * 0.7) * R * 0.2)
            let sage = Color(.sRGB, red: 150 / 255, green: 200 / 255, blue: 170 / 255, opacity: 0.85)
            inner.fill(Path(rect), with: .radialGradient(Gradient(colors: [sage, sage.opacity(0)]),
                                                         center: lobe, startRadius: 0, endRadius: R * (0.8 + lv * 0.3)))
        }
        extras(&ctx, c, R)
    }

    private func extras(_ ctx: inout GraphicsContext, _ c: CGPoint, _ R: Double) {
        let grey = Color(.sRGB, red: 150 / 255, green: 150 / 255, blue: 150 / 255, opacity: 1)
        switch mode {
        case .waking:
            let p = min(1, phase / 1.4)
            if p < 1 { ctx.stroke(ring(c, R * (0.6 + p * 0.9)), with: .color(accent(0.7 * (1 - p))), lineWidth: 3) }
        case .offline:
            ctx.stroke(ring(c, R * 1.25), with: .color(grey.opacity(0.6)), style: StrokeStyle(lineWidth: 2, dash: [4, 7]))
        case .reconnecting:
            ctx.stroke(ring(c, R * 1.25, from: t * 1.4, to: t * 1.4 + 0.9), with: .color(grey.opacity(0.8)),
                       style: StrokeStyle(lineWidth: 2.5, lineCap: .round))
        case .heard, .reconnected:
            let p = phase / 1.6
            if p < 1 { ctx.stroke(ring(c, R * (1.05 + p * 0.5)), with: .color(accent(0.5 * (1 - p))), lineWidth: 2) }
        case .working:
            for i in 0 ..< 3 {
                let th = t * 1.6 + Double(i) * 2.094
                let tap = pow(max(0, sin(t * 11 + Double(i) * 2.2)), 6) // little key-tap hops
                let rr = R * (1.28 + tap * 0.08)
                let d = R * (0.045 + tap * 0.02)
                let p = CGPoint(x: c.x + rr * cos(th), y: c.y + rr * sin(th))
                ctx.fill(Path(ellipseIn: CGRect(x: p.x - d, y: p.y - d, width: 2 * d, height: 2 * d)),
                         with: .color(accent(0.55 + tap * 0.45)))
            }
        case .thinking:
            ctx.stroke(ring(c, R * 1.22, from: t * 2.2, to: t * 2.2 + 1.2), with: .color(accent(0.6)),
                       style: StrokeStyle(lineWidth: 2.5, lineCap: .round))
        default: break
        }
    }
}
