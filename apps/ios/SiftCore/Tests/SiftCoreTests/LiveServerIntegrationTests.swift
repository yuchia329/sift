import Foundation
import Testing
@testable import SiftCore

/// The real client (LiveSiftAPI + ChatModel) against a running SIFT backend with the fake runner.
/// Opt-in: start `make agent-dev`, then run `make ios-integration`. Skipped otherwise.
private enum LiveServer {
    static let environment = ProcessInfo.processInfo.environment
    static let url = environment["SIFT_INTEGRATION_URL"].flatMap(URL.init(string:))
    static let token = environment["SIFT_INTEGRATION_TOKEN"] ?? ""
    static var enabled: Bool { url != nil && !token.isEmpty }

    static func api(token: String = LiveServer.token) -> LiveSiftAPI {
        LiveSiftAPI(baseURL: url!, token: token)
    }
}

@MainActor
@Suite("Live server (opt-in)", .serialized, .enabled(if: LiveServer.enabled))
struct LiveServerIntegrationTests {
    private func makeModel(isNew: Bool = true, id: String = UUID().uuidString.lowercased()) -> ChatModel {
        ChatModel(conversationID: id, isNew: isNew, api: LiveServer.api())
    }

    /// Text of the newest assistant reply (not the user's own pending message).
    private func replyText(_ model: ChatModel) -> String {
        model.messages.last { $0.role == .assistant }?.text ?? ""
    }

    private func waitForIdle(_ model: ChatModel, timeout: Duration = .seconds(15)) async throws {
        try await waitUntil("turn finished", timeout: timeout) {
            model.activeTurnID == nil && !model.isBusy
        }
    }

    @Test func statusAndTokenCheck() async throws {
        let status = try await LiveServer.api().status()
        #expect(status.runner == "fake")
        await #expect(throws: APIError.unauthorized) {
            _ = try await LiveServer.api(token: String(repeating: "w", count: 48)).status()
        }
    }

    @Test func streamsAReplyThatAFreshLoadAlsoSees() async throws {
        let model = makeModel()
        model.send("hello from the client")
        try await waitForIdle(model)
        #expect(model.phase == .idle)
        #expect(model.messages.map(\.role) == [.user, .assistant])
        #expect(model.messages.last?.text == "You said: hello from the client")
        #expect(model.messages.last?.status == .complete)

        let reloaded = makeModel(isNew: false, id: model.conversationID)
        await reloaded.load()
        #expect(reloaded.messages.map(\.text) == model.messages.map(\.text))
        #expect(reloaded.title == "hello from the client")
    }

    @Test func leavingMidReplyAndComingBackShowsTheFullText() async throws {
        let model = makeModel()
        model.send("!slow 1.5")
        try await waitUntil("first delta", timeout: .seconds(10)) { !replyText(model).isEmpty }
        #expect(model.activeTurnID != nil)
        model.deactivate() // the chat leaves the screen; the server keeps going
        try await Task.sleep(for: .seconds(2.5))
        await model.load()
        try await waitForIdle(model)
        #expect(model.messages.last?.text == "1 2 3 4 5 6")
        #expect(model.messages.last?.status == .complete)
    }

    @Test func repeatedForegroundReattachesNeverDuplicateText() async throws {
        let model = makeModel()
        model.send("!slow 2")
        for _ in 0..<5 {
            try await Task.sleep(for: .milliseconds(300))
            model.scenePhaseChanged(.active) // like returning from the Home screen
        }
        try await waitForIdle(model)
        #expect(model.messages.last?.text == "1 2 3 4 5 6 7 8")
    }

    @Test func stopKeepsThePartialText() async throws {
        let model = makeModel()
        model.send("!slow 5")
        try await waitUntil("some text", timeout: .seconds(10)) { replyText(model).count >= 3 }
        #expect(model.canStop)
        model.stop()
        try await waitForIdle(model)
        #expect(model.messages.last?.status == .cancelled)
        #expect(model.messages.last?.text.hasPrefix("1 2") == true)
        #expect(model.phase == .idle)
    }

    @Test func rateLimitErrorShowsTheResetTime() async throws {
        let model = makeModel()
        model.send("!error rate_limited")
        try await waitUntil("failed", timeout: .seconds(10)) { model.alert != nil }
        #expect(model.alert?.kind == .rateLimited)
        #expect(model.alert?.message.contains("Resets") == true)
        #expect(model.messages.last?.status == .error)
    }

    @Test func secondDeviceWaitsForTheRunningTurnThenSends() async throws {
        let id = UUID().uuidString.lowercased()
        let first = makeModel(id: id)
        first.send("!slow 1")
        try await waitUntil("first streaming", timeout: .seconds(10)) { first.activeTurnID != nil }
        let second = makeModel(isNew: false, id: id) // knows nothing about the running turn
        second.send("second message")
        try await waitUntil("second reply", timeout: .seconds(15)) {
            second.messages.contains { $0.text == "You said: second message" && $0.status == .complete }
        }
        try await waitForIdle(second)
        #expect(second.messages.map(\.text) == ["!slow 1", "1 2 3 4", "second message", "You said: second message"])
    }

    @Test func listingAndDeleting() async throws {
        let model = makeModel()
        model.send("list me")
        try await waitForIdle(model)
        let list = ConversationListModel(api: LiveServer.api())
        await list.refresh()
        #expect(list.conversations.contains { $0.id == model.conversationID && $0.preview == "You said: list me" })
        try await LiveServer.api().deleteConversation(model.conversationID)
        await #expect(throws: APIError.notFound(code: "conversation_not_found")) {
            _ = try await LiveServer.api().conversation(id: model.conversationID)
        }
    }

    /// `!read` searches the server's mail index and opens the best match. With `make dev-mail`
    /// loaded, the reply lists the emails and one opens; without mail, it lists none.
    @Test func sourcesUnderAReplyOpenTheEmailAsSIFTReadIt() async throws {
        let api = LiveServer.api()
        let hasMail = try await api.status().mail?.enabled == true
        let model = makeModel()
        model.send("!read water heater")
        try await waitForIdle(model)
        let reply = try #require(model.messages.last)
        #expect(reply.status == .complete)
        guard hasMail else {
            #expect(reply.sources.isEmpty && reply.text.contains("No mail index"))
            return
        }
        let opened = try #require(reply.sources.first { $0.opened })
        #expect(reply.sources.count > 1) // the search results, one of them read in full

        let email = try await api.source(
            conversationID: model.conversationID, messageID: reply.id, sourceID: opened.id)
        #expect(email.id == opened.id && email.subject == opened.subject && email.date == opened.date)
        #expect(!email.body.isEmpty)

        let reloaded = makeModel(isNew: false, id: model.conversationID)
        await reloaded.load()
        #expect(reloaded.messages.last?.sources == reply.sources)
        await #expect(throws: APIError.notFound(code: "source_not_found")) {
            _ = try await api.source(conversationID: model.conversationID, messageID: reply.id, sourceID: "e999999")
        }
    }
}
