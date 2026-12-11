import SwiftUI
import SiftCore

struct ConversationListView: View {
    let app: AppModel
    @State private var model: ConversationListModel
    @State private var showingSettings = false

    init(app: AppModel) {
        self.app = app
        _model = State(initialValue: ConversationListModel(api: app.api))
        #if DEBUG
        // Screenshot hook: launch with `-SiftOpenSettings` to show Settings.
        _showingSettings = State(initialValue: ProcessInfo.processInfo.arguments.contains("-SiftOpenSettings"))
        #endif
    }

    var body: some View {
        List {
            if let message = model.errorMessage {
                ErrorRow(message: message, opensSettings: model.errorOpensSettings) {
                    showingSettings = true
                }
            }
            ForEach(model.mailProblems) { problem in
                MailProblemRow(problem: problem) { showingSettings = true }
            }
            ForEach(model.conversations) { conversation in
                NavigationLink(value: ChatRoute(conversationID: conversation.id)) {
                    ConversationRow(conversation: conversation)
                }
                .onAppear {
                    if conversation.id == model.conversations.last?.id {
                        Task { await model.loadMore() }
                    }
                }
            }
            .onDelete { offsets in
                let ids = offsets.map { model.conversations[$0].id }
                Task {
                    for id in ids { await model.delete(id: id) }
                }
            }
        }
        .overlay { emptyState }
        .navigationTitle("SIFT")
        .refreshable { await model.refresh() }
        .task { await model.refresh() } // also runs when returning from a chat
        .task(id: model.hasActiveTurns) {
            if model.hasActiveTurns { await model.pollWhileActive() }
        }
        .toolbar {
            ToolbarItem(placement: .topBarLeading) {
                Button("Settings", systemImage: "gearshape") { showingSettings = true }
            }
            ToolbarItem(placement: .topBarTrailing) {
                Button("New Chat", systemImage: "square.and.pencil") { app.path.append(.newChat()) }
            }
        }
        .sheet(isPresented: $showingSettings, onDismiss: { Task { await model.refresh() } }) {
            SettingsView(app: app)
        }
    }

    @ViewBuilder private var emptyState: some View {
        if model.conversations.isEmpty {
            if !model.hasLoaded, model.isLoading {
                ProgressView()
            } else if model.hasLoaded {
                ContentUnavailableView(
                    "No Conversations", systemImage: "bubble.left.and.bubble.right",
                    description: Text("Tap \(Image(systemName: "square.and.pencil")) to start a chat."))
            }
        }
    }
}

/// Title and time on the first line, then up to two lines of the last message. Titles and
/// previews are message text, so Markdown markers are dropped.
private struct ConversationRow: View {
    let conversation: ConversationSummary

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(title)
                    .font(.headline)
                    .lineLimit(1)
                    .frame(maxWidth: .infinity, alignment: .leading)
                // Redrawn every 30 s, so "now" becomes "1 min ago" without a reload.
                TimelineView(.periodic(from: .now, by: 30)) { context in
                    Text(RelativeTime.describe(conversation.updatedAt, now: context.date))
                }
                .font(.subheadline)
                .foregroundStyle(.secondary)
                // An overlay, so the spinner (no text baseline) can't shift the time off the
                // title's baseline.
                .padding(.leading, isReplying ? 18 : 0)
                .overlay(alignment: .leading) {
                    if isReplying {
                        ProgressView()
                            .controlSize(.mini)
                            .accessibilityLabel("Replying")
                    }
                }
                .layoutPriority(1)
            }
            if !preview.isEmpty {
                Text(preview)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
        }
        .padding(.vertical, 2)
    }

    private var isReplying: Bool { conversation.activeTurnID != nil }

    private var title: String {
        let title = PlainText.fromMarkdown(conversation.title ?? "")
        return title.isEmpty ? "Untitled" : title
    }

    private var preview: String {
        PlainText.fromMarkdown(conversation.preview ?? "")
    }
}

/// A mailbox whose sync failed or stopped: the agent's answers about mail may be out of date.
private struct MailProblemRow: View {
    let problem: MailProblem
    let onSettings: @MainActor () -> Void

    var body: some View {
        Button(action: onSettings) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Image(systemName: "envelope.badge")
                    .foregroundStyle(.orange)
                Text(problem.message)
                    .foregroundStyle(.primary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                Image(systemName: "chevron.right")
                    .font(.footnote)
                    .foregroundStyle(.tertiary)
            }
            .font(.subheadline)
            .contentShape(.rect)
        }
        .buttonStyle(.plain) // a warning, not a link: keep the text color
        .accessibilityHint("Opens Settings")
    }
}

private struct ErrorRow: View {
    let message: String
    let opensSettings: Bool
    let onSettings: @MainActor () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label(message, systemImage: "exclamationmark.triangle")
                .foregroundStyle(.red)
            if opensSettings {
                Button("Open Settings", action: onSettings)
            }
        }
        .font(.subheadline)
    }
}
