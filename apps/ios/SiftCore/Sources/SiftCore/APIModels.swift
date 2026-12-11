import Foundation

// Wire types for the SIFT v1 API (docs/architecture.md). Unknown JSON fields are ignored by
// the synthesized decoders; unknown enum values decode to `.unknown` (see OpenEnums.swift).

public enum JSONCoding {
    /// Decoder for API payloads: ISO-8601 dates with or without fractional seconds.
    public static func makeDecoder() -> JSONDecoder {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .custom { decoder in
            let container = try decoder.singleValueContainer()
            let string = try container.decode(String.self)
            guard let date = Timestamp.parse(string) else {
                throw DecodingError.dataCorruptedError(
                    in: container, debugDescription: "Invalid ISO-8601 timestamp: \(string)")
            }
            return date
        }
        return decoder
    }

    public static func makeEncoder() -> JSONEncoder {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return encoder
    }
}

// MARK: - REST responses

/// `GET /healthz`
public struct Health: Codable, Sendable, Equatable {
    public var status: String
}

/// `GET /v1/status`
public struct ServerStatus: Codable, Sendable, Equatable {
    public var version: String
    public var revision: String?
    public var runner: String
    public var model: String
    public var effort: String
    public var claudeAuth: String
    public var cliVersion: String?
    public var activeTurns: Int
    public var maxConcurrentTurns: Int
    public var rateLimit: RateLimitSnapshot?
    /// The server's mailboxes; `nil` from servers without mail support.
    public var mail: MailStatus?

    enum CodingKeys: String, CodingKey {
        case version, revision, runner, model, effort, mail
        case claudeAuth = "claude_auth"
        case cliVersion = "cli_version"
        case activeTurns = "active_turns"
        case maxConcurrentTurns = "max_concurrent_turns"
        case rateLimit = "rate_limit"
    }
}

extension ServerStatus {
    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        version = try container.decode(String.self, forKey: .version)
        revision = try container.decodeIfPresent(String.self, forKey: .revision)
        runner = try container.decode(String.self, forKey: .runner)
        model = try container.decode(String.self, forKey: .model)
        effort = try container.decode(String.self, forKey: .effort)
        claudeAuth = try container.decode(String.self, forKey: .claudeAuth)
        cliVersion = try container.decodeIfPresent(String.self, forKey: .cliVersion)
        activeTurns = try container.decode(Int.self, forKey: .activeTurns)
        maxConcurrentTurns = try container.decode(Int.self, forKey: .maxConcurrentTurns)
        rateLimit = try container.decodeIfPresent(RateLimitSnapshot.self, forKey: .rateLimit)
        // Only shown in Settings: a shape this client doesn't expect must not fail the whole
        // connection test.
        mail = try? container.decodeIfPresent(MailStatus.self, forKey: .mail)
    }
}

/// `/v1/status.mail`: the mailboxes the server syncs into its search index.
public struct MailStatus: Codable, Sendable, Equatable {
    /// The agent has the mail tools: the server's mail setting isn't `off` and an index exists.
    public var enabled: Bool
    public var accounts: [MailAccount]
}

public struct MailAccount: Codable, Sendable, Equatable, Identifiable {
    /// The server's id for the mailbox, e.g. `gmail`.
    public var id: String
    public var provider: String
    /// "Gmail", "Outlook", "iCloud Mail".
    public var displayName: String
    public var address: String?
    /// Messages in the server's index.
    public var messages: Int
    public var oldest: Date?
    public var newest: Date?
    /// The last sync attempt, successful or not.
    public var lastSyncAt: Date?
    public var lastSuccessAt: Date?
    /// Why the last sync failed; `nil` after a successful one.
    public var lastError: String?

    enum CodingKeys: String, CodingKey {
        case id, provider, address, messages, oldest, newest
        case displayName = "display_name"
        case lastSyncAt = "last_sync_at"
        case lastSuccessAt = "last_success_at"
        case lastError = "last_error"
    }
}

