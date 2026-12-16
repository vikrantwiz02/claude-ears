// Applies "Hide from screen sharing" to every window the app shows, including ones it
// does not create itself: the right-click menu of text fields (NSPopupMenuWindow) and
// any other in-process system window. Checked on macOS 27 with ScreenCaptureKit: a
// popped-up menu set to sharingType .none captured as empty.

import AppKit

@MainActor
final class SharingGuard {
    private var hidden: Bool
    private var observers: [NSObjectProtocol] = []
    private var sweep: Timer?
    private var fast: Timer?

    init(hidden: Bool) {
        self.hidden = hidden
        let nc = NotificationCenter.default
        // A window that comes on screen changes its occlusion state; catch it right away.
        for name in [NSWindow.didChangeOcclusionStateNotification, NSWindow.didBecomeKeyNotification,
                     NSWindow.didUpdateNotification] {
            observers.append(nc.addObserver(forName: name, object: nil, queue: .main) { [weak self] n in
                let w = n.object as? NSWindow
                MainActor.assumeIsolated { if let w { self?.apply(w) } }
            })
        }
        // Menus track in their own run-loop mode; sweep often while one is open.
        observers.append(nc.addObserver(forName: NSMenu.didBeginTrackingNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.startFast() }
        })
        observers.append(nc.addObserver(forName: NSMenu.didEndTrackingNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.fast?.invalidate(); self?.fast = nil }
        })
        let t = Timer(timeInterval: 0.5, repeats: true) { [weak self] _ in MainActor.assumeIsolated { self?.applyAll() } }
        RunLoop.main.add(t, forMode: .common)
        sweep = t
    }

    func set(hidden: Bool) {
        self.hidden = hidden
        applyAll()
    }

    func applyAll() {
        for w in NSApp.windows { apply(w) }
    }

    private func apply(_ w: NSWindow) {
        let want: NSWindow.SharingType = hidden ? .none : .readOnly
        if w.sharingType != want { w.sharingType = want }
    }

    private func startFast() {
        applyAll()
        fast?.invalidate()
        let t = Timer(timeInterval: 0.02, repeats: true) { [weak self] _ in MainActor.assumeIsolated { self?.applyAll() } }
        RunLoop.main.add(t, forMode: .eventTracking)
        RunLoop.main.add(t, forMode: .common)
        fast = t
    }
}
