import Foundation

/// The SIFT backend, as the app uses it. `LiveSiftAPI` talks HTTP; tests use a fake.
/// Every method throws `APIError`.
public protocol SiftAPI: Sendable {
    /// `GET /v1/status`
    func status() async throws -> ServerStatus

    /// `GET /v1/conversations`, newest first. `before` is the previous page's `nextBefore`.
    func conversations(limit: Int, before: String?) async throws -> ConversationPage

    /// `GET /v1/conversations/{id}`
    func conversation(id: String) async throws -> ConversationDetail

    /// `GET /v1/places`: the mailboxes and chat apps a message can be limited to.
    func places() async throws -> [Place]

    /// `POST /v1/conversations/{id}/turns`. Re-posting the same `clientMessageID` is safe:
    /// the server answers with the ids of the turn it already started. `scope`: the place ids
    /// the agent may look in; `nil` means everywhere.
    func startTurn(
        conversationID: String, text: String, clientMessageID: String, context: ClientContext, scope: [String]?
    ) async throws -> StartTurnResponse

    /// `POST /v1/turns/{id}/cancel`. The turn then ends with `done(status: cancelled)`.
    func cancelTurn(_ turnID: String) async throws

    /// `DELETE /v1/conversations/{id}`
    func deleteConversation(_ id: String) async throws

    /// `GET /v1/conversations/{id}/messages/{id}/sources/{id}`: one email a reply lists, as the
    /// agent read it. Fails with `.notFound("source_not_found")` once it has left the index.
    func source(conversationID: String, messageID: String, sourceID: String) async throws -> SourceEmail

    /// `GET /v1/conversations/{id}/messages/{id}/media/{id}?size=…&page=…`: one image (WebP bytes)
    /// of a file a reply lists. `page` (from 1) picks a PDF's page and is only sent for `.large`;
    /// the server answers a photo's page 1 with the preview when it kept no larger copy. Fails
    /// with `.notFound("media_not_found")` when the reply doesn't list the file or it is no
    /// longer kept, and `.notFound("preview_not_found")` when there is no image for it or that page.
    func mediaImage(
        conversationID: String, messageID: String, mediaID: String, size: MediaImageSize, page: Int
    ) async throws -> Data

    /// `GET /v1/turns/{id}/events?after=N`: replays events with `seq > after`, then streams live
    /// ones and finishes after the terminal event. Fails with `.notFound("turn_not_found")`
    /// once the turn is no longer retained. Cancelling the consumer closes the connection.
    func events(turnID: String, after: Int) -> AsyncThrowingStream<SequencedEvent, any Error>
}

extension SiftAPI {
    /// A turn that may look everywhere.
    public func startTurn(
        conversationID: String, text: String, clientMessageID: String, context: ClientContext
    ) async throws -> StartTurnResponse {
        try await startTurn(
            conversationID: conversationID, text: text, clientMessageID: clientMessageID, context: context, scope: nil)
    }
}
