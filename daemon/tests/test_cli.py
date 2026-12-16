import asyncio
import json
import logging
import os
import signal
from pathlib import Path

import pytest

from ears import cli, config, keys, state
from ears.providers.whisper_local import LocalLive
from test_setup import make_env, ready, root  # noqa: F401  (fixtures)

NOW = 2_000_000.0
CREDIT0 = "elevenlabs: 0 of 150 free min used (last 30 days)"
SECRET = "sk-SUPER-SECRET-1234567890"


class FakeProc:
    def __init__(self, pid=4242, exit_code=None, record_error=None):
        self.pid = pid
        self.exit_code = exit_code
        self.record_error = record_error  # what the daemon wrote to state.error before exiting

    def poll(self):
        if self.record_error and state.read() is not None:
            state.update(lambda st: setattr(st, "error", self.record_error) or st)
        return self.exit_code


class Clock:
    def __init__(self):
        self.t = NOW

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def ours_cmd():
    s = state.read()
    sess = s.session if s else "/none"
    return f"/venv/bin/python -P -m ears.cli daemon --session {sess} --mode both"


def make_deps(root, **over):
    clock = Clock()
    lines = []
    spawned = []
    proc = over.pop("proc", None)

    def spawn(cmd, **kw):
        spawned.append((cmd, kw))
        return proc or FakeProc()

    kw = dict(now=clock.now, sleep=clock.sleep, spawn=spawn,
              alive=lambda pid: True, kill=lambda pid, sig: None,
              killpg=lambda pid, sig: None,
              proc_command=lambda pid: ours_cmd(),
              setup_env=make_env(root), out=lines.append)
    kw.update(over)
    d = cli.Deps(**kw)
    d.lines, d.spawned, d.clock = lines, spawned, clock
    return d


def write_state(sess, **kw):
    sess.mkdir(parents=True, exist_ok=True)
    d = dict(pid=4242, session=str(sess), started_at=NOW - 2530)
    d.update(kw)
    state.write(state.State(**d))


def test_start_refuses_when_recording(ready, root):
    write_state(ready / "sessions" / "a")
    deps = make_deps(root)
    assert cli.main(["start"], deps) == 1
    assert deps.lines == ["Already recording (00:42:10). Use /listen stop."]
    assert deps.spawned == []


def test_start_prints_setup_needed(ears_home, root):
    deps = make_deps(root)
    assert cli.main(["start"], deps) == 3
    assert len(deps.lines) == 1 and deps.lines[0].startswith("SETUP_NEEDED: ")
    assert deps.spawned == []


def test_start_setup_needed_on_old_macos(ready, root):
    deps = make_deps(root, setup_env=make_env(root, mac_version=lambda: "13.0"))
    assert cli.main(["start"], deps) == 3
    assert deps.lines[0].startswith("SETUP_NEEDED: ") and "macOS 14" in deps.lines[0]


def test_start_spawns_detached_daemon_and_prints_rec(ready, root):
    state.note_listen_prompt("sess-1", NOW - 5)
    deps = make_deps(root)
    assert cli.main(["start", "meeting"], deps) == 0
    cmd, kw = deps.spawned[0]
    assert cmd[1:5] == ["-P", "-m", "ears.cli", "daemon"] and "--session" in cmd
    assert cmd[cmd.index("--mode") + 1] == "meeting" and "--local" not in cmd
    assert kw["start_new_session"] is True
    assert kw["cwd"] == str(Path(cmd[cmd.index("--session") + 1]))
    import subprocess
    assert kw["stdin"] is subprocess.DEVNULL
    session = Path(cmd[cmd.index("--session") + 1])
    assert kw["stdout"].name == str(session / "earsd.log")
    assert deps.lines[0] == f"● REC {session} · meeting: elevenlabs"
    s = state.read()
    assert (s.pid, s.owner, s.mode) == (4242, "sess-1", "meeting")
    assert not (ready / "pending_owner.json").exists()


def test_start_local_flag(ready, root):
    deps = make_deps(root, setup_env=make_env(root, get_key=lambda p: None))
    assert cli.main(["start", "both", "--local"], deps) == 0
    assert "--local" in deps.spawned[0][0]
    assert deps.lines[0].endswith("mic: whisper_local · meeting: whisper_local")
    assert state.read().local_only is True


def test_start_runs_cleanup_once(ready, root, monkeypatch):
    calls = []
    monkeypatch.setattr(cli.audio_store, "cleanup", lambda h, d, n: calls.append((h, d)) or [])
    cli.main(["start"], make_deps(root))
    assert calls == [(ready, 7)]


def test_start_prints_consent_once_per_session_unless_acked(ready, root):
    text = ("You are recording other people. Get their consent. With a cloud service "
            "selected, their voices are sent to ElevenLabs.")
    for _ in range(2):  # every new session shows it
        deps = make_deps(root)
        assert cli.main(["start", "both"], deps) == 0
        assert deps.lines[1] == text
        write_state(ready / "sessions" / "x", stopped_at=NOW)
    deps = make_deps(root)  # mic only: no meeting audio
    cli.main(["start", "mic"], deps)
    assert text not in deps.lines
    cfg = config.load()
    cfg.consent_ack = True
    config.save(cfg)
    deps = make_deps(root)
    cli.main(["start", "both"], deps)
    assert len(deps.lines) == 1


