import SwiftUI

/// The Logins and Settings windows. AppKit owns them, so neither opens at launch.
@MainActor
final class AppWindows {
    private let model: AppModel
    private var logins: NSWindow?
    private var settings: NSWindow?

    init(model: AppModel) {
        self.model = model
    }

    func showLogins() {
        let window = logins ?? makeWindow("Logins", LoginsWindow(model: model), resizable: true)
        logins = window
        present(window)
        Task { await model.checkAndRenew() }
    }

    func showSettings() {
        let window = settings ?? makeWindow("Settings", SettingsView(model: model), resizable: false)
        settings = window
        present(window)
    }

    private func makeWindow(_ title: String, _ content: some View, resizable: Bool) -> NSWindow {
        let window = NSWindow(contentViewController: NSHostingController(rootView: content))
        window.title = title
        window.styleMask = resizable ? [.titled, .closable, .miniaturizable, .resizable] : [.titled, .closable]
        window.isReleasedWhenClosed = false
        window.center()
        return window
    }

    private func present(_ window: NSWindow) {
        NSApplication.shared.activate()
        window.makeKeyAndOrderFront(nil)
    }
}
