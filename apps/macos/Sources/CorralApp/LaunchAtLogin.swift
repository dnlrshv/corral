import ServiceManagement

/// macOS keeps this setting, so the app stores no copy (APP-40).
@MainActor
struct LaunchAtLogin {
    private(set) var isOn = SMAppService.mainApp.status == .enabled
    private(set) var note: String?

    mutating func refresh() {
        let status = SMAppService.mainApp.status
        isOn = status == .enabled
        note = status == .requiresApproval ? "Allow Corral in System Settings › General › Login Items." : nil
    }

    mutating func set(_ enabled: Bool) {
        do {
            if enabled { try SMAppService.mainApp.register() } else { try SMAppService.mainApp.unregister() }
            refresh()
        } catch {
            refresh()
            note = note ?? "macOS did not accept the change. Move Corral to Applications and try again."
        }
    }
}
