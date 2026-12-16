// The meeting as the app knows it, and the pure reducer that applies /state snapshots
// and server events to it. Upserts are idempotent and never move a line or an answer
// backwards (final -> pending, done -> thinking), so an event replayed after a newer
// snapshot is harmless.

import Foundation

public struct MeetingState: Equatable, Sendable {
    public var status = Status()
    public var lines: [Line] = []
    public var answers: [Answer] = []
    public var todos: [Todo] = []
    public var brief: Brief?
    public var talk: [String: Double] = [:]
    public var settings = Settings()
    public var nudge: Nudge?
    public var summary: Summary?
    /// Speakers in the order they first spoke ("You" excluded), for stable colours.
    public var speakerOrder: [String] = []

    /// Lines kept in memory for the Transcript tab.
    public static let maxLines = 5000

    public init() {}

    private var lineIndex: [String: Int] = [:]
    private var answerIndex: [String: Int] = [:]
    /// First answer to become done for each question line. Two meeting windows can answer
    /// the same question; only this one is shown.
    private var firstDone: [String: String] = [:]

    // MARK: Reducer

    public mutating func apply(snapshot s: StateSnapshot) {
        let sessionChanged = s.status.session != status.session
        status = s.status
        settings = s.settings
        brief = s.brief
        talk = s.talk
        todos = s.todos.sorted { $0.t < $1.t }
        if sessionChanged {
            lines = []; answers = []; lineIndex = [:]; answerIndex = [:]; firstDone = [:]
            nudge = nil; summary = nil; speakerOrder = []
        }
        for l in s.lines { upsert(line: l) }
        for a in s.answers { upsert(answer: a) }
        if let n = nudge, brief?.points.first(where: { $0.key == n.key })?.covered == true { nudge = nil }
    }

    /// Applies one event. Returns what the UI may want to react to.
    @discardableResult
    public mutating func apply(_ event: ServerEvent) -> Change {
        switch event {
        case .status(let s):
            let wasRecording = status.recording
            let sessionChanged = s.session != nil && s.session != status.session
            status = s
            if sessionChanged {
                lines = []; answers = []; lineIndex = [:]; answerIndex = [:]; firstDone = [:]
                todos = []; nudge = nil; summary = nil; talk = [:]; speakerOrder = []
            }
            if wasRecording && !s.recording { return .stopped }
            if !wasRecording && s.recording { return .started }
            return .none
        case .line(let l):
            return upsert(line: l) ? .newLine(l) : .none
        case .answer(let a):
            return upsert(answer: a) ? .newAnswer(a) : .updatedAnswer(a)
        case .todo(let t):
            if let i = todos.firstIndex(where: { $0.id == t.id }) { todos[i] = t } else {
                todos.append(t); todos.sort { $0.t < $1.t }
            }
            return .none
        case .brief(let b):
            brief = b
            if let n = nudge, b.points.first(where: { $0.key == n.key })?.covered == true { nudge = nil }
            return .briefUpdated
        case .nudge(let n):
            if brief?.points.first(where: { $0.key == n.key })?.covered == true { return .none }
            nudge = n
            return .nudged
        case .talk(let t):
            talk = t
            return .none
        case .summary(let s):
            summary = s
            return .summaryReady
        case .error(let text):
            return .error(text)
        case .unknown:
            return .none
        }
    }

    public enum Change: Equatable {
        case none, started, stopped, briefUpdated, nudged, summaryReady
        case newLine(Line)
        case newAnswer(Answer)
        case updatedAnswer(Answer)
        case error(String)
    }

    /// Returns true when the line is new.
    @discardableResult
    mutating func upsert(line l: Line) -> Bool {
        if let i = lineIndex[l.id], i < lines.count, lines[i].id == l.id {
            if lines[i].isFinal && !l.isFinal { return false }
            lines[i] = l
            return false
        }
        lines.append(l)
        if lines.count > 1, lines[lines.count - 2].t > l.t {
            lines.sort { $0.t < $1.t }
            reindexLines()
        } else {
            lineIndex[l.id] = lines.count - 1
        }
        if lines.count > Self.maxLines {
            lines.removeFirst(lines.count - Self.maxLines)
            reindexLines()
        }
        if l.speaker != "You" && !l.isMarker && !speakerOrder.contains(l.speaker) { speakerOrder.append(l.speaker) }
        return true
    }

    /// Returns true when the answer is new.
    @discardableResult
    mutating func upsert(answer a: Answer) -> Bool {
        defer {
            if a.isDone, a.variantOf == nil, a.isMeetingAnswer, let l = a.lineId, firstDone[l] == nil { firstDone[l] = a.eid }
        }
        if let i = answerIndex[a.eid], i < answers.count, answers[i].eid == a.eid {
            // done and skipped are final; failed is not: a dropped ask goes back to thinking
            // when another meeting window picks it up (contract v1.1).
            if (answers[i].isDone || answers[i].state == "skipped") && a.isThinking { return false }
            answers[i] = a
            return false
        }
        answers.append(a)
        answerIndex[a.eid] = answers.count - 1
        return true
    }

    /// True for a second answer to the same question line (from another meeting window):
    /// once one is done, every other is a duplicate; before that, every one but the first
    /// to arrive.
    public func isDuplicate(_ a: Answer) -> Bool {
        guard let l = a.lineId, a.variantOf == nil, a.isMeetingAnswer else { return false }
        if let first = firstDone[l] { return first != a.eid }
        let firstSeen = answers.first { $0.lineId == l && $0.variantOf == nil && $0.isMeetingAnswer }
        return firstSeen.map { $0.eid != a.eid } ?? false
    }

    /// The answer shown for a question line, if any.
    public func primaryAnswer(line: String) -> String? { firstDone[line] }

    private mutating func reindexLines() {
        lineIndex = [:]
        for (i, l) in lines.enumerated() { lineIndex[l.id] = i }
    }

    // MARK: Queries

    public func answer(_ eid: String?) -> Answer? {
        guard let eid, let i = answerIndex[eid], i < answers.count else { return nil }
        return answers[i]
    }

    public func line(_ id: String?) -> Line? {
        guard let id, let i = lineIndex[id], i < lines.count else { return nil }
        return lines[i]
    }

    /// Latest rewrite of `eid` with this `want`, if one was asked for.
    public func variant(of eid: String, want: String) -> Answer? {
        answers.last { $0.variantOf == eid && $0.want == want }
    }

    /// Answers listed in the Answers tab, newest first: meeting answers and typed asks.
    public var history: [Answer] {
        answers.filter { $0.variantOf == nil && $0.kind != "variant" && $0.isDone && !isDuplicate($0) }.reversed()
    }

    public var openTodoCount: Int { todos.filter { !$0.done }.count }

    /// Local timer value: `elapsed` plus the time since that status arrived. The server's
    /// `elapsed` counts paused time too, so the clock keeps running while paused (and does
    /// not jump on resume); it stops when the recording stops.
    public func elapsed(since received: Date, now: Date = Date()) -> Double {
        guard status.recording else { return status.elapsed }
        return status.elapsed + max(0, now.timeIntervalSince(received))
    }
}
