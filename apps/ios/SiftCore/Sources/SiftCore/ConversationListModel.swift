import Foundation
import Observation

/// The conversation list: newest first, paged, with running turns flagged.
@MainActor
@Observable
public final class ConversationListModel {
    public private(set) var conversations: [ConversationSummary] = []
    public private(set) var isLoading = false
    public private(set) var hasLoaded = false
    public private(set) var errorMessage: String?
    /// The last error can be fixed in Settings (missing or rejected API token).
    public private(set) var errorOpensSettings = false
    public private(set) var nextBefore: String?
    /// Mailboxes whose sync failed or stopped (from `/v1/status`); empty when all is well.
    public private(set) var mailProblems: [MailProblem] = []

    @ObservationIgnored private let api: any SiftAPI
    @ObservationIgnored private let pageSize: Int
    @ObservationIgnored private let now: @Sendable () -> Date
    @ObservationIgnored private var mailCheckedAt: Date?

    /// Mail status is checked at most this often: `refresh()` also runs every few seconds
    /// while a reply is in progress.
    public static let mailCheckInterval: TimeInterval = 60

    public init(api: any SiftAPI, pageSize: Int = 50, now: @escaping @Sendable () -> Date = { Date() }) {
        self.api = api
        self.pageSize = pageSize
        self.now = now
    }

    public var hasMore: Bool { nextBefore != nil }
    public var hasActiveTurns: Bool { conversations.contains { $0.activeTurnID != nil } }

    /// Reloads the first page, and the mailboxes' sync state when it is due.
    public func refresh() async {
        isLoading = true
        defer { isLoading = false }
        async let mail: Void = refreshMail()
        do {
            let page = try await api.conversations(limit: pageSize, before: nil)
            conversations = Self.sorted(page.conversations)
            nextBefore = page.nextBefore
            hasLoaded = true
            clearError()
        } catch {
            show(APIError.wrap(error))
        }
        await mail
    }

    /// Appends the next page, if any.
    public func loadMore() async {
        guard let cursor = nextBefore, !isLoading else { return }
        isLoading = true
        defer { isLoading = false }
        do {
            let page = try await api.conversations(limit: pageSize, before: cursor)
            let known = Set(conversations.map(\.id))
            conversations = Self.sorted(conversations + page.conversations.filter { !known.contains($0.id) })
            nextBefore = page.nextBefore
        } catch {
            show(APIError.wrap(error))
        }
    }

    /// Removes the row immediately and restores it if the server refuses.
    public func delete(id: String) async {
        guard let index = conversations.firstIndex(where: { $0.id == id }) else { return }
        let removed = conversations.remove(at: index)
        do {
            try await api.deleteConversation(id)
        } catch {
            let error = APIError.wrap(error)
            if case .notFound = error { return } // already gone
            conversations = Self.sorted(conversations + [removed])
            if case .conversationBusy = error {
                errorMessage = "Can't delete a conversation while a reply is in progress."
                errorOpensSettings = false
            } else {
                show(error)
            }
        }
    }

    /// Refreshes every few seconds while any conversation has a running turn, so spinners clear.
    public func pollWhileActive(every interval: Duration = .seconds(3)) async {
        while hasActiveTurns, !Task.isCancelled {
            do {
                try await Task.sleep(for: interval)
            } catch {
                return
            }
            await refresh()
        }
    }

    /// Keeps the last known state when the status can't be read: the list shows that error.
    private func refreshMail() async {
        let checkedAt = now()
        if let last = mailCheckedAt, checkedAt.timeIntervalSince(last) < Self.mailCheckInterval { return }
        guard let status = try? await api.status() else { return }
        mailCheckedAt = checkedAt
        mailProblems = status.mail?.problems(now: checkedAt) ?? []
    }

    public func clearError() {
        errorMessage = nil
        errorOpensSettings = false
    }

    private func show(_ error: APIError) {
        if case .transport(.cancelled) = error { return } // e.g. pull-to-refresh interrupted
        errorMessage = error.userMessage
        errorOpensSettings = error == .unauthorized || error == .notConfigured
    }

    static func sorted(_ conversations: [ConversationSummary]) -> [ConversationSummary] {
        conversations.sorted { $0.updatedAt > $1.updatedAt }
    }
}
