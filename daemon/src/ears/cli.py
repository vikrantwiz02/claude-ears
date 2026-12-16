"""`ears` command line: start, stop, status, attach, live, pause, resume, setup, api (for
the ears app), daemon (internal)."""

import argparse
import asyncio
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ears import audio_store, config, keys, paths, state
from ears import setup as setup_mod

CONSENT = ("You are recording other people. Get their consent. With a cloud service "
           "selected, their voices are sent to {service}.")
CONSENT_LOCAL = "You are recording other people. Get their consent."
EARLY_WAIT = 3.0  # s start() watches for an immediate failure (permission denied...)
STOP_WAIT = 35.0
KILL_WAIT = 5.0


def _unconfirmed(s: "state.State") -> str:
    return (f"Could not confirm the recorder stopped (ps failed). Check with `ps -p {s.pid}`; "
            f"if it isn't ears, delete {paths.home() / 'state.json'}. "
            "Otherwise run /listen stop again.")


# A dedicated "meeting window": loads the ears channel; tools that act are switched off.
LIVE_LAUNCH = ('claude --dangerously-load-development-channels plugin:ears@ears '
               '--permission-mode manual '
               '--disallowedTools "Bash Edit Write NotebookEdit WebFetch WebSearch Monitor"')
CHANNEL_FRESH = 15.0  # s: a channel.json heartbeat this recent means a chat is connected
SOURCES = {"mic": "mic", "meeting": "system", "both": "mic,system"}
NO_OWNER = "This chat is not receiving the transcript: run /listen attach."
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def session_id_arg(value: str | None) -> str | None:
    """The Claude Code session id passed by /listen (${CLAUDE_SESSION_ID}), if it looks
    like one; an empty or unsubstituted value means "use the hook's claim instead"."""
    return value if value and _SESSION_ID.fullmatch(value) else None
SOURCE_LABELS = {"mic": "mic", "system": "meeting"}


def _ps_command(pid: int) -> str | None:
    """The process's command line; "" if there is no such process; None if ps itself failed."""
    try:
        r = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True,
                           text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else ""


@dataclass
class Deps:
    """Everything with an outside effect, replaceable in tests."""

    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    spawn: Callable[..., object] = subprocess.Popen
    alive: Callable[[int], bool] = state._pid_alive
    kill: Callable[[int, int], None] = os.kill
    proc_command: Callable[[int], str | None] = _ps_command
    killpg: Callable[[int, int], None] = os.killpg
    setup_env: setup_mod.Env = field(default_factory=setup_mod.Env)
    out: Callable[[str], None] = print


