// Self-test for the app's core: models, SSE parsing, API client, reconnects, state
// reducers and helpers. Built with swiftc together with app/Sources/Core (see run.sh).
// With EARS_TEST_HOME set (run.sh starts the mock API there) it also runs the client
// end to end against app/dev/mock_api.py. Prints OK and exits 0 when every check passes.

import Foundation

nonisolated(unsafe) var failures = 0
nonisolated(unsafe) var checks = 0
let checkLock = NSLock()

func check(_ condition: Bool, _ message: String, line: Int = #line) {
    checkLock.lock()
    defer { checkLock.unlock() }
    checks += 1
    if !condition {
        failures += 1
        FileHandle.standardError.write(Data("FAIL (line \(line)): \(message)\n".utf8))
    }
}

func json<T: Decodable>(_ type: T.Type, _ s: String) -> T? {
    do { return try JSONDecoder().decode(T.self, from: Data(s.utf8)) } catch {
        FileHandle.standardError.write(Data("decode error: \(error)\n".utf8))
        return nil
    }
}

// MARK: - Models

let statusJSON = """
{"recording": true, "paused": false, "elapsed": 12.5, "session": "2026-12-16_1630", "mode": "both",
 "local_only": false, "engines": {"mic": "elevenlabs", "meeting": null}, "live_answers": true,
 "meeting_window": {"connected": true, "folder": "/Users/me/Documents/shop"},
 "free_minutes": {"used": 87, "limit": 150}, "hide_from_sharing": true, "warnings": ["Mic is quiet"]}
"""
if let s = json(Status.self, statusJSON) {
    check(s.recording && !s.paused && s.elapsed == 12.5, "status flags and elapsed")
    check(s.session == "2026-12-16_1630" && s.mode == "both" && s.modeLabel == "mic and meeting", "status session/mode")
    check(s.engines.mic == "elevenlabs" && s.engines.meeting == nil, "engines with null")
    check(s.meetingWindow.connected && s.meetingWindow.folder == "/Users/me/Documents/shop", "meeting window")
    check(s.freeMinutes?.left == 63 && abs((s.freeMinutes?.leftFraction ?? 0) - 0.42) < 0.001, "free minutes left")
    check(s.warnings == ["Mic is quiet"] && s.hideFromSharing && s.liveAnswers, "warnings, hide, live")
} else { check(false, "status decodes") }

if let s = json(Status.self, #"{"recording": false, "free_minutes": null, "mode": null, "extra": 1}"#) {
    check(!s.recording && s.freeMinutes == nil && s.mode == nil && s.hideFromSharing, "sparse status uses defaults")
} else { check(false, "sparse status decodes") }

if let s = json(Status.self, #"{"recording": "yes", "elapsed": "x"}"#) {
    check(!s.recording && s.elapsed == 0, "wrong-typed fields fall back instead of failing")
} else { check(false, "status with wrong types still decodes") }

