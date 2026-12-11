import Foundation
import Observation

/// One conversation: sending messages and following the server-owned turn through flaky mobile
/// connections. The server keeps every turn's events in a replayable, seq-numbered log, so the
/// client can always drop its connection and re-attach from the last event it applied.
@MainActor
@Observable
public final class ChatModel {
    public let conversationID: String
    public private(set) var title: String?
    public private(set) var messages: [ChatMessage] = []
    public private(set) var phase: ChatPhase = .idle
    public private(set) var isLoading = false
    /// The turn being followed; `nil` once a terminal event (or the reloaded history) ended it.
    public private(set) var activeTurnID: String?
    /// The assistant message receiving the stream.
    public private(set) var streamingMessageID: String?
    /// Latest `status` of the running turn: phase and detail (drives the "Thinking…" footer).
    public private(set) var turnStatus: TurnStatus?
    /// Latest rate-limit snapshot seen on a stream.
    public private(set) var rateLimit: RateLimitSnapshot?
    public private(set) var isStopping = false
    /// A message that got 409 `conversation_busy`; it is sent when the running turn finishes.
    private var queuedSend: Outgoing?

    /// Highest event seq applied to the transcript; re-attaching resumes after it.
    @ObservationIgnored public private(set) var lastAppliedSeq = 0

    @ObservationIgnored private let api: any SiftAPI
    @ObservationIgnored private let backgroundTasks: any BackgroundTasking
    @ObservationIgnored private let backoff: Backoff
    @ObservationIgnored private let coalesceInterval: Duration
    @ObservationIgnored private let makeContext: @Sendable () -> ClientContext

    @ObservationIgnored private var isNew: Bool
    @ObservationIgnored private var isActive = true
    @ObservationIgnored private var streamTask: Task<Void, Never>?
    @ObservationIgnored private var streamGeneration = 0
    @ObservationIgnored private var flushTask: Task<Void, Never>?
    @ObservationIgnored private var pendingDelta = ""
    @ObservationIgnored private var backgroundTaskID: Int?
    @ObservationIgnored private var retryAction: RetryAction?

    /// Extra POST attempts on transport errors, reusing the same `client_message_id`.
    static let postRetries = 2

    private struct Outgoing: Equatable {
        let text: String
        let clientMessageID: String
        /// The places the message may look in; empty means everywhere.
        var scope: [PlaceRef] = []
        var localMessageID: String { "local-\(clientMessageID)" }
    }

    private enum RetryAction {
        /// POST again with the same `client_message_id` (safe: the server dedupes).
        case resend(Outgoing)
        /// The turn failed after it started: send the text again as a new message.
        case resendAsNew(String, scope: [PlaceRef])
        /// Re-open the event stream from `lastAppliedSeq`.
        case reattach
        /// Fetch the conversation again.
        case reload
    }

    /// - Parameters:
    ///   - isNew: a conversation created on this device that the server doesn't know yet.
    ///   - coalesceInterval: streamed text is published to the UI at most this often.
    public init(
        conversationID: String,
        isNew: Bool = false,
        api: any SiftAPI,
        backgroundTasks: any BackgroundTasking = NoopBackgroundTasks(),
        backoff: Backoff = .live,
        coalesceInterval: Duration = .milliseconds(60),
        clientContext: @escaping @Sendable () -> ClientContext = { ClientContext.current() }
    ) {
        self.conversationID = conversationID
        self.isNew = isNew
        self.api = api
        self.backgroundTasks = backgroundTasks
        self.backoff = backoff
        self.coalesceInterval = coalesceInterval
        self.makeContext = clientContext
    }

    // MARK: - State for the UI

    public var isBusy: Bool {
        switch phase {
        case .sending, .streaming, .reconnecting: true
        case .idle, .failed: false
        }
    }

    public var canSend: Bool { !isBusy && !isLoading && activeTurnID == nil }
    public var canStop: Bool { activeTurnID != nil && !isStopping }
    public var hasQueuedMessage: Bool { queuedSend != nil }

    public var alert: ChatAlert? {
        if case .failed(let alert) = phase { alert } else { nil }
    }

