"""ElevenLabs Scribe realtime speech-to-text behind the LiveProvider API.

Error convention (same as LocalLive): errors surface through `finals()`, which
raises the ProviderError when it reaches one. After a fatal connection error
(error message from the service, or the socket dropping unexpectedly) the
generator ends. Failures while connecting are raised by `start()`, and by
`send()` when it reconnects after the service closed an idle socket (an idle
close itself is not an error; see ElevenLabsLive).

The API key is sent only in the `xi-api-key` header and never appears in
messages, exceptions or logs.
"""

import asyncio
import base64
import bisect
import json
import logging
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import replace
from urllib.parse import urlencode

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from ears.providers.base import Final, ProviderError
from ears.vad import HANGOVER_S, PREROLL_S

log = logging.getLogger("ears.elevenlabs")

DEFAULT_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
MODEL_ID = "scribe_v3_live"  # the only realtime model with multilingual mode
SAMPLE_RATE = 16000
CHUNK_BYTES = 3200  # 100 ms of mono 16 kHz Int16
FLUSH_WAIT_S = 10.0  # cap on close() waiting for the last segment
FLUSH_IDLE_S = 3.0  # stop waiting after this long with no message
DIARIZE_WAIT_S = 3.0  # hold a final this long for its diarized_transcript
# The service closes a socket after 15 s without client messages (not configurable;
# its keepalives need audio to keep flowing). Seen live on 2026-12-16: a clean
# close, code 1000, empty reason, no message first, about 15.7 s after the last
# client message. Only that shape counts as an idle close: code 1000, at least
# IDLE_CLOSE_S after our last audio, with no speech left uncommitted. Any other
# end may have swallowed speech and is a network error (the daemon replays).
IDLE_CLOSE_S = 12.0
# We hang up a quiet socket ourselves first (cleanly, not an error) once it has
# been quiet this long, so new speech never lands on a socket the service is
# about to close; the next audio opens a new one.
RETIRE_S = 12.0
WATCH_EVERY = 0.25  # s between checks for a quiet socket
# A word ending this little past a run boundary belongs to the earlier run (the
# gate cut its last few ms), not to speech after the gated gap.
BOUNDARY_SLACK_S = 0.3
WORD_TIME_SLACK_S = 0.5  # word time past the audio sent on its socket: log it
# Seen live: the first partial comes about 0.8 s into speech, then partials every
# 0.2-0.4 s, and the commit about 1.5 s into silence. A run the gate opened for
# with no words in it (a cough, a click) may get no answer at all: pre-roll plus
# hangover. More unanswered audio than that plus a second and the service may
# never have heard it: hanging up quietly, or taking its close as idle, would
# lose that speech, so it is a network error (the daemon replays).
UNANSWERED_MAX_S = PREROLL_S + HANGOVER_S + 1.0

# ElevenLabs returns ISO 639-3 codes for batch; we store ISO 639-1 where one exists.
_ISO3_TO_ISO1 = {
    "eng": "en", "hin": "hi", "jpn": "ja", "zho": "zh", "kor": "ko", "fra": "fr",
    "deu": "de", "spa": "es", "por": "pt", "ita": "it", "rus": "ru", "ara": "ar",
    "ben": "bn", "tam": "ta", "tel": "te", "urd": "ur", "mar": "mr", "guj": "gu",
    "pan": "pa", "kan": "kn", "mal": "ml", "nld": "nl", "tur": "tr", "ind": "id",
}

_ERROR_KINDS = {
    "auth_error": "auth",
    "unaccepted_terms": "auth",
    "quota_exceeded": "quota",
    "resource_exhausted": "quota",
    "error": "other",
    "commit_throttled": "other",
    "rate_limited": "other",
    "queue_overflow": "other",
    "session_time_limit_exceeded": "other",
    "input_error": "other",
    "invalid_request": "other",
    "chunk_size_exceeded": "other",
    "insufficient_audio_activity": "other",
    "transcriber_error": "other",
}