def test_consent_local_mode_drops_only_third_sentence(ready, root):
    deps = make_deps(root)
    cli.main(["start", "both", "--local"], deps)
    assert deps.lines[1] == "You are recording other people. Get their consent."


def test_start_names_app_on_permission_exit(ready, root, monkeypatch):
    monkeypatch.setenv("TERM_PROGRAM", "vscode")
    env = make_env(root, term_program=lambda: os.environ.get("TERM_PROGRAM"))
    deps = make_deps(root, proc=FakeProc(exit_code=3, record_error='perm'), setup_env=env)
    assert cli.main(["start"], deps) == 1
    assert len(deps.lines) == 1 and "REC" not in deps.lines[0]
    assert "Visual Studio Code" in deps.lines[0]
    assert "Screen & System Audio Recording" in deps.lines[0]
    assert state.read().stopped_at is not None


def test_start_names_app_for_mic_exit(ready, root):
    env = make_env(root, term_program=lambda: "iTerm.app")
    deps = make_deps(root, proc=FakeProc(exit_code=2, record_error='perm'), setup_env=env)
    cli.main(["start"], deps)
    assert "iTerm" in deps.lines[0] and "Microphone" in deps.lines[0]


def test_bare_exit_2_is_not_a_microphone_error(ready, root):
    deps = make_deps(root, proc=FakeProc(exit_code=2))  # e.g. argparse: nothing recorded
    assert cli.main(["start"], deps) == 1
    assert "Microphone" not in deps.lines[0] and "earsd.log" in deps.lines[0]


def test_start_relays_state_error_when_daemon_still_running(ready, root):
    deps = make_deps(root)
    real_sleep = deps.sleep

    def sleep(s):
        state.update(lambda st: setattr(st, "error", "boom happened") or st)
        real_sleep(s)

    deps.sleep = sleep
    assert cli.main(["start"], deps) == 1
    assert deps.lines == ["Could not start recording: boom happened"]


def test_watch_polls_process_before_state(ready, root):
    # exit code known and state error stale/generic: the exit code wins
    env = make_env(root, term_program=lambda: "vscode")
    deps = make_deps(root, proc=FakeProc(exit_code=2, record_error='perm'), setup_env=env)
    real_sleep = deps.sleep

    def sleep(s):
        real_sleep(s)

    cli.main(["start"], deps)
    assert "Microphone" in deps.lines[0]


def test_start_reports_daemon_exit_without_error(ready, root):
    deps = make_deps(root, proc=FakeProc(exit_code=1))
    assert cli.main(["start"], deps) == 1
    assert "earsd.log" in deps.lines[0] and "REC" not in deps.lines[0]
    s = state.read()
    assert s.stopped_at is not None and s.error


def test_start_corrupt_config_warns_not_crashes(ready, root):
    (ready / "config.toml").write_text("[[[")
    deps = make_deps(root)
    assert cli.main(["start"], deps) == 0
    assert deps.lines[0].startswith("● REC") and any("config.toml" in l for l in deps.lines)


def test_stop_when_not_recording(ears_home, root):
    deps = make_deps(root)
    assert cli.main(["stop"], deps) == 0
    assert deps.lines == ["Not recording."]


def test_stop_stale_state_clears_it(ears_home, root):
    write_state(ears_home / "sessions" / "a")
    deps = make_deps(root, alive=lambda pid: False)
    cli.main(["stop"], deps)
    assert deps.lines == ["Not recording."]
    assert state.read().stopped_at is not None
    deps = make_deps(root, alive=lambda pid: False)
    cli.main(["status"], deps)
    assert deps.lines == ["Not recording.", CREDIT0]


@pytest.mark.parametrize("cmd", [
    "vim /x/claude-ears/foo",
    "/Users/x/.claude-ears/venv/bin/python -m pytest",
    "/venv/bin/python -P -m ears.cli daemon --session /other/session --mode both",
    "/venv/bin/python -m ears.cli status --session {s}",
    "tears gears years",
])
def test_stop_ignores_reused_pid(ears_home, root, cmd):
    sess = ears_home / "sessions" / "a"
    write_state(sess)
    killed = []
    deps = make_deps(root, proc_command=lambda pid: cmd.format(s=sess),
                     kill=lambda p, s: killed.append(p))
    cli.main(["stop"], deps)
    assert deps.lines == ["Not recording."] and killed == []
    assert state.read().stopped_at is not None


def test_start_not_blocked_by_reused_pid(ready, root):
    write_state(ready / "sessions" / "a")
    deps = make_deps(root, proc_command=lambda pid: "vim /x/claude-ears/foo")
    assert cli.main(["start"], deps) == 0 and len(deps.spawned) == 1


def test_stop_sends_sigterm_and_waits(ears_home, root):
    sess = ears_home / "sessions" / "a"
    write_state(sess)
    alive = {"v": True}
    sent = []

    def kill(pid, sig):
        sent.append((pid, sig))

    deps = make_deps(root, kill=kill, alive=lambda pid: alive["v"])
    base_sleep = deps.sleep

    def sleep(s):
        base_sleep(s)
        if deps.clock.t > NOW + 3:
            alive["v"] = False

    deps.sleep = sleep
    assert cli.main(["stop"], deps) == 0
    assert sent == [(4242, signal.SIGTERM)]
    assert deps.lines == [f"■ Stopped. Transcript: {sess}/transcript.md"]


