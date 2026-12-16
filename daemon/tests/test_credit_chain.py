import json
import time
from pathlib import Path

import pytest

from ears import config
from ears.credit import Ledger
from ears.providers.base import ProviderError
from ears.providers.chain import EngineChain


class Fake:
    def __init__(self, name):
        self.name = name


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def build(ears_home, local_only=False, has_key=lambda n: True, clock=None, ledger=None):
    made = []

    def make(name):
        p = Fake(name)
        made.append(p)
        return p

    ledger = ledger or Ledger()
    chain = EngineChain(
        ["elevenlabs", "whisper_local"],
        local_only,
        make,
        ledger,
        has_key,
        clock or Clock(),
    )
    return chain, ledger, made


def test_local_only_never_uses_cloud(ears_home):
    chain, _, made = build(ears_home, local_only=True)
    assert chain.current().name == "whisper_local"
    assert [p.name for p in made] == ["whisper_local"]


def test_exhausted_cloud_skipped(ears_home):
    ledger = Ledger()
    ledger.add("elevenlabs", 150 * 60)
    assert ledger.exhausted("elevenlabs")
    chain, _, _ = build(ears_home, ledger=ledger)
    assert chain.current().name == "whisper_local"


def test_warning_at_80_percent(ears_home):
    ledger = Ledger()
    ledger.add("elevenlabs", 119 * 60)
    assert ledger.warning("elevenlabs") is None
    ledger.add("elevenlabs", 1 * 60)
    assert ledger.fraction_used("elevenlabs") == pytest.approx(0.8)
    assert "80%" in ledger.warning("elevenlabs")
    assert not ledger.exhausted("elevenlabs")


def test_auth_error_moves_to_next_for_session(ears_home):
    clock = Clock()
    chain, _, _ = build(ears_home, clock=clock)
    assert chain.current().name == "elevenlabs"
    import asyncio

    nxt = asyncio.run(chain.on_error(ProviderError("bad key", kind="auth")))
    assert nxt.name == "whisper_local"
    clock.t += 10_000
    assert chain.current().name == "whisper_local"


def test_network_error_falls_back_then_retries_after_60s(ears_home):
    import asyncio

    clock = Clock()
    chain, _, _ = build(ears_home, clock=clock)
    cloud = chain.current()
    local = asyncio.run(chain.on_error(ProviderError("drop", kind="network")))
    assert local.name == "whisper_local"
    assert chain.take_retired() == [cloud]
    clock.t += 59
    assert chain.current() is local
    clock.t += 2
    again = chain.current()
    assert again.name == "elevenlabs" and again is not cloud
    assert chain.take_retired() == [local]


def test_missing_key_skips_engine(ears_home):
    chain, _, _ = build(ears_home, has_key=lambda n: False)
    assert chain.current().name == "whisper_local"


def test_local_is_never_charged(ears_home):
    chain, ledger, _ = build(ears_home, local_only=True)
    chain.current()
    chain.record(3600)
    assert ledger.used_minutes("whisper_local") == 0
    assert ledger.trial_minutes("whisper_local") is None
    assert ledger.fraction_used("whisper_local") is None
    assert not ledger.exhausted("whisper_local")


def test_current_is_stable_and_exhaustion_midsession_switches(ears_home):
    chain, ledger, made = build(ears_home)
    a = chain.current()
    assert chain.current() is a and len(made) == 1
    chain.record(149 * 60)
    assert chain.current() is a
    chain.record(60)
    assert "switch" in chain.warning().lower()
    b = chain.current()
    assert b.name == "whisper_local"
    assert chain.take_retired() == [a]


def test_ledger_persists_and_override(ears_home):
    Ledger().add("elevenlabs", 600)
    cfg = config.load()
    cfg.trial_minutes = {"elevenlabs": 20}
    config.save(cfg)
    l2 = Ledger()
    assert l2.used_minutes("elevenlabs") == pytest.approx(10)
    assert l2.trial_minutes("elevenlabs") == 20
    assert l2.fraction_used("elevenlabs") == pytest.approx(0.5)


def test_monthly_window_and_corrupt_file(ears_home):
    now = [100 * 86400.0]
    l = Ledger(clock=lambda: now[0])
    l.add("elevenlabs", 600)
    now[0] += 31 * 86400
    assert l.used_minutes("elevenlabs") == 0
    (ears_home / "usage.json").write_text("{not json")
    l2 = Ledger()
    assert l2.used_minutes("elevenlabs") == 0
    assert l2.load_warning and "usage" in l2.load_warning.lower()


def test_zero_limit_fails_closed(ears_home):
    l = Ledger(minutes={"elevenlabs": 0})
    assert l.exhausted("elevenlabs")
    assert l.fraction_used("elevenlabs") == float("inf")
    assert l.warning("elevenlabs")
    chain, _, _ = build(ears_home, ledger=l)
    assert chain.current().name == "whisper_local"


