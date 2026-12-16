"""Past-chats search: a local full-text index of the user's earlier Claude Code chats.

Only the words of the conversation are indexed (the user's messages and Claude's
text replies; no tool calls, tool output or thinking), with secrets redacted, in
<home>/chats.sqlite3 (mode 0600). SQLite FTS5 with the trigram tokenizer finds
Roman, Devanagari and Japanese text alike. Standard library only.
"""

import fcntl
import json
import math
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from ears import paths, questions

MAX_TEXT = 4000  # chars kept per message
SNIPPET = 300  # chars returned around a match
CHUNK = 4 * 1024 * 1024  # bytes read from a transcript per step
NO_HITS = "No earlier chat matches that."
SKIPPED = -1  # update_index: another indexer is running; nothing was done
# Bumped when the indexing rules change; an index built under other rules is rebuilt.
# 2: replies to channel events (a meeting window's own answers) are left out.
RULES = "2"
ROLE_LABELS = {"user": "owner", "assistant": "claude"}
# A user text block that starts with a tag is harness- or tool-injected (bash mode,
# task notifications, hooks, channel events, content by others ...), except the owner's
# own pasted text.
_WRAPPER_START = re.compile(r"<([a-z][a-z0-9_-]*)(?=[\s/>])")
_OWN_WRAPPERS = {"pasted_content"}
# Tags Claude Code wraps around text it injects into a user turn. An owner message that
# starts with any other tag (a pasted "<div>...") is the owner's own and is kept.
_HARNESS_WRAPPERS = {"task-notification", "task-id", "system-reminder", "channel",
                     "user-prompt-submit-hook", "artifact-content-authored-by-others"}
_HARNESS_PREFIXES = ("command-", "local-command-", "bash-")
_INLINE_DROP = re.compile(r"<(system-reminder)\b[^>]*>[\s\S]*?</\1>")
_THIRD_PARTY = "<artifact-content-authored-by-others"
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")
_R = "[redacted]"
SECRETS = [(re.compile(p), r) for p, r in (
    (r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", _R),
    (r"(?<=://)[^/\s:@'\"]+:[^@\s'\"]+(?=@)", _R),  # scheme://user:password@host
    (r"(?i)\b(?:authorization\s*[:=]\s*(?:bearer\s+|basic\s+|token\s+)?|bearer\s+)"
     r"[A-Za-z0-9._~+/=\-]{8,}", _R),
    (r"(?<![A-Za-z0-9])sk[-_][A-Za-z0-9_\-]{16,}", _R),  # one run, so linear
    (r"xi-api-key\S*", _R),
    (r"\bAIza[0-9A-Za-z_\-]{35}", _R),
    (r"\bAKIA[0-9A-Z]{16}", _R),
    (r"\bgh[pousr]_[A-Za-z0-9]{20,}", _R),
    (r"\bgithub_pat_[A-Za-z0-9_]{20,}", _R),
    (r"\bxox[abprs]-[A-Za-z0-9-]{10,}", _R),
    # key = value / "key": "value" for secret-looking names (not plain numbers: max_tokens=5)
    # Every part is bounded and the name can't start mid-word, so a long run of letters
    # or "x_x_..." can't make it backtrack.
    (r"""(?i)(?<![A-Za-z_])["']?[A-Za-z_]{0,30}(?:api[_-]?key|apikey|secret|token|password|"""
     r"""passwd|pwd|access[_-]?key)[A-Za-z_]{0,30}["']?[ \t]{0,4}[:=][ \t]{0,4}["']?"""
     r"""(?![0-9.,]{1,64}(?:["'\s,}]|$))[^\s"',}]{1,512}["']?""", _R),
    (r"[0-9A-Fa-f]{32,}", _R),
    (r"[A-Za-z0-9_\-]{40,}", _R),
)]

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, offset INTEGER);
CREATE TABLE IF NOT EXISTS titles (session_id TEXT PRIMARY KEY, title TEXT, custom INTEGER);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS channel_turns (path TEXT PRIMARY KEY);
CREATE VIRTUAL TABLE IF NOT EXISTS msgs USING fts5(
    text, role UNINDEXED, session_id UNINDEXED, project UNINDEXED, ts UNINDEXED,
    path UNINDEXED, tokenize = "trigram");
