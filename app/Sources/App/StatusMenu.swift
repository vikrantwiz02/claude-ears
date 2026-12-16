// The menu-bar item and its dropdown (the prototype's `.drop`). The dropdown is an ears
// window, not an NSMenu, so it follows "Hide from screen sharing" like the panel. The
// item itself is drawn by the system menu bar outside this app and cannot be hidden from
// capture, so while hiding is on it stays neutral: the plain "ears" mark, no red dot, no
// timer.

import AppKit
import SwiftUI

@MainActor
final class StatusMenu: NSObject {
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let model: AppModel
    private let drop: FloatingPanel
    private var timer: Timer?
    private var lastTitle = ""
    private var lastDot = -1
    private var monitors: [Any] = []

    static let width: CGFloat = 300

    init(model: AppModel) {
        self.model = model
        drop = FloatingPanel(contentRect: NSRect(x: 0, y: 0, width: Self.width, height: 360))
        super.init()
        drop.styleMask.remove(.resizable)
        drop.level = .popUpMenu
        drop.becomesKeyOnlyIfNeeded = false
        drop.appearance = NSAppearance(named: .darkAqua)
        let root = StatusDropView(model: model) { [weak self] in self?.close() }
            .onPreferenceChange(SheetHeightKey.self) { [weak self] h in MainActor.assumeIsolated { self?.fit(h) } }
        drop.contentView = NSHostingView(rootView: root)
        applySharing(drop, hidden: model.hideFromSharing)

        if let button = item.button {
            button.imagePosition = .imageLeading
            button.setAccessibilityLabel("ears")
            button.target = self
            button.action = #selector(toggle)
            button.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.refresh() }
        }
    }

    // MARK: Item

    func refresh() {
        let s = model.status
        let neutral = model.hideFromSharing
        let dot = neutral ? 2 : (s.recording ? (s.paused ? 1 : 0) : 2)
        let title = !neutral && s.recording ? " " + Format.clock(model.elapsed) : " ears"
        guard dot != lastDot || title != lastTitle, let button = item.button else { return }
        lastDot = dot
        lastTitle = title
        button.image = Self.dot(dot)
        button.attributedTitle = NSAttributedString(string: title, attributes: [
            .font: NSFont.monospacedDigitSystemFont(ofSize: NSFont.systemFontSize, weight: .medium)])
        button.toolTip = nil
    }

    func sharingChanged(_ hidden: Bool) {
        applySharing(drop, hidden: hidden)
        if let w = item.button?.window { applySharing(w, hidden: hidden) }
        refresh()
    }

    /// 0 recording (red), 1 paused (grey), 2 idle or neutral (outline).
    static func dot(_ kind: Int) -> NSImage {
        let img = NSImage(size: NSSize(width: 14, height: 14), flipped: false) { r in
            let c = NSRect(x: r.midX - 4, y: r.midY - 4, width: 8, height: 8)
            switch kind {
            case 0:
                NSColor(red: 1, green: 0.353, blue: 0.373, alpha: 0.25).setFill()
                NSBezierPath(ovalIn: c.insetBy(dx: -3, dy: -3)).fill()
                NSColor(red: 1, green: 0.353, blue: 0.373, alpha: 1).setFill()
                NSBezierPath(ovalIn: c).fill()
            case 1:
                NSColor.secondaryLabelColor.setFill()
                NSBezierPath(ovalIn: c).fill()
            default:
                let p = NSBezierPath(ovalIn: c.insetBy(dx: 0.75, dy: 0.75))
                p.lineWidth = 1.5
                NSColor.labelColor.setStroke()
                p.stroke()
            }
            return true
        }
        img.isTemplate = kind == 2
        return img
    }

    // MARK: Dropdown

    @objc private func toggle() {
        if drop.isVisible { close() } else { open() }
    }

    func open() {
        guard let screen = item.button?.window?.screen ?? NSScreen.main ?? NSScreen.screens.first else { return }
        let vis = screen.visibleFrame
        let h = drop.frame.height
        // Under the item; the top right of the screen if the item has no place yet.
        var anchor = NSRect(x: vis.maxX - Self.width / 2 - 10, y: vis.maxY, width: 0, height: 0)
        if let button = item.button, let bw = button.window {
            let r = bw.convertToScreen(button.convert(button.bounds, to: nil))
            if screen.frame.contains(NSPoint(x: r.midX, y: r.midY)) { anchor = r }
        }
        var x = anchor.midX - Self.width / 2
        x = min(max(x, vis.minX + 6), vis.maxX - Self.width - 6)
        let y = min(anchor.minY, vis.maxY) - h - 4
        drop.setFrame(NSRect(x: x, y: y, width: Self.width, height: h), display: true)
        applySharing(drop, hidden: model.hideFromSharing)
        drop.orderFrontRegardless()
        drop.makeKey()
        // Close on a click anywhere else, like a menu.
        let global = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] _ in
            MainActor.assumeIsolated { self?.close() }
        }
        let local = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown, .keyDown]) { [weak self] e in
            let isKey = e.type == .keyDown
            let escape = isKey && e.keyCode == 53
            let windowNumber = e.window?.windowNumber
            let swallow = MainActor.assumeIsolated { () -> Bool in
                guard let self else { return false }
                if isKey {
                    if escape { self.close(); return true }
                    return false
                }
                if windowNumber != self.drop.windowNumber && windowNumber != self.item.button?.window?.windowNumber { self.close() }
                return false
            }
            return swallow ? nil : e
        }
        monitors = [global, local].compactMap { $0 }
    }

    func close() {
        for m in monitors { NSEvent.removeMonitor(m) }
        monitors = []
        model.confirmingStop = false
        drop.orderOut(nil)
    }

    /// Sizes the dropdown to its content, keeping its top edge under the item.
    private func fit(_ contentHeight: CGFloat) {
        guard contentHeight > 0, abs(contentHeight - drop.frame.height) > 0.5 else { return }
        var f = drop.frame
        f.origin.y = f.maxY - contentHeight
        f.size.height = contentHeight
        drop.setFrame(f, display: true)
    }
}

