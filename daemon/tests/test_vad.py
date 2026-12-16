from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from ears import vad

FIXTURES = Path(__file__).parent / "fixtures"
SR = 16000


def _speech(seconds: float) -> np.ndarray:
    """`seconds` of real speech (say-generated), leading silence trimmed."""
    data, sr = sf.read(FIXTURES / "en.wav", dtype="int16")
    assert sr == SR
    start = int(np.argmax(np.abs(data) > 1000))
    return data[start : start + int(seconds * SR)]


def _pcm(a: np.ndarray) -> bytes:
    return a.astype("<i2").tobytes()


def _feed_in_chunks(seg, pcm: bytes, t0: float, chunk_s: float = 0.1):
    step = int(chunk_s * SR) * 2
    out = []
    for i in range(0, len(pcm), step):
        out += seg.feed(pcm[i : i + step], t0 + i / 2 / SR)
    return out


def test_segmenter_splits_on_silence(silero_model):
    audio = np.concatenate([_speech(1.0), np.zeros(SR, "int16"), _speech(1.0)])
    seg = vad.Segmenter()
    got = _feed_in_chunks(seg, _pcm(audio), 0.0) + seg.flush()
    assert len(got) == 2
    (s1, e1, a1), (s2, e2, a2) = got
    assert abs(s1 - 0.0) < 0.2 and abs(e1 - 1.0) < 0.2
    assert abs(s2 - 2.0) < 0.2 and abs(e2 - 3.0) < 0.2
    assert len(a1) > 0 and len(a2) > 0
    # audio length matches the reported span
    assert abs(len(a1) / 2 / SR - (e1 - s1)) < 0.05


def test_segmenter_respects_session_time_offset(silero_model):
    audio = np.concatenate([_speech(1.0), np.zeros(SR, "int16")])
    seg = vad.Segmenter()
    got = _feed_in_chunks(seg, _pcm(audio), 100.0) + seg.flush()
    assert len(got) == 1
    assert abs(got[0][0] - 100.0) < 0.2 and abs(got[0][1] - 101.0) < 0.2


def test_segmenter_caps_at_30s(silero_model):
    one = _speech(3.0)
    audio = np.tile(one, 14)  # ~42 s of continuous speech
    seg = vad.Segmenter()
    got = _feed_in_chunks(seg, _pcm(audio), 0.0, chunk_s=0.5) + seg.flush()
    assert len(got) >= 2
    for s, e, a in got:
        assert e - s <= 30.0 + 0.3


def test_segmenter_silence_only_yields_nothing(silero_model):
    seg = vad.Segmenter()
    got = _feed_in_chunks(seg, _pcm(np.zeros(5 * SR, "int16")), 0.0) + seg.flush()
    assert got == []


def test_forced_30s_cut_has_no_overlap(silero_model):
    """At a forced cut there is no pause to pad into: padding there would send the
    same audio twice (words duplicated across the two segments)."""
    audio = np.tile(_speech(3.0), 14)  # ~42 s of continuous speech
    seg = vad.Segmenter()
    got = _feed_in_chunks(seg, _pcm(audio), 0.0, chunk_s=0.5) + seg.flush()
    assert len(got) >= 2
    for (s1, e1, a1), (s2, e2, a2) in zip(got, got[1:]):
        assert e1 <= s2 + 1e-6, (e1, s2)
    for s, e, a in got:
        assert abs(len(a) / 2 / SR - (e - s)) < 0.01


# --- SpeechGate: which audio goes to a cloud engine ------------------------------


def _energy(window: np.ndarray) -> float:
    """Model-free speech probability: loud = speech."""
    return 1.0 if float(np.sqrt((window ** 2).mean())) > 0.01 else 0.0


def _loud(seconds: float) -> np.ndarray:
    rng = np.random.default_rng(1)
    return (rng.standard_normal(int(seconds * SR)) * 3000).astype("int16")


def _quiet(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * SR), "int16")


def _gate_run(audio: np.ndarray, chunk_s: float = 0.1, t0: float = 0.0, **kw):
    gate = vad.SpeechGate(prob=_energy, **kw)
    pcm = _pcm(audio)
    step = max(2, int(chunk_s * SR) * 2)
    out = []
    for i in range(0, len(pcm), step):
        out += gate.feed(pcm[i : i + step], t0 + i / 2 / SR)
    return gate, out


def _check_pieces(out, audio: np.ndarray, t0: float = 0.0):
    """Every piece is the source audio at its time; pieces are in time order, disjoint."""
    pcm = _pcm(audio)
    for (t, b), nxt in zip(out, out[1:] + [None]):
        a = int(round((t - t0) * SR)) * 2
        assert pcm[a : a + len(b)] == b
        if nxt is not None:
            assert t + len(b) / 2 / SR <= nxt[0] + 1e-6


def test_gate_silence_sends_nothing():
    gate, out = _gate_run(_quiet(10))
    assert out == [] and gate.intervals == [] and not gate.open


def test_gate_sends_preroll_speech_and_hangover_only():
    audio = np.concatenate([_quiet(5), _loud(2), _quiet(6)])
    gate, out = _gate_run(audio)
    _check_pieces(out, audio)
    assert len(gate.intervals) == 1
    (a, b), = gate.intervals
    assert a == pytest.approx(5.0 - vad.PREROLL_S, abs=0.04)
    assert b == pytest.approx(7.0 + vad.HANGOVER_S, abs=0.07)
    assert vad.PREROLL_S >= 0.4 and vad.HANGOVER_S > 1.5  # ElevenLabs commits after 1.5 s
    sent = sum(len(p) for _, p in out) / 2 / SR
    assert sent == pytest.approx(b - a, abs=1e-6)
    assert not gate.open


