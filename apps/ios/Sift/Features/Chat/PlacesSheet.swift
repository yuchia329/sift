import SwiftUI
import SiftCore

/// Picks the mailboxes and chat apps SIFT may look in: for the next messages (the "Search in"
/// button by the message field) or to ask a reply's question again ("Search again in…").
struct PlacesSheet: View {
    enum Purpose {
        /// The message field's scope: Done keeps the choice; none picked means everywhere.
        case compose
        /// Ask this question again, limited to the places picked.
        case searchAgain(question: String, searched: [SearchedPlace])
    }

    let api: any SiftAPI
    let purpose: Purpose
    let initial: [PlaceRef]
    let onDone: @MainActor ([PlaceRef]) -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var places: [Place]?
    @State private var failed = false
    @State private var picked: Set<String> = []

    var body: some View {
        NavigationStack {
            List {
                if case .searchAgain(let question, _) = purpose {
                    Section {
                        Text(question)
                            .lineLimit(3)
                            .foregroundStyle(.secondary)
                    } header: {
                        Text("Ask again")
                    }
                }
                if let places {
                    if places.isEmpty {
                        Text("No mailbox is connected and no chat or photo is imported yet.")
                            .foregroundStyle(.secondary)
                    }
                    section("Email", places.filter(\.isMail))
                    section("Chats", places.filter { !$0.isMail && !$0.isPhotos })
                    section("Photos", places.filter(\.isPhotos))
                } else if failed {
                    Text("Could not load the list. Check the connection and try again.")
                        .foregroundStyle(.secondary)
                } else {
                    HStack {
                        Spacer()
                        ProgressView()
                        Spacer()
                    }
                }
            }
            .navigationTitle(title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(confirmLabel) { finish() }
                        .disabled(!canConfirm)
                }
                if case .compose = purpose, !picked.isEmpty {
                    ToolbarItem(placement: .bottomBar) {
                        Button("Search Everywhere") {
                            picked = []
                            finish()
                        }
                    }
                }
            }
            .task { await load() }
        }
        .presentationDetents([.medium, .large])
    }

    @ViewBuilder private func section(_ title: String, _ items: [Place]) -> some View {
        if !items.isEmpty {
            Section(title) {
                ForEach(items) { place in
                    Button {
                        toggle(place.id)
                    } label: {
                        HStack {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(place.name)
                                    .foregroundStyle(.primary)
                                if let note = note(for: place) {
                                    Text(note)
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }
                            }
                            Spacer()
                            if picked.contains(place.id) {
                                Image(systemName: "checkmark")
                                    .foregroundStyle(.tint)
                            }
                        }
                        .contentShape(.rect)
                    }
                    .accessibilityAddTraits(picked.contains(place.id) ? .isSelected : [])
                }
            }
        }
    }

    private var title: String {
        switch purpose {
        case .compose: "Search In"
        case .searchAgain: "Search Again In"
        }
    }

    private var confirmLabel: String {
        switch purpose {
        case .compose: "Done"
        case .searchAgain: "Search"
        }
    }

    private var canConfirm: Bool {
        switch purpose {
        case .compose: places != nil
        case .searchAgain: !picked.isEmpty
        }
    }

    /// The address or chat count, and for "Search again" how often the reply searched there.
    private func note(for place: Place) -> String? {
        var parts: [String] = []
        if let detail = place.detail, !detail.isEmpty { parts.append(detail) }
        if case .searchAgain(_, let searched) = purpose,
           let hit = searched.first(where: { $0.id == place.id }) {
            parts.append(hit.searches == 1 ? "searched once" : "searched \(hit.searches) times")
        }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    private func toggle(_ id: String) {
        if picked.contains(id) {
            picked.remove(id)
        } else {
            picked.insert(id)
        }
    }

    private func load() async {
        picked = Set(initial.map(\.id))
        do {
            let loaded = try await api.places()
            places = loaded
            picked.formIntersection(loaded.map(\.id)) // a place that is gone can't stay picked
        } catch {
            failed = true
        }
    }

    private func finish() {
        let chosen = (places ?? []).filter { picked.contains($0.id) }.map(\.ref)
        dismiss()
        onDone(chosen)
    }
}

/// "Only in Gmail, LINE ✕" above the message field while the next messages are limited.
struct ScopeChip: View {
    let scope: [PlaceRef]
    let onEdit: @MainActor () -> Void
    let onClear: @MainActor () -> Void

    var body: some View {
        HStack(spacing: 6) {
            Button(action: onEdit) {
                Label(scope.summary, systemImage: "line.3.horizontal.decrease.circle.fill")
                    .lineLimit(1)
            }
            Button(action: onClear) {
                Image(systemName: "xmark.circle.fill")
                    .foregroundStyle(.secondary)
            }
            .accessibilityLabel("Search everywhere")
        }
        .font(.footnote)
        .buttonStyle(.borderless)
        .padding(.horizontal, 10)
        .padding(.vertical, 5)
        .background(Color(uiColor: .secondarySystemBackground), in: .capsule)
    }
}

/// "Searched Gmail, LINE" under a reply. Tapping it offers to ask again elsewhere.
struct SearchedButton: View {
    let searched: [SearchedPlace]
    /// Nil while another reply is running or the question is not known.
    let onSearchAgain: (@MainActor () -> Void)?

    var body: some View {
        if let onSearchAgain {
            Menu {
                Section(searched.map { "\($0.name): \($0.searches == 1 ? "1 search" : "\($0.searches) searches")" }
                    .joined(separator: ", ")) {
                    Button("Search Again In…", systemImage: "arrow.clockwise", action: onSearchAgain)
                }
            } label: {
                label
            }
            .tint(.secondary)
        } else {
            label
                .foregroundStyle(.secondary)
        }
    }

    private var label: some View {
        Label(searched.summary, systemImage: "magnifyingglass")
            .font(.caption)
            .lineLimit(1)
    }
}
