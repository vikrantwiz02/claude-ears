// Small building blocks shared by the panel and the sheets, styled like the prototype.

import AppKit
import SwiftUI

/// `.btn` and `.btn.pri`.
struct PillButtonStyle: ButtonStyle {
    @Environment(\.palette) private var p
    var primary = false
    var pressed = false
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(Fonts.ui(12, .semibold))
            .foregroundStyle(primary ? Color.white : p.ink)
            .padding(.horizontal, 10).padding(.vertical, 5)
            .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(background(configuration)))
            .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(pressed ? p.live.opacity(0.45) : (primary ? .clear : p.edge), lineWidth: 1))
            .brightness(primary && configuration.isPressed ? 0.06 : 0)
            .contentShape(Rectangle())
    }
    func background(_ c: Configuration) -> Color {
        if primary { return p.answer }
        if pressed { return p.live.opacity(0.18) }
        return p.fill(c.isPressed ? 0.22 : 0.12)
    }
}

/// `.ib`: header icon button.
struct IconButton: View {
    @Environment(\.palette) private var p
    var systemName: String
    var help: String
    var on = false
    var action: () -> Void
    @State private var hover = false
    var body: some View {
        Button(action: action) {
            Image(systemName: systemName)
                .font(.system(size: 13, weight: .medium))
                .frame(width: 28, height: 28)
                .foregroundStyle(on ? p.live : p.soft)
                .background(RoundedRectangle(cornerRadius: 8).fill(hover ? p.fill(0.16) : .clear))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        // No tooltip: tooltips are system windows outside "Hide from screen sharing" control.
        .accessibilityLabel(help)
        .onHover { hover = $0 }
    }
}

/// `.seg` / `.lang`: joined toggle buttons.
struct Segmented: View {
    @Environment(\.palette) private var p
    var options: [(value: String, label: String)]
    var selected: String?
    var label: String
    var onPick: (String) -> Void
    var body: some View {
        HStack(spacing: 0) {
            ForEach(options, id: \.value) { o in
                Button { onPick(o.value) } label: {
                    Text(o.label)
                        .font(Fonts.ui(12, .semibold))
                        .foregroundStyle(selected == o.value ? p.ink : p.mute)
                        .padding(.horizontal, 9).padding(.vertical, 5)
                        .background(selected == o.value ? p.fill(0.22) : .clear)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(selected == o.value ? .isSelected : [])
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).strokeBorder(p.edge, lineWidth: 1))
        .accessibilityElement(children: .contain)
        .accessibilityLabel(label)
    }
}

/// `.sw`: the green switch.
struct EarsSwitch: View {
    var label: String
    @Binding var isOn: Bool
    var body: some View {
        Toggle(label, isOn: $isOn)
            .toggleStyle(.switch)
            .labelsHidden()
            .controlSize(.small)
            .tint(Color(hex: 0x34A06A))
            .accessibilityLabel(label)
    }
}

/// `.blk`: a rounded block with a small heading.
struct Block<Content: View>: View {
    @Environment(\.palette) private var p
    var title: String?
    @ViewBuilder var content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if let title { Text(title).font(Fonts.ui(12, .semibold)).foregroundStyle(p.mute) }
            content
        }
        .padding(.horizontal, 12).padding(.vertical, 11)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(p.fill(0.07)))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(p.edge2, lineWidth: 1))
    }
}

/// Bulleted row used in blocks.
struct Bullet: View {
    @Environment(\.palette) private var p
    var text: Text
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 7) {
            Text("•").foregroundStyle(p.mute)
            text.fixedSize(horizontal: false, vertical: true)
        }
        .font(Fonts.ui(13.5))
    }
}

struct EmptyNote: View {
    @Environment(\.palette) private var p
    var text: String
    var body: some View {
        Text(text)
            .font(Fonts.ui(13))
            .foregroundStyle(p.mute)
            .multilineTextAlignment(.center)
            .frame(maxWidth: .infinity)
            .padding(.vertical, 26).padding(.horizontal, 12)
    }
}

