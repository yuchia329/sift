// photokit-helper: the Mac side of `make collect-photos` that needs Apple's frameworks.
//
// It reads JSON commands on stdin, one per line, and answers each with JSON lines on stdout
// (`list` streams one line per item, then {"done": true}). Errors are answered, never thrown:
// {"error": "..."}. Error messages never contain file names, places or text from a photo.
//
// Commands:
//   {"cmd": "auth", "request": true}             Photos access (asks once when undecided)
//   {"cmd": "list"}                              items of the library: no Hidden, no Recently
//                                                Deleted, no shared albums from other people,
//                                                the key photo of a burst only
//   {"cmd": "cloud_ids", "ids": [...]}           local id -> cloud id (same photo on the iPhone)
//   {"cmd": "render", "id", "out", "size"}       a JPEG at most `size` px, fetched from iCloud
//                                                at that size when the original is not on disk
//   {"cmd": "video", "id", "dir", "frames"}      a medium-quality copy, read in place: key
//                                                frames (JPEG, 1600 px) and 16 kHz mono audio
//   {"cmd": "frames", "file", "dir", "frames"}   the same from a video file (for tests)
//   {"cmd": "ocr", "path"}                       text in an image (Vision, on this Mac)
//   {"cmd": "original", "id", "dir"}             the original file, downloaded from iCloud
//
// Nothing here talks to the network except Photos fetching from iCloud. No LLM.

import AppKit
import AVFoundation
import Foundation
import ImageIO
import Photos
import UniformTypeIdentifiers
import Vision

// MARK: - output

let outputLock = NSLock()

func emit(_ object: [String: Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: object, options: []) else {
        return
    }
    outputLock.lock()
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([0x0A]))
    outputLock.unlock()
}

struct HelperError: Error {
    let message: String
    init(_ message: String) { self.message = message }
}

/// Runs async work from the worker thread and waits for it.
func blocking<T>(_ body: @escaping () async throws -> T) throws -> T {
    let semaphore = DispatchSemaphore(value: 0)
    var result: Result<T, Error>!
    Task.detached {
        do { result = .success(try await body()) } catch { result = .failure(error) }
        semaphore.signal()
    }
    semaphore.wait()
    return try result.get()
}

func ms(_ date: Date?) -> Any {
    guard let date else { return NSNull() }
    return Int64((date.timeIntervalSince1970 * 1000).rounded())
}

// MARK: - Photos access

func authStatus(request: Bool) -> String {
    var status = PHPhotoLibrary.authorizationStatus(for: .readWrite)
    if status == .notDetermined && request {
        let semaphore = DispatchSemaphore(value: 0)
        PHPhotoLibrary.requestAuthorization(for: .readWrite) { granted in
            status = granted
            semaphore.signal()
        }
        semaphore.wait()
    }
    switch status {
    case .authorized: return "authorized"
    case .limited: return "limited"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "not_determined"
    @unknown default: return "unknown"
    }
}

func asset(_ id: String) throws -> PHAsset {
    let found = PHAsset.fetchAssets(withLocalIdentifiers: [id], options: nil)
    guard let asset = found.firstObject else { throw HelperError("no such item") }
    return asset
}

func describe(_ asset: PHAsset) -> [String: Any] {
    var subtypes: [String] = []
    let s = asset.mediaSubtypes
    if s.contains(.photoScreenshot) { subtypes.append("screenshot") }
    if s.contains(.photoLive) { subtypes.append("live") }
    if s.contains(.photoPanorama) { subtypes.append("panorama") }
    if s.contains(.photoHDR) { subtypes.append("hdr") }
    if s.contains(.photoDepthEffect) { subtypes.append("portrait") }
    if s.contains(.videoScreenRecording) { subtypes.append("screen_recording") }
    if s.contains(.videoHighFrameRate) { subtypes.append("slomo") }
    if s.contains(.videoTimelapse) { subtypes.append("timelapse") }
    let kind: String
    switch asset.mediaType {
    case .image: kind = "image"
    case .video: kind = "video"
    case .audio: kind = "audio"
    default: kind = "other"
    }
    let id = asset.localIdentifier
    return [
        "id": id,
        "uuid": String(id.split(separator: "/").first ?? Substring(id)),
        "kind": kind,
        "subtypes": subtypes,
        "created": ms(asset.creationDate),
        "modified": ms(asset.modificationDate),
        "width": asset.pixelWidth,
        "height": asset.pixelHeight,
        "duration": asset.duration,
        "favorite": asset.isFavorite,
        "burst": asset.representsBurst,
    ]
}

