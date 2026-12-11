import Foundation
import Testing
@testable import SiftCore

/// Runs `LiveSiftAPI` through a real `URLSession` whose transport is a stub `URLProtocol`, so
/// URL building, headers, status mapping and the raw-byte SSE path are covered without a server.
@Suite("LiveSiftAPI")
struct LiveSiftAPITests {
    private let host = "sift-\(UUID().uuidString.lowercased()).test"

    private func makeAPI() -> LiveSiftAPI {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StubURLProtocol.self]
        return LiveSiftAPI(
            baseURL: URL(string: "https://\(host)/")!, token: "test-token",
            session: URLSession(configuration: configuration))
    }

    private func stub(_ path: String, status: Int, headers: [String: String] = [:], chunks: [String]) {
        StubURLProtocol.set(
            StubURLProtocol.Response(status: status, headers: headers, chunks: chunks.map { Data($0.utf8) }),
            host: host, path: path)
    }

    @Test func streamsEventsFromChunkedSSEBody() async throws {
        stub("/v1/turns/t1/events", status: 200, headers: ["Content-Type": "text/event-stream"], chunks: [
            ": ping\n\nevent: delta\ndata: {\"text\":\"Hel",
            "lo\"}\nid: 6\n\nevent: done\r\ndata: {\"status\":\"complete\",\"assistant_message_id\":\"a1\",",
            "\"text\":\"Hello\",\"stop_reason\":null,\"usage\":null,\"cost_usd\":null,\"duration_ms\":null,\"num_turns\":null}\r\nid: 7\r\n\r\n",
        ])
        var received: [SequencedEvent] = []
        for try await event in makeAPI().events(turnID: "t1", after: 5) {
            received.append(event)
        }
        #expect(received.map(\.seq) == [6, 7])
        #expect(received.first?.event == .delta(TurnDelta(text: "Hello")))
        #expect(received.last?.event.isTerminal == true)

        let request = try #require(StubURLProtocol.requests(host: host).first)
        #expect(request.url?.path == "/v1/turns/t1/events")
        #expect(request.url?.query == "after=5")
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer test-token")
        #expect(request.value(forHTTPHeaderField: "Accept") == "text/event-stream")
        #expect(request.timeoutInterval == 45)
    }

    @Test func eventsForMissingTurnThrowsNotFound() async {
        stub("/v1/turns/gone/events", status: 404, chunks: [
            #"{"error": {"code": "turn_not_found", "message": "Turn not found", "details": null}}"#,
        ])
        await #expect(throws: APIError.notFound(code: "turn_not_found")) {
            for try await _ in makeAPI().events(turnID: "gone", after: 0) {}
        }
    }

    @Test func startTurnPostsJSONAndDecodesResponse() async throws {
        stub("/v1/conversations/c1/turns", status: 202, chunks: [
            #"{"turn_id": "t1", "conversation_id": "c1", "user_message_id": "u1", "assistant_message_id": "a1"}"#,
        ])
        let context = ClientContext(tz: "America/Los_Angeles", now: "2026-12-05T13:04:05.123-08:00", locale: "en_US")
        let response = try await makeAPI().startTurn(conversationID: "c1", text: "Hi", clientMessageID: "m1", context: context)
        #expect(response == Fixtures.started())

        let request = try #require(StubURLProtocol.requests(host: host).first)
        #expect(request.httpMethod == "POST")
        #expect(request.value(forHTTPHeaderField: "Content-Type") == "application/json")
        let body = try #require(StubURLProtocol.body(of: request))
        let json = try #require(try JSONSerialization.jsonObject(with: body) as? [String: Any])
        #expect(json["text"] as? String == "Hi")
        #expect(json["client_message_id"] as? String == "m1")
        #expect((json["client_context"] as? [String: Any])?["tz"] as? String == "America/Los_Angeles")
    }

    @Test func mapsBusyAndAuthErrors() async {
        stub("/v1/conversations/c2/turns", status: 409, chunks: [
            #"{"error": {"code": "conversation_busy", "message": "busy", "details": {"active_turn_id": "t9"}}}"#,
        ])
        stub("/v1/status", status: 401, chunks: [#"{"error": {"code": "unauthorized", "message": "no", "details": null}}"#])
        stub("/v1/conversations", status: 429, headers: ["Retry-After": "12"], chunks: [
            #"{"error": {"code": "server_busy", "message": "busy", "details": null}}"#,
        ])
        let api = makeAPI()
        let context = ClientContext.current()
        await #expect(throws: APIError.conversationBusy(activeTurnID: "t9")) {
            _ = try await api.startTurn(conversationID: "c2", text: "x", clientMessageID: "m", context: context)
        }
        await #expect(throws: APIError.unauthorized) { _ = try await api.status() }
        await #expect(throws: APIError.serverBusy(retryAfter: 12)) { _ = try await api.conversations(limit: 50, before: "2026-12-05T21:04:05.123Z") }

        let listRequest = StubURLProtocol.requests(host: host).first { $0.url?.path == "/v1/conversations" }
        let items = listRequest.flatMap { URLComponents(url: $0.url!, resolvingAgainstBaseURL: false)?.queryItems } ?? []
        #expect(items.contains(URLQueryItem(name: "limit", value: "50")))
        #expect(items.contains(URLQueryItem(name: "before", value: "2026-12-05T21:04:05.123Z")))
    }

    @Test func sourceUsesTheMessagesRouteAndDecodesTheEmail() async throws {
        stub("/v1/conversations/c1/messages/a1/sources/e12", status: 200, chunks: [
            #"{"id": "e12", "date": "2026-11-02T17:05:00.000Z", "sender": {"name": "Leasing Office", "email": "leasing@apts.com"}, "#,
            #""to": [{"name": "Me", "email": "me@example.com"}], "cc": [], "subject": "Water heater", "mailbox": "Gmail", "#,
            #""folder": null, "attachments": ["notice.pdf"], "body": "It will be replaced on Tuesday. [link: apts.com]"}"#,
        ])
        let email = try await makeAPI().source(conversationID: "c1", messageID: "a1", sourceID: "e12")
        #expect(email.sender.full == "Leasing Office <leasing@apts.com>")
        #expect(email.to == [MailAddress(name: "Me", email: "me@example.com")] && email.cc.isEmpty)
        #expect(email.attachments == ["notice.pdf"] && email.body.hasSuffix("[link: apts.com]"))

        stub("/v1/conversations/c1/messages/a1/sources/e13", status: 404, chunks: [
            #"{"error": {"code": "source_not_found", "message": "Gone", "details": null}}"#,
        ])
        await #expect(throws: APIError.notFound(code: "source_not_found")) {
            _ = try await makeAPI().source(conversationID: "c1", messageID: "a1", sourceID: "e13")
        }
    }

    @Test func mediaImageAsksForTheSizeAndPageAndReturnsTheBytes() async throws {
        let webp = Data([0x52, 0x49, 0x46, 0x46, 0x10, 0x00, 0x00, 0x00, 0x57, 0x45, 0x42, 0x50])
        StubURLProtocol.set(
            StubURLProtocol.Response(status: 200, headers: ["Content-Type": "image/webp"], chunks: [webp]),
            host: host, path: "/v1/conversations/c1/messages/a1/media/m812")
        let api = makeAPI()
        let small = try await api.mediaImage(conversationID: "c1", messageID: "a1", mediaID: "m812", size: .small, page: 4)
        let large = try await api.mediaImage(conversationID: "c1", messageID: "a1", mediaID: "m812", size: .large, page: 3)
        #expect(small == webp && large == webp)

        let requests = StubURLProtocol.requests(host: host)
        #expect(requests.map { $0.url?.path } == ["/v1/conversations/c1/messages/a1/media/m812", "/v1/conversations/c1/messages/a1/media/m812"])
        // The page only means something for the large copy.
        #expect(requests.map { $0.url?.query } == ["size=small", "size=large&page=3"])
        for request in requests {
            #expect(request.httpMethod == "GET")
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer test-token")
            #expect(request.value(forHTTPHeaderField: "Accept")?.hasPrefix("image/webp") == true)
        }
    }

    @Test func mediaImageMapsMissingFilesAndPages() async {
        stub("/v1/conversations/c1/messages/a1/media/m1", status: 404, chunks: [
            #"{"error": {"code": "media_not_found", "message": "Not listed", "details": null}}"#,
        ])
        stub("/v1/conversations/c1/messages/a1/media/m2", status: 404, chunks: [
            #"{"error": {"code": "preview_not_found", "message": "No image", "details": null}}"#,
        ])
        stub("/v1/conversations/c1/messages/a1/media/m3", status: 200, chunks: [])
        let api = makeAPI()
        await #expect(throws: APIError.notFound(code: "media_not_found")) {
            _ = try await api.mediaImage(conversationID: "c1", messageID: "a1", mediaID: "m1", size: .small, page: 1)
        }
        await #expect(throws: APIError.notFound(code: "preview_not_found")) {
            _ = try await api.mediaImage(conversationID: "c1", messageID: "a1", mediaID: "m2", size: .large, page: 7)
        }
        await #expect(throws: APIError.decoding("Empty image")) {
            _ = try await api.mediaImage(conversationID: "c1", messageID: "a1", mediaID: "m3", size: .small, page: 1)
        }
    }

    @Test func cancelAndDeleteUseTheRightRoutes() async throws {
        stub("/v1/turns/t1/cancel", status: 202, chunks: [#"{"accepted": true}"#])
        stub("/v1/conversations/c1", status: 204, chunks: [])
        let api = makeAPI()
        try await api.cancelTurn("t1")
        try await api.deleteConversation("c1")
        let methods = StubURLProtocol.requests(host: host).map { "\($0.httpMethod ?? "") \($0.url?.path ?? "")" }
        #expect(methods == ["POST /v1/turns/t1/cancel", "DELETE /v1/conversations/c1"])
    }

    @Test func transportFailureMapsToTransportError() async {
        // No stub registered for this path: the stub fails the load like a dropped connection.
        await #expect(throws: APIError.transport(.networkConnectionLost)) {
            _ = try await makeAPI().conversation(id: "nobody")
        }
    }
}

