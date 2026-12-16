"""Which transcript lines are questions worth a live answer; language-tag and
stray-mark repair for finals. Pure functions, standard library only."""

import re
import unicodedata

from ears.events import Line

# --- shared ---------------------------------------------------------------------

_DEVA = re.compile(r"[ऀ-ॿ]")
_JA = re.compile(r"[぀-ヿ㐀-䶿一-鿿ｦ-ﾟ]")
_LATIN_WORD = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")
_SENTENCE_END = re.compile(r"(?<=[.!?。！？।])\s*")
_QMARKS = ("?", "？")


def _words(text: str) -> list[str]:
    """Lower-case words (Latin, Devanagari or other letters), punctuation dropped."""
    out = []
    for tok in text.split():
        w = "".join(c for c in tok if c.isalnum() or unicodedata.category(c)[0] == "M"
                    or c == "'").strip("'").lower()
        if w:
            out.append(w)
    return out


# --- fix_lang ---------------------------------------------------------------------

HINDI_FUNCTION_WORDS = frozenset(
    "hai ka ki ke mein aur nahi kya ko se bhi ye wo jo "
    "hain tha thi raha rahe rahi kar karo karna tak yeh woh mujhe mera meri tum tumhara aap "
    "aapka hum theek thik haan accha acha achha nahin kyunki bilkul matlab abhi kal usko isko "
    "unko wala wali chahiye".split()
)
HINDI_RATIO = 0.15


def _roman_hindi(text: str) -> bool:
    """Latin text that reads as Roman Hindi: Hindi function words make up at least
    15% of the words. Two hits are needed, unless they are half the line ("kya?"),
    so one stray "ko" in an English sentence does not flip it."""
    words, hits, start = 0, 0, True
    for m in re.finditer(r"[A-Za-z]+(?:'[A-Za-z]+)?|[.!?।]", text):
        tok = m.group(0)
        if tok in ".!?।":
            start = True
            continue
        words += 1
        # a capitalised word inside a sentence is a name ("Ki and Jo are coming")
        if tok.lower() in HINDI_FUNCTION_WORDS and (start or not tok[0].isupper()):
            hits += 1
        start = False
    if not words:
        return False
    ratio = hits / words
    return ratio >= HINDI_RATIO and (hits >= 2 or ratio >= 0.5)


