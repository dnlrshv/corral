import Foundation

/// What the menu bar shows (APP-1, APP-3).
public enum MenuTitle: Equatable, Sendable {
    /// Nothing needs attention: a neutral icon without text.
    case icon
    case pool(text: String, color: RowColor)
    /// No pool can take work now.
    case full
    case unreachable

    public init(poll: PollState) {
        self = poll.failure == nil ? MenuTitle(rows: poll.rows) : .unreachable
    }

    public init(rows: [DisplayRow]) {
        let pools = rows.filter { $0.pool != nil }
        let usable = pools.filter(\.usable)
        guard !usable.isEmpty else {
            self = pools.isEmpty ? .icon : .full
            return
        }
        // Rows that tie on everything keep the display order.
        var urgent: DisplayRow?
        for row in usable where row.color == .red || row.color == .amber {
            if urgent.map({ row.isMoreUrgent(than: $0) }) ?? true { urgent = row }
        }
        self = urgent.map { .pool(text: "\($0.name) \($0.valueText)", color: $0.color) } ?? .icon
    }
}

extension DisplayRow {
    /// Red before amber, then the highest percent used, then the earliest exhaustion.
    fileprivate func isMoreUrgent(than other: DisplayRow) -> Bool {
        if color != other.color { return color == .red }
        let used = percent ?? -1
        let otherUsed = other.percent ?? -1
        if used != otherUsed { return used > otherUsed }
        return (exhaustsAt ?? .distantFuture) < (other.exhaustsAt ?? .distantFuture)
    }
}
