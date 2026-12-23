import Foundation

public struct ProcessResult: Sendable {
    public let status: Int32
    public let output: Data
}

public enum ProcessFailure: Error, Equatable, Sendable {
    case notStarted, timedOut
}

/// Runs a program off the main thread, with a time limit. Its stderr is discarded, and its
/// stdout too unless `keepsOutput`.
public func runProcess(
    _ path: String, _ arguments: [String], environment: [String: String]? = nil, folder: URL? = nil,
    keepsOutput: Bool = true, timeout: TimeInterval
) async -> Result<ProcessResult, ProcessFailure> {
    await withCheckedContinuation { continuation in
        DispatchQueue.global(qos: .utility).async {
            continuation.resume(
                returning: runBlocking(
                    path, arguments, environment: environment, folder: folder, keepsOutput: keepsOutput,
                    timeout: timeout))
        }
    }
}

/// The app's environment with a login shell's PATH; an app started by launchd has only a minimal one.
func loginShellEnvironment() async -> [String: String] {
    var environment = ProcessInfo.processInfo.environment
    let shell = environment["SHELL"] ?? "/bin/zsh"
    let result = await runProcess(shell, ["-lc", "/usr/bin/printenv PATH"], timeout: 15)
    if case .success(let reply) = result, reply.status == 0,
        // A profile may print before the command does.
        let path = String(decoding: reply.output, as: UTF8.self).split(whereSeparator: \.isNewline).last {
        environment["PATH"] = String(path)
    }
    return environment
}

/// The executable for an absolute path or a bare name.
func findProgram(_ program: String, searchPath: String) -> String? {
    let candidates = program.contains("/") ? [program] : searchPath.split(separator: ":").map { "\($0)/\(program)" }
    return candidates.first { $0.hasPrefix("/") && FileManager.default.isExecutableFile(atPath: $0) }
}

private func runBlocking(
    _ path: String, _ arguments: [String], environment: [String: String]?, folder: URL?, keepsOutput: Bool,
    timeout: TimeInterval
) -> Result<ProcessResult, ProcessFailure> {
    let process = Process()
    process.executableURL = URL(filePath: path)
    process.arguments = arguments
    if let environment { process.environment = environment }
    if let folder { process.currentDirectoryURL = folder }
    process.standardInput = FileHandle.nullDevice
    process.standardError = FileHandle.nullDevice

    let pipe = Pipe()
    process.standardOutput = keepsOutput ? pipe : FileHandle.nullDevice
    let output = OutputBuffer()
    let closed = DispatchSemaphore(value: 0)
    pipe.fileHandleForReading.readabilityHandler = { handle in
        let chunk = handle.availableData
        if chunk.isEmpty {
            handle.readabilityHandler = nil
            closed.signal()
        } else {
            output.append(chunk)
        }
    }
    defer { pipe.fileHandleForReading.readabilityHandler = nil }

    let exited = DispatchSemaphore(value: 0)
    process.terminationHandler = { _ in exited.signal() }
    do { try process.run() } catch { return .failure(.notStarted) }
    guard exited.wait(timeout: .now() + timeout) == .success else {
        process.terminate()
        if exited.wait(timeout: .now() + 1) == .timedOut { kill(process.processIdentifier, SIGKILL) }
        return .failure(.timedOut)
    }
    // A background grandchild can hold the pipe open, so this wait is short.
    if keepsOutput { _ = closed.wait(timeout: .now() + 1) }
    return .success(ProcessResult(status: process.terminationStatus, output: output.data))
}

private final class OutputBuffer: @unchecked Sendable {
    /// Far above any real report; the rest of a runaway output is dropped.
    private static let limit = 4 << 20
    private let lock = NSLock()
    private var bytes = Data()

    func append(_ chunk: Data) { lock.withLock { if bytes.count < Self.limit { bytes.append(chunk) } } }
    var data: Data { lock.withLock { bytes } }
}