def test_stop_sigkills_stuck_daemon_then_start_works(ready, root):
    sess = ready / "sessions" / "a"
    write_state(sess)
    alive = {"v": True}
    sent, groups = [], []

    def killpg(pid, sig):
        groups.append((pid, sig))
        alive["v"] = False

    deps = make_deps(root, kill=lambda pid, sig: sent.append(sig), killpg=killpg,
                     alive=lambda pid: alive["v"])
    assert cli.main(["stop"], deps) == 0
    assert 35 <= deps.clock.t - NOW < 45
    assert sent == [signal.SIGTERM]
    assert groups == [(4242, signal.SIGKILL)]  # whole group: whisper-server goes too
    assert deps.lines[0].startswith("■ Stopped. Transcript: ")
    assert state.read().stopped_at is not None
    deps = make_deps(root, alive=lambda pid: alive["v"])
    assert cli.main(["start"], deps) == 0 and len(deps.spawned) == 1


def test_stop_does_not_mark_stopped_while_daemon_survives(ready, root):
    write_state(ready / "sessions" / "a")
    deps = make_deps(root, kill=lambda p, s: None)  # alive forever, kill ineffective
    cli.main(["stop"], deps)
    assert state.read().stopped_at is None
    assert "still" in deps.lines[-1]


def test_stop_marks_stopped_if_daemon_exited_without_doing_so(ready, root):
    write_state(ready / "sessions" / "a")
    alive = {"v": True}
    deps = make_deps(root, alive=lambda pid: alive["v"],
                     kill=lambda p, s: alive.update(v=False))
    cli.main(["stop"], deps)
    assert state.read().stopped_at is not None


def test_status_shows_engines_warning_and_error(ears_home, root):
    sess = ears_home / "sessions" / "a"
    write_state(sess, error="Screen Recording permission lost")
    (sess / "status.json").write_text(json.dumps({
        "sources": {"mic": {"engine": "elevenlabs"}, "system": {"engine": "whisper_local"}},
        "warnings": ["elevenlabs: 85% of free trial used (128 of 150 min)."]}))
    deps = make_deps(root)
    assert cli.main(["status"], deps) == 0
    assert deps.lines == [
        "● REC 00:42:10 · mic: elevenlabs · meeting: whisper_local",
        NOT_CONNECTED,
        "elevenlabs: 85% of free trial used (128 of 150 min).",
        "Screen Recording permission lost",
        CREDIT0,
    ]


def test_status_without_status_file(ears_home, root):
    write_state(ears_home / "sessions" / "a", mode="mic")
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert deps.lines == ["● REC 00:42:10 · mic: starting", NOT_CONNECTED, CREDIT0]


def test_attach(ears_home, root):
    deps = make_deps(root)
    assert cli.main(["attach"], deps) == 1
    sess = ears_home / "sessions" / "a"
    write_state(sess)
    deps = make_deps(root)
    assert cli.main(["attach"], deps) == 0
    assert deps.lines == [f"Attached this session to {sess}."]


# --- keys ---------------------------------------------------------------------


def test_keys_never_written_to_files(ready, root, fake_keyring, monkeypatch):
    keys.set("elevenlabs", SECRET)
    assert keys.get("elevenlabs") == SECRET
    assert fake_keyring.store == {("claude-ears", "elevenlabs"): SECRET}
    assert not any(SECRET in p.read_text(errors="ignore") for p in ready.rglob("*") if p.is_file())


def test_start_and_setup_key_flow_leaks_nothing(ready, root, fake_keyring, monkeypatch, capsys):
    def runner(cmd, **kw):
        assert SECRET not in " ".join(cmd)
        return type("R", (), {"returncode": 0, "stdout": SECRET + "\n", "stderr": ""})()

    monkeypatch.setattr(keys.subprocess, "run", runner)
    deps = make_deps(root, setup_env=make_env(root, get_key=keys.get))
    assert cli.main(["setup", "--key", "elevenlabs", "--ack-consent"], deps) == 0
    assert any("key saved" in l for l in deps.lines)
    assert fake_keyring.store[("claude-ears", "elevenlabs")] == SECRET
    deps = make_deps(root, setup_env=make_env(root, get_key=keys.get))
    assert cli.main(["start"], deps) == 0
    printed = "\n".join(deps.lines) + capsys.readouterr().out
    assert SECRET not in printed
    # not in the spawned command line or its environment arguments either
    assert SECRET not in " ".join(deps.spawned[0][0])
    assert "env" not in deps.spawned[0][1]
    assert SECRET not in "".join(os.environ.values())
    for p in ready.rglob("*"):
        if p.is_file():
            assert SECRET not in p.read_text(errors="ignore"), p


def test_keys_ask_cancel_and_dialog_text():
    seen = []

    def cancel(cmd, **kw):
        seen.append(cmd)
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": "User canceled"})()

    assert keys.ask("elevenlabs", runner=cancel) is None
    assert seen[0][0] == "osascript"
    assert 'display dialog "Paste your ElevenLabs API key" default answer "" with hidden answer' in seen[0][2]


def test_keys_get_survives_backend_error(monkeypatch):
    def boom(*a):
        raise RuntimeError("keychain locked")

    monkeypatch.setattr(keys.keyring, "get_password", boom)
    assert keys.get("elevenlabs") is None


