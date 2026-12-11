import Foundation
import Observation
import SiftCore

/// A chat to open: a conversation from the server, or a new one created on this device.
struct ChatRoute: Hashable {
    let conversationID: String
    var isNew = false
    /// Sent as soon as the new chat opens ("Ask SIFT" from Siri or Shortcuts).
    var question: String?

    /// Conversation ids are lowercase UUIDs chosen by the client.
    static func newChat(asking question: String? = nil) -> ChatRoute {
        ChatRoute(conversationID: UUID().uuidString.lowercased(), isNew: true, question: question)
    }
}

/// App-wide state: connection settings, navigation, and the chat on screen.
@MainActor
@Observable
final class AppModel {
    static let serverURLKey = "serverURL"
    #if DEBUG
    /// The local backend with the fake runner (`make agent-dev`); reachable from the Simulator.
    static let devServerURL = "http://localhost:8484"
    static let devToken = "sift-local-dev-token-change-me-0123456789"
    #endif

    private(set) var serverURL: String
    private(set) var token: String
    var path: [ChatRoute] = []

    /// Stable for the app's lifetime and always using the latest saved settings.
    let api = ConfiguredSiftAPI()
    let backgroundTasks = UIKitBackgroundTasks()
    /// The chat on screen; it receives scene-phase changes.
    @ObservationIgnored weak var activeChat: ChatModel?
    @ObservationIgnored private let defaults: UserDefaults

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        var url = defaults.string(forKey: Self.serverURLKey) ?? ""
        var token = Keychain.readToken() ?? ""
        #if DEBUG
        if url.isEmpty { url = Self.devServerURL }
        if token.isEmpty { token = Self.devToken }
        #endif
        serverURL = url
        self.token = token
        api.update(Self.makeAPI(serverURL: url, token: token))
        #if DEBUG
        // Screenshot hooks: launch with `-SiftOpenConversation <id>` to open that chat, or
        // `-SiftNewChat` for an empty one, or `-SiftAsk <question>` as "Ask SIFT" would.
        let arguments = ProcessInfo.processInfo.arguments
        if let index = arguments.firstIndex(of: "-SiftOpenConversation"), arguments.indices.contains(index + 1) {
            path = [ChatRoute(conversationID: arguments[index + 1])]
        } else if arguments.contains("-SiftNewChat") {
            path = [.newChat()]
        } else if let index = arguments.firstIndex(of: "-SiftAsk"), arguments.indices.contains(index + 1) {
            ask(arguments[index + 1])
        }
        #endif
    }

    /// Opens a new chat that sends `question` right away; the current chat closes (its reply
    /// keeps running on the server).
    func ask(_ question: String) {
        let question = question.trimmingCharacters(in: .whitespacesAndNewlines)
        path = [question.isEmpty ? .newChat() : .newChat(asking: question)]
    }

    func save(serverURL rawURL: String, token rawToken: String) throws {
        let url = Self.normalized(rawURL)
        let token = rawToken.trimmingCharacters(in: .whitespacesAndNewlines)
        if token.isEmpty {
            Keychain.deleteToken()
        } else {
            try Keychain.saveToken(token)
        }
        defaults.set(url, forKey: Self.serverURLKey)
        serverURL = url
        self.token = token
        api.update(Self.makeAPI(serverURL: url, token: token))
    }

    /// `nil` unless the URL is http(s) with a host and the token is non-empty.
    static func makeAPI(serverURL: String, token: String) -> LiveSiftAPI? {
        let token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !token.isEmpty,
              let url = URL(string: normalized(serverURL)),
              let scheme = url.scheme?.lowercased(), scheme == "https" || scheme == "http",
              let host = url.host(), !host.isEmpty
        else { return nil }
        return LiveSiftAPI(baseURL: url, token: token)
    }

    /// Trims spaces and trailing slashes; a bare host ("sift.example.com") gets https://.
    static func normalized(_ url: String) -> String {
        var url = url.trimmingCharacters(in: .whitespacesAndNewlines)
        while url.hasSuffix("/") { url.removeLast() }
        if !url.isEmpty, !url.contains("://") { url = "https://" + url }
        return url
    }
}

/// Forwards to the `LiveSiftAPI` built from the current settings, so models created before the
/// user fixes the URL or token keep working afterwards (e.g. Retry after an auth error).
final class ConfiguredSiftAPI: SiftAPI, @unchecked Sendable {
    private let lock = NSLock()
    private var current: LiveSiftAPI?

    func update(_ api: LiveSiftAPI?) {
        lock.lock()
        current = api
        lock.unlock()
    }

    private func resolve() throws -> LiveSiftAPI {
        lock.lock()
        defer { lock.unlock() }
        guard let current else { throw APIError.notConfigured }
        return current
    }

    func status() async throws -> ServerStatus {
        try await resolve().status()
    }

    func conversations(limit: Int, before: String?) async throws -> ConversationPage {
        try await resolve().conversations(limit: limit, before: before)
    }

    func conversation(id: String) async throws -> ConversationDetail {
        try await resolve().conversation(id: id)
    }

    func places() async throws -> [Place] {
        try await resolve().places()
    }

    func startTurn(
        conversationID: String, text: String, clientMessageID: String, context: ClientContext, scope: [String]?
    ) async throws -> StartTurnResponse {
        try await resolve().startTurn(
            conversationID: conversationID, text: text, clientMessageID: clientMessageID, context: context,
            scope: scope)
    }

    func cancelTurn(_ turnID: String) async throws {
        try await resolve().cancelTurn(turnID)
    }

    func deleteConversation(_ id: String) async throws {
        try await resolve().deleteConversation(id)
    }

    func source(conversationID: String, messageID: String, sourceID: String) async throws -> SourceEmail {
        try await resolve().source(conversationID: conversationID, messageID: messageID, sourceID: sourceID)
    }

    func mediaImage(
        conversationID: String, messageID: String, mediaID: String, size: MediaImageSize, page: Int
    ) async throws -> Data {
        try await resolve().mediaImage(
            conversationID: conversationID, messageID: messageID, mediaID: mediaID, size: size, page: page)
    }

    func events(turnID: String, after: Int) -> AsyncThrowingStream<SequencedEvent, any Error> {
        do {
            return try resolve().events(turnID: turnID, after: after)
        } catch {
            return AsyncThrowingStream { $0.finish(throwing: error) }
        }
    }
}
