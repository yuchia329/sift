import SwiftUI
import SiftCore

struct SettingsView: View {
    let app: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var serverURL: String
    @State private var token: String
    @State private var test: ConnectionTest = .idle
    @State private var saveError: String?

    private enum ConnectionTest {
        case idle
        case running
        case succeeded(ServerStatus)
        case failed(String)
    }

    init(app: AppModel) {
        self.app = app
        _serverURL = State(initialValue: app.serverURL)
        _token = State(initialValue: app.token)
    }

    /// Built from the fields as typed, so the connection can be tested before saving.
    private var draftAPI: LiveSiftAPI? {
        AppModel.makeAPI(serverURL: serverURL, token: token)
    }

    /// Why Save and Test Connection are disabled, once the user has typed something.
    private var missingField: String? {
        guard draftAPI == nil else { return nil }
        let url = serverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        let key = token.trimmingCharacters(in: .whitespacesAndNewlines)
        if url.isEmpty && key.isEmpty { return nil }
        if url.isEmpty { return "Enter the server URL to save." }
        if key.isEmpty { return "Enter the API token to save." }
        return "The server URL isn't valid. Example: https://sift.example.com"
    }

    private var isTesting: Bool {
        if case .running = test { true } else { false }
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    LabeledField("Server URL") {
                        TextField("Server URL", text: $serverURL, prompt: Text(verbatim: "https://sift.example.com"))
                            .keyboardType(.URL)
                            .textContentType(.URL)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                    }
                    LabeledField("API Token") {
                        SecureField("API Token", text: $token, prompt: Text("Required"))
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                    }
                } header: {
                    Text("Server")
                } footer: {
                    VStack(alignment: .leading, spacing: 4) {
                        if let missing = missingField {
                            Text(missing).foregroundStyle(.red)
                        }
                        Text("The token is stored in this iPhone's Keychain. Use https:// unless the server is on your local network. Mail and server details appear here once the connection works.")
                    }
                }

                Section {
                    Button {
                        Task { await runTest() }
                    } label: {
                        HStack {
                            Text("Test Connection")
                            Spacer()
                            if isTesting { ProgressView() }
                        }
                    }
                    .disabled(draftAPI == nil || isTesting)
                    testResult
                }

                // Mail before the details: a failing mailbox sync is the thing to notice here.
                if case .succeeded(let status) = test {
                    MailSection(mail: status.mail)
                    ServerDetailsSection(status: status)
                }

                if let saveError {
                    Section {
                        Text(saveError).foregroundStyle(.red)
                    }
                }
            }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Save", action: save).disabled(draftAPI == nil)
                }
            }
            // With settings already saved, show the connection and the mailboxes right away.
            .task {
                if draftAPI != nil { await runTest() }
            }
        }
    }

    @ViewBuilder private var testResult: some View {
        switch test {
        case .idle, .running:
            EmptyView()
        case .failed(let message):
            Label(message, systemImage: "xmark.octagon")
                .foregroundStyle(.red)
        case .succeeded:
            Label("Connected", systemImage: "checkmark.circle")
                .foregroundStyle(.green)
        }
    }

    private func runTest() async {
        guard let api = draftAPI else { return }
        test = .running
        do {
            test = .succeeded(try await api.status())
        } catch {
            test = .failed(APIError.wrap(error).userMessage)
        }
    }

    private func save() {
        do {
            try app.save(serverURL: serverURL, token: token)
            dismiss()
        } catch {
            saveError = error.localizedDescription
        }
    }
}

/// A form field with its name above it, so a filled-in field still says what it is.
private struct LabeledField<Field: View>: View {
    let title: String
    let field: Field

    init(_ title: String, @ViewBuilder field: () -> Field) {
        self.title = title
        self.field = field()
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title)
                .font(.caption)
                .foregroundStyle(.secondary)
                .accessibilityHidden(true) // the field's own label says the same
            field
        }
    }
}

/// What `/v1/status` reports about the server itself.
private struct ServerDetailsSection: View {
    let status: ServerStatus

    var body: some View {
        Section("Server Details") {
            LabeledContent("Model", value: status.model)
            LabeledContent("Effort", value: status.effort)
            LabeledContent("Runner", value: status.runner)
            LabeledContent("Claude CLI", value: status.cliVersion ?? "—")
            LabeledContent("Server", value: [status.version, status.revision].compactMap { $0 }.joined(separator: " · "))
            LabeledContent("Active replies", value: "\(status.activeTurns) of \(status.maxConcurrentTurns)")
            LabeledContent("Rate limit", value: status.rateLimit?.summary() ?? "No data yet")
        }
    }
}

/// The mailboxes the server syncs for the agent (`/v1/status.mail`; older servers send none).
private struct MailSection: View {
    let mail: MailStatus?

    private var accounts: [MailAccount] { mail?.accounts ?? [] }

    var body: some View {
        Section {
            if accounts.isEmpty {
                Text("No mailboxes connected")
                    .foregroundStyle(.secondary)
            } else {
                ForEach(accounts) { account in
                    MailAccountRow(account: account)
                }
            }
        } header: {
            Text("Mail")
        } footer: {
            if accounts.isEmpty {
                Text("Connect one on the server: see the README.")
            } else if mail?.enabled == false {
                Text("Mail is turned off on the server, so SIFT doesn't search these mailboxes.")
            }
        }
    }
}

private struct MailAccountRow: View {
    let account: MailAccount

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(alignment: .firstTextBaseline) {
                Text(account.displayName)
                Spacer(minLength: 8)
                Text(account.messages == 1 ? "1 message" : "\(account.messages.formatted()) messages")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
            if let address = account.address, !address.isEmpty {
                Text(address)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
            syncState
                .font(.footnote)
        }
        .padding(.vertical, 2)
        .alignmentGuide(.listRowSeparatorLeading) { $0[.leading] }
    }

    @ViewBuilder private var syncState: some View {
        if let error = account.lastError, !error.isEmpty {
            // Not a Label: in a List row its icon column indents the text and the row separator.
            HStack(alignment: .firstTextBaseline, spacing: 4) {
                Image(systemName: "exclamationmark.triangle")
                Text(error)
            }
            .foregroundStyle(.red)
        } else if let synced = account.lastSuccessAt ?? account.lastSyncAt {
            TimelineView(.periodic(from: .now, by: 30)) { context in
                Text("Synced " + RelativeTime.phrase(synced, now: context.date))
            }
            .foregroundStyle(.secondary)
        } else {
            Text("Not synced yet")
                .foregroundStyle(.secondary)
        }
    }
}
