"""ElevenLabs Scribe realtime speech-to-text behind the LiveProvider API.

Error convention (same as LocalLive): errors surface through `finals()`, which
raises the ProviderError when it reaches one. After a fatal connection error
(error message from the service, or the socket dropping unexpectedly) the
generator ends. Failures while connecting are raised by `start()`.

The API key is sent only in the `xi-api-key` header and never appears in
messages, exceptions or logs.
"""

import asyncio
import base64
import json
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import replace
from urllib.parse import urlencode

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from ears.providers.base import Final, ProviderError

DEFAULT_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
MODEL_ID = "scribe_v3_live"  # the only realtime model with multilingual mode
SAMPLE_RATE = 16000
CHUNK_BYTES = 3200  # 100 ms of mono 16 kHz Int16
FLUSH_WAIT_S = 10.0  # cap on close() waiting for the last segment
FLUSH_IDLE_S = 3.0  # stop waiting after this long with no message
DIARIZE_WAIT_S = 3.0  # hold a final this long for its diarized_transcript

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


def parse_message(msg: dict, t0: float, fallback_lang: str = "und") -> Final | None:
    """Final for a committed transcript with timestamps, else None.

    Word times are seconds from the start of this connection's audio, so `t0`
    (session time of the first chunk sent) is added. Partials, the plain
    committed_transcript (the timestamped variant carries the same text), empty
    segments and error messages return None.
    """
    if msg.get("message_type") != "committed_transcript_with_timestamps":
        return None
    text = " ".join(str(msg.get("text", "")).split())
    if not text:
        return None
    times = [
        (w["start"], w["end"])
        for w in msg.get("words") or []
        if w.get("type", "word") == "word"
        and isinstance(w.get("start"), (int, float))
        and isinstance(w.get("end"), (int, float))
    ]
    start = t0 + times[0][0] if times else t0
    end = t0 + times[-1][1] if times else t0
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
        # index -> (timestamped words, final, t0, deadline)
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

    def committed(self, msg: dict, final: Final | None, now: float, t0: float = 0.0) -> list[Final]:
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
               t0: float) -> list[Final]:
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
                times = [(final.start - t0, final.end - t0)]
            out.append(replace(final, text=text, start=t0 + times[0][0], end=t0 + times[-1][1],
                               speaker=sp))
        return out or [replace(final, speaker=None)]


