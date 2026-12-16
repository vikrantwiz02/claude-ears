import json
import os

from ears import state
from ears.paths import home


def make(**kw):
    base = dict(pid=os.getpid(), session="/tmp/s", started_at=1000.0, stopped_at=None,
                mode="both", local_only=False, owner=None, attached=[], error=None)
    base.update(kw)
    return state.State(**base)


def test_read_missing_and_corrupt_is_none(ears_home):
    assert state.read() is None
    (home() / "state.json").write_text("{not json")
    assert state.read() is None
    (home() / "state.json").write_text("[1, 2]")
    assert state.read() is None
    (home() / "state.json").write_text(json.dumps({"pid": "x"}))
    assert state.read() is None


def test_write_read_roundtrip(ears_home):
    s = make(owner="abc", attached=["d"])
    state.write(s)
    assert state.read() == s


def test_dead_pid_is_not_recording(ears_home):
    assert state.is_recording(make(pid=os.getpid())) is True
    assert state.is_recording(make(pid=999999)) is False
    assert state.is_recording(make(pid=0)) is False
    assert state.is_recording(make(stopped_at=5.0)) is False


def test_context_active_one_hour_after_stop(ears_home):
    now = 100000.0
    assert state.context_active(make(stopped_at=now - 3599), now) is True
    assert state.context_active(make(stopped_at=now - 3601), now) is False
    assert state.context_active(make(), now) is True


def test_context_active_dead_pid_uses_mtime(ears_home):
    state.write(make(pid=999999))
    mtime = (home() / "state.json").stat().st_mtime
    s = state.read()
    assert state.context_active(s, mtime + 3599) is True
    assert state.context_active(s, mtime + 3601) is False


def test_claim_owner_within_30s(ears_home):
    state.note_listen_prompt("sess1", 1000.0)
    assert state.claim_owner(1029.0) == "sess1"
    assert state.claim_owner(1029.0) is None
    state.note_listen_prompt("sess1", 1000.0)
    assert state.claim_owner(1031.0) is None
    assert not (home() / "pending_owner.json").exists()


def test_claim_owner_future_and_corrupt(ears_home):
    state.note_listen_prompt("s", 2000.0)
    assert state.claim_owner(1000.0) is None
    (home() / "pending_owner.json").write_text("junk")
    assert state.claim_owner(1000.0) is None


def test_attach_adds_once(ears_home):
    assert state.attach("x") is False
    state.write(make())
    assert state.attach("x") is True
    assert state.attach("x") is True
    assert state.read().attached == ["x"]


def test_update_preserves_concurrent_stop_and_attach(ears_home):
    state.write(make(pid=os.getpid()))

    def daemon_stop(s):
        s.stopped_at = 5.0
        return s

    def attach_with_interleave(s):
        # simulated daemon update must wait for the lock; here we call it
        # from a thread and check it blocks until we release.
        import threading
        t = threading.Thread(target=lambda: state.update(daemon_stop))
        t.start()
        t.join(0.2)
        assert t.is_alive()  # blocked by our lock
        s.attached.append("x")
        attach_with_interleave.t = t
        return s

    state.update(attach_with_interleave)
    attach_with_interleave.t.join(5)
    r = state.read()
    assert r.attached == ["x"] and r.stopped_at == 5.0


def test_update_none_cases(ears_home):
    assert state.update(lambda s: s) is None
    state.write(make())
    before = (home() / "state.json").read_text()
    assert state.update(lambda s: None) is None
    assert (home() / "state.json").read_text() == before


def test_live_defaults_on_and_round_trips(ears_home):
    assert make().live is True
    state.write(make(live=False))
    assert state.read().live is False


def test_old_state_file_without_live_still_reads(ears_home):
    d = {"pid": os.getpid(), "session": "/tmp/s", "started_at": 1000.0, "stopped_at": None,
         "mode": "both", "local_only": False, "owner": None, "attached": [], "error": None}
    (home() / "state.json").write_text(json.dumps(d))
    s = state.read()
    assert s is not None and s.live is True


def test_bad_live_value_is_ignored_not_fatal(ears_home):
    d = {"pid": os.getpid(), "session": "/tmp/s", "started_at": 1000.0, "stopped_at": None,
         "mode": "both", "local_only": False, "owner": None, "attached": [], "error": None,
         "live": "yes"}
    (home() / "state.json").write_text(json.dumps(d))
    s = state.read()
    assert s is not None and s.live is True


def test_paused_defaults_and_bad_value(ears_home):
    import json as _json

    state.write(state.State(pid=1, session="/s", started_at=1.0))
    s = state.read()
    assert s.paused is False and s.paused_at is None
    d = _json.loads((ears_home / "state.json").read_text())
    d["paused"] = "yes"
    d["paused_at"] = "noon"
    (ears_home / "state.json").write_text(_json.dumps(d))
    s = state.read()
    assert s is not None and s.paused is False and s.paused_at is None


def test_features_round_trip_and_bad_values_are_dropped(ears_home):
    state.write(state.State(pid=1, session="/s", started_at=1.0, features=["pause"]))
    assert state.read().features == ["pause"]
    d = json.loads((ears_home / "state.json").read_text())
    d["features"] = "pause"
    (ears_home / "state.json").write_text(json.dumps(d))
    assert state.read().features is None
    d.pop("features")
    (ears_home / "state.json").write_text(json.dumps(d))
    assert state.read().features is None  # written by an older ears
