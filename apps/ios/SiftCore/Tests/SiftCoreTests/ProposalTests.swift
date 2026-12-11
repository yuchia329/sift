import Foundation
import Testing
@testable import SiftCore

private let timedJSON = """
{"id": "p1", "kind": "calendar_event", "title": "Dentist", "all_day": false,
 "start": "2026-12-08T09:00:00-08:00", "end": "2026-12-08T10:00:00-08:00",
 "time_zone": "America/Los_Angeles", "location": "12 Main St", "notes": null}
"""

private func proposal(
    _ id: String = "p1", allDay: Bool = false, start: String = "2026-12-08T09:00:00-08:00",
    end: String = "2026-12-08T10:00:00-08:00", kind: ProposalKind = .calendarEvent
) -> Proposal {
    Proposal(
        id: id, kind: kind, title: "Dentist", allDay: allDay, start: start, end: end,
        timeZone: "America/Los_Angeles", location: "12 Main St", notes: "")
}

@Suite("Proposals")
struct ProposalTests {
    @Test func theSSEEventDecodesAndABrokenOneIsSkipped() throws {
        let event = try TurnEvent(name: "proposal", data: Data(timedJSON.utf8))
        #expect(event == .proposal(proposal(kind: .calendarEvent).withNotes(nil)))
        let broken = try TurnEvent(name: "proposal", data: Data(#"{"id": "p2"}"#.utf8))
        #expect(broken == .unknown("proposal"))
    }

    @Test func storedRepliesKeepReadableProposalsOnly() throws {
        let json = """
        {"id": "a1", "turn_id": "t1", "role": "assistant", "text": "Here it is.", "status": "complete",
         "created_at": "2026-12-05T20:00:00Z", "error": null,
         "proposals": [\(timedJSON), {"id": "broken"},
           {"id": "p3", "kind": "send_email", "title": "x", "all_day": false, "start": "", "end": "", "time_zone": "UTC"}]}
        """
        let message = try JSONCoding.makeDecoder().decode(ConversationMessage.self, from: Data(json.utf8))
        #expect(message.proposals.map(\.id) == ["p1", "p3"])
        #expect(message.proposals[1].kind == .unknown("send_email"))
        #expect(message.proposals[1].calendarEvent() == nil) // a kind this app can't carry out

        let older = #"{"id": "u1", "turn_id": "t1", "role": "user", "text": "Hi", "status": "complete", "created_at": "2026-12-05T20:00:00Z", "error": null}"#
        #expect(try JSONCoding.makeDecoder().decode(ConversationMessage.self, from: Data(older.utf8)).proposals.isEmpty)
    }

    @Test func aTimedProposalBecomesAnEventAtTheSameInstant() throws {
        let draft = try #require(proposal().calendarEvent())
        #expect(draft.start == Date(timeIntervalSince1970: 1_796_749_200)) // 2026-12-08 17:00 UTC
        #expect(draft.end.timeIntervalSince(draft.start) == 3600)
        #expect(!draft.isAllDay)
        #expect(draft.timeZone == TimeZone(identifier: "America/Los_Angeles"))
        #expect(draft.location == "12 Main St")
        #expect(draft.notes == nil) // empty notes are left out
        let la = TimeZone(identifier: "America/Los_Angeles")!
        let en = Locale(identifier: "en_US")
        let when = draft.when(locale: en, timeZone: la, now: draft.start)
        #expect(when.hasPrefix("Tue, Dec 8 · ") && when.contains("9:00") && when.contains("10:00"))
        #expect(!when.contains("2026"))
        #expect(draft.when(locale: en, timeZone: la, now: Date(timeIntervalSince1970: 0)).contains("2026"))
    }

    @Test func allDayProposalsAreDaysInThePhonesCalendar() throws {
        var tokyo = Calendar(identifier: .gregorian)
        tokyo.timeZone = TimeZone(identifier: "Asia/Tokyo")!
        let one = try #require(proposal(allDay: true, start: "2026-12-20", end: "2026-12-20").calendarEvent(calendar: tokyo))
        #expect(one.isAllDay && one.start == one.end && one.timeZone == nil)
        #expect(tokyo.dateComponents([.year, .month, .day, .hour], from: one.start) == DateComponents(year: 2026, month: 12, day: 20, hour: 0))
        let trip = try #require(proposal(allDay: true, start: "2026-12-20", end: "2026-12-27").calendarEvent(calendar: tokyo))
        #expect(tokyo.dateComponents([.day], from: trip.start, to: trip.end).day == 7)
        let en = Locale(identifier: "en_US")
        #expect(one.when(locale: en, timeZone: tokyo.timeZone, now: one.start) == "Sun, Dec 20 · All day")
        #expect(trip.when(locale: en, timeZone: tokyo.timeZone, now: one.start) == "Sun, Dec 20 – Sun, Dec 27 · All day")
    }

    @Test(arguments: [Calendar.Identifier.japanese, .buddhist, .republicOfChina])
    func allDayDatesAreGregorianWhateverCalendarThePhoneUses(_ identifier: Calendar.Identifier) throws {
        var phone = Calendar(identifier: identifier)
        phone.timeZone = TimeZone(identifier: "Asia/Tokyo")!
        var gregorian = Calendar(identifier: .gregorian)
        gregorian.timeZone = phone.timeZone
        let draft = try #require(proposal(allDay: true, start: "2026-12-20", end: "2026-12-21").calendarEvent(calendar: phone))
        #expect(gregorian.dateComponents([.year, .month, .day, .hour], from: draft.start)
            == DateComponents(year: 2026, month: 12, day: 20, hour: 0))
        #expect(gregorian.dateComponents([.year, .month, .day], from: draft.end)
            == DateComponents(year: 2026, month: 12, day: 21))
    }

