import asyncio
import base64
import json
import os
from pathlib import Path

import pytest
import soundfile as sf
import websockets

from ears.providers import elevenlabs
from ears.providers.base import Final, LiveProvider, ProviderError
from ears.providers.elevenlabs import ElevenLabsLive, error_from_message, parse_message

FIXTURES = Path(__file__).parent / "fixtures"
MSGS = json.loads((FIXTURES / "elevenlabs_messages.json").read_text())
SECRET = "sk-secret-key-123"


def test_parse_final_message():
    f = parse_message(MSGS["committed_with_timestamps"], t0=10.0)
    assert f == Final(text="Hello world.", start=10.12, end=10.95, lang="en")
    assert f.speaker is None


def test_parse_keeps_two_letter_language():
    f = parse_message(MSGS["committed_hindi_iso2"], t0=0.0)
    assert f.lang == "hi" and f.text == "kal main aaunga"


def test_parse_partial_returns_none():
    assert parse_message(MSGS["partial"], 0.0) is None
    assert parse_message(MSGS["session_started"], 0.0) is None
    assert parse_message(MSGS["committed"], 0.0) is None  # timestamps variant carries the data
    assert parse_message(MSGS["committed_empty"], 0.0) is None
    assert parse_message(MSGS["auth_error"], 0.0) is None


def test_auth_error_maps_to_auth():
    e = error_from_message(MSGS["auth_error"])
    assert isinstance(e, ProviderError) and e.kind == "auth"
    assert error_from_message(MSGS["quota_exceeded"]).kind == "quota"
    assert error_from_message(MSGS["rate_limited"]).kind == "other"
    assert error_from_message(MSGS["transcriber_error"]).kind == "other"
    assert error_from_message(MSGS["partial"]) is None


def _chunks(pcm: bytes, n: int):
    return [pcm[i : i + n] for i in range(0, len(pcm), n)]


class FakeServer:
    """Local websocket server standing in for ElevenLabs."""

    def __init__(self, script):
        self.script = script  # async fn(ws, received) -> None
        self.received: list[dict] = []
        self.headers = None
        self.path = None

    async def _handler(self, ws):
        self.headers = ws.request.headers
        self.path = ws.request.path
        await self.script(ws, self.received)

    async def __aenter__(self):
        self.server = await websockets.serve(self._handler, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/v1/speech-to-text/realtime"
        return self

    async def __aexit__(self, *a):
        self.server.close()
        await self.server.wait_closed()


async def _collect(p):
    out = []
    try:
        async for f in p.finals():
            out.append(f)
    except ProviderError as e:
        out.append(e)
    return out


async def test_streams_chunks_and_yields_finals():
    async def script(ws, received):
        async for raw in ws:
            m = json.loads(raw)
            received.append(m)
            if m.get("commit"):
                await ws.send(json.dumps(MSGS["partial"]))
                await ws.send(json.dumps(MSGS["committed"]))
                await ws.send(json.dumps(MSGS["committed_with_timestamps"]))
                await ws.close()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        _as_protocol: LiveProvider = p
        assert p.name == "elevenlabs"
        await p.start(["en", "hi"])
        pcm = b"\x01\x00" * 16000  # 1 s -> ten 100 ms chunks
        await p.send(pcm, 5.0)
        await p.close()
        got = await asyncio.wait_for(_collect(p), 5)
    assert srv.headers["xi-api-key"] == SECRET
    audio = [m for m in srv.received if m["audio_base_64"]]
    assert len(audio) == 10
    assert all(len(base64.b64decode(m["audio_base_64"])) == 3200 for m in audio)
    assert all(m["message_type"] == "input_audio_chunk" and m["sample_rate"] == 16000 for m in audio)
    assert "model_id=scribe_v3_live" in srv.path and "commit_strategy=vad" in srv.path
    assert "include_timestamps=true" in srv.path
    assert got == [Final(text="Hello world.", start=5.12, end=5.95, lang="en")]


async def test_t0_is_first_chunk_time():
    async def script(ws, received):
        async for raw in ws:
            if json.loads(raw).get("commit"):
                await ws.send(json.dumps(MSGS["committed_with_timestamps"]))
                await ws.close()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x00\x00" * 1600, 7.0)
        await p.send(b"\x00\x00" * 1600, 7.1)
        await p.close()
        got = await asyncio.wait_for(_collect(p), 5)
    assert got[0].start == pytest.approx(7.12)


async def test_error_message_surfaces_through_finals_and_ends():
    async def script(ws, received):
        await ws.recv()
        await ws.send(json.dumps(MSGS["quota_exceeded"]))
        await ws.close()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x00\x00" * 3200, 0.0)  # 2 chunks; the last is held back
        got = await asyncio.wait_for(_collect(p), 5)
        await p.close()
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "quota"
    assert SECRET not in str(got[0])


async def test_unexpected_disconnect_is_network_error():
    async def script(ws, received):
        await ws.recv()
        await ws.close(code=1011)

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x00\x00" * 3200, 0.0)  # 2 chunks; the last is held back
        got = await asyncio.wait_for(_collect(p), 5)
        await p.close()
    assert isinstance(got[0], ProviderError) and got[0].kind == "network"


async def test_http_401_on_connect_is_auth_without_key_in_message():
    async def process_request(connection, request):
        return connection.respond(401, "nope\n")

    server = await websockets.serve(
        lambda ws: None, "127.0.0.1", 0, process_request=process_request
    )
    try:
        port = server.sockets[0].getsockname()[1]
        p = ElevenLabsLive(SECRET, url=f"ws://127.0.0.1:{port}/x")
        with pytest.raises(ProviderError) as ei:
            await p.start([])
        assert ei.value.kind == "auth" and SECRET not in str(ei.value)
    finally:
        server.close()
        await server.wait_closed()


async def test_connection_refused_is_network():
    p = ElevenLabsLive(SECRET, url="ws://127.0.0.1:1/x")
    with pytest.raises(ProviderError) as ei:
        await p.start([])
    assert ei.value.kind == "network"


async def test_clean_close_mid_stream_is_network_error():
    async def script(ws, received):
        await ws.recv()
        await ws.close(code=1000)

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x00\x00" * 3200, 0.0)  # 2 chunks; the last is held back
        got = await asyncio.wait_for(_collect(p), 5)
        await p.close()
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "network"


async def test_drop_right_after_commit_is_network_error():
    async def script(ws, received):
        async for raw in ws:
            if json.loads(raw).get("commit"):
                await ws.close(code=1000)  # no committed transcript came back

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 8000, 0.0)
        await p.close()
        got = await asyncio.wait_for(_collect(p), 5)
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "network"


