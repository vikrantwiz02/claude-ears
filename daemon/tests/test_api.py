"""Local API for the ears app: a real HTTP client against the server on a free port."""

import json
import os
import queue
import signal
import stat
import threading
import time

import httpx
import pytest

from ears import answers, api, config, events, helpers, requests, state
from ears.events import Line
from test_cli import make_deps
from test_setup import make_env, ready, root  # noqa: F401  (fixtures)

E1 = "a1b2c3d4e5f60718"


class FakeRunner:
    def __init__(self):
        self.calls = []
        self.replies: dict[str, object] = {}  # model+first prompt word -> reply

    def __call__(self, call):
        self.calls.append(call)
        for key, reply in self.replies.items():
            if key in call.prompt:
                if isinstance(reply, BaseException):
                    raise reply
                return reply(call) if callable(reply) else reply
        return "[]"


@pytest.fixture
def sess(ears_home):
    s = ears_home / "sessions" / "2026-12-16-1630"
    s.mkdir(parents=True)
    state.write(state.State(pid=os.getpid(), session=str(s), started_at=time.time() - 60,
                            features=["pause"]))
    return s


@pytest.fixture
def window(ears_home, tmp_path):
    """A fresh meeting-window heartbeat."""
    (ears_home / "channel.json").write_text(json.dumps(
        {"pid": os.getpid(), "started_at": time.time(), "heartbeat": time.time(),
         "cwd": str(tmp_path / "proj")}))


def ours(pid):
    s = state.read()
    return f"/venv/bin/python -P -m ears.cli daemon --session {s.session if s else '/x'} --mode both"


class Server:
    def __init__(self, tmp_path, root, **kw):
        self.runner = kw.pop("runner", FakeRunner())
        self.kills = []
        deps = kw.pop("deps", None) or make_deps(
            root, now=time.time, sleep=lambda s: None, alive=lambda pid: True,
            proc_command=ours, kill=lambda pid, sig: self.kills.append((pid, sig)))
        self.projects = tmp_path / "projects"
        self.projects.mkdir(exist_ok=True)
        self.cmds = []
        opts = dict(poll=0.05, translate_every=0.1, todo_every=0.2, talk_every=0.1, idle=30.0,
                    heartbeat=0.3, retry_after=0.2,
                    run_cmd=lambda argv, cwd, timeout: self.cmds.append(argv) or "")
        opts.update(kw)
        self.api = api.Api(deps=deps, runner=self.runner, projects=self.projects, **opts)
        self.api.start()
        info = json.loads((api.paths.home() / api.API_FILE).read_text())
        self.info = info
        self.base = f"http://127.0.0.1:{info['port']}"
        self.headers = {"Authorization": f"Bearer {info['token']}"}
        self.client = httpx.Client(base_url=self.base, headers=self.headers, timeout=10)

    def get(self, path):
        return self.client.get(path)

    def post(self, path, body=None):
        return self.client.post(path, json=body if body is not None else {})

    def close(self):
        self.client.close()
        self.api.shutdown()


@pytest.fixture
def srv(tmp_path, root, ears_home):
    s = Server(tmp_path, root)
    yield s
    s.close()