class ElevenLabsLive:
    name = "elevenlabs"

    def __init__(self, api_key: str, url: str = DEFAULT_URL):
        # The daemon sets this for system audio before start(); the mic is always "You".
        self.diarize = False
        self._diar: _Diarizer | None = None
        self._timer: asyncio.Task | None = None
        self._key = api_key
        self._url = url
        self._ws = None
        self._t0: float | None = None
        self._fallback = "und"
        self._out: asyncio.Queue = asyncio.Queue()
        self._reader: asyncio.Task | None = None
        self._closing = False  # close() has started
        self._hangup = False  # close() itself is ending the socket: not a failure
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
            self._diar = _Diarizer()
        params = urlencode(query)
        try:
            self._ws = await websockets.connect(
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
            if self.diarize and kind == "other" and 400 <= code < 500:
                err.diarize_refused = True  # e.g. diarize not allowed: retry without it
            raise err from None
        except (OSError, TimeoutError, websockets.WebSocketException) as e:
            raise ProviderError(
                f"could not reach elevenlabs: {type(e).__name__}", kind="network"
            ) from None
        self._reader = asyncio.create_task(self._read())
        if self._diar is not None:
            self._timer = asyncio.create_task(self._release_late())

    async def _release_late(self) -> None:
        """Send finals whose diarized_transcript did not come in time, unlabelled."""
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(0.25)
            for f in self._diar.due(loop.time()):
                self._out.put_nowait(f)

    def _expected_end(self) -> bool:
        """A socket end is fine once the last segment came back or we hung up."""
        return self._flushed or self._hangup

    def _fail(self, err: ProviderError) -> None:
        if self._error is None:
            self._error = err
            self._out.put_nowait(err)

    async def _read(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            async for raw in self._ws:
                self._last_rx = loop.time()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                err = error_from_message(msg)
                if err is not None:
                    if self.diarize and mtype_of(msg) == "invalid_request" and not self._emitted:
                        err.diarize_refused = True  # the daemon retries without speaker labels
                    self._fail(err)
                    return
                mtype = msg.get("message_type")
                final = parse_message(msg, self._t0 or 0.0, self._fallback)
                if self._diar is None:
                    if final is not None:
                        self._emitted += 1
                        await self._out.put(final)
                elif mtype == "committed_transcript":
                    self._diar.plain_commit(msg)
                elif mtype == "committed_transcript_with_timestamps":
                    for f in self._diar.committed(msg, final, loop.time(), self._t0 or 0.0):
                        self._emitted += 1
                        await self._out.put(f)
                elif mtype == "diarized_transcript":
                    for f in self._diar.diarized(msg):
                        self._emitted += 1
                        await self._out.put(f)
                elif mtype == "speakers_merged":
                    self._diar.merged(msg)
                if self._commit_sent_at is not None and (
                    mtype == "committed_transcript_with_timestamps" or self._diar is not None
                ):
                    self._commit_seen = self._commit_seen or (
                        mtype == "committed_transcript_with_timestamps")
                    # with speakers on, the flush also waits for the last diarized message
                    if self._commit_seen and (self._diar is None or not self._diar.held):
                        self._flushed = True
            # The socket ended. Any end we did not ask for is a failure, even a
            # clean close: it could be session expiry or a server restart.
            if not self._expected_end():
                code = self._ws.close_code
                self._fail(ProviderError(f"elevenlabs ended the stream ({code})", kind="network"))
        except ConnectionClosed as e:
            if not self._expected_end():
                self._fail(
                    ProviderError(
                        f"elevenlabs connection lost ({e.rcvd.code if e.rcvd else 'none'})",
                        kind="network",
                    )
                )
        except Exception as e:
            self._fail(ProviderError(f"elevenlabs reader failed: {type(e).__name__}"))
        finally:
            try:
                await self._ws.close()
            except Exception:
                pass
            if self._timer is not None:
                self._timer.cancel()
            if self._diar is not None:  # held finals go out unlabelled, never lost
                for f in self._diar.drain():
                    await self._out.put(f)
            await self._out.put(None)  # finals() must always terminate

    async def _send_chunk(self, pcm: bytes, commit: bool) -> None:
        msg = {
            "message_type": "input_audio_chunk",
            "audio_base_64": base64.b64encode(pcm).decode(),
            "commit": commit,
            "sample_rate": SAMPLE_RATE,
        }
        try:
            await self._ws.send(json.dumps(msg))
        except ConnectionClosed:
            raise ProviderError("elevenlabs connection lost", kind="network") from None

    def _raise_stored(self) -> None:
        e = self._error
        if e is not None:
            err = ProviderError(str(e), kind=e.kind, start=e.start, end=e.end)
            if getattr(e, "diarize_refused", False):
                err.diarize_refused = True
            raise err

    async def send(self, pcm: bytes, t: float) -> None:
        self._raise_stored()
        if self._closing:
            raise ProviderError("closed", kind="other")
        assert self._ws is not None, "start() first"
        if self._t0 is None:
            self._t0 = t
        data = self._pending + pcm
        # hold back the last chunk: close() commits on it
        keep = (len(data) - 1) % CHUNK_BYTES + 1 if data else 0
        self._pending = data[len(data) - keep :]
        for i in range(0, len(data) - keep, CHUNK_BYTES):
            await self._send_chunk(data[i : i + CHUNK_BYTES], False)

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
        through finals(); close() itself does not raise.
        """
        self._closing = True
        if self._ws is not None:
            loop = asyncio.get_running_loop()
            try:
                self._raise_stored()
                last = self._pending or b"\x00\x00" * (CHUNK_BYTES // 2)  # 100 ms of silence
                self._pending = b""
                self._commit_sent_at = loop.time()
                await self._send_chunk(last, True)
                deadline = self._commit_sent_at + FLUSH_WAIT_S
                while (
                    not self._flushed
                    and self._reader is not None
                    and not self._reader.done()
                    and loop.time() < deadline
                    and loop.time() - max(self._last_rx, self._commit_sent_at) < FLUSH_IDLE_S
                ):
                    await asyncio.sleep(0.05)
            except ProviderError as e:
                self._fail(e)  # a drop here would lose the last segment: report it
            self._hangup = True
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._reader is not None:
            try:
                await asyncio.wait_for(self._reader, 3)
            except (TimeoutError, asyncio.TimeoutError):
                self._reader.cancel()
            except Exception:
                pass
            self._reader = None
