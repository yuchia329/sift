import Foundation
import Testing
@testable import SiftCore

@Suite("SSEParser")
struct SSEParserTests {
    private func parse(_ text: String) -> [SSEMessage] {
        var parser = SSEParser()
        return parser.push(Array(text.utf8))
    }

    private func parseByteByByte(_ bytes: [UInt8]) -> [SSEMessage] {
        var parser = SSEParser()
        return bytes.compactMap { parser.push($0) }
    }

    private func parse(_ bytes: [UInt8], chunkSizes: [Int]) -> [SSEMessage] {
        var parser = SSEParser()
        var messages: [SSEMessage] = []
        var start = 0
        var sizes = chunkSizes.makeIterator()
        while start < bytes.count {
            let end = min(bytes.count, start + max(1, sizes.next() ?? bytes.count))
            messages += parser.push(bytes[start..<end])
            start = end
        }
        return messages
    }

    @Test func dispatchesEventOnBlankLine() {
        let messages = parse("event: delta\ndata: {\"text\":\"Hello\"}\nid: 3\n\n")
        #expect(messages == [SSEMessage(event: "delta", data: #"{"text":"Hello"}"#, lastEventID: "3")])
    }

    @Test func nothingIsDispatchedBeforeTheBlankLine() {
        var parser = SSEParser()
        #expect(parser.push(Array("event: delta\ndata: x\nid: 1\n".utf8)).isEmpty)
        #expect(parser.push(Array("\n".utf8)).count == 1)
    }

    @Test func joinsMultiLineDataWithNewlines() {
        let messages = parse("data: first\ndata: second\ndata:\ndata: fourth\n\n")
        #expect(messages.map(\.data) == ["first\nsecond\n\nfourth"])
    }

