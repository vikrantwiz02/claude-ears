"""Local HTTP + SSE API for the ears app (`ears api`); contract v1 in the app design.

Started by the app; binds 127.0.0.1 on a free port and writes `<home>/api.json`
(0600: port, token, pid, version). Every request needs `Authorization: Bearer
<token>`; a request with an Origin header (a browser) or a foreign Host header is
refused, bodies are JSON objects of at most 64 KB, and no shell is ever built from
input. It exits once no SSE client has been connected for `idle` seconds.

One tracker thread follows the current recording (state.json): new live.jsonl lines,
channel events and the meeting window's answers (ears.answers.Tailer), the brief's
coverage and nudges, talk time, and the status; it pushes each change to SSE clients.
Helper jobs (ears.helpers: translations every few seconds, to-dos every minute, the
summary when the recording stops, the brief on request) run on a small pool; a
failure becomes an `error` event. Recording controls reuse the CLI code (ears.cli).
"""

import argparse
import fcntl
import hmac
import json
import logging
import os
import queue
import secrets
import signal
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ears import (answers, chats, cli, config, events, helpers, names, paths, questions,
                  requests, state)

API_FILE = "api.json"
LOCK_FILE = "api.lock"
LOG_FILE = "api.log"
VERSION = "0.4.0"  # API contract version, sent in api.json
BODY_MAX = 64 * 1024
LINES_MAX = 200
NAMES_MAX = 100
TRANSLATIONS_FILE = "translations.json"
TODOS_FILE = "todos.json"
FEEDBACK_FILE = "feedback.json"
BRIEF_FILE = "brief.json"
ERROR_REPEAT = 60.0  # s before the same error text is sent again
REQUEST_WAIT = 20.0  # s an ask/variant may wait for the meeting window before it has failed
MISSING_SAY = "No answer came back from the meeting window."
QUEUE_MAX = 2000  # events held for a slow SSE client before it is dropped
RETRY_AFTER = 30.0  # s before a failed translation / to-do check is tried again
LOCK_WAIT = 3.0  # s a new instance waits for one that is still shutting down
SOCKET_TIMEOUT = 30.0  # s a client may stall a request
_settings_lock = threading.Lock()  # /settings is load -> apply -> save
WANTS = requests.WANTS
SETTINGS_KEYS = ("live_answers", "answer_length", "answer_language", "effort", "project_folder",
                 "past_chats", "past_meetings", "github", "names", "hide_from_sharing",
                 "cloud_speech_only", "mic_local")
_BOOL_SETTINGS = {"past_chats": "past_chats", "past_meetings": "past_meetings",
                  "github": "brief_github", "hide_from_sharing": "hide_from_sharing",
                  "cloud_speech_only": "cloud_speech_only", "mic_local": "mic_local"}

log = logging.getLogger("ears.api")


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class AlreadyRunning(Exception):
    pass


def _atomic_json(path: Path, data, mode: int = 0o600) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# --- SSE fan-out ----------------------------------------------------------------------------