async def test_drop_before_commit_is_network_error():
    async def script(ws, received):
        await ws.recv()
        await ws.close(code=1011)

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 8000, 0.0)
        await asyncio.sleep(0.3)  # let the drop land before close() commits
        await p.close()
        got = await asyncio.wait_for(_collect(p), 5)
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "network"


async def test_send_after_close_raises():
    async def script(ws, received):
        await ws.wait_closed()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.close()
        with pytest.raises(ProviderError):
            await p.send(b"\x00\x00" * 1600, 0.0)


async def test_send_raises_stored_error_after_failure():
    async def script(ws, received):
        await ws.recv()
        await ws.send(json.dumps(MSGS["quota_exceeded"]))
        await ws.wait_closed()  # stays open: the client must hang up itself

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x00\x00" * 3200, 0.0)
        got = await asyncio.wait_for(_collect(p), 5)
        assert got[0].kind == "quota"
        with pytest.raises(ProviderError) as ei:
            await p.send(b"\x00\x00" * 1600, 1.0)
        assert ei.value.kind == "quota"
        await p.close()


async def test_close_does_not_wait_on_a_server_that_stays_open():
    async def script(ws, received):
        async for raw in ws:
            if json.loads(raw).get("commit"):
                await ws.send(json.dumps(MSGS["committed"]))
                await ws.send(json.dumps(MSGS["committed_with_timestamps"]))
                await ws.wait_closed()  # never closes by itself

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 8000, 2.0)
        loop = asyncio.get_running_loop()
        t = loop.time()
        await p.close()
        assert loop.time() - t < 4
        got = await asyncio.wait_for(_collect(p), 5)
    assert got == [Final(text="Hello world.", start=2.12, end=2.95, lang="en")]


async def test_close_with_silent_open_server_returns_within_idle_window():
    async def script(ws, received):
        async for raw in ws:
            pass

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 8000, 0.0)
        loop = asyncio.get_running_loop()
        t = loop.time()
        await p.close()
        assert loop.time() - t < 4
        assert await asyncio.wait_for(_collect(p), 5) == []


async def test_final_commit_rides_a_real_chunk():
    async def script(ws, received):
        async for raw in ws:
            m = json.loads(raw)
            received.append(m)
            if m["commit"]:
                await ws.close()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 2000, 0.0)  # 4000 B: one full chunk plus 800 B
        await p.close()
    assert [len(base64.b64decode(m["audio_base_64"])) for m in srv.received] == [3200, 800]
    assert [m["commit"] for m in srv.received] == [False, True]

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.close()  # nothing buffered: 100 ms of silence carries the commit
    assert len(srv.received) == 1 and srv.received[0]["commit"] is True
    assert len(base64.b64decode(srv.received[0]["audio_base_64"])) == 3200


def _wavs(name: str) -> bytes:
    data, sr = sf.read(FIXTURES / name, dtype="int16")
    assert sr == 16000
    return data.tobytes()


def _words(s: str) -> list[str]:
    import re

    return re.sub(r"[^\w\s]", "", s.lower()).split()


async def _stream_live(key: str, pcm: bytes, t_start: float, hints: list[str]):
    p = ElevenLabsLive(key)
    await p.start(hints)
    task = asyncio.create_task(_collect(p))
    t = t_start
    for chunk in _chunks(pcm, 3200):
        await p.send(chunk, t)
        t += len(chunk) / 32000
        await asyncio.sleep(0.1)
    await p.close()
    got = await asyncio.wait_for(task, 30)
    assert not any(isinstance(g, ProviderError) for g in got), got
    return got


def _key():
    key = os.environ.get("EARS_TEST_ELEVENLABS_KEY")
    if not key:
        pytest.skip("EARS_TEST_ELEVENLABS_KEY not set")
    return key


@pytest.mark.live
async def test_live_roundtrip():
    import difflib

    got = await _stream_live(_key(), _wavs("en.wav"), 0.0, ["en"])
    expected = _words((FIXTURES / "en.txt").read_text())
    heard = _words(" ".join(g.text for g in got))
    sm = difflib.SequenceMatcher(None, expected, heard)
    wrong = max(len(expected), len(heard)) - sum(b.size for b in sm.get_matching_blocks())
    assert wrong <= 1, (expected, heard)


