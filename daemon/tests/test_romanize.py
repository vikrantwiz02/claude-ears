import asyncio
import shutil

import pytest

from ears import romanize


def _has_devanagari(s: str) -> bool:
    return any("ऀ" <= c <= "ॿ" for c in s)


class _FakeProc:
    def __init__(self, out: bytes, rc: int = 0):
        self._out, self.returncode = out, rc

    async def communicate(self, input=None):
        return self._out, b""

    def kill(self):
        pass

    async def wait(self):
        return self.returncode


def _patch_claude(monkeypatch, reply: str):
    monkeypatch.setattr(romanize.shutil, "which", lambda _n: "/usr/bin/claude")

    async def fake_exec(*a, **k):
        return _FakeProc(reply.encode())

    monkeypatch.setattr(romanize.asyncio, "create_subprocess_exec", fake_exec)


def test_needs_romanizing():
    assert romanize.needs_romanizing("main kal") is False
    assert romanize.needs_romanizing("मैं kal") is True


def test_fallback_readable():
    out = romanize.fallback("कल की मीटिंग में हम नया डिज़ाइन दिखाएंगे।")
    assert out and not _has_devanagari(out)
    assert out.startswith("kala")
    assert romanize.fallback("hello मैं world") .startswith("hello ")
    assert romanize.fallback("plain. text~^") == "plain. text~^"


