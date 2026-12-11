import Foundation

/// How long ago something happened, in the phone's time zone. Minutes and hours for today, then
/// "Yesterday", the weekday within a week, and the date after that.
public enum RelativeTime {
    /// Label style, for lists: "now", "5 min ago", "3 hr ago", "Yesterday", "Tuesday", "Nov 28",
    /// "Nov 28, 2025".
    public static func describe(
        _ date: Date, now: Date = Date(), timeZone: TimeZone = .current, locale: Locale = .current
    ) -> String {
        switch Span(date, now: now, timeZone: timeZone, locale: locale) {
        case .now: "now"
        case .minutes(let minutes): "\(minutes) min ago"
        case .hours(let hours): "\(hours) hr ago"
        case .yesterday: "Yesterday"
        case .weekday(let weekday): weekday
        case .date(let date): date
        }
    }

    /// Phrase style, to follow a verb ("Synced …"): "just now", "5 min ago", "3 hr ago",
    /// "yesterday", "on Tuesday", "on Nov 28".
    public static func phrase(
        _ date: Date, now: Date = Date(), timeZone: TimeZone = .current, locale: Locale = .current
    ) -> String {
        switch Span(date, now: now, timeZone: timeZone, locale: locale) {
        case .now: "just now"
        case .minutes(let minutes): "\(minutes) min ago"
        case .hours(let hours): "\(hours) hr ago"
        case .yesterday: "yesterday"
        case .weekday(let weekday): "on \(weekday)"
        case .date(let date): "on \(date)"
        }
    }

    private enum Span {
        case now
        case minutes(Int)
        case hours(Int)
        case yesterday
        case weekday(String)
        case date(String)

        init(_ date: Date, now: Date, timeZone: TimeZone, locale: Locale) {
            let seconds = now.timeIntervalSince(date)
            if seconds < 60 { // also a date slightly ahead of the phone's clock
                self = .now
                return
            }
            if seconds < 3600 {
                self = .minutes(Int(seconds / 60))
                return
            }
            var calendar = Calendar(identifier: .gregorian)
            calendar.timeZone = timeZone
            calendar.locale = locale
            let days = calendar.dateComponents(
                [.day], from: calendar.startOfDay(for: date), to: calendar.startOfDay(for: now)
            ).day ?? 0
            let style = Date.FormatStyle(locale: locale, calendar: calendar, timeZone: timeZone)
            switch days {
            case ...0:
                self = .hours(Int(seconds / 3600))
            case 1:
                self = .yesterday
            case 2...6:
                self = .weekday(date.formatted(style.weekday(.wide)))
            default:
                let sameYear = calendar.isDate(date, equalTo: now, toGranularity: .year)
                let monthDay = style.month(.abbreviated).day()
                self = .date(date.formatted(sameYear ? monthDay : monthDay.year()))
            }
        }
    }
}