def error_from_message(msg: dict) -> ProviderError | None:
    """A ProviderError if `msg` is one of the documented error messages."""
    mtype = msg.get("message_type")
    if mtype not in _ERROR_KINDS:
        return None
    detail = str(msg.get("error") or "")
    return ProviderError(f"elevenlabs {mtype}: {detail}".strip(": "), kind=_ERROR_KINDS[mtype])


def mtype_of(msg: dict) -> str | None:
    return msg.get("message_type")


def _lang(code: str | None, fallback: str) -> str:
    if not code:
        return fallback
    code = code.lower()
    return _ISO3_TO_ISO1.get(code, code)


class TimeMap:
    """Seconds of audio sent on one connection -> session seconds.

    The service times words by the audio it received. When only speech is sent,
    that audio is a series of runs with gaps between them; each run records the
    session time it starts at.
    """

    def __init__(self):
        self._offsets: list[float] = []  # sent seconds where each run starts
        self._starts: list[float] = []  # session seconds where each run starts
        self._samples = 0  # samples accepted so far
        self._next: float | None = None  # session time that would continue the run

    @property
    def sent_s(self) -> float:
        return self._samples / SAMPLE_RATE

    def add(self, t: float, nbytes: int) -> None:
        if self._next is None or abs(t - self._next) > 1e-3:
            here = self._samples / SAMPLE_RATE
            if self._offsets and self._offsets[-1] == here:
                self._starts[-1] = t  # the previous run got no audio
            else:
                self._offsets.append(here)
                self._starts.append(t)
        n = nbytes // 2
        self._samples += n
        self._next = t + n / SAMPLE_RATE

    def to_session(self, x: float, end: bool = False, after: float | None = None) -> float:
        """Session time of sent-audio time `x`. A time exactly on a run boundary is
        the start of the later run, or with end=True the end of the earlier one.
        `after` (an end's span start, sent time): an end at most BOUNDARY_SLACK_S
        into a later run than the start's is clamped to the end of the earlier run."""
        if not self._offsets:
            return x
        find = bisect.bisect_left if end else bisect.bisect_right
        i = max(find(self._offsets, x) - 1, 0)
        if end and after is not None:
            j = max(bisect.bisect_right(self._offsets, after) - 1, 0)
            if i > j and x - self._offsets[i] <= BOUNDARY_SLACK_S:
                return self._starts[i - 1] + (self._offsets[i] - self._offsets[i - 1])
        return self._starts[i] + (x - self._offsets[i])


def _mapper(t0):
    """`t0` is a TimeMap, or a float (session time of the connection's first audio)."""
    if isinstance(t0, TimeMap):
        return t0.to_session
    return lambda x, end=False, after=None: t0 + x


def parse_message(msg: dict, t0, fallback_lang: str = "und") -> Final | None:
    """Final for a committed transcript with timestamps, else None.

    Word times are seconds of this connection's audio; `t0` (a TimeMap, or the
    session time of the first chunk sent when the audio was contiguous) turns
    them into session time. Partials, the plain committed_transcript (the
    timestamped variant carries the same text), empty segments and error
    messages return None.
    """
    if msg.get("message_type") != "committed_transcript_with_timestamps":
        return None
    text = " ".join(str(msg.get("text", "")).split())
    if not text:
        return None
    conv = _mapper(t0)
    times = [
        (w["start"], w["end"])
        for w in msg.get("words") or []
        if w.get("type", "word") == "word"
        and isinstance(w.get("start"), (int, float))
        and isinstance(w.get("end"), (int, float))
    ]
    start = conv(times[0][0]) if times else conv(0.0)
    end = conv(times[-1][1], end=True, after=times[0][0]) if times else start
    return Final(text=text, start=start, end=end, lang=_lang(msg.get("language_code"), fallback_lang))


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _sid(w: dict) -> str | None:
    v = w.get("speaker_id")
    return v if isinstance(v, str) and v else None


