import UIKit
import SiftCore

/// `BackgroundTasking` backed by `UIApplication` background tasks: roughly 30 s of extra run
/// time after the user leaves the app mid-reply.
@MainActor
final class UIKitBackgroundTasks: BackgroundTasking {
    private var nextID = 0
    private var identifiers: [Int: UIBackgroundTaskIdentifier] = [:]

    func begin(name: String, onExpire: @escaping @MainActor @Sendable () -> Void) -> Int {
        nextID += 1
        let id = nextID
        let identifier = UIApplication.shared.beginBackgroundTask(withName: name) { [weak self] in
            onExpire()
            self?.end(id) // iOS requires the task to be ended before this handler returns
        }
        guard identifier != .invalid else { return 0 }
        identifiers[id] = identifier
        return id
    }

    func end(_ id: Int) {
        guard let identifier = identifiers.removeValue(forKey: id) else { return }
        UIApplication.shared.endBackgroundTask(identifier)
    }
}
