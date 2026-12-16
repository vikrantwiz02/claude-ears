"""Trial-minute ledger: keeps cloud engines inside their free allowance.

Usage is stored as timestamped entries in usage.json. Monthly providers count
the trailing 30 days (the account's billing-cycle start is unknown, so this is
conservative); "once" providers count lifetime. Wall-clock seconds of audio sent
are charged, silence included. Providers without a limit (whisper_local) are
never charged.
"""

import fcntl
import json
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from . import config, paths

DEFAULTS: dict[str, dict] = {"elevenlabs": {"trial_minutes": 150, "period": "month"}}
WINDOW = 30 * 86400
PRUNE_AFTER = 31 * 86400
FLUSH_EVERY = 5.0


class Ledger:
    def __init__(
        self,
        path: Path | None = None,
        minutes: dict[str, float] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.path = path or paths.home() / "usage.json"
        self._clock = clock
        self._overrides = dict(minutes) if minutes is not None else dict(config.load().trial_minutes)
        self.load_warning: str | None = None
        self.io_warning: str | None = None
        self._pending: dict[str, list[list[float]]] = {}
        self._entries: dict[str, list[list[float]]] = self._load()
        self._last_flush: float | None = None

    def _parse(self) -> dict[str, list[list[float]]]:
        """The file's entries ({} if there is no file). Raises if it can't be read."""
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text())
        return {str(k): [[float(t), float(s)] for t, s in v] for k, v in raw["entries"].items()}

    def _read(self) -> dict[str, list[list[float]]]:
        try:
            return self._parse()
        except Exception as e:  # corrupt: start from zero but say so
            self.load_warning = f"usage file {self.path} unreadable ({e}); trial usage counted as zero"
            return {}

    def _load(self) -> dict[str, list[list[float]]]:
        return self._read()

    def flush(self) -> None:
        """Merge this process's unflushed usage into the file, under a lock.

        Re-reads the file so usage from other processes is kept. If that read or
        the write fails, the file is left as it is, the usage stays pending in
        memory and a warning is set; it never raises.
        """
        try:
            lock_path = self.path.with_name(self.path.name + ".lock")
            with open(lock_path, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    try:
                        merged = self._parse()
                    except Exception as e:
                        # Never replace a file we could not read with only our entries.
                        self.io_warning = (f"usage file {self.path} unreadable ({e}); not overwriting "
                                           "it; counting trial usage in memory only")
                        self._last_flush = self._clock()
                        return
                    now = self._clock()
                    for prov, items in self._pending.items():
                        merged.setdefault(prov, []).extend(items)
                    for prov, items in merged.items():
                        if self._period(prov) == "month":
                            items[:] = [e for e in items if now - e[0] <= PRUNE_AFTER]
                    tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
                    try:
                        tmp.write_text(json.dumps({"entries": merged}))
                        os.replace(tmp, self.path)
                    finally:
                        tmp.unlink(missing_ok=True)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
            self._entries = merged
            self._pending = {}
            self.io_warning = None
        except OSError as e:
            self.io_warning = f"could not save trial usage ({e}); counting in memory only"
        self._last_flush = self._clock()

    def trial_minutes(self, provider: str) -> float | None:
        if provider in self._overrides:
            return float(self._overrides[provider])
        d = DEFAULTS.get(provider)
        return float(d["trial_minutes"]) if d else None

    def _period(self, provider: str) -> str:
        return DEFAULTS.get(provider, {}).get("period", "month")

    def add(self, provider: str, seconds: float) -> None:
        if self.trial_minutes(provider) is None or seconds <= 0:
            return
        now = self._clock()
        entries = self._pending.setdefault(provider, [])
        if entries and now - entries[-1][0] < 60:
            entries[-1][1] += seconds
        else:
            entries.append([now, float(seconds)])
        if self._last_flush is None or now - self._last_flush >= FLUSH_EVERY:
            self.flush()

    def used_minutes(self, provider: str) -> float:
        now = self._clock()
        total = 0.0
        for t, s in self._entries.get(provider, []) + self._pending.get(provider, []):
            if self._period(provider) == "once" or now - t <= WINDOW:
                total += s
        return total / 60

    def fraction_used(self, provider: str) -> float | None:
        """None = unlimited. A limit of 0 (or less) is already exhausted."""
        limit = self.trial_minutes(provider)
        if limit is None:
            return None
        if limit <= 0:
            return float("inf")
        return self.used_minutes(provider) / limit

    def exhausted(self, provider: str) -> bool:
        f = self.fraction_used(provider)
        return f is not None and f >= 1.0

    def notice(self) -> str | None:
        return self.load_warning or self.io_warning

    def warning(self, provider: str) -> str | None:
        f = self.fraction_used(provider)
        parts = []
        if f is not None and f >= 0.8:
            used, limit = self.used_minutes(provider), self.trial_minutes(provider)
            pct = "over 100" if f == float("inf") else str(int(f * 100))
            text = f"{provider}: {pct}% of free trial used ({used:.0f} of {limit:.0f} min)."
            if f >= 1.0:
                text += " Allowance exhausted; switching to the next engine."
            parts.append(text)
        if self.notice():
            parts.append(self.notice())
        return " ".join(parts) or None
