import Foundation
import Testing
@testable import SiftCore

// MARK: - Fake API

/// Scriptable `SiftAPI`. Event streams are driven by the test: each `events()` call is recorded
/// and its continuation kept, so the test decides what arrives and when the connection drops.
final class FakeSiftAPI: SiftAPI, @unchecked Sendable {
    struct EventsCall: Equatable {
        let turnID: String
        let after: Int
    }

    struct StartCall: Equatable {
        let conversationID: String
        let text: String
        let clientMessageID: String
        var scope: [String]? = nil
    }

    enum StreamPlan: Sendable {
        /// The test drives the stream with `yield` / `finish`.
        case manual
        /// The connection fails immediately.
        case fail(APIError)
    }

    private let lock = NSLock()
    private var startResults: [Result<StartTurnResponse, APIError>] = []
    private var _startCalls: [StartCall] = []
    private var detailResults: [Result<ConversationDetail, APIError>] = []
    private var _detailCalls = 0
    private var _eventsCalls: [EventsCall] = []
    private var continuations: [AsyncThrowingStream<SequencedEvent, any Error>.Continuation] = []
    private var cancelledStreams: Set<Int> = []
    private var _cancelCalls: [String] = []
    private var _streamPlan: @Sendable (_ index: Int) -> StreamPlan = { _ in .manual }
    private var pageResults: [Result<ConversationPage, APIError>] = []
    private var _deleteCalls: [String] = []
    private var deleteResult: APIError?
    private var _mail: MailStatus?
    private var statusError: APIError?
    private var _statusCalls = 0
    private var sourceEmails: [String: SourceEmail] = [:]
    private var placesResult: Result<[Place], APIError> = .success([])
    private var mediaResults: [MediaImageKey: Result<Data, APIError>] = [:]
    private var _mediaCalls: [MediaImageKey] = []

    private func locked<T>(_ body: () throws -> T) rethrows -> T {
        lock.lock()
        defer { lock.unlock() }
        return try body()
    }

    // Scripting

    func queueStart(_ results: Result<StartTurnResponse, APIError>...) { locked { startResults += results } }
    /// Detail responses are consumed in order; the last one keeps being returned.
    func queueDetail(_ results: Result<ConversationDetail, APIError>...) { locked { detailResults += results } }
    func queuePage(_ results: Result<ConversationPage, APIError>...) { locked { pageResults += results } }
    func failDeletes(with error: APIError?) { locked { deleteResult = error } }
    func setMail(_ mail: MailStatus?) { locked { _mail = mail } }
    func setPlaces(_ result: Result<[Place], APIError>) { locked { placesResult = result } }
    func failStatus(with error: APIError?) { locked { statusError = error } }
    func setSourceEmail(_ email: SourceEmail) { locked { sourceEmails[email.id] = email } }
    /// Unset images fail with `.notFound("media_not_found")`.
    func setMediaImage(_ key: MediaImageKey, _ result: Result<Data, APIError>) { locked { mediaResults[key] = result } }
    func setStreamPlan(_ plan: @escaping @Sendable (_ index: Int) -> StreamPlan) { locked { _streamPlan = plan } }

    func yield(_ stream: Int, _ events: SequencedEvent...) {
        let continuation = locked { continuations[stream] }
        for event in events { continuation.yield(event) }
    }

    func finish(_ stream: Int, throwing error: APIError? = nil) {
        let continuation = locked { continuations[stream] }
        if let error { continuation.finish(throwing: error) } else { continuation.finish() }
    }

    // Inspection

    var startCalls: [StartCall] { locked { _startCalls } }
    var detailCalls: Int { locked { _detailCalls } }
    var eventsCalls: [EventsCall] { locked { _eventsCalls } }
    var cancelCalls: [String] { locked { _cancelCalls } }
    var deleteCalls: [String] { locked { _deleteCalls } }
    var statusCalls: Int { locked { _statusCalls } }
    var mediaCalls: [MediaImageKey] { locked { _mediaCalls } }
    /// The consumer cancelled this stream (the client closed the connection).
    func wasCancelled(_ stream: Int) -> Bool { locked { cancelledStreams.contains(stream) } }

