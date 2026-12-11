import Foundation

/// What a proposal asks the owner to do. Kinds added by a newer server decode as `.unknown`
/// and are not shown.
public enum ProposalKind: OpenEnum {
    case calendarEvent
    case unknown(String)

    public static let knownCases: [ProposalKind] = [.calendarEvent]

    public var rawValue: String {
        switch self {
        case .calendarEvent: "calendar_event"
        case .unknown(let raw): raw
        }
    }
}

/// An action the agent proposed in a reply (`proposal` SSE event; `proposals` on stored
/// replies). The server never carries it out: the owner does, in the app.
public struct Proposal: Codable, Sendable, Equatable, Identifiable {
    public var id: String
    public var kind: ProposalKind
    public var title: String
    /// All-day: `start`/`end` are dates (`2026-12-20`, end inclusive). Otherwise local
    /// date-times with their offset (`2026-12-08T09:00:00-08:00`).
    public var allDay: Bool
    public var start: String
    public var end: String
    /// The time zone the agent planned in (the phone's when the message was sent).
    public var timeZone: String
    public var location: String?
    public var notes: String?

    enum CodingKeys: String, CodingKey {
        case id, kind, title, start, end, location, notes
        case allDay = "all_day"
        case timeZone = "time_zone"
    }

    /// The event to pre-fill iOS's event editor with; `nil` for other kinds or unreadable dates.
    public func calendarEvent(calendar: Calendar = .current) -> CalendarEventDraft? {
        guard kind == .calendarEvent else { return nil }
        let location = location.flatMap { $0.isEmpty ? nil : $0 }
        let notes = notes.flatMap { $0.isEmpty ? nil : $0 }
        if allDay {
            // An all-day event is a calendar day wherever the owner is: read the dates in the
            // phone's time zone, not in the zone the agent planned in. They are Gregorian
            // dates whatever calendar the phone shows (Japanese, Buddhist, …).
            var gregorian = Calendar(identifier: .gregorian)
            gregorian.timeZone = calendar.timeZone
            guard let start = Self.day(start, calendar: gregorian), let end = Self.day(end, calendar: gregorian),
                  end >= start
            else { return nil }
            return CalendarEventDraft(
                id: id, title: title, start: start, end: end, isAllDay: true, timeZone: nil,
                location: location, notes: notes)
        }
        guard let start = Timestamp.parse(start), let end = Timestamp.parse(end), end > start else { return nil }
        return CalendarEventDraft(
            id: id, title: title, start: start, end: end, isAllDay: false,
            timeZone: TimeZone(identifier: timeZone), location: location, notes: notes)
    }

    static func day(_ value: String, calendar: Calendar) -> Date? {
        let parts = value.split(separator: "-")
        guard parts.count == 3, let year = Int(parts[0]), let month = Int(parts[1]), let day = Int(parts[2]) else {
            return nil
        }
        let components = DateComponents(year: year, month: month, day: day)
        guard components.isValidDate(in: calendar) else { return nil }
        return calendar.date(from: components)
    }
}

/// A calendar event ready for iOS's event editor (EventKitUI), where the owner saves it.
public struct CalendarEventDraft: Equatable, Sendable, Identifiable {
    /// The proposal's id.
    public var id: String
    public var title: String
    public var start: Date
    /// All-day: the start of the last day (inclusive).
    public var end: Date
    public var isAllDay: Bool
    /// For timed events: the zone the times were planned in.
    public var timeZone: TimeZone?
    public var location: String?
    public var notes: String?

    /// "Tue, Dec 8 · 9:00 – 10:00 AM", "Sun, Dec 20 · All day", "Sun, Dec 20 – Sun, Dec 27 · All day".
    /// The year shows only when it isn't the current one.
    public func when(locale: Locale = .current, timeZone: TimeZone = .current, now: Date = Date()) -> String {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = timeZone
        calendar.locale = locale
        let showYear = calendar.component(.year, from: start) != calendar.component(.year, from: now)
            || calendar.component(.year, from: end) != calendar.component(.year, from: now)
        var day = Date.FormatStyle(locale: locale, calendar: calendar, timeZone: timeZone)
            .weekday(.abbreviated).month(.abbreviated).day()
        if showYear { day = day.year() }
        if isAllDay {
            if calendar.isDate(start, inSameDayAs: end) {
                return "\(start.formatted(day)) · All day"
            }
            return "\(start.formatted(day)) – \(end.formatted(day)) · All day"
        }
        if calendar.isDate(start, inSameDayAs: end) {
            let times = Date.IntervalFormatStyle(
                date: .omitted, time: .shortened, locale: locale, calendar: calendar, timeZone: timeZone)
            return "\(start.formatted(day)) · \((start..<end).formatted(times))"
        }
        let time = Date.FormatStyle(date: .omitted, time: .shortened, locale: locale, calendar: calendar, timeZone: timeZone)
        return "\(start.formatted(day)), \(start.formatted(time)) – \(end.formatted(day)), \(end.formatted(time))"
    }
}

/// What the owner did with each proposal, kept on this phone only.
public enum ProposalDecision: String, Sendable {
    case added, dismissed
}

public final class ProposalDecisions: @unchecked Sendable {
    public static let shared = ProposalDecisions()
    static let key = "proposalDecisions"
    /// Old decisions are forgotten first; a proposal without one shows its buttons again.
    static let limit = 500

    private let defaults: UserDefaults
    private let lock = NSLock()

    public init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
    }

    public func decision(for id: String) -> ProposalDecision? {
        lock.lock()
        defer { lock.unlock() }
        return stored()[id].flatMap { ProposalDecision(rawValue: $0.decision) }
    }

    public func set(_ decision: ProposalDecision?, for id: String, now: Date = Date()) {
        lock.lock()
        defer { lock.unlock() }
        var all = stored()
        all[id] = decision.map { Entry(decision: $0.rawValue, at: now.timeIntervalSince1970) }
        if all.count > Self.limit {
            let oldest = all.sorted { $0.value.at < $1.value.at }.prefix(all.count - Self.limit)
            for (key, _) in oldest { all[key] = nil }
        }
        defaults.set(try? JSONEncoder().encode(all), forKey: Self.key)
    }

    private struct Entry: Codable {
        var decision: String
        var at: TimeInterval
    }

    private func stored() -> [String: Entry] {
        guard let data = defaults.data(forKey: Self.key) else { return [:] }
        return (try? JSONDecoder().decode([String: Entry].self, from: data)) ?? [:]
    }
}

/// Decodes an array, dropping elements that don't decode (a newer or broken shape must not
/// hide the rest of the conversation).
struct LossyArray<Element: Decodable>: Decodable {
    var elements: [Element]

    private struct Skip: Decodable {
        init(from decoder: any Decoder) throws {}
    }

    init(from decoder: any Decoder) throws {
        var container = try decoder.unkeyedContainer()
        var elements: [Element] = []
        while !container.isAtEnd {
            if let element = try? container.decode(Element.self) {
                elements.append(element)
            } else {
                _ = try container.decode(Skip.self)
            }
        }
        self.elements = elements
    }
}
