import Foundation

public enum RowColor: String, Sendable {
    case green, amber, red, grey
}

/// One pool as the aggregator's display route describes it (APP-10, APP-13, APP-14).
public struct DisplayRow: Decodable, Equatable, Sendable {
    public let isBalance: Bool
    public let name: String
    /// The window's name, such as `weekly`.
    public let window: String
    /// The large value: a percentage without its sign, a balance, or `?`.
    public let big: String
    public let percent: Int?
    public let color: RowColor
    public let reset: String
    public let pace: String
    public let paceColor: RowColor
    /// Usage of the 5-hour window when it runs beside the main one.
    public let fiveHourPercent: Int?
    public let pool: String?
    public let diagnostic: String?
    public let exhaustsAt: Date?
    public let flag: String
    /// False when the pool cannot take work now.
    public let usable: Bool

    private enum Key: String, CodingKey {
        case kind, name, win, big, pct, color, reset, pace, pc, p5, pool, diagnostic, flag, usable
        case exhaustsAt = "exhausts_at"
    }

    public init(from decoder: any Decoder) throws {
        let fields = try decoder.container(keyedBy: Key.self)
        pool = fields.lenient(String.self, .pool)
        guard let name = fields.text(.name) ?? pool.map(Redaction.redact) else {
            throw DecodingError.keyNotFound(
                Key.name, .init(codingPath: decoder.codingPath, debugDescription: "row without a name"))
        }
        self.name = name
        isBalance = fields.lenient(String.self, .kind) == "b"
        window = fields.text(.win) ?? ""
        percent = fields.percent(.pct)
        big = fields.text(.big) ?? percent.map(String.init) ?? "?"
        color = fields.lenient(String.self, .color).flatMap(RowColor.init) ?? .grey
        reset = fields.text(.reset) ?? ""
        pace = fields.text(.pace) ?? ""
        paceColor = fields.lenient(String.self, .pc).flatMap(RowColor.init) ?? .grey
        fiveHourPercent = fields.percent(.p5)
        diagnostic = fields.lenient(String.self, .diagnostic)
        exhaustsAt = fields.time(.exhaustsAt)
        flag = fields.text(.flag) ?? ""
        // An older aggregator sends no `usable` (APP-14).
        usable = fields.lenient(Bool.self, .usable) ?? ((percent ?? 0) < 100 && !(isBalance && color == .red))
    }
}

public struct DisplayPayload: Decodable, Equatable, Sendable {
    public let asOf: Date?
    public let rows: [DisplayRow]

    private enum Key: String, CodingKey {
        case version = "v"
        case asOf = "as_of"
        case rows
    }

    public init(from decoder: any Decoder) throws {
        let fields = try decoder.container(keyedBy: Key.self)
        guard try fields.decode(Int.self, forKey: .version) == 2 else {
            throw DecodingError.dataCorruptedError(
                forKey: .version, in: fields, debugDescription: "unsupported display version")
        }
        asOf = fields.time(.asOf)
        rows = try fields.decode([Lossy<DisplayRow>].self, forKey: .rows).compactMap(\.value)
    }
}
