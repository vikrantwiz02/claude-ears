// The floating panel window: non-activating, above other windows, on all Spaces,
// moved by its header, remembers where it was, and becomes a strip under the camera in
// compact mode. Left out of screen sharing (sharingType .none) unless the user turns
// that off.

import AppKit
import SwiftUI

/// A borderless panel that can take keyboard focus (for the ask box) without
/// activating the app, so the meeting app stays frontmost.
final class FloatingPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    init(contentRect: NSRect) {
        super.init(contentRect: contentRect, styleMask: [.borderless, .nonactivatingPanel, .resizable, .fullSizeContentView],
                   backing: .buffered, defer: false)
        isFloatingPanel = true
        level = .floating
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        hidesOnDeactivate = false
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        isMovableByWindowBackground = false
        becomesKeyOnlyIfNeeded = true
        isReleasedWhenClosed = false
        animationBehavior = .utilityWindow
    }

    override func cancelOperation(_ sender: Any?) { makeFirstResponder(nil) }
}

/// Applies the sharing setting to a window: hidden from capture, or capturable read-only.
@MainActor
func applySharing(_ window: NSWindow, hidden: Bool) {
    window.sharingType = hidden ? .none : .readOnly
}

@MainActor
final class PanelController: NSObject, NSWindowDelegate {
    let panel: FloatingPanel
    private let model: AppModel
    private var compactHeight: CGFloat = 150
    private var applyingFrame = false

    static let width: CGFloat = 420
    static let widths: ClosedRange<CGFloat> = 380...640
    static let minHeight: CGFloat = 360

    init(model: AppModel) {
        self.model = model
        panel = FloatingPanel(contentRect: NSRect(x: 0, y: 0, width: Self.width, height: 640))
        super.init()
        panel.delegate = self
        panel.minSize = NSSize(width: Self.width, height: 120)
        // Safe default before anything else: hidden from screen sharing.
        applySharing(panel, hidden: model.hideFromSharing)
        let root = PanelRoot(model: model)
            .onPreferenceChange(CompactHeightKey.self) { [weak self] h in
                MainActor.assumeIsolated { self?.compactHeightChanged(h) }
            }
        let host = NSHostingView(rootView: root)
        host.sizingOptions = []
        panel.contentView = host
        applyAppearance()
        placeForMode(animated: false)
    }

    func show() {
        panel.orderFrontRegardless()
    }

    func hide() { panel.orderOut(nil) }

    func setVisible(_ on: Bool) { on ? show() : hide() }

    func focus() {
        show()
        panel.makeKey()
    }

    func sharingChanged(_ hidden: Bool) { applySharing(panel, hidden: hidden) }

    func applyAppearance() {
        switch model.theme {
        case "dark": panel.appearance = NSAppearance(named: .darkAqua)
        case "light": panel.appearance = NSAppearance(named: .aqua)
        default: panel.appearance = nil
        }
    }

    // MARK: Frames

    private var screen: NSScreen? { panel.screen ?? NSScreen.main ?? NSScreen.screens.first }

    func placeForMode(animated: Bool) {
        // No display attached (a closed laptop with nothing connected): keep the frame.
        guard let screen else { return }
        let frame = model.compact ? compactFrame(screen) : normalFrame(screen)
        applyingFrame = true
        panel.setFrame(frame, display: true, animate: animated)
        applyingFrame = false
        panel.minSize = NSSize(width: model.compact ? 360 : Self.widths.lowerBound, height: model.compact ? 80 : Self.minHeight)
        panel.maxSize = NSSize(width: model.compact ? 1200 : Self.widths.upperBound, height: 4000)
    }

    private func normalFrame(_ screen: NSScreen) -> NSRect {
        let vis = screen.visibleFrame
        if let s = UserDefaults.standard.string(forKey: "panelFrame") {
            let r = NSRectFromString(s)
            if Self.widths.contains(r.width), r.height >= Self.minHeight,
               NSScreen.screens.contains(where: { $0.visibleFrame.intersects(r) }) {
                return r
            }
        }
        let h = min(680, vis.height - 40)
        return NSRect(x: vis.maxX - Self.width - 22, y: vis.maxY - h - 20, width: Self.width, height: h)
    }

    /// Centred just under the menu bar, where the camera is.
    private func compactFrame(_ screen: NSScreen) -> NSRect {
        let vis = screen.visibleFrame
        let w = min(760, screen.frame.width * 0.7)
        let h = max(80, compactHeight)
        // The camera is at the middle of the screen, not of the area beside the Dock.
        return NSRect(x: screen.frame.midX - w / 2, y: vis.maxY - h - 18, width: w, height: h)
    }

    private func compactHeightChanged(_ h: CGFloat) {
        guard model.compact, h > 0, abs(h - compactHeight) > 0.5 else { return }
        compactHeight = h
        var f = panel.frame
        let top = f.maxY
        f.size.height = h
        f.origin.y = top - h
        applyingFrame = true
        panel.setFrame(f, display: true, animate: false)
        applyingFrame = false
    }

    func compactChanged() { placeForMode(animated: true) }

    // MARK: NSWindowDelegate

    func windowDidMove(_ notification: Notification) { remember() }
    func windowDidEndLiveResize(_ notification: Notification) { remember() }

    private func remember() {
        guard !applyingFrame, !model.compact else { return }
        UserDefaults.standard.set(NSStringFromRect(panel.frame), forKey: "panelFrame")
    }
}
