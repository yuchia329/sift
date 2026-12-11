import Foundation

/// A string-backed enum that never fails to decode: values this client doesn't know
/// (added by a newer server) become `.unknown(raw)` instead of breaking the response.
public protocol OpenEnum: RawRepresentable, Codable, Hashable, Sendable where RawValue == String {
    static var knownCases: [Self] { get }
    static func unknown(_ rawValue: String) -> Self
}

extension OpenEnum {
    public init(rawValue: String) {
        self = Self.knownCases.first { $0.rawValue == rawValue } ?? .unknown(rawValue)
    }
}

public enum MessageRole: OpenEnum {
    case user, assistant
    case unknown(String)

    public static let knownCases: [MessageRole] = [.user, .assistant]

    public var rawValue: String {
        switch self {
        case .user: "user"
        case .assistant: "assistant"
        case .unknown(let raw): raw
        }
    }
}

public enum MessageStatus: OpenEnum {
    case streaming, complete, cancelled, error, interrupted
    case unknown(String)

    public static let knownCases: [MessageStatus] = [.streaming, .complete, .cancelled, .error, .interrupted]

    public var rawValue: String {
        switch self {
        case .streaming: "streaming"
        case .complete: "complete"
        case .cancelled: "cancelled"
        case .error: "error"
        case .interrupted: "interrupted"
        case .unknown(let raw): raw
        }
    }
}

/// `status` event phase of a running turn.
public enum TurnPhase: OpenEnum {
    case starting, thinking, writing, tool, retrying
    case unknown(String)

    public static let knownCases: [TurnPhase] = [.starting, .thinking, .writing, .tool, .retrying]

    public var rawValue: String {
        switch self {
        case .starting: "starting"
        case .thinking: "thinking"
        case .writing: "writing"
        case .tool: "tool"
        case .retrying: "retrying"
        case .unknown(let raw): raw
        }
    }
}

/// `done.status`.
public enum DoneStatus: OpenEnum {
    case complete, cancelled
    case unknown(String)

    public static let knownCases: [DoneStatus] = [.complete, .cancelled]

    public var rawValue: String {
        switch self {
        case .complete: "complete"
        case .cancelled: "cancelled"
        case .unknown(let raw): raw
        }
    }
}

public enum RateLimitStatus: OpenEnum {
    case allowed, allowedWarning, rejected
    case unknown(String)

    public static let knownCases: [RateLimitStatus] = [.allowed, .allowedWarning, .rejected]

    public var rawValue: String {
        switch self {
        case .allowed: "allowed"
        case .allowedWarning: "allowed_warning"
        case .rejected: "rejected"
        case .unknown(let raw): raw
        }
    }
}

public enum RateLimitType: OpenEnum {
    case fiveHour, sevenDay, sevenDayOpus, sevenDaySonnet, overage
    case unknown(String)

    public static let knownCases: [RateLimitType] = [.fiveHour, .sevenDay, .sevenDayOpus, .sevenDaySonnet, .overage]

    public var rawValue: String {
        switch self {
        case .fiveHour: "five_hour"
        case .sevenDay: "seven_day"
        case .sevenDayOpus: "seven_day_opus"
        case .sevenDaySonnet: "seven_day_sonnet"
        case .overage: "overage"
        case .unknown(let raw): raw
        }
    }
}

/// Error codes of the terminal `error` event (also stored on failed messages).
public enum TurnErrorCode: OpenEnum {
    case rateLimited, authFailed, billing, upstreamUnavailable, invalidRequest
    case refused, maxTurns, timeout, interrupted, `internal`
    case unknown(String)

    public static let knownCases: [TurnErrorCode] = [
        .rateLimited, .authFailed, .billing, .upstreamUnavailable, .invalidRequest,
        .refused, .maxTurns, .timeout, .interrupted, .internal,
    ]

    public var rawValue: String {
        switch self {
        case .rateLimited: "rate_limited"
        case .authFailed: "auth_failed"
        case .billing: "billing"
        case .upstreamUnavailable: "upstream_unavailable"
        case .invalidRequest: "invalid_request"
        case .refused: "refused"
        case .maxTurns: "max_turns"
        case .timeout: "timeout"
        case .interrupted: "interrupted"
        case .internal: "internal"
        case .unknown(let raw): raw
        }
    }
}
