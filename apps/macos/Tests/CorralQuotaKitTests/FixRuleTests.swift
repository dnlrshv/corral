import Testing

@testable import CorralQuotaKit

@Suite("APP-4: Fix appears only when a person has to act")
struct FixRuleTests {
    @Test("APP-4: an expired or expiring login that cannot renew itself shows Fix", arguments: ["expired", "expiring"])
    func nonRenewable(state: String) throws {
        #expect(try row("a").needsFix(credentials: [credential(state: state)]))
    }

    @Test("APP-4: a renewable login renews itself, also after a rejected read", arguments: ["expired", "expiring"])
    func renewable(state: String) throws {
        let login = try credential(state: state, renewable: true)
        #expect(try !row("a").needsFix(credentials: [login]))
        #expect(try !row("a", extra: ["diagnostic": "auth_expired"]).needsFix(credentials: [login]))
    }

    @Test("APP-4, APP-23: a renewal that was tried and failed needs a person")
    func renewalFailed() throws {
        let login = try claude(state: "expired")
        #expect(try row("a").needsFix(credentials: [login], failedRenewals: [login.collector]))
        #expect(try !row("a").needsFix(credentials: [login], failedRenewals: ["source-b"]))
    }

    @Test("APP-4: unknown shows Fix only when the reading says the login was rejected")
    func unknown() throws {
        let login = try credential(kind: "codex-login", state: "unknown", error: "timeout")
        #expect(try !row("a", extra: ["diagnostic": "timeout"]).needsFix(credentials: [login]))
        #expect(try row("a", extra: ["diagnostic": "auth_expired"]).needsFix(credentials: [login]))
    }

    @Test("APP-4: a missing login shows Fix")
    func missing() throws {
        #expect(try row("a").needsFix(credentials: [credential(kind: "codex-login", state: "missing")]))
    }

    @Test("APP-4: a key the app cannot see needs nobody until a read fails for lack of it")
    func keyNotVisible() throws {
        let key = try credential(kind: "api-key", state: "missing")
        #expect(try !row("a").needsFix(credentials: [key]))
        #expect(try row("a", extra: ["diagnostic": "no_credential"]).needsFix(credentials: [key]))
    }

    @Test("APP-4: a credential diagnostic shows Fix, other diagnostics do not")
    func diagnostics() throws {
        let login = try credential(state: "ok")
        for (code, fix) in [("auth_expired", true), ("no_credential", true), ("rate_limited", false), ("timeout", false)] {
            let read = try row("a", extra: ["diagnostic": code])
            #expect(read.needsFix(credentials: [login]) == fix, "\(code)")
            #expect(read.needsFix(credentials: nil) == fix, "\(code) before the first check")
        }
    }

    @Test("APP-21a: an unmanaged pool offers no fix")
    func unmanaged() throws {
        let other = try credential(["b"], state: "ok")
        #expect(try !row("a", extra: ["diagnostic": "auth_expired"]).needsFix(credentials: [other]))
    }
}
