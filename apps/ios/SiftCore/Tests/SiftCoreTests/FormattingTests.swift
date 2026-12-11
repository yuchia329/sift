import Foundation
import Testing
@testable import SiftCore

@Suite("PlainText")
struct PlainTextTests {
    @Test(arguments: [
        ("**Dinner** plans with `Sam` on _Friday_", "Dinner plans with Sam on Friday"),
        ("# Trip ideas\n\nSome *options*:\n\n- Big Sur\n- Tahoe\n\n1. Book\n2. Pack", "Trip ideas Some options: Big Sur Tahoe Book Pack"),
        ("Hello\nWorld\n\n  again  ", "Hello World again"),
        ("Line one  \nline two", "Line one line two"),
        ("[the docs](https://example.com) and <https://auto.example>", "the docs and https://auto.example"),
        ("> Quoted\n\nRun:\n\n```sh\nmake agent-test\n```", "Quoted Run: make agent-test"),
        ("| a | b |\n|---|---|\n| 1 | 2 |", "a b 1 2"),
        ("Before\n\n---\n\nAfter", "Before After"),
        ("a\\*b\\*c", "a*b*c"),
    ])
    func stripsMarkdown(_ markdown: String, _ plain: String) {
        #expect(PlainText.fromMarkdown(markdown) == plain)
    }

    @Test(arguments: [
        "2 * 3 * 4 = 24, snake_case_name, #hashtag, C:\\temp, 5 > 3",
        "**Bold te…", // a preview cut off by the server: the markers stay as typed
        "Lunch ideas near work",
    ])
    func keepsTextThatIsNotMarkdown(_ text: String) {
        #expect(PlainText.fromMarkdown(text) == text)
    }

    @Test func textThatRendersToNothingFallsBackToTheRawText() {
        #expect(PlainText.fromMarkdown("---") == "---")
        #expect(PlainText.fromMarkdown("* * *") == "* * *")
        #expect(PlainText.fromMarkdown("") == "")
        #expect(PlainText.fromMarkdown(" \n\t ") == "")
    }
}

@Suite("RelativeTime")
struct RelativeTimeTests {
    private let losAngeles = TimeZone(identifier: "America/Los_Angeles")!
    private let enUS = Locale(identifier: "en_US")
    /// Saturday, Dec 5, 2026, 1:00 PM in Los Angeles.
    private let now = utc(2026, 12, 5, 21, 0, 0)

    private func label(_ date: Date, timeZone: TimeZone? = nil) -> String {
        RelativeTime.describe(date, now: now, timeZone: timeZone ?? losAngeles, locale: enUS)
    }

    private func phrase(_ date: Date) -> String {
        RelativeTime.phrase(date, now: now, timeZone: losAngeles, locale: enUS)
    }

    @Test func minutesAndHoursToday() {
        #expect(label(now) == "now")
        #expect(label(now.addingTimeInterval(-59)) == "now")
        #expect(label(now.addingTimeInterval(30)) == "now") // server clock slightly ahead
        #expect(label(now.addingTimeInterval(-60)) == "1 min ago")
        #expect(label(now.addingTimeInterval(-(59 * 60 + 59))) == "59 min ago")
        #expect(label(now.addingTimeInterval(-3600)) == "1 hr ago")
        #expect(label(utc(2026, 12, 5, 8, 30, 0)) == "12 hr ago") // 12:30 AM today
    }

    @Test func earlierDays() {
        #expect(label(utc(2026, 12, 5, 7, 0, 0)) == "Yesterday") // 11 PM yesterday, 14 hours ago
        #expect(label(utc(2026, 12, 3, 18, 0, 0)) == "Thursday")
        #expect(label(utc(2026, 11, 29, 20, 0, 0)) == "Sunday") // six days ago
        #expect(label(utc(2026, 11, 28, 20, 0, 0)) == "Nov 28") // a week ago: same weekday as today
        #expect(label(utc(2025, 12, 20, 20, 0, 0)) == "Dec 20, 2025")
    }

    @Test func daysFollowTheLocalTimeZone() {
        let lateFridayInLosAngeles = utc(2026, 12, 5, 7, 30, 0) // 11:30 PM Friday PST
        #expect(label(lateFridayInLosAngeles) == "Yesterday")
        #expect(label(lateFridayInLosAngeles, timeZone: TimeZone(identifier: "UTC")!) == "13 hr ago")
    }

    @Test func phraseReadsAfterAVerb() {
        #expect(phrase(now.addingTimeInterval(-10)) == "just now")
        #expect(phrase(now.addingTimeInterval(-5 * 60)) == "5 min ago")
        #expect(phrase(now.addingTimeInterval(-3 * 3600)) == "3 hr ago")
        #expect(phrase(utc(2026, 12, 5, 7, 0, 0)) == "yesterday")
        #expect(phrase(utc(2026, 12, 3, 18, 0, 0)) == "on Thursday")
        #expect(phrase(utc(2026, 11, 28, 20, 0, 0)) == "on Nov 28")
    }
}

private func utc(_ y: Int, _ mo: Int, _ d: Int, _ h: Int, _ mi: Int, _ s: Int) -> Date {
    var calendar = Calendar(identifier: .gregorian)
    calendar.timeZone = TimeZone(identifier: "UTC")!
    return calendar.date(from: DateComponents(year: y, month: mo, day: d, hour: h, minute: mi, second: s))!
}
