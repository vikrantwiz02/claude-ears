"""Names list: finals post-corrected toward the user's spelling of names and terms."""

import pytest

from ears import config, events, names

WORDS = {"small", "chin", "kin", "choral", "design", "lab", "lap", "is", "the", "a", "mail", "my",
         "send", "it", "to", "inn", "node", "strip", "three", "are", "down", "took", "call", "can",
         "join", "i", "will", "hai"}
NAMES = ["Qin", "Chiral", "Design Lab", "E2E", "Smail", "Riya"]


def fix(text, lang="en", ns=NAMES):
    return names.correct(text, lang, ns, words=WORDS)


@pytest.mark.parametrize("heard,want,fixes", [
    ("Rin, can you check with the founder?", "Qin, can you check with the founder?",
     [{"from": "Rin", "to": "Qin"}]),
    ("Chin will ask.", "Qin will ask.", [{"from": "Chin", "to": "Qin"}]),
    ("ask Tsin about it", "ask Qin about it", [{"from": "Tsin", "to": "Qin"}]),
    ("The Chirel app is live.", "The Chiral app is live.", [{"from": "Chirel", "to": "Chiral"}]),
    ("chiral onboarding", "Chiral onboarding", [{"from": "chiral", "to": "Chiral"}]),
    ("the design lap flow", "the Design Lab flow", [{"from": "design lap", "to": "Design Lab"}]),
    ("Chi ral is ready", "Chiral is ready", [{"from": "Chi ral", "to": "Chiral"}]),
    ("e2e tests need staging", "E2E tests need staging", [{"from": "e2e", "to": "E2E"}]),
    ("Riyya, is it ready?", "Riya, is it ready?", [{"from": "Riyya", "to": "Riya"}]),
])
def test_english_corrections(heard, want, fixes):
    assert fix(heard) == (want, fixes)


@pytest.mark.parametrize("heard", [
    "That's a small change.",  # a dictionary word one letter from "Smail" stays
    "My chin hurts.",  # lowercase dictionary word: not the 3-letter name
    "The choral group.",  # dictionary word one letter from "Chiral"
    "Qin will ask.",  # already right
    "Chiral is live, and so is Design Lab.",
    "We met at the inn.",  # 3-letter names only take the consonant-swap table
    "Send it to my mail.",  # two words that are not a name split in two
])
def test_no_touch_cases(heard):
    assert fix(heard) == (heard, [])


def test_devanagari_and_japanese_are_never_touched():
    hi = "किन से पूछो, chiral ready है"
    text, fixes = fix(hi, lang="hi")
    assert "किन से पूछो" in text and text.endswith("Chiral ready है")
    assert fixes == [{"from": "chiral", "to": "Chiral"}]
    ja = "チン さんに聞いてください"
    assert fix(ja, lang="ja") == (ja, [])
    mixed = "キラルとchiral"
    assert fix(mixed, lang="ja") == ("キラルとChiral", [{"from": "chiral", "to": "Chiral"}])


def test_roman_hindi_line_takes_exact_matches_only():
    # review I4: Roman Hindi words are not English; only a listed name, exactly, is fixed
    assert fix("Rin se poochho, design lap ready hai", lang="hi") == (
        "Rin se poochho, design lap ready hai", [])
    assert fix("qin se poochho, design lab ready hai", lang="hi") == (
        "Qin se poochho, Design Lab ready hai",
        [{"from": "qin", "to": "Qin"}, {"from": "design lab", "to": "Design Lab"}])


@pytest.mark.parametrize("heard,ns,lang", [
    ("three nodes are down", ["Node"], "en"),  # inflection of a dictionary word
    ("the strips", ["Stripe"], "en"),
    ("sahi hai yaar", ["Sahil"], "hi"),  # Roman Hindi
    ("Tim took the call", ["Tim Cook"], "en"),  # a common word in a two-word name
    ("can Lee join", ["Dan Lee"], "en"),
    ("I will send it", ["Will"], "en"),  # a lower-case dictionary word that is also a name
    ("Rin se poochho", NAMES, "und"),  # unknown language: exact matches only
    ("Sahi, can you check?", ["Sahil"], "en"),  # a Roman Hindi word on a line marked en
    ("Nahi yaar, theek hai", ["Nahin", "Yaari"], "en"),
])
def test_no_over_correction(heard, ns, lang):
    assert fix(heard, lang=lang, ns=ns) == (heard, [])


