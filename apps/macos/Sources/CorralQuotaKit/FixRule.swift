import Foundation

extension DisplayRow {
    /// Whether the row shows "Fix": only when a person has to act (APP-4).
    ///
    /// `credentials` is nil until a check has succeeded on this Mac;
    /// `failedRenewals` holds the collectors whose login could not be renewed.
    public func needsFix(credentials: [Credential]?, failedRenewals: Set<String> = []) -> Bool {
        let rejected = diagnostic == "auth_expired" || diagnostic == "no_credential"
        guard let pool else { return false }
        guard let credentials else { return rejected }
        // An unmanaged pool's login lives elsewhere, so there is nothing to fix here (APP-21a).
        guard let credential = credentials.first(where: { $0.pools.contains(pool) }) else { return false }
        if credential.needsPerson(renewalFailed: failedRenewals.contains(credential.collector)) { return true }
        switch credential.state {
        case .ok, .missing, .unknown: return rejected
        case .expiring, .expired: return false
        }
    }
}
