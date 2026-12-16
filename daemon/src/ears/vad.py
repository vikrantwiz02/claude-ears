"""Silero VAD segmenter: cuts a continuous 16 kHz stream on pauses."""

import hashlib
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
    tmp = path.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(path)
    return path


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
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(ensure_model()), sess_options=opts, providers=["CPUExecutionProvider"]
        )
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