"""


def index_path() -> Path:
    return paths.home() / "chats.sqlite3"


def projects_dir() -> Path:
    """Where Claude Code keeps chat transcripts."""
    env = os.environ.get("EARS_CLAUDE_PROJECTS")
    if env:
        return Path(env)
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "projects"


def redact(text: str) -> str:
    for pat, repl in SECRETS:
        text = pat.sub(repl, text)
    return text


def _excluded(exclude, *names: str) -> bool:
    return any(e.lower() in n.lower() for e in exclude for n in names if n)


def _clean_exclude(exclude) -> list[str]:
    return sorted({e.strip() for e in exclude or () if isinstance(e, str) and e.strip()})


# --- reading transcripts ----------------------------------------------------------------


def _blocks(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b["text"] for b in content
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    return []


def _message(obj: dict) -> tuple[str, str] | None:
    """(role, text) for a record worth indexing, else None."""
    kind = obj.get("type")
    if kind not in ("user", "assistant") or obj.get("isSidechain") or obj.get("isMeta") \
            or obj.get("isCompactSummary"):
        return None
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    content = msg.get("content")
    if kind == "assistant" and not isinstance(content, list):
        return None
    parts = []
    for t in _blocks(content):
        t = _user_text(t) if kind == "user" else t.strip()
        if t:
            parts.append(t)
    if not parts:
        return None
    text = "\n".join(parts)
    # cut first so redaction time is bounded; the margin keeps a secret at the edge whole
    return kind, redact(text[:MAX_TEXT + 200])[:MAX_TEXT]


def _user_text(t: str) -> str | None:
    """The owner's own words in a user text block, or None for injected content."""
    if _THIRD_PARTY in t:
        return None
    t = _INLINE_DROP.sub(" ", t).strip()
    if not t or t.startswith("Caveat:"):
        return None
    m = _WRAPPER_START.match(t)
    if m:
        tag = m.group(1)
        if tag in _HARNESS_WRAPPERS or tag.startswith(_HARNESS_PREFIXES):
            return None
        if tag in _OWN_WRAPPERS:
            t = re.sub(r"</?pasted_content\b[^>]*>", " ", t)
    return re.sub(r"[ \t]{2,}", " ", t).strip() or None