def test_two_ledgers_sum_usage(ears_home):
    a, b = Ledger(), Ledger()
    a.add("elevenlabs", 60)
    b.add("elevenlabs", 120)
    a.add("elevenlabs", 60)
    a.flush()
    b.flush()
    a.flush()
    c = Ledger()
    assert c.used_minutes("elevenlabs") == pytest.approx(4)
    assert not list(ears_home.glob("*.tmp"))


def test_flush_oserror_keeps_counting(ears_home, monkeypatch):
    l = Ledger()
    with monkeypatch.context() as m:
        m.setattr("os.replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
        l.add("elevenlabs", 600)
        assert l.used_minutes("elevenlabs") == pytest.approx(10)
        assert "disk full" in l.warning("elevenlabs")
    l.flush()
    assert Ledger().used_minutes("elevenlabs") == pytest.approx(10)


def test_make_failure_keeps_state_consistent(ears_home):
    calls = {"n": 0}

    def make(name):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return Fake(name)

    clock = Clock()
    chain = EngineChain(["elevenlabs", "whisper_local"], False, make, Ledger(), lambda n: True, clock)
    cloud = chain.current()
    chain.record(150 * 60)
    with pytest.raises(RuntimeError):
        chain.current()
    assert chain.take_retired() == []
    local = chain.current()
    assert local.name == "whisper_local"
    assert chain.take_retired() == [cloud]


def test_local_error_recorded_and_no_engine_error(ears_home):
    import asyncio

    from ears.providers.chain import NoEngineError

    clock = Clock()
    chain, _, _ = build(ears_home, has_key=lambda n: False, clock=clock)
    local = chain.current()
    assert not chain.degraded
    assert asyncio.run(chain.on_error(ProviderError("x", kind="network"))) is local
    assert chain.degraded and chain.local_failed_at == clock.t
    with pytest.raises(NoEngineError) as ei:
        asyncio.run(chain.on_error(ProviderError("gone", kind="quota")))
    assert ei.value.kind == "other"


def test_stale_instance_error_ignored(ears_home):
    import asyncio

    chain, _, _ = build(ears_home)
    old = chain.current()
    chain.record(150 * 60)
    new = chain.current()
    assert new is not old
    got = asyncio.run(chain.on_error(ProviderError("late", kind="auth"), instance=old))
    assert got is new and not chain.degraded


def test_chain_warning_includes_load_warning(ears_home):
    (ears_home / "usage.json").write_text("{bad")
    chain, _, _ = build(ears_home)
    assert "unreadable" in chain.warning()


def test_adopt_keeps_running_local_after_failed_cloud_retry(ears_home):
    import asyncio

    clock = Clock()
    chain, _, made = build(ears_home, clock=clock)
    c1 = chain.current()
    l1 = asyncio.run(chain.on_error(ProviderError("drop", kind="network"), instance=c1))
    clock.t += 61
    c2 = chain.current()  # retry: a new cloud instance, l1 parked
    assert c2.name == "elevenlabs" and c2 is not c1
    l2 = asyncio.run(chain.on_error(ProviderError("still down", kind="network"), instance=c2))
    assert l2.name == "whisper_local" and l2 is not l1
    chain.adopt(l1)
    assert chain.current() is l1
    retired = chain.take_retired()
    assert l1 not in retired and c2 in retired and l2 in retired
    clock.t += 59  # cloud's new 60 s block is still in place
    assert chain.current() is l1
    assert chain.record(5) is None and chain._ledger.used_minutes("elevenlabs") == 0
    clock.t += 2
    assert chain.current().name == "elevenlabs"
    assert chain.take_retired() == [l1]
    assert len(made) == 5


@pytest.mark.parametrize("bad", ["{not json", '{"entries": 5}'])
def test_flush_keeps_unreadable_file_and_pending(ears_home, bad):
    path = ears_home / "usage.json"
    l = Ledger()
    path.write_text(bad)  # someone else wrote it badly after we loaded
    l.add("elevenlabs", 600)
    l.flush()
    assert path.read_text() == bad  # never overwritten with only our entries
    assert l.used_minutes("elevenlabs") == pytest.approx(10)  # still counted
    assert l.io_warning and "not overwriting" in l.io_warning


def test_flush_read_oserror_keeps_file(ears_home, monkeypatch):
    path = ears_home / "usage.json"
    path.write_text(json.dumps({"entries": {"elevenlabs": [[time.time(), 60.0]]}}))
    l = Ledger()
    before = path.read_text()
    real = Path.read_text

    def boom(self, *a, **k):
        if self == path:
            raise OSError("EIO")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", boom)
    l.add("elevenlabs", 120)  # the first add flushes at once
    l.flush()
    monkeypatch.undo()
    assert path.read_text() == before
    assert l.io_warning
    assert l.used_minutes("elevenlabs") == pytest.approx(3)
