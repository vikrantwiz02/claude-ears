"""Answer capture: the meeting window's suggested answers, as data for the ears app.

The channel gives every event it pushes a unique `eid` (a meta attribute, so it shows
up in the `<channel ...>` tag of the meeting window's transcript) and logs the event
to `<session>/channel_events.jsonl`. The meeting window ends each reply with one
`<ears-answer>{json}</ears-answer>` block. `Tailer` finds the meeting window's Claude
Code session transcript (the file that holds the event's eid), reads the block of the
reply that follows the event and appends it to `<session>/answers.jsonl`.

A reply without a usable block falls back to its first 💬 line (confidence "unsure",
no sources) once it has settled or the next turn starts; a block that shows up later
still replaces that. An event nobody answers is recorded as "missing" after GIVE_UP s.
answers.jsonl rows carry a `rev`; readers keep the newest per eid. Standard library
only. Transcript text is untrusted: it is parsed as data and never acted on.
"""

import json
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

EVENTS_FILE = "channel_events.jsonl"
ANSWERS_FILE = "answers.jsonl"
EID = re.compile(r"[0-9a-f]{16}")

SETTLE = 20.0  # s without new reply text before a reply without a block falls back
GIVE_UP = 300.0  # s after the event before an unanswered event is "missing"
DISCOVER_EVERY = 2.0  # s between looks for transcripts that hold a pending eid
FIRST_SCAN_MAX = 32 * 1024 * 1024  # bytes of a transcript searched when first seen
READ_MAX = 4 * 1024 * 1024  # bytes read from a transcript per poll
MTIME_SLACK = 5.0  # s: a transcript last written this long before an event can't hold it
SAY_MAX = 4000
LABEL_MAX = 120
DETAIL_MAX = 400
SOURCES_MAX = 6
CONFIDENCE = ("high", "medium", "unsure")
SOURCE_KINDS = ("meeting", "chat", "repo", "github", "brief", "general", "none")
DONE = "ok"  # statuses: ok (from a block), fallback, missing

_BLOCK = re.compile(r"<ears-answer>\s*(.*?)\s*</ears-answer>", re.DOTALL)
_EVENT_EID = re.compile(r"""<channel\s[^>]*\beid=["']([0-9a-f]{16})["']""")
_EARS_TAG = re.compile(r"""<channel\s[^>]*\bsource=["'][^"']*\bears\b""")
_FENCE = re.compile(r"^`{3,}[a-z]*\s*|\s*`{3,}$")
_BULLET = re.compile(r"^\s*💬\s*")


def new_eid() -> str:
    return uuid.uuid4().hex[:16]


# --- files ----------------------------------------------------------------------------


def _append(path: Path, rec: dict) -> None:
    data = json.dumps(rec, ensure_ascii=False) + "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(data)


def _rows(path: Path) -> list[dict]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for row in raw.split("\n"):
        if not row.strip():
            continue
        try:
            obj = json.loads(row)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("eid"), str):
            out.append(obj)
    return out


def log_event(session: Path, rec: dict) -> None:
    """Append one pushed event to the session's event log."""
    _append(Path(session) / EVENTS_FILE, rec)


def read_events(session: Path) -> list[dict]:
    return _rows(Path(session) / EVENTS_FILE)


def read_answers(session: Path) -> dict[str, dict]:
    """eid -> newest answer row."""
    best: dict[str, dict] = {}
    for r in _rows(Path(session) / ANSWERS_FILE):
        cur = best.get(r["eid"])
        rev = r.get("rev") if isinstance(r.get("rev"), int) else 0
        if cur is None or rev >= (cur.get("rev") or 0):
            best[r["eid"]] = r
    return best


# --- reply parsing --------------------------------------------------------------------


def _clip(v, n: int) -> str:
    return " ".join(v.split())[:n] if isinstance(v, str) else ""


def _say(v) -> str:
    if not isinstance(v, str):
        return ""
    lines = [_BULLET.sub("", l).strip() for l in v.strip().splitlines()]
    return "\n".join(l for l in lines if l)[:SAY_MAX]


def _sources(v) -> list[dict]:
    out = []
    for s in v if isinstance(v, list) else []:
        if not isinstance(s, dict) or s.get("kind") not in SOURCE_KINDS:
            continue
        label = _clip(s.get("label"), LABEL_MAX)
        if not label:
            continue
        out.append({"kind": s["kind"], "label": label, "detail": _clip(s.get("detail"), DETAIL_MAX)})
        if len(out) >= SOURCES_MAX:
            break
    return out


def parse_blocks(text: str) -> list[dict]:
    """Every well-formed `<ears-answer>` block in a reply, normalised."""
    out = []
    for m in _BLOCK.finditer(text or ""):
        raw = _FENCE.sub("", m.group(1).strip())
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        skip = obj.get("skip") is True
        say = _say(obj.get("say"))
        if not say and not skip:
            continue
        conf = obj.get("confidence")
        conf = conf.lower() if isinstance(conf, str) else ""
        eid = obj.get("eid")
        out.append({
            "eid": eid if isinstance(eid, str) and EID.fullmatch(eid) else None,
            "say": "" if skip else say,
            "confidence": conf if conf in CONFIDENCE else "unsure",
            "sources": [] if skip else _sources(obj.get("sources")),
            "skip": skip,
        })
    return out


