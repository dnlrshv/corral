import Foundation

/// What a button in a row of the Logins window does.
public enum LoginAction: Equatable, Sendable {
    case renew, signIn, setKey

    public var label: String {
        switch self {
        case .renew: "Renew now"
        case .signIn: "Sign in"
        case .setKey: "Set key"
        }
    }
}

extension Credential {
    /// The orange button: a renewal that can be made now (APP-23).
    var mainAction: LoginAction? { canRenew ? .renew : nil }

    /// The grey button, offered whatever the state (APP-22, APP-24).
    var action: LoginAction? {
        if kind == "api-key" { return .setKey }
        return login == nil ? nil : .signIn
    }

    /// Only once it has expired: before that, Claude Code would spend a request and keep the token.
    public var canRenew: Bool {
        kind == "claude-oauth" && renewable && login != nil && state == .expired
    }

    /// What Terminal runs for "Sign in" (APP-22).
    public var signInText: String? {
        login.map { $0.shellText(unsetting: kind == "claude-oauth" ? $0.claudeVariablesToUnset : []) }
    }
}

/// How a fix is going, shown in the login's row (APP-25).
public enum FixProgress: Equatable, Sendable {
    case working(String)
    case note(String)
    /// `command` is offered for copying.
    case problem(String, command: String? = nil)

    public var text: String {
        switch self {
        case .working(let text), .note(let text), .problem(let text, _): text
        }
    }

    public var isWorking: Bool {
        if case .working = self { true } else { false }
    }

    /// The command that the row offers for copying.
    public var command: String? {
        if case .problem(_, let command) = self { command } else { nil }
    }

    /// Whether the row keeps showing this after a check. `credential` is what that check
    /// said about the login, nil when it failed (APP-25).
    public func outlasts(_ credential: Credential?) -> Bool {
        if isWorking || credential == nil { return true }
        // The person may not have run the command yet.
        return command != nil && credential?.state != .ok
    }

    /// Why quota should not be read again yet, or nil when it can be (APP-25).
    ///
    /// Without a credential that the app can see, a read would only record a failure over
    /// the good reading of a service that has the key in its own environment.
    public static func obstacle(to credential: Credential?) -> FixProgress? {
        guard let credential else { return .problem("Not checked. Try “Check again”.") }
        guard credential.state == .missing else { return nil }
        return credential.kind == "api-key"
            ? .note("Waiting for the keychain_service line in quota.yaml")
            : .problem("No sign-in found yet")
    }
}

/// Sign-ins started in Terminal. The app cannot see them finish, so it looks each time the
/// user returns, until the login works or some time has passed (APP-22).
public struct SignInWatch: Sendable {
    static let patience: TimeInterval = 15 * 60
    private var started: [String: Date] = [:]

    public init() {}

    public mutating func begin(_ collector: String, at now: Date) {
        started[collector] = now
    }

    public mutating func waiting(at now: Date) -> [String] {
        started = started.filter { now.timeIntervalSince($0.value) < Self.patience }
        return started.keys.sorted()
    }

    public mutating func settle(_ credential: Credential?) {
        if let credential, credential.state == .ok { started[credential.collector] = nil }
    }
}
