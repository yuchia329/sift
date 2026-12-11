import Foundation
import Testing
@testable import SiftCore

private func sourceJSON(_ id: String, opened: Bool) -> String {
    """
    {"id": "\(id)", "opened": \(opened), "date": "2026-11-02T17:05:00.000Z",
     "sender": {"name": "Leasing Office", "email": "leasing@apts.com"},
     "subject": "Water heater replacement", "mailbox": "Gmail"}
    """
}

private func source(_ id: String, opened: Bool = false) throws -> MailSource {
    try JSONCoding.makeDecoder().decode(MailSource.self, from: Data(sourceJSON(id, opened: opened).utf8))
}

@Suite("Sources")
struct SourcesTests {
    @Test func theSSEEventDecodesAndABrokenOneIsSkipped() throws {
        let event = try TurnEvent(name: "source", data: Data(sourceJSON("e12", opened: true).utf8))
        guard case .source(let decoded) = event else {
            Issue.record("expected a source event, got \(event)")
            return
        }
        #expect(decoded.id == "e12" && decoded.opened && decoded.mailbox == "Gmail")
        #expect(decoded.sender == MailAddress(name: "Leasing Office", email: "leasing@apts.com"))
        #expect(decoded.date == Date(timeIntervalSince1970: 1_793_639_100))
        #expect(try TurnEvent(name: "source", data: Data(#"{"id": "e1"}"#.utf8)) == .unknown("source"))
    }

    @Test func storedRepliesKeepReadableSourcesOnly() throws {
        let json = """
        {"id": "a1", "turn_id": "t1", "role": "assistant", "text": "Tuesday.", "status": "complete",
         "created_at": "2026-12-05T20:00:00Z", "error": null,
         "sources": [\(sourceJSON("e1", opened: true)), {"id": "e2"}, \(sourceJSON("e3", opened: false))]}
        """
        let message = try JSONCoding.makeDecoder().decode(ConversationMessage.self, from: Data(json.utf8))
        #expect(message.sources.map(\.id) == ["e1", "e3"])
        #expect(ChatMessage(stored: message).sources.map(\.opened) == [true, false])
    }

    @Test func summariesAndAddresses() throws {
        #expect([try source("e1")].summary == "1 email")
        #expect([try source("e1"), try source("e2")].summary == "2 emails")
        #expect(MailAddress(name: "Jane", email: "jane@x.com").full == "Jane <jane@x.com>")
        #expect(MailAddress(name: "", email: "jane@x.com").display == "jane@x.com")
        #expect(MailAddress(name: nil, email: nil).full == "")
    }
}

@MainActor
@Suite("ChatModel sources")
struct ChatModelSourcesTests {
    let api = FakeSiftAPI()
    let background = FakeBackgroundTasks()

    @Test func sourcesAttachToTheReplyAndAnOpenedOneReplacesItsSearchResult() async throws {
        let model = ChatModel(
            conversationID: "c1", isNew: true, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .zero,
            clientContext: { ClientContext(tz: "UTC", now: "2026-12-05T21:04:05.000+00:00", locale: "en_US") })
        model.send("When is the water heater replaced?")
        try await waitUntil("events stream opened") { api.eventsCalls.count == 1 }
        let found = [
            SequencedEvent(seq: 2, event: .source(try source("e1"))),
            SequencedEvent(seq: 3, event: .source(try source("e2"))),
            SequencedEvent(seq: 4, event: .source(try source("e1", opened: true))),
        ]
        api.yield(0, Fixtures.meta(1), found[0], found[1], found[2], Fixtures.delta(5, "Tuesday."))
        try await waitUntil("five events applied") { model.lastAppliedSeq == 5 }
        #expect(model.messages.last?.sources.map(\.id) == ["e1", "e2"])
        #expect(model.messages.last?.sources.map(\.opened) == [true, false])

        api.finish(0, throwing: .transport(.networkConnectionLost))
        try await waitUntil("re-attached") { api.eventsCalls.count == 2 }
        api.yield(1, Fixtures.meta(1), found[0], found[1], found[2], Fixtures.delta(5, "Tuesday."), Fixtures.done(6, "Tuesday."))
        try await waitUntil("done") { model.phase == .idle }
        let reply = try #require(model.messages.last)
        #expect(reply.sources.map(\.id) == ["e1", "e2"] && reply.sources[0].opened)
    }

    @Test func reloadedRepliesCarryTheirSources() async throws {
        var stored = Fixtures.message("a1", .assistant, "Tuesday.", turn: "t1")
        stored.sources = [try source("e1", opened: true)]
        api.queueDetail(.success(Fixtures.detail([Fixtures.message("u1", .user, "When?", turn: "t1"), stored])))
        let model = ChatModel(
            conversationID: "c1", isNew: false, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .zero)
        await model.load()
        #expect(model.messages.map(\.sources.count) == [0, 1])
    }
}
