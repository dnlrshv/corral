import Foundation
import Testing

@testable import CorralQuotaKit

@Suite("APP-1: menu-bar title")
struct MenuTitleTests {
    @Test("APP-1: red comes before amber, whatever the percentages")
    func redFirst() throws {
        let rows = [try row("alpha", "amber", percent: 99), try row("beta", "red", percent: 60), try row("gamma")]
        #expect(MenuTitle(rows: rows) == .pool(text: "Beta 60%", color: .red))
    }

    @Test("APP-1: within a colour the highest percent used wins, however soon others run out")
    func highestPercent() throws {
        let rows = [
            try row("alpha", "amber", percent: 95),
            try row("beta", "amber", percent: 20, extra: ["exhausts_at": "2030-05-20T00:00:00Z"]),
            try row("gamma", "amber", percent: 10, extra: ["exhausts_at": "2030-05-19T00:00:00Z"]),
        ]
        #expect(MenuTitle(rows: rows) == .pool(text: "Alpha 95%", color: .amber))
    }

    @Test("APP-1: equal percentages fall back to the earliest exhaustion, and none comes last")
    func exhaustionBreaksTie() throws {
        let rows = [
            try row("alpha", "amber"),
            try row("beta", "amber", extra: ["exhausts_at": "2030-05-20T00:00:00Z"]),
            try row("gamma", "amber", extra: ["exhausts_at": "2030-05-19T00:00:00Z"]),
        ]
        #expect(MenuTitle(rows: rows) == .pool(text: "Gamma 50%", color: .amber))
    }

    @Test("APP-1: a full tie keeps the display order")
    func fullTie() throws {
        let rows = [try row("alpha", "amber"), try row("beta", "amber")]
        #expect(MenuTitle(rows: rows) == .pool(text: "Alpha 50%", color: .amber))
    }

    @Test("APP-1, APP-14: a pool that cannot take work is skipped")
    func skipsUnusable() throws {
        let rows = [
            try row("alpha", "red", percent: 100, extra: ["usable": false]), try row("beta", "amber", percent: 96),
        ]
        #expect(MenuTitle(rows: rows) == .pool(text: "Beta 96%", color: .amber))
    }

    @Test("APP-1: all usable pools green shows the icon only, also beside a full pool")
    func allGreen() throws {
        #expect(MenuTitle(rows: [try row("alpha"), try row("beta")]) == .icon)
        let full = try row("gamma", "red", percent: 100, extra: ["usable": false])
        #expect(MenuTitle(rows: [try row("alpha"), full]) == .icon)
    }

    @Test("APP-1: no usable pool is full")
    func noneUsable() throws {
        let rows = [
            try row("alpha", "red", percent: 100, extra: ["usable": false]),
            try balance("beta", "$0.00", "red", usable: false),
        ]
        #expect(MenuTitle(rows: rows) == .full)
    }

    @Test("APP-1: a metered pool shows its balance")
    func meteredBalance() throws {
        #expect(MenuTitle(rows: [try balance("beta", "$3.20", "amber")]) == .pool(text: "Beta $3.20", color: .amber))
    }

    @Test("APP-1: a row without a pool is never chosen and never counts as full")
    func rowWithoutPool() throws {
        let old = try row(nil, "red", percent: 100)
        #expect(MenuTitle(rows: [old, try row("beta", "amber")]) == .pool(text: "Beta 50%", color: .amber))
        #expect(MenuTitle(rows: [old, try row("beta")]) == .icon)
        #expect(MenuTitle(rows: [old]) == .icon)
    }
}
