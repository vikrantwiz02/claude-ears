import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHIM = ROOT / "bin" / "ears"


def script(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def plugin(tmp_path):
    r = tmp_path / "plugin"
    (r / ".claude-plugin").mkdir(parents=True)
    (r / ".claude-plugin" / "plugin.json").write_text('{\n  "version": "1.2.3"\n}\n')
    return r


def run(plugin, home, path, *args):
    env = {"PATH": path, "HOME": str(home), "EARS_HOME": str(home / "eh"),
           "CLAUDE_PLUGIN_ROOT": str(plugin), "EARS_UV_DIRS": str(home / "nouv"),
           "EARS_SYSCTL": str(home.parent / "bin" / "sysctl")}
    return subprocess.run([str(SHIM), *args], env=env, capture_output=True, text=True, timeout=20)


def test_fast_path_does_not_call_uv(plugin, tmp_path):
    home = tmp_path / "h"
    venv = home / "eh" / "venv"
    (venv / "bin").mkdir(parents=True)
    script(venv / "bin" / "python", 'echo "py $@ root=$EARS_PLUGIN_ROOT"\n')
    (venv / ".plugin-version").write_text("1.2.3\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script(bindir / "uv", f'echo called > {tmp_path}/uv-called\n')
    r = run(plugin, home, f"{bindir}:/usr/bin:/bin", "status")
    assert r.returncode == 0 and r.stdout.strip() == f"py -P -m ears.cli status root={plugin}"
    assert not (tmp_path / "uv-called").exists()


def test_reinstalls_when_version_differs(plugin, tmp_path):
    home = tmp_path / "h"
    venv = home / "eh" / "venv"
    (venv / "bin").mkdir(parents=True)
    script(venv / "bin" / "python", 'echo "py $@"\n')
    (venv / ".plugin-version").write_text("0.0.1\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script(bindir / "uv", f'echo "uv $@" >> {tmp_path}/uv-log\n')
    r = run(plugin, home, f"{bindir}:/usr/bin:/bin", "stop")
    assert r.returncode == 0 and r.stdout.strip() == "py -P -m ears.cli stop"
    log = (tmp_path / "uv-log").read_text()
    assert "pip install" in log and "--reinstall" in log and str(plugin / "daemon") in log
    assert (venv / ".plugin-version").read_text().strip() == "1.2.3"


@pytest.mark.parametrize("installed", ["2.0.0", "1.10.0", "1.2.4"])
def test_never_downgrades_a_newer_venv(plugin, tmp_path, installed):
    # final review I-3: an older plugin's shim must not replace a newer ears in the venv
    home = tmp_path / "h"
    venv = home / "eh" / "venv"
    (venv / "bin").mkdir(parents=True)
    script(venv / "bin" / "python", 'echo "py $@"\n')
    (venv / ".plugin-version").write_text(installed + "\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script(bindir / "uv", f'echo "uv $@" >> {tmp_path}/uv-log\n')
    r = run(plugin, home, f"{bindir}:/usr/bin:/bin", "stop")
    assert r.returncode == 0 and r.stdout.strip() == "py -P -m ears.cli stop"
    assert not (tmp_path / "uv-log").exists()
    assert (venv / ".plugin-version").read_text().strip() == installed
    assert f"ears {installed} is installed" in r.stderr and "1.2.3" in r.stderr


def test_missing_uv_without_brew_prints_install_command(plugin, tmp_path):
    home = tmp_path / "h"
    empty = tmp_path / "empty"
    empty.mkdir()
    for tool in ("cat", "sed", "head", "dirname", "mkdir", "uname", "sw_vers", "cut"):
        os.symlink(f"/usr/bin/{tool}" if Path(f"/usr/bin/{tool}").exists() else f"/bin/{tool}",
                   empty / tool)
    r = run(plugin, home, str(empty), "status")
    assert r.returncode == 1
    assert "curl -LsSf https://astral.sh/uv/install.sh | sh" in r.stderr


def fake_sys(bindir, uname_s="Darwin", uname_m="arm64", macos="15.1", arm_hw=None):
    if arm_hw is not None:  # sysctl hw.optional.arm64: "1", or "fail" like an Intel Mac
        script(bindir / "sysctl", 'echo 1\n' if arm_hw == "1" else 'exit 1\n')
    script(bindir / "uname", f'[ "$1" = "-m" ] && echo {uname_m} || echo {uname_s}\n')
    script(bindir / "sw_vers", f'echo {macos}\n')


def stale_env(tmp_path, plugin):
    home = tmp_path / "h"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script(bindir / "uv", f'echo "uv $@" >> {tmp_path}/uv-log\n')
    return home, bindir


@pytest.mark.parametrize("kw,msg", [
    ({"uname_s": "Linux"}, "macOS"),
    ({"uname_m": "x86_64"}, "Apple Silicon"),
    ({"macos": "13.6"}, "macOS 14"),
])
def test_unsupported_platform_stops_before_uv(plugin, tmp_path, kw, msg):
    home, bindir = stale_env(tmp_path, plugin)
    fake_sys(bindir, **kw)
    r = run(plugin, home, f"{bindir}:/usr/bin:/bin", "status")
    assert r.returncode == 1 and msg in r.stderr
    assert not (tmp_path / "uv-log").exists()


def test_unreadable_version_fails_clearly(plugin, tmp_path):
    (plugin / ".claude-plugin" / "plugin.json").write_text("{}")
    home, bindir = stale_env(tmp_path, plugin)
    fake_sys(bindir)
    r = run(plugin, home, f"{bindir}:/usr/bin:/bin", "status")
    assert r.returncode == 1 and "plugin.json" in r.stderr
    assert not (tmp_path / "uv-log").exists()


def test_reinstall_only_the_ears_package(plugin, tmp_path):
    home, bindir = stale_env(tmp_path, plugin)
    fake_sys(bindir)
    venv = home / "eh" / "venv"
    (venv / "bin").mkdir(parents=True)
    script(venv / "bin" / "python", 'echo ok\n')
    run(plugin, home, f"{bindir}:/usr/bin:/bin", "status")
    log = (tmp_path / "uv-log").read_text()
    assert "--reinstall-package claude-ears" in log and "--reinstall " not in log


def test_rosetta_shell_on_apple_silicon_is_accepted(plugin, tmp_path):
    home, bindir = stale_env(tmp_path, plugin)
    fake_sys(bindir, uname_m="x86_64", arm_hw="1")  # x64 terminal under Rosetta
    run(plugin, home, f"{bindir}:/usr/bin:/bin", "status")
    assert (tmp_path / "uv-log").exists()


def test_intel_with_failing_sysctl_is_refused(plugin, tmp_path):
    home, bindir = stale_env(tmp_path, plugin)
    fake_sys(bindir, uname_m="x86_64", arm_hw="fail")
    r = run(plugin, home, f"{bindir}:/usr/bin:/bin", "status")
    assert r.returncode == 1 and "Apple Silicon" in r.stderr
