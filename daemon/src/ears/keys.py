"""API keys: the macOS Keychain only (service `claude-ears`).

A key is never put on a command line, in an environment variable, in a log or in
any file. The dialog returns it on osascript's stdout, which only this process reads.
"""

import subprocess
from collections.abc import Callable

import keyring

SERVICE = "claude-ears"

DISPLAY_NAMES = {"elevenlabs": "ElevenLabs"}


def display_name(provider: str) -> str:
    return DISPLAY_NAMES.get(provider, provider)


def get(provider: str) -> str | None:
    try:
        value = keyring.get_password(SERVICE, provider)
    except Exception:  # locked or unavailable Keychain: behave as "no key"
        return None
    return value or None


def set(provider: str, value: str) -> None:  # noqa: A001 - the plan names it keys.set
    keyring.set_password(SERVICE, provider, value)


class DialogError(Exception):
    """The key dialog could not be shown (the message never contains the typed value)."""


def ask(provider: str, runner: Callable | None = None) -> str | None:
    """Ask for a key in a macOS dialog (hidden input). None when cancelled;
    DialogError when the dialog itself failed."""
    script = (
        f'text returned of (display dialog "Paste your {display_name(provider)} API key" '
        'default answer "" with hidden answer)'
    )
    runner = runner or subprocess.run  # looked up at call time so tests can patch it
    try:
        r = runner(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        raise DialogError(type(e).__name__) from None
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if "cancel" in err.lower() or "-128" in err or not err:
            return None
        raise DialogError(err.splitlines()[0][:200])
    value = (r.stdout or "").strip()
    return value or None
