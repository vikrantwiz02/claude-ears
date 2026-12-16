// The Live tab: the current question with its suggested answer, the reply to a typed
// question, and the last lines of the transcript.

import AppKit
import SwiftUI

struct LiveTab: View {
    @Bindable var model: AppModel
    @Environment(\.palette) private var p

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            NowCard(model: model, compact: false)
            if let r = model.reply { ReplyCard(model: model, reply: r).padding(.top, 10) }
            HStack {
                Text("Live transcript")
                Spacer()
                Button(model.showTranslations ? "Translations on" : "Translations off") { model.showTranslations.toggle() }
                    .buttonStyle(.plain).foregroundStyle(p.link)
                    .accessibilityAddTraits(model.showTranslations ? .isSelected : [])
            }
            .font(Fonts.ui(12, .semibold))
            .foregroundStyle(p.mute)
            .padding(.horizontal, 2).padding(.top, 16).padding(.bottom, 8)
            VStack(alignment: .leading, spacing: 7) {
                let last = model.meeting.lines.suffix(4)
                if last.isEmpty {
                    Text(model.isRecording ? "Waiting for the first words…" : "The transcript appears here while ears records.")
                        .font(Fonts.ui(13)).foregroundStyle(p.mute)
                }
                ForEach(Array(last)) { l in
                    LineRow(line: l, query: "", showTr: model.showTranslations, order: model.meeting.speakerOrder)
                        .transition(.opacity.combined(with: .offset(y: 4)))
                }
            }
            .animation(.easeOut(duration: 0.25), value: model.meeting.lines.last?.id)
            .accessibilityElement(children: .contain)
            .accessibilityLabel("Live transcript")
        }
    }
}

struct NowCard: View {
    @Bindable var model: AppModel
    var compact: Bool
    @Environment(\.palette) private var p
    @State private var openSource: Int?

    var body: some View {
        Group {
            if let a = model.currentAnswer { card(a) } else { empty }
        }
        .onChange(of: model.focus.current) { _, _ in openSource = nil }
    }

    private var emptyText: String {
        if !model.connection.isConnected && model.meeting.status.session == nil { return "Waiting for ears…" }
        if !model.isRecording { return "Not recording. Start from the menu bar or the record button above." }
        if !model.status.liveAnswers { return "Live answers are off. The transcript keeps going." }
        if !model.status.meetingWindow.connected {
            return "Listening. Suggested answers need the meeting window: start it in your project folder (see /listen status)."
        }
        return "Listening. When someone asks a question, a suggested answer appears here."
    }

    private var empty: some View {
        Text(emptyText)
            .font(Fonts.ui(13)).foregroundStyle(p.mute)
            .multilineTextAlignment(.center)
            .frame(maxWidth: .infinity)
            .padding(.vertical, compact ? 10 : 26).padding(.horizontal, 12)
            .background(compact ? nil : RoundedRectangle(cornerRadius: 14).fill(p.fill(0.07)))
            .overlay(compact ? nil : RoundedRectangle(cornerRadius: 14).strokeBorder(p.edge2, lineWidth: 1))
    }

