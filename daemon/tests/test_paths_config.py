import pytest
from datetime import datetime

from ears import config, paths


def test_home_uses_env(ears_home):
    assert paths.home() == ears_home


def test_home_created_if_missing(tmp_path, monkeypatch):
    target = tmp_path / "new" / "home"
    monkeypatch.setenv("EARS_HOME", str(target))
    assert paths.home() == target and target.is_dir()


def test_session_dir_name_and_collision(ears_home):
    t = datetime(2026, 12, 16, 14, 30)
    assert paths.new_session_dir(t).name == "2026-12-16-1430"
    assert paths.new_session_dir(t).name == "2026-12-16-1430-2"
    assert paths.new_session_dir(t).name == "2026-12-16-1430-3"


def test_venv_python_under_home(ears_home):
    assert paths.venv_python() == ears_home / "venv" / "bin" / "python"


def test_config_defaults_and_roundtrip(ears_home):
    c = config.load()
    assert c.languages == ["en", "hi", "ja"] and c.audio_retention_days == 7
    assert c.providers == ["elevenlabs", "whisper_local"]
    assert c.whisper_model == "large-v3-turbo" and c.consent_ack is False
    c.local_only_default = True
    config.save(c)
    assert config.load().local_only_default is True


def test_config_ignores_unknown_keys(ears_home):
    (ears_home / "config.toml").write_text('bogus = 1\nlanguages = ["en"]\n')
    assert config.load().languages == ["en"]


def test_models_dir_default_and_env(ears_home, monkeypatch, tmp_path):
    monkeypatch.delenv("EARS_MODELS_DIR", raising=False)
    assert paths.models_dir() == ears_home / "models"
    monkeypatch.setenv("EARS_MODELS_DIR", str(tmp_path / "m"))
    assert paths.models_dir() == tmp_path / "m"


def test_vad_model_uses_models_dir(ears_home, monkeypatch, tmp_path):
    from ears import vad
    d = tmp_path / "m"
    d.mkdir()
    (d / "silero_vad.onnx").write_bytes(b"x")
    monkeypatch.setenv("EARS_MODELS_DIR", str(d))
    assert vad.ensure_model() == d / "silero_vad.onnx"


def test_config_corrupt_toml_falls_back(ears_home):
    (ears_home / "config.toml").write_text("this is [not toml")
    c = config.load()
    assert c == config.Config()
    assert config.last_warning() and "config.toml" in config.last_warning()


def test_config_wrong_types_fall_back_per_field(ears_home):
    (ears_home / "config.toml").write_text(
        'languages = "en"\naudio_retention_days = "seven"\nconsent_ack = true\n'
        'local_only_default = 3\ntrial_minutes = {a = "x", b = 5}\n')
    c = config.load()
    assert c.languages == ["en", "hi", "ja"]
    assert c.audio_retention_days == 7
    assert c.consent_ack is True
    assert c.local_only_default is False
    assert c.trial_minutes == {"b": 5.0}
    assert config.last_warning()


def test_config_clean_load_has_no_warning(ears_home):
    config.load()
    assert config.last_warning() is None


def test_config_save_is_atomic(ears_home, monkeypatch):
    c = config.Config(consent_ack=True)
    config.save(c)
    first = (ears_home / "config.toml").read_text()
    import os as _os

    def boom(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(_os, "replace", boom)
    with pytest.raises(OSError):
        config.save(config.Config(consent_ack=False))
    assert (ears_home / "config.toml").read_text() == first
    assert [p.name for p in ears_home.iterdir() if p.name.endswith(".tmp")] == []


@pytest.mark.parametrize("days", [0, -3])
def test_config_retention_below_one_rejected(ears_home, days):
    (ears_home / "config.toml").write_text(f"audio_retention_days = {days}\n")
    assert config.load().audio_retention_days == 7
    assert config.last_warning()


@pytest.mark.parametrize("model", ["../../etc/passwd", "a/b", "x..y/z", "has space", "..", "a;rm"])
def test_config_whisper_model_must_be_safe(ears_home, model):
    (ears_home / "config.toml").write_text(f'whisper_model = "{model}"\n')
    assert config.load().whisper_model == "large-v3-turbo"
    assert config.last_warning()


def test_config_whisper_model_ok_names(ears_home):
    (ears_home / "config.toml").write_text('whisper_model = "large-v3.q5_0"\n')
    assert config.load().whisper_model == "large-v3.q5_0"
    assert config.last_warning() is None


def test_config_cloud_speech_only_default_on(ears_home):
    assert config.load().cloud_speech_only is True


def test_config_cloud_speech_only_off(ears_home):
    (ears_home / "config.toml").write_text("cloud_speech_only = false\n")
    assert config.load().cloud_speech_only is False
    assert config.last_warning() is None


@pytest.mark.parametrize("v", ['"no"', "0", "1"])
def test_config_cloud_speech_only_must_be_bool(ears_home, v):
    (ears_home / "config.toml").write_text(f"cloud_speech_only = {v}\n")
    assert config.load().cloud_speech_only is True
    assert "cloud_speech_only" in config.last_warning()


def test_app_settings_defaults_and_validation(ears_home):
    from ears import config

    c = config.Config()
    assert (c.answer_length, c.answer_language, c.effort) == ("short", "same", "balanced")
    assert (c.project_folder, c.past_meetings, c.brief_github) == ("", True, True)
    assert (c.hide_from_sharing, c.mic_local) == (True, False)
    (ears_home / "config.toml").write_text(
        'answer_length = "long"\nanswer_language = "fr"\neffort = "max"\nmic_local = "yes"\n'
        'project_folder = 3\nhide_from_sharing = false\nanswer_language = "ja"\n'.replace(
            'answer_language = "ja"\n', ""))
    c = config.load()
    assert (c.answer_length, c.answer_language, c.effort, c.mic_local) == (
        "short", "same", "balanced", False)
    assert c.hide_from_sharing is False and c.project_folder == ""
    for name in ("answer_length", "answer_language", "effort", "mic_local", "project_folder"):
        assert name in config.last_warning()