func list() -> Int {
    let options = PHFetchOptions()
    options.includeHiddenAssets = false
    options.includeAllBurstAssets = false
    options.includeAssetSourceTypes = [.typeUserLibrary]
    options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: false)]
    let found = PHAsset.fetchAssets(with: options)
    found.enumerateObjects { asset, _, _ in
        emit(["item": describe(asset)])
    }
    return found.count
}

func cloudIds(_ ids: [String]) -> [String: Any] {
    var out: [String: Any] = [:]
    let mappings = PHPhotoLibrary.shared().cloudIdentifierMappings(forLocalIdentifiers: ids)
    for id in ids {
        if case .success(let cloud)? = mappings[id] {
            out[id] = cloud.stringValue
        } else {
            out[id] = NSNull()
        }
    }
    return out
}

// MARK: - images

func fitted(width: Int, height: Int, longest: Int) -> CGSize {
    let w = max(width, 1), h = max(height, 1)
    let scale = min(1.0, Double(longest) / Double(max(w, h)))
    return CGSize(width: max(1, (Double(w) * scale).rounded()), height: max(1, (Double(h) * scale).rounded()))
}

func fileSize(_ url: URL) -> Int {
    let attributes = try? FileManager.default.attributesOfItem(atPath: url.path)
    return (attributes?[.size] as? NSNumber)?.intValue ?? 0
}

func writeJPEG(_ image: CGImage, to url: URL, quality: Double = 0.85) throws -> Int {
    guard let destination = CGImageDestinationCreateWithURL(
        url as CFURL, UTType.jpeg.identifier as CFString, 1, nil)
    else { throw HelperError("cannot write a JPEG") }
    CGImageDestinationAddImage(
        destination, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
    guard CGImageDestinationFinalize(destination) else { throw HelperError("cannot write a JPEG") }
    return fileSize(url)
}

/// What Photos said about a request, for an error message: flags and info keys only.
func describe(_ info: [AnyHashable: Any]?) -> String {
    guard let info else { return "no info" }
    var parts: [String] = []
    if (info[PHImageResultIsInCloudKey] as? Bool) == true { parts.append("in iCloud") }
    if (info[PHImageResultIsDegradedKey] as? Bool) == true { parts.append("degraded") }
    let keys = info.keys.map { "\($0)" }.sorted().joined(separator: ",")
    parts.append("keys: \(keys.isEmpty ? "none" : keys)")
    return parts.joined(separator: "; ")
}

/// The image Photos renders at about `target` (fetched from iCloud at that size when the
/// original is not on this Mac). nil, with the reason, when Photos gives nothing.
func renderedImage(_ item: PHAsset, target: CGSize) throws -> (CGImage?, Bool, String) {
    let options = PHImageRequestOptions()
    options.deliveryMode = .highQualityFormat
    options.resizeMode = .exact
    options.isNetworkAccessAllowed = true
    options.isSynchronous = false
    options.version = .current
    let semaphore = DispatchSemaphore(value: 0)
    let lock = NSLock()
    var image: NSImage?
    var info: [AnyHashable: Any]?
    var finished = false
    let request = PHImageManager.default().requestImage(
        for: item, targetSize: target, contentMode: .aspectFit, options: options
    ) { result, details in
        lock.lock()
        defer { lock.unlock() }
        // A degraded placeholder may come first; wait for the final answer.
        if finished || ((details?[PHImageResultIsDegradedKey] as? Bool) == true && details?[PHImageErrorKey] == nil) {
            return
        }
        finished = true
        image = result
        info = details
        semaphore.signal()
    }
    if semaphore.wait(timeout: .now() + 300) == .timedOut {
        PHImageManager.default().cancelImageRequest(request)
        throw HelperError("timed out fetching the image")
    }
    lock.lock()
    defer { lock.unlock() }
    let inCloud = (info?[PHImageResultIsInCloudKey] as? Bool) ?? false
    if let error = info?[PHImageErrorKey] as? NSError {
        return (nil, inCloud, "Photos could not give the image (\(error.domain) \(error.code))")
    }
    if (info?[PHImageCancelledKey] as? Bool) == true {
        return (nil, inCloud, "cancelled")
    }
    guard let image else { return (nil, inCloud, "no image (\(describe(info)))") }
    guard let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        return (nil, inCloud, "an image Core Graphics cannot read (\(describe(info)))")
    }
    return (cg, inCloud, "")
}

