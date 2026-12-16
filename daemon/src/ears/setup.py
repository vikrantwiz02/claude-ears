"""First-run checks and installs. Every external effect goes through `Env`, so
tests never run brew, swiftc, osascript, the real probe or a real download."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ears import config, keys, paths, vad
from ears.providers import whisper_local

MIN_MACOS = 14
SYSCTL = "/usr/sbin/sysctl"  # absolute: never a lookalike earlier on PATH
PERMISSION_EXIT_CODES = (2, 3, 4)  # ears-capture exit codes with a permission fix
CLOUD_PROVIDERS = ("elevenlabs",)
MODEL_BASE_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
# config.whisper_model -> ggml file. The default is the quantized turbo model (~550 MB);
# "large-v3-turbo-full" is the unquantized one (~1.6 GB).
MODEL_FILES = {
    "large-v3-turbo": "ggml-large-v3-turbo-q5_0.bin",
    "large-v3-turbo-full": "ggml-large-v3-turbo.bin",
}
# file -> (sha256, size in bytes). Source: the Hugging Face LFS metadata for
# ggerganov/whisper.cpp at main (https://huggingface.co/api/models/ggerganov/whisper.cpp/tree/main,
# "lfs.oid"; the same value is the x-linked-etag of the resolve URL), checked 2026-12-16.
MODEL_CHECKSUMS = {
    "ggml-large-v3-turbo-q5_0.bin":
        ("394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2", 574041195),
    "ggml-large-v3-turbo.bin":
        ("1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69", 1624555275),
}
# Claude Code ends a Bash call after 600 s; setup stops its download before that so it
# can still print the "N% done" line (the next run resumes from the .part file).
SETUP_BUDGET = 500.0
MIN_DOWNLOAD_TIME = 60.0

TERMINAL_NAMES = {
    "vscode": "Visual Studio Code",
    "Apple_Terminal": "Terminal",
    "iTerm.app": "iTerm",
    "ghostty": "Ghostty",
    "WezTerm": "WezTerm",
    "Hyper": "Hyper",
    "tmux": "your terminal app (the one running tmux)",
    "ears.app": "ears",  # the ears app starts its server with TERM_PROGRAM=ears.app
}


def model_file(name: str) -> str:
    return MODEL_FILES.get(name, f"ggml-{name}.bin")


def model_path(cfg: config.Config) -> Path:
    return paths.models_dir() / model_file(cfg.whisper_model)


def plugin_root() -> Path:
    env = os.environ.get("EARS_PLUGIN_ROOT") or os.environ.get("CLAUDE_PLUGIN_ROOT")
    return Path(env) if env else Path(__file__).resolve().parents[3]


def plugin_version(root: Path) -> str:
    try:
        return str(json.loads((root / ".claude-plugin" / "plugin.json").read_text())["version"])
    except Exception:
        return "unknown"


def terminal_app(term_program: str | None) -> str:
    if not term_program:
        return "your terminal app"
    return TERMINAL_NAMES.get(term_program, term_program)


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


class DownloadIncomplete(Exception):
    """The download stopped early (network error or time budget); the .part file is kept."""

    def __init__(self, percent: int):
        super().__init__(f"download {percent}% done")
        self.percent = percent


class ChecksumMismatch(Exception):
    """The finished file's sha256 is wrong; the file has been deleted."""


def _progress(msg: str) -> None:
    print(msg, flush=True)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _percent(done: int, size: int | None) -> int:
    return min(100, int(done * 100 / size)) if size else 0


