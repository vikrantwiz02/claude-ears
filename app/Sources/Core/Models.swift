// Data types of the ears local API (contract v1). Decoding is lenient: a missing or
// unexpected field falls back to a default instead of dropping the whole object, so a
// newer server never blanks the panel.

import Foundation

extension KeyedDecodingContainer {
    func value<T: Decodable>(_ key: Key, _ fallback: T) -> T {
        (try? decodeIfPresent(T.self, forKey: key)) ?? fallback
    }
    func optional<T: Decodable>(_ key: Key) -> T? {
        try? decodeIfPresent(T.self, forKey: key)
    }
}

public struct Engines: Codable, Equatable, Sendable {
    public var mic: String?
    public var meeting: String?
    public init(mic: String? = nil, meeting: String? = nil) { self.mic = mic; self.meeting = meeting }
}

public struct MeetingWindow: Codable, Equatable, Sendable {
    public var connected: Bool
    public var folder: String?
    public init(connected: Bool = false, folder: String? = nil) { self.connected = connected; self.folder = folder }
    enum CodingKeys: String, CodingKey { case connected, folder }
    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        connected = c.value(.connected, false)
        folder = c.optional(.folder)
    }
}

public struct FreeMinutes: Codable, Equatable, Sendable {
    public var used: Double
    public var limit: Double
    public init(used: Double, limit: Double) { self.used = used; self.limit = limit }
    public var left: Double { max(0, limit - used) }
    /// Share of the free minutes still left, 0...1.
    public var leftFraction: Double { limit > 0 ? min(1, left / limit) : 0 }
}

public struct Status: Codable, Equatable, Sendable {
    public var recording = false
    public var paused = false
    public var elapsed: Double = 0
    public var session: String?
    public var mode: String?
    public var localOnly = false
    public var engines = Engines()
    public var liveAnswers = false
    public var meetingWindow = MeetingWindow()
    public var freeMinutes: FreeMinutes?
    public var hideFromSharing = true
    public var warnings: [String] = []

    public init() {}

    enum CodingKeys: String, CodingKey {
        case recording, paused, elapsed, session, mode, engines, warnings
        case localOnly = "local_only", liveAnswers = "live_answers", meetingWindow = "meeting_window"
        case freeMinutes = "free_minutes", hideFromSharing = "hide_from_sharing"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        recording = c.value(.recording, false)
        paused = c.value(.paused, false)
        elapsed = c.value(.elapsed, 0)
        session = c.optional(.session)
        mode = c.optional(.mode)
        localOnly = c.value(.localOnly, false)
        engines = c.value(.engines, Engines())
        liveAnswers = c.value(.liveAnswers, false)
        meetingWindow = c.value(.meetingWindow, MeetingWindow())
        freeMinutes = c.optional(.freeMinutes)
        hideFromSharing = c.value(.hideFromSharing, true)
        warnings = c.value(.warnings, [])
    }

    /// "mic and meeting", "mic only", "meeting only".
    public var modeLabel: String {
        switch mode {
        case "mic": return "mic only"
        case "meeting": return "meeting only"
        default: return "mic and meeting"
        }
    }
}

public struct Fix: Codable, Equatable, Sendable, Hashable {
    public var from: String
    public var to: String
    public init(from: String, to: String) { self.from = from; self.to = to }
}

public struct Line: Codable, Equatable, Sendable, Identifiable {
    public var id: String
    public var t: Double
    public var speaker: String
    public var lang: String
    public var text: String
    public var tr: String?
    public var question: Bool
    public var fixes: [Fix]
    public var status: String

    public init(id: String, t: Double, speaker: String, lang: String = "en", text: String, tr: String? = nil,
                question: Bool = false, fixes: [Fix] = [], status: String = "final") {
        self.id = id; self.t = t; self.speaker = speaker; self.lang = lang; self.text = text; self.tr = tr
        self.question = question; self.fixes = fixes; self.status = status
    }

