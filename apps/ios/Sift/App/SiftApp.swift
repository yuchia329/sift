import AppIntents
import SwiftUI
import SiftCore

@main
struct SiftApp: App {
    @State private var app: AppModel
    @Environment(\.scenePhase) private var scenePhase

    init() {
        let app = AppModel()
        _app = State(initialValue: app)
        // "Ask SIFT" (AskSiftIntent) reaches the app through this.
        AppDependencyManager.shared.add(dependency: app)
    }

    var body: some Scene {
        WindowGroup {
            RootView(app: app)
                .onChange(of: scenePhase) { _, phase in
                    // Back in the foreground, the open chat re-attaches to a running turn.
                    app.activeChat?.scenePhaseChanged(AppPhase(phase))
                }
        }
    }
}

/// Navigation root: the conversation list, with chats pushed on top.
struct RootView: View {
    @Bindable var app: AppModel

    var body: some View {
        NavigationStack(path: $app.path) {
            ConversationListView(app: app)
                .navigationDestination(for: ChatRoute.self) { route in
                    ChatView(route: route, app: app)
                }
        }
    }
}

extension AppPhase {
    init(_ phase: ScenePhase) {
        switch phase {
        case .active: self = .active
        case .inactive: self = .inactive
        case .background: self = .background
        @unknown default: self = .inactive
        }
    }
}