/// The full image data from Photos (downloaded from iCloud when needed), shrunk here to at
/// most `size` px with its orientation applied. Used when Photos renders nothing.
func imageFromData(_ item: PHAsset, size: Int) throws -> (CGImage, Bool) {
    let options = PHImageRequestOptions()
    options.deliveryMode = .highQualityFormat
    options.isNetworkAccessAllowed = true
    options.isSynchronous = false
    options.version = .current
    let semaphore = DispatchSemaphore(value: 0)
    var data: Data?
    var info: [AnyHashable: Any]?
    let request = PHImageManager.default().requestImageDataAndOrientation(for: item, options: options) {
        bytes, _, _, details in
        data = bytes
        info = details
        semaphore.signal()
    }
    if semaphore.wait(timeout: .now() + 600) == .timedOut {
        PHImageManager.default().cancelImageRequest(request)
        throw HelperError("timed out fetching the image data")
    }
    if let error = info?[PHImageErrorKey] as? NSError {
        throw HelperError("Photos could not give the image data (\(error.domain) \(error.code))")
    }
    guard let data, let source = CGImageSourceCreateWithData(data as CFData, nil) else {
        throw HelperError("no image data (\(describe(info)))")
    }
    let thumbnail: [CFString: Any] = [
        kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true,
        kCGImageSourceThumbnailMaxPixelSize: size,
        kCGImageSourceShouldCacheImmediately: true,
    ]
    guard let cg = CGImageSourceCreateThumbnailAtIndex(source, 0, thumbnail as CFDictionary) else {
        throw HelperError("image data Core Graphics cannot read")
    }
    return (cg, (info?[PHImageResultIsInCloudKey] as? Bool) ?? false)
}

func render(id: String, out: String, size: Int) throws -> [String: Any] {
    let item = try asset(id)
    let target = fitted(width: item.pixelWidth, height: item.pixelHeight, longest: size)
    let started = Date()
    var (image, inCloud, reason) = try renderedImage(item, target: target)
    var via = "rendered"
    if image == nil {
        do {
            let (cg, cloud) = try imageFromData(item, size: size)
            image = cg
            inCloud = inCloud || cloud
            via = "data"
        } catch let error as HelperError {
            throw HelperError("\(reason); then \(error.message)")
        }
    }
    guard let cg = image else { throw HelperError(reason) }
    let bytes = try writeJPEG(cg, to: URL(fileURLWithPath: out))
    return [
        "ok": true, "width": cg.width, "height": cg.height, "bytes": bytes,
        "ms": Int(Date().timeIntervalSince(started) * 1000), "in_cloud": inCloud, "via": via,
    ]
}

// MARK: - video

/// A small grey thumbnail as numbers 0...1, to tell scenes apart.
func luma(_ image: CGImage, side: Int = 16) -> [Float] {
    var pixels = [UInt8](repeating: 0, count: side * side)
    let drawn: Bool = pixels.withUnsafeMutableBytes { buffer in
        guard let context = CGContext(
            data: buffer.baseAddress, width: side, height: side, bitsPerComponent: 8,
            bytesPerRow: side, space: CGColorSpaceCreateDeviceGray(),
            bitmapInfo: CGImageAlphaInfo.none.rawValue)
        else { return false }
        context.interpolationQuality = .low
        context.draw(image, in: CGRect(x: 0, y: 0, width: side, height: side))
        return true
    }
    return drawn ? pixels.map { Float($0) / 255 } : []
}

/// How many frames a video of this length gets: about one per 8 s, 1 to `most`.
func frameCount(_ duration: Double, most: Int) -> Int {
    return max(1, min(most, Int((duration / 8).rounded(.up))))
}