def test_setup_key_cancel_saves_nothing(ready, root, fake_keyring, monkeypatch):
    monkeypatch.setattr(keys, "ask", lambda p: None)
    deps = make_deps(root)
    assert cli.main(["setup", "--key", "elevenlabs"], deps) == 1
    assert fake_keyring.store == {}
    assert "cancel" in deps.lines[0]


def test_setup_key_checks_macos_first(ears_home, root, monkeypatch):
    monkeypatch.setattr(keys, "ask", lambda p: pytest.fail("dialog opened on unsupported Mac"))
    deps = make_deps(root, setup_env=make_env(root, mac_version=lambda: "12.0"))
    assert cli.main(["setup", "--key", "elevenlabs"], deps) == 1
    assert len(deps.lines) == 1 and deps.lines[0].startswith("✗") and "macOS 14" in deps.lines[0]


def test_setup_key_dialog_failure_is_reported(ready, root, monkeypatch, fake_keyring):
    def runner(cmd, **kw):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": "osascript: no display\nmore"})()

    monkeypatch.setattr(keys.subprocess, "run", runner)
    deps = make_deps(root)
    assert cli.main(["setup", "--key", "elevenlabs"], deps) == 1
    assert deps.lines == ["✗ Couldn't open the key dialog: osascript: no display"]
    assert fake_keyring.store == {}


def test_setup_key_keychain_error_no_traceback_no_value(ready, root, monkeypatch):
    monkeypatch.setattr(keys, "ask", lambda p: SECRET)

    def boom(*a):
        raise RuntimeError(f"cannot store {SECRET}")

    monkeypatch.setattr(keys.keyring, "set_password", boom)
    deps = make_deps(root)
    assert cli.main(["setup", "--key", "elevenlabs"], deps) == 1
    assert deps.lines[0].startswith("✗") and "Keychain" in deps.lines[0]
    assert SECRET not in "\n".join(deps.lines)


def test_setup_flags_write_config(ready, root):
    deps = make_deps(root)
    cli.main(["setup", "--ack-consent", "--local-default", "on"], deps)
    cfg = config.load()
    assert cfg.consent_ack and cfg.local_only_default


def test_setup_prints_one_line_per_check(ready, root):
    deps = make_deps(root)
    assert cli.main(["setup"], deps) == 0
    assert len(deps.lines) == 8 and all(l.startswith("✓") for l in deps.lines)


def test_setup_old_macos_exits_nonzero_no_traceback(ears_home, root):
    deps = make_deps(root, setup_env=make_env(root, mac_version=lambda: "12.6"))
    assert cli.main(["setup"], deps) == 1
    assert len(deps.lines) == 1 and deps.lines[0].startswith("✗")


# --- daemon wiring -----------------------------------------------------------


def test_daemon_wiring_shares_one_whisper_server(ready, root, fake_keyring):
    keys.set("elevenlabs", SECRET)
    gets = []
    real_get = keys.get
    got = {}

    async def fake_run(session, mode, local_only, capture_cmd, make_provider, **kw):
        got.update(session=session, mode=mode, local=local_only, cmd=capture_cmd, kw=kw)
        a, b = make_provider("whisper_local"), make_provider("whisper_local")
        got["a"], got["b"] = a, b
        got["el"] = make_provider("elevenlabs")
        got["has"] = (kw["has_key"]("elevenlabs"), kw["has_key"]("whisper_local"))
        return 7

    closed = []

    class Args:
        session = str(ready / "sessions" / "a")
        mode = "meeting"
        local = False

    orig = cli.build_wiring

    def spy(cfg, local_only, get_key=keys.get, session=None):
        mp, hk, server = orig(cfg, local_only, lambda p: gets.append(p) or real_get(p), session)
        assert server.log_path == Path(Args.session) / "whisper-server.log"
        real_close = server.close

        async def close():
            closed.append(1)
            await real_close()

        server.close = close
        got["server"] = server
        return mp, hk, server

    import ears.cli as c
    c.build_wiring = spy
    try:
        rc = cli.cmd_daemon(Args, make_deps(root), run=fake_run)
    finally:
        c.build_wiring = orig
    assert rc == 7
    a, b, server = got["a"], got["b"], got["server"]
    assert isinstance(a, LocalLive) and a._server is server and b._server is server
    assert a._owns_server is False and b._owns_server is False
    assert got["kw"]["whisper"] is server
    assert got["cmd"] == [str(ready / "bin" / "ears-capture"), "--sources", "system"]
    assert got["local"] is False and got["has"] == (True, False)
    assert got["el"]._key == SECRET
    assert gets == ["elevenlabs"]  # keychain read once
    assert closed == [1]
    assert server.model_path == ready / "models" / "ggml-large-v3-turbo-q5_0.bin"


def test_daemon_closes_server_when_run_raises(ready, root, fake_keyring):
    closed = []
    orig = cli.build_wiring

    def spy(cfg, local_only, get_key=keys.get, session=None):
        mp, hk, server = orig(cfg, local_only, get_key, session)

        async def close():
            closed.append(1)

        server.close = close
        return mp, hk, server

    async def boom(*a, **k):
        raise RuntimeError("x")

    cli.build_wiring = spy
    try:
        class Args:
            session = str(ready / "sessions" / "a")
            mode = "both"
            local = True

        with pytest.raises(RuntimeError):
            cli.cmd_daemon(Args, make_deps(root), run=boom)
    finally:
        cli.build_wiring = orig
    assert closed == [1]