    private func card(_ a: Answer) -> some View {
        let shown = model.displayed(a)
        let color = p.color(for: a.speaker, order: model.meeting.speakerOrder)
        return VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .top, spacing: 9) {
                Text(String(a.speaker.prefix(1)))
                    .font(Fonts.ui(11, .bold)).foregroundStyle(Color(hex: 0x11151B))
                    .frame(width: 26, height: 26).background(Circle().fill(color))
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 6) {
                        Text(a.kind == "wake" ? "You asked" : a.speaker).foregroundStyle(p.soft)
                        Text(Format.clock(a.t)).foregroundStyle(p.faint).font(Fonts.mono(12, .medium))
                    }
                    .font(Fonts.ui(12, .semibold))
                    Text(a.question).font(Fonts.ui(14)).foregroundStyle(p.ink).fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)
                    if let tr = a.questionTr ?? model.meeting.line(a.lineId)?.tr, model.showTranslations {
                        Text(tr).font(Fonts.ui(12.5)).foregroundStyle(p.mute).padding(.top, 2)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            answerBlock(a, shown).padding(.top, compact ? 8 : 11)
            if !model.focus.queue.isEmpty && !compact { queue }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(compact ? 0 : 12)
        .background(compact ? nil : RoundedRectangle(cornerRadius: 14).fill(p.fill(0.07)))
        .overlay(compact ? nil : RoundedRectangle(cornerRadius: 14).strokeBorder(p.edge2, lineWidth: 1))
    }

    private func answerBlock(_ a: Answer, _ shown: (text: String, eid: String, thinking: Bool, failed: Bool)) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 6) {
                if shown.thinking {
                    Spinner()
                    Text(model.focus.display == nil ? "Checking your chats, repo and GitHub" : "Rewriting…")
                } else {
                    Text("Suggested answer")
                    Spacer()
                    if a.isDone {
                        Text("Confidence: \(a.confidenceLabel)").fontWeight(.medium).foregroundStyle(p.mute)
                    }
                }
            }
            .font(Fonts.ui(11, .semibold))
            .foregroundStyle(p.link)

            Group {
                if shown.thinking {
                    Caret().frame(height: 24, alignment: .center)
                } else if a.state == "skipped" && model.focus.display == nil {
                    Text("No answer needed (small talk).").font(Fonts.ui(14)).foregroundStyle(p.mute)
                } else if shown.failed || (a.state == "failed" && model.focus.display == nil) {
                    // A dropped question or rewrite says why (contract v1.1).
                    Text(model.meeting.answer(shown.eid)?.failureReason ?? "No answer this time. The meeting window may be busy or closed.")
                        .font(Fonts.ui(14)).foregroundStyle(p.mute).fixedSize(horizontal: false, vertical: true)
                } else {
                    RevealText(text: shown.text, animate: model.animate.contains(shown.eid),
                               font: Fonts.display(compact ? 16 : 17), color: p.ink) {
                        model.animate.remove(shown.eid)
                    }
                    .id(shown.eid)
                }
            }
            .frame(minHeight: 24, alignment: .leading)
            .padding(.top, 5)

            if !a.sources.isEmpty && !shown.thinking {
                FlowLayout(spacing: 6) {
                    ForEach(Array(a.sources.enumerated()), id: \.offset) { i, s in sourceChip(s, i) }
                }
                .padding(.top, 9)
                if let i = openSource, i < a.sources.count {
                    Text(a.sources[i].detail.isEmpty ? "No more detail for this source." : a.sources[i].detail)
                        .font(Fonts.ui(12)).foregroundStyle(p.soft)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.horizontal, 10).padding(.vertical, 8)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(RoundedRectangle(cornerRadius: 9).fill(Color.black.opacity(0.18)))
                        .padding(.top, 8)
                        .textSelection(.enabled)
                }
            }
            if a.isDone { actions(a, shown).padding(.top, 11) }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 12).padding(.vertical, 11)
        .background(RoundedRectangle(cornerRadius: 12).fill(p.answerBg))
        .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(p.answer.opacity(0.25), lineWidth: 1))
    }

    private func sourceChip(_ s: Source, _ i: Int) -> some View {
        HStack(spacing: 5) {
            Text(s.isGuess ? s.label : "From \(s.label)")
            Button("why") { openSource = openSource == i ? nil : i }
                .buttonStyle(.plain).foregroundStyle(p.link)
                .accessibilityLabel("Why: \(s.label)")
                .accessibilityAddTraits(openSource == i ? .isSelected : [])
        }
        .font(Fonts.ui(11.5, .medium))
        .foregroundStyle(s.isGuess ? p.guessText : p.soft)
        .padding(.horizontal, 8).padding(.vertical, 3)
        .background(Capsule().fill(p.fill(0.12)))
        .overlay(Capsule().strokeBorder(s.isGuess ? p.asked.opacity(0.35) : p.edge2, lineWidth: 1))
    }

    private func actions(_ a: Answer, _ shown: (text: String, eid: String, thinking: Bool, failed: Bool)) -> some View {
        let langSel = ["en", "ja", "hi"].contains(model.focus.display ?? "") ? model.focus.display! : model.originalLanguage(a)
        return FlowLayout(spacing: 6) {
            Button("Copy") { model.copyAnswer() }.buttonStyle(PillButtonStyle(primary: true))
                .disabled(shown.text.isEmpty)
            if !compact {
                Button(LengthToggle.label(answerLength: model.meeting.settings.answerLength, display: model.focus.display)) {
                    model.toggleLength()
                }
                .buttonStyle(PillButtonStyle())
            }
            Segmented(options: [("en", "EN"), ("ja", "日本語"), ("hi", "Hindi")], selected: langSel, label: "Answer language") {
                model.showRewrite($0)
            }
            if !compact {
                Button(model.focus.pinned ? "Pinned" : "Pin") { model.togglePin() }
                    .buttonStyle(PillButtonStyle(pressed: model.focus.pinned))
                    .accessibilityLabel(model.focus.pinned ? "Pinned: new questions wait below" : "Pin to keep it on screen")
                Button("👍") { model.rate(a.eid, good: true) }
                    .buttonStyle(PillButtonStyle(pressed: model.feedback[a.eid] == true))
                    .accessibilityLabel("Good answer")
                Button("👎") { model.rate(a.eid, good: false) }
                    .buttonStyle(PillButtonStyle(pressed: model.feedback[a.eid] == false))
                    .accessibilityLabel("Bad answer")
            }
        }
    }

    private var queue: some View {
        FlowLayout(spacing: 6) {
            Text("Also asked:").font(Fonts.ui(12)).foregroundStyle(p.mute).padding(.vertical, 4)
            ForEach(model.focus.queue, id: \.self) { eid in
                if let q = model.meeting.answer(eid) {
                    Button { model.pick(eid) } label: {
                        Text("\(q.speaker): \(String(q.question.prefix(34)))\(q.question.count > 34 ? "…" : "")")
                            .font(Fonts.ui(12, .medium)).foregroundStyle(p.soft)
                            .padding(.horizontal, 9).padding(.vertical, 4)
                            .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(p.edge, style: StrokeStyle(lineWidth: 1, dash: [3, 2])))
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
            }
        }
        .padding(.top, 8)
    }
}