@pytest.mark.live
@pytest.mark.parametrize("name,lang", [("hi.wav", "hi"), ("ja.wav", "ja")])
async def test_live_hindi_and_japanese(name, lang):
    got = await _stream_live(_key(), _wavs(name), 0.0, ["en", "hi", "ja"])
    assert got and all(g.text.strip() for g in got)
    assert any(g.lang == lang for g in got), [(g.lang, g.text) for g in got]


@pytest.mark.live
async def test_live_timestamps_are_offset_by_t0():
    silence = b"\x00\x00" * 16000 * 4
    en = _wavs("en.wav")
    t_start = 100.0
    got = await _stream_live(_key(), en + silence + en, t_start, ["en"])
    total = (2 * len(en) + len(silence)) / 32000
    assert len(got) >= 2, got
    assert all(t_start <= g.start <= g.end <= t_start + total + 2 for g in got), got
    assert got[-1].start > t_start + len(en) / 32000, got
    assert [g.start for g in got] == sorted(g.start for g in got)


# --- diarization (message shapes from the ElevenLabs realtime diarization guide,
# https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/diarization,
# checked 2026-12-16; hand-built, not captured live) ----------------------------

from ears.providers import elevenlabs as el  # noqa: E402


def _ts(text, idx=None, start=0.1, end=0.9):
    m = {"message_type": "committed_transcript_with_timestamps", "text": text,
         "language_code": "eng",
         "words": [{"text": text, "start": start, "end": end, "type": "word"}]}
    if idx is not None:
        m["segment_index"] = idx
    return m


def _plain(text, idx):
    return {"message_type": "committed_transcript", "text": text, "segment_index": idx}


def _diar(idx, *speakers):
    return {"message_type": "diarized_transcript", "segment_index": idx, "text": "x",
            "words": [{"text": f"w{i}", "speaker_id": s} for i, s in enumerate(speakers)]}


def _merge(a, b):
    return {"message_type": "speakers_merged", "from_speaker_id": a, "to_speaker_id": b}


def _speakers(got):
    return [(f.text, f.speaker) for f in got]


async def _run_script(msgs, diarize=True, monkeypatch=None):
    async def script(ws, received):
        async for raw in ws:
            if json.loads(raw).get("commit"):
                for m in msgs:
                    await ws.send(json.dumps(m))
                await ws.close()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        p.diarize = diarize
        await p.start(["en"])
        await p.send(b"\x00\x00" * 1600, 0.0)
        await p.close()
        got = await asyncio.wait_for(_collect(p), 5)
    return srv, got


async def test_diarize_off_by_default_and_not_in_url():
    srv, got = await _run_script([MSGS["committed_with_timestamps"]], diarize=False)
    assert "diarize" not in srv.path
    assert got[0].speaker is None
    assert ElevenLabsLive(SECRET).diarize is False


async def test_diarized_segment_gets_majority_speaker():
    msgs = [_plain("Hello.", 0), _ts("Hello.", 0),
            _diar(0, "speaker_0", "speaker_1", "speaker_0")]
    srv, got = await _run_script(msgs)
    assert "diarize=true" in srv.path
    assert _speakers(got) == [("Hello.", "speaker_0")]


async def test_speakers_merged_relabels_later_segments():
    msgs = [_ts("one", 0), _diar(0, "speaker_1"), _merge("speaker_1", "speaker_0"),
            _ts("two", 1), _diar(1, "speaker_1", None)]
    _, got = await _run_script(msgs)
    assert _speakers(got) == [("one", "speaker_1"), ("two", "speaker_0")]


async def test_timestamped_message_without_index_uses_plain_commit_index():
    msgs = [_plain("one", 0), _ts("one"), _plain("", 1), _ts(""), _plain("two", 2), _ts("two"),
            _diar(0, "speaker_0"), _diar(1), _diar(2, "speaker_3")]
    _, got = await _run_script(msgs)
    assert _speakers(got) == [("one", "speaker_0"), ("two", "speaker_3")]


async def test_unresolved_speaker_and_missing_diarized_message_still_yield_final():
    msgs = [_ts("one", 0), _diar(0, None, None), _ts("two", 1)]  # no diarized for 1
    _, got = await _run_script(msgs)
    assert _speakers(got) == [("one", None), ("two", None)]


def test_diarizer_early_arrival_and_timeout():
    d = el._Diarizer(wait=2.0)
    assert d.diarized(_diar(0, "speaker_2")) == []  # before its commit
    f0 = el.parse_message(_ts("a", 0), 0.0)
    assert [f.speaker for f in d.committed(_ts("a", 0), f0, now=10.0)] == ["speaker_2"]
    f1 = el.parse_message(_ts("b", 1), 0.0)
    assert d.committed(_ts("b", 1), f1, now=10.0) == []
    assert d.due(11.0) == []
    late = d.due(12.5)
    assert [(f.text, f.speaker) for f in late] == [("b", None)]
    assert d.diarized(_diar(1, "speaker_0")) == []  # already sent without a speaker
    assert d.drain() == []


# --- speaker runs: one final per contiguous speaker (real ElevenLabs messages) --

REAL_DIARIZED = json.loads((FIXTURES / "elevenlabs_diarized_two_speakers.json").read_text())


