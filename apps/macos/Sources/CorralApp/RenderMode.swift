import CorralQuotaKit
import SwiftUI

/// Draws one view from files into a PNG, without the network, the keychain or other programs:
/// `CorralApp --render <popover|logins|fixes|titles> --display <json> --check <json>
/// --appearance <light|dark> --out <png>`.
@MainActor
enum RenderMode {
    private struct Failure: Error { let text: String }

    static func run(_ arguments: [String]) -> Int32 {
        do {
            try render(options(arguments))
            return 0
        } catch {
            let text = (error as? Failure)?.text ?? "could not read the input or write the image"
            FileHandle.standardError.write(Data("CorralApp: \(text)\n".utf8))
            return 2
        }
    }

    private static func options(_ arguments: [String]) throws -> [String: String] {
        let known = ["--render", "--display", "--check", "--appearance", "--out"]
        guard arguments.count.isMultiple(of: 2) else { throw Failure(text: "every option needs a value") }
        var options: [String: String] = [:]
        for index in stride(from: 0, to: arguments.count, by: 2) {
            guard known.contains(arguments[index]) else { throw Failure(text: "unknown option \(arguments[index])") }
            options[arguments[index]] = arguments[index + 1]
        }
        return options
    }

    private static func render(_ options: [String: String]) throws {
        func value(_ name: String) throws -> String {
            guard let value = options[name] else { throw Failure(text: "\(name) is missing") }
            return value
        }
        let display = try JSONDecoder().decode(DisplayPayload.self, from: contents(value("--display")))
        let credentials = try options["--check"].map { try Credential.decodeReport(contents($0)) }
        // The file's own time, so that the same files always give the same picture.
        let now = display.asOf ?? Date()
        var poll = PollState()
        poll.apply(.success(display), at: now)

        let view: AnyView
        let kind = try value("--render")
        switch kind {
        case "popover":
            view = AnyView(PopoverView(poll: poll, credentials: credentials, clock: WallClock(now: now)))
        case "logins", "fixes":
            _ = try value("--check")
            var logins = LoginsState(credentials: credentials, checkedAt: now)
            if kind == "fixes" { logins.progress = sampleProgress(credentials ?? []) }
            view = AnyView(
                LoginsView(logins: logins, rows: display.rows, clock: WallClock(now: now))
                    .frame(width: LoginsView.width))
        case "titles":
            view = AnyView(TitleStates(rows: display.rows))
        default: throw Failure(text: "--render takes popover, logins, fixes or titles")
        }

        let scheme: ColorScheme
        switch try value("--appearance") {
        case "light": scheme = .light
        case "dark": scheme = .dark
        default: throw Failure(text: "--appearance takes light or dark")
        }
        try png(view, scheme: scheme).write(to: URL(filePath: value("--out")))
    }

    /// The logins again, each at another point of a fix.
    private static func sampleProgress(_ credentials: [Credential]) -> [String: FixProgress] {
        let samples: [FixProgress] = [
            .working("Renewing…"),
            .problem(TerminalWindow.Outcome.denied.problem ?? "", command: "example"),
            .problem(CheckFailure.failed(status: 1).readingText),
        ]
        return Dictionary(zip(credentials.map(\.collector), samples)) { first, _ in first }
    }

    private static func contents(_ path: String) throws -> Data {
        guard let data = FileManager.default.contents(atPath: path) else { throw Failure(text: "cannot read \(path)") }
        return data
    }

    private static func png(_ view: AnyView, scheme: ColorScheme) throws -> Data {
        // System colours follow the application's appearance as well as the view's.
        NSApplication.shared.appearance = NSAppearance(named: scheme == .dark ? .darkAqua : .aqua)
        let renderer = ImageRenderer(
            content: view.background(Color(nsColor: .windowBackgroundColor)).environment(\.colorScheme, scheme))
        renderer.scale = 2
        guard let image = renderer.cgImage,
            let data = NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:])
        else { throw Failure(text: "nothing was drawn") }
        return data
    }
}

/// The title for the given rows, and for the parts of them that lead to each other state.
private struct TitleStates: View {
    let rows: [DisplayRow]

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            line("All rows", MenuTitle(rows: rows))
            line("Without the red pools", MenuTitle(rows: rows.filter { $0.color != .red }))
            line("Green pools only", MenuTitle(rows: rows.filter { $0.color == .green }))
            line("Only pools that cannot take work", MenuTitle(rows: rows.filter { !$0.usable }))
            line("Aggregator unreachable", .unreachable)
            line("All rows, icon only", MenuTitle(rows: rows), iconOnly: true)
        }
        .font(.system(size: 13))
        .padding(24)
    }

    private func line(_ caption: String, _ title: MenuTitle, iconOnly: Bool = false) -> some View {
        HStack(spacing: 24) {
            MenuTitleView(title: title, iconOnly: iconOnly)
                .frame(width: 240, height: 30, alignment: .trailing)
                .padding(.horizontal, 12)
                .card()
            Text(caption).frame(width: 240, alignment: .leading)
        }
    }
}
