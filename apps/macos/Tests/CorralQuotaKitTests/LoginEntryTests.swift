import Foundation
import Testing

@testable import CorralQuotaKit

@Suite("APP-20, APP-21, APP-21a: logins")
struct LoginEntryTests {
    private func entry(_ credential: Credential, rows: [DisplayRow] = []) throws -> LoginEntry {
        LoginEntry(credential, rows: rows, clock: try testClock())
    }

    @Test("APP-20: one bad entry does not lose the others, and an unknown state reads as unknown")
    func decoding() throws {
        let json = #"[{"collector": "a", "state": "new", "extra": 1}, 5, {"pools": []}, {"collector": "b", "state": "ok"}]"#
        let report = try Credential.decodeReport(Data(json.utf8))
        #expect(report.map(\.collector) == ["a", "b"])
        #expect(report.map(\.state) == [.unknown, .ok])
        #expect(throws: (any Error).self) { try Credential.decodeReport(Data("{}".utf8)) }
    }

    @Test("APP-21: each state has its own name", arguments: [
        ("ok", "OK"), ("expiring", "Expiring"), ("expired", "Expired"), ("missing", "Missing"), ("unknown", "Unknown"),
    ])
    func states(state: String, label: String) throws {
        #expect(try entry(credential(state: state)).state == label)
    }

    @Test("APP-21: a missing API key may be visible to corral's services only")
    func missingKey() throws {
        #expect(try entry(credential(kind: "api-key", state: "missing")).state == "Key not visible to the app")
    }

    @Test("APP-21: a renewable Claude login says when it ends and who renews it")
    func claudeRenewable() throws {
        let login = try entry(
            credential(state: "expiring", renewable: true, expires: "2030-05-14T22:10:00Z", hint: "team"))
        #expect(login.kind == "Claude sign-in, team")
        #expect(login.detail == "Ends 22:10, renews by itself")
        let later = try entry(credential(state: "ok", renewable: true, expires: "2030-05-15T11:45:00Z"))
        #expect(later.detail.hasPrefix("Ends tomorrow 11:45"))
    }

    @Test("APP-23: with keep fresh off, the text does not promise a renewal")
    func claudeNotKeptFresh() throws {
        let entries = LoginEntry.managed(
            [try claude(state: "expiring", expires: "2030-05-14T22:10:00Z")], rows: [], renewal: RenewalStatus(isAutomatic: false), clock: try testClock())
        #expect(entries.first?.detail == "Ends 22:10, Claude Code renews it when used")
    }

    @Test("APP-4, APP-23: a login whose renewal failed asks for a sign-in")
    func claudeRenewalFailed() throws {
        let login = try claude(state: "expired", expires: "2030-05-14T16:00:00Z")
        let entries = LoginEntry.managed(
            [login], rows: [], renewal: RenewalStatus(failed: [login.collector]), clock: try testClock())
        #expect(entries.first?.detail == "Ended 16:00, renewal failed, sign in again")
        #expect(entries.first?.color == .red)
    }

    @Test("APP-22: every login with a sign-in command offers Sign in, whatever the state", arguments: [
        "ok", "expiring", "expired", "missing", "unknown",
    ])
    func signInButton(state: String) throws {
        let login = try entry(credential(kind: "codex-login", state: state, login: ["argv": ["codex", "login"]]))
        #expect(login.action == .signIn && login.mainAction == nil)
        #expect(try entry(credential(kind: "command", state: state)).action == nil)
    }

    @Test("APP-23: Renew now appears for a renewable Claude login that has expired only")
    func renewButton() throws {
        for (state, renewable, action) in [
            ("expired", true, LoginAction.renew), ("expiring", true, nil), ("ok", true, nil),
            ("missing", true, nil), ("expired", false, nil),
        ] as [(String, Bool, LoginAction?)] {
            let login = try entry(claude(state: state, renewable: renewable))
            #expect(login.mainAction == action && login.action == .signIn, "\(state), \(renewable)")
        }
    }

    @Test("APP-24: an API key offers Set key only", arguments: ["ok", "expired", "missing"])
    func keyButton(state: String) throws {
        let key = try entry(credential(kind: "api-key", state: state))
        #expect(key.action == .setKey && key.mainAction == nil)
    }

    @Test("APP-21: an expired login without a refresh token needs a sign-in")
    func claudeExpired() throws {
        let login = try entry(credential(state: "expired", expires: "2030-05-14T16:00:00Z"))
        #expect(login.color == .red)
        #expect(login.detail == "Ended 16:00, needs a new sign-in")
    }

    @Test("APP-21: a login the provider rejected early is not described as ended")
    func claudeRejected() throws {
        let login = try entry(credential(state: "expired", expires: "2030-05-15T06:45:00Z", error: "auth_expired"))
        #expect(login.detail == "Rejected by the provider, needs a new sign-in")
    }

    @Test("APP-21: unknown names the failed read, never a login problem")
    func unknown() throws {
        let login = try entry(credential(kind: "bailian-login", state: "unknown", error: "timeout"))
        #expect(login.detail == "Last read timed out, may not be the login")
    }

    @Test("APP-21: a login is named after all the pools it feeds")
    func names() throws {
        let login = try entry(credential(["a", "b"], kind: "agy-login", state: "ok"), rows: [row("a"), row("b")])
        #expect(login.name == "A, B")
    }

    @Test("APP-21a: pools in no check entry are unmanaged, with the age of the last reading and the hint")
    func unmanaged() throws {
        let rows = [try row("a"), try row("b", extra: ["flag": "7h old"]), try row(nil)]
        let entries = LoginEntry.unmanaged([try credential(["a"], state: "ok")], rows: rows)
        #expect(entries.map(\.pools) == [["b"]])
        #expect(entries.first?.state == "Unmanaged")
        #expect(entries.first?.action == nil && entries.first?.mainAction == nil)
        #expect(entries.first?.detail == "Last reading 7h old, collected on another machine")
    }
}