let lineJSON = """
{"id": "l7", "t": 24.0, "speaker": "Others-1", "lang": "en", "text": "Jun, can you check with the founder?",
 "tr": null, "question": true, "fixes": [{"from": "June", "to": "Jun"}], "status": "final"}
"""
if let l = json(Line.self, lineJSON) {
    check(l.id == "l7" && l.t == 24 && l.speaker == "Others-1" && l.question && l.isFinal, "line fields")
    check(l.fixes == [Fix(from: "June", to: "Jun")] && l.tr == nil, "line fixes")
} else { check(false, "line decodes") }
check((try? JSONDecoder().decode(Line.self, from: Data(#"{"t": 1, "text": "no id"}"#.utf8))) == nil, "line without id is rejected")

let answerJSON = """
{"eid": "e3", "line_id": "l3", "t": 7, "speaker": "Others-1", "question": "Is it ready?", "question_tr": null,
 "kind": "question", "state": "done", "say": "Not yet.", "confidence": "medium",
 "sources": [{"kind": "chat", "label": "chat 15 Dec", "detail": "You wrote it."}, {"kind": "none", "label": "nothing found", "detail": ""}],
 "variant_of": null, "want": null}
"""
if let a = json(Answer.self, answerJSON) {
    check(a.eid == "e3" && a.lineId == "l3" && a.isDone && a.isMeetingAnswer, "answer fields")
    check(a.confidenceLabel == "Medium" && a.sources.count == 2 && !a.sources[0].isGuess && a.sources[1].isGuess, "answer sources")
} else { check(false, "answer decodes") }

if let a = json(Answer.self, #"{"eid": "e9", "kind": "variant", "variant_of": "e3", "want": "ja"}"#) {
    check(a.isThinking && a.variantOf == "e3" && a.want == "ja" && !a.isMeetingAnswer && a.confidenceLabel == "Unsure",
          "sparse variant answer defaults to thinking/unsure")
} else { check(false, "sparse answer decodes") }

let snapJSON = """
{"ok": true, "status": \(statusJSON), "lines": [\(lineJSON)], "answers": [\(answerJSON)],
 "todos": [{"id": "td1", "text": "Review PR #1373", "owner": "You", "due": "Fri", "t": 27, "done": false}],
 "brief": {"title": "Daily standup", "built_at": 1765900000.5, "points": [{"key": "161", "text": "#161 blocked", "source": "GitHub", "covered": false}],
           "open_work": [{"text": "PR #1368", "source": "GitHub"}]},
 "talk": {"Others-1": 12.5, "You": 3, "o_k": 1},
 "settings": {"live_answers": "trigger", "answer_length": "detailed", "answer_language": "ja", "effort": "deepest",
              "project_folder": null, "past_chats": false, "past_meetings": true, "github": false, "names": ["Jun", "E2E"],
              "hide_from_sharing": false, "cloud_speech_only": true, "mic_local": true}}
"""
if let snap = json(StateSnapshot.self, snapJSON) {
    check(snap.lines.count == 1 && snap.answers.count == 1 && snap.todos.count == 1, "snapshot lists")
    check(snap.brief?.points.first?.key == "161" && snap.brief?.openWork.first?.text == "PR #1368", "snapshot brief")
    check(snap.talk["o_k"] == 1 && snap.talk["Others-1"] == 12.5, "talk keys are kept as sent (no snake-case conversion)")
    let st = snap.settings
    check(st.liveAnswers == "trigger" && st.answerLength == "detailed" && st.answerLanguage == "ja" && st.effort == "deepest",
          "settings enums")
    check(st.projectFolder == nil && !st.pastChats && !st.github && st.names == ["Jun", "E2E"] && !st.hideFromSharing && st.micLocal,
          "settings fields")
} else { check(false, "snapshot decodes") }

if let snap = json(StateSnapshot.self, #"{"ok": true, "brief": null}"#) {
    check(snap.brief == nil && snap.lines.isEmpty && snap.settings == Settings(), "empty snapshot uses defaults")
} else { check(false, "empty snapshot decodes") }

if let sum = json(Summary.self, #"{"title": "Daily standup", "decided": []}"#) {
    check(sum.title == "Daily standup", "summary title (server extra)")
}
if let sum = json(Summary.self, #"{"decided": ["A"], "open_questions": ["B?"], "todos": [], "follow_up": {"to": null, "text": "Hi"}, "markdown_path": "/tmp/s.md"}"#) {
    check(sum.title == "", "summary without title")
    check(sum.decided == ["A"] && sum.openQuestions == ["B?"] && sum.followUp?.text == "Hi" && sum.followUp?.to == nil
          && sum.markdownPath == "/tmp/s.md", "summary")
} else { check(false, "summary decodes") }

// ServerEvent decoding
do {
    let e1 = try ServerEvent.decode(event: "nudge", data: Data(#"{"text": "Mention #161", "key": "161"}"#.utf8))
    check(e1 == .nudge(Nudge(text: "Mention #161", key: "161")), "nudge event")
    let e2 = try ServerEvent.decode(event: "error", data: Data(#"{"text": "The brief could not be built."}"#.utf8))
    check(e2 == .error("The brief could not be built."), "error event")
    let e3 = try ServerEvent.decode(event: "talk", data: Data(#"{"You": 4.5}"#.utf8))
    check(e3 == .talk(["You": 4.5]), "talk event")
    let e4 = try ServerEvent.decode(event: "future_thing", data: Data("{}".utf8))
    check(e4 == .unknown("future_thing"), "unknown event names are kept, not fatal")
    let e5 = try ServerEvent.decode(event: "summary", data: Data(#"{"decided": []}"#.utf8))
    if case .summary(let s) = e5 { check(s.decided.isEmpty && s.followUp == nil, "summary event") } else { check(false, "summary event kind") }
} catch { check(false, "event decoding threw \(error)") }
check((try? ServerEvent.decode(event: "line", data: Data("not json".utf8))) == nil, "malformed event data throws")

// JSONValue encoding
do {
    let body: JSONValue = .object(["eid": .string("e1"), "good": .null, "names": .strings(["Jun"]), "on": .bool(true)])
    let data = try JSONEncoder().encode(body)
    let back = try JSONDecoder().decode(JSONValue.self, from: data)
    check(back == body, "JSONValue round-trips")
    let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any]
    check(obj?["good"] is NSNull && (obj?["on"] as? Bool) == true, "null and bool encode as JSON null/true")
} catch { check(false, "JSONValue threw \(error)") }

// MARK: - SSE parser

do {
    var p = SSEParser()
    let msgs = p.feed(Array("event: line\ndata: {\"a\":1}\n\n: heartbeat\n\ndata: x\ndata: y\n\n".utf8))
    check(msgs.count == 2, "two events, got \(msgs.count)")
    check(msgs.first == SSEMessage(event: "line", data: "{\"a\":1}"), "named event")
    check(msgs.last == SSEMessage(event: "message", data: "x\ny"), "multi-line data joins with newline, default name")
    check(p.comments == 1, "heartbeat comment counted")
}
do {
    var p = SSEParser()
    let msgs = p.feed(Array("event:status\r\ndata:{}\r\n\r\nevent: answer\rdata: 1\r\r".utf8))
    check(msgs == [SSEMessage(event: "status", data: "{}"), SSEMessage(event: "answer", data: "1")], "CRLF and CR line ends, no space after colon")
}
do {
    // CRLF split across reads, and an event split mid-field
    var p = SSEParser()
    var out = p.feed(Array("event: li".utf8))
    out += p.feed(Array("ne\r".utf8))
    out += p.feed(Array("\ndata: 日本".utf8))
    out += p.feed(Array("語\r".utf8))
    out += p.feed(Array("\n\r\n".utf8))
    check(out == [SSEMessage(event: "line", data: "日本語")], "chunked input with split CRLF and UTF-8, got \(out)")
}
do {
    var p = SSEParser()
    let msgs = p.feed([0xEF, 0xBB, 0xBF] + Array("data: bom\n\nevent: empty\n\nid: 7\nretry: 3000\ndata: z\n\n".utf8))
    check(msgs.count == 2 && msgs[0].data == "bom", "leading BOM is skipped")
    check(msgs[1] == SSEMessage(event: "message", data: "z", id: "7"), "event without data is not dispatched; name resets; id kept")
    check(p.retryMillis == 3000, "retry parsed")
}
do {
    var p = SSEParser()
    let msgs = p.feed(Array("data\n\ndata:  two spaces\n\n".utf8))
    check(msgs == [SSEMessage(event: "message", data: ""), SSEMessage(event: "message", data: " two spaces")],
          "field without colon is an empty value; only one leading space is stripped")
}

// MARK: - API client (request building and response checks)

let ep = Endpoint(port: 4321, token: "tok-123", pid: 1, version: "0.4.0")
do {
    let c = APIClient(endpoint: ep)
    let r = try c.request("POST", "/ask", body: .object(["text": .string("hi")]))
    check(r.url?.absoluteString == "http://127.0.0.1:4321/ask", "request URL is 127.0.0.1 + path, got \(r.url?.absoluteString ?? "")")
    check(r.value(forHTTPHeaderField: "Authorization") == "Bearer tok-123", "bearer token header")
    check(r.value(forHTTPHeaderField: "Content-Type") == "application/json" && r.httpMethod == "POST", "JSON POST")
    check(r.value(forHTTPHeaderField: "Origin") == nil, "no Origin header (the API refuses it)")
    check(APIClient.timeout(for: "/stop") == 90 && APIClient.timeout(for: "/summary") == 90 && APIClient.timeout(for: "/brief") == 90,
          "slow endpoints get 90 s")
    check(APIClient.timeout(for: "/ask") == 15 && APIClient.timeout(for: "/state") == 15 && APIClient.timeout(for: "/start") == 15,
          "other endpoints get 15 s")
    let body = try JSONSerialization.jsonObject(with: r.httpBody ?? Data()) as? [String: String]
    check(body == ["text": "hi"], "body encoded")
} catch { check(false, "request building threw \(error)") }

func resp(_ code: Int) -> HTTPURLResponse { HTTPURLResponse(url: ep.baseURL, statusCode: code, httpVersion: nil, headerFields: nil)! }
do {
    _ = try APIClient.check(data: Data(#"{"ok": true}"#.utf8), response: resp(200))
    check(true, "ok response passes")
} catch { check(false, "ok response threw \(error)") }
do {
    _ = try APIClient.check(data: Data(#"{"ok": false, "error": "No recording is running."}"#.utf8), response: resp(409))
    check(false, "error response should throw")
} catch let e as APIError {
    check(e == .server("No recording is running.") && e.description == "No recording is running.", "server error sentence surfaces")
} catch { check(false, "wrong error type") }
do {
    _ = try APIClient.check(data: Data(#"{"ok": false, "error": "Missing or wrong token."}"#.utf8), response: resp(401))
    check(false, "401 should throw")
} catch let e as APIError { check(e == .unauthorized, "401 maps to unauthorized") } catch { check(false, "wrong error type") }
do {
    _ = try APIClient.check(data: Data("<html>".utf8), response: resp(502))
    check(false, "502 should throw")
} catch let e as APIError { check(e == .badResponse(502), "non-JSON error maps to badResponse") } catch { check(false, "wrong error type") }

// MARK: - Discovery

let tmpHome = FileManager.default.temporaryDirectory.appendingPathComponent("ears-app-test-\(getpid())", isDirectory: true)
try? FileManager.default.removeItem(at: tmpHome)
try? FileManager.default.createDirectory(at: tmpHome, withIntermediateDirectories: true)
check(Discovery.home(environment: ["EARS_HOME": tmpHome.path]) == tmpHome, "EARS_HOME is honoured")
check(Discovery.home(environment: [:]).path.hasSuffix("/.claude-ears"), "default home is ~/.claude-ears")
check((try? Discovery.readEndpoint(home: tmpHome)) == nil, "missing api.json")
do { _ = try Discovery.readEndpoint(home: tmpHome) } catch let e as DiscoveryError { check(e == .missing, "missing maps to .missing") } catch {}
try? Data(#"{"port": 5555, "token": "abc", "pid": \#(getpid()), "version": "0.4.0"}"#.utf8).write(to: Discovery.apiFile(home: tmpHome))
let found = try? Discovery.readEndpoint(home: tmpHome)
check(found == Endpoint(port: 5555, token: "abc", pid: getpid(), version: "0.4.0"), "api.json read")
check(Discovery.liveEndpoint(home: tmpHome) == nil, "a live pid that is not an ears api process is a stale file")
check(Discovery.isEarsAPI(command: "/Users/me/.claude-ears/venv/bin/python -P -m ears.cli api"), "the real server's command line")
check(Discovery.isEarsAPI(command: "/bin/bash /x/bin/ears api"), "bin/ears api before exec")
check(Discovery.isEarsAPI(command: "/opt/homebrew/bin/python3 app/dev/mock_api.py --home /tmp/h"), "the dev mock")
check(!Discovery.isEarsAPI(command: "/usr/bin/vim notes-ears-api.txt") && !Discovery.isEarsAPI(command: "")
      && !Discovery.isEarsAPI(command: "/x/python -m ears.cli start"), "other processes are not the server")
check(Discovery.processCommand(getpid())?.contains("selftest") == true, "ps reports a process's command line")
check(Discovery.processCommand(999_999_9) == nil, "no command for a dead pid")
check(Discovery.pidAlive(getpid()) && Discovery.pidAlive(1) && !Discovery.pidAlive(0) && !Discovery.pidAlive(-5), "pidAlive")
check(!Discovery.pidAlive(99_999_9), "unused pid is dead")
try? Data(#"{"port": 5555, "token": "abc", "pid": 999999}"#.utf8).write(to: Discovery.apiFile(home: tmpHome))
check(Discovery.liveEndpoint(home: tmpHome) == nil, "dead pid gives no endpoint")
try? Data(#"{"port": 0, "token": "", "pid": 1}"#.utf8).write(to: Discovery.apiFile(home: tmpHome))
check((try? Discovery.readEndpoint(home: tmpHome)) == nil, "bad port/token refused")
try? Data("garbage".utf8).write(to: Discovery.apiFile(home: tmpHome))
do { _ = try Discovery.readEndpoint(home: tmpHome); check(false, "garbage accepted") } catch let e as DiscoveryError {
    if case .unreadable = e { check(true, "") } else { check(false, "garbage should be unreadable, got \(e)") }
} catch {}

check(Discovery.sortedVersions(["0.2.2", "0.10.0", "0.9.1", "latest", "1.0", ".DS_Store"]) == ["0.2.2", "0.9.1", "0.10.0", "1.0"],
      "versions sort numerically and skip non-versions")
do {
    let cache = tmpHome.appendingPathComponent("cache", isDirectory: true)
    for v in ["0.2.2", "0.4.0", "0.10.0"] {
        let bin = cache.appendingPathComponent("\(v)/bin", isDirectory: true)
        try FileManager.default.createDirectory(at: bin, withIntermediateDirectories: true)
        if v != "0.10.0" {  // newest has no executable: skipped
            let f = bin.appendingPathComponent("ears")
            try Data("#!/bin/sh\n".utf8).write(to: f)
            try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: f.path)
        }
    }
    check(Discovery.pluginRoot(environment: [:], cacheDir: cache)?.lastPathComponent == "0.4.0", "newest valid plugin version wins")
    let envRoot = cache.appendingPathComponent("0.2.2").path
    check(Discovery.pluginRoot(environment: ["EARS_PLUGIN_ROOT": envRoot], cacheDir: cache)?.path == envRoot, "EARS_PLUGIN_ROOT wins")
    check(Discovery.pluginRoot(environment: ["EARS_PLUGIN_ROOT": "/nope"], cacheDir: cache)?.lastPathComponent == "0.4.0",
          "invalid EARS_PLUGIN_ROOT falls back to the cache")
    check(Discovery.pluginRoot(environment: [:], cacheDir: tmpHome.appendingPathComponent("none")) == nil, "no plugin")
    let pj = cache.appendingPathComponent("0.4.0/.claude-plugin", isDirectory: true)
    try FileManager.default.createDirectory(at: pj, withIntermediateDirectories: true)
    try Data(#"{"name": "ears", "version": "0.4.0"}"#.utf8).write(to: pj.appendingPathComponent("plugin.json"))
    check(Discovery.pluginVersion(root: cache.appendingPathComponent("0.4.0")) == "0.4.0", "plugin version read")
} catch { check(false, "plugin root setup threw \(error)") }

do {
    var b = Backoff()
    let seq = (0..<6).map { _ in b.next() }
    check(seq == [0.5, 1, 2, 4, 5, 5], "backoff doubles to the cap, got \(seq)")
    b.reset()
    check(b.next() == 0.5, "backoff resets")
}

// MARK: - Meeting state reducer

func line(_ id: String, _ t: Double, _ who: String = "Others-1", text: String = "hello", status: String = "final", q: Bool = false) -> Line {
    Line(id: id, t: t, speaker: who, text: text, question: q, status: status)
}

do {
    var m = MeetingState()
    var st = Status(); st.recording = true; st.session = "s1"
    check(m.apply(.status(st)) == .started, "status start reported")
    check(m.apply(.line(line("l1", 1, status: "pending"))) == .newLine(line("l1", 1, status: "pending")), "new line reported")
    check(m.apply(.line(line("l1", 1, text: "hello there"))) == .none, "line update is not new")
    check(m.lines.count == 1 && m.lines[0].text == "hello there" && m.lines[0].isFinal, "line upserted by id")
    m.apply(.line(line("l1", 1, text: "stale", status: "pending")))
    check(m.lines[0].text == "hello there" && m.lines[0].isFinal, "final line never goes back to pending")
    m.apply(.line(line("l3", 5)))
    m.apply(.line(line("l2", 3, "Others-2")))
    check(m.lines.map(\.id) == ["l1", "l2", "l3"], "out-of-order lines are sorted by time")
    m.apply(.line(line("l2", 3, "Others-2", text: "updated")))
    check(m.line("l2")?.text == "updated" && m.line("l3")?.t == 5, "index stays right after sorting")
    m.apply(.line(line("l4", 6, "You")))
    check(m.speakerOrder == ["Others-1", "Others-2"], "speaker order excludes You, keeps first-seen order")

    let thinking = Answer(eid: "e1", lineId: "l1", state: "thinking")
    check(m.apply(.answer(thinking)) == .newAnswer(thinking), "new answer reported")
    var done = thinking; done.state = "done"; done.say = "Yes."
    check(m.apply(.answer(done)) == .updatedAnswer(done), "answer update reported")
    m.apply(.answer(thinking))
    check(m.answer("e1")?.isDone == true && m.answer("e1")?.say == "Yes.", "done answer never goes back to thinking")
    do {
        // contract v1.1: a dropped ask goes back to thinking when another meeting window takes it
        var k = MeetingState()
        k.apply(.answer(Answer(eid: "d1", kind: "ask", state: "thinking")))
        k.apply(.answer(Answer(eid: "d1", kind: "ask", state: "failed", say: "Not sent: the meeting window did not pick it up.")))
        k.apply(.answer(Answer(eid: "d1", kind: "ask", state: "thinking")))
        check(k.answer("d1")?.isThinking == true && k.answer("d1")?.failureReason == nil, "failed -> thinking is applied (picked up again)")
        k.apply(.answer(Answer(eid: "d1", kind: "ask", state: "done", say: "Picked up.")))
        check(k.answer("d1")?.say == "Picked up.", "then done arrives as usual")
        k.apply(.answer(Answer(eid: "s1", lineId: "x", state: "skipped")))
        k.apply(.answer(Answer(eid: "s1", lineId: "x", state: "thinking")))
        check(k.answer("s1")?.state == "skipped", "skipped never goes back to thinking")
    }
    m.apply(.answer(Answer(eid: "e2", kind: "variant", state: "done", say: "はい", variantOf: "e1", want: "ja")))
    m.apply(.answer(Answer(eid: "e3", kind: "ask", state: "done", say: "Recap")))
    m.apply(.answer(Answer(eid: "e4", state: "thinking")))
    check(m.variant(of: "e1", want: "ja")?.say == "はい" && m.variant(of: "e1", want: "hi") == nil, "variant lookup")
    check(m.history.map(\.eid) == ["e3", "e1"], "history: done non-variant answers, newest first")

    m.apply(.todo(Todo(id: "t2", text: "B", t: 9)))
    m.apply(.todo(Todo(id: "t1", text: "A", t: 2)))
    m.apply(.todo(Todo(id: "t2", text: "B", t: 9, done: true)))
    check(m.todos.map(\.id) == ["t1", "t2"] && m.todos[1].done && m.openTodoCount == 1, "todos upsert and sort")

    m.apply(.brief(Brief(title: "B", points: [BriefPoint(key: "161", text: "x")])))
    check(m.apply(.nudge(Nudge(text: "n", key: "161"))) == .nudged && m.nudge?.key == "161", "nudge shown")
    m.apply(.brief(Brief(title: "B", points: [BriefPoint(key: "161", text: "x", covered: true)])))
    check(m.nudge == nil, "nudge clears when its point is covered")
    check(m.apply(.nudge(Nudge(text: "n", key: "161"))) == .none && m.nudge == nil, "nudge for a covered point is ignored")

    check(m.apply(.error("Brief failed.")) == .error("Brief failed."), "error event passes through")
    m.apply(.talk(["You": 3]))
    check(m.talk == ["You": 3], "talk replaced")

    var stopped = st; stopped.recording = false
    check(m.apply(.status(stopped)) == .stopped, "stop reported")
    check(m.apply(.summary(Summary(decided: ["D"]))) == .summaryReady && m.summary?.decided == ["D"], "summary stored")
    check(m.lines.count == 4, "stopping keeps the meeting")

    var next = st; next.session = "s2"
    check(m.apply(.status(next)) == .started, "new session starts")
    check(m.lines.isEmpty && m.answers.isEmpty && m.todos.isEmpty && m.summary == nil && m.answer("e1") == nil,
          "a new session clears the old meeting")
}

do {
    // snapshot then replayed older events
    var m = MeetingState()
    var st = Status(); st.recording = true; st.session = "s1"
    var snap = StateSnapshot(status: st, lines: [line("l1", 1, text: "final text")],
                             answers: [Answer(eid: "e1", state: "done", say: "Yes")])
    m.apply(snapshot: snap)
    m.apply(.line(line("l1", 1, text: "fin", status: "pending")))
    m.apply(.answer(Answer(eid: "e1", state: "thinking")))
    check(m.line("l1")?.text == "final text" && m.answer("e1")?.say == "Yes", "replayed older events don't regress a snapshot")
    snap.lines.append(line("l2", 2))
    m.apply(snapshot: snap)
    check(m.lines.count == 2, "reconnect snapshot merges, no duplicates")
    var other = st; other.session = "s9"
    m.apply(snapshot: StateSnapshot(status: other))
    check(m.lines.isEmpty, "snapshot of another session replaces the meeting")
}

do {
    var m = MeetingState()
    for i in 0..<(MeetingState.maxLines + 10) { m.apply(.line(line("x\(i)", Double(i)))) }
    check(m.lines.count == MeetingState.maxLines && m.lines.first?.id == "x10" && m.line("x\(MeetingState.maxLines + 9)") != nil,
          "line buffer is capped and stays indexed")
}

do {
    var m = MeetingState()
    var st = Status(); st.recording = true; st.elapsed = 10
    m.apply(.status(st))
    let t0 = Date()
    check(abs(m.elapsed(since: t0, now: t0.addingTimeInterval(5)) - 15) < 0.001, "timer runs while recording")
    st.paused = true
    m.apply(.status(st))
    check(abs(m.elapsed(since: t0, now: t0.addingTimeInterval(5)) - 15) < 0.001,
          "timer keeps running while paused (the server's elapsed includes paused time, so no jump on resume)")
    st.recording = false
    m.apply(.status(st))
    check(m.elapsed(since: t0, now: t0.addingTimeInterval(5)) == 10, "timer holds once stopped")
}

do {
    // ears' own pause markers
    var m = MeetingState()
    let marker = Line(id: "p1", t: 30, speaker: "ears", text: "— paused 00:12:00–00:14:35 —")
    m.apply(.line(marker))
    m.apply(.line(line("l1", 31, "Others-1")))
    check(marker.isMarker && !line("x", 0).isMarker, "marker lines are recognised")
    check(m.speakerOrder == ["Others-1"], "markers are not speakers")
    check(!Format.matches(marker, query: "ears") && Format.matches(marker, query: "paused"),
          "searching a speaker name does not match markers; their text does")
    check(!Format.isAskedOfMe(Line(id: "q", t: 0, speaker: "ears", text: "Vikrant?", question: true), firstName: "Vikrant"),
          "markers never alert")
    check(Format.talkShares(["ears": 50, "You": 1, "Others-1": 1], order: []).map(\.0).sorted() == ["Others-1", "You"],
          "markers are left out of talk time")
}

do {
    // two meeting windows answer the same question (same line_id, different eid)
    var m = MeetingState()
    let a1 = Answer(eid: "w1", lineId: "q1", state: "thinking")
    let a2 = Answer(eid: "w2", lineId: "q1", state: "thinking")
    m.apply(.answer(a1)); m.apply(.answer(a2))
    check(!m.isDuplicate(a1) && m.isDuplicate(a2), "before any is done, the first to arrive is shown")
    var d2 = a2; d2.state = "done"; d2.say = "second window"
    m.apply(.answer(d2))
    check(m.primaryAnswer(line: "q1") == "w2" && m.isDuplicate(a1) && !m.isDuplicate(d2), "the first done answer wins")
    var d1 = a1; d1.state = "done"; d1.say = "first window"
    m.apply(.answer(d1))
    check(m.primaryAnswer(line: "q1") == "w2" && m.history.map(\.eid) == ["w2"], "a later done duplicate stays hidden")
    let ask = Answer(eid: "k", lineId: nil, kind: "ask", state: "done")
    m.apply(.answer(ask))
    check(!m.isDuplicate(ask) && m.history.count == 2, "answers without a line are never duplicates")
    var again = d2; again.say = "second window, corrected"; again.confidence = "high"
    m.apply(.answer(again))
    check(m.answer("w2")?.say == "second window, corrected" && m.primaryAnswer(line: "q1") == "w2" && m.history.first(where: { $0.eid == "w2" })?.say == again.say,
          "a re-sent done replaces the earlier content and the chosen answer stays chosen")
    var lateDup = d1; lateDup.say = "first window, re-sent"
    m.apply(.answer(lateDup))
    check(m.primaryAnswer(line: "q1") == "w2" && m.isDuplicate(lateDup), "a re-sent done of the hidden duplicate stays hidden")
    let dropped = Answer(eid: "k2", kind: "ask", state: "failed", say: "The meeting window did not take the question in time.")
    m.apply(.answer(Answer(eid: "k2", kind: "ask", state: "thinking")))
    m.apply(.answer(dropped))
    check(m.answer("k2")?.state == "failed" && m.answer("k2")?.failureReason == dropped.say, "a dropped ask arrives as failed with a reason")
    check(Answer(eid: "z", state: "failed").failureReason == nil, "failed without a reason")
    var f = LiveFocus()
    f.receive(a1)
    f.replace("w1", with: "w2")
    check(f.current == "w2", "the card switches to the answer that finished first")
}

// MARK: - Live focus (pin, queue, rewrites)

do {
    var f = LiveFocus()
    f.receive(Answer(eid: "a1"))
    check(f.current == "a1", "first answer becomes current")
    f.display = "ja"
    f.receive(Answer(eid: "a2", kind: "wake"))
    check(f.current == "a2" && f.display == nil, "next answer replaces when not pinned, display resets")
    f.receive(Answer(eid: "v1", kind: "variant", variantOf: "a2", want: "ja"))
    f.receive(Answer(eid: "k1", kind: "ask"))
    check(f.current == "a2", "variants and asks never take the card")
    f.togglePin()
    f.receive(Answer(eid: "a3"))
    f.receive(Answer(eid: "a4"))
    f.receive(Answer(eid: "a3"))
    check(f.pinned && f.current == "a2" && f.queue == ["a3", "a4"], "pinned: new questions queue once")
    f.pick("a4")
    check(!f.pinned && f.current == "a4" && f.queue == ["a3"], "picking from the queue unpins")
    f.pick("zz")
    check(f.current == "a4", "picking an unknown eid does nothing")
    f.receive(Answer(eid: "a5"))
    f.skip("a5", fallback: "a4")
    check(f.current == "a4" && f.display == nil, "a skipped answer gives the card back to the previous one")
    f.togglePin(); f.receive(Answer(eid: "a6")); f.receive(Answer(eid: "a7"))
    f.skip("a6", fallback: nil)
    check(f.current == "a4" && f.queue == ["a3", "a7"], "a skipped queued answer leaves the queue")
    f.skip("a4", fallback: nil)
    check(f.current == "a3" && f.queue == ["a7"], "skipping the pinned answer shows the next queued one")
    var empty = LiveFocus()
    empty.togglePin()
    check(!empty.pinned, "nothing to pin")
}

check(LengthToggle.target(answerLength: "short", display: nil) == "detail", "short: More detail asks for detail")
check(LengthToggle.label(answerLength: "short", display: nil) == "More detail", "short label")
check(LengthToggle.target(answerLength: "short", display: "detail") == nil, "short: Shorter goes back to the original")
check(LengthToggle.label(answerLength: "short", display: "detail") == "Shorter", "detail label")
check(LengthToggle.target(answerLength: "short", display: "ja") == "detail", "from a language rewrite, More detail asks for detail")
check(LengthToggle.target(answerLength: "detailed", display: nil) == "shorter", "detailed: Shorter asks for shorter")
check(LengthToggle.label(answerLength: "detailed", display: "shorter") == "More detail", "detailed, showing shorter")
check(AnswerLanguage.of(lineLang: "hi", text: "x") == "hi" && AnswerLanguage.of(lineLang: nil, text: "まだです") == "ja"
      && AnswerLanguage.of(lineLang: "de", text: "Hallo") == "en", "answer language")

// MARK: - Format helpers

check(Format.clock(0) == "00:00" && Format.clock(425.9) == "07:05" && Format.clock(3723) == "1:02:03" && Format.clock(-3) == "00:00"
      && Format.clock(.nan) == "00:00", "clock")
do {
    let t = "Staging access: STAGING is blocked; staging."
    check(Format.ranges(of: "staging", in: t).count == 3, "case-insensitive ranges")
    check(Format.ranges(of: "  ", in: t).isEmpty, "blank query matches nothing")
    check(Format.ranges(of: "cafe", in: "Café").count == 1, "diacritic-insensitive")
    let l = Line(id: "1", t: 0, speaker: "Others-2", text: "hello", tr: "translated words")
    check(Format.matches(l, query: "") && Format.matches(l, query: "others-2") && Format.matches(l, query: "TRANSLATED")
          && !Format.matches(l, query: "zzz"), "line matching covers text, speaker and translation")
}
do {
    let l = Line(id: "1", t: 0, speaker: "A", text: "Jun, ask Junko and Jun.", fixes: [Fix(from: "June", to: "Jun")])
    let r = Format.fixRanges(l)
    check(r.count == 2 && r.allSatisfy { l.text[$0.0] == "Jun" }, "fix ranges match whole words only")
    check(Format.fixHelp(l.fixes) == "Heard \"June\", corrected from your names list", "fix tooltip")
    check(Format.fixRanges(Line(id: "2", t: 0, speaker: "A", text: "no fixes")).isEmpty, "no fixes")
}
do {
    let lines = [Line(id: "1", t: 0, speaker: "A", text: "the E2E suite"), Line(id: "2", t: 1, speaker: "A", text: "ask Jun about SSO")]
    check(Format.chipTerm(lines: lines, names: ["Jun", "E2E", "SSO", "Web App"]) == "SSO", "chip term: most recent term-like name")
    check(Format.chipTerm(lines: lines, names: ["Jun"]) == nil, "people's names are not terms")
    check(Format.chipTerm(lines: [Line(id: "4", t: 0, speaker: "A", text: "the Web App is live")], names: ["Web App"]) == nil,
          "multi-word names are not terms")
    check(Format.chipTerm(lines: [Line(id: "3", t: 0, speaker: "A", text: "E2Es")], names: ["E2E"]) == nil, "whole words only")
}
check(Format.tildePath("/Users/me/Documents/shop", home: "/Users/me") == "~/Documents/shop"
      && Format.tildePath("/Users/meg/x", home: "/Users/me") == "/Users/meg/x" && Format.tildePath(nil) == "", "tilde path")
check(Format.firstName(fullName: "Vikrant Kumar") == "Vikrant" && Format.firstName(fullName: "") == nil, "first name")
do {
    let q = Line(id: "1", t: 0, speaker: "Others-1", text: "Vikrant, can you review #1373?", question: true)
    check(Format.isAskedOfMe(q, firstName: "vikrant"), "question naming me")
    check(!Format.isAskedOfMe(Line(id: "2", t: 0, speaker: "Others-1", text: "Vikrantesh, ok?", question: true), firstName: "Vikrant"),
          "name must be a whole word")
    check(!Format.isAskedOfMe(Line(id: "3", t: 0, speaker: "You", text: "Vikrant, ok?", question: true), firstName: "Vikrant"),
          "my own line never alerts")
    check(!Format.isAskedOfMe(Line(id: "4", t: 0, speaker: "Others-1", text: "Vikrant said so."), firstName: "Vikrant"),
          "not a question")
}
do {
    let shares = Format.talkShares(["You": 1, "Others-1": 3], order: ["Others-1"])
    check(shares.map(\.0) == ["Others-1", "You"] && shares[0].1 == 75 && shares[1].1 == 25, "talk shares")
    check(Format.talkShares([:], order: []).isEmpty, "no talk yet")
}
check(Format.minutesLeft(FreeMinutes(used: 87, limit: 150)) == "63 min left", "minutes left")

// MARK: - Drafts (open-only)

do {
    let cfg = """
    [core]
    \tbare = false
    [remote "upstream"]
    \turl = https://github.com/other/thing.git
    [remote "origin"]
    \turl = git@github.com:me/shop-web.git
    \tfetch = +refs/heads/*:refs/remotes/origin/*
    """
    check(Drafts.githubRepo(gitConfig: cfg) == "me/shop-web", "origin over ssh")
    check(Drafts.githubRepo(gitConfig: "[remote \"origin\"]\n url = https://github.com/me/shop-api\n") == "me/shop-api", "origin over https")
    check(Drafts.githubRepo(gitConfig: "[remote \"origin\"]\n url = https://gitlab.com/me/x.git\n") == nil, "non-GitHub remote")
    check(Drafts.githubRepo(gitConfig: "[remote \"origin\"]\n url = https://github.com/me/x/y/z\n") == nil, "odd path refused")
    check(Drafts.githubRepo(gitConfig: "[remote \"origin\"]\n url = https://github.com/me/x;rm\n") == nil, "odd characters refused")
    do {
        // a git worktree: .git is a file pointing into the main repo's .git/worktrees/<name>
        let main = tmpHome.appendingPathComponent("repo/.git", isDirectory: true)
        let wt = main.appendingPathComponent("worktrees/feature", isDirectory: true)
        try FileManager.default.createDirectory(at: wt, withIntermediateDirectories: true)
        try Data("[remote \"origin\"]\n url = git@github.com:me/wt-repo.git\n".utf8).write(to: main.appendingPathComponent("config"))
        try Data("../..\n".utf8).write(to: wt.appendingPathComponent("commondir"))
        let folder = tmpHome.appendingPathComponent("feature", isDirectory: true)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        try Data("gitdir: \(wt.path)\n".utf8).write(to: folder.appendingPathComponent(".git"))
        check(Drafts.githubRepo(folder: folder.path) == "me/wt-repo", "GitHub repo of a git worktree")
    } catch { check(false, "worktree setup threw \(error)") }
    let url = Drafts.githubIssueURL(repo: "me/shop-web", title: "Review PR #1373 & more", body: "Due: Fri")
    check(url?.host == "github.com" && url?.path == "/me/shop-web/issues/new", "issue URL path")
    let items = URLComponents(url: url!, resolvingAgainstBaseURL: false)?.queryItems ?? []
    check(items.first { $0.name == "title" }?.value == "Review PR #1373 & more", "issue title is encoded, not split at & or #")
    let todo = Todo(id: "t", text: "Ask the founder about one site or two", owner: "Others-2", due: "today", t: 31)
    check(Drafts.slackFollowUp(todo) == "Hi Others-2, quick follow-up from the meeting: ask the founder about one site or two (today). Thanks!",
          "slack follow-up text")
    check(Drafts.lowerFirst("PR #12") == "PR #12" && Drafts.lowerFirst("Review it") == "review it", "lowercasing keeps acronyms")
    check(Drafts.reminderText(Todo(id: "x", text: "Review PR", due: "Fri")) == "Review PR (due Fri)", "reminder text")
    check(Drafts.issueBody(Todo(id: "x", text: "R", due: "Fri", t: 27), meeting: "Daily standup") == "From Daily standup (heard at 00:27).\n\nDue: Fri",
          "issue body")
    let md = Drafts.summaryMarkdown(Summary(decided: ["A"], openQuestions: [], todos: [Todo(id: "1", text: "T", owner: "You", due: "Fri", done: true)],
                                            followUp: FollowUp(text: "Hi")), title: "Standup")
    check(md == "# Standup\n\n## Decided\n- A\n\n## To-dos\n- [x] T (You, due Fri)\n\n## Follow-up draft\nHi\n", "summary markdown, got \(md)")
}

// MARK: - Hide from screen sharing: the app's setting wins

check(SharingSync.onConnect(local: true, server: false) == true, "hidden here, visible on the server: push hidden, never adopt visible")
check(SharingSync.onConnect(local: false, server: true) == false, "the user chose visible here: push that choice")
check(SharingSync.onConnect(local: true, server: true) == nil && SharingSync.onConnect(local: false, server: false) == nil,
      "nothing to push when they agree")

// MARK: - Login-shell PATH probe (bounded, never hangs)

do {
    let done = Box<String??>(nil)
    Task.detached { let p = await ShellPath.probe(shell: "/bin/sh", timeout: 3); done.mutate { $0 = .some(p) } }
    check(waitFor(5) { done.value != nil }, "probe of a normal shell returns")
    check(done.value??.contains("/usr/bin") == true, "the shell's PATH is read")

    // a profile that leaves a background process holding stdout open
    let script = tmpHome.appendingPathComponent("stuck-shell.sh")
    try? Data("#!/bin/sh\n(sleep 30) &\nsleep 30\n".utf8).write(to: script)
    try? FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
    let stuck = Box<String??>(nil)
    let t0 = Date()
    Task.detached { let p = await ShellPath.probe(shell: script.path, timeout: 1); stuck.mutate { $0 = .some(p) } }
    check(waitFor(4) { stuck.value != nil }, "a stuck shell gives up after the timeout")
    check(stuck.value == .some(nil) && Date().timeIntervalSince(t0) < 3.5, "a stuck shell yields no PATH, within the bound")
    let fb = ShellPath.fallback(home: "/Users/me")
    check(fb == "/opt/homebrew/bin:/usr/local/bin:/Users/me/.local/bin:/usr/bin:/bin", "fixed fallback PATH, got \(fb)")
    check(ShellPath.merge(probed: "/a:/usr/bin", home: "/Users/me").hasPrefix("/a:/usr/bin:/opt/homebrew/bin"), "probed PATH first, then the fixed dirs, no repeats")
}

// MARK: - Integration against the mock API

func waitFor(_ seconds: Double, _ cond: () -> Bool) -> Bool {
    let end = Date().addingTimeInterval(seconds)
    while Date() < end {
        if cond() { return true }
        Thread.sleep(forTimeInterval: 0.05)
    }
    return cond()
}

final class Box<T>: @unchecked Sendable {
    private let lock = NSLock()
    private var _value: T
    init(_ v: T) { _value = v }
    var value: T { lock.lock(); defer { lock.unlock() }; return _value }
    func mutate(_ f: (inout T) -> Void) { lock.lock(); f(&_value); lock.unlock() }
}

func runAsync(_ seconds: Double = 20, _ body: @escaping @Sendable () async throws -> Void) {
    let done = Box(false)
    let failure = Box<String?>(nil)
    Task.detached {
        do { try await body() } catch { failure.mutate { $0 = "\(error)" } }
        done.mutate { $0 = true }
    }
    if !waitFor(seconds, { done.value }) { check(false, "integration step timed out") }
    if let e = failure.value { check(false, "integration step threw: \(e)") }
}

if let home = ProcessInfo.processInfo.environment["EARS_TEST_HOME"] {
    let homeURL = URL(fileURLWithPath: home)
    check(waitFor(10) { Discovery.liveEndpoint(home: homeURL) != nil }, "mock api.json appears with a live pid")
    if let ep = Discovery.liveEndpoint(home: homeURL) {
        let perms = (try? FileManager.default.attributesOfItem(atPath: Discovery.apiFile(home: homeURL).path))?[.posixPermissions] as? NSNumber
        check(perms?.intValue == 0o600, "api.json is 0600")
        let client = APIClient(endpoint: ep)
        check(Discovery.portOpen(ep.port), "mock port is open")
        check(!Discovery.portOpen(1, timeout: 0.2), "a closed port is reported closed")

        runAsync {
            let snap = try await client.state()
            check(snap.status.recording && snap.status.session != nil, "GET /state: recording")
            check(snap.brief?.points.count == 3 && snap.settings.names.contains("E2E"), "GET /state: brief and settings")
        }

        runAsync {
            var r = try client.request("GET", "/state")
            r.setValue("http://evil.example", forHTTPHeaderField: "Origin")
            let (_, resp) = try await URLSession.shared.data(for: r)
            check((resp as? HTTPURLResponse)?.statusCode == 403, "the mock refuses an Origin header like the real API")
        }

        runAsync {
            let bad = APIClient(endpoint: Endpoint(port: ep.port, token: "wrong", pid: ep.pid))
            do { _ = try await bad.state(); check(false, "wrong token accepted") } catch let e as APIError {
                check(e == .unauthorized, "wrong token gives unauthorized, got \(e)")
            }
        }

        runAsync {
            do { try await client.start(mode: "both", local: false); check(false, "second start accepted") } catch let e as APIError {
                check(e == .server("A recording is already running."), "server error sentence, got \(e)")
            }
            do { _ = try await client.updateSettings(["answer_length": .string("huge")]); check(false, "bad setting accepted") } catch let e as APIError {
                if case .server(let s) = e { check(s.contains("answer_length"), "settings validation message") } else { check(false, "\(e)") }
            }
            let s = try await client.updateSettings(["answer_length": .string("detailed"), "names": .strings(["Jun", "E2E", "SSO"])])
            check(s.answerLength == "detailed" && s.names == ["Jun", "E2E", "SSO"], "POST /settings round-trip")
            _ = try await client.updateSettings(["answer_length": .string("short")])
        }

        // Live connection: events, ask, variant, reconnect after a dropped stream.
        let seen = Box<[ServerEvent]>([])
        let connects = Box(0)
        let disconnects = Box(0)
        let clientBox = Box<APIClient?>(nil)
        let firstSnap = Box<StateSnapshot?>(nil)
        let conn = LiveConnection(idleTimeout: 10, backoffCap: 0.5) { try Discovery.readEndpoint(home: homeURL) }
        let listener = Task.detached {
            for await sig in conn.signals() {
                switch sig {
                case .connected(let c, let snap):
                    connects.mutate { $0 += 1 }; clientBox.mutate { $0 = c }
                    firstSnap.mutate { if $0 == nil { $0 = snap } }
                case .event(let e): seen.mutate { $0.append(e) }
                case .disconnected: disconnects.mutate { $0 += 1 }
                }
            }
        }
        check(waitFor(10) { connects.value == 1 }, "live connection connects")
        /// Like the app: start from the connect snapshot, then apply the events seen since.
        @Sendable func folded() -> MeetingState {
            var m = MeetingState()
            if let snap = firstSnap.value { m.apply(snapshot: snap) }
            for e in seen.value { m.apply(e) }
            return m
        }
        check(waitFor(15) { seen.value.contains { if case .line(let l) = $0 { return l.isFinal } else { return false } } },
              "final line events arrive")
        check(waitFor(15) { seen.value.contains { if case .answer(let a) = $0 { return a.isDone && a.kind == "question" } else { return false } } },
              "a live answer goes thinking -> done")

        let askEid = Box<String?>(nil)
        runAsync {
            askEid.mutate { $0 = nil }
            let eid = try await client.ask("Recap the last 5 minutes")
            askEid.mutate { $0 = eid }
        }
        check(waitFor(10) {
            seen.value.contains { if case .answer(let a) = $0 { return a.eid == askEid.value && a.isDone && a.kind == "ask" && a.say.contains("Epic 08") } else { return false } }
        }, "POST /ask answer arrives as an event")

        let firstAnswer: String? = seen.value.compactMap { if case .answer(let a) = $0, a.kind == "question" { return a.eid } else { return nil } }.first
        let variantEid = Box<String?>(nil)
        if let fa = firstAnswer {
            runAsync {
                let v = try await client.variant(eid: fa, want: "ja")
                variantEid.mutate { $0 = v }
                try await client.feedback(eid: fa, good: true)
                try await client.feedback(eid: fa, good: nil)
            }
            check(waitFor(10) {
                seen.value.contains { if case .answer(let a) = $0 { return a.eid == variantEid.value && a.variantOf == fa && a.want == "ja" && a.isDone } else { return false } }
            }, "POST /variant rewrite arrives linked to the original")
        } else { check(false, "no question answer to rewrite") }

        // contract v1.1: a dropped ask and a dropped rewrite arrive as failed answers with a reason
        let dropEid = Box<String?>(nil)
        let askVariant = Box<String?>(nil)
        runAsync {
            let eid = try await client.ask("Will this be dropped? (drop)")
            dropEid.mutate { $0 = eid }
            if let recap = askEid.value { askVariant.mutate { $0 = nil }; let v = try await client.variant(eid: recap, want: "hi"); askVariant.mutate { $0 = v } }
        }
        check(waitFor(10) {
            seen.value.contains { if case .answer(let a) = $0 { return a.eid == dropEid.value && a.state == "failed" && a.failureReason != nil } else { return false } }
        }, "a dropped ask arrives as failed with a plain reason")
        check(waitFor(10) {
            seen.value.contains { if case .answer(let a) = $0 { return a.eid == askVariant.value && a.state == "failed" && a.failureReason != nil } else { return false } }
        }, "a dropped rewrite arrives as failed with a plain reason")

        // contract v1.1: a dropped ask picked up by another window: failed -> thinking -> done
        let retryEid = Box<String?>(nil)
        runAsync { let eid = try await client.ask("Recap the last 5 minutes (retry)"); retryEid.mutate { $0 = eid } }
        check(waitFor(10) {
            seen.value.contains { if case .answer(let a) = $0 { return a.eid == retryEid.value && a.isDone } else { return false } }
        }, "a dropped then picked-up ask ends done")
        do {
            let states = seen.value.compactMap { e -> String? in if case .answer(let a) = e, a.eid == retryEid.value { return a.state } else { return nil } }
            check(states == ["thinking", "failed", "thinking", "done"], "ask states arrive as thinking, failed, thinking, done; got \(states)")
            let k = folded()
            check(k.answer(retryEid.value)?.isDone == true && k.answer(retryEid.value)?.failureReason == nil, "the reducer follows it to done")
        }

        // drop the stream: the connection must come back by itself. The meeting clock is
        // paused across the drop, so no scripted event can fire while no client listens
        // (the mock only sends to connected clients, and this listener skips the snapshot).
        runAsync { try await client.pause() }
        check(waitFor(5) { seen.value.contains { if case .status(let st) = $0 { return st.paused } else { return false } } },
              "pause is reported before the drop")
        runAsync {
            var r = try client.request("POST", "/_dev/drop", body: .object([:]))
            r.timeoutInterval = 5
            _ = try await URLSession.shared.data(for: r)
        }
        check(waitFor(10) { disconnects.value >= 1 && connects.value >= 2 }, "reconnects after the server drops the stream")
        let before = seen.value.count
        runAsync { try await client.resume() }
        check(waitFor(10) { seen.value.count > before }, "events flow again after reconnect")
        check(waitFor(5) { seen.value.contains { if case .line(let l) = $0 { return l.isMarker && l.text.contains("paused") } else { return false } } },
              "resume adds a pause marker line from speaker ears")
        do {
            // the #1373 question gets a second answer from "another window": only one is shown
            check(waitFor(20) {
                let answers = seen.value.compactMap { e -> Answer? in if case .answer(let a) = e { return a } else { return nil } }
                return Dictionary(grouping: answers.filter { $0.isDone && $0.isMeetingAnswer }, by: { $0.lineId ?? "" }).values
                    .contains { Set($0.map(\.eid)).count > 1 }
            }, "a duplicate answer for one question arrives")
            check(waitFor(20) {
                let dones = seen.value.compactMap { e -> Answer? in if case .answer(let a) = e, a.isDone { return a } else { return nil } }
                return Dictionary(grouping: dones, by: \.eid).values.contains { Set($0.map(\.say)).count > 1 }
            }, "an answer is re-sent as done with new content")
            let m = folded()
            let lineIds = m.history.compactMap(\.lineId)
            check(Set(lineIds).count == lineIds.count, "history shows one answer per question line")
            let resent = seen.value.compactMap { e -> Answer? in if case .answer(let a) = e, a.isDone { return a } else { return nil } }
            if let last = Dictionary(grouping: resent, by: \.eid).values.first(where: { Set($0.map(\.say)).count > 1 })?.last {
                check(m.answer(last.eid)?.say == last.say, "the re-sent content replaces the earlier one")
                if let l = last.lineId {
                    let trail = seen.value.compactMap { e -> String? in
                        if case .answer(let a) = e, a.lineId == l { return "\(a.eid):\(a.state):\(a.say.prefix(12))" } else { return nil }
                    }
                    check(m.primaryAnswer(line: l) == last.eid, "the re-sent answer stays the one shown; events \(trail)")
                }
            }
        }

        runAsync {
            _ = try await client.stop()
            let s = try await client.summary()
            check(s == nil, "summary is built asynchronously")
        }
        check(waitFor(10) { seen.value.contains { if case .summary(let s) = $0 { return !s.decided.isEmpty && !s.markdownPath.isEmpty } else { return false } } },
              "summary event after stop")
        runAsync {
            do { try await client.pause(); check(false, "pause after stop accepted") } catch let e as APIError {
                check(e == .server("No recording is running."), "pause after stop: plain sentence")
            }
            do { try await client.live(true); check(false, "live after stop accepted") } catch let e as APIError {
                check(e == .server("No recording is running."), "live after stop: 409 sentence")
            }
            do { _ = try await client.variant(eid: "nope", want: "ja"); check(false, "unknown eid accepted") } catch let e as APIError {
                if case .server = e { check(true, "") } else { check(false, "variant 404 should carry a sentence, got \(e)") }
            }
            let notes = try await client.start(mode: "both", local: false)
            check(notes.count == 1 && notes[0].contains("consent"), "POST /start returns notes")
            try await client.buildBrief(title: "Planning")
            _ = try await client.stop()
        }
        check(waitFor(5) { seen.value.contains { if case .brief(let b) = $0 { return b.title == "Planning" } else { return false } } },
              "POST /brief takes an optional title")
        listener.cancel()
        let decodedAll = !seen.value.contains { if case .unknown = $0 { return true } else { return false } }
        check(decodedAll, "every mock event decodes to a known type")
        print("integration: \(seen.value.count) events, \(connects.value) connects")
    }
}

try? FileManager.default.removeItem(at: tmpHome)

if failures == 0 {
    print("OK (\(checks) checks)")
    exit(0)
} else {
    print("\(failures) of \(checks) checks failed")
    exit(1)
}
