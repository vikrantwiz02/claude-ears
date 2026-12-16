// Settings and end-of-meeting summary, shown as centred floating sheets like the
// prototype. They follow the same screen-sharing setting as the panel.

import AppKit
import SwiftUI

struct SheetHeightKey: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = max(value, nextValue()) }
}

extension View {
    /// Reports this view's height as the sheet's content height.
    func reportsSheetHeight() -> some View {
        background(GeometryReader { g in Color.clear.preference(key: SheetHeightKey.self, value: g.size.height) })
    }
}

@MainActor
final class SheetController {
    private let model: AppModel
    private var settings: FloatingPanel?
    private var summary: FloatingPanel?

    init(model: AppModel) { self.model = model }

    func showSettings() {
        if settings == nil {
            settings = makeWindow(width: 620, height: 720) { [weak self] in
                Themed { SettingsView(model: self!.model) { self?.close(settings: true) } }
                    .onPreferenceChange(SheetHeightKey.self) { h in MainActor.assumeIsolated { self?.fit(self?.settings, h) } }
            }
        }
        present(settings!)
    }

    func showSummary() {
        if summary == nil {
            summary = makeWindow(width: 620, height: 520) { [weak self] in
                Themed { SummaryView(model: self!.model) { self?.close(settings: false) } }
                    .onPreferenceChange(SheetHeightKey.self) { h in MainActor.assumeIsolated { self?.fit(self?.summary, h) } }
            }
        }
        present(summary!)
    }

    /// Sizes a sheet to its content, up to 84% of the screen (then it scrolls), keeping its top edge.
    private func fit(_ w: FloatingPanel?, _ contentHeight: CGFloat) {
        guard let w, contentHeight > 0 else { return }
        guard let screen = w.screen ?? NSScreen.main ?? NSScreen.screens.first else { return }
        let vis = screen.visibleFrame
        let h = min(contentHeight, vis.height * 0.84)
        guard abs(h - w.frame.height) > 0.5 else { return }
        var f = w.frame
        f.origin.y = f.maxY - h
        f.size.height = h
        w.setFrame(f, display: true)
    }

    private func close(settings isSettings: Bool) {
        (isSettings ? settings : summary)?.orderOut(nil)
        if isSettings { model.show("Settings saved") }
    }

    private func makeWindow<V: View>(width: CGFloat, height: CGFloat, @ViewBuilder content: () -> V) -> FloatingPanel {
        let w = FloatingPanel(contentRect: NSRect(x: 0, y: 0, width: width, height: height))
        w.level = .modalPanel
        w.styleMask.remove(.resizable)
        w.becomesKeyOnlyIfNeeded = false
        w.contentView = NSHostingView(rootView: content())
        applySharing(w, hidden: model.hideFromSharing)
        apply(appearance: w)
        return w
    }

    private func present(_ w: FloatingPanel) {
        guard let screen = NSScreen.main ?? NSScreen.screens.first else { w.orderFrontRegardless(); return }
        let vis = screen.visibleFrame
        let h = min(w.frame.height, vis.height * 0.84)
        w.setFrame(NSRect(x: vis.midX - w.frame.width / 2, y: vis.midY - h / 2, width: w.frame.width, height: h), display: true)
        w.orderFrontRegardless()
        w.makeKey()
    }

    func sharingChanged(_ hidden: Bool) {
        for w in [settings, summary].compactMap({ $0 }) { applySharing(w, hidden: hidden) }
    }

    func applyAppearance() {
        for w in [settings, summary].compactMap({ $0 }) { apply(appearance: w) }
    }

    private func apply(appearance w: NSWindow) {
        switch model.theme {
        case "dark": w.appearance = NSAppearance(named: .darkAqua)
        case "light": w.appearance = NSAppearance(named: .aqua)
        default: w.appearance = nil
        }
    }
}

// MARK: Settings

struct SettingsView: View {
    @Bindable var model: AppModel
    var close: () -> Void
    @Environment(\.palette) private var p
    @State private var newName = ""