    public var rateLimitWarning: String? { rateLimit?.warningText() }

    /// Footer for the streaming reply ("Thinking…", the tool at work), `nil` while text is
    /// being written.
    public var activityText: String? {
        guard activeTurnID != nil, isBusy else { return nil }
        if phase == .reconnecting { return "Reconnecting…" }
        guard let turnStatus else { return "Starting…" }
        return turnStatus.activityText
    }

    // MARK: - Intents

    /// Loads the conversation. A turn that is still running is attached from seq 0, so its
    /// text is rebuilt by replay.
    public func load() async {
        isActive = true
        if let turnID = activeTurnID {
            if streamTask == nil, phase != .sending { attach(turnID: turnID, after: lastAppliedSeq) }
            return
        }
        guard !isNew, !isBusy else { return }
        await reload()
    }

    /// Sends a message. `scope`: the places the agent may look in (empty: everywhere).
    public func send(_ text: String, scope: [PlaceRef] = []) {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, canSend else { return }
        messages.removeAll(where: \.isPending) // a message that failed to send is replaced
        queuedSend = nil
        isNew = false
        isActive = true
        if title == nil { title = String(text.prefix(60)) }
        let outgoing = Outgoing(text: text, clientMessageID: UUID().uuidString.lowercased(), scope: scope)
        var message = ChatMessage(id: outgoing.localMessageID, role: .user, text: text, status: .complete, isPending: true)
        message.scope = scope
        messages.append(message)
        startSending(outgoing)
    }

    /// Asks the question behind a reply again, limited to `places` ("Search again in…").
    public func searchAgain(replyID: String, in places: [PlaceRef]) {
        guard !places.isEmpty,
              let reply = messages.first(where: { $0.id == replyID && !$0.isUser }),
              let question = userMessage(forTurn: reply.turnID) else { return }
        send(question.text, scope: places)
    }

    /// The question behind a reply, if it is in the transcript.
    public func question(forReply replyID: String) -> String? {
        guard let reply = messages.first(where: { $0.id == replyID && !$0.isUser }) else { return nil }
        return userMessage(forTurn: reply.turnID)?.text
    }

    /// Asks the server to stop the turn. It ends with `done(cancelled)` and keeps the partial text.
    public func stop() {
        guard let turnID = activeTurnID, !isStopping else { return }
        isStopping = true
        Task { [weak self, api] in
            do {
                try await api.cancelTurn(turnID)
                self?.cancelAccepted(turnID)
            } catch {
                await self?.cancelFailed(turnID, error: APIError.wrap(error))
            }
        }
    }

    public func retry() {
        guard case .failed = phase, let action = retryAction else { return }
        retryAction = nil
        isActive = true
        switch action {
        case .resend(let outgoing):
            if !messages.contains(where: { $0.id == outgoing.localMessageID }) {
                var message = ChatMessage(
                    id: outgoing.localMessageID, role: .user, text: outgoing.text, status: .complete, isPending: true)
                message.scope = outgoing.scope
                messages.append(message)
            }
            startSending(outgoing)
        case .resendAsNew(let text, let scope):
            phase = .idle
            send(text, scope: scope)
        case .reattach:
            if let turnID = activeTurnID {
                attach(turnID: turnID, after: lastAppliedSeq)
            } else {
                phase = .idle
                Task { await reload() }
            }
        case .reload:
            phase = .idle
            Task { await reload() }
        }
    }

    /// Call when the scene phase changes. Back in the foreground, a suspended connection is
    /// usually dead, so a running turn is always re-attached from `lastAppliedSeq`.
    public func scenePhaseChanged(_ newPhase: AppPhase) {
        guard newPhase == .active, isActive, let turnID = activeTurnID, phase != .sending else { return }
        attach(turnID: turnID, after: lastAppliedSeq)
    }

    /// Call when the chat leaves the screen. Only the local connection closes; the server turn
    /// keeps running and `load()` resumes it.
    public func deactivate() {
        isActive = false
        stopLocalStream()
        endBackgroundTask()
    }

    // MARK: - Sending

