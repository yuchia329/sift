import SwiftUI
import SiftCore

struct MessageRow: View {
    let message: ChatMessage
    /// Footer for in-flight messages: "Thinking…", "Searching email for “x”…", "Sending…", …
    let activity: String?
    let conversationID: String
    /// Opens the emails listed under a reply and loads the files shown with it.
    let api: any SiftAPI
    /// "Search again in…" under a reply; nil when it can't be offered now.
    var onSearchAgain: (@MainActor () -> Void)? = nil

    var body: some View {
        HStack {
            if message.isUser { Spacer(minLength: 48) }
            VStack(alignment: message.isUser ? .trailing : .leading, spacing: 4) {
                if !message.text.isEmpty {
                    Text(Self.render(message.text))
                        .textSelection(.enabled)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 8)
                        .foregroundStyle(message.isUser ? Color.white : Color.primary)
                        .background(
                            // AccentFill, not the accent: in dark mode the accent is light (for
                            // links and buttons on dark backgrounds) and white text on it fades.
                            message.isUser ? Color("AccentFill") : Color(uiColor: .secondarySystemBackground),
                            in: .rect(cornerRadius: 16))
                }
                if !message.media.isEmpty {
                    MediaGrid(conversationID: conversationID, messageID: message.id, media: message.media, api: api)
                }
                ForEach(message.proposals) { proposal in
                    ProposalCard(proposal: proposal)
                }
                if !message.sources.isEmpty {
                    SourcesButton(
                        conversationID: conversationID, messageID: message.id, sources: message.sources, api: api)
                }
                if !message.searched.isEmpty {
                    SearchedButton(searched: message.searched, onSearchAgain: onSearchAgain)
                }
                if message.isUser, !message.scope.isEmpty {
                    Label(message.scope.summary, systemImage: "line.3.horizontal.decrease.circle")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                footer
            }
            .opacity(message.isPending ? 0.6 : 1)
            if !message.isUser { Spacer(minLength: 48) }
        }
    }

    @ViewBuilder private var footer: some View {
        if let activity {
            HStack(spacing: 6) {
                ProgressView().controlSize(.mini)
                Text(activity)
                    .lineLimit(2)
            }
            .font(.caption)
            .foregroundStyle(.secondary)
        } else if message.isPending {
            Label("Not sent", systemImage: "exclamationmark.circle")
                .font(.caption)
                .foregroundStyle(.red)
        } else {
            switch message.status {
            case .cancelled:
                Text("Stopped")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            case .error, .interrupted:
                Label(message.errorText ?? "The reply failed.", systemImage: "exclamationmark.triangle")
                    .font(.caption)
                    .foregroundStyle(.red)
            default:
                EmptyView()
            }
        }
    }

    /// Inline Markdown (bold, italics, `code`, links) with line breaks kept; plain text if it
    /// doesn't parse.
    static func render(_ text: String) -> AttributedString {
        let options = AttributedString.MarkdownParsingOptions(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        return (try? AttributedString(markdown: text, options: options)) ?? AttributedString(text)
    }
}
