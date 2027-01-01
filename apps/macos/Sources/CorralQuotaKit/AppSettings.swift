import Foundation

/// What the user configures (APP-40). The read token is in the keychain, not here.
public struct AppSettings: Equatable, Sendable {
    public var aggregatorURL = ""
    /// Empty means `corral` on a login shell's PATH.
    public var corralPath = ""
    /// Empty means corral's default configuration.
    public var configPath = ""
    /// Renew idle Claude logins (APP-23).
    public var keepsClaudeFresh = true
    /// The menu bar shows the icon alone, without the most urgent pool (APP-1).
    public var showsIconOnly = false

    public init() {}

    public init(defaults: UserDefaults) {
        aggregatorURL = defaults.string(forKey: "aggregatorURL") ?? ""
        corralPath = defaults.string(forKey: "corralPath") ?? ""
        configPath = defaults.string(forKey: "configPath") ?? ""
        keepsClaudeFresh = defaults.object(forKey: "keepsClaudeFresh") as? Bool ?? true
        showsIconOnly = defaults.bool(forKey: "showsIconOnly")
    }

    public func save(to defaults: UserDefaults) {
        defaults.set(aggregatorURL, forKey: "aggregatorURL")
        defaults.set(corralPath, forKey: "corralPath")
        defaults.set(configPath, forKey: "configPath")
        defaults.set(keepsClaudeFresh, forKey: "keepsClaudeFresh")
        defaults.set(showsIconOnly, forKey: "showsIconOnly")
    }

    /// The first thing to correct before saving, in words.
    public var problem: String? {
        if !aggregatorURL.isEmpty, AggregatorURL(aggregatorURL) == nil {
            return "The aggregator URL must use HTTPS, or HTTP to a loopback or tailnet IP address, without a path."
        }
        // `corral --config` reads quota.yaml beside the file it is given, so another name
        // would silently select a different file.
        if !configPath.isEmpty, !["quota.yaml", "corral.yaml"].contains((configPath as NSString).lastPathComponent) {
            return "The configuration file must be named quota.yaml or corral.yaml."
        }
        return nil
    }
}