def test_local_only_daemon_never_reads_keychain(ready):
    def get(p):
        pytest.fail("keychain read in local mode")

    mp, has_key, server = cli.build_wiring(config.Config(), True, get)
    assert has_key("elevenlabs") is False


def test_logging_pins_http_loggers_at_info():
    for n in ("websockets", "httpx"):
        logging.getLogger(n).setLevel(logging.DEBUG)
    cli.configure_logging()
    for n in ("websockets", "httpx", "httpcore"):
        assert logging.getLogger(n).getEffectiveLevel() >= logging.INFO


def test_stop_no_sigkill_when_pid_reused_during_wait(ready, root):
    write_state(ready / "sessions" / "a")
    sent, groups = [], []
    cmd = {"v": None}

    def kill(pid, sig):
        sent.append(sig)
        cmd["v"] = "vim /x/claude-ears/foo"  # the daemon died and the pid was reused

    deps = make_deps(root, kill=kill, killpg=lambda p, s: groups.append(p),
                     proc_command=lambda pid: cmd["v"] or ours_cmd())
    assert cli.main(["stop"], deps) == 0
    assert sent == [signal.SIGTERM] and groups == []
    assert state.read().stopped_at is not None
    assert deps.clock.t - NOW < 5


def test_stop_zombie_counts_as_exited(ready, root):
    write_state(ready / "sessions" / "a")
    sent = []

    def kill(pid, sig):
        sent.append(sig)

    deps = make_deps(root, kill=kill, proc_command=lambda pid: "(python) <defunct>")
    cli.main(["stop"], deps)  # zombie: not ours from the start -> stale state
    assert sent == [] and state.read().stopped_at is not None


@pytest.mark.parametrize("running,recorded,ours", [
    ("2026-12-16-1030-2", "2026-12-16-1030", False),
    ("2026-12-16-1030", "2026-12-16-1030", True),
    ("2026-12-16-1030", "2026-12-16-1030-2", False),
    ("/h/Application Support/ears/s", "/h/Application Support/ears/s", True),
    ("/h/Application Support/ears/s", "/h/Application", False),
    ("/h/it's here/s", "/h/it's here/s", True),
    ('/h/a "q" b/s', '/h/a "q" b/s', True),
])
def test_is_ours_compares_session_exactly(ears_home, root, running, recorded, ours):
    def full(x):
        return x if x.startswith("/h/") else f"/h/sessions/{x}"

    s = state.State(pid=1, session=full(recorded), started_at=NOW)
    # ps joins argv with plain spaces
    cmd = f"/v/python -P -m ears.cli daemon --session {full(running)} --mode both"
    deps = make_deps(root, proc_command=lambda pid: cmd)
    assert cli._is_ours(s, deps) is ours


def test_start_spawn_puts_mode_right_after_session(ready, root):
    deps = make_deps(root)
    cli.main(["start", "--local"], deps)
    cmd = deps.spawned[0][0]
    i = cmd.index("--session")
    assert cmd[i + 2] == "--mode"


def test_ps_failure_is_unknown_not_exited(ready, root):
    sess = ready / "sessions" / "a"
    write_state(sess)
    sent, groups = [], []
    cmd = {"v": ours_cmd()}

    def kill(pid, sig):
        sent.append(sig)
        cmd["v"] = None  # ps starts failing

    deps = make_deps(root, kill=kill, killpg=lambda p, s: groups.append(p),
                     proc_command=lambda pid: cmd["v"])
    assert cli.main(["stop"], deps) == 1
    assert deps.clock.t - NOW >= 35  # kept waiting
    assert groups == []  # cannot verify ownership: no SIGKILL
    assert state.read().stopped_at is None
    assert "could not confirm" in deps.lines[-1].lower()


def test_ps_failure_before_stop_is_not_stale(ready, root):
    write_state(ready / "sessions" / "a")
    deps = make_deps(root, proc_command=lambda pid: None)
    assert cli.main(["stop"], deps) == 1
    assert state.read().stopped_at is None and "could not confirm" in deps.lines[-1].lower()
    deps = make_deps(root, proc_command=lambda pid: None)
    assert cli.main(["start"], deps) == 1 and deps.spawned == []  # no second daemon


def test_ps_called_by_absolute_path(monkeypatch):
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)

        class R:
            returncode = 0
            stdout = "x\n"

        return R()

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    assert cli._ps_command(123) == "x"
    assert seen[0][0] == "/bin/ps"


def test_unconfirmed_message_has_pid_and_manual_step(ready, root):
    write_state(ready / "sessions" / "a")
    pid = state.read().pid
    deps = make_deps(root, proc_command=lambda p: None)
    assert cli.main(["stop"], deps) == 1
    msg = deps.lines[-1]
    assert f"ps -p {pid}" in msg
    assert str(ready / "state.json") in msg and "delete" in msg


def test_status_marks_unverified_when_ps_fails(ready, root):
    write_state(ready / "sessions" / "a")
    deps = make_deps(root, proc_command=lambda p: None)
    assert cli.main(["status"], deps) == 0
    assert "REC" in deps.lines[0] and "(unverified)" in deps.lines[0]
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert "(unverified)" not in deps.lines[0]


NO_OWNER = "This chat is not receiving the transcript: run /listen attach."


def test_start_session_id_sets_owner_without_pending_claim(ready, root):
    deps = make_deps(root)
    assert cli.main(["start", "--session-id=0b6f-AB_12"], deps) == 0
    assert state.read().owner == "0b6f-AB_12"
    assert NO_OWNER not in deps.lines


