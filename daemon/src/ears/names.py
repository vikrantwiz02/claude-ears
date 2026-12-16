"""Names list: transcript finals corrected toward the user's spelling of names and terms.

Rules (only Latin-letter words are ever looked at; Devanagari and Japanese text is
never touched):
- any name, any length: a case-insensitive exact match takes the list's spelling;
- names of 4+ characters: a word, or two adjacent words, within edit distance 1 of the
  name (two words joined without the space must match exactly), unless the heard word
  is a dictionary word (so "small" never becomes "Smail");
- 3-character names: a small consonant-swap table at the start of the word ("Rin",
  "Chin", "Tsin" -> "Qin"); a dictionary word only when it is capitalised;
- names of 3+ words: exact (case-insensitive) phrase only.
Each change is reported as {"from": heard, "to": name}. Standard library only.
"""

import re

WORDS_FILE = "/usr/share/dict/words"
NAME_MAX = 60
_words: frozenset[str] | None = None

_TOKEN = re.compile(r"[A-Za-z0-9]+(?:['’][A-Za-z]+)?")
_GAP = re.compile(r"[ \t]+")
# start-of-word sounds speech engines mix up, for 3-letter names (pinyin Q/X/Zh first)
SWAPS = {
    "q": ("ch", "c", "k", "r", "ts", "tch", "j"),
    "ch": ("q", "c", "k", "r", "j", "sh"),
    "x": ("sh", "s", "h"),
    "sh": ("x", "s"),
    "zh": ("j", "z"),
    "z": ("ts", "s", "dz"),
    "c": ("ts", "k", "ch"),
    "k": ("c", "q", "g", "ch"),
    "j": ("zh", "ch", "g", "y"),
    "g": ("k", "j"),
    "r": ("l", "w"),
    "l": ("r",),
    "w": ("v", "r"),
    "v": ("w", "b"),
    "b": ("p", "v"),
    "p": ("b",),
    "d": ("t",),
    "t": ("d",),
    "s": ("sh", "z", "x"),
    "y": ("j",),
}


def dictionary() -> frozenset[str]:
    """Lower-case English words (macOS /usr/share/dict/words), loaded once."""
    global _words
    if _words is None:
        try:
            with open(WORDS_FILE, encoding="utf-8", errors="replace") as f:
                _words = frozenset(w.strip().lower() for w in f if w.strip())
        except OSError:
            _words = frozenset()
    return _words


def clean_names(names) -> list[str]:
    out = []
    for n in names or ():
        if not isinstance(n, str):
            continue
        n = " ".join(n.split())
        if 2 <= len(n) <= NAME_MAX and _TOKEN.search(n) and n not in out:
            out.append(n)
    return out


def _lev1(a: str, b: str) -> bool:
    """Edit distance of a and b is at most 1."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(x != y for x, y in zip(a, b)) == 1
    if la > lb:
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def _swaps(name: str) -> set[str]:
    low = name.lower()
    for onset in sorted(SWAPS, key=len, reverse=True):
        if low.startswith(onset):
            rest = low[len(onset):]
            return {alt + rest for alt in SWAPS[onset]}
    return set()


def correct(text: str, lang: str, names, words: frozenset[str] | set[str] | None = None
            ) -> tuple[str, list[dict]]:
    """(corrected text, fixes)."""
    ns = clean_names(names)
    if not ns or not text:
        return text, []
    words = dictionary() if words is None else words
    toks = [(m.start(), m.end(), m.group()) for m in _TOKEN.finditer(text)]
    if not toks:
        return text, []

    def run(i: int, k: int) -> str | None:
        """Tokens i..i+k-1 joined by single spaces, if only blanks separate them."""
        if i + k > len(toks):
            return None
        for j in range(i, i + k - 1):
            gap = text[toks[j][1]:toks[j + 1][0]]
            if not _GAP.fullmatch(gap):
                return None
        return " ".join(t[2] for t in toks[i:i + k])

    by_words = sorted(ns, key=lambda n: -len(n.split()))
    edits: list[tuple[int, int, str]] = []
    i = 0
    while i < len(toks):
        took = 0
        for name in by_words:
            k = len(name.split())
            low = name.lower()
            if k >= 2:
                heard = run(i, k)
                if heard is None:
                    continue
                if heard == name:
                    took = k
                elif heard.lower() == low or (k == 2 and len(name) >= 4 and _lev1(heard.lower(), low)):
                    edits.append((i, k, name))
                    took = k
                if took:
                    break
                continue
            tok = toks[i][2]
            tl = tok.lower()
            if tok == name:
                took = 1
            elif tl == low:
                edits.append((i, 1, name))
                took = 1
            elif len(name) >= 4 and len(tl) >= 3 and _lev1(tl, low) and tl not in words:
                edits.append((i, 1, name))
                took = 1
            elif len(name) == 3 and tl in _swaps(name) and (tl not in words or tok[0].isupper()):
                edits.append((i, 1, name))
                took = 1
            else:
                pair = run(i, 2)
                if pair is not None and len(name) >= 4 and pair.replace(" ", "").lower() == low:
                    edits.append((i, 2, name))
                    took = 2
            if took:
                break
        i += max(took, 1)
    if not edits:
        return text, []
    out, fixes, pos = [], [], 0
    for i, k, name in edits:
        a, b = toks[i][0], toks[i + k - 1][1]
        out.append(text[pos:a])
        out.append(name)
        fixes.append({"from": text[a:b], "to": name})
        pos = b
    out.append(text[pos:])
    return "".join(out), fixes
