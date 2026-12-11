import Foundation
import Testing
@testable import SiftCore

private let now = Date(timeIntervalSince1970: 1_765_000_000)

private func account(
    _ id: String, _ name: String, error: String? = nil, lastSync: TimeInterval? = -600
) -> MailAccount {
    MailAccount(
        id: id, provider: id, displayName: name, address: nil, messages: 10, oldest: nil, newest: nil,
        lastSyncAt: lastSync.map { now.addingTimeInterval($0) },
        lastSuccessAt: error == nil ? lastSync.map { now.addingTimeInterval($0) } : nil,
        lastError: error)
}

@Suite("Mail health and starter questions")
struct MailHealthTests {
    @Test func failedAndStoppedSyncsAreProblems() {
        let mail = MailStatus(enabled: true, accounts: [
            account("gmail", "Gmail", error: "Sign-in expired or was revoked. Run make connect-gmail"),
            account("outlook", "Outlook", lastSync: -3 * 3600),
            account("icloud", "iCloud Mail"),
            account("new", "Fastmail", lastSync: nil), // connected, first sync not recorded yet
        ])
        let problems = mail.problems(now: now)
        #expect(problems.map(\.id) == ["gmail", "outlook"])
        #expect(problems[0].message == "Gmail: Sign-in expired or was revoked. Run make connect-gmail")
        #expect(problems[1].message == "Outlook last synced 3 hr ago.")
    }

    @Test func anErrorThatNamesTheMailboxIsNotPrefixedTwice() {
        let mail = MailStatus(enabled: true, accounts: [
            account("gmail", "Gmail", error: "Gmail refused access (HTTP 401)."),
        ])
        #expect(mail.problems(now: now).map(\.message) == ["Gmail refused access (HTTP 401)."])
    }

    @Test func mailTurnedOffShowsNoProblems() {
        let mail = MailStatus(enabled: false, accounts: [account("gmail", "Gmail", error: "boom")])
        #expect(mail.problems(now: now).isEmpty)
    }

    @Test func starterQuestionsDependOnConnectedMailboxes() {
        let withMail = MailStatus(enabled: true, accounts: [account("gmail", "Gmail")])
        #expect(StarterQuestions.suggestions(mail: withMail) == StarterQuestions.withMail)
        #expect(StarterQuestions.suggestions(mail: MailStatus(enabled: true, accounts: [])) == StarterQuestions.general)
        #expect(StarterQuestions.suggestions(mail: nil) == StarterQuestions.general)
    }
}

@MainActor
@Suite("ConversationListModel mail problems")
struct ConversationListMailTests {
    final class Clock: @unchecked Sendable {
        var date = now
    }

    @Test func refreshLoadsMailProblemsAtMostOncePerInterval() async {
        let api = FakeSiftAPI()
        let clock = Clock()
        api.setMail(MailStatus(enabled: true, accounts: [account("gmail", "Gmail", error: "Sign-in expired.")]))
        let model = ConversationListModel(api: api, now: { clock.date })

        await model.refresh()
        #expect(model.mailProblems.map(\.message) == ["Gmail: Sign-in expired."])

        api.setMail(MailStatus(enabled: true, accounts: [account("gmail", "Gmail")]))
        clock.date = now.addingTimeInterval(10)
        await model.refresh() // polling while a reply runs: not due yet
        #expect(api.statusCalls == 1)
        #expect(model.mailProblems.count == 1)

        clock.date = now.addingTimeInterval(ConversationListModel.mailCheckInterval + 1)
        await model.refresh()
        #expect(api.statusCalls == 2)
        #expect(model.mailProblems.isEmpty)
    }

    @Test func anUnreadableStatusKeepsTheLastKnownState() async {
        let api = FakeSiftAPI()
        api.setMail(MailStatus(enabled: true, accounts: [account("gmail", "Gmail", error: "Sign-in expired.")]))
        let clock = Clock()
        let model = ConversationListModel(api: api, now: { clock.date })
        await model.refresh()
        api.failStatus(with: .unauthorized)
        clock.date = now.addingTimeInterval(ConversationListModel.mailCheckInterval + 1)
        await model.refresh()
        #expect(model.mailProblems.count == 1)
    }
}
