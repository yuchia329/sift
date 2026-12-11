import Foundation

/// Markdown as plain text, for places that show a line or two of a message without styling:
/// conversation titles and previews, and the chat's navigation title.
public enum PlainText {
    /// Drops the Markdown markers (`**`, `_`, `` ` ``, `#`, list bullets, link targets) and joins
    /// paragraphs, list items and lines with single spaces. Text that doesn't parse, or that
    /// renders to nothing (a lone `---`), comes back as typed, with its whitespace collapsed.
    public static func fromMarkdown(_ markdown: String) -> String {
        let options = AttributedString.MarkdownParsingOptions(
            interpretedSyntax: .full, failurePolicy: .returnPartiallyParsedIfPossible)
        guard let attributed = try? AttributedString(markdown: markdown, options: options) else {
            return collapsingWhitespace(markdown)
        }
        // `.characters` alone runs the blocks together ("TitleFirst paragraph"), so a space goes
        // wherever the block (paragraph, heading, list item, table cell) changes.
        var text = ""
        var previousBlock: PresentationIntent?
        for run in attributed.runs {
            let block = run.presentationIntent
            if block?.components.contains(where: { $0.kind == .thematicBreak }) == true { continue }
            if block != previousBlock { text += " " }
            text += String(attributed[run.range].characters)
            previousBlock = block
        }
        let plain = collapsingWhitespace(text)
        return plain.isEmpty ? collapsingWhitespace(markdown) : plain
    }

    /// Trims the ends and turns every run of whitespace, newlines included, into one space.
    static func collapsingWhitespace(_ text: String) -> String {
        text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }
}
