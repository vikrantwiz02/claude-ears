"""Render transcript.md from lines."""
import os
import uuid
from pathlib import Path

from ears.events import Line, latest


def _stamp(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def render(lines: list[Line]) -> str:
    out = []
    for l in lines:
        if l.status != "pending" and not l.text.strip():
            continue  # e.g. a filled gap that held no speech
        text = "⏳ pending" if l.status == "pending" else l.text
        suffix = " (uncorrected)" if l.status == "uncorrected" else ""
        out.append(f"[{_stamp(l.start)}] {l.speaker} ({l.lang}): {text}{suffix}\n")
    return "".join(out)


def write(session: Path) -> None:
    """Atomically rewrite transcript.md (unique temp name: safe across writers)."""
    session = Path(session)
    tmp = session / f".transcript.md.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(render(latest(session)), encoding="utf-8")
        os.replace(tmp, session / "transcript.md")
    finally:
        tmp.unlink(missing_ok=True)
