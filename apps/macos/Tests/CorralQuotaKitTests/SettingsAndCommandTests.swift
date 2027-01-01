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

    @Test("APP-40: settings are stored and read back; nothing is set at first")
    func roundTrip() throws {
        let name = "corral-test-\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        #expect(AppSettings(defaults: defaults) == AppSettings())
        var changed = settings(corral: "/opt/example/bin/corral", config: "/opt/example/quota.yaml")
        changed.aggregatorURL = "http://100.64.0.5:8787"
        changed.keepsClaudeFresh = false
        changed.showsIconOnly = true
        changed.save(to: defaults)
        #expect(AppSettings(defaults: defaults) == changed)
    }

    @Test("APP-23: Claude logins are kept fresh unless the user turns it off")
    func keepFreshDefault() {
        #expect(AppSettings().keepsClaudeFresh)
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
        #expect(CorralCommand(settings: settings()).arguments(["check", "--json"]) == ["quota", "check", "--json"])
        let configured = CorralCommand(settings: settings(config: "/opt/example/quota.yaml"))
        #expect(configured.arguments(["check", "--json"]) == ["quota", "--config=/opt/example/quota.yaml", "check", "--json"])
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

    @Test("APP-25, APP-31: a fix reads that collector again, past any hold-off")
    func collect() async throws {
        let (folder, path) = try script(#"printf '%s\n' "$@" > "$0.log""#)
        defer { try? FileManager.default.removeItem(at: folder) }
        #expect(await CorralCommand(settings: settings(corral: path)).collect("source-a") == nil)
        let arguments = try String(contentsOfFile: path + ".log", encoding: .utf8).split(separator: "\n")
        #expect(arguments == ["quota", "collect", "--only=source-a", "--force"])
    }

    @Test("APP-25, APP-52: a reading that fails is reported without corral's output")
    func collectFailure() async throws {
        let (folder, path) = try script("echo private-detail; exit 1")
        defer { try? FileManager.default.removeItem(at: folder) }
        let failure = await CorralCommand(settings: settings(corral: path)).collect("source-a")
        #expect(failure == .failed(status: 1))
        #expect(failure?.readingText == "Quota could not be read again (exit 1).")
    }

    @Test("APP-24, APP-30: a key has its own item, and the line names it")
    func keyItem() {
        #expect(KeychainItem.apiKey(collector: "source-a").service == "corral:source-a")
        #expect(KeychainItem.apiKey(collector: "source-a").configurationLine == "keychain_service: corral:source-a")
        #expect(KeychainItem.aggregatorToken.service == "corral:aggregator-read")
    }

    @Test("APP-24, APP-50: only text that can be a key or a token is stored")
    func token() {
        #expect(KeychainItem.clean(" abc-123 \n") == "abc-123")
        #expect(KeychainItem.clean("  ") == nil)
        #expect(KeychainItem.clean("two words") == nil)
        #expect(KeychainItem.clean("a\r\nX-Header: b") == nil)
    }

    /// Bad text is refused before the keychain is touched, so this writes nothing.
    @Test("APP-24, APP-50: a badly formed key is told apart from a failed write")
    func storeFailures() async {
        #expect(await KeychainItem(service: "corral:test").store("two words") == .failure(.malformed))
        let texts = [KeychainItem.StoreFailure.malformed, .notWritten].map { $0.text("key") }
        #expect(Set(texts).count == 2 && texts.allSatisfy { $0.contains("key") })
    }
}

extension String {
    fileprivate func trimmingSuffix(_ suffix: String) -> String {
        hasSuffix(suffix) ? String(dropLast(suffix.count)) : self
    }
}
