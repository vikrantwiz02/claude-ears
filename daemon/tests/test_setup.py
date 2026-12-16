import json
from pathlib import Path

import pytest

from ears import config, setup


def make_env(root, **over):
    calls = []

    def run(cmd):
        calls.append(cmd)
        if cmd[0] == "/usr/sbin/sysctl":
            return 0, "1\n"
        if "--probe" in cmd:
            return 0, '{"mic":"granted","screen":"granted"}\n'
        return 0, ""

    kw = dict(
        run=run, mac_version=lambda: "14.5", machine=lambda: "arm64",
        system=lambda: "Darwin", term_program=lambda: None,
        which=lambda n: "/usr/bin/" + n, whisper_binary=lambda: "/opt/homebrew/bin/whisper-server",
        download=lambda url, dest, **kw: pytest.fail("no downloads in tests"),
        ensure_vad=lambda: pytest.fail("no downloads in tests"),
        get_key=lambda p: "KEY", root=lambda: root,
    )
    kw.update(over)
    env = setup.Env(**kw)
    env.calls = calls
    return env


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "plugin"
    (r / ".claude-plugin").mkdir(parents=True)
    (r / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "9.9.9"}))
    return r


@pytest.fixture
def ready(ears_home, root, monkeypatch):
    monkeypatch.delenv("EARS_MODELS_DIR", raising=False)
    (ears_home / "bin").mkdir()
    cap = ears_home / "bin" / "ears-capture"
    cap.write_text("#!/bin/sh\n")
    cap.chmod(0o755)
    (ears_home / "bin" / "ears-capture.version").write_text("9.9.9")
    m = ears_home / "models"
    m.mkdir()
    (m / "ggml-large-v3-turbo-q5_0.bin").write_bytes(b"x")
    (m / "silero_vad.onnx").write_bytes(b"x")
    return ears_home


def test_setup_reports_old_macos_with_fix(ears_home, root):
    env = make_env(root, mac_version=lambda: "13.2")
    res = setup.checks(env, install=True)
    assert len(res) == 1 and not res[0].ok
    line = res[0].line()
    assert line.startswith("✗") and "macOS 14" in line and "Update macOS" in line
    assert env.calls == []  # nothing ran after the failed gate


def test_setup_rejects_intel(ears_home, root):
    env = make_env(root, machine=lambda: "x86_64",
                   run=lambda cmd: (1, "unknown oid") if cmd[0] == "/usr/sbin/sysctl" else (0, "1"))
    res = setup.checks(env)
    assert not res[0].ok and "Apple Silicon" in res[0].message


def test_setup_accepts_apple_silicon_under_rosetta(ears_home, root):
    env = make_env(root, machine=lambda: "x86_64")  # sysctl says arm64 hardware
    assert setup.check_macos(env).ok
    assert ["/usr/sbin/sysctl", "-n", "hw.optional.arm64"] in env.calls


def test_setup_falls_back_to_machine_without_sysctl(ears_home, root):
    env = make_env(root, machine=lambda: "arm64", run=lambda cmd: (127, ""))
    assert setup.check_macos(env).ok


def probe(mic="granted", screen="granted", rc=0, noise=""):
    """The real binary: always exit 0, JSON on stdout (stderr lines may come first)."""
    out = noise + json.dumps({"mic": mic, "screen": screen}) + "\n"

    def run(cmd):
        if "--probe" in cmd:
            return rc, out
        if cmd[0] == "/usr/sbin/sysctl":
            return 0, "1\n"
        return 0, ""
    return run


@pytest.mark.parametrize("term,name", [("vscode", "Visual Studio Code"),
                                       ("iTerm.app", "iTerm"),
                                       ("Apple_Terminal", "Terminal"),
                                       ("weird", "weird")])
def test_setup_fix_names_terminal_app(ready, root, term, name):
    env = make_env(root, term_program=lambda: term, run=probe(screen="denied"))
    last = setup.checks(env, install=True)[-1]
    assert not last.ok and name in last.message and "Screen" in last.message