    private func markCancelled(_ stream: Int) { locked { _ = cancelledStreams.insert(stream) } }

    // SiftAPI

    func status() async throws -> ServerStatus {
        let (mail, error): (MailStatus?, APIError?) = locked {
            _statusCalls += 1
            return (_mail, statusError)
        }
        if let error { throw error }
        return ServerStatus(
            version: "0.1.0", revision: nil, runner: "fake", model: "claude-opus-5-5", effort: "medium",
            claudeAuth: "subscription", cliVersion: nil, activeTurns: 0, maxConcurrentTurns: 2, rateLimit: nil,
            mail: mail)
    }

    func conversations(limit: Int, before: String?) async throws -> ConversationPage {
        let result = locked { pageResults.isEmpty ? .success(ConversationPage(conversations: [], nextBefore: nil)) : pageResults.removeFirst() }
        return try result.get()
    }

    func conversation(id: String) async throws -> ConversationDetail {
        let result: Result<ConversationDetail, APIError> = locked {
            _detailCalls += 1
            if detailResults.isEmpty { return .failure(.notFound(code: "conversation_not_found")) }
            return detailResults.count > 1 ? detailResults.removeFirst() : detailResults[0]
        }
        return try result.get()
    }

    func places() async throws -> [Place] {
        let result = locked { placesResult }
        return try result.get()
    }

    func startTurn(
        conversationID: String, text: String, clientMessageID: String, context: ClientContext, scope: [String]?
    ) async throws -> StartTurnResponse {
        let result = locked {
            _startCalls.append(StartCall(
                conversationID: conversationID, text: text, clientMessageID: clientMessageID, scope: scope))
            return startResults.isEmpty ? .success(Fixtures.started()) : startResults.removeFirst()
        }
        return try result.get()
    }

    func cancelTurn(_ turnID: String) async throws {
        locked { _cancelCalls.append(turnID) }
    }

    func deleteConversation(_ id: String) async throws {
        let error = locked {
            _deleteCalls.append(id)
            return deleteResult
        }
        if let error { throw error }
    }

    func source(conversationID: String, messageID: String, sourceID: String) async throws -> SourceEmail {
        guard let email = locked({ sourceEmails[sourceID] }) else {
            throw APIError.notFound(code: "source_not_found")
        }
        return email
    }

    func mediaImage(
        conversationID: String, messageID: String, mediaID: String, size: MediaImageSize, page: Int
    ) async throws -> Data {
        let key = MediaImageKey(
            conversationID: conversationID, messageID: messageID, mediaID: mediaID, size: size, page: page)
        let result = locked {
            _mediaCalls.append(key)
            return mediaResults[key] ?? .failure(.notFound(code: "media_not_found"))
        }
        return try result.get()
    }

    func events(turnID: String, after: Int) -> AsyncThrowingStream<SequencedEvent, any Error> {
        let (stream, continuation) = AsyncThrowingStream<SequencedEvent, any Error>.makeStream()
        let (index, plan) = locked {
            _eventsCalls.append(EventsCall(turnID: turnID, after: after))
            continuations.append(continuation)
            let index = continuations.count - 1
            return (index, _streamPlan(index))
        }
        continuation.onTermination = { [weak self] termination in
            if case .cancelled = termination { self?.markCancelled(index) }
        }
        if case .fail(let error) = plan {
            continuation.finish(throwing: error)
        }
        return stream
    }
}

// MARK: - Fake background tasks

@MainActor
final class FakeBackgroundTasks: BackgroundTasking {
    private var nextID = 0
    private var handlers: [Int: @MainActor @Sendable () -> Void] = [:]
    private(set) var begun: [Int] = []
    private(set) var ended: [Int] = []

    var activeCount: Int { handlers.count }

