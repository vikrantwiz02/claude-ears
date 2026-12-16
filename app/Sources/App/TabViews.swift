// Brief, Answers, To-dos and Transcript tabs.

import AppKit
import SwiftUI

struct BriefView: View {
    @Bindable var model: AppModel
    @Environment(\.palette) private var p

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            if let b = model.meeting.brief {
                Block(title: b.title) {
                    if b.points.isEmpty { Text("No talking points.").font(Fonts.ui(13)).foregroundStyle(p.mute) }
                    ForEach(b.points) { pt in
                        Bullet(text: pointText(pt))
                            .accessibilityLabel(pt.covered ? "Covered: \(pt.text)" : pt.text)
                    }
                }
                if !b.openWork.isEmpty {
                    Block(title: "Your open work") {
                        ForEach(Array(b.openWork.enumerated()), id: \.offset) { _, w in
                            Bullet(text: Text(w.text).foregroundColor(p.ink)
                                   + Text(w.source.isEmpty ? "" : " · \(w.source)").font(Fonts.ui(11.5)).foregroundColor(p.link))
                        }
                    }
                }
            } else {
                Block(title: "Brief") {
                    Text("No brief yet. Build one about a minute before the meeting: it reads your project folder, past chats and GitHub, read-only.")
                        .font(Fonts.ui(13)).foregroundStyle(p.soft).fixedSize(horizontal: false, vertical: true)
                }
            }
            Block(title: "Talk time") { TalkBars(model: model) }
            HStack(spacing: 8) {
                if model.briefBuilding {
                    ProgressView().controlSize(.small)
                    Text("Building the brief…").font(Fonts.ui(12)).foregroundStyle(p.mute)
                } else if let e = model.briefError {
                    Text(e).font(Fonts.ui(12)).foregroundStyle(p.recText)
                        .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                } else if let b = model.meeting.brief, b.builtAt > 0 {
                    Text("Built \(Date(timeIntervalSince1970: b.builtAt).formatted(date: .omitted, time: .shortened))")
                        .font(Fonts.ui(12)).foregroundStyle(p.mute)
                }
                Spacer()
                Button(model.meeting.brief == nil ? "Build brief" : "Rebuild") { model.buildBrief() }
                    .buttonStyle(PillButtonStyle(primary: model.meeting.brief == nil))
                    .disabled(model.briefBuilding || !model.connection.isConnected)
            }
            .padding(.horizontal, 2)
        }
    }

    private func pointText(_ pt: BriefPoint) -> Text {
        let body = Text(pt.text).foregroundColor(pt.covered ? p.mute : p.ink).strikethrough(pt.covered)
        guard !pt.source.isEmpty else { return body }
        return body + Text(" · \(pt.source)").font(Fonts.ui(11.5)).foregroundColor(p.link)
    }
}

struct TalkBars: View {
    var model: AppModel
    @Environment(\.palette) private var p

    var body: some View {
        let order = ["You"] + model.meeting.speakerOrder
        let shares = Format.talkShares(model.meeting.talk, order: order)
        if shares.isEmpty {
            Text("Shares of speaking time appear once people talk.").font(Fonts.ui(12)).foregroundStyle(p.mute)
        } else {
            VStack(spacing: 6) {
                ForEach(shares, id: \.0) { who, pct in
                    HStack(spacing: 8) {
                        Text(who).lineLimit(1).frame(width: 64, alignment: .leading)
                        GeometryReader { g in
                            Capsule().fill(p.color(for: who, order: model.meeting.speakerOrder))
                                .frame(width: max(4, g.size.width * pct / 100), height: 6)
                                .frame(maxHeight: .infinity, alignment: .center)
                                .animation(.easeOut(duration: 0.4), value: pct)
                        }
                        .frame(height: 10)
                        Text("\(Int(pct.rounded()))%").foregroundStyle(p.mute).font(Fonts.mono(12))
                            .frame(width: 36, alignment: .trailing)
                    }
                    .font(Fonts.ui(12))
                    .foregroundStyle(p.soft)
                    .accessibilityElement(children: .combine)
                }
            }
        }
    }
}