def test_probe_mic_denied_names_microphone(ready, root):
    last = setup.checks(make_env(root, run=probe(mic="denied")))[-1]
    assert not last.ok and "Microphone" in last.message and "Screen" not in last.message


def test_probe_both_denied_names_both(ready, root):
    last = setup.checks(make_env(root, run=probe(mic="denied", screen="denied")))[-1]
    assert not last.ok and "Microphone" in last.message and "Screen" in last.message


def test_probe_mic_undetermined_says_answer_prompt(ready, root):
    last = setup.checks(make_env(root, run=probe(mic="undetermined")))[-1]
    assert not last.ok
    assert "answer the macOS prompt, then run /listen setup again" in last.message


def test_probe_json_after_stderr_noise(ready, root):
    run = probe(noise="ears-capture: something on stderr\n")
    last = setup.checks(make_env(root, run=run))[-1]
    assert last.ok and last.message == "Microphone and Screen Recording allowed"


@pytest.mark.parametrize("out", ["", "not json\n", '{"mic": "granted"}\n', "[1, 2]\n"])
def test_probe_without_usable_json_is_not_ok(ready, root, out):
    env = make_env(root, run=lambda cmd: (0, out) if "--probe" in cmd else (0, "1"))
    last = setup.checks(env)[-1]
    assert not last.ok and "could not check permissions" in last.message


def test_probe_nonzero_exit_keeps_exit_code_fix(ready, root):
    env = make_env(root, run=lambda cmd: (4, "") if "--probe" in cmd else (0, "1"))
    assert "not supported" in setup.checks(env)[-1].message


def test_all_ok_in_order(ready, root):
    res = setup.checks(make_env(root))
    assert [c.name for c in res] == ["macOS", "Command Line Tools", "ears-capture", "whisper-cpp",
                                     "Whisper model", "Silero VAD model", "Speech service",
                                     "Permissions"]
    assert all(c.ok for c in res)


def test_quick_check_does_not_install(ears_home, root):
    env = make_env(root, whisper_binary=lambda: None)
    res = setup.checks(env, install=False, permissions=False)
    bad = [c.name for c in res if not c.ok]
    assert bad == ["ears-capture", "whisper-cpp", "Whisper model", "Silero VAD model"]
    assert not any(c[0] in ("brew", "bash") for c in env.calls)


def test_install_builds_brews_downloads(ears_home, root, monkeypatch):
    monkeypatch.delenv("EARS_MODELS_DIR", raising=False)
    state = {"whisper": None}
    downloaded = []

    def run(cmd):
        env.calls.append(cmd)
        if cmd[0] == "bash":
            Path(cmd[-1]).parent.mkdir(parents=True, exist_ok=True)
            Path(cmd[-1]).write_text("bin")
            return 0, ""
        if cmd[0] == "brew":
            state["whisper"] = "/opt/homebrew/bin/whisper-server"
        if "--probe" in cmd:
            return 0, '{"mic":"granted","screen":"granted"}'
        return 0, "1"

    def download(url, dest, **kw):
        downloaded.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"m")

    def vad():
        p = ears_home / "models" / "silero_vad.onnx"
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(b"v")
        return p

    env = make_env(root, run=run, whisper_binary=lambda: state["whisper"],
                   download=download, ensure_vad=vad)
    res = setup.checks(env, install=True)
    assert all(c.ok for c in res), [c.line() for c in res]
    assert ["brew", "install", "whisper-cpp"] in env.calls
    assert downloaded == [setup.MODEL_BASE_URL + "ggml-large-v3-turbo-q5_0.bin"]
    assert (ears_home / "bin" / "ears-capture.version").read_text() == "9.9.9"


