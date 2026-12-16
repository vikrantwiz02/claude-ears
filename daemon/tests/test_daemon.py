"""Recording daemon tests: fake capture (WAV -> frames) and scripted providers."""

import asyncio
import json
import os
import re
import signal
import sys
import time
from pathlib import Path

import httpx
import numpy as np
import pytest
import soundfile as sf

from ears import daemon, events, romanize, state, vad
from ears.credit import Ledger
from ears.providers import whisper_local
from ears.providers.base import Final, ProviderError
from ears.providers.elevenlabs import TimeMap

FIXTURES = Path(__file__).parent / "fixtures"
FAKE = Path(__file__).parent / "fake_capture.py"
RATE = 16000
EN = (FIXTURES / "en.txt").read_text().strip()
HI = (FIXTURES / "hi.txt").read_text().strip()
JA = (FIXTURES / "ja.txt").read_text().strip()
HI_ROMAN = "kal ki meeting mein hum naya design dikhayenge."


# --- helpers -----------------------------------------------------------------


def _wav(path: Path, parts: list) -> Path:
    """Build a 16 kHz WAV from fixture names and float seconds of silence."""
    chunks = []
    for p in parts:
        if isinstance(p, str):
            data, sr = sf.read(FIXTURES / f"{p}.wav", dtype="int16")
            assert sr == RATE
            chunks.append(data)
        else:
            chunks.append(np.zeros(int(p * RATE), dtype=np.int16))
    sf.write(path, np.concatenate(chunks), RATE, subtype="PCM_16")
    return path


def _tone(path: Path, seconds: float) -> Path:
    t = np.arange(int(seconds * RATE)) / RATE
    sf.write(path, (np.sin(2 * np.pi * 440 * t) * 5000).astype(np.int16), RATE)
    return path


def _capture(*args) -> list[str]:
    return [sys.executable, str(FAKE), *map(str, args)]


class FakeProvider:
    """Scripted LiveProvider with a simple energy VAD (one Final per voiced run).

    script items, one per segment in order: (text, lang[, speaker]) or a
    ProviderError (emitted with the segment's span, like LocalLive). After the
    script runs out, segments produce nothing. fail_mid: emit a network error
    once this many seconds of a segment were received (from segment number
    fail_from on); with raise_on_send the instance then refuses audio, like
    the ElevenLabs client. Every accepted send is recorded as (t, bytes).
    """

    WIN = 320  # 20 ms
    MIN_SILENCE = 20  # windows (0.4 s)
    THRESHOLD = 300

    def __init__(self, name, script=(), fail_mid=None, raise_on_send=True, start_error=None,
                 fail_from=0):
        self.name = name
        self.fail_from = fail_from
        self.segments = 0
        self.sends: list[tuple[float, int]] = []
        self.close_calls = 0
        self.script = list(script)
        self.fail_mid = fail_mid
        self.raise_on_send = raise_on_send
        self.start_error = start_error
        self.q: asyncio.Queue = asyncio.Queue()
        self.t0 = None
        self.n = 0  # samples consumed
        self.buf = b""
        self.seg_start = None
        self.last_voiced = 0
        self.silence = 0
        self.received = 0  # bytes
        self.first_t = None
        self.dead = None
        self.started = False
        self.closed = False
        self.tmap = TimeMap()

    async def start(self, lang_hints):
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    async def send(self, pcm, t):
        if self.dead is not None and self.raise_on_send:
            raise ProviderError(str(self.dead), kind=self.dead.kind)
        if self.t0 is None:
            self.t0 = self.first_t = t
        self.tmap.add(t, len(pcm))  # audio with gaps (speech only): times via runs
        self.sends.append((t, len(pcm)))
        self.received += len(pcm)
        self.buf += pcm
        step = self.WIN * 2
        while len(self.buf) >= step:
            w = np.frombuffer(self.buf[:step], "<i2").astype(float)
            self.buf = self.buf[step:]
            voiced = np.sqrt((w**2).mean()) > self.THRESHOLD
            start = self.n
            self.n += self.WIN
            if self.seg_start is None:
                if voiced:
                    self.seg_start, self.last_voiced, self.silence = start, self.n, 0
                continue
            if voiced:
                self.last_voiced, self.silence = self.n, 0
            else:
                self.silence += 1
            if (
                self.fail_mid is not None
                and self.dead is None
                and self.segments >= self.fail_from
                and (self.n - self.seg_start) / RATE >= self.fail_mid
            ):
                self.dead = ProviderError("connection lost", kind="network")
                self.q.put_nowait(self.dead)
                if self.raise_on_send:
                    raise ProviderError("connection lost", kind="network")
            if self.silence >= self.MIN_SILENCE:
                self._emit(self.seg_start, self.last_voiced)
                self.seg_start = None

    def _emit(self, a, b):
        if self.dead is not None or (b - a) < RATE // 10:
            return
        self.segments += 1
        start, end = self.tmap.to_session(a / RATE), self.tmap.to_session(b / RATE, end=True)
        if not self.script:
            return
        item = self.script.pop(0)
        if isinstance(item, ProviderError):
            item.start, item.end = start, end
            self.q.put_nowait(item)
            return
        text, lang, *rest = item
        self.q.put_nowait(
            Final(text=text, start=start, end=end, lang=lang, speaker=rest[0] if rest else None)
        )

    async def finals(self):
        while True:
            item = await self.q.get()
            if item is None:
                return
            if isinstance(item, ProviderError):
                raise item
            yield item

    async def close(self):
        if self.seg_start is not None:
            self._emit(self.seg_start, max(self.last_voiced, self.seg_start))
            self.seg_start = None
        self.closed = True
        self.close_calls += 1
        self.q.put_nowait(None)


def _contiguous(sends) -> bool:
    return all(
        abs(t2 - (t1 + n1 / 2 / RATE)) < 1e-6 for (t1, n1), (t2, _) in zip(sends, sends[1:])
    )


