import Foundation

/// One image of a file shown with a reply: what `SiftAPI.mediaImage` fetches.
public struct MediaImageKey: Hashable, Sendable {
    public var conversationID: String
    public var messageID: String
    public var mediaID: String
    public var size: MediaImageSize
    /// Always 1 for `.small`: the server ignores the page there, so one preview has one key.
    public var page: Int

    public init(conversationID: String, messageID: String, mediaID: String, size: MediaImageSize, page: Int = 1) {
        self.conversationID = conversationID
        self.messageID = messageID
        self.mediaID = mediaID
        self.size = size
        self.page = size == .small ? 1 : max(page, 1)
    }
}

/// Decoded images of the files shown with replies, kept in memory (never on disk) so scrolling
/// back up or reopening the viewer doesn't fetch them again. Answers that won't change (404s,
/// bytes that aren't an image) are remembered too; transport failures are not, so a retry
/// fetches again. Concurrent requests for one image share a single fetch.
///
/// Generic over the image type so it can be tested without UIKit; the app uses `UIImage`.
@MainActor
public final class MediaImageCache<Image: AnyObject & Sendable> {
    public typealias Outcome = Result<Image, APIError>

    private let storage = NSCache<KeyBox, Entry>()
    /// Fetches under way, with the bytes fetched (the cost of keeping the image).
    private var inFlight: [MediaImageKey: Task<(Outcome, Int), Never>] = [:]
    private let decode: @Sendable (Data) async -> Image?

    /// - Parameters:
    ///   - totalCostLimit: bytes of fetched image data to keep before NSCache starts evicting.
    ///   - decode: turns WebP bytes into an image, off the main actor; `nil` if they aren't one.
    public init(totalCostLimit: Int = 64 << 20, decode: @escaping @Sendable (Data) async -> Image?) {
        storage.totalCostLimit = totalCostLimit
        self.decode = decode
    }

    /// The remembered outcome, without fetching.
    public func cached(_ key: MediaImageKey) -> Outcome? {
        storage.object(forKey: KeyBox(key))?.outcome
    }

    /// The image for `key`: from memory, or fetched from `api` and decoded.
    public func image(for key: MediaImageKey, api: any SiftAPI) async -> Outcome {
        if let outcome = cached(key) { return outcome }
        if let task = inFlight[key] { return await task.value.0 }
        let decode = self.decode
        // Unstructured on purpose: a thumbnail scrolled away cancels its view's task, but the
        // fetch finishes and is kept for when it scrolls back.
        let task = Task { () -> (Outcome, Int) in
            do {
                let data = try await api.mediaImage(
                    conversationID: key.conversationID, messageID: key.messageID, mediaID: key.mediaID,
                    size: key.size, page: key.page)
                guard let image = await decode(data) else {
                    return (.failure(.decoding("Not an image")), 0)
                }
                return (.success(image), data.count)
            } catch {
                return (.failure(APIError.wrap(error)), 0)
            }
        }
        inFlight[key] = task
        let (outcome, cost) = await task.value
        inFlight[key] = nil
        if Self.isLasting(outcome) {
            storage.setObject(Entry(outcome), forKey: KeyBox(key), cost: cost)
        }
        return outcome
    }

    public func removeAll() {
        storage.removeAllObjects()
    }

    private static func isLasting(_ outcome: Outcome) -> Bool {
        switch outcome {
        case .success: true
        case .failure(.notFound), .failure(.decoding): true
        case .failure: false
        }
    }

    private final class Entry {
        let outcome: Outcome

        init(_ outcome: Outcome) {
            self.outcome = outcome
        }
    }
}

/// NSCache needs object keys.
private final class KeyBox: NSObject {
    let key: MediaImageKey

    init(_ key: MediaImageKey) {
        self.key = key
    }

    override var hash: Int { key.hashValue }

    override func isEqual(_ object: Any?) -> Bool {
        (object as? KeyBox)?.key == key
    }
}
