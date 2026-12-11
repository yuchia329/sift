import Foundation
import Testing
@testable import SiftCore

@Suite("Places")
struct PlacesTests {
    @Test func thePlaceListDecodesAndSkipsABrokenPlace() throws {
        let json = """
        {"places": [
          {"id": "mail:gmail", "kind": "mail", "name": "Gmail", "detail": "me@gmail.com", "items": 120},
          {"id": "broken"},
          {"id": "chat:line", "kind": "chat", "name": "LINE", "detail": "3 chats", "items": 900},
          {"id": "photos:icloud", "kind": "photos", "name": "Photos", "detail": "3 photos and videos", "items": 3}
        ]}
        """
        let list = try JSONCoding.makeDecoder().decode(PlaceList.self, from: Data(json.utf8))
        #expect(list.places.map(\.id) == ["mail:gmail", "chat:line", "photos:icloud"])
        #expect(list.places[0].isMail && !list.places[1].isMail)
        #expect(list.places[2].isPhotos && !list.places[1].isPhotos && !list.places[2].isMail)
        #expect(list.places[1].ref == PlaceRef(id: "chat:line", kind: "chat", name: "LINE"))
    }

    @Test func aTurnRequestSendsItsScopeOnlyWhenLimited() throws {
        let context = ClientContext(tz: "UTC", now: "2026-12-05T21:04:05.000+00:00", locale: nil)
        let encoder = JSONCoding.makeEncoder()
        let open = try encoder.encode(StartTurnRequest(text: "Hi", clientMessageID: "m1", clientContext: context))
        #expect(!String(decoding: open, as: UTF8.self).contains("scope"))
        let limited = try encoder.encode(StartTurnRequest(
            text: "Hi", clientMessageID: "m1", clientContext: context, scope: TurnScope(places: ["chat:line"])))
        let object = try JSONSerialization.jsonObject(with: limited) as? [String: Any]
        #expect((object?["scope"] as? [String: [String]]) == ["places": ["chat:line"]])
    }

    @Test func theSearchedEventDecodesAndABrokenOneIsSkipped() throws {
        let data = Data(#"{"places": [{"id": "mail:gmail", "kind": "mail", "name": "Gmail", "searches": 3}]}"#.utf8)
        let event = try TurnEvent(name: "searched", data: data)
        #expect(event == .searched([SearchedPlace(id: "mail:gmail", kind: "mail", name: "Gmail", searches: 3)]))
        #expect(try TurnEvent(name: "searched", data: Data(#"{"places": 3}"#.utf8)) == .unknown("searched"))
    }

    @Test func storedMessagesKeepTheirScopeAndSearchedPlaces() throws {
        let json = """
        [{"id": "u1", "turn_id": "t1", "role": "user", "text": "Where is the lease?", "status": "complete",
          "created_at": "2026-12-05T20:00:00Z", "error": null,
          "scope": [{"id": "chat:line", "kind": "chat", "name": "LINE"}]},
         {"id": "a1", "turn_id": "t1", "role": "assistant", "text": "Here.", "status": "complete",
          "created_at": "2026-12-05T20:00:01Z", "error": null,
          "searched": [{"id": "chat:line", "kind": "chat", "name": "LINE", "searches": 2}, {"id": "x"}]},
         {"id": "a0", "turn_id": "t0", "role": "assistant", "text": "Old server.", "status": "complete",
          "created_at": "2026-12-05T19:00:00Z", "error": null}]
        """
        let messages = try JSONCoding.makeDecoder().decode([ConversationMessage].self, from: Data(json.utf8))
        #expect(ChatMessage(stored: messages[0]).scope.summary == "Only in LINE")
        #expect(ChatMessage(stored: messages[1]).searched.map(\.searches) == [2])
        #expect(messages[2].scope.isEmpty && messages[2].searched.isEmpty)
    }

    @Test func summariesNameThePlaces() {
        func searched(_ names: String...) -> [SearchedPlace] {
            names.map { SearchedPlace(id: "mail:\($0.lowercased())", kind: "mail", name: $0, searches: 1) }
        }
        #expect(searched("Gmail").summary == "Searched Gmail")
        #expect(searched("Gmail", "Outlook", "LINE").summary == "Searched Gmail, Outlook, LINE")
        #expect(searched("Gmail", "Outlook", "LINE", "WhatsApp").summary == "Searched Gmail, Outlook and 2 more")
        let scope = [PlaceRef(id: "mail:gmail", kind: "mail", name: "Gmail"), PlaceRef(id: "chat:line", kind: "chat", name: "LINE")]
        #expect(scope.summary == "Only in Gmail, LINE")
    }
}

@MainActor
@Suite("ChatModel places")
struct ChatModelPlacesTests {
    let api = FakeSiftAPI()
    let background = FakeBackgroundTasks()
    let line = PlaceRef(id: "chat:line", kind: "chat", name: "LINE")