class Hub:
    def __init__(self, clock=time.monotonic):
        self.lock = threading.Lock()
        self.clients: set[queue.Queue] = set()
        self.clock = clock
        self.idle_since = clock()

    def add(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(QUEUE_MAX)
        with self.lock:
            self.clients.add(q)
        return q

    def remove(self, q: queue.Queue) -> None:
        with self.lock:
            self.clients.discard(q)
            if not self.clients:
                self.idle_since = self.clock()

    def publish(self, name: str, data) -> None:
        frame = f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()
        with self.lock:
            for q in list(self.clients):
                try:
                    q.put_nowait(frame)
                except queue.Full:
                    self.clients.discard(q)  # too slow: its stream ends, the app reconnects
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    q.put_nowait(None)
            if not self.clients:
                self.idle_since = self.clock()

    def idle_for(self) -> float:
        with self.lock:
            return 0.0 if self.clients else self.clock() - self.idle_since


# --- the tracker ------------------------------------------------------------------------------


class Tracker:
    """Follows the current recording and turns what changes into events."""

    def __init__(self, api: "Api"):
        self.api = api
        self.lock = threading.RLock()
        self.session: Path | None = None
        self.was_recording = False
        self.status: dict | None = None
        self.cfg = config.Config()
        self.cfg_at = -1e9
        self.minutes: dict | None = None
        self.minutes_at = -1e9
        self.brief = self._load_brief()
        self.errors: dict[str, float] = {}
        self.busy: set[str] = set()
        self.issued: dict[str, dict] = {}  # eid -> request row and when this API wrote it
        self._reset(None)

    # --- session state --------------------------------------------------------------------

    def _reset(self, session: Path | None) -> None:
        self.session = session
        self.offset, self.buf = 0, b""
        self.lines: dict[str, events.Line] = {}
        self.tr: dict[str, dict] = {}
        self.tr_tried: dict[str, str] = {}
        self.todos: list[dict] = []
        self.todo_seen: set[str] = set()
        self.judged: dict[str, str] = {}  # line id -> text already checked for brief/nudge
        self.nudged: set[str] = set()  # brief point keys already nudged in this meeting
        self.published: dict[str, str] = {}  # eid -> answer state sent
        self.tailer = None
        self.talk: dict = {}
        self.summary_started = False
        self.feedback: dict = {}
        self.next_translate = self.next_todo = self.next_talk = 0.0
        if session is None:
            return
        tr = _read_json(session / TRANSLATIONS_FILE, {})
        self.tr = {k: v for k, v in tr.items() if isinstance(v, dict)} if isinstance(tr, dict) else {}
        self.tr_tried = {k: v.get("src", "") for k, v in self.tr.items()}
        todos = _read_json(session / TODOS_FILE, [])
        self.todos = [t for t in todos if isinstance(t, dict) and isinstance(t.get("id"), str)] \
            if isinstance(todos, list) else []
        fb = _read_json(session / FEEDBACK_FILE, {})
        self.feedback = fb if isinstance(fb, dict) else {}
        self.tailer = answers.Tailer(session, self.api.projects, clock=time.time)
        self.summary_started = helpers.read_summary(session) is not None

    def config(self) -> config.Config:
        now = time.monotonic()
        if now - self.cfg_at > 1.0:
            self.cfg = config.load()
            self.cfg_at = now
        return self.cfg

    def recording(self, s: state.State | None) -> bool:
        return s is not None and s.stopped_at is None and self.api.deps.alive(s.pid)

    # --- polling --------------------------------------------------------------------------

    def poll(self) -> None:
        now = time.monotonic()
        with self.lock:
            s = state.read()
            sess = Path(s.session) if s is not None else None
            if sess != self.session:
                self._reset(sess)
                self.was_recording = False
                self._fresh_brief(s)
            for line in self._read_lines():
                self.api.hub.publish("line", self.line_obj(line))
                self._judge(line)
            self._unclaimed(now)
            self._answers()
            rec = self.recording(s)
            st = self.status_obj(s)
            if self.status is None or _sans_clock(st) != _sans_clock(self.status):
                self.api.hub.publish("status", st)  # not for the clock alone: the app counts
            self.status = st
            if now >= self.next_talk:
                self.next_talk = now + self.api.talk_every
                talk = self.talk_obj()
                if talk != self.talk:
                    self.talk = talk
                    self.api.hub.publish("talk", talk)
            if self.was_recording and not rec and self.session is not None:
                self.start_summary()
            self.was_recording = rec
            if now >= self.next_translate:
                self.next_translate = now + self.api.translate_every
                self._start_translations()
            if now >= self.next_todo:
                self.next_todo = now + self.api.todo_every
                self._start_todos()

    def _read_lines(self) -> list[events.Line]:
        if self.session is None:
            return []
        path = self.session / events.LIVE_FILE
        try:
            with open(path, "rb") as f:
                if os.fstat(f.fileno()).st_size < self.offset:
                    self.offset, self.buf, self.lines = 0, b"", {}
                f.seek(self.offset)
                data = f.read(4 * 1024 * 1024)
        except OSError:
            return []
        self.offset += len(data)
        rows = (self.buf + data).split(b"\n")
        self.buf = rows.pop()
        changed: dict[str, events.Line] = {}
        for row in rows:
            line = events.parse_row(row.decode("utf-8", "replace"))
            if line is None:
                continue
            cur = self.lines.get(line.id)
            if cur is None or line.rev >= cur.rev:
                self.lines[line.id] = line
                changed[line.id] = line
        return sorted(changed.values(), key=lambda l: (l.start, l.id))

    def _judge(self, line: events.Line) -> None:
        """Brief coverage for your lines, a nudge on "anything else?" from others."""
        if line.status == "pending" or not line.text.strip() or self.judged.get(line.id) == line.text:
            return
        self.judged[line.id] = line.text
        brief = self.brief
        if not brief:
            return
        open_points = [p for p in brief["points"] if not p.get("covered")]
        if line.speaker == "You":
            hit = False
            for p in open_points:
                if helpers.covers(p["text"], line.text):
                    p["covered"] = hit = True
            if hit:
                self._save_brief()
                self.api.hub.publish("brief", brief)
        elif line.speaker.startswith("Others") and open_points and helpers.wrap_up(line.text):
            p = next((p for p in open_points if p["key"] not in self.nudged), None)
            if p is not None:  # each point once per meeting
                self.nudged.add(p["key"])
                self.api.hub.publish("nudge", {"text": p["text"], "key": p["key"]})

    def _fresh_brief(self, s: state.State | None) -> None:
        """A brief built before this meeting started: its coverage starts over."""
        b = self.brief
        if not b or s is None or not any(p.get("covered") for p in b["points"]):
            return
        built = b.get("built_at") if isinstance(b.get("built_at"), (int, float)) else 0.0
        if built >= s.started_at:
            return
        for p in b["points"]:
            p["covered"] = False
        self._save_brief()
        self.api.hub.publish("brief", b)

    def issue(self, row: dict, session: Path) -> None:
        """An ask/variant this API wrote: if no meeting window takes it up within
        REQUEST_WAIT s, it is logged as dropped (and so reaches the app as failed)."""
        with self.lock:
            self.issued[row["eid"]] = {"row": row, "session": Path(session),
                                       "at": time.monotonic()}

    def _unclaimed(self, now: float) -> None:
        for eid, info in list(self.issued.items()):
            sess = info["session"]
            if self.tailer is not None and sess == self.session and eid in self.tailer.events:
                del self.issued[eid]
                continue
            if now - info["at"] < self.api.request_wait:
                continue
            del self.issued[eid]
            if sess != self.session:
                continue
            if any(e["eid"] == eid for e in answers.read_events(sess)):
                continue
            orig = None
            if info["row"].get("kind") == "variant":
                orig = next((e for e in answers.read_events(sess)
                             if e["eid"] == info["row"].get("of") and not e.get("dropped")), None)
            try:
                answers.log_event(sess, requests.drop_record(info["row"], requests.DROP_UNCLAIMED,
                                                             time.time(), orig))
            except OSError:
                log.exception("could not note an unclaimed request")

    def _answers(self) -> None:
        if self.tailer is None:
            return
        try:
            rows = self.tailer.poll()
        except Exception:
            log.exception("answer capture failed")
            rows = []
        saved = self.tailer.saved
        for eid, ev in self.tailer.events.items():
            obj = self.answer_obj(ev, saved.get(eid))
            if self.published.get(eid) != obj["state"] or any(r["eid"] == eid for r in rows):
                self.published[eid] = obj["state"]
                self.api.hub.publish("answer", obj)

    # --- objects (contract v1) ------------------------------------------------------------

    def line_obj(self, l: events.Line) -> dict:
        tr = self.tr.get(l.id)
        tr = tr.get("tr") if isinstance(tr, dict) and tr.get("src") == l.text else None
        return {"id": l.id, "t": l.start, "speaker": l.speaker, "lang": l.lang, "text": l.text,
                "tr": tr, "question": questions.classify(l, self.config().wake_words) == "question",
                "fixes": list(l.fixes or []), "status": "pending" if l.status == "pending" else "final"}

    def answer_obj(self, ev: dict, saved: dict | None) -> dict:
        qs = [q for q in ev.get("questions") or [] if isinstance(q, dict)]
        line_id = qs[-1].get("id") if qs else None
        question = " ".join(str(q.get("text", "")) for q in qs).strip() or str(ev.get("text") or "")
        tr = None
        if line_id:
            t = self.tr.get(line_id)
            tr = t.get("tr") if isinstance(t, dict) else None
        status = saved.get("status") if saved else None
        if status == answers.DROPPED and not ev.get("dropped"):
            saved = status = None  # another meeting window did send it
        say = str(saved.get("say") or "") if saved else ""
        if saved is None:
            st = "thinking"
        elif status in ("missing", answers.DROPPED):
            st = "failed"
            say = say or MISSING_SAY
        elif saved.get("skip"):
            st = "skipped"
        else:
            st = "done"
        conf = saved.get("confidence") if saved else None
        return {
            "eid": ev["eid"], "line_id": line_id,
            "t": float(ev["t"]) if isinstance(ev.get("t"), (int, float)) else 0.0,
            "speaker": str(ev.get("speaker") or ""), "question": question, "question_tr": tr,
            "kind": ev.get("kind") if ev.get("kind") in ("question", "wake", "ask", "variant") else "question",
            "state": st, "say": say,
            "confidence": conf if conf in answers.CONFIDENCE else "unsure",
            "sources": list(saved.get("sources") or []) if saved else [],
            "variant_of": ev.get("variant_of"), "want": ev.get("want") if ev.get("want") in WANTS else None,
        }

    def status_obj(self, s: state.State | None) -> dict:
        cfg = self.config()
        rec = self.recording(s)
        st = cli._read_status(s.session) if s is not None else {}
        srcs = st.get("sources") if isinstance(st.get("sources"), dict) else {}

        def engine(name):
            info = srcs.get(name)
            return info.get("engine") if isinstance(info, dict) and isinstance(info.get("engine"), str) else None

        warnings = [str(w) for w in st.get("warnings") or [] if isinstance(w, str)] if s else []
        err = (s.error if s else None) or (st.get("error") if isinstance(st.get("error"), str) else None)
        if err and err not in warnings:
            warnings.append(err)
        ch = cli._channel(self.api.deps)
        now = self.api.deps.now()
        if s is None:
            elapsed = 0.0
        else:
            elapsed = max(0.0, (now if rec else (s.stopped_at or now)) - s.started_at)
        return {
            "recording": rec,
            "paused": bool(s.paused) if rec else False,
            "elapsed": round(elapsed, 1),
            "session": s.session if s else None,
            "mode": s.mode if s and s.mode in cli.SOURCES else None,
            "local_only": bool(s.local_only) if s else False,
            "engines": {"mic": engine("mic"), "meeting": engine("system")},
            "live_answers": bool(s.live) if rec else cfg.live_answers != "off",
            "meeting_window": {"connected": ch is not None, "folder": cli._folder(ch) if ch else None},
            "free_minutes": self.free_minutes(cfg),
            "hide_from_sharing": cfg.hide_from_sharing,
            "warnings": warnings,
        }

    def free_minutes(self, cfg) -> dict | None:
        now = time.monotonic()
        if now - self.minutes_at < 5.0:
            return self.minutes
        self.minutes_at = now
        self.minutes = None
        try:
            from ears import credit, setup

            ledger = credit.Ledger(clock=self.api.deps.now)
            for p in cfg.providers:
                limit = ledger.trial_minutes(p) if p in setup.CLOUD_PROVIDERS else None
                if limit:
                    self.minutes = {"used": round(ledger.used_minutes(p), 1), "limit": float(limit)}
                    break
        except Exception:
            log.exception("could not read the free minutes")
        return self.minutes

    def talk_obj(self) -> dict:
        return helpers.talk_time(self.helper_lines())

    def helper_lines(self) -> list[dict]:
        return [{"id": l.id, "t": l.start, "end": l.end, "speaker": l.speaker, "lang": l.lang,
                 "text": l.text}
                for l in sorted(self.lines.values(), key=lambda l: (l.start, l.id))
                if l.status != "pending" and l.text.strip()]

    def snapshot(self) -> dict:
        with self.lock:
            s = state.read()
            lines = sorted(self.lines.values(), key=lambda l: (l.start, l.id))[-LINES_MAX:]
            evs = self.tailer.events if self.tailer else {}
            saved = self.tailer.saved if self.tailer else {}
            return {"ok": True, "status": self.status_obj(s),
                    "lines": [self.line_obj(l) for l in lines],
                    "answers": [self.answer_obj(e, saved.get(k)) for k, e in evs.items()],
                    "todos": [dict(t) for t in self.todos],
                    "brief": self.brief, "talk": self.talk_obj(),
                    "settings": settings_obj(self.config())}

    # --- errors ---------------------------------------------------------------------------

    def error(self, text: str) -> None:
        now = time.monotonic()
        if now - self.errors.get(text, -1e9) < ERROR_REPEAT:
            return
        self.errors[text] = now
        self.api.hub.publish("error", {"text": text})

    def _job(self, name: str, fn) -> bool:
        """Run fn on the pool unless a job of this name is running."""
        if name in self.busy or self.api.pool is None:
            return False
        self.busy.add(name)

        def run():
            try:
                fn()
            except helpers.HelperError as e:
                with self.lock:
                    self.error(str(e))
            except Exception:
                log.exception("%s job failed", name)
                with self.lock:
                    self.error(f"The {name} could not be made.")
            finally:
                with self.lock:
                    self.busy.discard(name)

        self.api.pool.submit(run)
        return True

    # --- translations -----------------------------------------------------------------------

    def _start_translations(self) -> None:
        todo = [l for l in self.lines.values()
                if l.status != "pending" and l.text.strip() and l.lang not in ("en", "und", "")
                and l.speaker != "ears" and self.tr_tried.get(l.id) != l.text]
        if not todo or "translations" in self.busy:
            return
        batch = [{"id": l.id, "text": l.text, "lang": l.lang} for l in todo]
        for b in batch:
            self.tr_tried[b["id"]] = b["text"]
        session = self.session

        def run():
            try:
                got = helpers.translate(batch, self.api.runner)
            except Exception:
                with self.lock:  # tried again after a while, not never
                    for b in batch:
                        if self.tr_tried.get(b["id"]) == b["text"]:
                            del self.tr_tried[b["id"]]
                    self.next_translate = time.monotonic() + self.api.retry_after
                raise
            with self.lock:
                if self.session != session:
                    return
                src = {b["id"]: b["text"] for b in batch}
                for lid, tr in got.items():
                    self.tr[lid] = {"src": src[lid], "tr": tr}
                _atomic_json(session / TRANSLATIONS_FILE, self.tr)
                for lid in got:
                    line = self.lines.get(lid)
                    if line is not None and line.text == src[lid]:
                        self.api.hub.publish("line", self.line_obj(line))
                for eid, ev in self.tailer.events.items():
                    qs = ev.get("questions") or []
                    if qs and isinstance(qs[-1], dict) and qs[-1].get("id") in got:
                        self.api.hub.publish("answer", self.answer_obj(ev, self.tailer.saved.get(eid)))

        self._job("translations", run)

    # --- to-dos -----------------------------------------------------------------------------

    def _start_todos(self) -> None:
        new = [l for l in self.helper_lines() if l["id"] not in self.todo_seen and l["speaker"] != "ears"]
        if not new or "to-dos" in self.busy:
            return
        for l in new:
            self.todo_seen.add(l["id"])
        known = [dict(t) for t in self.todos]
        session = self.session

        def run():
            try:
                got = helpers.extract_todos(new, known, self.api.runner)
            except Exception:
                with self.lock:  # tried again after a while, not never
                    if self.session == session:
                        self.todo_seen.difference_update(l["id"] for l in new)
                    self.next_todo = time.monotonic() + self.api.retry_after
                raise
            with self.lock:
                if self.session != session or not got:
                    return
                self.todos.extend(got)
                _atomic_json(session / TODOS_FILE, self.todos)
                for t in got:
                    self.api.hub.publish("todo", t)

        self._job("to-dos", run)

    def set_todo(self, tid: str, done: bool) -> dict:
        with self.lock:
            self.poll()
            t = next((t for t in self.todos if t["id"] == tid), None)
            if t is None or self.session is None:
                raise ApiError(404, "That to-do is unknown.")
            t["done"] = done
            _atomic_json(self.session / TODOS_FILE, self.todos)
            self.api.hub.publish("todo", dict(t))
            return dict(t)

    # --- summary ----------------------------------------------------------------------------

    def summary(self) -> dict | None:
        with self.lock:
            self.poll()  # catch up first: the recording may have just changed
            if self.session is None:
                raise ApiError(409, "There is no meeting to summarise yet.")
            got = helpers.read_summary(self.session)
            if got is None:
                self.start_summary(force=True)
            return got

    def start_summary(self, force: bool = False) -> None:
        if self.session is None or (self.summary_started and not force) or not self.helper_lines():
            return
        self.summary_started = True
        session, lines, todos = self.session, self.helper_lines(), [dict(t) for t in self.todos]

        def run():
            s = helpers.build_summary(session, lines, todos, self.api.runner)
            with self.lock:
                self.api.hub.publish("summary", s)

        if not self._job("summary", run):
            self.summary_started = force or self.summary_started

    # --- brief ------------------------------------------------------------------------------

    def _load_brief(self) -> dict | None:
        b = _read_json(paths.home() / BRIEF_FILE, None)
        return b if isinstance(b, dict) and isinstance(b.get("points"), list) else None

    def _save_brief(self) -> None:
        try:
            _atomic_json(paths.home() / BRIEF_FILE, self.brief)
        except OSError:
            log.exception("could not save the brief")

    def start_brief(self, title: str) -> None:
        cfg = self.config()
        ch = cli._channel(self.api.deps)
        folder = os.path.expanduser(cfg.project_folder) if cfg.project_folder else (
            ch.get("cwd") if ch and isinstance(ch.get("cwd"), str) else "")
        past = ""
        if cfg.past_chats:
            query = title or os.path.basename(folder.rstrip("/"))
            try:
                hits = chats.search(query, limit=8, exclude=cfg.past_chats_exclude) if query else []
                past = chats.format_hits(hits) if hits else ""
            except Exception:
                log.exception("past-chats search for the brief failed")
        meetings = past_meetings(self.session) if cfg.past_meetings else ""

        def run():
            b = helpers.build_brief(folder, title, self.api.runner, github=cfg.brief_github,
                                    past_chats=past, past_meetings=meetings,
                                    run_cmd=self.api.run_cmd)
            with self.lock:
                self.brief = b
                self.judged = {}
                self._save_brief()
                self.api.hub.publish("brief", b)
                for line in sorted(self.lines.values(), key=lambda l: (l.start, l.id)):
                    if line.speaker == "You":
                        self._judge(line)

        if not self._job("brief", run):
            raise ApiError(409, "A brief is already being prepared.")


def _sans_clock(st: dict) -> dict:
    return {k: v for k, v in st.items() if k != "elapsed"}


def past_meetings(current: Path | None, n: int = 3) -> str:
    """Decisions and open questions of the last few earlier meetings."""
    root = paths.home() / "sessions"
    try:
        dirs = sorted((d for d in root.iterdir() if d.is_dir() and d != current), reverse=True)
    except OSError:
        return ""
    out = []
    for d in dirs:
        s = helpers.read_summary(d)
        if not s:
            continue
        items = [f"decided: {x}" for x in s.get("decided", [])] + \
                [f"open: {x}" for x in s.get("open_questions", [])]
        if items:
            out.append(f"{d.name} · {s.get('title', '')}\n" + "\n".join(f"- {i}" for i in items[:8]))
        if len(out) >= n:
            break
    return "\n\n".join(out)


# --- settings -------------------------------------------------------------------------------


def settings_obj(cfg: config.Config) -> dict:
    return {"live_answers": cfg.live_answers, "answer_length": cfg.answer_length,
            "answer_language": cfg.answer_language, "effort": cfg.effort,
            "project_folder": cfg.project_folder or None, "past_chats": cfg.past_chats,
            "past_meetings": cfg.past_meetings, "github": cfg.brief_github, "names": list(cfg.names),
            "hide_from_sharing": cfg.hide_from_sharing, "cloud_speech_only": cfg.cloud_speech_only,
            "mic_local": cfg.mic_local}


def apply_settings(cfg: config.Config, body: dict) -> config.Config:
    """A copy of cfg with the (validated) partial settings applied; ApiError if any is bad."""
    from dataclasses import replace

    unknown = set(body) - set(SETTINGS_KEYS)
    if unknown:
        raise ApiError(400, f"Unknown setting: {sorted(unknown)[0]}.")
    new = {}
    for k, v in body.items():
        if k == "live_answers":
            if v not in config.LIVE_ANSWERS:
                raise ApiError(400, "live_answers must be questions, trigger or off.")
            new["live_answers"] = v
        elif k in config.CHOICES:
            if v not in config.CHOICES[k]:
                raise ApiError(400, f"{k} must be one of: {', '.join(config.CHOICES[k])}.")
            new[k] = v
        elif k in _BOOL_SETTINGS:
            if not isinstance(v, bool):
                raise ApiError(400, f"{k} must be true or false.")
            new[_BOOL_SETTINGS[k]] = v
        elif k == "names":
            if not isinstance(v, list) or not all(isinstance(n, str) for n in v) or len(v) > NAMES_MAX:
                raise ApiError(400, f"names must be a list of at most {NAMES_MAX} strings.")
            new["names"] = names.clean_names(v)
        elif k == "project_folder":
            if v is None or v == "":
                new["project_folder"] = ""
                continue
            if not isinstance(v, str) or len(v) > 1024 or "\n" in v:
                raise ApiError(400, "project_folder must be a folder path.")
            full = os.path.expanduser(v)
            if not os.path.isabs(full) or not os.path.isdir(full):
                raise ApiError(400, "That project folder does not exist.")
            new["project_folder"] = full
    return replace(cfg, **new)


# --- HTTP -----------------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    server_version = "ears"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT  # a stalled client does not hold a thread forever

    @property
    def api(self) -> "Api":
        return self.server.api  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # never the headers (they hold the token)
        log.info("%s %s", self.command, self.path.split("?")[0])

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _reply(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _check(self) -> None:
        if self.headers.get("Origin") is not None:
            raise ApiError(403, "Browsers may not use this API.")
        port = self.api.port
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise ApiError(403, "Wrong host.")
        auth = self.headers.get("Authorization") or ""
        if not (auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].encode(),
                                                                   self.api.token.encode())):
            raise ApiError(401, "Not authorised.")

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "Bad Content-Length.") from None
        if n > BODY_MAX:
            self.close_connection = True
            raise ApiError(413, "The request is too large.")
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw)
        except ValueError:
            raise ApiError(400, "The body is not valid JSON.") from None
        if not isinstance(data, dict):
            raise ApiError(400, "The body must be a JSON object.")
        return data

    def _dispatch(self, method: str) -> None:
        path = self.path.split("?")[0]
        try:
            self._check()
            if self.headers.get("Transfer-Encoding") is not None:
                raise ApiError(411, "Send the body with a Content-Length.")
            routes = self.api.routes
            if (method, path) not in routes:
                if any(p == path for _, p in routes):
                    raise ApiError(405, "Method not allowed.")
                raise ApiError(404, "Not found.")
            if (method, path) == ("GET", "/events"):
                self._events()
                return
            body = self._body() if method == "POST" else {}
            out = routes[(method, path)](body)
            self._reply(200, {"ok": True, **(out or {})})
        except ApiError as e:
            # the body may not have been read: never parse what is left as a request
            self.close_connection = True
            try:
                self._reply(e.status, {"ok": False, "error": e.message})
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("request %s %s failed", method, path)
            try:
                self._reply(500, {"ok": False, "error": "Something went wrong in ears."})
            except OSError:
                pass

    def _events(self) -> None:
        api = self.api
        q = api.hub.add()
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            with api.tracker.lock:
                st = api.tracker.status or api.tracker.status_obj(state.read())
            self.wfile.write(f"event: status\ndata: {json.dumps(st)}\n\n".encode())
            self.wfile.flush()
            while not api.stopping.is_set():
                try:
                    frame = q.get(timeout=api.heartbeat)
                except queue.Empty:
                    frame = b": ping\n\n"
                if frame is None:
                    break
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            api.hub.remove(q)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


