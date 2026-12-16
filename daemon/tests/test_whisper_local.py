import os
import re
import shutil
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from ears import paths, vad
from ears.providers import whisper_local
from ears.providers.base import Final, LiveProvider, ProviderError

FIXTURES = Path(__file__).parent / "fixtures"
MODEL_NAME = "ggml-large-v3-turbo-q5_0.bin"


def _models_dir() -> Path:
    env = os.environ.get("EARS_MODELS_DIR")
    return Path(env) if env else Path.home() / ".claude-ears" / "models"


def _words(s: str) -> list[str]:
    return re.sub(r"[^\w\s]", "", s.lower()).split()


def _pcm(name: str) -> bytes:
    data, sr = sf.read(FIXTURES / name, dtype="int16")
    assert sr == 16000
    return data.tobytes()


def test_base_types():
    f = Final(text="x", start=0.0, end=1.0, lang="en", speaker=None, confidence=None)
    assert f.text == "x"
    e = ProviderError("boom", kind="quota")
    assert e.kind == "quota" and isinstance(e, Exception)
    assert ProviderError("x").kind == "other"
    assert LiveProvider is not None


@pytest.fixture
async def live(silero_model):
    if shutil.which("whisper-server") is None:
        pytest.skip("whisper-server not installed")
    model = _models_dir() / MODEL_NAME
    if not model.exists():
        pytest.skip(f"model missing: {model}")
    server = whisper_local.WhisperServer(model)
    yield server
    await server.close()


@pytest.mark.whisper
async def test_server_restarts_if_died(live):
    port = await live.ensure_running()
    live._proc.kill()
    live._proc.wait()
    port2 = await live.ensure_running()
    text, lang = await live.transcribe(_pcm("en.wav"), ["en"])
    assert text and port2 > 0


@pytest.mark.whisper
async def test_local_live_transcribes_fixtures(live):
    # English text, at most 1 word wrong
    text, lang = await live.transcribe(_pcm("en.wav"), ["en", "hi", "ja"])
    expected = _words((FIXTURES / "en.txt").read_text())
    got = _words(text)
    import difflib

    sm = difflib.SequenceMatcher(a=expected, b=got)
    wrong = max(len(expected), len(got)) - sum(b.size for b in sm.get_matching_blocks())
    assert lang == "en"
    assert wrong <= 1, (expected, got)

    text, lang = await live.transcribe(_pcm("ja.wav"), ["ja"])
    assert lang == "ja", (text, lang)
    assert text.strip()

    text, lang = await live.transcribe(_pcm("hi.wav"), ["hi"])
    print("HI:", repr(text), lang)
    assert text.strip()


@pytest.mark.whisper
async def test_local_live_provider_end_to_end(live):
    provider = whisper_local.LocalLive(server=live)
    assert provider.name == "whisper_local"
    await provider.start(["en"])
    pcm = _pcm("en.wav") + np.zeros(16000 * 2, "<i2").tobytes()
    for i in range(0, len(pcm), 3200):
        await provider.send(pcm[i : i + 3200], 50.0 + i / 2 / 16000)
    await provider.close()
    finals = [f async for f in provider.finals()]
    assert finals
    assert finals[0].start >= 49.8
    assert finals[0].lang == "en"
    assert "release" in finals[0].text.lower()


# --- failure surfacing (no real whisper-server needed) ---------------------

import asyncio  # noqa: E402

import httpx  # noqa: E402


def _fake_live(handler, silero_model):
    server = whisper_local.WhisperServer(
        Path("unused"), transport=httpx.MockTransport(handler)
    )

    async def fake_running():
        return 1

    server.ensure_running = fake_running  # skip spawning a process
    return whisper_local.LocalLive(server=server)


