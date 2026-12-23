import CorralQuotaKit
import Foundation
import Observation

/// What the last `corral quota check` said, and why the newest one failed if it did.
struct LoginsState {
    var credentials: [Credential]?
    var checkedAt: Date?
    var failure: CheckFailure?
    var isChecking = false
}

@MainActor
@Observable
final class AppModel {
    private(set) var settings = AppSettings(defaults: .standard)
    private(set) var poll = PollState()
    private(set) var logins = LoginsState()
    /// The login that "Fix" pointed at.
    private(set) var focusedLogin: String?

    @ObservationIgnored private let client = AggregatorClient()
    @ObservationIgnored private var token: String?
    @ObservationIgnored private var isFetching = false
    /// Changes when a request in flight no longer matches the settings or the token.
    @ObservationIgnored private var revision = 0

    func start() {
        repeating(every: .seconds(30)) { await $0.refreshDisplay() }
        repeating(every: .seconds(300)) { await $0.checkLogins() }
    }

    private func repeating(every interval: Duration, _ work: @escaping @MainActor (AppModel) async -> Void) {
        Task { [weak self] in
            while let self {
                await work(self)
                try? await Task.sleep(for: interval)
            }
        }
    }

    func refreshDisplay() async {
        guard !isFetching else { return }
        isFetching = true
        defer { isFetching = false }
        while true {
            let started = revision
            let result = await fetch()
            if started == revision {
                poll.apply(result, at: Date())
                return
            }
        }
    }

    private func fetch() async -> Result<DisplayPayload, PollFailure> {
        guard !settings.aggregatorURL.isEmpty else { return .failure(.notConfigured) }
        guard let url = AggregatorURL(settings.aggregatorURL) else { return .failure(.urlRefused) }
        let started = revision
        if token == nil {
            switch await KeychainToken.read() {
            case .found(let stored):
                // A token saved meanwhile replaces this one.
                guard started == revision else { return .failure(.unreachable) }
                token = stored
            case .absent: break
            case .unreadable: return .failure(.tokenUnreadable)
            }
        }
        // `url` was read before the wait above, so check that it is still the configured one.
        guard started == revision else { return .failure(.unreachable) }
        let result = await client.fetch(url, token: token)
        if case .failure(.tokenRefused) = result { token = nil }
        return result
    }

    func checkLogins() async {
        guard !logins.isChecking else { return }
        logins.isChecking = true
        defer { logins.isChecking = false }
        while true {
            let used = settings
            let result = await CorralCommand(settings: used).check()
            guard used == settings else { continue }
            switch result {
            case .success(let credentials):
                logins.credentials = credentials
                logins.checkedAt = Date()
                logins.failure = nil
            case .failure(let failure):
                logins.failure = failure
            }
            return
        }
    }

    func focusLogin(ofPool pool: String?) {
        focusedLogin = pool.flatMap { pool in
            logins.credentials?.first { $0.pools.contains(pool) }?.collector
        }
    }

    /// Stores the token first and changes nothing if that fails. There is no suspension
    /// point in here, so no poll can pair a new address with an old token or the reverse.
    func apply(_ new: AppSettings, newToken: String?) -> Bool {
        if let newToken {
            guard let clean = KeychainToken.clean(newToken), KeychainToken.save(clean) else { return false }
            token = clean
            revision += 1
        }
        if new.aggregatorURL != settings.aggregatorURL {
            poll = PollState()
            revision += 1
        }
        if new != settings {
            settings = new
            new.save(to: .standard)
            Task { await checkLogins() }
        }
        Task { await refreshDisplay() }
        return true
    }
}
