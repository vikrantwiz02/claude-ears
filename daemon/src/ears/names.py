"""Names list: transcript finals corrected toward the user's spelling of names and terms.

Rules (only Latin-letter words are ever looked at; Devanagari and Japanese text is
never touched). On any line, whatever its language:
- a case-insensitive exact match of a listed name takes the list's spelling, unless a
  one-word name is heard as a lower-case dictionary word ("will" stays for "Will");
- names of 3+ words: exact (case-insensitive) phrase only.
On English lines only (Roman Hindi and other languages get exact matches only, and
common Roman Hindi words such as "sahi" are never fuzzy-corrected on English lines):
- names of 4+ characters: a word within edit distance 1 of the name, only when the
  heard word is not a dictionary word or an inflection of one ("nodes" stays for
  "Node", "small" for "Smail"); two words joined without the space must match the name
  exactly, and neither may be a common word;
- two-word names: a heard pair within edit distance 1 of the name, when both words are
  non-dictionary words, or when neither is a common word ("Tim took" stays for "Tim
  Cook", "design lap" becomes "Design Lab");
- 3-character names: a small consonant-swap table at the start of the word ("Rin",
  "Chin", "Tsin" -> "Qin"); a dictionary word only when it is capitalised.
Each change is reported as {"from": heard, "to": name}; callers keep these with the line
so what was heard is never lost. Standard library only.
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


# frequent English words: never part of a fuzzy two-word or joined match
COMMON = frozenset("""
a about after again all also am an and any are as ask asked at away back be because been
before being best better big both but by call called came can can't come could day did
didn't do does doesn't doing done don't down each even ever every few find first for from
gave get gets give go goes going gone good got great had has have he her here him his how
i if in into is isn't it its it's just keep kind know last least left less let like little
long look looked lot made make many may me mean might more most much must my need never
new next no not now of off oh ok okay old on once one only or other our out over own part
put said same saw say see seem set she should show side so some still such sure take
taken tell than thank thanks that the their them then there these they thing think this
those though thought three through time to today told too took try turn two up us use
used very want was way we well went were what when where which while who why will with
won't work would yeah yes yet you your
""".split())


# common Roman Hindi words: never fuzzy-corrected, even on a line marked English
# (engines often tag Roman Hindi as en); an exact match of a listed name still applies
ROMAN_HI = frozenset("""
aaj abhi accha acha achha aur bas bahut bhai bhi bilkul chal chalo theek thik haan han hai
hain ho hoga hum kab kal kaun kaise kitna kuch kya kyun kyon lekin mat mein main na nahi
nahin par phir sab sahi samjha sach theek tha thi toh tum wala wo woh yaar yahan yeh
""".split())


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


def _forms(w: str) -> set[str]:
    """w and the stems it may be an inflection of (plural, -s, -ed, -ing)."""
    out = {w}
    if w.endswith("'s") or w.endswith("’s"):
        out.add(w[:-2])
    if w.endswith("s") and len(w) > 3:
        out.add(w[:-1])
        if w.endswith("es"):
            out.add(w[:-2])
        if w.endswith("ies"):
            out.add(w[:-3] + "y")
    for suf in ("ed", "ing"):
        if w.endswith(suf) and len(w) > len(suf) + 2:
            stem = w[:-len(suf)]
            out |= {stem, stem + "e"}
            if len(stem) > 2 and stem[-1] == stem[-2]:
                out.add(stem[:-1])  # stopped -> stop
            if suf == "ed" and stem.endswith("i"):
                out.add(stem[:-1] + "y")  # tried -> try
    return out


def _is_word(w: str, words) -> bool:
    """A dictionary word, or an inflection of one."""
    return any(f in words for f in _forms(w.lower()) if len(f) >= 2)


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
    english = (lang or "").lower().startswith("en")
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

    def exact_ok(tok: str) -> bool:
        """A one-word case-insensitive match may be applied: not a lower-case dictionary
        word (which is far more likely the word than the name)."""
        return not (tok.islower() and _is_word(tok, words))

    def common(w: str) -> bool:
        return w.lower() in COMMON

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
                hl = heard.lower()
                if heard == name:
                    took = k
                elif hl == low:  # a whole multi-word name: the phrase is the evidence
                    edits.append((i, k, name))
                    took = k
                elif (english and k == 2 and len(name) >= 4 and _lev1(hl, low)
                      and not any(w in ROMAN_HI for w in hl.split())):
                    h = heard.split()
                    if (not any(_is_word(w, words) for w in h)
                            or not any(common(w) for w in h)):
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
                if exact_ok(tok):
                    edits.append((i, 1, name))
                took = 1
            elif not english or tl in ROMAN_HI:
                continue
            elif len(name) >= 4 and len(tl) >= 3 and _lev1(tl, low) and not _is_word(tl, words):
                edits.append((i, 1, name))
                took = 1
            elif len(name) == 3 and tl in _swaps(name) and (not _is_word(tl, words) or tok[0].isupper()):
                edits.append((i, 1, name))
                took = 1
            else:
                pair = run(i, 2)
                if (pair is not None and len(name) >= 4 and pair.replace(" ", "").lower() == low
                        and not any(common(w) for w in pair.split())):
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
