// The app's state and actions. Owns the live connection, applies events through the
// Core reducer and turns button presses into API calls. Windows and the menu bar item
// observe it.

import AppKit
import Foundation
import Observation
import SwiftUI

enum Tab: String, CaseIterable {
    case brief, live, answers, todos, transcript
    var title: String {
        switch self {
        case .brief: return "Brief"
        case .live: return "Live"
        case .answers: return "Answers"
        case .todos: return "To-dos"
        case .transcript: return "Transcript"
        }
    }
}

enum Connection: Equatable {
    case connecting(String)
    case connected
    case offline(String)

    var isConnected: Bool { self == .connected }
}

struct Toast: Equatable {
    var id = UUID()
    var text: String
}

struct AskReply: Equatable {
    var text: String
    var eid: String?
    var error: String?
}

@MainActor
@Observable
final class AppModel {
    // Data from ears
    var meeting = MeetingState()
    var statusAt = Date()
    var connection: Connection = .connecting("Connecting to ears…")
    @ObservationIgnored private(set) var client: APIClient?

    // Live card
    var focus = LiveFocus()
    /// Answers (or rewrites) to type out when they appear done in the Live card.
    var animate: Set<String> = []
    var feedback: [String: Bool] = [:]

    // UI
    var tab: Tab = Tab(rawValue: UserDefaults.standard.string(forKey: "tab") ?? "") ?? .live {
        didSet { UserDefaults.standard.set(tab.rawValue, forKey: "tab") }
    }
    var now = Date()
    var toast: Toast?
    var alertText: String?
    var nudgeDismissed: String?
    var dismissedWarnings: Set<String> = []
    /// Notes from the last start (shown once, until dismissed).
    var notes: [String] = []
    var askText = ""
    var askFocus = 0
    var reply: AskReply?
    var transcriptQuery = ""
    var briefBuilding = false
    var summaryRequested = false
    var previewOn = false
    var panelVisible = true

    var compact: Bool {
        didSet { UserDefaults.standard.set(compact, forKey: "compact"); hooks.compactChanged(compact) }
    }
    /// "system", "dark" or "light".
    var theme: String {
        didSet { UserDefaults.standard.set(theme, forKey: "theme"); hooks.themeChanged() }
    }
    var showTranslations: Bool {
        didSet { UserDefaults.standard.set(showTranslations, forKey: "translations") }
    }
    /// Panel and sheets are left out of screen sharing when on (the default).
    var hideFromSharing: Bool {
        didSet {
            UserDefaults.standard.set(hideFromSharing, forKey: "hideFromSharing")
            if oldValue != hideFromSharing { hooks.sharingChanged(hideFromSharing) }
        }
    }

    struct Hooks {
        var sharingChanged: @MainActor (Bool) -> Void = { _ in }
        var compactChanged: @MainActor (Bool) -> Void = { _ in }
        var themeChanged: @MainActor () -> Void = {}
        var setPanelVisible: @MainActor (Bool) -> Void = { _ in }
        var focusPanel: @MainActor () -> Void = {}
        var openSettings: @MainActor () -> Void = {}
        var openSummary: @MainActor () -> Void = {}
        var previewChanged: @MainActor (Bool) -> Void = { _ in }
    }
    @ObservationIgnored var hooks = Hooks()

    @ObservationIgnored let firstName: String?
    @ObservationIgnored private var alerted: Set<String> = []
    @ObservationIgnored private var connectionTask: Task<Void, Never>?
    @ObservationIgnored private var clockTask: Task<Void, Never>?
    @ObservationIgnored private var toastTask: Task<Void, Never>?
    @ObservationIgnored private var alertTask: Task<Void, Never>?
    @ObservationIgnored let home: URL

    init() {
        let d = UserDefaults.standard
        compact = d.bool(forKey: "compact")
        theme = d.string(forKey: "theme") ?? "system"
        showTranslations = d.object(forKey: "translations") as? Bool ?? true
        hideFromSharing = d.object(forKey: "hideFromSharing") as? Bool ?? true
        firstName = d.string(forKey: "firstName") ?? Format.firstName()
        home = Discovery.home()
    }

    // MARK: Connection

