"""Transcript line model and live.jsonl append/reduce. Standard library only."""
import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path

LIVE_FILE = "live.jsonl"


@dataclass
class Line:
    id: str
    rev: int
    start: float
    end: float
    speaker: str
    lang: str
    text: str
    status: str  # "live" | "final" | "uncorrected" | "pending"
    provider: str


def append(session: Path, line: Line) -> None:
    data = json.dumps(asdict(line), ensure_ascii=False) + "\n"
    with open(Path(session) / LIVE_FILE, "a", encoding="utf-8") as f:
        f.write(data)
        f.flush()


_NAMES = [f.name for f in fields(Line)]


def parse_row(row: str) -> Line | None:
    """One live.jsonl row as a Line, or None if it is malformed."""
    try:
        obj = json.loads(row)
        if not isinstance(obj, dict):
            return None
        line = Line(**{n: obj[n] for n in _NAMES})
        line.rev = int(line.rev)
        line.start = float(line.start)
        line.end = float(line.end)
    except (ValueError, KeyError, TypeError):
        return None
    if not all(isinstance(getattr(line, n), str)
               for n in ("id", "speaker", "lang", "text", "status")):
        return None
    return line


def latest(session: Path) -> list[Line]:
    path = Path(session) / LIVE_FILE
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    best: dict[str, Line] = {}
    for row in raw.split("\n"):
        line = parse_row(row)
        if line is None:
            continue
        cur = best.get(line.id)
        if cur is None or line.rev >= cur.rev:
            best[line.id] = line
    return sorted(best.values(), key=lambda l: (l.start, l.id))
