import Foundation

/// The provider's own sign-in command, as `corral quota check --json` reported it (APP-20, APP-22).
///
/// Decoding fails for anything but a program with plain arguments and variables that hold
/// absolute paths, because the command is typed into a shell.
public struct LoginCommand: Decodable, Equatable, Sendable {
    let argv: [String]
    let environment: [String: String]

    /// Inherited variables that would make Claude Code use another login than this one
    /// (APP-22, APP-23).
    var claudeVariablesToUnset: [String] {
        ["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"]
            + (environment["CLAUDE_CONFIG_DIR"] == nil ? ["CLAUDE_CONFIG_DIR"] : [])
    }

    private enum Key: String, CodingKey {
        case argv, env
    }

    public init(from decoder: any Decoder) throws {
        let fields = try decoder.container(keyedBy: Key.self)
        argv = try fields.decode([String].self, forKey: .argv)
        environment = try fields.decodeIfPresent([String: String].self, forKey: .env) ?? [:]
        guard let program = argv.first, Self.isProgram(program), argv.allSatisfy(Self.isTypeable),
            environment.allSatisfy({ Self.isName($0.key) && Self.isFolderPath($0.value) })
        else {
            throw DecodingError.dataCorrupted(
                .init(codingPath: decoder.codingPath, debugDescription: "refused sign-in command"))
        }
    }

    /// `env [-u NAME ...] NAME=value ... argv`, safe to type into a shell.
    func shellText(unsetting names: [String] = []) -> String {
        let unset = names.flatMap { ["-u", $0] }
        let set = environment.sorted { $0.key < $1.key }.map { "\($0.key)=\(Self.quote($0.value))" }
        return (["env"] + unset + set + argv.map(Self.quote)).joined(separator: " ")
    }

    static func quote(_ text: String) -> String {
        if text.range(of: #"\A[A-Za-z0-9_./:-]+\z"#, options: .regularExpression) != nil { return text }
        return "'" + text.replacingOccurrences(of: "'", with: #"'\''"#) + "'"
    }

    /// An absolute path or a bare name. `env` would read a word with `=` as a variable.
    private static func isProgram(_ text: String) -> Bool {
        if text.hasPrefix("/") { return !text.contains("=") }
        return text.range(of: #"\A[A-Za-z0-9_][A-Za-z0-9_.+-]*\z"#, options: .regularExpression) != nil
    }

    private static func isName(_ text: String) -> Bool {
        text.range(of: #"\A[A-Za-z_][A-Za-z0-9_]*\z"#, options: .regularExpression) != nil
    }

    private static func isFolderPath(_ text: String) -> Bool {
        text.hasPrefix("/") && isTypeable(text)
    }

    /// Terminal types the command, and a control character is a key press even inside quotes.
    private static func isTypeable(_ text: String) -> Bool {
        let keys = CharacterSet.controlCharacters.union(.newlines)
        return !text.unicodeScalars.contains(where: keys.contains)
    }
}