    private func startSending(_ outgoing: Outgoing) {
        retryAction = nil
        phase = .sending
        beginBackgroundTask()
        Task { [weak self] in await self?.performSend(outgoing) }
    }

    private func performSend(_ outgoing: Outgoing) async {
        var attempt = 0
        while true {
            do {
                let response = try await api.startTurn(
                    conversationID: conversationID, text: outgoing.text,
                    clientMessageID: outgoing.clientMessageID, context: makeContext(),
                    scope: outgoing.scope.isEmpty ? nil : outgoing.scope.map(\.id))
                turnStarted(response, outgoing: outgoing)
                return
            } catch {
                let error = APIError.wrap(error)
                if case .transport(let code) = error, code != .cancelled, attempt < Self.postRetries {
                    attempt += 1
                    try? await backoff.sleep(backoff.delay(forAttempt: attempt))
                    continue
                }
                sendFailed(error, outgoing: outgoing)
                return
            }
        }
    }

    private func turnStarted(_ response: StartTurnResponse, outgoing: Outgoing) {
        if let index = messages.firstIndex(where: { $0.id == outgoing.localMessageID }) {
            if messages.contains(where: { $0.id == response.userMessageID }) {
                messages.remove(at: index)
            } else {
                messages[index].id = response.userMessageID
                messages[index].turnID = response.turnID
                messages[index].isPending = false
            }
        }
        activeTurnID = response.turnID
        lastAppliedSeq = 0
        ensureAssistantBubble(id: response.assistantMessageID, turnID: response.turnID)
        guard isActive else {
            // The chat left the screen mid-send: `load()` attaches when it comes back.
            phase = .streaming
            endBackgroundTask()
            return
        }
        attach(turnID: response.turnID, after: 0)
    }

    private func sendFailed(_ error: APIError, outgoing: Outgoing) {
        if case .conversationBusy(let busyTurnID) = error {
            queuedSend = outgoing
            phase = .streaming
            Task { [weak self] in await self?.followBusyTurn(hint: busyTurnID) }
            return
        }
        fail(error, retry: .resend(outgoing))
    }

    /// 409: another turn is running here (e.g. started from another device). Follow it, then
    /// send the queued message once it finishes.
    private func followBusyTurn(hint: String?) async {
        var turnID = hint
        if let detail = try? await api.conversation(id: conversationID) {
            apply(detail)
            turnID = detail.activeTurn?.id
        }
        if let turnID {
            attach(turnID: turnID, after: 0)
        } else {
            sendQueuedMessage() // it finished in the meantime
        }
    }

    private func sendQueuedMessage() {
        guard let queued = queuedSend else { return }
        queuedSend = nil
        startSending(queued)
    }

    // MARK: - Following a turn

    private func attach(turnID: String, after seq: Int) {
        streamTask?.cancel()
        if activeTurnID != turnID { turnStatus = nil }
        activeTurnID = turnID
        lastAppliedSeq = seq
        retryAction = nil
        phase = .streaming
        streamGeneration += 1
        let generation = streamGeneration
        streamTask = Task { [weak self] in
            await self?.runStream(turnID: turnID)
            self?.streamEnded(generation)
        }
    }

    private func streamEnded(_ generation: Int) {
        if generation == streamGeneration { streamTask = nil }
    }

    private func stopLocalStream() {
        streamTask?.cancel()
        streamTask = nil
        streamGeneration += 1
        flushDeltas()
        if phase == .reconnecting { phase = .streaming }
    }

    private func runStream(turnID: String) async {
        var failures = 0
        var failingSince: TimeInterval?
        while !Task.isCancelled {
            do {
                for try await event in api.events(turnID: turnID, after: lastAppliedSeq) {
                    guard !Task.isCancelled else { return }
                    failures = 0
                    failingSince = nil
                    if phase == .reconnecting { phase = .streaming }
                    if apply(event) { return } // terminal: never reconnect after it
                }
                guard !Task.isCancelled else { return }
                // The server closes the stream only after the terminal event; this was a drop.
                throw APIError.transport(.networkConnectionLost)
            } catch {
                guard !Task.isCancelled else { return }
                let error = APIError.wrap(error)
                if case .notFound = error {
                    await reload() // turn no longer retained: history has the final state
                    return
                }
                guard error.isTransient else {
                    fail(error, retry: .reattach)
                    return
                }
                failures += 1
                let now = backoff.now()
                let since = failingSince ?? now
                failingSince = since
                if now - since >= backoff.giveUpAfter {
                    fail(ChatAlert(kind: .connectionLost, message: "Connection lost.", canRetry: true), retry: .reattach)
                    return
                }
                phase = .reconnecting
                do {
                    try await backoff.sleep(backoff.delay(forAttempt: failures))
                } catch {
                    return
                }
            }
        }
    }

