import Foundation

/// Fetches the display route. Never logs, and never follows a redirect (APP-50, APP-52).
public struct AggregatorClient: Sendable {
    private static let maxBytes = 1 << 20
    private let session: URLSession

    public init() {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 10
        configuration.timeoutIntervalForResource = 15
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.httpShouldSetCookies = false
        // A system proxy would see the token of a plain HTTP request.
        configuration.connectionProxyDictionary = [:]
        session = URLSession(configuration: configuration)
    }

    public func fetch(_ url: AggregatorURL, token: String?) async -> Result<DisplayPayload, PollFailure> {
        var request = URLRequest(url: url.displayURL)
        if let token {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        guard let (data, response) = try? await session.data(for: request, delegate: RedirectRefuser()),
            let status = (response as? HTTPURLResponse)?.statusCode
        else { return .failure(.unreachable) }
        switch status {
        case 200:
            guard data.count <= Self.maxBytes,
                let payload = try? JSONDecoder().decode(DisplayPayload.self, from: data)
            else { return .failure(.badReply) }
            return .success(payload)
        case 300..<400: return .failure(.redirected)
        case 401, 403: return .failure(.tokenRefused)
        default: return .failure(.badReply)
        }
    }
}

final class RedirectRefuser: NSObject, URLSessionTaskDelegate, Sendable {
    func urlSession(
        _ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest
    ) async -> URLRequest? {
        nil
    }
}
