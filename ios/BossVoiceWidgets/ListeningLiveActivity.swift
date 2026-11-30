import ActivityKit
import AppIntents
import SwiftUI
import WidgetKit

@main
struct BossVoiceWidgets: WidgetBundle {
    var body: some Widget {
        ListeningLiveActivity()
        ControlsWidget()
        MuteControl()
        PauseControl()
    }
}

struct ListeningLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: ListeningAttributes.self) { context in
            LockScreenView(state: context.state)
                .padding(14)
                .activityBackgroundTint(Color(hex: 0x1E1410).opacity(0.75))
                .activitySystemActionForegroundColor(.white)
        } dynamicIsland: { context in
            let s = context.state
            return DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    if s.status { MiniOrb(state: s, size: 40) }
                }
                DynamicIslandExpandedRegion(.center) {
                    if s.status { StatusText(state: s) }
                }
                DynamicIslandExpandedRegion(.bottom) {
                    if s.controls { ControlButtons(state: s) }
                }
            } compactLeading: {
                if s.status { MiniOrb(state: s, size: 22) }
            } compactTrailing: {
                if s.status {
                    if let since = s.since {
                        Text(since, style: .timer).monospacedDigit().frame(maxWidth: 44)
                            .font(.caption2.bold()).foregroundStyle(Pebble.accent)
                    } else {
                        Text(s.paused ? "Paused" : s.shortLabel).font(.caption2.bold()).foregroundStyle(tint(s))
                    }
                }
            } minimal: {
                if s.status { MiniOrb(state: s, size: 22) }
            }
            .keylineTint(tint(s))
        }
    }
}

/// O-0108 Lock Screen bar: still Pebble orb, the status words, the timer, Mute + Pause (each per Settings).
private struct LockScreenView: View {
    let state: ListeningAttributes.ContentState
    var body: some View {
        HStack(spacing: 12) {
            if state.status {
                MiniOrb(state: state, size: 52)
                StatusText(state: state)
            }
            Spacer(minLength: 0)
            if state.controls { ControlButtons(state: state) }
        }
        .foregroundStyle(.white)
    }
}

/// "Searching 3 sites" over "0:24 · Studio PC".
private struct StatusText: View {
    let state: ListeningAttributes.ContentState
    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(state.paused ? "Speech paused" : state.title)
                .font(Pebble.body(17, .headline).weight(.semibold)).lineLimit(1)
            HStack(spacing: 4) {
                if let since = state.since {
                    Text(since, style: .timer).monospacedDigit()
                    if !state.pcName.isEmpty { Text("·") }
                }
                Text(state.pcName)
            }
            .font(Pebble.body(13, .caption)).opacity(0.7).lineLimit(1)
        }
    }
}

/// A still frame of the Pebble orb (Live Activities don't animate a Canvas).
private struct MiniOrb: View {
    let state: ListeningAttributes.ContentState
    let size: CGFloat
    var body: some View {
        PebbleOrb(mode: state.orb, animated: false).frame(width: size, height: size)
    }
}

/// Mute/Unmute and, right beside it, Pause/Resume speaking. Round, like the app. Buttons run the App Intents.
private struct ControlButtons: View {
    let state: ListeningAttributes.ContentState
    var body: some View {
        HStack(spacing: 8) {
            Button(intent: ToggleMuteIntent()) { round(state.muted ? "mic.fill" : "mic.slash.fill", hot: state.muted) }
                .accessibilityLabel(state.muteButton)
            Button(intent: TogglePauseIntent()) { round(state.pauseSymbol, hot: state.paused) }
                .accessibilityLabel(state.pauseButton)
        }
        .buttonStyle(.plain)
    }

    private func round(_ symbol: String, hot: Bool) -> some View {
        Image(systemName: symbol)
            .font(.system(size: 18, weight: .medium))
            .foregroundStyle(hot ? Pebble.onAccent : Color.white)
            .frame(width: 46, height: 46)
            .background(Circle().fill(hot ? Pebble.accent : Color.white.opacity(0.14)))
    }
}

private func tint(_ state: ListeningAttributes.ContentState) -> Color {
    state.orb.grey ? Pebble.offline : Pebble.accent
}

// MARK: - Home Screen / Lock Screen widget (ponytail: static labels; the widget can't see the live state)

struct ControlsWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "controls", provider: StaticProvider()) { _ in
            VStack(spacing: 6) {
                Button(intent: ToggleMuteIntent()) { Label("Mic", systemImage: "mic.fill") }
                Button(intent: TogglePauseIntent()) { Label("Pause", systemImage: "pause.fill") }
            }
            .font(.caption.bold())
            .containerBackground(.fill.tertiary, for: .widget)
        }
        .configurationDisplayName("Voice controls")
        .description("Mute or unmute the mic, pause or resume speaking.")
        .supportedFamilies([.systemSmall, .accessoryRectangular])
    }
}

struct StaticProvider: TimelineProvider {
    struct Entry: TimelineEntry { let date = Date() }
    func placeholder(in _: Context) -> Entry { Entry() }
    func getSnapshot(in _: Context, completion: @escaping (Entry) -> Void) { completion(Entry()) }
    func getTimeline(in _: Context, completion: @escaping (Timeline<Entry>) -> Void) {
        completion(Timeline(entries: [Entry()], policy: .never))
    }
}

// MARK: - Control Center / Lock Screen controls (iOS 18; the deployment target is 18.0)

struct MuteControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "mute") {
            ControlWidgetButton(action: ToggleMuteIntent()) { Label("Mic", systemImage: "mic.fill") }
        }
        .displayName("Mute / unmute")
    }
}

struct PauseControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "pause") {
            ControlWidgetButton(action: TogglePauseIntent()) { Label("Pause speaking", systemImage: "pause.fill") }
        }
        .displayName("Pause / resume speaking")
    }
}
