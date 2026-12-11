import SwiftUI
import UIKit
import SiftCore

/// The images of shown files, for the whole app: memory only, so nothing the owner was shown
/// stays on the phone after the app quits.
enum MediaImages {
    @MainActor static let cache = MediaImageCache<UIImage> { data in
        guard let image = UIImage(data: data) else { return nil } // WebP decodes natively from iOS 14
        // Decoded here, off the main thread, rather than on the first frame that draws it.
        return await image.byPreparingForDisplay() ?? image
    }
}

/// "5 photos" and a grid of previews under a reply: the files the agent chose to show. Tapping
/// one opens them all full screen.
struct MediaGrid: View {
    let conversationID: String
    let messageID: String
    let media: [MediaItem]
    let api: any SiftAPI
    @State private var opened: MediaItem?

    private let columns = Array(repeating: GridItem(.flexible(), spacing: 4), count: 3)

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Label(media.summary, systemImage: "photo.on.rectangle")
                .font(.caption)
                .foregroundStyle(.secondary)
            LazyVGrid(columns: columns, spacing: 4) {
                ForEach(media) { item in
                    Button {
                        opened = item
                    } label: {
                        MediaThumbnail(item: item, key: key(item), api: api)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(item.accessibilityName)
                    .accessibilityHint("Opens it full screen")
                }
            }
            .frame(maxWidth: 360)
        }
        .fullScreenCover(item: $opened) { item in
            MediaViewer(
                conversationID: conversationID, messageID: messageID, media: media, initialID: item.id, api: api)
        }
    }

    private func key(_ item: MediaItem) -> MediaImageKey {
        MediaImageKey(conversationID: conversationID, messageID: messageID, mediaID: item.id, size: .small)
    }
}

/// One square preview: the image cropped to fill, or an icon with the file's kind and name when
/// there is no image (or it couldn't be loaded).
private struct MediaThumbnail: View {
    let item: MediaItem
    let key: MediaImageKey
    let api: any SiftAPI
    @State private var outcome: MediaImageCache<UIImage>.Outcome?

    var body: some View {
        Color(uiColor: .secondarySystemBackground)
            .aspectRatio(1, contentMode: .fit)
            .overlay { content }
            .clipShape(.rect(cornerRadius: 8))
            .contentShape(.rect)
            .task(id: key) { await load() }
    }

    @ViewBuilder private var content: some View {
        if !item.preview {
            MediaIconTile(item: item)
        } else {
            // The cache answers synchronously for an image already fetched: no spinner flash
            // when a row scrolls back into view.
            switch outcome ?? MediaImages.cache.cached(key) {
            case .success(let image)?:
                Image(uiImage: image)
                    .resizable()
                    .scaledToFill()
                    .overlay(alignment: .bottomLeading) {
                        if item.kind == .video {
                            HStack(spacing: 3) {
                                Image(systemName: "video.fill")
                                if let length = item.durationLabel {
                                    Text(verbatim: length).monospacedDigit()
                                }
                            }
                            .font(.caption2.weight(.semibold))
                            .foregroundStyle(.white)
                            .shadow(radius: 2)
                            .padding(6)
                        }
                    }
            case .failure?:
                MediaIconTile(item: item)
            case nil:
                ProgressView()
            }
        }
    }

    private func load() async {
        guard item.preview, outcome == nil else { return }
        outcome = await MediaImages.cache.image(for: key, api: api)
    }
}

/// A file without an image: its kind's symbol and its name.
struct MediaIconTile: View {
    let item: MediaItem
    var large = false

    var body: some View {
        VStack(spacing: large ? 12 : 4) {
            Image(systemName: item.kind.symbolName)
                .font(large ? .system(size: 56) : .title2)
                .foregroundStyle(.secondary)
            Text(verbatim: item.name ?? item.kind.label)
                .font(large ? .headline : .caption2)
                .multilineTextAlignment(.center)
                .lineLimit(large ? 4 : 2)
                .truncationMode(.middle)
        }
        .padding(large ? 24 : 6)
    }
}

extension MediaKind {
    var symbolName: String {
        switch self {
        case .image: "photo"
        case .video: "video"
        case .audio: "waveform"
        case .pdf: "doc.richtext"
        case .document: "doc.text"
        case .other, .unknown: "doc"
        }
    }

    var label: String {
        switch self {
        case .image: "Photo"
        case .video: "Video"
        case .audio: "Audio"
        case .pdf: "PDF"
        case .document: "Document"
        case .other, .unknown: "File"
        }
    }
}

extension MediaItem {
    /// "Photo from Mom", "PDF: lease.pdf".
    var accessibilityName: String {
        if let name, kind != .image { return "\(kind.label): \(name)" }
        if let sender, !sender.isEmpty { return "\(kind.label) from \(sender)" }
        return kind.label
    }
}
