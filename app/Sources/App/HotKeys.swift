// System-wide shortcuts (⌥⌘P/C/E/A) with Carbon's RegisterEventHotKey, which needs no
// Accessibility permission. There is deliberately no global Stop: a stray key press in
// another app must never end a recording. Stop lives in the panel and the ears menu.

import AppKit
import Carbon.HIToolbox

@MainActor
final class HotKeys {
    struct Binding {
        let keyCode: UInt32
        let action: @MainActor () -> Void
    }

    private var refs: [EventHotKeyRef] = []
    private var actions: [UInt32: @MainActor () -> Void] = [:]
    private var handler: EventHandlerRef?
    nonisolated(unsafe) static weak var current: HotKeys?

    /// The shortcuts, for Settings and the README.
    static let list: [(letter: String, title: String)] = [
        ("P", "Pause or resume"), ("C", "Compact strip under camera"),
        ("E", "Show or hide the panel"), ("A", "Ask about the meeting"),
    ]

    /// Registers ⌥⌘ + each key. Returns the letters that could not be registered: another
    /// app registered the same hotkey (eventHotKeyExistsErr), or no ref came back. Menu
    /// shortcuts of other apps are not reported by the system; ears' key wins over those.
    @discardableResult
    func register(_ bindings: [(String, UInt32, @MainActor () -> Void)]) -> [String] {
        HotKeys.current = self
        installHandler()
        var failed: [String] = []
        for (i, b) in bindings.enumerated() {
            let id = UInt32(i + 1)
            var ref: EventHotKeyRef?
            let hkID = EventHotKeyID(signature: OSType(0x6561_7273), id: id)  // 'ears'
            let status = RegisterEventHotKey(b.1, UInt32(optionKey | cmdKey), hkID, GetEventDispatcherTarget(), 0, &ref)
            if status == noErr, let ref {
                refs.append(ref)
                actions[id] = b.2
            } else {
                // eventHotKeyExistsErr: another app holds it; any other error or a nil ref: unusable too.
                failed.append(b.0)
            }
        }
        return failed
    }

    func fire(_ id: UInt32) { actions[id]?() }

    private func installHandler() {
        guard handler == nil else { return }
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetEventDispatcherTarget(), { _, event, _ -> OSStatus in
            var hk = EventHotKeyID()
            let s = GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID),
                                      nil, MemoryLayout<EventHotKeyID>.size, nil, &hk)
            guard s == noErr else { return s }
            let id = hk.id
            DispatchQueue.main.async { MainActor.assumeIsolated { HotKeys.current?.fire(id) } }
            return noErr
        }, 1, &spec, nil, &handler)
    }

    static let keyP = UInt32(kVK_ANSI_P)
    static let keyC = UInt32(kVK_ANSI_C)
    static let keyE = UInt32(kVK_ANSI_E)
    static let keyA = UInt32(kVK_ANSI_A)
}