def _download(url: str, dest: Path, *, sha256: str | None = None, size: int | None = None,
              deadline: float | None = None, progress: Callable[[str], None] = _progress,
              transport=None, clock: Callable[[], float] = time.monotonic) -> None:
    """Download to `<dest>.part`, resuming it with an HTTP Range request. Stops (keeping
    the .part) at `deadline` (clock() time) or on a network error, raising
    DownloadIncomplete; a finished file with the wrong sha256 is deleted (ChecksumMismatch)."""
    import httpx

    if sha256 is None and dest.name in MODEL_CHECKSUMS:
        sha256, size = MODEL_CHECKSUMS[dest.name]
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    have = tmp.stat().st_size if tmp.exists() else 0
    if size is not None and have > size:
        tmp.unlink()
        have = 0
    if size is None or have < size:
        headers = {"Range": f"bytes={have}-"} if have else {}
        try:
            with httpx.Client(transport=transport, follow_redirects=True, timeout=60) as client:
                with client.stream("GET", url, headers=headers) as r:
                    if r.status_code == 416:  # our .part is not a prefix of the file
                        tmp.unlink(missing_ok=True)
                        raise DownloadIncomplete(0)
                    r.raise_for_status()
                    if r.status_code == 206 and not r.headers.get("content-range", "").startswith(
                            f"bytes {have}-"):
                        r.close()
                        tmp.unlink(missing_ok=True)
                        raise DownloadIncomplete(0)
                    if r.status_code != 206:  # the server ignored the Range: start over
                        have = 0
                    if size is None:
                        length = r.headers.get("content-length")
                        size = have + int(length) if length and length.isdigit() else None
                    shown = _percent(have, size) // 10
                    with open(tmp, "ab" if have else "wb") as f:
                        for chunk in r.iter_bytes():
                            f.write(chunk)
                            have += len(chunk)
                            if size and _percent(have, size) // 10 > shown:
                                shown = _percent(have, size) // 10
                                progress(f"Downloading {dest.name}: {_percent(have, size)}%")
                            if deadline is not None and clock() >= deadline and (
                                    size is None or have < size):
                                raise DownloadIncomplete(_percent(have, size))
        except httpx.HTTPError as e:
            raise DownloadIncomplete(_percent(tmp.stat().st_size if tmp.exists() else 0, size)) from e
        have = tmp.stat().st_size
        if size is not None and have < size:
            raise DownloadIncomplete(_percent(have, size))
    if sha256 is not None and _sha256(tmp) != sha256:
        tmp.unlink(missing_ok=True)
        raise ChecksumMismatch(f"{dest.name}: sha256 does not match")
    os.replace(tmp, dest)


@dataclass
class Env:
    """Everything setup touches outside this process."""

    run: Callable[[list[str]], tuple[int, str]] = _run  # (returncode, output)
    mac_version: Callable[[], str] = lambda: platform.mac_ver()[0]
    machine: Callable[[], str] = platform.machine
    system: Callable[[], str] = platform.system
    term_program: Callable[[], str | None] = lambda: os.environ.get("TERM_PROGRAM")
    which: Callable[[str], str | None] = shutil.which
    whisper_binary: Callable[[], str | None] = whisper_local.find_binary
    download: Callable[..., None] = _download  # (url, dest, *, deadline, progress)
    progress: Callable[[str], None] = _progress
    clock: Callable[[], float] = time.monotonic
    ensure_vad: Callable[[], Path] = vad.ensure_model
    get_key: Callable[[str], str | None] = keys.get
    root: Callable[[], Path] = plugin_root


@dataclass
class Check:
    name: str
    ok: bool
    message: str  # shown after the check mark, or the fix when not ok
    gate: bool = False  # failing this makes later checks pointless

    def line(self) -> str:
        return f"{'✓' if self.ok else '✗'} {self.message}"


def _apple_silicon(env: Env) -> bool:
    """Hardware check: uname/platform report x86_64 under Rosetta on Apple Silicon."""
    rc, out = env.run([SYSCTL, "-n", "hw.optional.arm64"])
    if rc == 0:
        return out.strip() == "1"
    return env.machine() == "arm64"  # no sysctl (or the key is absent, as on Intel)


def check_macos(env: Env) -> Check:
    ver = env.mac_version() or ""
    try:
        major = int(ver.split(".")[0])
    except ValueError:
        major = 0
    ok = env.system() == "Darwin" and major >= MIN_MACOS
    if ok:
        ok = _apple_silicon(env)
    if ok:
        return Check("macOS", True, f"macOS {ver} on Apple Silicon")
    found = f"macOS {ver}" if ver else env.system()
    return Check(
        "macOS", False,
        f"ears needs macOS {MIN_MACOS} or later on Apple Silicon (this Mac: {found}, "
        f"{env.machine()}). Update macOS, or use a supported Mac.", gate=True)


