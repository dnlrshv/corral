import Foundation
import Testing

@testable import CorralQuotaKit

@Suite("APP-2, APP-13, APP-14: display rows")
struct DisplayRowTests {
    @Test("APP-2: a row keeps the route's fields and colours, in the route's order")
    func fields() throws {
        let rows = try payload([
            rowFields("beta", "amber", percent: 84, extra: ["pace": "~88% at reset", "pc": "amber", "p5": 12]),
            rowFields("alpha"),
        ]).rows
        #expect(rows.map(\.pool) == ["beta", "alpha"])
        let first = rows[0]
        #expect(first.name == "Beta" && first.window == "weekly" && first.valueText == "84%")
        #expect(first.percent == 84 && first.color == .amber && first.fiveHourPercent == 12)
        #expect(first.resetText == "resets 3d" && first.pace == "~88% at reset" && first.paceColor == .amber)
    }

    @Test("APP-13: diagnostic and exhaustion time are read, microseconds included")
    func optionalFields() throws {
        let read = try row(
            "a", extra: ["diagnostic": "auth_expired", "exhausts_at": "2030-05-14T21:00:00.250000+00:00"])
        #expect(read.diagnostic == "auth_expired")
        let whole = try #require(parseISOTime("2030-05-14T21:00:00Z"))
        let time = try #require(read.exhaustsAt)
        #expect(abs(time.timeIntervalSince(whole) - 0.25) < 0.001)
    }

    @Test("APP-13: unknown keys, missing optional fields and wrong types are tolerated")
    func tolerant() throws {
        let read = try payload([["name": "Alpha", "future": ["x": 1], "pct": "many", "exhausts_at": 7]]).rows
        #expect(read.count == 1)
        #expect(read[0].pool == nil && read[0].percent == nil && read[0].exhaustsAt == nil)
        #expect(read[0].color == .grey && read[0].valueText == "?" && read[0].usable)
    }

    @Test("APP-2: one bad row does not lose the others")
    func badRow() throws {
        let rows = try payload([rowFields("alpha"), "text", ["pct": 5], NSNull(), rowFields("beta")]).rows
        #expect(rows.map(\.pool) == ["alpha", "beta"])
    }

    @Test("APP-2: extreme numbers do not crash", arguments: [1e300, -1e300, 250.0])
    func extremeNumbers(number: Double) throws {
        let percent = try row("a", extra: ["pct": number]).percent
        #expect(percent == (number < 0 ? nil : 100))
    }

    @Test("APP-10: another schema version is refused")
    func version() {
        #expect(throws: (any Error).self) {
            try JSONDecoder().decode(DisplayPayload.self, from: Data(#"{"v": 3, "rows": []}"#.utf8))
        }
    }

    @Test("APP-14: the aggregator's value wins over the percentage")
    func usableSent() throws {
        #expect(try !row("a", percent: 40, extra: ["usable": false]).usable)
        #expect(try row("a", percent: 100, extra: ["usable": true]).usable)
    }

    @Test("APP-14: without the field a row is unusable from 100 percent", arguments: [(99, true), (100, false)])
    func usableMissing(percent: Int, usable: Bool) throws {
        #expect(try row("a", percent: percent, extra: ["usable": NSNull()]).usable == usable)
    }

    @Test("APP-14: without the field an empty balance is unusable, a low one is not")
    func usableMissingBalance() throws {
        let fields: [String: Any] = ["kind": "b", "name": "A", "pool": "a", "big": "$0.00", "color": "red"]
        #expect(try !payload([fields]).rows[0].usable)
        #expect(try payload([fields.merging(["big": "$3.20", "color": "amber"]) { $1 }]).rows[0].usable)
    }

    @Test("APP-2: the note explains a diagnostic and gives the age of an old reading")
    func note() throws {
        #expect(try row("a").note == nil)
        #expect(try row("a", extra: ["flag": "est."]).note == "Estimated")
        #expect(try row("a", extra: ["diagnostic": "timeout", "flag": "timeout"]).note == "Last read timed out")
        #expect(try row("a", extra: ["diagnostic": "timeout", "flag": "7h old"]).note == "Last read timed out, 7h old")
    }
}