/// Wraps children onto new lines (chips, sources, buttons).
struct FlowLayout: Layout {
    var spacing: CGFloat = 6
    var lineSpacing: CGFloat = 6

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let width = proposal.width ?? .infinity
        var x: CGFloat = 0, y: CGFloat = 0, lineH: CGFloat = 0, maxX: CGFloat = 0
        for s in subviews {
            let sz = Self.size(s, maxWidth: width)
            if x > 0 && x + sz.width > width { x = 0; y += lineH + lineSpacing; lineH = 0 }
            x += sz.width + spacing
            maxX = max(maxX, x - spacing)
            lineH = max(lineH, sz.height)
        }
        return CGSize(width: min(maxX, width), height: y + lineH)
    }

    /// Natural size, or wrapped to the row width when an item (a long source label) is wider.
    static func size(_ s: LayoutSubview, maxWidth: CGFloat) -> CGSize {
        let natural = s.sizeThatFits(.unspecified)
        guard maxWidth.isFinite, natural.width > maxWidth else { return natural }
        let wrapped = s.sizeThatFits(ProposedViewSize(width: maxWidth, height: nil))
        return CGSize(width: min(wrapped.width, maxWidth), height: wrapped.height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        var x = bounds.minX, y = bounds.minY, lineH: CGFloat = 0
        for s in subviews {
            let sz = Self.size(s, maxWidth: bounds.width)
            if x > bounds.minX && x + sz.width > bounds.maxX { x = bounds.minX; y += lineH + lineSpacing; lineH = 0 }
            s.place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(sz))
            x += sz.width + spacing
            lineH = max(lineH, sz.height)
        }
    }
}

/// Spinner from the "Checking your chats" label.
struct Spinner: View {
    @Environment(\.palette) private var p
    @State private var turn = false
    var body: some View {
        Circle()
            .trim(from: 0, to: 0.75)
            .stroke(p.link, style: StrokeStyle(lineWidth: 2, lineCap: .round))
            .frame(width: 10, height: 10)
            .rotationEffect(.degrees(turn ? 360 : 0))
            .animation(.linear(duration: 0.8).repeatForever(autoreverses: false), value: turn)
            .onAppear { turn = true }
            .accessibilityHidden(true)
    }
}

/// Blinking text caret.
struct Caret: View {
    @Environment(\.palette) private var p
    @State private var on = true
    var body: some View {
        Rectangle().fill(p.link).frame(width: 2, height: 17)
            .opacity(on ? 1 : 0.2)
            .animation(.easeInOut(duration: 0.5).repeatForever(), value: on)
            .onAppear { on = false }
            .accessibilityHidden(true)
    }
}

/// Text that types itself out (2 characters every 26 ms, like the prototype) when it
/// first appears with `animate` set; otherwise shows at once.
struct RevealText: View {
    var text: String
    var animate: Bool
    var font: Font
    var color: Color
    var onFinished: () -> Void = {}
    @State private var shown: Int = .max
    @State private var task: Task<Void, Never>?

    var body: some View {
        let count = text.count
        let visible = shown >= count ? text : String(text.prefix(shown))
        HStack(alignment: .lastTextBaseline, spacing: 1) {
            Text(visible).font(font).foregroundStyle(color)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
            if shown < count { Caret() }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityLabel(text)
        .onAppear { start() }
        .onChange(of: text) { _, _ in start() }
        .onDisappear { task?.cancel() }
    }

    private func start() {
        task?.cancel()
        let reduceMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
        guard animate, !reduceMotion else { shown = .max; return }
        shown = 0
        let total = text.count
        task = Task { @MainActor in
            while shown < total {
                try? await Task.sleep(nanoseconds: 26_000_000)
                if Task.isCancelled { return }
                shown += 2
            }
            shown = .max
            onFinished()
        }
    }
}

/// Lets the user drag the window by this area (the panel header).
struct WindowDragArea: NSViewRepresentable {
    final class DragView: NSView {
        override func mouseDown(with event: NSEvent) { window?.performDrag(with: event) }
        override var mouseDownCanMoveWindow: Bool { true }
    }
    func makeNSView(context: Context) -> NSView { DragView() }
    func updateNSView(_ nsView: NSView, context: Context) {}
}