    var body: some View {
        let s = model.meeting.settings
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                Text("Settings").font(Fonts.display(20)).foregroundStyle(p.ink)
                Text(model.connection.isConnected ? "Changes apply to the next answer."
                     : "Not connected to ears: changes can't be saved right now.")
                    .font(Fonts.ui(13)).foregroundStyle(p.mute).padding(.top, 4).padding(.bottom, 4)

                section("Answers")
                row("When to answer", "Questions from others, or only when you say \"Claude, …\"") {
                    Segmented(options: [("questions", "Questions"), ("trigger", "Only when asked"), ("off", "Off")],
                              selected: s.liveAnswers, label: "When to answer") { v in
                        model.updateSetting("live_answers", .string(v)) { $0.liveAnswers = v }
                    }
                }
                row("Answer length") {
                    Segmented(options: [("short", "Short"), ("detailed", "Detailed")], selected: s.answerLength, label: "Answer length") { v in
                        model.updateSetting("answer_length", .string(v)) { $0.answerLength = v }
                    }
                }
                row("Default language", "Hindi is written in Roman letters") {
                    Segmented(options: [("same", "Same as question"), ("en", "EN"), ("ja", "日本語"), ("hi", "Hindi")],
                              selected: s.answerLanguage, label: "Default language") { v in
                        model.updateSetting("answer_language", .string(v)) { $0.answerLanguage = v }
                    }
                }
                row("Speed or depth", "Faster answers look up less; deeper ones check more of your work") {
                    Segmented(options: [("fastest", "Fastest"), ("balanced", "Balanced"), ("deepest", "Deepest")],
                              selected: s.effort, label: "Speed or depth") { v in
                        model.updateSetting("effort", .string(v)) { $0.effort = v }
                    }
                }

                section("Knowledge")
                row("Project folder", s.projectFolder.map { Format.tildePath($0) } ?? "Not set: the meeting window's folder is used") {
                    VStack(alignment: .trailing, spacing: 4) {
                        Button("Change…") { chooseFolder() }.buttonStyle(PillButtonStyle())
                        // The folder picker is a system window outside this app; it cannot be hidden.
                        Text("The folder picker is visible to people you share with")
                            .font(Fonts.ui(11)).foregroundStyle(p.mute)
                            .multilineTextAlignment(.trailing).frame(maxWidth: 190, alignment: .trailing)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                row("Past Claude Code chats", "Earlier chats on this Mac · secrets blanked out") {
                    toggle("Past chats", s.pastChats) { v in model.updateSetting("past_chats", .bool(v)) { $0.pastChats = v } }
                }
                row("Past meetings", "Earlier ears transcripts") {
                    toggle("Past meetings", s.pastMeetings) { v in model.updateSetting("past_meetings", .bool(v)) { $0.pastMeetings = v } }
                }
                row("GitHub issues and PRs", "Read-only, for the pre-meeting brief") {
                    toggle("GitHub", s.github) { v in model.updateSetting("github", .bool(v)) { $0.github = v } }
                }

                section("Names and words to spell right")
                FlowLayout(spacing: 6) {
                    ForEach(Array(s.names.enumerated()), id: \.offset) { _, n in
                        HStack(spacing: 6) {
                            Text(n).font(Fonts.ui(12.5)).foregroundStyle(p.ink)
                            Button { setNames(s.names.filter { $0 != n }) } label: {
                                Image(systemName: "xmark").font(.system(size: 9, weight: .bold)).foregroundStyle(p.mute)
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel("Remove \(n)")
                        }
                        .padding(EdgeInsets(top: 3, leading: 9, bottom: 3, trailing: 7))
                        .background(Capsule().fill(p.fill(0.14)))
                    }
                    TextField("", text: $newName, prompt: Text("Add a name, press Enter").foregroundStyle(p.mute))
                        .textFieldStyle(.plain).font(Fonts.ui(12.5)).foregroundStyle(p.ink)
                        .frame(width: 150)
                        .padding(.horizontal, 10).padding(.vertical, 3)
                        .overlay(Capsule().strokeBorder(p.edge, style: StrokeStyle(lineWidth: 1, dash: [3, 2])))
                        .onSubmit(addName)
                        .accessibilityLabel("Add a name")
                }
                .padding(.vertical, 4)

                section("Privacy and minutes")
                row("Hide from screen sharing",
                    "Covers the panel, these sheets and the ears menu. The menu-bar item stays visible, so it shows only \"ears\" while this is on. Check it with Preview what others see.") {
                    toggle("Hide from screen sharing", model.hideFromSharing) { v in model.setHideFromSharing(v) }
                }
                row("Send only speech to the cloud", "Silence doesn't use free minutes") {
                    toggle("Send only speech", s.cloudSpeechOnly) { v in
                        model.updateSetting("cloud_speech_only", .bool(v)) { $0.cloudSpeechOnly = v }
                    }
                }
                row("Your mic on this Mac only", "Saves about a third of free minutes; your lines arrive about a second later") {
                    toggle("Mic on this Mac", s.micLocal) { v in model.updateSetting("mic_local", .bool(v)) { $0.micLocal = v } }
                }

                section("Shortcuts (from any app)")
                ForEach(HotKeys.list, id: \.letter) { k in
                    row("⌥⌘\(k.letter)  \(k.title)", model.hotKeyFailures.contains(k.letter)
                        ? "Could not be registered: another app already uses ⌥⌘\(k.letter). Use the ears menu instead." : nil) {
                        if model.hotKeyFailures.contains(k.letter) {
                            Image(systemName: "exclamationmark.triangle").foregroundStyle(p.asked)
                                .accessibilityLabel("Not registered")
                        }
                    }
                }
                Text("To stop a recording, use Stop in the panel or the ears menu; it asks first.")
                    .font(Fonts.ui(12)).foregroundStyle(p.mute).padding(.top, 6)

                HStack {
                    Spacer()
                    Button("Done", action: close).buttonStyle(PillButtonStyle(primary: true))
                        .keyboardShortcut(.defaultAction)
                }
                .padding(.top, 18)
            }
            .padding(.horizontal, 22).padding(.vertical, 20)
            .reportsSheetHeight()
        }
        .glass(opaque: true)
        .onExitCommand(perform: close)
    }

    private func section(_ title: String) -> some View {
        Text(title).font(Fonts.ui(13, .semibold)).foregroundStyle(p.mute).padding(.top, 18).padding(.bottom, 8)
    }

    private func row<C: View>(_ title: String, _ sub: String? = nil, @ViewBuilder control: () -> C) -> some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 1) {
                    Text(title).font(Fonts.ui(14)).foregroundStyle(p.ink)
                    if let sub { Text(sub).font(Fonts.ui(12)).foregroundStyle(p.mute).fixedSize(horizontal: false, vertical: true) }
                }
                Spacer(minLength: 8)
                control()
            }
            .padding(.vertical, 9)
            Rectangle().fill(p.edge2).frame(height: 1)
        }
    }

    private func toggle(_ label: String, _ value: Bool, _ set: @escaping @MainActor (Bool) -> Void) -> some View {
        EarsSwitch(label: label, isOn: Binding(get: { value }, set: { v in MainActor.assumeIsolated { set(v) } }))
    }

    private func addName() {
        let n = newName.trimmingCharacters(in: .whitespacesAndNewlines)
        newName = ""
        let names = model.meeting.settings.names
        guard !n.isEmpty, n.count <= 60, !names.contains(where: { $0.caseInsensitiveCompare(n) == .orderedSame }) else { return }
        setNames(names + [n])
        model.show("Added: spelled this way from the next line")
    }

    private func setNames(_ names: [String]) {
        model.updateSetting("names", .strings(names)) { $0.names = names }
    }

    private func chooseFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "Use folder"
        panel.message = "Answers use this project's files, read-only."
        if let f = model.meeting.settings.projectFolder { panel.directoryURL = URL(fileURLWithPath: f) }
        NSApp.activate(ignoringOtherApps: true)
        panel.level = .modalPanel + 1
        panel.begin { resp in
            guard resp == .OK, let url = panel.url else { return }
            MainActor.assumeIsolated {
                model.updateSetting("project_folder", .string(url.path)) { $0.projectFolder = url.path }
            }
        }
    }
}