def test_gate_long_gap_gives_two_runs_short_pause_one():
    audio = np.concatenate([_quiet(1), _loud(1), _quiet(1.0), _loud(1), _quiet(10), _loud(1),
                            _quiet(3)])
    gate, out = _gate_run(audio)
    _check_pieces(out, audio)
    assert len(gate.intervals) == 2
    (a1, b1), (a2, b2) = gate.intervals
    assert a1 == pytest.approx(0.5, abs=0.04) and b1 == pytest.approx(4.0 + vad.HANGOVER_S, abs=0.07)
    assert a2 == pytest.approx(14.0 - vad.PREROLL_S, abs=0.04)


def test_gate_speech_at_start_has_no_preroll():
    audio = np.concatenate([_loud(1), _quiet(4)])
    gate, out = _gate_run(audio)
    assert gate.intervals[0][0] == pytest.approx(0.0, abs=1e-6)
    _check_pieces(out, audio)


@pytest.mark.parametrize("chunk_s", [0.001, 0.02, 0.0321, 0.5, 3.0])
def test_gate_result_does_not_depend_on_chunk_size(chunk_s):
    audio = np.concatenate([_quiet(3), _loud(1.3), _quiet(5), _loud(0.4), _quiet(4)])
    ref, _ = _gate_run(audio, chunk_s=0.1, t0=100.0)
    gate, out = _gate_run(audio, chunk_s=chunk_s, t0=100.0)
    _check_pieces(out, audio, t0=100.0)
    assert len(gate.intervals) == len(ref.intervals) == 2
    for (a, b), (c, d) in zip(gate.intervals, ref.intervals):
        # decisions happen per 32 ms window; only the routing of a partial window differs
        assert a == pytest.approx(c, abs=0.033) and b == pytest.approx(d, abs=0.033)


def test_gate_passed_intersects_intervals():
    audio = np.concatenate([_quiet(2), _loud(1), _quiet(8), _loud(1), _quiet(4)])
    gate, _ = _gate_run(audio)
    (a1, b1), (a2, b2) = gate.intervals
    assert gate.passed(0.0, 100.0) == [(a1, b1), (a2, b2)]
    assert gate.passed(2.0, a2 + 0.5) == [(2.0, b1), (a2, a2 + 0.5)]
    assert gate.passed(b1, a2) == []
    assert gate.passed(5.0, 5.0) == []


def test_gate_new_position_drops_stale_preroll():
    """A jump in time (not expected from the daemon) never sends audio from before it."""
    gate = vad.SpeechGate(prob=_energy)
    gate.feed(_pcm(_quiet(1)), 0.0)
    out = gate.feed(_pcm(_loud(1)), 50.0)
    assert out[0][0] == pytest.approx(50.0)


def test_gate_speech_probability_from_silero(silero_model):
    audio = np.concatenate([_quiet(4), _speech(2.0), _quiet(6)])
    gate = vad.SpeechGate()
    pcm = _pcm(audio)
    out = []
    for i in range(0, len(pcm), 16000):
        out += gate.feed(pcm[i : i + 16000], i / 2 / SR)
    assert len(gate.intervals) == 1
    (a, b), = gate.intervals
    assert a <= 4.0 - 0.3 and b >= 6.0 + 1.5
    assert b - a < 5.0


@pytest.mark.parametrize("kind", ["tone", "noise", "clicks"])
def test_gate_does_not_stay_open_on_non_speech(silero_model, kind):
    n = 30 * SR
    rng = np.random.default_rng(7)
    if kind == "tone":  # a held chord
        t = np.arange(n) / SR
        x = sum(np.sin(2 * np.pi * f * t) for f in (220, 277, 330)) * 3000
    elif kind == "noise":
        x = rng.standard_normal(n) * 1500
    else:  # typing: short clicks at random intervals
        x = np.zeros(n)
        for at in rng.integers(0, n - 200, 120):
            x[at : at + 160] = rng.standard_normal(160) * 8000
    gate = vad.SpeechGate()
    pcm = _pcm(x.astype("int16"))
    for i in range(0, len(pcm), 16000):
        gate.feed(pcm[i : i + 16000], i / 2 / SR)
    sent = sum(b - a for a, b in gate.intervals)
    assert sent < 0.25 * 30, (kind, sent)


def test_model_download_from_two_sources_at_once(ears_home, monkeypatch, tmp_path):
    """Both sources may load the gate at first audio: two downloads must not share
    a temporary file."""
    import hashlib
    import io
    import threading
    import time as _time

    d = tmp_path / "models"
    monkeypatch.setenv("EARS_MODELS_DIR", str(d))
    data = b"model-bytes" * 1000
    monkeypatch.setattr(vad, "MODEL_SHA256", hashlib.sha256(data).hexdigest())

    class Slow(io.BytesIO):
        def read(self, *a):
            _time.sleep(0.2)
            return super().read(*a)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    seen = []
    real_write = Path.write_bytes

    def spy(self, b):
        seen.append(self.name)
        _time.sleep(0.1)
        return real_write(self, b)

    monkeypatch.setattr(vad.urllib.request, "urlopen", lambda url, timeout: Slow(data))
    monkeypatch.setattr(Path, "write_bytes", spy)
    out, errs = [], []

    def run():
        try:
            out.append(vad.ensure_model())
        except Exception as e:  # pragma: no cover - the failure being tested
            errs.append(e)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errs == [] and len(out) == 2
    assert (d / "silero_vad.onnx").read_bytes() == data
    assert len(set(seen)) == 2  # each download had its own temporary file
    assert [p.name for p in d.iterdir()] == ["silero_vad.onnx"]