def fallback(text: str) -> dict | None:
    """The reply's first 💬 line (or first plain line) as an unsure answer; None if the
    reply has no text."""
    text = _BLOCK.sub("", text or "")
    cut = text.find("<ears-answer")
    if cut >= 0:
        text = text[:cut]
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    pick = next((l for l in lines if l.startswith("💬")), None)
    if pick is None:
        pick = next((l for l in lines if not l.startswith(("—", "-- ", "```"))), None)
    if pick is None:
        return None
    say = _BULLET.sub("", pick).strip()[:SAY_MAX]
    skip = say.lower() in ("(skip)", "skip")
    return {"eid": None, "say": "" if skip else say, "confidence": "unsure", "sources": [],
            "skip": skip}


# --- transcript records ---------------------------------------------------------------


def _texts(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b["text"] for b in content
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    return []


def _event_eid(obj: dict) -> str | None:
    """The eid of an ears channel event (a user record), else None."""
    msg = obj.get("message")
    texts = _texts(msg.get("content")) if isinstance(msg, dict) else []
    origin = obj.get("origin")
    ears_origin = (isinstance(origin, dict) and origin.get("kind") == "channel"
                   and re.search(r"\bears\b", str(origin.get("server") or "")) is not None)
    for t in texts:
        t = t.lstrip()
        if not (ears_origin or _EARS_TAG.match(t)):
            continue
        m = _EVENT_EID.match(t)
        if m:
            return m.group(1)
    return None


def _owner_turn(obj: dict) -> bool:
    """A user record that starts a new turn (typed text), not a tool result."""
    if obj.get("isMeta"):
        return False
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") == "text" for b in content)
    return False


@dataclass
class _Turn:
    eids: list[str]
    started: float
    texts: list[str] = field(default_factory=list)
    last_at: float = 0.0


@dataclass
class _File:
    offset: int = 0  # bytes parsed (window files) or searched (others)
    buf: bytes = b""
    window: bool = False
    turn: _Turn | None = None


class Tailer:
    """Turns meeting-window replies into answers.jsonl rows. Driven by poll()."""

    def __init__(self, session: Path, projects: Path, clock: Callable[[], float] = time.time):
        self.session = Path(session)
        self.projects = Path(projects)
        self.clock = clock
        self.events: dict[str, dict] = {}
        self.ev_offset = 0
        self.saved: dict[str, dict] = read_answers(self.session)
        self.files: dict[str, _File] = {}
        self.discovered_at: float | None = None

    # --- public -----------------------------------------------------------------------

    def poll(self) -> list[dict]:
        """New or upgraded answer rows since the last call (already saved)."""
        now = self.clock()
        out: list[dict] = []
        self._read_events()
        if self._open() and (self.discovered_at is None or now - self.discovered_at >= DISCOVER_EVERY):
            self.discovered_at = now
            self._discover()
        for path, fs in list(self.files.items()):
            if fs.window:
                self._follow(Path(path), fs, now, out)
        for fs in self.files.values():
            t = fs.turn
            if t is not None and t.texts and now - t.last_at >= SETTLE - 1e-6:
                self._settle(t, now, out)
        for eid, ev in self.events.items():
            if eid not in self.saved and now - _num(ev.get("ts"), now) >= GIVE_UP - 1e-6:
                self._save(eid, None, "missing", now, out)
        return out

    # --- events -----------------------------------------------------------------------

    def _read_events(self) -> None:
        path = self.session / EVENTS_FILE
        try:
            with open(path, "rb") as f:
                f.seek(self.ev_offset)
                data = f.read()
        except OSError:
            return
        cut = data.rfind(b"\n")
        if cut < 0:
            return
        self.ev_offset += cut + 1
        for row in data[:cut].split(b"\n"):
            try:
                obj = json.loads(row)
            except ValueError:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("eid"), str) and EID.fullmatch(obj["eid"]):
                self.events.setdefault(obj["eid"], obj)

    def _open(self) -> set[str]:
        """Events still without a final (block-based) answer."""
        return {e for e in self.events if self.saved.get(e, {}).get("status") != DONE}

    # --- finding the meeting window -----------------------------------------------------

    def _discover(self) -> None:
        pending = [e for e in self._open() if not self._located(e)]
        if not pending:
            return
        oldest = min(_num(self.events[e].get("ts"), 0.0) for e in pending)
        needles = [e.encode() for e in pending]
        try:
            candidates = list(self.projects.glob("*/*.jsonl"))
        except OSError:
            return
        for p in candidates:
            key = str(p)
            fs = self.files.get(key)
            if fs is not None and fs.window:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime < oldest - MTIME_SLACK:
                continue
            if fs is None:
                fs = _File(offset=max(0, st.st_size - FIRST_SCAN_MAX))
                self.files[key] = fs
            if st.st_size <= fs.offset:
                continue
            try:
                with open(p, "rb") as f:
                    f.seek(fs.offset)
                    data = f.read(st.st_size - fs.offset)
            except OSError:
                continue
            if any(n in data for n in needles) and self._holds_event(data, pending):
                fs.window, fs.offset, fs.buf = True, 0, b""
            else:
                keep = max(len(n) for n in needles)  # an eid split across two reads
                fs.offset = max(fs.offset, st.st_size - keep)

    def _holds_event(self, data: bytes, pending: list[str]) -> bool:
        """Whether the bytes contain an ears channel event (not just the eid text)."""
        for row in data.split(b"\n"):
            if b"<channel" not in row:
                continue
            try:
                obj = json.loads(row)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "user" and _event_eid(obj) in pending:
                return True
        return False

    def _located(self, eid: str) -> bool:
        return any(fs.turn is not None and eid in fs.turn.eids for fs in self.files.values())

    # --- following a meeting window -----------------------------------------------------

    def _follow(self, path: Path, fs: _File, now: float, out: list) -> None:
        try:
            with open(path, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                if size < fs.offset:  # rewritten: start over
                    fs.offset, fs.buf, fs.turn = 0, b"", None
                f.seek(fs.offset)
                data = f.read(READ_MAX)
        except OSError:
            return
        fs.offset += len(data)
        rows = (fs.buf + data).split(b"\n")
        fs.buf = rows.pop()
        for row in rows:
            if not row.strip():
                continue
            try:
                obj = json.loads(row)
            except ValueError:
                continue
            if isinstance(obj, dict) and not obj.get("isSidechain"):
                self._record(fs, obj, now, out)

    def _record(self, fs: _File, obj: dict, now: float, out: list) -> None:
        kind = obj.get("type")
        if kind == "user":
            eid = _event_eid(obj)
            if eid is not None:
                if fs.turn is not None and not fs.turn.texts:
                    fs.turn.eids.append(eid)  # pushed while the last one was unanswered
                else:
                    self._end(fs, now, out)
                    fs.turn = _Turn([eid], now)
                return
            if _owner_turn(obj):
                self._end(fs, now, out)
            return
        if kind != "assistant" or fs.turn is None:
            return
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        texts = _texts(content) if isinstance(content, list) else []
        if not texts:
            return
        t = fs.turn
        t.texts.extend(texts)
        t.last_at = now
        blocks = parse_blocks("\n".join(t.texts))
        if blocks:
            self._answer(t, blocks, now, out)
            fs.turn = None

    def _end(self, fs: _File, now: float, out: list) -> None:
        """The turn is over (the next one started): what it holds is all there is."""
        t = fs.turn
        fs.turn = None
        if t is not None and t.texts:
            self._settle(t, now, out)

    def _settle(self, t: _Turn, now: float, out: list) -> None:
        got = fallback("\n".join(t.texts))
        for eid in t.eids:
            if got is not None and self.saved.get(eid, {}).get("status") in (None, "missing"):
                self._save(eid, got, "fallback", now, out)

    def _answer(self, t: _Turn, blocks: list[dict], now: float, out: list) -> None:
        mine = {b["eid"]: b for b in blocks if b["eid"] in t.eids}
        spare = [b for b in blocks if b["eid"] not in t.eids]
        for eid in t.eids:  # blocks naming no (known) eid go to the turn's events in order
            if eid not in mine and spare:
                mine[eid] = spare.pop(0)
        main = next((e for e in reversed(t.eids) if e in mine), None)
        for eid in t.eids:
            if eid in mine:
                self._save(eid, mine[eid], DONE, now, out)
            elif main is not None:
                self._save(eid, mine[main], DONE, now, out, shared_with=main)

    # --- saving -------------------------------------------------------------------------

    def _save(self, eid: str, ans: dict | None, status: str, now: float, out: list,
              shared_with: str | None = None) -> None:
        ev = self.events.get(eid)
        cur = self.saved.get(eid)
        if ev is None or (cur is not None and cur.get("status") == DONE):
            return
        rec = {
            "eid": eid,
            "rev": 0 if cur is None else (cur.get("rev") or 0) + 1,
            "ts": now,
            "status": status,
            "say": ans["say"] if ans else "",
            "confidence": ans["confidence"] if ans else "unsure",
            "sources": ans["sources"] if ans else [],
            "skip": ans["skip"] if ans else False,
            "event": ev,
        }
        if shared_with:
            rec["shared_with"] = shared_with
        try:
            _append(self.session / ANSWERS_FILE, rec)
        except OSError:
            return
        self.saved[eid] = rec
        out.append(rec)


def _num(v, default: float) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default
