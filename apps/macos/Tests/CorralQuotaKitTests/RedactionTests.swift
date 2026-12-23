import Testing

@testable import CorralQuotaKit

@Suite("APP-52: redaction")
struct RedactionTests {
    /// Built at run time, so that no credential-shaped text is in the repository.
    private static let filler = String(repeating: "a1", count: 12)

    @Test("APP-52: credentials, addresses and account ids are removed", arguments: [
        "sk-" + "ant-" + filler, "gh" + "p_" + filler, "Bearer " + filler, "api_key=" + filler,
        #""access_token": ""# + filler + #"""#, "eyJ" + filler + "." + filler + "." + filler,
        "acct_" + filler, "12345678-1234-1234-1234-" + "123456789012", filler + filler,
    ])
    func secrets(text: String) {
        let shown = Redaction.redact("before \(text) after")
        #expect(!shown.contains("a1a1") && !shown.contains("1234"))
        #expect(shown.hasPrefix("before ") && shown.hasSuffix(" after"))
    }

    @Test("APP-52: an email address is removed")
    func email() {
        #expect(Redaction.redact("Signed in as person@example.com") == "Signed in as [redacted]")
    }

    @Test("APP-52: a URL loses its query string and user")
    func url() {
        #expect(Redaction.redact("GET https://quota.example.com/v1?key=x#y now") == "GET https://quota.example.com/v1 now")
        #expect(!Redaction.redact("https://user:pass@quota.example.com/v1").contains("pass"))
    }

    @Test("APP-52: ordinary labels are unchanged", arguments: [
        "Claude org", "~64% at reset", "$32.79", "team", "100% in 20d 16h", "Antigravity 3p", "claude-personal-2",
    ])
    func ordinary(text: String) {
        #expect(Redaction.redact(text) == text)
    }

    @Test("APP-52: labels and hints from outside are redacted when they are read")
    func decoded() throws {
        #expect(try row("a", extra: ["name": "person@example.com"]).name == "[redacted]")
        #expect(try credential(state: "ok", hint: "person@example.com").accountHint == "[redacted]")
    }
}
