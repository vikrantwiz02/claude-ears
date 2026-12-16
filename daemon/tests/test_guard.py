import subprocess

import keyring
import pytest


@pytest.mark.parametrize("tool", ["osascript", "brew", "security", "swiftc", "uv", "gh"])
def test_real_tools_refused(tool):
    with pytest.raises(RuntimeError, match="real"):
        subprocess.run([tool, "--version"])
    with pytest.raises(RuntimeError, match="real"):
        subprocess.run(f"/usr/bin/{tool} x", shell=True)


def test_python_still_runs():
    assert subprocess.run(["true"]).returncode == 0


def test_keyring_is_in_memory(fake_keyring):
    keyring.set_password("claude-ears", "x", "v")
    assert fake_keyring.store == {("claude-ears", "x"): "v"}


def test_headless_claude_is_refused(tmp_path):
    with pytest.raises(RuntimeError, match="real"):
        subprocess.run(["/usr/local/bin/claude", "-p", "hi", "--model", "haiku"])
    with pytest.raises(RuntimeError, match="real"):
        subprocess.run("claude -p 'hi'", shell=True)


def test_a_process_merely_named_claude_still_runs(tmp_path):
    fake = tmp_path / "claude"
    fake.symlink_to("/usr/bin/true")
    assert subprocess.run([str(fake), "--version"]).returncode == 0