/// Serves canned responses keyed by host + path and records requests.
final class StubURLProtocol: URLProtocol {
    struct Response: Sendable {
        var status: Int
        var headers: [String: String]
        var chunks: [Data]
    }

    private static let lock = NSLock()
    nonisolated(unsafe) private static var responses: [String: Response] = [:]
    nonisolated(unsafe) private static var recorded: [String: [URLRequest]] = [:]

    static func set(_ response: Response, host: String, path: String) {
        lock.lock()
        defer { lock.unlock() }
        responses[host + path] = response
    }

    static func requests(host: String) -> [URLRequest] {
        lock.lock()
        defer { lock.unlock() }
        return recorded[host] ?? []
    }

    /// URLSession moves bodies into a stream before they reach a URLProtocol.
    static func body(of request: URLRequest) -> Data? {
        if let body = request.httpBody { return body }
        guard let stream = request.httpBodyStream else { return nil }
        stream.open()
        defer { stream.close() }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let count = stream.read(&buffer, maxLength: buffer.count)
            guard count > 0 else { break }
            data.append(buffer, count: count)
        }
        return data
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        guard let url = request.url, let host = url.host() else { return }
        let response: Response? = Self.lock.withLock {
            Self.recorded[host, default: []].append(request)
            return Self.responses[host + url.path]
        }
        guard let response else {
            client?.urlProtocol(self, didFailWithError: URLError(.networkConnectionLost))
            return
        }
        let http = HTTPURLResponse(url: url, statusCode: response.status, httpVersion: "HTTP/1.1", headerFields: response.headers)!
        client?.urlProtocol(self, didReceive: http, cacheStoragePolicy: .notAllowed)
        for chunk in response.chunks {
            client?.urlProtocol(self, didLoad: chunk)
        }
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}
