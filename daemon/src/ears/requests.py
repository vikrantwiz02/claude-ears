"""Requests from the ears app into the meeting window (`<home>/requests.jsonl`).

The app's local API appends one row per typed question ("ask") or per request to
redo an earlier answer ("variant"); the channel tails the file and pushes each row to
the meeting window as an event with the row's eid. Writers validate everything here,
the channel validates again when reading. Standard library only.
"""

import json
import os
import re
import time

from ears import answers, paths

REQUESTS_FILE = "requests.jsonl"
TEXT_MAX = 500  # chars of a typed question
MAX_AGE = 60.0  # s: an older row is not sent (the app gave up on it)
QUEUE_MAX = 5  # requests held at most; older ones are dropped
GAP = 1.0  # s between two request events
DEDUPE_WINDOW = 10.0  # s: the same request again this soon is a repeat
READ_MAX = 256 * 1024
WANTS = ("detail", "shorter", "ja", "hi", "en")
KINDS = ("ask", "variant")
# why a request was not sent: logged with the request's eid in the recording's
# channel_events.jsonl, so the app's waiting answer ends with this text
DROP_STALE = "Not sent: it waited too long to go out."
DROP_REPEAT = "Not sent: the same question was asked a few seconds ago."
DROP_BUSY = "Not sent: too many requests at once."
DROP_STOPPED = "Not sent: the recording has stopped."
DROP_UNKNOWN = "Not sent: the earlier answer was not found."
DROP_UNCLAIMED = "Not sent: the meeting window did not pick it up."


def drop_record(row: dict, reason: str, now: float, orig: dict | None = None) -> dict:
    """The channel_events.jsonl record of a request that was not sent."""
    rec = {"eid": row["eid"], "ts": now, "kind": row.get("kind"), "speaker": "You", "t": 0.0,
           "at": "00:00:00", "lang": "", "questions": [], "text": row.get("text"),
           "dropped": reason}
    if row.get("kind") == "variant":
        rec["variant_of"], rec["want"] = row.get("of"), row.get("want")
        if isinstance(orig, dict):
            rec["questions"] = [q for q in orig.get("questions") or [] if isinstance(q, dict)]
            rec["text"] = orig.get("text") if isinstance(orig.get("text"), str) else None
            for k in ("speaker", "t", "at", "lang"):
                if k in orig:
                    rec[k] = orig[k]
    return rec

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def _path():
    return paths.home() / REQUESTS_FILE


def clean_text(text) -> str:
    """A typed question as sent: one line, trimmed; ValueError if empty or too long."""
    if not isinstance(text, str):
        raise ValueError("The question must be text.")
    text = " ".join(_CONTROL.sub(" ", text).split())
    if not text:
        raise ValueError("The question is empty.")
    if len(text) > TEXT_MAX:
        raise ValueError(f"The question is longer than {TEXT_MAX} characters.")
    return text


def _append(row: dict) -> None:
    data = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(_path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, data)  # one write: rows from two writers never interleave
    finally:
        os.close(fd)


def add_ask(text, now: float | None = None) -> str:
    row = {"eid": answers.new_eid(), "ts": time.time() if now is None else now, "kind": "ask",
           "text": clean_text(text)}
    _append(row)
    return row["eid"]


def add_variant(of, want, now: float | None = None) -> str:
    if not isinstance(of, str) or not answers.EID.fullmatch(of):
        raise ValueError("That answer is unknown.")
    if want not in WANTS:
        raise ValueError("Ask for detail, shorter, ja, hi or en.")
    row = {"eid": answers.new_eid(), "ts": time.time() if now is None else now,
           "kind": "variant", "of": of, "want": want}
    _append(row)
    return row["eid"]


def valid(row) -> dict | None:
    """A row as read back, or None if it is not a well-formed request."""
    if not isinstance(row, dict) or row.get("kind") not in KINDS:
        return None
    eid, ts = row.get("eid"), row.get("ts")
    if not isinstance(eid, str) or not answers.EID.fullmatch(eid):
        return None
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return None
    if row["kind"] == "ask":
        try:
            return {"eid": eid, "ts": float(ts), "kind": "ask", "text": clean_text(row.get("text"))}
        except ValueError:
            return None
    of, want = row.get("of"), row.get("want")
    if not isinstance(of, str) or not answers.EID.fullmatch(of) or want not in WANTS:
        return None
    return {"eid": eid, "ts": float(ts), "kind": "variant", "of": of, "want": want}


def size() -> int:
    try:
        return _path().stat().st_size
    except OSError:
        return 0


def read_new(offset: int) -> tuple[list[dict], int]:
    """Valid rows after `offset` (complete rows only) and the new offset."""
    try:
        with open(_path(), "rb") as f:
            if os.fstat(f.fileno()).st_size < offset:
                offset = 0  # replaced: read it from the start (stale rows are dropped by age)
            f.seek(offset)
            data = f.read(READ_MAX)
    except OSError:
        return [], offset
    cut = data.rfind(b"\n")
    if cut < 0:
        return [], offset
    rows = []
    for raw in data[:cut].split(b"\n"):
        try:
            row = valid(json.loads(raw))
        except ValueError:
            row = None
        if row is not None:
            rows.append(row)
    return rows, offset + cut + 1
