import Foundation

public enum CheckFailure: Error, Equatable, Sendable {
    case corralNotFound, timedOut, failed(status: Int32), badReport

    /// Never contains the command's own output (APP-52).
    public var text: String {
        switch self {
        case .corralNotFound: "corral was not found. Install it or set its path in Settings."
        case .timedOut: "corral did not answer in time."
        case .failed(let status): "corral could not check the logins (exit \(status)). Check its configuration."
        case .badReport: "corral’s report was not understood. It may need an update."
        }
    }
}

/// Runs `corral quota check --json` on this Mac.
public struct CorralCommand: Sendable {
    let settings: AppSettings
    let checkTimeout: TimeInterval

    public init(settings: AppSettings, checkTimeout: TimeInterval = 90) {
        self.settings = settings
        self.checkTimeout = checkTimeout
    }

    public func check() async -> Result<[Credential], CheckFailure> {
        // The collectors look for the provider CLIs on PATH, so corral gets the login shell's.
        var environment = ProcessInfo.processInfo.environment
        if let path = await loginShellPath() { environment["PATH"] = path }
        guard let corral = locate(searchPath: environment["PATH"] ?? "") else { return .failure(.corralNotFound) }
        switch await runProcess(corral, arguments, environment: environment, timeout: checkTimeout) {
        case .failure(.notStarted): return .failure(.corralNotFound)
        case .failure(.timedOut): return .failure(.timedOut)
        case .success(let result):
            guard result.status == 0 else { return .failure(.failed(status: result.status)) }
            guard let report = try? Credential.decodeReport(result.output) else { return .failure(.badReport) }
            return .success(report)
        }
    }

    var arguments: [String] {
        let config = settings.configPath.isEmpty ? [] : ["--config=\(expand(settings.configPath))"]
        return ["quota"] + config + ["check", "--json"]
    }

    func locate(searchPath: String) -> String? {
        let candidates = settings.corralPath.isEmpty
            ? searchPath.split(separator: ":").map { "\($0)/corral" }
            : [expand(settings.corralPath)]
        return candidates.first { $0.hasPrefix("/") && FileManager.default.isExecutableFile(atPath: $0) }
    }

    private func expand(_ path: String) -> String { (path as NSString).expandingTildeInPath }

    /// An app started by launchd has only a minimal PATH.
    private func loginShellPath() async -> String? {
        let shell = ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh"
        let result = await runProcess(shell, ["-lc", "/usr/bin/printenv PATH"], timeout: 15)
        guard case .success(let output) = result, output.status == 0 else { return nil }
        // A profile may print before the command does.
        return String(decoding: output.output, as: UTF8.self).split(whereSeparator: \.isNewline).last.map(String.init)
    }
}
