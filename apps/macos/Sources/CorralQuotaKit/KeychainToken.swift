import Foundation
import Security

/// The aggregator read token in the login keychain (APP-50, APP-54).
///
/// An ad-hoc signature changes with every build, so the item trusts `/usr/bin/security`
/// instead of the app, and the app reads it through that program.
public enum KeychainToken {
    public enum Reading: Equatable, Sendable {
        case found(String), absent, unreadable
    }

    static let service = "corral:aggregator-read"
    static let securityPath = "/usr/bin/security"

    public static func read() async -> Reading {
        let arguments = ["find-generic-password", "-s", service, "-w"]
        // The limit leaves time to answer a keychain prompt.
        guard case .success(let result) = await runProcess(securityPath, arguments, timeout: 60) else {
            return .unreadable
        }
        if result.status == 44 { return .absent }  // errSecItemNotFound
        guard result.status == 0, let token = clean(String(decoding: result.output, as: UTF8.self)) else {
            return .unreadable
        }
        return .found(token)
    }

    /// Printable ASCII only: anything else cannot be a bearer token.
    public static func clean(_ text: String) -> String? {
        let token = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let printable = token.utf8.allSatisfy { (0x21...0x7e).contains($0) }
        return token.isEmpty || !printable ? nil : token
    }

    /// Replaces the stored token. The value never appears on a command line.
    public static func save(_ token: String) -> Bool {
        let builder: any AccessBuilder = SecurityToolAccess()
        guard let access = builder.access() else { return false }
        let query: [CFString: Any] = [kSecClass: kSecClassGenericPassword, kSecAttrService: service]
        let removed = SecItemDelete(query as CFDictionary)
        guard removed == errSecSuccess || removed == errSecItemNotFound else { return false }
        let item = query.merging([
            kSecAttrAccount: "corral",
            kSecAttrLabel: service,
            kSecAttrAccess: access,
            kSecValueData: Data(token.utf8),
        ]) { $1 }
        return SecItemAdd(item as CFDictionary, nil) == errSecSuccess
    }
}

/// Access lists are deprecated without a replacement for items shared with another program.
/// Calling through a protocol keeps that one use from warning in every build.
private protocol AccessBuilder {
    func access() -> SecAccess?
}

private struct SecurityToolAccess: AccessBuilder {
    @available(macOS, deprecated: 10.15)
    func access() -> SecAccess? {
        var tool: SecTrustedApplication?
        guard SecTrustedApplicationCreateFromPath(KeychainToken.securityPath, &tool) == errSecSuccess,
            let tool
        else { return nil }
        var access: SecAccess?
        let status = SecAccessCreate(KeychainToken.service as CFString, [tool] as CFArray, &access)
        return status == errSecSuccess ? access : nil
    }
}