    enum CodingKeys: String, CodingKey { case id, t, speaker, lang, text, tr, question, fixes, status }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        t = c.value(.t, 0)
        speaker = c.value(.speaker, "Others")
        lang = c.value(.lang, "en")
        text = c.value(.text, "")
        tr = c.optional(.tr)
        question = c.value(.question, false)
        fixes = c.value(.fixes, [])
        status = c.value(.status, "final")
    }

    public var isFinal: Bool { status == "final" }
    /// A line written by ears itself, such as "— paused 00:12:00–00:14:35 —": shown as a
    /// divider, never as speech (no talk time, no speaker, no alerts).
    public var isMarker: Bool { speaker == "ears" }
}

public struct Source: Codable, Equatable, Sendable, Hashable {
    public var kind: String
    public var label: String
    public var detail: String
    public init(kind: String, label: String, detail: String = "") { self.kind = kind; self.label = label; self.detail = detail }
    enum CodingKeys: String, CodingKey { case kind, label, detail }
    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        kind = c.value(.kind, "general")
        label = c.value(.label, "")
        detail = c.value(.detail, "")
    }
    /// "nothing found" sources are shown as a warning chip without "From".
    public var isGuess: Bool { kind == "none" }
}

public struct Answer: Codable, Equatable, Sendable, Identifiable {
    public var eid: String
    public var lineId: String?
    public var t: Double
    public var speaker: String
    public var question: String
    public var questionTr: String?
    public var kind: String
    public var state: String
    public var say: String
    public var confidence: String
    public var sources: [Source]
    public var variantOf: String?
    public var want: String?

    public var id: String { eid }

    public init(eid: String, lineId: String? = nil, t: Double = 0, speaker: String = "Others", question: String = "",
                questionTr: String? = nil, kind: String = "question", state: String = "done", say: String = "",
                confidence: String = "high", sources: [Source] = [], variantOf: String? = nil, want: String? = nil) {
        self.eid = eid; self.lineId = lineId; self.t = t; self.speaker = speaker; self.question = question
        self.questionTr = questionTr; self.kind = kind; self.state = state; self.say = say
        self.confidence = confidence; self.sources = sources; self.variantOf = variantOf; self.want = want
    }

    enum CodingKeys: String, CodingKey {
        case eid, t, speaker, question, kind, state, say, confidence, sources, want
        case lineId = "line_id", questionTr = "question_tr", variantOf = "variant_of"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        eid = try c.decode(String.self, forKey: .eid)
        lineId = c.optional(.lineId)
        t = c.value(.t, 0)
        speaker = c.value(.speaker, "Others")
        question = c.value(.question, "")
        questionTr = c.optional(.questionTr)
        kind = c.value(.kind, "question")
        state = c.value(.state, "thinking")
        say = c.value(.say, "")
        confidence = c.value(.confidence, "unsure")
        sources = c.value(.sources, [])
        variantOf = c.optional(.variantOf)
        want = c.optional(.want)
    }

    public var isThinking: Bool { state == "thinking" }
    /// Why a failed answer failed (a dropped ask or rewrite carries a plain sentence in `say`).
    public var failureReason: String? {
        let s = say.trimmingCharacters(in: .whitespacesAndNewlines)
        return state == "failed" && !s.isEmpty ? s : nil
    }
    public var isDone: Bool { state == "done" }
    public var isFinished: Bool { state != "thinking" }
    /// Answers to something said in the meeting (not typed asks, not rewrites).
    public var isMeetingAnswer: Bool { kind == "question" || kind == "wake" }

    /// "High", "Medium", "Unsure".
    public var confidenceLabel: String {
        switch confidence {
        case "high": return "High"
        case "medium": return "Medium"
        default: return "Unsure"
        }
    }
}

public struct Todo: Codable, Equatable, Sendable, Identifiable {
    public var id: String
    public var text: String
    public var owner: String
    public var due: String?
    public var t: Double
    public var done: Bool

    public init(id: String, text: String, owner: String = "You", due: String? = nil, t: Double = 0, done: Bool = false) {
        self.id = id; self.text = text; self.owner = owner; self.due = due; self.t = t; self.done = done
    }

