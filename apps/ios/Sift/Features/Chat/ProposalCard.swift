import EventKit
import EventKitUI
import SwiftUI
import SiftCore

/// An action the agent proposed. Nothing happens until the owner taps Add to Calendar, which
/// opens iOS's own event editor, pre-filled; the event exists only once they save it there.
/// The app never asks for calendar access: the editor runs outside the app.
struct ProposalCard: View {
    let proposal: Proposal
    @State private var decision: ProposalDecision?
    @State private var editing: CalendarEventDraft?

    init(proposal: Proposal) {
        self.proposal = proposal
        _decision = State(initialValue: ProposalDecisions.shared.decision(for: proposal.id))
    }

    var body: some View {
        if let draft = proposal.calendarEvent() {
            card(draft)
        }
    }

    private func card(_ draft: CalendarEventDraft) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Label("Calendar event", systemImage: "calendar")
                .font(.caption)
                .foregroundStyle(.secondary)
            Text(draft.title)
                .font(.headline)
            Text(draft.when())
                .font(.subheadline)
            if let location = draft.location {
                Label(location, systemImage: "mappin.and.ellipse")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
            if let notes = draft.notes {
                Text(notes)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .lineLimit(4)
            }
            actions(draft)
                .padding(.top, 4)
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(uiColor: .secondarySystemBackground), in: .rect(cornerRadius: 16))
        .overlay(RoundedRectangle(cornerRadius: 16).strokeBorder(Color(uiColor: .separator), lineWidth: 0.5))
        #if DEBUG
        // Screenshot hook: launch with `-SiftOpenProposal` to open the editor for a new card.
        .onAppear {
            if decision == nil, ProcessInfo.processInfo.arguments.contains("-SiftOpenProposal") { editing = draft }
        }
        #endif
        .sheet(item: $editing) { draft in
            EventEditor(draft: draft) { saved in
                editing = nil
                if saved { decide(.added) }
            }
            .ignoresSafeArea()
        }
    }

    @ViewBuilder private func actions(_ draft: CalendarEventDraft) -> some View {
        switch decision {
        case .added:
            HStack {
                Label("Added to Calendar", systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
                Spacer()
                Button("Add Again") { editing = draft }
                    .controlSize(.small)
            }
            .font(.subheadline)
        case .dismissed:
            HStack {
                Text("Dismissed")
                    .foregroundStyle(.secondary)
                Spacer()
                Button("Undo") { decide(nil) }
                    .controlSize(.small)
            }
            .font(.subheadline)
        case nil:
            HStack(spacing: 8) {
                Button {
                    editing = draft
                } label: {
                    Label("Add to Calendar", systemImage: "calendar.badge.plus")
                }
                .buttonStyle(.borderedProminent)
                .tint(Color("AccentFill"))
                Button("Dismiss") { decide(.dismissed) }
                    .buttonStyle(.bordered)
            }
            .controlSize(.small)
        }
    }

    private func decide(_ decision: ProposalDecision?) {
        self.decision = decision
        ProposalDecisions.shared.set(decision, for: proposal.id)
    }
}

/// iOS's event editor (EventKitUI), pre-filled. Since iOS 17 it runs outside the app, so the
/// app needs no calendar permission; the owner picks the calendar and saves (or cancels).
struct EventEditor: UIViewControllerRepresentable {
    let draft: CalendarEventDraft
    let onFinish: @MainActor (_ saved: Bool) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(onFinish: onFinish)
    }

    func makeUIViewController(context: Context) -> EKEventEditViewController {
        let store = EKEventStore()
        let event = EKEvent(eventStore: store)
        event.title = draft.title
        event.startDate = draft.start
        event.endDate = draft.end
        event.isAllDay = draft.isAllDay
        if !draft.isAllDay, let zone = draft.timeZone {
            event.timeZone = zone
        }
        event.location = draft.location
        event.notes = draft.notes
        let controller = EKEventEditViewController()
        controller.eventStore = store
        controller.event = event
        controller.editViewDelegate = context.coordinator
        return controller
    }

    func updateUIViewController(_ controller: EKEventEditViewController, context: Context) {}

    @MainActor
    final class Coordinator: NSObject, @preconcurrency EKEventEditViewDelegate {
        let onFinish: @MainActor (_ saved: Bool) -> Void

        init(onFinish: @escaping @MainActor (_ saved: Bool) -> Void) {
            self.onFinish = onFinish
        }

        func eventEditViewController(
            _ controller: EKEventEditViewController, didCompleteWith action: EKEventEditViewAction
        ) {
            onFinish(action == .saved)
        }
    }
}
