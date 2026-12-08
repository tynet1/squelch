import SwiftUI

/// "Midnight Teal", the same palette as the web UI (web/style.css).
enum Theme {
    static let bg = Color(hex: 0x070B14)
    static let surface = Color(hex: 0x0E1526)
    static let border = Color(hex: 0x1F2B47)
    static let accent = Color(hex: 0x2DD4BF)
    static let accentDim = Color(hex: 0x0F3B38)
    static let onAccent = Color(hex: 0x04201D)
    static let text = Color(hex: 0xE7EEFB)
    static let textDim = Color(hex: 0x8394B3)
    static let danger = Color(hex: 0xFB7185)
    static let warn = Color(hex: 0xFBBF24)
    static let blue = Color(hex: 0x7AA2FF)

    static let playGradient = LinearGradient(colors: [Color(hex: 0x2DD4BF), Color(hex: 0x38BDF8)],
                                             startPoint: .topLeading, endPoint: .bottomTrailing)
    static let heroGradient = LinearGradient(colors: [Color(hex: 0x13223F), surface],
                                             startPoint: .top, endPoint: .bottom)
    static let meterGradient = LinearGradient(colors: [Color(hex: 0x14B8A6), accent, Color(hex: 0x7DD3FC)],
                                              startPoint: .leading, endPoint: .trailing)
}

extension Color {
    init(hex: UInt32) {
        self.init(.sRGB,
                  red: Double((hex >> 16) & 0xFF) / 255,
                  green: Double((hex >> 8) & 0xFF) / 255,
                  blue: Double(hex & 0xFF) / 255)
    }
}

/// The rounded card every section sits in.
struct Card<Content: View>: View {
    var background: AnyShapeStyle = AnyShapeStyle(Theme.surface)
    @ViewBuilder var content: Content

    var body: some View {
        content
            .padding(16)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(background, in: RoundedRectangle(cornerRadius: 20, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 20, style: .continuous).stroke(Theme.border, lineWidth: 1))
    }
}

struct Pill: View {
    var text: String
    var color: Color

    var body: some View {
        Text(text)
            .font(.caption.weight(.semibold))
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .foregroundStyle(color)
            .background(color.opacity(0.15), in: Capsule())
    }
}