    @Test(arguments: ["\n", "\r\n", "\r"])
    func supportsEveryLineEnding(_ newline: String) {
        let stream = ["event: meta", "data: a", "data: b", "id: 1", "", ": ping", "", "event: done", "data: c", "id: 2", "", ""]
            .joined(separator: newline)
        let messages = parse(stream)
        #expect(messages == [
            SSEMessage(event: "meta", data: "a\nb", lastEventID: "1"),
            SSEMessage(event: "done", data: "c", lastEventID: "2"),
        ])
    }

    @Test func crlfSplitAcrossChunksCountsAsOneLineEnding() {
        var parser = SSEParser()
        var messages = parser.push(Array("data: a\r".utf8))
        messages += parser.push(Array("\ndata: b\r".utf8))
        messages += parser.push(Array("\n\r".utf8))
        messages += parser.push(Array("\n".utf8))
        #expect(messages == [SSEMessage(data: "a\nb")])
    }

    @Test func ignoresCommentsAndPings() {
        let messages = parse(": ping\n\n:another comment\ndata: x\n: inside an event\nid: 7\n\n: ping\n\n")
        #expect(messages == [SSEMessage(data: "x", lastEventID: "7")])
    }

    @Test func defaultsEventTypeToMessage() {
        #expect(parse("data: x\n\n").first?.event == "message")
    }

    @Test func fieldWithoutColonHasEmptyValue() {
        // `data` alone appends an empty line; `event` alone resets the type to the default.
        let messages = parse("event: custom\nevent\ndata\n\n")
        #expect(messages == [SSEMessage(event: "message", data: "")])
    }

    @Test func stripsOnlyOneLeadingSpace() {
        let messages = parse("data:no space\n\ndata:  two spaces\n\n")
        #expect(messages.map(\.data) == ["no space", " two spaces"])
    }

    @Test func eventWithoutDataIsNotDispatchedAndResetsType() {
        let messages = parse("event: delta\nid: 4\n\ndata: x\n\n")
        #expect(messages == [SSEMessage(event: "message", data: "x", lastEventID: "4")])
    }

    @Test func lastEventIDPersistsAndIDsWithNullAreIgnored() {
        let messages = parse("id: 5\ndata: a\n\ndata: b\n\nid: 6\u{0}\ndata: c\n\nid\ndata: d\n\n")
        #expect(messages.map(\.lastEventID) == ["5", "5", "5", ""])
    }

    @Test func parsesRetryOnlyWhenAllDigits() {
        var parser = SSEParser()
        _ = parser.push(Array("retry: 3000\n\n".utf8))
        #expect(parser.retry == 3000)
        _ = parser.push(Array("retry: 12s\n\nretry:\n\n".utf8))
        #expect(parser.retry == 3000)
    }

    @Test func ignoresUnknownFields() {
        #expect(parse("foo: bar\ndata: x\nbaz\n\n") == [SSEMessage(data: "x")])
    }

    @Test func unterminatedFinalEventIsNotDispatched() {
        #expect(parse("data: complete\n\ndata: truncated\n").map(\.data) == ["complete"])
        #expect(parse("data: complete\n\ndata: truncated").map(\.data) == ["complete"])
        #expect(parse("data: truncated\r").isEmpty)
    }

    @Test func skipsLeadingBOMEvenWhenSplitAcrossPushes() {
        let bytes: [UInt8] = [0xEF, 0xBB, 0xBF] + Array("data: x\n\n".utf8)
        #expect(parseByteByByte(bytes) == [SSEMessage(data: "x")])
        #expect(parse(bytes, chunkSizes: [1, 2, 100]) == [SSEMessage(data: "x")])
        // Only one BOM, and only at the very start, is special.
        let twoBOMs: [UInt8] = [0xEF, 0xBB, 0xBF, 0xEF, 0xBB, 0xBF] + Array("data: x\n\ndata: y\n\n".utf8)
        #expect(parseByteByByte(twoBOMs) == [SSEMessage(data: "y")])
    }

    @Test func partialBOMPrefixIsOrdinaryContent() {
        let bytes: [UInt8] = [0xEF, 0xBB] + Array("x\ndata: ok\n\n".utf8)
        #expect(parseByteByByte(bytes) == [SSEMessage(data: "ok")])
    }

    @Test func multibyteUTF8SplitAcrossChunks() {
        let text = "data: 你好 🙂 café\n\n"
        let bytes = Array(text.utf8)
        let emojiStart = bytes.firstIndex(of: 0xF0)!
        var parser = SSEParser()
        var messages = parser.push(bytes[..<(emojiStart + 2)]) // cut inside the 4-byte emoji
        messages += parser.push(bytes[(emojiStart + 2)...])
        #expect(messages == [SSEMessage(data: "你好 🙂 café")])
    }

    @Test func byteByByteAndRandomChunksMatchWholeBuffer() {
        var stream = "\u{FEFF}"
        for seq in 1...40 {
            let newline = ["\n", "\r\n", "\r"][seq % 3]
            stream += ": ping\(newline)\(newline)"
            stream += "event: delta\(newline)data: {\"text\":\"chunk \(seq) — 日本語 🙂\"}\(newline)"
            if seq % 5 == 0 { stream += "data: second line\(newline)" }
            stream += "id: \(seq)\(newline)\(newline)"
        }
        stream += "event: done\ndata: {\"text\":\"partial" // unterminated tail
        let bytes = Array(stream.utf8)
        let expected = parse(bytes, chunkSizes: [bytes.count])
        #expect(expected.count == 40)
        #expect(expected.last?.lastEventID == "40")

        #expect(parseByteByByte(bytes) == expected)
        var rng = SplitMix64(seed: 0x5EED)
        for _ in 0..<50 {
            let sizes = (0..<bytes.count).map { _ in Int.random(in: 1...17, using: &rng) }
            #expect(parse(bytes, chunkSizes: sizes) == expected)
        }
    }
}

/// Deterministic RNG so random chunking is reproducible.
struct SplitMix64: RandomNumberGenerator {
    private var state: UInt64

    init(seed: UInt64) { state = seed }

    mutating func next() -> UInt64 {
        state &+= 0x9E37_79B9_7F4A_7C15
        var z = state
        z = (z ^ (z >> 30)) &* 0xBF58_476D_1CE4_E5B9
        z = (z ^ (z >> 27)) &* 0x94D0_49BB_1331_11EB
        return z ^ (z >> 31)
    }
}
