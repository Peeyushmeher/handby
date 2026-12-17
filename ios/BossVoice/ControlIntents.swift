import AppIntents

// Compiled into the app AND the widget extension: Live Activity / widget / Control Center buttons need the
// type there. LiveActivityIntent makes iOS run perform() in the app's process, so the extension's copy is empty.

/// Action Button, Shortcuts, Lock Screen, widget, Control Center: start voice, or mute/unmute the mic.
/// Not an AudioRecordingIntent: that made iOS draw one system pill per run in the Dynamic Island.
struct ToggleMuteIntent: LiveActivityIntent {
    static let title: LocalizedStringResource = "Toggle mute"
    static let description = IntentDescription("Start voice, or mute/unmute the mic.")
    /// Runs from the Lock Screen without Face ID: it reads only the Keychain pairing
    /// (AfterFirstUnlockThisDeviceOnly) and UserDefaults, both readable while locked once the phone has been unlocked
    /// since its restart. Before that first unlock the pairing can't be read and a press does nothing.
    static let authenticationPolicy: IntentAuthenticationPolicy = .alwaysAllowed

    @MainActor
    func perform() async throws -> some IntentResult {
        #if !WIDGET_EXTENSION
            await VoiceSession.shared.toggle()
        #endif
        return .result()
    }
}

/// "Stop talking until I'm done": the computer holds its speech (and new replies) until Resume.
struct TogglePauseIntent: LiveActivityIntent {
    static let title: LocalizedStringResource = "Pause / resume speaking"
    static let description = IntentDescription("The computer stops talking and holds its replies until you resume.")
    /// Runs from the Lock Screen without Face ID: it reads only the Keychain pairing
    /// (AfterFirstUnlockThisDeviceOnly) and UserDefaults, both readable while locked once the phone has been unlocked
    /// since its restart. Before that first unlock the pairing can't be read and a press does nothing.
    static let authenticationPolicy: IntentAuthenticationPolicy = .alwaysAllowed

    @MainActor
    func perform() async throws -> some IntentResult {
        #if !WIDGET_EXTENSION
            await VoiceSession.shared.togglePause()
        #endif
        return .result()
    }
}