struct ReplyCard: View {
    var model: AppModel
    var reply: AskReply
    @Environment(\.palette) private var p

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("You asked: \(reply.text)").font(Fonts.ui(12, .semibold)).foregroundStyle(p.mute)
                .fixedSize(horizontal: false, vertical: true)
            if let e = reply.error {
                Text(e).font(Fonts.ui(13.5)).foregroundStyle(p.soft)
            } else if let a = model.meeting.answer(reply.eid), a.isFinished {
                if a.isDone {
                    RevealText(text: a.say, animate: model.animate.contains(a.eid), font: Fonts.ui(13.5), color: p.ink) {
                        model.animate.remove(a.eid)
                    }
                    if !a.sources.isEmpty {
                        Text(a.sources.map { $0.isGuess ? $0.label : "from \($0.label)" }.joined(separator: " · "))
                            .font(Fonts.ui(11.5)).foregroundStyle(p.link)
                    }
                } else {
                    Text(a.failureReason ?? "No answer this time. The meeting window may be busy or closed.")
                        .font(Fonts.ui(13.5)).foregroundStyle(p.mute).fixedSize(horizontal: false, vertical: true)
                }
            } else {
                Caret()
            }
        }
        .padding(.horizontal, 12).padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 12).fill(p.fill(0.08)))
        .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(p.edge2, lineWidth: 1))
    }
}

/// One transcript line: time, speaker, text with corrected names underlined and search
/// matches highlighted, translation below, and a "question" tag.
struct LineRow: View {
    var line: Line
    var query: String
    var showTr: Bool
    var order: [String]
    @Environment(\.palette) private var p
    /// The "corrected from your names list" note, shown inline (no tooltip: tooltips are
    /// system windows that screen sharing would show).
    @State private var showFix = false

    var body: some View {
        if line.isMarker { marker } else { speech }
    }

    /// ears' own lines ("— paused 00:12:00–00:14:35 —"): a centred, muted divider.
    private var marker: some View {
        HStack(spacing: 8) {
            Rectangle().fill(p.edge).frame(height: 1)
            Text(highlighted(line.text, base: p.mute)).font(Fonts.ui(11.5, .medium)).lineLimit(1).fixedSize()
            Rectangle().fill(p.edge).frame(height: 1)
        }
        .padding(.vertical, 2)
        .accessibilityElement(children: .combine)
    }

    private var speech: some View {
        HStack(alignment: .top, spacing: 9) {
            Text(Format.clock(line.t)).font(Fonts.mono(11.5)).foregroundStyle(p.faint)
                .frame(width: 38, alignment: .leading).padding(.top, 1)
            VStack(alignment: .leading, spacing: 1) {
                Text(attributed).font(Fonts.ui(13)).fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
                if showTr, let tr = line.tr, !tr.isEmpty {
                    Text(highlighted(tr, base: p.mute)).font(Fonts.ui(12)).fixedSize(horizontal: false, vertical: true)
                }
                if showFix && !line.fixes.isEmpty {
                    Text(Format.fixHelp(line.fixes)).font(Fonts.ui(11.5)).foregroundStyle(p.live)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            .opacity(line.isFinal ? 1 : 0.6)
            Spacer(minLength: 0)
            if !line.fixes.isEmpty {
                Button { showFix.toggle() } label: {
                    Text("fixed").font(Fonts.ui(10, .semibold)).foregroundStyle(p.live)
                        .padding(.horizontal, 6)
                        .overlay(Capsule().strokeBorder(p.live.opacity(0.35), lineWidth: 1))
                        .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(Format.fixHelp(line.fixes))
            }
            if line.question {
                Text("question").font(Fonts.ui(10, .semibold)).foregroundStyle(p.link)
                    .padding(.horizontal, 6)
                    .overlay(Capsule().strokeBorder(p.link.opacity(0.35), lineWidth: 1))
            }
        }
        .accessibilityElement(children: .combine)
    }

    private var attributed: AttributedString {
        var who = AttributedString(line.speaker)
        who.font = Fonts.ui(13, .semibold)
        who.foregroundColor = p.color(for: line.speaker, order: order)
        var text = highlighted(line.text, base: line.question ? p.ink : p.soft)
        for (r, _) in Format.fixRanges(line) {
            if let ar = Range(r, in: text) {
                text[ar].underlineStyle = Text.LineStyle(pattern: .dot, color: p.live)
            }
        }
        return who + AttributedString(" ") + text
    }

    private func highlighted(_ s: String, base: Color) -> AttributedString {
        var a = AttributedString(s)
        a.foregroundColor = base
        for r in Format.ranges(of: query, in: s) {
            if let ar = Range(r, in: a) { a[ar].backgroundColor = p.asked.opacity(0.35) }
        }
        return a
    }
}
