import CorralQuotaKit
import SwiftUI

struct PopoverActions {
    var refresh: () -> Void = {}
    var fix: (_ pool: String?) -> Void = { _ in }
    var logins: () -> Void = {}
    var settings: () -> Void = {}
    var quit: () -> Void = {}
}

/// One box per pool, in the order the display route returns (APP-2).
struct PopoverView: View {
    let poll: PollState
    let credentials: [Credential]?
    var failedRenewals: Set<String> = []
    var actions = PopoverActions()
    var clock = WallClock()

    private var isStale: Bool { poll.failure != nil }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            header
            VStack(spacing: 8) {
                ForEach(Array(lines.enumerated()), id: \.offset) { _, line in
                    HStack(spacing: 8) {
                        ForEach(Array(line.enumerated()), id: \.offset) { _, row in box(row) }
                        if line.count == 1 { Color.clear.frame(maxWidth: .infinity, maxHeight: 0) }
                    }
                    .fixedSize(horizontal: false, vertical: true)
                }
            }
            Divider()
            footer
        }
        .font(.system(size: 13))
        .padding(12)
        .frame(width: 470)
    }

    /// Pairs of neighbours. A balance box is lower than a window box, so the two never share a line.
    private var lines: [[DisplayRow]] {
        poll.rows.reduce(into: []) { lines, row in
            if let last = lines.last, last.count == 1, last[0].isBalance == row.isBalance {
                lines[lines.count - 1].append(row)
            } else {
                lines.append([row])
            }
        }
    }

    @ViewBuilder
    private func box(_ row: DisplayRow) -> some View {
        let needsFix = !isStale && row.needsFix(credentials: credentials, failedRenewals: failedRenewals)
        let fix = needsFix ? { actions.fix(row.pool) } : nil
        Group {
            if row.isBalance {
                BalanceBox(row: row, isStale: isStale, fix: fix)
            } else {
                WindowBox(row: row, isStale: isStale, fix: fix)
            }
        }
        .opacity(isStale ? 0.6 : 1)
    }

    private var header: some View {
        HStack(spacing: 8) {
            Text("Quota").font(.system(size: 14, weight: .bold))
            Spacer()
            Text(poll.statusText(clock: clock))
                .font(.system(size: 12))
                .foregroundStyle(isStale ? RowColor.amber.color : .secondary)
            Button(action: actions.refresh) { Image(systemName: "arrow.clockwise").font(.system(size: 11)) }
                .buttonStyle(FlatButtonStyle())
                .accessibilityLabel("Refresh now")
        }
        .padding(.horizontal, 2)
    }

    private var footer: some View {
        HStack(spacing: 8) {
            Button("Logins…", action: actions.logins).buttonStyle(FlatButtonStyle())
            Button("Settings…", action: actions.settings).buttonStyle(FlatButtonStyle())
            Spacer()
            Button("Quit", action: actions.quit).buttonStyle(FlatButtonStyle(kind: .plain))
        }
    }
}
