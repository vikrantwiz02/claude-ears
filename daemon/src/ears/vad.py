"""Silero VAD segmenter: cuts a continuous 16 kHz stream on pauses."""

import hashlib
import os
import threading
import urllib.request
from pathlib import Path

import numpy as np

from ears.paths import models_dir

SAMPLE_RATE = 16000
WINDOW = 512  # samples per Silero v5/v6 step at 16 kHz (32 ms)
CONTEXT = 64  # samples of previous audio prepended to every window
BYTES_PER_SAMPLE = 2

# Pinned to a release tag, not master.
MODEL_URL = (
    "https://raw.githubusercontent.com/snakers4/silero-vad/v6.3/"
    "src/silero_vad/data/silero_vad.onnx"
)
MODEL_SHA256 = "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"


def ensure_model() -> Path:
    """Return the Silero model path, downloading and hash-checking if missing."""
    path = models_dir() / "silero_vad.onnx"
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(MODEL_URL, timeout=60) as r:
        data = r.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != MODEL_SHA256:
        raise RuntimeError(f"silero_vad.onnx hash mismatch: {digest}")
    # both sources may download at once: each writes its own temporary file
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _load_session():
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.inter_op_num_threads = 1
    opts.intra_op_num_threads = 1
    return ort.InferenceSession(
        str(ensure_model()), sess_options=opts, providers=["CPUExecutionProvider"]
    )


