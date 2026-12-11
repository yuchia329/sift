import Foundation

/// The phone's time zone, clock and locale, sent with every turn so the agent can answer
/// "what day is next Friday?" in local time.
public struct ClientContext: Codable, Sendable, Equatable {
    /// IANA zone name, e.g. `America/Los_Angeles`.
    public var tz: String
    /// Local time with milliseconds and UTC offset, e.g. `2026-12-05T13:04:05.123-08:00`.
    public var now: String
    /// Locale identifier, e.g. `en_US`.
    public var locale: String?

    public init(tz: String, now: String, locale: String?) {
        self.tz = tz
        self.now = now
        self.locale = locale
    }

    public static func current(
        date: Date = Date(),
        timeZone: TimeZone = .current,
        locale: Locale = .current
    ) -> ClientContext {
        ClientContext(
            tz: timeZone.identifier,
            now: Timestamp.formatWithOffset(date, timeZone: timeZone),
            locale: locale.identifier)
    }
}
