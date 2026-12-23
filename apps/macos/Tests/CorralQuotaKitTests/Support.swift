import Foundation

@testable import CorralQuotaKit

/// One window row as JSON fields; `extra` overrides or adds, and `NSNull` clears.
func rowFields(_ pool: String?, _ color: String = "green", percent: Int = 50, extra: [String: Any] = [:]) -> [String: Any] {
    var fields: [String: Any] = [
        "kind": "w", "name": pool?.capitalized ?? "Old", "win": "weekly", "big": "\(percent)", "pct": percent,
        "color": color, "reset": "3d", "pace": "", "pc": "grey", "p5": -1, "flag": "", "usable": true,
    ]
    fields["pool"] = pool
    return fields.merging(extra) { $1 }
}

func payload(_ rows: [Any]) throws -> DisplayPayload {
    let object: [String: Any] = ["v": 2, "as_of": "2030-05-14T21:00:00.123456Z", "rows": rows]
    return try JSONDecoder().decode(DisplayPayload.self, from: JSONSerialization.data(withJSONObject: object))
}

func row(_ pool: String?, _ color: String = "green", percent: Int = 50, extra: [String: Any] = [:]) throws -> DisplayRow {
    try payload([rowFields(pool, color, percent: percent, extra: extra)]).rows[0]
}

func balance(_ pool: String, _ big: String, _ color: String, usable: Bool = true) throws -> DisplayRow {
    try payload([["kind": "b", "name": pool.capitalized, "big": big, "color": color, "pool": pool, "usable": usable]]).rows[0]
}

func credential(
    _ pools: [String] = ["a"], kind: String = "claude-oauth", state: String, renewable: Bool = false,
    expires: String? = nil, hint: String? = nil, error: String? = nil, login: [String: Any]? = nil
) throws -> Credential {
    var fields: [String: Any] = [
        "collector": "source-\(pools[0])", "pools": pools, "kind": kind, "state": state, "renewable": renewable,
    ]
    fields["expires_at"] = expires
    fields["account_hint"] = hint
    fields["last_error"] = error
    fields["login"] = login
    return try Credential.decodeReport(JSONSerialization.data(withJSONObject: [fields]))[0]
}

/// A Claude login that has expired and can renew itself.
func claude(
    _ pool: String = "a", state: String = "expired", renewable: Bool = true, expires: String? = "2030-05-14T16:00:00Z",
    program: String = "claude", env: [String: String] = [:]
) throws -> Credential {
    try credential(
        [pool], state: state, renewable: renewable, expires: expires,
        login: ["argv": [program, "auth", "login"], "env": env])
}

/// An executable script in a new folder; the caller removes the folder.
func script(_ body: String, name: String = "corral") throws -> (folder: URL, path: String) {
    let folder = FileManager.default.temporaryDirectory.appending(path: "corral-test-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    let file = folder.appending(path: name)
    try Data("#!/bin/sh\n\(body)\n".utf8).write(to: file)
    try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: file.path(percentEncoded: false))
    return (folder, file.path(percentEncoded: false))
}

/// 14 May 2030, 21:00 UTC, with 24-hour times.
func testClock() throws -> WallClock {
    var calendar = Calendar(identifier: .gregorian)
    calendar.timeZone = .gmt
    return WallClock(
        now: parseISOTime("2030-05-14T21:00:00Z") ?? .distantPast, calendar: calendar,
        locale: Locale(identifier: "de_DE"))
}