    /// Applies one event; returns `true` when it ended the turn.
    private func apply(_ sequenced: SequencedEvent) -> Bool {
        guard sequenced.seq > lastAppliedSeq else { return false } // duplicate from an overlapping replay
        lastAppliedSeq = sequenced.seq
        switch sequenced.event {
        case .meta(let meta):
            // Always seq 1: the reply text is rebuilt from the deltas that follow.
            discardPendingDelta()
            let index = ensureAssistantBubble(id: meta.assistantMessageID, turnID: meta.turnID)
            messages[index].text = ""
            messages[index].proposals = [] // replayed too
            messages[index].sources = []
            messages[index].media = []
            messages[index].searched = []
        case .status(let status):
            turnStatus = status
        case .delta(let delta):
            appendDelta(delta.text)
        case .rateLimit(let snapshot):
            rateLimit = snapshot
        case .proposal(let proposal):
            let index = replyIndex()
            if !messages[index].proposals.contains(where: { $0.id == proposal.id }) {
                messages[index].proposals.append(proposal)
            }
        case .source(let source):
            messages[replyIndex()].sources.upsert(source)
        case .media(let item):
            messages[replyIndex()].media.appendIfNew(item)
        case .searched(let places):
            messages[replyIndex()].searched = places
        case .done(let done):
            discardPendingDelta()
            updateStreamingMessage(text: done.text, status: done.status == .cancelled ? .cancelled : .complete)
            turnFinished(alert: nil, retry: nil)
            return true
        case .error(let failure):
            let partial = failure.partialText.flatMap { $0.isEmpty ? nil : $0 } ?? streamedText
            discardPendingDelta()
            let message = failure.code.userMessage(serverMessage: failure.message, resetsAt: failure.resetsAt)
            updateStreamingMessage(
                text: partial, status: failure.code == .interrupted ? .interrupted : .error,
                errorCode: failure.code, errorText: message)
            finishFailedTurn(code: failure.code, message: message, retryable: failure.retryable)
            return true
        case .unknown:
            break // forward compatibility: ignore event types this client doesn't know
        }
        return false
    }

    /// The reply being streamed (its bubble is made if needed).
    private func replyIndex() -> Int {
        let id = streamingMessageID ?? "reply-\(activeTurnID ?? "unknown")"
        return messages.firstIndex(where: { $0.id == id }) ?? ensureAssistantBubble(id: id, turnID: activeTurnID)
    }

    private func turnFinished(alert: ChatAlert?, retry: RetryAction?) {
        // Usually called from the stream task itself, which returns right after; this also
        // stops a reconnect loop when the end was learned another way (reload after 404).
        streamTask?.cancel()
        streamTask = nil
        streamGeneration += 1
        activeTurnID = nil
        streamingMessageID = nil
        turnStatus = nil
        isStopping = false
        endBackgroundTask()
        if let alert {
            queuedSend = nil // still offered through the retry action
            retryAction = retry
            phase = .failed(alert)
        } else {
            retryAction = nil
            phase = .idle
            sendQueuedMessage()
        }
    }

    private func finishFailedTurn(code: TurnErrorCode, message: String, retryable: Bool) {
        let retry: RetryAction?
        if let queued = queuedSend {
            retry = .resend(queued) // our own message never reached the server
        } else if retryable || code == .interrupted, let question = userMessage(forTurn: activeTurnID) {
            retry = .resendAsNew(question.text, scope: question.scope)
        } else {
            retry = nil
        }
        let kind: ChatAlert.Kind = switch code {
        case .rateLimited: .rateLimited
        case .authFailed: .claudeSignIn
        case .interrupted: .interrupted
        default: .failed
        }
        turnFinished(alert: ChatAlert(kind: kind, message: message, canRetry: retry != nil), retry: retry)
    }

