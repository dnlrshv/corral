import Foundation
import Testing

@testable import CorralQuotaKit

@Suite("APP-3: polling state")
struct PollStateTests {
    @Test("APP-3: an unreachable aggregator keeps the rows and the time of the last success")
    func unreachable() throws {
        let clock = try testClock()
        var poll = PollState()
        #expect(poll.statusText(clock: clock) == "Loading")
        poll.apply(.success(try payload([rowFields("alpha", "red")])), at: clock.now)
        #expect(poll.statusText(clock: clock) == "Updated 21:00")

        poll.apply(.failure(.unreachable), at: clock.now.addingTimeInterval(30))
        #expect(poll.rows.count == 1)
        #expect(poll.lastSuccess == clock.now)
        #expect(poll.statusText(clock: clock) == "Aggregator unreachable, last seen 21:00")
        #expect(MenuTitle(poll: poll) == .unreachable)
    }

    @Test("APP-3: the next success clears the failure")
    func recovers() throws {
        let clock = try testClock()
        var poll = PollState()
        poll.apply(.failure(.unreachable), at: clock.now)
        #expect(poll.statusText(clock: clock) == "Aggregator unreachable")
        poll.apply(.success(try payload([rowFields("alpha")])), at: clock.now)
        #expect(poll.failure == nil)
        #expect(MenuTitle(poll: poll) == .icon)
    }
}