def test_start_session_id_wins_over_pending_and_consumes_it(ready, root):
    state.note_listen_prompt("from-hook", NOW - 5)
    deps = make_deps(root)
    assert cli.main(["start", "mic", "--session-id", "explicit"], deps) == 0
    assert state.read().owner == "explicit"
    assert not (ready / "pending_owner.json").exists()


@pytest.mark.parametrize("sid", ["", "${CLAUDE_SESSION_ID}", "a b", "x;rm"])
def test_start_bad_session_id_falls_back_to_hook_claim(ready, root, sid):
    state.note_listen_prompt("from-hook", NOW - 5)
    deps = make_deps(root)
    assert cli.main(["start", f"--session-id={sid}"], deps) == 0
    assert state.read().owner == "from-hook"


def test_start_without_owner_says_run_attach(ready, root):
    state.note_listen_prompt("too-old", NOW - 600)  # claim window passed during setup
    deps = make_deps(root)
    assert cli.main(["start", "mic"], deps) == 0
    assert state.read().owner is None
    assert deps.lines[-1] == NO_OWNER


def test_attach_with_session_id(ears_home, root):
    write_state(ears_home / "sessions" / "a")
    deps = make_deps(root)
    assert cli.main(["attach", "--session-id=chat-2"], deps) == 0
    assert state.read().attached == ["chat-2"]


def test_status_credit_line_counts_last_30_days(ears_home, root):
    (ears_home / "usage.json").write_text(json.dumps({"entries": {"elevenlabs": [
        [NOW - 100, 37 * 60.0], [NOW - 40 * 86400, 600.0]]}}))
    write_state(ears_home / "sessions" / "a", mode="mic")
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert deps.lines[-1] == "elevenlabs: 37 of 150 free min used (last 30 days)"


def test_status_credit_line_skipped_when_local_only(ears_home, root):
    write_state(ears_home / "sessions" / "a", mode="mic", local_only=True)
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert not any("free min" in l for l in deps.lines)
    config.save(config.Config(local_only_default=True))
    deps = make_deps(root, alive=lambda pid: False)
    cli.main(["status"], deps)
    assert deps.lines == ["Not recording."]


def _status_on_first_sleep(deps, sources):
    real_sleep = deps.sleep

    def sleep(s):
        s_ = state.read()
        if s_ is not None:
            (Path(s_.session) / "status.json").write_text(json.dumps({"sources": sources}))
        real_sleep(s)

    deps.sleep = sleep


def test_start_wait_ends_once_every_source_has_an_engine(ready, root):
    deps = make_deps(root)
    _status_on_first_sleep(deps, {"mic": {"engine": "elevenlabs"},
                                  "system": {"engine": "elevenlabs"}})
    assert cli.main(["start", "both", "--session-id=s"], deps) == 0
    assert deps.clock.t - NOW < 0.5  # not the whole EARLY_WAIT
    assert deps.lines[0].startswith("● REC")


def test_start_wait_continues_while_a_source_has_no_engine(ready, root):
    deps = make_deps(root)
    _status_on_first_sleep(deps, {"mic": {"engine": "elevenlabs"}, "system": {"engine": None}})
    assert cli.main(["start", "both", "--session-id=s"], deps) == 0
    assert deps.clock.t - NOW >= cli.EARLY_WAIT


def test_status_shows_ledger_notice_when_not_recording(ears_home, root):
    (ears_home / "usage.json").write_text("{corrupt")
    deps = make_deps(root, alive=lambda pid: False)
    cli.main(["status"], deps)
    assert deps.lines[0] == "Not recording."
    assert any("unreadable" in l for l in deps.lines)


# --- live answers -----------------------------------------------------------------------

LAUNCH = ('claude --dangerously-load-development-channels plugin:ears@ears '
          '--permission-mode manual '
          '--disallowedTools "Bash Edit Write NotebookEdit WebFetch WebSearch Monitor"')
NOT_CONNECTED = ("live answers: on (no meeting window connected; start one in another terminal "
                 f"with: {LAUNCH} — it only answers, so keep running /listen in an ordinary window)")


def heartbeat(home, age, pid=777, **extra):
    (home / "channel.json").write_text(json.dumps({"pid": pid, "started_at": NOW - 100,
                                                   "heartbeat": NOW - age, **extra}))


def test_launch_command_constant():
    assert cli.LIVE_LAUNCH == LAUNCH


def test_start_sets_live_from_config(ready, root):
    deps = make_deps(root)
    assert cli.main(["start", "mic"], deps) == 0
    assert state.read().live is True
    write_state(ready / "sessions" / "x", stopped_at=NOW)
    cfg = config.load()
    cfg.live_answers = "off"
    config.save(cfg)
    deps = make_deps(root)
    assert cli.main(["start", "mic"], deps) == 0
    assert state.read().live is False


def test_start_output_unchanged_by_live_answers(ready, root):
    deps = make_deps(root)
    cli.main(["start", "mic"], deps)
    assert not any("live answers" in l for l in deps.lines)