class EnergySegmenter:
    """Stand-in for vad.Segmenter in gap fills: voiced runs by RMS (no model)."""

    def __init__(self):
        self.t0 = None
        self.audio = b""

    def feed(self, pcm, t):
        if self.t0 is None:
            self.t0 = t
        self.audio += pcm
        return []

    def flush(self):
        x = np.frombuffer(self.audio[: len(self.audio) // 640 * 640], "<i2").astype(float)
        voiced = np.sqrt((x.reshape(-1, 320) ** 2).mean(1)) > 300 if len(x) else []
        out, start, quiet = [], None, 0
        for i, v in enumerate(list(voiced) + [False] * 20):
            if v:
                start = i if start is None else start
                quiet = 0
            elif start is not None:
                quiet += 1
                if quiet >= 20:
                    a, b = start * 320, (i - quiet + 1) * 320
                    out.append((self.t0 + a / RATE, self.t0 + b / RATE, self.audio[a * 2 : b * 2]))
                    start = None
        return out


class FakeWhisper:
    def __init__(self, fail_times=0, text=EN, lang="en"):
        self.fail_times = fail_times
        self.text, self.lang = text, lang
        self.calls: list[int] = []
        self.ensure_calls = 0

    async def ensure_running(self):
        self.ensure_calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ProviderError("whisper-server not running")
        return 1

    async def transcribe(self, pcm, hints):
        self.calls.append(len(pcm))
        return self.text, self.lang


class Maker:
    """make_provider: builds providers from per-name factories, keeps them."""

    def __init__(self, **factories):
        self.factories = factories
        self.made: list = []

    def __call__(self, name):
        p = self.factories[name]()
        self.made.append(p)
        return p

    def of(self, name):
        return [p for p in self.made if p.name == name]


def _rows(session: Path) -> list[dict]:
    path = session / "live.jsonl"
    if not path.exists():
        return []
    return [json.loads(r) for r in path.read_text().splitlines() if r.strip()]


async def _until(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


@pytest.fixture
def session(ears_home, tmp_path):
    s = tmp_path / "session"
    s.mkdir()
    state.write(state.State(pid=os.getpid(), session=str(s), started_at=time.time()))
    return s


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(daemon, "RETRY_S", 0.2)
    monkeypatch.setattr(daemon, "ROMANIZE_EVERY", 0.1)
    monkeypatch.setattr(daemon, "RESTART_BACKOFF", (0.01, 0.01, 0.01))
    monkeypatch.setattr(daemon, "_new_segmenter", EnergySegmenter)
    monkeypatch.setattr(daemon, "_new_gate", _no_gate)  # tests that gate install one


def _no_gate():
    raise RuntimeError("no speech detector in this test")


def _energy_prob(window) -> float:
    return 1.0 if float(np.sqrt((window ** 2).mean())) > 300 / 32768 else 0.0


@pytest.fixture
def gates(monkeypatch):
    """Model-free speech gates (loud = speech); the list collects them per source."""
    made = []

    def make():
        g = vad.SpeechGate(prob=_energy_prob)
        made.append(g)
        return g

    monkeypatch.setattr(daemon, "_new_gate", make)
    return made


@pytest.fixture(autouse=True)
def no_claude(monkeypatch):
    """Never call the real claude CLI from daemon tests."""

    async def fake_each(texts):
        return [HI_ROMAN if romanize.needs_romanizing(t) else t for t in texts], [True] * len(texts)

    async def fake(texts):
        out, oks = await fake_each(texts)
        return out, all(oks)

    monkeypatch.setattr(romanize, "romanize_each", fake_each)
    monkeypatch.setattr(romanize, "romanize_batch", fake)


def _local(*script, **kw):
    return lambda: FakeProvider("whisper_local", script, **kw)


async def _run(session, cmd, make, timeout=15, local_only=False, **kw):
    return await asyncio.wait_for(
        daemon.run(session, "both", local_only, cmd, make, **kw), timeout
    )


async def _run_until(session, cmd, make, cond, **kw):
    """Run with a holding capture; stop once cond() is true. Returns rc."""
    stop = asyncio.Event()
    task = asyncio.create_task(_run(session, cmd, make, stop_event=stop, **kw))
    try:
        await _until(lambda: task.done() or cond())
    finally:
        stop.set()
    return await task


# --- required tests ----------------------------------------------------------


async def test_end_to_end_with_fakes(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en", 4.0])
    sysw = _wav(tmp_path / "sys.wav", [4.5, "ja", 1.0])
    scripts = iter([[(EN, "en")], [(JA, "ja")]])
    make = Maker(whisper_local=lambda: FakeProvider("whisper_local", next(scripts)))
    rc = await _run_until(
        session, _capture("--hold", mic, sysw), make, lambda: len(_rows(session)) >= 2
    )
    assert rc == 0
    lines = events.latest(session)
    assert [(l.speaker, l.lang, l.text) for l in lines] == [("You", "en", EN), ("Others", "ja", JA)]
    you, others = lines
    assert you.status == others.status == "live"
    assert you.provider == "whisper_local"
    assert 0 <= you.start < 1.0 and others.start >= 4.3
    assert you.id != others.id
    md = (session / "transcript.md").read_text().splitlines()
    assert md[0].startswith("[00:00:00] You (en): Let's move")
    assert md[1].startswith("[00:00:04] Others (ja): 来週")
    status = json.loads((session / "status.json").read_text())
    assert status["sources"]["mic"]["engine"] == "whisper_local"
    assert status["sources"]["system"]["engine"] == "whisper_local"
    assert "updated_at" in status
    st = state.read()
    assert st.stopped_at is not None and st.error is None
    assert (session / "audio-mic.flac").exists() and (session / "audio-system.flac").exists()


@pytest.mark.parametrize("ok,status", [(True, "final"), (False, "uncorrected")])
async def test_hindi_line_gets_romanized_revision(session, tmp_path, monkeypatch, ok, status):
    calls = []

    async def fake(texts):
        calls.append(list(texts))
        return [HI_ROMAN for _ in texts], [ok] * len(texts)

    monkeypatch.setattr(romanize, "romanize_each", fake)
    mic = _wav(tmp_path / "mic.wav", ["hi", 1.0])
    make = Maker(whisper_local=_local((HI, "hi")))
    rc = await _run(session, _capture(mic), make)
    assert rc == 0
    rows = _rows(session)
    assert [(r["rev"], r["text"], r["status"]) for r in rows] == [
        (0, HI, "live"),
        (1, HI_ROMAN, status),
    ]
    assert rows[0]["id"] == rows[1]["id"]
    assert calls == [[HI]]
    md = (session / "transcript.md").read_text()
    assert HI_ROMAN in md and not romanize.needs_romanizing(md)


@pytest.mark.parametrize("raise_on_send", [True, False], ids=["send-raises", "finals-only"])
async def test_network_error_resends_audio_to_local(session, tmp_path, raise_on_send):
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    make = Maker(
        elevenlabs=lambda: FakeProvider("elevenlabs", fail_mid=1.0, raise_on_send=raise_on_send),
        whisper_local=_local((EN, "en")),
    )
    ledger = Ledger(path=session.parent / "usage.json", minutes={})
    rc = await _run(
        session, _capture(mic), make, has_key=lambda n: n == "elevenlabs", ledger=ledger
    )
    assert rc == 0
    lines = events.latest(session)
    assert [(l.text, l.provider, l.speaker) for l in lines] == [(EN, "whisper_local", "You")]
    assert lines[0].start < 1.0
    cloud, = make.of("elevenlabs")
    local, = make.of("whisper_local")
    assert cloud.closed and local.closed
    assert local.first_t == 0.0  # re-sent from the last final's end (none yet: 0)
    assert _contiguous(local.sends) and _contiguous(cloud.sends)
    # local got every sample of the session once: the replay plus the live rest
    assert sum(n for _, n in local.sends) == sf.info(str(session / "audio-mic.flac")).frames * 2
    assert ledger.used_minutes("elevenlabs") > 0  # cloud audio was charged
    assert json.loads((session.parent / "usage.json").read_text())["entries"]["elevenlabs"]


async def test_local_failure_writes_pending_then_fills(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0, "ja", 1.0])
    make = Maker(whisper_local=_local(ProviderError("whisper-server died"), (JA, "ja")))
    whisper = FakeWhisper(fail_times=1, text=EN, lang="en")
    stop = asyncio.Event()
    task = asyncio.create_task(
        _run(session, _capture("--hold", mic), make, whisper=whisper, stop_event=stop)
    )
    try:
        await _until(lambda: any(r["status"] == "final" and r["rev"] == 1 for r in _rows(session)))
    finally:
        stop.set()
    assert await task == 0
    rows = _rows(session)
    pending = [r for r in rows if r["status"] == "pending"]
    assert len(pending) == 1
    pid = pending[0]["id"]
    filled = [r for r in rows if r["id"] == pid and r["status"] == "final"]
    assert len(filled) == 1 and filled[0]["rev"] == pending[-1]["rev"] + 1
    assert filled[0]["text"] == EN and filled[0]["lang"] == "en"
    assert rows.index(pending[0]) < rows.index(filled[0])
    span = pending[0]["end"] - pending[0]["start"]
    assert len(whisper.calls) == 1 and 3.0 * RATE * 2 < whisper.calls[0] <= span * RATE * 2 + 4
    assert whisper.ensure_calls >= 2  # failed once, retried
    texts = [l.text for l in events.latest(session)]
    assert texts == [EN, JA]  # the later segment was not lost
    assert "pending" not in (session / "transcript.md").read_text()


@pytest.mark.parametrize(
    "code,phrase",
    [(2, "Microphone"), (3, "Screen"), (4, "not supported")],
)
async def test_capture_permission_denied_sets_error(session, code, phrase):
    cmd = [sys.executable, "-c", f"import sys; sys.exit({code})"]
    rc = await _run(session, cmd, Maker(whisper_local=_local()))
    assert rc == code
    st = state.read()
    assert st.error and phrase in st.error
    assert st.stopped_at is not None
    assert json.loads((session / "status.json").read_text())["error"] == st.error


async def test_capture_permission_error_names_terminal_app(session, monkeypatch):
    monkeypatch.setenv("TERM_PROGRAM", "vscode")
    cmd = [sys.executable, "-c", "import sys; sys.exit(3)"]
    assert await _run(session, cmd, Maker(whisper_local=_local())) == 3
    err = state.read().error
    assert "Visual Studio Code" in err and "Screen & System Audio Recording" in err


async def test_sigterm_flushes_and_marks_stopped(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en"])  # no trailing pause: only a flush ends it
    make = Maker(whisper_local=_local((EN, "en")))
    task = asyncio.create_task(_run(session, _capture("--hold", mic), make))
    await _until(lambda: make.made and make.made[0].received >= 3.8 * RATE * 2)
    assert not _rows(session)
    os.kill(os.getpid(), signal.SIGTERM)
    assert await task == 0
    assert [l.text for l in events.latest(session)] == [EN]
    assert make.made[0].closed
    assert EN in (session / "transcript.md").read_text()
    st = state.read()
    assert st.stopped_at is not None and st.error is None


async def test_silence_writes_no_lines(session, tmp_path, silero_model):
    rng = np.random.default_rng(0)
    quiet = (rng.normal(0, 20, 4 * RATE)).astype(np.int16)
    mic = tmp_path / "quiet.wav"
    sf.write(mic, quiet, RATE, subtype="PCM_16")
    asked = []

    def handler(request):
        asked.append(request)
        return httpx.Response(200, json={"text": "hallucination", "detected_language": "en"})

    def local():
        server = whisper_local.WhisperServer(
            Path("unused"), transport=httpx.MockTransport(handler)
        )

        async def running():
            return 1

        server.ensure_running = running
        return whisper_local.LocalLive(server=server)

    make = Maker(whisper_local=local)
    rc = await _run(session, _capture(mic, mic), make)
    assert rc == 0
    assert _rows(session) == []
    assert asked == []  # the real Segmenter never cut a segment
    assert (session / "transcript.md").read_text() == ""


# --- more behaviour ----------------------------------------------------------


async def test_local_live_provider_through_daemon(session, tmp_path, silero_model):
    mic = _wav(tmp_path / "mic.wav", [0.5, "en", 1.5])

    def handler(request):
        return httpx.Response(200, json={"text": EN, "detected_language": "english"})

    def local():
        server = whisper_local.WhisperServer(Path("unused"), transport=httpx.MockTransport(handler))

        async def running():
            return 1

        server.ensure_running = running
        return whisper_local.LocalLive(server=server)

    rc = await _run(session, _capture(mic), Maker(whisper_local=local))
    assert rc == 0
    lines = events.latest(session)
    assert [(l.text, l.lang, l.speaker, l.provider) for l in lines] == [
        (EN, "en", "You", "whisper_local")
    ]
    assert 0.3 <= lines[0].start < 1.2


async def test_speaker_ids_map_to_others_n(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    sysw = _wav(tmp_path / "sys.wav", ["en", 1.0, "ja", 1.0, "en", 1.0])
    scripts = iter([
        [(EN, "en", "spk_9")],
        [("one", "en", "spk_b"), ("two", "ja", "spk_a"), ("three", "en", "spk_b")],
    ])
    make = Maker(whisper_local=lambda: FakeProvider("whisper_local", next(scripts)))
    assert await _run(session, _capture(mic, sysw), make) == 0
    got = {l.text: l.speaker for l in events.latest(session)}
    assert got == {EN: "You", "one": "Others-1", "two": "Others-2", "three": "Others-1"}
    ids = [l.id for l in events.latest(session)]
    assert len(ids) == len(set(ids))


async def test_capture_restart_pads_gap_and_marks_it(session, tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "RESTART_BACKOFF", (1.0, 1.0, 1.0))
    mic = _tone(tmp_path / "tone.wav", 0.2)
    mic2 = _wav(tmp_path / "mic2.wav", ["en", 1.0])
    flag = tmp_path / "ran-once"
    # first run: tone then exit 5; second run (flag exists): en.wav, exit 0
    script = (
        "import os, subprocess, sys\n"
        f"first = not os.path.exists({str(flag)!r})\n"
        f"wav = {str(mic)!r} if first else {str(mic2)!r}\n"
        f"sys.exit(subprocess.call([sys.executable, {str(FAKE)!r}, '--exit-code', '5',"
        f" '--exit-once', {str(flag)!r}, wav]))\n"
    )
    make = Maker(whisper_local=_local(("beep", "en"), (EN, "en")))
    rc = await _run(session, [sys.executable, "-c", script], make)
    assert rc == 0
    lines = events.latest(session)
    gap = [l for l in lines if l.provider == "ears"]
    assert len(gap) == 1
    g = gap[0]
    assert re.fullmatch(r"\(no audio for \d+:\d\d — recorder restarted\)", g.text)
    assert g.status == "final" and g.speaker == "You"
    assert g.end - g.start >= 0.7  # zero-padded up to wall clock
    en = [l for l in lines if l.text == EN][0]
    assert en.start >= g.end - 0.05
    flac = sf.info(str(session / "audio-mic.flac"))
    assert flac.duration >= g.end + 3.8


async def test_capture_keeps_failing_stops_with_error(session):
    cmd = [sys.executable, "-c", "import sys; sys.exit(5)"]
    rc = await _run(session, cmd, Maker(whisper_local=_local()))
    assert rc == 5
    st = state.read()
    assert st.stopped_at is not None and "restart" in st.error


async def test_no_engine_writes_pending_and_fills(session, tmp_path):
    """Local cannot start (and no cloud): audio becomes a pending gap, filled later."""
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    make = Maker(whisper_local=_local(start_error=ProviderError("model missing", kind="quota")))
    whisper = FakeWhisper(text=EN)
    stop = asyncio.Event()
    task = asyncio.create_task(
        _run(session, _capture("--hold", mic), make, whisper=whisper, stop_event=stop)
    )
    try:
        await _until(lambda: any(r["status"] == "final" for r in _rows(session)))
    finally:
        stop.set()
    assert await task == 0
    rows = _rows(session)
    assert rows[0]["status"] == "pending" and rows[0]["start"] == 0.0
    final = [r for r in rows if r["status"] == "final"]
    assert final[0]["id"] == rows[0]["id"] and final[0]["text"] == EN
    assert final[0]["end"] >= 4.8
    status = json.loads((session / "status.json").read_text())
    assert status["sources"]["mic"]["engine"] is None


async def test_make_raising_plain_exception_is_retried(session, tmp_path):
    """make() may raise anything; the source waits in a pending gap and retries."""
    calls = []

    def make(name):
        calls.append(name)
        if len(calls) == 1:
            raise RuntimeError("model file locked")
        return FakeProvider("whisper_local", [("later", "en")])

    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    whisper = FakeWhisper(text=EN)
    stop = asyncio.Event()
    task = asyncio.create_task(
        _run(session, _capture("--hold", mic), make, whisper=whisper, stop_event=stop)
    )
    try:
        await _until(lambda: len(calls) >= 2 and any(r["status"] == "final" for r in _rows(session)))
    finally:
        stop.set()
    assert await task == 0
    rows = _rows(session)
    assert rows[0]["status"] == "pending"
    assert any(r["id"] == rows[0]["id"] and r["text"] == EN for r in rows)
    status = json.loads((session / "status.json").read_text())
    assert status["sources"]["mic"]["engine"] == "whisper_local"


async def test_cloud_comes_back_after_retry(session, tmp_path):
    """After a network error the source runs on local; once the chain's retry
    window passes, the next final boundary swaps back to the cloud engine."""
    now = [0.0]
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0, "ja", 1.0, "en", 1.0])
    clouds = iter([
        FakeProvider("elevenlabs", fail_mid=1.0),
        FakeProvider("elevenlabs", [("third", "en")]),
    ])

    class Local(FakeProvider):
        def _emit(self, a, b):
            now[0] += 120  # the chain's 60 s retry window passes before this final
            super()._emit(a, b)

    make = Maker(
        elevenlabs=lambda: next(clouds),
        whisper_local=lambda: Local("whisper_local", [("first", "en"), ("second", "ja")]),
    )

    def clock():
        return time.monotonic() + now[0]

    rc = await _run(
        session, _capture(mic), make,
        has_key=lambda n: n == "elevenlabs",
        ledger=Ledger(path=session.parent / "usage.json", minutes={}),
        clock=clock,
    )
    assert rc == 0
    got = [(l.text, l.provider) for l in events.latest(session)]
    assert got[0] == ("first", "whisper_local")
    assert ("third", "elevenlabs") in got
    assert all(p.closed for p in make.made)


async def test_partial_last_line_gets_newline(session, tmp_path):
    (session / "live.jsonl").write_text('{"id": "x", "rev": 0')
    cmd = [sys.executable, "-c", "import sys; sys.exit(3)"]
    await _run(session, cmd, Maker(whisper_local=_local()))
    assert (session / "live.jsonl").read_text().endswith("\n")


async def test_session_without_state_still_runs(ears_home, tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    rc = await _run(s, _capture(mic), Maker(whisper_local=_local((EN, "en"))))
    assert rc == 0 and state.read() is None
    assert [l.text for l in events.latest(s)] == [EN]


# --- fix round 1 ---------------------------------------------------------------


async def test_failed_cloud_retry_keeps_same_local(session, tmp_path):
    """Cloud blocked -> retry at a final boundary fails to start -> the running
    local instance stays held: no second local started, never closed early."""
    now = [0.0]
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0, "ja", 1.0, "en", 1.0])

    class Local(FakeProvider):
        def _emit(self, a, b):
            now[0] += 120  # the cloud's 60 s block has passed by this final
            super()._emit(a, b)

    def cloud():
        if not make.of("elevenlabs"):
            return FakeProvider("elevenlabs", fail_mid=1.0)
        return FakeProvider("elevenlabs", start_error=ProviderError("offline", kind="network"))

    make = Maker(
        elevenlabs=cloud,
        whisper_local=lambda: Local("whisper_local", [("first", "en"), ("second", "ja"), ("third", "en")]),
    )
    rc = await _run(
        session, _capture(mic), make,
        has_key=lambda n: n == "elevenlabs",
        ledger=Ledger(path=session.parent / "usage.json", minutes={}),
        clock=lambda: time.monotonic() + now[0],
    )
    assert rc == 0
    assert [(l.text, l.provider) for l in events.latest(session)] == [
        ("first", "whisper_local"), ("second", "whisper_local"), ("third", "whisper_local"),
    ]
    locals_ = make.of("whisper_local")
    started = [p for p in locals_ if p.started]
    assert len(started) == 1
    held = started[0]
    assert held.close_calls == 1  # only at stop
    assert all(p.close_calls == 1 for p in locals_)  # unstarted extras closed too
    assert _contiguous(held.sends)
    # at least one retry really happened (a slow machine may fit only one in)
    assert len(make.of("elevenlabs")) >= 2
    assert not any(c.started for c in make.of("elevenlabs")[1:])


async def test_background_tasks_survive_exceptions(session, tmp_path, monkeypatch):
    real_status, real_fill = daemon._Daemon._write_status, daemon._Daemon._fill
    boom = {"status": 3, "fill": 1}

    def status(self):
        if boom["status"] > 0:
            boom["status"] -= 1
            raise RuntimeError("status boom")
        real_status(self)

    async def fill(self):
        if boom["fill"] > 0:
            boom["fill"] -= 1
            raise RuntimeError("fill boom")
        await real_fill(self)

    monkeypatch.setattr(daemon._Daemon, "_write_status", status)
    monkeypatch.setattr(daemon._Daemon, "_fill", fill)
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0, "ja", 1.0])
    make = Maker(whisper_local=_local(ProviderError("whisper-server died"), (JA, "ja")))
    rc = await _run_until(
        session, _capture("--hold", mic), make,
        lambda: any(r["rev"] == 1 and r["status"] == "final" for r in _rows(session))
        and (session / "status.json").exists(),
        whisper=FakeWhisper(text=EN),
    )
    assert rc == 0
    assert boom == {"status": 0, "fill": 0}
    assert [l.text for l in events.latest(session)] == [EN, JA]


