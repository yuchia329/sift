import Foundation
import Testing
@testable import SiftCore

@MainActor
@Suite("ConversationListModel")
struct ConversationListModelTests {
    let api = FakeSiftAPI()

    @Test func refreshSortsNewestFirstAndFlagsActiveTurns() async {
        api.queuePage(.success(ConversationPage(conversations: [
            Fixtures.summary("old", updated: 100),
            Fixtures.summary("new", updated: 300, active: "t1"),
            Fixtures.summary("mid", updated: 200),
        ], nextBefore: "cursor-1")))
        let model = ConversationListModel(api: api)
        await model.refresh()
        #expect(model.conversations.map(\.id) == ["new", "mid", "old"])
        #expect(model.hasActiveTurns)
        #expect(model.hasMore)
        #expect(model.hasLoaded)
    }

    @Test func loadMoreAppendsWithoutDuplicates() async {
        api.queuePage(
            .success(ConversationPage(conversations: [Fixtures.summary("a", updated: 300), Fixtures.summary("b", updated: 200)], nextBefore: "c1")),
            .success(ConversationPage(conversations: [Fixtures.summary("b", updated: 200), Fixtures.summary("c", updated: 100)], nextBefore: nil)))
        let model = ConversationListModel(api: api)
        await model.refresh()
        await model.loadMore()
        #expect(model.conversations.map(\.id) == ["a", "b", "c"])
        #expect(!model.hasMore)
    }

    @Test func deleteIsOptimisticAndRestoredWhenBusy() async {
        api.queuePage(.success(ConversationPage(conversations: [
            Fixtures.summary("a", updated: 300), Fixtures.summary("b", updated: 200, active: "t1"),
        ], nextBefore: nil)))
        let model = ConversationListModel(api: api)
        await model.refresh()

        await model.delete(id: "a")
        #expect(model.conversations.map(\.id) == ["b"])

        api.failDeletes(with: .conversationBusy(activeTurnID: "t1"))
        await model.delete(id: "b")
        #expect(model.conversations.map(\.id) == ["b"])
        #expect(model.errorMessage?.contains("in progress") == true)

        api.failDeletes(with: .notFound(code: "conversation_not_found"))
        await model.delete(id: "b")
        #expect(model.conversations.isEmpty) // already gone counts as deleted
        #expect(api.deleteCalls == ["a", "b", "b"])
    }

    @Test func unauthorizedErrorPointsToSettings() async {
        api.queuePage(.failure(.unauthorized))
        let model = ConversationListModel(api: api)
        await model.refresh()
        #expect(model.errorOpensSettings)
        #expect(model.errorMessage == APIError.unauthorized.userMessage)
        #expect(!model.hasLoaded)
    }
}
