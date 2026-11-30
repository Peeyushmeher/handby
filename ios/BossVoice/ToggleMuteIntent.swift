import AppIntents

/// O-0118 Siri: start a listening session hands-free (or unmute). A LiveActivityIntent like ToggleMuteIntent, so
/// it runs in the app's process in the background (the voice Live Activity starts with it) and works while locked.
struct StartVoiceIntent: LiveActivityIntent {
    static let title: LocalizedStringResource = "Talk"
    static let description = IntentDescription("Start voice with your computer, hands-free.")
    static let authenticationPolicy: IntentAuthenticationPolicy = .alwaysAllowed

    @MainActor
    func perform() async throws -> some IntentResult {
        await VoiceSession.shared.start()
        return .result()
    }
}

/// Makes both actions show up in Settings → Action Button → Shortcut and in Shortcuts without the user building one.
/// The intents live in ControlIntents.swift (shared with the widget extension).
struct BossVoiceShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        // O-0118 "Hey Siri, talk to Handby". Every phrase must hold the app name token; it also matches the
        // INAlternativeAppNames synonym (the one-word slug, Info.plist). Listed first: Spotlight shows the first.
        AppShortcut(
            intent: StartVoiceIntent(),
            phrases: ["Talk to \(.applicationName)", "Start \(.applicationName)", "Open \(.applicationName) voice",
                      "Hey \(.applicationName)"],
            shortTitle: "Talk",
            systemImageName: "waveform"
        )
        AppShortcut(
            intent: ToggleMuteIntent(),
            phrases: ["Toggle \(.applicationName) mute"],
            shortTitle: "Toggle mute",
            systemImageName: "mic"
        )
        AppShortcut(
            intent: TogglePauseIntent(),
            phrases: ["Pause \(.applicationName)", "Resume \(.applicationName)"],
            shortTitle: "Pause speaking",
            systemImageName: "pause"
        )
    }
}
