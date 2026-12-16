// "Preview what others see": a live thumbnail of the screen as a screen-sharing app
// would capture it, taken with ScreenCaptureKit. Nothing is excluded except this preview
// window itself, so it doubles as the test of "Hide from screen sharing". Needs Screen
// Recording permission; without it the preview explains how to allow it.

import AppKit
@preconcurrency import ScreenCaptureKit
import SwiftUI

@MainActor
@Observable
final class PreviewState {
    var image: NSImage?
    var problem: String?
    var needsPermission = false
}

@MainActor
final class PreviewController {
    private let model: AppModel
    private let state = PreviewState()
    private var window: FloatingPanel?
    private var task: Task<Void, Never>?
    private var askedOnce = false

    init(model: AppModel) { self.model = model }

    func setOn(_ on: Bool) {
        if on { open() } else { closeWindow() }
    }

    func sharingChanged(_ hidden: Bool) {
        if let window { applySharing(window, hidden: hidden) }
    }

    private func open() {
        if window == nil {
            let w = FloatingPanel(contentRect: NSRect(x: 0, y: 0, width: 300, height: 220))
            w.styleMask.remove(.resizable)
            w.contentView = NSHostingView(rootView: Themed {
                PreviewView(model: model, state: state, allow: { [weak self] in self?.requestPermission() },
                            openSettings: { PreviewController.openPrivacySettings() })
            })
            applySharing(w, hidden: model.hideFromSharing)
            window = w
        }
        guard let vis = (NSScreen.main ?? NSScreen.screens.first)?.visibleFrame else { return }
        window!.setFrameOrigin(NSPoint(x: vis.minX + 22, y: vis.minY + 84))
        window!.orderFrontRegardless()
        if !CGPreflightScreenCaptureAccess() {
            state.needsPermission = true
            // First use asks macOS for permission (never in automated runs).
            if !askedOnce && ProcessInfo.processInfo.environment["EARS_NO_PERMISSION_PROMPTS"] != "1" {
                requestPermission()
            }
        }
        task?.cancel()
        task = Task { [weak self] in
            while !Task.isCancelled {
                await self?.refresh()
                try? await Task.sleep(nanoseconds: 2_000_000_000)
            }
        }
    }

    private func closeWindow() {
        task?.cancel()
        task = nil
        window?.orderOut(nil)
    }

    private func requestPermission() {
        askedOnce = true
        if !CGRequestScreenCaptureAccess() {
            state.problem = "Allow ears under Screen & System Audio Recording, then turn the preview off and on."
        }
    }

    static func openPrivacySettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture") {
            NSWorkspace.shared.open(url)
        }
    }

    private func refresh() async {
        guard CGPreflightScreenCaptureAccess() else {
            state.needsPermission = true
            state.image = nil
            return
        }
        state.needsPermission = false
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            guard let screen = NSScreen.main ?? NSScreen.screens.first else {
                state.problem = "No display to capture."
                return
            }
            let id = (screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value
            guard let display = content.displays.first(where: { $0.displayID == id }) ?? content.displays.first else {
                state.problem = "No display to capture."
                return
            }
            let own = window.map { CGWindowID($0.windowNumber) }
            let exclude = content.windows.filter { $0.windowID == own }
            let filter = SCContentFilter(display: display, excludingWindows: exclude)
            let cfg = SCStreamConfiguration()
            cfg.width = 600
            cfg.height = Int(600 * Double(display.height) / Double(max(1, display.width)))
            cfg.showsCursor = false
            let cg = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
            state.image = NSImage(cgImage: cg, size: NSSize(width: cg.width, height: cg.height))
            state.problem = nil
        } catch {
            state.problem = "The preview could not be taken: \(error.localizedDescription)"
        }
    }
}

struct PreviewView: View {
    var model: AppModel
    var state: PreviewState
    var allow: () -> Void
    var openSettings: () -> Void
    @Environment(\.palette) private var p

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("What others see")
                Spacer()
                Text(model.hideFromSharing ? "Panel hidden" : "Panel visible")
                    .foregroundStyle(model.hideFromSharing ? Color(hex: 0x3DDC97) : Color(hex: 0xFFB547))
            }
            .font(Fonts.ui(11.5, .semibold))
            .foregroundStyle(Color(hex: 0xC3CAD5))
            .padding(.horizontal, 10).padding(.vertical, 7)
            .background(Color(hex: 0x1A1E26))
            ZStack {
                Color.black
                if let img = state.image {
                    Image(nsImage: img).resizable().aspectRatio(contentMode: .fit)
                        .accessibilityLabel("Screen as others see it")
                } else if state.needsPermission {
                    VStack(spacing: 8) {
                        Text("ears needs Screen Recording permission to show this preview.")
                            .multilineTextAlignment(.center)
                        HStack {
                            Button("Allow…", action: allow)
                            Button("Open Settings", action: openSettings)
                        }
                        .buttonStyle(PillButtonStyle())
                        if let pr = state.problem { Text(pr).foregroundStyle(Color(hex: 0x8790A0)).multilineTextAlignment(.center) }
                    }
                    .font(Fonts.ui(12)).foregroundStyle(Color(hex: 0xC3CAD5)).padding(12)
                } else if let pr = state.problem {
                    Text(pr).font(Fonts.ui(12)).foregroundStyle(Color(hex: 0xC3CAD5)).padding(12).multilineTextAlignment(.center)
                } else {
                    ProgressView().controlSize(.small)
                }
            }
            .aspectRatio(16 / 10, contentMode: .fit)
        }
        .frame(width: 300)
        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(Color.white.opacity(0.1), lineWidth: 1))
        .environment(\.colorScheme, .dark)
    }
}
