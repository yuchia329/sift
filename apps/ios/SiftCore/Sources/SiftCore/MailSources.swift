import Foundation

/// An email the agent was shown while writing a reply (`source` SSE event; `sources` on stored
/// replies). Listed under the reply, so the owner can see where an answer came from.
public struct MailSource: Codable, Sendable, Hashable, Identifiable {
    /// The mail index's id, e.g. `e123`.
    public var id: String
    /// Read in full; otherwise it only appeared in search results.
    public var opened: Bool
    public var date: Date
    public var sender: MailAddress
    public var subject: String
    /// The mailbox's name, e.g. "Gmail".
    public var mailbox: String

    public init(id: String, opened: Bool, date: Date, sender: MailAddress, subject: String, mailbox: String) {
        self.id = id
        self.opened = opened
        self.date = date
        self.sender = sender
        self.subject = subject
        self.mailbox = mailbox
    }
}

public struct MailAddress: Codable, Sendable, Hashable {
    public var name: String?
    public var email: String?

    public init(name: String?, email: String?) {
        self.name = name
        self.email = email
    }

    /// The name, else the address.
    public var display: String {
        if let name, !name.isEmpty { return name }
        return email ?? ""
    }

    /// "Jane Doe <jane@x.com>", or whichever of the two there is.
    public var full: String {
        switch (name.flatMap { $0.isEmpty ? nil : $0 }, email.flatMap { $0.isEmpty ? nil : $0 }) {
        case let (name?, email?): "\(name) <\(email)>"
        case let (name?, nil): name
        case let (nil, email?): email
        case (nil, nil): ""
        }
    }
}

/// `GET …/sources/{id}`: one source email as the agent read it, with links reduced to their
/// domain, one-time codes masked and quoted history cut.
public struct SourceEmail: Codable, Sendable, Equatable {
    public var id: String
    public var date: Date
    public var sender: MailAddress
    public var to: [MailAddress]
    public var cc: [MailAddress]
    public var subject: String
    public var mailbox: String
    public var folder: String?
    /// Names only: attachments are not indexed.
    public var attachments: [String]
    public var body: String

    public init(
        id: String, date: Date, sender: MailAddress, to: [MailAddress] = [], cc: [MailAddress] = [],
        subject: String, mailbox: String, folder: String? = nil, attachments: [String] = [], body: String
    ) {
        self.id = id
        self.date = date
        self.sender = sender
        self.to = to
        self.cc = cc
        self.subject = subject
        self.mailbox = mailbox
        self.folder = folder
        self.attachments = attachments
        self.body = body
    }
}

extension Array where Element == MailSource {
    /// Adds a source, or replaces the one with its id (found by a search, then opened).
    mutating func upsert(_ source: MailSource) {
        if let index = firstIndex(where: { $0.id == source.id }) {
            self[index] = source
        } else {
            append(source)
        }
    }

    /// "1 email", "4 emails".
    public var summary: String {
        count == 1 ? "1 email" : "\(count) emails"
    }
}
