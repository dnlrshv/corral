import Foundation
import Testing

@testable import CorralQuotaKit

@Suite("APP-22, APP-25: signing in")
struct SignInTests {
    private func login(_ argv: [String], _ env: [String: String] = [:], kind: String = "codex-login") throws -> Credential {
        try credential(kind: kind, state: "ok", login: ["argv": argv, "env": env])
    }

    /// Runs the text as Terminal's shell would and returns the words the program received.
    private func words(_ text: String, shell: String) async throws -> [String] {
        let output = try await runProcess(shell, ["-c", text], timeout: 20).get().output
        return String(decoding: output, as: UTF8.self).split(separator: "\0", omittingEmptySubsequences: false)
            .dropLast().map(String.init)
    }

    @Test("APP-22: the command sets the variables inline")
    func text() throws {
        let command = try login(["codex", "login"], ["CODEX_HOME": "/opt/example/codex"]).signInText
        #expect(command == "env CODEX_HOME=/opt/example/codex codex login")
    }

    @Test("APP-22: a Claude sign-in ignores tokens in the shell's environment")
    func claudeUnsets() throws {
        let command = try claude(env: ["CLAUDE_CONFIG_DIR": "/opt/example/claude work"]).signInText
        #expect(
            command == "env -u CLAUDE_CODE_OAUTH_TOKEN -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN "
                + "CLAUDE_CONFIG_DIR='/opt/example/claude work' claude auth login")
    }

    @Test("APP-22: a Claude login without a folder of its own also ignores an inherited one")
    func claudeDefaultFolder() throws {
        #expect(
            try claude().signInText == "env -u CLAUDE_CODE_OAUTH_TOKEN -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN "
                + "-u CLAUDE_CONFIG_DIR claude auth login")
    }

    @Test("APP-22: hostile paths reach the program unchanged and run nothing", arguments: ["/bin/sh", "/bin/zsh"])
    func hostilePaths(shell: String) async throws {
        let (folder, program) = try script(#"printf '%s\0' "$CODEX_HOME" "$@""#, name: "it's a $(program)")
        defer { try? FileManager.default.removeItem(at: folder) }
        for path in [
            "/opt/a b", "/opt/it's", #"/opt/"quoted""#, "/opt/$(touch marker)", "/opt/`touch marker`", "/opt/$HOME",
            "/opt/a;touch marker", "/opt/a&b|c>d", #"/opt/back\slash"#, "/opt/*?[a]", "/opt/~", "/opt/!!", "/opt/#x",
            "/opt/ü",
        ] {
            let command = try #require(try login([program, "login", path], ["CODEX_HOME": path]).signInText)
            #expect(try await words(command, shell: shell) == [path, "login", path])
        }
    }

    @Test("APP-22: a line break or another control character is refused, since Terminal would type it", arguments: [
        "/opt/a\nb", "/opt/a\rb", "/opt/a\u{3}b", "/opt/a\u{1b}b", "/opt/a\tb", "/opt/a\u{2028}b",
    ])
    func controlCharacters(path: String) throws {
        #expect(try login(["codex", "login"], ["CODEX_HOME": path]).signInText == nil)
        #expect(try login(["codex", path]).signInText == nil)
        #expect(try login([path]).signInText == nil)
    }

    @Test("APP-20, APP-22: a value that is not an absolute folder path is refused", arguments: [
        "", "relative/path", "~/x", "$HOME/x", "secret-value", " /opt/x",
    ])
    func notAPath(value: String) throws {
        #expect(try login(["codex", "login"], ["CODEX_HOME": value]).signInText == nil)
    }

    @Test("APP-22: a program that is neither an absolute path nor a bare name is refused", arguments: [
        "", "./codex", "bin/codex", "../codex", "~/codex", "-u", "A=b", "/opt/a=b/codex", "codex login", "codex;x", "$(x)",
    ])
    func notAProgram(program: String) throws {
        #expect(try login([program, "login"]).signInText == nil)
    }

    @Test("APP-22: a strange variable name or an empty command is refused, and the login is still listed")
    func strangeShapes() throws {
        for name in ["", "A B", "A=B", "-u", "1A", "A;x"] {
            #expect(try login(["codex"], [name: "/opt/x"]).signInText == nil, "\(name)")
        }
        #expect(try login([]).signInText == nil)
        #expect(try login([]).state == .ok)
    }

    @Test("APP-22: Terminal gets the command as an argument, not as script source")
    func terminalArguments() async throws {
        let (folder, path) = try script(#"printf '%s\0' "$@" > "$0.log"; echo 0"#, name: "osascript")
        defer { try? FileManager.default.removeItem(at: folder) }
        let command = #"env A='/opt/" & quit & "' codex"#
        #expect(await TerminalWindow(osascript: path).open(command) == .opened)
        let arguments = try String(contentsOfFile: path + ".log", encoding: .utf8).split(separator: "\0").map(String.init)
        #expect(arguments == ["-e", TerminalWindow.script, command])
    }

    @Test("APP-22: refused control of Terminal is told apart from other failures", arguments: [
        ("echo -1743", TerminalWindow.Outcome.denied), ("echo -600", .failed), ("exit 1", .failed),
    ])
    func terminalRefused(body: String, outcome: TerminalWindow.Outcome) async throws {
        let (folder, path) = try script(body, name: "osascript")
        defer { try? FileManager.default.removeItem(at: folder) }
        #expect(await TerminalWindow(osascript: path).open("env true") == outcome)
        #expect(outcome.problem != nil)
    }

    @Test("APP-22: a started sign-in is looked at on each return until the login works or time is up")
    func watch() throws {
        let now = try testClock().now
        var watch = SignInWatch()
        #expect(watch.waiting(at: now).isEmpty)
        watch.begin("source-a", at: now)
        watch.settle(try credential(state: "expired"))
        watch.settle(nil)
        #expect(watch.waiting(at: now.addingTimeInterval(60)) == ["source-a"])
        watch.settle(try credential(state: "ok"))
        #expect(watch.waiting(at: now.addingTimeInterval(60)).isEmpty)
        watch.begin("source-a", at: now)
        #expect(watch.waiting(at: now.addingTimeInterval(SignInWatch.patience)).isEmpty)
    }

    @Test("APP-25: quota is not read while the app cannot see the credential")
    func obstacle() throws {
        #expect(FixProgress.obstacle(to: nil) != nil)
        #expect(FixProgress.obstacle(to: try credential(kind: "api-key", state: "missing")) != nil)
        #expect(FixProgress.obstacle(to: try credential(kind: "codex-login", state: "missing")) != nil)
        for state in ["ok", "expiring", "expired", "unknown"] {
            #expect(FixProgress.obstacle(to: try credential(state: state)) == nil, "\(state)")
        }
    }
}
