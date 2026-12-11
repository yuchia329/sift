import SwiftUI
import SiftCore

/// "3 emails" under a reply: the emails SIFT was shown while answering. Opens the list.
struct SourcesButton: View {
    let conversationID: String
    let messageID: String
    let sources: [MailSource]
    let api: any SiftAPI
    @State private var showing = false

    var body: some View {
        Button {
            showing = true
        } label: {
            Label(sources.summary, systemImage: "envelope")
                .font(.caption)
        }
        .buttonStyle(.borderless)
        .tint(.secondary)
        .accessibilityHint("Shows the emails SIFT looked at for this answer")
        .sheet(isPresented: $showing) {
            SourcesSheet(conversationID: conversationID, messageID: messageID, sources: sources, api: api)
        }
        #if DEBUG
        // Screenshot hook: launch with `-SiftOpenSources` to open the list of a reply.
        .onAppear {
            if ProcessInfo.processInfo.arguments.contains("-SiftOpenSources") { showing = true }
        }
        #endif
    }
}

/// The emails behind a reply: the ones SIFT read in full first, then the ones it only found
/// (in search results or in the thread of an email it read).
struct SourcesSheet: View {
    let conversationID: String
    let messageID: String
    let sources: [MailSource]
    let api: any SiftAPI
    @Environment(\.dismiss) private var dismiss
    #if DEBUG
    @State private var path: [MailSource] = []
    #endif

    var body: some View {
        NavigationStack(path: pathBinding) {
            List {
                let opened = sources.filter(\.opened)
                let found = sources.filter { !$0.opened }
                if !opened.isEmpty {
                    Section("Read") {
                        ForEach(opened) { row($0) }
                    }
                }
                if !found.isEmpty {
                    Section {
                        ForEach(found) { row($0) }
                    } header: {
                        Text("Found")
                    } footer: {
                        Text("SIFT saw only the sender, date, subject and at most a short excerpt of these.")
                    }
                }
            }
            .navigationTitle("Emails SIFT looked at")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .navigationDestination(for: MailSource.self) { source in
                SourceEmailView(conversationID: conversationID, messageID: messageID, source: source, api: api)
            }
        }
        #if DEBUG
        // Screenshot hook: launch with `-SiftOpenSourceEmail` to open the first email too.
        .onAppear {
            if ProcessInfo.processInfo.arguments.contains("-SiftOpenSourceEmail"), let first = sources.first {
                path = [first]
            }
        }
        #endif
    }

    private var pathBinding: Binding<[MailSource]> {
        #if DEBUG
        $path
        #else
        .constant([])
        #endif
    }

    private func row(_ source: MailSource) -> some View {
        NavigationLink(value: source) {
            VStack(alignment: .leading, spacing: 2) {
                Text(verbatim: source.subject.isEmpty ? "(no subject)" : source.subject)
                    .lineLimit(2)
                Text(verbatim: "\(source.sender.display) · \(source.date.formatted(date: .abbreviated, time: .omitted))")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
        }
    }
}

/// One email as SIFT keeps it (cleaned). Plain text only: nothing in it is a link.
struct SourceEmailView: View {
    let conversationID: String
    let messageID: String
    let source: MailSource
    let api: any SiftAPI
    @State private var email: SourceEmail?
    @State private var failure: String?

    var body: some View {
        Group {
            if let email {
                ScrollView {
                    content(email)
                        .padding()
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            } else if let failure {
                ContentUnavailableView {
                    Label("Can't Open This Email", systemImage: "envelope.badge")
                } description: {
                    Text(failure)
                } actions: {
                    Button("Try Again") { Task { await load() } }
                }
            } else {
                ProgressView()
            }
        }
        .navigationTitle(source.sender.display)
        .navigationBarTitleDisplayMode(.inline)
        .task { await load() }
    }

    private func content(_ email: SourceEmail) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(verbatim: email.subject.isEmpty ? "(no subject)" : email.subject)
                .font(.headline)
                .textSelection(.enabled)
            VStack(alignment: .leading, spacing: 4) {
                header("From", [email.sender])
                header("To", email.to)
                header("Cc", email.cc)
                Text(verbatim: email.date.formatted(date: .long, time: .shortened))
                Text(verbatim: [email.mailbox, email.folder].compactMap { $0 }.joined(separator: " · "))
                if !email.attachments.isEmpty {
                    Label {
                        Text(verbatim: email.attachments.joined(separator: ", "))
                    } icon: {
                        Image(systemName: "paperclip")
                    }
                }
            }
            .font(.footnote)
            .foregroundStyle(.secondary)
            Divider()
            Text(verbatim: email.body.isEmpty ? "(empty)" : email.body)
                .font(.callout)
                .textSelection(.enabled)
            Text(source.opened ? Self.readNote : Self.foundNote)
                .font(.caption2)
                .foregroundStyle(.tertiary)
        }
    }

    private static let readNote: LocalizedStringKey =
        "As SIFT read it: quoted replies are cut, links show only their site, and one-time codes are hidden."
    private static let foundNote: LocalizedStringKey =
        "SIFT saw only this email's sender, date, subject and at most a short excerpt. Shown as SIFT keeps it: quoted replies are cut, links show only their site, and one-time codes are hidden."

    @ViewBuilder private func header(_ label: String, _ people: [MailAddress]) -> some View {
        let names = people.map(\.full).filter { !$0.isEmpty }
        if !names.isEmpty {
            Text(verbatim: "\(label): " + names.joined(separator: ", "))
                .lineLimit(3)
        }
    }

    private func load() async {
        failure = nil
        do {
            email = try await api.source(conversationID: conversationID, messageID: messageID, sourceID: source.id)
        } catch let error as APIError {
            failure = error.userMessage
        } catch {
            failure = APIError.wrap(error).userMessage
        }
    }
}
