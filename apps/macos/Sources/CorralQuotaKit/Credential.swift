import Foundation

public enum CredentialState: String, Sendable {
    case ok, expiring, expired, missing, unknown
}

/// One entry of `corral quota check --json` (APP-20).
public struct Credential: Decodable, Equatable, Sendable {
    public let collector: String
    public let pools: [String]
    public let kind: String
    public let state: CredentialState
    public let renewable: Bool
    public let expiresAt: Date?
    public let accountHint: String?
    public let lastError: String?
    /// Nil when there is no sign-in command, or when it was refused.
    let login: LoginCommand?

    private enum Key: String, CodingKey {
        case collector, pools, kind, state, renewable, login
        case expiresAt = "expires_at"
        case accountHint = "account_hint"
        case lastError = "last_error"
    }

    public init(from decoder: any Decoder) throws {
        let fields = try decoder.container(keyedBy: Key.self)
        collector = try fields.decode(String.self, forKey: .collector)
        pools = fields.lenient([String].self, .pools) ?? []
        kind = fields.lenient(String.self, .kind) ?? ""
        state = fields.lenient(String.self, .state).flatMap(CredentialState.init) ?? .unknown
        renewable = fields.lenient(Bool.self, .renewable) ?? false
        expiresAt = fields.time(.expiresAt)
        accountHint = fields.text(.accountHint)
        lastError = fields.lenient(String.self, .lastError)
        login = fields.lenient(LoginCommand.self, .login)
    }

    public static func decodeReport(_ data: Data) throws -> [Credential] {
        try JSONDecoder().decode([Lossy<Credential>].self, from: data).compactMap(\.value)
    }

    /// Whether this state alone needs a person (APP-4).
    func needsPerson(renewalFailed: Bool) -> Bool {
        switch state {
        case .ok, .unknown: false
        case .expiring, .expired: !renewable || renewalFailed
        // Corral's services may load the key from an environment the app does not have.
        case .missing: kind != "api-key"
        }
    }
}
