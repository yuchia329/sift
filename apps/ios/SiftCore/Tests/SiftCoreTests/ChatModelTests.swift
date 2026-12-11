import Foundation
import Testing
@testable import SiftCore

/// Drives `ChatModel` against `FakeSiftAPI` with zero-delay backoff, no delta coalescing and
/// fake background tasks. Shorthands: `meta`, `delta`, `done`, … come from `Fixtures`.
@MainActor
@Suite("ChatModel")
struct ChatModelTests {
    let api = FakeSiftAPI()
    let background = FakeBackgroundTasks()

    private func makeModel(isNew: Bool = true) -> ChatModel {
        ChatModel(
            conversationID: "c1", isNew: isNew, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .zero,
            clientContext: { ClientContext(tz: "UTC", now: "2026-12-05T21:04:05.000+00:00", locale: "en_US") })
    }

    private func isFailed(_ model: ChatModel) -> Bool {
        if case .failed = model.phase { true } else { false }
    }

    /// Sends "Hi" and waits until the first events stream is open.
    private func sendAndAttach(_ model: ChatModel, text: String = "Hi") async throws {
        model.send(text)
        try await waitUntil("events stream opened") { api.eventsCalls.count == 1 }
    }

    // MARK: Rule 1: send

    @Test func sendShowsUserBubbleImmediatelyAndAttachesFromZero() async throws {
        let model = makeModel()
        model.send("  Hello there \n")
        #expect(model.messages.map(\.text) == ["Hello there"])
        #expect(model.messages[0].isPending)
        #expect(model.phase == .sending)
        #expect(!model.canSend)

        try await waitUntil("attached") { api.eventsCalls.count == 1 }
        #expect(api.eventsCalls == [.init(turnID: "t1", after: 0)])
        #expect(api.startCalls.map(\.text) == ["Hello there"])
        #expect(model.messages.map(\.id) == ["u1", "a1"])
        #expect(model.messages[0].isPending == false)
        #expect(model.phase == .streaming)
        #expect(model.activityText == "Starting…")
    }

    @Test func postRetriesTransportErrorsWithSameClientMessageID() async throws {
        api.queueStart(.failure(.transport(.networkConnectionLost)), .failure(.transport(.timedOut)), .success(Fixtures.started()))
        let model = makeModel()
        try await sendAndAttach(model)
        let ids = api.startCalls.map(\.clientMessageID)
        #expect(ids.count == 3)
        #expect(Set(ids).count == 1)
    }

    @Test func failedPostOffersRetryThatReusesClientMessageID() async throws {
        api.queueStart(
            .failure(.transport(.notConnectedToInternet)), .failure(.transport(.notConnectedToInternet)),
            .failure(.transport(.notConnectedToInternet)), .success(Fixtures.started()))
        let model = makeModel()
        model.send("Hi")
        try await waitUntil("send failed") { isFailed(model) }
        #expect(api.startCalls.count == 3) // first try + 2 retries
        #expect(model.alert?.canRetry == true)
        #expect(model.messages.last?.isPending == true)
        #expect(background.activeCount == 0)

        model.retry()
        try await waitUntil("attached after retry") { api.eventsCalls.count == 1 }
        #expect(Set(api.startCalls.map(\.clientMessageID)).count == 1)
        #expect(api.startCalls.count == 4)
    }

    @Test func serverBusyShowsRetryBanner() async throws {
        api.queueStart(.failure(.serverBusy(retryAfter: 5)), .success(Fixtures.started()))
        let model = makeModel()
        model.send("Hi")
        try await waitUntil("busy banner") { isFailed(model) }
        #expect(model.alert?.kind == .serverBusy)
        #expect(model.alert?.canRetry == true)
        #expect(api.startCalls.count == 1) // 429 is not retried automatically
        model.retry()
        try await waitUntil("attached") { api.eventsCalls.count == 1 }
        #expect(api.startCalls[0].clientMessageID == api.startCalls[1].clientMessageID)
    }

    // MARK: Rules 2, 3: seq ordering and text accumulation

