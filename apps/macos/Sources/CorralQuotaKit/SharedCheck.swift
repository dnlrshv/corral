/// Runs one check at a time. Everyone who asks gets the result of a check that started after
/// they asked; those who ask while one is running share the next (APP-25).
@MainActor
public final class SharedCheck<Value: Sendable> {
    private var running: Task<Value, Never>?
    /// Created but not started, so it can still be joined.
    private var next: Task<Value, Never>?

    public init() {}

    public func fresh(_ check: @escaping @MainActor () async -> Value) async -> Value {
        if let next { return await next.value }
        let earlier = running
        let task = Task {
            _ = await earlier?.value
            running = next
            next = nil
            let value = await check()
            running = nil
            return value
        }
        next = task
        return await task.value
    }
}