def test_live_on_off_toggles_this_recording(ears_home, root):
    write_state(ears_home / "sessions" / "a")
    deps = make_deps(root)
    assert cli.main(["live", "off"], deps) == 0
    assert state.read().live is False
    assert deps.lines == ["Live answers turned off for this recording.",
                          "live answers: off (turn on with /listen live on)"]
    deps = make_deps(root)
    assert cli.main(["live", "on"], deps) == 0
    assert state.read().live is True
    assert deps.lines == ["Live answers turned on for this recording.", NOT_CONNECTED]


def test_live_without_argument_shows_the_line(ears_home, root):
    write_state(ears_home / "sessions" / "a")
    heartbeat(ears_home, age=3)
    deps = make_deps(root)
    assert cli.main(["live"], deps) == 0
    assert deps.lines == ["live answers: on (connected)"]
    assert state.read().live is True


def test_live_when_not_recording(ears_home, root):
    deps = make_deps(root)
    assert cli.main(["live", "on"], deps) == 1
    assert deps.lines == ["Not recording. Live answers are switched per recording: run /listen first."]
    write_state(ears_home / "sessions" / "a", stopped_at=NOW - 5)
    deps = make_deps(root)
    assert cli.main(["live", "on"], deps) == 1
    assert state.read().live is True  # untouched


def test_live_rejects_other_values(ears_home, root):
    write_state(ears_home / "sessions" / "a")
    with pytest.raises(SystemExit):
        cli.main(["live", "maybe"], make_deps(root))


@pytest.mark.parametrize("age,alive,connected", [
    (3, True, True), (15, True, True), (16, True, False), (3, False, False)])
def test_status_live_line_uses_heartbeat(ears_home, root, age, alive, connected):
    write_state(ears_home / "sessions" / "a", mode="mic")
    heartbeat(ears_home, age=age)
    deps = make_deps(root, alive=lambda pid: pid != 777 or alive)
    cli.main(["status"], deps)
    assert deps.lines[1] == ("live answers: on (connected)" if connected else NOT_CONNECTED)


def test_status_live_line_without_heartbeat_file_or_corrupt(ears_home, root):
    write_state(ears_home / "sessions" / "a", mode="mic")
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert deps.lines[1] == NOT_CONNECTED
    (ears_home / "channel.json").write_text("{nope")
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert deps.lines[1] == NOT_CONNECTED


def test_status_live_off_and_trigger_mode(ears_home, root):
    write_state(ears_home / "sessions" / "a", mode="mic", live=False)
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert deps.lines[1] == "live answers: off (turn on with /listen live on)"
    state.update(lambda s: setattr(s, "live", True) or s)
    (ears_home / "config.toml").write_text('live_answers = "trigger"\n')
    heartbeat(ears_home, age=1)
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert deps.lines[1] == "live answers: on, wake word only (connected)"


def test_status_live_line_names_the_meeting_folder(ears_home, root):
    from pathlib import Path

    write_state(ears_home / "sessions" / "a", mode="mic")
    heartbeat(ears_home, age=2, cwd=str(Path.home() / "Documents" / "shop"))
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert deps.lines[1] == "live answers: on (connected · folder ~/Documents/shop)"
    heartbeat(ears_home, age=2, cwd="/srv/meetings")
    deps = make_deps(root)
    cli.main(["live"], deps)
    assert deps.lines == ["live answers: on (connected · folder /srv/meetings)"]
    for bad in (None, 5, "/x\nfake line", ""):
        heartbeat(ears_home, age=2, cwd=bad)
        deps = make_deps(root)
        cli.main(["live"], deps)
        assert deps.lines == ["live answers: on (connected)"], bad


def test_status_not_recording_has_no_live_line(ears_home, root):
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert not any("live answers" in l for l in deps.lines)


def test_plugin_manifest_declares_the_channel():
    manifest = json.loads((Path(cli.__file__).resolve().parents[3] / ".claude-plugin"
                           / "plugin.json").read_text())
    assert manifest["mcpServers"] == {"ears": {"command": "${CLAUDE_PLUGIN_ROOT}/bin/ears-channel"}}
    assert manifest["channels"] == [{"server": "ears"}]


def test_listen_command_allows_live_tokens():
    text = (Path(cli.__file__).resolve().parents[3] / "commands" / "listen.md").read_text()
    assert "`live`" in text and "`on`" in text and "`off`" in text
    assert "bin/ears live" in text


def test_readme_shows_the_same_launch_command():
    text = (Path(cli.__file__).resolve().parents[3] / "README.md").read_text()
    assert cli.LIVE_LAUNCH in text



def test_docs_say_to_run_listen_in_an_ordinary_window():
    root = Path(cli.__file__).resolve().parents[3]
    readme = (root / "README.md").read_text()
    assert "in that window or another one" not in readme
    assert "ordinary Claude Code window" in readme
    assert "ordinary Claude Code window" in (root / "skills" / "listen" / "SKILL.md").read_text()
    assert "ordinary Claude Code window" in (root / "commands" / "listen.md").read_text()


def test_status_shows_cloud_audio_sent_this_session(ears_home, root):
    sess = ears_home / "sessions" / "a"
    write_state(sess)
    (sess / "status.json").write_text(json.dumps({"sources": {
        "mic": {"engine": "elevenlabs", "audio_s": 720.4, "cloud_s": 42.2, "speech_only": True},
        "system": {"engine": "elevenlabs", "audio_s": 720.0, "cloud_s": 720.0,
                   "speech_only": False}}}))
    deps = make_deps(root)
    assert cli.main(["status"], deps) == 0
    assert deps.lines == [
        "● REC 00:42:10 · mic: elevenlabs · meeting: elevenlabs",
        NOT_CONNECTED,
        "sent to the cloud this session: mic 0:42 of 12:00 (speech only) · "
        "meeting 12:00 of 12:00 (all audio)",
        CREDIT0,
    ]