def _script_lang(text: str) -> str | None:
    """hi / ja / en by script, or None when the text has no letters."""
    deva = len(_DEVA.findall(text))
    ja = len(_JA.findall(text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if not (deva or ja or latin):
        return None
    if deva >= ja and deva >= latin:
        return "hi"
    if ja >= latin:
        return "ja"
    return "hi" if _roman_hindi(text) else "en"


# Words that only make sense in Hindi: one of them is enough to keep a line the
# engine tagged hi as Hindi ("main kal aaunga"). Kept apart from the function words
# above, which decide whether an untagged Latin line is Hindi.
HINDI_EVIDENCE_WORDS = (HINDI_FUNCTION_WORDS | frozenset(
    "hoon hun ji kuch sab bahut bohot kaise kyun kyon kab kahan kaun kitna kitne yaar arre "
    "chalo dekho aaunga jaunga karunga hoga hogi gaya gayi diya liya kiya sakta sakte sakti "
    "nahi".split()
)) - {"hum"}  # "hum" (we) is also an English word: "the hum of the fan"


def _hindi_evidence(text: str) -> bool:
    """Devanagari, or at least one Hindi word in Latin script (a capitalised word
    inside a sentence is taken as a name)."""
    if _DEVA.search(text):
        return True
    start = True
    for m in re.finditer(r"[A-Za-z]+(?:'[A-Za-z]+)?|[.!?।]", text):
        tok = m.group(0)
        if tok in ".!?।":
            start = True
            continue
        if tok.lower() in HINDI_EVIDENCE_WORDS and (start or not tok[0].isupper()):
            return True
        start = False
    return False


def fix_lang(text: str, lang: str, allowed: list[str]) -> str:
    """A language tag the user configured. A tag outside `allowed` is replaced by
    one chosen from the script (Devanagari -> hi, kana/kanji -> ja, Latin -> en, or
    hi for Roman Hindi); a Latin line tagged en that is clearly Roman Hindi becomes
    hi. A line tagged ja needs kana or kanji, and one tagged hi needs Devanagari or
    a Hindi word; without that evidence the tag is chosen from the script again
    (English written with full-width punctuation comes back tagged ja). Correct
    tags, an empty `allowed` and text without letters keep the tag."""
    if not allowed:
        return lang
    guess = _script_lang(text)
    if guess is None:
        return lang
    if lang in allowed:
        if lang == "en" and guess == "hi" and "hi" in allowed:
            return "hi"
        if lang == "ja" and not _JA.search(text) and guess in allowed:
            return guess
        if lang == "hi" and not _hindi_evidence(text):
            redo = "ja" if guess == "ja" else "en"
            if redo in allowed:
                return redo
        return lang
    return guess if guess in allowed else allowed[0]


# --- normalize_punct --------------------------------------------------------------

# Full-width punctuation the engine sometimes puts into English lines.
_FULL_WIDTH = {"，": ", ", "、": ", ", "？": "? ", "。": ". ", "！": "! ", "：": ": ",
               "；": "; ", "（": " (", "）": ") ", "\u3000": " "}
_CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿ｦ-ﾟ가-힯ᄀ-ᇿ豈-﫿]")


def normalize_punct(text: str) -> str:
    """In a line without kana, kanji or other CJK letters, full-width punctuation
    becomes ASCII ("Yeah，but right？" -> "Yeah, but right?"), doubled spaces
    collapse and punctuation left at the very start is dropped ("。OK。" -> "OK.").
    Lines with CJK letters, and lines without full-width punctuation, are
    returned unchanged."""
    if not text or _CJK.search(text) or not any(c in _FULL_WIDTH for c in text):
        return text
    # between digits no space is added: "3：30" -> "3:30", "1，000" -> "1,000"
    out = re.sub(r"(?<=\d)[：，](?=\d)", lambda m: ":" if m.group() == "：" else ",", text)
    out = "".join(_FULL_WIDTH.get(c, c) for c in out)
    out = re.sub(r"\s+([,.?!:;)])", r"\1", out)  # no space before closing marks
    out = re.sub(r"\(\s+", "(", out)
    out = re.sub(r"(?<!\.)\.\.(?!\.)", ".", out)  # "。。" -> "." (an ellipsis stays)
    out = " ".join(out.split())
    if re.match(r"\s*[，、？。！：；\u3000]", text):
        out = re.sub(r"^[\s,.?!:;]+", "", out)  # orphan full-width marks at the start
    return out.strip()


# --- strip_stray_marks ------------------------------------------------------------

_INHERITED = ("COMBINING", "VARIATION")  # marks that belong to any script
_JA_SCRIPTS = {"CJK", "HIRAGANA", "KATAKANA", "KATAKANA-HIRAGANA", "IDEOGRAPHIC"}


def _script(ch: str) -> str | None:
    name = unicodedata.name(ch, "")
    if not name:
        return None
    parts = name.split()
    first = parts[0]
    if first in ("FULLWIDTH", "HALFWIDTH") and len(parts) > 1:
        first = parts[1]
    if first in _INHERITED:
        return None
    return "JA" if first in _JA_SCRIPTS else first


def strip_stray_marks(text: str) -> str:
    """Drop combining marks of a script that has no letters in the line (an Arabic
    kasra after a Latin word). Letters, punctuation, emoji and marks of scripts that
    are present are kept."""
    if not text:
        return text
    letters = {_script(c) for c in text if unicodedata.category(c).startswith("L")}
    out = []
    changed = False
    for c in text:
        if unicodedata.category(c).startswith("M"):
            s = _script(c)
            if s is not None and s not in letters:
                changed = True
                continue
        out.append(c)
    return " ".join("".join(out).split()) if changed else text


# --- classify ---------------------------------------------------------------------

AUX = frozenset("is are was were am do does did can could will would should shall may might "
                "must have has had".split())
EN_AUX_STARTS = frozenset("can could would should do does did is are will".split())
EN_WH = frozenset("what why how when where who which whose whom".split())
SUBJECTS = frozenset("i you we they he she it this that there these those someone somebody "
                     "anyone anybody everyone everybody the a an our your my his her their any "
                     "all some".split())
HOW_NEXT = frozenset("much many long often far come about soon big old".split())
# Fixed openings that look like questions but are not ("Will do", "What a demo").
EN_NOT_QUESTIONS = ("who knows", "who cares", "which reminds me", "what a", "what an",
                    "how cool", "how nice", "how great", "how awesome", "how amazing",
                    "how sweet", "how funny", "how lovely", "will do", "why not")
HI_QUESTION_WORDS = frozenset(
    "kya kyun kyon kaise kab kahan kaha kaun kitna kitne kitni kis kisko kiska kiski kiske "
    "क्या क्यों क्यूँ कैसे कब कहाँ कहां कौन कितना कितने कितनी किस किसको किसका किसकी किसके".split()
)
HI_VERBS = frozenset(
    "hai hain tha thi the ho hoga hogi honge hua hui hue chahiye sakte sakta sakti raha rahe "
    "rahi karna karenge karoge karein karu karun kiya kiye liya diya "
    "है हैं था थी थे हो होगा होगी होंगे हुआ चाहिए सकते सकता सकती रहा रहे रही करना करेंगे करोगे "
    "किया".split()
)
HI_VERB_ENDINGS = ("oge", "ogi", "enge", "ega", "egi", "ोगे", "ेंगे", "ेगा", "ेगी")
HI_EXCLAIM = ("kya baat", "kya bat", "kya kehne", "kya mast", "kya hi", "क्या बात")
HI_MAX_WORDS = 12
# A question word after these is an indirect question inside a statement: "pata nahi kab
# aayega", "dekhte hain kya hota hai", "usne bataya kitna hua", "kuch bhi kab bhi".
HI_INDIRECT = ("pata nahi", "nahi pata", "pata nahin", "nahin pata", "maloom nahi",
               "nahi maloom", "malum nahi", "nahi malum", "dekhte hain", "dekhte hai", "bataya",
               "ki", "bhi", "पता नहीं", "नहीं पता", "मालूम नहीं", "देखते हैं", "बताया", "कि", "भी")
# A final "na" asks for agreement only after a form of "to be": "kal meeting hai na".
# After other verbs it is emphasis: "kar dunga na", "milte hain na" after "theek hai".
HI_NA_AFTER = frozenset({"hai", "hain", "ho", "tha", "thi", "the", "है", "हैं", "हो", "था", "थी", "थे"})
# Leading words skipped before looking for a question word ("so what do we do").
FILLERS = frozenset(
    "so and but ok okay um uh well also actually then right hey hi hello "
    "toh to aur achha acha haan".split()
)
JA_ENDINGS = ("か", "かな")  # ですか, ますか end in か; の？ is caught by the ？
SMALL_TALK = (
    "how are you", "how are you doing", "how's it going", "hows it going", "how is it going",
    "what's up", "whats up", "can you hear me", "can you hear me now", "can everyone hear me",
    "can you see my screen", "is my screen visible", "are you there", "am i audible",
    "you there", "kaise ho", "aap kaise ho", "kaise hain", "aap kaise hain", "kya haal hai",
    "sab theek", "sab theek hai", "theek ho", "awaaz aa rahi hai",
    # a facilitator asking the room, not a question to answer
    "any questions", "questions", "any other questions", "any more questions", "any doubts",
    "koi sawal", "koi question", "koi doubt",
)
JA_SMALL_TALK = ("聞こえますか", "聞こえてますか", "聞こえていますか", "元気ですか", "お元気ですか",
                 "見えますか", "そうですか", "そうなんですか", "本当ですか", "大丈夫ですか",
                 "なるほどそうですか", "質問はありますか", "何か質問はありますか")
SMALL_TALK_EXTRA_WORDS = 2  # "hi john, how are you?" is still small talk
GREETINGS = frozenset("hi hello hey namaste good morning evening afternoon".split())
GREETING_EXTRA_WORDS = 3  # "hi john, how are you doing today?"
WAKE_LEADS = frozenset({"hey", "ok", "okay", "hi"})
_CLOSERS = " \"'”」』)"


def _norm(text: str) -> str:
    return " ".join(_words(text.replace("’", "'")))


def norm(text: str) -> str:
    """Lower-case words without punctuation, for comparing two lines."""
    return _norm(text)


def _is_small_talk(text: str) -> bool:
    plain = re.sub(r"[\s\W_]+", "", text)
    for phrase in JA_SMALL_TALK:
        if phrase in plain and len(plain) <= len(phrase) + 3:
            return True
    norm = _norm(text)
    words = norm.split()
    n = len(words)
    extra = GREETING_EXTRA_WORDS if words and words[0] in GREETINGS else SMALL_TALK_EXTRA_WORDS
    for phrase in SMALL_TALK:
        if re.search(rf"(?:^| ){re.escape(phrase)}(?: |$)", norm) and \
                n <= len(phrase.split()) + extra:
            return True
    return False


def _size(text: str) -> int:
    """Rough word count; Japanese has no spaces, so two kana/kanji count as a word."""
    return len(_words(text)) + len(_JA.findall(text)) // 2


def _sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE_END.split(text.strip()) if s.strip()]