    @Test func unreadableOrBackwardsDatesCannotBeAdded() {
        #expect(proposal(start: "next Tuesday").calendarEvent() == nil)
        #expect(proposal(end: "2026-12-08T08:00:00-08:00").calendarEvent() == nil)
        #expect(proposal(allDay: true, start: "2026-02-30", end: "2026-03-01").calendarEvent() == nil)
        #expect(proposal(allDay: true, start: "2026-12-21", end: "2026-12-20").calendarEvent() == nil)
    }

    @Test func decisionsAreRememberedOnThisPhone() throws {
        let suite = "sift-tests-\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let decisions = ProposalDecisions(defaults: defaults)
        #expect(decisions.decision(for: "p1") == nil)
        decisions.set(.added, for: "p1")
        decisions.set(.dismissed, for: "p2")
        #expect(ProposalDecisions(defaults: defaults).decision(for: "p1") == .added)
        decisions.set(nil, for: "p2") // undo
        #expect(decisions.decision(for: "p2") == nil)

        for n in 0...ProposalDecisions.limit {
            decisions.set(.dismissed, for: "old-\(n)", now: Date(timeIntervalSince1970: TimeInterval(n)))
        }
        #expect(decisions.decision(for: "old-0") == nil) // the oldest are forgotten first
        #expect(decisions.decision(for: "old-\(ProposalDecisions.limit)") == .dismissed)
    }
}

@MainActor
@Suite("ChatModel proposals")
struct ChatModelProposalTests {
    let api = FakeSiftAPI()
    let background = FakeBackgroundTasks()

    @Test func proposalsAttachToTheReplyOnceEvenWhenReplayed() async throws {
        let model = ChatModel(
            conversationID: "c1", isNew: true, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .zero,
            clientContext: { ClientContext(tz: "UTC", now: "2026-12-05T21:04:05.000+00:00", locale: "en_US") })
        model.send("Add my dentist appointment")
        try await waitUntil("events stream opened") { api.eventsCalls.count == 1 }
        let card = SequencedEvent(seq: 2, event: .proposal(proposal()))
        api.yield(0, Fixtures.meta(1), card, Fixtures.delta(3, "Here it is."))
        try await waitUntil("three events applied") { model.lastAppliedSeq == 3 }
        #expect(model.messages.last?.proposals.map(\.id) == ["p1"])

        api.finish(0, throwing: .transport(.networkConnectionLost))
        try await waitUntil("re-attached") { api.eventsCalls.count == 2 }
        api.yield(1, Fixtures.meta(1), card, Fixtures.delta(3, "Here it is."), Fixtures.done(4, "Here it is."))
        try await waitUntil("done") { model.phase == .idle }
        let reply = try #require(model.messages.last)
        #expect(reply.proposals.map(\.id) == ["p1"])
        #expect(reply.text == "Here it is.")
    }

    @Test func reloadedRepliesCarryTheirProposals() async throws {
        var stored = Fixtures.message("a1", .assistant, "Here it is.", turn: "t1")
        stored.proposals = [proposal()]
        api.queueDetail(.success(Fixtures.detail([Fixtures.message("u1", .user, "Add it", turn: "t1"), stored])))
        let model = ChatModel(
            conversationID: "c1", isNew: false, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .zero)
        await model.load()
        #expect(model.messages.map(\.proposals.count) == [0, 1])
    }
}

private extension Proposal {
    func withNotes(_ notes: String?) -> Proposal {
        var copy = self
        copy.notes = notes
        return copy
    }
}