def elapsed(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _read_status(session: str) -> dict:
    import json

    try:
        d = json.loads((Path(session) / "status.json").read_text())
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _is_ours(s: state.State, deps: Deps) -> bool:
    """The recorded pid is alive and is this session's `ears.cli daemon` (pids get
    reused; a zombie shows no such command line, so it counts as exited)."""
    if not deps.alive(s.pid):
        return False
    cmd = deps.proc_command(s.pid)
    if not cmd:
        return False
    # ps joins argv with plain spaces, so match the raw text. The spawn always puts
    # `--mode` right after the session, which pins where the session path ends.
    return "ears.cli daemon" in cmd and f" --session {s.session} --mode " in f" {cmd} "


def _unknown(s: state.State, deps: Deps) -> bool:
    """Alive, but ps failed: ownership cannot be told either way."""
    return deps.alive(s.pid) and deps.proc_command(s.pid) is None


def _live(s: state.State | None, deps: Deps) -> bool:
    return s is not None and s.stopped_at is None and (_is_ours(s, deps) or _unknown(s, deps))


def planned_engines(cfg: config.Config, mode: str, local: bool, has_key: Callable[[str], bool]) -> dict:
    engine = "whisper_local"
    if not local and not cfg.local_only_default:
        for p in cfg.providers:
            if p != "whisper_local" and has_key(p):
                engine = p
                break
    return {src: ("whisper_local" if src == "mic" and cfg.mic_local else engine)
            for src in SOURCES[mode].split(",")}


def _engine_line(engines: dict[str, str]) -> str:
    return " · ".join(f"{SOURCE_LABELS[s]}: {e}" for s, e in engines.items())


# --- start -------------------------------------------------------------------


def cmd_start(args, deps: Deps) -> int:
    out = deps.out
    s = state.read()
    if _live(s, deps):
        out(f"Already recording ({elapsed(deps.now() - s.started_at)}). Use /listen stop.")
        return 1

    cfg = config.load()
    warning = config.last_warning()
    failing = [c for c in setup_mod.checks(deps.setup_env, local=args.local, permissions=False, cfg=cfg)
               if not c.ok]
    if failing:
        out(f"SETUP_NEEDED: {failing[0].message}")
        return 3

    local = args.local or cfg.local_only_default
    cache: dict[str, bool] = {}

    def has_key(p: str) -> bool:
        if p not in cache:
            cache[p] = bool(deps.setup_env.get_key(p))
        return cache[p]

    engines = planned_engines(cfg, args.mode, local, has_key)
    try:
        audio_store.cleanup(paths.home(), cfg.audio_retention_days, deps.now())
    except Exception:
        pass

    now = deps.now()
    session = paths.new_session_dir(datetime.fromtimestamp(now))
    claimed = state.claim_owner(now)  # always consume the hook's pending claim
    owner = session_id_arg(args.session_id) or claimed
    cmd = [sys.executable, "-P", "-m", "ears.cli", "daemon", "--session", str(session),
           "--mode", args.mode]
    if local:
        cmd.append("--local")
    log = open(session / "earsd.log", "ab")
    try:
        proc = deps.spawn(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                          start_new_session=True, cwd=str(session))
    finally:
        log.close()
    state.write_new(state.State(pid=proc.pid, session=str(session), started_at=now,
                                mode=args.mode, local_only=local, owner=owner,
                                live=cfg.live_answers != "off", features=[]))

    error = _watch_start(proc, session, deps, SOURCES[args.mode].split(","))
    if error:
        out(f"Could not start recording: {error}")
        return 1

    out(f"● REC {session} · {_engine_line(engines)}")
    if warning:
        out(f"Note: {warning}")
    if args.mode in ("meeting", "both") and not cfg.consent_ack:
        if local:
            out(CONSENT_LOCAL)
        else:
            out(CONSENT.format(service=keys.display_name(engines["system"])))
    if owner is None:
        out(NO_OWNER)
    return 0


def _engines_up(status: dict, sources: list[str]) -> bool:
    srcs = status.get("sources")
    if not isinstance(srcs, dict):
        return False
    return all(isinstance(srcs.get(src), dict) and srcs[src].get("engine") for src in sources)


def _watch_start(proc, session: Path, deps: Deps, sources: list[str]) -> str | None:
    """Wait until every source has an engine (at most EARLY_WAIT s); return the
    error if the daemon fails right away."""
    deadline = deps.now() + EARLY_WAIT
    while True:
        code = proc.poll()  # poll the process first, then read what it recorded
        s = state.read()
        status = _read_status(str(session))
        err = (s.error if s else None) or status.get("error")
        msg = None
        if err and code in setup_mod.PERMISSION_EXIT_CODES:
            # exit 2 is also what Python/argparse use: trust it only with a recorded error
            msg = setup_mod.permission_fix(code, deps.setup_env.term_program())
        elif err:
            msg = str(err)
        elif code is not None or (s is not None and s.stopped_at is not None):
            msg = f"The recorder exited right away. See {session / 'earsd.log'}."
        if msg:
            state.update(lambda st: _stopped(st, deps.now(), msg))
            return msg
        if deps.now() >= deadline or _engines_up(status, sources):
            return None
        deps.sleep(0.1)


def _stopped(s: state.State, now: float, error: str | None = None) -> state.State:
    if s.stopped_at is None:
        s.stopped_at = now
    if error and not s.error:
        s.error = error
    return s


# --- stop / status / attach ----------------------------------------------------


def cmd_stop(args, deps: Deps) -> int:
    out = deps.out
    s = state.read()
    if s is None:
        out("Not recording.")
        return 0
    transcript = Path(s.session) / "transcript.md"
    if not _is_ours(s, deps):
        if s.stopped_at is None and _unknown(s, deps):
            out(_unconfirmed(s))
            return 1
        if s.stopped_at is None:  # stale state after a crash (or a reused pid)
            state.update(lambda st: _stopped(st, deps.now()))
        out("Not recording.")
        return 0
    try:
        deps.kill(s.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    _wait_exit(s, STOP_WAIT, deps)
    if _is_ours(s, deps):  # verified again right before the kill
        try:
            deps.killpg(s.pid, signal.SIGKILL)  # the daemon leads its group: whisper-server too
        except ProcessLookupError:
            pass
        _wait_exit(s, KILL_WAIT, deps)
    if _is_ours(s, deps):
        out(f"■ Stopped. Transcript: {transcript}")
        out("The recorder is still running and could not be ended; run /listen stop again.")
        return 1
    if _unknown(s, deps):
        out(_unconfirmed(s))
        return 1
    state.update(lambda st: _stopped(st, deps.now()))  # no-op if the daemon already did
    out(f"■ Stopped. Transcript: {transcript}")
    return 0


def _wait_exit(s: state.State, seconds: float, deps: Deps) -> None:
    """Wait while the recorder runs or cannot be checked (a failed ps is not an exit)."""
    deadline = deps.now() + seconds
    while (_is_ours(s, deps) or _unknown(s, deps)) and deps.now() < deadline:
        deps.sleep(0.2)


def _credit_lines(local: bool, deps: Deps) -> list[str]:
    """`<provider>: N of M free min used (last 30 days)` per cloud provider in use."""
    if local:
        return []
    from ears import credit

    try:
        cfg = config.load()
        ledger = credit.Ledger(clock=deps.now)
    except Exception:
        return []
    lines = []
    for p in cfg.providers:
        limit = ledger.trial_minutes(p) if p in setup_mod.CLOUD_PROVIDERS else None
        if limit is None:
            continue
        span = "total" if credit.DEFAULTS.get(p, {}).get("period") == "once" else "last 30 days"
        lines.append(f"{p}: {ledger.used_minutes(p):.0f} of {limit:.0f} free min used ({span})")
    if lines and ledger.notice():
        lines.append(ledger.notice())  # e.g. usage.json unreadable
    return lines


def _mmss(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    return f"{s // 60}:{s % 60:02d}"


def _sent_line(sources: dict, order: list[str]) -> str | None:
    """How much audio went to cloud engines this session (what the free minutes pay
    for), per source; None while nothing was sent."""
    parts = []
    for src in order:
        info = sources.get(src)
        if not isinstance(info, dict):
            continue
        cloud, audio = info.get("cloud_s"), info.get("audio_s")
        if not isinstance(cloud, (int, float)) or not isinstance(audio, (int, float)) or cloud <= 0:
            continue
        how = "speech only" if info.get("speech_only") else "all audio"
        parts.append(f"{SOURCE_LABELS[src]} {_mmss(cloud)} of {_mmss(audio)} ({how})")
    return "sent to the cloud this session: " + " · ".join(parts) if parts else None


def cmd_status(args, deps: Deps) -> int:
    out = deps.out
    s = state.read()
    if not _live(s, deps):
        out("Not recording.")
        if s is not None and s.error:
            out(s.error)
        for line in _credit_lines(config.load().local_only_default, deps):
            out(line)
        return 0
    status = _read_status(s.session)
    sources = status.get("sources") if isinstance(status.get("sources"), dict) else {}
    parts = []
    for src in SOURCES.get(s.mode, "mic,system").split(","):
        info = sources.get(src)
        engine = info.get("engine") if isinstance(info, dict) else None
        parts.append(f"{SOURCE_LABELS[src]}: {engine or 'starting'}")
    mark = " (unverified)" if _unknown(s, deps) else ""
    if s.paused:
        since = f" for {elapsed(deps.now() - s.paused_at)}" if s.paused_at else ""
        parts.append(f"paused{since}")
    out(f"● REC{mark} {elapsed(deps.now() - s.started_at)} · " + " · ".join(parts))
    out(_live_line(s, deps))
    warnings = status.get("warnings")
    for w in warnings if isinstance(warnings, list) else []:
        out(str(w))
    err = s.error or status.get("error")
    if err:
        out(str(err))
    sent = _sent_line(sources, SOURCES.get(s.mode, "mic,system").split(","))
    if sent:
        out(sent)
    for line in _credit_lines(s.local_only, deps):
        out(line)
    return 0


def cmd_attach(args, deps: Deps) -> int:
    s = state.read()
    if s is None or not state.context_active(s, deps.now()):
        deps.out("No recording to attach to. Run /listen first.")
        return 1
    sid = session_id_arg(args.session_id)
    if sid:  # the hook also attaches on "/listen attach"; this works without it
        state.attach(sid)
    deps.out(f"Attached this session to {s.session}.")
    return 0


# --- live answers ---------------------------------------------------------------


def _channel(deps: Deps) -> dict | None:
    """The heartbeat of a live-answer chat's channel server, if it is recent."""
    import json

    try:
        d = json.loads((paths.home() / "channel.json").read_text())
        beat, pid = d["heartbeat"], d["pid"]
        if not isinstance(pid, int) or isinstance(pid, bool) or not isinstance(beat, (int, float)):
            return None
    except Exception:
        return None
    return d if 0 <= deps.now() - beat <= CHANNEL_FRESH and deps.alive(pid) else None


def _folder(d: dict) -> str | None:
    """The meeting window's folder from its heartbeat, with ~ for the home folder."""
    cwd = d.get("cwd")
    if not isinstance(cwd, str) or not cwd or any(c in cwd for c in "\r\n"):
        return None
    home = os.path.expanduser("~")
    if cwd == home or cwd.startswith(home.rstrip("/") + "/"):
        return "~" + cwd[len(home.rstrip("/")):]
    return cwd


def _live_line(s: state.State, deps: Deps) -> str:
    if not s.live:
        return "live answers: off (turn on with /listen live on)"
    mode = ", wake word only" if config.load().live_answers == "trigger" else ""
    d = _channel(deps)
    if d is not None:
        folder = _folder(d)
        return f"live answers: on{mode} (connected{f' · folder {folder}' if folder else ''})"
    return (f"live answers: on{mode} (no meeting window connected; start one in another terminal "
            f"with: {LIVE_LAUNCH} — it only answers, so keep running /listen in an ordinary window)")


def cmd_live(args, deps: Deps) -> int:
    out = deps.out
    s = state.read()
    if not _live(s, deps):
        out("Not recording. Live answers are switched per recording: run /listen first.")
        return 1
    if args.value is not None:
        on = args.value == "on"
        s = state.update(lambda st: setattr(st, "live", on) or st) or s
        out(f"Live answers turned {args.value} for this recording.")
    out(_live_line(s, deps))
    return 0


# --- pause / resume ------------------------------------------------------------


OLD_DAEMON = "This recording was started by an older ears; stop and start it again to use pause."


def can_signal(s: state.State, deps: Deps) -> bool:
    """SIGUSR1 is safe: the daemon is ours and has its handler installed (the default
    action of SIGUSR1 ends a process)."""
    return "pause" in (s.features or []) and _is_ours(s, deps)


def _set_pause(on: bool, deps: Deps) -> int:
    out = deps.out
    s = state.read()
    if not _live(s, deps):
        out("Not recording.")
        return 1
    if s.features is None:
        out(OLD_DAEMON)
        return 1
    if s.paused == on:
        out("Already paused. Resume with /listen resume." if on else "Not paused.")
        return 0
    now = deps.now()

    def flip(st: state.State) -> state.State:
        st.paused, st.paused_at = on, (now if on else None)
        return st

    state.update(flip)
    if can_signal(s, deps):  # the daemon also polls state.json, so this is only faster
        try:
            deps.kill(s.pid, signal.SIGUSR1)
        except (ProcessLookupError, PermissionError):
            pass
    if on:
        out("⏸ Paused. Nothing is recorded or sent until you resume (/listen resume).")
    else:
        out("● Resumed.")
    return 0


def cmd_pause(args, deps: Deps) -> int:
    return _set_pause(True, deps)


def cmd_resume(args, deps: Deps) -> int:
    return _set_pause(False, deps)


# --- setup ---------------------------------------------------------------------


def cmd_setup(args, deps: Deps) -> int:
    out = deps.out
    cfg = config.load()
    if config.last_warning():
        out(f"Note: {config.last_warning()}")
    changed = False
    if args.ack_consent:
        cfg.consent_ack = True
        changed = True
        out("✓ Consent notice acknowledged permanently.")
    if args.local_default is not None:
        cfg.local_only_default = args.local_default == "on"
        changed = True
        out(f"✓ Local-only by default: {args.local_default}.")
    if changed:
        config.save(cfg)
    if args.key:
        gate = setup_mod.check_macos(deps.setup_env)  # macOS / Apple Silicon first
        if not gate.ok:
            out(gate.line())
            return 1
        try:
            value = keys.ask(args.key)
        except keys.DialogError as e:
            out(f"✗ Couldn't open the key dialog: {e}")
            return 1
        if value is None:
            out(f"✗ No {keys.display_name(args.key)} key saved (dialog cancelled).")
            return 1
        try:
            keys.set(args.key, value)
        except Exception as e:  # never echo the exception text: it could hold the value
            out(f"✗ Couldn't save the key in the macOS Keychain ({type(e).__name__}).")
            return 1
        out(f"✓ {keys.display_name(args.key)} key saved in the macOS Keychain.")
    results = setup_mod.checks(deps.setup_env, install=True, local=False, cfg=cfg)
    for c in results:
        out(c.line())
    return 0 if all(c.ok for c in results) else 1


# --- daemon (internal) ---------------------------------------------------------


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # DEBUG on these would print request headers, including the xi-api-key.
    for name in ("websockets", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.INFO)


def build_wiring(cfg: config.Config, local_only: bool, get_key: Callable[[str], str | None] = keys.get,
                 session: Path | None = None):
    """One shared WhisperServer; keys read from the Keychain once, up front."""
    from ears.providers.base import ProviderError
    from ears.providers.elevenlabs import ElevenLabsLive
    from ears.providers.whisper_local import LocalLive, WhisperServer

    server = WhisperServer(setup_mod.model_path(cfg),
                           log_path=session / "whisper-server.log" if session else None)
    cached: dict[str, str | None] = {}
    if not local_only:  # local-only never touches the Keychain
        for p in cfg.providers:
            if p in setup_mod.CLOUD_PROVIDERS:
                cached[p] = get_key(p)

    def make_provider(name: str):
        if name == "whisper_local":
            return LocalLive(server=server, owns_server=False)
        if name == "elevenlabs":
            key = cached.get("elevenlabs")
            if not key:
                raise ProviderError("no ElevenLabs key in the Keychain")
            return ElevenLabsLive(key)
        raise ProviderError(f"unknown provider {name}")

    def has_key(name: str) -> bool:
        return bool(cached.get(name))

    return make_provider, has_key, server


def cmd_daemon(args, deps: Deps, run: Callable | None = None, get_key=keys.get) -> int:
    # first of all: SIGUSR1 (pause, names) must not end the recording before the
    # daemon's own handler is installed
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
    from ears import credit, daemon

    run = run or daemon.run
    configure_logging()
    cfg = config.load()
    make_provider, has_key, server = build_wiring(cfg, args.local, get_key, Path(args.session))
    capture = [str(paths.home() / "bin" / "ears-capture"), "--sources", SOURCES[args.mode]]

    async def amain() -> int:
        try:
            return await run(Path(args.session), args.mode, args.local, capture, make_provider,
                             has_key=has_key, ledger=credit.Ledger(), whisper=server)
        finally:
            await server.close()

    return asyncio.run(amain())


# --- api (for the ears app) -----------------------------------------------------


def cmd_api(args, deps: Deps) -> int:
    from ears import api

    return api.main(out=deps.out)


# --- entry ---------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ears")
    sub = p.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("start")
    st.add_argument("mode", nargs="?", default="both", choices=list(SOURCES))
    st.add_argument("--local", action="store_true")
    st.add_argument("--session-id")
    sub.add_parser("stop")
    sub.add_parser("status")
    at = sub.add_parser("attach")
    at.add_argument("--session-id")
    sub.add_parser("pause")
    sub.add_parser("api")
    sub.add_parser("resume")
    lv = sub.add_parser("live")
    lv.add_argument("value", nargs="?", choices=["on", "off"])
    se = sub.add_parser("setup")
    se.add_argument("--key", choices=list(setup_mod.CLOUD_PROVIDERS))
    se.add_argument("--ack-consent", action="store_true")
    se.add_argument("--local-default", choices=["on", "off"])
    d = sub.add_parser("daemon")
    d.add_argument("--session", required=True)
    d.add_argument("--mode", default="both", choices=list(SOURCES))
    d.add_argument("--local", action="store_true")
    return p


COMMANDS = {"start": cmd_start, "stop": cmd_stop, "status": cmd_status, "attach": cmd_attach,
            "live": cmd_live, "pause": cmd_pause, "resume": cmd_resume, "api": cmd_api, "setup": cmd_setup,
            "daemon": cmd_daemon}


def main(argv: list[str] | None = None, deps: Deps | None = None) -> int:
    args = build_parser().parse_args(argv)
    return COMMANDS[args.cmd](args, deps or Deps())


if __name__ == "__main__":
    sys.exit(main())
