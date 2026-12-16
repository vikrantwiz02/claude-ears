import os
import subprocess

import keyring
import pytest
from keyring.backend import KeyringBackend

BANNED_EXECUTABLES = {"osascript", "brew", "security", "swiftc", "uv", "gh"}


class FakeKeyring(KeyringBackend):
    """In-memory keyring: no test ever touches the real Keychain."""

    priority = 1

    def __init__(self):
        self.store = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        self.store.pop((service, username), None)


@pytest.fixture(autouse=True)
def fake_keyring():
    old = keyring.get_keyring()
    fk = FakeKeyring()
    keyring.set_keyring(fk)
    yield fk
    keyring.set_keyring(old)


def _headless_claude(args) -> bool:
    """A `claude -p ...` helper call (a process merely named claude, like the fake
    meeting-window parent in the channel tests, still runs)."""
    argv = args.split() if isinstance(args, str) else [str(a) for a in args]
    for i, tok in enumerate(argv):
        if os.path.basename(tok.strip("'\"")) == "claude" and "-p" in argv[i + 1:]:
            return True
    return False


@pytest.fixture(autouse=True)
def refuse_real_tools(monkeypatch, request):
    """Refuse osascript, brew, security, swiftc, uv and gh by executable name, and headless
    `claude -p` calls (tests marked `claude` may call it)."""
    real_init = subprocess.Popen.__init__
    allow_claude = request.node.get_closest_marker("claude") is not None

    def guarded(self, args, *a, **kw):
        first = args if isinstance(args, str) else (list(args) or [""])[0]
        name = os.path.basename(str(first).split()[0]) if str(first).split() else ""
        if name in BANNED_EXECUTABLES:
            raise RuntimeError(f"test tried to run real {name!r}; inject a fake instead")
        if not allow_claude and _headless_claude(args):
            raise RuntimeError("test tried to run real 'claude -p'; inject a fake runner instead")
        real_init(self, args, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)


@pytest.fixture
def ears_home(tmp_path, monkeypatch):
    home = tmp_path / "ears-home"
    monkeypatch.setenv("EARS_HOME", str(home))
    home.mkdir()
    return home


@pytest.fixture(scope="session")
def _silero_cache(tmp_path_factory):
    """Download the Silero model once per test session (it is slow)."""
    import os

    from ears import vad

    old = os.environ.get("EARS_HOME")
    os.environ["EARS_HOME"] = str(tmp_path_factory.mktemp("silero-cache"))
    try:
        return vad.ensure_model()
    except Exception as e:  # offline
        return e
    finally:
        if old is None:
            os.environ.pop("EARS_HOME", None)
        else:
            os.environ["EARS_HOME"] = old


@pytest.fixture
def silero_model(ears_home, _silero_cache):
    """Silero model installed into the test's EARS_HOME; skips when offline."""
    import shutil

    if isinstance(_silero_cache, Exception):
        pytest.skip(f"silero model unavailable: {_silero_cache}")
    dest = ears_home / "models" / "silero_vad.onnx"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(_silero_cache, dest)
    return dest


@pytest.fixture(autouse=True)
def no_real_chat_history(tmp_path, monkeypatch):
    """Past-chats search never reads the real ~/.claude/projects in tests."""
    monkeypatch.setenv("EARS_CLAUDE_PROJECTS", str(tmp_path / "no-real-projects"))
