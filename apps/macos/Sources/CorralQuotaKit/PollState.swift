import Foundation

public enum PollFailure: Error, Equatable, Sendable {
    case notConfigured, urlRefused, tokenUnreadable, tokenRefused, redirected, badReply, unreachable

    public var text: String {
        switch self {
        case .notConfigured: "Set the aggregator URL in Settings"
        case .urlRefused: "Aggregator URL not allowed"
        case .tokenUnreadable: "Read token not readable"
        case .tokenRefused: "Read token missing or refused"
        case .redirected: "Aggregator redirect refused"
        case .badReply: "Aggregator reply not understood"
        case .unreachable: "Aggregator unreachable"
        }
    }
}

/// The last good rows, and why the newest fetch failed if it did (APP-3).
public struct PollState: Equatable, Sendable {
    public private(set) var rows: [DisplayRow] = []
    public private(set) var lastSuccess: Date?
    public private(set) var failure: PollFailure?

    public init() {}

    public mutating func apply(_ result: Result<DisplayPayload, PollFailure>, at time: Date) {
        switch result {
        case .success(let payload):
            rows = payload.rows
            lastSuccess = time
            failure = nil
        case .failure(let reason):
            failure = reason
        }
    }

    public func statusText(clock: WallClock) -> String {
        let seen = lastSuccess.map(clock.time)
        if let failure {
            return failure.text + (seen.map { ", last seen \($0)" } ?? "")
        }
        return seen.map { "Updated \($0)" } ?? "Loading"
    }
}
