import Foundation
import Testing
@testable import SiftCore

@Suite("API models")
struct APIModelsTests {
    private func decode<T: Decodable>(_ type: T.Type, _ json: String) throws -> T {
        try JSONCoding.makeDecoder().decode(T.self, from: Data(json.utf8))
    }

    private func utc(_ y: Int, _ mo: Int, _ d: Int, _ h: Int, _ mi: Int, _ s: Int, ms: Int = 0) -> Date {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "UTC")!
        let base = calendar.date(from: DateComponents(year: y, month: mo, day: d, hour: h, minute: mi, second: s))!
        return base.addingTimeInterval(Double(ms) / 1000)
    }

    private func event(_ name: String, id: String, _ data: String) throws -> SequencedEvent {
        try SequencedEvent(message: SSEMessage(event: name, data: data, lastEventID: id))
    }

    // MARK: Dates

    @Test(arguments: [
        "2026-12-05T21:04:05.123Z",
        "2026-12-05T21:04:05.123000+00:00",
        "2026-12-05T21:04:05.123+0000",
        "2026-12-05T13:04:05.123-08:00",
        "2026-12-06T02:34:05.123+05:30",
        "2026-12-05t21:04:05.123z",
    ])
    func parsesFractionalTimestamps(_ string: String) throws {
        let date = try #require(Timestamp.parse(string))
        #expect(abs(date.timeIntervalSince(utc(2026, 12, 5, 21, 4, 5, ms: 123))) < 0.000_5)
    }

    @Test func parsesTimestampsWithoutFraction() throws {
        #expect(Timestamp.parse("2026-12-05T21:04:05Z") == utc(2026, 12, 5, 21, 4, 5))
        #expect(Timestamp.parse("2026-12-05T13:04:05-08:00") == utc(2026, 12, 5, 21, 4, 5))
        #expect(Timestamp.parse("2024-02-29T00:00:00Z") == utc(2024, 2, 29, 0, 0, 0))
    }

    @Test(arguments: ["", "2026-12-05", "2026-12-05T21:04:05", "2026-13-05T21:04:05Z", "2026-02-30T00:00:00Z",
                      "2026-12-05T21:04:05.Z", "2026-12-05T25:04:05Z", "2026-12-05T21:04:05Zjunk"])
    func rejectsMalformedTimestamps(_ string: String) {
        #expect(Timestamp.parse(string) == nil)
    }

    @Test func undecodableDateFailsDecoding() {
        #expect(throws: DecodingError.self) {
            try decode(ActiveTurnHolder.self, #"{"at": "yesterday"}"#)
        }
    }

    private struct ActiveTurnHolder: Decodable { var at: Date }

    // MARK: REST responses

    @Test func decodesHealth() throws {
        #expect(try decode(Health.self, #"{"status": "ok"}"#).status == "ok")
    }

    @Test func decodesStatusFromContract() throws {
        let status = try decode(ServerStatus.self, """
            {"version": "0.1.0", "revision": "abc1234", "runner": "claude", "model": "claude-opus-5-5",
             "effort": "medium", "claude_auth": "subscription", "cli_version": "2.1.337",
             "active_turns": 0, "max_concurrent_turns": 2, "rate_limit": null}
            """)
        #expect(status.revision == "abc1234")
        #expect(status.claudeAuth == "subscription")
        #expect(status.cliVersion == "2.1.337")
        #expect(status.maxConcurrentTurns == 2)
        #expect(status.rateLimit == nil)
    }

    @Test func decodesStatusWithNullsRateLimitAndUnknownFields() throws {
        let status = try decode(ServerStatus.self, """
            {"version": "0.1.0", "revision": null, "runner": "fake", "model": "m", "effort": "high",
             "claude_auth": "api_key", "cli_version": null, "active_turns": 1, "max_concurrent_turns": 3,
             "rate_limit": {"status": "allowed_warning", "resets_at": "2026-12-05T23:00:00.000Z",
                            "rate_limit_type": "five_hour", "utilization": 0.83,
                            "observed_at": "2026-12-05T21:00:00Z"},
             "some_future_field": {"nested": [1, 2, 3]}}
            """)
        #expect(status.revision == nil)
        #expect(status.cliVersion == nil)
        let limit = try #require(status.rateLimit)
        #expect(limit.status == .allowedWarning)
        #expect(limit.rateLimitType == .fiveHour)
        #expect(limit.utilization == 0.83)
        #expect(limit.resetsAt == utc(2026, 12, 5, 23, 0, 0))
        #expect(limit.observedAt == utc(2026, 12, 5, 21, 0, 0))
    }

    // MARK: Mail in the status

    private func decodeStatus(mail: String?) throws -> ServerStatus {
        let field = mail.map { #", "mail": \#($0)"# } ?? ""
        return try decode(ServerStatus.self, """
            {"version": "0.1.0", "revision": null, "runner": "fake", "model": "m", "effort": "medium",
             "claude_auth": "subscription", "cli_version": null, "active_turns": 0, "max_concurrent_turns": 2,
             "rate_limit": null\(field)}
            """)
    }

    @Test func decodesMailAccounts() throws {
        let status = try decodeStatus(mail: """
            {"enabled": true, "accounts": [
               {"id": "gmail", "provider": "gmail", "display_name": "Gmail", "address": "me@gmail.com",
                "messages": 48213, "oldest": "2015-02-01T10:00:00.000Z", "newest": "2026-12-05T09:59:00.000Z",
                "last_sync_at": "2026-12-05T10:00:00.000Z", "last_success_at": "2026-12-05T10:00:00.000Z",
                "last_error": null},
               {"id": "icloud", "provider": "icloud", "display_name": "iCloud Mail", "address": null,
                "messages": 0, "oldest": null, "newest": null, "last_sync_at": "2026-12-05T10:01:30.250Z",
                "last_success_at": null, "last_error": "IMAP login failed", "future_field": 1}]}
            """)
        let mail = try #require(status.mail)
        #expect(mail.enabled)
        #expect(mail.accounts.map(\.id) == ["gmail", "icloud"])
        let gmail = mail.accounts[0]
        #expect(gmail.displayName == "Gmail")
        #expect(gmail.address == "me@gmail.com")
        #expect(gmail.messages == 48213)
        #expect(gmail.oldest == utc(2015, 2, 1, 10, 0, 0))
        #expect(gmail.newest == utc(2026, 12, 5, 9, 59, 0))
        #expect(gmail.lastSyncAt == utc(2026, 12, 5, 10, 0, 0))
        #expect(gmail.lastSuccessAt == utc(2026, 12, 5, 10, 0, 0))
        #expect(gmail.lastError == nil)
        let icloud = mail.accounts[1]
        #expect(icloud.address == nil)
        #expect(icloud.oldest == nil)
        #expect(icloud.lastSyncAt == utc(2026, 12, 5, 10, 1, 30, ms: 250))
        #expect(icloud.lastSuccessAt == nil)
        #expect(icloud.lastError == "IMAP login failed")
    }

    @Test func mailIsOptional() throws {
        #expect(try decodeStatus(mail: nil).mail == nil) // servers before mail support
        #expect(try decodeStatus(mail: "null").mail == nil)
        #expect(try decodeStatus(mail: #"{"enabled": false, "accounts": []}"#).mail == MailStatus(enabled: false, accounts: []))
    }

    @Test(arguments: [#""on""#, #"{"enabled": true}"#, #"{"enabled": true, "accounts": [{"id": "x"}]}"#,
                      #"{"enabled": true, "accounts": [{"id": "x", "provider": "p", "display_name": "X", "messages": 1, "last_sync_at": "yesterday"}]}"#])
    func unexpectedMailDoesNotBreakTheStatus(_ mail: String) throws {
        let status = try decodeStatus(mail: mail)
        #expect(status.mail == nil)
        #expect(status.runner == "fake")
    }

    // MARK: Status footer text

    @Test(arguments: [
        (TurnStatus(phase: .starting, detail: nil), "Starting…"),
        (TurnStatus(phase: .thinking, detail: nil), "Thinking…"),
        (TurnStatus(phase: .tool, detail: "Searching email for “water heater”"), "Searching email for “water heater”…"),
        (TurnStatus(phase: .tool, detail: "Counting emails from jane@example.com"), "Counting emails from jane@example.com…"),
        (TurnStatus(phase: .tool, detail: "  Reading\n an email "), "Reading an email…"),
        (TurnStatus(phase: .tool, detail: "Searching email…"), "Searching email…"),
        (TurnStatus(phase: .tool, detail: "Done."), "Done."),
        (TurnStatus(phase: .tool, detail: nil), "Working…"),
        (TurnStatus(phase: .tool, detail: " "), "Working…"),
        (TurnStatus(phase: .retrying, detail: nil), "Retrying…"),
        (TurnStatus(phase: .retrying, detail: "attempt 2 of 10"), "Retrying (attempt 2 of 10)…"),
    ])
    func statusFooterText(_ status: TurnStatus, _ text: String) {
        #expect(status.activityText == text)
    }

    @Test func writingAndUnknownPhasesHaveNoFooter() {
        #expect(TurnStatus(phase: .writing, detail: nil).activityText == nil)
        #expect(TurnStatus(phase: .writing, detail: "x").activityText == nil)
        #expect(TurnStatus(phase: .unknown("pondering"), detail: "Pondering").activityText == nil)
    }

    @Test func decodesConversationPage() throws {
        let page = try decode(ConversationPage.self, """
            {"conversations": [
               {"id": "0b8c5f8e-8a51-4f1e-9a54-3e0c2b1d7a10", "title": "Lunch ideas near work",
                "created_at": "2026-12-05T21:04:05.123Z", "updated_at": "2026-12-05T21:05:00.000Z",
                "preview": "Here are three places…", "active_turn_id": null},
               {"id": "c2", "title": "Busy", "created_at": "2026-12-04T10:00:00Z", "updated_at": "2026-12-04T10:00:00Z",
                "preview": "…", "active_turn_id": "t9"}],
             "next_before": "2026-12-04T10:00:00.000Z"}
            """)
        #expect(page.conversations.count == 2)
        #expect(page.conversations[0].title == "Lunch ideas near work")
        #expect(page.conversations[0].activeTurnID == nil)
        #expect(page.conversations[1].activeTurnID == "t9")
        #expect(page.nextBefore == "2026-12-04T10:00:00.000Z")
        #expect(try decode(ConversationPage.self, #"{"conversations": [], "next_before": null}"#).nextBefore == nil)
    }

    @Test func decodesConversationDetail() throws {
        let detail = try decode(ConversationDetail.self, """
            {"conversation": {"id": "c1", "title": "Dinner", "created_at": "2026-12-05T21:04:05.123Z",
                              "updated_at": "2026-12-05T21:04:09.000Z"},
             "messages": [
               {"id": "m1", "turn_id": "t1", "role": "user", "text": "What should I cook tonight?",
                "status": "complete", "created_at": "2026-12-05T21:04:05.123Z", "error": null},
               {"id": "m2", "turn_id": "t1", "role": "assistant", "text": "Partial…", "status": "error",
                "created_at": "2026-12-05T21:04:05.200Z",
                "error": {"code": "rate_limited", "message": "Usage limit reached"}}],
             "active_turn": {"id": "t2", "last_seq": 12}}
            """)
        #expect(detail.conversation.title == "Dinner")
        #expect(detail.messages.map(\.role) == [.user, .assistant])
        #expect(detail.messages[1].status == .error)
        #expect(detail.messages[1].error == MessageError(code: .rateLimited, message: "Usage limit reached"))
        #expect(detail.activeTurn == ActiveTurn(id: "t2", lastSeq: 12))

        let idle = try decode(ConversationDetail.self, """
            {"conversation": {"id": "c1", "title": "x", "created_at": "2026-12-05T21:04:05Z",
                              "updated_at": "2026-12-05T21:04:05Z"}, "messages": [], "active_turn": null}
            """)
        #expect(idle.activeTurn == nil)
    }

    @Test func storedErrorBecomesFriendlyText() throws {
        let message = ChatMessage(stored: Fixtures.message(
            "m2", .assistant, "x", turn: "t1", status: .error,
            error: MessageError(code: .authFailed, message: "401")))
        #expect(message.errorCode == .authFailed)
        #expect(message.errorText?.contains("claude setup-token") == true)
        let interrupted = ChatMessage(stored: Fixtures.message("m3", .assistant, "x", turn: "t1", status: .interrupted))
        #expect(interrupted.errorCode == .interrupted)
    }

    @Test func decodesStartTurnAndCancelResponses() throws {
        let started = try decode(StartTurnResponse.self, """
            {"turn_id": "t1", "conversation_id": "c1", "user_message_id": "u1", "assistant_message_id": "a1"}
            """)
        #expect(started == Fixtures.started())
        #expect(try decode(CancelTurnResponse.self, #"{"accepted": true}"#).accepted)
    }

    @Test func encodesStartTurnRequestWithSnakeCaseKeys() throws {
        let request = StartTurnRequest(
            text: "What should I cook tonight?", clientMessageID: "m-1",
            clientContext: ClientContext(tz: "America/Los_Angeles", now: "2026-12-05T13:04:05.123-08:00", locale: "en_US"))
        let json = String(decoding: try JSONCoding.makeEncoder().encode(request), as: UTF8.self)
        #expect(json == #"{"client_context":{"locale":"en_US","now":"2026-12-05T13:04:05.123-08:00","tz":"America/Los_Angeles"},"client_message_id":"m-1","text":"What should I cook tonight?"}"#)
    }

    // MARK: SSE payloads

    @Test func decodesMetaEvent() throws {
        let decoded = try event("meta", id: "1", """
            {"turn_id": "t1", "conversation_id": "c1", "user_message_id": "u1", "assistant_message_id": "a1",
             "model": "claude-opus-5-5", "started_at": "2026-12-05T21:04:05.300Z"}
            """)
        #expect(decoded.seq == 1)
        guard case .meta(let meta) = decoded.event else { Issue.record("not meta"); return }
        #expect(meta.assistantMessageID == "a1")
        #expect(meta.model == "claude-opus-5-5")
        #expect(meta.startedAt == utc(2026, 12, 5, 21, 4, 5, ms: 300))
    }

    @Test func decodesStatusDeltaAndRateLimitEvents() throws {
        #expect(try event("status", id: "2", #"{"phase": "thinking", "detail": null}"#).event
            == .status(TurnStatus(phase: .thinking, detail: nil)))
        #expect(try event("status", id: "3", #"{"phase": "tool", "detail": "search_email"}"#).event
            == .status(TurnStatus(phase: .tool, detail: "search_email")))
        #expect(try event("delta", id: "4", #"{"text": "Hello \n wörld 🙂"}"#).event
            == .delta(TurnDelta(text: "Hello \n wörld 🙂")))
        let limit = try event("rate_limit", id: "5", """
            {"status": "rejected", "resets_at": "2026-12-05T23:00:00Z", "rate_limit_type": "seven_day_opus", "utilization": null}
            """)
        #expect(limit.event == .rateLimit(RateLimitSnapshot(
            status: .rejected, resetsAt: utc(2026, 12, 5, 23, 0, 0), rateLimitType: .sevenDayOpus,
            utilization: nil, observedAt: nil)))
    }

    @Test func decodesDoneEvent() throws {
        let decoded = try event("done", id: "42", """
            {"status": "complete", "assistant_message_id": "a1", "text": "Full answer", "stop_reason": "end_turn",
             "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 5},
             "cost_usd": 0.0123, "duration_ms": 1500, "num_turns": 1}
            """)
        #expect(decoded.seq == 42)
        #expect(decoded.event.isTerminal)
        guard case .done(let done) = decoded.event else { Issue.record("not done"); return }
        #expect(done.status == .complete)
        #expect(done.text == "Full answer")
        #expect(done.usage?.outputTokens == 20)
        #expect(done.costUSD == 0.0123)

        let minimal = try event("done", id: "7", """
            {"status": "cancelled", "assistant_message_id": "a1", "text": "Part", "stop_reason": null,
             "usage": null, "cost_usd": null, "duration_ms": null, "num_turns": null}
            """)
        guard case .done(let cancelled) = minimal.event else { Issue.record("not done"); return }
        #expect(cancelled.status == .cancelled)
        #expect(cancelled.usage == nil)
    }

    @Test func decodesErrorEvent() throws {
        let decoded = try event("error", id: "9", """
            {"code": "rate_limited", "message": "limit", "retryable": false,
             "resets_at": "2026-12-05T23:00:00.000Z", "partial_text": "So far"}
            """)
        #expect(decoded.event.isTerminal)
        #expect(decoded.event == .error(TurnFailure(
            code: .rateLimited, message: "limit", retryable: false,
            resetsAt: utc(2026, 12, 5, 23, 0, 0), partialText: "So far")))
    }

    @Test func unknownEventTypesAndValuesDoNotFail() throws {
        #expect(try event("tool_use", id: "3", #"{"anything": [1]}"#).event == .unknown("tool_use"))
        #expect(try event("message", id: "3", "not even json").event == .unknown("message"))
        #expect(try event("status", id: "4", #"{"phase": "pondering", "detail": null, "extra": 1}"#).event
            == .status(TurnStatus(phase: .unknown("pondering"), detail: nil)))
        let failure = try event("error", id: "5", """
            {"code": "brand_new_code", "message": "m", "retryable": true, "resets_at": null, "partial_text": ""}
            """)
        guard case .error(let error) = failure.event else { Issue.record("not error"); return }
        #expect(error.code == .unknown("brand_new_code"))
        #expect(error.code.rawValue == "brand_new_code")

        let message = try decode(ConversationMessage.self, """
            {"id": "m", "turn_id": "t", "role": "tool", "text": "", "status": "archived",
             "created_at": "2026-12-05T21:04:05Z", "error": null}
            """)
        #expect(message.role == .unknown("tool"))
        #expect(message.status == .unknown("archived"))
        let limit = try decode(RateLimitSnapshot.self, #"{"status": "throttled", "resets_at": null, "rate_limit_type": "ten_hour", "utilization": 0.5}"#)
        #expect(limit.status == .unknown("throttled"))
        #expect(limit.rateLimitType == .unknown("ten_hour"))
    }

    @Test func eventWithoutNumericIDOrWithBadPayloadIsADecodingError() {
        #expect(throws: APIError.self) { try event("delta", id: "", #"{"text": "x"}"#) }
        #expect(throws: APIError.self) { try event("delta", id: "3", #"{"txt": "x"}"#) }
    }

    @Test func wireStreamFromContractDecodesInOrder() throws {
        let wire = """
            event: meta
            data: {"turn_id":"t1","conversation_id":"c1","user_message_id":"u1","assistant_message_id":"a1","model":"m","started_at":"2026-12-05T21:04:05.123Z"}
            id: 1

            : ping

            event: delta
            data: {"text":"Hello"}
            id: 2

            event: done
            data: {"status":"complete","assistant_message_id":"a1","text":"Hello","stop_reason":null,"usage":null,"cost_usd":null,"duration_ms":null,"num_turns":null}
            id: 3


            """
        var parser = SSEParser()
        let events = try parser.push(Array(wire.utf8)).map(SequencedEvent.init(message:))
        #expect(events.map(\.seq) == [1, 2, 3])
        #expect(events[1].event == .delta(TurnDelta(text: "Hello")))
        #expect(events[2].event.isTerminal)
    }

    // MARK: Errors

    @Test func mapsHTTPErrorsFromErrorBodies() {
        func map(_ status: Int, _ body: String, retryAfter: String? = nil) -> APIError {
            APIError.from(statusCode: status, body: Data(body.utf8), retryAfter: retryAfter)
        }
        func body(_ code: String, details: String = "null") -> String {
            #"{"error": {"code": "\#(code)", "message": "msg \#(code)", "details": \#(details)}}"#
        }
        #expect(map(401, body("unauthorized")) == .unauthorized)
        #expect(map(401, "") == .unauthorized)
        #expect(map(404, body("conversation_not_found")) == .notFound(code: "conversation_not_found"))
        #expect(map(404, body("turn_not_found")) == .notFound(code: "turn_not_found"))
        #expect(map(404, "<html>nope</html>") == .notFound(code: "not_found"))
        #expect(map(409, body("conversation_busy", details: #"{"active_turn_id": "t7"}"#))
            == .conversationBusy(activeTurnID: "t7"))
        #expect(map(409, body("conversation_busy", details: #"[1, 2]"#)) == .conversationBusy(activeTurnID: nil))
        #expect(map(429, body("server_busy"), retryAfter: "5") == .serverBusy(retryAfter: 5))
        #expect(map(429, body("hourly_limit"), retryAfter: " 1800 ") == .hourlyLimit(retryAfter: 1800))
        #expect(map(429, body("hourly_limit")) == .hourlyLimit(retryAfter: nil))
        #expect(map(422, body("invalid_request")) == .invalid(message: "msg invalid_request"))
        #expect(map(503, body("shutting_down")) == .shuttingDown)
        #expect(map(500, body("internal")) == .server(status: 500, code: "internal", message: "msg internal"))
        if case .server(502, "http_502", let message) = map(502, "Bad Gateway") {
            #expect(!message.isEmpty)
        } else {
            Issue.record("502 without a JSON body should map to .server")
        }
    }

    @Test func transientErrors() {
        #expect(APIError.transport(.networkConnectionLost).isTransient)
        #expect(APIError.shuttingDown.isTransient)
        #expect(APIError.server(status: 502, code: "http_502", message: "").isTransient)
        #expect(!APIError.server(status: 409, code: "x", message: "").isTransient)
        #expect(!APIError.unauthorized.isTransient)
        #expect(!APIError.decoding("x").isTransient)
        #expect(APIError.wrap(URLError(.timedOut)) == .transport(.timedOut))
        #expect(APIError.wrap(CancellationError()) == .transport(.cancelled))
    }

    @Test func userMessagesAreFriendly() {
        #expect(APIError.unauthorized.userMessage.contains("Settings"))
        #expect(APIError.transport(.notConnectedToInternet).userMessage == "You're offline.")
        #expect(APIError.serverBusy(retryAfter: 5).userMessage.contains("5 seconds"))
        #expect(APIError.hourlyLimit(retryAfter: 1800).userMessage.contains("30 minutes"))
    }

    // MARK: Friendly turn errors and reset times

    private let losAngeles = TimeZone(identifier: "America/Los_Angeles")!
    private let enUS = Locale(identifier: "en_US")

    @Test func rateLimitedShowsLocalResetTime() {
        let now = utc(2026, 12, 5, 21, 0, 0)       // 1:00 PM PST
        let resets = utc(2026, 12, 5, 23, 0, 0)    // 3:00 PM PST
        let text = TurnErrorCode.rateLimited.userMessage(
            serverMessage: "", resetsAt: resets, now: now, timeZone: losAngeles, locale: enUS)
        #expect(text.hasPrefix("Claude usage limit reached. Resets at 3:00"))
        #expect(text.contains("PM"))

        let nextWeekday = TurnErrorCode.rateLimited.userMessage(
            serverMessage: "", resetsAt: utc(2026, 12, 7, 17, 0, 0), now: now, timeZone: losAngeles, locale: enUS)
        #expect(nextWeekday.contains("Mon at 9:00"))

        let later = TurnErrorCode.rateLimited.userMessage(
            serverMessage: "", resetsAt: utc(2026, 12, 20, 17, 0, 0), now: now, timeZone: losAngeles, locale: enUS)
        #expect(later.contains("Dec 20 at 9:00"))

        #expect(TurnErrorCode.rateLimited.userMessage(serverMessage: "", resetsAt: nil).contains("Try again later"))
    }

    @Test func authFailedPointsToSetupToken() {
        let text = TurnErrorCode.authFailed.userMessage(serverMessage: "401", resetsAt: nil)
        #expect(text.contains("`claude setup-token`"))
    }

    @Test func everyKnownTurnErrorHasFriendlyText() {
        for code in TurnErrorCode.knownCases {
            let text = code.userMessage(serverMessage: "raw server text", resetsAt: nil)
            #expect(!text.isEmpty)
        }
        #expect(TurnErrorCode.unknown("x").userMessage(serverMessage: "raw", resetsAt: nil) == "raw")
    }

    @Test func rateLimitWarningText() {
        let snapshot = RateLimitSnapshot(
            status: .allowedWarning, resetsAt: utc(2026, 12, 5, 23, 0, 0), rateLimitType: .fiveHour,
            utilization: 0.83, observedAt: nil)
        let text = snapshot.warningText(now: utc(2026, 12, 5, 21, 0, 0), timeZone: losAngeles, locale: enUS)
        #expect(text?.contains("83% used") == true)
        #expect(text?.contains("Resets at 3:00") == true)
        var allowed = snapshot
        allowed.status = .allowed
        #expect(allowed.warningText() == nil)
        #expect(snapshot.summary(now: utc(2026, 12, 5, 21, 0, 0), timeZone: losAngeles, locale: enUS)
            .hasPrefix("allowed_warning · five_hour · 83% used · resets at 3:00"))
    }

    // MARK: Client context

    @Test func clientContextUsesLocalOffsetAndMillis() {
        let date = utc(2026, 12, 5, 21, 4, 5, ms: 250)
        let context = ClientContext.current(date: date, timeZone: losAngeles, locale: enUS)
        #expect(context == ClientContext(tz: "America/Los_Angeles", now: "2026-12-05T13:04:05.250-08:00", locale: "en_US"))

        let kolkata = TimeZone(identifier: "Asia/Kolkata")!
        #expect(Timestamp.formatWithOffset(date, timeZone: kolkata) == "2026-12-06T02:34:05.250+05:30")
        #expect(Timestamp.formatWithOffset(date, timeZone: TimeZone(identifier: "UTC")!) == "2026-12-05T21:04:05.250+00:00")
        #expect(Timestamp.formatWithOffset(utc(2026, 7, 1, 12, 0, 0), timeZone: losAngeles) == "2026-07-01T05:00:00.000-07:00")
        // Milliseconds round to nearest, carrying into the seconds.
        #expect(Timestamp.formatWithOffset(utc(2026, 12, 5, 21, 4, 5).addingTimeInterval(0.9996), timeZone: losAngeles)
            == "2026-12-05T13:04:06.000-08:00")
        // Round trip through the parser.
        #expect(Timestamp.parse(context.now) == date)
    }

    @Test func calendarArithmeticRoundTrips() {
        for days in stride(from: -800_000, through: 800_000, by: 997) {
            let (y, m, d) = Timestamp.civilFromDays(days)
            #expect(Timestamp.daysFromCivil(year: y, month: m, day: d) == days)
        }
    }

    // MARK: Backoff

    @Test func backoffScheduleCapsAtTenSeconds() {
        let backoff = Backoff.live
        #expect((1...8).map(backoff.delay(forAttempt:)) == [0.5, 1, 2, 4, 8, 10, 10, 10])
        #expect(backoff.giveUpAfter == 120)
    }

    @Test func immediateBackoffAdvancesVirtualClock() async throws {
        let backoff = Backoff.immediate()
        let start = backoff.now()
        try await backoff.sleep(backoff.delay(forAttempt: 1))
        try await backoff.sleep(backoff.delay(forAttempt: 6))
        #expect(backoff.now() - start == 10.5)
    }
}