def _clt(env: Env) -> Check:
    rc, _ = env.run(["xcode-select", "-p"])
    if rc == 0:
        return Check("Command Line Tools", True, "Command Line Tools installed")
    return Check("Command Line Tools", False,
                 "Install the Xcode Command Line Tools: run `xcode-select --install`, "
                 "finish the installer, then run /listen setup again.")


def _capture(env: Env, install: bool, version: str) -> Check:
    out = paths.home() / "bin" / "ears-capture"
    stamp = out.with_name("ears-capture.version")

    def current() -> bool:
        try:
            return out.exists() and os.access(out, os.X_OK) and stamp.read_text().strip() == version
        except OSError:
            return False

    if current():
        return Check("ears-capture", True, f"ears-capture {version} built")
    if install:
        build = env.root() / "capture" / "build.sh"
        rc, log = env.run(["bash", str(build), str(out)])
        if rc == 0 and out.exists():
            stamp.write_text(version)
            return Check("ears-capture", True, f"ears-capture {version} built")
        logfile = paths.home() / "build.log"
        logfile.write_text(log)
        return Check("ears-capture", False,
                     f"ears-capture failed to build. Full log: {logfile}")
    return Check("ears-capture", False,
                 f"ears-capture {version} is not built. Run /listen setup to build it.")


def _whisper_cpp(env: Env, install: bool) -> Check:
    if env.whisper_binary():
        return Check("whisper-cpp", True, "whisper-cpp installed")
    if install:
        if env.which("brew"):
            rc, _ = env.run(["brew", "install", "whisper-cpp"])
            if rc == 0 and env.whisper_binary():
                return Check("whisper-cpp", True, "whisper-cpp installed")
            return Check("whisper-cpp", False,
                         "`brew install whisper-cpp` failed. Run it in a terminal and read the error.")
        return Check("whisper-cpp", False,
                     "Homebrew is missing. Install it from https://brew.sh, "
                     "then run `brew install whisper-cpp`.")
    return Check("whisper-cpp", False, "whisper-cpp is not installed. Run /listen setup to install it.")


def _whisper_model(env: Env, install: bool, cfg: config.Config, started: float) -> Check:
    path = model_path(cfg)
    if path.exists():
        return Check("Whisper model", True, f"Whisper model {path.name} present")
    if install:
        deadline = max(started + SETUP_BUDGET, env.clock() + MIN_DOWNLOAD_TIME)
        try:
            env.download(MODEL_BASE_URL + path.name, path, deadline=deadline,
                         progress=env.progress)
        except DownloadIncomplete as e:
            return Check("Whisper model", False,
                         f"Whisper model download {e.percent}% done — "
                         "run /listen setup again (it resumes)")
        except ChecksumMismatch:
            return Check("Whisper model", False,
                         f"Whisper model {path.name} failed its checksum check and was deleted. "
                         "Run /listen setup again to download it again.")
        except Exception as e:
            return Check("Whisper model", False,
                         f"Whisper model download failed ({type(e).__name__}). "
                         f"Check your network and run /listen setup again (it resumes).")
        if path.exists():
            return Check("Whisper model", True, f"Whisper model {path.name} downloaded")
    return Check("Whisper model", False,
                 f"Whisper model {path.name} is missing. Run /listen setup to download it "
                 "(about 550 MB).")


def _silero(env: Env, install: bool) -> Check:
    path = paths.models_dir() / "silero_vad.onnx"
    if path.exists():
        return Check("Silero VAD model", True, "Silero VAD model present")
    if install:
        try:
            env.ensure_vad()
            return Check("Silero VAD model", True, "Silero VAD model downloaded")
        except Exception as e:
            return Check("Silero VAD model", False,
                         f"Silero VAD model download failed ({type(e).__name__}). "
                         "Check your network and run /listen setup again.")
    return Check("Silero VAD model", False,
                 "Silero VAD model is missing. Run /listen setup to download it.")


