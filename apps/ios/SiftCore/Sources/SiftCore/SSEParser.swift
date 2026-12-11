import Foundation

/// One dispatched Server-Sent Event.
public struct SSEMessage: Sendable, Equatable {
    /// Event type; `"message"` when the event had no `event:` field.
    public var event: String
    /// All `data:` lines of the event joined with `\n`.
    public var data: String
    /// The stream's last event ID when the event was dispatched. As in the spec it persists
    /// across events until another `id:` field changes it; empty if none was seen yet.
    public var lastEventID: String

    public init(event: String = "message", data: String, lastEventID: String = "") {
        self.event = event
        self.data = data
        self.lastEventID = lastEventID
    }
}

/// Incremental byte-level parser for `text/event-stream`, following the WHATWG HTML
/// "Server-sent events" parsing rules.
///
/// - Lines end with LF, CRLF or CR; a CRLF split across two pushes counts once.
/// - One leading UTF-8 BOM is skipped, even when its bytes arrive separately.
/// - Lines starting with `:` are comments (the server's `: ping` keep-alives).
/// - `data:` lines are joined with `\n`; one space after the colon is stripped;
///   a line without a colon is a field with an empty value.
/// - Lines are decoded only once complete, so multi-byte UTF-8 characters may be split anywhere.
/// - An event is dispatched only on a blank line: a truncated final event is never returned.
///
/// `URLSession.AsyncBytes.lines` can't be used for SSE because it drops the blank lines
/// that delimit events, so the transport feeds raw bytes in here.
public struct SSEParser: Sendable {
    /// Latest valid `retry:` value in milliseconds. Informational: SIFT uses its own backoff.
    public private(set) var retry: Int?

    private var line: [UInt8] = []
    private var dataBuffer: [UInt8] = []
    private var eventType = ""
    private var lastEventID = ""
    private var previousWasCR = false
    private var bomChecked = false
    private var bomBytesMatched = 0

    private static let bom: [UInt8] = [0xEF, 0xBB, 0xBF]
    private static let lf: UInt8 = 0x0A
    private static let cr: UInt8 = 0x0D
    private static let colon: UInt8 = 0x3A
    private static let space: UInt8 = 0x20

    public init() {}

    /// Feeds a chunk of bytes and returns the events it completed, in order.
    public mutating func push(_ bytes: some Sequence<UInt8>) -> [SSEMessage] {
        var messages: [SSEMessage] = []
        for byte in bytes {
            if let message = push(byte) {
                messages.append(message)
            }
        }
        return messages
    }

    /// Feeds one byte. A single byte can complete at most one line, hence at most one event.
    public mutating func push(_ byte: UInt8) -> SSEMessage? {
        if !bomChecked {
            if byte == Self.bom[bomBytesMatched] {
                bomBytesMatched += 1
                if bomBytesMatched == Self.bom.count { bomChecked = true }
                return nil
            }
            // Not a BOM after all: the bytes held back so far are ordinary line content.
            bomChecked = true
            line.append(contentsOf: Self.bom[..<bomBytesMatched])
        }
        return consume(byte)
    }

    private mutating func consume(_ byte: UInt8) -> SSEMessage? {
        switch byte {
        case Self.lf:
            if previousWasCR {
                previousWasCR = false
                return nil // second half of CRLF
            }
            return endLine()
        case Self.cr:
            previousWasCR = true
            return endLine()
        default:
            previousWasCR = false
            line.append(byte)
            return nil
        }
    }

    private mutating func endLine() -> SSEMessage? {
        if line.isEmpty {
            return dispatch()
        }
        if line[0] != Self.colon {
            if let colonIndex = line.firstIndex(of: Self.colon) {
                var valueStart = colonIndex + 1
                if valueStart < line.endIndex, line[valueStart] == Self.space {
                    valueStart += 1
                }
                process(field: line[..<colonIndex], value: line[valueStart...])
            } else {
                process(field: line[...], value: [])
            }
        }
        line.removeAll(keepingCapacity: true)
        return nil
    }

    private mutating func process(field: ArraySlice<UInt8>, value: ArraySlice<UInt8>) {
        switch String(decoding: field, as: UTF8.self) {
        case "data":
            dataBuffer.append(contentsOf: value)
            dataBuffer.append(Self.lf)
        case "event":
            eventType = String(decoding: value, as: UTF8.self)
        case "id":
            if !value.contains(0) {
                lastEventID = String(decoding: value, as: UTF8.self)
            }
        case "retry":
            if !value.isEmpty, value.allSatisfy({ (0x30...0x39).contains($0) }),
               let milliseconds = Int(String(decoding: value, as: UTF8.self)) {
                retry = milliseconds
            }
        default:
            break // unknown fields are ignored
        }
    }

    private mutating func dispatch() -> SSEMessage? {
        defer {
            dataBuffer.removeAll(keepingCapacity: true)
            eventType = ""
        }
        guard !dataBuffer.isEmpty else { return nil }
        dataBuffer.removeLast() // the trailing LF added after the last data line
        return SSEMessage(
            event: eventType.isEmpty ? "message" : eventType,
            data: String(decoding: dataBuffer, as: UTF8.self),
            lastEventID: lastEventID
        )
    }
}
