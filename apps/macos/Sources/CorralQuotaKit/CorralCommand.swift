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

    /// The same for a quota reading (APP-25).
    public var readingText: String {
        switch self {
        case .failed(let status): "Quota could not be read again (exit \(status))."
        case .corralNotFound, .timedOut, .badReport: text
        }
    }
}

/// Runs corral on this Mac.
public struct CorralCommand: Sendable {
    let settings: AppSettings
    let checkTimeout: TimeInterval

    public init(settings: AppSettings, checkTimeout: TimeInterval = 90) {
        self.settings = settings
        self.checkTimeout = checkTimeout
    }

    public func check() async -> Result<[Credential], CheckFailure> {
        await run(["check", "--json"], timeout: checkTimeout).flatMap { output in
            (try? Credential.decodeReport(output)).map(Result.success) ?? .failure(.badReport)
        }
    }

    /// Reads one collector's quota now, past any hold-off after a failure (APP-25, APP-31).
    public func collect(_ collector: String) async -> CheckFailure? {
        // A collector may wait 120 s for its provider.
        switch await run(["collect", "--only=\(collector)", "--force"], timeout: 180) {
        case .success: nil
        case .failure(let failure): failure
        }
    }

    private func run(_ command: [String], timeout: TimeInterval) async -> Result<Data, CheckFailure> {
        // The collectors look for the provider CLIs on PATH, so corral gets the login shell's.
        let environment = await loginShellEnvironment()
        guard let corral = locate(searchPath: environment["PATH"] ?? "") else { return .failure(.corralNotFound) }
        switch await runProcess(corral, arguments(command), environment: environment, timeout: timeout) {
        case .failure(.notStarted): return .failure(.corralNotFound)
        case .failure(.timedOut): return .failure(.timedOut)
        case .success(let result):
            return result.status == 0 ? .success(result.output) : .failure(.failed(status: result.status))
        }
    }

    func arguments(_ command: [String]) -> [String] {
        ["quota"] + (settings.configPath.isEmpty ? [] : ["--config=\(expand(settings.configPath))"]) + command
    }

    func locate(searchPath: String) -> String? {
        guard !settings.corralPath.isEmpty else { return findProgram("corral", searchPath: searchPath) }
        // A configured path is never looked up on PATH.
        let path = expand(settings.corralPath)
        return path.hasPrefix("/") ? findProgram(path, searchPath: "") : nil
    }

    private func expand(_ path: String) -> String { (path as NSString).expandingTildeInPath }
}
