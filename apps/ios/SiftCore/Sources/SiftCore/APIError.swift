import Foundation

/// Everything a `SiftAPI` call can fail with.
public enum APIError: Error, Sendable, Equatable {
    /// No server URL or token saved yet.
    case notConfigured
    /// 401: wrong or missing API token.
    case unauthorized
    /// 404 with the server's code (`conversation_not_found`, `turn_not_found`, …).
    case notFound(code: String)
    /// 409 `conversation_busy`.
    case conversationBusy(activeTurnID: String?)
    /// 429 `server_busy` (all turn slots in use). `retryAfter` in seconds.
    case serverBusy(retryAfter: TimeInterval?)
    /// 429 `hourly_limit`. `retryAfter` in seconds.
    case hourlyLimit(retryAfter: TimeInterval?)
    /// 400/422 `invalid_request`.
    case invalid(message: String)
    /// 503 `shutting_down`.
    case shuttingDown
    /// Any other non-2xx response. `status` is the HTTP status code.
    case server(status: Int, code: String, message: String)
    /// The request never produced an HTTP response (offline, DNS, TLS, timeout, …).
    case transport(URLError.Code)
    /// The response could not be decoded.
    case decoding(String)

    /// Maps a non-2xx response to a typed error using the `{"error": {...}}` body when present.
    public static func from(statusCode: Int, body: Data, retryAfter: String?) -> APIError {
        let error = (try? JSONCoding.makeDecoder().decode(ErrorEnvelope.self, from: body))?.error
        let message = error?.message ?? ""
        let retrySeconds = retryAfter.flatMap { TimeInterval($0.trimmingCharacters(in: .whitespaces)) }
        switch (statusCode, error?.code) {
        case (401, _):
            return .unauthorized
        case (404, let code):
            return .notFound(code: code ?? "not_found")
        case (409, "conversation_busy"):
            return .conversationBusy(activeTurnID: error?.details?.activeTurnID)
        case (429, "hourly_limit"):
            return .hourlyLimit(retryAfter: retrySeconds)
        case (429, _):
            return .serverBusy(retryAfter: retrySeconds)
        case (400, _), (422, _):
            return .invalid(message: message)
        case (503, "shutting_down"):
            return .shuttingDown
        default:
            return .server(
                status: statusCode,
                code: error?.code ?? "http_\(statusCode)",
                message: message.isEmpty ? HTTPURLResponse.localizedString(forStatusCode: statusCode) : message)
        }
    }

    /// Normalizes anything thrown by URLSession/decoding into an `APIError`.
    public static func wrap(_ error: any Error) -> APIError {
        switch error {
        case let error as APIError: error
        case let error as URLError: .transport(error.code)
        case is DecodingError: .decoding(String(describing: error))
        case is CancellationError: .transport(.cancelled)
        default: .transport(.unknown)
        }
    }

    /// Failures worth retrying the same request for: no response, a dropped connection,
    /// or a proxy/server that is restarting (5xx).
    public var isTransient: Bool {
        switch self {
        case .transport, .shuttingDown: true
        case .server(let status, _, _): (500...599).contains(status)
        default: false
        }
    }
}

// MARK: - User-facing text

extension APIError: LocalizedError {
    public var errorDescription: String? { userMessage }

    public var userMessage: String {
        switch self {
        case .notConfigured:
            "Add your server URL and API token in Settings."
        case .unauthorized:
            "The server rejected the API token. Check it in Settings."
        case .notFound(let code):
            switch code {
            case "conversation_not_found": "This conversation no longer exists."
            case "turn_not_found": "This reply is no longer available."
            case "source_not_found": "This email is no longer in SIFT's copy of your mailbox."
            default: "Not found. Check the server URL in Settings."
            }
        case .conversationBusy:
            "A reply is already in progress in this conversation."
        case .serverBusy(let retryAfter):
            "The server is busy with other replies." + Self.retryHint(retryAfter)
        case .hourlyLimit(let retryAfter):
            "Hourly message limit reached." + Self.retryHint(retryAfter)
        case .invalid(let message):
            message.isEmpty ? "The server rejected the request." : message
        case .shuttingDown:
            "The server is restarting. Try again in a moment."
        case .server(let status, _, let message):
            message.isEmpty ? "Server error (\(status))." : "Server error (\(status)): \(message)"
        case .transport(let code):
            Self.transportMessage(code)
        case .decoding:
            "The server sent a response this app doesn't understand."
        }
    }

    private static func retryHint(_ seconds: TimeInterval?) -> String {
        guard let seconds, seconds > 0 else { return " Try again later." }
        if seconds < 90 { return " Try again in \(Int(seconds.rounded(.up))) seconds." }
        return " Try again in \(Int((seconds / 60).rounded(.up))) minutes."
    }

