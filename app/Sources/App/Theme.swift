// Colours and type from the approved prototype (its CSS variables), dark and light.

import AppKit
import SwiftUI

extension Color {
    init(hex: UInt32, alpha: Double = 1) {
        self.init(.sRGB, red: Double((hex >> 16) & 0xFF) / 255, green: Double((hex >> 8) & 0xFF) / 255,
                  blue: Double(hex & 0xFF) / 255, opacity: alpha)
    }
}

struct Palette {
    var dark: Bool
    var panel: Color
    var edge: Color
    var edge2: Color
    var ink: Color
    var soft: Color
    var mute: Color
    var faint: Color
    var answer: Color
    var answerBg: Color
    var link: Color
    var live: Color
    let asked = Color(hex: 0xFFB547)
    let rec = Color(hex: 0xFF5A5F)
    let s1 = Color(hex: 0x7AD3FF)
    let s2 = Color(hex: 0xFF9DD2)
    let s3 = Color(hex: 0xB6F07A)
    let you = Color(hex: 0xFFD27A)
    /// Neutral fill used for chips, tabs and buttons (rgba(127,135,150,x)).
    func fill(_ a: Double) -> Color { Color(red: 127 / 255, green: 135 / 255, blue: 150 / 255, opacity: a) }

    static let darkPalette = Palette(
        dark: true, panel: Color(red: 22 / 255, green: 26 / 255, blue: 34 / 255, opacity: 0.74),
        edge: Color.white.opacity(0.10), edge2: Color.white.opacity(0.06),
        ink: Color(hex: 0xF4F6FA), soft: Color(hex: 0xC3CAD5), mute: Color(hex: 0x8790A0), faint: Color(hex: 0x5D6573),
        answer: Color(hex: 0x7C8CFF), answerBg: Color(hex: 0x7C8CFF, alpha: 0.14), link: Color(hex: 0x9FB2FF),
        live: Color(hex: 0x3DDC97))

    static let lightPalette = Palette(
        dark: false, panel: Color(red: 250 / 255, green: 251 / 255, blue: 253 / 255, opacity: 0.82),
        edge: Color(red: 20 / 255, green: 30 / 255, blue: 45 / 255, opacity: 0.12),
        edge2: Color(red: 20 / 255, green: 30 / 255, blue: 45 / 255, opacity: 0.07),
        ink: Color(hex: 0x141922), soft: Color(hex: 0x3B4452), mute: Color(hex: 0x6A7383), faint: Color(hex: 0x98A0AD),
        answer: Color(hex: 0x4F5FE8), answerBg: Color(hex: 0x4F5FE8, alpha: 0.09), link: Color(hex: 0x3C4FD6),
        live: Color(hex: 0x1E9E66))

    static func of(_ scheme: ColorScheme) -> Palette { scheme == .dark ? darkPalette : lightPalette }

    var recText: Color { dark ? Color(hex: 0xFFB3B6) : Color(hex: 0xC2272D) }
    var alertText: Color { dark ? Color(hex: 0xFFD9A0) : Color(hex: 0x8A5300) }
    var guessText: Color { Color(hex: 0xE8A23A) }

    /// Speaker colour: "You" is yellow; others take blue, pink, green in the order they first spoke.
    func color(for speaker: String, order: [String]) -> Color {
        if speaker == "You" { return you }
        let colors = [s1, s2, s3]
        let i = order.firstIndex(of: speaker) ?? abs(speaker.hashValue)
        return colors[i % colors.count]
    }
}

private struct PaletteKey: EnvironmentKey {
    static let defaultValue = Palette.darkPalette
}

extension EnvironmentValues {
    var palette: Palette {
        get { self[PaletteKey.self] }
        set { self[PaletteKey.self] = newValue }
    }
}

/// Picks the palette from the effective colour scheme.
struct Themed<Content: View>: View {
    @Environment(\.colorScheme) private var scheme
    @ViewBuilder var content: Content
    var body: some View { content.environment(\.palette, Palette.of(scheme)) }
}

enum Fonts {
    static func ui(_ size: CGFloat, _ weight: Font.Weight = .regular) -> Font { .system(size: size, weight: weight) }
    static func display(_ size: CGFloat, _ weight: Font.Weight = .semibold) -> Font {
        .system(size: size, weight: weight, design: .default)
    }
    static func mono(_ size: CGFloat, _ weight: Font.Weight = .regular) -> Font {
        .system(size: size, weight: weight).monospacedDigit()
    }
}

/// Blurred window background (the prototype's backdrop-filter).
struct VisualEffect: NSViewRepresentable {
    var material: NSVisualEffectView.Material = .hudWindow
    func makeNSView(context: Context) -> NSVisualEffectView {
        let v = NSVisualEffectView()
        v.material = material
        v.blendingMode = .behindWindow
        v.state = .active
        return v
    }
    func updateNSView(_ v: NSVisualEffectView, context: Context) { v.material = material }
}

/// The rounded glass card every ears window uses.
struct GlassBackground: ViewModifier {
    @Environment(\.palette) private var p
    var radius: CGFloat = 18
    var opaque = false
    func body(content: Content) -> some View {
        content
            .background {
                ZStack {
                    VisualEffect(material: p.dark ? .hudWindow : .popover)
                    (opaque && p.dark ? Color(red: 26 / 255, green: 30 / 255, blue: 39 / 255, opacity: 0.96) : p.panel)
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: radius, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: radius, style: .continuous).strokeBorder(p.edge, lineWidth: 1))
    }
}

extension View {
    func glass(radius: CGFloat = 18, opaque: Bool = false) -> some View { modifier(GlassBackground(radius: radius, opaque: opaque)) }
}
