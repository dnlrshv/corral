import CorralQuotaKit
import SwiftUI

extension RowColor {
    var color: Color {
        switch self {
        case .green: Color(nsColor: .systemGreen)
        case .amber: Color(nsColor: .systemOrange)
        case .red: Color(nsColor: .systemRed)
        case .grey: .secondary
        }
    }
}

extension View {
    /// The rounded panel behind a box or a group of rows.
    func card() -> some View {
        background(Color.primary.opacity(0.07), in: RoundedRectangle(cornerRadius: 9))
    }
}

/// A flat button. Pure SwiftUI, because `ImageRenderer` cannot draw AppKit's bordered one.
struct FlatButtonStyle: ButtonStyle {
    enum Kind { case normal, prominent, plain }
    var kind = Kind.normal
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .fontWeight(kind == .prominent ? .bold : .regular)
            .foregroundStyle(foreground)
            .padding(.horizontal, 11)
            .padding(.vertical, 4)
            .background(background, in: RoundedRectangle(cornerRadius: 6))
            .contentShape(Rectangle())
            .opacity(configuration.isPressed || !isEnabled ? 0.6 : 1)
    }

    private var foreground: Color {
        switch kind {
        case .normal: .primary
        case .prominent: .black
        case .plain: .secondary
        }
    }

    private var background: Color {
        switch kind {
        case .normal: .primary.opacity(0.12)
        case .prominent: RowColor.amber.color
        case .plain: .clear
        }
    }
}

@MainActor
func copy(_ text: String) {
    NSPasteboard.general.clearContents()
    NSPasteboard.general.setString(text, forType: .string)
}