def _pairs(sentence: str) -> list[tuple[str, str]]:
    """(normalised, raw) words of a sentence."""
    out = []
    for tok in sentence.replace("’", "'").split():
        n = _norm(tok)
        if n:
            out.append((n, tok))
    return out


def _after_fillers(words: list[str]) -> int:
    i = 0
    while i < len(words) - 1 and i < 2 and words[i] in FILLERS:
        i += 1
    return i


def _en_question_start(sentence: str) -> bool:
    """An English question shape at the start: an auxiliary followed by a subject ("Is
    it ready", "Could you send"), or a wh-word followed by an auxiliary ("When is",
    "What should"), "what's", "how many", "who owns". Not "Will do", "Can't wait",
    "When I joined", "What a demo"."""
    pairs = _pairs(sentence)
    words = [w for w, _ in pairs]
    if not words:
        return False
    i = _after_fillers(words)
    w = words[i]
    if w.endswith("n't"):
        return False
    head = " ".join(words[i:i + 3]) + " "
    if any(head.startswith(p + " ") for p in EN_NOT_QUESTIONS):
        return False
    base, _, clitic = w.partition("'")
    nxt = words[i + 1] if i + 1 < len(words) else ""
    nxt_base = nxt.partition("'")[0]
    if base in EN_WH:
        if clitic in ("s", "re", "ll", "d"):
            return True
        if base in ("who", "whose"):
            return bool(nxt)
        if nxt_base in AUX:
            return True
        if base == "how" and nxt in HOW_NEXT:
            return True
        return base in ("what", "which") and any(x in AUX for x in words[i + 2:i + 4])
    if base in EN_AUX_STARTS and not clitic:
        if nxt in SUBJECTS:
            return not (base in ("do", "did") and nxt == "it")  # "Do it now"
        return i + 1 < len(pairs) and pairs[i + 1][1][:1].isupper()  # "Is John joining"
    return False


