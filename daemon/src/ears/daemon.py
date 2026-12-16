"""Recording daemon: capture frames -> FLAC + speech engines -> live.jsonl.

Layout (one asyncio loop, no threads):

- capture task: runs ears-capture, reads frames, writes every frame to the
  AudioStore and appends it to that source's audio buffer. Restarts the
  capture on exit 5 or an unexpected end (backoff 1/2/4 s, at most 3 restarts
  in 10 minutes), zero-padding the dead time so FLAC time stays session time.
  When it keeps failing while recording both sources, it goes on with the mic
  only (`--sources mic`), marks the meeting audio "(no audio for ...)" and
  warns in status.json; only a failing mic-only capture ends the recording.
- one _Source per audio source (0 = mic "You", 1 = system "Others"): a single
  task consuming an event queue (audio wake-ups, finals, provider errors,
  ticks, stop). Being the only task that touches its engine, it needs no
  locks. Each started provider gets a reader task that forwards finals() into
  that queue (re-entering finals() after an error, as LocalLive requires).
- transcript writer (at most every TRANSCRIPT_EVERY s), romanizer (every
  ROMANIZE_EVERY s, in the background), ticker (status.json, engine retries)
  and recovery (whisper ensure_running + filling pending lines).

Session time: per source, samples received / 16 kHz (capture zero-pads its own
gaps). The first frame of each capture run is aligned to the wall clock by
zero-padding, so both sources and the FLAC files share one timeline.

No audio is lost on engine trouble: each source tracks `covered` (end of the
last final or pending line). When the engine changes, audio from `covered` to
what was already fed is re-read from the AudioStore and sent to the new engine
before any newer audio. When no engine can run, or local Whisper fails on a
segment, a `pending` line marks the span; it is filled from the AudioStore by
`whisper.transcribe` once `whisper.ensure_running()` works again. Fills run
the span through a VAD Segmenter first and transcribe only speech (Whisper
invents text on silence); a span without speech becomes an empty final line,
which transcript.md skips.

Whisper server ownership (contract with the caller, Task 12): the daemon never
stops a whisper server. The caller builds every LocalLive from make_provider
on ONE shared WhisperServer with `owns_server=False`, passes the same server
as `whisper`, and stops it once after run() returns. The daemon closes local
engines it no longer uses (engine swaps, stop) and expects that to leave the
shared server running for the other source and for pending fills. A running
local engine is never torn down for a cloud retry: the candidate must start
first, and if it fails the same local instance is adopted back.

Speech only to the cloud (config `cloud_speech_only`, default on): cloud engines
bill every second of audio sent, silence included, so each source runs a
SpeechGate (Silero VAD, ears.vad) on its audio and a cloud engine gets only what
the gate passes: speech with a pre-roll before it and a hangover after it. The
local engine still gets everything. The gate's `intervals` are the spans a cloud
engine is meant to get, and they stand in for the audio wherever audio is
re-sent or marked pending: a replay to a cloud engine sends only those spans,
pending lines cover only those spans, and gated-off audio is never a gap. The
engine maps its own audio clock back to session time (the client sends each
piece with its session time). If the gate cannot load, everything is sent.

Pause (`ears pause`, state.json `paused`, applied on SIGUSR1 or the next ticker round):
incoming audio is replaced by silence before anything else sees it, so the FLAC files
and session time keep their length but hold none of it; cloud engines get nothing for
the paused spans (they are cut out, like gated-off audio), the local engine gets the
silence, which it never transcribes. A `— paused HH:MM:SS–HH:MM:SS —` marker line
(speaker "ears") goes to live.jsonl and status.json says `paused`.

Speaker labels: `Others-N` is keyed by (engine instance, provider speaker id),
because a new cloud session numbers its speakers afresh. So after a failover
or reconnect the same person can get a new N.
"""

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from ears import config, events, frames, names, questions, romanize, state, transcript, vad
from ears.audio_store import RATE, AudioStore
from ears.credit import Ledger
from ears.events import Line
from ears.providers.base import LiveProvider, ProviderError
from ears.providers.chain import LOCAL, EngineChain

log = logging.getLogger("ears.daemon")

TRANSCRIPT_EVERY = 0.5  # s between transcript.md rewrites
ROMANIZE_EVERY = 3.0  # s between Hindi romanization batches
RETRY_S = 10.0  # s between engine / whisper retries (and status.json refreshes)
RESTART_BACKOFF = (1.0, 2.0, 4.0)
MAX_RESTARTS = 3
RESTART_WINDOW = 600.0
CAPTURE_EXIT_WAIT = 2.0  # s after closing capture stdin before terminate
DRAIN_CAP = 25.0  # s for flushing engines + romanization (capture stop ≤ 4 s more)
SEND_CHUNK = RATE  # bytes per send (0.5 s)
GAP_MAX = 30.0  # s: longest single pending line while no engine runs
MAX_PAD = 600.0  # s: never zero-pad more than this in one go
START_ATTEMPTS = 3
FILL_ATTEMPTS = 3
FILL_RESERVE = 5.0  # s of the drain cap kept for romanization after a stop fill
TAIL_EPS = 0.05  # s: audio past the last line at stop shorter than this is ignored

SOURCE_NAMES = {0: "mic", 1: "system"}
SPEAKERS = {0: "You", 1: "Others"}
ID_PREFIX = {0: "m", 1: "s"}

CAPTURE_ERROR_CODES = (2, 3, 4)  # ears-capture: mic denied, screen denied, unsupported