def test_status_without_cloud_audio_has_no_sent_line(ears_home, root):
    sess = ears_home / "sessions" / "a"
    write_state(sess)
    (sess / "status.json").write_text(json.dumps({"sources": {
        "mic": {"engine": "whisper_local", "audio_s": 60.0, "cloud_s": 0.0, "speech_only": True},
        "system": {"engine": "whisper_local"}}}))
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert not any("sent to the cloud" in l for l in deps.lines)


# --- pause / resume (0.4) -----------------------------------------------------------------


def test_pause_and_resume_switch_state_and_poke_the_daemon(ears_home, root):
    write_state(ears_home / "sessions" / "a", features=["pause"])
    sent = []
    deps = make_deps(root, kill=lambda pid, sig: sent.append((pid, sig)))
    assert cli.main(["pause"], deps) == 0
    s = state.read()
    assert s.paused is True and s.paused_at == NOW
    assert sent == [(4242, signal.SIGUSR1)]
    assert deps.lines[0].startswith("⏸ Paused")
    deps = make_deps(root, kill=lambda pid, sig: sent.append((pid, sig)))
    assert cli.main(["pause"], deps) == 0
    assert deps.lines == ["Already paused. Resume with /listen resume."]
    deps = make_deps(root, kill=lambda pid, sig: sent.append((pid, sig)))
    assert cli.main(["resume"], deps) == 0
    assert state.read().paused is False and state.read().paused_at is None
    assert deps.lines[0].startswith("● Resumed")
    assert len(sent) == 2
    deps = make_deps(root)
    assert cli.main(["resume"], deps) == 0
    assert deps.lines == ["Not paused."]


def test_pause_when_not_recording(ears_home, root):
    deps = make_deps(root)
    assert cli.main(["pause"], deps) == 1
    assert deps.lines == ["Not recording."]
    write_state(ears_home / "sessions" / "a", stopped_at=NOW - 5)
    deps = make_deps(root)
    assert cli.main(["resume"], deps) == 1
    assert state.read().paused is False


def test_pause_refused_for_a_recording_started_by_an_older_ears(ears_home, root):
    # review I6: an older daemon has no SIGUSR1 handler, and the signal would end it
    write_state(ears_home / "sessions" / "a")  # no features: written by an older ears
    sent = []
    deps = make_deps(root, kill=lambda pid, sig: sent.append((pid, sig)))
    assert cli.main(["pause"], deps) == 1
    assert deps.lines == [cli.OLD_DAEMON]
    assert cli.OLD_DAEMON == ("This recording was started by an older ears; stop and start it "
                              "again to use pause.")
    assert sent == [] and state.read().paused is False


def test_pause_while_the_daemon_is_starting_is_applied_without_a_signal(ears_home, root):
    write_state(ears_home / "sessions" / "a", features=[])  # handler not installed yet
    sent = []
    deps = make_deps(root, kill=lambda pid, sig: sent.append((pid, sig)))
    assert cli.main(["pause"], deps) == 0
    assert state.read().paused is True and sent == []  # the daemon reads it when ready


def test_start_writes_an_empty_feature_list(ready, root):
    deps = make_deps(root)
    assert cli.main(["start"], deps) == 0
    assert state.read().features == []


def test_start_never_clobbers_features_the_daemon_already_wrote(ready, root):
    # re-review: the daemon may announce "pause" before start writes state.json
    def spawn(cmd, **kw):
        sess = cmd[cmd.index("--session") + 1]
        state.write(state.State(pid=4242, session=sess, started_at=NOW, features=["pause"]))
        return type("P", (), {"pid": 4242, "poll": lambda self: None})()

    deps = make_deps(root, spawn=spawn)
    assert cli.main(["start"], deps) == 0
    assert state.read().features == ["pause"]


def test_daemon_ignores_sigusr1_before_anything_else(ready, root, monkeypatch):
    seen = {}

    def spy(*a, **k):
        seen["usr1"] = signal.getsignal(signal.SIGUSR1)
        raise RuntimeError("stop here")

    old = signal.getsignal(signal.SIGUSR1)
    monkeypatch.setattr(cli, "build_wiring", spy)

    class Args:
        session = str(ready / "sessions" / "a")
        mode = "both"
        local = True

    try:
        with pytest.raises(RuntimeError):
            cli.cmd_daemon(Args, make_deps(root))
    finally:
        signal.signal(signal.SIGUSR1, old)
    assert seen["usr1"] == signal.SIG_IGN


def test_status_shows_paused(ears_home, root):
    write_state(ears_home / "sessions" / "a", mode="mic", paused=True, paused_at=NOW - 65)
    deps = make_deps(root)
    cli.main(["status"], deps)
    assert deps.lines[0].endswith("· paused for 00:01:05")


def test_planned_engines_with_mic_on_this_mac():
    cfg = config.Config(mic_local=True)
    assert cli.planned_engines(cfg, "both", False, lambda p: True) == {
        "mic": "whisper_local", "system": "elevenlabs"}
    assert cli.planned_engines(cfg, "meeting", False, lambda p: True) == {"system": "elevenlabs"}
