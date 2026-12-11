import Foundation
import Testing
@testable import SiftCore

private let photoJSON = """
{"id": "m812", "kind": "image", "date": "2026-11-02T17:05:00.000Z", "sender": "Mom",
 "name": "IMG_0412.jpg", "caption": "At the lake", "where": "chat", "title": "Family",
 "width": 4032, "height": 3024, "pages": null, "preview": true}
"""

private func mediaJSON(_ id: String, kind: String = "image") -> String {
    """
    {"id": "\(id)", "kind": "\(kind)", "date": "2026-11-02T17:05:00.000Z", "sender": null, "name": null,
     "caption": null, "where": "email", "title": null, "width": null, "height": null, "pages": null,
     "preview": false}
    """
}

private func item(_ id: String, kind: MediaKind = .image) -> MediaItem {
    MediaItem(id: id, kind: kind, date: Fixtures.date, origin: .chat)
}

@Suite("Media")
struct MediaTests {
    @Test func theSSEEventDecodes() throws {
        let event = try TurnEvent(name: "media", data: Data(photoJSON.utf8))
        guard case .media(let photo) = event else {
            Issue.record("expected a media event, got \(event)")
            return
        }
        #expect(photo.id == "m812" && photo.kind == .image && photo.origin == .chat)
        #expect(photo.date == Date(timeIntervalSince1970: 1_793_639_100))
        #expect(photo.sender == "Mom" && photo.name == "IMG_0412.jpg" && photo.caption == "At the lake")
        #expect(photo.title == "Family" && photo.width == 4032 && photo.height == 3024 && photo.pages == nil)
        #expect(photo.preview)
    }

