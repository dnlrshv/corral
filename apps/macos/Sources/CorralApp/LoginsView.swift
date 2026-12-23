import CorralQuotaKit
import SwiftUI

struct LoginsWindow: View {
    let model: AppModel

    var body: some View {
        ScrollViewReader { scroll in
            ScrollView {
                LoginsView(
                    logins: model.logins, rows: model.poll.rows, focused: model.focusedLogin,
                    checkAgain: { Task { await model.checkLogins() } })
            }
            .onChange(of: model.focusedLogin, initial: true) { _, login in
                if let login { scroll.scrollTo(login, anchor: .center) }
            }
        }
        .frame(minWidth: 720, idealWidth: 720, minHeight: 300, idealHeight: 560)
    }
}

/// Every login that quota collection depends on. Read-only in this phase.
struct LoginsView: View {
    let logins: LoginsState
    let rows: [DisplayRow]
    var focused: String?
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
                Text("Sign in with the provider’s own command, then check again.")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                Spacer()
                Button("Check again", action: checkAgain)
                    .buttonStyle(FlatButtonStyle())
                    .disabled(logins.isChecking)
            }
        }
        .font(.system(size: 13))
        .padding(20)
        .frame(minWidth: 720, maxWidth: .infinity, alignment: .topLeading)
    }

    private var managed: [LoginEntry] {
        LoginEntry.managed(logins.credentials ?? [], rows: rows, clock: clock)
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
                    LoginRow(entry: entry, isFocused: entry.id == focused).id(entry.id)
                }
            }
            .card()
        }
    }
}

private struct LoginRow: View {
    let entry: LoginEntry
    let isFocused: Bool

    var body: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 1) {
                Text(entry.name).fontWeight(.semibold)
                Text(entry.kind).font(.system(size: 11)).foregroundStyle(.secondary)
            }
            .frame(width: 200, alignment: .leading)
            HStack(spacing: 7) {
                Circle().frame(width: 8, height: 8)
                Text(entry.state).fontWeight(.semibold)
            }
            .foregroundStyle(entry.color.color)
            .frame(width: 195, alignment: .leading)
            Text(entry.detail)
                .font(.system(size: 12)).foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, 14).padding(.vertical, 9)
        .frame(minHeight: 48)
        .background(isFocused ? RowColor.amber.color.opacity(0.18) : .clear)
    }
}
