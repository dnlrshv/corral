import Foundation

/// Times as the user reads them, relative to a fixed "now".
public struct WallClock: Sendable {
    public let now: Date
    let calendar: Calendar
    let locale: Locale

    public init(now: Date = Date(), calendar: Calendar = .current, locale: Locale = .current) {
        self.now = now
        self.calendar = calendar
        self.locale = locale
    }

    public func time(_ date: Date) -> String {
        date.formatted(style(date: .omitted))
    }

    /// `23:02` today, `tomorrow 06:45`, `yesterday 19:10`, otherwise with the date.
    public func moment(_ date: Date) -> String {
        let days = calendar.dateComponents(
            [.day], from: calendar.startOfDay(for: now), to: calendar.startOfDay(for: date)).day
        switch days {
        case 0: return time(date)
        case 1: return "tomorrow \(time(date))"
        case -1: return "yesterday \(time(date))"
        default: return date.formatted(style(date: .abbreviated))
        }
    }

    private func style(date: Date.FormatStyle.DateStyle) -> Date.FormatStyle {
        Date.FormatStyle(
            date: date, time: .shortened, locale: locale, calendar: calendar, timeZone: calendar.timeZone)
    }
}