REAL = "/usr/share/dict/words"


@pytest.mark.skipif(not __import__("os").path.exists(REAL), reason="no system dictionary")
@pytest.mark.parametrize("heard,ns,lang", [
    ("three nodes are down", ["Node"], "en"),
    ("the strips", ["Stripe"], "en"),
    ("sahi hai yaar", ["Sahil"], "hi"),
    ("Tim took the call", ["Tim Cook"], "en"),
    ("can Lee join", ["Dan Lee"], "en"),
    ("I will send it", ["Will"], "en"),
    ("we stopped the builds", ["Build"], "en"),
])
def test_no_over_correction_with_the_real_dictionary(heard, ns, lang):
    assert names.correct(heard, lang, ns) == (heard, [])


@pytest.mark.skipif(not __import__("os").path.exists(REAL), reason="no system dictionary")
def test_good_cases_with_the_real_dictionary():
    assert names.correct("Rin, can you check?", "en", ["Qin"])[0] == "Qin, can you check?"
    assert names.correct("Chin will ask.", "en", ["Qin"])[0] == "Qin will ask."
    assert names.correct("The Chirel app is live.", "en", ["Chiral"])[0] == "The Chiral app is live."
    assert names.correct("the design lap flow", "en", ["Design Lab"])[0] == "the Design Lab flow"


def test_short_and_odd_names_are_safe():
    assert fix("ok so we go", ns=["Al", "", "  ", "x" * 200]) == ("ok so we go", [])
    assert fix("anything", ns=[]) == ("anything", [])


def test_three_word_names_need_an_exact_match():
    ns = ["New York Times"]
    assert fix("the new york times said", ns=ns) == (
        "the New York Times said", [{"from": "new york times", "to": "New York Times"}])
    assert fix("the new york time said", ns=ns) == ("the new york time said", [])


def test_punctuation_and_case_around_a_fix_are_kept():
    assert fix("(Rin) and 'Chirel'.")[0] == "(Qin) and 'Chiral'."


def test_dictionary_loads_lazily_and_survives_a_missing_file(monkeypatch, tmp_path):
    monkeypatch.setattr(names, "WORDS_FILE", str(tmp_path / "none"))
    monkeypatch.setattr(names, "_words", None)
    assert names.dictionary() == frozenset()


# --- config and line plumbing -------------------------------------------------------------


def test_config_names_default_and_validation(ears_home):
    assert config.Config().names == []
    (ears_home / "config.toml").write_text('names = ["Qin", 5]\n')
    assert config.load().names == []
    assert "names" in config.last_warning()
    (ears_home / "config.toml").write_text('names = ["Qin", "Design Lab"]\n')
    assert config.load().names == ["Qin", "Design Lab"]


def test_line_fixes_round_trip_and_old_rows_still_parse(tmp_path):
    line = events.Line(id="s-1", rev=0, start=1.0, end=2.0, speaker="Others-1", lang="en",
                       text="Qin, can you check?", status="live", provider="x",
                       fixes=[{"from": "Rin", "to": "Qin"}])
    events.append(tmp_path, line)
    plain = events.Line(id="s-2", rev=0, start=3.0, end=4.0, speaker="You", lang="en",
                        text="ok", status="live", provider="x")
    events.append(tmp_path, plain)
    rows = (tmp_path / "live.jsonl").read_text().splitlines()
    assert '"fixes"' in rows[0] and '"fixes"' not in rows[1]  # rows without fixes unchanged
    got = events.latest(tmp_path)
    assert got[0].fixes == [{"from": "Rin", "to": "Qin"}] and got[1].fixes is None
    bad = events.parse_row('{"id":"a","rev":0,"start":0,"end":1,"speaker":"You","lang":"en",'
                           '"text":"t","status":"live","provider":"x","fixes":[{"from":1}]}')
    assert bad is not None and bad.fixes is None


def test_roman_hindi_guard_keeps_the_good_cases():
    assert fix("Riyya, is it ready?") == ("Riya, is it ready?", [{"from": "Riyya", "to": "Riya"}])
    assert fix("Chin will ask.") == ("Qin will ask.", [{"from": "Chin", "to": "Qin"}])
    assert fix("sahil said so", ns=["Sahil"]) == ("Sahil said so", [{"from": "sahil", "to": "Sahil"}])
