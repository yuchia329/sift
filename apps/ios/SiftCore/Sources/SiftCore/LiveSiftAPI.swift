import Foundation

/// `SiftAPI` over HTTPS with a bearer token.
public struct LiveSiftAPI: SiftAPI {
    public let baseURL: URL
    private let token: String
    private let session: URLSession

    /// REST requests give up after 30 s without data.
    static let requestTimeout: TimeInterval = 30
    /// The server pings an idle stream every 15 s, so 45 s of silence means three missed pings.
    static let streamTimeout: TimeInterval = 45

    /// One shared session: no cache, no cookies, fail fast when offline (the app retries itself).
    public static let sharedSession: URLSession = {
        let configuration = URLSessionConfiguration.default
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.waitsForConnectivity = false
        return URLSession(configuration: configuration)
    }()

    public init(baseURL: URL, token: String, session: URLSession = LiveSiftAPI.sharedSession) {
        self.baseURL = baseURL
        self.token = token
        self.session = session
    }

    // MARK: REST

    public func status() async throws -> ServerStatus {
        try await send(makeRequest("v1/status"))
    }

    public func conversations(limit: Int, before: String?) async throws -> ConversationPage {
        var query = [URLQueryItem(name: "limit", value: String(limit))]
        if let before {
            query.append(URLQueryItem(name: "before", value: before))
        }
        return try await send(makeRequest("v1/conversations", query: query))
    }

    public func conversation(id: String) async throws -> ConversationDetail {
        try await send(makeRequest("v1/conversations", id))
    }

    public func places() async throws -> [Place] {
        let list: PlaceList = try await send(makeRequest("v1/places"))
        return list.places
    }

    public func startTurn(
        conversationID: String, text: String, clientMessageID: String, context: ClientContext, scope: [String]?
    ) async throws -> StartTurnResponse {
        var request = makeRequest("v1/conversations", conversationID, "turns", method: "POST")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let body = StartTurnRequest(
            text: text, clientMessageID: clientMessageID, clientContext: context, scope: scope.map(TurnScope.init))
        request.httpBody = try JSONCoding.makeEncoder().encode(body)
        return try await send(request)
    }

    public func source(conversationID: String, messageID: String, sourceID: String) async throws -> SourceEmail {
        try await send(makeRequest("v1/conversations", conversationID, "messages", messageID, "sources", sourceID))
    }

    public func mediaImage(
        conversationID: String, messageID: String, mediaID: String, size: MediaImageSize, page: Int
    ) async throws -> Data {
        var query = [URLQueryItem(name: "size", value: size.rawValue)]
        if size == .large {
            query.append(URLQueryItem(name: "page", value: String(max(page, 1))))
        }
        var request = makeRequest(
            "v1/conversations", conversationID, "messages", messageID, "media", mediaID, query: query)
        // Errors still come back as JSON bodies.
        request.setValue("image/webp, application/json;q=0.5", forHTTPHeaderField: "Accept")
        let data = try await perform(request)
        guard !data.isEmpty else { throw APIError.decoding("Empty image") }
        return data
    }

    public func cancelTurn(_ turnID: String) async throws {
        _ = try await perform(makeRequest("v1/turns", turnID, "cancel", method: "POST"))
    }

    public func deleteConversation(_ id: String) async throws {
        _ = try await perform(makeRequest("v1/conversations", id, method: "DELETE"))
    }

    // MARK: SSE

    public func events(turnID: String, after: Int) -> AsyncThrowingStream<SequencedEvent, any Error> {
        var request = makeRequest(
            "v1/turns", turnID, "events",
            query: [URLQueryItem(name: "after", value: String(after))],
            timeout: Self.streamTimeout)
        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        request.setValue("no-cache", forHTTPHeaderField: "Cache-Control")
        let streamRequest = request
        let session = self.session

        return AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    let (bytes, response) = try await session.bytes(for: streamRequest)
                    guard let http = response as? HTTPURLResponse else {
                        throw APIError.decoding("Not an HTTP response")
                    }
                    guard http.statusCode == 200 else {
                        // e.g. 404 turn_not_found: a normal JSON error sent before the stream starts.
                        var body = Data()
                        for try await byte in bytes where body.count < 65_536 {
                            body.append(byte)
                        }
                        throw APIError.from(
                            statusCode: http.statusCode, body: body,
                            retryAfter: http.value(forHTTPHeaderField: "Retry-After"))
                    }
                    // Raw bytes, not `bytes.lines`: SSE needs the blank lines that delimit events.
                    var parser = SSEParser()
                    for try await byte in bytes {
                        if let message = parser.push(byte) {
                            continuation.yield(try SequencedEvent(message: message))
                        }
                    }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: APIError.wrap(error))
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    // MARK: Plumbing

    private func makeRequest(
        _ pathComponents: String...,
        method: String = "GET",
        query: [URLQueryItem] = [],
        timeout: TimeInterval = LiveSiftAPI.requestTimeout
    ) -> URLRequest {
        var url = baseURL
        for component in pathComponents {
            url.append(path: component)
        }
        if !query.isEmpty {
            url.append(queryItems: query)
        }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: timeout)
        request.httpMethod = method
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        return request
    }

    private func send<Response: Decodable>(_ request: URLRequest) async throws -> Response {
        let data = try await perform(request)
        do {
            return try JSONCoding.makeDecoder().decode(Response.self, from: data)
        } catch {
            throw APIError.decoding(String(describing: error))
        }
    }

    private func perform(_ request: URLRequest) async throws -> Data {
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch {
            throw APIError.wrap(error)
        }
        guard let http = response as? HTTPURLResponse else {
            throw APIError.decoding("Not an HTTP response")
        }
        guard (200..<300).contains(http.statusCode) else {
            throw APIError.from(
                statusCode: http.statusCode, body: data,
                retryAfter: http.value(forHTTPHeaderField: "Retry-After"))
        }
        return data
    }
}
