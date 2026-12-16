"""Free local engine: whisper.cpp `whisper-server` behind the LiveProvider API."""

import asyncio
import io
import shutil
import socket
import subprocess
import wave
from collections.abc import AsyncIterator
from pathlib import Path

import httpx

from ears.providers.base import Final, ProviderError
from ears.vad import Segmenter

SERVER_BINARY = "whisper-server"
HOMEBREW_PATHS = ("/opt/homebrew/bin/whisper-server", "/usr/local/bin/whisper-server")
STARTUP_TIMEOUT_S = 60.0

# whisper's verbose_json names the language in English; we store ISO codes.
_LANG_CODES = {
    "english": "en", "chinese": "zh", "german": "de", "spanish": "es", "russian": "ru",
    "korean": "ko", "french": "fr", "japanese": "ja", "portuguese": "pt", "turkish": "tr",
    "polish": "pl", "catalan": "ca", "dutch": "nl", "arabic": "ar", "swedish": "sv",
    "italian": "it", "indonesian": "id", "hindi": "hi", "finnish": "fi", "vietnamese": "vi",
    "hebrew": "he", "ukrainian": "uk", "greek": "el", "malay": "ms", "czech": "cs",
    "romanian": "ro", "danish": "da", "hungarian": "hu", "tamil": "ta", "norwegian": "no",
    "thai": "th", "urdu": "ur", "croatian": "hr", "bulgarian": "bg", "lithuanian": "lt",
    "latin": "la", "maori": "mi", "malayalam": "ml", "welsh": "cy", "slovak": "sk",
    "telugu": "te", "persian": "fa", "latvian": "lv", "bengali": "bn", "serbian": "sr",
    "azerbaijani": "az", "slovenian": "sl", "kannada": "kn", "estonian": "et",
    "macedonian": "mk", "breton": "br", "basque": "eu", "icelandic": "is", "armenian": "hy",
    "nepali": "ne", "mongolian": "mn", "bosnian": "bs", "kazakh": "kk", "albanian": "sq",
    "swahili": "sw", "galician": "gl", "marathi": "mr", "punjabi": "pa", "sinhala": "si",
    "khmer": "km", "shona": "sn", "yoruba": "yo", "somali": "so", "afrikaans": "af",
    "occitan": "oc", "georgian": "ka", "belarusian": "be", "tajik": "tg", "sindhi": "sd",
    "gujarati": "gu", "amharic": "am", "yiddish": "yi", "lao": "lo", "uzbek": "uz",
    "faroese": "fo", "pashto": "ps", "turkmen": "tk", "nynorsk": "nn", "maltese": "mt",
    "sanskrit": "sa", "luxembourgish": "lb", "burmese": "my", "tibetan": "bo",
    "tagalog": "tl", "malagasy": "mg", "assamese": "as", "tatar": "tt", "hawaiian": "haw",
    "lingala": "ln", "hausa": "ha", "bashkir": "ba", "javanese": "jw", "sundanese": "su",
    "cantonese": "yue",
}


def find_binary() -> str | None:
    found = shutil.which(SERVER_BINARY)
    if found:
        return found
    for p in HOMEBREW_PATHS:
        if Path(p).exists():
            return p
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    return buf.getvalue()


