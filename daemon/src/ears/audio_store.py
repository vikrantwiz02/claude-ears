"""FLAC storage for each audio source, span reads, and retention cleanup."""

from datetime import datetime
from pathlib import Path

import numpy as np
import soundfile as sf

RATE = 16000
NAMES = {0: "audio-mic.flac", 1: "audio-system.flac"}


class AudioStore:
    """Writes each source to its own FLAC, opened on that source's first write."""

    def __init__(self, session: Path, ring_seconds: float = 900.0):
        self.session = Path(session)
        self._files: dict[int, sf.SoundFile] = {}
        self._ring_samples = int(ring_seconds * RATE)
        self._ring: dict[int, bytearray] = {}  # most recent PCM per source
        self._total: dict[int, int] = {}  # samples written per source
        self._closed = False

    def write(self, source: int, pcm: bytes) -> None:
        if self._closed:
            raise ValueError("AudioStore is closed")
        f = self._files.get(source)
        if f is None:
            f = sf.SoundFile(
                str(self.session / NAMES[source]), "w",
                samplerate=RATE, channels=1, format="FLAC", subtype="PCM_16",
            )
            self._files[source] = f
        f.write(np.frombuffer(pcm, dtype="<i2"))
        ring = self._ring.setdefault(source, bytearray())
        ring += pcm
        self._total[source] = self._total.get(source, 0) + len(pcm) // 2
        excess = len(ring) - self._ring_samples * 2
        if excess > 0:
            del ring[:excess]

    def read_span(self, source: int, start: float, end: float) -> bytes:
        """Like the module-level read_span, but safe while still recording.

        Recent audio comes from the in-memory ring; only parts older than the
        ring are read from the FLAC (well behind the encoder's tail).
        """
        total = self._total.get(source, 0)
        first = max(0, int(round(start * RATE)))
        last = min(int(round(end * RATE)), total)
        if last <= first:
            return b""
        ring = self._ring[source]
        ring_start = total - len(ring) // 2
        out = b""
        if first < ring_start:
            old_end = min(last, ring_start)
            self.flush()
            out = _read_samples(self.session / NAMES[source], first, old_end)
            if len(out) != (old_end - first) * 2:
                raise ValueError("FLAC read shorter than expected")
            first = old_end
        if last > first:
            out += bytes(ring[(first - ring_start) * 2 : (last - ring_start) * 2])
        return out

    def flush(self) -> None:
        """Flush written audio to disk so read_span can see it mid-session."""
        for f in self._files.values():
            f.flush()

    def close(self) -> None:
        for f in self._files.values():
            f.close()
        self._files.clear()
        self._closed = True


def _read_samples(path: Path, first: int, last: int) -> bytes:
    with sf.SoundFile(str(path)) as f:
        last = min(last, f.frames)
        if last <= first:
            return b""
        f.seek(first)
        return f.read(last - first, dtype="int16").astype("<i2").tobytes()


def read_span(session: Path, source: int, start: float, end: float) -> bytes:
    """Int16 LE PCM for [start, end) seconds from a closed FLAC, clamped to
    its length. b"" only for a missing file or empty span; decode errors raise.
    Use AudioStore.read_span while recording."""
    path = Path(session) / NAMES[source]
    if not path.exists() or end <= start:
        return b""
    return _read_samples(path, max(0, int(round(start * RATE))), int(round(end * RATE)))


def _session_time(folder: Path) -> float:
    try:
        return datetime.strptime(folder.name[:15], "%Y-%m-%d-%H%M").timestamp()
    except ValueError:
        return folder.stat().st_mtime


def cleanup(home: Path, retention_days: int, now: float) -> list[Path]:
    """Delete audio-*.flac in sessions older than retention_days; return them."""
    sessions = Path(home) / "sessions"
    deleted: list[Path] = []
    if not sessions.is_dir():
        return deleted
    limit = retention_days * 86400
    for folder in sorted(sessions.iterdir()):
        if not folder.is_dir():
            continue
        try:
            age = now - _session_time(folder)
        except OSError:
            continue
        if age <= limit:
            continue
        for f in sorted(folder.glob("audio-*.flac")):
            f.unlink()
            deleted.append(f)
    return deleted