def _hindi_question(sentence: str, stopped: bool) -> bool:
    """A Hindi question word at the start, or (in a short line that doesn't end in a
    full stop) near the end or before a verb: Hindi puts the verb last, so "naam kya
    hai", "kal kab aaoge", "kitna hai is project ka". A final "na" tag counts too."""
    words = _norm(sentence).split()
    if not words:
        return False
    joined = " ".join(words) + " "
    if any(f" {p} " in " " + joined for p in HI_EXCLAIM):
        return False
    if words[_after_fillers(words)] in HI_QUESTION_WORDS:
        return True
    if stopped or len(words) > HI_MAX_WORDS:
        return False
    if words[-1] in ("na", "ना"):
        # a tag question, unless it closes a reply ("theek hai, kal milte hain na")
        return (len(words) >= 3 and words[-2] in HI_NA_AFTER
                and _norm(sentence.split(",")[-1]) == _norm(sentence))
    for j, w in enumerate(words):
        if w not in HI_QUESTION_WORDS:
            continue
        if "jo" in words[:j] or "जो" in words[:j]:
            return False  # "jo kya karna hai woh karo": a relative clause
        before = " " + " ".join(words[:j]) + " "
        if any(before.endswith(f" {p} ") for p in HI_INDIRECT) or "bhi" in words[j + 1:j + 2]:
            return False  # "pata nahi kab aayega": an indirect question in a statement
        if j >= len(words) - 3:
            return True
        if any(v in HI_VERBS or v.endswith(HI_VERB_ENDINGS) for v in words[j + 1:j + 3]):
            return True
    return False


