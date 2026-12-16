"""Engine chain: picks the engine for one audio source and falls back.

The chain never starts or closes providers. When the engine changes,
current() returns a new instance and parks the old one; the caller must
close it, collecting parked instances with take_retired().

Daemon contract: current() raises NoEngineError (a ProviderError, kind
"other") when nothing can run: local Whisper is unusable and every cloud engine
is unusable, exhausted, blocked or keyless. Treat it as "retry later" (write
`pending` lines, poll again). An error on whisper_local is temporary: current()
keeps returning it, `local_failed_at` records when (degraded is True) and
mark_local_ok() clears it; only an auth/quota-kind local error makes local
unusable. Pass `instance=` to on_error so errors from an already replaced
instance are ignored.

Cloud retry: after a network/other error the cloud engine is skipped for
60 s. The daemon polls current(); once 60 s have passed it returns a new
cloud instance (a different object from the local one it held), and the
daemon swaps over when `current() is not held`.
"""

import time
from collections.abc import Callable

from ..credit import Ledger
from .base import LiveProvider, ProviderError

LOCAL = "whisper_local"
RETRY_AFTER = 60.0


class NoEngineError(ProviderError):
    def __init__(self, message: str = "no speech engine available"):
        super().__init__(message, kind="other")


class EngineChain:
    def __init__(
        self,
        names: list[str],
        local_only: bool,
        make: Callable[[str], LiveProvider],
        ledger: Ledger,
        has_key: Callable[[str], bool],
        clock: Callable[[], float] = time.monotonic,
    ):
        self._names = list(names)
        self._local_only = local_only
        self._make = make
        self._ledger = ledger
        self._has_key = has_key
        self._clock = clock
        self._unusable: set[str] = set()
        self._blocked_until: dict[str, float] = {}
        self._active: str | None = None
        self._instance: LiveProvider | None = None
        self._retired: list[LiveProvider] = []
        self.local_failed_at: float | None = None

    def _eligible(self, name: str) -> bool:
        if name == LOCAL:
            return LOCAL not in self._unusable
        if self._local_only or name in self._unusable:
            return False
        if self._blocked_until.get(name, 0.0) > self._clock():
            return False
        return self._has_key(name) and not self._ledger.exhausted(name)

    @property
    def degraded(self) -> bool:
        return self.local_failed_at is not None

    def mark_local_ok(self) -> None:
        self.local_failed_at = None

    def current(self) -> LiveProvider:
        choice = next((n for n in self._names if self._eligible(n)), None)
        if choice is None and self._eligible(LOCAL):
            choice = LOCAL
        if choice is None:
            raise NoEngineError()
        if choice != self._active or self._instance is None:
            new = self._make(choice)  # may raise; state stays consistent
            if self._instance is not None:
                self._retired.append(self._instance)
            self._instance = new
            self._active = choice
        return self._instance

    def adopt(self, instance: LiveProvider) -> None:
        """Make an earlier instance the active one again.

        For a daemon that kept a running local engine while a cloud retry
        failed to start: the fresh local instance the chain made meanwhile is
        parked for the caller to close, `instance` leaves the retired list,
        and blocks (the cloud's 60 s retry) and unusable marks stay as they are.
        """
        self._retired = [r for r in self._retired if r is not instance]
        if self._instance is not None and self._instance is not instance:
            self._retired.append(self._instance)
        self._instance = instance
        self._active = instance.name

    def unblock(self, name: str) -> None:
        """Let a cloud engine be tried again now (its error was about an option
        the daemon has since turned off, not the service)."""
        self._blocked_until.pop(name, None)

    def take_retired(self) -> list[LiveProvider]:
        """Outgoing instances the caller must close; clears the list."""
        out, self._retired = self._retired, []
        return out

    async def on_error(
        self, err: ProviderError, instance: LiveProvider | None = None
    ) -> LiveProvider:
        if instance is not None and instance is not self._instance:
            return self.current()  # stale error from a replaced engine
        name = self._active
        if name == LOCAL:
            self.local_failed_at = self._clock()
            if err.kind in ("auth", "quota"):
                self._unusable.add(LOCAL)
        elif name:
            if err.kind in ("auth", "quota"):
                self._unusable.add(name)
            else:  # network / other: temporary
                self._blocked_until[name] = self._clock() + RETRY_AFTER
        return self.current()

    def record(self, seconds: float) -> None:
        """Charge audio sent to the active engine (no-op for local)."""
        if self._active and self._active != LOCAL:
            self._ledger.add(self._active, seconds)

    def warning(self) -> str | None:
        for n in self._names:
            if n != LOCAL and n not in self._unusable:
                w = self._ledger.warning(n)
                if w:
                    return w
        return self._ledger.notice()
