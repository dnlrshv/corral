import CorralQuotaKit
import SwiftUI

/// The menu bar draws text in one colour only, so the title is drawn as an image.
struct MenuBarLabel: View {
    let title: MenuTitle
    var iconOnly = false

    var body: some View {
        Image(nsImage: image).accessibilityLabel(title.spokenText)
    }

    private var image: NSImage {
        let renderer = ImageRenderer(content: MenuTitleView(title: title, iconOnly: iconOnly))
        renderer.scale = 2
        let image = renderer.nsImage ?? NSImage()
        // A template follows the menu bar's own light or dark text colour.
        image.isTemplate = iconOnly || title.color == nil
        return image
    }
}

struct MenuTitleView: View {
    let title: MenuTitle
    var iconOnly = false

    var body: some View {
        let color = iconOnly ? nil : title.color
        HStack(spacing: 5) {
            GaugeIcon(isCrossedOut: title == .unreachable)
                .stroke(style: StrokeStyle(lineWidth: 1.6, lineCap: .round))
                .frame(width: 14, height: 14)
            if !iconOnly, let text = title.text { Text(text).font(.system(size: 13, weight: .semibold)) }
        }
        .foregroundStyle(color == nil ? .primary : title.badgeText)
        .opacity(title == .unreachable ? 0.55 : 1)
        .padding(.horizontal, color == nil ? 0 : 6)
        .padding(.vertical, color == nil ? 0 : 1)
        // Coloured text is hard to read over a wallpaper, so the colour is the background.
        .background(color ?? .clear, in: RoundedRectangle(cornerRadius: 5))
        .fixedSize()
    }
}

extension MenuTitle {
    fileprivate var text: String? {
        switch self {
        case .icon: nil
        case .pool(let text, _): text
        case .full: "full"
        case .unreachable: "–"
        }
    }

    fileprivate var color: Color? {
        switch self {
        case .icon, .unreachable: nil
        case .pool(_, let color): color.color
        case .full: RowColor.red.color
        }
    }

    fileprivate var badgeText: Color {
        switch self {
        case .pool(_, .red), .full: .white
        default: .black
        }
    }

    fileprivate var spokenText: String {
        switch self {
        case .icon: "Quota is fine"
        case .pool(let text, _): text
        case .full: "All pools are full"
        case .unreachable: "Quota is not available"
        }
    }
}

private struct GaugeIcon: Shape {
    let isCrossedOut: Bool

    func path(in rect: CGRect) -> Path {
        var path = Path()
        path.addArc(
            center: CGPoint(x: 7, y: 8.7), radius: 5.5,
            startAngle: .degrees(155), endAngle: .degrees(385), clockwise: false)
        path.move(to: isCrossedOut ? CGPoint(x: 3.5, y: 3.5) : CGPoint(x: 7, y: 9.5))
        path.addLine(to: isCrossedOut ? CGPoint(x: 10.5, y: 10.5) : CGPoint(x: 9.6, y: 6))
        return path
    }
}
