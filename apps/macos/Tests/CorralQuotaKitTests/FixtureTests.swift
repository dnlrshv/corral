import Foundation
import Testing

@testable import CorralQuotaKit

@Suite("APP-1, APP-4, APP-21a: the render fixtures show every state")
struct FixtureTests {
    private func fixture(_ name: String) throws -> Data {
        let package = URL(filePath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        return try Data(contentsOf: package.appending(path: "Fixtures/\(name).json"))
    }

    @Test("APP-1, APP-4, APP-21a, APP-22 to APP-24: title, Fix, buttons and unmanaged pools")
    func states() throws {
        let rows = try JSONDecoder().decode(DisplayPayload.self, from: fixture("display")).rows
        let credentials = try Credential.decodeReport(fixture("check"))
        #expect(MenuTitle(rows: rows) == .pool(text: "Codex 91%", color: .red))
        #expect(rows.filter { $0.needsFix(credentials: credentials) }.map(\.pool) == ["claude-home"])
        let logins = LoginEntry.managed(credentials, rows: rows, clock: try testClock())
        #expect(logins.map(\.mainAction) == [.renew, nil, nil, nil, nil, nil, nil])
        #expect(logins.map(\.action) == [.signIn, .signIn, .signIn, .signIn, .signIn, .setKey, .setKey])
        #expect(LoginEntry.unmanaged(credentials, rows: rows).flatMap(\.pools) == ["qwen"])
    }
}