async def test_real_two_speaker_segment_splits_into_three_lines():
    """Captured live: A, 0.5 s, B, 0.5 s, A came back as ONE committed segment.
    Order: committed_transcript, diarized_transcript, then the timestamped one
    (no segment_index; its words have speaker_id null)."""
    msgs = [m for m in REAL_DIARIZED if m["message_type"] != "session_started"]
    _, got = await _run_script(msgs)
    assert [f.speaker for f in got] == ["speaker_0", "speaker_1", "speaker_0"]
    assert [f.text for f in got] == [
        "Hi, everyone. I finished the login page yesterday and it is ready for review.",
        "Thanks. I will review it this afternoon and send comments by Friday.",
        "Great. Then we can ship it on Monday.",
    ]
    assert got[0].start == pytest.approx(0.04) and got[0].end == pytest.approx(4.22)
    assert got[1].start == pytest.approx(5.0) and got[1].end == pytest.approx(9.12)
    assert got[2].start == pytest.approx(9.86)
    assert all(a.end <= b.start for a, b in zip(got, got[1:]))
    assert all(f.start < f.end and f.lang == "en" for f in got)


def _w(text, start, end, sid=None, kind="word"):
    return {"text": text, "start": start, "end": end, "type": kind, "speaker_id": sid}


def _tsw(words, idx=0, text="x"):
    return {"message_type": "committed_transcript_with_timestamps", "text": text,
            "language_code": "en", "segment_index": idx, "words": words}


def test_speaker_ids_on_timestamped_words_split_without_waiting():
    d = el._Diarizer(wait=2.0)
    msg = _tsw([_w("one.", 0.0, 0.5, "speaker_0"), _w(" ", 0.5, 0.6, "speaker_0", "spacing"),
                _w("two.", 1.0, 1.5, "speaker_1")], text="one. two.")
    got = d.committed(msg, el.parse_message(msg, 10.0), now=0.0, t0=10.0)
    assert [(f.text, f.speaker, f.start, f.end) for f in got] == [
        ("one.", "speaker_0", 10.0, 10.5), ("two.", "speaker_1", 11.0, 11.5)]
    assert d.held == {}


def test_null_speaker_words_join_neighbouring_run():
    d = el._Diarizer()
    msg = _tsw([_w("a", 0, 1, None), _w("b", 1, 2, "speaker_0"), _w("c", 2, 3, None),
                _w("d", 3, 4, "speaker_1"), _w("e", 4, 5, None)], text="a b c d e")
    got = d.committed(msg, el.parse_message(msg, 0.0), now=0.0)
    assert [(f.text, f.speaker) for f in got] == [("abc", "speaker_0"), ("de", "speaker_1")]


def test_diarized_words_matched_by_time_when_lists_differ():
    d = el._Diarizer()
    ts = _tsw([_w("one", 0.0, 0.4), _w(" ", 0.4, 0.5, kind="spacing"), _w("two", 2.0, 2.4)],
              text="one two")
    diar = {"message_type": "diarized_transcript", "segment_index": 0,
            "words": [_w("one", 0.02, 0.38, "speaker_3"), _w("two", 2.05, 2.4, "speaker_4")]}
    assert d.committed(ts, el.parse_message(ts, 0.0), now=0.0) == []
    got = d.diarized(diar)
    assert [(f.text, f.speaker) for f in got] == [("one", "speaker_3"), ("two", "speaker_4")]


def test_merge_applies_to_split_runs():
    d = el._Diarizer()
    d.merged({"message_type": "speakers_merged", "from_speaker_id": "speaker_1",
              "to_speaker_id": "speaker_0"})
    msg = _tsw([_w("a", 0, 1, "speaker_0"), _w(" ", 1, 1.1, "speaker_0", "spacing"),
                _w("b", 2, 3, "speaker_1")], text="a b")
    got = d.committed(msg, el.parse_message(msg, 0.0), now=0.0)
    assert [(f.text, f.speaker) for f in got] == [("a b", "speaker_0")]


# --- diarize refused: the error says so, so the daemon can retry without it ------


async def test_http_400_with_diarize_marks_refusal():
    async def process_request(connection, request):
        if "diarize=true" in request.path:
            return connection.respond(400, "bad param\n")
        return None

    server = await websockets.serve(lambda ws: None, "127.0.0.1", 0,
                                    process_request=process_request)
    try:
        port = server.sockets[0].getsockname()[1]
        p = ElevenLabsLive(SECRET, url=f"ws://127.0.0.1:{port}/x")
        p.diarize = True
        with pytest.raises(ProviderError) as ei:
            await p.start([])
        assert ei.value.kind == "other" and getattr(ei.value, "diarize_refused", False)
    finally:
        server.close()
        await server.wait_closed()


async def test_invalid_request_before_first_final_marks_refusal():
    async def script(ws, received):
        await ws.send(json.dumps({"message_type": "invalid_request",
                                  "error": "diarize not supported"}))
        await ws.close()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        p.diarize = True
        await p.start([])
        got = await asyncio.wait_for(_collect(p), 5)
        with pytest.raises(ProviderError) as ei:
            await p.send(b"\x00\x00" * 1600, 0.0)
    assert getattr(got[-1], "diarize_refused", False)
    assert getattr(ei.value, "diarize_refused", False)  # kept when send() re-raises it


# --- speech-only sending (0.2.1): time map, idle close, lazy reconnect ------------
# The daemon sends only audio with speech, so the audio one connection gets is a
# series of runs with gaps between them. Word times count only audio sent; the
# server closes a socket after 15 s without client messages (ElevenLabs "Keeping
# the connection alive during silence"; keepalives need audio to keep flowing).


