// The floating panel: header, banners, tabs, the selected view, ask box and footer.
// In compact mode only the header and the Live card are shown (the strip under the camera).

import AppKit
import SwiftUI

struct PanelRoot: View {
    @Bindable var model: AppModel
    var body: some View {
        Themed { PanelView(model: model) }
    }
}

/// Reports the panel's natural height in compact mode, so the window can fit it.
struct CompactHeightKey: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = max(value, nextValue()) }
}

struct PanelView: View {
    @Bindable var model: AppModel
    @Environment(\.palette) private var p
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        Group {
            if model.compact { compactBody } else { fullBody }
        }
        .glass()
        .overlay(alignment: .bottom) { ToastView(toast: model.toast).padding(.bottom, model.compact ? 8 : 70) }
    }

    private var fullBody: some View {
        VStack(spacing: 0) {
            Header(model: model)
            Banners(model: model)
            TabBar(model: model)
            ScrollViewReader { proxy in
                ScrollView {
                    Group {
                        switch model.tab {
                        case .brief: BriefView(model: model)
                        case .live: LiveTab(model: model)
                        case .answers: AnswersView(model: model)
                        case .todos: TodosView(model: model)
                        case .transcript: TranscriptView(model: model, proxy: proxy)
                        }
                    }
                    .padding(12)
                    .frame(maxWidth: .infinity, alignment: .topLeading)
                }
                .scrollIndicators(.automatic)
            }
            .frame(maxHeight: .infinity)
            AskBar(model: model)
            Footer(model: model)
        }
    }

    private var compactBody: some View {
        VStack(spacing: 0) {
            Header(model: model)
            if let a = model.alertText { AlertBanner(text: a).padding(.bottom, 8) }
            if model.confirmingStop { StopConfirmView(model: model).padding(.horizontal, 12).padding(.bottom, 8) }
            if let e = model.errorText { ErrorBanner(model: model, text: e).padding(.bottom, 8) }
            NowCard(model: model, compact: true)
                .padding(.horizontal, 12).padding(.bottom, 12)
        }
        .fixedSize(horizontal: false, vertical: true)
        .background(GeometryReader { g in Color.clear.preference(key: CompactHeightKey.self, value: g.size.height) })
        .frame(maxHeight: .infinity, alignment: .top)
    }
}

// MARK: Header

struct Header: View {
    @Bindable var model: AppModel
    @Environment(\.palette) private var p
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        HStack(spacing: 8) {
            if model.compact {
                RecPill(model: model).fixedSize()
            } else {
                // The meters give way first when the row is too narrow (for example "· paused").
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 8) { RecPill(model: model).fixedSize(); Meters(model: model) }
                    RecPill(model: model).fixedSize()
                }
            }
            Spacer(minLength: 4)
            HStack(spacing: 0) { buttons }.fixedSize()
        }
        .padding(EdgeInsets(top: 12, leading: 14, bottom: 10, trailing: 10))
        .background(WindowDragArea())
    }

    @ViewBuilder private var buttons: some View {
            IconButton(systemName: model.hideFromSharing ? "checkmark.shield" : "shield.slash",
                       help: model.hideFromSharing ? "Hidden from screen sharing" : "Visible in screen sharing",
                       on: model.hideFromSharing) { model.setHideFromSharing(!model.hideFromSharing) }
            IconButton(systemName: model.compact ? "rectangle.expand.vertical" : "rectangle.compress.vertical",
                       help: "Compact strip under camera (⌥⌘C)", on: model.compact) { model.compact.toggle() }
            IconButton(systemName: "circle.lefthalf.filled", help: "Light or dark") {
                model.toggleTheme(currentlyDark: scheme == .dark)
            }
            IconButton(systemName: "gearshape", help: "Settings (⌘,)") { model.hooks.openSettings() }
                .keyboardShortcut(",", modifiers: .command)
            if model.stopping {
                ProgressView().controlSize(.small).frame(width: 28, height: 28)
                    .accessibilityLabel("Saving the transcript")
            } else if model.isRecording {
                IconButton(systemName: model.status.paused ? "play.fill" : "pause.fill",
                           help: model.status.paused ? "Resume recording (⌥⌘P)" : "Pause recording (⌥⌘P)") { model.togglePause() }
                IconButton(systemName: "stop.fill", help: "Stop recording and save") {
                    model.requestStop()
                }
            } else {
                IconButton(systemName: "record.circle", help: "Start recording (mic and meeting)") {
                    model.startRecording()
                }
                .disabled(!model.connection.isConnected)
            }
    }
}

struct RecPill: View {
    var model: AppModel
    @Environment(\.palette) private var p
    @State private var pulse = false