    enum CodingKeys: String, CodingKey { case id, text, owner, due, t, done }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        text = c.value(.text, "")
        owner = c.value(.owner, "You")
        due = c.optional(.due)
        t = c.value(.t, 0)
        done = c.value(.done, false)
    }

    public var isMine: Bool { owner == "You" }
}

public struct BriefPoint: Codable, Equatable, Sendable, Identifiable {
    public var key: String
    public var text: String
    public var source: String
    public var covered: Bool
    public var id: String { key }
    public init(key: String, text: String, source: String = "", covered: Bool = false) {
        self.key = key; self.text = text; self.source = source; self.covered = covered
    }
    enum CodingKeys: String, CodingKey { case key, text, source, covered }
    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        key = c.value(.key, UUID().uuidString)
        text = c.value(.text, "")
        source = c.value(.source, "")
        covered = c.value(.covered, false)
    }
}

public struct OpenWork: Codable, Equatable, Sendable {
    public var text: String
    public var source: String
    public init(text: String, source: String = "") { self.text = text; self.source = source }
    enum CodingKeys: String, CodingKey { case text, source }
    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        text = c.value(.text, "")
        source = c.value(.source, "")
    }
}

public struct Brief: Codable, Equatable, Sendable {
    public var title: String
    public var builtAt: Double
    public var points: [BriefPoint]
    public var openWork: [OpenWork]

    public init(title: String, builtAt: Double = 0, points: [BriefPoint] = [], openWork: [OpenWork] = []) {
        self.title = title; self.builtAt = builtAt; self.points = points; self.openWork = openWork
    }

    enum CodingKeys: String, CodingKey { case title, points, builtAt = "built_at", openWork = "open_work" }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        title = c.value(.title, "Brief")
        builtAt = c.value(.builtAt, 0)
        points = c.value(.points, [])
        openWork = c.value(.openWork, [])
    }
}

public struct Nudge: Codable, Equatable, Sendable {
    public var text: String
    public var key: String
    public init(text: String, key: String) { self.text = text; self.key = key }
}

public struct FollowUp: Codable, Equatable, Sendable {
    public var to: String?
    public var text: String
    public init(to: String? = nil, text: String) { self.to = to; self.text = text }
}

public struct Summary: Codable, Equatable, Sendable {
    /// Meeting title chosen by the summary helper (not in contract v1; empty when absent).
    public var title: String
    public var decided: [String]
    public var openQuestions: [String]
    public var todos: [Todo]
    public var followUp: FollowUp?
    public var markdownPath: String

    public init(title: String = "", decided: [String] = [], openQuestions: [String] = [], todos: [Todo] = [],
                followUp: FollowUp? = nil, markdownPath: String = "") {
        self.title = title
        self.decided = decided; self.openQuestions = openQuestions; self.todos = todos
        self.followUp = followUp; self.markdownPath = markdownPath
    }

    enum CodingKeys: String, CodingKey {
        case title, decided, todos, openQuestions = "open_questions", followUp = "follow_up", markdownPath = "markdown_path"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        title = c.value(.title, "")
        decided = c.value(.decided, [])
        openQuestions = c.value(.openQuestions, [])
        todos = c.value(.todos, [])
        followUp = c.optional(.followUp)
        markdownPath = c.value(.markdownPath, "")
    }
}

public struct Settings: Codable, Equatable, Sendable {
    public var liveAnswers = "questions"
    public var answerLength = "short"
    public var answerLanguage = "same"
    public var effort = "balanced"
    public var projectFolder: String?
    public var pastChats = true
    public var pastMeetings = true
    public var github = true
    public var names: [String] = []
    public var hideFromSharing = true
    public var cloudSpeechOnly = true
    public var micLocal = false

    public init() {}

    enum CodingKeys: String, CodingKey {
        case effort, github, names
        case liveAnswers = "live_answers", answerLength = "answer_length", answerLanguage = "answer_language"
        case projectFolder = "project_folder", pastChats = "past_chats", pastMeetings = "past_meetings"
        case hideFromSharing = "hide_from_sharing", cloudSpeechOnly = "cloud_speech_only", micLocal = "mic_local"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        liveAnswers = c.value(.liveAnswers, "questions")
        answerLength = c.value(.answerLength, "short")
        answerLanguage = c.value(.answerLanguage, "same")
        effort = c.value(.effort, "balanced")
        projectFolder = c.optional(.projectFolder)
        pastChats = c.value(.pastChats, true)
        pastMeetings = c.value(.pastMeetings, true)
        github = c.value(.github, true)
        names = c.value(.names, [])
        hideFromSharing = c.value(.hideFromSharing, true)
        cloudSpeechOnly = c.value(.cloudSpeechOnly, true)
        micLocal = c.value(.micLocal, false)
    }
}

