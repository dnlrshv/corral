import Foundation
import Testing

@testable import CorralQuotaKit

@Suite("APP-23: keeping Claude logins fresh")
struct RenewalTests {
    private let now = parseISOTime("2030-05-14T21:00:00Z") ?? .distantPast

    /// A book that has seen the same logins in two checks.
    private func idleBook(_ credentials: [Credential]) -> RenewalBook {
        var book = RenewalBook()
        book.observe(credentials)
        book.observe(credentials)
        return book
    }

    @Test("APP-23: a login is renewed once two checks show the same end")
    func idle() throws {
        let login = try claude()
        var book = RenewalBook()
        #expect(book.due([login], at: now) == nil)
        book.observe([login])
        #expect(book.due([login], at: now) == nil)
        book.observe([login])
        #expect(book.due([login], at: now) == login)
    }

    @Test("APP-23: a login whose end moved since the previous check is in use and left alone")
    func moved() throws {
        let later = try claude(expires: "2030-05-14T20:40:00Z")
        var book = idleBook([try claude()])
        book.observe([later])
        #expect(book.due([later], at: now) == nil)
        book.observe([later])
        #expect(book.due([later], at: now) == later)
    }

    @Test("APP-23: other states, kinds and logins without a refresh token are never renewed")
    func notRenewable() throws {
        let command: [String: Any] = ["argv": ["claude"]]
        let logins = [
            try claude(state: "ok"), try claude(state: "expiring"), try claude(state: "missing"), try claude(state: "unknown"),
            try claude(state: "expired", renewable: false),
            try credential(kind: "codex-login", state: "expired", renewable: true, expires: "2030-05-14T16:00:00Z", login: command),
            try claude(state: "expired", program: "../claude"),
        ]
        for login in logins {
            #expect(idleBook([login]).due([login], at: now) == nil)
            #expect(ClaudeRenewal(login) == nil)
        }
    }

    @Test("APP-23: at most one renewal per 30 minutes and login")
    func spacing() throws {
        let first = try claude("a", env: ["CLAUDE_CONFIG_DIR": "/opt/example/a"])
        let second = try claude("b", env: ["CLAUDE_CONFIG_DIR": "/opt/example/b"])
        var book = idleBook([first, second])
        book.started(first, at: now)
        #expect(book.due([first, second], at: now) == second)
        #expect(book.due([first], at: now.addingTimeInterval(30 * 60 - 1)) == nil)
        #expect(book.due([first], at: now.addingTimeInterval(30 * 60)) == first)
    }

    @Test("APP-23: two collectors with the same login share the 30 minutes and the failures", arguments: [
        [:], ["CLAUDE_CONFIG_DIR": "/opt/example/a"],
    ])
    func sharedLogin(env: [String: String]) throws {
        let first = try claude("a", env: env)
        let second = try claude("b", env: env)
        var book = idleBook([first, second])
        book.started(first, at: now)
        #expect(book.due([first, second], at: now.addingTimeInterval(30 * 60 - 1)) == nil)
        #expect(book.due([first, second], at: now.addingTimeInterval(30 * 60)) == first)
        #expect(book.finished(.success(1), from: first, to: first) == .notYet)
        #expect(book.finished(.success(1), from: second, to: second) == .failed)
        #expect(book.failed == [first.collector, second.collector])
    }

    @Test("APP-23: a renewal succeeded when the end moved, however the command ended", arguments: [
        Result<Int32, ProcessFailure>.success(0), .success(1), .failure(.timedOut),
    ])
    func success(run: Result<Int32, ProcessFailure>) throws {
        let before = try claude()
        let after = try claude(state: "ok", expires: "2030-05-15T05:00:00Z")
        var book = idleBook([before])
        book.observe([after])
        #expect(book.finished(run, from: before, to: after) == .renewed)
        #expect(RenewalOutcome.renewed.problem == nil && book.failed.isEmpty)
    }