struct AnswersView: View {
    var model: AppModel
    @Environment(\.palette) private var p

    var body: some View {
        let hist = model.meeting.history
        if hist.isEmpty {
            EmptyNote(text: "Answers to questions in this meeting collect here.")
        } else {
            VStack(alignment: .leading, spacing: 9) {
                ForEach(hist) { a in
                    VStack(alignment: .leading, spacing: 4) {
                        (Text(a.kind == "ask" ? "You asked" : a.speaker).bold()
                            .foregroundColor(p.color(for: a.kind == "ask" ? "You" : a.speaker, order: model.meeting.speakerOrder))
                         + Text(" · \(Format.clock(a.t)) · \(a.question)").foregroundColor(p.mute))
                            .font(Fonts.ui(12.5))
                            .fixedSize(horizontal: false, vertical: true)
                            .padding(.trailing, 52)  // room for Copy
                        Text("💬 \(a.say)").font(Fonts.display(14)).foregroundStyle(p.ink)
                            .fixedSize(horizontal: false, vertical: true)
                            .textSelection(.enabled)
                        if !a.sources.isEmpty {
                            Text(a.sources.map { $0.isGuess ? $0.label : "from \($0.label)" }.joined(separator: " · "))
                                .font(Fonts.ui(11.5)).foregroundStyle(p.link)
                        }
                    }
                    .padding(.horizontal, 11).padding(.vertical, 10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 12).fill(p.fill(0.07)))
                    .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(p.edge2, lineWidth: 1))
                    // In-panel Copy instead of a context menu (menus are separate windows).
                    .overlay(alignment: .topTrailing) {
                        Button("Copy") { model.copy(a.say); model.show("Answer copied") }
                            .buttonStyle(PillButtonStyle())
                            .padding(6)
                            .accessibilityLabel("Copy answer")
                    }
                }
            }
        }
    }
}

struct TodoRow: View {
    var model: AppModel
    var todo: Todo
    var withActions: Bool
    @Environment(\.palette) private var p

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            if model.canTick(todo.id) {
                Toggle("", isOn: Binding(get: { todo.done }, set: { model.setTodo(todo.id, done: $0) }))
                    .toggleStyle(.checkbox).labelsHidden().tint(p.live)
                    .accessibilityLabel("Done: \(todo.text)")
            } else {
                // Only in the summary: the server cannot tick it, so it is read-only.
                Text("•").font(Fonts.ui(13.5)).foregroundStyle(p.mute).frame(width: 14)
            }
            VStack(alignment: .leading, spacing: 2) {
                Text(todo.text).font(Fonts.ui(13.5))
                    .foregroundStyle(todo.done ? p.mute : p.ink).strikethrough(todo.done)
                    .fixedSize(horizontal: false, vertical: true)
                Text(meta).font(Fonts.ui(11.5)).foregroundStyle(p.mute)
                if withActions {
                    FlowLayout(spacing: 6) {
                        if todo.isMine {
                            Button("Create GitHub issue") { DraftActions.githubIssue(todo, model: model) }
                            Button("Add reminder") { DraftActions.reminder(todo, model: model) }
                        } else {
                            Button("Draft Slack follow-up") { DraftActions.slack(text: Drafts.slackFollowUp(todo), model: model) }
                        }
                    }
                    .buttonStyle(PillButtonStyle())
                    .padding(.top, 5)
                }
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 11).padding(.vertical, 10)
        .background(RoundedRectangle(cornerRadius: 12).fill(p.fill(0.07)))
        .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(p.edge2, lineWidth: 1))
    }

    private var meta: String {
        var parts = [todo.owner]
        if let d = todo.due, !d.isEmpty { parts.append("due \(d)") }
        parts.append("heard at \(Format.clock(todo.t))")
        return parts.joined(separator: " · ")
    }
}

