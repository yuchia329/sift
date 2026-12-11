import SwiftUI
import SiftCore

struct ChatView: View {
    let app: AppModel
    @State private var model: ChatModel
    @State private var draft = ""
    @State private var showingSettings = false
    /// The places the next messages may look in; empty means everywhere.
    @State private var scope: [PlaceRef] = []
    @State private var placesSheet: PlacesRequest?
    /// Offered on an empty chat; `nil` until the server says whether mail is connected.
    @State private var starters: [String]?
    private let isNew: Bool
    private let question: String?

    init(route: ChatRoute, app: AppModel) {
        self.app = app
        isNew = route.isNew
        question = route.question
        _model = State(initialValue: ChatModel(
            conversationID: route.conversationID, isNew: route.isNew,
            api: app.api, backgroundTasks: app.backgroundTasks))
    }

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 12) {
                ForEach(model.messages) { message in
                    MessageRow(
                        message: message, activity: activity(for: message),
                        conversationID: model.conversationID, api: app.api,
                        onSearchAgain: searchAgainAction(for: message))
                }
            }
            .padding(.horizontal)
            .padding(.vertical, 12)
        }
        .defaultScrollAnchor(.bottom)
        .scrollDismissesKeyboard(.interactively)
        .overlay { emptyState }
        .safeAreaInset(edge: .top, spacing: 0) { banner }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            Composer(
                text: $draft, scope: scope,
                onPickPlaces: { placesSheet = PlacesRequest(replyID: nil) },
                onClearPlaces: { scope = [] },
                canSend: model.canSend,
                showsStop: model.activeTurnID != nil, canStop: model.canStop,
                onSend: send, onStop: { model.stop() })
        }
        .navigationTitle(title)
        .navigationBarTitleDisplayMode(.inline)
        .task {
            await model.load()
            sendQuestion()
        }
        .task { await loadStarters() }
        .onAppear { app.activeChat = model }
        .onDisappear {
            // Only the local stream closes; the server keeps the turn running.
            model.deactivate()
            if app.activeChat === model { app.activeChat = nil }
        }
        .sheet(isPresented: $showingSettings) {
            SettingsView(app: app)
        }
        .sheet(item: $placesSheet) { request in
            placesSheetView(request)
        }
    }

    @ViewBuilder private func placesSheetView(_ request: PlacesRequest) -> some View {
        if let replyID = request.replyID,
           let reply = model.messages.first(where: { $0.id == replyID }),
           let question = model.question(forReply: replyID) {
            PlacesSheet(
                api: app.api, purpose: .searchAgain(question: question, searched: reply.searched), initial: []
            ) { places in
                model.searchAgain(replyID: replyID, in: places)
            }
        } else {
            PlacesSheet(api: app.api, purpose: .compose, initial: scope) { places in
                scope = places
            }
        }
    }

    /// "Search again in…" for a finished reply whose question is in the transcript.
    private func searchAgainAction(for message: ChatMessage) -> (@MainActor () -> Void)? {
        guard !message.isUser, model.canSend, model.question(forReply: message.id) != nil else { return nil }
        return { placesSheet = PlacesRequest(replyID: message.id) }
    }

    /// The title is the first message's text: show it without Markdown markers.
    private var title: String {
        let title = PlainText.fromMarkdown(model.title ?? "")
        return title.isEmpty ? "New Chat" : title
    }

    @ViewBuilder private var emptyState: some View {
        if model.messages.isEmpty {
            if model.isLoading {
                ProgressView()
            } else {
                ContentUnavailableView {
                    Label("New Chat", systemImage: "sparkles")
                } description: {
                    Text("Ask SIFT anything.")
                } actions: {
                    if let starters, model.canSend {
                        VStack(spacing: 8) {
                            ForEach(starters, id: \.self) { question in
                                Button(question) { model.send(question, scope: scope) }
                                    .buttonStyle(.bordered)
                                    .frame(maxWidth: .infinity)
                            }
                        }
                    }
                }
            }
        }
    }

    /// The question this chat was opened with ("Ask SIFT"), once: after that the chat has a message.
    private func sendQuestion() {
        guard let question, isNew, model.messages.isEmpty, model.canSend else { return }
        model.send(question)
    }

    /// Starter questions only for a chat started on this device with nothing in it yet.
    private func loadStarters() async {
        guard isNew, question == nil, model.messages.isEmpty, starters == nil else { return }
        let mail = try? await app.api.status().mail
        starters = StarterQuestions.suggestions(mail: mail)
    }

    @ViewBuilder private var banner: some View {
        if let alert = model.alert {
            AlertBanner(alert: alert, onRetry: { model.retry() }, onSettings: { showingSettings = true })
        } else if let warning = model.rateLimitWarning {
            Label(warning, systemImage: "gauge.with.dots.needle.67percent")
                .font(.footnote)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal)
                .padding(.vertical, 8)
                .background(.regularMaterial)
        }
    }

    private func activity(for message: ChatMessage) -> String? {
        if message.id == model.streamingMessageID { return model.activityText }
        guard message.isPending else { return nil }
        if model.hasQueuedMessage { return "Waiting for the current reply…" }
        return model.phase == .sending ? "Sending…" : nil
    }

    private func send() {
        guard model.canSend, !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        let text = draft
        draft = ""
        model.send(text, scope: scope)
    }
}

/// Which places sheet is open: the message field's, or "Search again" for one reply.
private struct PlacesRequest: Identifiable {
    let replyID: String?
    var id: String { replyID ?? "compose" }
}

/// Why the chat stopped (rate limit, auth, lost connection, interrupted reply) and how to fix it.
private struct AlertBanner: View {
    let alert: ChatAlert
    let onRetry: @MainActor () -> Void
    let onSettings: @MainActor () -> Void

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Image(systemName: symbol)
                .foregroundStyle(alert.kind == .rateLimited ? .orange : .red)
            Text(MessageRow.render(alert.message))
                .font(.subheadline)
                .frame(maxWidth: .infinity, alignment: .leading)
            if alert.opensSettings {
                Button("Settings", action: onSettings)
                    .buttonStyle(.bordered)
                    .controlSize(.small)
            }
            if alert.canRetry {
                Button("Retry", action: onRetry)
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .tint(Color("AccentFill")) // white label: the dark-mode accent is too light for it
            }
        }
        .padding(.horizontal)
        .padding(.vertical, 10)
        .background(.regularMaterial)
    }

    private var symbol: String {
        switch alert.kind {
        case .rateLimited: "hourglass"
        case .settings, .claudeSignIn: "key.fill"
        case .connectionLost: "wifi.exclamationmark"
        case .serverBusy: "clock"
        case .interrupted: "bolt.horizontal.circle"
        case .failed: "exclamationmark.triangle"
        }
    }
}