/// Rate-limit snapshot: `/v1/status.rate_limit` (with `observed_at`) and the `rate_limit` SSE event.
public struct RateLimitSnapshot: Codable, Sendable, Equatable {
    public var status: RateLimitStatus
    public var resetsAt: Date?
    public var rateLimitType: RateLimitType?
    public var utilization: Double?
    public var observedAt: Date?

    enum CodingKeys: String, CodingKey {
        case status, utilization
        case resetsAt = "resets_at"
        case rateLimitType = "rate_limit_type"
        case observedAt = "observed_at"
    }
}

/// `GET /v1/conversations`
public struct ConversationPage: Codable, Sendable, Equatable {
    public var conversations: [ConversationSummary]
    /// Opaque pagination cursor: pass it back verbatim as `before`. `nil` on the last page.
    public var nextBefore: String?

    enum CodingKeys: String, CodingKey {
        case conversations
        case nextBefore = "next_before"
    }
}

public struct ConversationSummary: Codable, Sendable, Hashable, Identifiable {
    public var id: String
    public var title: String?
    public var createdAt: Date
    public var updatedAt: Date
    public var preview: String?
    public var activeTurnID: String?

    enum CodingKeys: String, CodingKey {
        case id, title, preview
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case activeTurnID = "active_turn_id"
    }
}

/// `GET /v1/conversations/{cid}`
public struct ConversationDetail: Codable, Sendable, Equatable {
    public var conversation: ConversationInfo
    /// Chronological.
    public var messages: [ConversationMessage]
    public var activeTurn: ActiveTurn?

    enum CodingKeys: String, CodingKey {
        case conversation, messages
        case activeTurn = "active_turn"
    }
}

public struct ConversationInfo: Codable, Sendable, Equatable {
    public var id: String
    public var title: String?
    public var createdAt: Date
    public var updatedAt: Date

    enum CodingKeys: String, CodingKey {
        case id, title
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

public struct ConversationMessage: Codable, Sendable, Equatable, Identifiable {
    public var id: String
    public var turnID: String?
    public var role: MessageRole
    public var text: String
    public var status: MessageStatus
    public var createdAt: Date
    public var error: MessageError?
    /// Actions the agent proposed in this reply; empty from older servers.
    public var proposals: [Proposal] = []
    /// The emails the agent was shown for this reply; empty from older servers.
    public var sources: [MailSource] = []
    /// The files the agent showed with this reply; empty from older servers.
    public var media: [MediaItem] = []
    /// User messages: the places the message was limited to; empty when it could look everywhere.
    public var scope: [PlaceRef] = []
    /// Replies: the places the agent searched; empty from older servers.
    public var searched: [SearchedPlace] = []

    enum CodingKeys: String, CodingKey {
        case id, role, text, status, error, proposals, sources, media, scope, searched
        case turnID = "turn_id"
        case createdAt = "created_at"
    }
}

extension ConversationMessage {
    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        turnID = try container.decodeIfPresent(String.self, forKey: .turnID)
        role = try container.decode(MessageRole.self, forKey: .role)
        text = try container.decode(String.self, forKey: .text)
        status = try container.decode(MessageStatus.self, forKey: .status)
        createdAt = try container.decode(Date.self, forKey: .createdAt)
        error = try container.decodeIfPresent(MessageError.self, forKey: .error)
        // A proposal this client can't read is dropped, never the conversation.
        proposals = (try? container.decodeIfPresent(LossyArray<Proposal>.self, forKey: .proposals))??.elements ?? []
        sources = (try? container.decodeIfPresent(LossyArray<MailSource>.self, forKey: .sources))??.elements ?? []
        media = (try? container.decodeIfPresent(LossyArray<MediaItem>.self, forKey: .media))??.elements ?? []
        scope = (try? container.decodeIfPresent(LossyArray<PlaceRef>.self, forKey: .scope))??.elements ?? []
        searched = (try? container.decodeIfPresent(LossyArray<SearchedPlace>.self, forKey: .searched))??.elements ?? []
    }
}

public struct MessageError: Codable, Sendable, Equatable {
    public var code: TurnErrorCode
    public var message: String
}

public struct ActiveTurn: Codable, Sendable, Equatable {
    public var id: String
    public var lastSeq: Int

