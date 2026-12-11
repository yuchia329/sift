import SwiftUI
import SiftCore

/// Multi-line message field with Send, or Stop while a reply is running, and a button that
/// limits the next messages to some mailboxes and chat apps ("Search in").
/// Voice input: the keyboard's dictation button.
struct Composer: View {
    @Binding var text: String
    /// The places the next messages may look in; empty means everywhere.
    let scope: [PlaceRef]
    let onPickPlaces: @MainActor () -> Void
    let onClearPlaces: @MainActor () -> Void
    let canSend: Bool
    let showsStop: Bool
    let canStop: Bool
    let onSend: @MainActor () -> Void
    let onStop: @MainActor () -> Void

    private var isBlank: Bool {
        text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if !scope.isEmpty {
                ScopeChip(scope: scope, onEdit: onPickPlaces, onClear: onClearPlaces)
            }
            field
        }
        .padding(.horizontal)
        .padding(.vertical, 8)
        .background(.bar)
    }

    private var field: some View {
        HStack(alignment: .bottom, spacing: 8) {
            Button(action: onPickPlaces) {
                Image(systemName: scope.isEmpty
                      ? "line.3.horizontal.decrease.circle"
                      : "line.3.horizontal.decrease.circle.fill")
                    .font(.system(size: 26))
            }
            .padding(.bottom, 3)
            .accessibilityLabel(scope.isEmpty ? "Search in: everywhere" : scope.summary)
            .accessibilityHint("Picks the mailboxes and chat apps SIFT may search")
            TextField("Message", text: $text, axis: .vertical)
                .lineLimit(1...6)
                .padding(.horizontal, 14)
                .padding(.vertical, 9)
                .background(Color(uiColor: .secondarySystemBackground), in: .rect(cornerRadius: 20))
            if showsStop {
                Button(action: onStop) {
                    Image(systemName: "stop.circle.fill")
                        .font(.system(size: 32))
                }
                .disabled(!canStop)
                .accessibilityLabel("Stop")
            } else {
                Button(action: onSend) {
                    Image(systemName: "arrow.up.circle.fill")
                        .font(.system(size: 32))
                }
                .disabled(!canSend || isBlank)
                .accessibilityLabel("Send")
            }
        }
    }
}