/// Chooses the frame times: the opening, then the biggest scene changes, then the middle of
/// the widest gaps, so a long take still gets spread-out frames.
func chooseTimes(samples: [(Double, [Float])], duration: Double, count: Int) -> [Double] {
    let opening = min(1.0, duration * 0.1)
    var picks: [Double] = [opening]
    guard count > 1, duration > 0 else { return picks }
    var changes: [(Double, Float)] = []
    for i in 1..<max(samples.count, 1) where i < samples.count {
        let a = samples[i - 1].1, b = samples[i].1
        guard a.count == b.count, !a.isEmpty else { continue }
        var sum: Float = 0
        for j in 0..<a.count { sum += abs(a[j] - b[j]) }
        changes.append((samples[i].0, sum / Float(a.count)))
    }
    let sorted = changes.map { $0.1 }.sorted()
    let median = sorted.isEmpty ? 0 : sorted[sorted.count / 2]
    let threshold = max(Float(0.08), median * 3)
    let gap = duration / Double(count * 2)
    for (time, change) in changes.sorted(by: { $0.1 > $1.1 }) where change >= threshold {
        if picks.count >= count { break }
        if picks.allSatisfy({ abs($0 - time) >= gap }) { picks.append(time) }
    }
    while picks.count < count {
        let edges = ([0.0] + picks.sorted() + [duration])
        var best = (width: 0.0, middle: 0.0)
        for i in 1..<edges.count {
            let width = edges[i] - edges[i - 1]
            if width > best.width { best = (width, (edges[i] + edges[i - 1]) / 2) }
        }
        if best.width < 0.5 { break }
        picks.append(best.middle)
    }
    return picks.sorted()
}

func keyFrames(_ asset: AVAsset, dir: URL, most: Int) async throws -> (Double, [[String: Any]]) {
    let duration = try await asset.load(.duration).seconds
    guard duration.isFinite, duration > 0 else { throw HelperError("the video has no length") }
    let scan = AVAssetImageGenerator(asset: asset)
    scan.appliesPreferredTrackTransform = true
    scan.maximumSize = CGSize(width: 64, height: 64)
    scan.requestedTimeToleranceBefore = CMTime(seconds: 0.5, preferredTimescale: 600)
    scan.requestedTimeToleranceAfter = CMTime(seconds: 0.5, preferredTimescale: 600)
    let count = frameCount(duration, most: most)
    var samples: [(Double, [Float])] = []
    if count > 1 {
        let step = max(1.0, duration / 240)
        var t = 0.0
        while t < duration {
            if let image = try? await scan.image(at: CMTime(seconds: t, preferredTimescale: 600)).image {
                samples.append((t, luma(image)))
            }
            t += step
        }
    }
    let times = chooseTimes(samples: samples, duration: duration, count: count)
    let grab = AVAssetImageGenerator(asset: asset)
    grab.appliesPreferredTrackTransform = true
    grab.maximumSize = CGSize(width: 1600, height: 1600)
    grab.requestedTimeToleranceBefore = CMTime(seconds: 0.2, preferredTimescale: 600)
    grab.requestedTimeToleranceAfter = CMTime(seconds: 0.2, preferredTimescale: 600)
    var frames: [[String: Any]] = []
    for (index, time) in times.enumerated() {
        guard let image = try? await grab.image(at: CMTime(seconds: time, preferredTimescale: 600)).image
        else { continue }
        let url = dir.appendingPathComponent(String(format: "frame-%02d.jpg", index + 1))
        let bytes = try writeJPEG(image, to: url)
        frames.append([
            "t": (time * 10).rounded() / 10, "path": url.path, "width": image.width,
            "height": image.height, "bytes": bytes,
        ])
    }
    return (duration, frames)
}

