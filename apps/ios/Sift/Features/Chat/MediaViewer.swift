import AVKit
import SwiftUI
import UIKit
import SiftCore

/// The files of one reply, full screen: swipe between them, pinch or double-tap to zoom, tap to
/// hide the controls. PDFs step through the pages the server keeps large copies of, and videos
/// from the photo library through their key frames. A photo or video from the owner's library
/// opens from this iPhone's own library when it has it (full size; the video itself).
struct MediaViewer: View {
    let conversationID: String
    let messageID: String
    let media: [MediaItem]
    let api: any SiftAPI
    @State private var selection: String
    @State private var showsChrome = true
    @Environment(\.dismiss) private var dismiss

    init(conversationID: String, messageID: String, media: [MediaItem], initialID: String, api: any SiftAPI) {
        self.conversationID = conversationID
        self.messageID = messageID
        self.media = media
        self.api = api
        _selection = State(initialValue: initialID)
    }

    var body: some View {
        TabView(selection: $selection) {
            ForEach(media) { item in
                MediaPage(
                    conversationID: conversationID, messageID: messageID, item: item, api: api,
                    showsChrome: showsChrome, onTap: { withAnimation(.easeInOut(duration: 0.2)) { showsChrome.toggle() } })
                    .tag(item.id)
            }
        }
        .tabViewStyle(.page(indexDisplayMode: .never))
        .background(Color.black)
        .ignoresSafeArea()
        .overlay(alignment: .top) {
            if showsChrome { topBar.transition(.opacity) }
        }
        .statusBarHidden(!showsChrome)
        .preferredColorScheme(.dark)
    }

    private var topBar: some View {
        HStack {
            Button {
                dismiss()
            } label: {
                Image(systemName: "xmark")
                    .font(.body.weight(.semibold))
                    .frame(width: 44, height: 44)
            }
            .accessibilityLabel("Close")
            Spacer()
            if media.count > 1, let index = media.firstIndex(where: { $0.id == selection }) {
                Text("\(index + 1) of \(media.count)")
                    .font(.subheadline.monospacedDigit())
            }
            Spacer()
            Color.clear.frame(width: 44, height: 44)
        }
        .foregroundStyle(.white)
        .padding(.horizontal, 8)
        .background(.black.opacity(0.35))
    }
}

/// One file: its large image (the preview stands in while it loads), or an icon when there is
/// none, with who sent it, when and where underneath.
private struct MediaPage: View {
    let conversationID: String
    let messageID: String
    let item: MediaItem
    let api: any SiftAPI
    let showsChrome: Bool
    let onTap: @MainActor () -> Void
    @State private var page = 1
    @State private var outcome: MediaImageCache<UIImage>.Outcome?
    /// The photo library's own copy (`PhotoLibraryCopy`): its state, the full-size photo, and a
    /// video being played.
    @State private var library: LibraryState = .idle
    @State private var fullImage: UIImage?
    @State private var player: AVPlayer?

    private enum LibraryState: Equatable {
        case idle, loading, missing, denied
    }

    private var key: MediaImageKey {
        MediaImageKey(conversationID: conversationID, messageID: messageID, mediaID: item.id, size: .large, page: page)
    }

    private var previewKey: MediaImageKey {
        MediaImageKey(conversationID: conversationID, messageID: messageID, mediaID: item.id, size: .small)
    }

    var body: some View {
        ZStack {
            Color.black
            content
        }
        .overlay {
            if item.inPhotoLibrary, item.kind == .video { playButton }
        }
        .overlay(alignment: .bottom) {
            if showsChrome { details.transition(.opacity) }
        }
        .task(id: key) { await load() }
        .task(id: item.id) { await openFromLibraryIfAllowed() }
        .fullScreenCover(isPresented: Binding(get: { player != nil }, set: { if !$0 { stopPlaying() } })) {
            if let player {
                VideoPlayer(player: player)
                    .ignoresSafeArea()
                    .overlay(alignment: .topLeading) {
                        Button {
                            stopPlaying()
                        } label: {
                            Image(systemName: "xmark")
                                .font(.body.weight(.semibold))
                                .foregroundStyle(.white)
                                .frame(width: 44, height: 44)
                        }
                        .accessibilityLabel("Close video")
                        .padding(.leading, 8)
                    }
                    .onAppear { player.play() }
            }
        }
    }