def _key_or_local(env: Env, cfg: config.Config, local: bool) -> Check:
    if local or cfg.local_only_default:
        return Check("Speech service", True, "Local Whisper only (no audio leaves this Mac)")
    for p in CLOUD_PROVIDERS:
        if p in cfg.providers and env.get_key(p):
            return Check("Speech service", True, f"{keys.display_name(p)} key in the Keychain")
    return Check("Speech service", False,
                 "No cloud key and local-only is off. Run `/listen setup --key elevenlabs` "
                 "to add a key, or `/listen setup --local-default on` to stay local.")


def permission_fix(rc: int, term_program: str | None) -> str:
    # a recording started from the ears app: macOS asks about ears, not a terminal
    from_app = term_program == "ears.app" or bool(os.environ.get("EARS_RESPONSIBLE_APP"))
    app = "ears" if from_app else terminal_app(term_program)
    then = "then press Start in ears again." if from_app else "then run /listen setup again."
    if rc == 2:
        return (f"Microphone permission is off. Allow {app} in System Settings > "
                f"Privacy & Security > Microphone, {then}")
    if rc == 3:
        return (f"Screen & System Audio Recording permission is off. Allow {app} in "
                "System Settings > Privacy & Security > Screen & System Audio Recording, "
                f"{then}")
    if rc == 4:
        return f"ears-capture says this Mac is not supported (needs macOS {MIN_MACOS}+ on Apple Silicon)."
    return "ears-capture could not check permissions. Run `ears-capture --probe` and read the error."


PROBE_UNDETERMINED = ("macOS is asking for Microphone access: answer the macOS prompt, "
                      "then run /listen setup again.")


def _probe_json(out: str) -> dict | None:
    """The probe's JSON line ({"mic": ..., "screen": ...}); stderr lines may surround it."""
    for raw in reversed(out.splitlines()):
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if isinstance(d, dict) and isinstance(d.get("mic"), str) and isinstance(d.get("screen"), str):
            return d
    return None


def _permissions(env: Env) -> Check:
    capture = paths.home() / "bin" / "ears-capture"
    if not capture.exists():
        return Check("Permissions", False, "Permissions not checked: ears-capture is not built yet.")
    # ears-capture --probe exits 0 and prints the state as JSON; a non-zero exit
    # (unsupported macOS, other error) carries its own fix.
    rc, out = env.run([str(capture), "--probe"])
    if rc != 0:
        return Check("Permissions", False, permission_fix(rc, env.term_program()))
    d = _probe_json(out)
    if d is None:
        return Check("Permissions", False, permission_fix(-1, env.term_program()))
    fixes = []
    if d["mic"] == "undetermined":
        fixes.append(PROBE_UNDETERMINED)
    elif d["mic"] != "granted":
        fixes.append(permission_fix(2, env.term_program()))
    if d["screen"] != "granted":
        fixes.append(permission_fix(3, env.term_program()))
    if fixes:
        return Check("Permissions", False, " ".join(fixes))
    return Check("Permissions", True, "Microphone and Screen Recording allowed")


def checks(env: Env | None = None, *, install: bool = False, local: bool = False,
           permissions: bool = True, cfg: config.Config | None = None) -> list[Check]:
    """Run the checks in order. install=True also fixes what it can (build, brew,
    downloads); otherwise nothing is installed. Stops after a failed gate."""
    env = env or Env()
    cfg = cfg or config.load()
    started = env.clock()
    version = plugin_version(env.root())
    steps: list[Callable[[], Check]] = [
        lambda: check_macos(env),
        lambda: _clt(env),
        lambda: _capture(env, install, version),
        lambda: _whisper_cpp(env, install),
        lambda: _whisper_model(env, install, cfg, started),
        lambda: _silero(env, install),
        lambda: _key_or_local(env, cfg, local),
    ]
    if permissions:
        steps.append(lambda: _permissions(env))
    out: list[Check] = []
    for step in steps:
        c = step()
        out.append(c)
        if c.gate and not c.ok:
            break
    return out