def test_build_failure_saves_log(ready, root):
    (ready / "bin" / "ears-capture").unlink()
    env = make_env(root, run=lambda cmd: (1, "swiftc exploded") if cmd[0] == "bash" else (0, "1"))
    c = [c for c in setup.checks(env, install=True) if c.name == "ears-capture"][0]
    assert not c.ok and str(ready / "build.log") in c.message
    assert "swiftc exploded" in (ready / "build.log").read_text()


def test_rebuild_when_plugin_version_changes(ready, root):
    (ready / "bin" / "ears-capture.version").write_text("0.0.1")
    env = make_env(root)
    c = [c for c in setup.checks(env, install=False) if c.name == "ears-capture"][0]
    assert not c.ok


def test_key_or_local(ready, root):
    env = make_env(root, get_key=lambda p: None)
    c = [c for c in setup.checks(env) if c.name == "Speech service"][0]
    assert not c.ok and "--key elevenlabs" in c.message
    cfg = config.Config(local_only_default=True)
    c = [c for c in setup.checks(env, cfg=cfg) if c.name == "Speech service"][0]
    assert c.ok


def test_models_dir_env_used(ready, root, monkeypatch, tmp_path):
    other = tmp_path / "elsewhere"
    monkeypatch.setenv("EARS_MODELS_DIR", str(other))
    res = setup.checks(make_env(root), permissions=False)
    assert not [c for c in res if c.name == "Whisper model"][0].ok


# --- resumable, checksummed model download (fake HTTP transport, no network) ----

import hashlib  # noqa: E402

import httpx  # noqa: E402

BLOB = bytes(range(256)) * 400  # 102,400 bytes
BLOB_SHA = hashlib.sha256(BLOB).hexdigest()


class FakeServer:
    """Serves BLOB with Range support; can drop the connection after `cut` bytes."""

    def __init__(self, data=BLOB, cut=None, ranges=True):
        self.data, self.cut, self.ranges = data, cut, ranges
        self.requests = []

    def handler(self, request):
        self.requests.append(request.headers.get("range"))
        start = 0
        rng = request.headers.get("range")
        if rng and self.ranges:
            start = int(rng.split("=")[1].split("-")[0])
            if start >= len(self.data):
                return httpx.Response(416)
            body = self.data[start:]
            headers = {"content-range": f"bytes {start}-{len(self.data) - 1}/{len(self.data)}"}
            status = 206
        else:
            body, headers, status = self.data, {}, 200
        cut = self.cut

        def stream():
            sent = 0
            for i in range(0, len(body), 4096):
                piece = body[i:i + 4096]
                if cut is not None and sent + len(piece) > cut:
                    yield piece[: cut - sent]
                    raise httpx.ReadError("connection reset")
                sent += len(piece)
                yield piece

        self.cut = None  # only the first response drops
        return httpx.Response(status, headers=headers, content=stream())


def dl(tmp_path, server, sha=BLOB_SHA, size=len(BLOB), **kw):
    dest = tmp_path / "models" / "m.bin"
    msgs = []
    setup._download("https://example.invalid/m.bin", dest, sha256=sha, size=size,
                    transport=httpx.MockTransport(server.handler), progress=msgs.append, **kw)
    return dest, msgs


def test_download_resumes_from_part_with_range(tmp_path):
    srv = FakeServer(cut=40_000)
    with pytest.raises(setup.DownloadIncomplete) as e:
        dl(tmp_path, srv)
    part = tmp_path / "models" / "m.bin.part"
    assert part.exists() and part.stat().st_size == 40_000  # kept for the next run
    assert e.value.percent == 39
    dest, msgs = dl(tmp_path, srv)
    assert srv.requests == [None, "bytes=40000-"]
    assert dest.read_bytes() == BLOB and not part.exists()
    assert any(m.endswith("100%") for m in msgs)


def test_download_progress_percentages(tmp_path):
    _, msgs = dl(tmp_path, FakeServer())
    pcts = [int(m.rsplit(" ", 1)[1].rstrip("%")) for m in msgs if m.endswith("%")]
    assert pcts == sorted(pcts) and pcts[-1] == 100 and len(pcts) >= 5