    enum CodingKeys: String, CodingKey {
        case id
        case lastSeq = "last_seq"
    }
}

/// `POST /v1/conversations/{cid}/turns` body.
public struct StartTurnRequest: Codable, Sendable, Equatable {
    public var text: String
    public var clientMessageID: String
    public var clientContext: ClientContext
    /// The places the agent may look in; `nil` (left out of the JSON) means everywhere.
    public var scope: TurnScope?

    public init(text: String, clientMessageID: String, clientContext: ClientContext, scope: TurnScope? = nil) {
        self.text = text
        self.clientMessageID = clientMessageID
        self.clientContext = clientContext
        self.scope = scope
    }

    enum CodingKeys: String, CodingKey {
        case text, scope
        case clientMessageID = "client_message_id"
        case clientContext = "client_context"
    }
}

/// `202` (new turn) or `200` (repeated `client_message_id`) response.
public struct StartTurnResponse: Codable, Sendable, Equatable {
    public var turnID: String
    public var conversationID: String
    public var userMessageID: String
    public var assistantMessageID: String

    enum CodingKeys: String, CodingKey {
        case turnID = "turn_id"
        case conversationID = "conversation_id"
        case userMessageID = "user_message_id"
        case assistantMessageID = "assistant_message_id"
    }
}

/// `POST /v1/turns/{tid}/cancel`
public struct CancelTurnResponse: Codable, Sendable, Equatable {
    public var accepted: Bool
}

/// `{"error": {"code", "message", "details"}}`
public struct ErrorEnvelope: Decodable, Sendable, Equatable {
    public var error: ErrorBody
}

public struct ErrorBody: Decodable, Sendable, Equatable {
    public var code: String
    public var message: String
    public var details: ErrorDetails?

    enum CodingKeys: String, CodingKey {
        case code, message, details
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        code = try container.decode(String.self, forKey: .code)
        message = try container.decodeIfPresent(String.self, forKey: .message) ?? ""
        // `details` is free-form; only the fields the client acts on are read, and a
        // shape we don't expect must not hide the error code.
        details = try? container.decodeIfPresent(ErrorDetails.self, forKey: .details)
    }
}

public struct ErrorDetails: Decodable, Sendable, Equatable {
    public var activeTurnID: String?

    enum CodingKeys: String, CodingKey {
        case activeTurnID = "active_turn_id"
    }
}

// MARK: - SSE payloads (`GET /v1/turns/{tid}/events`)

/// `meta` (always seq 1).
public struct TurnMeta: Codable, Sendable, Equatable {
    public var turnID: String
    public var conversationID: String
    public var userMessageID: String
    public var assistantMessageID: String
    public var model: String?
    public var startedAt: Date?

    enum CodingKeys: String, CodingKey {
        case model
        case turnID = "turn_id"
        case conversationID = "conversation_id"
        case userMessageID = "user_message_id"
        case assistantMessageID = "assistant_message_id"
        case startedAt = "started_at"
    }
}

/// `status`
public struct TurnStatus: Codable, Sendable, Equatable {
    public var phase: TurnPhase
    public var detail: String?
}

/// `delta`: text appended to the assistant message.
public struct TurnDelta: Codable, Sendable, Equatable {
    public var text: String
}

/// `done` (terminal). `text` is the authoritative full reply.
public struct TurnDone: Codable, Sendable, Equatable {
    public var status: DoneStatus
    public var assistantMessageID: String?
    public var text: String
    public var stopReason: String?
    public var usage: TurnUsage?
    public var costUSD: Double?
    public var durationMS: Int?
    public var numTurns: Int?

