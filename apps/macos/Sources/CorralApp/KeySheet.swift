import CorralQuotaKit
import SwiftUI

/// Takes an API key, then shows the line that makes corral use it (APP-24).
struct KeySheet: View {
    let name: String
    let line: String
    let store: (String) async -> KeychainItem.StoreFailure?
    let finish: () -> Void
    @State private var key = ""
    @State private var isStoring = false
    @State private var isStored = false
    @State private var problem: String?
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(isStored ? "Key stored" : "API key for \(name)").font(.system(size: 14, weight: .bold))
            if isStored { nextStep } else { entry }
        }
        .font(.system(size: 13))
        .padding(20)
        .frame(width: 440, alignment: .leading)
    }

    @ViewBuilder
    private var entry: some View {
        SecureField("Key", text: $key).onSubmit(save).disabled(isStoring)
        Text("Stored in your login keychain only. It replaces a key stored here before.")
            .font(.system(size: 12)).foregroundStyle(.secondary)
        if let problem { Text(problem).font(.system(size: 12)).foregroundStyle(RowColor.amber.color) }
        HStack {
            Spacer()
            Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction).disabled(isStoring)
            Button("Store key", action: save).keyboardShortcut(.defaultAction).disabled(key.isEmpty || isStoring)
        }
    }

    @ViewBuilder
    private var nextStep: some View {
        Text("Corral uses it once this line is in the collector’s settings in quota.yaml, in place of auth_env:")
        HStack {
            Text(line).font(.system(size: 12, design: .monospaced)).textSelection(.enabled)
            Spacer()
            Button("Copy") { copy(line) }
        }
        .padding(10)
        .card()
        HStack {
            Spacer()
            Button("Done") {
                finish()
                dismiss()
            }
            .keyboardShortcut(.defaultAction)
        }
    }

    private func save() {
        guard !key.isEmpty, !isStoring else { return }
        isStoring = true
        Task {
            let failure = await store(key)
            isStoring = false
            isStored = failure == nil
            problem = failure?.text("key")
            if isStored { key = "" }
        }
    }
}
