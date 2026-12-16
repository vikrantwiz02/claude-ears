#!/usr/bin/env python3
"""Mock of the ears local API (contract v1) for developing and testing the app.

Follows the real server where it differs from the written contract: status events only
on changes (not for elapsed), pause markers as lines from speaker "ears", a second
meeting window answering one question again (same line_id), "notes" from /start, a
summary "title", 409 for actions without a recording, no /glossary, and requests with an
Origin header or another Host refused.

Plays a scripted stand-up: transcript lines (pending, then final), questions with
suggested answers (thinking, then done), rewrites, typed asks, to-dos, a brief with
talking points that get covered, a nudge, talk time and a summary after Stop.

    python3 app/dev/mock_api.py --home /tmp/ears-mock --autostart --speed 1

Writes <home>/api.json (mode 0600) like the real server and removes it on exit.
Python standard library only. Binds 127.0.0.1. Nothing is recorded or sent anywhere.
"""

import argparse
import json
import os
import pwd
import queue
import secrets
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_BODY = 64 * 1024


def first_name():
    try:
        gecos = pwd.getpwuid(os.getuid()).pw_gecos
        name = gecos.split(",")[0].split()[0]
        return name if len(name) >= 2 else "Alex"
    except Exception:
        return "Alex"


def build_script(me):
    """The meeting. t = seconds from start."""
    return [
        {"t": 1, "who": "Others-1", "text": "Okay, Leo can't join today. Shall we start?"},
        {"t": 4, "who": "Others-2", "text": "Sure. Epic 08 fixes landed in staging this morning."},
        {"t": 7, "who": "Others-1", "text": f"{me}, is the onboarding issue ready for review?", "q": True,
         "covers": ["onboarding"], "a": {
             "confidence": "high",
             "say": "Not yet. The onboarding flow works; I'm finishing the empty states and will open the PR today.",
             "detail": "Not yet. The onboarding flow and the API calls are done; what's left is the empty states and two copy fixes. I'll open the PR today and ask for a review.",
             "shorter": "Not yet, PR today.",
             "ja": "まだです。オンボーディングは動いていて、空の状態を仕上げています。今日PRを出します。",
             "hi": "Abhi nahi. Onboarding flow chal raha hai, empty states finish kar raha hoon. Aaj PR khol dunga.",
             "sources": [
                 {"kind": "chat", "label": "chat 15 Dec · web-app",
                  "detail": "You wrote: \"onboarding flow done, empty states + copy left, PR tomorrow\"."},
                 {"kind": "github", "label": "GitHub · PR #1368 (draft)",
                  "detail": "Draft PR: onboarding empty states, 3 commits since yesterday."}]}},
        {"t": 15, "who": "Others-3", "text": "I looked at the marketing site. The pages could move into the web app."},
        {"t": 18, "who": "Others-2", "lang": "ja", "text": "マーケティングサイトは一つにまとめたいですか？",
         "tr": "Do we want to merge the marketing site into one?", "q": True, "a": {
             "confidence": "medium",
             "say": "一つにまとめたいです。マーケティングはルートに、アプリは /dashboard に置き、古いtrialのリンクはリダイレクトします。",
             "en": "I'd keep one site: marketing pages at the root, the app under /dashboard, with redirects from the old trial links.",
             "detail": "一つにまとめたいです。マーケティングはルート、アプリは /dashboard、古いtrialリンクはリダイレクトしてSEOを守ります。工数は明日の調査で確認できます。",
             "shorter": "一つにまとめたいです。",
             "hi": "Ek hi site rakhte hain: marketing pages root pe, app /dashboard ke neeche, aur purane trial links redirect.",
             "sources": [
                 {"kind": "meeting", "label": "meeting", "detail": "Others-3 at 00:15: the pages could move into the web app."},
                 {"kind": "chat", "label": "chat 12 Dec · web-app",
                  "detail": "Discussion of moving the app under /dashboard and redirecting trial.* URLs."}]}},
        {"t": 24, "who": "Others-1", "text": "Jun, can you check with the founder?", "fixes": [{"from": "June", "to": "Jun"}]},
        {"t": 27, "who": "Others-1", "text": f"{me}, can you also review #1373 by Friday?", "q": True,
         "todo": {"text": "Review PR #1373", "owner": "You", "due": "Fri"},
         "dup": "Sure, Friday works for #1373 (second window).",
         "resend": "Yes, I can review #1373 by Friday morning.", "a": {
             "confidence": "unsure",
             "say": "Yes, I can review #1373 by Friday.",
             "detail": "Yes, I'll review #1373 by Friday. If it touches the onboarding code I'll look at it first thing tomorrow.",
             "shorter": "Yes, by Friday.",
             "ja": "はい、金曜日までに #1373 をレビューします。",
             "hi": "Haan, Friday tak #1373 review kar dunga.",
             "sources": [{"kind": "none", "label": "nothing found on #1373",
                          "detail": "No chat, repo file or GitHub item mentions #1373, so this only confirms the request. Check your calendar before agreeing."}]}},
        {"t": 31, "who": "Others-2", "text": "I'll ask the founder about one site or two and post in Slack.",
         "todo": {"text": "Ask the founder about one site or two, post in Slack", "owner": "Others-2", "due": "today"}},
        {"t": 36, "who": "Others-1", "text": "Anything else before we wrap up?", "q": True, "nudge": "161", "a": {
             "confidence": "high",
             "say": "One thing: #161 is still blocked on staging access. Who can grant it?",
             "detail": "One thing: #161 is still blocked because E2E needs staging access. Could whoever manages staging add me today? And I'll miss Friday's standup.",
             "shorter": "#161 is still blocked on staging access.",
             "ja": "一つだけ：#161 はステージングのアクセス待ちでブロックされています。誰が付与できますか？",
             "hi": "Ek cheez: #161 abhi bhi staging access pe blocked hai. Kaun access de sakta hai?",
             "sources": [
                 {"kind": "brief", "label": "your brief", "detail": "Talking point not yet raised: #161 blocked on staging access."},
                 {"kind": "github", "label": "GitHub · issue #161", "detail": "Open, labelled blocked, assigned to you."}]}},
        {"t": 42, "who": "You", "text": "#161 is still blocked on staging access, and I'll miss Friday.", "covers": ["161", "friday"]},
        {"t": 46, "who": "Others-1", "text": "Got it, I'll sort the access. Thanks everyone."},
    ]


