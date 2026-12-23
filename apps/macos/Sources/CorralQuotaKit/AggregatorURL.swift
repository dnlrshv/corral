import Foundation

/// An aggregator origin that may receive the read token (APP-50).
///
/// The same rule as corral's `endpoint.aggregator_url`: HTTPS, or HTTP to a literal
/// loopback or tailnet address. A name is refused for HTTP because DNS decides where it goes.
public struct AggregatorURL: Equatable, Sendable {
    public let origin: String
    let displayURL: URL

    public init?(_ text: String) {
        let pattern = #"^(https?)://(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(:[0-9]{1,5})?/?$"#
        let lowered = text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard lowered.count <= 2048,
            let expression = try? NSRegularExpression(pattern: pattern),
            let match = expression.firstMatch(in: lowered, range: NSRange(lowered.startIndex..., in: lowered)),
            let scheme = Range(match.range(at: 1), in: lowered).map({ String(lowered[$0]) }),
            var host = Range(match.range(at: 2), in: lowered).map({ String(lowered[$0]) })
        else { return nil }

        let port = Range(match.range(at: 3), in: lowered).map { String(lowered[$0]) } ?? ""
        if !port.isEmpty {
            guard let number = Int(port.dropFirst()), (1...65535).contains(number) else { return nil }
        }
        if scheme == "http" {
            // Pinned, so that name resolution cannot send the token elsewhere.
            if host == "localhost" { host = "127.0.0.1" }
            guard Self.isLoopbackOrTailnet(host) else { return nil }
        } else if host.hasPrefix("[") {
            guard Self.ipv6(host) != nil else { return nil }
        }
        let origin = "\(scheme)://\(host)\(port)"
        guard let url = URL(string: origin + "/v1/quota/display"), url.host() != nil else { return nil }
        self.origin = origin
        displayURL = url
    }

    private static func isLoopbackOrTailnet(_ host: String) -> Bool {
        if let bytes = ipv6(host) {
            return bytes == [UInt8](repeating: 0, count: 15) + [1]
        }
        guard let bytes = ipv4(host) else { return false }
        return bytes[0] == 127 || (bytes[0] == 100 && (64...127).contains(bytes[1]))
    }

    private static func ipv4(_ host: String) -> [UInt8]? {
        var bytes = [UInt8](repeating: 0, count: 4)
        return inet_pton(AF_INET, host, &bytes) == 1 ? bytes : nil
    }

    private static func ipv6(_ host: String) -> [UInt8]? {
        guard host.hasPrefix("["), host.hasSuffix("]") else { return nil }
        var bytes = [UInt8](repeating: 0, count: 16)
        return inet_pton(AF_INET6, String(host.dropFirst().dropLast()), &bytes) == 1 ? bytes : nil
    }
}