    @Test func reconnectsAfterDropFromLastSeqAndUsesDoneText() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.status(2, .thinking), Fixtures.delta(3, "Hel"),
                  Fixtures.delta(4, "lo "), Fixtures.delta(5, "wor"))
        try await waitUntil("five events applied") { model.lastAppliedSeq == 5 }
        #expect(model.messages.last?.text == "Hello wor")
        api.finish(0, throwing: .transport(.networkConnectionLost))

        try await waitUntil("re-attached") { api.eventsCalls.count == 2 }
        #expect(api.eventsCalls[1] == .init(turnID: "t1", after: 5))
        api.yield(1, Fixtures.delta(6, "ld"), Fixtures.done(7, "Hello world"))
        try await waitUntil("turn done") { model.phase == .idle }

        let reply = try #require(model.messages.last)
        #expect(reply.text == "Hello world")
        #expect(reply.status == .complete)
        #expect(model.activeTurnID == nil)
        #expect(model.canSend)
        #expect(background.activeCount == 0)
    }

    @Test func duplicateEventsFromOverlappingReplaysAreIgnored() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "A"), Fixtures.delta(3, "B"))
        api.finish(0, throwing: .transport(.networkConnectionLost))
        try await waitUntil("re-attached") { api.eventsCalls.count == 2 }
        #expect(api.eventsCalls[1].after == 3)

        api.yield(1, Fixtures.meta(1), Fixtures.delta(2, "A"), Fixtures.delta(3, "B"), Fixtures.delta(4, "C"), Fixtures.delta(4, "C"))
        try await waitUntil("seq 4 applied") { model.lastAppliedSeq == 4 }
        #expect(model.messages.last?.text == "ABC")
        api.yield(1, Fixtures.done(5, "ABC"))
        try await waitUntil("done") { model.phase == .idle }
        #expect(model.messages.map(\.text) == ["Hi", "ABC"])
    }

    @Test func deltasAreCoalescedBeforePublishing() async throws {
        let model = ChatModel(
            conversationID: "c1", isNew: true, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .milliseconds(300))
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "a"), Fixtures.delta(3, "b"), Fixtures.delta(4, "c"))
        try await waitUntil("events applied") { model.lastAppliedSeq == 4 }
        #expect(model.messages.last?.text == "") // buffered, not yet published
        try await waitUntil("flushed") { model.messages.last?.text == "abc" }
    }

    @Test func turnErrorKeepsPartialTextAndShowsRateLimitBanner() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        let resets = Date().addingTimeInterval(3600)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "Partial"),
                  Fixtures.error(3, .rateLimited, partial: "Partial", resetsAt: resets))
        try await waitUntil("failed") { isFailed(model) }
        #expect(model.alert?.kind == .rateLimited)
        #expect(model.alert?.message.contains("Resets") == true)
        let reply = try #require(model.messages.last)
        #expect(reply.text == "Partial")
        #expect(reply.status == .error)
        #expect(reply.errorCode == .rateLimited)
        #expect(model.activeTurnID == nil)
        #expect(model.canSend)
    }

    @Test func interruptedTurnRetriesAsNewMessage() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "Half"), Fixtures.error(3, .interrupted, partial: "Half"))
        try await waitUntil("failed") { isFailed(model) }
        #expect(model.alert?.kind == .interrupted)
        #expect(model.alert?.canRetry == true)
        #expect(model.messages.last?.status == .interrupted)

        api.queueStart(.success(Fixtures.started(turn: "t2", user: "u2", assistant: "a2")))
        model.retry()
        try await waitUntil("second turn attached") { api.eventsCalls.count == 2 }
        #expect(api.eventsCalls[1] == .init(turnID: "t2", after: 0))
        #expect(api.startCalls[1].text == "Hi")
        #expect(api.startCalls[1].clientMessageID != api.startCalls[0].clientMessageID)
    }

    // MARK: Rule 4: background time

    @Test func backgroundExpiryCancelsOnlyTheLocalStream() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        #expect(background.activeCount == 1)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "Par"))
        try await waitUntil("events applied") { model.lastAppliedSeq == 2 }

        background.expireAll()
        try await waitUntil("stream closed") { api.wasCancelled(0) }
        #expect(background.activeCount == 0)
        #expect(background.ended == background.begun)
        #expect(api.cancelCalls.isEmpty) // the server turn keeps running
        try await settle()
        #expect(api.eventsCalls.count == 1) // no reconnect while suspended

        model.scenePhaseChanged(.active)
        try await waitUntil("re-attached") { api.eventsCalls.count == 2 }
        #expect(api.eventsCalls[1] == .init(turnID: "t1", after: 2))
        api.yield(1, Fixtures.delta(3, "tial"), Fixtures.done(4, "Partial"))
        try await waitUntil("done") { model.phase == .idle }
        #expect(model.messages.last?.text == "Partial")
    }

    // MARK: Rule 5: foreground

    @Test func foregroundCancelsStreamAndReattachesFromLastAppliedSeq() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "Hi"), Fixtures.delta(3, " there"))
        try await waitUntil("events applied") { model.lastAppliedSeq == 3 }

        model.scenePhaseChanged(.inactive)
        model.scenePhaseChanged(.background)
        #expect(api.eventsCalls.count == 1)
        model.scenePhaseChanged(.active)
        try await waitUntil("re-attached") { api.eventsCalls.count == 2 }
        #expect(api.eventsCalls[1].after == 3)
        try await waitUntil("old stream cancelled") { api.wasCancelled(0) }

        api.yield(1, Fixtures.done(4, "Hi there"))
        try await waitUntil("done") { model.phase == .idle }
        #expect(model.messages.last?.text == "Hi there")
    }

    @Test func neverReconnectsAfterTerminalEvent() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.done(2, "Done"))
        try await waitUntil("done") { model.phase == .idle }
        api.finish(0, throwing: .transport(.networkConnectionLost))
        model.scenePhaseChanged(.active)
        try await settle()
        #expect(api.eventsCalls.count == 1)
    }

    // MARK: Rule 6: transport errors

    @Test func showsConnectionLostAfterTwoMinutesOfFailures() async throws {
        api.setStreamPlan { index in index == 0 ? .manual : .fail(.transport(.notConnectedToInternet)) }
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "Hi"))
        try await waitUntil("events applied") { model.lastAppliedSeq == 2 }
        api.finish(0, throwing: .transport(.networkConnectionLost))

        try await waitUntil("gave up") { isFailed(model) }
        #expect(model.alert?.kind == .connectionLost)
        #expect(model.alert?.canRetry == true)
        // Waits of 0.5, 1, 2, 4, 8, then 10 s: the 17th failure comes 125.5 s after the first.
        #expect(api.eventsCalls.count == 17)
        #expect(api.eventsCalls.dropFirst().allSatisfy { $0 == .init(turnID: "t1", after: 2) })
        #expect(model.canStop) // the server may still be running the turn
        #expect(!model.canSend)

        api.setStreamPlan { _ in .manual }
        model.retry()
        try await waitUntil("re-attached") { api.eventsCalls.count == 18 }
        #expect(model.phase == .streaming)
        api.yield(17, Fixtures.done(3, "Hi!"))
        try await waitUntil("done") { model.phase == .idle }
        #expect(model.messages.last?.text == "Hi!")
    }

    @Test func reconnectingPhaseIsShownWhileRetrying() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1))
        api.finish(0, throwing: .transport(.networkConnectionLost))
        try await waitUntil("second connection") { api.eventsCalls.count == 2 }
        #expect(model.phase == .reconnecting)
        #expect(model.activityText == "Reconnecting…")
        api.yield(1, Fixtures.status(2, .thinking))
        try await waitUntil("back to streaming") { model.phase == .streaming }
        #expect(model.activityText == "Thinking…")
    }

    @Test func footerShowsWhatTheToolIsDoing() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.status(2, .tool, detail: "Searching email for “water heater”"))
        try await waitUntil("tool status") { model.lastAppliedSeq == 2 }
        #expect(model.activityText == "Searching email for “water heater”…")

        api.yield(0, Fixtures.status(3, .writing), Fixtures.delta(4, "Found two."))
        try await waitUntil("writing") { model.lastAppliedSeq == 4 }
        #expect(model.activityText == nil)

        api.yield(0, Fixtures.status(5, .tool, detail: "Reading an email"))
        try await waitUntil("second tool") { model.lastAppliedSeq == 5 }
        #expect(model.activityText == "Reading an email…")

        api.yield(0, Fixtures.status(6, .tool))
        try await waitUntil("tool without detail") { model.lastAppliedSeq == 6 }
        #expect(model.activityText == "Working…")

        api.yield(0, Fixtures.status(7, .retrying, detail: "attempt 2 of 10"))
        try await waitUntil("retrying") { model.lastAppliedSeq == 7 }
        #expect(model.activityText == "Retrying (attempt 2 of 10)…")

        api.yield(0, Fixtures.done(8, "Found two."))
        try await waitUntil("done") { model.phase == .idle }
        #expect(model.activityText == nil)
        #expect(model.turnStatus == nil)
    }

    @Test func unknownPhaseHidesTheFooterAndTheTurnContinues() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.status(2, .tool, detail: "Counting emails from jane@example.com"))
        try await waitUntil("tool status") { model.lastAppliedSeq == 2 }
        #expect(model.activityText == "Counting emails from jane@example.com…")

        api.yield(0, Fixtures.status(3, .unknown("pondering"), detail: "something new"))
        try await waitUntil("unknown phase applied") { model.lastAppliedSeq == 3 }
        #expect(model.turnStatus?.phase == .unknown("pondering"))
        #expect(model.activityText == nil)
        #expect(model.phase == .streaming)

        api.yield(0, Fixtures.delta(4, "42"), Fixtures.done(5, "42"))
        try await waitUntil("done") { model.phase == .idle }
        #expect(model.messages.last?.text == "42")
    }

    // MARK: Rule 7: 404 / 409

    @Test func turnNotFoundReloadsConversation() async throws {
        api.queueDetail(.success(Fixtures.detail([
            Fixtures.message("u1", .user, "Hi", turn: "t1"),
            Fixtures.message("a1", .assistant, "Hello world", turn: "t1"),
        ])))
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "Hel"))
        api.finish(0, throwing: .transport(.networkConnectionLost))
        try await waitUntil("re-attach attempt") { api.eventsCalls.count == 2 }
        api.finish(1, throwing: .notFound(code: "turn_not_found"))

        try await waitUntil("reloaded") { model.phase == .idle }
        #expect(api.detailCalls == 1)
        #expect(model.messages.map(\.text) == ["Hi", "Hello world"])
        #expect(model.messages.last?.status == .complete)
        #expect(model.activeTurnID == nil)
        try await settle()
        #expect(api.eventsCalls.count == 2)
    }

    @Test func turnNotFoundAttachesToActiveTurnFromReload() async throws {
        api.queueDetail(.success(Fixtures.detail([
            Fixtures.message("u1", .user, "Hi", turn: "t1"),
            Fixtures.message("a1", .assistant, "Hello", turn: "t1"),
            Fixtures.message("u2", .user, "More", turn: "t2"),
            Fixtures.message("a2", .assistant, "", turn: "t2", status: .streaming),
        ], active: ActiveTurn(id: "t2", lastSeq: 3))))
        let model = makeModel()
        try await sendAndAttach(model)
        api.finish(0, throwing: .notFound(code: "turn_not_found"))
        try await waitUntil("attached to t2") { api.eventsCalls.count == 2 }
        #expect(api.eventsCalls[1] == .init(turnID: "t2", after: 0))
        api.yield(1, Fixtures.meta(1, turn: "t2", assistant: "a2"), Fixtures.delta(2, "Even more"), Fixtures.done(3, "Even more"))
        try await waitUntil("done") { model.phase == .idle }
        #expect(model.messages.map(\.text) == ["Hi", "Hello", "More", "Even more"])
    }

    @Test func reloadAfterServerRestartShowsInterruptedRetry() async throws {
        api.queueDetail(.success(Fixtures.detail([
            Fixtures.message("u1", .user, "Hi", turn: "t1"),
            Fixtures.message("a1", .assistant, "Hal", turn: "t1", status: .interrupted),
        ])))
        let model = makeModel()
        try await sendAndAttach(model)
        api.finish(0, throwing: .notFound(code: "turn_not_found"))
        try await waitUntil("failed") { isFailed(model) }
        #expect(model.alert?.kind == .interrupted)
        #expect(model.alert?.canRetry == true)
        #expect(model.messages.last?.status == .interrupted)
    }

    @Test func conversationBusyFollowsActiveTurnThenSendsQueuedMessage() async throws {
        api.queueStart(.failure(.conversationBusy(activeTurnID: "t0")), .success(Fixtures.started()))
        api.queueDetail(.success(Fixtures.detail([
            Fixtures.message("u0", .user, "Earlier", turn: "t0"),
            Fixtures.message("a0", .assistant, "", turn: "t0", status: .streaming),
        ], active: ActiveTurn(id: "t0", lastSeq: 1))))
        let model = makeModel(isNew: false)
        model.send("Hi")
        try await waitUntil("attached to busy turn") { api.eventsCalls.count == 1 }
        #expect(api.eventsCalls[0] == .init(turnID: "t0", after: 0))
        #expect(model.messages.map(\.text) == ["Earlier", "", "Hi"])
        #expect(model.messages.last?.isPending == true)
        #expect(model.hasQueuedMessage)

        api.yield(0, Fixtures.meta(1, turn: "t0", assistant: "a0"), Fixtures.delta(2, "Busy reply"), Fixtures.done(3, "Busy reply"))
        try await waitUntil("queued message sent") { api.eventsCalls.count == 2 }
        #expect(api.eventsCalls[1] == .init(turnID: "t1", after: 0))
        #expect(api.startCalls.count == 2)
        #expect(api.startCalls[0].clientMessageID == api.startCalls[1].clientMessageID)

        api.yield(1, Fixtures.meta(1), Fixtures.done(2, "Answer"))
        try await waitUntil("done") { model.phase == .idle }
        #expect(model.messages.map(\.text) == ["Earlier", "Busy reply", "Hi", "Answer"])
        #expect(!model.hasQueuedMessage)
    }

    @Test func unauthorizedStreamOffersSettings() async throws {
        api.setStreamPlan { _ in .fail(.unauthorized) }
        let model = makeModel()
        model.send("Hi")
        try await waitUntil("failed") { isFailed(model) }
        #expect(model.alert?.kind == .settings)
        #expect(model.alert?.opensSettings == true)
        #expect(api.eventsCalls.count == 1) // not retried in a loop
    }

    // MARK: Rule 8: cold load

    @Test func coldLoadWithActiveTurnAttachesFromZeroAndRebuildsText() async throws {
        api.queueDetail(.success(Fixtures.detail([
            Fixtures.message("u1", .user, "Question", turn: "t1"),
            Fixtures.message("a1", .assistant, "stale partial", turn: "t1", status: .streaming),
        ], active: ActiveTurn(id: "t1", lastSeq: 4), title: "Questions")))
        let model = makeModel(isNew: false)
        await model.load()
        #expect(model.title == "Questions")
        try await waitUntil("attached") { api.eventsCalls.count == 1 }
        #expect(api.eventsCalls[0] == .init(turnID: "t1", after: 0))
        #expect(model.phase == .streaming)
        #expect(model.canStop)

        api.yield(0, Fixtures.meta(1), Fixtures.status(2, .writing), Fixtures.delta(3, "Hello"), Fixtures.delta(4, " there"))
        try await waitUntil("replayed") { model.lastAppliedSeq == 4 }
        #expect(model.messages.map(\.text) == ["Question", "Hello there"])
        api.yield(0, Fixtures.done(5, "Hello there"))
        try await waitUntil("done") { model.phase == .idle }
        #expect(model.messages.count == 2)
    }

    @Test func coldLoadWithoutActiveTurnJustShowsHistory() async throws {
        api.queueDetail(.success(Fixtures.detail([
            Fixtures.message("u1", .user, "Q", turn: "t1"),
            Fixtures.message("a1", .assistant, "A", turn: "t1"),
        ])))
        let model = makeModel(isNew: false)
        await model.load()
        #expect(model.messages.map(\.text) == ["Q", "A"])
        #expect(model.phase == .idle)
        #expect(api.eventsCalls.isEmpty)
    }

    @Test func coldLoadEndingInInterruptedReplyOffersRetry() async throws {
        api.queueDetail(.success(Fixtures.detail([
            Fixtures.message("u1", .user, "Question", turn: "t1"),
            Fixtures.message("a1", .assistant, "Half an ans", turn: "t1", status: .interrupted),
        ])))
        let model = makeModel(isNew: false)
        await model.load()
        #expect(model.alert?.kind == .interrupted)
        #expect(model.alert?.canRetry == true)
        #expect(model.canSend)

        model.retry()
        try await waitUntil("re-sent") { api.eventsCalls.count == 1 }
        #expect(api.startCalls.map(\.text) == ["Question"])
    }

    @Test func loadingUnknownConversationIsEmptyNotAnError() async throws {
        let model = makeModel(isNew: false) // the fake answers 404 conversation_not_found
        await model.load()
        #expect(model.phase == .idle)
        #expect(model.messages.isEmpty)
    }

    // MARK: Rule 9: stop

    @Test func stopCancelsTurnAndKeepsPartialText() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "Partial"))
        try await waitUntil("delta applied") { model.messages.last?.text == "Partial" }
        #expect(model.canStop)

        model.stop()
        #expect(!model.canStop)
        try await waitUntil("cancel posted") { api.cancelCalls == ["t1"] }
        api.yield(0, Fixtures.done(3, "Partial", status: .cancelled))
        try await waitUntil("cancelled") { model.phase == .idle }
        let reply = try #require(model.messages.last)
        #expect(reply.text == "Partial")
        #expect(reply.status == .cancelled)
        #expect(api.eventsCalls.count == 1)
        #expect(background.activeCount == 0)
    }

    // MARK: Leaving the screen

    @Test func deactivateClosesStreamAndLoadResumesIt() async throws {
        let model = makeModel()
        try await sendAndAttach(model)
        api.yield(0, Fixtures.meta(1), Fixtures.delta(2, "Hel"))
        try await waitUntil("applied") { model.lastAppliedSeq == 2 }
        model.deactivate()
        try await waitUntil("closed") { api.wasCancelled(0) }
        #expect(api.cancelCalls.isEmpty)

        await model.load()
        try await waitUntil("resumed") { api.eventsCalls.count == 2 }
        #expect(api.eventsCalls[1].after == 2)
    }
}
