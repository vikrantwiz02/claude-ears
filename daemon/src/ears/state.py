"""Recording state (state.json), pid liveness, owner and attach. Stdlib only."""

import fcntl
import json
import os
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields

from ears.paths import home

CLAIM_WINDOW = 30.0
CONTEXT_WINDOW = 3600.0


@dataclass
class State:
    pid: int
    session: str
    started_at: float
    stopped_at: float | None = None
    mode: str = "both"
    local_only: bool = False
    owner: str | None = None
    attached: list[str] = field(default_factory=list)
    error: str | None = None
    live: bool = True  # live answers for this recording (/listen live on|off)
    paused: bool = False  # /listen pause: the daemon drops audio until resumed
    paused_at: float | None = None
    # what the recording daemon can do: None = started by an older ears (no SIGUSR1
    # handler: the signal would end it); [] = starting; "pause" once its handler is in
    features: list[str] | None = None


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _valid(d: dict) -> bool:
    return (
        isinstance(d.get("pid"), int) and not isinstance(d.get("pid"), bool)
        and isinstance(d.get("session"), str)
        and _is_num(d.get("started_at"))
        and (d.get("stopped_at") is None or _is_num(d.get("stopped_at")))
        and isinstance(d.get("mode"), str)
        and isinstance(d.get("local_only"), bool)
        and (d.get("owner") is None or isinstance(d.get("owner"), str))
        and isinstance(d.get("attached"), list)
        and all(isinstance(a, str) for a in d["attached"])
        and (d.get("error") is None or isinstance(d.get("error"), str))
    )


def _atomic_write(path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read() -> State | None:
    try:
        d = json.loads((home() / "state.json").read_text())
        if not isinstance(d, dict) or not _valid(d):
            return None
        if not isinstance(d.get("live", True), bool):
            d.pop("live")  # a bad value only loses the switch, not the whole state
        if not isinstance(d.get("paused", False), bool):
            d.pop("paused")
        if d.get("paused_at") is not None and not _is_num(d.get("paused_at")):
            d.pop("paused_at")
        f = d.get("features")
        if f is not None and not (isinstance(f, list) and all(isinstance(x, str) for x in f)):
            d.pop("features")
        names = {f.name for f in fields(State)}
        return State(**{k: v for k, v in d.items() if k in names})
    except Exception:
        return None


@contextmanager
def _lock():
    with open(home() / "state.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _write(s: State) -> None:
    _atomic_write(home() / "state.json", asdict(s))


def write(s: State) -> None:
    with _lock():
        _write(s)


def write_new(s: State) -> None:
    """Write a new recording's state, keeping any features its daemon already noted
    (it may get there first)."""
    with _lock():
        cur = read()
        if cur is not None and cur.session == s.session and cur.features:
            s.features = sorted(set(cur.features) | set(s.features or []))
        _write(s)


def update(fn: Callable[[State], State | None]) -> State | None:
    """Locked read-modify-write. No state or fn returning None: no write."""
    with _lock():
        s = read()
        if s is None:
            return None
        new = fn(s)
        if new is None:
            return None
        _write(new)
        return new


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def is_recording(s: State) -> bool:
    return s.stopped_at is None and _pid_alive(s.pid)


def context_active(s: State, now: float) -> bool:
    if is_recording(s):
        return True
    stopped = s.stopped_at
    if stopped is None:
        try:
            stopped = (home() / "state.json").stat().st_mtime
        except OSError:
            return False
    return now - stopped < CONTEXT_WINDOW


def note_listen_prompt(session_id: str, now: float) -> None:
    _atomic_write(home() / "pending_owner.json", {"session_id": session_id, "ts": now})


def claim_owner(now: float) -> str | None:
    path = home() / "pending_owner.json"
    try:
        d = json.loads(path.read_text())
    except Exception:
        d = None
    path.unlink(missing_ok=True)
    if not isinstance(d, dict):
        return None
    sid, ts = d.get("session_id"), d.get("ts")
    if not isinstance(sid, str) or not _is_num(ts):
        return None
    if abs(now - ts) > CLAIM_WINDOW:
        return None
    return sid


def attach(session_id: str) -> bool:
    def add(s: State) -> State | None:
        if session_id not in s.attached:
            s.attached.append(session_id)
        return s

    return update(add) is not None
