import AVFoundation
import Photos
import UIKit

/// This iPhone's own copy of a photo or video from the owner's library that a reply showed. The
/// server keeps only a 1600 px copy (and key frames of a video); the original stays in iCloud
/// Photos, and the item's cloud id (`MediaItem.cloudID`) finds it in this phone's library.
/// iCloud downloads it when the phone keeps only an optimized copy.
///
/// Nothing leaves the phone: the image or video is read from the library and shown here.
@MainActor
enum PhotoLibraryCopy {
    enum Access: Equatable {
        case allowed, notAsked, denied
    }

    /// Reading the library needs read-and-write access (`addOnly` can't read). Limited access
    /// works for the photos the owner picked.
    static var access: Access {
        access(PHPhotoLibrary.authorizationStatus(for: .readWrite))
    }

    static func requestAccess() async -> Access {
        access(await PHPhotoLibrary.requestAuthorization(for: .readWrite))
    }

    private static func access(_ status: PHAuthorizationStatus) -> Access {
        switch status {
        case .authorized, .limited: .allowed
        case .notDetermined: .notAsked
        default: .denied
        }
    }

    /// The library's local id for a cloud id; nil when this phone's library doesn't have it
    /// (another Apple ID, not synced yet, deleted, or outside a limited selection).
    static func localID(cloudID: String) -> String? {
        let cloud = PHCloudIdentifier(stringValue: cloudID)
        let mappings = PHPhotoLibrary.shared().localIdentifierMappings(for: [cloud])
        guard case .success(let local)? = mappings[cloud],
              PHAsset.fetchAssets(withLocalIdentifiers: [local], options: nil).firstObject != nil
        else { return nil }
        return local
    }

    /// The photo at up to `maxPixels` on its long side: plenty to zoom into, without decoding
    /// a 48 MP original into memory.
    static func image(localID: String, maxPixels: CGFloat = 4096) async -> UIImage? {
        guard let asset = PHAsset.fetchAssets(withLocalIdentifiers: [localID], options: nil).firstObject else {
            return nil
        }
        let options = PHImageRequestOptions()
        options.deliveryMode = .highQualityFormat // one callback, the final image
        options.resizeMode = .exact
        options.isNetworkAccessAllowed = true
        let long = CGFloat(max(asset.pixelWidth, asset.pixelHeight))
        let scale = long > maxPixels ? maxPixels / long : 1
        let size = CGSize(width: CGFloat(asset.pixelWidth) * scale, height: CGFloat(asset.pixelHeight) * scale)
        // PhotoKit answers on its own queue: the callbacks are @Sendable, not main-actor code.
        let found: UncheckedBox<UIImage?> = await withCheckedContinuation { continuation in
            PHImageManager.default().requestImage(
                for: asset, targetSize: size, contentMode: .aspectFit, options: options
            ) { @Sendable image, _ in
                continuation.resume(returning: UncheckedBox(value: image))
            }
        }
        return found.value
    }

    /// The video, ready to play (streamed from iCloud when the phone has no local copy).
    static func video(localID: String) async -> AVAsset? {
        guard let asset = PHAsset.fetchAssets(withLocalIdentifiers: [localID], options: nil).firstObject else {
            return nil
        }
        let options = PHVideoRequestOptions()
        options.deliveryMode = .automatic
        options.isNetworkAccessAllowed = true
        let found: UncheckedBox<AVAsset?> = await withCheckedContinuation { continuation in
            PHImageManager.default().requestAVAsset(forVideo: asset, options: options) { @Sendable video, _, _ in
                continuation.resume(returning: UncheckedBox(value: video))
            }
        }
        return found.value
    }
}

/// Carries a PhotoKit result across the callback's queue; it is used on one actor at a time.
private struct UncheckedBox<Value>: @unchecked Sendable {
    let value: Value
}