// MARK: - Dropdown content

private enum DropColors {
    static let ink = Color(hex: 0xF4F6FA)
    static let mute = Color(hex: 0x8790A0)
    static let hover = Color(hex: 0x7C8CFF)
    static let hoverInk = Color(hex: 0x0F1320)
    static let rule = Color.white.opacity(0.07)
    static let red = Color(hex: 0xFF5A5F)
}

struct StatusDropView: View {
    @Bindable var model: AppModel
    var close: () -> Void

    var body: some View {
        let s = model.status
        VStack(alignment: .leading, spacing: 0) {
            headline
            if model.confirmingStop {
                StopConfirmView(model: model, compact: true)
                    .padding(.horizontal, 4).padding(.vertical, 4)
            } else if model.stopping {
                meta("Saving the transcript…")
            } else if s.recording {
                row(s.paused ? "Resume" : "Pause", key: "⌥⌘P") { model.togglePause() }
                row("Stop and show summary") { model.requestStop() }
            } else {
                let on = model.connection.isConnected
                row("Start recording (mic and meeting)", enabled: on) { model.startRecording(mode: "both"); close() }
                row("Start: mic only", enabled: on) { model.startRecording(mode: "mic"); close() }
                row("Start: meeting only", enabled: on) { model.startRecording(mode: "meeting"); close() }
                row("Start on this Mac only", enabled: on) { model.startRecording(mode: "both", local: true); close() }
                if s.session != nil {
                    row("Show summary") { model.stopAndSummarize(); close() }
                }
            }
            rule
            row("Show or hide panel", key: "⌥⌘E") { model.togglePanel(); close() }
            row("Compact strip under camera", key: "⌥⌘C") { model.compact.toggle(); close() }
            row("Ask about the meeting", key: "⌥⌘A") { model.focusAsk(); close() }
            toggle("Live answers", on: s.liveAnswers, enabled: s.recording) { model.setLiveAnswers($0) }
            toggle("Hide from screen sharing", on: model.hideFromSharing) { model.setHideFromSharing($0) }
            toggle("Preview what others see", on: model.previewOn) { model.setPreview($0) }
            rule
            row("Settings…", key: "⌘,") { model.hooks.openSettings(); close() }
            if let folder = model.projectFolder {
                let window = s.meetingWindow.connected ? "" : " · meeting window not connected"
                meta("Answers from \(Format.tildePath(folder))\(window)")
            }
            if let f = s.freeMinutes {
                let engine = [s.engines.mic, s.engines.meeting].compactMap { $0 }.contains { $0.lowercased().contains("eleven") }
                    ? "ElevenLabs" : "Cloud speech"
                meta("\(engine): \(Int(f.left)) of \(Int(f.limit)) free minutes left")
            }
            rule
            row("Quit ears", key: "⌘Q") { NSApp.terminate(nil) }
        }
        .padding(6)
        .frame(width: StatusMenu.width, alignment: .leading)
        .background(
            ZStack {
                VisualEffect(material: .hudWindow)
                Color(red: 40 / 255, green: 44 / 255, blue: 54 / 255).opacity(0.88)
            }
            .clipShape(RoundedRectangle(cornerRadius: 12))
        )
        .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(Color.white.opacity(0.1)))
        .foregroundStyle(DropColors.ink)
        .font(Fonts.ui(13))
        .environment(\.colorScheme, .dark)
        .reportsSheetHeight()
    }

    private var headline: some View {
        let s = model.status
        let text: Text
        if s.recording {
            text = Text("\(s.paused ? "Paused" : "Recording") \(Format.clock(model.elapsed))").bold().foregroundColor(DropColors.ink)
                + Text(" · \(s.modeLabel)")
        } else {
            switch model.connection {
            case .connected: text = Text(s.session == nil ? "Not recording" : "Stopped").bold().foregroundColor(DropColors.ink)
            case .connecting(let m), .offline(let m): text = Text(m)
            }
        }
        return text.font(Fonts.ui(12)).foregroundStyle(DropColors.mute)
            .padding(.horizontal, 9).padding(.vertical, 4)
            .fixedSize(horizontal: false, vertical: true)
    }

    private var rule: some View {
        Rectangle().fill(DropColors.rule).frame(height: 1).padding(.horizontal, 6).padding(.vertical, 5)
    }

    private func meta(_ text: String) -> some View {
        Text(text).font(Fonts.ui(12)).foregroundStyle(DropColors.mute)
            .padding(.horizontal, 9).padding(.vertical, 4)
            .fixedSize(horizontal: false, vertical: true)
    }

    private func row(_ title: String, key: String? = nil, enabled: Bool = true, _ run: @escaping () -> Void) -> some View {
        DropRow(title: title, key: key, enabled: enabled, run: run)
    }

    private func toggle(_ title: String, on: Bool, enabled: Bool = true, _ set: @escaping (Bool) -> Void) -> some View {
        HStack(spacing: 8) {
            Text(title)
            Spacer(minLength: 8)
            EarsSwitch(label: title, isOn: Binding(get: { on }, set: { set($0) }))
                .disabled(!enabled)
        }
        .opacity(enabled ? 1 : 0.45)
        .padding(.horizontal, 9).padding(.vertical, 5)
    }
}

private struct DropRow: View {
    var title: String
    var key: String?
    var enabled: Bool
    var run: () -> Void
    @State private var hover = false

    var body: some View {
        Button(action: run) {
            HStack(spacing: 8) {
                Text(title)
                Spacer(minLength: 8)
                if let key {
                    Text(key).font(Fonts.ui(12)).foregroundStyle(hover ? DropColors.hoverInk : DropColors.mute)
                }
            }
            .padding(.horizontal, 9).padding(.vertical, 6)
            .foregroundStyle(hover ? DropColors.hoverInk : DropColors.ink)
            .background(RoundedRectangle(cornerRadius: 7).fill(hover ? DropColors.hover : .clear))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!enabled)
        .opacity(enabled ? 1 : 0.45)
        .onHover { hover = $0 && enabled }
    }
}
