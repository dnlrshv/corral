import Foundation

/// One line of the Logins window, in words (APP-21, APP-21a).
public struct LoginEntry: Equatable, Sendable, Identifiable {
    /// The collector, or the pool when it is unmanaged.
    public let id: String
    public let pools: [String]
    public let name: String
    public let kind: String
    public let state: String
    public let color: RowColor
    public let detail: String
    /// The orange button.
    public var mainAction: LoginAction?
    /// The grey button.
    public var action: LoginAction?

    public static func managed(
        _ credentials: [Credential], rows: [DisplayRow], renewal: RenewalStatus = RenewalStatus(), clock: WallClock
    ) -> [LoginEntry] {
        credentials.map { LoginEntry($0, rows: rows, renewal: renewal, clock: clock) }
    }

    /// Pools that no credential on this Mac feeds.
    public static func unmanaged(_ credentials: [Credential], rows: [DisplayRow]) -> [LoginEntry] {
        let known = Set(credentials.flatMap(\.pools))
        return rows.compactMap { row in
            guard let pool = row.pool, !known.contains(pool) else { return nil }
            let hint = "collected on another machine"
            return LoginEntry(
                id: "pool:\(pool)", pools: [pool], name: row.name, kind: "Collected elsewhere",
                state: "Unmanaged", color: .grey,
                detail: row.isOld ? "Last reading \(row.flag), \(hint)" : hint.prefix(1).uppercased() + hint.dropFirst())
        }
    }
}

/// What the app does about Claude logins that expire.
public struct RenewalStatus: Sendable {
    let isAutomatic: Bool
    let failed: Set<String>

    public init(isAutomatic: Bool = true, failed: Set<String> = []) {
        self.isAutomatic = isAutomatic
        self.failed = failed
    }
}

extension LoginEntry {
    init(_ credential: Credential, rows: [DisplayRow], renewal: RenewalStatus = RenewalStatus(), clock: WallClock) {
        let own = rows.filter { row in row.pool.map(credential.pools.contains) ?? false }
        let names = credential.pools.map { pool in
            own.first { $0.pool == pool }?.name ?? Redaction.redact(pool)
        }
        let hasFailed = renewal.failed.contains(credential.collector)
        let label = stateLabel(credential, renewalFailed: hasFailed)
        self.init(
            id: credential.collector, pools: credential.pools,
            name: names.isEmpty ? Redaction.redact(credential.collector) : names.joined(separator: ", "),
            kind: [kindLabel(credential.kind), credential.accountHint].compactMap(\.self).joined(separator: ", "),
            state: label.text, color: label.color,
            detail: credential.kind == "claude-oauth"
                ? claudeDetail(credential, isAutomatic: renewal.isAutomatic, renewalFailed: hasFailed, clock: clock)
                : credential.kind == "api-key" ? keyDetail(credential, rows: own) : loginDetail(credential),
            mainAction: credential.mainAction, action: credential.action)
    }
}

private func kindLabel(_ kind: String) -> String {
    switch kind {
    case "claude-oauth": "Claude sign-in"
    case "codex-login": "Codex sign-in"
    case "agy-login": "agy sign-in"
    case "bailian-login": "Bailian sign-in"
    case "api-key": "API key"
    case "command": "Command"
    default: "Other"
    }
}

private func stateLabel(_ credential: Credential, renewalFailed: Bool) -> (text: String, color: RowColor) {
    switch credential.state {
    case .ok: ("OK", .green)
    case .expiring: ("Expiring", .amber)
    case .expired: ("Expired", credential.renewable && !renewalFailed ? .amber : .red)
    case .missing: credential.kind == "api-key" ? ("Key not visible to the app", .grey) : ("Missing", .red)
    case .unknown: ("Unknown", .grey)
    }
}

private func claudeDetail(
    _ credential: Credential, isAutomatic: Bool, renewalFailed: Bool, clock: WallClock
) -> String {
    let renewal = !credential.renewable ? "then needs a new sign-in"
        : renewalFailed ? "renewal failed, sign in again"
        : isAutomatic ? "renews by itself" : "Claude Code renews it when used"
    guard credential.state != .missing else { return "No sign-in found" }
    guard credential.state != .unknown else { return loginDetail(credential) }
    guard let expiresAt = credential.expiresAt else {
        return credential.state == .expired ? "Rejected, \(renewal)" : "Signed in"
    }
    if credential.state != .expired { return "Ends \(clock.moment(expiresAt)), \(renewal)" }
    let past = expiresAt <= clock.now ? "Ended \(clock.moment(expiresAt))" : "Rejected by the provider"
    return "\(past), \(credential.renewable ? renewal : "needs a new sign-in")"
}

private func keyDetail(_ credential: Credential, rows: [DisplayRow]) -> String {
    switch credential.state {
    case .missing: return "Corral’s services may load it from their own environment"
    case .expired: return "Key rejected by the provider"
    case .unknown: return loginDetail(credential)
    case .ok, .expiring:
        if let error = credential.lastError { return diagnosticText(error) }
        return rows.contains { $0.isBalance && !$0.usable } ? "Key accepted, balance is empty" : "Key accepted"
    }
}

private func loginDetail(_ credential: Credential) -> String {
    switch credential.state {
    case .ok, .expiring:
        switch credential.pools.count {
        case ...1: "Last read worked"
        case 2: "One sign-in feeds both pools"
        default: "One sign-in feeds \(credential.pools.count) pools"
        }
    case .expired: "Needs a new sign-in"
    case .missing: "Program or its folder not found"
    case .unknown: "\(diagnosticText(credential.lastError ?? "")), may not be the login"
    }
}