/// The audio as 16 kHz mono 16-bit WAV (what whisper.cpp reads), with its loudness so silent
/// videos can skip transcription.
func audio(_ asset: AVAsset, to url: URL, maxSeconds: Double = 7200) async throws -> [String: Any]? {
    guard let track = try await asset.loadTracks(withMediaType: .audio).first else { return nil }
    let reader = try AVAssetReader(asset: asset)
    reader.timeRange = CMTimeRange(
        start: .zero, duration: CMTime(seconds: maxSeconds, preferredTimescale: 600))
    let output = AVAssetReaderTrackOutput(track: track, outputSettings: [
        AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 16000, AVNumberOfChannelsKey: 1,
        AVLinearPCMBitDepthKey: 16, AVLinearPCMIsFloatKey: false,
        AVLinearPCMIsBigEndianKey: false, AVLinearPCMIsNonInterleaved: false,
    ])
    guard reader.canAdd(output) else { return nil }
    reader.add(output)
    guard reader.startReading() else { throw HelperError("cannot read the audio") }
    var pcm = Data()
    while let buffer = output.copyNextSampleBuffer() {
        guard let block = CMSampleBufferGetDataBuffer(buffer) else { continue }
        let length = CMBlockBufferGetDataLength(block)
        var chunk = Data(count: length)
        chunk.withUnsafeMutableBytes { raw in
            _ = CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length, destination: raw.baseAddress!)
        }
        pcm.append(chunk)
    }
    if reader.status == .failed { throw HelperError("cannot read the audio") }
    var sumSquares = 0.0
    var peak = 0
    pcm.withUnsafeBytes { raw in
        let samples = raw.bindMemory(to: Int16.self)
        for sample in samples {
            let v = Int(sample)
            peak = max(peak, abs(v))
            sumSquares += Double(v * v)
        }
    }
    let count = pcm.count / 2
    let rms = count > 0 ? (sumSquares / Double(count)).squareRoot() / 32768 : 0
    var wav = Data()
    func le32(_ v: UInt32) { var x = v.littleEndian; wav.append(Data(bytes: &x, count: 4)) }
    func le16(_ v: UInt16) { var x = v.littleEndian; wav.append(Data(bytes: &x, count: 2)) }
    wav.append("RIFF".data(using: .ascii)!); le32(UInt32(36 + pcm.count))
    wav.append("WAVEfmt ".data(using: .ascii)!); le32(16); le16(1); le16(1)
    le32(16000); le32(32000); le16(2); le16(16)
    wav.append("data".data(using: .ascii)!); le32(UInt32(pcm.count))
    wav.append(pcm)
    try wav.write(to: url)
    return [
        "path": url.path, "seconds": Double(count) / 16000, "rms": (rms * 10000).rounded() / 10000,
        "peak": Double(peak) / 32768,
    ]
}

func readVideo(_ asset: AVAsset, dir: String, most: Int) throws -> [String: Any] {
    let folder = URL(fileURLWithPath: dir)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    return try blocking {
        let (duration, frames) = try await keyFrames(asset, dir: folder, most: most)
        let sound = try await audio(asset, to: folder.appendingPathComponent("audio.wav"))
        return ["ok": true, "duration": duration, "frames": frames, "audio": sound ?? NSNull()]
    }
}

func video(id: String, dir: String, most: Int) throws -> [String: Any] {
    let item = try asset(id)
    guard item.mediaType == .video else { throw HelperError("not a video") }
    let options = PHVideoRequestOptions()
    options.version = .current
    options.deliveryMode = .mediumQualityFormat
    options.isNetworkAccessAllowed = true
    let semaphore = DispatchSemaphore(value: 0)
    var found: AVAsset?
    var failure: String?
    let started = Date()
    let request = PHImageManager.default().requestAVAsset(forVideo: item, options: options) { av, _, info in
        if let error = info?[PHImageErrorKey] as? NSError {
            failure = "Photos could not give the video (\(error.domain) \(error.code))"
        }
        found = av
        semaphore.signal()
    }
    if semaphore.wait(timeout: .now() + 1800) == .timedOut {
        PHImageManager.default().cancelImageRequest(request)
        throw HelperError("timed out fetching the video")
    }
    if let failure { throw HelperError(failure) }
    guard let found else { throw HelperError("no video") }
    let fetched = Int(Date().timeIntervalSince(started) * 1000)
    var result = try readVideo(found, dir: dir, most: most)
    result["fetch_ms"] = fetched
    result["ms"] = Int(Date().timeIntervalSince(started) * 1000)
    return result
}

// MARK: - text in images