    @ViewBuilder private var content: some View {
        if let fullImage, page == 1 {
            ZoomableImage(image: fullImage, onSingleTap: onTap)
                .id("library-\(item.id)")
        } else if !item.preview {
            MediaIconTile(item: item, large: true)
                .foregroundStyle(.white)
                .contentShape(.rect)
                .onTapGesture(perform: onTap)
        } else {
            switch outcome ?? MediaImages.cache.cached(key) {
            case .success(let image)?:
                ZoomableImage(image: image, onSingleTap: onTap)
                    .id(key) // a new page starts unzoomed
            case .failure(let error)?:
                failure(error)
                    .contentShape(.rect)
                    .onTapGesture(perform: onTap)
            case nil:
                ZStack {
                    if case .success(let preview)? = MediaImages.cache.cached(previewKey), page == 1 {
                        Image(uiImage: preview)
                            .resizable()
                            .scaledToFit()
                    }
                    ProgressView()
                        .tint(.white)
                }
                .contentShape(.rect)
                .onTapGesture(perform: onTap)
            }
        }
    }

    @ViewBuilder private func failure(_ error: APIError) -> some View {
        switch error {
        case .notFound(code: "preview_not_found") where page > 1:
            unavailable("This page isn't available", systemImage: "doc.questionmark")
        case .notFound(code: "preview_not_found"), .decoding:
            VStack(spacing: 8) {
                MediaIconTile(item: item, large: true)
                Text("No preview for this file.")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
            .foregroundStyle(.white)
        case .notFound:
            unavailable("This file is no longer kept", systemImage: "photo.badge.exclamationmark")
        default:
            ContentUnavailableView {
                Label("Can't Load This File", systemImage: "wifi.exclamationmark")
            } description: {
                Text(error.userMessage)
            } actions: {
                Button("Try Again") {
                    outcome = nil
                    Task { await load() }
                }
            }
        }
    }

    private func unavailable(_ title: LocalizedStringKey, systemImage: String) -> some View {
        ContentUnavailableView(title, systemImage: systemImage)
    }

    /// Sender, date, where it was sent and its caption; page controls for a PDF; sharing.
    private var details: some View {
        VStack(alignment: .leading, spacing: 6) {
            if item.viewablePages > 1 {
                pageStepper
            }
            HStack(alignment: .bottom, spacing: 12) {
                VStack(alignment: .leading, spacing: 3) {
                    let byline = [item.sender, item.date?.formatted(date: .abbreviated, time: .shortened)]
                        .compactMap { $0?.isEmpty == false ? $0 : nil }
                    if !byline.isEmpty {
                        Text(verbatim: byline.joined(separator: " · "))
                            .font(.subheadline.weight(.semibold))
                    }
                    if let title = item.title, !title.isEmpty {
                        Label {
                            Text(verbatim: title).lineLimit(1)
                        } icon: {
                            Image(systemName: originSymbol)
                        }
                        .font(.caption)
                        .foregroundStyle(.white.opacity(0.75))
                    }
                    if let place = item.place, !place.isEmpty {
                        Label {
                            Text(verbatim: place).lineLimit(1)
                        } icon: {
                            Image(systemName: "mappin.and.ellipse")
                        }
                        .font(.caption)
                        .foregroundStyle(.white.opacity(0.75))
                    }
                    if item.inPhotoLibrary { libraryStatus }
                    if item.kind != .image, let name = item.name, !name.isEmpty {
                        Text(verbatim: name)
                            .font(.caption)
                            .foregroundStyle(.white.opacity(0.75))
                            .lineLimit(1)
                            .truncationMode(.middle)
                    }
                    if let caption = item.caption, !caption.isEmpty {
                        Text(verbatim: caption)
                            .font(.callout)
                            .lineLimit(4)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                if let image = fullImage ?? shownImage {
                    ShareLink(
                        item: Image(uiImage: image),
                        preview: SharePreview(item.name ?? item.kind.label, image: Image(uiImage: image))
                    ) {
                        Image(systemName: "square.and.arrow.up")
                            .font(.body.weight(.semibold))
                            .frame(width: 44, height: 44)
                    }
                    .accessibilityLabel("Share")
                }
            }
        }
        .foregroundStyle(.white)
        .padding(.horizontal)
        .padding(.top, 12)
        .padding(.bottom, 12)
        .background(.black.opacity(0.45))
    }

    private var originSymbol: String {
        switch item.origin {
        case .email: "envelope"
        case .photos: "photo.on.rectangle"
        default: "bubble.left"
        }
    }

    /// The image on screen, for sharing: the library's full-size copy once it is loaded.
    private var shownImage: UIImage? {
        if case .success(let image)? = outcome ?? MediaImages.cache.cached(key) { return image }
        return nil
    }

    /// For a library photo: a button to open it at full size (asking for access the first
    /// time), or why it can't be.
    @ViewBuilder private var libraryStatus: some View {
        switch library {
        case .loading:
            HStack(spacing: 6) {
                ProgressView().tint(.white).controlSize(.small)
                Text(item.kind == .video ? "Opening the video from Photos…" : "Loading full size from Photos…")
            }
            .font(.caption)
        case .missing:
            Text("Not in this iPhone's photo library: showing SIFT's copy.")
                .font(.caption)
                .foregroundStyle(.white.opacity(0.75))
        case .denied:
            HStack(spacing: 8) {
                Text("SIFT can't read your photo library.")
                Button("Settings") {
                    if let url = URL(string: UIApplication.openSettingsURLString) {
                        UIApplication.shared.open(url)
                    }
                }
            }
            .font(.caption)
        case .idle:
            if item.kind == .image, fullImage == nil {
                Button {
                    Task { await openFromLibrary() }
                } label: {
                    Label("Full Size from Photos", systemImage: "arrow.up.left.and.arrow.down.right")
                }
                .font(.caption.weight(.semibold))
            }
        }
    }

    private var playButton: some View {
        Button {
            Task { await openFromLibrary() }
        } label: {
            Image(systemName: "play.circle.fill")
                .font(.system(size: 64))
                .symbolRenderingMode(.palette)
                .foregroundStyle(.white, .black.opacity(0.45))
        }
        .disabled(library == .loading)
        .accessibilityLabel("Play video")
    }

    private var pageStepper: some View {
        HStack(spacing: 16) {
            Button {
                page -= 1
            } label: {
                Image(systemName: "chevron.left").frame(width: 44, height: 32)
            }
            .disabled(page <= 1)
            .accessibilityLabel(item.isKeyFrames ? "Previous key frame" : "Previous page")
            VStack(spacing: 0) {
                Text(item.isKeyFrames ? "Key frame \(page) of \(item.viewablePages)" : "Page \(page) of \(item.viewablePages)")
                    .font(.subheadline.monospacedDigit())
                if !item.isKeyFrames, let pages = item.pages, pages > item.viewablePages {
                    Text("First \(item.viewablePages) of \(pages) pages")
                        .font(.caption2)
                        .foregroundStyle(.white.opacity(0.7))
                }
            }
            Button {
                page += 1
            } label: {
                Image(systemName: "chevron.right").frame(width: 44, height: 32)
            }
            .disabled(page >= item.viewablePages)
            .accessibilityLabel(item.isKeyFrames ? "Next key frame" : "Next page")
        }
        .frame(maxWidth: .infinity)
    }

    /// A library photo opens at full size on its own once SIFT may read the library; until the
    /// owner allows it, a button asks.
    private func openFromLibraryIfAllowed() async {
        guard item.inPhotoLibrary, item.kind == .image, fullImage == nil,
              PhotoLibraryCopy.access == .allowed
        else { return }
        await openFromLibrary()
    }

    private func openFromLibrary() async {
        guard let cloudID = item.cloudID, library != .loading else { return }
        var access = PhotoLibraryCopy.access
        if access == .notAsked { access = await PhotoLibraryCopy.requestAccess() }
        guard access == .allowed else {
            library = .denied
            return
        }
        library = .loading
        guard let localID = PhotoLibraryCopy.localID(cloudID: cloudID) else {
            library = .missing
            return
        }
        if item.kind == .video {
            guard let video = await PhotoLibraryCopy.video(localID: localID) else {
                library = .missing
                return
            }
            library = .idle
            player = AVPlayer(playerItem: AVPlayerItem(asset: video))
        } else {
            let image = await PhotoLibraryCopy.image(localID: localID)
            library = image == nil ? .missing : .idle
            fullImage = image
        }
    }

    private func stopPlaying() {
        player?.pause()
        player = nil
    }

    private func load() async {
        guard item.preview else { return }
        let key = self.key
        outcome = MediaImages.cache.cached(key)
        guard outcome == nil else { return }
        let result = await MediaImages.cache.image(for: key, api: api)
        if key == self.key { outcome = result } // the page may have changed meanwhile
    }
}

/// A UIScrollView for pinch and double-tap zoom: SwiftUI's own gestures fight the page swipe
/// and don't pan a zoomed image naturally.
private struct ZoomableImage: UIViewRepresentable {
    let image: UIImage
    let onSingleTap: @MainActor () -> Void

    func makeUIView(context: Context) -> ZoomingScrollView {
        let view = ZoomingScrollView()
        view.image = image
        view.onSingleTap = onSingleTap
        return view
    }

    func updateUIView(_ view: ZoomingScrollView, context: Context) {
        view.onSingleTap = onSingleTap
        if view.image !== image { view.image = image }
    }
}

private final class ZoomingScrollView: UIScrollView, UIScrollViewDelegate {
    private let imageView = UIImageView()
    private var fittedForSize: CGSize = .zero
    var onSingleTap: (@MainActor () -> Void)?

    var image: UIImage? {
        get { imageView.image }
        set {
            imageView.image = newValue
            setZoomScale(1, animated: false)
            fittedForSize = .zero
            setNeedsLayout()
        }
    }

    override init(frame: CGRect) {
        super.init(frame: frame)
        delegate = self
        minimumZoomScale = 1
        maximumZoomScale = 5
        bouncesZoom = true
        showsHorizontalScrollIndicator = false
        showsVerticalScrollIndicator = false
        contentInsetAdjustmentBehavior = .never
        decelerationRate = .fast
        backgroundColor = .clear
        imageView.contentMode = .scaleAspectFit
        addSubview(imageView)

        let doubleTap = UITapGestureRecognizer(target: self, action: #selector(doubleTapped(_:)))
        doubleTap.numberOfTapsRequired = 2
        addGestureRecognizer(doubleTap)
        let singleTap = UITapGestureRecognizer(target: self, action: #selector(singleTapped))
        singleTap.require(toFail: doubleTap)
        addGestureRecognizer(singleTap)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) is not used")
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        // Fit the image to the screen once per size; while zoomed, UIScrollView owns the frame.
        if bounds.size != fittedForSize, zoomScale == 1, let image = imageView.image, bounds.width > 0, bounds.height > 0 {
            fittedForSize = bounds.size
            let scale = min(bounds.width / image.size.width, bounds.height / image.size.height)
            let fitted = CGSize(width: image.size.width * scale, height: image.size.height * scale)
            imageView.frame = CGRect(origin: .zero, size: fitted)
            contentSize = fitted
        }
        centerImage()
    }

    func viewForZooming(in scrollView: UIScrollView) -> UIView? { imageView }

    func scrollViewDidZoom(_ scrollView: UIScrollView) {
        centerImage()
    }

    /// Insets that keep an image smaller than the screen in its middle.
    private func centerImage() {
        let horizontal = max((bounds.width - contentSize.width) / 2, 0)
        let vertical = max((bounds.height - contentSize.height) / 2, 0)
        let inset = UIEdgeInsets(top: vertical, left: horizontal, bottom: vertical, right: horizontal)
        if contentInset != inset { contentInset = inset }
    }

    @objc private func doubleTapped(_ recognizer: UITapGestureRecognizer) {
        if zoomScale > minimumZoomScale {
            setZoomScale(minimumZoomScale, animated: true)
            return
        }
        let point = recognizer.location(in: imageView)
        let scale = min(maximumZoomScale, 2.5)
        let size = CGSize(width: bounds.width / scale, height: bounds.height / scale)
        zoom(to: CGRect(x: point.x - size.width / 2, y: point.y - size.height / 2, width: size.width, height: size.height), animated: true)
    }

    @objc private func singleTapped() {
        onSingleTap?()
    }
}
