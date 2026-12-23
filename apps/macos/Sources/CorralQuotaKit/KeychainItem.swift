import Foundation
import Security

/// A secret of the app in the login keychain (APP-24, APP-50, APP-54).
///
/// An ad-hoc signature changes with every build, so the item trusts `/usr/bin/security`
/// instead of the app, and the app reads it through that program.
public struct KeychainItem: Sendable {
    public enum Reading: Equatable, Sendable {
        case found(String), absent, unreadable
    }

    public static let aggregatorToken = KeychainItem(service: "corral:aggregator-read")

    /// The key of an `api-key` collector.
    public static func apiKey(collector: String) -> KeychainItem { KeychainItem(service: "corral:\(collector)") }

    let service: String
    static let securityPath = "/usr/bin/security"

    public func read() async -> Reading {
        let arguments = ["find-generic-password", "-s", service, "-w"]
        // The limit leaves time to answer a keychain prompt.
        guard case .success(let result) = await runProcess(Self.securityPath, arguments, timeout: 60) else {
            return .unreadable
        }
        if result.status == 44 { return .absent }  // errSecItemNotFound
        guard result.status == 0, let secret = Self.clean(String(decoding: result.output, as: UTF8.self)) else {
            return .unreadable
        }
        return .found(secret)
    }

    /// Printable ASCII only: anything else cannot be a token or a key.
    public static func clean(_ text: String) -> String? {
        let secret = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let printable = secret.utf8.allSatisfy { (0x21...0x7e).contains($0) }
        return secret.isEmpty || !printable ? nil : secret
    }

    /// The line that makes corral read this item (APP-30).
    public var configurationLine: String { "keychain_service: \(service)" }

    public enum StoreFailure: Error, Equatable, Sendable {
        case malformed, notWritten

        /// `secret` is what the user calls it, such as "key".
        public func text(_ secret: String) -> String {
            switch self {
            case .malformed: "This is not a valid \(secret). It must be one word of plain characters, without spaces."
            case .notWritten: "The \(secret) could not be written to the login keychain. Try again."
            }
        }
    }

    /// Replaces the stored secret and returns it as stored. Runs off the main thread, because
    /// the keychain may ask the user something first.
    public func store(_ text: String) async -> Result<String, StoreFailure> {
        guard let secret = Self.clean(text) else { return .failure(.malformed) }
        return await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(returning: write(secret) ? .success(secret) : .failure(.notWritten))
            }
        }
    }

    /// The value never appears on a command line.
    private func write(_ secret: String) -> Bool {
        let builder: any AccessBuilder = SecurityToolAccess()
        guard let access = builder.access(label: service) else { return false }
        let query: [CFString: Any] = [kSecClass: kSecClassGenericPassword, kSecAttrService: service]
        let removed = SecItemDelete(query as CFDictionary)
        guard removed == errSecSuccess || removed == errSecItemNotFound else { return false }
        let item = query.merging([
            kSecAttrAccount: "corral",
            kSecAttrLabel: service,
            kSecAttrAccess: access,
            kSecValueData: Data(secret.utf8),
        ]) { $1 }
        return SecItemAdd(item as CFDictionary, nil) == errSecSuccess
    }
}

/// Access lists are deprecated without a replacement for items shared with another program.
/// Calling through a protocol keeps that one use from warning in every build.
private protocol AccessBuilder {
    func access(label: String) -> SecAccess?
}

private struct SecurityToolAccess: AccessBuilder {
    @available(macOS, deprecated: 10.15)
    func access(label: String) -> SecAccess? {
        var tool: SecTrustedApplication?
        guard SecTrustedApplicationCreateFromPath(KeychainItem.securityPath, &tool) == errSecSuccess,
            let tool
        else { return nil }
        var access: SecAccess?
        let status = SecAccessCreate(label as CFString, [tool] as CFArray, &access)
        return status == errSecSuccess ? access : nil
    }
}