    var body: some View {
        let recording = model.isRecording
        let paused = model.status.paused
        HStack(spacing: 7) {
            Circle()
                .fill(recording && !paused ? p.rec : p.mute)
                .frame(width: 8, height: 8)
                .opacity(recording && !paused && pulse ? 0.35 : 1)
                .animation(recording && !paused ? .easeInOut(duration: 0.8).repeatForever() : .default, value: pulse)
                .onAppear { pulse = true }
            Text(label).font(Fonts.mono(12, .semibold))
        }
        .foregroundStyle(recording && !paused ? p.recText : p.soft)
        .padding(EdgeInsets(top: 4, leading: 8, bottom: 4, trailing: 10))
        .background(Capsule().fill(recording && !paused ? p.rec.opacity(0.14) : p.fill(0.15)))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(recording ? (paused ? "Paused at \(label)" : "Recording \(label)") : label)
    }

    var label: String {
        if model.isRecording { return Format.clock(model.elapsed) + (model.status.paused ? " · paused" : "") }
        switch model.connection {
        case .connected: return model.status.session == nil ? "Ready" : "Stopped"
        case .connecting: return "Connecting"
        case .offline: return "Offline"
        }
    }
}

/// Level meters: they move while lines from that side are arriving (the API sends no audio levels).
struct Meters: View {
    var model: AppModel
    @Environment(\.palette) private var p

    var body: some View {
        let last = model.meeting.lines.last { !$0.isMarker }
        // model.now ticks every second, so the bars stop once lines stop arriving.
        let fresh = last.map { model.isRecording && !model.status.paused && model.elapsed - $0.t < 2.5 } ?? false
        HStack(spacing: 6) {
            Text("You").fixedSize()
            MeterBars(active: fresh && last?.speaker == "You", color: p.live)
            Text("Meeting").fixedSize()
            MeterBars(active: fresh && last?.speaker != "You", color: p.live)
        }
        .font(Fonts.ui(11, .medium))
        .foregroundStyle(p.mute)
        .accessibilityHidden(true)
    }
}

struct MeterBars: View {
    var active: Bool
    var color: Color
    var body: some View {
        TimelineView(.animation(minimumInterval: 0.12, paused: !active)) { _ in
            HStack(alignment: .bottom, spacing: 2) {
                ForEach(0..<4, id: \.self) { _ in
                    RoundedRectangle(cornerRadius: 2).fill(color)
                        .frame(width: 3, height: active ? CGFloat.random(in: 3...14) : 3)
                }
            }
            .frame(height: 14, alignment: .bottom)
        }
    }
}

// MARK: Banners

struct AlertBanner: View {
    @Environment(\.palette) private var p
    var text: String
    @State private var flash = false
    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "exclamationmark.bubble.fill")
            Text(text).font(Fonts.ui(13, .semibold))
            Spacer(minLength: 0)
        }
        .foregroundStyle(p.alertText)
        .padding(.horizontal, 12).padding(.vertical, 8)
        .background(RoundedRectangle(cornerRadius: 12).fill(p.asked.opacity(flash ? 0.34 : 0.16)))
        .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(p.asked.opacity(0.35), lineWidth: 1))
        .padding(.horizontal, 12)
        .onAppear {
            withAnimation(.easeInOut(duration: 0.45).repeatCount(4, autoreverses: true)) { flash = true }
        }
        .accessibilityAddTraits(.isStaticText)
    }
}

struct Banners: View {
    @Bindable var model: AppModel
    @Environment(\.palette) private var p