/// `GET /state`.
public struct StateSnapshot: Decodable, Equatable, Sendable {
    public var status: Status
    public var lines: [Line]
    public var answers: [Answer]
    public var todos: [Todo]
    public var brief: Brief?
    public var talk: [String: Double]
    public var settings: Settings

    public init(status: Status = Status(), lines: [Line] = [], answers: [Answer] = [], todos: [Todo] = [],
                brief: Brief? = nil, talk: [String: Double] = [:], settings: Settings = Settings()) {
        self.status = status; self.lines = lines; self.answers = answers; self.todos = todos
        self.brief = brief; self.talk = talk; self.settings = settings
    }

    enum CodingKeys: String, CodingKey { case status, lines, answers, todos, brief, talk, settings }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        status = c.value(.status, Status())
        lines = c.value(.lines, [])
        answers = c.value(.answers, [])
        todos = c.value(.todos, [])
        brief = c.optional(.brief)
        talk = c.value(.talk, [:])
        settings = c.value(.settings, Settings())
    }
}

/// One server-sent event, decoded.
public enum ServerEvent: Equatable, Sendable {
    case status(Status)
    case line(Line)
    case answer(Answer)
    case todo(Todo)
    case brief(Brief)
    case nudge(Nudge)
    case talk([String: Double])
    case summary(Summary)
    case error(String)
    case unknown(String)

    struct ErrorBody: Decodable { var text: String }

    public static func decode(event: String, data: Data) throws -> ServerEvent {
        let d = JSONDecoder()
        switch event {
        case "status": return .status(try d.decode(Status.self, from: data))
        case "line": return .line(try d.decode(Line.self, from: data))
        case "answer": return .answer(try d.decode(Answer.self, from: data))
        case "todo": return .todo(try d.decode(Todo.self, from: data))
        case "brief": return .brief(try d.decode(Brief.self, from: data))
        case "nudge": return .nudge(try d.decode(Nudge.self, from: data))
        case "talk": return .talk(try d.decode([String: Double].self, from: data))
        case "summary": return .summary(try d.decode(Summary.self, from: data))
        case "error": return .error(try d.decode(ErrorBody.self, from: data).text)
        default: return .unknown(event)
        }
    }
}

/// A JSON value for request bodies (Sendable, unlike `[String: Any]`).
public enum JSONValue: Codable, Equatable, Sendable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case array([JSONValue])
    case object([String: JSONValue])
    case null

    public func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        switch self {
        case .string(let s): try c.encode(s)
        case .number(let n): try c.encode(n)
        case .bool(let b): try c.encode(b)
        case .array(let a): try c.encode(a)
        case .object(let o): try c.encode(o)
        case .null: try c.encodeNil()
        }
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null }
        else if let b = try? c.decode(Bool.self) { self = .bool(b) }
        else if let n = try? c.decode(Double.self) { self = .number(n) }
        else if let s = try? c.decode(String.self) { self = .string(s) }
        else if let a = try? c.decode([JSONValue].self) { self = .array(a) }
        else { self = .object(try c.decode([String: JSONValue].self)) }
    }

    public static func strings(_ list: [String]) -> JSONValue { .array(list.map { .string($0) }) }
}

/// "Hide from screen sharing" is decided on this Mac: the app's own setting is the truth.
/// On connect the app pushes it to the server instead of adopting the server's value, so
/// a server that remembers "visible" can never make the panel capturable on its own.
public enum SharingSync {
    /// The value to push to the server, or nil when both already agree.
    public static func onConnect(local: Bool, server: Bool) -> Bool? {
        local == server ? nil : local
    }
}
