import AppIntents

/// "Ask SIFT" from Siri, Spotlight, the Shortcuts app or the Action button: opens SIFT in a new
/// chat and sends the question. The answer streams in the app as usual.
///
/// The phone must be unlocked first, so only its owner can run it; the question is then sent
/// without a second tap.
struct AskSiftIntent: AppIntent {
    static let title: LocalizedStringResource = "Ask SIFT"
    static let description = IntentDescription("Opens SIFT in a new chat and sends your question.")
    static let openAppWhenRun = true
    static let authenticationPolicy: IntentAuthenticationPolicy = .requiresAuthentication

    @Parameter(title: "Question", requestValueDialog: IntentDialog("What do you want to ask SIFT?"))
    var question: String

    @Dependency private var app: AppModel

    @MainActor
    func perform() async throws -> some IntentResult {
        app.ask(question)
        return .result()
    }
}

struct SiftShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: AskSiftIntent(),
            phrases: [
                "Ask \(.applicationName)",
                "Ask \(.applicationName) a question",
                "New \(.applicationName) chat",
            ],
            shortTitle: "Ask SIFT",
            systemImageName: "sparkles")
    }
}