def test_time_map_contiguous_and_runs():
    m = el.TimeMap()
    m.add(10.0, 32000)  # 1 s at session 10
    m.add(11.0, 16000)  # contiguous: same run
    m.add(100.0, 32000)  # a new run after a gap
    assert m.to_session(0.0) == pytest.approx(10.0)
    assert m.to_session(1.2) == pytest.approx(11.2)
    assert m.to_session(1.5) == pytest.approx(100.0)  # start of run 2
    assert m.to_session(1.5, end=True) == pytest.approx(11.5)  # end of run 1
    assert m.to_session(2.25) == pytest.approx(100.75)
    assert m.to_session(-0.1) == pytest.approx(9.9)
    assert m.sent_s == pytest.approx(2.5)


def test_time_map_empty_is_identity():
    assert el.TimeMap().to_session(3.0) == 3.0


def _tsmsg(*words, text=None):
    """Timestamped commit with (text, start, end) words in sent-audio seconds."""
    ws = []
    for i, (w, a, b) in enumerate(words):
        if i:
            ws.append({"text": " ", "start": a, "end": a, "type": "spacing"})
        ws.append({"text": w, "start": a, "end": b, "type": "word"})
    return {"message_type": "committed_transcript_with_timestamps", "language_code": "eng",
            "text": text or " ".join(w for w, _, _ in words), "words": ws}


def test_parse_message_maps_times_through_runs():
    m = el.TimeMap()
    m.add(10.0, 32000)
    m.add(100.0, 32000)
    f = parse_message(_tsmsg(("late", 0.8, 0.95), ("again", 1.1, 1.4)), m)
    assert (f.start, f.end) == (pytest.approx(10.8), pytest.approx(100.4))
    f = parse_message(_tsmsg(("one", 0.2, 1.0)), m)  # ends exactly at the run boundary
    assert (f.start, f.end) == (pytest.approx(10.2), pytest.approx(11.0))


async def test_runs_with_gaps_get_session_times():
    async def script(ws, received):
        async for raw in ws:
            m = json.loads(raw)
            received.append(m)
            if m.get("commit"):
                await ws.send(json.dumps(_tsmsg(("first", 0.2, 0.6))))
                await ws.send(json.dumps(_tsmsg(("straddles", 0.9, 1.3))))
                await ws.send(json.dumps(_tsmsg(("second", 1.5, 1.9))))
                await ws.close()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 16000, 10.0)  # sent 0-1 s
        await p.send(b"\x01\x00" * 16000, 300.0)  # sent 1-2 s, after a gated gap
        await p.close()
        got = await asyncio.wait_for(_collect(p), 5)
    assert [(f.text, round(f.start, 3), round(f.end, 3)) for f in got] == [
        ("first", 10.2, 10.6), ("straddles", 10.9, 300.3), ("second", 300.5, 300.9)]
    sent = sum(len(base64.b64decode(m["audio_base_64"])) for m in srv.received)
    assert sent == 2 * 32000  # every byte went out once, the commit rides the last one


class IdleServer:
    """Stands in for ElevenLabs' idle timeout: closes a connection `idle` s after
    the last client message, after answering the audio it got (one final per
    connection, word at 0.1-0.4 s of that connection's audio)."""

    def __init__(self, idle=0.3, partial_text="", farewell=None, refuse_after=None,
                 code=1000, abort=False):
        self.idle = idle
        self.code = code  # close code of the idle close
        self.abort = abort  # drop the TCP connection instead (the client sees 1006)
        self.client_closed: list[int | None] = []  # close code when the client hung up
        self.partial_text = partial_text
        self.farewell = farewell  # message sent just before the idle close
        self.refuse_after = refuse_after  # connections accepted before refusing more
        self.connections = 0
        self.paths: list[str] = []
        self.audio: list[int] = []  # bytes received per connection

    async def handler(self, ws):
        self.connections += 1
        n = self.connections
        self.paths.append(ws.request.path)
        self.audio.append(0)
        answered = False
        while True:
            try:
                raw = await asyncio.wait_for(ws.recv(), self.idle)
            except (TimeoutError, asyncio.TimeoutError):
                if self.farewell is not None:
                    await ws.send(json.dumps(self.farewell))
                if self.abort:
                    ws.transport.abort()
                else:
                    await ws.close(code=self.code)
                return
            except websockets.ConnectionClosed as e:
                self.client_closed.append(e.rcvd.code if e.rcvd else None)
                return
            m = json.loads(raw)
            self.audio[-1] += len(base64.b64decode(m["audio_base_64"]))
            if self.partial_text:
                await ws.send(json.dumps({"message_type": "partial_transcript",
                                          "text": self.partial_text}))
            elif not answered:
                answered = True
                msg = _tsmsg((f"conn{n}", 0.1, 0.4))
                msg["words"][0]["speaker_id"] = "speaker_0"
                await ws.send(json.dumps(msg))
            if m.get("commit"):
                await ws.close()
                return

    async def __aenter__(self):
        async def process_request(connection, request):
            if self.refuse_after is not None and self.connections >= self.refuse_after:
                return connection.respond(503, "busy\n")
            return None

        self.server = await websockets.serve(self.handler, "127.0.0.1", 0,
                                             process_request=process_request)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/v1/speech-to-text/realtime"
        return self

    async def __aexit__(self, *a):
        self.server.close()
        await self.server.wait_closed()


