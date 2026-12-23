import Foundation
import Network

/// A loopback HTTP server that gives every request the same reply and records what it received.
final class TestServer: Sendable {
    private let listener: NWListener
    private let requests = Recorder()

    init(status: String, headers: [String] = [], body: String = "") async throws {
        let parameters = NWParameters.tcp
        parameters.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: .any)
        listener = try NWListener(using: parameters)
        let head = ["HTTP/1.1 \(status)", "Content-Length: \(body.utf8.count)", "Connection: close"] + headers
        let reply = Data((head.joined(separator: "\r\n") + "\r\n\r\n" + body).utf8)
        listener.newConnectionHandler = { [requests] connection in
            connection.start(queue: .global())
            connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { data, _, _, _ in
                requests.add(String(decoding: data ?? Data(), as: UTF8.self))
                connection.send(content: reply, completion: .contentProcessed { _ in connection.cancel() })
            }
        }
        let (states, continuation) = AsyncStream.makeStream(of: NWListener.State.self)
        listener.stateUpdateHandler = { continuation.yield($0) }
        listener.start(queue: .global())
        for await state in states {
            if case .ready = state { break }
            if case .failed(let error) = state { throw error }
        }
    }

    var origin: String { "http://127.0.0.1:\(listener.port?.rawValue ?? 0)" }
    var received: [String] { requests.all }
    func stop() { listener.cancel() }
}

private final class Recorder: @unchecked Sendable {
    private let lock = NSLock()
    private var texts: [String] = []

    func add(_ text: String) { lock.withLock { texts.append(text) } }
    var all: [String] { lock.withLock { texts } }
}
