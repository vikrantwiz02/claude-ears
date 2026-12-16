// The menu-bar item: a dot (red recording, grey paused, outline idle) with the timer,
// and the ears menu from the prototype.

import AppKit

@MainActor
final class StatusMenu: NSObject, NSMenuDelegate {
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let model: AppModel
    private var timer: Timer?
    private var lastTitle = ""
    private var lastDot = -1

    init(model: AppModel) {
        self.model = model
        super.init()
        let menu = NSMenu()
        menu.delegate = self
        menu.autoenablesItems = false
        item.menu = menu
        item.button?.imagePosition = .imageLeading
        item.button?.setAccessibilityLabel("ears")
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.refresh() }
        }
    }

    func refresh() {
        let s = model.status
        let dot = s.recording ? (s.paused ? 1 : 0) : 2
        let title = s.recording ? " " + Format.clock(model.elapsed) : " ears"
        guard dot != lastDot || title != lastTitle, let button = item.button else { return }
        lastDot = dot
        lastTitle = title
        button.image = Self.dot(dot)
        button.attributedTitle = NSAttributedString(string: title, attributes: [
            .font: NSFont.monospacedDigitSystemFont(ofSize: NSFont.systemFontSize, weight: .medium)])
        button.toolTip = s.recording ? (s.paused ? "ears: paused" : "ears: recording") : "ears"
    }

    /// 0 recording (red), 1 paused (grey), 2 idle (outline).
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

    // MARK: Menu

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        let s = model.status

        menu.addItem(meta(headline(), bold: true))
        if s.recording {
            menu.addItem(action(s.paused ? "Resume" : "Pause", key: "p") { $0.togglePause() })
            menu.addItem(action("Stop and show summary", key: "s") { $0.stopAndSummarize() })
        } else {
            let on = model.connection.isConnected
            menu.addItem(action("Start recording (mic and meeting)", enabled: on) { $0.startRecording(mode: "both") })
            menu.addItem(action("Start: mic only", enabled: on) { $0.startRecording(mode: "mic") })
            menu.addItem(action("Start: meeting only", enabled: on) { $0.startRecording(mode: "meeting") })
            menu.addItem(action("Start on this Mac only", enabled: on) { $0.startRecording(mode: "both", local: true) })
            if s.session != nil {
                menu.addItem(action("Show summary", key: "s") { $0.stopAndSummarize() })
            }
        }
        menu.addItem(.separator())
        menu.addItem(action("Show or hide panel", key: "e") { $0.togglePanel() })
        menu.addItem(action("Compact strip under camera", key: "c", state: model.compact) { $0.compact.toggle() })
        menu.addItem(action("Ask about the meeting", key: "a") { $0.focusAsk() })
        menu.addItem(action("Live answers", state: s.liveAnswers, enabled: s.recording) { m in
            m.setLiveAnswers(!m.status.liveAnswers)
        })
        menu.addItem(action("Hide from screen sharing", state: model.hideFromSharing) { m in
            m.setHideFromSharing(!m.hideFromSharing)
        })
        menu.addItem(action("Preview what others see", state: model.previewOn) { m in m.setPreview(!m.previewOn) })
        menu.addItem(.separator())
        let settings = action("Settings…") { $0.hooks.openSettings() }
        settings.keyEquivalent = ","
        settings.keyEquivalentModifierMask = [.command]
        menu.addItem(settings)
        if let folder = model.projectFolder {
            let window = s.meetingWindow.connected ? "" : " · meeting window not connected"
            menu.addItem(meta("Answers from \(Format.tildePath(folder))\(window)"))
        }
        if let f = s.freeMinutes {
            let engine = [s.engines.mic, s.engines.meeting].compactMap { $0 }.contains { $0.lowercased().contains("eleven") }
                ? "ElevenLabs" : "Cloud speech"
            menu.addItem(meta("\(engine): \(Int(f.left)) of \(Int(f.limit)) free minutes left"))
        }
        menu.addItem(.separator())
        let quit = NSMenuItem(title: "Quit ears", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        menu.addItem(quit)
    }

    private func headline() -> String {
        let s = model.status
        if s.recording {
            return "\(s.paused ? "Paused" : "Recording") \(Format.clock(model.elapsed)) · \(s.modeLabel)"
        }
        switch model.connection {
        case .connected: return s.session == nil ? "Not recording" : "Stopped"
        case .connecting(let m), .offline(let m): return m
        }
    }

    private func meta(_ text: String, bold: Bool = false) -> NSMenuItem {
        let i = NSMenuItem(title: text, action: nil, keyEquivalent: "")
        i.isEnabled = false
        if bold {
            i.attributedTitle = NSAttributedString(string: text, attributes: [.font: NSFont.boldSystemFont(ofSize: 13)])
        }
        return i
    }

    private final class Handler: NSObject {
        let run: () -> Void
        init(_ run: @escaping () -> Void) { self.run = run }
        @objc func fire() { run() }
    }

    private func action(_ title: String, key: String = "", state: Bool? = nil, enabled: Bool = true,
                        _ run: @escaping @MainActor (AppModel) -> Void) -> NSMenuItem {
        let model = self.model
        let h = Handler { MainActor.assumeIsolated { run(model) } }
        let i = NSMenuItem(title: title, action: #selector(Handler.fire), keyEquivalent: key)
        i.target = h
        i.representedObject = h  // keeps the handler alive with the item
        if !key.isEmpty { i.keyEquivalentModifierMask = [.option, .command] }
        if let state { i.state = state ? .on : .off }
        i.isEnabled = enabled
        return i
    }
}
