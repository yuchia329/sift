import Foundation

/// A message as shown in the chat transcript.
public struct ChatMessage: Identifiable, Equatable, Sendable {
    /// Server message id; `local-<client_message_id>` until the server acknowledges a sent message.
    public var id: String
    public var role: MessageRole
    public var text: String
    public var status: MessageStatus
    public var turnID: String?
    /// Set for `.error` / `.interrupted` replies.
    public var errorCode: TurnErrorCode?
    /// Friendly explanation for `.error` / `.interrupted` replies.
    public var errorText: String?
    /// A user message the server hasn't acknowledged yet (sending, waiting, or not sent).
    public var isPending: Bool
    /// Actions the agent proposed in this reply (calendar events), shown as cards.
    public var proposals: [Proposal] = []
    /// The emails the agent was shown for this reply, listed under it.
    public var sources: [MailSource] = []
    /// The files the agent showed with this reply, as a grid under it.
    public var media: [MediaItem] = []
    /// User messages: the places the message was limited to; empty when it could look everywhere.
    public var scope: [PlaceRef] = []
    /// Replies: the places the agent searched, listed under the reply.
    public var searched: [SearchedPlace] = []

    public var isUser: Bool { role == .user }

    public init(
        id: String,
        role: MessageRole,
        text: String,
        status: MessageStatus,
        turnID: String? = nil,
        errorCode: TurnErrorCode? = nil,
        errorText: String? = nil,
        isPending: Bool = false
    ) {
        self.id = id
        self.role = role
        self.text = text
        self.status = status
        self.turnID = turnID
        self.errorCode = errorCode
        self.errorText = errorText
        self.isPending = isPending
    }

    init(stored message: ConversationMessage) {
        self.init(id: message.id, role: message.role, text: message.text, status: message.status, turnID: message.turnID)
        proposals = message.proposals
        sources = message.sources
        media = message.media
        scope = message.scope
        searched = message.searched
        switch message.status {
        case .error, .interrupted:
            let code = message.error?.code ?? (message.status == .interrupted ? .interrupted : .internal)
            errorCode = code
            errorText = code.userMessage(serverMessage: message.error?.message ?? "", resetsAt: nil)
        default:
            break
        }
    }
}

/// A banner explaining why the chat stopped, with the actions that can fix it.
public struct ChatAlert: Equatable, Sendable {
    public enum Kind: Equatable, Sendable {
        /// Claude plan limit hit (`rate_limited`); the message names the local reset time.
        case rateLimited
        /// The app's API token is missing or rejected: offer Settings.
        case settings
        /// The server's own Claude token failed (`auth_failed`).
        case claudeSignIn
        /// Reconnecting kept failing for about two minutes.
        case connectionLost
        /// 429 / 503 when sending.
        case serverBusy
        /// The server restarted mid-reply.
        case interrupted
        case failed
    }

    public var kind: Kind
    public var message: String
    public var canRetry: Bool

    public init(kind: Kind, message: String, canRetry: Bool) {
        self.kind = kind
        self.message = message
        self.canRetry = canRetry
    }

    public var opensSettings: Bool { kind == .settings }
}

public enum ChatPhase: Equatable, Sendable {
    case idle
    /// POSTing the user's message.
    case sending
    /// Attached to a running turn's event stream.
    case streaming
    /// The stream dropped; retrying with backoff.
    case reconnecting
    case failed(ChatAlert)
}