def _tokens(msg: dict) -> list[dict]:
    return [w for w in msg.get("words") or [] if isinstance(w, dict) and isinstance(w.get("text"), str)]


class _Diarizer:
    """Speaker labels when `diarize=true` (Scribe v3 Live only).

    Per the realtime diarization guide, every commit is followed by a
    `diarized_transcript` with the same `segment_index` as its
    `committed_transcript`; words carry `speaker_id` ("speaker_0", ... or null
    while unresolved), and `speakers_merged` relabels ids from then on.

    ElevenLabs commits after 1.5 s of silence, so one segment often holds
    several speakers: a final is split into one Final per contiguous speaker
    run, each with its own text and word times. A word's speaker comes from the
    timestamped message itself when it has one, else from the diarized word at
    the same position (or nearest in time); words without one join the
    neighbouring run. A final waits for its diarized message up to
    DIARIZE_WAIT_S, then goes out unlabelled and unsplit.

    Seen live (2026-12-16): the order was committed_transcript (with
    segment_index), diarized_transcript, then committed_transcript_with_timestamps
    without segment_index and with speaker_id null on every word.
    """

    def __init__(self, wait: float = DIARIZE_WAIT_S):
        self.wait = wait
        # index -> (timestamped words, final, t0 (TimeMap or float), deadline)
        self.held: dict[int, tuple[list[dict], Final, float, float]] = {}
        self.early: dict[int, list[dict]] = {}  # diarized words that came before their commit
        self.plain: list[int] = []  # indexes from committed_transcript, not yet matched
        self.done: set[int] = set()  # already emitted
        self.merges: dict[str, str] = {}
        self.auto = 0

    def _resolve(self, sid: str | None) -> str | None:
        seen = set()
        while sid in self.merges and sid not in seen:
            seen.add(sid)
            sid = self.merges[sid]
        return sid

    def plain_commit(self, msg: dict) -> None:
        idx = msg.get("segment_index")
        if isinstance(idx, int) and not isinstance(idx, bool):
            self.plain.append(idx)

    def committed(self, msg: dict, final: Final | None, now: float, t0=0.0) -> list[Final]:
        idx = msg.get("segment_index")
        if isinstance(idx, int) and not isinstance(idx, bool):
            if idx in self.plain:
                self.plain.remove(idx)
        elif self.plain:
            idx = self.plain.pop(0)
        else:
            idx = self.auto
        self.auto = max(self.auto, idx + 1)
        if final is None:  # empty segment: nothing to label
            self.done.add(idx)
            self.early.pop(idx, None)
            return []
        words = _tokens(msg)
        if any(_sid(w) for w in words):  # labelled already: no need to wait
            self.done.add(idx)
            self.early.pop(idx, None)
            return self._split(final, words, None, t0)
        if idx in self.early:
            self.done.add(idx)
            return self._split(final, words, self.early.pop(idx), t0)
        self.held[idx] = (words, final, t0, now + self.wait)
        return []

    def diarized(self, msg: dict) -> list[Final]:
        idx = msg.get("segment_index")
        if not isinstance(idx, int) or isinstance(idx, bool) or idx in self.done:
            return []
        dwords = _tokens(msg)
        if idx not in self.held:
            self.early[idx] = dwords
            return []
        words, final, t0, _ = self.held.pop(idx)
        self.done.add(idx)
        return self._split(final, words, dwords, t0)

    def merged(self, msg: dict) -> None:
        a, b = msg.get("from_speaker_id"), msg.get("to_speaker_id")
        if isinstance(a, str) and isinstance(b, str) and a != b:
            self.merges[a] = b

    def due(self, now: float) -> list[Final]:
        out = []
        for idx in sorted(self.held):
            _, final, _, deadline = self.held[idx]
            if deadline <= now:
                del self.held[idx]
                self.done.add(idx)
                out.append(final)
        return out

    def drain(self) -> list[Final]:
        out = [self.held[i][1] for i in sorted(self.held)]
        self.done.update(self.held)
        self.held.clear()
        return out

    # --- splitting ---------------------------------------------------------------

    def _majority(self, dwords: list[dict]) -> str | None:
        votes = Counter(self._resolve(_sid(w)) for w in dwords
                        if w.get("type", "word") == "word" and _sid(w))
        return votes.most_common(1)[0][0] if votes else None

    def _speakers(self, words: list[dict], dwords: list[dict] | None) -> list[str | None]:
        """One speaker (or None) per timestamped token."""
        dwords = dwords or []
        same = len(dwords) == len(words) and all(
            a.get("text") == b.get("text") for a, b in zip(words, dwords))
        timed = [w for w in dwords if _sid(w) and _num(w.get("start")) and _num(w.get("end"))]
        out = []
        for i, w in enumerate(words):
            sid = _sid(w)
            if sid is None and same:
                sid = _sid(dwords[i])
            if sid is None and not same and timed and _num(w.get("start")) and _num(w.get("end")):
                mid = (w["start"] + w["end"]) / 2
                near = min(timed, key=lambda d: 0.0 if d["start"] <= mid <= d["end"]
                           else min(abs(d["start"] - mid), abs(d["end"] - mid)))
                sid = _sid(near)
            out.append(self._resolve(sid))
        if dwords and not timed and not same and not any(out):
            out = [self._majority(dwords)] * len(words)  # no way to place them: one label
        return out

    def _split(self, final: Final, words: list[dict], dwords: list[dict] | None,
               t0) -> list[Final]:
        if not words:
            return [replace(final, speaker=self._majority(dwords or []))]
        speakers = self._speakers(words, dwords)
        if not any(speakers):
            return [replace(final, speaker=None)]
        # tokens without a speaker join the run before them (the first ones, the run after)
        first = next(s for s in speakers if s)
        filled, cur = [], first
        for sp in speakers:
            cur = sp or cur
            filled.append(cur)
        runs: list[tuple[str, list[dict]]] = []
        for w, sp in zip(words, filled):
            if runs and runs[-1][0] == sp:
                runs[-1][1].append(w)
            else:
                runs.append((sp, [w]))
        out: list[Final] = []
        for sp, toks in runs:
            text = " ".join("".join(t["text"] for t in toks).split())
            times = [(t["start"], t["end"]) for t in toks
                     if t.get("type", "word") == "word" and _num(t.get("start")) and _num(t.get("end"))]
            if not text:
                continue
            if not times:  # punctuation or noise only: keep it with the previous line
                if out:
                    out[-1] = replace(out[-1], text=f"{out[-1].text} {text}")
                    continue
                out.append(replace(final, text=text, speaker=sp))
                continue
            conv = _mapper(t0)
            out.append(replace(final, text=text, start=conv(times[0][0]),
                               end=conv(times[-1][1], end=True, after=times[0][0]),
                               speaker=sp))
        return out or [replace(final, speaker=None)]