    var body: some View {
        VStack(spacing: 8) {
            switch model.connection {
            case .connected: EmptyView()
            case .connecting(let m), .offline(let m):
                HStack(spacing: 8) {
                    if case .connecting = model.connection { ProgressView().controlSize(.small) }
                    else { Image(systemName: "bolt.horizontal.circle").foregroundStyle(p.mute) }
                    Text(m).font(Fonts.ui(12.5)).foregroundStyle(p.soft).fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
                .background(RoundedRectangle(cornerRadius: 12).fill(p.fill(0.1)))
                .padding(.horizontal, 12)
            }
            if model.stopping {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Saving the transcript…").font(Fonts.ui(12.5)).foregroundStyle(p.soft)
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
                .background(RoundedRectangle(cornerRadius: 12).fill(p.fill(0.1)))
                .padding(.horizontal, 12)
            } else if model.confirmingStop {
                StopConfirmView(model: model).padding(.horizontal, 12)
            }
            if let e = model.errorText { ErrorBanner(model: model, text: e) }
            if let a = model.alertText { AlertBanner(text: a) }
            ForEach(Array(model.notes.enumerated()), id: \.offset) { _, n in
                HStack(alignment: .top, spacing: 8) {
                    Image(systemName: "info.circle").foregroundStyle(p.link)
                    Text(n).font(Fonts.ui(12.5)).foregroundStyle(p.ink).fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                    Button("Dismiss") { model.notes.removeAll { $0 == n } }
                        .buttonStyle(.plain).font(Fonts.ui(12, .semibold)).foregroundStyle(p.mute)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
                .background(RoundedRectangle(cornerRadius: 12).fill(p.fill(0.1)))
                .padding(.horizontal, 12)
            }
            ForEach(Array(model.visibleWarnings.enumerated()), id: \.offset) { _, w in
                HStack(alignment: .top, spacing: 8) {
                    Image(systemName: "exclamationmark.triangle").foregroundStyle(p.asked)
                    Text(w).font(Fonts.ui(12.5)).foregroundStyle(p.ink).fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                    Button("Dismiss") { model.dismissedWarnings.insert(w) }
                        .buttonStyle(.plain).font(Fonts.ui(12, .semibold)).foregroundStyle(p.mute)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
                .background(RoundedRectangle(cornerRadius: 12).fill(p.asked.opacity(0.1)))
                .padding(.horizontal, 12)
            }
            if let n = model.meeting.nudge, model.nudgeDismissed != n.key {
                HStack(alignment: .top, spacing: 8) {
                    Text(n.text).font(Fonts.ui(13)).foregroundStyle(p.ink).fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                    Button("Dismiss") { model.nudgeDismissed = n.key }
                        .buttonStyle(.plain).font(Fonts.ui(12, .semibold)).foregroundStyle(p.mute)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
                .background(RoundedRectangle(cornerRadius: 12).fill(p.answer.opacity(0.12)))
                .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(p.answer.opacity(0.3), lineWidth: 1))
                .padding(.horizontal, 12)
                .accessibilityElement(children: .combine)
            }
        }
    }
}

// MARK: Tabs

struct TabBar: View {
    @Bindable var model: AppModel
    @Environment(\.palette) private var p

    var body: some View {
        HStack(spacing: 3) {
            ForEach(Tab.allCases, id: \.self) { t in
                Button { model.tab = t } label: {
                    HStack(spacing: 4) {
                        Text(t.title)
                        if let n = count(t) {
                            Text("\(n)").font(Fonts.ui(10, .semibold))
                                .padding(.horizontal, 5).frame(minWidth: 16, minHeight: 16)
                                .background(Capsule().fill(p.fill(0.22)))
                        }
                    }
                    .font(Fonts.ui(12, .semibold))
                    .foregroundStyle(model.tab == t ? p.ink : p.mute)
                    .lineLimit(1)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 7)
                    .background(RoundedRectangle(cornerRadius: 9).fill(model.tab == t ? p.fill(0.16) : .clear))
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(model.tab == t ? .isSelected : [])
            }
        }
        .padding(.horizontal, 12).padding(.top, 8)
    }

    func count(_ t: Tab) -> Int? {
        switch t {
        case .answers: return model.meeting.history.count
        case .todos: return model.meeting.openTodoCount
        default: return nil
        }
    }
}

// MARK: Ask box and footer

struct AskBar: View {
    @Bindable var model: AppModel
    @Environment(\.palette) private var p
    @FocusState private var focused: Bool

    var body: some View {
        VStack(spacing: 0) {
            Rectangle().fill(p.edge2).frame(height: 1)
            HStack(spacing: 6) {
                TextField("", text: $model.askText, prompt: Text("Ask about this meeting or your work…").foregroundStyle(p.mute))
                    .textFieldStyle(.plain)
                    .font(Fonts.ui(13))
                    .foregroundStyle(p.ink)
                    .padding(.horizontal, 11).padding(.vertical, 8)
                    .background(RoundedRectangle(cornerRadius: 10).fill(Color.black.opacity(0.16)))
                    .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(p.edge, lineWidth: 1))
                    .focused($focused)
                    .onSubmit { model.submitAsk() }
                    .accessibilityLabel("Ask about this meeting or your work")
                Button("Ask") { model.submitAsk() }
                    .buttonStyle(PillButtonStyle(primary: true))
                    .padding(.vertical, 2)
            }
            .padding(.horizontal, 12).padding(.vertical, 10)
            FlowLayout(spacing: 6) {
                chip("Recap the last 5 minutes", send: "Recap the last 5 minutes")
                chip("What did I agree to?", send: "What did I agree to in this meeting?")
                if let term = model.chipTerm { chip("What's \(term) here?", send: "What does \(term) mean here?") }
            }
            .padding(.horizontal, 12).padding(.bottom, 10)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .onChange(of: model.askFocus) { _, _ in focused = true }
    }

    func chip(_ label: String, send: String) -> some View {
        Button { model.ask(send) } label: {
            Text(label).font(Fonts.ui(11.5, .medium)).foregroundStyle(p.soft)
                .padding(.horizontal, 9).padding(.vertical, 3)
                .overlay(Capsule().strokeBorder(p.edge, lineWidth: 1))
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
    }
}

struct Footer: View {
    var model: AppModel
    @Environment(\.palette) private var p

    var body: some View {
        VStack(spacing: 0) {
            Rectangle().fill(p.edge2).frame(height: 1)
            HStack(spacing: 10) {
                Circle().fill(model.status.meetingWindow.connected ? p.live : p.faint).frame(width: 6, height: 6)
                    .accessibilityLabel(model.status.meetingWindow.connected ? "Meeting window connected" : "Meeting window not connected")
                Text(Format.tildePath(model.projectFolder).isEmpty ? "No project folder" : Format.tildePath(model.projectFolder))
                    .lineLimit(1).truncationMode(.middle)
                Spacer(minLength: 4)
                if model.status.localOnly {
                    Text("On this Mac only")
                } else if let f = model.status.freeMinutes {
                    HStack(spacing: 7) {
                        ZStack(alignment: .leading) {
                            Capsule().fill(p.fill(0.2))
                            Capsule().fill(p.live).frame(width: 60 * f.leftFraction)
                        }
                        .frame(width: 60, height: 5)
                        Text(Format.minutesLeft(f))
                    }
                    .accessibilityElement(children: .combine)
                    .accessibilityLabel("Free cloud speech minutes: \(Format.minutesLeft(f))")
                }
            }
            .font(Fonts.ui(11.5))
            .foregroundStyle(p.mute)
            .padding(.horizontal, 14).padding(.vertical, 9)
        }
    }
}

/// "Stop recording and save?" with Cancel and Stop. Shown in the panel and in the
/// menu-bar dropdown; Stop never ends a recording in one press.
struct StopConfirmView: View {
    @Bindable var model: AppModel
    var compact = false
    @Environment(\.palette) private var p

    var body: some View {
        HStack(spacing: 8) {
            Text("Stop recording and save?").font(Fonts.ui(13, .semibold))
                .foregroundStyle(compact ? Color(hex: 0xF4F6FA) : p.ink)
            Spacer(minLength: 4)
            Button("Cancel") { model.confirmingStop = false }
                .buttonStyle(PillButtonStyle())
                .keyboardShortcut(.cancelAction)
            Button("Stop") { model.stopAndSummarize() }
                .buttonStyle(PillButtonStyle(primary: true))
                .disabled(model.stopping)
        }
        .padding(.horizontal, compact ? 6 : 12).padding(.vertical, 8)
        .background(RoundedRectangle(cornerRadius: 12).fill(p.rec.opacity(0.12)))
        .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(p.rec.opacity(0.3), lineWidth: 1))
        .accessibilityElement(children: .contain)
    }
}

/// A server sentence that stays until dismissed; the text can be selected and copied
/// (some hold a command to run).
struct ErrorBanner: View {
    var model: AppModel
    var text: String
    @Environment(\.palette) private var p

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Image(systemName: "exclamationmark.circle").foregroundStyle(p.rec)
            Text(text).font(Fonts.ui(12.5)).foregroundStyle(p.ink)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
            Spacer(minLength: 0)
            Button("Copy") { model.copy(text); model.show("Copied") }
                .buttonStyle(.plain).font(Fonts.ui(12, .semibold)).foregroundStyle(p.mute)
            Button("Dismiss") { model.errorText = nil }
                .buttonStyle(.plain).font(Fonts.ui(12, .semibold)).foregroundStyle(p.mute)
        }
        .padding(.horizontal, 12).padding(.vertical, 8)
        .background(RoundedRectangle(cornerRadius: 12).fill(p.rec.opacity(0.1)))
        .padding(.horizontal, 12)
    }
}

struct ToastView: View {
    var toast: Toast?
    var body: some View {
        Group {
            if let t = toast {
                Text(t.text)
                    .font(Fonts.ui(13, .semibold))
                    .foregroundStyle(Color(hex: 0x11151B))
                    .padding(.horizontal, 14).padding(.vertical, 8)
                    .background(RoundedRectangle(cornerRadius: 10).fill(Color(hex: 0xF4F6FA)))
                    .shadow(color: .black.opacity(0.3), radius: 10, y: 4)
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
                    .id(t.id)
                    .accessibilityAddTraits(.updatesFrequently)
            }
        }
        .animation(.easeOut(duration: 0.2), value: toast)
        .allowsHitTesting(false)
    }
}