class Events:
    """Reads the SSE stream in a thread; next(name) waits for an event of that name."""

    def __init__(self, server):
        self.q: queue.Queue = queue.Queue()
        self.stop = threading.Event()
        self.server = server
        self.connected = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()
        assert self.connected.wait(5)

    def _run(self):
        with httpx.Client(base_url=self.server.base, headers=self.server.headers,
                          timeout=httpx.Timeout(10, read=None)) as c:
            with c.stream("GET", "/events") as r:
                self.status = r.status_code
                self.ctype = r.headers.get("content-type")
                self.connected.set()
                name, data = None, []
                for line in r.iter_lines():
                    if self.stop.is_set():
                        return
                    if line.startswith(":"):
                        self.q.put(("comment", line))
                    elif line.startswith("event: "):
                        name = line[7:]
                    elif line.startswith("data: "):
                        data.append(line[6:])
                    elif line == "" and name:
                        self.q.put((name, json.loads("\n".join(data))))
                        name, data = None, []

    def next(self, name, pred=lambda d: True, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                n, d = self.q.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                break
            if n == name and pred(d):
                return d
        raise AssertionError(f"no {name} event")

    def close(self):
        self.stop.set()


def add_line(session, lid, text, speaker="Others-1", start=20.0, lang="en", rev=0, fixes=None,
             status="live"):
    events.append(session, Line(id=lid, rev=rev, start=start, end=start + 2, speaker=speaker,
                                lang=lang, text=text, status=status, provider="elevenlabs",
                                fixes=fixes))


def log_event(session, eid=E1, kind="question", text="When is the GA release?", lid="s-1"):
    answers.log_event(session, {"eid": eid, "ts": time.time(), "kind": kind, "speaker": "Others-1",
                                "t": 20.0, "at": "00:00:20", "lang": "en",
                                "questions": [{"id": lid, "speaker": "Others-1", "t": 20.0,
                                               "at": "00:00:20", "lang": "en", "text": text}]})


# --- discovery, auth and request hygiene --------------------------------------------------


def test_api_json_is_private_and_names_port_token_pid_version(srv, ears_home):
    path = ears_home / api.API_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    info = json.loads(path.read_text())
    assert set(info) == {"port", "token", "pid", "version"}
    assert info["pid"] == os.getpid() and info["version"] == "0.4.0"
    assert len(info["token"]) >= 32


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"},
                                     {"Authorization": "Basic xyz"}])
def test_requests_without_the_token_are_refused(srv, headers):
    r = httpx.get(srv.base + "/state", headers=headers)
    assert r.status_code == 401 and r.json() == {"ok": False, "error": "Not authorised."}


