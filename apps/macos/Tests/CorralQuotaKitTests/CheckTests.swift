import Testing

@testable import CorralQuotaKit

@Suite("APP-25: checks after a fix")
@MainActor
struct CheckTests {
    /// Counts the checks and lets each one end only when told to.
    @MainActor
    private final class Checks {
        let shared = SharedCheck<Int>()
        private(set) var started = 0
        private var finish: CheckedContinuation<Void, Never>?

        func ask() -> Task<Int, Never> {
            Task { await shared.fresh { await self.check() } }
        }

        private func check() async -> Int {
            started += 1
            let number = started
            await withCheckedContinuation { finish = $0 }
            return number
        }

        func waitForStart(_ number: Int) async {
            while started < number || finish == nil { await Task.yield() }
        }

        func end() {
            finish?.resume()
            finish = nil
        }
    }

    @Test("APP-25: all who ask during a check get the next one, never the one already running")
    func sharedNext() async {
        let checks = Checks()
        let first = checks.ask()
        await checks.waitForStart(1)
        let second = checks.ask()
        let third = checks.ask()
        for _ in 1...20 { await Task.yield() }
        #expect(checks.started == 1)
        checks.end()
        #expect(await first.value == 1)
        await checks.waitForStart(2)
        // The second check is running by now, so this needs a third.
        let late = checks.ask()
        for _ in 1...20 { await Task.yield() }
        checks.end()
        #expect(await second.value == 2)
        #expect(await third.value == 2)
        await checks.waitForStart(3)
        checks.end()
        #expect(await late.value == 3)
        #expect(checks.started == 3)
    }

    @Test("APP-25: a finished fix gives way only to a check that succeeded")
    func finished() throws {
        for shown in [FixProgress.note("done"), .problem("no")] {
            #expect(shown.outlasts(nil))
            #expect(try !shown.outlasts(credential(state: "expired")))
        }
        #expect(try FixProgress.working("busy").outlasts(credential(state: "ok")))
    }

    @Test("APP-22, APP-25: a command to copy stays until the login works")
    func offeredCommand() throws {
        let offer = FixProgress.problem("no", command: "env true")
        #expect(offer.outlasts(nil))
        for state in ["expiring", "expired", "missing", "unknown"] {
            #expect(try offer.outlasts(credential(state: state)), "\(state)")
        }
        #expect(try !offer.outlasts(credential(state: "ok")))
    }
}