    func begin(name: String, onExpire: @escaping @MainActor @Sendable () -> Void) -> Int {
        nextID += 1
        begun.append(nextID)
        handlers[nextID] = onExpire
        return nextID
    }

    func end(_ id: Int) {
        ended.append(id)
        handlers[id] = nil
    }

    /// Simulates iOS running out of background time.
    func expireAll() {
        for handler in Array(handlers.values) { handler() }
    }
}

// MARK: - Fixtures

enum Fixtures {
    static let date = Date(timeIntervalSince1970: 1_796_000_000)

    static func started(turn: String = "t1", user: String = "u1", assistant: String = "a1") -> StartTurnResponse {
        StartTurnResponse(turnID: turn, conversationID: "c1", userMessageID: user, assistantMessageID: assistant)
    }

    static func meta(_ seq: Int, turn: String = "t1", assistant: String = "a1") -> SequencedEvent {
        SequencedEvent(seq: seq, event: .meta(TurnMeta(
            turnID: turn, conversationID: "c1", userMessageID: "u-\(turn)", assistantMessageID: assistant,
            model: "claude-opus-5-5", startedAt: date)))
    }

    static func status(_ seq: Int, _ phase: TurnPhase, detail: String? = nil) -> SequencedEvent {
        SequencedEvent(seq: seq, event: .status(TurnStatus(phase: phase, detail: detail)))
    }

    static func delta(_ seq: Int, _ text: String) -> SequencedEvent {
        SequencedEvent(seq: seq, event: .delta(TurnDelta(text: text)))
    }

    static func done(_ seq: Int, _ text: String, status: DoneStatus = .complete) -> SequencedEvent {
        SequencedEvent(seq: seq, event: .done(TurnDone(
            status: status, assistantMessageID: nil, text: text, stopReason: nil, usage: nil,
            costUSD: nil, durationMS: nil, numTurns: nil)))
    }

    static func error(
        _ seq: Int, _ code: TurnErrorCode, partial: String, retryable: Bool = false, resetsAt: Date? = nil
    ) -> SequencedEvent {
        SequencedEvent(seq: seq, event: .error(TurnFailure(
            code: code, message: "server says \(code.rawValue)", retryable: retryable,
            resetsAt: resetsAt, partialText: partial)))
    }

    static func message(
        _ id: String, _ role: MessageRole, _ text: String, turn: String, status: MessageStatus = .complete,
        error: MessageError? = nil
    ) -> ConversationMessage {
        ConversationMessage(id: id, turnID: turn, role: role, text: text, status: status, createdAt: date, error: error)
    }

    static func detail(_ messages: [ConversationMessage], active: ActiveTurn? = nil, title: String = "Chat") -> ConversationDetail {
        ConversationDetail(
            conversation: ConversationInfo(id: "c1", title: title, createdAt: date, updatedAt: date),
            messages: messages, activeTurn: active)
    }

    static func summary(_ id: String, updated: TimeInterval, active: String? = nil) -> ConversationSummary {
        ConversationSummary(
            id: id, title: id, createdAt: date, updatedAt: Date(timeIntervalSince1970: updated),
            preview: "…", activeTurnID: active)
    }
}

// MARK: - Waiting

struct WaitTimeout: Error, CustomStringConvertible {
    let description: String
}

/// Polls `condition` on the main actor until it holds, letting the model's tasks run meanwhile.
@MainActor
func waitUntil(
    _ what: String = "condition",
    timeout: Duration = .seconds(5),
    sourceLocation: SourceLocation = #_sourceLocation,
    _ condition: () -> Bool
) async throws {
    let clock = ContinuousClock()
    let deadline = clock.now + timeout
    while !condition() {
        if clock.now >= deadline {
            Issue.record("Timed out waiting for \(what)", sourceLocation: sourceLocation)
            throw WaitTimeout(description: what)
        }
        try await Task.sleep(for: .milliseconds(2))
    }
}

/// Gives already-scheduled tasks a chance to run (used to assert that nothing else happens).
@MainActor
func settle() async throws {
    try await Task.sleep(for: .milliseconds(30))
}