@contextmanager
def _writer_lock():
    """One indexer at a time; others skip (yield False) instead of waiting."""
    with open(paths.home() / "chats.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _connect() -> sqlite3.Connection:
    home = paths.home()
    try:
        os.chmod(home, 0o700)
    except OSError:
        pass
    path = index_path()
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    os.chmod(path, 0o600)
    con = sqlite3.connect(path, timeout=5)
    con.executescript(SCHEMA)
    return con


def _transcripts(root: Path, cutoff: float, exclude) -> list[tuple[Path, os.stat_result]] | None:
    """Recent transcripts, newest first; None if the folder can't be listed."""
    found = []
    if not root.is_dir():
        return None
    try:
        candidates = list(root.glob("*/*.jsonl"))
    except OSError:
        return None
    for p in candidates:
        if "subagents" in p.parts or _excluded(exclude, p.parent.name):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            found.append((p, st))
    found.sort(key=lambda x: x[1].st_mtime, reverse=True)  # recent chats first
    return found


def _index_file(con, path: Path, st, deadline: float | None, exclude=()) -> tuple[int, bool]:
    """(messages added, whether anything was read)."""
    key = str(path)
    row = con.execute("SELECT size, offset FROM files WHERE path = ?", (key,)).fetchone()
    offset = row[1] if row else 0
    if row and st.st_size < row[1]:  # rewritten: start over for this file
        con.execute("DELETE FROM msgs WHERE path = ?", (key,))
        offset = 0
    if offset >= st.st_size:
        return 0, False
    project_dir = path.parent.name
    added = 0
    # Whether the newest user turn of this transcript is a channel event, kept between
    # passes: Claude's replies to it are a meeting window's answers, not the owner's chat.
    turn = {"channel": offset > 0 and con.execute(
        "SELECT 1 FROM channel_turns WHERE path = ?", (key,)).fetchone() is not None}
    with open(path, "rb") as f:
        while offset < st.st_size:
            f.seek(offset)
            data = f.read(CHUNK)
            cut = data.rfind(b"\n")
            if cut < 0:
                if len(data) < CHUNK:
                    break  # an unfinished last line: wait for the rest
                cut = len(data) - 1  # a giant line: skip it
            for raw in data[:cut + 1].split(b"\n"):
                added += _index_line(con, raw, key, project_dir, exclude, turn)
            offset += cut + 1
            con.execute("INSERT OR REPLACE INTO files (path, size, mtime, offset) VALUES (?,?,?,?)",
                        (key, st.st_size, st.st_mtime, offset))
            if turn["channel"]:
                con.execute("INSERT OR IGNORE INTO channel_turns (path) VALUES (?)", (key,))
            else:
                con.execute("DELETE FROM channel_turns WHERE path = ?", (key,))
            con.commit()
            if deadline is not None and time.monotonic() >= deadline:
                break
    return added, True


_EARS_EVENT = re.compile(r"""<channel\s[^>]*\bsource=["'][^"']*\bears\b""")


def _channel_event(obj: dict) -> bool:
    """A user record that is an ears channel event pushed into the chat (a meeting
    question, not the owner typing). Other channels (a phone chat, say) are the owner's
    own conversations and stay indexed."""
    if obj.get("type") != "user":
        return False
    origin = obj.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "channel" and origin.get("server"):
        return re.search(r"\bears\b", str(origin["server"])) is not None
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    return any(_EARS_EVENT.match(t.lstrip()) for t in _blocks(content))


def _index_line(con, raw: bytes, key: str, project_dir: str, exclude=(), turn=None) -> int:
    if not raw.strip():
        return 0
    try:
        obj = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(obj, dict):
        return 0
    sid = obj.get("sessionId") if isinstance(obj.get("sessionId"), str) else ""
    kind = obj.get("type")
    if kind in ("ai-title", "custom-title") and sid:
        title = obj.get("aiTitle" if kind == "ai-title" else "customTitle")
        if isinstance(title, str) and title.strip():
            custom = int(kind == "custom-title")
            con.execute(
                "INSERT INTO titles (session_id, title, custom) VALUES (?,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET title = excluded.title, "
                "custom = excluded.custom WHERE excluded.custom >= titles.custom",
                (sid, redact(title.strip())[:200], custom))
        return 0
    turn = {} if turn is None else turn
    if _channel_event(obj):
        turn["channel"] = True
        return 0
    got = _message(obj)
    if got is None:
        return 0
    role, text = got
    if role == "user":
        turn["channel"] = False  # the owner typed: what follows is their chat again
    elif turn.get("channel"):
        return 0
    cwd = obj.get("cwd")
    project = cwd if isinstance(cwd, str) and cwd else project_dir
    if _excluded(exclude, project, project_dir):
        return 0
    ts = obj.get("timestamp") if isinstance(obj.get("timestamp"), str) else ""
    con.execute("INSERT INTO msgs (text, role, session_id, project, ts, path) VALUES (?,?,?,?,?,?)",
                (text, role, sid, project, ts, key))
    return 1


def _drop_paths(con, gone: list[str]) -> None:
    con.execute("CREATE TEMP TABLE IF NOT EXISTS gone (path TEXT PRIMARY KEY)")
    con.execute("DELETE FROM gone")
    con.executemany("INSERT OR IGNORE INTO gone (path) VALUES (?)", [(g,) for g in gone])
    con.execute("DELETE FROM msgs WHERE path IN (SELECT path FROM gone)")
    con.execute("DELETE FROM files WHERE path IN (SELECT path FROM gone)")
    con.execute("DELETE FROM channel_turns WHERE path IN (SELECT path FROM gone)")
    con.commit()


def _sync_exclude(con, exclude: list[str]) -> None:
    """A changed exclude list, or an index built under older rules, rebuilds the index:
    excluded rows go, re-included come back."""
    want = json.dumps(exclude)
    row = con.execute("SELECT value FROM meta WHERE key = 'exclude'").fetchone()
    rules = con.execute("SELECT value FROM meta WHERE key = 'rules'").fetchone()
    if (row[0] if row else "[]") != want or (rules[0] if rules else None) != RULES:
        con.execute("DELETE FROM msgs")
        con.execute("DELETE FROM files")
        con.execute("DELETE FROM channel_turns")
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('exclude', ?)", (want,))
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('rules', ?)", (RULES,))
    con.commit()


def update_index(projects_dir: Path, days: int, now: float | None = None,
                 budget: float | None = None, exclude=()) -> int:
    """Index what was appended to recent transcripts since the last run, and drop rows
    of transcripts that are gone, too old or excluded. Returns the number of messages
    added, or SKIPPED if another indexer is running. With `budget` (seconds), stop
    after that long (at least one step is done); the next call continues. `exclude`:
    project paths containing any of these strings are never indexed. Never raises for
    bad input."""
    now = time.time() if now is None else now
    deadline = None if budget is None else time.monotonic() + budget
    exclude = _clean_exclude(exclude)
    added = 0
    with _writer_lock() as mine:
        if not mine:
            return SKIPPED
        con = _connect()
        try:
            _sync_exclude(con, exclude)
            found = _transcripts(Path(projects_dir), now - days * 86400, exclude)
            if found is None:
                return 0  # can't list the folder: keep what is indexed
            current = {str(p) for p, _ in found}
            gone = [r[0] for r in con.execute("SELECT path FROM files") if r[0] not in current]
            if gone:
                _drop_paths(con, gone)
            for path, st in found:
                try:
                    n, worked = _index_file(con, path, st, deadline, exclude)
                    added += n
                except (OSError, sqlite3.DatabaseError):
                    con.rollback()
                    continue
                if worked and deadline is not None and time.monotonic() >= deadline:
                    break
            con.commit()
        finally:
            con.close()
    return added


# --- search -----------------------------------------------------------------------------


def _terms(query: str) -> tuple[list[str], list[str]]:
    """(terms the trigram index can match, short CJK terms matched with LIKE)."""
    words = query.split()
    return ([t for t in words if len(t) >= 3],
            [t for t in words if 2 <= len(t) < 3 and _CJK.search(t)])


def _snippet(text: str, terms: list[str]) -> str:
    low = text.lower()
    hits = [i for i in (low.find(t.lower()) for t in terms) if i >= 0]
    at = min(hits) if hits else 0
    start = max(0, min(at - SNIPPET // 3, len(text) - SNIPPET))
    out = " ".join(text[start:start + SNIPPET].split())
    if start > 0:
        out = "…" + out[1:]
    if start + SNIPPET < len(text):
        out = out[:-1] + "…"
    return out[:SNIPPET]


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search(query: str, limit: int = 8, project: str | None = None, exclude=()) -> list[dict]:
    """Best matches first (bm25; newer first on ties). All terms must match; if none
    does, any term may. Terms shorter than 3 characters are ignored, except 2-character
    Japanese/Chinese words (matched by a slower scan). Rows of `exclude`d projects are
    never returned."""
    long, short = _terms(query or "")
    path = index_path()
    if not (long or short) or not path.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return []
    quoted = ['"' + t.replace('"', '""') + '"' for t in long]
    filters, fargs = [], []
    if project:
        filters.append("instr(lower(m.project), lower(?)) > 0")
        fargs.append(project)
    for e in _clean_exclude(exclude):
        filters.append("instr(lower(m.project), lower(?)) = 0 AND instr(lower(m.path), lower(?)) = 0")
        fargs += [e, e]
    like = "m.text LIKE ? ESCAPE '\\'"
    passes = []
    if long:
        passes.append((["msgs MATCH ?"] + [like] * len(short), [" ".join(quoted)] +
                       [_like(t) for t in short]))
        if len(long) + len(short) > 1:
            passes.append((["msgs MATCH ?"], [" OR ".join(quoted)]))
    else:
        passes.append(([like] * len(short), [_like(t) for t in short]))
        if len(short) > 1:
            passes.append((["(" + " OR ".join([like] * len(short)) + ")"], [_like(t) for t in short]))
    order = "bm25(msgs), m.ts DESC" if long else "m.ts DESC"
    rows = []
    try:
        for conds, cargs in passes:
            sql = ("SELECT m.text, m.role, m.session_id, m.project, m.ts, t.title FROM msgs m "
                   "LEFT JOIN titles t ON t.session_id = m.session_id WHERE "
                   + " AND ".join(conds + filters) + f" ORDER BY {order} LIMIT ?")
            rows = con.execute(sql, [*cargs, *fargs, max(1, int(limit))]).fetchall()
            if rows:
                break
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    return [{"date": ts[:10], "project": proj, "title": title or "", "role": role,
             "snippet": _snippet(text, long + short), "session_id": sid}
            for text, role, sid, proj, ts, title in rows]


def format_hits(hits: list[dict]) -> str:
    if not hits:
        return NO_HITS
    lines = []
    for h in hits:
        name = os.path.basename(h["project"].rstrip("/")) or h["project"]
        head = " · ".join(x for x in (h["date"], name, h["title"]) if x)
        lines.append(f"[{head}] {ROLE_LABELS.get(h['role'], h['role'])}: {h['snippet']}")
    return "\n".join(lines)


# --- live answers: past-chat lines attached to a meeting question -------------------------

RELATED_MAX = 5  # lines attached for one question
RELATED_POOL = 50  # best FTS matches looked at before the relevance check
RELATED_BUDGET = 0.08  # s one lookup may take; it gives up (attaches nothing) after that
PROJECT_BOOST = 3.0  # bm25 weight of rows whose project is the meeting folder or under it
MAX_TERMS = 6
SHORT_QUESTION = 3  # fewer distinctive terms than this: earlier lines help
RARE_MAX = 200  # a rare-looking term in more rows than this is not rare in this index

EN_STOPWORDS = frozenset("""
a about above after again against all also am an and any are aren't as at be because been
before being below between both but by can can't cannot could couldn't did didn't do does
doesn't doing don't down during each few for from further had hadn't has hasn't have haven't
having he he'd he'll he's her here here's hers herself him himself his how how's i i'd i'll
i'm i've if in into is isn't it it's its itself let's me more most mustn't my myself no nor
not of off on once only or other ought our ours ourselves out over own same shan't she she'd
she'll she's should shouldn't so some such than that that's the their theirs them themselves
then there there's these they they'd they'll they're they've this those through to too under
until up very was wasn't we we'd we'll we're we've were weren't what what's when when's where
where's which while who who's whom why why's will with won't would wouldn't you you'd you'll
you're you've your yours yourself yourselves
yeah yes yep yup nope ok okay oh um uh hmm right well just like really actually basically
maybe probably please thanks thank sure think know mean guess said say says tell told get got
gets getting go going goes gone went come came coming make made want wanted need needs needed
let lets see look looks thing things something anything everything nothing stuff kind sort lot
lots little bit much many still even already now today tomorrow yesterday time way good great
fine alright guys everyone anyone someone everybody anybody somebody people one two also else
being able anymore currently hey hi hello claude
""".split())
HI_STOPWORDS = (questions.HINDI_EVIDENCE_WORDS | questions.HI_QUESTION_WORDS | questions.HI_VERBS
                | questions.FILLERS | frozenset("""
aap aapko aapka aapki humko hamara hamare hamari mai main mein ne par pe liye wala wale wali
kab tab ab phir fir koi kuch sab log usne isne unhone maine humne tumne apna apni apne
hum kal aaj parso ji haan na nahi
हम हमें हमारा तुम आप आपको मैं मुझे कल आज और भी तो कि ने को से में पर का की के यह वह ये वो कर करो
कोई कुछ सब अभी फिर ही नहीं हाँ जी क्लॉड
""".split()))
JA_STOPWORDS = frozenset("何 誰 今 今日 明日 昨日 来週 今週 先週 私 僕 自分 皆さん 方 事 時 感じ "
                         "大丈夫 本当 全部 一応 多分 クロード".split())
PRONOUNS = frozenset("""it its that this they them he she him her those these there
woh wo vo yeh ye usko isko unko inko uska iska unka inka uske iske unke inke
वह वो यह ये उसको इसको उनको उसका इसका""".split())
JA_PRONOUNS = ("それ", "これ", "あれ", "その", "この", "あの", "彼", "彼女")
_KANA_KANJI = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff"
_TOKEN = re.compile(
    "(?P<deva>[\u0900-\u0963\u0966-\u097f]+)"
    "|(?P<kata>[\u30a0-\u30ff]+)"
    "|(?P<kanji>[\u3400-\u4dbf\u4e00-\u9fff]+)"
    "|(?P<hira>[\u3040-\u309f]+)"
    f"|(?P<word>(?:(?![{_KANA_KANJI}])[^\\W_])+(?:['’.\\-](?:(?![{_KANA_KANJI}])[^\\W_])+)*)")
_YEAR = re.compile(r"(?:199\d|20[0-2]\d|203[0-5])")
_SENTENCE_GAP = re.compile(r"[.!?。！？।]")


def _tokens(text: str) -> tuple[list[tuple[str, bool]], bool]:
    """(distinctive terms as (lower-case term, rare), whether a pronoun was seen).
    Rare terms (names, codes, issue numbers) alone are enough for a match."""
    out: list[tuple[str, bool]] = []
    text = text.replace("’", "'")
    pronoun = any(p in text for p in JA_PRONOUNS)
    end = 0
    for m in _TOKEN.finditer(text):
        initial = end == 0 or bool(_SENTENCE_GAP.search(text, end, m.start()))
        end = m.end()
        tok = m.group()
        if m.group("hira"):
            continue  # particles and verb endings
        if m.group("kanji") or m.group("kata"):
            if len(tok) >= 2 and tok not in JA_STOPWORDS:
                out.append((tok, bool(m.group("kata")) and len(tok) >= 3))
            continue
        low = tok.lower()
        if low.endswith("'s"):
            low, tok = low[:-2], tok[:-2]
        if low in PRONOUNS:
            pronoun = True
        if low in EN_STOPWORDS or low in HI_STOPWORDS:
            continue
        digit = any(c.isdigit() for c in low)
        if digit and low.isdigit():
            if len(low) < 3:
                continue  # "30", "2": too common to tell anything
            issue = m.start() > 0 and text[m.start() - 1] == "#"
            out.append((low, issue or not _YEAR.fullmatch(low)))
            continue
        if len(low) < 3 and not digit:
            continue
        name = not initial and tok[:1].isupper()
        code = len(tok) >= 2 and (tok.isupper() or any(c.isupper() for c in tok[1:]))
        out.append((low, digit or name or code))
    return out, pronoun


def query_terms(question: str, context=()) -> list[tuple[str, bool]]:
    """Search terms for a meeting question: its distinctive words (stopwords in English,
    Roman and Devanagari Hindi and Japanese particles dropped), plus those of the last
    lines before it when the question is short or leans on a pronoun ("is it done?").
    Rare-looking terms first, at most MAX_TERMS, as (term, rare by spelling)."""
    return [(t, r) for t, r, _ in _query(question, context)]


def _query(question: str, context=()) -> list[tuple[str, bool, bool]]:
    """query_terms() with a third field: whether the term comes from the question."""
    mine, pronoun = _tokens(question or "")
    extra: list[tuple[str, bool]] = []
    if len({t for t, _ in mine}) < SHORT_QUESTION or pronoun:
        for line in list(context)[-2:]:
            extra += _tokens(line or "")[0]
    seen: dict[str, bool] = {}
    for t, r in mine + extra:
        seen[t] = seen.get(t, False) or r
    words = list(seen)
    # "page" also finds "pages" (substring search): keep the shorter one
    words = [w for w in words if not any(o != w and len(o) >= 3 and w.startswith(o) and
                                         len(w) - len(o) <= 2 for o in words)]
    q = {t for t, _ in mine}
    ordered = ([w for w in words if seen[w] and w in q] + [w for w in words if seen[w] and w not in q]
               + [w for w in words if not seen[w] and w in q]
               + [w for w in words if not seen[w] and w not in q])
    return [(w, seen[w], w in q or any(x.startswith(w) for x in q)) for w in ordered[:MAX_TERMS]]


def _fts_phrases(term: str) -> list[str]:
    if len(term) >= 3:
        return ['"' + term.replace('"', '""') + '"']
    if term.isascii():  # "d1": the trigram index needs 3 characters, so add the space
        return [f'" {term}"', f'"{term} "']
    return []  # 2-character Japanese/Chinese: LIKE


def _matched(term: str, low: str) -> bool:
    """Whether a row (lower-cased) has the term: a Latin term at the start of a word
    ("review" in "reviewing", not "view" in "review"), and one of 3 characters or fewer
    as a whole word ("use" is not in "because"); other scripts anywhere."""
    if not term.isascii():
        return term in low
    end = "(?![a-z0-9])" if len(term) <= 3 or term.isdigit() else ""
    return re.search(rf"(?<![a-z0-9]){re.escape(term)}{end}", low) is not None


# (index, term, cap) of terms found in more than RARE_MAX rows, per process. Only that
# verdict is kept: rows only grow between rebuilds, so a common term stays common, while
# a term rare in a partial index (during a build) is counted again next time.
_COMMON: set[tuple[str, str, int]] = set()


def _rare_in_index(con, path: Path, term: str) -> bool:
    phrases = _fts_phrases(term)
    if not phrases:
        return False
    key = (str(path), term, RARE_MAX)
    if key in _COMMON:
        return False
    n = con.execute("SELECT count(*) FROM (SELECT 1 FROM msgs WHERE msgs MATCH ? LIMIT ?)",
                    (" OR ".join(phrases), RARE_MAX + 1)).fetchone()[0]
    if n > RARE_MAX:
        _COMMON.add(key)
    return n <= RARE_MAX


def related(question: str, context=(), cwd: str | None = None, exclude=(),
            limit: int = RELATED_MAX, budget: float = RELATED_BUDGET) -> list[dict]:
    """Past-chat messages that clearly match a meeting question, best first: bm25, with
    rows whose project is `cwd` or under it weighted up, newer first on ties. A row must
    match a word of the question itself (when it has any; the lines before it only add),
    and half the terms (at least 2) or one term that is rare both by spelling and in the
    index (RARE_MAX rows). Nothing is returned rather than noise; repeated texts once.
    Gives up (returns []) after `budget` seconds or if the index is busy; never raises."""
    query = _query(question, context)
    terms = [(t, r) for t, r, _ in query]
    own = {t for t, _, mine in query if mine}
    path = index_path()
    if not terms or not path.exists():
        return []
    deadline = time.monotonic() + budget
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=max(0.0, min(0.05, budget)))
    except sqlite3.Error:
        return []
    try:
        if time.monotonic() >= deadline:
            return []
        con.set_progress_handler(lambda: time.monotonic() >= deadline, 200)
        phrases = [p for t, _ in terms for p in _fts_phrases(t)]
        short = [t for t, _ in terms if not _fts_phrases(t)]
        filters, args = [], []
        for e in _clean_exclude(exclude):
            filters.append("instr(lower(m.project), lower(?)) = 0 AND instr(lower(m.path), lower(?)) = 0")
            args += [e, e]
        # rows of the meeting folder (cwd) or under it weigh more
        under = "(m.project = ? OR substr(m.project, 1, ?) = ?)"
        folder = (cwd or "").rstrip("/")
        uargs = [folder, len(folder) + 1, folder + "/"] if cwd else []
        if phrases:
            where = ["msgs MATCH ?"] + filters
            wargs = [" OR ".join(phrases)] + args
            order = (f"bm25(msgs) * CASE WHEN {under} THEN {PROJECT_BOOST} ELSE 1.0 END"
                     if cwd else "bm25(msgs)")
        else:
            where = ["(" + " OR ".join(["m.text LIKE ? ESCAPE '\\'"] * len(short)) + ")"] + filters
            wargs = [_like(t) for t in short] + args
            order = f"{under} DESC" if cwd else ""
        order = ", ".join(x for x in (order, "m.ts DESC") if x)
        sql = ("SELECT m.rowid, m.text, m.role, m.session_id, m.project, m.ts, t.title FROM msgs m "
               "LEFT JOIN titles t ON t.session_id = m.session_id WHERE " + " AND ".join(where)
               + f" ORDER BY {order} LIMIT ?")
        rows = con.execute(sql, [*wargs, *uargs, RELATED_POOL]).fetchall()
        # rare by spelling and rare in this index ("Slack" or "API" may be everywhere)
        terms = [(t, r and _rare_in_index(con, path, t)) for t, r in terms]
    except sqlite3.Error:  # interrupted at the budget, busy, or a damaged index
        return []
    finally:
        con.close()
    need = max(2, math.ceil(len(terms) / 2))
    out, texts = [], set()
    for rowid, text, role, sid, proj, ts, title in rows:
        low = text.lower()
        hit = [(t, r) for t, r in terms if _matched(t, low)]
        if own and not any(t in own for t, _ in hit):
            continue  # matched only the lines before the question
        if len(hit) < need and not any(r for _, r in hit):
            continue
        key = (role, " ".join(low.split()))
        if key in texts:
            continue  # the same message again (a resumed or forked chat)
        texts.add(key)
        out.append({"date": ts[:10], "project": proj, "title": title or "", "role": role,
                    "snippet": _snippet(text, [t for t, _ in hit]), "session_id": sid,
                    "rowid": rowid})
        if len(out) >= limit:
            break
    return out
