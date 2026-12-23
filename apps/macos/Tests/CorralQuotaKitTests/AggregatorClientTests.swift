import Testing

@testable import CorralQuotaKit

@Suite("APP-3, APP-50: fetching the display route")
struct AggregatorClientTests {
    private let token = "not-a-real-value"

    private func fetch(_ server: TestServer) async throws -> Result<DisplayPayload, PollFailure> {
        await AggregatorClient().fetch(try #require(AggregatorURL(server.origin)), token: token)
    }

    @Test("APP-50: a redirect is refused and the token does not follow it", arguments: ["302 Found", "307 Temporary Redirect"])
    func redirect(status: String) async throws {
        let target = try await TestServer(status: "200 OK", body: #"{"v": 2, "rows": []}"#)
        let source = try await TestServer(status: status, headers: ["Location: \(target.origin)/v1/quota/display"])
        defer { target.stop(); source.stop() }
        #expect(try await fetch(source) == .failure(.redirected))
        #expect(source.received.count == 1)
        #expect(target.received.isEmpty)
    }

    @Test("APP-3, APP-50: the token goes to the display route of the configured origin")
    func success() async throws {
        let server = try await TestServer(status: "200 OK", body: #"{"v": 2, "rows": [{"name": "Alpha"}]}"#)
        defer { server.stop() }
        #expect(try await fetch(server).get().rows.map(\.name) == ["Alpha"])
        let request = try #require(server.received.first)
        #expect(request.hasPrefix("GET /v1/quota/display HTTP/1.1"))
        #expect(request.contains("Authorization: Bearer \(token)"))
    }

    @Test("APP-3: a refused token, a strange reply and no answer are told apart")
    func failures() async throws {
        let refusing = try await TestServer(status: "401 Unauthorized")
        #expect(try await fetch(refusing) == .failure(.tokenRefused))
        let strange = try await TestServer(status: "200 OK", body: "hello")
        #expect(try await fetch(strange) == .failure(.badReply))
        refusing.stop()
        strange.stop()
        let nobody = try #require(AggregatorURL("http://127.0.0.1:1"))
        #expect(await AggregatorClient().fetch(nobody, token: token) == .failure(.unreachable))
    }
}