    @Test("APP-4, APP-23: the second failure in a row counts, until the login works or its end moves")
    func failure() throws {
        let login = try claude()
        for recovered in [try claude(state: "ok"), try claude(expires: "2030-05-14T20:00:00Z")] {
            var book = idleBook([login])
            #expect(book.finished(.success(1), from: login, to: login) == .notYet)
            #expect(book.failed.isEmpty)
            book.observe([login])
            #expect(book.finished(.success(0), from: login, to: login) == .failed)
            book.observe([login])
            #expect(book.failed == [login.collector])
            book.observe([recovered])
            #expect(book.failed.isEmpty)
            #expect(book.finished(.success(1), from: recovered, to: login) != .failed)
        }
    }

    @Test("APP-4, APP-23: a renewal that did not run to its end says nothing about the login", arguments: [
        ProcessFailure.notStarted, .timedOut,
    ])
    func inconclusive(failure: ProcessFailure) throws {
        let login = try claude()
        var book = idleBook([login])
        for _ in 1...3 {
            let outcome = book.finished(.failure(failure), from: login, to: login)
            #expect(outcome == .inconclusive(failure) && outcome.problem != nil)
        }
        #expect(book.failed.isEmpty)
        #expect(book.finished(.success(1), from: login, to: login) == .notYet)
    }

    @Test("APP-23: Claude Code runs in an empty folder that is removed, with the login's folder and no token")
    func run() async throws {
        let (folder, path) = try script(
            """
            { pwd; ls -A | wc -l | tr -d ' '; echo "$CLAUDE_CONFIG_DIR"; echo "$*"
              echo "[$CLAUDE_CODE_OAUTH_TOKEN$ANTHROPIC_API_KEY$ANTHROPIC_AUTH_TOKEN]"; } > "$0.log"
            exit 3
            """, name: "claude")
        defer { try? FileManager.default.removeItem(at: folder) }
        let login = try claude(state: "expired", env: ["CLAUDE_CONFIG_DIR": "/opt/example/it's $(x)"])
        let environment = [
            "PATH": "\((path as NSString).deletingLastPathComponent):/usr/bin:/bin", "CLAUDE_CODE_OAUTH_TOKEN": "x",
            "ANTHROPIC_API_KEY": "x", "ANTHROPIC_AUTH_TOKEN": "x",
        ]
        // A non-zero exit is not a failure to run; the end of the login decides.
        #expect(await ClaudeRenewal(login)?.run(environment: environment) == .success(3))
        let lines = try String(contentsOfFile: path + ".log", encoding: .utf8).split(separator: "\n").map(String.init)
        #expect(lines.dropFirst() == ["0", "/opt/example/it's $(x)", "-p ok --model haiku", "[]"])
        let used = try #require(lines.first)
        #expect(used.contains("corral-renewal-") && !FileManager.default.fileExists(atPath: used))
    }

    @Test("APP-23: an inherited folder is dropped when the login has none of its own")
    func inheritedFolder() async throws {
        let (folder, path) = try script(#"echo "[$CLAUDE_CONFIG_DIR]" > "$0.log""#, name: "claude")
        defer { try? FileManager.default.removeItem(at: folder) }
        let environment = ["PATH": "/usr/bin:/bin", "CLAUDE_CONFIG_DIR": "/opt/example/other"]
        #expect(await ClaudeRenewal(try claude(program: path))?.run(environment: environment) == .success(0))
        #expect(try String(contentsOfFile: path + ".log", encoding: .utf8) == "[]\n")
    }

    @Test("APP-23: a renewal that hangs is stopped, and a missing program is reported")
    func limits() async throws {
        let (folder, path) = try script("exec /bin/sleep 30", name: "claude")
        defer { try? FileManager.default.removeItem(at: folder) }
        let hanging = ClaudeRenewal(try claude(program: path), timeout: 0.5)
        #expect(await hanging?.run(environment: [:]) == .failure(.timedOut))
        let missing = ClaudeRenewal(try claude())
        #expect(await missing?.run(environment: ["PATH": "/nonexistent"]) == .failure(.notStarted))
    }
}