@pytest.fixture
def short_idle(monkeypatch):
    """The server's idle close (code 1000) is seen: the client does not retire first."""
    monkeypatch.setattr(el, "IDLE_CLOSE_S", 0.2)
    monkeypatch.setattr(el, "RETIRE_S", 60.0)


async def test_idle_close_is_normal_and_next_send_reconnects(short_idle):
    async with IdleServer(idle=0.3) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start(["en"])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 5.0)
        await asyncio.sleep(0.8)  # gated: nothing sent; the server hangs up
        assert srv.connections == 1
        await p.send(b"\x01\x00" * 16000, 60.0)  # speech again
        await p.close()
        got = await asyncio.wait_for(collect, 5)
    assert srv.connections == 2
    assert not any(isinstance(g, ProviderError) for g in got), got
    assert [(f.text, round(f.start, 3)) for f in got] == [("conn1", 5.1), ("conn2", 60.1)]
    assert srv.audio[1] == 32000  # the second run went out whole on the new socket
    assert srv.paths[0] == srv.paths[1]  # same session options


async def test_idle_close_with_unfinished_speech_is_network_error(short_idle):
    async with IdleServer(idle=0.3, partial_text="half a sente") as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 16000, 0.0)
        got = await asyncio.wait_for(_collect(p), 5)
        await p.close()
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "network"


async def test_close_after_idle_close_ends_finals_without_reconnecting(short_idle):
    async with IdleServer(idle=0.3) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 0.0)
        await asyncio.sleep(0.8)
        await p.close()
        got = await asyncio.wait_for(collect, 5)
    assert srv.connections == 1
    assert [f.text for f in got] == ["conn1"]


async def test_reconnect_failure_is_raised_by_send(short_idle):
    async with IdleServer(idle=0.3, refuse_after=1) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 0.0)
        await asyncio.sleep(0.8)
        with pytest.raises(ProviderError) as ei:
            await p.send(b"\x01\x00" * 16000, 30.0)
        assert ei.value.kind == "other"  # HTTP 503
        await p.close()
        got = await asyncio.wait_for(collect, 5)
    assert [g.text for g in got if isinstance(g, Final)] == ["conn1"]


async def test_speaker_ids_are_per_connection(short_idle):
    async with IdleServer(idle=0.3) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        p.diarize = True
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 0.0)
        await asyncio.sleep(0.8)
        await p.send(b"\x01\x00" * 16000, 40.0)
        await p.close()
        got = await asyncio.wait_for(collect, 5)
    assert "diarize=true" in srv.paths[1]
    a, b = [f.speaker for f in got]
    assert a == "speaker_0" and b != a and b.startswith("speaker_0")  # a new session's ids


@pytest.mark.parametrize("kw", [
    {"code": 1011},  # server error, or the keepalive ping timing out
    {"code": 1001},
    {"abort": True},  # no close frame: the network dropped (1006)
    {"farewell": {"message_type": "insufficient_audio_activity", "error": "not enough audio"}},
], ids=["1011", "1001", "1006", "insufficient_audio_activity"])
async def test_only_a_clean_1000_close_while_quiet_is_idle(short_idle, kw):
    """Live (2026-12-16) the idle close is a clean 1000 with no message first.
    Anything else after a quiet spell may have swallowed speech: an error, so
    the daemon replays it."""
    async with IdleServer(idle=0.3, **kw) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 16000, 0.0)
        got = await asyncio.wait_for(_collect(p), 5)
        await p.close()
    want = "other" if "farewell" in kw else "network"  # error messages keep 0.2.0's kind
    assert isinstance(got[-1], ProviderError) and got[-1].kind == want, got
    assert srv.connections == 1


@pytest.fixture
def fast_retire(monkeypatch):
    """The client retires a quiet socket at 0.3 s; the server would close at 1 s."""
    monkeypatch.setattr(el, "RETIRE_S", 0.3)
    monkeypatch.setattr(el, "IDLE_CLOSE_S", 0.3)
    monkeypatch.setattr(el, "WATCH_EVERY", 0.02)


async def test_quiet_socket_is_retired_before_the_server_closes_it(fast_retire):
    """Speech that starts between our retire point and the server's close (the
    15.0-15.7 s race live) never goes out on the old socket."""
    async with IdleServer(idle=1.0) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 0.0)
        await asyncio.sleep(0.6)  # past our 0.3 s, before the server's 1.0 s
        assert srv.client_closed == [1000]  # we hung up cleanly
        await p.send(b"\x01\x00" * 16000, 20.0)
        await p.close()
        got = await asyncio.wait_for(collect, 5)
    assert not any(isinstance(g, ProviderError) for g in got), got
    assert srv.connections == 2 and srv.audio == [32000 - 3200, 32000]
    assert [(f.text, round(f.start, 3)) for f in got] == [("conn1", 0.1), ("conn2", 20.1)]


async def test_send_after_quiet_reconnects_even_before_the_watchdog(fast_retire, monkeypatch):
    monkeypatch.setattr(el, "WATCH_EVERY", 60.0)  # only send() notices
    async with IdleServer(idle=1.0) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 0.0)
        await asyncio.sleep(0.5)
        await p.send(b"\x01\x00" * 16000, 20.0)
        await p.close()
        got = await asyncio.wait_for(collect, 5)
    assert not any(isinstance(g, ProviderError) for g in got), got
    assert srv.connections == 2 and srv.audio[1] == 32000