async def test_failing_source_flush_still_ends_promptly(session, tmp_path, monkeypatch):
    async def bad_finish(self):
        raise RuntimeError("flush boom")

    monkeypatch.setattr(daemon._Source, "_finish", bad_finish)
    mic = _wav(tmp_path / "mic.wav", ["hi", 1.0])
    t = time.monotonic()
    rc = await _run(session, _capture(mic), Maker(whisper_local=_local((HI, "hi"))))
    assert rc == 0 and time.monotonic() - t < 5
    rows = _rows(session)
    assert [r["text"] for r in rows if r["status"] != "pending"] == [HI, HI_ROMAN]
    # the failed flush never checked the end: it is marked pending, not dropped
    tail, = [r for r in rows if r["status"] == "pending"]
    assert tail["end"] == pytest.approx(sf.info(str(mic)).duration, abs=0.05)


def _pad_s(session, wav: Path) -> float:
    return (sf.info(str(session / "audio-mic.flac")).frames - sf.info(str(wav)).frames) / RATE


async def test_replay_read_error_marks_pending_and_keeps_time(session, tmp_path, monkeypatch):
    calls = []
    real = daemon.AudioStore.read_span

    def flaky(self, source, start, end):
        calls.append((start, end))
        if len(calls) == 1:
            raise RuntimeError("libsndfile: unexpected end of file")
        return real(self, source, start, end)

    monkeypatch.setattr(daemon.AudioStore, "read_span", flaky)
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0, "ja", 1.0])
    make = Maker(
        elevenlabs=lambda: FakeProvider("elevenlabs", fail_mid=1.0),
        whisper_local=_local(("rest of it", "en"), (JA, "ja")),
    )
    rc = await _run(
        session, _capture(mic), make, has_key=lambda n: n == "elevenlabs",
        ledger=Ledger(path=session.parent / "usage.json", minutes={}),
    )
    assert rc == 0
    pending = [r for r in _rows(session) if r["status"] == "pending"]
    assert len(pending) == 1 and pending[0]["start"] == 0.0
    assert abs(pending[0]["end"] - calls[0][1]) < 1e-6
    local, = make.of("whisper_local")
    assert abs(local.first_t - pending[0]["end"]) < 1e-6 and _contiguous(local.sends)
    ja = [l for l in events.latest(session) if l.text == JA][0]
    assert abs(ja.start - (_pad_s(session, mic) + 3.8705 + 1.0)) < 0.05