    // MARK: - Reloading

    /// Adopts the server's history. Used for the first load, and when the events endpoint says
    /// the followed turn is gone (404): then the reloaded reply carries the final state.
    private func reload() async {
        let goneTurnID = activeTurnID
        let goneReplyID = streamingMessageID
        isLoading = true
        defer { isLoading = false }
        let detail: ConversationDetail
        do {
            detail = try await api.conversation(id: conversationID)
        } catch {
            guard isActive else { return }
            let error = APIError.wrap(error)
            switch error {
            case .notFound(code: "conversation_not_found") where goneTurnID == nil:
                phase = .idle // nothing stored yet
            case .transport(.cancelled):
                break
            default:
                fail(error, retry: .reload)
            }
            return
        }
        guard isActive else { return }
        apply(detail)
        if let active = detail.activeTurn, active.id != goneTurnID {
            attach(turnID: active.id, after: 0)
        } else if let goneTurnID {
            finishGoneTurn(goneTurnID, replyID: goneReplyID)
        } else {
            offerRetryIfLastReplyWasInterrupted()
        }
    }

    /// History ends with a reply cut short by a server restart: offer to ask again.
    private func offerRetryIfLastReplyWasInterrupted() {
        guard let last = messages.last, last.role == .assistant, last.status == .interrupted,
              let question = userMessage(forTurn: last.turnID)
        else {
            phase = .idle
            return
        }
        let message = last.errorText ?? TurnErrorCode.interrupted.userMessage(serverMessage: "", resetsAt: nil)
        fail(ChatAlert(kind: .interrupted, message: message, canRetry: true), retry: .resendAsNew(question.text, scope: question.scope))
    }

    private func finishGoneTurn(_ turnID: String, replyID: String?) {
        discardPendingDelta()
        let reply = messages.last { $0.role == .assistant && ($0.id == replyID || $0.turnID == turnID) }
        guard let reply, reply.status == .error || reply.status == .interrupted else {
            turnFinished(alert: nil, retry: nil)
            return
        }
        let code = reply.errorCode ?? .interrupted
        finishFailedTurn(
            code: code,
            message: reply.errorText ?? code.userMessage(serverMessage: "", resetsAt: nil),
            retryable: code == .interrupted)
    }

    private func apply(_ detail: ConversationDetail) {
        if let title = detail.conversation.title, !title.isEmpty { self.title = title }
        let stored = detail.messages.map(ChatMessage.init(stored:))
        let storedIDs = Set(stored.map(\.id))
        messages = stored + messages.filter { $0.isPending && !storedIDs.contains($0.id) }
    }

    // MARK: - Stop

    private func cancelAccepted(_ turnID: String) {
        // The server ends the turn with done(cancelled); make sure something is listening for it.
        guard activeTurnID == turnID, streamTask == nil, isActive else { return }
        attach(turnID: turnID, after: lastAppliedSeq)
    }

    private func cancelFailed(_ turnID: String, error: APIError) async {
        guard activeTurnID == turnID else { return }
        isStopping = false
        if case .notFound = error { await reload() } // already over
    }

    // MARK: - Transcript editing

    /// Makes sure the reply bubble `id` exists and is marked streaming; returns its index.
    @discardableResult
    private func ensureAssistantBubble(id: String, turnID: String?) -> Int {
        streamingMessageID = id
        if let index = messages.firstIndex(where: { $0.id == id }) {
            messages[index].status = .streaming
            messages[index].errorCode = nil
            messages[index].errorText = nil
            return index
        }
        // Replies go before a user message that is still waiting to be sent.
        let index = messages.firstIndex(where: \.isPending) ?? messages.endIndex
        messages.insert(ChatMessage(id: id, role: .assistant, text: "", status: .streaming, turnID: turnID), at: index)
        return index
    }

