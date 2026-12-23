import Foundation
import Testing

@testable import CorralQuotaKit

@Suite("APP-1, APP-4, APP-21a: the render fixtures show every state")
struct FixtureTests {
    private func fixture(_ name: String) throws -> Data {
        let package = URL(filePath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        return try Data(contentsOf: package.appending(path: "Fixtures/\(name).json"))
    }

    @Test("APP-1, APP-4, APP-21a: title, Fix and unmanaged pools")
    func states() throws {
        let rows = try JSONDecoder().decode(DisplayPayload.self, from: fixture("display")).rows
        let credentials = try Credential.decodeReport(fixture("check"))
        #expect(MenuTitle(rows: rows) == .pool(text: "Codex 91%", color: .red))
        #expect(rows.filter { $0.needsFix(credentials: credentials) }.map(\.pool) == ["claude-home"])
        #expect(LoginEntry.unmanaged(credentials, rows: rows).flatMap(\.pools) == ["qwen"])
    }
}