    func start() {
        let launcher = ServerLauncher(home: home) { [weak self] msg in
            Task { @MainActor [weak self] in
                if self?.connection.isConnected == false { self?.connection = .connecting(msg) }
            }
        }
        let conn = LiveConnection { try await launcher.endpoint() }
        connectionTask = Task { [weak self] in
            for await signal in conn.signals() {
                guard let self else { return }
                self.handle(signal)
            }
        }
        clockTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 1_000_000_000)
                self?.now = Date()
            }
        }
    }

    func handle(_ signal: ConnectionSignal) {
        switch signal {
        case .connected(let c, let snap):
            client = c
            let sessionChanged = snap.status.session != meeting.status.session
            meeting.apply(snapshot: snap)
            statusAt = Date()
            connection = .connected
            if hideFromSharing != snap.settings.hideFromSharing { hideFromSharing = snap.settings.hideFromSharing }
            if sessionChanged { focus.reset(); reply = nil }
            if focus.current == nil, let last = meeting.answers.last(where: { $0.isMeetingAnswer && $0.variantOf == nil }) {
                focus.receive(last)
            }
        case .event(let e):
            apply(e)
        case .disconnected(let reason, _):
            client = nil
            connection = meeting.status.session == nil && connection != .connected
                ? .connecting(reason) : .offline(reason)
        }
    }

    func apply(_ e: ServerEvent) {
        if case .line(let l) = e, !alerted.contains(l.id), Format.isAskedOfMe(l, firstName: firstName) {
            alerted.insert(l.id)
            flashAlert()
        }
        var before: Answer?
        if case .answer(let a) = e { before = meeting.answer(a.eid) }
        if case .status = e { statusAt = Date() }
        switch meeting.apply(e) {
        case .newAnswer(let a):
            // A second meeting window answering the same question is not shown.
            if !meeting.isDuplicate(a) { focus.receive(a) }
        case .updatedAnswer(let a):
            if a.state == "skipped", a.isMeetingAnswer {
                let previous = meeting.answers.last { $0.isMeetingAnswer && $0.isDone && $0.eid != a.eid && $0.variantOf == nil }
                focus.skip(a.eid, fallback: previous?.eid)
            }
            if a.isDone, let line = a.lineId, meeting.primaryAnswer(line: line) == a.eid {
                // This answer finished first: it replaces a sibling the card was showing.
                for eid in [focus.current].compactMap({ $0 }) + focus.queue where eid != a.eid {
                    if meeting.answer(eid)?.lineId == line { focus.replace(eid, with: a.eid) }
                }
                if focus.current == nil && !focus.queue.contains(a.eid) { focus.receive(a) }
            }
            if before?.isThinking == true, a.isDone {
                let shown = a.eid == focus.current && focus.display == nil
                let shownRewrite = a.variantOf != nil && a.variantOf == focus.current && a.want == focus.display
                if shown || shownRewrite { animate.insert(a.eid) }
            }
        case .started:
            focus.reset(); reply = nil; nudgeDismissed = nil; summaryRequested = false
            feedback = [:]; animate = []; alerted = []
        case .briefUpdated:
            briefBuilding = false
        case .error(let text):
            briefBuilding = false
            show(text)
        case .stopped:
            // Stopped here or elsewhere (for example /listen stop): show the summary.
            if !summaryRequested { requestSummary() }
        case .summaryReady, .nudged, .newLine, .none:
            break
        }
    }

    // MARK: Derived

    var status: Status { meeting.status }
    var elapsed: Double { meeting.elapsed(since: statusAt, now: now) }
    var isRecording: Bool { status.recording }
    var currentAnswer: Answer? { meeting.answer(focus.current) }

    /// The text shown for the Live card: the original or the chosen rewrite.
    func displayed(_ a: Answer) -> (text: String, eid: String, thinking: Bool, failed: Bool) {
        guard let want = focus.display else { return (a.say, a.eid, a.isThinking, a.state == "failed") }
        guard let v = meeting.variant(of: a.eid, want: want) else { return ("", a.eid, true, false) }
        return (v.say, v.eid, v.isThinking, v.state == "failed")
    }

    func originalLanguage(_ a: Answer) -> String {
        AnswerLanguage.of(lineLang: meeting.line(a.lineId)?.lang, text: a.question)
    }

    var visibleWarnings: [String] { status.warnings.filter { !dismissedWarnings.contains($0) } }

    var chipTerm: String? { Format.chipTerm(lines: meeting.lines, names: meeting.settings.names) }

    var projectFolder: String? { meeting.settings.projectFolder ?? status.meetingWindow.folder }

    var meetingTitle: String {
        if let t = meeting.summary?.title, !t.isEmpty { return t }
        if let t = meeting.brief?.title, !t.isEmpty { return t.components(separatedBy: " · ").first ?? t }
        return "Meeting"
    }

    // MARK: Feedback to the user

    func show(_ text: String) {
        let t = Toast(text: text)
        toast = t
        toastTask?.cancel()
        toastTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 2_200_000_000)
            if self?.toast?.id == t.id { self?.toast = nil }
        }
    }

    private func flashAlert() {
        alertText = firstName.map { "\($0), you were asked a question" } ?? "You were asked a question"
        alertTask?.cancel()
        alertTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 6_000_000_000)
            if !Task.isCancelled { self?.alertText = nil }
        }
    }

    /// Runs an API call; a failure becomes a toast with the server's sentence.
    private func call(_ body: @escaping @MainActor (APIClient) async throws -> Void, failed: (@MainActor () -> Void)? = nil) {
        guard let client else {
            show("ears is not connected yet.")
            failed?()
            return
        }
        Task { @MainActor in
            do { try await body(client) } catch {
                show("\(error)")
                failed?()
            }
        }
    }

    // MARK: Recording

    func startRecording(mode: String = "both", local: Bool = false) {
        call { c in
            let notes = try await c.start(mode: mode, local: local)
            self.notes = notes
            self.show(local ? "Recording on this Mac only" : "Recording")
        }
    }

    func togglePause() {
        guard isRecording else { show("No recording is running."); return }
        let pausing = !status.paused
        call { c in
            if pausing { try await c.pause() } else { try await c.resume() }
            self.show(pausing ? "Recording paused" : "Recording resumed")
        }
    }

    /// Stop and show the summary (or show the summary of a meeting that already stopped).
    func stopAndSummarize() {
        if isRecording {
            call { c in
                try await c.stop()
                if !self.summaryRequested { self.requestSummary() }
            }
        } else if status.session != nil {
            requestSummary()
        } else {
            show("No recording is running.")
        }
    }

    func requestSummary() {
        summaryRequested = true
        hooks.openSummary()
        guard meeting.summary == nil else { return }
        call { c in
            if let s = try await c.summary() { self.meeting.summary = s }
        }
    }

    func setLiveAnswers(_ on: Bool) {
        meeting.status.liveAnswers = on
        call({ c in
            try await c.live(on)
            self.show(on ? "Live answers on" : "Live answers off; transcript keeps going")
        }, failed: { self.meeting.status.liveAnswers = !on })
    }

    // MARK: Panel

    func togglePanel() {
        panelVisible.toggle()
        hooks.setPanelVisible(panelVisible)
    }

    func focusAsk() {
        compact = false
        if !panelVisible { panelVisible = true; hooks.setPanelVisible(true) }
        hooks.focusPanel()
        askFocus += 1
    }

    func toggleTheme(currentlyDark: Bool) {
        theme = currentlyDark ? "light" : "dark"
        show(currentlyDark ? "Light panel" : "Dark panel")
    }

    func setHideFromSharing(_ on: Bool) {
        hideFromSharing = on
        show(on ? "Hidden from screen sharing" : "Visible to people you share with")
        guard client != nil else { return }
        updateSetting("hide_from_sharing", .bool(on)) { $0.hideFromSharing = on }
    }

    func setPreview(_ on: Bool) {
        previewOn = on
        hooks.previewChanged(on)
    }

    // MARK: Live card actions

    func copyAnswer() {
        guard let a = currentAnswer else { return }
        let text = displayed(a).text
        guard !text.isEmpty else { return }
        copy(text)
        show("Answer copied")
    }

    func copy(_ text: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }

    /// Show the original (nil) or a rewrite ("detail", "shorter", "en", "ja", "hi").
    func showRewrite(_ want: String?) {
        guard let cur = focus.current, let a = currentAnswer else { return }
        var want = want
        if want == originalLanguage(a) { want = nil }
        focus.display = want
        guard let want else { return }
        if let v = meeting.variant(of: cur, want: want), v.state != "failed" { return }
        call({ c in _ = try await c.variant(eid: cur, want: want) },
             failed: { if self.focus.display == want { self.focus.display = nil } })
    }

    func toggleLength() {
        showRewrite(LengthToggle.target(answerLength: meeting.settings.answerLength, display: focus.display))
    }

    func togglePin() {
        focus.togglePin()
        show(focus.pinned ? "Pinned: new questions wait below" : "Unpinned")
    }

    func pick(_ eid: String) { focus.pick(eid) }

    func rate(_ eid: String, good: Bool) {
        let value: Bool? = feedback[eid] == good ? nil : good
        feedback[eid] = value
        if let value { show(value ? "Thanks, noted" : "Noted. Kept on this Mac to tune answers") }
        call { c in try await c.feedback(eid: eid, good: value) }
    }

    // MARK: Ask

    func ask(_ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        let clipped = String(t.prefix(500))
        reply = AskReply(text: clipped)
        tab = .live
        guard let client else { reply?.error = "ears is not connected yet."; return }
        Task { @MainActor in
            do {
                let eid = try await client.ask(clipped)
                if self.reply?.text == clipped { self.reply?.eid = eid; self.animate.insert(eid) }
            } catch {
                if self.reply?.text == clipped { self.reply?.error = "\(error)" }
            }
        }
    }

    func submitAsk() {
        let t = askText
        askText = ""
        ask(t)
    }

    // MARK: To-dos, brief, settings

    func setTodo(_ id: String, done: Bool) {
        guard let i = meeting.todos.firstIndex(where: { $0.id == id }) else { return }
        meeting.todos[i].done = done
        call({ c in try await c.setTodo(id: id, done: done) }, failed: {
            if let j = self.meeting.todos.firstIndex(where: { $0.id == id }) { self.meeting.todos[j].done = !done }
        })
    }

    func buildBrief() {
        briefBuilding = true
        call({ c in
            try await c.buildBrief()
            try? await Task.sleep(nanoseconds: 180_000_000_000)
            self.briefBuilding = false
        }, failed: { self.briefBuilding = false })
    }

    /// Optimistic settings change: applied locally, then saved; reverted if refused.
    func updateSetting(_ key: String, _ value: JSONValue, local: (inout Settings) -> Void) {
        let old = meeting.settings
        local(&meeting.settings)
        call({ c in
            self.meeting.settings = try await c.updateSettings([key: value])
        }, failed: { self.meeting.settings = old })
    }
}
