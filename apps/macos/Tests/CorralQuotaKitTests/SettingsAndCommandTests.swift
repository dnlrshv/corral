import Foundation
import Testing

@testable import CorralQuotaKit

@Suite("APP-20, APP-40, APP-52: settings and running corral")
struct SettingsAndCommandTests {
    private func settings(corral: String = "", config: String = "") -> AppSettings {
        var settings = AppSettings()
        settings.corralPath = corral
        settings.configPath = config
        return settings
    }

    /// An executable script in a new folder; the caller removes the folder.
    private func script(_ body: String) throws -> (folder: URL, path: String) {
        let folder = FileManager.default.temporaryDirectory.appending(path: "corral-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let file = folder.appending(path: "corral")
        try Data("#!/bin/sh\n\(body)\n".utf8).write(to: file)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: file.path())
        return (folder, file.path())
    }

    @Test("APP-40: settings are stored and read back; nothing is set at first")
    func roundTrip() throws {
        let name = "corral-test-\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        #expect(AppSettings(defaults: defaults) == AppSettings())
        var changed = settings(corral: "/opt/example/bin/corral", config: "/opt/example/quota.yaml")
        changed.aggregatorURL = "http://100.64.0.5:8787"
        changed.save(to: defaults)
        #expect(AppSettings(defaults: defaults) == changed)
    }

    @Test("APP-40, APP-50: a URL that may not receive the token is a problem; an empty one is not")
    func urlProblem() {
        var draft = AppSettings()
        #expect(draft.problem == nil)
        draft.aggregatorURL = "http://203.0.113.9"
        #expect(draft.problem != nil)
    }

    @Test("APP-40: a configuration file name that corral would misread is a problem")
    func configProblem() {
        #expect(settings(config: "/opt/example/quota.yaml").problem == nil)
        #expect(settings(config: "/opt/example/corral.yaml").problem == nil)
        #expect(settings(config: "/opt/example/other.yaml").problem != nil)
    }

    @Test("APP-20, APP-40: the check uses the configured file, or corral's default")
    func arguments() {
        #expect(CorralCommand(settings: settings()).arguments == ["quota", "check", "--json"])
        let configured = CorralCommand(settings: settings(config: "/opt/example/quota.yaml"))
        #expect(configured.arguments == ["quota", "--config=/opt/example/quota.yaml", "check", "--json"])
    }

    @Test("APP-40: corral is found on the PATH, unless a path is set")
    func locate() throws {
        let (folder, path) = try script("exit 0")
        defer { try? FileManager.default.removeItem(at: folder) }
        let directory = folder.path().trimmingSuffix("/")
        #expect(CorralCommand(settings: settings()).locate(searchPath: "/nonexistent:\(directory)") == path)
        #expect(CorralCommand(settings: settings()).locate(searchPath: "/nonexistent") == nil)
        #expect(CorralCommand(settings: settings(corral: path)).locate(searchPath: "") == path)
        #expect(CorralCommand(settings: settings(corral: "/nonexistent/corral")).locate(searchPath: directory) == nil)
    }

    @Test("APP-20: a report is read from corral's output")
    func report() async throws {
        let (folder, path) = try script(#"echo '[{"collector": "a", "pools": ["a"], "state": "ok"}]'"#)
        defer { try? FileManager.default.removeItem(at: folder) }
        let report = try await CorralCommand(settings: settings(corral: path)).check().get()
        #expect(report.map(\.collector) == ["a"])
    }

    @Test("APP-52: a failure never shows corral's own output")
    func failure() async throws {
        let (folder, path) = try script("echo private-detail; echo private-detail >&2; exit 2")
        defer { try? FileManager.default.removeItem(at: folder) }
        let result = await CorralCommand(settings: settings(corral: path)).check()
        #expect(result == .failure(.failed(status: 2)))
        #expect(!CheckFailure.failed(status: 2).text.contains("private-detail"))
    }

    @Test("APP-20: a check that hangs is stopped at the time limit")
    func timeLimit() async throws {
        let (folder, path) = try script("exec /bin/sleep 30")
        defer { try? FileManager.default.removeItem(at: folder) }
        let started = Date()
        let result = await CorralCommand(settings: settings(corral: path), checkTimeout: 0.5).check()
        #expect(result == .failure(.timedOut))
        #expect(Date().timeIntervalSince(started) < 25)
    }

    @Test("APP-50: only text that can be a bearer token is stored")
    func token() {
        #expect(KeychainToken.clean(" abc-123 \n") == "abc-123")
        #expect(KeychainToken.clean("  ") == nil)
        #expect(KeychainToken.clean("two words") == nil)
        #expect(KeychainToken.clean("a\r\nX-Header: b") == nil)
    }
}

extension String {
    fileprivate func trimmingSuffix(_ suffix: String) -> String {
        hasSuffix(suffix) ? String(dropLast(suffix.count)) : self
    }
}