// MARK: Summary

struct SummaryView: View {
    @Bindable var model: AppModel
    var close: () -> Void
    @Environment(\.palette) private var p

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                Text("\(model.meetingTitle), summary").font(Fonts.display(20)).foregroundStyle(p.ink)
                    .fixedSize(horizontal: false, vertical: true)
                Text(subtitle).font(Fonts.ui(13)).foregroundStyle(p.mute).padding(.top, 4).padding(.bottom, 16)
                    .fixedSize(horizontal: false, vertical: true)
                if let s = model.meeting.summary {
                    content(s)
                } else if let e = model.summaryError {
                    VStack(spacing: 10) {
                        Text(e).font(Fonts.ui(13)).foregroundStyle(p.soft)
                            .multilineTextAlignment(.center).fixedSize(horizontal: false, vertical: true)
                            .textSelection(.enabled)
                        if model.meeting.lines.contains(where: { !$0.isMarker }) {
                            Button("Try again") { model.requestSummary() }.buttonStyle(PillButtonStyle())
                        }
                    }
                    .padding(.vertical, 30).frame(maxWidth: .infinity)
                } else {
                    HStack(spacing: 10) {
                        if model.connection.isConnected { ProgressView().controlSize(.small) }
                        Text(model.connection.isConnected ? "Writing the summary…" : "Not connected to ears.")
                            .font(Fonts.ui(13)).foregroundStyle(p.soft)
                    }
                    .padding(.vertical, 30).frame(maxWidth: .infinity)
                }
                HStack(spacing: 8) {
                    Spacer()
                    if let s = model.meeting.summary {
                        Button("Save to Notion") { saveToNotion(s) }.buttonStyle(PillButtonStyle())
                        Button("Open as Markdown") { openMarkdown(s) }.buttonStyle(PillButtonStyle())
                    }
                    Button("Done", action: close).buttonStyle(PillButtonStyle(primary: true)).keyboardShortcut(.defaultAction)
                }
                .padding(.top, 18)
            }
            .padding(.horizontal, 22).padding(.vertical, 20)
            .reportsSheetHeight()
        }
        .glass(opaque: true)
        .onExitCommand(perform: close)
    }

    private var subtitle: String {
        let m = model.meeting
        let answers = m.answers.filter { $0.isMeetingAnswer && $0.isDone }.count
        var folder = "~/.claude-ears/sessions"
        if let path = m.summary?.markdownPath, !path.isEmpty {
            folder = Format.tildePath((path as NSString).deletingLastPathComponent)
        }
        return "\(Format.clock(model.elapsed)) · \(m.lines.count) lines · \(answers) answers · saved to \(folder) · transcript and audio kept on this Mac"
    }

    @ViewBuilder private func content(_ s: Summary) -> some View {
        Grid(horizontalSpacing: 10, verticalSpacing: 10) {
            GridRow(alignment: .top) {
                Block(title: "Decided") { list(s.decided, empty: "Nothing decided.") }
                Block(title: "Open questions") { list(s.openQuestions, empty: "No open questions.") }
            }
        }
        Block(title: "To-dos") {
            let todos = s.todos.map { t in model.meeting.todos.first { $0.id == t.id } ?? t }
            if todos.isEmpty { Text("No to-dos.").font(Fonts.ui(13)).foregroundStyle(p.mute) }
            ForEach(todos) { t in TodoRow(model: model, todo: t, withActions: false) }
        }
        .padding(.top, 10)
        if let f = s.followUp {
            Block(title: f.to.map { "Follow-up draft to \($0)" } ?? "Follow-up draft") {
                Text(f.text).font(Fonts.ui(13.5)).foregroundStyle(p.ink).fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
                HStack(spacing: 6) {
                    Button("Copy") { model.copy(f.text); model.show("Follow-up copied") }
                    Button("Open in Slack as draft") { DraftActions.slack(text: f.text, model: model) }
                }
                .buttonStyle(PillButtonStyle())
                .padding(.top, 5)
            }
            .padding(.top, 10)
        }
    }

    private func list(_ items: [String], empty: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            if items.isEmpty { Text(empty).font(Fonts.ui(13)).foregroundStyle(p.mute) }
            ForEach(Array(items.enumerated()), id: \.offset) { _, i in Bullet(text: Text(i).foregroundColor(p.ink)) }
        }
    }

    private func saveToNotion(_ s: Summary) {
        model.copy(Drafts.summaryMarkdown(s, title: "\(model.meetingTitle), summary"))
        if NSWorkspace.shared.urlForApplication(toOpen: Drafts.notionOpenURL) != nil {
            NSWorkspace.shared.open(Drafts.notionOpenURL)
            model.show("Summary copied as Markdown; paste it into a Notion page")
        } else {
            model.show("Summary copied as Markdown")
        }
    }

    private func openMarkdown(_ s: Summary) {
        let url = URL(fileURLWithPath: s.markdownPath)
        guard !s.markdownPath.isEmpty, FileManager.default.fileExists(atPath: url.path) else {
            model.show("summary.md is not there yet")
            return
        }
        NSWorkspace.shared.open(url)
        model.show("Opened summary.md")
    }
}