ASK_REPLIES = {
    "Recap the last 5 minutes": "- Epic 08 fixes are in staging.\n- You're finishing the onboarding empty states; PR today.\n- The marketing site may move into the web app; Others-2 asks the founder.",
    "What did I agree to in this meeting?": None,  # built from to-dos
}


class Mock:
    def __init__(self, home, speed, heartbeat):
        self.home = Path(home)
        self.speed = speed
        self.heartbeat = heartbeat
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.RLock()
        self.clients = []
        self.me = first_name()
        self.script = build_script(self.me)
        self.settings = {
            "live_answers": "questions", "answer_length": "short", "answer_language": "same", "effort": "balanced",
            "project_folder": os.path.expanduser("~/Documents/shop"), "past_chats": True, "past_meetings": True,
            "github": True, "names": ["Jun", "E2E", "Web App"], "hide_from_sharing": True,
            "cloud_speech_only": True, "mic_local": False,
        }
        self.feedback = {}
        self.seq = 0
        self.last_client_gone = time.time()
        self.reset_session()
        self.recording = False

    # ---- session ----------------------------------------------------------------------
    def reset_session(self):
        self.recording = False
        self.paused = False
        self.elapsed_base = 0.0
        self.run_started = None
        self.mode = None
        self.local = False
        self.session = None
        self.idx = 0
        self.lines = []
        self.answers = {}
        self.order = []
        self.todos = []
        self.talk = {}
        self.summary = None
        self.live = self.settings["live_answers"] != "off"
        self.pending = []  # (due elapsed, fn)
        self.wall0 = time.monotonic()
        self.paused_wall = None
        self.brief = self.make_brief(covered=set())
        self.nudged = False

    def make_brief(self, covered):
        return {"title": "Daily standup · 16:30–16:45 · 3 people", "built_at": time.time(),
                "points": [
                    {"key": "onboarding", "text": "Onboarding: flow done, empty states left", "source": "chat 15 Dec",
                     "covered": "onboarding" in covered},
                    {"key": "161", "text": "#161 is blocked on staging access", "source": "GitHub",
                     "covered": "161" in covered},
                    {"key": "friday", "text": "You'll miss Friday's meeting", "source": "calendar",
                     "covered": "friday" in covered}],
                "open_work": [
                    {"text": "PR #1368 onboarding empty states, draft", "source": "GitHub"},
                    {"text": "Issue #161 Staging access for E2E, blocked", "source": "GitHub"},
                    {"text": "3 commits since yesterday on web-app", "source": "git"}]}

    def elapsed(self):
        if self.recording and not self.paused and self.run_started is not None:
            return self.elapsed_base + (time.monotonic() - self.run_started) * self.speed
        return self.elapsed_base

    def status(self):
        eng = "whisper" if self.local else "elevenlabs"
        return {"recording": self.recording, "paused": self.paused, "elapsed": round(self.elapsed(), 2),
                "session": self.session, "mode": self.mode, "local_only": self.local,
                "engines": {"mic": eng if self.mode in ("both", "mic") else None,
                            "meeting": eng if self.mode in ("both", "meeting") else None},
                "live_answers": self.live,
                "meeting_window": {"connected": True, "folder": self.settings["project_folder"]},
                "free_minutes": None if self.local else {"used": 87.0, "limit": 150.0},
                "hide_from_sharing": self.settings["hide_from_sharing"], "warnings": []}

    def snapshot(self):
        return {"ok": True, "status": self.status(), "lines": self.lines[-200:],
                "answers": [self.answers[e] for e in self.order], "todos": self.todos,
                "brief": self.brief, "talk": self.talk, "settings": self.settings}

    def session_dir(self):
        d = self.home / "sessions" / (self.session or "none")
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---- events -----------------------------------------------------------------------
    def emit(self, event, data):
        payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()
        with self.lock:
            for q in list(self.clients):
                q.put(payload)

    def drop_clients(self):
        with self.lock:
            for q in list(self.clients):
                q.put(None)

    def next_id(self, prefix):
        self.seq += 1
        return f"{prefix}{self.seq}"

    def later(self, delay, fn):
        """Runs fn after `delay` seconds of meeting time (paused time does not count)."""
        self.pending.append((self.elapsed() + delay, fn))

    # ---- the clock --------------------------------------------------------------------
    def tick(self):
        with self.lock:
            if not self.recording or self.paused:
                return
            now = self.elapsed()
            due = [p for p in self.pending if p[0] <= now]
            self.pending = [p for p in self.pending if p[0] > now]
            for _, fn in due:
                fn()
            while self.idx < len(self.script) and self.script[self.idx]["t"] <= now:
                self.play(self.script[self.idx])
                self.idx += 1

    def play(self, s):
        lid = self.next_id("l")
        text = s["text"]
        line = {"id": lid, "t": float(s["t"]), "speaker": s["who"], "lang": s.get("lang", "en"),
                "text": text[: max(1, len(text) // 2)] + "…", "tr": None, "question": False,
                "fixes": [], "status": "pending"}
        self.lines.append(line)
        self.emit("line", line)

        def finalize():
            line.update({"text": text, "tr": s.get("tr"), "question": bool(s.get("q")),
                         "fixes": s.get("fixes", []), "status": "final"})
            self.emit("line", line)
            self.talk[s["who"]] = round(self.talk.get(s["who"], 0) + len(text) / 15.0, 1)
            self.emit("talk", self.talk)
            if s.get("covers"):
                for p in self.brief["points"]:
                    if p["key"] in s["covers"]:
                        p["covered"] = True
                self.emit("brief", self.brief)
            if s.get("todo"):
                todo = dict(s["todo"], id=self.next_id("td"), t=float(s["t"]), done=False)
                self.todos.append(todo)
                self.emit("todo", todo)
            if s.get("nudge"):
                key = s["nudge"]
                if not any(p["key"] == key and p["covered"] for p in self.brief["points"]):
                    self.emit("nudge", {"text": "Before it ends: you haven't mentioned the #161 blocker from your brief.",
                                        "key": key})
            if s.get("a") and self.live and s["who"] != "You":
                self.answer_question(line, s["a"], resend=s.get("resend"))
                if s.get("dup"):  # a second meeting window answers the same question, later
                    self.answer_question(line, dict(s["a"], say=s["dup"]), delay=4.0)

        self.later(0.8, finalize)

    def answer_question(self, line, a, delay=2.5, resend=None):
        eid = self.next_id("e")
        ans = {"eid": eid, "line_id": line["id"], "t": line["t"], "speaker": line["speaker"],
               "question": line["text"], "question_tr": line.get("tr"), "kind": "question", "state": "thinking",
               "say": "", "confidence": "unsure", "sources": [], "variant_of": None, "want": None, "_a": a}
        self.put_answer(ans)

        def done():
            ans.update({"state": "done", "say": a["say"], "confidence": a["confidence"], "sources": a["sources"]})
            self.put_answer(ans)
            if resend:  # contract v1.1: the same eid re-sent as done replaces the earlier content
                def again():
                    ans.update({"say": resend})
                    self.put_answer(ans)
                self.later(3.0, again)
        self.later(delay, done)

    def put_answer(self, ans):
        if ans["eid"] not in self.answers:
            self.order.append(ans["eid"])
        self.answers[ans["eid"]] = ans
        self.emit("answer", {k: v for k, v in ans.items() if not k.startswith("_")})

    def public_answers(self):
        return [{k: v for k, v in self.answers[e].items() if not k.startswith("_")} for e in self.order]

    # ---- actions ----------------------------------------------------------------------
    def start(self, mode, local):
        if self.recording:
            raise ApiError(409, "A recording is already running.")
        self.reset_session()
        self.recording = True
        self.mode = mode
        self.local = local
        self.session = time.strftime("%Y-%m-%d_%H%M%S")
        self.run_started = time.monotonic()
        self.wall0 = time.monotonic()
        self.emit("status", self.status())
        self.emit("brief", self.brief)
        return [] if local else ["You are recording other people: get their consent. Their voices go to ElevenLabs."]

    def stop(self):
        if not self.recording:
            raise ApiError(409, "No recording is running.")
        self.elapsed_base = self.elapsed()
        self.recording = False
        self.paused = False
        path = self.session_dir() / "transcript.md"
        path.write_text("".join(f"[{fmt(l['t'])}] {l['speaker']}: {l['text']}\n" for l in self.lines))
        self.emit("status", self.status())
        return str(path)

    def build_summary(self):
        path = self.session_dir() / "summary.md"
        s = {"title": "Daily standup", "decided": ["Epic 08 is in staging; Epic 09 starts after the merge",
                         "Marketing pages move under the web app if the founder agrees"],
             "open_questions": ["One site or two? Others-2 asks the founder today"],
             "todos": self.todos,
             "follow_up": {"to": "Others-2", "text": "Hi, quick follow-up from standup: once you hear from the founder about one site or two, could you post it in #product? D1 is waiting on it. Thanks!"},
             "markdown_path": str(path)}
        md = "# Daily standup, summary\n\n## Decided\n" + "".join(f"- {d}\n" for d in s["decided"])
        md += "\n## Open questions\n" + "".join(f"- {d}\n" for d in s["open_questions"])
        md += "\n## To-dos\n" + "".join(f"- {t['text']} ({t['owner']})\n" for t in s["todos"])
        path.write_text(md)
        return s

    def ask(self, text):
        eid = self.next_id("e")
        ans = {"eid": eid, "line_id": None, "t": self.elapsed(), "speaker": "You", "question": text,
               "question_tr": None, "kind": "ask", "state": "thinking", "say": "", "confidence": "unsure",
               "sources": [], "variant_of": None, "want": None}
        self.put_answer(ans)
        if text == "What did I agree to in this meeting?":
            mine = [t for t in self.todos if t["owner"] == "You"]
            say = "\n".join(f"- {t['text']}, due {t['due']}" for t in mine) or "Nothing yet in this meeting."
            say += "\n- Open the onboarding PR today (you said it at 00:07)" if mine else ""
        elif text.startswith("What does ") and text.endswith(" mean here?"):
            term = text[len("What does "):-len(" mean here?")]
            say = f"{term}: end-to-end tests, the suite that runs against staging. That's why #161 needs staging access."
        else:
            say = ASK_REPLIES.get(text) or f"From the meeting so far: nobody has discussed “{text}” yet."
        src = [{"kind": "meeting", "label": "meeting", "detail": "The transcript of this meeting so far."}]

        def done():
            if "(drop)" in text:  # contract v1.1: a dropped ask arrives as failed with a plain reason
                ans.update({"state": "failed", "say": "The meeting window was busy, so this question was dropped. Ask again in a moment."})
            elif "(retry)" in text and ans["state"] == "thinking" and not ans.get("_dropped"):
                # contract v1.1: dropped first, then another meeting window picks it up
                # (failed -> thinking -> done on the same eid)
                ans.update({"state": "failed", "say": "Not sent: the meeting window did not pick it up.", "_dropped": True})
                self.put_answer(ans)

                def picked_up():
                    ans.update({"state": "thinking", "say": ""})
                    self.put_answer(ans)
                    threading.Timer(0.4, lambda: self.locked(done)).start()
                threading.Timer(0.4, lambda: self.locked(picked_up)).start()
                return
            else:
                ans.update({"state": "done", "say": say, "confidence": "high", "sources": src})
            self.put_answer(ans)
        threading.Timer(1.0 / max(self.speed, 0.1) + 0.3, lambda: self.locked(done)).start()
        return eid

    def variant(self, eid, want):
        orig = self.answers.get(eid)
        if not orig:
            raise ApiError(404, "That answer is not in this meeting.")
        a = orig.get("_a", {})
        # Only scripted answers have rewrites; others are dropped like the real channel does.
        text = a.get(want) or (a.get("say") if want == "en" else None)
        new = self.next_id("e")
        ans = {"eid": new, "line_id": orig["line_id"], "t": orig["t"], "speaker": orig["speaker"],
               "question": orig["question"], "question_tr": orig.get("question_tr"), "kind": "variant",
               "state": "thinking", "say": "", "confidence": orig["confidence"], "sources": orig["sources"],
               "variant_of": eid, "want": want}
        self.put_answer(ans)

        def done():
            if text:
                ans.update({"state": "done", "say": text})
            else:  # contract v1.1: a dropped rewrite arrives as failed with a plain reason
                ans.update({"state": "failed", "say": "The meeting window did not take the rewrite in time. Try again."})
            self.put_answer(ans)
        threading.Timer(0.9, lambda: self.locked(done)).start()
        return new

    def locked(self, fn):
        with self.lock:
            fn()


class ApiError(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code
        self.text = text


def fmt(t):
    t = int(t)
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


ENUMS = {"live_answers": ("questions", "trigger", "off"), "answer_length": ("short", "detailed"),
         "answer_language": ("same", "en", "ja", "hi"), "effort": ("fastest", "balanced", "deepest")}
BOOLS = ("past_chats", "past_meetings", "github", "hide_from_sharing", "cloud_speech_only", "mic_local")


def validate_settings(body):
    out = {}
    for k, v in body.items():
        if k in ENUMS:
            if v not in ENUMS[k]:
                raise ApiError(400, f"{k} must be one of: {', '.join(ENUMS[k])}.")
        elif k in BOOLS:
            if not isinstance(v, bool):
                raise ApiError(400, f"{k} must be true or false.")
        elif k == "project_folder":
            if v is not None and not isinstance(v, str):
                raise ApiError(400, "project_folder must be a folder path.")
        elif k == "names":
            if not isinstance(v, list) or not all(isinstance(n, str) and 0 < len(n) <= 60 for n in v) or len(v) > 200:
                raise ApiError(400, "names must be a list of short words.")
        else:
            raise ApiError(400, f"Unknown setting: {k}.")
        out[k] = v
    return out


def make_handler(m):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def reply(self, code, obj):
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def authed(self):
            port = self.server.server_address[1]
            if self.headers.get("Origin") is not None:
                self.reply(403, {"ok": False, "error": "Requests from web pages are not allowed."})
                return False
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                self.reply(403, {"ok": False, "error": "Wrong Host header."})
                return False
            if self.headers.get("Authorization") != f"Bearer {m.token}":
                self.reply(401, {"ok": False, "error": "Missing or wrong token."})
                return False
            return True

        def do_GET(self):
            if not self.authed():
                return
            if self.path == "/state":
                with m.lock:
                    snap = m.snapshot()
                    snap["answers"] = m.public_answers()
                self.reply(200, snap)
            elif self.path == "/events":
                self.events()
            else:
                self.reply(404, {"ok": False, "error": "No such endpoint."})

        def events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            q = queue.Queue()
            with m.lock:
                m.clients.append(q)
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        item = q.get(timeout=m.heartbeat)
                    except queue.Empty:
                        item = b": heartbeat\n\n"
                    if item is None:
                        break
                    self.wfile.write(item)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with m.lock:
                    if q in m.clients:
                        m.clients.remove(q)
                    if not m.clients:
                        m.last_client_gone = time.time()

        def do_POST(self):
            if not self.authed():
                return
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                self.reply(413, {"ok": False, "error": "Request too large."})
                return
            raw = self.rfile.read(n) if n else b"{}"
            try:
                body = json.loads(raw or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                self.reply(400, {"ok": False, "error": "The request was not valid JSON."})
                return
            try:
                with m.lock:
                    out = self.route(body)
                self.reply(200, dict({"ok": True}, **out))
            except ApiError as e:
                self.reply(e.code, {"ok": False, "error": e.text})

        def route(self, b):
            p = self.path
            if p == "/start":
                mode = b.get("mode", "both")
                if mode not in ("both", "mic", "meeting"):
                    raise ApiError(400, "mode must be both, mic or meeting.")
                return {"notes": m.start(mode, bool(b.get("local", False)))}
            if p == "/stop":
                return {"transcript": m.stop()}
            if p == "/pause":
                if not m.recording:
                    raise ApiError(409, "No recording is running.")
                if not m.paused:
                    m.elapsed_base = m.elapsed()
                    m.paused = True
                    m.paused_wall = time.monotonic() - m.wall0
                    m.emit("status", m.status())
                return {}
            if p == "/resume":
                if not m.recording:
                    raise ApiError(409, "No recording is running.")
                if m.paused:
                    m.paused = False
                    m.run_started = time.monotonic()
                    now = time.monotonic() - m.wall0
                    marker = {"id": m.next_id("l"), "t": round(m.elapsed(), 2), "speaker": "ears", "lang": "en",
                              "text": f"— paused {fmt(m.paused_wall or now)}–{fmt(now)} —", "tr": None,
                              "question": False, "fixes": [], "status": "final"}
                    m.lines.append(marker)
                    m.emit("line", marker)
                    m.emit("status", m.status())
                return {}
            if p == "/live":
                if not m.recording:
                    raise ApiError(409, "No recording is running.")
                if not isinstance(b.get("on"), bool):
                    raise ApiError(400, "on must be true or false.")
                m.live = b["on"]
                m.emit("status", m.status())
                return {}
            if p == "/ask":
                text = b.get("text")
                if not isinstance(text, str) or not text.strip() or len(text) > 500:
                    raise ApiError(400, "Type a question of up to 500 characters.")
                if not m.recording:
                    raise ApiError(409, "No recording is running.")
                return {"eid": m.ask(text.strip())}
            if p == "/variant":
                if b.get("want") not in ("detail", "shorter", "ja", "hi", "en") or not isinstance(b.get("eid"), str):
                    raise ApiError(400, "want must be detail, shorter, ja, hi or en.")
                return {"eid": m.variant(b["eid"], b["want"])}
            if p == "/feedback":
                if not isinstance(b.get("eid"), str) or b.get("good") not in (True, False, None):
                    raise ApiError(400, "good must be true, false or null.")
                m.feedback[b["eid"]] = b.get("good")
                return {}
            if p == "/brief":
                covered = {pt["key"] for pt in m.brief["points"] if pt["covered"]}
                title = b.get("title")
                if title is not None and (not isinstance(title, str) or len(title) > 200):
                    raise ApiError(400, "title must be a short text.")

                def rebuilt():
                    with m.lock:
                        m.brief = m.make_brief(covered)
                        if title:
                            m.brief["title"] = title
                        m.emit("brief", m.brief)
                threading.Timer(1.5, rebuilt).start()
                return {}
            if p == "/todo":
                for t in m.todos:
                    if t["id"] == b.get("id"):
                        if not isinstance(b.get("done"), bool):
                            raise ApiError(400, "done must be true or false.")
                        t["done"] = b["done"]
                        m.emit("todo", t)
                        return {}
                raise ApiError(404, "That to-do is not in this meeting.")
            if p == "/settings":
                m.settings.update(validate_settings(b))
                if "hide_from_sharing" in b:
                    m.emit("status", m.status())
                return {"settings": m.settings}
            if p == "/summary":
                if m.recording:
                    raise ApiError(409, "Stop the recording first.")
                if m.session is None:
                    return {"summary": None}
                if m.summary is not None:
                    return {"summary": m.summary}

                def built():
                    with m.lock:
                        m.summary = m.build_summary()
                        m.emit("summary", m.summary)
                threading.Timer(1.2, built).start()
                return {"summary": None}
            if p == "/_dev/drop":
                m.drop_clients()
                return {}
            raise ApiError(404, "No such endpoint.")

    return H


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--home", default=os.environ.get("EARS_HOME", "/tmp/ears-mock"))
    ap.add_argument("--speed", type=float, default=1.0, help="meeting time multiplier")
    ap.add_argument("--autostart", action="store_true", help="start a recording right away")
    ap.add_argument("--heartbeat", type=float, default=15.0)
    ap.add_argument("--idle-exit", type=float, default=0, help="exit N s after the last event client leaves (0: never)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--visible", action="store_true",
                    help="start with hide_from_sharing off, so the panel shows in screenshots")
    args = ap.parse_args()

    home = Path(args.home)
    home.mkdir(parents=True, exist_ok=True)
    m = Mock(home, args.speed, args.heartbeat)
    if args.visible:
        m.settings["hide_from_sharing"] = False
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(m))
    srv.daemon_threads = True
    api = home / "api.json"
    tmp = home / "api.json.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"port": srv.server_address[1], "token": m.token, "pid": os.getpid(), "version": "0.4.0"}, f)
    os.replace(tmp, api)

    def cleanup(*_):
        try:
            if json.loads(api.read_text()).get("pid") == os.getpid():
                api.unlink()
        except Exception:
            pass
        os._exit(0)

    signal.signal(signal.SIGTERM, cleanup)
    signal.signal(signal.SIGINT, cleanup)
    if args.autostart:
        with m.lock:
            m.start("both", False)

    def clock():
        while True:
            time.sleep(0.1)
            m.tick()
            if args.idle_exit and not m.clients and time.time() - m.last_client_gone > args.idle_exit:
                cleanup()

    threading.Thread(target=clock, daemon=True).start()
    print(f"mock ears api on 127.0.0.1:{srv.server_address[1]} (home {home})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