async def _run_speech(provider):
    provider._segmenter = vad.Segmenter()
    provider._worker = asyncio.create_task(provider._run())
    pcm = _pcm("en.wav") + np.zeros(16000 * 2, "<i2").tobytes()
    for i in range(0, len(pcm), 3200):
        await provider.send(pcm[i : i + 3200], 50.0 + i / 2 / 16000)
    await provider.close()

    async def drain():
        return [f async for f in provider.finals()]

    return drain


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"error": "failed to process audio"}),
        httpx.Response(200, content=b"<html>not json</html>"),
        httpx.Response(200, content=b"[1, 2]"),
    ],
)
async def test_bad_server_reply_is_a_provider_error_with_span(silero_model, response):
    provider = _fake_live(lambda request: response, silero_model)
    drain = await _run_speech(provider)
    with pytest.raises(ProviderError) as ei:
        await asyncio.wait_for(drain(), timeout=10)
    assert ei.value.start is not None and ei.value.end is not None
    assert 49.8 <= ei.value.start < ei.value.end <= 54.5


async def test_unexpected_exception_does_not_hang_finals(silero_model):
    def boom(request):
        raise RuntimeError("kaboom")

    provider = _fake_live(boom, silero_model)
    drain = await _run_speech(provider)
    with pytest.raises(ProviderError) as ei:
        await asyncio.wait_for(drain(), timeout=10)
    assert ei.value.start is not None


async def test_clients_ignore_proxy_env(silero_model, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(200, json={"text": "hi", "detected_language": "english"})

    server = whisper_local.WhisperServer(Path("unused"))

    async def fake_running():
        return 1

    server.ensure_running = fake_running
    text, lang = None, None
    # Real client against a dead-proxy env: building it must not pick up proxies.
    server._client = None
    client_kwargs = {}
    orig = httpx.AsyncClient

    class Spy(orig):
        def __init__(self, *a, **kw):
            client_kwargs.update(kw)
            super().__init__(*a, **{**kw, "transport": httpx.MockTransport(handler)})

    monkeypatch.setattr(whisper_local.httpx, "AsyncClient", Spy)
    text, lang = await server.transcribe(b"\0\0" * 1600, ["en"])
    await server.close()
    assert client_kwargs.get("trust_env") is False
    assert (text, lang) == ("hi", "en")


class _CountingServer:
    def __init__(self):
        self.closed = 0

    async def ensure_running(self):
        return 1

    async def close(self):
        self.closed += 1


async def test_close_stops_server_only_if_owned():
    shared = _CountingServer()
    await whisper_local.LocalLive(server=shared, owns_server=False).close()
    assert shared.closed == 0
    owned = _CountingServer()
    await whisper_local.LocalLive(server=owned).close()
    assert owned.closed == 1


def _fake_server_binary(tmp_path, monkeypatch, body):
    exe = tmp_path / "whisper-server"
    exe.write_text("#!/bin/sh\n" + body)
    exe.chmod(0o755)
    monkeypatch.setattr(whisper_local, "find_binary", lambda: str(exe))
    model = tmp_path / "model.bin"
    model.write_bytes(b"x")
    return model


async def test_server_stderr_goes_to_log_and_startup_error_shows_tail(
        ears_home, tmp_path, monkeypatch):
    model = _fake_server_binary(
        tmp_path, monkeypatch,
        'echo "whisper_init: loading model" >&2\n'
        'echo "error: failed to load model bad magic" >&2\nexit 1\n')
    log = tmp_path / "sess" / "whisper-server.log"
    log.parent.mkdir()
    srv = whisper_local.WhisperServer(model, log_path=log)
    with pytest.raises(ProviderError) as e:
        await srv.ensure_running()
    assert "exited during startup" in str(e.value)
    assert "failed to load model bad magic" in str(e.value)
    assert "failed to load model bad magic" in log.read_text()


async def test_server_log_defaults_to_data_home(ears_home, tmp_path, monkeypatch):
    model = _fake_server_binary(tmp_path, monkeypatch, 'echo "boom" >&2\nexit 1\n')
    srv = whisper_local.WhisperServer(model)
    with pytest.raises(ProviderError):
        await srv.ensure_running()
    assert "boom" in (ears_home / "whisper-server.log").read_text()
