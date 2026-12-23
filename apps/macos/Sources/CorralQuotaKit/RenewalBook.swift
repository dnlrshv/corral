import Foundation

public enum RenewalOutcome: Equatable, Sendable {
    /// `expires_at` moved or the login works again, whatever the command's exit status (APP-23).
    case renewed
    /// The renewal did not run to its end, which says nothing about the login.
    case inconclusive(ProcessFailure)
    /// The first renewal in a row that changed nothing. The network may not be back yet.
    case notYet
    /// The second one: a person has to act (APP-4).
    case failed

    /// What the login's row says; nil when it was renewed.
    public var problem: String? {
        switch self {
        case .renewed: nil
        case .inconclusive(.notStarted): "Claude Code was not found or could not be started"
        case .inconclusive(.timedOut): "Claude Code did not finish in time"
        case .notYet: "Claude Code did not renew it this time"
        case .failed: "Claude Code did not renew it, sign in again"
        }
    }
}

/// Decides which Claude logins to renew, and remembers which renewals failed (APP-4, APP-23).
public struct RenewalBook: Sendable {
    static let spacing: TimeInterval = 30 * 60
    /// Failed renewals in a row after which a person has to act.
    static let patience = 2

    /// Collectors that sign in with the same environment share one login.
    private typealias Login = [String: String]

    private struct Sighting {
        let login: Login?
        let expiresAt: Date?
        let isIdle: Bool
    }

    private var sightings: [String: Sighting] = [:]
    private var triedAt: [Login?: Date] = [:]
    private var failures: [Login?: Int] = [:]

    public init() {}

    /// Collectors whose login could not be renewed, so that a person has to act.
    public var failed: Set<String> {
        Set(sightings.filter { failures[$0.value.login, default: 0] >= Self.patience }.keys)
    }

    /// Takes in every successful check.
    public mutating func observe(_ credentials: [Credential]) {
        for credential in credentials where credential.kind == "claude-oauth" {
            let login = credential.login?.environment
            let previous = sightings[credential.collector]
            let isIdle = previous != nil && previous?.expiresAt == credential.expiresAt
            sightings[credential.collector] = Sighting(login: login, expiresAt: credential.expiresAt, isIdle: isIdle)
            if credential.state != .expired || (previous != nil && !isIdle) { failures[login] = nil }
        }
    }

    /// The next login to renew without being asked, or nil.
    public func due(_ credentials: [Credential], at now: Date) -> Credential? {
        credentials.first { credential in
            guard credential.canRenew, credential.expiresAt != nil,
                let sighting = sightings[credential.collector], sighting.isIdle
            else { return false }
            return triedAt[credential.login?.environment].map { now.timeIntervalSince($0) >= Self.spacing } ?? true
        }
    }

    public mutating func started(_ credential: Credential, at now: Date) {
        triedAt[credential.login?.environment] = now
    }

    /// Compares the login before a renewal with a check made after it.
    public mutating func finished(
        _ run: Result<Int32, ProcessFailure>, from before: Credential, to after: Credential
    ) -> RenewalOutcome {
        let hasMoved = after.expiresAt != nil && after.expiresAt != before.expiresAt
        guard after.state == .expired, !hasMoved else { return .renewed }
        if case .failure(let failure) = run { return .inconclusive(failure) }
        let login = before.login?.environment
        failures[login, default: 0] += 1
        return failures[login, default: 0] < Self.patience ? .notYet : .failed
    }
}
