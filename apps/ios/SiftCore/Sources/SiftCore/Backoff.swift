import Foundation

/// Reconnect schedule: 0.5, 1, 2, 4, 8 s, then every 10 s, giving up after ~2 minutes of
/// continuous failure. Sleeping and the clock are injectable so tests run instantly.
public struct Backoff: Sendable {
    public var delays: [TimeInterval]
    public var cap: TimeInterval
    /// How long reconnects may keep failing before the UI reports "Connection lost".
    public var giveUpAfter: TimeInterval
    public var sleep: @Sendable (TimeInterval) async throws -> Void
    /// Monotonic seconds.
    public var now: @Sendable () -> TimeInterval

    public init(
        delays: [TimeInterval] = [0.5, 1, 2, 4, 8],
        cap: TimeInterval = 10,
        giveUpAfter: TimeInterval = 120,
        sleep: @escaping @Sendable (TimeInterval) async throws -> Void,
        now: @escaping @Sendable () -> TimeInterval
    ) {
        self.delays = delays
        self.cap = cap
        self.giveUpAfter = giveUpAfter
        self.sleep = sleep
        self.now = now
    }

    /// Delay before retry number `attempt` (1-based).
    public func delay(forAttempt attempt: Int) -> TimeInterval {
        guard attempt >= 1 else { return 0 }
        return min(attempt <= delays.count ? delays[attempt - 1] : cap, cap)
    }

    /// Real sleeping on the system uptime clock.
    public static let live = Backoff(
        sleep: { seconds in try await Task.sleep(for: .seconds(seconds)) },
        now: { ProcessInfo.processInfo.systemUptime })

    /// Zero-delay backoff for tests. Each sleep advances a virtual clock by the nominal delay,
    /// so the give-up rule still triggers after the usual number of attempts.
    public static func immediate() -> Backoff {
        let clock = VirtualClock()
        return Backoff(
            sleep: { seconds in
                clock.advance(by: seconds)
                await Task.yield()
                try Task.checkCancellation()
            },
            now: { clock.now })
    }
}

private final class VirtualClock: @unchecked Sendable {
    private let lock = NSLock()
    private var elapsed: TimeInterval = 0

    var now: TimeInterval {
        lock.lock()
        defer { lock.unlock() }
        return elapsed
    }

    func advance(by seconds: TimeInterval) {
        lock.lock()
        elapsed += seconds
        lock.unlock()
    }
}