    private func updateStreamingMessage(
        text: String, status: MessageStatus, errorCode: TurnErrorCode? = nil, errorText: String? = nil
    ) {
        let id = streamingMessageID ?? "reply-\(activeTurnID ?? "unknown")"
        let index = messages.firstIndex(where: { $0.id == id }) ?? ensureAssistantBubble(id: id, turnID: activeTurnID)
        messages[index].text = text
        messages[index].status = status
        messages[index].errorCode = errorCode
        messages[index].errorText = errorText
    }

    private var streamedText: String {
        let current = streamingMessageID.flatMap { id in messages.first { $0.id == id }?.text } ?? ""
        return current + pendingDelta
    }

    private func userMessage(forTurn turnID: String?) -> ChatMessage? {
        guard let turnID else { return nil }
        return messages.last { $0.role == .user && $0.turnID == turnID }
    }

    /// Deltas are buffered and published at most once per `coalesceInterval`, so a fast stream
    /// doesn't re-render the transcript for every token.
    private func appendDelta(_ text: String) {
        pendingDelta += text
        guard coalesceInterval > .zero else {
            flushDeltas()
            return
        }
        guard flushTask == nil else { return }
        let interval = coalesceInterval
        flushTask = Task { [weak self] in
            try? await Task.sleep(for: interval)
            guard !Task.isCancelled else { return }
            self?.flushDeltas()
        }
    }

    private func flushDeltas() {
        flushTask?.cancel()
        flushTask = nil
        guard !pendingDelta.isEmpty else { return }
        let id = streamingMessageID ?? "reply-\(activeTurnID ?? "unknown")"
        let index = messages.firstIndex(where: { $0.id == id }) ?? ensureAssistantBubble(id: id, turnID: activeTurnID)
        messages[index].text += pendingDelta
        pendingDelta = ""
    }

    private func discardPendingDelta() {
        flushTask?.cancel()
        flushTask = nil
        pendingDelta = ""
    }

    // MARK: - Failure & background time

    private func fail(_ error: APIError, retry: RetryAction?) {
        let kind: ChatAlert.Kind = switch error {
        case .unauthorized, .notConfigured: .settings
        case .serverBusy, .hourlyLimit, .shuttingDown: .serverBusy
        case .transport: .connectionLost
        default: .failed
        }
        fail(ChatAlert(kind: kind, message: error.userMessage, canRetry: retry != nil), retry: retry)
    }

    private func fail(_ alert: ChatAlert, retry: RetryAction?) {
        retryAction = retry
        phase = .failed(alert)
        endBackgroundTask()
    }

    private func beginBackgroundTask() {
        guard backgroundTaskID == nil else { return }
        backgroundTaskID = backgroundTasks.begin(name: "SIFT reply") { [weak self] in
            self?.backgroundTimeExpired()
        }
    }

    /// iOS is about to suspend the app. Close only the local stream; the server keeps running
    /// the turn, and coming back to the foreground re-attaches from `lastAppliedSeq`.
    private func backgroundTimeExpired() {
        stopLocalStream()
        endBackgroundTask()
    }

    private func endBackgroundTask() {
        guard let id = backgroundTaskID else { return }
        backgroundTaskID = nil
        backgroundTasks.end(id)
    }
}

extension TurnStatus {
    /// Footer text for a running turn: "Thinking…", what a tool is doing ("Searching email for
    /// “water heater”…", from the server's `detail`), "Retrying (attempt 2 of 10)…". `nil` while
    /// the reply is being written, and for phases this client doesn't know.
    public var activityText: String? {
        let detail = detail.map(PlainText.collapsingWhitespace).flatMap { $0.isEmpty ? nil : $0 }
        switch phase {
        case .starting: return "Starting…"
        case .thinking: return "Thinking…"
        case .tool: return detail.map(Self.inProgress) ?? "Working…"
        case .retrying: return detail.map { "Retrying (\($0))…" } ?? "Retrying…"
        case .writing, .unknown: return nil
        }
    }

    /// "Reading an email" → "Reading an email…"; a detail that already ends a sentence is kept.
    private static func inProgress(_ detail: String) -> String {
        guard let last = detail.last, !"….!?".contains(last) else { return detail }
        return detail + "…"
    }
}