def _ja_question(sentence: str) -> bool:
    core = sentence.rstrip(" 　。.!！…、")
    return bool(_JA.search(core)) and core.endswith(JA_ENDINGS)


def _is_question(text: str) -> bool:
    text = text.strip()
    if not text or _is_small_talk(text):
        return False
    sentences = _sentences(text)
    if any(s.rstrip(_CLOSERS).endswith(_QMARKS) for s in sentences):
        return True  # "Could you share the link? Thanks!" is still a question
    if text.rstrip(_CLOSERS).endswith(("!", "！")):
        return False  # an exclamation: "How cool is that!"
    if _size(text) < 3:
        return False
    last = sentences[-1]
    stopped = last.rstrip(_CLOSERS).endswith((".", "।", "…"))
    if _ja_question(last) or _hindi_question(last, stopped):
        return True
    return not stopped and _en_question_start(last)


def _wake(text: str, wake_words: list[str]) -> bool:
    """Starts with a wake word (after an optional "hey"/"ok") and asks something."""
    rest = text.strip().lstrip(" \t\"'“「,.、-—").casefold()
    lead = re.match(r"([a-z]+)[\s,.!、]+", rest)
    if lead and lead.group(1) in WAKE_LEADS:
        rest = rest[lead.end():]
    for word in wake_words:
        w = word.strip().casefold()
        if not w or not rest.startswith(w):
            continue
        after = rest[len(w):]
        if after and (after[0].isalnum() or unicodedata.category(after[0])[0] == "M"):
            if w.isascii():
                continue  # "claudette" is not "claude"
        if any(c.isalnum() for c in after):
            return True
    return False


def starts_with_wake(text: str, wake_words: list[str]) -> bool:
    """Whether a line opens with a wake word ("Claude, ...", "Hey Claude ...")."""
    return _wake(text, wake_words)


def classify(line: Line, wake_words: list[str]) -> str | None:
    """"wake" for your own line addressed to Claude by a wake word, "question" for a
    question from someone in the meeting, None otherwise."""
    if line.status == "pending" or not line.text.strip():
        return None
    if line.speaker == "You":
        return "wake" if _wake(line.text, wake_words) else None
    if line.speaker == "Others" or line.speaker.startswith("Others-"):
        return "question" if _is_question(line.text) else None
    return None
