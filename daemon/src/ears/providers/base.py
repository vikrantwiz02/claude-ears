"""Interface every speech engine implements."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol


@dataclass
class Final:
    text: str
    start: float  # session time, seconds
    end: float
    lang: str
    speaker: str | None = None
    confidence: float | None = None


class ProviderError(Exception):
    """kind: auth | quota | network | other"""

    def __init__(
        self,
        message: str = "",
        kind: str = "other",
        start: float | None = None,
        end: float | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        self.start = start  # session span of the audio that failed, if known
        self.end = end


class LiveProvider(Protocol):
    name: str

    async def start(self, lang_hints: list[str]) -> None: ...

    async def send(self, pcm: bytes, t: float) -> None:
        """pcm: mono 16 kHz Int16 LE; t: session time of the chunk start."""
        ...

    def finals(self) -> AsyncIterator[Final]: ...

    async def close(self) -> None: ...