    private func makeModel() -> ChatModel {
        ChatModel(
            conversationID: "c1", isNew: true, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .zero,
            clientContext: { ClientContext(tz: "UTC", now: "2026-12-05T21:04:05.000+00:00", locale: "en_US") })
    }

    private func searched(_ seq: Int, _ places: SearchedPlace...) -> SequencedEvent {
        SequencedEvent(seq: seq, event: .searched(places))
    }

    @Test func aLimitedMessageSendsItsPlacesAndShowsThem() async throws {
        let model = makeModel()
        model.send("Where is the lease?", scope: [line])
        #expect(model.messages[0].scope == [line])
        try await waitUntil("attached") { api.eventsCalls.count == 1 }
        #expect(api.startCalls.map(\.scope) == [["chat:line"]])
        #expect(model.messages[0].scope == [line]) // kept once the server acknowledged it

        model.send("ignored while busy")
        #expect(api.startCalls.count == 1)
    }

    @Test func aMessageWithoutPlacesLooksEverywhere() async throws {
        let model = makeModel()
        model.send("Hi")
        try await waitUntil("attached") { api.eventsCalls.count == 1 }
        #expect(api.startCalls.map(\.scope) == [nil])
    }

    @Test func searchedEventsListWhereTheReplyLookedAndSearchAgainAsksInOtherPlaces() async throws {
        let model = makeModel()
        model.send("Where is the lease?")
        try await waitUntil("attached") { api.eventsCalls.count == 1 }
        let gmail = SearchedPlace(id: "mail:gmail", kind: "mail", name: "Gmail", searches: 1)
        api.yield(0, Fixtures.meta(1), searched(2, gmail))
        try await waitUntil("searched") { model.messages.last?.searched == [gmail] }
        var twice = gmail
        twice.searches = 2
        api.yield(0, searched(3, twice), Fixtures.done(4, "Not found."))
        try await waitUntil("done") { model.canSend }
        #expect(model.messages.last?.searched == [twice])
        #expect(model.question(forReply: "a1") == "Where is the lease?")

        api.queueStart(.success(Fixtures.started(turn: "t2", user: "u2", assistant: "a2")))
        model.searchAgain(replyID: "a1", in: [line])
        try await waitUntil("second turn") { api.eventsCalls.count == 2 }
        #expect(api.startCalls.map(\.text) == ["Where is the lease?", "Where is the lease?"])
        #expect(api.startCalls.last?.scope == ["chat:line"])
        #expect(model.messages.map(\.scope) == [[], [], [line], []])
    }

    @Test func aReplayedTurnRebuildsItsSearchedPlaces() async throws {
        let model = makeModel()
        model.send("Hi")
        try await waitUntil("attached") { api.eventsCalls.count == 1 }
        let gmail = SearchedPlace(id: "mail:gmail", kind: "mail", name: "Gmail", searches: 1)
        api.yield(0, Fixtures.meta(1), searched(2, gmail))
        try await waitUntil("searched") { model.messages.last?.searched == [gmail] }
        api.yield(0, Fixtures.meta(3)) // a replay starts again from meta
        try await waitUntil("cleared") { model.messages.last?.searched.isEmpty == true }
    }
}
