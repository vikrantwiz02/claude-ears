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
