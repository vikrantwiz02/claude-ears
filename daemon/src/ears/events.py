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
    fixes: list[dict] | None = None  # names-list corrections: [{"from", "to"}]


def append(session: Path, line: Line) -> None:
    row = asdict(line)
    if not row.get("fixes"):
        row.pop("fixes", None)  # rows without corrections keep their old shape
    data = json.dumps(row, ensure_ascii=False) + "\n"
    with open(Path(session) / LIVE_FILE, "a", encoding="utf-8") as f:
        f.write(data)
        f.flush()


_NAMES = [f.name for f in fields(Line) if f.name != "fixes"]


def _fixes(v) -> list[dict] | None:
    if not isinstance(v, list) or not v:
        return None
    if not all(isinstance(f, dict) and isinstance(f.get("from"), str) and isinstance(f.get("to"), str)
               for f in v):
        return None
    return [{"from": f["from"], "to": f["to"]} for f in v]


def parse_row(row: str) -> Line | None:
    """One live.jsonl row as a Line, or None if it is malformed."""
    try:
        obj = json.loads(row)
        if not isinstance(obj, dict):
            return None
        line = Line(**{n: obj[n] for n in _NAMES}, fixes=_fixes(obj.get("fixes")))
        line.rev = int(line.rev)
        line.start = float(line.start)
        line.end = float(line.end)
    except (ValueError, KeyError, TypeError, OverflowError):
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