class Segmenter:
    """Feed contiguous PCM; get back (start, end, audio) for finished speech.

    Times are session seconds: `t` of the first feed anchors sample 0 and the
    stream is assumed contiguous after that.
    """

    START_THRESHOLD = 0.5
    END_THRESHOLD = 0.35
    PAD_S = 0.1
    MIN_SPEECH_S = 0.2

    def __init__(self, min_silence_ms: int = 500, max_segment_s: float = 30):
        self._session = _load_session()
        self.min_silence = min_silence_ms / 1000
        self.max_segment = max_segment_s
        self._t0: float | None = None
        self._reset_stream()

    def _reset_stream(self) -> None:
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros(CONTEXT, dtype=np.float32)
        self._pending = bytearray()  # bytes not yet forming a full window
        self._audio = bytearray()  # samples from `_audio_start` onward
        self._audio_start = 0  # sample index of _audio[0]
        self._n = 0  # samples consumed by the model so far
        self._speech_start: int | None = None  # sample index
        self._forced_start = False  # the open segment began at a forced (max-length) cut
        self._last_speech_end = 0  # sample index
        self._silence_run = 0

    def _prob(self, window: np.ndarray) -> float:
        x = np.concatenate([self._context, window])[None, :]
        out, self._state = self._session.run(
            None,
            {"input": x, "state": self._state, "sr": np.array(SAMPLE_RATE, dtype=np.int64)},
        )
        self._context = x[0, -CONTEXT:]
        return float(out[0, 0])

    def _time(self, sample: int) -> float:
        return (self._t0 or 0.0) + sample / SAMPLE_RATE

    def _cut(self, start: int, end: int, pad_end: bool = True) -> tuple[float, float, bytes] | None:
        """Audio [start, end) with PAD_S of context on each side, except at a forced
        cut (no pause there): a segment starting at one gets no padding before, the
        segment ending at one none after, so no audio is sent twice."""
        pad = int(self.PAD_S * SAMPLE_RATE)
        lo = start if self._forced_start else max(start - pad, self._audio_start)
        hi = min(end + pad if pad_end else end,
                 self._audio_start + len(self._audio) // BYTES_PER_SAMPLE)
        if (end - start) / SAMPLE_RATE < self.MIN_SPEECH_S:
            return None
        a = bytes(
            self._audio[
                (lo - self._audio_start) * BYTES_PER_SAMPLE : (hi - self._audio_start)
                * BYTES_PER_SAMPLE
            ]
        )
        return self._time(lo), self._time(hi), a

    def _trim(self, keep_from: int) -> None:
        drop = keep_from - self._audio_start
        if drop > 0:
            del self._audio[: drop * BYTES_PER_SAMPLE]
            self._audio_start = keep_from

    def feed(self, pcm: bytes, t: float) -> list[tuple[float, float, bytes]]:
        if self._t0 is None:
            self._t0 = t
        self._audio += pcm
        self._pending += pcm
        out: list[tuple[float, float, bytes]] = []
        step = WINDOW * BYTES_PER_SAMPLE
        max_samples = int(self.max_segment * SAMPLE_RATE)
        min_silence_samples = int(self.min_silence * SAMPLE_RATE)
        while len(self._pending) >= step:
            window = (
                np.frombuffer(bytes(self._pending[:step]), dtype="<i2").astype(np.float32)
                / 32768.0
            )
            del self._pending[:step]
            p = self._prob(window)
            frame_start = self._n
            self._n += WINDOW
            if self._speech_start is None:
                if p >= self.START_THRESHOLD:
                    self._speech_start = frame_start
                    self._forced_start = False
                    self._last_speech_end = self._n
                    self._silence_run = 0
                else:
                    # not speaking: keep only the pre-roll
                    self._trim(max(self._audio_start, self._n - int(self.PAD_S * SAMPLE_RATE)))
                continue
            if p >= self.END_THRESHOLD:
                self._last_speech_end = self._n
                self._silence_run = 0
            else:
                self._silence_run += WINDOW
            if self._silence_run >= min_silence_samples:
                seg = self._cut(self._speech_start, self._last_speech_end)
                if seg:
                    out.append(seg)
                self._speech_start = None
                self._trim(max(self._audio_start, self._n - int(self.PAD_S * SAMPLE_RATE)))
            elif self._n - self._speech_start >= max_samples:
                seg = self._cut(self._speech_start, self._n, pad_end=False)
                if seg:
                    out.append(seg)
                self._speech_start = self._n
                self._forced_start = True
                self._last_speech_end = self._n
                self._silence_run = 0
                self._trim(max(self._audio_start, self._n - int(self.PAD_S * SAMPLE_RATE)))
        return out

    def flush(self) -> list[tuple[float, float, bytes]]:
        """Emit speech still open at end of stream and reset."""
        out: list[tuple[float, float, bytes]] = []
        if self._speech_start is not None:
            seg = self._cut(self._speech_start, max(self._last_speech_end, self._speech_start))
            if seg:
                out.append(seg)
        t_next = self._time(self._n + len(self._pending) // BYTES_PER_SAMPLE)
        self._reset_stream()
        self._t0 = t_next
        return out


# --- speech gate ------------------------------------------------------------------

PREROLL_S = 0.5  # audio kept from before speech starts, so first syllables are sent
# Sending goes on this long after the last speech: longer than the 1.5 s of silence
# after which ElevenLabs commits a segment, so every utterance is still committed
# (its client holds back up to 100 ms, so 1.8 s would leave little margin).
HANGOVER_S = 2.0
GATE_THRESHOLD = 0.5
_EPS = 1e-4


class SileroProb:
    """Streaming Silero speech probability for consecutive 512-sample windows."""

    def __init__(self):
        self._session = _load_session()
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros(CONTEXT, dtype=np.float32)
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)

    def __call__(self, window: np.ndarray) -> float:
        x = np.concatenate([self._context, window])[None, :]
        out, self._state = self._session.run(
            None, {"input": x, "state": self._state, "sr": self._sr})
        self._context = x[0, -CONTEXT:]
        return float(out[0, 0])


class SpeechGate:
    """Decides, per audio source, which audio is worth sending to a cloud engine.

    Feed contiguous 16 kHz PCM with its session time; get back (t, pcm) pieces
    to send. Audio is judged in 32 ms windows. While the gate is closed the last
    PREROLL_S of audio waits in a ring buffer; a window with speech opens the
    gate and sends that buffer first. The gate closes HANGOVER_S after the last
    window with speech. Audio between two decisions follows the current state,
    so nothing is held back while the gate is open.

    `intervals` lists the session spans passed so far ([start, end], in order);
    `passed(start, end)` intersects them with a span (for replays).
    `prob` (a callable taking a float32 window, for tests) defaults to Silero.
    """

    def __init__(self, prob=None, preroll_s: float = PREROLL_S,
                 hangover_s: float = HANGOVER_S, threshold: float = GATE_THRESHOLD):
        self._prob = prob if prob is not None else SileroProb()
        self._preroll = int(preroll_s * SAMPLE_RATE) * BYTES_PER_SAMPLE
        self._hangover = hangover_s
        self._threshold = threshold
        self.open = False
        self.intervals: list[list[float]] = []
        self._ring = bytearray()
        self._ring_t = 0.0  # session time of _ring[0]
        self._win = bytearray()  # samples of the window being filled
        self._next: float | None = None  # session time the next feed should start at
        self._last_speech = float("-inf")

    def feed(self, pcm: bytes, t: float) -> list[tuple[float, bytes]]:
        if self._next is not None and abs(t - self._next) > 1e-3:
            self._win.clear()  # not the audio we were judging: start over here
            self._ring.clear()
        self._next = t + len(pcm) / BYTES_PER_SAMPLE / SAMPLE_RATE
        out: list[tuple[float, bytes]] = []
        step = WINDOW * BYTES_PER_SAMPLE
        pos = 0
        while pos < len(pcm):
            take = min(step - len(self._win), len(pcm) - pos)
            chunk = pcm[pos : pos + take]
            self._route(chunk, t + pos / BYTES_PER_SAMPLE / SAMPLE_RATE, out)
            self._win += chunk
            pos += take
            if len(self._win) == step:
                x = np.frombuffer(bytes(self._win), dtype="<i2").astype(np.float32) / 32768.0
                self._win.clear()
                self._decide(self._prob(x), t + pos / BYTES_PER_SAMPLE / SAMPLE_RATE, out)
        return _merge(out)

    def passed(self, start: float, end: float) -> list[tuple[float, float]]:
        out = []
        for a, b in self.intervals:
            lo, hi = max(a, start), min(b, end)
            if hi - lo > 1e-6:
                out.append((lo, hi))
        return out

    def _route(self, chunk: bytes, t: float, out: list) -> None:
        if self.open:
            out.append((t, chunk))
            self._extend(t, t + len(chunk) / BYTES_PER_SAMPLE / SAMPLE_RATE)
            return
        if not self._ring:
            self._ring_t = t
        self._ring += chunk
        excess = len(self._ring) - self._preroll
        if excess > 0:
            del self._ring[:excess]
            self._ring_t += excess / BYTES_PER_SAMPLE / SAMPLE_RATE

    def _decide(self, p: float, now: float, out: list) -> None:
        if p >= self._threshold:
            self._last_speech = now
            if not self.open:
                self.open = True
                if self._ring:
                    ring, t = bytes(self._ring), self._ring_t
                    self._ring.clear()
                    out.append((t, ring))
                    self._extend(t, t + len(ring) / BYTES_PER_SAMPLE / SAMPLE_RATE)
        elif self.open and now - self._last_speech >= self._hangover - _EPS:
            self.open = False

    def _extend(self, a: float, b: float) -> None:
        if self.intervals and abs(self.intervals[-1][1] - a) < _EPS:
            self.intervals[-1][1] = b
        else:
            self.intervals.append([a, b])


def _merge(pieces: list[tuple[float, bytes]]) -> list[tuple[float, bytes]]:
    """Join pieces that follow each other in time."""
    out: list[tuple[float, bytearray]] = []
    for t, b in pieces:
        if out and abs(out[-1][0] + len(out[-1][1]) / BYTES_PER_SAMPLE / SAMPLE_RATE - t) < _EPS:
            out[-1][1].extend(b)
        else:
            out.append((t, bytearray(b)))
    return [(t, bytes(b)) for t, b in out]
