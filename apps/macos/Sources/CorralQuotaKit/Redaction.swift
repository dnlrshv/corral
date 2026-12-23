import Foundation

/// Removes credentials, addresses and account ids from text before it is shown (APP-52).
public enum Redaction {
    private static let mark = "[redacted]"

    private static let rules: [(pattern: String, replacement: String)] = [
        (#"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)"#, mark),
        (#"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@"#, "$1\(mark)@"),
        (#"([A-Za-z][A-Za-z0-9+.-]*://[^\s?#]*)[?#]\S*"#, "$1"),
        (#"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"#, mark),
        (#"(?i)\bBearer\s+\S+"#, "Bearer \(mark)"),
        (#"(?i)([A-Z0-9_-]*(?:token|secret|password|api[_-]?key)["']?\s*[:=]\s*)["']?[^\s"',}]+["']?"#, "$1\(mark)"),
        (#"\b(?:sk-|gh[oprsu]_|github_pat_|xox[a-z]-|AKIA|AIza|glpat-|hf_|xai-|pat_|ya29\.)[A-Za-z0-9._-]{8,}"#, mark),
        (#"\beyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*"#, mark),
        (#"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b"#, mark),
        (#"(?i)\b(?:acct|account|org|user)[_-](?=[a-z0-9]*[0-9])[a-z0-9]{8,}\b"#, mark),
        // A long run that mixes letters and digits is an opaque identifier.
        (#"\b(?=[A-Za-z0-9_-]*[0-9])(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{32,}"#, mark),
    ]

    public static func redact(_ text: String) -> String {
        rules.reduce(text) { result, rule in
            result.replacingOccurrences(of: rule.pattern, with: rule.replacement, options: .regularExpression)
        }
    }
}
