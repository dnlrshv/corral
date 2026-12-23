import CorralQuotaKit
import SwiftUI

/// APP-40.
struct SettingsView: View {
    let model: AppModel
    @State private var draft: AppSettings
    @State private var token = ""
    @State private var message = ""
    @State private var login = LaunchAtLogin()

    init(model: AppModel) {
        self.model = model
        _draft = State(initialValue: model.settings)
    }

    var body: some View {
        Form {
            Section("Aggregator") {
                TextField("URL", text: $draft.aggregatorURL, prompt: Text(verbatim: "http://127.0.0.1:8787"))
                SecureField("Read token", text: $token, prompt: Text("Leave empty to keep the stored one"))
            }
            Section("Corral") {
                TextField("Path to corral", text: $draft.corralPath, prompt: Text("Found on your login shell’s PATH"))
                TextField("Path to quota.yaml", text: $draft.configPath, prompt: Text("Corral’s default"))
                Text("Logins are checked on this Mac only. Remote hosts are not supported yet.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Section {
                Toggle("Open at login", isOn: Binding(get: { login.isOn }, set: { login.set($0) }))
                if let note = login.note { Text(note).font(.caption).foregroundStyle(.secondary) }
            }
            HStack {
                Text(message).foregroundStyle(.secondary)
                Spacer()
                Button("Save", action: save).keyboardShortcut(.defaultAction)
            }
        }
        .formStyle(.grouped)
        .frame(width: 480)
        .fixedSize(horizontal: false, vertical: true)
        .onAppear { login.refresh() }
    }

    private func save() {
        if let problem = draft.problem {
            message = problem
            return
        }
        guard model.apply(draft, newToken: token.isEmpty ? nil : token) else {
            message = "The token could not be stored in the keychain. Nothing else was changed."
            return
        }
        token = ""
        message = "Saved"
    }
}