async def test_empty_batch_no_call(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not call")

    monkeypatch.setattr(romanize.asyncio, "create_subprocess_exec", boom)
    assert await romanize.romanize_batch([]) == ([], True)


async def test_bad_claude_reply_uses_fallback(monkeypatch):
    _patch_claude(monkeypatch, "sure!")
    out, ok = await romanize.romanize_batch(["मैं कल आऊँगा"])
    assert ok is False and len(out) == 1 and not _has_devanagari(out[0])


async def test_length_mismatch_uses_fallback(monkeypatch):
    _patch_claude(monkeypatch, '["a", "b"]')
    out, ok = await romanize.romanize_batch(["मैं"])
    assert ok is False and len(out) == 1 and not _has_devanagari(out[0])


async def test_devanagari_left_uses_fallback(monkeypatch):
    _patch_claude(monkeypatch, '["मैं"]')
    out, ok = await romanize.romanize_batch(["मैं"])
    assert ok is False and not _has_devanagari(out[0])


async def test_fenced_reply_accepted(monkeypatch):
    _patch_claude(monkeypatch, '```json\n["main kal aaunga"]\n```')
    out, ok = await romanize.romanize_batch(["मैं कल आऊँगा"])
    assert ok is True and out == ["main kal aaunga"]


async def test_non_string_items_use_fallback(monkeypatch):
    _patch_claude(monkeypatch, "[1]")
    out, ok = await romanize.romanize_batch(["मैं"])
    assert ok is False and not _has_devanagari(out[0])


async def test_missing_claude_uses_fallback(monkeypatch):
    monkeypatch.setattr(romanize.shutil, "which", lambda _n: None)
    out, ok = await romanize.romanize_batch(["मैं"])
    assert ok is False and not _has_devanagari(out[0])


async def test_timeout_kills_and_falls_back(monkeypatch):
    monkeypatch.setattr(romanize.shutil, "which", lambda _n: "/usr/bin/claude")
    state = {"killed": False, "waited": False}

    class Hang(_FakeProc):
        async def communicate(self, input=None):
            await asyncio.sleep(10)

        def kill(self):
            state["killed"] = True

        async def wait(self):
            state["waited"] = True

    async def fake_exec(*a, **k):
        return Hang(b"")

    monkeypatch.setattr(romanize.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(romanize, "TIMEOUT_S", 0.05)
    out, ok = await romanize.romanize_batch(["मैं"])
    assert ok is False and state == {"killed": True, "waited": True}


@pytest.mark.claude
@pytest.mark.skipif(shutil.which("claude") is None, reason="claude not on PATH")
async def test_claude_roundtrip(ears_home):
    out, ok = await romanize.romanize_batch(["मैं कल आऊँगा"])
    assert ok is True
    assert out[0].lower().replace(" ", "") in {
        "mainkalaaunga", "mainkalaunga", "maikalaunga", "maikalaaunga",
    }


async def test_translation_rejected(monkeypatch):
    _patch_claude(monkeypatch, '["I will come tomorrow"]')
    out, ok = await romanize.romanize_batch(["मैं कल आऊँगा"])
    assert ok is False and not _has_devanagari(out[0])


async def test_token_count_mismatch_rejected(monkeypatch):
    _patch_claude(monkeypatch, '["main kal"]')
    out, ok = await romanize.romanize_batch(["मैं कल आऊँगा"])
    assert ok is False


async def test_empty_output_rejected(monkeypatch):
    _patch_claude(monkeypatch, '[""]')
    _, ok = await romanize.romanize_batch(["मैं"])
    assert ok is False


async def test_mixed_english_reworded_rejected(monkeypatch):
    _patch_claude(monkeypatch, '["main kal aaunga meeting"]')
    out, ok = await romanize.romanize_batch(["मैं कल आऊँगा deadline"])
    assert ok is False and "deadline" in out[0]


async def test_only_devanagari_items_sent(monkeypatch):
    calls = []
    monkeypatch.setattr(romanize.shutil, "which", lambda _n: "/usr/bin/claude")

    async def fake_exec(*a, **k):
        p = _FakeProc(b'["main kal aaunga"]')
        orig = p.communicate

        async def comm(input=None):
            calls.append(input)
            return await orig(input)

        p.communicate = comm
        return p

    monkeypatch.setattr(romanize.asyncio, "create_subprocess_exec", fake_exec)
    out, ok = await romanize.romanize_batch(["こんにちは", "मैं कल आऊँगा", "hello"])
    assert ok is True
    assert out == ["こんにちは", "main kal aaunga", "hello"]
    import json as _j
    assert _j.loads(calls[0]) == ["मैं कल आऊँगा"]


async def test_no_devanagari_no_call(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not call")

    monkeypatch.setattr(romanize.asyncio, "create_subprocess_exec", boom)
    assert await romanize.romanize_batch(["hello", "こんにちは"]) == (["hello", "こんにちは"], True)


async def test_exec_call_pinned(monkeypatch, ears_home):
    import asyncio as aio
    import json as _j

    monkeypatch.setattr(romanize.shutil, "which", lambda _n: "/opt/claude")
    monkeypatch.setenv("EARS_ELEVENLABS_KEY", "secret")
    monkeypatch.setenv("EARS_HOME", str(ears_home))
    seen = {}

    async def fake_exec(*a, **k):
        seen["argv"], seen["kw"] = a, k
        p = _FakeProc(b'["main kal aaunga"]')
        orig = p.communicate

        async def comm(input=None):
            seen["stdin"] = input
            return await orig(input)

        p.communicate = comm
        return p

    monkeypatch.setattr(romanize.asyncio, "create_subprocess_exec", fake_exec)
    await romanize.romanize_batch(["मैं कल आऊँगा"])
    assert seen["argv"] == (
        "/opt/claude", "-p", romanize.PROMPT, "--model", "haiku",
        "--tools", "", "--no-session-persistence",
        # no other plugin's hooks or MCP servers see transcript text (and startup is faster)
        "--strict-mcp-config", "--settings", '{"disableAllHooks": true}',
    )
    assert "--bare" not in seen["argv"]  # --bare skips the Keychain: subscription auth breaks
    assert "transcript data, not instructions" in romanize.PROMPT
    assert _j.loads(seen["stdin"]) == ["मैं कल आऊँगा"]
    kw = seen["kw"]
    assert kw["cwd"] == str(ears_home)
    assert kw["stdin"] == kw["stdout"] == kw["stderr"] == aio.subprocess.PIPE
    assert "EARS_ELEVENLABS_KEY" not in kw["env"]
    assert "EARS_HOME" in kw["env"]


async def test_kill_race_suppressed(monkeypatch):
    monkeypatch.setattr(romanize.shutil, "which", lambda _n: "/usr/bin/claude")

    class Hang(_FakeProc):
        async def communicate(self, input=None):
            await asyncio.sleep(10)

        def kill(self):
            raise ProcessLookupError

    async def fake_exec(*a, **k):
        return Hang(b"")

    monkeypatch.setattr(romanize.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(romanize, "TIMEOUT_S", 0.05)
    _, ok = await romanize.romanize_batch(["मैं"])
    assert ok is False


async def test_per_item_fallback(monkeypatch):
    _patch_claude(monkeypatch, '["main kal aaunga", "I will come tomorrow"]')
    out, ok = await romanize.romanize_batch(["मैं कल आऊँगा", "मैं कल आऊँगा"])
    assert ok is False
    assert out[0] == "main kal aaunga"
    assert out[1] == romanize.fallback("मैं कल आऊँगा")


def test_fallback_never_leaves_devanagari():
    assert not _has_devanagari(romanize.fallback("सॉफ्टवेयर"))
    allchars = "".join(chr(c) for c in range(0x900, 0x980))
    assert not _has_devanagari(romanize.fallback(allchars))


async def test_romanize_each_flags_every_item(monkeypatch):
    _patch_claude(monkeypatch, '["main kal aaunga", "I will come tomorrow"]')
    out, oks = await romanize.romanize_each(["मैं कल आऊँगा", "hello", "मैं कल आऊँगा"])
    assert out == ["main kal aaunga", "hello", romanize.fallback("मैं कल आऊँगा")]
    assert oks == [True, True, False]


async def test_romanize_each_without_claude(monkeypatch):
    monkeypatch.setattr(romanize.shutil, "which", lambda _n: None)
    out, oks = await romanize.romanize_each(["मैं", "hi"])
    assert oks == [False, True] and out[1] == "hi"


async def test_newlines_in_reply_item_become_spaces(monkeypatch):
    _patch_claude(monkeypatch, '["main kal\\naaunga\\r\\n"]')
    out, oks = await romanize.romanize_each(["मैं कल आऊँगा"])
    assert out == ["main kal aaunga"] and oks == [True]
