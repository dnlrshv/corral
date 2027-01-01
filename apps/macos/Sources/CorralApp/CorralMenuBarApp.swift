import CorralQuotaKit
import SwiftUI

struct CorralMenuBarApp: App {
    @State private var model: AppModel
    private let windows: AppWindows

    init() {
        // The bundle sets LSUIElement; this covers a run without a bundle.
        NSApplication.shared.setActivationPolicy(.accessory)
        let model = AppModel()
        _model = State(initialValue: model)
        windows = AppWindows(model: model)
        model.start()
        // APP-22: the user may be back from a sign-in in Terminal.
        NotificationCenter.default.addObserver(
            forName: NSApplication.didBecomeActiveNotification, object: nil, queue: .main
        ) { _ in
            Task { @MainActor in await model.becameActive() }
        }
    }

    var body: some Scene {
        MenuBarExtra {
            PopoverWindow(model: model, windows: windows)
        } label: {
            MenuBarLabel(title: MenuTitle(poll: model.poll), iconOnly: model.settings.showsIconOnly)
        }
        .menuBarExtraStyle(.window)
    }
}

private struct PopoverWindow: View {
    let model: AppModel
    let windows: AppWindows
    @Environment(\.controlActiveState) private var activeState

    var body: some View {
        PopoverView(
            poll: model.poll, credentials: model.logins.credentials,
            failedRenewals: model.logins.renewals.failed,
            actions: PopoverActions(
                refresh: { Task { await model.refreshDisplay() } },
                fix: { pool in
                    model.focusLogin(ofPool: pool)
                    windows.showLogins()
                },
                logins: { windows.showLogins() },
                settings: { windows.showSettings() },
                quit: { NSApplication.shared.terminate(nil) }))
        // APP-3: fetch each time the popover opens. The view can outlive a close, so
        // becoming the key window counts as opening too; overlapping fetches are merged.
        .onAppear { Task { await model.refreshDisplay() } }
        .onChange(of: activeState) { _, state in
            if state == .key { Task { await model.refreshDisplay() } }
        }
    }
}
