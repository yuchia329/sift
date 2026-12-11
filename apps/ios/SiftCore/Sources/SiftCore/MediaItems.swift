import Foundation

/// A file the agent chose to show with a reply (`media` SSE event; `media` on stored replies):
/// a photo, video, PDF or other attachment from an email or an imported chat, or a photo or
/// video of the owner's own photo library. Shown as a grid of previews under the reply; the
/// images come from `SiftAPI.mediaImage`.
public struct MediaItem: Codable, Sendable, Hashable, Identifiable {
    /// The media index's id, e.g. `m812`. Only meaningful together with the reply that lists it.
    public var id: String
    public var kind: MediaKind
    /// When it was sent.
    public var date: Date?
    public var sender: String?
    /// The file name.
    public var name: String?
    public var caption: String?
    /// Sent in a chat, attached to an email, or from the photo library.
    public var origin: MediaOrigin
    /// The chat's name or the email's subject.
    public var title: String?
    /// The original's pixels (photos) or the first page's size in points (PDFs).
    public var width: Int?
    public var height: Int?
    /// A PDF's page count, or how many key frames a library video has.
    public var pages: Int?
    /// There is an image to fetch; `false` for audio, Office documents, videos without a thumbnail.
    public var preview: Bool
    /// Photo library only: the photo's iCloud id, which this iPhone's own library maps to its
    /// copy (full size, or the video itself).
    public var cloudID: String?
    /// Photo library only: Photos' place name.
    public var place: String?
    /// Photo library only: a video's length in seconds.
    public var duration: Double?

    enum CodingKeys: String, CodingKey {
        case id, kind, date, sender, name, caption, title, width, height, pages, preview, place, duration
        case origin = "where"
        case cloudID = "cloud_id"
    }

    public init(
        id: String, kind: MediaKind, date: Date? = nil, sender: String? = nil, name: String? = nil,
        caption: String? = nil, origin: MediaOrigin = .chat, title: String? = nil, width: Int? = nil,
        height: Int? = nil, pages: Int? = nil, preview: Bool = true, cloudID: String? = nil,
        place: String? = nil, duration: Double? = nil
    ) {
        self.id = id
        self.kind = kind
        self.date = date
        self.sender = sender
        self.name = name
        self.caption = caption
        self.origin = origin
        self.title = title
        self.width = width
        self.height = height
        self.pages = pages
        self.preview = preview
        self.cloudID = cloudID
        self.place = place
        self.duration = duration
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        kind = try container.decode(MediaKind.self, forKey: .kind)
        // Only the id and kind are needed to show a file; a detail this client can't read is
        // left out rather than hiding the file.
        date = try? container.decodeIfPresent(Date.self, forKey: .date)
        sender = try? container.decodeIfPresent(String.self, forKey: .sender)
        name = try? container.decodeIfPresent(String.self, forKey: .name)
        caption = try? container.decodeIfPresent(String.self, forKey: .caption)
        origin = (try? container.decodeIfPresent(MediaOrigin.self, forKey: .origin)) ?? .unknown("")
        title = try? container.decodeIfPresent(String.self, forKey: .title)
        width = try? container.decodeIfPresent(Int.self, forKey: .width)
        height = try? container.decodeIfPresent(Int.self, forKey: .height)
        pages = try? container.decodeIfPresent(Int.self, forKey: .pages)
        preview = (try? container.decodeIfPresent(Bool.self, forKey: .preview)) ?? false
        let cloudID = try? container.decodeIfPresent(String.self, forKey: .cloudID)
        self.cloudID = (cloudID ?? "").isEmpty ? nil : cloudID
        place = try? container.decodeIfPresent(String.self, forKey: .place)
        duration = try? container.decodeIfPresent(Double.self, forKey: .duration)
    }

    /// The pages the large view can step through: PDFs keep large copies of their first 10, and
    /// a library video one per key frame (at most 12).
    public var viewablePages: Int {
        guard let pages, pages > 1 else { return 1 }
        if kind == .pdf { return min(pages, Self.maxLargePages) }
        if isKeyFrames { return min(pages, Self.maxKeyFrames) }
        return 1
    }

    /// The pages are key frames of a video from the photo library, not pages of a document.
    public var isKeyFrames: Bool { kind == .video && origin == .photos }

    /// From the owner's photo library, with an id this iPhone's library can look up.
    public var inPhotoLibrary: Bool { origin == .photos && cloudID != nil }

    static let maxLargePages = 10
    static let maxKeyFrames = 12

    /// A video's length as a clock: "0:42", "12:05", "1:02:09".
    public var durationLabel: String? {
        guard let duration, duration.isFinite, duration > 0 else { return nil }
        let seconds = Int(duration.rounded())
        let (hours, minutes, rest) = (seconds / 3600, seconds / 60 % 60, seconds % 60)
        return hours > 0
            ? String(format: "%d:%02d:%02d", hours, minutes, rest)
            : String(format: "%d:%02d", minutes, rest)
    }

    /// Width over height, when known and sane (for laying out the large view before it loads).
    public var aspectRatio: Double? {
        guard let width, let height, width > 0, height > 0 else { return nil }
        return Double(width) / Double(height)
    }
}

public enum MediaKind: OpenEnum {
    case image, video, audio, pdf, document, other
    case unknown(String)

    public static let knownCases: [MediaKind] = [.image, .video, .audio, .pdf, .document, .other]

    public var rawValue: String {
        switch self {
        case .image: "image"
        case .video: "video"
        case .audio: "audio"
        case .pdf: "pdf"
        case .document: "document"
        case .other: "other"
        case .unknown(let raw): raw
        }
    }
}

/// `where` a file was sent, or `photos`: the owner's own photo library.
public enum MediaOrigin: OpenEnum {
    case chat, email, photos
    case unknown(String)

    public static let knownCases: [MediaOrigin] = [.chat, .email, .photos]

    public var rawValue: String {
        switch self {
        case .chat: "chat"
        case .email: "email"
        case .photos: "photos"
        case .unknown(let raw): raw
        }
    }
}

/// `size` of `GET …/media/{id}`: the grid preview (at most 512 px) or the large copy (1600 px).
public enum MediaImageSize: String, Sendable, Hashable, CaseIterable {
    case small, large
}

extension Array where Element == MediaItem {
    /// Adds a file unless one with its id is already listed: the server may send it again, and
    /// the first position is the one the agent chose.
    @discardableResult
    mutating func appendIfNew(_ item: MediaItem) -> Bool {
        guard !contains(where: { $0.id == item.id }) else { return false }
        append(item)
        return true
    }

    /// "1 photo", "5 photos", "2 videos", "3 photos and videos", "2 files".
    public var summary: String {
        let kinds = Set(map(\.kind))
        let noun: (String, String) = if kinds == [.image] {
            ("photo", "photos")
        } else if kinds == [.video] {
            ("video", "videos")
        } else if kinds == [.image, .video] {
            ("photo or video", "photos and videos")
        } else {
            ("file", "files")
        }
        return count == 1 ? "1 \(noun.0)" : "\(count) \(noun.1)"
    }
}
