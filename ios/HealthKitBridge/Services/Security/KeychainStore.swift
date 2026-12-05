import Foundation
import Security

struct KeychainStore {
    let service: String

    enum CredentialAccessibility {
        case foregroundOnly
        case backgroundAfterFirstUnlock

        fileprivate var keychainValue: CFString {
            switch self {
            case .foregroundOnly: return kSecAttrAccessibleWhenUnlockedThisDeviceOnly
            case .backgroundAfterFirstUnlock: return kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
            }
        }
    }

    struct Credentials: Sendable, Equatable {
        let cloudflareClientID: String
        let cloudflareClientSecret: String
        let healthKitToken: String
    }

    func saveToken(_ token: String) throws {
        let data = Data(token.utf8)
        let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service]
        SecItemDelete(query as CFDictionary)
        var item = query
        item[kSecValueData as String] = data
        guard SecItemAdd(item as CFDictionary, nil) == errSecSuccess else { throw BridgeError.transport("Unable to save token securely.") }
    }

    func readToken() throws -> String {
        let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service, kSecReturnData as String: true]
        var result: AnyObject?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data,
              let token = String(data: data, encoding: .utf8) else { throw BridgeError.notConfigured }
        return token
    }

    func deleteToken() { SecItemDelete([kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service] as CFDictionary) }

    func saveCredentials(_ credentials: Credentials, accessibility: CredentialAccessibility = .foregroundOnly) throws {
        do {
            try save(credentials.cloudflareClientID, account: "cloudflare-client-id", accessibility: accessibility)
            try save(credentials.cloudflareClientSecret, account: "cloudflare-client-secret", accessibility: accessibility)
            try save(credentials.healthKitToken, account: "healthkit-origin-token", accessibility: accessibility)
        } catch {
            deleteCredentials()
            throw error
        }
    }

    /// Explicit H5 opt-in. H4 foreground/manual sync keeps the stronger default.
    func migrateToBackgroundCompatibleCredentials() throws {
        let credentials = try readCredentials()
        try saveCredentials(credentials, accessibility: .backgroundAfterFirstUnlock)
    }

    func readCredentials() throws -> Credentials {
        Credentials(
            cloudflareClientID: try read(account: "cloudflare-client-id"),
            cloudflareClientSecret: try read(account: "cloudflare-client-secret"),
            healthKitToken: try read(account: "healthkit-origin-token")
        )
    }

    func deleteCredentials() {
        ["cloudflare-client-id", "cloudflare-client-secret", "healthkit-origin-token"].forEach { account in
            SecItemDelete(query(account: account) as CFDictionary)
        }
    }

    private func query(account: String) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: account]
    }

    private func save(_ value: String, account: String, accessibility: CredentialAccessibility) throws {
        let item = query(account: account)
        SecItemDelete(item as CFDictionary)
        var record = item
        record[kSecValueData as String] = Data(value.utf8)
        record[kSecAttrAccessible as String] = accessibility.keychainValue
        guard SecItemAdd(record as CFDictionary, nil) == errSecSuccess else {
            throw BridgeError.transport("Unable to save credentials securely.")
        }
    }

    private func read(account: String) throws -> String {
        var item = query(account: account)
        item[kSecReturnData as String] = true
        var result: AnyObject?
        guard SecItemCopyMatching(item as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data,
              let value = String(data: data, encoding: .utf8) else {
            throw BridgeError.notConfigured
        }
        return value
    }
}
