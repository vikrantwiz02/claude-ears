import asyncio
import os
import struct
import sys
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from ears import audio_store, frames

FAKE = Path(__file__).parent / "fake_capture.py"
RATE = 16000


def make_wav(path: Path, seconds: float, seed: int) -> bytes:
    rng = np.random.default_rng(seed)
    data = rng.integers(-20000, 20000, int(seconds * RATE), dtype=np.int16)
    sf.write(str(path), data, RATE, subtype="PCM_16")
    return data.tobytes()


def feed(data: bytes) -> asyncio.StreamReader:
    r = asyncio.StreamReader()
    r.feed_data(data)
    r.feed_eof()
    return r


async def collect(reader):
    return [f async for f in frames.read_frames(reader)]


def frame(src: int, payload: bytes) -> bytes:
    return bytes([src]) + struct.pack("<I", len(payload)) + payload


async def test_read_frames_roundtrip(tmp_path):
    mic = make_wav(tmp_path / "m.wav", 1.01, 1)  # last frame short
    sysb = make_wav(tmp_path / "s.wav", 0.5, 2)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(FAKE), str(tmp_path / "m.wav"), str(tmp_path / "s.wav"),
        stdout=asyncio.subprocess.PIPE,
    )
    got = await collect(proc.stdout)
    await proc.wait()
    assert b"".join(p for s, p in got if s == 0) == mic
    assert b"".join(p for s, p in got if s == 1) == sysb


async def test_truncated_header_raises():
    with pytest.raises(frames.FrameError):
        await collect(feed(b"\x00\x80\x02"))


async def test_truncated_payload_raises():
    with pytest.raises(frames.FrameError):
        await collect(feed(frame(0, b"\x00" * 640)[:-10]))


async def test_clean_eof_and_empty():
    assert await collect(feed(b"")) == []
    assert await collect(feed(frame(1, b"\x01\x00" * 10))) == [(1, b"\x01\x00" * 10)]


async def test_bad_source_oversize_odd():
    with pytest.raises(frames.FrameError):
        await collect(feed(frame(5, b"\x00\x00")))
    with pytest.raises(frames.FrameError):
        await collect(feed(bytes([0]) + struct.pack("<I", 1_048_578)))
    with pytest.raises(frames.FrameError):
        await collect(feed(frame(0, b"\x00\x00\x00")))


def test_store_and_read_span(tmp_path):
    pcm = make_wav(tmp_path / "x.wav", 3.0, 3)
    store = audio_store.AudioStore(tmp_path)
    for i in range(0, len(pcm), 640):
        store.write(0, pcm[i : i + 640])
    store.close()
    store.close()  # idempotent
    assert (tmp_path / "audio-mic.flac").exists()
    assert not (tmp_path / "audio-system.flac").exists()
    assert audio_store.read_span(tmp_path, 0, 1.0, 2.0) == pcm[32000:64000]
    # clamps
    assert audio_store.read_span(tmp_path, 0, 2.5, 10.0) == pcm[80000:]
    assert audio_store.read_span(tmp_path, 0, 5.0, 6.0) == b""
    assert audio_store.read_span(tmp_path, 0, 2.0, 1.0) == b""
    assert audio_store.read_span(tmp_path, 1, 0.0, 1.0) == b""


def test_method_reads_through_last_sample_without_close(tmp_path):
    pcm = make_wav(tmp_path / "x.wav", 3.0, 4)
    store = audio_store.AudioStore(tmp_path)
    try:
        for i in range(0, len(pcm), 640):
            store.write(1, pcm[i : i + 640])
        assert store.read_span(1, 0.0, 3.0) == pcm
        assert store.read_span(1, 2.9, 99.0) == pcm[92800:]
        assert store.read_span(1, 1.0, 2.0) == pcm[32000:64000]
        assert store.read_span(0, 0.0, 1.0) == b""
        assert store.read_span(1, 3.0, 4.0) == b""
    finally:
        store.close()


def test_method_span_straddles_ring_boundary(tmp_path):
    pcm = make_wav(tmp_path / "x.wav", 5.0, 5)
    store = audio_store.AudioStore(tmp_path, ring_seconds=2)
    try:
        for i in range(0, len(pcm), 640):
            store.write(0, pcm[i : i + 640])
        # ring holds 3.0-5.0 s; span 2.0-4.0 crosses its start
        assert store.read_span(0, 2.0, 4.0) == pcm[64000:128000]
        assert store.read_span(0, 0.0, 5.0) == pcm
        assert store.read_span(0, 0.5, 1.5) == pcm[16000:48000]  # fully in FLAC
    finally:
        store.close()


def _session(home: Path, name: str, age_days: float, now: float) -> Path:
    d = home / "sessions" / name
    d.mkdir(parents=True)
    (d / "audio-mic.flac").write_bytes(b"x")
    (d / "audio-system.flac").write_bytes(b"x")
    (d / "transcript.md").write_text("t")
    return d


def test_cleanup_deletes_only_old_flac(ears_home):
    from datetime import datetime, timedelta

    now = datetime(2026, 12, 16, 12, 0)
    old = _session(ears_home, (now - timedelta(days=8)).strftime("%Y-%m-%d-%H%M"), 8, 0)
    new = _session(ears_home, (now - timedelta(days=6)).strftime("%Y-%m-%d-%H%M") + "-2", 6, 0)
    junk = ears_home / "sessions" / "not-a-date"
    junk.mkdir()
    (junk / "audio-mic.flac").write_bytes(b"x")
    # unparseable name falls back to mtime: make it fresh -> kept
    deleted = audio_store.cleanup(ears_home, 7, now.timestamp())
    assert sorted(deleted) == sorted([old / "audio-mic.flac", old / "audio-system.flac"])
    assert (old / "transcript.md").exists()
    assert (new / "audio-mic.flac").exists() and (new / "audio-system.flac").exists()
    assert (junk / "audio-mic.flac").exists()
    # old mtime fallback
    ancient = time.time() - 30 * 86400
    os.utime(junk, (ancient, ancient))
    deleted = audio_store.cleanup(ears_home, 7, time.time())
    assert deleted == [junk / "audio-mic.flac"]
