import Foundation

/// Opens Terminal on a command (APP-22). The app never sees what happens in it.
public struct TerminalWindow: Sendable {
    public enum Outcome: Equatable, Sendable {
        case opened, denied, failed

        /// What to tell the user; nil when the window opened.
        public var problem: String? {
            switch self {
            case .opened: nil
            case .denied:
                "Corral may not control Terminal. Allow it in System Settings › Privacy & Security › Automation, or run the command yourself."
            case .failed: "Terminal could not be opened. Run the command yourself."
            }
        }
    }

    /// The command arrives as an argument, so it is never part of the script's source.
    static let script = """
        on run argv
            try
                tell application "Terminal"
                    do script (item 1 of argv)
                    activate
                end tell
            on error number code
                return code
            end try
            return 0
        end run
        """

    let osascript: String

    public init() { self.init(osascript: "/usr/bin/osascript") }

    init(osascript: String) { self.osascript = osascript }

    public func open(_ command: String) async -> Outcome {
        // The limit leaves time to answer the question whether Corral may control Terminal.
        let result = await runProcess(osascript, ["-e", Self.script, command], timeout: 150)
        guard case .success(let reply) = result, reply.status == 0 else { return .failed }
        switch String(decoding: reply.output, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines) {
        case "0": return .opened
        case "-1743": return .denied  // errAEEventNotPermitted
        default: return .failed
        }
    }
}
