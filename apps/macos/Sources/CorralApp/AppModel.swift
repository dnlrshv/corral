import CorralQuotaKit
import Foundation
import Observation
import os

/// What the last `corral quota check` said, and why the newest one failed if it did.
struct LoginsState {
    var credentials: [Credential]?
    var checkedAt: Date?
    var failure: CheckFailure?
    var isChecking = false
    /// The fix under way or just made, by collector.
    var progress: [String: FixProgress] = [:]
    var renewals = RenewalBook()

    /// The credential the newest check reported; nil when that check failed.
    func current(_ collector: String) -> Credential? {
        failure == nil ? credentials?.first { $0.collector == collector } : nil
    }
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
    /// While set, the stored token may not belong to the settings, so nothing is fetched.
    @ObservationIgnored private var isStoringToken = false
    /// Changes when a request in flight no longer matches the settings or the token.
    @ObservationIgnored private var revision = 0
    @ObservationIgnored private let checks = SharedCheck<[Credential]?>()
    @ObservationIgnored private var signIns = SignInWatch()
    @ObservationIgnored private var isRenewing = false
    @ObservationIgnored private let log = Logger(subsystem: "io.github.dnlrshv.corral", category: "renewal")

    func start() {
        repeating(every: .seconds(30)) { await $0.refreshDisplay() }
        repeating(every: .seconds(300)) { await $0.checkAndRenew() }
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
        while !isStoringToken {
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
            switch await KeychainItem.aggregatorToken.read() {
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

    /// Checks the logins, then renews the Claude ones that need it (APP-23).
    func checkAndRenew() async {
        let earlier = logins.progress
        let checked = await checkAfresh()
        // The outcome of an earlier fix gives way to the state just checked.
        logins.progress = logins.progress.filter { collector, shown in
            shown != earlier[collector] || shown.outlasts(checked?.first { $0.collector == collector })
        }
        guard !isRenewing else { return }
        isRenewing = true
        defer { isRenewing = false }
        // Each renewal is followed by a check, so the next choice is made on fresh states.
        while settings.keepsClaudeFresh, logins.failure == nil,
            let next = logins.renewals.due(logins.credentials ?? [], at: Date()), !isBusy(next.collector) {
            await renew(next.collector)
        }
    }

    /// The logins from a check that starts now, not from one already running; nil if it failed.
    @discardableResult
    private func checkAfresh() async -> [Credential]? {
        await checks.fresh { await self.checkLogins() }
    }

    private func checkLogins() async -> [Credential]? {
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
                logins.renewals.observe(credentials)
                return credentials
            case .failure(let failure):
                logins.failure = failure
                return nil
            }
        }
    }

    func focusLogin(ofPool pool: String?) {
        focusedLogin = pool.flatMap { pool in
            logins.credentials?.first { $0.pools.contains(pool) }?.collector
        }
    }

    /// Stores the token first and changes nothing if that fails. No poll can pair a new
    /// address with an old token or the reverse: none starts while the token is written, the
    /// result of an earlier one is dropped, and nothing below suspends after the write.
    func apply(_ new: AppSettings, newToken: String?) async -> KeychainItem.StoreFailure? {
        if let newToken {
            isStoringToken = true
            revision += 1
            let stored = await KeychainItem.aggregatorToken.store(newToken)
            isStoringToken = false
            switch stored {
            case .success(let secret): token = secret
            case .failure(let failure):
                Task { await refreshDisplay() }
                return failure
            }
        }
        if new.aggregatorURL != settings.aggregatorURL {
            poll = PollState()
            revision += 1
        }
        if new != settings {
            settings = new
            new.save(to: .standard)
            Task { await checkAndRenew() }
        }
        Task { await refreshDisplay() }
        return nil
    }
}

// MARK: - Fixes (APP-22 to APP-25)

extension AppModel {
    private func isBusy(_ collector: String) -> Bool {
        logins.progress[collector]?.isWorking ?? false
    }

    func signIn(_ collector: String) async {
        guard !isBusy(collector),
            // The command from an earlier check still works when the newest one failed.
            let command = logins.credentials?.first(where: { $0.collector == collector })?.signInText
        else { return }
        logins.progress[collector] = .working("Opening Terminal…")
        let problem = await TerminalWindow().open(command).problem
        logins.progress[collector] = problem.map { .problem($0, command: command) }
            ?? .note("Finish in Terminal, then come back to this window")
        // Also after a problem, because the command can be copied and run by hand.
        signIns.begin(collector, at: Date())
    }

    /// The user is back, perhaps from a sign-in in Terminal.
    func becameActive() async {
        for collector in signIns.waiting(at: Date()) where !isBusy(collector) {
            await readAgain(collector)
            signIns.settle(logins.current(collector))
        }
    }

    func renew(_ collector: String) async {
        guard !isBusy(collector) else { return }
        guard let before = logins.current(collector), let renewal = ClaudeRenewal(before) else {
            logins.progress[collector] = FixProgress.obstacle(to: nil)
            return
        }
        // A command offered for copying stays available unless the renewal works.
        let command = logins.progress[collector]?.command
        logins.progress[collector] = .working("Renewing…")
        logins.renewals.started(before, at: Date())
        let run = await renewal.run()
        let after = await checkAfresh()?.first { $0.collector == collector }
        log.info(
            """
            \(collector, privacy: .public): exit \((try? run.get()) ?? -1, privacy: .public), \
            expires \(after?.expiresAt?.formatted(.iso8601) ?? "unknown", privacy: .public)
            """)
        let problem = after.map { logins.renewals.finished(run, from: before, to: $0).problem }
            ?? FixProgress.obstacle(to: nil)?.text
        logins.progress[collector] = problem.map { .problem($0, command: command) }
        if problem == nil { await readAgain(collector) }
    }

    /// Stores an API key; the caller then shows the line for quota.yaml (APP-24).
    func storeKey(_ key: String, for collector: String) async -> KeychainItem.StoreFailure? {
        if case .failure(let failure) = await KeychainItem.apiKey(collector: collector).store(key) { return failure }
        Task { await readAgain(collector) }
        return nil
    }

    /// Checks the login, reads its quota past any hold-off, and shows both (APP-25).
    func readAgain(_ collector: String) async {
        guard !isBusy(collector) else { return }
        // A command offered for copying stays in the row until the login works.
        let offer = logins.progress[collector].flatMap { $0.command == nil ? nil : $0 }
        if offer == nil { logins.progress[collector] = .working("Checking…") }
        let credential = await checkAfresh()?.first { $0.collector == collector }
        if let offer, logins.progress[collector] != offer || offer.outlasts(credential) { return }
        if let obstacle = FixProgress.obstacle(to: credential) {
            logins.progress[collector] = obstacle
            return
        }
        logins.progress[collector] = .working("Reading quota…")
        let failure = await CorralCommand(settings: settings).collect(collector)
        await checkAfresh()
        await refreshDisplay()
        logins.progress[collector] = failure.map { .problem($0.readingText) }
    }
}
