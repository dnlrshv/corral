import CorralQuotaKit
import SwiftUI

struct LoginsWindow: View {
    let model: AppModel
    @State private var keyEntry: LoginEntry?

    var body: some View {
        ScrollViewReader { scroll in
            ScrollView {
                LoginsView(
                    logins: model.logins, rows: model.poll.rows, focused: model.focusedLogin,
                    renewsClaude: model.settings.keepsClaudeFresh,
                    act: act, checkAgain: { Task { await model.checkAndRenew() } })
            }
            .onChange(of: model.focusedLogin, initial: true) { _, login in
                if let login { scroll.scrollTo(login, anchor: .center) }
            }
        }
        .frame(minWidth: LoginsView.width, idealWidth: LoginsView.width, minHeight: 300, idealHeight: 560)
        .sheet(item: $keyEntry) { entry in
            KeySheet(
                name: entry.name, line: KeychainItem.apiKey(collector: entry.id).configurationLine,
                store: { await model.storeKey($0, for: entry.id) },
                finish: { Task { await model.readAgain(entry.id) } })
        }
    }

    private func act(_ action: LoginAction, on entry: LoginEntry) {
        switch action {
        case .renew: Task { await model.renew(entry.id) }
        case .signIn: Task { await model.signIn(entry.id) }
        case .setKey: keyEntry = entry
        }
    }
}

/// Every login that quota collection depends on, with the ways to fix it.
struct LoginsView: View {
    static let width: CGFloat = 880

    let logins: LoginsState
    let rows: [DisplayRow]
    var focused: String?
    var renewsClaude = true
    var act: (LoginAction, LoginEntry) -> Void = { _, _ in }
    var checkAgain: () -> Void = {}
    var clock = WallClock()

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            if let failure = logins.failure {
                Text(failure.text).foregroundStyle(RowColor.amber.color)
            }
            group("This Mac", subtitle: status, entries: managed)
            if !unmanaged.isEmpty {
                group("Other pools", subtitle: "not collected on this Mac", entries: unmanaged)
            }
            HStack {
                Text(hint)
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                Spacer()
                Button("Check again", action: checkAgain)
                    .buttonStyle(FlatButtonStyle())
                    .disabled(logins.isChecking)
            }
        }
        .font(.system(size: 13))
        .padding(20)
        .frame(minWidth: Self.width, maxWidth: .infinity, alignment: .topLeading)
    }

    private var hint: String {
        "Sign in opens Terminal with the provider’s own login."
            + (renewsClaude ? " Claude sign-ins renew themselves after they expire." : "")
    }

    private var managed: [LoginEntry] {
        LoginEntry.managed(
            logins.credentials ?? [], rows: rows,
            renewal: RenewalStatus(isAutomatic: renewsClaude, failed: logins.renewals.failed), clock: clock)
    }

    /// Unknown until a check has succeeded.
    private var unmanaged: [LoginEntry] {
        logins.credentials.map { LoginEntry.unmanaged($0, rows: rows) } ?? []
    }

    private var status: String {
        if logins.isChecking { return "checking…" }
        return logins.checkedAt.map { "checked \(clock.moment($0))" } ?? "not checked yet"
    }

    private func group(_ name: String, subtitle: String, entries: [LoginEntry]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline) {
                Text(name).font(.system(size: 14, weight: .bold))
                Spacer()
                Text(subtitle).font(.system(size: 12)).foregroundStyle(.secondary)
            }
            VStack(spacing: 0) {
                ForEach(entries) { entry in
                    if entry.id != entries.first?.id { Divider() }
                    LoginRow(
                        entry: entry, progress: logins.progress[entry.id], isFocused: entry.id == focused,
                        act: { act($0, entry) }
                    )
                    .id(entry.id)
                }
            }
            .card()
        }
    }
}

private struct LoginRow: View {
    let entry: LoginEntry
    let progress: FixProgress?
    let isFocused: Bool
    let act: (LoginAction) -> Void

    var body: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 1) {
                Text(entry.name).fontWeight(.semibold)
                Text(entry.kind).font(.system(size: 11)).foregroundStyle(.secondary)
            }
            .frame(width: 185, alignment: .leading)
            HStack(spacing: 7) {
                Circle().frame(width: 8, height: 8)
                Text(entry.state).fontWeight(.semibold)
            }
            .foregroundStyle(entry.color.color)
            .frame(width: 165, alignment: .leading)
            detail.frame(maxWidth: .infinity, alignment: .leading)
            HStack(spacing: 6) {
                if let action = entry.mainAction { button(action, .prominent) }
                if let action = entry.action { button(action, .normal) }
            }
            .frame(width: 190, alignment: .trailing)
            .disabled(progress?.isWorking ?? false)
        }
        .padding(.horizontal, 14).padding(.vertical, 9)
        .frame(minHeight: 48)
        .background(isFocused ? RowColor.amber.color.opacity(0.18) : .clear)
    }
    /// A fix under way takes the place of the usual text.
    private var detail: some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(progress?.text ?? entry.detail)
                .font(.system(size: 12))
                .foregroundStyle(isProblem ? RowColor.amber.color : .secondary)
            if let command = progress?.command {
                Button("Copy command") { copy(command) }.buttonStyle(FlatButtonStyle())
            }
        }
    }

    private var isProblem: Bool {
        if case .problem = progress { true } else { false }
    }

    private func button(_ action: LoginAction, _ kind: FlatButtonStyle.Kind) -> some View {
        Button(action.label) { act(action) }
            .buttonStyle(FlatButtonStyle(kind: kind))
            .lineLimit(1).fixedSize()
            .accessibilityLabel("\(action.label), \(entry.name)")
    }
}
