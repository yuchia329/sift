import Foundation

/// A mailbox whose sync needs attention: shown on the conversation list, so a revoked sign-in
/// or a stopped sync timer is noticed without opening Settings.
public struct MailProblem: Equatable, Sendable, Identifiable {
    /// The mailbox's id on the server, e.g. `gmail`.
    public var id: String
    public var message: String
}

extension MailStatus {
    /// The server syncs every 10 minutes and a run can take up to 25: two hours without an
    /// attempt means the sync timer is not running.
    public static let staleAfter: TimeInterval = 2 * 60 * 60

    /// Mailboxes whose last sync failed, or that have not tried to sync for `staleAfter`.
    /// None while mail is turned off on the server.
    public func problems(now: Date = Date()) -> [MailProblem] {
        guard enabled else { return [] }
        return accounts.compactMap { account in
            let name = account.displayName.isEmpty ? account.id : account.displayName
            if let error = account.lastError?.trimmingCharacters(in: .whitespacesAndNewlines), !error.isEmpty {
                let message = error.hasPrefix(name) ? error : "\(name): \(error)"
                return MailProblem(id: account.id, message: message)
            }
            if let last = account.lastSyncAt ?? account.lastSuccessAt, now.timeIntervalSince(last) > Self.staleAfter {
                return MailProblem(
                    id: account.id, message: "\(name) last synced \(RelativeTime.phrase(last, now: now)).")
            }
            return nil
        }
    }

    /// At least one mailbox is searchable by the agent.
    public var hasMailboxes: Bool { enabled && !accounts.isEmpty }
}

/// Questions offered on an empty new chat; tapping one sends it.
public enum StarterQuestions {
    public static func suggestions(mail: MailStatus?) -> [String] {
        mail?.hasMailboxes == true ? withMail : general
    }

    static let withMail = [
        "What came in today that needs a reply?",
        "Any bills or payments due this week?",
        "Which packages are on their way?",
        "When is my next flight or hotel booking?",
    ]

    static let general = [
        "What's the date next Friday?",
        "Help me write a short, polite note declining a meeting.",
        "Suggest a simple dinner I can make in 20 minutes.",
    ]
}