def test_download_checksum_mismatch_deletes_and_reports(tmp_path):
    with pytest.raises(setup.ChecksumMismatch):
        dl(tmp_path, FakeServer(), sha="0" * 64)
    assert not (tmp_path / "models" / "m.bin").exists()
    assert not (tmp_path / "models" / "m.bin.part").exists()


def test_download_server_ignoring_range_restarts_clean(tmp_path):
    part = tmp_path / "models" / "m.bin.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(BLOB[:1000])
    dest, _ = dl(tmp_path, FakeServer(ranges=False))
    assert dest.read_bytes() == BLOB


def test_download_complete_part_only_verified(tmp_path):
    part = tmp_path / "models" / "m.bin.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(BLOB)
    srv = FakeServer()
    dest, _ = dl(tmp_path, srv)
    assert srv.requests == [] and dest.read_bytes() == BLOB


def test_download_stops_at_deadline_and_keeps_part(tmp_path):
    t = {"now": 0.0}

    def clock():
        t["now"] += 1.0  # every chunk costs a second
        return t["now"]

    with pytest.raises(setup.DownloadIncomplete) as e:
        dl(tmp_path, FakeServer(), deadline=5.0, clock=clock)
    assert 0 < e.value.percent < 100
    assert (tmp_path / "models" / "m.bin.part").exists()


def test_model_checksums_pinned():
    assert setup.MODEL_CHECKSUMS["ggml-large-v3-turbo-q5_0.bin"] == (
        "394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2", 574041195)
    assert setup.MODEL_CHECKSUMS["ggml-large-v3-turbo.bin"] == (
        "1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69", 1624555275)


def test_incomplete_download_line_says_resume(ready, root):
    (ready / "models" / "ggml-large-v3-turbo-q5_0.bin").unlink()

    def download(url, dest, **kw):
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(b"x" * 10)
        raise setup.DownloadIncomplete(37)

    c = [c for c in setup.checks(make_env(root, download=download), install=True)
         if c.name == "Whisper model"][0]
    assert not c.ok
    assert "download 37% done — run /listen setup again (it resumes)" in c.message


def test_corrupt_download_line(ready, root):
    (ready / "models" / "ggml-large-v3-turbo-q5_0.bin").unlink()

    def download(url, dest, **kw):
        raise setup.ChecksumMismatch("bad")

    c = [c for c in setup.checks(make_env(root, download=download), install=True)
         if c.name == "Whisper model"][0]
    assert not c.ok and "checksum" in c.message and "again" in c.message


# --- a recording started from the ears app (0.4) ------------------------------------------


def test_ears_app_is_a_known_responsible_app():
    assert setup.terminal_app("ears.app") == "ears"


@pytest.mark.parametrize("term,env", [("ears.app", {}), (None, {"EARS_RESPONSIBLE_APP": "ears"}),
                                      ("vscode", {"EARS_RESPONSIBLE_APP": "ears"})])
def test_permission_fix_for_the_ears_app(monkeypatch, term, env):
    monkeypatch.delenv("EARS_RESPONSIBLE_APP", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert setup.permission_fix(2, term) == (
        "Microphone permission is off. Allow ears in System Settings > Privacy & Security > "
        "Microphone, then press Start in ears again.")
    assert setup.permission_fix(3, term) == (
        "Screen & System Audio Recording permission is off. Allow ears in System Settings > "
        "Privacy & Security > Screen & System Audio Recording, then press Start in ears again.")


def test_permission_fix_from_a_terminal_still_says_listen_setup(monkeypatch):
    monkeypatch.delenv("EARS_RESPONSIBLE_APP", raising=False)
    msg = setup.permission_fix(2, "vscode")
    assert "Allow Visual Studio Code" in msg and msg.endswith("then run /listen setup again.")
