import Foundation

/// Lets Claude Code renew its own stored login with the cheapest possible request (APP-23).
public struct ClaudeRenewal: Sendable {
    static let arguments = ["-p", "ok", "--model", "haiku"]
    let login: LoginCommand
    let timeout: TimeInterval

    public init?(_ credential: Credential, timeout: TimeInterval = 120) {
        guard credential.canRenew, let login = credential.login else { return nil }
        self.login = login
        self.timeout = timeout
    }

    /// Returns the exit status. It does not tell whether the login was renewed: at its
    /// weekly limit an account renews and still exits non-zero.
    public func run() async -> Result<Int32, ProcessFailure> {
        await run(environment: loginShellEnvironment())
    }

    func run(environment base: [String: String]) async -> Result<Int32, ProcessFailure> {
        var environment = base.merging(login.environment) { $1 }
        for name in login.claudeVariablesToUnset { environment[name] = nil }
        guard let claude = findProgram(login.argv[0], searchPath: environment["PATH"] ?? "") else {
            return .failure(.notStarted)
        }
        // An empty folder, so that no project's instructions or files are read.
        let folder = FileManager.default.temporaryDirectory.appending(path: "corral-renewal-\(UUID().uuidString)")
        do {
            try FileManager.default.createDirectory(
                at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        } catch { return .failure(.notStarted) }
        defer { try? FileManager.default.removeItem(at: folder) }
        return await runProcess(
            claude, Self.arguments, environment: environment, folder: folder, keepsOutput: false, timeout: timeout
        ).map(\.status)
    }
}
