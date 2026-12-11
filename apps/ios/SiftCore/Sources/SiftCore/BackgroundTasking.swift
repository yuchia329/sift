import Foundation

/// App lifecycle phase, mirrored from SwiftUI's `ScenePhase` so SiftCore stays UI-free.
public enum AppPhase: Sendable, Equatable {
    case active, inactive, background
}

/// Finite extra run time after the app leaves the foreground
/// (`UIApplication.beginBackgroundTask` in the app; a fake in tests).
@MainActor
public protocol BackgroundTasking {
    /// Starts a background task and returns its id for `end(_:)`. `onExpire` runs on the main
    /// actor just before the system suspends the app; the task must be ended by then.
    func begin(name: String, onExpire: @escaping @MainActor @Sendable () -> Void) -> Int
    func end(_ id: Int)
}

/// For previews, tests and platforms without background tasks.
public struct NoopBackgroundTasks: BackgroundTasking {
    public init() {}
    public func begin(name: String, onExpire: @escaping @MainActor @Sendable () -> Void) -> Int { 0 }
    public func end(_ id: Int) {}
}
