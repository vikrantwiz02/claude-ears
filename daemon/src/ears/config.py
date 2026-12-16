"""config.toml load/save. load() never raises: bad input falls back to defaults."""

import os
import re
import tomllib
import uuid
from dataclasses import asdict, dataclass, field, fields

import tomli_w

from . import paths


@dataclass
class Config:
    languages: list[str] = field(default_factory=lambda: ["en", "hi", "ja"])
    providers: list[str] = field(default_factory=lambda: ["elevenlabs", "whisper_local"])
    local_only_default: bool = False
    audio_retention_days: int = 7
    consent_ack: bool = False
    whisper_model: str = "large-v3-turbo"
    trial_minutes: dict[str, float] = field(default_factory=dict)
    live_answers: str = "questions"  # "questions" | "trigger" (wake word only) | "off"
    wake_words: list[str] = field(default_factory=lambda: ["claude", "क्लॉड", "クロード"])
    past_chats: bool = True  # the meeting window may search earlier Claude Code chats
    past_chats_days: int = 90  # only chats touched in this many days are indexed
    past_chats_exclude: list[str] = field(default_factory=list)  # project paths left out
    cloud_speech_only: bool = True  # send a cloud engine only audio with speech in it
    names: list[str] = field(default_factory=list)  # names and terms to spell right
    # set from the ears app
    answer_length: str = "short"  # "short" | "detailed"
    answer_language: str = "same"  # "same" (as the question) | "en" | "ja" | "hi"
    effort: str = "balanced"  # "fastest" | "balanced" | "deepest"
    project_folder: str = ""  # for the pre-meeting brief ("" = the meeting window's folder)
    past_meetings: bool = True  # earlier ears summaries may feed the brief
    brief_github: bool = True  # the brief may list GitHub issues and PRs (read-only)
    hide_from_sharing: bool = True  # the app's panel is left out of screen sharing
    mic_local: bool = False  # the mic is transcribed on this Mac, meeting audio in the cloud


LIVE_ANSWERS = ("questions", "trigger", "off")
CHOICES = {"answer_length": ("short", "detailed"), "answer_language": ("same", "en", "ja", "hi"),
           "effort": ("fastest", "balanced", "deepest")}

_warning: str | None = None


def last_warning() -> str | None:
    """One-line problem found by the most recent load(), or None."""
    return _warning


def _path():
    return paths.home() / "config.toml"


def _str_list(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _ok(name: str, v) -> bool:
    if name in ("languages", "providers", "wake_words", "past_chats_exclude", "names"):
        return _str_list(v)
    if name in ("local_only_default", "consent_ack", "past_chats", "cloud_speech_only",
                "past_meetings", "brief_github", "hide_from_sharing", "mic_local"):
        return isinstance(v, bool)
    if name in ("audio_retention_days", "past_chats_days"):  # <= 0 would delete all past audio
        return isinstance(v, int) and not isinstance(v, bool) and v >= 1
    if name == "whisper_model":  # becomes a file name under the models dir
        return isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9._-]+", v) is not None and ".." not in v
    if name == "live_answers":
        return v in LIVE_ANSWERS
    if name in CHOICES:
        return v in CHOICES[name]
    if name == "project_folder":
        return isinstance(v, str) and len(v) <= 1024 and "\n" not in v
    return isinstance(v, dict)


def load() -> Config:
    global _warning
    _warning = None
    p = _path()
    if not p.exists():
        return Config()
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        _warning = f"config.toml is unreadable ({type(e).__name__}); using defaults."
        return Config()
    good, bad = {}, []
    for f in fields(Config):
        if f.name not in data:
            continue
        v = data[f.name]
        if not _ok(f.name, v):
            bad.append(f.name)
        elif f.name == "trial_minutes":
            keep = {k: float(x) for k, x in v.items() if _num(x)}
            if len(keep) != len(v):
                bad.append(f.name)
            good[f.name] = keep
        else:
            good[f.name] = v
    if bad:
        _warning = f"config.toml has invalid values ({', '.join(bad)}); using defaults for them."
    return Config(**good)


def save(cfg: Config) -> None:
    path = _path()
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(tomli_w.dumps(asdict(cfg)), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
