import Foundation

/// Decodes to nil instead of failing, so one bad element does not lose the others.
struct Lossy<Value: Decodable>: Decodable {
    let value: Value?

    init(from decoder: any Decoder) throws {
        value = try? Value(from: decoder)
    }
}

extension KeyedDecodingContainer {
    /// The value, or nil when it is absent, null or of another type.
    func lenient<Value: Decodable>(_ type: Value.Type, _ key: Key) -> Value? {
        (try? decodeIfPresent(type, forKey: key)) ?? nil
    }

    /// A percentage from 0 to 100, or nil. The display route uses -1 for "no value".
    func percent(_ key: Key) -> Int? {
        guard let number = lenient(Double.self, key), number.isFinite, number >= 0 else { return nil }
        return Int(min(number, 100).rounded())
    }

    func time(_ key: Key) -> Date? {
        lenient(String.self, key).flatMap(parseISOTime)
    }

    /// Text from outside, safe to show (APP-52).
    func text(_ key: Key) -> String? {
        lenient(String.self, key).map(Redaction.redact)
    }
}

/// Parses ISO 8601 with any number of fractional digits; corral writes microseconds.
func parseISOTime(_ text: String) -> Date? {
    let fraction = text.range(of: #"\.\d+"#, options: .regularExpression)
    var whole = text
    var seconds = 0.0
    if let fraction {
        seconds = Double("0" + text[fraction]) ?? 0
        whole.removeSubrange(fraction)
    }
    return ISO8601DateFormatter().date(from: whole)?.addingTimeInterval(seconds)
}