class Api:
    def __init__(self, deps: cli.Deps | None = None, runner: helpers.Runner = helpers.claude_runner,
                 projects: Path | None = None, poll: float = 0.5, translate_every: float = 3.0,
                 todo_every: float = 60.0, talk_every: float = 2.0, idle: float = 60.0,
                 heartbeat: float = 15.0, request_wait: float = REQUEST_WAIT,
                 run_cmd=helpers.run_cmd, retry_after: float = RETRY_AFTER):
        self.deps = deps or cli.Deps()
        self.runner = runner
        self.run_cmd = run_cmd  # the brief's fixed git/gh commands
        self.projects = Path(projects) if projects else chats.projects_dir()
        self.poll_every = poll
        self.translate_every = translate_every
        self.todo_every = todo_every
        self.talk_every = talk_every
        self.idle = idle
        self.heartbeat = heartbeat
        self.request_wait = request_wait
        self.retry_after = retry_after
        self.token = secrets.token_urlsafe(32)
        self.hub = Hub()
        self.stopping = threading.Event()
        self.stopped = threading.Event()
        self.pool: ThreadPoolExecutor | None = None
        self.server: _Server | None = None
        self.port = 0
        self._lock_file = None
        self._threads: list[threading.Thread] = []
        self.tracker: Tracker | None = None
        self.routes = {
            ("GET", "/state"): lambda b: self.tracker.snapshot(),
            ("GET", "/events"): None,
            ("POST", "/start"): self.r_start,
            ("POST", "/stop"): self.r_stop,
            ("POST", "/pause"): lambda b: self._pause(True),
            ("POST", "/resume"): lambda b: self._pause(False),
            ("POST", "/live"): self.r_live,
            ("POST", "/ask"): self.r_ask,
            ("POST", "/variant"): self.r_variant,
            ("POST", "/feedback"): self.r_feedback,
            ("POST", "/brief"): self.r_brief,
            ("POST", "/todo"): self.r_todo,
            ("POST", "/settings"): self.r_settings,
            ("POST", "/summary"): lambda b: {"summary": self.tracker.summary()},
        }

    # --- lifecycle ------------------------------------------------------------------------

    def start(self) -> None:
        home = paths.home()
        lock = open(home / LOCK_FILE, "a")
        deadline = time.monotonic() + LOCK_WAIT  # an old instance may be shutting down
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    lock.close()
                    raise AlreadyRunning() from None
                time.sleep(0.1)
        self._lock_file = lock
        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.server.api = self  # type: ignore[attr-defined]
        self.port = self.server.server_address[1]
        self.tracker = Tracker(self)
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ears-helper")
        _atomic_json(home / API_FILE, {"port": self.port, "token": self.token, "pid": os.getpid(),
                                       "version": VERSION})
        self.hub.idle_since = self.hub.clock()
        for target, name in ((lambda: self.server.serve_forever(poll_interval=0.1), "ears-api-http"),
                             (self._track, "ears-api-tracker"), (self._watch, "ears-api-idle")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def _track(self) -> None:
        while not self.stopping.wait(self.poll_every):
            try:
                self.tracker.poll()
            except Exception:
                log.exception("tracker round failed")

    def _watch(self) -> None:
        while not self.stopping.wait(min(1.0, self.idle / 4)):
            if self.hub.idle_for() >= self.idle:
                log.info("no app connected for %.0f s; exiting", self.idle)
                threading.Thread(target=self.shutdown, daemon=True).start()
                return

    def shutdown(self) -> None:
        if self.stopping.is_set():
            self.stopped.wait(10)
            return
        self.stopping.set()
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)
        if self._lock_file is not None:  # let a waiting new instance in first
            try:
                fcntl.flock(self._lock_file, fcntl.LOCK_UN)
            finally:
                self._lock_file.close()
                self._lock_file = None
        path = paths.home() / API_FILE
        try:  # only ours: a new instance may have written its own already
            if json.loads(path.read_text()).get("pid") == os.getpid():
                path.unlink()
        except (OSError, ValueError):
            pass
        self.stopped.set()

    # --- routes ---------------------------------------------------------------------------

    def _run_cli(self, fn, **args) -> tuple[int, list[str]]:
        out: list[str] = []
        from dataclasses import replace

        deps = replace(self.deps, out=out.append)
        rc = fn(argparse.Namespace(**args), deps)
        return rc, out

    def _recording(self) -> state.State:
        s = state.read()
        if not cli._live(s, self.deps):
            raise ApiError(409, "No recording is running.")
        return s

    def r_start(self, b: dict) -> dict:
        mode, local = b.get("mode", "both"), b.get("local", False)
        if mode not in cli.SOURCES or not isinstance(local, bool):
            raise ApiError(400, "mode must be both, mic or meeting, and local true or false.")
        rc, out = self._run_cli(cli.cmd_start, mode=mode, local=local, session_id=None)
        if rc == 3:
            msg = out[0].removeprefix("SETUP_NEEDED: ") if out else ""
            raise ApiError(409, f"Setup is needed first: run /listen setup in Claude Code. {msg}".strip())
        if rc != 0:
            raise ApiError(409, out[0] if out else "The recording could not start.")
        notes = [l for l in out[1:] if l != cli.NO_OWNER]
        return {"notes": notes}

    def r_stop(self, b: dict) -> dict:
        s = state.read()
        rc, out = self._run_cli(cli.cmd_stop)
        if rc != 0:
            raise ApiError(409, out[-1] if out else "The recording could not be stopped.")
        if s is None or out == ["Not recording."]:
            raise ApiError(409, "No recording is running.")
        return {"transcript": str(Path(s.session) / "transcript.md")}

    def _pause(self, on: bool) -> dict:
        rc, out = self._run_cli(cli.cmd_pause if on else cli.cmd_resume)
        if rc != 0:
            raise ApiError(409, cli.OLD_DAEMON if out == [cli.OLD_DAEMON] else "No recording is running.")
        return {}

    def r_live(self, b: dict) -> dict:
        if not isinstance(b.get("on"), bool):
            raise ApiError(400, "on must be true or false.")
        rc, _ = self._run_cli(cli.cmd_live, value="on" if b["on"] else "off")
        if rc != 0:
            raise ApiError(409, "No recording is running.")
        return {}

    def _window(self) -> None:
        if cli._channel(self.deps) is None:
            raise ApiError(409, f"The meeting window is not connected; start it with: {cli.LIVE_LAUNCH}")

    def r_ask(self, b: dict) -> dict:
        try:
            text = requests.clean_text(b.get("text"))
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        s = self._recording()
        self._window()
        eid = requests.add_ask(text)
        self.tracker.issue({"eid": eid, "kind": "ask", "text": text}, Path(s.session))
        return {"eid": eid}

    def r_variant(self, b: dict) -> dict:
        eid, want = b.get("eid"), b.get("want")
        if want not in WANTS:
            raise ApiError(400, "want must be detail, shorter, ja, hi or en.")
        if not isinstance(eid, str) or not answers.EID.fullmatch(eid):
            raise ApiError(400, "eid is not an answer id.")
        s = self._recording()
        if not any(e["eid"] == eid for e in answers.read_events(Path(s.session))):
            raise ApiError(404, "That answer is unknown.")
        self._window()
        new = requests.add_variant(eid, want)
        self.tracker.issue({"eid": new, "kind": "variant", "of": eid, "want": want}, Path(s.session))
        return {"eid": new}

    def r_feedback(self, b: dict) -> dict:
        eid, good = b.get("eid"), b.get("good")
        if not isinstance(eid, str) or not answers.EID.fullmatch(eid) or not (good is None or isinstance(good, bool)):
            raise ApiError(400, "Send an answer id and good: true, false or null.")
        t = self.tracker
        with t.lock:
            t.poll()
            if t.session is None:
                raise ApiError(409, "There is no meeting yet.")
            if good is None:
                t.feedback.pop(eid, None)
            else:
                t.feedback[eid] = good
            _atomic_json(t.session / FEEDBACK_FILE, t.feedback)
        return {}

    def r_brief(self, b: dict) -> dict:
        title = b.get("title", "")
        if not isinstance(title, str) or len(title) > 200:
            raise ApiError(400, "title must be a short text.")
        self.tracker.start_brief(" ".join(title.split()))
        return {}

    def r_todo(self, b: dict) -> dict:
        if not isinstance(b.get("id"), str) or not isinstance(b.get("done"), bool):
            raise ApiError(400, "Send a to-do id and done: true or false.")
        self.tracker.set_todo(b["id"], b["done"])
        return {}

    def r_settings(self, b: dict) -> dict:
        with _settings_lock:
            return self._settings(b)

    def _settings(self, b: dict) -> dict:
        old = config.load()
        new = apply_settings(old, b)
        config.save(new)
        self.tracker.cfg_at = -1e9
        s = state.read()
        if cli._live(s, self.deps):
            if new.live_answers != old.live_answers and (new.live_answers == "off") != (not s.live):
                on = new.live_answers != "off"
                state.update(lambda st: setattr(st, "live", on) or st)
            if (new.names != old.names) and cli.can_signal(s, self.deps):
                try:
                    self.deps.kill(s.pid, signal.SIGUSR1)  # the daemon rereads the names now
                except (ProcessLookupError, PermissionError):
                    pass
        return {"settings": settings_obj(new)}


# --- entry ----------------------------------------------------------------------------------


def _setup_logging() -> None:
    log.propagate = False
    log.setLevel(logging.INFO)
    try:
        h = logging.FileHandler(paths.home() / LOG_FILE, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
    except OSError:
        log.addHandler(logging.NullHandler())


def main(out=print) -> int:
    _setup_logging()
    api = Api()
    try:
        api.start()
    except AlreadyRunning:
        out("ears api is already running.")
        return 0
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=api.shutdown, daemon=True).start())
    signal.signal(signal.SIGINT, lambda *_: threading.Thread(target=api.shutdown, daemon=True).start())
    out(f"ears api listening on 127.0.0.1:{api.port}")
    sys.stdout.flush()
    while not api.stopped.wait(1.0):
        pass
    return 0
