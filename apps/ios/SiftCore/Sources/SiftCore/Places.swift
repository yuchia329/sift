import Foundation

/// A place a message can be limited to: one mailbox (`mail:gmail`) or one chat app
/// (`chat:line`). `GET /v1/places` lists them; a message sent with some of them as its scope
/// makes the agent search and read only there.
public struct Place: Codable, Sendable, Hashable, Identifiable {
    public var id: String
    /// `mail`, `chat` or `photos` (the owner's photo library); other kinds may come from newer
    /// servers.
    public var kind: String
    /// "Gmail", "LINE".
    public var name: String
    /// The mailbox's address, "12 chats", or "30,412 photos and videos".
    public var detail: String?
    /// Emails, chat messages, or photos and videos.
    public var items: Int

    public init(id: String, kind: String, name: String, detail: String? = nil, items: Int = 0) {
        self.id = id
        self.kind = kind
        self.name = name
        self.detail = detail
        self.items = items
    }

    public var isMail: Bool { kind == "mail" }
    public var isPhotos: Bool { kind == "photos" }

    public var ref: PlaceRef { PlaceRef(id: id, kind: kind, name: name) }
}

/// `GET /v1/places`
public struct PlaceList: Codable, Sendable, Equatable {
    public var places: [Place]

    enum CodingKeys: String, CodingKey {
        case places
    }

    public init(places: [Place]) {
        self.places = places
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        // A place this client can't read is dropped, never the list.
        places = (try? container.decodeIfPresent(LossyArray<Place>.self, forKey: .places))??.elements ?? []
    }
}

/// A place a user message was limited to (`scope` on stored user messages).
public struct PlaceRef: Codable, Sendable, Hashable, Identifiable {
    public var id: String
    public var kind: String
    public var name: String

    public init(id: String, kind: String, name: String) {
        self.id = id
        self.kind = kind
        self.name = name
    }
}

/// A place the agent searched for a reply, and how many searches and counts it ran there
/// (`searched` SSE event; `searched` on stored replies).
public struct SearchedPlace: Codable, Sendable, Hashable, Identifiable {
    public var id: String
    public var kind: String
    public var name: String
    public var searches: Int

    public init(id: String, kind: String, name: String, searches: Int) {
        self.id = id
        self.kind = kind
        self.name = name
        self.searches = searches
    }
}

/// The `searched` event: every place searched so far for the reply.
public struct SearchedUpdate: Codable, Sendable, Equatable {
    public var places: [SearchedPlace]

    public init(places: [SearchedPlace]) {
        self.places = places
    }
}

/// `scope` in `POST …/turns`.
public struct TurnScope: Codable, Sendable, Equatable {
    public var places: [String]

    public init(places: [String]) {
        self.places = places
    }
}

extension Array where Element == SearchedPlace {
    /// "Searched Gmail", "Searched Gmail, LINE", "Searched Gmail, Outlook and 2 more".
    public var summary: String {
        let names = map(\.name)
        guard names.count > 3 else { return "Searched " + names.joined(separator: ", ") }
        return "Searched \(names.prefix(2).joined(separator: ", ")) and \(names.count - 2) more"
    }
}

extension Array where Element == PlaceRef {
    /// "Only in LINE", "Only in Gmail, LINE".
    public var summary: String {
        "Only in " + map(\.name).joined(separator: ", ")
    }
}