async def test_quiet_socket_with_open_speech_is_not_retired(fast_retire):
    """Uncommitted text at the quiet point: retiring would drop it, so the socket
    stays and its end is an error (the daemon replays that speech)."""
    async with IdleServer(idle=1.0, partial_text="half a sente") as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 16000, 0.0)
        got = await asyncio.wait_for(_collect(p), 5)
        await p.close()
    assert srv.client_closed == []
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "network"


async def test_stop_on_a_quiet_socket_skips_the_commit(fast_retire, monkeypatch):
    monkeypatch.setattr(el, "WATCH_EVERY", 60.0)
    async with IdleServer(idle=1.0) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 0.0)
        await asyncio.sleep(0.5)
        await p.close()
        got = await asyncio.wait_for(collect, 5)
    assert [f.text for f in got] == ["conn1"]
    assert srv.audio == [32000 - 3200]  # the held-back chunk was not sent as a commit


async def test_stop_while_the_server_is_closing_is_not_an_error(short_idle):
    """/listen stop just as the server's idle close lands."""
    async with IdleServer(idle=0.3) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 0.0)
        conn = p._conn
        while conn.ws.close_code is None:  # the close frame has arrived
            await asyncio.sleep(0.005)
        await p.close()
        got = await asyncio.wait_for(collect, 5)
    assert [type(g).__name__ for g in got] == ["Final"]


async def test_word_time_past_the_sent_audio_is_logged_once(caplog):
    async def script(ws, received):
        async for raw in ws:
            if json.loads(raw).get("commit"):
                await ws.send(json.dumps(_tsmsg(("late", 5.0, 5.4))))
                await ws.send(json.dumps(_tsmsg(("later", 6.0, 6.4))))
                await ws.close()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 16000, 0.0)  # 1 s sent
        with caplog.at_level("WARNING", logger="ears.elevenlabs"):
            await p.close()
            got = await asyncio.wait_for(_collect(p), 5)
    assert [f.text for f in got] == ["late", "later"]  # no behaviour change
    warns = [r for r in caplog.records if "past the audio sent" in r.getMessage()]
    assert len(warns) == 1


def test_word_end_just_past_a_run_boundary_stays_in_its_run():
    """A last word cut by the gate can end a few ms into the next run: the line
    must not stretch across the gated gap."""
    m = el.TimeMap()
    m.add(10.0, 32000)
    m.add(300.0, 32000)
    f = parse_message(_tsmsg(("cut", 0.7, 1.05)), m)
    assert (f.start, f.end) == (pytest.approx(10.7), pytest.approx(11.0))
    f = parse_message(_tsmsg(("one", 0.7, 0.9), ("two", 1.4, 1.8)), m)  # real speech in run 2
    assert (f.start, f.end) == (pytest.approx(10.7), pytest.approx(300.8))


class DeafServer:
    """Takes audio and never answers (a dead link where the bytes still go out);
    optionally closes cleanly with 1000 once the client has been quiet `idle` s."""

    def __init__(self, idle=None):
        self.idle = idle

    async def handler(self, ws):
        while True:
            try:
                await asyncio.wait_for(ws.recv(), self.idle)
            except (TimeoutError, asyncio.TimeoutError):
                await ws.close(code=1000)
                return
            except websockets.ConnectionClosed:
                return

    async def __aenter__(self):
        self.server = await websockets.serve(self.handler, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/v1/speech-to-text/realtime"
        return self

    async def __aexit__(self, *a):
        self.server.close()
        await self.server.wait_closed()


async def test_unanswered_audio_is_not_retired_quietly(fast_retire):
    """5 s of audio and not one message back: the service may never have heard it.
    Retiring would lose it; it must be an error so the daemon replays."""
    async with DeafServer() as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 16000 * 5, 0.0)
        got = await asyncio.wait_for(_collect(p), 5)
        assert not p._conn.retired
        await p.close()
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "network"


def test_unanswered_limit_follows_the_gate():
    from ears import vad

    assert el.UNANSWERED_MAX_S == pytest.approx(vad.PREROLL_S + vad.HANGOVER_S + 1.0)


async def test_three_seconds_unanswered_is_tolerated(fast_retire):
    """Under the limit (pre-roll + hangover + 1 s = 3.5 s): a quiet retire."""
    async with DeafServer() as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000 * 3, 0.0)
        await asyncio.sleep(0.6)
        assert p._conn.retired and p._error is None
        await p.close()
        assert await asyncio.wait_for(collect, 5) == []


async def test_four_seconds_unanswered_is_an_error(fast_retire):
    async with DeafServer() as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 16000 * 4, 0.0)
        got = await asyncio.wait_for(_collect(p), 5)
        conn = p._conn
        assert not conn.retired
        await p.close()
        assert conn.closer is not None and conn.closer.done()  # collected, not left behind
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "network"


async def test_wordless_run_after_the_last_answer_retires_quietly(fast_retire):
    """A cough or click opens the gate: 0.5 s pre-roll + 2 s hangover the service
    may never answer. That is a healthy socket."""
    answered = {"n": 0}

    async def script(ws, received):
        try:
            async for raw in ws:
                answered["n"] += 1
                if answered["n"] <= 10:  # answers the first second of audio only
                    await ws.send(json.dumps({"message_type": "partial_transcript", "text": ""}))
        except websockets.ConnectionClosed:
            pass

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 0.0)
        await asyncio.sleep(0.1)
        for k in range(25):  # the wordless run, paced so answers land in order
            await p.send(b"\x01\x00" * 1600, 10.0 + k / 10)
            await asyncio.sleep(0.01)
        assert p._unanswered(p._conn) > 2.0  # more than the old 2 s limit
        await asyncio.sleep(0.6)
        assert p._conn.retired and p._error is None
        await p.close()
        assert await asyncio.wait_for(collect, 5) == []