def _mmss(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    return f"{s // 60}:{s % 60:02d}"


def _new_segmenter():
    """VAD for gap fills (a function so tests can swap in a model-free one)."""
    return vad.Segmenter()


def _new_gate():
    """Speech gate for audio bound to a cloud engine (swappable in tests)."""
    return vad.SpeechGate()


def _clip(parts: list[tuple[float, bytes]], start: float) -> list[tuple[float, bytes]]:
    """The audio of `parts` from session time `start` on."""
    out = []
    for t, pcm in parts:
        end = t + len(pcm) / 2 / RATE
        if end <= start + 1e-9:
            continue
        if t < start:
            cut = min(len(pcm), int(round((start - t) * RATE)) * 2)
            pcm, t = pcm[cut:], start
        if pcm:
            out.append((t, pcm))
    return out


def _as_provider_error(e: BaseException) -> ProviderError:
    if isinstance(e, ProviderError):
        return e
    return ProviderError(f"engine failed: {e!r}", kind="other")


async def run(
    session: Path,
    mode: str,
    local_only: bool,
    capture_cmd: list[str],
    make_provider: Callable[[str], LiveProvider],
    *,
    has_key: Callable[[str], bool] = lambda name: False,
    ledger: Ledger | None = None,
    whisper=None,
    clock: Callable[[], float] = time.monotonic,
    stop_event: asyncio.Event | None = None,
) -> int:
    """Record until capture ends, SIGTERM/SIGINT or `stop_event`; return exit code.

    0 = normal stop; 2/3/4 = capture refused (permission / unsupported);
    5 = capture kept failing or could not start; 1 = internal error.
    `whisper`: object with async ensure_running() and async transcribe(pcm,
    hints) -> (text, lang), used to fill pending lines (None: they stay
    pending). `clock` drives both session time and the engine chain's retry.
    """
    d = _Daemon(
        Path(session), mode, local_only, list(capture_cmd), make_provider,
        has_key, ledger, whisper, clock, stop_event or asyncio.Event(),
    )
    return await d.main()


class _Daemon:
    def __init__(self, session, mode, local_only, capture_cmd, make, has_key, ledger,
                 whisper, clock, stop):
        self.session = session
        self.mode = mode
        self.local_only = local_only
        self.capture_cmd = capture_cmd
        self.make = make
        self.has_key = has_key
        self.ledger = ledger
        self.whisper = whisper
        self.clock = clock
        self.stop = stop
        self.error: str | None = None
        self.sources: dict[int, _Source] = {}
        self.samples: dict[int, int] = {}  # samples ingested per source
        self.store: AudioStore | None = None
        self.names: list[str] = []
        self.hints: list[str] = []
        self.counters = {0: 0, 1: 0}
        self.speaker_ids: dict[tuple[int, str], int] = {}
        self._speaker_engines: list = []  # keeps engines alive so id() stays unique
        self.pending: dict[str, tuple[int, Line]] = {}  # closed pending lines to fill
        self.fill_failures: dict[str, int] = {}
        self.roman_queue: list[Line] = []
        self.roman_inflight: list[Line] = []
        self.roman_stop = asyncio.Event()
        self.dirty = asyncio.Event()
        self.bg: set[asyncio.Task] = set()
        self.tasks: list[asyncio.Task] = []
        self.closed: list[LiveProvider] = []  # engines already closed (by identity)
        self.t0 = 0.0
        self._signals: list[tuple[int, object]] = []
        self._caplog = None
        self._loghandler: logging.Handler | None = None
        self._store_failed = False
        self.dropped: dict[int, Line] = {}  # source -> its "(no audio ...)" line
        self.capture_warning: str | None = None
        self.speech_only = True  # config cloud_speech_only
        self.gate_warned = False
        self.paused = False
        self.paused_at: float | None = None  # state.json's paused_at while paused
        self.mic_local = False  # config mic_local: the mic never goes to a cloud engine
        self.spellings: list[str] = []  # config names: finals are corrected toward these
        self.paused_spans: dict[int, list[list[float]]] = {}  # source -> paused session spans
        self.pause_mark: Line | None = None

    # --- lifecycle -----------------------------------------------------------

    async def main(self) -> int:
        rc = 1
        try:
            self._setup()
            self.t0 = self.clock()
            self.tasks = [
                asyncio.create_task(self._writer()),
                asyncio.create_task(self._romanizer()),
                asyncio.create_task(self._ticker()),
                asyncio.create_task(self._recovery()),
            ]
            rc = await self._capture_loop()
        except Exception as e:
            log.exception("daemon failed")
            self.error = f"Recording failed unexpectedly: {e}"
            rc = 1
        finally:
            await self._shutdown()
        return rc

    def _setup(self) -> None:
        self._loghandler = logging.FileHandler(self.session / "daemon.log", encoding="utf-8")
        self._loghandler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(self._loghandler)
        log.setLevel(logging.INFO)
        self._fix_partial_line()
        self._resume_counters()
        try:
            cfg = config.load()
        except Exception as e:
            log.warning("config unreadable (%s); using defaults", e)
            cfg = config.Config()
        self.names = list(cfg.providers)
        self.hints = list(cfg.languages)
        self.speech_only = bool(cfg.cloud_speech_only)
        self.mic_local = bool(cfg.mic_local)
        self.spellings = names.clean_names(cfg.names)
        if self.ledger is None:
            try:
                self.ledger = Ledger()
            except Exception as e:
                log.warning("trial ledger config unreadable (%s); using defaults", e)
                self.ledger = Ledger(minutes={})
        self.store = AudioStore(self.session)
        self._caplog = open(self.session / "capture.log", "ab")
        loop = asyncio.get_running_loop()
        for sig, handler in ((signal.SIGTERM, self.stop.set), (signal.SIGINT, self.stop.set),
                             (signal.SIGUSR1, self._reload)):
            try:
                before = signal.getsignal(sig)
                loop.add_signal_handler(sig, handler)
                self._signals.append((sig, before))
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        if any(sig == signal.SIGUSR1 for sig, _ in self._signals):
            self._announce("pause")
        self._reload()
        log.info("recording %s mode=%s local_only=%s", self.session, self.mode, self.local_only)

    def _fix_partial_line(self) -> None:
        path = self.session / events.LIVE_FILE
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                if f.tell() == 0:
                    return
                f.seek(-1, os.SEEK_END)
                last = f.read(1)
        except OSError:
            return
        if last != b"\n":
            with open(path, "ab") as f:
                f.write(b"\n")

    def _resume_counters(self) -> None:
        for line in events.latest(self.session):
            for src, prefix in ID_PREFIX.items():
                head, _, num = line.id.partition("-")
                if head == prefix and num.isdigit():
                    self.counters[src] = max(self.counters[src], int(num))

    async def _shutdown(self) -> None:
        self.stop.set()
        deadline = asyncio.get_running_loop().time() + DRAIN_CAP
        try:
            await asyncio.wait_for(self._drain(deadline), DRAIN_CAP)
        except (TimeoutError, asyncio.TimeoutError):
            log.warning("shutdown drain hit the %.0f s cap", DRAIN_CAP)
        except Exception:
            log.exception("shutdown drain failed")
        leftovers = [s.task for s in self.sources.values() if s.task] + list(self.bg) + self.tasks
        for t in leftovers:
            t.cancel()
        await asyncio.gather(*leftovers, return_exceptions=True)
        self._mark_uncovered()
        for step in (self._romanize_fallback, self._close_dropped, self._close_pause,
                     self._close_ledger, self._close_store,
                     self._write_transcript, self._write_status, self._mark_stopped):
            try:
                step()
            except Exception:
                log.exception("shutdown step %s failed", step.__name__)
        loop = asyncio.get_running_loop()
        for sig, before in self._signals:
            loop.remove_signal_handler(sig)
            try:  # back as it was (SIG_IGN for SIGUSR1 in a real daemon), not the default
                signal.signal(sig, before if before is not None else signal.SIG_DFL)
            except (ValueError, OSError, TypeError):
                pass
        if self._caplog is not None:
            self._caplog.close()
        log.info("stopped%s", f": {self.error}" if self.error else "")
        if self._loghandler is not None:
            log.removeHandler(self._loghandler)
            self._loghandler.close()

    def _mark_uncovered(self) -> None:
        """A source cut off by the drain cap: audio it received past its last line
        gets a pending line (filled by a later run's tools, or shown as pending)."""
        for idx, s in sorted(self.sources.items()):
            try:
                s.close_gap()
                end = self.samples.get(idx, 0) / RATE
                if s.gate is not None:  # gated-off audio is not missing; unjudged audio is
                    spans = s.gate.passed(s.covered, s.fed_t)
                    spans.append((max(s.covered, s.fed_t), end))
                else:
                    spans = [(s.covered, end)]
                for a, b in spans:
                    if b > a + TAIL_EPS:
                        log.warning("%s: %.1f-%.1f s not transcribed before the stop cap",
                                    SOURCE_NAMES[idx], a, b)
                        s._pending_line(a, b)
            except Exception:
                log.exception("could not mark the untranscribed end of %s", SOURCE_NAMES[idx])

    async def _drain(self, deadline: float) -> None:
        for s in self.sources.values():
            s.q.put_nowait(("stop",))
        await asyncio.gather(*(s.task for s in self.sources.values() if s.task),
                             return_exceptions=True)
        while self.bg:
            await asyncio.gather(*list(self.bg), return_exceptions=True)
        budget = deadline - asyncio.get_running_loop().time() - FILL_RESERVE
        if self.whisper is not None and self.pending and budget > 1.0:
            try:  # one bounded last attempt to fill pending lines
                await asyncio.wait_for(self._stop_fill(), budget)
            except (TimeoutError, asyncio.TimeoutError):
                log.info("pending lines left unfilled at stop (time cap)")
            except Exception:
                log.exception("fill at stop failed")
        self.roman_stop.set()
        if self.tasks:
            await asyncio.gather(self.tasks[1], return_exceptions=True)  # romanizer

    async def _stop_fill(self) -> None:
        await self.whisper.ensure_running()
        await self._fill()

    def _romanize_fallback(self) -> None:
        """Hindi lines the romanizer did not reach: library fallback, uncorrected."""
        lines, self.roman_inflight, self.roman_queue = (
            self.roman_inflight + self.roman_queue, [], [],
        )
        for line in lines:
            try:
                text = romanize.fallback(line.text)
            except Exception:
                log.exception("romanize fallback failed for %s", line.id)
                continue
            events.append(self.session, replace(line, rev=line.rev + 1, text=text,
                                                status="uncorrected"))

    def _close_ledger(self) -> None:
        if self.ledger is not None:
            self.ledger.flush()

    def _close_store(self) -> None:
        if self.store is not None:
            self.store.close()

    def _mark_stopped(self) -> None:
        me = self.session.resolve()

        def fin(s: state.State):
            try:
                if Path(s.session).resolve() != me:
                    return None
            except OSError:
                return None
            s.stopped_at = time.time()
            if self.error:
                s.error = self.error
            return s

        state.update(fin)

    # --- capture -------------------------------------------------------------

    def now(self) -> float:
        """Wall-clock session time."""
        return self.clock() - self.t0

    async def _wait_stop(self, seconds: float) -> bool:
        try:
            await asyncio.wait_for(self.stop.wait(), seconds)
            return True
        except (TimeoutError, asyncio.TimeoutError):
            return False

    async def _capture_loop(self) -> int:
        restarts: list[float] = []
        died_at: float | None = None
        while True:
            if self.stop.is_set():
                return 0
            try:
                proc = await asyncio.create_subprocess_exec(
                    *self.capture_cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=self._caplog,
                )
            except OSError as e:
                self.error = f"Could not start the recorder ({e})."
                return 5
            stopper = asyncio.create_task(self._stop_capture(proc))
            unseen = {0, 1}
            broken = False
            try:
                async for src, pcm in frames.read_frames(proc.stdout):
                    if src in unseen:
                        unseen.discard(src)
                        self._align(src, len(pcm), died_at)
                    self._ingest(src, pcm)
            except frames.FrameError as e:
                log.warning("capture stream broken: %s", e)
                broken = True
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()  # nobody reads its stdout any more
            rc = await proc.wait()
            stopper.cancel()
            await asyncio.gather(stopper, return_exceptions=True)
            if self.stop.is_set():
                return 0
            if rc == 0 and not broken:
                log.warning("capture exited 0 without a stop request")
                self.error = "The recorder was stopped from outside ears."
                return 0
            if rc in CAPTURE_ERROR_CODES:
                from ears import setup  # names the app to allow (TERM_PROGRAM)

                self.error = setup.permission_fix(rc, os.environ.get("TERM_PROGRAM"))
                return rc
            t = self.clock()
            restarts = [r for r in restarts if t - r < RESTART_WINDOW]
            if len(restarts) >= MAX_RESTARTS and self._drop_system(rc):
                restarts = []
                died_at = self.now()
                continue
            if len(restarts) >= MAX_RESTARTS:
                self.error = (
                    f"The recorder kept failing (exit {rc}); stopped after {MAX_RESTARTS} "
                    f"restarts in {int(RESTART_WINDOW // 60)} minutes. Details: "
                    f"{self.session / 'capture.log'}"
                )
                return 5
            delay = RESTART_BACKOFF[min(len(restarts), len(RESTART_BACKOFF) - 1)]
            restarts.append(t)
            died_at = self.now()
            log.warning("capture exited (%s); restarting in %.1f s", rc, delay)
            if await self._wait_stop(delay):
                return 0

    def _drop_system(self, rc: int) -> bool:
        """Capture kept failing while recording both sources: go on with the mic
        only (ears-capture --sources mic), and mark the meeting audio as missing.
        False when there is nothing to drop (mic-only already, or one source)."""
        try:
            i = self.capture_cmd.index("--sources")
            wanted = self.capture_cmd[i + 1].split(",")
        except (ValueError, IndexError):
            return False
        if 1 in self.dropped or "system" not in wanted or "mic" not in wanted:
            return False
        self.capture_cmd[i + 1] = "mic"
        start = self.samples.get(1, 0) / RATE
        line = Line(id=self.new_id(1), rev=0, start=start, end=start, speaker=SPEAKERS[1],
                    lang="und", text="(no audio from here on — meeting audio capture kept failing)",
                    status="final", provider="ears")
        self.dropped[1] = line
        self.append(1, line)
        self.capture_warning = (
            f"Meeting audio capture kept failing (exit {rc}); recording the mic only since "
            f"{_mmss(self.now())}. Details: {self.session / 'capture.log'}")
        log.warning("system audio capture kept failing (exit %s); continuing with the mic only", rc)
        src = self.sources.get(1)
        if src is not None:
            src.q.put_nowait(("stop",))  # flush its engine; no more audio comes
        self._write_status()
        return True

    def _close_dropped(self) -> None:
        """At stop: the missing meeting audio gets its length."""
        for idx, line in self.dropped.items():
            end = max(self.now(), line.start)
            self.append(idx, replace(line, rev=line.rev + 1, end=end,
                                     text=f"(no audio for {_mmss(end - line.start)} — "
                                          "meeting audio capture kept failing)"))

    async def _stop_capture(self, proc) -> None:
        await self.stop.wait()
        with contextlib.suppress(Exception):
            proc.stdin.close()  # capture treats stdin EOF as stop and flushes
        try:
            await asyncio.wait_for(proc.wait(), CAPTURE_EXIT_WAIT)
            return
        except (TimeoutError, asyncio.TimeoutError):
            pass
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), CAPTURE_EXIT_WAIT)
        except (TimeoutError, asyncio.TimeoutError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    def _align(self, src: int, frame_bytes: int, died_at: float | None) -> None:
        """First frame of a source in a capture run: zero-pad to wall clock."""
        now = self.now()
        pos = self.samples.get(src, 0) / RATE
        pad = min(now - frame_bytes / 2 / RATE - pos, MAX_PAD)
        restarted = died_at is not None and src in self.samples
        if pad > 0.02 or (restarted and pad > 0):
            self._pad(src, pad)
        if restarted:
            gap = max(pad, 0.0)
            dead = max(gap, now - died_at)
            self.append(src, Line(
                id=self.new_id(src), rev=0, start=pos, end=pos + gap, speaker=SPEAKERS[src],
                lang="und", text=f"(no audio for {_mmss(dead)} — recorder restarted)",
                status="final", provider="ears",
            ))

    def _pad(self, src: int, seconds: float) -> None:
        n = int(seconds * RATE)
        while n > 0:
            k = min(n, RATE)
            self._ingest(src, b"\x00\x00" * k)
            n -= k

    def _ingest(self, src: int, pcm: bytes) -> None:
        if self.paused:  # nothing of the paused audio is kept, sent or transcribed
            a = self.samples.get(src, 0) / RATE
            b = a + len(pcm) // 2 / RATE
            spans = self.paused_spans.setdefault(src, [])
            if spans and abs(spans[-1][1] - a) < 1e-6:
                spans[-1][1] = b
            else:
                spans.append([a, b])
            pcm = bytes(len(pcm))
        try:
            self.store.write(src, pcm)
        except Exception as e:
            if not self._store_failed:
                log.error("could not save audio: %s", e)
                self._store_failed = True
        self.samples[src] = self.samples.get(src, 0) + len(pcm) // 2
        s = self.sources.get(src)
        if s is None:
            s = self.sources[src] = _Source(self, src)
            s.task = asyncio.create_task(s.loop())
        s.buf += pcm
        if not s.woken:
            s.woken = True
            s.q.put_nowait(("audio",))

    # --- pause -----------------------------------------------------------------

    def _restore_pause(self) -> None:
        """Write this recording's pause switch and features back into a state.json that
        a writer without them (an older ears) rewrote."""
        me = self.session.resolve()
        has_handler = any(sig == signal.SIGUSR1 for sig, _ in self._signals)

        def put(s: state.State):
            try:
                if Path(s.session).resolve() != me or s.features is not None:
                    return None
            except OSError:
                return None
            s.paused = self.paused
            s.paused_at = (self.paused_at or time.time()) if self.paused else None
            s.features = ["pause"] if has_handler else []
            return s

        state.update(put)

    def _announce(self, feature: str) -> None:
        """Note in state.json (this recording's only) that the daemon can now do this."""
        me = self.session.resolve()

        def add(s: state.State):
            try:
                if Path(s.session).resolve() != me:
                    return None
            except OSError:
                return None
            s.features = sorted(set(s.features or []) | {feature})
            return s

        try:
            state.update(add)
        except Exception:
            log.exception("could not note the %s feature", feature)

    def _reload(self) -> None:
        """Apply the pause switch from state.json (this recording's only) and pick up a
        changed names list."""
        try:
            self.spellings = names.clean_names(config.load().names)
        except Exception:
            log.exception("could not reload the names list")
        try:
            s = state.read()
            if s is None or Path(s.session).resolve() != self.session.resolve():
                return
            if s.features is None:
                # rewritten by an older ears, which knows nothing of pause: never take
                # "not paused" from it; put this recording's own switch back instead
                self._restore_pause()
                return
            if "pause" not in s.features and any(
                    sig == signal.SIGUSR1 for sig, _ in self._signals):
                self._announce("pause")  # start's state.json write may have come after it
            if s.paused and s.paused_at is not None:
                self.paused_at = s.paused_at
            self._set_paused(bool(s.paused))
        except Exception:
            log.exception("could not apply the pause switch")

    def session_time(self) -> float:
        return max(self.samples.values(), default=0) / RATE

    def _set_paused(self, on: bool) -> None:
        if on == self.paused:
            return
        self.paused = on
        t = self.session_time()
        if not on:
            self.paused_at = None
        elif self.paused_at is None:
            self.paused_at = time.time()
        if on:
            self.pause_mark = Line(id=f"p-{uuid.uuid4().hex[:8]}", rev=0, start=t, end=t,
                                   speaker=transcript.MARK_SPEAKER, lang="und",
                                   text=f"— paused since {transcript._stamp(t)} —",
                                   status="final", provider="ears")
            self.append(0, self.pause_mark)
            log.info("paused at %.1f s", t)
        else:
            self._close_pause()
            log.info("resumed at %.1f s", t)
        try:
            self._write_status()
        except Exception:
            log.exception("could not write status.json")

    def _close_pause(self) -> None:
        mark, self.pause_mark = self.pause_mark, None
        if mark is None:
            return
        end = max(self.session_time(), mark.start)
        self.append(0, replace(mark, rev=mark.rev + 1, end=end,
                               text=f"— paused {transcript._stamp(mark.start)}–"
                                    f"{transcript._stamp(end)} —"))

    def unpaused(self, src: int, a: float, b: float) -> list[tuple[float, float]]:
        """[a, b) without the spans that were paused."""
        out = [(a, b)]
        for pa, pb in self.paused_spans.get(src, ()):
            nxt = []
            for x, y in out:
                if pb <= x or pa >= y:
                    nxt.append((x, y))
                    continue
                if pa > x:
                    nxt.append((x, pa))
                if pb < y:
                    nxt.append((pb, y))
            out = nxt
        return [(x, y) for x, y in out if y - x > 1e-6]

    def cut_paused(self, src: int, parts: list[tuple[float, bytes]]) -> list[tuple[float, bytes]]:
        """Audio pieces without their paused stretches (for cloud engines)."""
        if not self.paused_spans.get(src):
            return parts
        out = []
        for t, pcm in parts:
            for a, b in self.unpaused(src, t, t + len(pcm) / 2 / RATE):
                i = int(round((a - t) * RATE)) * 2
                j = min(len(pcm), int(round((b - t) * RATE)) * 2)
                if j > i:
                    out.append((t + i / 2 / RATE, pcm[i:j]))
        return out

    # --- lines ---------------------------------------------------------------

    def new_id(self, src: int) -> str:
        self.counters[src] += 1
        return f"{ID_PREFIX[src]}-{self.counters[src]}"

    def speaker(self, src: int, engine: LiveProvider, provider_id: str | None) -> str:
        if src == 0 or not provider_id:
            return SPEAKERS[src]
        key = (id(engine), str(provider_id))
        if key not in self.speaker_ids:
            if not any(e is engine for e in self._speaker_engines):
                self._speaker_engines.append(engine)
            self.speaker_ids[key] = len(self.speaker_ids) + 1
        return f"Others-{self.speaker_ids[key]}"

    def append(self, src: int, line: Line) -> None:
        try:
            events.append(self.session, line)
        except OSError as e:
            log.error("could not write live.jsonl: %s", e)
            return
        if line.status != "pending" and romanize.needs_romanizing(line.text):
            self.roman_queue.append(line)
        self.dirty.set()

    def clean(self, text: str, lang: str) -> tuple[str, str]:
        """Engine output as stored: stray marks removed, full-width punctuation in
        non-CJK lines made ASCII, language tag one the user configured (engines
        sometimes say `it` for "Arigato", `en` for Roman Hindi or `ja` for English
        written with full-width punctuation)."""
        text = questions.normalize_punct(questions.strip_stray_marks(text))
        return text, questions.fix_lang(text, lang, self.hints)

    def fix_names(self, text: str, lang: str) -> tuple[str, list[dict] | None]:
        """Text corrected toward the names list, and the corrections (None if none)."""
        if not self.spellings or not text:
            return text, None
        try:
            text, fixes = names.correct(text, lang, self.spellings)
        except Exception:
            log.exception("names correction failed")
            return text, None
        return text, fixes or None

    def add_pending(self, src: int, line: Line) -> None:
        self.pending[line.id] = (src, line)

    # --- background tasks ----------------------------------------------------

    def _write_transcript(self) -> None:
        transcript.write(self.session)

    async def _writer(self) -> None:
        while True:
            await self.dirty.wait()
            self.dirty.clear()
            try:
                self._write_transcript()
            except Exception:
                log.exception("could not write transcript.md")
            await asyncio.sleep(TRANSCRIPT_EVERY)

    async def _romanizer(self) -> None:
        while not self.roman_stop.is_set():
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(self.roman_stop.wait(), ROMANIZE_EVERY)
            try:
                await self._romanize_once()
            except Exception:
                log.exception("romanizer round failed")
        await self._romanize_once()

    async def _romanize_once(self) -> None:
        batch, self.roman_queue = self.roman_queue, []
        if not batch:
            return
        self.roman_inflight = batch  # a cut-off batch gets the fallback at stop
        try:
            out, oks = await romanize.romanize_each([l.text for l in batch])
        except Exception as e:
            log.warning("romanization failed (%s); using the fallback", e)
            out, oks = [romanize.fallback(l.text) for l in batch], [False] * len(batch)
        for line, text, ok in zip(batch, out, oks):
            text, fixes = self.fix_names(text, line.lang)
            fixes = _merge_fixes(line.fixes, fixes)  # what was heard before stays on record
            new = replace(line, rev=line.rev + 1, text=text, fixes=fixes,
                          status="final" if ok else "uncorrected")
            try:
                events.append(self.session, new)
            except OSError as e:
                log.error("could not write live.jsonl: %s", e)
        self.roman_inflight = []
        self.dirty.set()

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(RETRY_S)
            try:
                self._reload()
                for s in self.sources.values():
                    if not s.ticked:
                        s.ticked = True
                        s.q.put_nowait(("tick",))
                self._write_status()
            except Exception:
                log.exception("ticker round failed")

    async def _recovery(self) -> None:
        """Every RETRY_S: if anything waits on local Whisper, try it and fill."""
        while True:
            await asyncio.sleep(RETRY_S)
            if self.whisper is None:
                continue
            try:
                await self._recover_once()
            except Exception:
                log.exception("recovery round failed")

    async def _recover_once(self) -> None:
        waiting = self.pending or any(
            s.gap is not None or s.chain.degraded for s in self.sources.values()
        )
        if not waiting:
            return
        try:
            await self.whisper.ensure_running()
        except Exception as e:
            log.info("local whisper still unavailable: %s", e)
            return
        for s in self.sources.values():
            if s.chain.degraded:
                s.chain.mark_local_ok()
            s.close_gap()  # hand the span so far to the fill below
        await self._fill()
        self._write_status()

    async def _fill(self) -> None:
        for line_id, (src, line) in list(self.pending.items()):
            try:
                pcm = self.store.read_span(src, line.start, line.end)
            except Exception as e:  # ValueError: FLAC shorter than expected
                n = self.fill_failures[line_id] = self.fill_failures.get(line_id, 0) + 1
                log.warning("cannot read audio for %s (%s), attempt %d", line_id, e, n)
                if n >= FILL_ATTEMPTS:
                    del self.pending[line_id]
                    self.append(src, replace(line, rev=line.rev + 1, text="(audio unavailable)",
                                             status="final", provider="ears"))
                continue
            texts, lang = [], None
            try:
                for part in await self._speech(pcm, line.start):
                    text, part_lang = await self.whisper.transcribe(part, self.hints)
                    text = " ".join(str(text).split())
                    if text:
                        texts.append(text)
                        lang = lang or part_lang
            except Exception as e:
                log.info("filling %s failed: %s; retrying later", line_id, e)
                return
            self.pending.pop(line_id, None)
            text, lang = self.clean(" ".join(texts), lang or line.lang)
            text, fixes = self.fix_names(text, lang)
            self.append(src, replace(  # text "" = no speech; transcript.md skips it
                line, rev=line.rev + 1, text=text, lang=lang, status="final", provider=LOCAL,
                fixes=fixes,
            ))

    async def _speech(self, pcm: bytes, start: float) -> list[bytes]:
        """The speech parts of pcm, by VAD (whole pcm if the VAD can't run)."""
        if not pcm:
            return []

        def cut() -> list[bytes]:
            seg = _new_segmenter()
            return [a for _, _, a in seg.feed(pcm, start) + seg.flush()]

        try:
            return await asyncio.to_thread(cut)
        except Exception as e:
            log.warning("VAD unavailable for a fill (%s); sending the whole span", e)
            return [pcm]

    def _write_status(self) -> None:
        warnings: list[str] = []
        sources = {}
        if self.capture_warning:
            warnings.append(self.capture_warning)
        for idx, s in sorted(self.sources.items()):
            w = s.chain.warning()
            if w and w not in warnings:
                warnings.append(w)
            sources[SOURCE_NAMES[idx]] = {
                "engine": "off" if idx in self.dropped else s.engine,
                "degraded": s.chain.degraded,
                "pending": sum(1 for src, _ in self.pending.values() if src == idx)
                + (1 if s.gap is not None else 0),
                "audio_s": round(s.fed_t, 1),  # audio received
                "cloud_s": round(s.cloud_s, 1),  # audio sent to cloud engines (billed)
                "speech_only": s.gate is not None,
            }
        for idx in self.dropped:
            sources.setdefault(SOURCE_NAMES[idx], {"engine": "off", "degraded": False, "pending": 0})
        if self.ledger is not None:
            n = self.ledger.notice()
            if n and n not in warnings:
                warnings.append(n)
        data = {
            "updated_at": time.time(),
            "session": str(self.session),
            "mode": self.mode,
            "local_only": self.local_only,
            "sources": sources,
            "warnings": warnings,
            "error": self.error,
            "stopped": self.stop.is_set(),
            "paused": self.paused,
        }
        path = self.session / "status.json"
        tmp = path.with_name(f".status.json.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False))
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    # --- provider lifetimes --------------------------------------------------

    def _first_close(self, inst: LiveProvider) -> bool:
        if any(c is inst for c in self.closed):
            return False
        self.closed.append(inst)
        return True

    def close_later(self, inst: LiveProvider) -> None:
        """Close an engine once, in the background (unstarted ones too: the
        chain never reuses a retired instance)."""
        if self._first_close(inst):
            t = asyncio.create_task(self._close(inst))
            self.bg.add(t)
            t.add_done_callback(self.bg.discard)

    async def close_now(self, inst: LiveProvider) -> None:
        if self._first_close(inst):
            await self._close(inst)

    async def _close(self, inst: LiveProvider) -> None:
        try:
            await inst.close()
        except Exception as e:
            log.warning("closing %s failed: %s", getattr(inst, "name", "?"), e)


class _Source:
    """One audio source: its engine chain, provider, and gap bookkeeping."""

    def __init__(self, d: _Daemon, idx: int):
        self.d = d
        self.idx = idx
        self.q: asyncio.Queue = asyncio.Queue()
        self.buf = bytearray()
        self.woken = False
        self.ticked = False
        self.task: asyncio.Task | None = None
        self.local_only = d.local_only or (idx == 0 and d.mic_local)
        self.chain = EngineChain(d.names, self.local_only, self._make, d.ledger, d.has_key, d.clock)
        self.held: LiveProvider | None = None
        self.engine: str | None = None  # name of the engine in use (kept after stop)
        self.reader: asyncio.Task | None = None
        self.engaged = False
        self.finishing = False
        self.fed = 0  # samples of this source handed to the engine (or to a gap)
        self.covered = 0.0  # session s: end of the last final / pending line
        self.gap: Line | None = None  # open pending line while audio has no engine
        self.gap_written = 0.0  # end last written for the open gap
        self.diarize_off = False  # the service refused speaker labels once
        self.final_from: LiveProvider | None = None  # last engine that gave a final
        self.gate: vad.SpeechGate | None = None  # None: cloud engines get everything
        self.gate_tried = False
        self.cloud_s = 0.0  # seconds of audio sent to cloud engines
        self.floor = 0.0  # session s: audio before this is in a pending line already

    def _make(self, name: str) -> LiveProvider:
        """Build an engine; system audio asks engines that can label speakers to do so
        (the mic is always "You")."""
        inst = self.d.make(name)
        if self.idx == 1 and hasattr(inst, "diarize") and not self.diarize_off:
            inst.diarize = True
        if hasattr(inst, "keyterms") and self.d.spellings:
            inst.keyterms = list(self.d.spellings)
        return inst

    def _diarize_refused(self, inst: LiveProvider, err: ProviderError) -> None:
        """The service refused speaker labels before giving any line: once per
        source, try the same engine again without them (no 60 s wait)."""
        if (self.diarize_off or not getattr(err, "diarize_refused", False)
                or not getattr(inst, "diarize", False) or self.final_from is inst):
            return
        self.diarize_off = True
        log.warning("%s refused speaker labels on %s (%s); retrying without speaker labels",
                    inst.name, SOURCE_NAMES[self.idx], err)
        self.chain.unblock(inst.name)

    @property
    def fed_t(self) -> float:
        return self.fed / RATE

    # --- event loop ------------------------------------------------------------

    async def loop(self) -> None:
        while True:
            ev = await self.q.get()
            if ev[0] == "stop":
                try:
                    await self._on_audio()
                    await self._finish()
                except Exception:
                    log.exception("source %s: flush at stop failed", SOURCE_NAMES[self.idx])
                return
            try:
                await self._dispatch(ev)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("source %s: event %s failed", SOURCE_NAMES[self.idx], ev[0])

    async def _dispatch(self, ev) -> None:
        kind = ev[0]
        if kind == "audio":
            await self._on_audio()
        elif kind == "final":
            await self._on_final(ev[1], ev[2])
        elif kind == "error":
            await self._on_error(ev[1], ev[2])
        elif kind == "ended":
            if ev[1] is self.held and not self.finishing:
                await self._on_error(ev[1], ProviderError("engine stream ended", kind="network"))
        elif kind == "tick":
            await self._on_tick()

    async def _read(self, inst: LiveProvider) -> None:
        """Forward inst.finals() into the queue; re-enter after errors."""
        while True:
            try:
                async for f in inst.finals():
                    self.q.put_nowait(("final", inst, f))
                self.q.put_nowait(("ended", inst))
                return
            except asyncio.CancelledError:
                raise
            except ProviderError as e:
                self.q.put_nowait(("error", inst, e))
                if inst.name != LOCAL:
                    return  # a cloud stream is over after an error
            except Exception as e:
                self.q.put_nowait(("error", inst, _as_provider_error(e)))
                return

    # --- audio -----------------------------------------------------------------

    async def _on_audio(self) -> None:
        self.woken = False
        if not self.buf:
            return
        pcm = bytes(self.buf)
        self.buf.clear()
        if not self.gate_tried:
            await self._start_gate()
            pcm += bytes(self.buf)  # what came in meanwhile
            self.buf.clear()
        if not self.engaged:
            self.engaged = True
            await self._engage()
        for off in range(0, len(pcm), SEND_CHUNK):
            await self._feed(pcm[off : off + SEND_CHUNK])

    async def _start_gate(self) -> None:
        """Load the speech gate once, if a cloud engine may get this source's audio."""
        self.gate_tried = True
        d = self.d
        if not d.speech_only or self.local_only or not any(n != LOCAL for n in d.names):
            return
        try:
            self.gate = await asyncio.to_thread(_new_gate)
        except Exception as e:
            if not d.gate_warned:
                d.gate_warned = True
                log.warning("speech detector unavailable (%s); sending all audio to cloud "
                            "engines", e)

    def _charge(self, inst: LiveProvider, nbytes: int) -> None:
        seconds = nbytes / 2 / RATE
        self.chain.record(seconds)
        if inst.name != LOCAL:
            self.cloud_s += seconds

    async def _feed(self, piece: bytes) -> None:
        """Deliver one piece. Whatever happens, `fed` advances (the time base
        stays right) and a piece no engine took is covered by a pending gap.

        With a gate, a cloud engine gets only the parts the gate passes (they may
        start before this piece: the pre-roll), each with its session time.
        """
        t = self.fed_t
        end = t + len(piece) / 2 / RATE
        accounted = False
        parts = None
        try:
            if self.gate is not None:
                try:
                    parts = self.gate.feed(piece, t)
                except Exception as e:
                    self.gate = None
                    log.warning("speech detector failed on %s (%r); sending all audio to "
                                "cloud engines from here on", SOURCE_NAMES[self.idx], e)
            retry = False
            for _ in range(START_ATTEMPTS + 1):
                inst = self.held
                if inst is None:
                    break
                if parts is None or inst.name == LOCAL:
                    todo = [(t, piece)]
                else:  # after a failover the replay has sent everything before t
                    todo = _clip(parts, max(t, self.floor) if retry else self.floor)
                if inst.name != LOCAL:
                    todo = self.d.cut_paused(self.idx, todo)
                sent = 0
                try:
                    for pt, pcm in todo:
                        await inst.send(pcm, pt)
                        sent += len(pcm)
                except Exception as e:
                    with contextlib.suppress(Exception):
                        self._charge(inst, sent)  # what went out before the error
                    err = _as_provider_error(e)
                    if inst.name == LOCAL:
                        log.warning("local engine refused audio: %s", err)
                        await self._chain_error(err, inst)
                        self._extend_gap(end, start=t)
                        accounted = True
                        break
                    await self._fail_over(inst, err)
                    retry = True
                    continue  # retry this piece on the new engine
                accounted = True
                if self.gap is not None:
                    self.close_gap()
                self._charge(inst, sent)
                break
        except Exception:
            log.exception("source %s: delivering audio failed", SOURCE_NAMES[self.idx])
        finally:
            try:
                if not accounted and not self.d.unpaused(self.idx, t, end):
                    pass  # paused: there is nothing to transcribe later either
                elif not accounted:
                    if parts is not None:  # no engine: only what the gate passed is pending
                        self._gap_spans([(pt, pt + len(pcm) / 2 / RATE)
                                         for pt, pcm in _clip(parts, self.floor)])
                    else:
                        self._extend_gap(end, start=t)
            finally:
                self.fed += len(piece) // 2

    async def _send_span(self, inst: LiveProvider, start: float, end: float) -> bool:
        """Replay [start, end) from the AudioStore to inst (to a cloud engine, only
        what the gate passed). False if inst failed."""
        if self.gate is not None and inst.name != LOCAL:
            spans = self.gate.passed(start, end)
        else:
            spans = [(start, end)]
        if inst.name != LOCAL:
            spans = [p for a, b in spans for p in self.d.unpaused(self.idx, a, b)]
        for a, b in spans:
            if not await self._send_one_span(inst, a, b):
                return False
        return True

    async def _send_one_span(self, inst: LiveProvider, start: float, end: float) -> bool:
        try:
            pcm = self.d.store.read_span(self.idx, start, end)
        except Exception as e:  # ValueError, or libsndfile errors from the FLAC
            log.warning("cannot re-read %.1f-%.1f s (%s); marking it pending", start, end, e)
            self._pending_line(start, end)
            return True
        t = start
        for off in range(0, len(pcm), SEND_CHUNK):
            piece = pcm[off : off + SEND_CHUNK]
            try:
                await inst.send(piece, t)
            except Exception as e:
                err = _as_provider_error(e)
                if inst.name == LOCAL:
                    await self._chain_error(err, inst)
                    self._pending_line(t, end)
                    return True
                await self._fail_over(inst, err)
                return False
            self._charge(inst, len(piece))
            t += len(piece) / 2 / RATE
            await asyncio.sleep(0)
        return True

    # --- engines ---------------------------------------------------------------

    async def _chain_error(self, err: ProviderError, inst: LiveProvider) -> None:
        try:
            await self.chain.on_error(err, instance=inst)
        except Exception as e:  # on_error ends with current(), which may raise
            log.info("engine chain after error: %s", e)

    async def _fail_over(self, inst: LiveProvider, err: ProviderError) -> None:
        if inst is not self.held:
            return
        log.warning("%s failed on %s (%s): %s", inst.name, SOURCE_NAMES[self.idx], err.kind, err)
        await self._absorb_finals(inst)
        await self._chain_error(err, inst)
        self._diarize_refused(inst, err)
        await self._engage()

    async def _absorb_finals(self, inst: LiveProvider) -> None:
        """Keep finals the failing engine produced before its error.

        A send() error can surface before the reader task has forwarded the
        engine's last finals; let it run, then take those finals now so
        `covered` moves past them and the replay does not redo their audio.
        """
        for _ in range(3):
            await asyncio.sleep(0)
        keep = []
        while not self.q.empty():
            ev = self.q.get_nowait()
            if ev[0] == "final" and ev[1] is inst:
                self._take_final(inst, ev[2])
            else:
                keep.append(ev)
        for ev in keep:
            self.q.put_nowait(ev)

    def _close_retired(self, keep: LiveProvider | None) -> None:
        for r in self.chain.take_retired():
            if r is not keep:
                self.d.close_later(r)

    def _retire(self, inst: LiveProvider) -> None:
        if self.reader is not None:
            self.reader.cancel()
            self.reader = None
        self.d.close_later(inst)

    async def _engage(self) -> None:
        """Hold chain.current(); replay [covered, fed] to it if it is new.

        The held engine keeps running until a candidate has started. If a
        cloud retry fails while a local engine is held, the chain makes a
        fresh local instance; the held one is adopted back instead (the fresh
        one, never started, is closed with the other retired instances).
        """
        old = self.held
        inst = None
        for _ in range(START_ATTEMPTS):
            try:
                cand = self.chain.current()
            except Exception as e:  # NoEngineError, or anything make() raised
                level = logging.INFO if isinstance(e, ProviderError) else logging.WARNING
                log.log(level, "no engine for %s: %r", SOURCE_NAMES[self.idx], e)
                break
            if cand is old:
                inst = old
                break
            if old is not None and old.name == LOCAL and cand.name == LOCAL:
                self.chain.adopt(old)
                inst = old
                break
            try:
                await cand.start(self.d.hints)
            except Exception as e:
                err = _as_provider_error(e)
                log.warning("%s could not start (%s): %s", cand.name, err.kind, err)
                await self._chain_error(err, cand)
                self._diarize_refused(cand, err)
                continue
            inst = cand
            break
        if inst is old:
            self._close_retired(old)
            return
        if old is not None:
            self._retire(old)
        self._close_retired(inst)
        self.held = inst
        self.engine = inst.name if inst is not None else None
        if inst is None:
            if self.fed_t > self.covered:
                if self.gate is not None:
                    self._gap_spans(self.gate.passed(max(self.covered, self.floor), self.fed_t))
                else:
                    self._extend_gap(self.fed_t)
            self._status()
            return
        log.info("%s engine: %s", SOURCE_NAMES[self.idx], inst.name)
        self.reader = asyncio.create_task(self._read(inst))
        if self.gap is not None:
            self.close_gap()
        self._status()
        if self.fed_t > self.covered + 1e-6:
            # on failure _send_span has already failed over to the next engine
            await self._send_span(inst, self.covered, self.fed_t)

    def _status(self) -> None:
        try:
            self.d._write_status()
        except Exception:
            log.exception("could not write status.json")

    async def _on_final(self, inst: LiveProvider, f) -> None:
        if inst is not self.held:
            return  # a replaced engine's late output; its audio was re-sent
        self._take_final(inst, f)
        if not self.finishing:
            await self._maybe_swap()

    def _take_final(self, inst: LiveProvider, f) -> None:
        self.final_from = inst
        self.covered = max(self.covered, f.end)
        text, lang = self.d.clean(" ".join(str(f.text).split()), f.lang or "und")
        text, fixes = self.d.fix_names(text, lang)
        if text:
            self.d.append(self.idx, Line(
                id=self.d.new_id(self.idx), rev=0, start=f.start, end=f.end,
                speaker=self.d.speaker(self.idx, inst, f.speaker), lang=lang,
                text=text, status="live", provider=inst.name, fixes=fixes,
            ))
        if inst.name == LOCAL and self.chain.degraded:
            self.chain.mark_local_ok()

    async def _maybe_swap(self) -> None:
        """At a final boundary (or tick on cloud): follow the chain's choice."""
        try:
            cand = self.chain.current()
        except Exception as e:
            log.info("engine check: %s", e)
            return
        if cand is not self.held:
            await self._engage()

    async def _on_error(self, inst: LiveProvider, err: ProviderError) -> None:
        if inst is not self.held:
            return
        if inst.name != LOCAL:
            await self._fail_over(inst, err)
            return
        log.warning("local whisper failed on %s: %s", SOURCE_NAMES[self.idx], err)
        if err.start is not None and err.end is not None:
            start, end = err.start, err.end
        else:
            start, end = self.covered, self.fed_t
        if end > start:
            self._pending_line(start, end)
        await self._chain_error(err, inst)
        if not self.finishing:
            await self._maybe_swap()

    async def _on_tick(self) -> None:
        self.ticked = False
        if self.held is None and self.engaged:
            await self._engage()
        elif self.held is not None and self.held.name != LOCAL:
            await self._maybe_swap()  # e.g. trial allowance used up
        if self.gap is not None and self.gap.end > self.gap_written:
            self._write_gap()

    # --- pending lines ---------------------------------------------------------

    def _pending_line(self, start: float, end: float) -> None:
        line = Line(id=self.d.new_id(self.idx), rev=0, start=start, end=end,
                    speaker=SPEAKERS[self.idx], lang="und", text="", status="pending",
                    provider="ears")
        self.d.append(self.idx, line)
        self.d.add_pending(self.idx, line)
        self.covered = max(self.covered, end)
        self.floor = max(self.floor, end)

    def _extend_gap(self, end: float, start: float | None = None) -> None:
        """Grow the open pending line to `end` (opening it at `start`, default covered)."""
        if self.gap is None:
            start = min(self.covered if start is None else start, end)
            self.gap = Line(id=self.d.new_id(self.idx), rev=0, start=start, end=end,
                            speaker=SPEAKERS[self.idx], lang="und", text="",
                            status="pending", provider="ears")
            self.d.append(self.idx, self.gap)
            self.gap_written = end
        else:
            self.gap.end = max(self.gap.end, end)
        self.covered = max(self.covered, end)
        if self.gap.end - self.gap.start >= GAP_MAX:
            self.close_gap()

    def _gap_spans(self, spans) -> None:
        """Pending lines for these spans only (in order): audio between them was
        gated off, which is not missing audio."""
        for a, b in spans:
            if b <= a:
                continue
            if self.gap is not None and a > self.gap.end + 1e-3:
                self.close_gap()
            self._extend_gap(b, start=a)

    def _write_gap(self) -> None:
        self.gap.rev += 1
        self.d.append(self.idx, replace(self.gap))
        self.gap_written = self.gap.end

    def close_gap(self) -> None:
        """Finish the open pending line and queue it for filling."""
        if self.gap is None:
            return
        if self.gap.end > self.gap_written:
            self._write_gap()
        self.d.add_pending(self.idx, self.gap)
        self.floor = max(self.floor, self.gap.end)
        self.gap = None

    # --- stop --------------------------------------------------------------------

    async def _finish(self) -> None:
        """Flush the engine (and any engine it fails over to) and drain finals."""
        self.finishing = True
        for _ in range(START_ATTEMPTS + 1):
            inst = self.held
            if inst is None:
                break
            await self.d.close_now(inst)
            reader = self.reader
            while self.held is inst:
                if reader is not None and reader.done() and self.q.empty():
                    break
                ev = await self.q.get()
                if ev[0] == "ended" and ev[1] is inst:
                    break
                if ev[0] in ("final", "error"):
                    await self._dispatch(ev)
                elif ev[0] == "audio":
                    await self._on_audio()
            if self.held is inst:
                self.held = None
                if self.reader is not None:
                    self.reader.cancel()
                    self.reader = None
                break
        if self.gap is not None:
            self.close_gap()
        await self._mark_tail()
        log.info("%s: %.0f of %.0f s sent to cloud engines (%s)", SOURCE_NAMES[self.idx],
                 self.cloud_s, self.fed_t, "speech only" if self.gate is not None else "all audio")

    async def _mark_tail(self) -> None:
        """Audio after the last line that the engine flush did not transcribe: a
        pending line (the stop fill transcribes it) if it holds speech. With a
        gate only the spans it passed can hold speech."""
        start, end = self.covered, self.fed_t
        if end <= start + TAIL_EPS:
            return
        spans = self.gate.passed(start, end) if self.gate is not None else [(start, end)]
        for a, b in spans:
            if b <= a + TAIL_EPS:
                continue
            try:
                pcm = self.d.store.read_span(self.idx, a, b)
                speech = bool(await self.d._speech(pcm, a))
            except Exception as e:
                log.warning("cannot check the last %.1f s of %s (%s)", b - a,
                            SOURCE_NAMES[self.idx], e)
                speech = True
            if speech:
                self._pending_line(a, b)
        self.covered = max(self.covered, end)


def _merge_fixes(old: list[dict] | None, new: list[dict] | None) -> list[dict] | None:
    """Earlier corrections of a line, then the new ones (no repeats)."""
    out: list[dict] = []
    for f in (old or []) + (new or []):
        if f not in out:
            out.append(f)
    return out or None
