"""Mimic ears-capture: write framed PCM from WAV files to stdout, then exit.

Usage: python fake_capture.py [--hold] [--exit-code N] [--exit-once PATH]
                              <mic.wav> [<system.wav>]
Frame: 1 byte source, 4-byte little-endian length, Int16 LE mono 16 kHz payload.

--hold          after writing, wait for stdin EOF (like ears-capture), exit 0
--exit-code N   exit with N after writing (default 0)
--exit-once P   use --exit-code only if file P does not exist yet (creates it),
                so a restarted capture behaves normally the second time
"""

import struct
import sys
from pathlib import Path

import soundfile as sf

FRAME_BYTES = 640  # 20 ms at 16 kHz, 16-bit mono


def _pcm(path: str) -> bytes:
    data, rate = sf.read(path, dtype="int16", always_2d=False)
    assert rate == 16000 and data.ndim == 1, "need 16 kHz mono WAV"
    return data.tobytes()


def main(argv: list[str]) -> int:
    hold, code, once = False, 0, None
    args = list(argv)
    while args and args[0].startswith("--"):
        flag = args.pop(0)
        if flag == "--hold":
            hold = True
        elif flag == "--exit-code":
            code = int(args.pop(0))
        elif flag == "--exit-once":
            once = Path(args.pop(0))
    if once is not None:
        if once.exists():
            code = 0
        else:
            once.touch()
    sources = [_pcm(p) for p in args[:2]]
    out = sys.stdout.buffer
    offsets = [0] * len(sources)
    while any(o < len(s) for o, s in zip(offsets, sources)):
        for src, pcm in enumerate(sources):
            chunk = pcm[offsets[src] : offsets[src] + FRAME_BYTES]
            if chunk:
                out.write(bytes([src]) + struct.pack("<I", len(chunk)) + chunk)
                offsets[src] += len(chunk)
    out.flush()
    if hold and code == 0:
        sys.stdin.buffer.read()  # until the parent closes our stdin
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