func recognize(path: String) throws -> [String: Any] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    let wanted = ["zh-Hant", "zh-Hans", "en-US", "ja-JP"]
    let supported = (try? request.supportedRecognitionLanguages()) ?? []
    request.recognitionLanguages = wanted.filter { supported.contains($0) }
    let handler = VNImageRequestHandler(url: URL(fileURLWithPath: path), options: [:])
    try handler.perform([request])
    let observations = (request.results ?? []).compactMap { observation -> (CGRect, String, Float)? in
        guard let best = observation.topCandidates(1).first else { return nil }
        return (observation.boundingBox, best.string, best.confidence)
    }
    // Reading order: top to bottom (Vision's y grows upwards), then left to right on a line.
    let ordered = observations.sorted { a, b in
        if abs(a.0.midY - b.0.midY) > min(a.0.height, b.0.height) / 2 { return a.0.midY > b.0.midY }
        return a.0.minX < b.0.minX
    }
    var lines: [String] = []
    var lastY: CGFloat?
    var lastHeight: CGFloat = 0
    for (box, text, _) in ordered {
        if let y = lastY, abs(y - box.midY) <= min(lastHeight, box.height) / 2, !lines.isEmpty {
            lines[lines.count - 1] += " " + text
        } else {
            lines.append(text)
        }
        lastY = box.midY
        lastHeight = box.height
    }
    let confidence = observations.isEmpty ? 0 : observations.map { $0.2 }.reduce(0, +) / Float(observations.count)
    return ["ok": true, "text": lines.joined(separator: "\n"), "confidence": (Double(confidence) * 100).rounded() / 100]
}

// MARK: - originals

func original(id: String, dir: String) throws -> [String: Any] {
    let item = try asset(id)
    let resources = PHAssetResource.assetResources(for: item)
    let wanted: PHAssetResourceType = item.mediaType == .video ? .video : .photo
    guard let resource = resources.first(where: { $0.type == wanted }) ?? resources.first else {
        throw HelperError("the item has no file")
    }
    let folder = URL(fileURLWithPath: dir)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    let ext = (resource.originalFilename as NSString).pathExtension
    let url = folder.appendingPathComponent(ext.isEmpty ? "original" : "original.\(ext.lowercased())")
    try? FileManager.default.removeItem(at: url)
    let options = PHAssetResourceRequestOptions()
    options.isNetworkAccessAllowed = true
    let semaphore = DispatchSemaphore(value: 0)
    var failure: Error?
    let started = Date()
    PHAssetResourceManager.default().writeData(for: resource, toFile: url, options: options) { error in
        failure = error
        semaphore.signal()
    }
    if semaphore.wait(timeout: .now() + 3600) == .timedOut {
        throw HelperError("timed out fetching the original")
    }
    if let error = failure as NSError? {
        throw HelperError("Photos could not give the original (\(error.domain) \(error.code))")
    }
    return [
        "ok": true, "path": url.path, "bytes": fileSize(url), "name": resource.originalFilename,
        "uti": resource.uniformTypeIdentifier, "ms": Int(Date().timeIntervalSince(started) * 1000),
    ]
}

// MARK: - main loop

func handle(_ command: [String: Any]) throws -> [String: Any] {
    let name = command["cmd"] as? String ?? ""
    func text(_ key: String) throws -> String {
        guard let value = command[key] as? String, !value.isEmpty else { throw HelperError("missing \(key)") }
        return value
    }
    let most = min(max(command["frames"] as? Int ?? 12, 1), 24)
    switch name {
    case "auth":
        return ["status": authStatus(request: command["request"] as? Bool ?? false)]
    case "list":
        return ["done": true, "count": list()]
    case "cloud_ids":
        return ["map": cloudIds(command["ids"] as? [String] ?? [])]
    case "render":
        return try render(id: try text("id"), out: try text("out"), size: min(max(command["size"] as? Int ?? 1600, 64), 4096))
    case "video":
        return try video(id: try text("id"), dir: try text("dir"), most: most)
    case "frames":
        let file = URL(fileURLWithPath: try text("file"))
        let started = Date()
        var result = try readVideo(AVURLAsset(url: file), dir: try text("dir"), most: most)
        result["ms"] = Int(Date().timeIntervalSince(started) * 1000)
        return result
    case "ocr":
        return try recognize(path: try text("path"))
    case "original":
        return try original(id: try text("id"), dir: try text("dir"))
    case "ping":
        return ["ok": true]
    default:
        throw HelperError("unknown command")
    }
}

let worker = Thread {
    while let line = readLine(strippingNewline: true) {
        guard !line.isEmpty else { continue }
        guard let data = line.data(using: .utf8),
              let command = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        else {
            emit(["error": "not a JSON command"])
            continue
        }
        do {
            emit(try autoreleasepool { try handle(command) })
        } catch let error as HelperError {
            emit(["error": error.message])
        } catch let error as NSError {
            emit(["error": "failed (\(error.domain) \(error.code))"])
        }
    }
    exit(0)
}
worker.stackSize = 16 << 20
worker.start()
// Photos delivers results on the main queue: keep it running while the worker waits.
RunLoop.main.run()