class WhisperServer:
    def __init__(
        self, model_path: Path, transport: httpx.AsyncBaseTransport | None = None,
        log_path: Path | None = None,
    ):
        self.model_path = Path(model_path)
        # whisper-server's own output (model load errors...); default: the data home
        self.log_path = Path(log_path) if log_path else None
        self._transport = transport  # tests inject a mock for /inference
        self._proc: subprocess.Popen | None = None
        self._port: int | None = None
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()

    async def ensure_running(self) -> int:
        async with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._port:
                return self._port
            self._stop_process()
            binary = find_binary()
            if binary is None:
                raise ProviderError("whisper-server not found (brew install whisper-cpp)")
            if not self.model_path.exists():
                raise ProviderError(f"whisper model missing: {self.model_path}")
            port = _free_port()
            log = self._open_log()
            try:
                self._proc = subprocess.Popen(
                    [
                        binary,
                        "--model", str(self.model_path),
                        "--host", "127.0.0.1",
                        "--port", str(port),
                        "--language", "auto",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                )
            finally:
                if log is not subprocess.DEVNULL:
                    log.close()  # the child keeps its own copy
            self._port = port
            try:
                await self._wait_ready(port)
            except BaseException:
                self._stop_process()
                raise
            return port

    def _log_file(self) -> Path:
        if self.log_path is not None:
            return self.log_path
        from ears import paths

        return paths.home() / "whisper-server.log"

    def _open_log(self):
        try:
            return open(self._log_file(), "ab")
        except OSError:
            return subprocess.DEVNULL

    def _log_tail(self, lines: int = 5, chars: int = 600) -> str:
        try:
            with open(self._log_file(), "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 8192))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            return ""
        tail = " | ".join(l.strip() for l in text.strip().splitlines()[-lines:] if l.strip())
        return tail[-chars:]

    async def _wait_ready(self, port: int) -> None:
        deadline = asyncio.get_running_loop().time() + STARTUP_TIMEOUT_S
        # trust_env=False: never route local audio/health checks through a proxy
        async with httpx.AsyncClient(trust_env=False) as c:
            while True:
                if self._proc is None or self._proc.poll() is not None:
                    tail = self._log_tail()
                    raise ProviderError(
                        "whisper-server exited during startup"
                        + (f": {tail} (log: {self._log_file()})" if tail else ""))
                try:
                    await c.get(f"http://127.0.0.1:{port}/", timeout=2)
                    return
                except httpx.HTTPError:
                    pass
                if asyncio.get_running_loop().time() > deadline:
                    raise ProviderError("whisper-server did not start in time")
                await asyncio.sleep(0.25)

    def _stop_process(self) -> None:
        proc, self._proc, self._port = self._proc, None, None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        else:
            proc.wait()

    async def _post(self, wav: bytes, language: str) -> dict:
        port = await self.ensure_running()
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=120, trust_env=False, transport=self._transport
            )
        try:
            r = await self._client.post(
                f"http://127.0.0.1:{port}/inference",
                files={"file": ("audio.wav", wav, "audio/wav")},
                data={
                    "response_format": "verbose_json",
                    "language": language,
                    "temperature": "0.0",
                },
            )
            r.raise_for_status()
            data = r.json()
        except httpx.HTTPError as e:
            raise ProviderError(f"whisper-server request failed: {e}", kind="other") from e
        except ValueError as e:  # includes JSONDecodeError
            raise ProviderError(f"whisper-server returned non-JSON: {e}") from e
        if not isinstance(data, dict):
            raise ProviderError("whisper-server returned an unexpected body")
        if data.get("error"):
            raise ProviderError(f"whisper-server error: {data['error']}")
        return data

    async def transcribe(self, pcm: bytes, lang_hints: list[str]) -> tuple[str, str]:
        """Return (text, ISO language code) for mono 16 kHz Int16 PCM."""
        wav = _wav(pcm)
        data = await self._post(wav, "auto")
        lang = _LANG_CODES.get(
            str(data.get("detected_language") or data.get("language") or "").lower(), "und"
        )
        # Auto-detect often calls spoken Hindi "Urdu" and returns Perso-Arabic
        # script. If the caller expects Hindi, redo it with Hindi forced.
        if lang == "ur" and "hi" in lang_hints and "ur" not in lang_hints:
            data = await self._post(wav, "hi")
            lang = "hi"
        text = " ".join(str(data.get("text", "")).split())
        return text, lang

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        self._stop_process()


class LocalLive:
    """LiveProvider: VAD-cut segments transcribed by a local whisper-server."""

    name = "whisper_local"

    def __init__(
        self,
        model_path: Path | None = None,
        server: WhisperServer | None = None,
        owns_server: bool = True,
    ):
        """owns_server=False: close() leaves a shared server running; its owner
        stops it (the daemon's caller shares one server across instances)."""
        if server is None:
            if model_path is None:
                raise ValueError("model_path or server required")
            server = WhisperServer(model_path)
        self._server = server
        self._owns_server = owns_server
        self._segmenter: Segmenter | None = None
        self._hints: list[str] = []
        self._jobs: asyncio.Queue = asyncio.Queue()
        self._out: asyncio.Queue = asyncio.Queue()
        self._worker: asyncio.Task | None = None

    async def start(self, lang_hints: list[str]) -> None:
        self._hints = list(lang_hints)
        self._segmenter = Segmenter()
        await self._server.ensure_running()
        self._worker = asyncio.create_task(self._run())

    async def _run(self) -> None:
        try:
            await self._loop()
        finally:
            await self._out.put(None)  # finals() must always terminate

    async def _loop(self) -> None:
        while True:
            job = await self._jobs.get()
            if job is None:
                break
            start, end, audio = job
            try:
                text, lang = await self._server.transcribe(audio, self._hints)
            except Exception as e:
                err = e if isinstance(e, ProviderError) else ProviderError(
                    f"local whisper failed: {e!r}"
                )
                err.start, err.end = start, end
                await self._out.put(err)
                continue
            if text:
                await self._out.put(Final(text=text, start=start, end=end, lang=lang))

    async def send(self, pcm: bytes, t: float) -> None:
        assert self._segmenter is not None, "start() first"
        for seg in self._segmenter.feed(pcm, t):
            await self._jobs.put(seg)

    async def finals(self) -> AsyncIterator[Final]:
        while True:
            item = await self._out.get()
            if item is None:
                return
            if isinstance(item, ProviderError):
                raise item
            yield item

    async def close(self) -> None:
        if self._segmenter is not None:
            for seg in self._segmenter.flush():
                await self._jobs.put(seg)
        if self._worker is not None:
            await self._jobs.put(None)
            await self._worker
            self._worker = None
        if self._owns_server:
            await self._server.close()