    enum CodingKeys: String, CodingKey {
        case status, text, usage
        case assistantMessageID = "assistant_message_id"
        case stopReason = "stop_reason"
        case costUSD = "cost_usd"
        case durationMS = "duration_ms"
        case numTurns = "num_turns"
    }
}

public struct TurnUsage: Codable, Sendable, Equatable {
    public var inputTokens: Int?
    public var outputTokens: Int?
    public var cacheReadInputTokens: Int?
    public var cacheCreationInputTokens: Int?

    enum CodingKeys: String, CodingKey {
        case inputTokens = "input_tokens"
        case outputTokens = "output_tokens"
        case cacheReadInputTokens = "cache_read_input_tokens"
        case cacheCreationInputTokens = "cache_creation_input_tokens"
    }
}

/// `error` (terminal).
public struct TurnFailure: Codable, Sendable, Equatable {
    public var code: TurnErrorCode
    public var message: String
    public var retryable: Bool
    public var resetsAt: Date?
    /// Text streamed before the failure.
    public var partialText: String?

    enum CodingKeys: String, CodingKey {
        case code, message, retryable
        case resetsAt = "resets_at"
        case partialText = "partial_text"
    }
}

public enum TurnEvent: Sendable, Equatable {
    case meta(TurnMeta)
    case status(TurnStatus)
    case delta(TurnDelta)
    case rateLimit(RateLimitSnapshot)
    /// An action for the owner to confirm (from M3: calendar events).
    case proposal(Proposal)
    /// An email the agent was shown; sent again with `opened` set when it reads one it found.
    case source(MailSource)
    /// A file the agent chose to show (`show_media`); a repeated id is ignored.
    case media(MediaItem)
    /// Every place the reply's searches covered so far; replaces the previous list.
    case searched([SearchedPlace])
    case done(TurnDone)
    case error(TurnFailure)
    /// An event type this client doesn't know; ignored per the contract.
    case unknown(String)

    /// `done` and `error` end a turn; exactly one is sent and nothing follows it.
    public var isTerminal: Bool {
        switch self {
        case .done, .error: true
        default: false
        }
    }

    /// Decodes the `data` of an SSE event by its `event` name.
    public init(name: String, data: Data) throws {
        let decoder = JSONCoding.makeDecoder()
        do {
            switch name {
            case "meta": self = .meta(try decoder.decode(TurnMeta.self, from: data))
            case "status": self = .status(try decoder.decode(TurnStatus.self, from: data))
            case "delta": self = .delta(try decoder.decode(TurnDelta.self, from: data))
            case "rate_limit": self = .rateLimit(try decoder.decode(RateLimitSnapshot.self, from: data))
            // One this client can't read is skipped like an unknown event, not a broken stream.
            case "proposal": self = (try? decoder.decode(Proposal.self, from: data)).map { .proposal($0) } ?? .unknown(name)
            case "source": self = (try? decoder.decode(MailSource.self, from: data)).map { .source($0) } ?? .unknown(name)
            case "media": self = (try? decoder.decode(MediaItem.self, from: data)).map { .media($0) } ?? .unknown(name)
            case "searched": self = (try? decoder.decode(SearchedUpdate.self, from: data)).map { .searched($0.places) } ?? .unknown(name)
            case "done": self = .done(try decoder.decode(TurnDone.self, from: data))
            case "error": self = .error(try decoder.decode(TurnFailure.self, from: data))
            default: self = .unknown(name)
            }
        } catch {
            throw APIError.decoding("Bad '\(name)' event: \(error)")
        }
    }
}

/// A turn event with its `seq` (the SSE `id`). Seqs start at 1 and have no gaps.
public struct SequencedEvent: Sendable, Equatable {
    public var seq: Int
    public var event: TurnEvent

    public init(seq: Int, event: TurnEvent) {
        self.seq = seq
        self.event = event
    }

    public init(message: SSEMessage) throws {
        guard let seq = Int(message.lastEventID) else {
            throw APIError.decoding("SSE event '\(message.event)' has no numeric id")
        }
        self.init(seq: seq, event: try TurnEvent(name: message.event, data: Data(message.data.utf8)))
    }
}