async def test_unexpected_feed_error_keeps_time_base(session, tmp_path, monkeypatch):
    from ears.providers import chain as chain_mod

    real = chain_mod.EngineChain.record
    n = [0]

    def record(self, seconds):
        n[0] += 1
        if n[0] == 2:
            raise RuntimeError("ledger boom")
        return real(self, seconds)

    monkeypatch.setattr(chain_mod.EngineChain, "record", record)
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0, "ja", 1.0])
    make = Maker(whisper_local=_local((EN, "en"), (JA, "ja")))
    assert await _run(session, _capture(mic), make) == 0
    local, = make.made
    assert _contiguous(local.sends)
    assert sum(b for _, b in local.sends) == sf.info(str(session / "audio-mic.flac")).frames * 2
    assert [l.text for l in events.latest(session)] == [EN, JA]


async def test_capture_exit_zero_without_stop_sets_error(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    rc = await _run(session, _capture(mic), Maker(whisper_local=_local((EN, "en"))))
    assert rc == 0
    st = state.read()
    assert st.stopped_at is not None and "outside ears" in st.error
    assert [l.text for l in events.latest(session)] == [EN]


@pytest.mark.parametrize("parts,expect", [([0.5, "en", 2.0], EN), ([3.0], "")], ids=["speech", "silence"])
async def test_gap_fill_transcribes_only_speech(session, tmp_path, monkeypatch, silero_model, parts, expect):
    from ears import vad

    monkeypatch.setattr(daemon, "_new_segmenter", vad.Segmenter)  # the real VAD
    mic = _wav(tmp_path / "mic.wav", parts)
    whisper = FakeWhisper(text=EN if expect else "Thank you.")
    make = Maker(whisper_local=_local(start_error=ProviderError("model missing", kind="quota")))
    rc = await _run_until(
        session, _capture("--hold", mic), make,
        lambda: any(r["status"] == "final" and r["text"] == expect for r in _rows(session)),
        whisper=whisper,
    )
    assert rc == 0
    finals = [r for r in _rows(session) if r["status"] == "final"]
    assert {r["text"] for r in finals} <= {expect, ""}
    if expect:
        assert len(whisper.calls) == 1 and whisper.calls[0] < 4.6 * RATE * 2  # speech only
        assert EN in (session / "transcript.md").read_text()
    else:
        assert whisper.calls == []  # never asked to transcribe silence
        assert (session / "transcript.md").read_text() == ""


async def test_speaker_ids_are_per_engine_instance(session, tmp_path):
    quiet = _wav(tmp_path / "quiet.wav", [7.5])
    sysw = _wav(tmp_path / "sys.wav", ["en", 1.0, "ja", 1.0])
    make = Maker(
        elevenlabs=lambda: FakeProvider(
            "elevenlabs", [("one", "en", "speaker_0")], fail_mid=1.0, fail_from=1
        ),
        whisper_local=_local(("two", "ja", "speaker_0")),
    )
    rc = await _run(
        session, _capture(quiet, sysw), make, has_key=lambda n: n == "elevenlabs",
        ledger=Ledger(path=session.parent / "usage.json", minutes={}),
    )
    assert rc == 0
    assert {l.text: l.speaker for l in events.latest(session)} == {
        "one": "Others-1", "two": "Others-2",
    }


async def test_stop_fills_pending_lines_once(session, tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "RETRY_S", 100.0)  # no recovery round while recording
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    whisper = FakeWhisper(text=EN)
    make = Maker(whisper_local=_local(start_error=ProviderError("model missing", kind="quota")))
    total = sf.info(str(mic)).frames * 2

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(
            _run(session, _capture("--hold", mic), make, whisper=whisper, stop_event=stop)
        )
        await _until(lambda: (session / "audio-mic.flac").exists() and _rows(session))
        await asyncio.sleep(0.3)
        stop.set()
        return await task

    assert await go() == 0
    assert whisper.calls and whisper.calls[0] < total
    assert [r["text"] for r in _rows(session) if r["status"] == "final"] == [EN]


async def test_stop_falls_back_when_romanizer_is_slow(session, tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "DRAIN_CAP", 1.0)

    async def hang(texts):
        await asyncio.sleep(60)

    monkeypatch.setattr(romanize, "romanize_each", hang)
    mic = _wav(tmp_path / "mic.wav", ["hi", 1.0])
    rc = await _run(session, _capture(mic), Maker(whisper_local=_local((HI, "hi"))))
    assert rc == 0
    line, = events.latest(session)
    assert line.status == "uncorrected" and line.rev == 1
    assert line.text == romanize.fallback(HI) and not romanize.needs_romanizing(line.text)


async def test_local_only_never_makes_cloud(session, tmp_path):
    asked = []

    def make(name):
        asked.append(name)
        return FakeProvider(name, [(EN, "en")])

    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    rc = await _run(session, _capture(mic), make, local_only=True, has_key=lambda n: True)
    assert rc == 0 and asked == ["whisper_local"]
    assert [l.provider for l in events.latest(session)] == ["whisper_local"]


async def test_sigterm_during_restart_backoff(session, monkeypatch):
    monkeypatch.setattr(daemon, "RESTART_BACKOFF", (30.0, 30.0, 30.0))
    cmd = [sys.executable, "-c", "import sys; sys.exit(5)"]
    task = asyncio.create_task(_run(session, cmd, Maker(whisper_local=_local())))
    log_path = session / "daemon.log"
    await _until(lambda: log_path.exists() and "restarting in" in log_path.read_text())
    t = time.monotonic()
    os.kill(os.getpid(), signal.SIGTERM)
    assert await task == 0
    assert time.monotonic() - t < 3
    st = state.read()
    assert st.stopped_at is not None and st.error is None


# --- tail audio at stop ------------------------------------------------------


async def test_tail_without_final_becomes_pending_and_is_filled(session, tmp_path):
    """The engine's flush ends without a final for the last speech: not lost."""
    mic = _wav(tmp_path / "mic.wav", [0.5, "en"])  # speech up to the stop
    whisper = FakeWhisper(text=EN)
    rc = await _run(session, _capture(mic), Maker(whisper_local=_local()), whisper=whisper)
    assert rc == 0
    rows = _rows(session)
    pending = [r for r in rows if r["status"] == "pending"]
    assert len(pending) == 1 and pending[0]["start"] == 0.0
    assert pending[0]["end"] == pytest.approx(sf.info(str(mic)).duration, abs=0.05)
    final = [r for r in rows if r["id"] == pending[0]["id"] and r["status"] == "final"]
    assert final and final[-1]["text"] == EN


async def test_silent_tail_writes_no_pending_line(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en", 3.0])
    whisper = FakeWhisper(text="hallucinated")
    rc = await _run(session, _capture(mic), Maker(whisper_local=_local((EN, "en"))),
                    whisper=whisper)
    assert rc == 0
    assert [r["status"] for r in _rows(session)] == ["live"]
    assert whisper.calls == []


async def test_drain_cap_cancel_marks_tail_pending(session, tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "DRAIN_CAP", 0.5)

    class Stuck(FakeProvider):
        async def close(self):
            await asyncio.sleep(60)  # the flush never finishes

    mic = _wav(tmp_path / "mic.wav", ["en", 0.5])
    t = time.monotonic()
    rc = await _run(session, _capture(mic), Maker(whisper_local=lambda: Stuck("whisper_local")))
    assert rc == 0 and time.monotonic() - t < 8
    rows = _rows(session)
    assert [r["status"] for r in rows] == ["pending"]
    assert rows[0]["start"] == 0.0
    assert rows[0]["end"] == pytest.approx(sf.info(str(mic)).duration, abs=0.05)
    assert "⏳ pending" in (session / "transcript.md").read_text()


async def test_speaker_ids_requested_for_system_audio_only(session, tmp_path):
    class Diarizing(FakeProvider):
        diarize = False

    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    sysw = _wav(tmp_path / "sys.wav", ["en", 1.0])
    make = Maker(whisper_local=lambda: Diarizing("whisper_local", [(EN, "en")]))
    rc = await _run(session, _capture(mic, sysw), make)
    assert rc == 0
    flags = sorted(p.diarize for p in make.made)
    assert flags == [False, True]


# --- capture failures: degrade to mic only ------------------------------------


def _picky_capture(mic: Path, fail_mic_too=False) -> list[str]:
    """A capture that exits 5 whenever system audio is requested (and, with
    fail_mic_too, always); with `--sources mic` it plays mic.wav and holds."""
    script = (
        "import subprocess, sys\n"
        "a = sys.argv[1:]\n"
        "s = a[a.index('--sources') + 1]\n"
        f"if 'system' in s or {fail_mic_too!r}:\n"
        "    sys.exit(5)\n"
        f"sys.exit(subprocess.call([sys.executable, {str(FAKE)!r}, '--hold', {str(mic)!r}]))\n"
    )
    return [sys.executable, "-c", script, "--sources", "mic,system"]


async def test_system_capture_failing_degrades_to_mic_only(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    make = Maker(whisper_local=_local((EN, "en")))
    rc = await _run_until(session, _picky_capture(mic), make,
                          lambda: any(r["text"] == EN for r in _rows(session)))
    assert rc == 0
    st = state.read()
    assert st.error is None and st.stopped_at is not None
    lines = events.latest(session)
    assert (EN, "You") in [(l.text, l.speaker) for l in lines]
    gap = [l for l in lines if l.speaker == "Others"]
    assert len(gap) == 1 and gap[0].provider == "ears" and gap[0].status == "final"
    assert re.fullmatch(r"\(no audio for \d+:\d\d — meeting audio capture kept failing\)",
                        gap[0].text)
    status = json.loads((session / "status.json").read_text())
    assert any("mic only" in w for w in status["warnings"])
    assert status["sources"]["system"]["engine"] == "off"


async def test_mic_only_failing_too_stops_with_error(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    rc = await _run(session, _picky_capture(mic, fail_mic_too=True),
                    Maker(whisper_local=_local()))
    assert rc == 5
    st = state.read()
    assert st.stopped_at is not None and "restart" in st.error


async def test_only_the_failed_line_is_marked_uncorrected(session, tmp_path, monkeypatch):
    async def half(texts):
        return [f"roman {i}" for i in range(len(texts))], [i != 1 for i in range(len(texts))]

    monkeypatch.setattr(daemon, "ROMANIZE_EVERY", 5.0)  # one batch at stop
    monkeypatch.setattr(romanize, "romanize_each", half)
    mic = _wav(tmp_path / "mic.wav", ["hi", 1.0, "hi", 1.0])
    rc = await _run(session, _capture(mic), Maker(whisper_local=_local((HI, "hi"), (HI, "hi"))))
    assert rc == 0
    lines = events.latest(session)
    assert [(l.text, l.status) for l in lines] == [("roman 0", "final"), ("roman 1", "uncorrected")]


async def test_refused_diarize_retries_once_without_it(session, tmp_path):
    class Cloud(FakeProvider):
        diarize = False

        async def start(self, hints):
            if self.diarize:
                e = ProviderError("elevenlabs refused the connection (HTTP 400)")
                e.diarize_refused = True
                raise e
            self.started = True

    mic = _wav(tmp_path / "mic.wav", [0.2])  # fake capture: first file = mic, second = system
    sysw = _wav(tmp_path / "sys.wav", ["en", 1.0])
    make = Maker(elevenlabs=lambda: Cloud("elevenlabs", [(EN, "en")]),
                 whisper_local=_local((EN, "en")))
    ledger = Ledger(path=session.parent / "usage.json", minutes={})
    rc = await _run(session, _capture(mic, sysw), make,
                    has_key=lambda n: n == "elevenlabs", ledger=ledger)
    assert rc == 0
    flags = [c.diarize for c in make.of("elevenlabs")]
    assert flags.count(True) == 1 and flags.count(False) == 2  # mic, refused system, retry
    assert [(l.text, l.speaker, l.provider) for l in events.latest(session)] == [
        (EN, "Others", "elevenlabs")]
    # retried at once: no local engine ever ran (the chain may build one it then retires)
    assert not any(p.started for p in make.of("whisper_local"))
    assert "without speaker labels" in (session / "daemon.log").read_text()


# --- language tags and stray marks (live answers round) ------------------------


HINGLISH = ("Now to answer this question, jo ki aliens ke dimag mein aayega. NASA ne sabse "
            "pehle ye image fourteen ko chuna")


async def test_finals_get_configured_lang_and_lose_stray_marks(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en", 4.0])
    sysw = _wav(tmp_path / "sys.wav", [4.5, "ja", 1.0, "en", 1.0, "ja", 1.0])
    scripts = iter([
        [("Arigato, arigato.ِ", "it")],
        [(HINGLISH, "en"), (EN, "en"), (JA, "ja")],
    ])
    make = Maker(whisper_local=lambda: FakeProvider("whisper_local", next(scripts)))
    rc = await _run_until(
        session, _capture("--hold", mic, sysw), make, lambda: len(_rows(session)) >= 4
    )
    assert rc == 0
    got = [(l.speaker, l.lang, l.text) for l in events.latest(session)]
    assert ("You", "en", "Arigato, arigato.") in got
    assert ("Others", "hi", HINGLISH) in got
    assert ("Others", "en", EN) in got
    assert ("Others", "ja", JA) in got


async def test_gap_fill_gets_configured_lang(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    make = Maker(whisper_local=_local(start_error=ProviderError("model missing", kind="quota")))
    whisper = FakeWhisper(text="Arigato, arigato.ِ", lang="it")
    stop = asyncio.Event()
    task = asyncio.create_task(
        _run(session, _capture("--hold", mic), make, whisper=whisper, stop_event=stop)
    )
    try:
        await _until(lambda: any(r["status"] == "final" for r in _rows(session)))
    finally:
        stop.set()
    assert await task == 0
    final = [r for r in _rows(session) if r["status"] == "final"]
    assert final[0]["lang"] in ("en", "hi", "ja")
    assert final[0]["text"] == "Arigato, arigato."


async def test_finals_get_ascii_punctuation_and_evidence_based_lang(session, tmp_path):
    """Seen live: English with full-width punctuation tagged ja."""
    mic = _wav(tmp_path / "mic.wav", [0.5, "en", 1.0, "ja", 1.0, "en", 1.0, "ja", 1.0])
    make = Maker(whisper_local=_local(
        ("Yeah，but they will be merged，right？", "ja"),
        (JA, "ja"),
        ("。OK。", "ja"),
        ("kya hum isko kal tak finish kar sakte hain", "hi"),
    ))
    rc = await _run_until(
        session, _capture("--hold", mic), make, lambda: len(_rows(session)) >= 4,
    )
    assert rc == 0
    got = [(l.lang, l.text) for l in events.latest(session)]
    assert got == [
        ("en", "Yeah, but they will be merged, right?"),
        ("ja", JA),
        ("en", "OK."),
        ("hi", "kya hum isko kal tak finish kar sakte hain"),
    ]


# --- speech-only cloud audio (0.2.1) -------------------------------------------


def _spans(sends):
    """Merge (t, nbytes) sends into contiguous session spans."""
    out = []
    for t, n in sends:
        e = t + n / 2 / RATE
        if out and abs(out[-1][1] - t) < 1e-6:
            out[-1][1] = e
        else:
            out.append([t, e])
    return out


def _within(spans, intervals, tol=1e-6):
    return all(any(a >= x - tol and b <= y + tol for x, y in intervals) for a, b in spans)


def _covers(spans, intervals, tol=1e-6):
    return all(any(a <= x + tol and b >= y - tol for a, b in spans) for x, y in intervals)


def _start_pad(session, src_seconds: float) -> float:
    """Zero-padding at the start of the session audio (the first frame is aligned
    to the wall clock, so a slow start shifts every session time)."""
    pad = sf.info(str(session / "audio-mic.flac")).duration - src_seconds
    assert 0.0 <= pad < 1.0
    return pad


def _cloud(*script, **kw):
    return lambda: FakeProvider("elevenlabs", script, **kw)


async def test_cloud_gets_only_speech_with_session_times(session, tmp_path, gates):
    en_s = sf.info(str(FIXTURES / "en.wav")).duration
    mic = _wav(tmp_path / "mic.wav", [6.0, "en", 9.0, "ja", 1.0, "en", 7.0])
    make = Maker(elevenlabs=_cloud(("one", "en"), ("two", "ja"), ("three", "en")),
                 whisper_local=_local())
    ledger = Ledger(path=session.parent / "usage.json", minutes={})
    rc = await _run(session, _capture(mic), make, has_key=lambda n: n == "elevenlabs",
                    ledger=ledger)
    assert rc == 0
    lines = events.latest(session)
    assert [(l.text, l.provider) for l in lines] == [
        ("one", "elevenlabs"), ("two", "elevenlabs"), ("three", "elevenlabs")]
    # session times, not times in the audio the cloud got
    pad = _start_pad(session, sf.info(str(mic)).duration)
    ja_at = 6.0 + en_s + 9.0 + pad
    assert lines[0].start == pytest.approx(6.0 + pad, abs=0.05)
    assert lines[1].start == pytest.approx(ja_at, abs=0.05)
    assert lines[2].start > ja_at + 3.0
    assert not [r for r in _rows(session) if r["status"] == "pending"]
    cloud, = make.of("elevenlabs")
    gate, = gates
    spans = _spans(cloud.sends)
    assert len(spans) == 2  # "two" and "three" are 1 s apart: one run
    assert _within(spans, gate.intervals) and _covers(spans, gate.intervals)
    sent = sum(n for _, n in cloud.sends) / 2 / RATE
    total = sf.info(str(session / "audio-mic.flac")).duration
    assert sent < 0.65 * total
    assert ledger.used_minutes("elevenlabs") * 60 == pytest.approx(sent, abs=0.01)
    status = json.loads((session / "status.json").read_text())["sources"]["mic"]
    assert status["cloud_s"] == pytest.approx(sent, abs=0.1)
    assert status["audio_s"] == pytest.approx(total, abs=0.1)
    assert status["speech_only"] is True


async def test_speech_only_off_sends_everything(session, tmp_path, gates, ears_home):
    (ears_home / "config.toml").write_text("cloud_speech_only = false\n")
    mic = _wav(tmp_path / "mic.wav", [3.0, "en", 4.0])
    make = Maker(elevenlabs=_cloud(("one", "en")), whisper_local=_local())
    rc = await _run(session, _capture(mic), make, has_key=lambda n: n == "elevenlabs",
                    ledger=Ledger(path=session.parent / "usage.json", minutes={}))
    assert rc == 0
    cloud, = make.of("elevenlabs")
    assert _contiguous(cloud.sends) and cloud.first_t == 0.0
    assert sum(n for _, n in cloud.sends) == sf.info(str(session / "audio-mic.flac")).frames * 2
    assert gates == []
    status = json.loads((session / "status.json").read_text())["sources"]["mic"]
    assert status["speech_only"] is False


async def test_no_speech_detector_sends_everything_and_says_so_once(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", [3.0, "en", 4.0])
    sysw = _wav(tmp_path / "sys.wav", [2.0, "en", 2.0])
    make = Maker(elevenlabs=_cloud(("one", "en")), whisper_local=_local())
    rc = await _run(session, _capture(mic, sysw), make, has_key=lambda n: n == "elevenlabs",
                    ledger=Ledger(path=session.parent / "usage.json", minutes={}))
    assert rc == 0
    for cloud in make.of("elevenlabs"):
        assert _contiguous(cloud.sends) and cloud.first_t == 0.0
    assert sum(n for c in make.of("elevenlabs") for _, n in c.sends) == (
        sf.info(str(session / "audio-mic.flac")).frames
        + sf.info(str(session / "audio-system.flac")).frames) * 2
    log = (session / "daemon.log").read_text()
    assert log.count("speech detector unavailable") == 1


async def test_local_engine_gets_all_audio_even_when_gated(session, tmp_path, gates):
    mic = _wav(tmp_path / "mic.wav", [3.0, "en", 4.0])
    make = Maker(whisper_local=_local((EN, "en")))
    rc = await _run(session, _capture(mic), make)
    assert rc == 0
    local, = make.of("whisper_local")
    assert _contiguous(local.sends) and local.first_t == 0.0
    assert sum(n for _, n in local.sends) == sf.info(str(session / "audio-mic.flac")).frames * 2


async def test_cloud_back_after_local_gets_only_gated_audio(session, tmp_path, gates):
    """cloud fails -> local (all audio) -> cloud again: the replay to the new cloud
    engine skips gated-off audio, nothing is sent twice to one engine, and every
    span the gate passed reaches a cloud engine or the local one."""
    now = [0.0]
    mic = _wav(tmp_path / "mic.wav", ["en", 5.0, "ja", 6.0, "en", 4.0])
    clouds = iter([
        FakeProvider("elevenlabs", fail_mid=1.0),
        FakeProvider("elevenlabs", [("second", "ja"), ("third", "en")]),
    ])

    class Local(FakeProvider):
        def _emit(self, a, b):
            now[0] += 120  # the cloud's 60 s block has passed by this final
            super()._emit(a, b)

    make = Maker(elevenlabs=lambda: next(clouds),
                 whisper_local=lambda: Local("whisper_local", [("first", "en")]))
    rc = await _run(session, _capture(mic), make, has_key=lambda n: n == "elevenlabs",
                    ledger=Ledger(path=session.parent / "usage.json", minutes={}),
                    clock=lambda: time.monotonic() + now[0])
    assert rc == 0
    texts = [l.text for l in events.latest(session)]
    assert texts[0] == "first" and "third" in texts
    gate, = gates
    c1, c2 = make.of("elevenlabs")
    for c in (c1, c2):
        spans = _spans(c.sends)
        assert _within(spans, gate.intervals)
        flat = sorted(spans)
        assert all(a[1] <= b[0] + 1e-6 for a, b in zip(flat, flat[1:]))  # nothing twice
    assert c2.started and c2.sends
    third = next(l for l in events.latest(session) if l.text == "third")
    en_s = sf.info(str(FIXTURES / "en.wav")).duration
    ja_s = sf.info(str(FIXTURES / "ja.wav")).duration
    pad = _start_pad(session, sf.info(str(mic)).duration)
    assert third.start == pytest.approx(en_s + 5.0 + ja_s + 6.0 + pad, abs=0.05)


async def test_gated_silence_is_not_a_gap(session, tmp_path, gates):
    """Long silences with the cloud engine held write no pending lines, at stop
    either."""
    mic = _wav(tmp_path / "mic.wav", [20.0, "en", 25.0])
    make = Maker(elevenlabs=_cloud(("one", "en")), whisper_local=_local())
    whisper = FakeWhisper()
    rc = await _run(session, _capture(mic), make, has_key=lambda n: n == "elevenlabs",
                    ledger=Ledger(path=session.parent / "usage.json", minutes={}),
                    whisper=whisper)
    assert rc == 0
    assert [(l.text, l.status) for l in events.latest(session)] == [("one", "live")]
    assert whisper.calls == []


async def test_no_engine_gap_starts_at_unsent_speech(session, tmp_path, gates):
    """When the cloud engine is lost after a long gated silence, the pending line
    starts where unsent speech starts, not at the last final."""
    mic = _wav(tmp_path / "mic.wav", ["en", 20.0, "ja", 1.0])
    make = Maker(
        elevenlabs=_cloud(("one", "en"), fail_mid=1.0, fail_from=1),
        whisper_local=_local(start_error=ProviderError("no model", kind="quota")),
    )
    rc = await _run(session, _capture(mic), make, has_key=lambda n: n == "elevenlabs",
                    ledger=Ledger(path=session.parent / "usage.json", minutes={}))
    assert rc == 0
    pend = [l for l in events.latest(session) if l.status == "pending"]
    en_s = sf.info(str(FIXTURES / "en.wav")).duration
    gate, = gates
    assert pend and _within([(l.start, l.end) for l in pend], gate.intervals)
    onset = en_s + 20.0 + _start_pad(session, sf.info(str(mic)).duration)  # 32 ms windows
    assert any(onset - vad.PREROLL_S - 0.01 <= l.start <= onset - vad.PREROLL_S + 0.1
               for l in pend)
    assert sum(l.end - l.start for l in pend) < 10.0  # the 20 s silence is not pending


async def test_real_client_with_gate_keeps_session_times_across_idle_reconnects(
        session, tmp_path, gates, monkeypatch):
    """Daemon + gate + the real ElevenLabs client against a local server that times
    words by the audio each connection received and hangs up idle connections.
    The capture pauses (wall clock) during silences so the server's idle timeout
    fires; every line must still land at its session time."""
    import base64

    import websockets

    from ears.providers import elevenlabs as el

    monkeypatch.setattr(el, "IDLE_CLOSE_S", 0.2)
    connections = []

    async def handler(ws):
        connections.append(0)
        got = bytearray()
        start = None  # sample where the current voiced run started
        quiet = 0
        sent_upto = 0

        async def commit(a, b, n):
            msg = {"message_type": "committed_transcript_with_timestamps", "language_code": "en",
                   "text": f"utterance at {a / RATE:.2f}",
                   "words": [{"text": "w", "start": a / RATE, "end": b / RATE, "type": "word"}]}
            await ws.send(json.dumps(msg))

        while True:
            try:
                raw = await asyncio.wait_for(ws.recv(), 0.3)
            except (TimeoutError, asyncio.TimeoutError):
                await ws.close(code=1000)  # idle timeout
                return
            except websockets.ConnectionClosed:
                return
            m = json.loads(raw)
            got += base64.b64decode(m["audio_base_64"])
            connections[-1] = len(got)
            x = np.frombuffer(bytes(got[sent_upto * 2:len(got) // 640 * 640]), "<i2")
            for i in range(0, len(x) // 320 * 320, 320):
                n = sent_upto + i
                loud = np.sqrt((x[i:i + 320].astype(float) ** 2).mean()) > 300
                if loud:
                    start = n if start is None else start
                    quiet = 0
                    last = n + 320
                elif start is not None:
                    quiet += 1
                    if quiet >= 20:
                        await commit(start, last, n)
                        start = None
            sent_upto += len(x) // 320 * 320
            if m.get("commit"):
                if start is not None:
                    await commit(start, last, 0)
                else:  # nothing open: an empty segment answers the commit
                    await ws.send(json.dumps({"message_type": "committed_transcript_with_timestamps",
                                              "text": "", "words": []}))
                await ws.close()
                return

    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    url = f"ws://127.0.0.1:{port}/v1/speech-to-text/realtime"

    en_s = sf.info(str(FIXTURES / "en.wav")).duration
    ja_s = sf.info(str(FIXTURES / "ja.wav")).duration
    parts = [1.0, "en", 8.0, "pause", "ja", 9.0, "pause", "en", 3.0]
    onsets = [1.0, 1.0 + en_s + 8.0, 1.0 + en_s + 8.0 + ja_s + 9.0]
    script = (
        "import struct, sys, time\n"
        "import numpy as np, soundfile as sf\n"
        f"parts = {parts!r}\n"
        f"fx = {str(FIXTURES)!r}\n"
        "out = sys.stdout.buffer\n"
        "for p in parts:\n"
        "    if p == 'pause':\n"
        "        out.flush(); time.sleep(1.0); continue\n"
        "    a = (np.zeros(int(p * 16000), 'int16') if isinstance(p, float)\n"
        "         else sf.read(f'{fx}/{p}.wav', dtype='int16')[0])\n"
        "    b = a.tobytes()\n"
        "    for i in range(0, len(b), 640):\n"
        "        c = b[i:i + 640]\n"
        "        out.write(bytes([0]) + struct.pack('<I', len(c)) + c)\n"
        "out.flush()\n"
        "sys.stdin.buffer.read()\n"
    )
    cmd = [sys.executable, "-c", script]
    make = Maker(elevenlabs=lambda: el.ElevenLabsLive("sk-test", url=url),
                 whisper_local=_local())
    try:
        rc = await _run_until(session, cmd, make,
                              lambda: len(events.latest(session)) >= 3,
                              has_key=lambda n: n == "elevenlabs",
                              ledger=Ledger(path=session.parent / "usage.json", minutes={}),
                              timeout=30)
    finally:
        server.close()
        await server.wait_closed()
    assert rc == 0
    lines = events.latest(session)
    assert [l.provider for l in lines] == ["elevenlabs"] * 3
    # the first frame is aligned to the wall clock: a slow start pads the session
    pad = sf.info(str(session / "audio-mic.flac")).duration - (2 * en_s + ja_s + 21.0)
    assert 0.0 <= pad < 1.0
    for line, onset in zip(lines, [o + pad for o in onsets]):
        assert line.start == pytest.approx(onset, abs=0.05), (line.start, onset)
    assert len(connections) >= 3  # reconnected after each idle close
    assert "failed" not in (session / "daemon.log").read_text()
    gate, = gates
    total = sf.info(str(session / "audio-mic.flac")).duration
    assert sum(connections) / 2 / RATE < 0.7 * total


async def test_drain_cap_marks_only_gated_speech_pending(session, tmp_path, monkeypatch, gates):
    monkeypatch.setattr(daemon, "DRAIN_CAP", 0.5)

    class Stuck(FakeProvider):
        async def close(self):
            await asyncio.sleep(60)  # the flush never finishes

    mic = _wav(tmp_path / "mic.wav", ["en", 20.0, "ja", 15.0])
    rc = await _run(session, _capture(mic), Maker(elevenlabs=lambda: Stuck("elevenlabs"),
                                                  whisper_local=_local()),
                    has_key=lambda n: n == "elevenlabs",
                    ledger=Ledger(path=session.parent / "usage.json", minutes={}))
    assert rc == 0
    pend = [l for l in events.latest(session) if l.status == "pending"]
    gate, = gates
    assert len(pend) == 2 and _within([(l.start, l.end) for l in pend], gate.intervals)
    assert sum(l.end - l.start for l in pend) < 15.0  # not the 35 s of gated silence


async def test_gate_failing_mid_recording_switches_to_sending_everything(
        session, tmp_path, monkeypatch):
    class Breaks(vad.SpeechGate):
        def feed(self, pcm, t):
            if t >= 5.0:
                raise RuntimeError("onnx runtime error")
            return super().feed(pcm, t)

    monkeypatch.setattr(daemon, "_new_gate", lambda: Breaks(prob=_energy_prob))
    mic = _wav(tmp_path / "mic.wav", ["en", 4.0, "ja", 4.0])
    make = Maker(elevenlabs=_cloud(("one", "en"), ("two", "ja")), whisper_local=_local())
    rc = await _run(session, _capture(mic), make, has_key=lambda n: n == "elevenlabs",
                    ledger=Ledger(path=session.parent / "usage.json", minutes={}))
    assert rc == 0
    assert [(l.text, l.status) for l in events.latest(session)] == [
        ("one", "live"), ("two", "live")]
    cloud, = make.of("elevenlabs")
    last = _spans(cloud.sends)[-1]
    assert last[0] <= 5.0 + 1e-6  # everything from the failure on went out
    assert last[1] == pytest.approx(sf.info(str(session / "audio-mic.flac")).duration, abs=1e-3)
    log = (session / "daemon.log").read_text()
    assert log.count("speech detector failed") == 1
    status = json.loads((session / "status.json").read_text())["sources"]["mic"]
    assert status["speech_only"] is False


# --- pause / resume (0.4) ----------------------------------------------------------------


def _pause_between(monkeypatch, a, b):
    """Pause when the mic reaches `a` s of audio and resume at `b` s (sample time)."""
    real = daemon._Daemon._ingest

    def ingest(self, src, pcm):
        pos = self.samples.get(0, 0) / RATE
        if src == 0 and a <= pos < b and not self.paused:
            self._set_paused(True)
        elif src == 0 and pos >= b and self.paused:
            self._set_paused(False)
        real(self, src, pcm)

    monkeypatch.setattr(daemon._Daemon, "_ingest", ingest)


async def test_paused_audio_reaches_no_engine_and_is_not_stored(session, tmp_path, monkeypatch):
    # en 0-3.9 s, ja 4.9-8.4 s (said while paused), en 9.4-13.3 s
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0, "ja", 1.0, "en", 1.0])
    _pause_between(monkeypatch, 4.5, 9.0)
    make = Maker(elevenlabs=lambda: FakeProvider("elevenlabs", [(EN, "en"), (EN, "en")]),
                 whisper_local=_local())
    ledger = Ledger(path=session.parent / "usage.json", minutes={})
    rc = await _run(session, _capture(mic), make, has_key=lambda n: n == "elevenlabs",
                    ledger=ledger)
    assert rc == 0
    cloud, = make.of("elevenlabs")
    for t, n in cloud.sends:  # nothing between pause and resume was sent
        end = t + n / 2 / RATE
        assert end <= 4.5 + 0.03 or t >= 9.0 - 0.03, (t, end)
    spoken = [l for l in events.latest(session) if l.speaker == "You"]
    assert [l.text for l in spoken] == [EN, EN]
    audio, _ = sf.read(str(session / "audio-mic.flac"), dtype="int16")
    assert len(audio) >= 14 * RATE  # the timeline keeps its length...
    assert not audio[int(4.6 * RATE):int(8.9 * RATE)].any()  # ...but holds no paused audio
    assert audio[int(5.5 * RATE):int(7.5 * RATE)].size > 0
    marks = [l for l in events.latest(session) if l.speaker == "ears"]
    assert [m.text for m in marks] == ["— paused 00:00:04–00:00:09 —"]
    assert "— paused 00:00:04–00:00:09 —" in (session / "transcript.md").read_text()


async def test_paused_audio_reaches_local_engine_as_silence(session, tmp_path, monkeypatch):
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0, "ja", 1.0, "en", 1.0])
    _pause_between(monkeypatch, 4.5, 9.0)
    make = Maker(whisper_local=_local((EN, "en"), (EN, "en"), (JA, "ja")))
    rc = await _run(session, _capture(mic), make)
    assert rc == 0
    texts = [l.text for l in events.latest(session) if l.speaker == "You"]
    assert texts == [EN, EN]  # the Japanese said while paused never reached the engine


async def test_pause_from_state_and_status(session, tmp_path):
    """`ears pause` writes state.json and pokes the daemon; the daemon also polls."""
    mic = _wav(tmp_path / "mic.wav", [0.5])
    stop = asyncio.Event()
    make = Maker(whisper_local=_local())
    task = asyncio.create_task(_run(session, _capture("--hold", mic), make, stop_event=stop))
    try:
        await _until(lambda: (session / "status.json").exists())
        state.update(lambda s: setattr(s, "paused", True) or s)
        await _until(lambda: json.loads((session / "status.json").read_text()).get("paused") is True)
        await _until(lambda: any(r["speaker"] == "ears" for r in _rows(session)))
        state.update(lambda s: setattr(s, "paused", False) or s)
        await _until(lambda: json.loads((session / "status.json").read_text()).get("paused") is False)
    finally:
        stop.set()
    assert await task == 0
    (mark,) = [l for l in events.latest(session) if l.speaker == "ears"]
    assert re.fullmatch(r"— paused \d\d:\d\d:\d\d–\d\d:\d\d:\d\d —", mark.text)


async def test_stop_while_paused_closes_the_marker(session, tmp_path):
    state.update(lambda s: setattr(s, "paused", True) or s)
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    make = Maker(whisper_local=_local((EN, "en")))
    rc = await _run(session, _capture(mic), make)
    assert rc == 0
    assert [l.speaker for l in events.latest(session)] == ["ears"]  # nothing was heard
    (mark,) = events.latest(session)
    assert re.fullmatch(r"— paused 00:00:00–00:00:0\d —", mark.text)


async def test_daemon_says_it_supports_pause_once_its_handler_is_in(session, tmp_path):
    state.update(lambda s: setattr(s, "features", []) or s)
    mic = _wav(tmp_path / "mic.wav", [0.5])
    stop = asyncio.Event()
    make = Maker(whisper_local=_local())
    old = signal.getsignal(signal.SIGUSR1)
    task = asyncio.create_task(_run(session, _capture("--hold", mic), make, stop_event=stop))
    try:
        await _until(lambda: "pause" in (state.read().features or []))
    finally:
        stop.set()
    assert await task == 0
    assert signal.getsignal(signal.SIGUSR1) == old  # put back as it was


async def test_daemon_announces_pause_again_if_start_wrote_state_after_it(session, tmp_path):
    other = state.read()
    state.write(state.State(pid=os.getpid(), session=str(tmp_path / "older"), started_at=1.0))
    mic = _wav(tmp_path / "mic.wav", [0.5])
    stop = asyncio.Event()
    make = Maker(whisper_local=_local())
    task = asyncio.create_task(_run(session, _capture("--hold", mic), make, stop_event=stop))
    try:
        await _until(lambda: (session / "status.json").exists())
        other.features = []  # start's write lands after the daemon's first announcement
        state.write(other)
        await _until(lambda: "pause" in (state.read().features or []))
    finally:
        stop.set()
    assert await task == 0


async def test_state_rewritten_by_an_older_ears_does_not_resume_a_paused_recording(
        session, tmp_path, ears_home):
    # final review I-3: a 0.2.2 cli rewrites state.json without paused/paused_at/features
    mic = _wav(tmp_path / "mic.wav", [0.5])
    stop = asyncio.Event()
    make = Maker(whisper_local=_local())
    task = asyncio.create_task(_run(session, _capture("--hold", mic), make, stop_event=stop))
    try:
        await _until(lambda: "pause" in (state.read().features or []))
        await _until(lambda: (session / "status.json").exists())
        state.update(lambda s: setattr(s, "paused", True) or setattr(s, "paused_at", 123.0) or s)
        await _until(lambda: json.loads((session / "status.json").read_text()).get("paused") is True)
        raw = json.loads((ears_home / "state.json").read_text())
        for k in ("paused", "paused_at", "features"):
            raw.pop(k)
        (ears_home / "state.json").write_text(json.dumps(raw))
        os.kill(os.getpid(), signal.SIGUSR1)
        await _until(lambda: "pause" in (state.read().features or []))
        await asyncio.sleep(0.6)  # a few ticker rounds
        assert json.loads((session / "status.json").read_text()).get("paused") is True
        s = state.read()
        assert s.paused is True and s.paused_at == 123.0 and "pause" in s.features
    finally:
        stop.set()
    assert await task == 0


async def test_sigusr1_rereads_the_pause_switch(session, tmp_path):
    mic = _wav(tmp_path / "mic.wav", [0.5])
    stop = asyncio.Event()
    make = Maker(whisper_local=_local())
    old = daemon.RETRY_S
    daemon.RETRY_S = 60.0  # no polling: only the signal can pause it
    task = asyncio.create_task(_run(session, _capture("--hold", mic), make, stop_event=stop))
    try:
        await _until(lambda: (session / "audio-mic.flac").exists())
        state.update(lambda s: setattr(s, "paused", True) or s)
        os.kill(os.getpid(), signal.SIGUSR1)
        await _until(lambda: any(r["speaker"] == "ears" for r in _rows(session)))
    finally:
        daemon.RETRY_S = old
        stop.set()
    assert await task == 0


# --- names list (0.4) ----------------------------------------------------------------------


@pytest.fixture
def no_dictionary(monkeypatch):
    from ears import names

    monkeypatch.setattr(names, "_words", frozenset())


async def test_finals_are_corrected_from_the_names_list(session, tmp_path, ears_home,
                                                        no_dictionary):
    (ears_home / "config.toml").write_text('names = ["Qin"]\nproviders = ["whisper_local"]\n')
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    make = Maker(whisper_local=_local(("Rin, can you check with the founder?", "en")))
    rc = await _run(session, _capture(mic), make)
    assert rc == 0
    (line,) = events.latest(session)
    assert line.text == "Qin, can you check with the founder?"
    assert line.fixes == [{"from": "Rin", "to": "Qin"}]


async def test_romanized_revision_is_corrected_too(session, tmp_path, ears_home, monkeypatch,
                                                   no_dictionary):
    (ears_home / "config.toml").write_text('names = ["Qin"]\nproviders = ["whisper_local"]\n')

    async def fake(texts):
        return ["qin se poochho" for _ in texts], [True] * len(texts)

    monkeypatch.setattr(romanize, "romanize_each", fake)
    mic = _wav(tmp_path / "mic.wav", ["hi", 1.0])
    make = Maker(whisper_local=_local((HI, "hi")))
    assert await _run(session, _capture(mic), make) == 0
    (line,) = events.latest(session)
    assert line.text == "Qin se poochho" and line.fixes == [{"from": "qin", "to": "Qin"}]


async def test_romanized_revision_keeps_the_earlier_fixes(session, tmp_path, ears_home,
                                                          monkeypatch, no_dictionary):
    # review I4: a later revision never loses what was heard before a correction
    (ears_home / "config.toml").write_text('names = ["Qin"]\nproviders = ["whisper_local"]\n')

    async def fake(texts):
        return ["Qin se poochho" for _ in texts], [True] * len(texts)

    monkeypatch.setattr(romanize, "romanize_each", fake)
    mic = _wav(tmp_path / "mic.wav", ["hi", 1.0])
    make = Maker(whisper_local=_local(("qin से पूछो", "hi")))
    assert await _run(session, _capture(mic), make) == 0
    (line,) = events.latest(session)
    assert line.text == "Qin se poochho" and line.fixes == [{"from": "qin", "to": "Qin"}]


async def test_cloud_engines_get_the_names_as_keyterms(session, tmp_path, ears_home):
    (ears_home / "config.toml").write_text('names = ["Qin", "Design Lab"]\n')

    class Keyed(FakeProvider):
        keyterms: list = []

    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    make = Maker(elevenlabs=lambda: Keyed("elevenlabs", [(EN, "en")]), whisper_local=_local())
    await _run(session, _capture(mic), make, has_key=lambda n: n == "elevenlabs",
               ledger=Ledger(path=session.parent / "usage.json", minutes={}))
    cloud, = make.of("elevenlabs")
    assert cloud.keyterms == ["Qin", "Design Lab"]


async def test_mic_on_this_mac_keeps_the_mic_local(session, tmp_path, ears_home):
    (ears_home / "config.toml").write_text("mic_local = true\n")
    mic = _wav(tmp_path / "mic.wav", ["en", 1.0])
    sysw = _wav(tmp_path / "sys.wav", ["ja", 1.0])
    make = Maker(elevenlabs=lambda: FakeProvider("elevenlabs", [(JA, "ja")]),
                 whisper_local=_local((EN, "en")))
    rc = await _run(session, _capture(mic, sysw), make, has_key=lambda n: n == "elevenlabs",
                    ledger=Ledger(path=session.parent / "usage.json", minutes={}))
    assert rc == 0
    got = {l.speaker: l.provider for l in events.latest(session)}
    assert got == {"You": "whisper_local", "Others": "elevenlabs"}