    @Test func nullsUnknownKindsAndMissingDetailsStillDecode() throws {
        let decoder = JSONCoding.makeDecoder()
        let bare = try decoder.decode(MediaItem.self, from: Data(mediaJSON("m1", kind: "hologram").utf8))
        #expect(bare.kind == .unknown("hologram") && bare.kind.rawValue == "hologram")
        #expect(bare.origin == .email && !bare.preview)
        #expect(bare.sender == nil && bare.name == nil && bare.caption == nil && bare.title == nil)
        #expect(bare.width == nil && bare.height == nil && bare.pages == nil)

        // Only id and kind are needed; a newer "where" or an odd date doesn't hide the file.
        let sparse = try decoder.decode(MediaItem.self, from: Data(#"{"id": "m2", "kind": "pdf", "date": "soon", "where": "drive"}"#.utf8))
        #expect(sparse.kind == .pdf && sparse.date == nil && sparse.origin == .unknown("drive") && !sparse.preview)
    }

    @Test func aLibraryPhotoCarriesItsCloudIDPlaceAndKeyFrames() throws {
        let decoder = JSONCoding.makeDecoder()
        let video = try decoder.decode(MediaItem.self, from: Data("""
        {"id": "m40", "kind": "video", "where": "photos", "title": "Photos · Birthdays",
         "pages": 14, "preview": true, "cloud_id": "11112222-3333:001:AcmEhash",
         "place": "Shibuya, Tokyo, Japan", "duration": 42.5}
        """.utf8))
        #expect(video.origin == .photos && video.inPhotoLibrary && video.isKeyFrames)
        #expect(video.cloudID == "11112222-3333:001:AcmEhash" && video.place == "Shibuya, Tokyo, Japan")
        #expect(video.duration == 42.5 && video.viewablePages == 12)
        #expect(video.durationLabel == "0:43")
        #expect(MediaItem(id: "m9", kind: .video, duration: 3729).durationLabel == "1:02:09")
        #expect(MediaItem(id: "m9", kind: .video).durationLabel == nil)

        // A photo without a cloud id (not synced to iCloud) only has the server's copies.
        let local = try decoder.decode(MediaItem.self, from: Data(#"{"id": "m41", "kind": "image", "where": "photos", "cloud_id": ""}"#.utf8))
        #expect(local.cloudID == nil && !local.inPhotoLibrary && local.viewablePages == 1)

        // A video sent in a chat has no key frames to step through.
        let chatVideo = MediaItem(id: "m42", kind: .video, origin: .chat, pages: 3)
        #expect(!chatVideo.isKeyFrames && chatVideo.viewablePages == 1 && !chatVideo.inPhotoLibrary)
        #expect(MediaItem(id: "m43", kind: .pdf, pages: 30).viewablePages == 10)
    }

    @Test func aBrokenEventIsSkippedAndUnknownEventsStayUnknown() throws {
        #expect(try TurnEvent(name: "media", data: Data(#"{"kind": "image"}"#.utf8)) == .unknown("media"))
        #expect(try TurnEvent(name: "media_v2", data: Data(photoJSON.utf8)) == .unknown("media_v2"))
    }

    @Test func storedRepliesCarryReadableMedia() throws {
        let json = """
        {"id": "a1", "turn_id": "t1", "role": "assistant", "text": "Here they are.", "status": "complete",
         "created_at": "2026-12-05T20:00:00Z", "error": null,
         "media": [\(photoJSON), {"id": "m9"}, \(mediaJSON("m3", kind: "pdf"))]}
        """
        let message = try JSONCoding.makeDecoder().decode(ConversationMessage.self, from: Data(json.utf8))
        #expect(message.media.map(\.id) == ["m812", "m3"])
        #expect(ChatMessage(stored: message).media.map(\.kind) == [.image, .pdf])
    }

    @Test func olderServersAndNullMediaMeanNone() throws {
        let decoder = JSONCoding.makeDecoder()
        for media in ["", #", "media": null"#] {
            let json = """
            {"id": "a1", "turn_id": "t1", "role": "assistant", "text": "Hi", "status": "complete",
             "created_at": "2026-12-05T20:00:00Z", "error": null\(media)}
            """
            #expect(try decoder.decode(ConversationMessage.self, from: Data(json.utf8)).media.isEmpty)
        }
    }

    @Test func summaries() {
        #expect([item("m1")].summary == "1 photo")
        #expect([item("m1"), item("m2"), item("m3")].summary == "3 photos")
        #expect([item("m1", kind: .video), item("m2", kind: .video)].summary == "2 videos")
        #expect([item("m1"), item("m2", kind: .video)].summary == "2 photos and videos")
        #expect([item("m1", kind: .pdf), item("m2")].summary == "2 files")
        #expect([item("m1", kind: .document)].summary == "1 file")
    }

    @Test func pdfsPageThroughTheirFirstTenPages() {
        var pdf = item("m1", kind: .pdf)
        #expect(pdf.viewablePages == 1)
        pdf.pages = 3
        #expect(pdf.viewablePages == 3)
        pdf.pages = 42
        #expect(pdf.viewablePages == 10)
        var photo = item("m2")
        photo.pages = 5 // pages only matter for PDFs
        #expect(photo.viewablePages == 1)
    }

    @Test func smallImagesHaveOneKeyWhateverThePage() {
        let one = MediaImageKey(conversationID: "c1", messageID: "a1", mediaID: "m1", size: .small, page: 1)
        let three = MediaImageKey(conversationID: "c1", messageID: "a1", mediaID: "m1", size: .small, page: 3)
        #expect(one == three)
        #expect(MediaImageKey(conversationID: "c1", messageID: "a1", mediaID: "m1", size: .large, page: 0).page == 1)
    }
}

@MainActor
@Suite("ChatModel media")
struct ChatModelMediaTests {
    let api = FakeSiftAPI()
    let background = FakeBackgroundTasks()

    private func media(_ seq: Int, _ id: String, kind: MediaKind = .image) -> SequencedEvent {
        SequencedEvent(seq: seq, event: .media(item(id, kind: kind)))
    }

    @Test func mediaAttachToTheReplyInOrderWithoutRepeats() async throws {
        let model = ChatModel(
            conversationID: "c1", isNew: true, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .zero,
            clientContext: { ClientContext(tz: "UTC", now: "2026-12-05T21:04:05.000+00:00", locale: "en_US") })
        model.send("Show me the lake photos")
        try await waitUntil("events stream opened") { api.eventsCalls.count == 1 }
        api.yield(0, Fixtures.meta(1), media(2, "m3"), media(3, "m1"), media(4, "m3"), Fixtures.delta(5, "Here."))
        try await waitUntil("five events applied") { model.lastAppliedSeq == 5 }
        #expect(model.messages.last?.media.map(\.id) == ["m3", "m1"])

        // A dropped connection replays from the start: the list is rebuilt, not doubled.
        api.finish(0, throwing: .transport(.networkConnectionLost))
        try await waitUntil("re-attached") { api.eventsCalls.count == 2 }
        api.yield(
            1, Fixtures.meta(1), media(2, "m3"), media(3, "m1"), media(4, "m3"), Fixtures.delta(5, "Here."),
            media(6, "m7", kind: .pdf), Fixtures.done(7, "Here."))
        try await waitUntil("done") { model.phase == .idle }
        let reply = try #require(model.messages.last)
        #expect(reply.role == .assistant && reply.status == .complete)
        #expect(reply.media.map(\.id) == ["m3", "m1", "m7"])
        #expect(model.messages.first?.media.isEmpty == true)
    }

    @Test func reloadedRepliesCarryTheirMedia() async throws {
        var stored = Fixtures.message("a1", .assistant, "Here.", turn: "t1")
        stored.media = [item("m1"), item("m2", kind: .pdf)]
        api.queueDetail(.success(Fixtures.detail([Fixtures.message("u1", .user, "Photos?", turn: "t1"), stored])))
        let model = ChatModel(
            conversationID: "c1", isNew: false, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .zero)
        await model.load()
        #expect(model.messages.map(\.media.count) == [0, 2])
        #expect(model.messages.last?.media.map(\.kind) == [.image, .pdf])
    }

    @Test func aTurnThatEndsWhileAwayKeepsItsMediaFromHistory() async throws {
        var stored = Fixtures.message("a1", .assistant, "Here.", turn: "t1")
        stored.media = [item("m1")]
        let model = ChatModel(
            conversationID: "c1", isNew: true, api: api, backgroundTasks: background,
            backoff: .immediate(), coalesceInterval: .zero,
            clientContext: { ClientContext(tz: "UTC", now: "2026-12-05T21:04:05.000+00:00", locale: "en_US") })
        model.send("Photos?")
        try await waitUntil("events stream opened") { api.eventsCalls.count == 1 }
        api.yield(0, Fixtures.meta(1), media(2, "m1"))
        try await waitUntil("media applied") { model.lastAppliedSeq == 2 }
        // The turn is no longer retained: history has the final reply.
        api.queueDetail(.success(Fixtures.detail([Fixtures.message("u1", .user, "Photos?", turn: "t1"), stored])))
        api.finish(0, throwing: .notFound(code: "turn_not_found"))
        try await waitUntil("reloaded") { model.phase == .idle && api.detailCalls == 1 }
        #expect(model.messages.last?.media.map(\.id) == ["m1"])
    }
}

private extension Result {
    var failure: Failure? {
        if case .failure(let error) = self { error } else { nil }
    }
}

/// Stands in for `UIImage` on macOS.
private final class Blob: Sendable {
    let data: Data

    init(_ data: Data) {
        self.data = data
    }
}

@MainActor
@Suite("Media image cache")
struct MediaImageCacheTests {
    let api = FakeSiftAPI()

    private func key(_ id: String, size: MediaImageSize = .small, page: Int = 1) -> MediaImageKey {
        MediaImageKey(conversationID: "c1", messageID: "a1", mediaID: id, size: size, page: page)
    }

    private func makeCache() -> MediaImageCache<Blob> {
        MediaImageCache { data in data.first == 0xFF ? nil : Blob(data) }
    }

    @Test func fetchesEachImageOnce() async throws {
        api.setMediaImage(key("m1"), .success(Data([1, 2, 3])))
        api.setMediaImage(key("m1", size: .large, page: 2), .success(Data([4, 5])))
        let cache = makeCache()
        #expect(cache.cached(key("m1")) == nil)
        let first = try await cache.image(for: key("m1"), api: api).get()
        let again = try await cache.image(for: key("m1"), api: api).get()
        #expect(first === again && first.data == Data([1, 2, 3]))
        let page = try await cache.image(for: key("m1", size: .large, page: 2), api: api).get()
        #expect(page.data == Data([4, 5]))
        #expect(api.mediaCalls == [key("m1"), key("m1", size: .large, page: 2)])
    }

    @Test func concurrentRequestsShareOneFetch() async throws {
        api.setMediaImage(key("m1"), .success(Data([1])))
        let cache = makeCache()
        async let a = cache.image(for: key("m1"), api: api)
        async let b = cache.image(for: key("m1"), api: api)
        let (first, second) = await (a, b)
        #expect(try first.get() === second.get())
        #expect(api.mediaCalls.count == 1)
    }

    @Test func remembersMissingImagesButRetriesDroppedConnections() async throws {
        api.setMediaImage(key("m1", size: .large, page: 4), .failure(.notFound(code: "preview_not_found")))
        api.setMediaImage(key("m2"), .failure(.transport(.networkConnectionLost)))
        api.setMediaImage(key("m3"), .success(Data([0xFF])))
        let cache = makeCache()
        for _ in 0..<2 {
            #expect(await cache.image(for: key("m1", size: .large, page: 4), api: api).failure == (.notFound(code: "preview_not_found")))
            #expect(await cache.image(for: key("m2"), api: api).failure == (.transport(.networkConnectionLost)))
            #expect(await cache.image(for: key("m3"), api: api).failure == (.decoding("Not an image")))
        }
        #expect(api.mediaCalls.filter { $0.mediaID == "m1" }.count == 1)
        #expect(api.mediaCalls.filter { $0.mediaID == "m2" }.count == 2)
        #expect(api.mediaCalls.filter { $0.mediaID == "m3" }.count == 1)
    }
}
