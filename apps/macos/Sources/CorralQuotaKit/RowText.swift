import Foundation

extension DisplayRow {
    /// The large value with its unit: `96%`, `$32.79` or `?`.
    public var valueText: String {
        isBalance || big == "?" ? big : big + "%"
    }

    public var resetText: String {
        reset.isEmpty || reset == "not started" ? reset : "resets \(reset)"
    }

    /// The line under a box: why the reading may be wrong, and how old it is.
    public var note: String? {
        guard let diagnostic else { return flag.isEmpty ? nil : flagText }
        let reason = diagnosticText(diagnostic)
        return isOld ? "\(reason), \(flag)" : reason
    }

    /// The display route reports a reading's age only in `flag`, once it is over 3 hours.
    var isOld: Bool { flag.hasSuffix(" old") }

    private var flagText: String {
        flag == "est." ? "Estimated" : flag.prefix(1).uppercased() + flag.dropFirst()
    }
}

/// Plain words for corral's diagnostic codes.
func diagnosticText(_ code: String) -> String {
    switch code {
    case "auth_expired": "Sign-in was rejected"
    case "no_credential": "No sign-in found"
    case "rate_limited": "Rate limited, numbers may lag"
    case "parse_error": "Last read was not understood"
    case "timeout": "Last read timed out"
    case "no_quota_data": "No quota data"
    default: "Last read failed"
    }
}