def test_browser_origins_and_foreign_hosts_are_refused(srv):
    r = srv.client.get("/state", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = srv.client.get("/state", headers={"Host": "evil.example"})
    assert r.status_code == 403


def test_bad_bodies(srv):
    r = srv.client.post("/settings", content=b"x" * (api.BODY_MAX + 1),
                        headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    r = srv.client.post("/settings", content=b"{nope", headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["ok"] is False
    r = srv.client.post("/settings", content=b"[1]", headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_unknown_paths_and_methods(srv):
    assert srv.get("/nope").status_code == 404
    assert srv.post("/state").status_code == 405


def test_binds_loopback_only(srv):
    assert srv.api.server.server_address[0] == "127.0.0.1"


# --- GET /state -----------------------------------------------------------------------------


def test_state_snapshot_matches_the_contract(srv, sess, window, ears_home):
    add_line(sess, "s-1", "When is the GA release?", start=20.0)
    add_line(sess, "m-1", "Qin will check.", speaker="You", start=25.0,
             fixes=[{"from": "Rin", "to": "Qin"}])
    add_line(sess, "s-2", "", status="pending", start=30.0)
    log_event(sess)
    (sess / "status.json").write_text(json.dumps({
        "sources": {"mic": {"engine": "whisper_local"}, "system": {"engine": "elevenlabs"}},
        "warnings": ["meeting audio is quiet"]}))
    time.sleep(0.3)
    d = srv.get("/state").json()
    assert d["ok"] is True
    st = d["status"]
    assert st["recording"] is True and st["paused"] is False and st["elapsed"] >= 59
    assert st["session"] == str(sess) and st["mode"] == "both" and st["local_only"] is False
    assert st["engines"] == {"mic": "whisper_local", "meeting": "elevenlabs"}
    assert st["live_answers"] is True
    assert st["meeting_window"]["connected"] is True
    assert st["meeting_window"]["folder"].endswith("proj")
    assert st["free_minutes"] == {"used": 0.0, "limit": 150.0}
    assert st["hide_from_sharing"] is True and st["warnings"] == ["meeting audio is quiet"]
    lines = {l["id"]: l for l in d["lines"]}
    assert lines["s-1"] == {"id": "s-1", "t": 20.0, "speaker": "Others-1", "lang": "en",
                            "text": "When is the GA release?", "tr": None, "question": True,
                            "fixes": [], "status": "final"}
    assert lines["m-1"]["fixes"] == [{"from": "Rin", "to": "Qin"}]
    assert lines["s-2"]["status"] == "pending"
    (a,) = d["answers"]
    assert a == {"eid": E1, "line_id": "s-1", "t": 20.0, "speaker": "Others-1",
                 "question": "When is the GA release?", "question_tr": None, "kind": "question",
                 "state": "thinking", "say": "", "confidence": "unsure", "sources": [],
                 "variant_of": None, "want": None}
    assert d["todos"] == [] and d["brief"] is None
    assert d["talk"] == {"Others-1": 2.0, "You": 2.0}
    s = d["settings"]
    assert s == {"live_answers": "questions", "answer_length": "short", "answer_language": "same",
                 "effort": "balanced", "project_folder": None, "past_chats": True,
                 "past_meetings": True, "github": True, "names": [], "hide_from_sharing": True,
                 "cloud_speech_only": True, "mic_local": False}


def test_state_without_any_recording(srv):
    d = srv.get("/state").json()
    st = d["status"]
    assert st["recording"] is False and st["session"] is None and st["mode"] is None
    assert st["engines"] == {"mic": None, "meeting": None}
    assert st["meeting_window"] == {"connected": False, "folder": None}
    assert d["lines"] == [] and d["answers"] == []


def test_state_keeps_only_the_last_200_lines(srv, sess):
    for i in range(230):
        add_line(sess, f"s-{i}", f"line {i}", start=float(i))
    time.sleep(0.3)
    lines = srv.get("/state").json()["lines"]
    assert len(lines) == 200 and lines[-1]["id"] == "s-229"


# --- SSE ------------------------------------------------------------------------------------


def test_events_stream_lines_answers_and_status(srv, sess, tmp_path):
    ev = Events(srv)
    try:
        assert ev.status == 200 and ev.ctype.startswith("text/event-stream")
        ev.next("status")
        add_line(sess, "s-1", "When is the GA release?")
        line = ev.next("line", lambda d: d["id"] == "s-1")
        assert line["question"] is True
        log_event(sess)
        a = ev.next("answer")
        assert a["eid"] == E1 and a["state"] == "thinking"
        win = srv.projects / "-Users-me-proj"
        win.mkdir()
        rec = {"type": "user", "origin": {"kind": "channel", "server": "plugin:ears:ears"},
               "message": {"content": f'<channel source="plugin:ears:ears" kind="question" '
                                      f'eid="{E1}">\n…</channel>'}}
        reply = {"type": "assistant", "message": {"content": [{"type": "text", "text":
                 "💬 On 20 January.\n<ears-answer>" + json.dumps(
                     {"eid": E1, "say": "On 20 January.", "confidence": "high",
                      "sources": [{"kind": "repo", "label": "release.md", "detail": "GA date"}],
                      "skip": False}) + "</ears-answer>"}]}}
        (win / "w.jsonl").write_text(json.dumps(rec) + "\n" + json.dumps(reply) + "\n")
        done = ev.next("answer", lambda d: d["state"] == "done", timeout=8)
        assert done["say"] == "On 20 January." and done["confidence"] == "high"
        assert done["sources"][0]["label"] == "release.md"
        state.update(lambda s: setattr(s, "paused", True) or s)
        assert ev.next("status", lambda d: d["paused"])["recording"] is True
        assert ev.next("comment")  # heartbeat
    finally:
        ev.close()


def test_skipped_and_failed_answers(srv, sess):
    log_event(sess, eid="1" * 16)
    log_event(sess, eid="2" * 16, lid="s-2")
    with open(sess / answers.ANSWERS_FILE, "a") as f:
        f.write(json.dumps({"eid": "1" * 16, "rev": 0, "status": "ok", "say": "", "skip": True,
                            "confidence": "unsure", "sources": []}) + "\n")
        f.write(json.dumps({"eid": "2" * 16, "rev": 0, "status": "missing", "say": "",
                            "skip": False, "confidence": "unsure", "sources": []}) + "\n")
    time.sleep(0.3)
    got = {a["eid"]: a["state"] for a in srv.get("/state").json()["answers"]}
    assert got == {"1" * 16: "skipped", "2" * 16: "failed"}


def test_translations_reach_lines_and_questions(srv, sess):
    srv.runner.replies["Translate"] = '["Do we want one site?"]'
    ev = Events(srv)
    try:
        add_line(sess, "s-1", "マーケティングサイトは一つにまとめたいですか？", lang="ja")
        line = ev.next("line", lambda d: d["id"] == "s-1" and d["tr"])
        assert line["tr"] == "Do we want one site?"
    finally:
        ev.close()
    log_event(sess, text="マーケティングサイトは一つにまとめたいですか？")
    time.sleep(0.3)
    (a,) = srv.get("/state").json()["answers"]
    assert a["question_tr"] == "Do we want one site?"
    assert json.loads((sess / api.TRANSLATIONS_FILE).read_text())  # kept for a restart


def test_todos_found_toggled_and_kept(srv, sess):
    srv.runner.replies["NEW commitments"] = json.dumps(
        [{"text": "Review PR #1373", "owner": "You", "due": "Fri", "line_id": "s-1"}])
    ev = Events(srv)
    try:
        add_line(sess, "s-1", "Vikrant, can you also review #1373 by Friday?", start=27.0)
        todo = ev.next("todo")
        assert todo["text"] == "Review PR #1373" and todo["t"] == 27.0 and todo["done"] is False
        r = srv.post("/todo", {"id": todo["id"], "done": True})
        assert r.json()["ok"] is True
        assert ev.next("todo", lambda d: d["done"])["id"] == todo["id"]
    finally:
        ev.close()
    assert json.loads((sess / api.TODOS_FILE).read_text())[0]["done"] is True
    assert srv.post("/todo", {"id": "td-nope", "done": True}).status_code == 404
    assert srv.post("/todo", {"id": todo["id"], "done": "yes"}).status_code == 400


def test_helper_failure_becomes_an_error_event(srv, sess):
    srv.runner.replies["Translate"] = helpers.HelperError("Claude took too long to reply.")
    ev = Events(srv)
    try:
        add_line(sess, "s-1", "kal aaunga", lang="hi")
        err = ev.next("error")
        assert "too long" in err["text"]
    finally:
        ev.close()


def test_summary_is_built_when_the_recording_stops(srv, sess):
    srv.runner.replies["Summarise"] = json.dumps(
        {"title": "Standup", "decided": ["Ship it"], "open_questions": [], "todos": [],
         "follow_up": None})
    add_line(sess, "s-1", "Let's ship it.")
    ev = Events(srv)
    try:
        time.sleep(0.2)
        state.update(lambda s: setattr(s, "stopped_at", time.time()) or s)
        s = ev.next("summary", timeout=5)
        assert s["decided"] == ["Ship it"] and s["markdown_path"] == str(sess / "summary.md")
    finally:
        ev.close()
    assert srv.post("/summary").json()["summary"]["decided"] == ["Ship it"]
    assert sum("Summarise" in c.prompt for c in srv.runner.calls) == 1


def test_summary_endpoint_builds_when_missing(srv, sess):
    srv.runner.replies["Summarise"] = json.dumps(
        {"decided": ["x"], "open_questions": [], "todos": [], "follow_up": None})
    add_line(sess, "s-1", "hello")
    ev = Events(srv)
    try:
        r = srv.post("/summary").json()
        assert r == {"ok": True, "summary": None}
        assert ev.next("summary")["decided"] == ["x"]
    finally:
        ev.close()


# --- brief, coverage and nudges -------------------------------------------------------------


def test_brief_build_cover_and_nudge(srv, sess, ears_home, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    srv.post("/settings", {"project_folder": str(proj)})
    srv.runner.replies["Prepare the user"] = json.dumps({
        "title": "Daily standup",
        "points": [{"key": "161", "text": "#161 is blocked on staging access", "source": "GitHub"},
                   {"key": "friday", "text": "You'll miss Friday's meeting", "source": "calendar"}],
        "open_work": [{"text": "PR #1368", "source": "GitHub"}]})
    ev = Events(srv)
    try:
        assert srv.post("/brief", {"title": "Daily standup"}).json() == {"ok": True}
        b = ev.next("brief")
        assert b["title"] == "Daily standup" and [p["covered"] for p in b["points"]] == [False, False]
        call = next(c for c in srv.runner.calls if "Prepare the user" in c.prompt)
        assert call.cwd == str(proj) and "Read" in call.tools
        add_line(sess, "s-1", "Anything else before we wrap up?", start=36.0)
        n = ev.next("nudge")
        assert n == {"text": "#161 is blocked on staging access", "key": "161"}
        add_line(sess, "m-1", "#161 is still blocked on staging access.", speaker="You", start=42.0)
        b = ev.next("brief", lambda d: d["points"][0]["covered"])
        assert b["points"][1]["covered"] is False
    finally:
        ev.close()
    assert srv.get("/state").json()["brief"]["points"][0]["covered"] is True


def test_brief_without_a_folder_is_an_error(srv, ears_home):
    ev = Events(srv)
    try:
        assert srv.post("/brief").json()["ok"] is True
        assert "folder" in ev.next("error")["text"]
    finally:
        ev.close()


# --- requests into the meeting window -------------------------------------------------------


def test_ask_writes_a_request_and_returns_its_eid(srv, sess, window, ears_home):
    r = srv.post("/ask", {"text": "Recap the last 5 minutes"})
    d = r.json()
    assert r.status_code == 200 and d["ok"] is True and answers.EID.fullmatch(d["eid"])
    rows, _ = requests.read_new(0)
    assert rows[0]["eid"] == d["eid"] and rows[0]["text"] == "Recap the last 5 minutes"


def test_ask_refusals(srv, sess, ears_home):
    r = srv.post("/ask", {"text": "hi"})
    assert r.status_code == 409 and "meeting window" in r.json()["error"]
    (ears_home / "channel.json").write_text(json.dumps(
        {"pid": os.getpid(), "heartbeat": time.time(), "cwd": "/x"}))
    assert srv.post("/ask", {"text": "x" * 501}).status_code == 400
    assert srv.post("/ask", {"text": 5}).status_code == 400
    state.update(lambda s: setattr(s, "stopped_at", time.time()) or s)
    r = srv.post("/ask", {"text": "hi"})
    assert r.status_code == 409 and r.json()["error"] == "No recording is running."


def test_variant(srv, sess, window):
    log_event(sess)
    time.sleep(0.2)
    d = srv.post("/variant", {"eid": E1, "want": "ja"}).json()
    assert d["ok"] is True and d["eid"] != E1
    rows, _ = requests.read_new(0)
    assert rows[-1] == {"eid": d["eid"], "ts": rows[-1]["ts"], "kind": "variant", "of": E1,
                        "want": "ja"}
    assert srv.post("/variant", {"eid": "f" * 16, "want": "ja"}).status_code == 404
    assert srv.post("/variant", {"eid": E1, "want": "louder"}).status_code == 400


def test_dropped_request_is_a_failed_answer_with_the_reason(srv, sess):
    answers.log_event(sess, {"eid": E1, "ts": time.time(), "kind": "ask", "speaker": "You",
                             "t": 0.0, "at": "00:00:00", "lang": "", "questions": [],
                             "text": "Recap the last 5 minutes",
                             "dropped": requests.DROP_REPEAT})
    time.sleep(0.3)
    (a,) = srv.get("/state").json()["answers"]
    assert a["state"] == "failed" and a["say"] == requests.DROP_REPEAT
    assert a["kind"] == "ask" and a["question"] == "Recap the last 5 minutes"


def test_ask_nobody_picks_up_fails_after_a_while(tmp_path, root, sess, window):
    # review I1: the app never waits forever on an eid
    s = Server(tmp_path, root, request_wait=0.3)
    try:
        ev = Events(s)
        eid = s.post("/ask", {"text": "Recap the last 5 minutes"}).json()["eid"]
        a = ev.next("answer", lambda d: d["eid"] == eid)
        assert a["state"] == "failed" and a["say"] == requests.DROP_UNCLAIMED
        assert a["question"] == "Recap the last 5 minutes" and a["kind"] == "ask"
        ev.close()
    finally:
        s.close()


def test_ask_the_window_sends_does_not_fail(tmp_path, root, sess, window):
    s = Server(tmp_path, root, request_wait=0.5)
    try:
        eid = s.post("/ask", {"text": "Recap"}).json()["eid"]
        answers.log_event(sess, {"eid": eid, "ts": time.time(), "kind": "ask", "speaker": "You",
                                 "t": 0.0, "at": "00:00:00", "lang": "", "questions": [],
                                 "text": "Recap"})
        time.sleep(1.0)
        (a,) = s.get("/state").json()["answers"]
        assert a["state"] == "thinking"
    finally:
        s.close()


def test_feedback_is_stored_locally(srv, sess):
    log_event(sess)
    assert srv.post("/feedback", {"eid": E1, "good": True}).json() == {"ok": True}
    assert json.loads((sess / api.FEEDBACK_FILE).read_text()) == {E1: True}
    srv.post("/feedback", {"eid": E1, "good": None})
    assert json.loads((sess / api.FEEDBACK_FILE).read_text()) == {}
    assert srv.post("/feedback", {"eid": E1, "good": "meh"}).status_code == 400


# --- settings -------------------------------------------------------------------------------


def test_settings_partial_update_validated_and_saved(srv, sess, ears_home, tmp_path):
    proj = tmp_path / "p"
    proj.mkdir()
    r = srv.post("/settings", {"answer_length": "detailed", "names": ["Qin", " Design  Lab "],
                               "project_folder": str(proj), "mic_local": True, "github": False})
    s = r.json()["settings"]
    assert s["answer_length"] == "detailed" and s["names"] == ["Qin", "Design Lab"]
    assert s["project_folder"] == str(proj) and s["mic_local"] is True and s["github"] is False
    c = config.load()
    assert c.names == ["Qin", "Design Lab"] and c.brief_github is False and c.mic_local is True
    assert (os.getpid(), signal.SIGUSR1) in srv.kills  # the daemon picks up the names now
    before = config.load()
    for bad in ({"answer_length": "long"}, {"names": "Qin"}, {"names": [1]}, {"nope": 1},
                {"project_folder": str(tmp_path / "missing")}, {"mic_local": "yes"},
                {"answer_length": "detailed", "effort": "max"}):
        assert srv.post("/settings", bad).status_code == 400, bad
    assert config.load() == before


def test_names_change_never_signals_an_older_daemon(srv, sess):
    state.update(lambda st: setattr(st, "features", None) or st)
    assert srv.post("/settings", {"names": ["Qin"]}).status_code == 200
    assert srv.kills == []
    r = srv.post("/pause")
    assert r.status_code == 409 and "older ears" in r.json()["error"]


def test_settings_live_answers_off_switches_the_running_recording(srv, sess):
    srv.post("/settings", {"live_answers": "off"})
    assert state.read().live is False and config.load().live_answers == "off"
    srv.post("/settings", {"live_answers": "trigger"})
    assert state.read().live is True


def test_project_folder_null_clears_it(srv, tmp_path):
    srv.post("/settings", {"project_folder": str(tmp_path)})
    assert srv.post("/settings", {"project_folder": None}).json()["settings"]["project_folder"] is None


# --- recording controls through the CLI code -----------------------------------------------


def test_start_stop_pause_resume_live(tmp_path, root, ready):
    spawned, kills = [], []
    deps = make_deps(root, now=time.time, sleep=lambda s: time.sleep(0.01),
                     alive=lambda pid: signal.SIGTERM not in kills,
                     proc_command=ours, kill=lambda pid, sig: kills.append(sig),
                     spawn=lambda cmd, **kw: spawned.append(cmd) or type("P", (), {
                         "pid": os.getpid(), "poll": lambda self: None})())
    s = Server(tmp_path, root, deps=deps)
    try:
        assert s.post("/start", {"mode": "bogus"}).status_code == 400
        r = s.post("/start", {"mode": "meeting", "local": False})
        assert r.json()["ok"] is True and spawned
        assert s.post("/start", {"mode": "both"}).status_code == 409  # already recording
        assert s.post("/pause").json()["ok"] is True and state.read().paused is True
        assert s.post("/resume").json()["ok"] is True and state.read().paused is False
        assert s.post("/live", {"on": False}).json()["ok"] is True and state.read().live is False
        assert s.post("/live", {"on": "no"}).status_code == 400
        sess = state.read().session
        r = s.post("/stop").json()
        assert r == {"ok": True, "transcript": f"{sess}/transcript.md"}
        assert signal.SIGTERM in kills
        assert s.post("/pause").status_code == 409
    finally:
        s.close()


def test_start_that_needs_setup(tmp_path, root, ears_home):
    s = Server(tmp_path, root)
    try:
        r = s.post("/start", {"mode": "both"})
        assert r.status_code == 409 and "/listen setup" in r.json()["error"]
    finally:
        s.close()


# --- lifecycle ------------------------------------------------------------------------------


def test_exits_after_the_app_is_gone_for_a_while(tmp_path, root, ears_home):
    s = Server(tmp_path, root, idle=0.6)
    try:
        ev = Events(s)
        time.sleep(1.0)
        assert not s.api.stopped.is_set()  # a client is connected
        ev.close()
        s.client.close()
        assert s.api.stopped.wait(5)
        assert not (ears_home / api.API_FILE).exists()
    finally:
        s.api.shutdown()


def test_second_instance_refuses(tmp_path, root, ears_home, srv):
    other = api.Api(deps=make_deps(root), runner=FakeRunner(), projects=tmp_path)
    with pytest.raises(api.AlreadyRunning):
        other.start()
    assert json.loads((ears_home / api.API_FILE).read_text())["port"] == srv.info["port"]


def test_cli_has_an_api_command():
    from ears import cli

    args = cli.build_parser().parse_args(["api"])
    assert cli.COMMANDS[args.cmd] is cli.cmd_api


# --- fix round 1: minors ----------------------------------------------------------------------


def test_hub_dropping_the_last_slow_client_restarts_the_idle_clock(monkeypatch):
    # review M4
    monkeypatch.setattr(api, "QUEUE_MAX", 1)
    t = [0.0]
    hub = api.Hub(clock=lambda: t[0])
    hub.add()
    t[0] = 500.0
    hub.publish("status", {})
    hub.publish("status", {})  # the client's queue is full: it is dropped
    assert hub.clients == set()
    assert hub.idle_for() == 0.0


def _raw(srv, data: bytes) -> bytes:
    import socket

    with socket.create_connection(("127.0.0.1", srv.info["port"]), timeout=5) as c:
        c.sendall(data)
        out = b""
        while True:
            chunk = c.recv(65536)
            if not chunk:
                return out  # the server closed the connection
            out += chunk


def test_chunked_bodies_are_refused_and_the_connection_closed(srv):
    # review M5: a chunked body is never taken for an empty one
    auth = srv.headers["Authorization"]
    port = srv.info["port"]
    req = (f"POST /start HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: {auth}\r\n"
           "Transfer-Encoding: chunked\r\nContent-Type: application/json\r\n\r\n"
           '11\r\n{"mode": "mic"}  \r\n0\r\n\r\n').encode()
    out = _raw(srv, req)
    assert out.startswith(b"HTTP/1.1 411") and out.count(b"HTTP/1.1") == 1


def test_errors_before_the_body_is_read_close_the_connection(srv):
    port = srv.info["port"]
    body = b'{"text": "hi"}'
    req = (f"POST /ask HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: {len(body)}\r\n\r\n"
           ).encode() + body
    out = _raw(srv, req)  # returns only once the server closes
    assert out.startswith(b"HTTP/1.1 401") and out.count(b"HTTP/1.1") == 1


def test_concurrent_settings_updates_are_all_kept(srv):
    # review M6
    changes = [{"answer_length": "detailed"}, {"answer_language": "ja"}, {"effort": "deepest"},
               {"past_chats": False}, {"past_meetings": False}, {"github": False},
               {"hide_from_sharing": False}, {"cloud_speech_only": True}, {"mic_local": True}]
    for _ in range(3):
        threads = [threading.Thread(target=lambda b=b: srv.post("/settings", b)) for b in changes]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        s = srv.get("/state").json()["settings"]
        for b in changes:
            (k, v), = b.items()
            assert s[k] == v, k
        srv.post("/settings", {"answer_length": "short", "answer_language": "same",
                               "effort": "balanced", "past_chats": True, "past_meetings": True,
                               "github": True, "hide_from_sharing": True,
                               "cloud_speech_only": False, "mic_local": False})


def test_a_failed_translation_is_tried_again(srv, sess):
    # review M7: one failure (not signed in yet, a timeout) does not lose those lines
    calls = []

    def reply(call):
        calls.append(call)
        if len(calls) == 1:
            raise helpers.HelperError("Claude took too long to reply.")
        return '["I will come tomorrow"]'

    srv.runner.replies["Translate"] = reply
    ev = Events(srv)
    try:
        add_line(sess, "s-1", "कल आऊँगा", lang="hi")
        line = ev.next("line", lambda d: d["id"] == "s-1" and d["tr"])
        assert line["tr"] == "I will come tomorrow"
    finally:
        ev.close()


def test_a_failed_todo_check_is_tried_again(srv, sess):
    calls = []

    def reply(call):
        calls.append(call)
        if len(calls) == 1:
            raise helpers.HelperError("Claude took too long to reply.")
        return json.dumps([{"text": "Review PR #1373", "owner": "You", "due": None,
                            "line_id": "s-1"}])

    srv.runner.replies["NEW commitments"] = reply
    ev = Events(srv)
    try:
        add_line(sess, "s-1", "Can you review #1373?", start=27.0)
        assert ev.next("todo")["text"] == "Review PR #1373"
    finally:
        ev.close()


def _brief(srv, tmp_path, points):
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    srv.post("/settings", {"project_folder": str(proj)})
    srv.runner.replies["Prepare the user"] = json.dumps(
        {"title": "Standup", "points": points, "open_work": []})


def test_a_nudge_is_sent_once_per_point_per_meeting(srv, sess, tmp_path):
    # review M9
    _brief(srv, tmp_path, [{"key": "161", "text": "#161 is blocked on staging access",
                            "source": "GitHub"}])
    ev = Events(srv)
    try:
        srv.post("/brief", {})
        ev.next("brief")
        add_line(sess, "s-1", "Anything else before we wrap up?", start=36.0)
        ev.next("nudge")
        add_line(sess, "s-2", "Anything else?", start=40.0)
        with pytest.raises(AssertionError):
            ev.next("nudge", timeout=0.8)
    finally:
        ev.close()


def test_brief_coverage_starts_fresh_in_the_next_meeting(srv, sess, tmp_path, ears_home):
    _brief(srv, tmp_path, [{"key": "161", "text": "#161 is blocked on staging access",
                            "source": "GitHub"}])
    ev = Events(srv)
    try:
        srv.post("/brief", {})
        ev.next("brief")
        add_line(sess, "m-1", "#161 is still blocked on staging access.", speaker="You")
        ev.next("brief", lambda d: d["points"][0]["covered"])
    finally:
        ev.close()
    nxt = ears_home / "sessions" / "2026-12-16-1800"
    nxt.mkdir(parents=True)
    state.write(state.State(pid=os.getpid(), session=str(nxt), started_at=time.time() + 1,
                            features=["pause"]))
    time.sleep(0.4)
    assert srv.get("/state").json()["brief"]["points"][0]["covered"] is False


def test_a_new_instance_waits_briefly_for_the_old_one_to_let_go(tmp_path, root, ears_home):
    # review M12: started while the previous instance is still shutting down
    import fcntl

    lock = open(ears_home / api.LOCK_FILE, "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    threading.Timer(0.3, lambda: (fcntl.flock(lock, fcntl.LOCK_UN), lock.close())).start()
    other = api.Api(deps=make_deps(root), runner=FakeRunner(), projects=tmp_path)
    try:
        other.start()
        assert json.loads((ears_home / api.API_FILE).read_text())["pid"] == os.getpid()
    finally:
        other.shutdown()