struct TodosView: View {
    var model: AppModel
    var body: some View {
        if model.meeting.todos.isEmpty {
            EmptyNote(text: "Things people agree to do are picked up here, so nothing gets lost after the call.")
        } else {
            VStack(spacing: 8) {
                ForEach(model.meeting.todos) { t in TodoRow(model: model, todo: t, withActions: true) }
            }
        }
    }
}

struct TranscriptView: View {
    @Bindable var model: AppModel
    var proxy: ScrollViewProxy
    @Environment(\.palette) private var p

    var body: some View {
        let q = model.transcriptQuery
        let lines = model.meeting.lines.filter { Format.matches($0, query: q) }
        VStack(alignment: .leading, spacing: 10) {
            TextField("", text: $model.transcriptQuery, prompt: Text("Search this meeting").foregroundStyle(p.mute))
                .textFieldStyle(.plain).font(Fonts.ui(13)).foregroundStyle(p.ink)
                .padding(.horizontal, 11).padding(.vertical, 8)
                .background(RoundedRectangle(cornerRadius: 10).fill(Color.black.opacity(0.16)))
                .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(p.edge, lineWidth: 1))
                .accessibilityLabel("Search this meeting")
            if lines.isEmpty {
                EmptyNote(text: q.trimmingCharacters(in: .whitespaces).isEmpty
                          ? "The transcript appears here as people talk." : "No lines match \"\(q)\".")
            } else {
                if !q.trimmingCharacters(in: .whitespaces).isEmpty {
                    Text("\(lines.count) of \(model.meeting.lines.count) lines").font(Fonts.ui(11.5)).foregroundStyle(p.mute)
                }
                LazyVStack(alignment: .leading, spacing: 7) {
                    ForEach(lines) { l in
                        LineRow(line: l, query: q, showTr: model.showTranslations, order: model.meeting.speakerOrder).id(l.id)
                    }
                }
                Color.clear.frame(height: 1).id("transcript-end")
            }
        }
        .onChange(of: model.meeting.lines.last?.id) { _, _ in
            if q.trimmingCharacters(in: .whitespaces).isEmpty { proxy.scrollTo("transcript-end", anchor: .bottom) }
        }
        .onAppear { proxy.scrollTo("transcript-end", anchor: .bottom) }
    }
}

/// Open-only follow-up actions: each opens a prefilled draft or copies text. Nothing is
/// sent or created without the user finishing it in the other app.
@MainActor
enum DraftActions {
    static func githubIssue(_ todo: Todo, model: AppModel) {
        let body = Drafts.issueBody(todo, meeting: model.meetingTitle)
        if let repo = Drafts.githubRepo(folder: model.projectFolder),
           let url = Drafts.githubIssueURL(repo: repo, title: todo.text, body: body) {
            NSWorkspace.shared.open(url)
            model.show("Issue draft opened; nothing is created until you submit it")
        } else {
            model.copy("\(todo.text)\n\n\(body)")
            model.show("No GitHub repo in the project folder; issue text copied")
        }
    }

    static func reminder(_ todo: Todo, model: AppModel) {
        model.copy(Drafts.reminderText(todo))
        if let app = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.apple.reminders") {
            NSWorkspace.shared.openApplication(at: app, configuration: NSWorkspace.OpenConfiguration())
        }
        model.show("Reminder text copied; paste it into Reminders")
    }

    static func slack(text: String, model: AppModel) {
        model.copy(text)
        if NSWorkspace.shared.urlForApplication(toOpen: Drafts.slackOpenURL) != nil {
            NSWorkspace.shared.open(Drafts.slackOpenURL)
            model.show("Slack draft copied; paste it, nothing is sent until you click Send")
        } else {
            model.show("Slack draft copied")
        }
    }
}
