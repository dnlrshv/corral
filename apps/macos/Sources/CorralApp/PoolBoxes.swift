import CorralQuotaKit
import SwiftUI

/// A subscription pool: percent used, bars, reset and pace.
struct WindowBox: View {
    let row: DisplayRow
    let isStale: Bool
    let fix: (() -> Void)?

    private var color: Color { isStale ? .secondary : row.color.color }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(row.name).fontWeight(.semibold).lineLimit(1)
                Spacer(minLength: 0)
                Text(row.window).font(.system(size: 11)).foregroundStyle(.secondary)
            }
            HStack(alignment: .bottom) {
                value
                Spacer(minLength: 0)
                if let fix { FixButton(action: fix) }
            }
            Bar(percent: row.percent ?? 0, height: 6, color: color)
            if let five = row.fiveHourPercent {
                HStack(spacing: 6) {
                    Text("5 h")
                    Bar(percent: five, height: 3, color: .secondary)
                    Text("\(five)%")
                }
                .font(.system(size: 11)).foregroundStyle(.secondary)
            }
            HStack(spacing: 8) {
                Text(row.resetText).foregroundStyle(.secondary)
                Spacer(minLength: 0)
                Text(row.pace).foregroundStyle(isStale ? .secondary : row.paceColor.color)
            }
            .font(.system(size: 11)).lineLimit(1)
            if let note = row.note {
                Text(note).font(.system(size: 11))
                    .foregroundStyle(row.diagnostic == nil || isStale ? .secondary : RowColor.amber.color)
            }
        }
        .padding(.horizontal, 11).padding(.top, 9).padding(.bottom, 10)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .card()
    }

    private var value: some View {
        HStack(alignment: .firstTextBaseline, spacing: 0) {
            Text(row.big).font(.system(size: 27, weight: .semibold))
            if row.valueText != row.big { Text("%").font(.system(size: 14, weight: .semibold)) }
        }
        .monospacedDigit()
        .foregroundStyle(color)
        .accessibilityElement(children: .combine)
    }
}

/// A metered pool: its balance.
struct BalanceBox: View {
    let row: DisplayRow
    let isStale: Bool
    let fix: (() -> Void)?

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            Text(row.name).fontWeight(.semibold)
            Spacer(minLength: 0)
            if let note = row.note {
                Text(row.flag == "est." ? row.flag : note).font(.system(size: 11)).foregroundStyle(.secondary)
            }
            Text(row.valueText)
                .font(.system(size: 17, weight: .semibold)).monospacedDigit()
                .foregroundStyle(isStale ? .secondary : row.color.color)
            if let fix { FixButton(action: fix) }
        }
        .lineLimit(1)
        .padding(.horizontal, 11).padding(.vertical, 8)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .card()
    }
}

private struct FixButton: View {
    let action: () -> Void

    var body: some View {
        Button("Fix", action: action)
            .buttonStyle(FlatButtonStyle(kind: .prominent))
            .font(.system(size: 12))
    }
}

private struct Bar: View {
    let percent: Int
    let height: CGFloat
    let color: Color

    var body: some View {
        Capsule().fill(Color.primary.opacity(0.15))
            .frame(height: height)
            .overlay {
                GeometryReader { space in
                    Rectangle().fill(color).frame(width: space.size.width * CGFloat(percent) / 100)
                }
            }
            .clipShape(Capsule())
            .accessibilityHidden(true)
    }
}
