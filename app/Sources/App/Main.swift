// Entry point: a menu-bar app (no Dock icon) with the floating panel, global shortcuts,
// the settings and summary sheets and the screen-sharing preview.

import AppKit
import SwiftUI

@main
enum Main {
    @MainActor static func main() {
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        withExtendedLifetime(delegate) { app.run() }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    let model = AppModel()
    var panel: PanelController!
    var menu: StatusMenu!
    var sheets: SheetController!
    var preview: PreviewController!
    var sharingGuard: SharingGuard!
    let hotKeys = HotKeys()

    func applicationDidFinishLaunching(_ notification: Notification) {
        installMainMenu()
        sharingGuard = SharingGuard(hidden: model.hideFromSharing)
        panel = PanelController(model: model)
        sheets = SheetController(model: model)
        preview = PreviewController(model: model)
        menu = StatusMenu(model: model)

        model.hooks = AppModel.Hooks(
            sharingChanged: { [weak self] hidden in
                self?.panel.sharingChanged(hidden)
                self?.sheets.sharingChanged(hidden)
                self?.preview.sharingChanged(hidden)
                self?.menu.sharingChanged(hidden)
                self?.sharingGuard.set(hidden: hidden)
            },
            compactChanged: { [weak self] _ in self?.panel.compactChanged() },
            themeChanged: { [weak self] in
                self?.panel.applyAppearance()
                self?.sheets.applyAppearance()
            },
            setPanelVisible: { [weak self] on in self?.panel.setVisible(on) },
            focusPanel: { [weak self] in self?.panel.focus() },
            openSettings: { [weak self] in self?.sheets.showSettings() },
            openSummary: { [weak self] in self?.sheets.showSummary() },
            previewChanged: { [weak self] on in self?.preview.setOn(on) })

        let failed = hotKeys.register([
            ("P", HotKeys.keyP, { [weak self] in self?.model.togglePause() }),
            ("C", HotKeys.keyC, { [weak self] in self?.model.compact.toggle() }),
            ("E", HotKeys.keyE, { [weak self] in self?.model.togglePanel() }),
            ("A", HotKeys.keyA, { [weak self] in self?.model.focusAsk() }),
        ])
        model.hotKeyFailures = failed
        panel.show()
        model.start()
        // For trying the app by hand against the mock (app/dev/run.sh): open windows at launch,
        // for example EARS_DEV_OPEN=menu,settings.
        for what in (ProcessInfo.processInfo.environment["EARS_DEV_OPEN"] ?? "").split(separator: ",") {
            switch what {
            case "settings": sheets.showSettings()
            case "summary": model.requestSummary()
            case "preview": model.setPreview(true)
            case "menu": DispatchQueue.main.asyncAfter(deadline: .now() + 1) { self.menu.open() }
            case "stop": DispatchQueue.main.asyncAfter(deadline: .now() + 2) { self.model.requestStop() }
            default: break
            }
        }
        if !failed.isEmpty {
            model.show("Could not set up ⌥⌘\(failed.joined(separator: ", ⌥⌘")); see Settings")
        }
        sharingGuard.applyAll()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    /// A menu-bar-only app (LSUIElement) has no visible menu bar, but text fields still need the Edit
    /// shortcuts (⌘C, ⌘V, ⌘A, ⌘Z), which come from the main menu.
    private func installMainMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Quit ears", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)
        let editItem = NSMenuItem()
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit
        main.addItem(editItem)
        NSApp.mainMenu = main
    }
}