    private static func transportMessage(_ code: URLError.Code) -> String {
        switch code {
        case .notConnectedToInternet, .dataNotAllowed, .internationalRoamingOff:
            "You're offline."
        case .timedOut:
            "The connection timed out."
        case .cannotFindHost, .dnsLookupFailed:
            "Can't find the server. Check the URL in Settings."
        case .cannotConnectToHost:
            "Can't connect to the server."
        case .networkConnectionLost:
            "The network connection was lost."
        case .secureConnectionFailed, .serverCertificateUntrusted, .serverCertificateHasBadDate,
             .serverCertificateNotYetValid, .serverCertificateHasUnknownRoot, .clientCertificateRejected:
            "A secure connection to the server failed."
        case .appTransportSecurityRequiresSecureConnection:
            "Use an https:// URL (plain http only works for local addresses)."
        case .badURL, .unsupportedURL:
            "The server URL is invalid."
        case .cancelled:
            "The request was cancelled."
        default:
            "Network error (\(code.rawValue))."
        }
    }
}

extension TurnErrorCode {
    /// Friendly text for a turn that ended with `error` (or a stored message with that error).
    /// `rate_limited` includes the reset time in the phone's time zone.
    public func userMessage(
        serverMessage: String,
        resetsAt: Date?,
        now: Date = Date(),
        timeZone: TimeZone = .current,
        locale: Locale = .current
    ) -> String {
        switch self {
        case .rateLimited:
            guard let resetsAt else { return "Claude usage limit reached. Try again later." }
            return "Claude usage limit reached. Resets "
                + ResetTime.describe(resetsAt, now: now, timeZone: timeZone, locale: locale) + "."
        case .authFailed:
            return "The server's Claude sign-in failed. On the server, run `claude setup-token`, "
                + "update the token, and restart SIFT."
        case .billing:
            return "Claude reported a billing problem with the subscription. Check claude.ai."
        case .upstreamUnavailable:
            return "Claude is temporarily unavailable. Try again shortly."
        case .invalidRequest:
            return serverMessage.isEmpty ? "Claude rejected the request." : "Claude rejected the request: \(serverMessage)"
        case .refused:
            return "Claude declined to answer this request."
        case .maxTurns:
            return "The reply hit the agent step limit before finishing."
        case .timeout:
            return "The reply took too long and was stopped."
        case .interrupted:
            return "The reply was interrupted because the server restarted."
        case .internal:
            return "Something went wrong on the server."
        case .unknown:
            return serverMessage.isEmpty ? "Something went wrong." : serverMessage
        }
    }
}

extension RateLimitSnapshot {
    /// Banner text when Claude warns that the plan limit is close; `nil` otherwise.
    public func warningText(now: Date = Date(), timeZone: TimeZone = .current, locale: Locale = .current) -> String? {
        guard status == .allowedWarning else { return nil }
        var text = "Approaching your Claude usage limit"
        if let utilization { text += " (\(Int((utilization * 100).rounded()))% used)" }
        if let resetsAt { text += ". Resets " + ResetTime.describe(resetsAt, now: now, timeZone: timeZone, locale: locale) }
        return text + "."
    }

    /// One-line summary for Settings, e.g. "allowed_warning · 83% used · resets at 3:00 PM".
    public func summary(now: Date = Date(), timeZone: TimeZone = .current, locale: Locale = .current) -> String {
        var parts = [status.rawValue]
        if let rateLimitType { parts.append(rateLimitType.rawValue) }
        if let utilization { parts.append("\(Int((utilization * 100).rounded()))% used") }
        if let resetsAt { parts.append("resets " + ResetTime.describe(resetsAt, now: now, timeZone: timeZone, locale: locale)) }
        return parts.joined(separator: " · ")
    }
}

/// "at 3:00 PM" today, "Sat at 3:00 PM" within a week, else "Dec 12 at 3:00 PM" — in local time.
enum ResetTime {
    static func describe(_ date: Date, now: Date, timeZone: TimeZone, locale: Locale) -> String {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = timeZone
        calendar.locale = locale
        let base = Date.FormatStyle(locale: locale, calendar: calendar, timeZone: timeZone)
        let time = date.formatted(base.hour().minute())
        if calendar.isDate(date, inSameDayAs: now) {
            return "at \(time)"
        }
        let days = calendar.dateComponents([.day], from: calendar.startOfDay(for: now), to: calendar.startOfDay(for: date)).day ?? 0
        let day = (0..<7).contains(days)
            ? date.formatted(base.weekday(.abbreviated))
            : date.formatted(base.month(.abbreviated).day())
        return "\(day) at \(time)"
    }
}