class _Conn:
    """One websocket and what belongs to it: word times and segment indexes start
    over on every connection."""

    def __init__(self, ws, number: int, diar: "_Diarizer | None", now: float):
        self.ws = ws
        self.number = number  # 1 for the first connection
        self.diar = diar
        self.tmap = TimeMap()
        self.reader: asyncio.Task | None = None
        self.last_sent = now  # loop time of the last audio sent (or of connecting)
        self.open_text = False  # a partial with text came after the last commit
        self.idle_closed = False  # ended while quiet (by the service, or retired by us)
        self.retired = False  # we hung up because it was quiet
        self.late_warned = False  # logged a word time past the audio sent
        self.wire_s = 0.0  # seconds of audio actually sent (held-back chunk excluded)
        self.sent_at_rx = 0.0  # wire_s when the service last sent us anything
        self.closer: asyncio.Task | None = None


class ElevenLabsLive:
    """See the module docstring. With only speech sent, the socket can sit idle;
    the service then closes it, which is normal: the next send() opens a new one
    (the daemon buffers audio meanwhile, so none is lost). Each connection has
    its own TimeMap, and its speaker ids are kept apart from other connections'
    ("speaker_0@2"), because a new session numbers speakers afresh."""

    name = "elevenlabs"
    KEYTERMS_MAX = 50  # the docs give no limit; keep the URL short
    KEYTERM_LEN = 50

    def __init__(self, api_key: str, url: str = DEFAULT_URL):
        # The daemon sets this for system audio before start(); the mic is always "You".
        self.diarize = False
        self.keyterms: list[str] = []  # the names list; the model is biased towards them
        self._keyterms_on = True
        self._terms = ""
        self._timer: asyncio.Task | None = None
        self._key = api_key
        self._url = url
        self._params = ""
        self._conn: _Conn | None = None
        self._connections = 0
        self._fallback = "und"
        self._out: asyncio.Queue = asyncio.Queue()
        self._closing = False  # close() has started
        self._hangup = False  # close() itself is ending the socket: not a failure
        self._ended = False  # the None that ends finals() was queued
        self._pending = b""  # last chunk held back so close() can commit on real audio
        self._error: ProviderError | None = None
        self._commit_sent_at: float | None = None
        self._last_rx = 0.0
        self._commit_seen = False
        self._emitted = 0  # finals handed out
        self._flushed = False

    async def start(self, lang_hints: list[str]) -> None:
        self._fallback = lang_hints[0] if lang_hints else "und"
        query = {
            "model_id": MODEL_ID,
            "audio_format": "pcm_16000",
            "commit_strategy": "vad",
            "include_timestamps": "true",
            "include_language_detection": "true",
            "multilang_mode": "true",  # follows Hindi/English/Japanese switches
        }
        if self.diarize:
            query["diarize"] = "true"  # speaker ids (Scribe v3 Live only)
        self._params = urlencode(query)
        terms = [t[:self.KEYTERM_LEN] for t in self.keyterms
                 if isinstance(t, str) and t.strip()][:self.KEYTERMS_MAX]
        self._terms = urlencode({"keyterms": terms}, doseq=True) if terms else ""
        await self._connect()
        self._timer = asyncio.create_task(self._watch())

    async def _connect(self) -> None:
        try:
            await self._open()
        except ProviderError as e:
            if not (self._terms and self._keyterms_on and getattr(e, "http_4xx", False)):
                raise
            log.warning("elevenlabs refused the key terms; connecting without them")
            self._keyterms_on = False  # for this engine's later sockets too
            await self._open()

    async def _open(self) -> None:
        params = self._params
        if self._terms and self._keyterms_on:
            params += "&" + self._terms
        try:
            ws = await websockets.connect(
                f"{self._url}?{params}",
                additional_headers={"xi-api-key": self._key},
                open_timeout=15,
                close_timeout=2,
                max_size=2**22,
            )
        except InvalidStatus as e:
            code = e.response.status_code
            kind = "auth" if code in (401, 403) else "quota" if code in (402, 429) else "other"
            err = ProviderError(f"elevenlabs refused the connection (HTTP {code})", kind=kind)
            err.http_4xx = kind == "other" and 400 <= code < 500
            if self.diarize and err.http_4xx and not (self._terms and self._keyterms_on):
                err.diarize_refused = True  # e.g. diarize not allowed: retry without it
            raise err from None
        except (OSError, TimeoutError, websockets.WebSocketException) as e:
            raise ProviderError(
                f"could not reach elevenlabs: {type(e).__name__}", kind="network"
            ) from None
        self._connections += 1
        loop = asyncio.get_running_loop()
        conn = _Conn(ws, self._connections, _Diarizer() if self.diarize else None, loop.time())
        self._conn = conn
        self._last_rx = loop.time()
        conn.reader = asyncio.create_task(self._read(conn))

    async def _watch(self) -> None:
        """Every WATCH_EVERY: hang up a socket quiet for RETIRE_S, and send finals
        whose diarized_transcript did not come in time, unlabelled."""
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(WATCH_EVERY)
            conn = self._conn
            if conn is None:
                continue
            if conn.diar is not None:
                for f in conn.diar.due(loop.time()):
                    await self._emit(conn, f)
            if self._quiet_for(conn) >= RETIRE_S and not conn.open_text and not self._closing:
                if not await self._unheard(conn):
                    await self._retire(conn)

    def _unanswered(self, conn: _Conn) -> float:
        """Seconds of audio sent since the service last sent us anything."""
        return conn.wire_s - conn.sent_at_rx

    async def _unheard(self, conn: _Conn) -> bool:
        """A quiet socket with too much audio unanswered: report it as lost (the
        daemon replays from its last final) and hang up. True if so."""
        if conn.idle_closed or conn.ws.close_code is not None or self._error is not None:
            return self._error is not None
        lost = self._unanswered(conn)
        if lost <= UNANSWERED_MAX_S:
            return False
        self._fail(ProviderError(f"elevenlabs did not answer the last {lost:.1f} s of audio",
                                 kind="network"))
        conn.closer = asyncio.create_task(conn.ws.close())  # the reader then ends
        conn.closer.add_done_callback(lambda t: t.cancelled() or t.exception())
        return True

    def _quiet_for(self, conn: _Conn) -> float:
        return asyncio.get_running_loop().time() - conn.last_sent

    async def _retire(self, conn: _Conn) -> None:
        """Hang up a quiet socket cleanly; its end is expected, finals() goes on."""
        if conn.idle_closed or conn.ws.close_code is not None:
            return
        conn.retired = conn.idle_closed = True
        self._pending = b""  # the end of a hangover: silence, never committed
        log.info("elevenlabs: closing a connection quiet for %.0f s; reconnecting at the "
                 "next speech", self._quiet_for(conn))
        try:
            await conn.ws.close()
        except Exception:
            pass

    def _expected_end(self) -> bool:
        """A socket end is fine once the last segment came back or we hung up."""
        return self._flushed or self._hangup

    def _idle_end(self, conn: _Conn) -> bool:
        """The service's idle timeout as seen live: a clean 1000 close after we sent
        nothing for IDLE_CLOSE_S, with no speech left uncommitted."""
        return (conn is self._conn and not self._closing and not conn.open_text
                and conn.ws.close_code == 1000 and self._quiet_for(conn) >= IDLE_CLOSE_S
                and self._unanswered(conn) <= UNANSWERED_MAX_S)

    def _fail(self, err: ProviderError) -> None:
        if self._error is None:
            self._error = err
            self._out.put_nowait(err)

    async def _emit(self, conn: _Conn, f: Final) -> None:
        if conn.number > 1 and f.speaker:
            f = replace(f, speaker=f"{f.speaker}@{conn.number}")
        self._emitted += 1
        await self._out.put(f)

    async def _read(self, conn: _Conn) -> None:
        loop = asyncio.get_running_loop()
        idle = False
        try:
            async for raw in conn.ws:
                self._last_rx = loop.time()
                conn.sent_at_rx = conn.wire_s
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("message_type")
                err = error_from_message(msg)
                if err is not None:
                    if conn.retired:
                        idle = True  # we hung up; whatever it says now changes nothing
                        return
                    if self.diarize and mtype == "invalid_request" and not self._emitted:
                        err.diarize_refused = True  # the daemon retries without speaker labels
                    self._fail(err)
                    return
                if mtype == "partial_transcript":
                    conn.open_text = bool(str(msg.get("text") or "").strip())
                elif mtype in ("committed_transcript", "committed_transcript_with_timestamps"):
                    conn.open_text = False
                self._check_times(conn, msg)
                final = parse_message(msg, conn.tmap, self._fallback)
                if conn.diar is None:
                    if final is not None:
                        await self._emit(conn, final)
                elif mtype == "committed_transcript":
                    conn.diar.plain_commit(msg)
                elif mtype == "committed_transcript_with_timestamps":
                    for f in conn.diar.committed(msg, final, loop.time(), conn.tmap):
                        await self._emit(conn, f)
                elif mtype == "diarized_transcript":
                    for f in conn.diar.diarized(msg):
                        await self._emit(conn, f)
                elif mtype == "speakers_merged":
                    conn.diar.merged(msg)
                if self._commit_sent_at is not None and (
                    mtype == "committed_transcript_with_timestamps" or conn.diar is not None
                ):
                    self._commit_seen = self._commit_seen or (
                        mtype == "committed_transcript_with_timestamps")
                    # with speakers on, the flush also waits for the last diarized message
                    if self._commit_seen and (conn.diar is None or not conn.diar.held):
                        self._flushed = True
            # The socket ended. Any end we did not ask for is a failure, even a
            # clean close (session expiry, a server restart), unless it is the
            # service's idle timeout while we were quiet, or we retired it.
            if conn.retired:
                idle = True
            elif not self._expected_end():
                if self._idle_end(conn):
                    idle = True
                else:
                    code = conn.ws.close_code
                    self._fail(ProviderError(f"elevenlabs ended the stream ({code})", kind="network"))
        except ConnectionClosed as e:
            if conn.retired:
                idle = True
            elif not self._expected_end():  # no clean close: never an idle close
                self._fail(
                    ProviderError(
                        f"elevenlabs connection lost ({e.rcvd.code if e.rcvd else 'none'})",
                        kind="network",
                    )
                )
        except Exception as e:
            self._fail(ProviderError(f"elevenlabs reader failed: {type(e).__name__}"))
        finally:
            if idle and not conn.retired:
                conn.idle_closed = True
                log.info("elevenlabs closed an idle connection; reconnecting at the next speech")
            try:
                await conn.ws.close()
            except Exception:
                pass
            if conn.diar is not None:  # held finals go out unlabelled, never lost
                for f in conn.diar.drain():
                    await self._emit(conn, f)
            if not idle:
                await self._end()

    async def _end(self) -> None:
        """finals() must always terminate, exactly once."""
        if not self._ended:
            self._ended = True
            if self._timer is not None:
                self._timer.cancel()
            await self._out.put(None)

    def _check_times(self, conn: _Conn, msg: dict) -> None:
        """Word times count only audio sent on this socket (checked live
        2026-12-16); one past that would mean the time map is wrong. Log it once
        per connection."""
        if conn.late_warned or msg.get("message_type") not in (
                "committed_transcript_with_timestamps", "diarized_transcript"):
            return
        ends = [w.get("end") for w in msg.get("words") or [] if isinstance(w, dict)]
        late = max((e for e in ends if _num(e)), default=0.0)
        if late > conn.tmap.sent_s + WORD_TIME_SLACK_S:
            conn.late_warned = True
            log.warning("elevenlabs word time %.2f s is past the audio sent on this "
                        "connection (%.2f s); line times may be off", late, conn.tmap.sent_s)

    async def _send_chunk(self, conn: _Conn, pcm: bytes, commit: bool) -> None:
        msg = {
            "message_type": "input_audio_chunk",
            "audio_base_64": base64.b64encode(pcm).decode(),
            "commit": commit,
            "sample_rate": SAMPLE_RATE,
        }
        conn.wire_s += len(pcm) / 2 / SAMPLE_RATE  # before: an answer can't beat the send
        try:
            await conn.ws.send(json.dumps(msg))
        except ConnectionClosed:
            raise ProviderError("elevenlabs connection lost", kind="network") from None
        conn.last_sent = asyncio.get_running_loop().time()

    def _raise_stored(self) -> None:
        e = self._error
        if e is not None:
            err = ProviderError(str(e), kind=e.kind, start=e.start, end=e.end)
            if getattr(e, "diarize_refused", False):
                err.diarize_refused = True
            raise err

    async def _live_conn(self) -> _Conn:
        """The connection to send on, opening a new one after an idle close."""
        conn = self._conn
        assert conn is not None, "start() first"
        if (not conn.idle_closed and conn.ws.close_code is None and not conn.open_text
                and self._quiet_for(conn) >= RETIRE_S and not await self._unheard(conn)):
            await self._retire(conn)  # never start speech on a socket about to close
        if not conn.idle_closed and conn.ws.close_code is not None and conn.reader is not None:
            # the socket just ended and the reader has not looked yet: let it decide
            await asyncio.wait({conn.reader}, timeout=2)
        self._raise_stored()
        if conn.idle_closed:
            self._pending = b""  # the end of a hangover: silence, never committed
            try:
                await self._connect()
            except ProviderError as e:
                self._fail(e)
                raise
            conn = self._conn
        return conn

    async def send(self, pcm: bytes, t: float) -> None:
        self._raise_stored()
        if self._closing:
            raise ProviderError("closed", kind="other")
        conn = await self._live_conn()
        if pcm:  # busy from now: the quiet-socket watchdog must not retire it mid-send
            conn.last_sent = asyncio.get_running_loop().time()
        conn.tmap.add(t, len(pcm))
        data = self._pending + pcm
        # hold back the last chunk: close() commits on it
        keep = (len(data) - 1) % CHUNK_BYTES + 1 if data else 0
        self._pending = data[len(data) - keep :]
        for i in range(0, len(data) - keep, CHUNK_BYTES):
            await self._send_chunk(conn, data[i : i + CHUNK_BYTES], False)

    async def finals(self) -> AsyncIterator[Final]:
        while True:
            item = await self._out.get()
            if item is None:
                return
            if isinstance(item, ProviderError):
                raise item
            yield item

    async def close(self) -> None:
        """Commit the last audio, give the service a moment to answer, hang up.

        Waits for a committed transcript after the commit, or FLUSH_IDLE_S of
        silence from the service (capped at FLUSH_WAIT_S), because the API does
        not say the server closes after a commit. Errors seen meanwhile surface
        through finals(); close() itself does not raise. After an idle close
        there is nothing left to commit.
        """
        conn = self._conn
        if conn is not None and not conn.idle_closed and conn.reader is not None:
            if conn.ws.close_code is not None:
                # already ending: let the reader judge it (a clean idle close is
                # fine; anything else is an error) before we stop listening
                await asyncio.wait({conn.reader}, timeout=2)
            elif (not conn.open_text and self._quiet_for(conn) >= RETIRE_S
                  and not await self._unheard(conn)):
                await self._retire(conn)  # nothing left to commit
        self._closing = True
        if conn is not None and not conn.idle_closed:
            loop = asyncio.get_running_loop()
            try:
                self._raise_stored()
                last = self._pending or b"\x00\x00" * (CHUNK_BYTES // 2)  # 100 ms of silence
                self._pending = b""
                self._commit_sent_at = loop.time()
                await self._send_chunk(conn, last, True)
                deadline = self._commit_sent_at + FLUSH_WAIT_S
                while (
                    not self._flushed
                    and conn.reader is not None
                    and not conn.reader.done()
                    and loop.time() < deadline
                    and loop.time() - max(self._last_rx, self._commit_sent_at) < FLUSH_IDLE_S
                ):
                    await asyncio.sleep(0.05)
            except ProviderError as e:
                self._fail(e)  # a drop here would lose the last segment: report it
            self._hangup = True
            try:
                await conn.ws.close()
            except Exception:
                pass
        if conn is not None and conn.reader is not None:
            try:
                await asyncio.wait_for(conn.reader, 3)
            except (TimeoutError, asyncio.TimeoutError):
                conn.reader.cancel()
            except Exception:
                pass
            conn.reader = None
        if conn is not None and conn.closer is not None:  # our own hang-up of a deaf socket
            try:
                await asyncio.wait_for(conn.closer, 3)
            except Exception:
                pass
        self._conn = None
        await self._end()