async def test_send_after_unanswered_audio_raises(fast_retire, monkeypatch):
    monkeypatch.setattr(el, "WATCH_EVERY", 60.0)  # only send() notices
    async with DeafServer() as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 16000 * 5, 0.0)
        await asyncio.sleep(0.5)
        with pytest.raises(ProviderError) as ei:
            await p.send(b"\x01\x00" * 16000, 30.0)
        assert ei.value.kind == "network"
        await p.close()


async def test_clean_close_after_unanswered_audio_is_an_error(short_idle):
    async with DeafServer(idle=0.3) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x01\x00" * 16000 * 5, 0.0)
        got = await asyncio.wait_for(_collect(p), 5)
        await p.close()
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "network"


async def test_answered_audio_still_retires_quietly(fast_retire):
    """Control: the service answered within the last 3.5 s of audio sent."""
    async def script(ws, received):
        try:
            async for raw in ws:
                await ws.send(json.dumps({"message_type": "partial_transcript", "text": ""}))
        except websockets.ConnectionClosed:
            pass

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000 * 5, 0.0)
        await asyncio.sleep(0.6)
        assert p._conn.retired
        await p.close()
        assert await asyncio.wait_for(collect, 5) == []


async def test_error_message_during_a_retire_does_not_end_finals(short_idle):
    """An error already in flight when we hang up a quiet socket changes nothing."""
    async with IdleServer(idle=0.4, farewell={"message_type": "error", "error": "bye"},
                          code=1011) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        collect = asyncio.create_task(_collect(p))
        await p.send(b"\x01\x00" * 16000, 0.0)
        await asyncio.sleep(0.2)
        p._conn.retired = p._conn.idle_closed = True  # we started hanging up
        await asyncio.sleep(0.6)  # the farewell error arrives meanwhile
        await p.send(b"\x01\x00" * 16000, 30.0)
        await p.close()
        got = await asyncio.wait_for(collect, 5)
    assert not any(isinstance(g, ProviderError) for g in got), got
    assert [f.text for f in got] == ["conn1", "conn2"]


async def test_busy_stream_close_is_still_a_failure(short_idle):
    """A socket that ends while audio is flowing is not an idle close."""
    async def script(ws, received):
        await ws.recv()
        await ws.close(code=1000)

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        await p.start([])
        await p.send(b"\x00\x00" * 3200, 0.0)
        got = await asyncio.wait_for(_collect(p), 5)
        await p.close()
    assert len(got) == 1 and isinstance(got[0], ProviderError) and got[0].kind == "network"


# --- names list as key terms (0.4) ---------------------------------------------------------


async def test_keyterms_go_in_the_url_when_set():
    from urllib.parse import parse_qs, urlsplit

    srv, _ = await _run_with_keyterms(["Qin", "Design Lab"])
    q = parse_qs(urlsplit(srv.path).query)
    assert q["keyterms"] == ["Qin", "Design Lab"]
    srv, _ = await _run_with_keyterms([])
    assert "keyterms" not in srv.path


async def test_keyterms_are_capped():
    from urllib.parse import parse_qs, urlsplit

    many = [f"term{i}" for i in range(200)] + ["x" * 300]
    srv, _ = await _run_with_keyterms(many)
    got = parse_qs(urlsplit(srv.path).query)["keyterms"]
    assert len(got) == ElevenLabsLive.KEYTERMS_MAX and all(len(t) <= 50 for t in got)


async def test_refused_keyterms_reconnect_without_them():
    from http import HTTPStatus

    paths = []

    def process_request(connection, request):
        paths.append(request.path)
        if "keyterms" in request.path:
            return connection.respond(HTTPStatus.BAD_REQUEST, "bad keyterms\n")
        return None

    async def handler(ws):
        async for raw in ws:
            if json.loads(raw).get("commit"):
                await ws.send(json.dumps(MSGS["committed_with_timestamps"]))
                await ws.close()

    server = await websockets.serve(handler, "127.0.0.1", 0, process_request=process_request)
    try:
        port = server.sockets[0].getsockname()[1]
        p = ElevenLabsLive(SECRET, url=f"ws://127.0.0.1:{port}/v1/speech-to-text/realtime")
        p.keyterms = ["Qin"]
        await p.start(["en"])
        await p.send(b"\x00\x00" * 1600, 0.0)
        await p.close()
        got = await asyncio.wait_for(_collect(p), 5)
    finally:
        server.close()
        await server.wait_closed()
    assert len(paths) == 2 and "keyterms" in paths[0] and "keyterms" not in paths[1]
    assert got and not isinstance(got[0], ProviderError)


async def _run_with_keyterms(terms):
    async def script(ws, received):
        async for raw in ws:
            if json.loads(raw).get("commit"):
                await ws.send(json.dumps(MSGS["committed_with_timestamps"]))
                await ws.close()

    async with FakeServer(script) as srv:
        p = ElevenLabsLive(SECRET, url=srv.url)
        p.keyterms = list(terms)
        await p.start(["en"])
        await p.send(b"\x00\x00" * 1600, 0.0)
        await p.close()
        got = await asyncio.wait_for(_collect(p), 5)
    return srv, got
