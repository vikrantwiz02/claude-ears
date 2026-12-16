"""Parse the framed PCM stream written by ears-capture.

Frame: 1 byte source (0 = mic, 1 = system), 4-byte little-endian payload
length, then Int16 LE mono 16 kHz PCM (normally 640 bytes = 20 ms).
"""

import asyncio
import struct
from collections.abc import AsyncIterator

MAX_PAYLOAD = 1_048_576
SOURCES = (0, 1)


class FrameError(Exception):
    """The capture stream is malformed or was cut off mid-frame."""


async def read_frames(stream: asyncio.StreamReader) -> AsyncIterator[tuple[int, bytes]]:
    """Yield (source, pcm) until EOF at a frame boundary."""
    while True:
        try:
            header = await stream.readexactly(5)
        except asyncio.IncompleteReadError as e:
            if not e.partial:
                return
            raise FrameError("stream ended inside a frame header") from e
        source = header[0]
        (length,) = struct.unpack("<I", header[1:])
        if source not in SOURCES:
            raise FrameError(f"unknown source byte {source}")
        if length > MAX_PAYLOAD:
            raise FrameError(f"payload too large: {length}")
        if length % 2:
            raise FrameError(f"odd payload length: {length}")
        try:
            payload = await stream.readexactly(length)
        except asyncio.IncompleteReadError as e:
            raise FrameError("stream ended inside a frame payload") from e
        yield source, payload
